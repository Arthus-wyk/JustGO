"""将攻略实体与高德 POI 匹配，并保存可跨任务复用的候选。"""

import re
from unicodedata import normalize

from service.integrations.travel_amap import amap_error, place_summary, retry_amap_call, search_places
from service.storage import poi_cache, xhs_candidates
from service.travel.place_matching import compatible_type
from service.travel.xhs_schedule import distance_km


_TABLES = {"attraction": "spot", "hotel": "hotel", "food": "restaurant"}
TYPE_CODES = {"hotel": "100000", "food": "050000", "train": "150200", "flight": "150100"}


class AmapSearchError(RuntimeError):
    """高德 POI 检索重试后仍失败，与没有匹配结果区分。"""


def _key(text):
    """将文本归一化为用于名称比对的键值。

    逻辑：对字符串执行 NFKC 规范化并转为大小写无关形式，再剔除非单词字符与下划线；非字符串返回空串。
    """
    return re.sub(r"[\W_]+", "", normalize("NFKC", text).casefold()) if isinstance(text, str) else ""


def _admin_name(text):
    """提取行政区划名称的核心词，用于跨层级地名匹配。

    逻辑：先通过 `_key` 归一化文本，再移除末尾的“市”“区”“县”后缀。
    """
    return re.sub(r"(市|区|县)$", "", _key(text))


def _same_region(city, raw):
    """判断高德返回的 POI 原始数据是否属于目标城市或区县范围内。

    逻辑：纯数字编码依次比对 `citycode`、`adcode` 及 6 位市级编码前 4 位；中文地名比对去后缀后的
    `cityname` 与 `adname`，当 `adcode` 非空时额外兼容直辖市（京津沪渝）的省级名称 `pname` 匹配。
    """
    # 下辖区县通常与地级市共用 citycode；县级目的地还可直接匹配 adname 或 adcode。
    key = _admin_name(city)
    if key.isdecimal():
        adcode = raw.get("adcode") or ""
        return key in (raw.get("citycode"), adcode) or (
            len(key) == 6 and key.endswith("00") and isinstance(adcode, str) and adcode.startswith(key[:4]))
    names = {_admin_name(raw.get(field)) for field in ("cityname", "adname")}
    if (raw.get("adcode") or "") in ("", []):
        return key in names
    # 直辖市部分 POI 的 cityname 为市辖区，需要使用省级名称。
    province = _admin_name(raw.get("pname"))
    return key in names or (key == province and province in {"北京", "上海", "天津", "重庆"})


def _matches_category(place, category):
    """校验高德 POI 分类是否符合目标候选池类别。

    逻辑：景点类别若缺少风景名胜、文物古迹或观景标签，则先排除交通、医疗、金融、道路、汽车及公共设施等
    明显非景点类型，最后交由 `compatible_type` 完成通用类别兼容性校验。
    """
    types = ";".join(place["types"])
    if category == "attraction" and not any(t in types for t in ("风景名胜", "文物古迹", "观景")):
        if any(t in types for t in ("交通设施", "医疗保健", "金融保险", "道路附属", "汽车服务", "公共设施")):
            return False
    return compatible_type(place, category)


def search_city(city, query, *, kind=None, location=None, strict_region=True):
    """按城市、关键词及可选类别或坐标范围检索高德 POI 并过滤出有效候选。

    逻辑：组装高德检索参数（支持 `city_limit`、`TYPE_CODES` 及 3000 米半径定位）并经 `retry_amap_call`
    重试请求；随后遍历结果，依次校验区域归属、摘要解析完整性（`place_id` 与 `name` 非空）以及候选分类或
    火车站/机场场站类型，返回 `(raw, place)` 元组列表。
    """
    payload = {"keywords": query, "region": city, "page_size": 20}
    if strict_region:
        payload["city_limit"] = "true"
    if kind in TYPE_CODES:
        payload["types"] = TYPE_CODES[kind]
    if location:
        payload.update(location=location, radius=3000)

    def request():
        try:
            return {"success": True, "pois": search_places(payload)}
        except (RuntimeError, OSError) as exc:
            return amap_error(exc)

    response = retry_amap_call(request)
    if not response["success"]:
        raise AmapSearchError(response["message"])
    result = []
    for raw in response["pois"]:
        if not isinstance(raw, dict) or (strict_region and not _same_region(city, raw)):
            continue
        try:
            place = place_summary(raw)
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
        if not all(isinstance(place.get(field), str) and place[field].strip() for field in ("place_id", "name")):
            continue
        if kind in _TABLES and (not any(place["types"]) or not _matches_category(place, kind)):
            continue
        if kind in {"train", "flight"} and not any(
                marker in ";".join(place["types"]) for marker in
                (("火车站", "铁路车站") if kind == "train" else ("机场",))):
            continue
        result.append((raw, place))
    return result


def load_pool(category, city, days):
    """从本地候选池加载指定城市与类别的缓存 POI 列表。

    逻辑：查询 `xhs_candidates.list_candidates`（景点附带 `trip_days`），将记录重构为高德原始结构并经
    `place_summary` 标准化，保留已存储的完整地址；过滤掉类别信息明确不符的历史行，补全默认游玩时长
    （60 分钟）与攻略提示字段后返回。
    """
    kwargs = {"trip_days": days} if category == "attraction" else {}
    rows = xhs_candidates.list_candidates(_TABLES[category], city, **kwargs)
    result = []
    for row in rows:
        # 检查点存于 JSON，金额和日期等数据库类型在进入图前转换或省略。
        raw = {"id": row["poi_id"], "name": row["name"], "location": row["location"],
               "business": {field: str(row[field]) if row.get(field) is not None else None
                            for field in ("cost", "rating", "opentime_today", "opentime_week")},
               "photos": [{"url": url} for url in row["amap_photo_urls"]],
               "type": row.get("poi_type"),
               **{field: row.get(field) for field in ("address", "cityname", "citycode", "adcode")}}
        place = place_summary(raw)
        # 写入时已拼成完整地址，复用缓存无需再次拼接省市前缀。
        place["address"] = row.get("address") or place["address"]
        # 旧表可能没有类别字段。已有类别证据时，过滤明确与候选池分类不符的历史行。
        if any(place["types"]) and not _matches_category(place, category):
            continue
        result.append({"poi_id": row["poi_id"], "place": place, "category": category,
                       "duration_minutes": row.get("duration_minutes") or 60,
                       **{key: row.get(key) for key in ("summary", "area_hint", "cuisine_hint", "reservation_hint", "sources")}})
    return result


