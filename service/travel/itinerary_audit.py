"""对已生成行程做确定性检查，不依赖模型主观判断。"""

from __future__ import annotations

from datetime import date
from typing import Any

from service.validation import time_minutes
from service.travel.opening_hours import visit_start


MEAL_WINDOWS = ((600, 780), (960, 1140))
AUTO_MEAL_WINDOWS = ((660, 810), (1020, 1170))
MEAL_GAP = 240


def is_xhs_auto(plan):
    return (plan.get("planning") or {}).get("generation_mode") == "xhs_auto"


def meal_types(plan):
    return {activity["id"]: activity.get("meal_type")
            for activity in (plan.get("planning") or {}).get("activities", [])}


def is_main_meal(item, types):
    return item.get("category") == "food" and types.get(item.get("reference_id")) != "dessert"


def _scheduled_minutes(item):
    value = time_minutes(item.get("time_of_day"))
    return value + item.get("day_offset", 0) * 1440 if value is not None else None


def audit_plan(plan: dict[str, Any]) -> dict[str, Any]:
    """检查天数、每日强度、餐饮空缺、预算和预订风险，并生成建议。"""
    itinerary = plan.get("itinerary") or []
    recommendations = plan.get("recommendations") or []
    budget_items = plan.get("budget_items") or []
    budget = number(plan.get("budget"))
    trip_days = date_span_days(plan.get("start_date"), plan.get("end_date"))

    issues: list[dict[str, Any]] = []
    suggestions: list[str] = []
    guide_results = []

    types = meal_types(plan)
    auto = is_xhs_auto(plan)
    windows = AUTO_MEAL_WINDOWS if auto else MEAL_WINDOWS
    meal_counts = {}
    for item in itinerary:
        if is_main_meal(item, types):
            day = item.get("day")
            meal_counts[day] = meal_counts.get(day, 0) + 1
    meals = []
    for item in itinerary:
        start = _scheduled_minutes(item)
        if not is_main_meal(item, types) or start is None:
            continue
        day = item.get("day")
        end = start if auto else start + number(item.get("duration_minutes"))
        if not any(begin <= start and end <= close for begin, close in windows):
            severity = "medium" if auto and meal_counts[day] > 2 else "high"
            rule = "须在 11:00–13:30 或 17:00–19:30 开餐。" if auto else "须完整安排在 10:00–13:00 或 16:00–19:00。"
            issues.append(issue("meal_window", severity, f"{item.get('title', '正餐')}{rule}", item.get("item_id")))
        if isinstance(day, int):
            meals.append((day * 1440 + start, item))
    meals.sort(key=lambda meal: meal[0])
    for (before, first), (after, second) in zip(meals, meals[1:]):
        if after - before < MEAL_GAP:
            day = first.get("day")
            severity = "medium" if auto and day == second.get("day") and meal_counts[day] > 2 else "high"
            issues.append(issue("meal_spacing", severity, f"{first.get('title', '正餐')}与{second.get('title', '正餐')}开餐须至少间隔 4 小时。",
                                [first.get("item_id"), second.get("item_id")]))

    for item in itinerary:
        start = time_minutes(item.get("time_of_day"))
        if item.get("day_offset", 0) or (start is not None and start + number(item.get("duration_minutes")) > 1440):
            issues.append(issue("schedule_overflow", "high", f"第 {item.get('day')} 天的{item.get('title', '活动')}超出当天，请调整日期或减少停留。", item.get("item_id")))

    if trip_days is not None:
        for item in itinerary:
            day = item.get("day")
            if not isinstance(day, int) or day < 1 or day > trip_days:
                issues.append(
                    issue(
                        "date_conflict",
                        "high",
                        f"行程项 {item.get('item_id')} 的 day={day} 超出旅行天数 {trip_days}。",
                        item.get("item_id"),
                    )
                )

    by_day: dict[int, list[dict[str, Any]]] = {}
    for item in itinerary:
        if isinstance(item.get("day"), int):
            by_day.setdefault(item["day"], []).append(item)

    for day, items in sorted(by_day.items()):
        ordered = sorted(
            items,
            key=lambda item: (
                _scheduled_minutes(item)
                if _scheduled_minutes(item) is not None
                else 1440
            ),
        )
        for item in items:
            start = _scheduled_minutes(item)
            if start is None:
                issues.append(
                    issue(
                        "missing_schedule_time",
                        "high",
                        f"第 {day} 天的行程项 {item.get('item_id')} 缺少明确的 HH:MM 开始时间。",
                        item.get("item_id"),
                    )
                )
            elif auto and trip_days and 1 <= day <= trip_days and item.get("category") in {"attraction", "food"}:
                visit_date = date.fromordinal(date.fromisoformat(plan["start_date"]).toordinal() + day - 1)
                if visit_start(item.get("place"), visit_date, start, number(item.get("duration_minutes"))) != start:
                    issues.append(issue("opening_hours", "high", f"{item.get('title')}的时间与高德营业时段冲突。", item.get("item_id")))
        for previous, current in zip(ordered, ordered[1:]):
            previous_start = _scheduled_minutes(previous)
            current_start = _scheduled_minutes(current)
            previous_duration = previous.get("duration_minutes")
            if (
                previous_start is not None
                and current_start is not None
                and isinstance(previous_duration, int)
                and current_start < previous_start + previous_duration
            ):
                issues.append(
                    issue(
                        "time_conflict",
                        "high",
                        f"第 {day} 天 {previous.get('title', '前一活动')} 与 {current.get('title', '后一活动')} 时间重叠。",
                        [previous.get("item_id"), current.get("item_id")],
                    )
                )
        local_items = [x for x in items if x.get("category") in {"attraction", "food", "other"}]
        local_ids = {x.get("item_id") for x in items}
        total_minutes = sum(number(item.get("duration_minutes")) for item in local_items) + sum(
            number(r.get("duration_minutes")) for r in plan.get("routes", []) if r.get("origin_item_id") in local_ids)
        if len(local_items) >= 5:
            issues.append(
                issue(
                    "pace_risk",
                    "medium",
                    f"第 {day} 天安排了 {len(local_items)} 个停留地点，可能过于紧凑。",
                    day,
                )
            )
        if total_minutes > 600 and not auto:
            issues.append(
                issue(
                    "pace_risk",
                    "high",
                    f"第 {day} 天活动时长约 {total_minutes} 分钟，建议减少或拆分。",
                    day,
                )
            )
        categories = {str(item.get("category", "")).lower() for item in items}
        if not any("food" in c or "餐" in c or "restaurant" in c for c in categories):
            issues.append(
                issue(
                    "meal_gap",
                    "low",
                    f"第 {day} 天没有明确餐饮安排。",
                    day,
                )
            )

    planning = plan.get("planning") or {}
    issues.extend(planning.get("generation_issues", []))
    if planning.get("needs_replan"):
        issues.append(issue("itinerary_outdated", "high", "旅行基础信息已变化，请重新查询候选并生成行程。", None))
    if planning.get("stage") in {"review", "confirmed"}:
        from service.travel.planning import budget_summary

        home_location = planning.get("home_location") or plan.get("departure_city")
        from service.travel.planning import selected_hotel_ids

        selected_hotel = next((x for x in planning.get("hotel_candidates") or [] if x.get("id") in selected_hotel_ids(planning)), None)
        missing_lodging = [x for x in itinerary if x.get("lodging_pending")]
        if missing_lodging:
            first_missing = next((x for x in missing_lodging if x.get("anchor_role") == "end"), missing_lodging[0])
            issues.append(issue("missing_hotel", "high", "尚未确定住宿，请在住宿卡片选择酒店。", first_missing["item_id"]))
        elif trip_days and trip_days > 1 and not selected_hotel and not any(
                x.get("category") == "hotel_anchor" for x in itinerary):
            issues.append(issue("missing_hotel", "high", "尚未确定住宿，请重新生成以添加住宿卡片。", None))
        unresolved_places = [x["id"] for x in planning.get("activities", [])
                             if x.get("choice") != "exclude" and x.get("category") != "hotel" and not x.get("place")]
        if planning.get("guide_auto") and unresolved_places:
            issues.append(issue("unresolved_places", "high", "、".join(activities["name"] for activities in planning.get("activities", []) if activities["id"] in unresolved_places) + "未找到有效位置，请补充地点线索后重新匹配。", unresolved_places))
        if auto and planning.get("unresolved_spots"):
            names = "、".join(item["name"] for item in planning["unresolved_spots"])
            issues.append(issue("unresolved_places", "medium", f"{names}待定位，可在审核时手动搜索并添加。", None))
        for day in range(1, (trip_days or 0) + 1):
            ordered = sorted(by_day.get(day, []), key=lambda x: _scheduled_minutes(x) if _scheduled_minutes(x) is not None else 1440)
            expected_start = "home_anchor" if day == 1 else "hotel_anchor"
            expected_end = "home_anchor" if day == trip_days else "hotel_anchor"
            if not ordered or ordered[0].get("category") != expected_start or ordered[0].get("anchor_role") != "start" or day == 1 and ordered[0].get("location") != home_location:
                issues.append(issue("missing_start_anchor", "high", f"第 {day} 天没有从指定的家或酒店出发。", day))
            if not ordered or ordered[-1].get("category") != expected_end or ordered[-1].get("anchor_role") != "end" or day == trip_days and ordered[-1].get("location") != home_location:
                issues.append(issue("missing_end_anchor", "high", f"第 {day} 天没有返回指定的家或酒店。", day))
            route_pairs = {(x.get("origin_item_id"), x.get("destination_item_id")): x for x in plan.get("routes") or []}
            for previous, current in zip(ordered, ordered[1:]):
                route = route_pairs.get((previous.get("item_id"), current.get("item_id")))
                if route is None:
                    issues.append(issue("missing_route", "high", f"第 {day} 天 {previous.get('title')} 至 {current.get('title')} 缺少路线。", [previous.get("item_id"), current.get("item_id")]))
                else:
                    if route.get("origin") != previous.get("arrival_location", previous.get("location")) or route.get("destination") != current.get("location"):
                        issues.append(issue("stale_route", "high", f"第 {day} 天 {previous.get('title')} 至 {current.get('title')} 的路线地点已变化，请重新计算。", [previous.get("item_id"), current.get("item_id")]))
                    previous_start = _scheduled_minutes(previous)
                    current_start = _scheduled_minutes(current)
                    travel_minutes = number(route.get("duration_minutes"))
                    buffers = previous.get("exit_buffer", 0) + current.get("entry_buffer", 0)
                    if previous_start is not None and current_start is not None and previous_start + number(previous.get("duration_minutes")) + travel_minutes + buffers > current_start:
                        issues.append(issue("transport_buffer", "high", f"第 {day} 天 {previous.get('title')} 至 {current.get('title')} 的交通缓冲不足。", [previous.get("item_id"), current.get("item_id")]))
        if planning.get("unplaced_activities") and (planning.get("generation") or {}).get("contract_version") != 3:
            missing = set(planning["unplaced_activities"])
            must_missing = any(x["id"] in missing and x.get("choice") == "must" for x in planning.get("activities", []))
            issues.append(issue("unplaced_activities", "high" if must_missing else "medium", "部分已选地点仍在未确定行程中，请查看原因或返回地点选择调整。", planning["unplaced_activities"]))
        guide_results = _check_guide_constraints(plan)
        for result in guide_results:
            if not result["satisfied"]:
                issues.append(issue("guide_constraint", "high" if result["hard"] else "medium", result["reason"], result["activity_ids"]))
        unresolved = [x["id"] for x in planning.get("activities") or []
                      if x.get("source") == "simulated_suggestion" and x.get("choice") != "exclude"]
        if unresolved:
            issues.append(issue("unresolved_activity", "high", "主题推荐尚不是具体地点，请选择具体地点或排除这些推荐后重新规划。", unresolved))
        if any(x.get("source") == "provisional_estimate" for x in plan.get("routes") or []):
            severity = "high" if planning.get("guide_auto") else "medium"
            issues.append(issue("route_estimate", severity, "地点间交通时间为临时估算，出行前请核对实时路线。", None))
        guided_budget = budget_summary(plan)
        for item in guided_budget["items"]:
            if item.get("selection_changed") and not auto:
                issues.append(issue("purchased_item_changed", "high", f"已购买的 {item['label']} 不在当前选择中，请确认改签或保留。", item["reference_id"]))
        if budget > 0 and guided_budget["remaining"] < 0:
            issues.append(issue("budget_overrun", "high", f"当前估算与已付金额合计 {guided_budget['estimated_total']}，超过预算 {budget}。", None))
        if guided_budget["has_unknown_ticket_costs"]:
            issues.append(issue("unknown_ticket_cost", "medium", "部分活动门票价格未知，预算可能继续增加。", None))
        if guided_budget.get("has_unknown_hotel_costs"):
            issues.append(issue("unknown_hotel_cost", "medium", "酒店每晚房价未知，未计入已知费用合计。", None))
        if guided_budget.get("has_unknown_food_costs"):
            issues.append(issue("unknown_food_cost", "medium", "部分饭店没有可用的人均消费，未计入已知费用合计。", None))
        if guided_budget.get("has_unknown_transport_costs"):
            issues.append(issue("unknown_transport_cost", "medium", "部分交通费用未知，未计入已知费用合计。", None))
        if guided_budget["has_possible_duplicates"]:
            issues.append(issue("budget_item_overlap", "medium", "聊天中添加的费用已计入预算，请核对是否与机酒、门票或每日预算重复。", None))

    itinerary_cost = sum(number(item.get("estimated_cost")) for item in itinerary)
    recommendation_cost = sum(
        number(item.get("estimated_cost")) for item in recommendations
    )
    budget_total = sum(number(item.get("amount")) for item in budget_items)
    tracked_min = max(itinerary_cost, budget_total)
    tracked_max = itinerary_cost + budget_total
    if planning.get("stage") in {"review", "confirmed"}:
        tracked_min = tracked_max = guided_budget["estimated_total"]
    elif budget and tracked_min > budget:
        issues.append(
            issue(
                "budget_overrun",
                "high",
                f"已跟踪费用至少 {tracked_min}，超过预算 {budget}。",
                None,
            )
        )
    elif budget and tracked_max > budget:
        issues.append(
            issue(
                "budget_risk",
                "medium",
                f"行程估算与预算项合计最多 {tracked_max}，可能超过预算 {budget}；请核对是否重复记账。",
                None,
            )
        )
    elif budget and (itinerary_cost + recommendation_cost) > budget:
        issues.append(
            issue(
                "budget_risk",
                "medium",
                f"行程和候选项估算合计 {itinerary_cost + recommendation_cost}，接近或超过预算 {budget}。",
                None,
            )
        )

    booking_items = [
        item
        for item in itinerary
        if item.get("booking_required") and not item.get("notes")
    ]
    if booking_items:
        issues.append(
            issue(
                "booking_risk",
                "medium",
                f"{len(booking_items)} 个需要预订的项目缺少预订备注。",
                [item.get("item_id") for item in booking_items],
            )
        )

    if not itinerary:
        suggestions.append("当前还没有日程项，可以先补齐每天的主线活动。")
    if issues:
        suggestions.append("优先处理 high 严重程度的问题，再调整 medium/low 项。")
    if any(item["type"] == "pace_risk" for item in issues):
        suggestions.append(
            "把高强度日程拆成上午、下午、晚上三段，并保留通勤和休息缓冲。"
        )
    if any(item["type"].startswith("budget") for item in issues):
        suggestions.append(
            "核对日程估算与预算项是否重复，并补齐酒店、交通、门票和餐饮费用。"
        )

    return {
        "success": True,
        "plan_id": plan.get("plan_id"),
        "status": "ok" if not issues else "needs_attention",
        "trip_days": trip_days,
        "metrics": {
            "itinerary_item_count": len(itinerary),
            "recommendation_count": len(recommendations),
            "budget_item_count": len(budget_items),
            "estimated_itinerary_cost": itinerary_cost,
            "estimated_recommendation_cost": recommendation_cost,
            "budget_item_total": budget_total,
            "tracked_cost_range": {"min": tracked_min, "max": tracked_max},
            "budget": budget,
        },
        "issues": issues,
        "budget": guided_budget if planning.get("stage") in {"review", "confirmed"} else None,
        "suggestions": suggestions,
        "guide_constraints": guide_results,
    }


