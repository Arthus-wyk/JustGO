from datetime import date
import json

import pytest

from agent.planning.implementations.routes import choose_local_route
from agent.planning.implementations.xhs_harvest import extract_candidates
from service.integrations import travel_amap
from service.travel.opening_hours import visit_start
from service.travel.xhs_schedule import spot_budget


@pytest.mark.parametrize("start,end,expected", [(540, 1200, 300), (900, 1200, 210),
                                                 (540, 650, 110), (700, 790, 0)])
def test_actual_window_reserves_only_covered_meals(start, end, expected):
    assert spot_budget("moderate", start, end) == expected


def test_opening_hours_only_enforce_unambiguous_rules():
    place = {"opentime_week": "周一闭馆；周二至周日 08:30-17:00，16:00停止入园"}
    assert visit_start(place, date(2026, 11, 23), 540, 60) is None
    assert visit_start(place, date(2026, 11, 24), 960, 30) == 960
    assert visit_start(place, date(2026, 11, 24), 961, 30) is None
    place["opentime_week"] = "旺季 08:30-17:00，节假日另行通知"
    assert visit_start(place, date(2026, 11, 23), 1100, 30) == 1100
    place["opentime_week"] = "周一闭馆，周二至周日 08:30-11:30；周二至周日 13:00-17:00"
    assert visit_start(place, date(2026, 11, 23), 540, 30) is None
    assert visit_start(place, date(2026, 11, 24), 720, 30) == 780
    place["opentime_week"] = "周一闭馆，周二至周日 08:30-11:30；13:00-17:00"
    assert visit_start(place, date(2026, 11, 23), 720, 30) is None
    assert visit_start(place, date(2026, 11, 24), 720, 30) == 780


def test_amap_v5_parameters_and_business(monkeypatch):
    calls = []
    def request(path, params):
        calls.append((path, params))
        return {"pois": []}
    monkeypatch.setattr(travel_amap, "request_amap", request)
    travel_amap.search_places({"keywords": "西湖", "city": "杭州", "offset": 5})
    travel_amap.search_places({"keywords": "美食", "location": "120,30", "radius": 3000})
    assert calls == [
        ("/v5/place/text", {"keywords": "西湖", "region": "杭州", "page_size": 5, "show_fields": "business,photos"}),
        ("/v5/place/around", {"keywords": "美食", "location": "120,30", "radius": 3000,
                             "show_fields": "business,photos"}),
    ]
    place = travel_amap.place_summary({"id": "B", "name": "西湖", "location": "120,30",
                                      "business": {"cost": "68", "rating": "4.8", "opentime_today": "08:00-17:00"},
                                      "photos": [{"url": "http://example.test/a"}, {"url": "https://example.test/b"}]})
    assert (place["cost_per_person"], place["rating"], place["opentime_today"], place["amap_photo_url"]) == (
        68, 4.8, "08:00-17:00", "https://example.test/b")


def test_forward_route_choice_and_lock():
    choices = [(960, "WALK", {"distance_meters": 1200}),
               (2400, "TRANSIT", {}), (1200, "DRIVE", {})]
    assert choose_local_route(choices, 21 * 60 + 59)[1] == "WALK"
    assert choose_local_route(choices, 22 * 60)[1] == "DRIVE"
    choices[0][2]["distance_meters"] = 1201
    assert choose_local_route(choices, 540)[1] == "TRANSIT"
    assert choose_local_route(choices, 540, "DRIVE")[1] == "DRIVE"