def save_match(city, days, category, raw, place, notes=None):
    """将匹配成功的高德 POI 与攻略笔记信息写入候选池并缓存首图。

    逻辑：整理笔记来源 `sources` 与预约提示（`booking_required` 为真时补全默认提示），调用
    `xhs_candidates.upsert_candidate` 落库；若写入成功且存在高德图片 URL，则写入 `poi_cache` 图片缓存并
    设置 TTL，最终返回标准候选字典。
    """
    notes = notes or {}
    # 入库采用高德地址与 POI ID，笔记中的展示名称、摘要和链接由来源字段保留。
    kwargs = {"trip_days": days} if category == "attraction" else {}
    sources = {notes["note_url"]: {"summary": notes.get("summary"), "anchor_poi_id": notes.get("anchor_poi_id")}} if notes.get("note_url") else {}
    note_fields = {**notes, "name": place["name"], "sources": sources}
    if notes.get("booking_required") and not note_fields.get("reservation_hint"):
        note_fields["reservation_hint"] = "建议提前预约"
    if not xhs_candidates.upsert_candidate(_TABLES[category], city, {**raw, "address": place["address"]},
                                           notes=note_fields, **kwargs):
        return None
    if place.get("amap_photo_url"):
        poi_cache.write_poi_cache("photo", place["place_id"], place["amap_photo_url"],
                                  ttl_seconds=poi_cache.cache_ttl("TRAVEL_POI_PHOTO_TTL_SECONDS", 3600))
    return {**note_fields, "poi_id": place["place_id"], "place": place, "category": category}


def locate_batch(city, days, entities, *, anchor=None):
    """批量将攻略实体在高德地图中定位并写入候选池。

    逻辑：按 `(category, name, area_hint)` 去重检索 `search_city`，优先精准匹配全名或括号前主名，其次
    退化为长度不少于 2 的子串匹配；餐厅在提供坐标锚点 `anchor` 时按 3 公里内最近距离筛选分店，未提供时
    保留全部分店，其余类别仅取首条；逐一调用 `save_match` 入库并合并多笔记 `sources`，未命中的景点记入
    `missing` 返回。
    """
    pools = {category: {} for category in _TABLES}
    missing = []
    searches = {}
    for note in entities:
        category, name = note["category"], note["name"]
        key = category, name, note.get("area_hint") or ""
        if key not in searches:
            query = f"{name} {key[2]}".strip()
            candidates = search_city(city, query, kind=category)
            # 同名连锁分店保留各自的 POI，其他地点优先选择与攻略名称最接近的结果。
            name_key = _key(name)
            close = [(raw, place) for raw, place in candidates
                     if _key(place["name"]) == name_key or _key(re.split(r"[（(]", place["name"], 1)[0]) == name_key]
            matches = close or [(raw, place) for raw, place in candidates
                                if len(name_key) >= 2 and name_key in _key(place["name"])]
            if category == "food" and anchor is not None:
                # 饭点已有坐标时，就近挑选同名分店。首轮未确定锚点时保留全部分店。
                distances = [(distance_km(anchor, (place["longitude"], place["latitude"])), raw, place)
                             for raw, place in matches]
                nearest = min(distances, key=lambda item: item[0], default=None)
                matches = [(nearest[1], nearest[2])] if nearest and nearest[0] <= 3 else []
            searches[key] = matches if category == "food" else matches[:1]
        if not searches[key] and category == "attraction":
            missing.append(note)
        for raw, place in searches[key]:
            candidate = save_match(city, days, category, raw, place, note)
            if candidate:
                previous = pools[category].get(candidate["poi_id"], {})
                candidate["sources"] = {**previous.get("sources", {}), **candidate["sources"]}
                pools[category][candidate["poi_id"]] = candidate
    return pools, missing


def locate_places(state):
    """工作流节点：对本轮采集的攻略实体执行高德定位，并与既有缓存候选合并。

    逻辑：调用 `locate_batch` 定位 `state["harvested"]`，再将 `state["candidates"]` 中的原有候选合并回各分类池
    并汇总 `sources`；若最终景点池为空则抛出 `ValueError`，同时从 `missing` 中剔除已成功定位的景点名，
    输出更新后的 `candidates` 与 `unresolved_spots`。
    """
    city, days = state["plan"]["destination"], state["trip_days"]
    pools, missing = locate_batch(city, days, state.get("harvested", []))
    for category, items in state["candidates"].items():
        for item in items:
            current = pools[category].setdefault(item["poi_id"], item)
            current["sources"] = {**(item.get("sources") or {}), **(current.get("sources") or {})}
    if not pools["attraction"]:
        raise ValueError("缺少可排景点，未找到符合目的地的有效高德位置")
    located_names = {_key(item["place"]["name"]) for item in pools["attraction"].values()}
    unresolved = {_key(item["name"]): item for item in missing if _key(item["name"]) not in located_names}
    return {"candidates": {key: list(value.values()) for key, value in pools.items()},
            "unresolved_spots": list(unresolved.values())}
