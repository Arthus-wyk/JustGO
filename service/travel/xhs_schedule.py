"""自动攻略的景点分日与餐前时间轴。"""

from copy import deepcopy
from datetime import date, timedelta
from math import asin, atan2, cos, radians, sin, sqrt

from service.travel.opening_hours import visit_start
from service.travel.planning import TRANSPORT_LABELS, _item, _minute, _set_start, _start_minutes


DAY_START = 9 * 60
LAST_SPOT_START = 20 * 60
LUGGAGE_MINUTES = 15
OUTBOUND_BUFFER = {"train": 15, "flight": 30}
RETURN_BUFFER = {"train": 60, "flight": 120}
PACE_BUDGET = {"relaxed": 210, "moderate": 300, "active": 360}
PENDING_REASONS = {
    "auto_capacity": "当天景点停留时间已达步调上限",
    "auto_closed": "行程时刻与高德营业时段或闭馆日冲突",
    "auto_route": "接驳、存取行李或城际班次后没有足够的游玩时间",
}


def spot_budget(pace, start, end):
    # 只扣除实际可游玩窗口覆盖的饭点。20:00 仅限制最后一个景点的开始时刻。
    meals = sum(start <= minute <= end for minute in (720, 1080))
    return min(PACE_BUDGET[pace], max(0, end - start - 90 * meals))


def distance_km(first, second):
    lon1, lat1 = map(radians, first)
    lon2, lat2 = map(radians, second)
    part = sin((lat2 - lat1) / 2) ** 2 + cos(lat1) * cos(lat2) * sin((lon2 - lon1) / 2) ** 2
    return 12742 * asin(sqrt(min(1, part)))


def point(candidate):
    place = candidate["place"]
    return place["longitude"], place["latitude"]


def center(candidates):
    return tuple(sum(axis) / len(candidates) for axis in zip(*(point(item) for item in candidates)))


def transport_choices(plan):
    planning = plan["planning"]
    by_id = {item["id"]: item for item in planning["transport_candidates"]}
    return tuple(by_id[planning["selected_transport"][key]] for key in ("outbound", "return"))


def estimated_windows(plan, days):
    outbound, returning = transport_choices(plan)
    return [(max(DAY_START, _minute(outbound["arrive_time"]) + OUTBOUND_BUFFER[outbound["kind"]])
             if day == 0 else DAY_START,
             _minute(returning["depart_time"]) - RETURN_BUFFER[returning["kind"]]
             if day == days - 1 else LAST_SPOT_START) for day in range(days)]


def cluster_and_order(state, *, strategy="spatial"):
    spots, days = state["candidates"]["attraction"], state["trip_days"]
    lon, lat = center(spots)
    if strategy == "route":
        # 备选策略从质心出发串联全程的邻近景点，再用同一套按日容量和闭馆条件切分。
        ordered, remaining, current = [], list(spots), (lon, lat)
        while remaining:
            item = min(remaining, key=lambda spot: distance_km(current, point(spot)))
            remaining.remove(item)
            ordered.append(item)
            current = point(item)
    else:
        # 极角让同方向的景点连续分组。真实的游览顺序在确定酒店之后再复核。
        ordered = sorted(spots, key=lambda item: atan2(point(item)[1] - lat, point(item)[0] - lon))
    windows = estimated_windows(state["plan"], days)
    budgets = [spot_budget(state["payload"]["pace"], *window) for window in windows]
    start_date = date.fromisoformat(state["plan"]["start_date"])
    groups = [[] for _ in windows]
    used = [0] * days
    consumed = 0
    for item in ordered:
        duration = item.get("duration_minutes") or 60
        preferred = next((i for i in range(days) if sum(budgets[:i + 1]) > consumed), days - 1)
        candidates = [i for i, (start, end) in enumerate(windows)
                      if start <= LAST_SPOT_START and (opening := visit_start(item["place"],
                          start_date + timedelta(days=i), start, duration)) is not None
                      and opening <= LAST_SPOT_START and (i != days - 1 or opening + duration <= end)
                      and (used[i] + duration <= budgets[i] or not groups[i])]
        target = min(candidates, key=lambda i: abs(i - preferred), default=preferred)
        groups[target].append(item)
        used[target] += duration
        consumed += duration
    return {"spot_groups": groups}