def _check_guide_constraints(plan: dict) -> list[dict]:
    planning = plan.get("planning", {})
    activities = {x["id"]: x for x in planning.get("activities", [])}
    pending_ids = {x.get("reference_id") for x in planning.get("unscheduled_items", []) if x.get("manual_pending")}
    visits = {x.get("reference_id"): x for x in plan.get("itinerary", []) if x.get("category") in {"attraction", "food", "other"}}
    constraints = list(planning.get("guide_constraints", []))
    for activity in activities.values():
        for field, kind in (("day", "day"), ("time_window", "time_window")):
            if activity.get(field):
                constraints.append({"type": kind, field: activity[field], "activity_ids": [activity["id"]],
                                    "source": activity.get("note") or activity["name"], "hard": True})
    results = []
    for constraint in constraints:
        ids = constraint.get("activity_ids", [])
        active = [key for key in ids if key in activities and activities[key].get("choice") != "exclude" and key not in pending_ids]
        if ids and not active:
            continue
        kind = constraint["type"]
        scheduled = [visits.get(key) for key in active]
        satisfied = bool(scheduled) and all(x is not None for x in scheduled)
        if kind == "hotel_change":
            satisfied = False
        elif satisfied and kind == "day":
            satisfied = all(x["day"] + x.get("day_offset", 0) == constraint.get("day") for x in scheduled)
        elif satisfied and kind == "time_window":
            bounds = constraint.get("time_window", "").split("-")
            satisfied = len(bounds) == 2 and all(bounds[0] <= x["time_of_day"] <= bounds[1] for x in scheduled)
        elif satisfied and kind == "duration":
            satisfied = all(x.get("duration_minutes") == constraint.get("duration_minutes") for x in scheduled)
        elif satisfied and kind == "order":
            ordering = [(x["day"], _scheduled_minutes(x)) for x in scheduled]
            satisfied = ordering == sorted(ordering) and len(set(ordering)) == len(ordering)
        names = "、".join(activities[key]["name"] for key in active)
        label = {"day": "指定日期", "time_window": "指定时间段", "duration": "停留时长", "order": "先后顺序", "hotel_change": "更换住宿酒店"}.get(kind, kind)
        results.append({"type": kind, "activity_ids": active, "source": constraint.get("source", ""),
                        "satisfied": satisfied, "hard": constraint.get("hard", True), "verified": True,
                        "reason": f"{names or '攻略'}的{label}{'已满足' if satisfied else '未满足，请调整安排或修改要求'}"})
    return results


def issue(kind: str, severity: str, message: str, target: Any) -> dict[str, Any]:
    """统一问题结构，便于 API、前端和模型消费。"""
    return {
        "type": kind,
        "severity": severity,
        "message": message,
        "target": target,
    }


def date_span_days(start_value: Any, end_value: Any) -> int | None:
    """把 ISO 日期范围转换为包含首尾日期的旅行天数。"""
    try:
        start = date.fromisoformat(str(start_value))
        end = date.fromisoformat(str(end_value))
    except ValueError:
        return None
    return (end - start).days + 1


def number(value: Any) -> float:
    """安全转换金额或时长；无效值按 0 处理，避免审计中断。"""
    if isinstance(value, bool) or value is None:
        return 0
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0