def test_review_reflow_and_solver_choose_drive_after_actual_departure_crosses_22():
    from service.travel.planning import schedule_review
    from service.travel.reorder import optimize_itinerary

    plan = _trip(1)
    plan["planning"].update(generation_mode="xhs_auto", day_departures={"1": "21:50"})
    origin = {"item_id": "a", "title": "景点", "category": "attraction", "day": 1,
              "duration_minutes": 10, "time_of_day": "21:50", "requested_time": "21:50"}
    end = {"item_id": "b", "title": "返回家中", "category": "home_anchor", "day": 1,
           "anchor_role": "end", "duration_minutes": 0, "time_of_day": "22:10"}
    route = {**_local_leg({**origin, "location": "A"}, {**end, "location": "B"}, 1319),
             "travel_mode": "WALK", "route_options": {
                 "WALK": {"success": True, "duration": "600s", "distance_meters": 800},
                 "DRIVE": {"success": True, "duration": "900s", "distance_meters": 1500},
             }}
    plan.update(itinerary=[origin, end], routes=[route])
    scheduled = schedule_review(plan)
    assert scheduled["routes"][0]["travel_mode"] == "DRIVE"
    assert scheduled["itinerary"][1]["time_of_day"] == "22:15"
    solved, message = optimize_itinerary(plan, lambda *_: route, preserve_order=True)
    assert solved is not None, message
    assert solved["routes"][0]["travel_mode"] == "DRIVE"
    assert solved["itinerary"][1]["time_of_day"] == "22:15"


def _entity(category, name, **fields):
    return {"note_index": 1, "category": category, "name": name,
            "summary": None, "area_hint": None, "cuisine_hint": None, "reservation_hint": None,
            "booking_required": None, "duration_minutes": None, **fields}


def test_extraction_is_strict_and_carries_source(monkeypatch):
    from service.xiaohongshu_models import TextResult
    from agent.planning.implementations import xhs_harvest
    monkeypatch.setattr(xhs_harvest, "_model_extract", lambda *_: {"places": [
        _entity("attraction", "西湖"),
        _entity("hotel", "湖畔酒店"),
        _entity("food", "湖畔餐厅"),
    ]})
    notes = [TextResult(title="攻略", text="游西湖、住湖畔酒店、吃湖畔餐厅",
                        note_url="https://www.xiaohongshu.com/explore/abc")]
    result = extract_candidates(notes)
    assert [item["category"] for item in result] == ["attraction", "hotel", "food"]
    assert result[0]["duration_minutes"] == 60
    assert result[1]["note_url"].endswith("/abc")
    monkeypatch.setattr(xhs_harvest, "_model_extract", lambda *_: {"places": [
        _entity("food", "湖畔餐厅", cost=100),
    ]})
    with pytest.raises(ValueError):
        extract_candidates(notes)


def _trip(days=3, kind="train", arrive="11:00", depart="19:00"):
    from service.travel import planning
    plan = planning.build_candidates(planning.create_draft(
        {"destination": "杭州", "departure_city": "上海", "start_date": "2026-11-27",
         "trip_days": days, "travelers": 2, "budget": 2000}, "pre-meal"))
    choices = {direction: next(item["id"] for item in plan["planning"]["transport_candidates"]
                               if item["direction"] == direction and item["kind"] == kind)
               for direction in ("outbound", "return")}
    return planning.select_candidates(plan, {**choices, "arrive_time": arrive, "depart_time": depart})


def _poi(poi_id, name, lon, category, **business):
    return {"id": poi_id, "name": name, "location": f"{lon},30", "pname": "浙江省", "cityname": "杭州市",
            "adname": "西湖区", "citycode": "0571", "adcode": "330106", "address": name, "type": category,
            "business": business, "photos": [{"url": "https://example.test/fallback.jpg"}]}


def _candidate(poi, duration=60):
    return {"poi_id": poi["id"], "place": travel_amap.place_summary(poi), "duration_minutes": duration}


def _local_leg(origin, destination, departure):
    return {"origin_item_id": origin["item_id"], "destination_item_id": destination["item_id"],
            "origin": origin.get("arrival_location", origin["location"]), "destination": destination["location"],
            "source": "高德地图", "duration_minutes": 10, "departure_minute": departure}