def _hotel_stop(day, key, category, role, hotel):
    titles = {"start": "从酒店出发", "end": "返回酒店", "checkout": "返回酒店"}
    extra = {"place": hotel["place"], "reference_id": f"hotel-{hotel['poi_id']}", "hotel_name": hotel["place"]["name"]} if hotel else {
        "lodging_pending": True}
    address = hotel["place"]["address"] if hotel else "待选择住宿"
    return _item(day, key, DAY_START, titles.get(role, "到酒店放行李"), address, category,
                 LUGGAGE_MINUTES if category == "hotel_arrival" or role == "checkout" else 0, anchor_role=role, **extra)


def _day_anchors(plan, day, days, stays, stations):
    outbound, returning = transport_choices(plan)
    home = plan["planning"].get("home_location") or plan["departure_city"]
    before, after = [], []
    if day == 1:
        depart, arrive = map(_minute, (outbound["depart_time"], outbound["arrive_time"]))
        before = [
            _item(day, "start", max(0, depart - 120), "从家出发", home, "home_anchor", anchor_role="start"),
            _item(day, "outbound", depart, f"{TRANSPORT_LABELS[outbound['kind']]}前往{plan['destination']}",
                  outbound.get("departure_location") or plan["departure_city"], "intercity_transport", arrive - depart,
                  arrival_location=stations["outbound"]["location"], station_confirmed=stations["outbound"]["confirmed"],
                  arrival_place=stations["outbound"].get("place"),
                  reference_id=outbound["id"], exit_buffer=OUTBOUND_BUFFER[outbound["kind"]]),
        ]
        if days > 1:
            before.append(_hotel_stop(day, "arrival", "hotel_arrival", None, stays[0]))
    else:
        before.append(_hotel_stop(day, "start", "hotel_anchor", "start", stays[day - 2]))
        if day < days and stays[day - 2] != stays[day - 1]:
            before.append(_hotel_stop(day, "arrival", "hotel_arrival", None, stays[day - 1]))
    if day < days:
        after.append(_hotel_stop(day, "end", "hotel_anchor", "end", stays[day - 1]))
    else:
        if days > 1:
            after.append(_hotel_stop(day, "checkout", "hotel", "checkout", stays[-1]))
        depart, arrive = map(_minute, (returning["depart_time"], returning["arrive_time"]))
        after.extend([
            _item(day, "return", depart, f"{TRANSPORT_LABELS[returning['kind']]}返回{plan['departure_city']}",
                  stations["return"]["location"], "intercity_transport", arrive - depart,
                  place=stations["return"].get("place"),
                  arrival_location=returning.get("arrival_location") or plan["departure_city"],
                  station_confirmed=stations["return"]["confirmed"], reference_id=returning["id"],
                  entry_buffer=RETURN_BUFFER[returning["kind"]]),
            _item(day, "end", arrive, "返回家中", home, "home_anchor", anchor_role="end"),
        ])
    return before, after


def make_activity(candidate):
    place = candidate.get("place")
    name = place["name"] if place else candidate["name"]
    notes = "。".join(dict.fromkeys(value for value in (
        candidate.get("summary"), candidate.get("reservation_hint"),
        (place.get("opentime_week") or place.get("opentime_today")) if place else None,
    ) if value))
    return {
        "id": f"xhs-{candidate['poi_id']}" if place else f"xhs-unresolved-{name}", "name": name, "category": "attraction",
        "duration_minutes": candidate.get("duration_minutes") or 60, "choice": "optional",
        "location": place["address"] if place else candidate.get("area_hint", ""),
        "place": place, "place_status": "auto_confirmed" if place else "unresolved",
        "source": "小红书", "sources": candidate.get("sources") or {},
        "source_url": next(iter(candidate.get("sources") or {}), candidate.get("note_url")),
        "note": notes, "visit_tips": notes,
        "booking_required": bool(candidate.get("reservation_hint") or candidate.get("booking_required")),
        "estimated_cost": place.get("cost_per_person") if place else None,
    }


