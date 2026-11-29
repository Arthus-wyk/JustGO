"""选择过夜酒店、查找城际场站、复核真实接驳时间。"""

from contextlib import closing
from copy import deepcopy

from agent.planning.implementations.routes import _resolve_route
from agent.planning.implementations.xhs_harvest import extract_candidates
from agent.planning.implementations.xhs_places import locate_batch, save_match, search_city
from service.integrations.xiaohongshu import XHSCookieExpiredError, XHSFetchError, iter_xhs_notes
from service.integrations.travel_amap import coordinates
from service.travel.itinerary_audit import audit_plan, issue
from service.travel.planning import _start_minutes, schedule_review
from service.travel.xhs_schedule import LAST_SPOT_START, build_no_meal_plan, center, distance_km, point, transport_choices


_HARD_TIMETABLE = {"time_conflict", "schedule_overflow", "transport_buffer", "opening_hours", "missing_route",
                   "stale_route", "missing_start_anchor", "missing_end_anchor", "date_conflict", "missing_schedule_time"}


def _station(city, transport, field):
    """定位城际往返交通对应的火车站或机场坐标及 POI 信息。

    逻辑：若已指定场站名称，先尝试直接解析坐标，失败后放宽区域限制按去空格名称包含匹配检索；
    未指定名称时按城市简称拼接“站/机场”在本地检索，无结果再回退通用关键词，均未命中则抛出异常。
    """
    name = transport.get(field)
    kind = transport["kind"]
    if name:
        try:
            location = coordinates(name)
        except (TypeError, ValueError, AttributeError):
            location = None
        if location:
            return {"location": location, "confirmed": True, "point": list(map(float, location.split(",")))}
        # 手动指定的机场可能在相邻城市。保留目的地搜索权重，并核对场站名称和类型。
        matches = search_city(city, name, kind=kind, strict_region=False)
        matches = [(raw, place) for raw, place in matches
                   if name.replace(" ", "") in place["name"].replace(" ", "")]
        if not matches:
            raise ValueError(f"无法定位{city}场站「{name}」，请核对场站名称")
    else:
        query = city.removesuffix("市") + ("站" if kind == "train" else "机场")
        matches = search_city(city, query, kind=kind)
        if not matches:
            matches = search_city(city, "火车站" if kind == "train" else "机场", kind=kind)
        if not matches:
            raise ValueError(f"无法定位{city}的默认场站，请手动指定")
    _, place = matches[0]
    return {"location": place["name"], "place": place, "confirmed": True, "point": list(point({"place": place}))}


def _hotel_score(hotel, points):
    """计算酒店相对于目标点位集合的综合排序评分元组（值越小越优）。

    逻辑：计算酒店到 `points` 的平均球面距离 `commute`，依次以四舍五入后的平均通勤公里数、评分相反数、
    人均价格（缺失视为无穷大）及精确平均距离作为排序键，实现通勤优先且兼顾高评分与低价格的筛选。
    """
    place = hotel["place"]
    # 通勤距离优先，同时用评分和价格区分到景区距离相近的酒店。
    commute = sum(distance_km(point(hotel), target) for target in points) / len(points)
    cost = place.get("cost_per_person")
    return round(commute), -(place.get("rating") or 0), cost if cost is not None else float("inf"), commute