def test_restaurant_branches_keep_poi_identity_and_choose_nearest_with_anchor(monkeypatch):
    from agent.planning.implementations import xhs_places
    first = _poi("F1", "张记（城西店）", 120.1, "餐饮服务", cost="88")
    second = _poi("F2", "张记（城东店）", 120.2, "餐饮服务", cost="82")
    outside = {**_poi("F3", "张记（外市店）", 120.202, "餐饮服务"), "cityname": "绍兴市", "adname": "越城区"}
    monkeypatch.setattr(xhs_places, "search_places", lambda _: [first, second, outside])
    monkeypatch.setattr(xhs_places.xhs_candidates, "upsert_candidate", lambda *_args, **_kwargs: True)
    writes = []
    monkeypatch.setattr(xhs_places.poi_cache, "write_poi_cache", lambda *args, **_: writes.append(args))
    entities = [{"category": "food", "name": "张记", "note_url": "https://example.test/origin"}]
    cold, _ = xhs_places.locate_batch("杭州", 1, entities)
    assert list(cold["food"]) == ["F1", "F2"]
    nearby, _ = xhs_places.locate_batch("杭州", 1, entities, anchor=(120.201, 30))
    assert list(nearby["food"]) == ["F2"]
    assert writes[-1] == ("photo", "F2", "https://example.test/fallback.jpg")


def test_no_meal_timetable_keeps_luggage_order_budget_and_single_long_visit():
    from service.travel.itinerary_audit import audit_plan
    from service.travel.planning import _start_minutes, move_activity
    from service.travel.xhs_schedule import build_no_meal_plan

    plan = _trip(4)
    near = _candidate(_poi("H1", "城中酒店", 120.1, "住宿服务"))
    far = _candidate(_poi("H2", "远郊酒店", 120.5, "住宿服务"))
    long = _candidate(_poi("A1", "主题乐园", 120.1, "风景名胜"), 420)
    short = _candidate(_poi("A2", "远郊公园", 120.5, "风景名胜"), 15)
    closed = _candidate(_poi("A3", "修缮馆", 120.5, "风景名胜", opentime_week="每日闭馆"), 30)
    final = _candidate(_poi("A4", "科技馆", 120.5, "风景名胜"), 480)
    candidates = [long, short, closed, final]
    plan["planning"].update(selected_hotel=["hotel-H1", "hotel-H2"], hotel_candidates=[
        {"id": "hotel-H1", "name": "城中酒店", "nights": 1, "estimated_total": 120, "price_source": "amap"},
        {"id": "hotel-H2", "name": "远郊酒店", "nights": 2, "estimated_total": 300, "price_source": "amap"},
    ])
    result = build_no_meal_plan({"plan": plan, "payload": {"pace": "moderate"}, "trip_days": 4,
        "stays": [near, far, far], "stations": {"outbound": {"location": "杭州站", "confirmed": True},
                                              "return": {"location": "杭州站", "confirmed": True}},
        "spot_groups": [[long], [short, closed], [], [final]],
        "unresolved_spots": [], "candidates": {"attraction": candidates}}, _local_leg)
    result["planning"]["stage"] = "review"
    by_day = [[item for item in result["itinerary"] if item["day"] == day] for day in range(1, 5)]
    assert [item["category"] for item in by_day[0]] == [
        "home_anchor", "intercity_transport", "hotel_arrival", "attraction", "hotel_anchor"]
    assert by_day[0][2]["time_of_day"] == "11:25"
    assert [item["reference_id"] for item in by_day[1][:2]] == ["hotel-H1", "hotel-H2"]
    assert by_day[3][-3]["anchor_role"] == "checkout"
    assert _start_minutes(by_day[3][-3]) + by_day[3][-3]["duration_minutes"] + 10 <= 18 * 60
    assert {"time_conflict", "transport_buffer", "opening_hours"}.isdisjoint(
        issue["type"] for issue in audit_plan(result)["issues"])
    [pending] = result["planning"]["unscheduled_items"]
    assert pending["pending_source"] == "auto_closed"
    moved = move_activity(result, pending["item_id"], 2)
    assert not moved["planning"]["unscheduled_items"]
    assert any(item["item_id"] == pending["item_id"] and item["day"] == 2 for item in moved["itinerary"])


@pytest.mark.parametrize("kind,buffer", [("train", 60), ("flight", 120)])
def test_early_return_can_leave_hotel_before_nine(kind, buffer):
    from service.travel.planning import _start_minutes
    from service.travel.xhs_schedule import build_no_meal_plan

    plan = _trip(2, kind=kind, depart="08:00")
    candidate = _candidate(_poi("A1", "公园", 120.1, "风景名胜"))
    station = {"location": "杭州枢纽", "confirmed": True}
    result = build_no_meal_plan({"plan": plan, "payload": {"pace": "moderate"}, "trip_days": 2,
        "stays": [_candidate(_poi("H1", "酒店", 120.1, "住宿服务"))],
        "stations": {"outbound": station, "return": station}, "spot_groups": [[candidate], []],
        "unresolved_spots": [], "candidates": {"attraction": [candidate]}}, _local_leg)
    hotel, train, _ = [item for item in result["itinerary"] if item["day"] == 2]
    assert hotel["anchor_role"] == "start"
    assert _start_minutes(train) - _start_minutes(hotel) == buffer + 10


