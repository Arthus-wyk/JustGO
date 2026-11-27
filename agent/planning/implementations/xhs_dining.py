"""从餐前检查点开始，按午餐、晚餐顺序试排真实餐厅。"""

from contextlib import closing
from copy import deepcopy
from datetime import date, timedelta
import logging

import httpx
from agent.planning.implementations.routes import _resolve_route
from agent.planning.implementations.xhs_harvest import extract_candidates
from agent.planning.implementations.xhs_places import AmapSearchError, locate_batch, save_match, search_city
from service.integrations.xiaohongshu import XHSCookieExpiredError, XHSFetchError, iter_xhs_notes
from service.travel.itinerary_audit import AUTO_MEAL_WINDOWS, MEAL_GAP, issue
from service.travel.map_planning import has_coordinates
from service.travel.opening_hours import visit_start
from service.travel.planning import _item, _set_start, _start_minutes
from service.travel.xhs_schedule import LAST_SPOT_START, distance_km, point


_MEALS = {"lunch": (720, AUTO_MEAL_WINDOWS[0], "午餐"), "dinner": (1080, AUTO_MEAL_WINDOWS[1], "晚餐")}
_DURATION = 60
_MAX_KM = 3
_NON_MEAL_TYPES = ("甜品", "冰淇淋", "冷饮", "咖啡厅", "咖啡馆", "奶茶", "茶艺馆", "糕饼店", "面包店")
logger = logging.getLogger(__name__)


def find_anchor(items, meal):
    """推导可用的本地活动区间，再按与标准饭点的偏差、完结时刻和行程顺序选景点。"""
    target, (opens, closes), _ = _MEALS[meal]
    local_start, local_end = 0, 1440
    for item in items:
        if item["category"] == "intercity_transport":
            start = _start_minutes(item)
            if item.get("exit_buffer"):
                local_start = start + item["duration_minutes"] + item["exit_buffer"]
            elif item.get("entry_buffer"):
                local_end = start - item["entry_buffer"]
    # 整个餐窗都在城际行程之外时，跳过选店，避免消耗详情和地图请求。
    if closes < local_start or opens >= local_end:
        return None
    ranked = []
    for index, item in enumerate(items):
        if item["category"] != "attraction" or not has_coordinates(item.get("place")):
            continue
        end = _start_minutes(item) + item["duration_minutes"]
        if local_start <= end < local_end and abs(end - target) <= 120:
            ranked.append((abs(end - target), end, index, item["item_id"]))
    return min(ranked)[3] if ranked else None


def select_dining_anchors(state):
    """从无餐日程为每天保存午餐锚点 ID，晚餐留到午餐试排及重算之后再决定。"""
    return {"dining_anchors": {
        str(day): find_anchor([item for item in state["plan"]["itinerary"] if item["day"] == day], "lunch")
        for day in range(1, state["trip_days"] + 1)
    }}


def _meal_activity(candidate):
    """将正餐候选转换为审核和预算共同使用的活动，消费金额留在高德 POI 的人均字段。"""
    place = candidate["place"]
    tips = "。".join(dict.fromkeys(value for value in (
        candidate.get("summary"), candidate.get("cuisine_hint"), candidate.get("reservation_hint"),
        place.get("opentime_week") or place.get("opentime_today"),
    ) if value))
    return {"id": f"xhs-food-{candidate['poi_id']}", "name": place["name"], "location": place["address"],
            "category": "food", "meal_type": "main", "choice": "optional", "place_status": "auto_confirmed",
            "duration_minutes": _DURATION, "place": place, "visit_tips": tips,
            "source_url": next(iter(candidate.get("sources") or {}), None),
            "booking_required": bool(candidate.get("reservation_hint"))}


def _route_between(cache, row, origin, destination, departure):
    """用方向、节点 ID 复用路线选项，按试排后的实际出发时刻重新选择方式。"""
    pair = origin["item_id"], destination["item_id"]
    seed = cache.get(pair) or row.get(pair)
    if seed is None:
        seed = {"origin_item_id": pair[0], "destination_item_id": pair[1],
                "duration_minutes": 30, "source": "provisional_estimate"}
    # 已复核过的未变路段可沿用，减少对地图的重复调用并保留锁定方式。
    if seed.get("source") in {"same_place", "lodging_pending"}:
        return seed
    route = _resolve_route(seed, origin, destination, "xhs_auto", departure=departure)
    cache[pair] = route
    return route