def select_hotels(state):
    """工作流节点：定位城际场站、划定住宿片区并按策略为各晚选定过夜酒店。

    逻辑：先调用 `_station` 定位往返场站；单日行程直接返回空住宿；多日行程依据景点重心或每日簇中心
    （`multi` 策略保留间距大于 15 公里的片区）确定待覆盖区域 `areas`，对未覆盖片区先逐篇读取并定位
    小红书住宿攻略直至全覆盖（异常时记录降级警告并回退高德检索），再通过高德补充仍缺失的片区；最后按
    `single` 或 `multi`（仅当换店接驳加新往返距离有净收益时才换店）选出每晚酒店并汇总入住晚数与费用。
    """
    plan = deepcopy(state["plan"])
    city, days = plan["destination"], state["trip_days"]
    outbound, returning = transport_choices(plan)
    stations = {"outbound": _station(city, outbound, "arrival_location"),
                "return": _station(city, returning, "departure_location")}
    planning = plan["planning"]
    strategy = state["payload"]["hotel_strategy"]
    planning.update(hotel_strategy=strategy, selected_hotel=[], hotel_candidates=[])
    if days == 1:
        return {"plan": plan, "stays": [], "stations": stations}

    spots = state["candidates"]["attraction"]
    hub = center(spots)
    day_centers = [center(group) if group else None for group in state["spot_groups"]]
    areas = [hub]
    if strategy == "multi":
        distinct = []
        for area in filter(None, day_centers):
            if all(distance_km(area, other) > 15 for other in distinct):
                distinct.append(area)
        if len(distinct) > 1:
            areas = distinct

    hotels = {hotel["poi_id"]: hotel for hotel in state["candidates"]["hotel"]}

    def covered(area):
        return any(distance_km(point(hotel), area) <= 15 for hotel in hotels.values())

    status = state.get("xhs_status")
    warnings = []
    if not all(covered(area) for area in areas):
        try:
            # 只取一页，并逐篇定位；所需住宿片区都已有候选时立即停止读取推荐笔记。
            with closing(iter_xhs_notes(f"{city} 住宿酒店攻略", limit=20)) as notes:
                for note in notes:
                    extracted = [item for item in extract_candidates([note], destination=city) if item["category"] == "hotel"]
                    pools, _ = locate_batch(city, days, extracted)
                    hotels.update(pools["hotel"])
                    if all(covered(area) for area in areas):
                        break
        except XHSCookieExpiredError:
            status = "hotel_fallback"
            warnings.append(issue("xhs_hotel_fallback", "low", "小红书 Cookie 失效或触发风控，住宿已改用高德地图搜索。", None))
        except XHSFetchError:
            warnings.append(issue("xhs_hotel_fallback", "low", "小红书住宿笔记暂时无法读取，已改用高德地图搜索。", None))
    for area in areas:
        if covered(area):
            continue
        location = f"{area[0]:.6f},{area[1]:.6f}"
        matches = search_city(city, "酒店", kind="hotel", location=location)
        if not matches and not hotels:
            matches = search_city(city, "酒店", kind="hotel")
        for raw, place in matches:
            hotel = save_match(city, days, "hotel", raw, place)
            if hotel:
                hotels[hotel["poi_id"]] = hotel

    stays = []
    all_points = [*(point(spot) for spot in spots), stations["outbound"]["point"], stations["return"]["point"]]
    single = min(hotels.values(), key=lambda hotel: _hotel_score(hotel, all_points), default=None)
    if strategy == "single" or not hotels:
        stays = [single] * (days - 1)
    else:
        previous = min(hotels.values(), key=lambda hotel: _hotel_score(
            hotel, [day_centers[0] or hub, stations["outbound"]["point"]]))
        stays.append(previous)
        for index in range(1, days - 1):
            area, prev_area = day_centers[index], day_centers[index - 1]
            if area and prev_area and distance_km(area, prev_area) > 15:
                candidate = min(hotels.values(), key=lambda hotel: _hotel_score(hotel, [area]))
                old, new = point(previous), point(candidate)
                # 换店先付出 A→B 的接驳，再由 B 往返景点。还原这条动线后有净收益才换店。
                if distance_km(old, new) + 2 * distance_km(new, area) < 2 * distance_km(old, area):
                    previous = candidate
            stays.append(previous)
    selected = {hotel["poi_id"]: hotel for hotel in stays if hotel}
    planning["selected_hotel"] = [f"hotel-{poi}" for poi in selected]
    for poi, hotel in selected.items():
        place = hotel["place"]
        nights = sum(stay is not None and stay["poi_id"] == poi for stay in stays)
        cost = place.get("cost_per_person")
        planning["hotel_candidates"].append({
            "id": f"hotel-{poi}", "name": place["name"], "location": place["address"], "place": place,
            "nights": nights, "estimated_total": cost * nights if cost is not None else None,
            "price_source": "amap" if cost is not None else "unknown",
        })
    return {"plan": plan, "stays": stays, "stations": stations,
            "xhs_status": status, "generation_warnings": warnings}


def pre_meal_audit(state):
    """工作流节点：在排入餐饮前构建无餐基础行程并复核时间轴与接驳可行性。

    逻辑：定义带本地缓存的路线解析回调 `resolve` 交由 `build_no_meal_plan` 生成无餐行程；若命中缓存但
    全部景点均被淘汰，则返回 `refresh_harvest=True` 触发重采；否则推进阶段至 `review`、同步警告并执行
    `audit_plan`，无 `_HARD_TIMETABLE` 硬性冲突时保存 `pre_meal_timetable` 作为后续排餐基准。
    """
    cached = {}
    cached_by_points = {}

    def _endpoint_key(item, arriving=False):
        if arriving and item.get("arrival_location") and not item.get("arrival_place"):
            return item["arrival_location"]
        place = (item.get("arrival_place") if arriving and item.get("arrival_location") else item.get("place")) or {}
        return f"{place['longitude']},{place['latitude']}" if place else item["location"]

    def resolve(origin, destination, departure):
        pair = origin["item_id"], destination["item_id"]
        point_pair = _endpoint_key(origin, arriving=True), _endpoint_key(destination)
        seed = cached.get(pair)
        if seed is None:
            seed = {"origin_item_id": pair[0], "destination_item_id": pair[1],
                    "duration_minutes": 30, "source": "provisional_estimate"}
            if point_pair in cached_by_points:
                options, key = cached_by_points[point_pair]
                seed["route_options"] = options
                seed["route_options_key"] = key
        # 同一对地点的高德结果可复用，具体交通方式仍按每次重排后的真实出发时刻选择。
        route = _resolve_route(seed, origin, destination, "xhs_auto", departure=departure)
        cached[pair] = route
        if route.get("route_options") and route.get("route_options_key"):
            cached_by_points[point_pair] = (route["route_options"], route["route_options_key"])
        return {**route, "departure_minute": departure}

    plan = build_no_meal_plan(state, resolve)
    if state.get("cache_hit") and not any(item["category"] == "attraction" for item in plan["itinerary"]):
        # 缓存初筛还不知道接驳时长。真实路线淘汰全部景点时，回到首轮采集补充一次。
        return {"refresh_harvest": True}
    plan["planning"]["stage"] = "review"
    # 标记小红书自动生成的行程符合最新第 3 版契约，避免审核页误报旧规则提示。
    plan["planning"].setdefault("generation", {})["contract_version"] = 3
    plan["planning"]["generation_issues"] = state.get("generation_warnings", [])
    plan["planning"]["generation_warnings"] = [warning["message"] for warning in state.get("generation_warnings", [])]
    audit = audit_plan(plan)
    if any(item["type"] in _HARD_TIMETABLE for item in audit["issues"]):
        raise ValueError("无餐行程未通过时间轴与接驳复核")
    return {"plan": plan, "audit": audit,
            "pre_meal_timetable": {"itinerary": deepcopy(plan["itinerary"]), "routes": deepcopy(plan["routes"])}}