def _spot_item(day, candidate):
    activity = make_activity(candidate)
    return _item(day, activity["id"], DAY_START, activity["name"], activity["location"], "attraction",
                 activity["duration_minutes"], item_id=activity["id"], reference_id=activity["id"],
                 place=activity["place"], notes=activity["note"], visit_tips=activity["visit_tips"],
                 source_url=activity["source_url"],
                 booking_required=activity["booking_required"], estimated_cost=activity["estimated_cost"] or 0)


def _reflow_day(plan, day, days, spots, stays, stations, resolve):
    before, after = _day_anchors(plan, day, days, stays, stations)
    # 没有景点的末日直接从酒店退房去车站，避免把清晨班次强行排到 09:00 之后。
    early_return = day == days and day > 1 and not spots
    if early_return:
        after.pop(0)
        before[0]["title"] = "从酒店退房出发"
    items = before + [_spot_item(day, spot) for spot in spots] + after
    routes = []
    visit_date = date.fromisoformat(plan["start_date"]) + timedelta(days=day - 1)
    if spots:
        # 在发起高德路线查询前先做零成本剪枝，避免必败的容量超限或闭馆组合浪费大量外部请求。
        min_start = DAY_START
        if day == 1:
            outbound = before[1]
            min_start = max(
                DAY_START,
                _start_minutes(outbound) + outbound["duration_minutes"] + outbound.get("exit_buffer", 0)
                + (LUGGAGE_MINUTES if days > 1 else 0),
            )
        if day == days:
            returning = after[-2]
            max_end = _start_minutes(returning) - returning.get("entry_buffer", 0) - (LUGGAGE_MINUTES if days > 1 else 0)
        else:
            max_end = LAST_SPOT_START
        max_budget = PACE_BUDGET[plan["pace"]] if 1 < day < days else min(
            PACE_BUDGET[plan["pace"]], max(0, max_end - min_start)
        )
        if len(spots) > 1 and sum(item.get("duration_minutes") or 60 for item in spots) > max_budget:
            return None, "auto_capacity"
        for spot in spots:
            duration = spot.get("duration_minutes") or 60
            opening = visit_start(spot["place"], visit_date, min_start, duration)
            if opening is None:
                return None, "auto_closed"
            if opening > LAST_SPOT_START or opening + duration > (max_end if day == days else 1440):
                return None, "auto_route"
    start = DAY_START
    finish_by = 1440
    last_spot_end = None
    if early_return:
        fixed = after[0]
        deadline = _start_minutes(fixed) - fixed["entry_buffer"]
        _set_start(items[0], max(0, min(DAY_START, deadline)))
        # 倒推酒店出发时刻后再用实际出发时刻选方式，避免跨过夜间交通分界时使用旧耗时。
        departure = min(DAY_START, deadline)
        while departure >= 0:
            leg = resolve(items[0], fixed, departure)
            latest = deadline - leg["duration_minutes"]
            if departure <= latest:
                break
            departure = latest
        if departure < 0:
            return None, "auto_route"
        _set_start(items[0], departure)
    for previous, current in zip(items, items[1:]):
        depart = _start_minutes(previous) + previous["duration_minutes"] + previous.get("exit_buffer", 0)
        route = resolve(previous, current, depart)
        if route.get("source") == "provisional_estimate" and "attraction" in (previous["category"], current["category"]):
            return None, "auto_route"
        earliest = depart + route["duration_minutes"]
        routes.append(route)
        if current["category"] == "intercity_transport":
            deadline = _start_minutes(current) - current.get("entry_buffer", 0)
            if earliest > deadline:
                return None, "auto_route"
            if last_spot_end is not None:
                finish_by = deadline - (earliest - last_spot_end)
            continue
        if current["category"] == "attraction":
            earliest = max(DAY_START, earliest)
            if previous["category"] != "attraction":
                start = earliest
            opening = visit_start(current["place"], visit_date, earliest, current["duration_minutes"])
            if opening is None:
                return None, "auto_closed"
            if opening > LAST_SPOT_START:
                return None, "auto_route"
            earliest = opening
            last_spot_end = opening + current["duration_minutes"]
        _set_start(current, earliest)
        if earliest >= 1440 or earliest + current["duration_minutes"] > 1440:
            return None, "auto_route"
    # 完整日容量与首尾接驳解耦。末日从返程到站时刻扣除景点之后的所有路段和取行李。
    end = finish_by if day == days else LAST_SPOT_START
    budget = PACE_BUDGET[plan["pace"]] if 1 < day < days else spot_budget(plan["pace"], start, end)
    if len(spots) > 1 and sum(item.get("duration_minutes") or 60 for item in spots) > budget:
        return None, "auto_capacity"
    return (items, routes), None