def test_warm_cache_avoids_xhs_but_cold_cookie_error_is_replayed(monkeypatch):
    from agent.planning.implementations.xhs_harvest import harvest
    from agent.planning.implementations import xhs_places
    from evals.player import CassettePlayer
    from evals.recorder import CassetteRecorder
    from service.integrations.xiaohongshu import XHSCookieExpiredError
    from service.utils.replay_hooks import activate_replay_hooks

    plan = _trip(1)
    state = {"plan": plan, "trip_days": 1}
    spot = _candidate(_poi("A1", "公园", 120.1, "风景名胜"))
    monkeypatch.setattr(xhs_places, "load_pool", lambda kind, *_: [spot] if kind == "attraction" else [])

    def cookie_failure():
        raise XHSCookieExpiredError("测试 Cookie 风控")

    recorder = CassetteRecorder()
    with pytest.raises(XHSCookieExpiredError):
        recorder.handle_xhs("search", ["杭州 1天旅游攻略", 1, 0], cookie_failure)
    player = CassettePlayer({"interactions": {"xhs": recorder.xhs}})
    with activate_replay_hooks(xhs=player):
        assert harvest(state)["xhs_status"] == "cached"
        with pytest.raises(XHSCookieExpiredError, match="Cookie"):
            harvest({**state, "refresh_harvest": True})


def test_unusable_warm_pool_retries_harvest_once_after_actual_route(monkeypatch):
    from agent.planning.implementations import xhs_lodging
    from agent.planning.runtime import xhs_graph

    station = {"location": "杭州站", "confirmed": True}
    closed = _candidate(_poi("A1", "上午展馆", 120.1, "风景名胜", opentime_today="09:00-12:00"), 40)
    available = _candidate(_poi("A2", "全天公园", 120.2, "风景名胜"), 60)
    handlers = {
        "xhs_harvest": lambda state: {"cache_hit": not state.get("refresh_harvest"), "refresh_harvest": False},
        "xhs_locate_places": lambda state: {"candidates": {"attraction": [closed if state["cache_hit"] else available]},
                                            "unresolved_spots": []},
        "xhs_cluster_and_order": lambda state: {"spot_groups": [state["candidates"]["attraction"]]},
        "xhs_select_hotels": lambda state: {"stays": [], "stations": {"outbound": station, "return": station}},
        "xhs_pre_meal_route_audit": xhs_lodging.pre_meal_audit,
    }
    monkeypatch.setattr(xhs_graph, "XHS_GRAPH", xhs_graph.build_xhs_graph(handlers))
    monkeypatch.setattr(xhs_lodging, "_resolve_route",
                        lambda _seed, a, b, _action, *, departure: _local_leg(a, b, departure))
    checkpoint_next = []
    outcome = xhs_graph.run_xhs_generation(_trip(1), {"pace": "moderate"},
        progress=lambda stage, state: checkpoint_next.append(xhs_graph.next_xhs_stage(stage, state)),
        stop_after="xhs_pre_meal_route_audit")
    assert outcome["trace"].count("xhs_harvest") == 2
    assert "xhs_harvest" in checkpoint_next
    assert [item["title"] for item in outcome["plan"]["itinerary"] if item["category"] == "attraction"] == ["全天公园"]


