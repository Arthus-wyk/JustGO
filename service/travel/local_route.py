"""自动攻略的市内交通方式选择，供排程、审核和求解器共用。"""

from math import isfinite


def choose_local_route(choices, departure, locked=None):
    """已取得各方式的耗时后，按这段实际出发时刻选交通方式。"""
    options = {choice[1]: choice for choice in choices}
    if locked or not choices:
        return options.get(locked)
    walk, transit, drive = (options.get(mode) for mode in ("WALK", "TRANSIT", "DRIVE"))
    if drive and (departure % 1440 >= 1320 or departure % 1440 < 300):
        return drive
    distance = walk[2].get("distance_meters") if walk else None
    if walk and (walk[0] <= 900 or (isinstance(distance, (int, float)) and distance <= 1200)):
        return walk
    if transit and transit[0] <= 2700 and (not drive or transit[0] <= min(drive[0] + 1200, 2 * drive[0])):
        return transit
    return drive or min(choices)


def route_for_departure(route, departure):
    if route.get("mode_locked") or route.get("source") != "高德地图":
        return route
    choices = []
    for mode, option in (route.get("route_options") or {}).items():
        if not isinstance(option, dict) or not option.get("success"):
            continue
        try:
            seconds = float(str(option.get("duration", "")).removesuffix("s"))
        except (ValueError, TypeError):
            continue
        if isfinite(seconds) and seconds > 0:
            choices.append((seconds, mode, option))
    selected = choose_local_route(choices, departure)
    if not selected:
        return route
    seconds, mode, option = selected
    result = {**route, "travel_mode": mode, "duration_minutes": (int(seconds) + 59) // 60,
              "distance_meters": option.get("distance_meters"), "legs": option.get("legs", []),
              "departure_minute": departure}
    result.pop("fare", None)
    if option.get("fare") is not None:
        result["fare"] = option["fare"]
    return result