def build_no_meal_plan(state, resolve):
    plan = deepcopy(state["plan"])
    plan["pace"] = state["payload"]["pace"]
    days, stays, stations = state["trip_days"], state["stays"], state["stations"]
    groups = [[] for _ in range(days)]
    schedules = [None] * days
    rejected = []
    for index, proposed in enumerate(state["spot_groups"]):
        before, _ = _day_anchors(plan, index + 1, days, stays, stations)
        origin = before[-1].get("place")
        remaining = list(proposed)
        last = (origin["longitude"], origin["latitude"]) if origin else center(proposed) if proposed else None
        while remaining:
            spot = min(remaining, key=lambda item: distance_km(last, point(item)))
            remaining.remove(spot)
            schedule, reason = _reflow_day(plan, index + 1, days, [*groups[index], spot], stays, stations, resolve)
            if schedule is None:
                rejected.append((index, spot, reason))
                continue
            groups[index].append(spot)
            schedules[index] = schedule
            last = point(spot)
    pending = []
    for preferred, spot, reason in rejected:
        # 初排放不下时，再试同日其他位置及相邻天，避免一次贪心排序就判定无解。
        placed = False
        for index in sorted(range(days), key=lambda index: abs(index - preferred)):
            current_group = groups[index]
            positions = list(range(len(current_group) + 1))
            if current_group:
                # 优先尝试绕路最短的插入位置，减少可行解之前的高德试算次数。
                spot_point = point(spot)
                positions.sort(key=lambda pos: (
                    (distance_km(point(current_group[pos - 1]), spot_point) if pos > 0 else 0)
                    + (distance_km(spot_point, point(current_group[pos])) if pos < len(current_group) else 0)
                    - (distance_km(point(current_group[pos - 1]), point(current_group[pos]))
                       if 0 < pos < len(current_group) else 0)
                ))
            for position in positions:
                trial = [*current_group[:position], spot, *current_group[position:]]
                schedule, fail_reason = _reflow_day(plan, index + 1, days, trial, stays, stations, resolve)
                if schedule is not None:
                    groups[index], schedules[index] = trial, schedule
                    placed = True
                    break
                # 当天闭馆或完整日步调超限与插入位置无关，直接跳过该天剩余插槽。
                if fail_reason == "auto_closed" or (fail_reason == "auto_capacity" and 0 < index < days - 1):
                    break
            if placed:
                break
        if not placed:
            pending.append({**_spot_item(preferred + 1, spot), "day": None, "pending_source": reason,
                            "pending_reason": PENDING_REASONS[reason]})
    for index in range(days):
        if schedules[index] is None:
            schedules[index], _ = _reflow_day(plan, index + 1, days, [], stays, stations, resolve)
            if schedules[index] is None:
                raise ValueError(f"第 {index + 1} 天的城际班次与接驳时长冲突，请核对出发时间或场站")
    planning = plan["planning"]
    # 重生成从新的活动、时间轴和备选池开始，旧的审核时间和路线锁不参与自动排程。
    for key in ("guide_constraints", "guide_text", "guide_days", "place_events", "generation_issues",
                "unplaced_activities", "optimized_timetable", "day_departures", "audit"):
        planning.pop(key, None)
    planning.update(generation_mode="xhs_auto", needs_replan=False, guide_auto=False,
                    optimized_timetable=True,
                    day_departures={str(items[0]["day"]): items[0]["time_of_day"] for items, _ in schedules},
                    activities=[make_activity(item) for item in state["candidates"]["attraction"] + state["unresolved_spots"]],
                    unscheduled_items=pending, unresolved_spots=[make_activity(item) for item in state["unresolved_spots"]])
    if plan.get("itinerary"):
        planning["purchases"] = []
        plan["budget_items"] = []
    plan.update(itinerary=[item for items, _ in schedules for item in items],
                routes=[route for _, routes in schedules for route in routes])
    return plan