def test_hotel_fallback_and_multi_hotel_change_require_net_gain(monkeypatch):
    from agent.planning.implementations import xhs_lodging
    from service.integrations.xiaohongshu import XHSCookieExpiredError

    near = _poi("H1", "城中酒店", 120.1, "住宿服务", cost="200", rating="4.8")
    far = _poi("H2", "远郊酒店", 120.6, "住宿服务", cost="300", rating="4.7")
    station = _poi("T1", "杭州站", 120.11, "火车站")
    spots = [_candidate(_poi("A1", "城中景点", 120.11, "风景名胜")),
             _candidate(_poi("A2", "远郊景点", 120.61, "风景名胜"))]
    calls = []

    def notes(*_args, **_kwargs):
        raise XHSCookieExpiredError("住宿风控")
        yield

    def city_search(_, query, *, kind, location=None):
        calls.append((query, location))
        poi = station if kind == "train" else near if location.startswith("120.11") else far
        return [(poi, travel_amap.place_summary(poi))]

    monkeypatch.setattr(xhs_lodging, "iter_xhs_notes", notes)
    monkeypatch.setattr(xhs_lodging, "search_city", city_search)
    monkeypatch.setattr(xhs_lodging, "save_match", lambda *a: _candidate(a[3]))
    result = xhs_lodging.select_hotels({"plan": _trip(3), "trip_days": 3,
        "payload": {"hotel_strategy": "multi"}, "spot_groups": [[spots[0]], [spots[1]], []],
        "candidates": {"attraction": spots, "hotel": []}})
    assert result["xhs_status"] == "hotel_fallback"
    assert "已改用高德" in result["generation_warnings"][0]["message"]
    assert result["plan"]["planning"]["selected_hotel"] == ["hotel-H1", "hotel-H2"]
    assert [(item["nights"], item["estimated_total"]) for item in result["plan"]["planning"]["hotel_candidates"]] == [
        (1, 200), (1, 300)]
    assert len([location for _, location in calls if location]) == 2


def test_final_audit_rolls_back_meal_that_conflicts_with_return():
    from agent.planning.implementations.xhs_lodging import final_audit
    from service.travel.xhs_schedule import build_no_meal_plan

    plan = _trip(1, depart="16:00")
    spot = _candidate(_poi("A1", "公园", 120.1, "风景名胜"), 60)
    station = {"location": "杭州站", "confirmed": True}
    baseline = build_no_meal_plan({"plan": plan, "payload": {"pace": "moderate"}, "trip_days": 1,
        "stays": [], "stations": {"outbound": station, "return": station},
        "spot_groups": [[spot]], "unresolved_spots": [], "candidates": {"attraction": [spot]}}, _local_leg)
    baseline["planning"]["stage"] = "review"
    current = {**baseline, "itinerary": list(baseline["itinerary"])}
    at = next(i for i, item in enumerate(current["itinerary"]) if item["category"] == "attraction")
    meal = {**current["itinerary"][at], "item_id": "meal", "title": "晚到的午餐", "category": "food",
            "time_of_day": "13:10", "duration_minutes": 120}
    current["itinerary"].insert(at + 1, meal)
    current["routes"] = [_local_leg(a, b, 0) for a, b in zip(current["itinerary"], current["itinerary"][1:])]
    result = final_audit({"plan": current, "trip_days": 1,
                         "pre_meal_timetable": {"itinerary": baseline["itinerary"], "routes": baseline["routes"]}})
    assert [item["item_id"] for item in result["plan"]["itinerary"]] == [item["item_id"] for item in baseline["itinerary"]]
    assert any(issue["type"] == "dining_self_arranged" for issue in result["audit"]["issues"])


def test_auto_meal_audit_confirmation_and_three_meal_optimizer():
    from agent.planning.implementations.schedule import audit_agent
    from service.travel.itinerary_audit import audit_plan
    from service.travel.reorder import optimize_itinerary

    def meal(index, at):
        return {"item_id": str(index), "title": f"餐厅{index}", "category": "food",
                "duration_minutes": 60, "day": 1, "time_of_day": at}
    plan = _trip(1)
    plan["planning"].update(generation_mode="xhs_auto", activities=[])
    plan["itinerary"] = [meal(1, "13:10"), meal(2, "17:10")]
    assert not any(issue["type"].startswith("meal_") for issue in audit_plan(plan)["issues"])
    assert audit_agent({"action": "confirm", "plan": plan, "trace": []})["plan"]["planning"]["stage"] == "confirmed"
    plan["itinerary"] = [meal(1, "11:05"), meal(2, "15:30"), meal(3, "20:00")]
    result, message = optimize_itinerary(plan, lambda a, b: {"source": "same_place", "duration_minutes": 0})
    assert result is not None, message
    assert not any(issue["type"].startswith("meal_") and issue["severity"] == "high"
                   for issue in audit_plan(result)["issues"])