def final_audit(state):
    """餐饮插入后保护已通过餐前校验的景点和班次。"""
    plan = deepcopy(state["plan"])
    baseline = state["pre_meal_timetable"]
    hard = _HARD_TIMETABLE | {"meal_window", "meal_spacing"}

    def signature(items):
        return [(item["item_id"], item["day"], item["duration_minutes"],
                 item["time_of_day"] if item["category"] == "intercity_transport" else None)
                for item in items if item["category"] != "food"]

    if signature(plan["itinerary"]) != signature(baseline["itinerary"]):
        raise ValueError("排餐改变了已复核的景点或固定交通")

    def conflicts(candidate):
        return ([item for item in audit_plan(candidate)["issues"] if item["type"] in hard and item["severity"] == "high"]
                or [item for item in candidate["itinerary"]
                    if item["category"] == "attraction" and _start_minutes(item) > LAST_SPOT_START])

    if not conflicts(plan):
        return {"plan": plan, "audit": audit_plan(plan)}
    issues = plan["planning"].setdefault("generation_issues", [])
    all_items, all_routes = plan["itinerary"], plan["routes"]
    by_pair = {(r["origin_item_id"], r["destination_item_id"]): r for r in [*baseline["routes"], *all_routes]}
    kept, retained_routes = [], []
    for day in range(1, state["trip_days"] + 1):
        items = [item for item in all_items if item["day"] == day]
        original = [item for item in baseline["itinerary"] if item["day"] == day]
        meals = [i for i, item in enumerate(items) if item["category"] == "food"]
        def trial(skip):
            selected = [item for index, item in enumerate(items) if index != skip]
            routes = []
            for origin, destination in zip(selected, selected[1:]):
                pair = origin["item_id"], destination["item_id"]
                route = by_pair.get(pair)
                if route is None:
                    route = _resolve_route({"origin_item_id": pair[0], "destination_item_id": pair[1],
                                            "duration_minutes": 30, "source": "provisional_estimate"},
                                           origin, destination, "xhs_auto")
                routes.append(route)
            candidate = deepcopy({**plan, "itinerary": selected, "routes": routes})
            if skip is not None:
                schedule_review(candidate)
            # 按天试算时，其他日期仅使用已经通过校验的餐前时刻。
            other = [item for item in baseline["itinerary"] if item["day"] != day]
            other_ids = {item["item_id"] for item in other}
            check = {**candidate, "itinerary": [*other, *candidate["itinerary"]],
                     "routes": [*candidate["routes"], *(r for r in baseline["routes"] if r["origin_item_id"] in other_ids)]}
            return (candidate["itinerary"], candidate["routes"]) if not conflicts(check) else None

        chosen = trial(None)
        removed = []
        if chosen is None:
            # 先只撤去一餐，尝试保留同一天中仍可就餐的另一餐。
            for meal in meals:
                chosen = trial(meal)
                if chosen is not None:
                    removed = [items[meal]]
                    break
            else:
                ids = {item["item_id"] for item in original}
                chosen = original, [r for r in baseline["routes"] if r["origin_item_id"] in ids]
                removed = [items[i] for i in meals]
        kept.extend(chosen[0])
        retained_routes.extend(chosen[1])
        for item in removed:
            issues.append(issue("dining_self_arranged", "low", f"第 {day} 天的{item['title']}与既定日程冲突，该餐请自理。", day))
    plan.update(itinerary=kept, routes=retained_routes)
    if conflicts(plan):
        raise ValueError("餐饮复核后仍有时间或交通冲突")
    return {"plan": plan, "audit": audit_plan(plan)}