def _try_meal(items, routes, index, meal, candidate, visit_date, route_cache):
    """复制锚点后的时间轴并试插一餐，逐段核对营业、最晚开逛和返程进站。"""
    label = _MEALS[meal][2]
    opens, closes = _MEALS[meal][1]
    activity = _meal_activity(candidate)
    anchor = items[index]
    meal_item = _item(anchor["day"], f"meal-{meal}-{candidate['poi_id']}", opens, activity["name"], activity["location"], "food",
                      _DURATION, reference_id=activity["id"], place=activity["place"], meal_slot=meal,
                      visit_tips=activity["visit_tips"], source_url=activity["source_url"],
                      booking_required=activity["booking_required"], notes=label)
    earlier_meal = next((item for item in reversed(items[:index + 1]) if item["category"] == "food"), None)
    if earlier_meal:
        opens = max(opens, _start_minutes(earlier_meal) + MEAL_GAP)
    trial = [*items[:index + 1], meal_item, *deepcopy(items[index + 1:])]
    previous_routes = {(r["origin_item_id"], r["destination_item_id"]): r for r in routes}
    updated_routes = routes[:index]
    for previous, current in zip(trial[index:], trial[index + 1:]):
        departure = _start_minutes(previous) + previous["duration_minutes"] + previous.get("exit_buffer", 0)
        route = _route_between(route_cache, previous_routes, previous, current, departure)
        if "food" in (previous["category"], current["category"]) and route.get("source") not in {"高德地图", "same_place"}:
            return None
        updated_routes.append({**route, "departure_minute": departure})
        earliest = departure + route["duration_minutes"]
        if current["category"] == "intercity_transport":
            if earliest > _start_minutes(current) - current.get("entry_buffer", 0):
                return None
            continue
        if current is meal_item:
            start = visit_start(current["place"], visit_date, max(earliest, opens), _DURATION)
            if start is None or start > closes:
                return None
        else:
            # 排餐只能推迟原有节点，不能把已复核的等待时间或用户固定时刻提前。
            start = max(earliest, _start_minutes(current))
            if current["category"] == "attraction":
                start = visit_start(current["place"], visit_date, start, current["duration_minutes"])
                if start is None or start > LAST_SPOT_START:
                    return None
        if start >= 1440 or start + current["duration_minutes"] > 1440:
            return None
        _set_start(current, start)
    return trial, updated_routes, activity


def _nearby(candidates, anchor, used):
    """按直线距离给三公里内、未使用且有正餐类型的门店排序。"""
    nearby = []
    for candidate in candidates:
        place = candidate.get("place")
        poi = candidate["poi_id"]
        if poi in used or not has_coordinates(place):
            continue
        types = ";".join(place.get("types") or [])
        if any(label in types or label in place["name"] for label in _NON_MEAL_TYPES):
            continue
        distance = distance_km(anchor, point(candidate))
        if distance <= _MAX_KM:
            nearby.append((distance, poi, candidate))
    return [candidate for _, _, candidate in sorted(nearby, key=lambda row: row[:2])]