def test_cold_graph_records_and_replays_dining_from_pre_meal_and_anchor_checkpoints(monkeypatch):
    from agent.planning.runtime.xhs_graph import run_xhs_generation
    from evals.player import CassettePlayer
    from evals.recorder import CassetteRecorder
    from service.integrations import xiaohongshu
    from service.storage import xhs_candidates
    from service.utils import model_client
    from service.utils.replay_hooks import activate_replay_hooks
    from contextlib import nullcontext

    class Xhs:
        def search_notes(self, **_):
            # 首条正文为空，第二条重复，第 16 篇有效笔记不得进入详情。
            return {"data": {"items": [{"model_type": "note", "id": str(i)}
                                       for i in [0, 1, 1, *range(2, 18)]]}}

        def get_note_detail(self, note_id, _):
            desc = "攻略正文" if note_id != "0" else ""
            return {"data": {"items": [{"note_card": {"desc": desc}}]}}

    def amap(path, params, *_args, **_kwargs):
        if path == "/v5/place/text":
            keyword = params["keywords"]
            return {"pois": {
                "杭州站": [_poi("T1", "杭州站", 120.1, "交通设施服务;火车站")],
                "西湖": [_poi("A1", "西湖", 120.11, "风景名胜", rating="4.8", opentime_today="09:00-20:00")],
                "湖畔酒店": [_poi("H1", "湖畔酒店", 120.12, "住宿服务", cost="300")],
                "湖畔餐厅": [_poi("F1", "湖畔餐厅（西湖店）", 120.12, "餐饮服务", cost="80"),
                         _poi("F2", "湖畔餐厅（西溪店）", 120.2, "餐饮服务", cost="90")],
            }[keyword]}
        if path == "/v3/geocode/geo":
            return {"geocodes": [{"location": "121,31", "citycode": "021"}]}
        if path == "/v3/geocode/regeo":
            return {"regeocode": {"addressComponent": {"citycode": "0571"}}}
        if path.startswith("/v5/direction/"):
            mode = path.rsplit("/", 1)[1]
            key = "transits" if mode == "integrated" else "paths"
            return {"route": {key: [{"distance": "1000", "cost": {"duration": "600"}}]}}
        pytest.fail(f"未预期的高德路径：{path}")

    async def model(_self, **_):
        return model_client.response_chunk({"content": json.dumps({"places": [
            _entity("attraction", "西湖", duration_minutes=420),
            _entity("hotel", "湖畔酒店"),
            _entity("food", "湖畔餐厅"),
        ]}, ensure_ascii=False)})

    monkeypatch.setattr(xhs_candidates, "list_candidates", lambda *_args, **_kwargs: [])
    persisted = []
    monkeypatch.setattr(xhs_candidates, "upsert_candidate", lambda *a, **kw: persisted.append((a, kw)) or True)
    monkeypatch.setattr(xiaohongshu, "get_xhs_client", lambda: nullcontext(Xhs()))
    monkeypatch.setattr(xiaohongshu, "get_note_detail_ssr", lambda *_: None)
    monkeypatch.setattr(travel_amap, "_request_amap_live", amap)
    monkeypatch.setattr(model_client.OpenAICompatibleClient, "_live_chat", model)
    monkeypatch.setattr("agent.planning.implementations.xhs_harvest.create_model_client",
                        lambda: model_client.OpenAICompatibleClient("http://replay.local", "test"))
    recorder = CassetteRecorder()
    plan, payload = _trip(2), {"pace": "moderate", "hotel_strategy": "single"}
    stop = "xhs_pre_meal_route_audit"
    checkpoints = {}
    with activate_replay_hooks(xhs=recorder, llm=recorder, amap=recorder, deterministic=True):
        recorded = run_xhs_generation(plan, payload, progress=lambda *_: None, stop_after=stop)
        completed = run_xhs_generation(
            plan, payload, progress=lambda stage, state: checkpoints.update({stage: state}),
            resume={**recorded, "resume_stage": "xhs_select_dining_anchors"})
    assert len([event for event in recorder.xhs if event["method"] == "detail"]) == 16
    assert [args[2]["id"] for args, _ in persisted] == ["A1", "H1", "F1", "F2"]
    assert persisted[0][0][2]["business"]["rating"] == "4.8"
    assert recorded["plan"]["planning"]["selected_hotel"] == ["hotel-H1"]
    assert [candidate["poi_id"] for candidate in recorded["candidates"]["food"]] == ["F1", "F2"]
    assert recorded["trace"][-1] == stop
    assert completed["trace"][-3:] == ["xhs_select_dining_anchors", "xhs_mount_dining", "xhs_final_audit"]
    assert [item["place"]["place_id"] for item in completed["plan"]["itinerary"] if item["category"] == "food"] == ["F1"]
    json.dumps(recorded, ensure_ascii=False)

    def live(*_args, **_kwargs):
        pytest.fail("离线回放不应触发真实调用")

    monkeypatch.setattr(xiaohongshu, "get_xhs_client", live)
    monkeypatch.setattr(travel_amap, "_request_amap_live", live)
    monkeypatch.setattr(model_client.OpenAICompatibleClient, "_live_chat", live)
    player = CassettePlayer({"interactions": {"xhs": recorder.xhs, "llm": recorder.llm, "amap": recorder.amap}})
    with activate_replay_hooks(xhs=player, llm=player, amap=player, deterministic=True):
        replayed = run_xhs_generation(plan, payload, progress=lambda *_: None, stop_after=stop)
        # 模拟接手已落盘的锚点检查点，从抓餐节点继续，不重跑首轮或锚点选择。
        resumed_events = []
        resumed = run_xhs_generation(plan, payload,
            progress=lambda stage, _state: resumed_events.append(stage),
            resume={**checkpoints["xhs_select_dining_anchors"], "resume_stage": "xhs_mount_dining"})
    assert replayed["plan"] == recorded["plan"]
    assert resumed_events == ["xhs_mount_dining", "xhs_final_audit"]
    assert resumed["plan"] == completed["plan"]


def test_pre_meal_prunes_over_capacity_and_closed_spots_without_route_calls():
    from service.travel.xhs_schedule import build_no_meal_plan

    plan = _trip(3)
    hotel = _candidate(_poi("H1", "城中酒店", 120.1, "住宿服务"))
    station = {"location": "杭州站", "confirmed": True}
    # 每天 3 个 100 分钟景点已达 moderate 上限（300 分钟），再加 12 个被拒景点与 1 个闭馆景点。
    filled = [[_candidate(_poi(f"D{d}S{i}", f"景点{d}-{i}", 120.1 + 0.01 * i, "风景名胜"), 100)
               for i in range(3)] for d in range(3)]
    extras = [_candidate(_poi(f"EX{i}", f"多余景点{i}", 120.2 + 0.01 * i, "风景名胜"), 60) for i in range(12)]
    closed = _candidate(_poi("CL1", "全天闭馆", 120.3, "风景名胜", opentime_week="每日闭馆"), 30)
    groups = [filled[0] + extras[:4], filled[1] + extras[4:8] + [closed], filled[2] + extras[8:]]

    called_pairs = []

    def counting_resolve(origin, destination, departure):
        called_pairs.append((origin["item_id"], destination["item_id"]))
        return _local_leg(origin, destination, departure)

    result = build_no_meal_plan({
        "plan": plan,
        "payload": {"pace": "moderate"},
        "trip_days": 3,
        "stays": [hotel, hotel],
        "stations": {"outbound": station, "return": station},
        "spot_groups": groups,
        "unresolved_spots": [],
        "candidates": {"attraction": [s for g in groups for s in g]},
    }, counting_resolve)

    # 被拒的多余景点与闭馆景点不应触发任何高德路线查询。
    extra_ids = {f"xhs-EX{i}" for i in range(12)} | {"xhs-CL1"}
    assert not any(origin in extra_ids or dest in extra_ids for origin, dest in called_pairs)
    pending_ids = {item["item_id"] for item in result["planning"]["unscheduled_items"]}
    assert extra_ids <= pending_ids