def mount_dining(state):
    """先查同城池，再逐篇补搜或降级高德。每餐只有在完整试排通过后才更新原计划。"""
    plan = deepcopy(state["plan"])
    city, days = plan["destination"], state["trip_days"]
    start_date = date.fromisoformat(plan["start_date"])
    pool = {candidate["poi_id"]: candidate for candidate in state["candidates"].get("food", [])}
    used, route_cache = set(), {}
    planning = plan["planning"]
    issues = planning.setdefault("generation_issues", [])
    warnings = planning.setdefault("generation_warnings", [])
    status = state.get("xhs_status")
    # 住宿阶段已识别出 Cookie 风控时，本轮无需再次请求同一渠道。
    fallback = status in {"hotel_fallback", "dining_fallback"}
    all_items, all_routes = [], []
    for day in range(1, days + 1):
        items = [item for item in plan["itinerary"] if item["day"] == day]
        ids = {item["item_id"] for item in items}
        routes = [route for route in plan["routes"] if route["origin_item_id"] in ids]
        visit_date = start_date + timedelta(days=day - 1)
        for meal in _MEALS:
            label = _MEALS[meal][2]
            anchor_id = (state["dining_anchors"].get(str(day)) if meal == "lunch" else find_anchor(items, meal))
            if anchor_id is None:
                issues.append(issue("dining_self_arranged", "low", f"第 {day} 天{label}没有可用景点锚点，请自理。", day))
                continue
            index = next(i for i, item in enumerate(items) if item["item_id"] == anchor_id)
            anchor_item = items[index]
            if _start_minutes(anchor_item) + anchor_item["duration_minutes"] > _MEALS[meal][1][1]:
                # 景点结束本身已晚于餐窗，任何接驳都不能让这餐可行，直接跳过外部搜索。
                issues.append(issue("dining_self_arranged", "low", f"第 {day} 天景点结束时已过{label}开餐窗口，请自理。", day))
                continue
            anchor = point(anchor_item)
            attempted = set()

            def try_candidates(candidates):
                """依距离逐家试算，已失败或已使用的 POI 不重复请求路线。"""
                for candidate in _nearby(candidates, anchor, used | attempted):
                    poi = candidate["poi_id"]
                    attempted.add(poi)
                    result = _try_meal(items, routes, index, meal, candidate, visit_date, route_cache)
                    if result:
                        used.add(poi)
                        return result
                return None

            selected = try_candidates(pool.values())
            if selected is None and not fallback:
                try:
                    with closing(iter_xhs_notes(f"{anchor_item['title']} 附近美食", limit=20)) as notes:
                        for note in notes:
                            try:
                                entities = [{**row, "anchor_poi_id": anchor_item["place"].get("place_id")}
                                            for row in extract_candidates([note], destination=city)
                                            if row["category"] == "food"]
                                matched, _ = locate_batch(city, days, entities, anchor=anchor)
                            except (ValueError, TimeoutError, httpx.HTTPError, AmapSearchError):
                                # 某篇笔记无法提取或定位时，保留已验证的结果并继续搜索本页。
                                logger.info("餐饮笔记未能定位 day=%s meal=%s", day, meal)
                                continue
                            pool.update(matched["food"])
                            selected = try_candidates(matched["food"].values())
                            if selected:
                                break  # 详情迭代器是惰性的，找到一间可排餐厅就关闭它。
                except (XHSCookieExpiredError, XHSFetchError) as exc:
                    fallback = True
                    status = "dining_fallback"
                    message = ("小红书 Cookie 失效或触发风控，餐饮已改用高德地图搜索。"
                               if isinstance(exc, XHSCookieExpiredError) else "小红书餐饮笔记暂不可用，已改用高德地图搜索。")
                    warnings.append(message)
                    issues.append(issue("xhs_dining_fallback", "low", message, day))
            if selected is None and fallback:
                if status == "hotel_fallback":
                    status = "dining_fallback"
                    message = "小红书渠道已降级，餐饮补搜沿用高德地图。"
                    warnings.append(message)
                    issues.append(issue("xhs_dining_fallback", "low", message, day))
                center = f"{anchor[0]:.6f},{anchor[1]:.6f}"
                # 高德周边结果也交给同一窗口与去重校验，避免降级路径放宽硬约束。
                try:
                    matches = search_city(city, "餐厅", kind="food", location=center)
                except AmapSearchError:
                    matches = []
                    logger.info("高德周边餐厅暂不可用 day=%s meal=%s", day, meal)
                fetched = [candidate for raw, place in matches
                           if (candidate := save_match(city, days, "food", raw, place))]
                pool.update((candidate["poi_id"], candidate) for candidate in fetched)
                selected = try_candidates(fetched)
            if selected is None:
                issues.append(issue("dining_self_arranged", "low", f"第 {day} 天{label}没有符合路线与营业时段的餐厅，请自理。", day))
                continue
            # 晚餐锚点必须读取这份已被午餐推进过的 items，不能再用餐前快照。
            items, routes, activity = selected
            planning["activities"].append(activity)
        all_items.extend(items)
        all_routes.extend(routes)
    plan.update(itinerary=all_items, routes=all_routes)
    return {"plan": plan, "xhs_status": status}
