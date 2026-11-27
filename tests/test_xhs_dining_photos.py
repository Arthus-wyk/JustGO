"""阶段 3 的排餐时间轴、图片下载与队列验收。"""

from contextlib import nullcontext
from datetime import date
from threading import Event, Thread
from uuid import uuid4

import pytest

from agent.planning.implementations import xhs_dining
from service.integrations import xhs_images
from service.travel.planning import _item
from test_xhs_candidate_storage import isolated_db
from test_xhs_pre_meal import _candidate, _local_leg, _poi, _trip


def _dining_state():
    plan = _trip(1)
    plan["planning"].update(generation_mode="xhs_auto", activities=[], generation_issues=[], generation_warnings=[])
    items = [_item(1, "a", 600, "早上景点", "西湖", "attraction", 65),
             _item(1, "b", 930, "下午景点", "灵隐寺", "attraction", 60),
             _item(1, "c", 1020, "傍晚景点", "河坊街", "attraction", 90)]
    for index, item in enumerate(items):
        item["place"] = _candidate(_poi(f"A{index}", item["title"], 120.10 + index / 100, "风景名胜"))["place"]
    plan.update(itinerary=items, routes=[_local_leg(a, b, 0) for a, b in zip(items, items[1:])])
    return {"plan": plan, "trip_days": 1, "candidates": {"food": []}}


def test_lunch_reflow_reselects_dinner_anchor():
    state = _dining_state()
    items = state["plan"]["itinerary"]
    assert xhs_dining.find_anchor(items, "dinner") == items[2]["item_id"]
    items[1]["time_of_day"] = "17:10"
    items[2]["time_of_day"] = "18:50"
    assert xhs_dining.find_anchor(items, "dinner") == items[1]["item_id"]


def _restaurant(poi="F1", name="杭州菜", lon=120.101, **business):
    """构造与景点同城、距离可控的高德正餐候选。"""
    return _candidate(_poi(poi, name, lon, "餐饮服务;中餐厅", **business))


def _routes(monkeypatch, duration=lambda *_: 10):
    """提供可追踪、无需联网的路线服务替身。"""
    def route(_seed, origin, destination, _action, *, departure):
        return {**_local_leg(origin, destination, departure),
                "travel_mode": "WALK", "duration_minutes": duration(origin, destination)}
    monkeypatch.setattr(xhs_dining, "_resolve_route", route)


def test_cached_lunch_reflows_afternoon_before_dinner_and_keeps_per_person_cost(monkeypatch):
    from service.travel.itinerary_audit import audit_plan
    from service.travel.planning import budget_summary

    state = _dining_state()
    plan = state["plan"]
    # 午餐后有一段较长接驳，使原来的近饭点景点不再合适，晚餐应改到更早的景点后。
    def duration(a, b):
        if a["title"] == "早上景点" and b["category"] == "food":
            return 0
        if a["title"] == "杭州午餐" and b["title"] == "下午景点":
            return 245
        return 10
    _routes(monkeypatch, duration)
    state["candidates"]["food"] = [_restaurant("closed", "已关门餐厅", 120.1002, opentime_week="每天不营业"),
                                   _restaurant(name="杭州午餐", cost="80"),
                                   _restaurant("F2", "杭州晚餐", 120.111, cost="100"),
                                   _restaurant("far", "城外餐厅", 120.2, cost="200")]
    monkeypatch.setattr(xhs_dining, "iter_xhs_notes", lambda *_a, **_kw: pytest.fail("同城池命中不应请求小红书"))
    state.update(xhs_dining.select_dining_anchors(state))
    outcome = xhs_dining.mount_dining(state)["plan"]
    assert [item["title"] for item in outcome["itinerary"]] == [
        "早上景点", "杭州午餐", "下午景点", "杭州晚餐", "傍晚景点",
    ]
    assert outcome["itinerary"][1]["time_of_day"] == "11:05"
    assert plan["itinerary"][1]["time_of_day"] == "15:30"
    assert {item["label"]: item["estimate"] for item in budget_summary(outcome)["items"] if item["category"] == "food"} == {
        "杭州午餐": 160, "杭州晚餐": 200,
    }
    assert not any(issue["type"] in {"meal_window", "meal_spacing"} for issue in audit_plan(outcome)["issues"])


def test_meal_can_end_after_lunch_window_but_cannot_delay_return_buffer(monkeypatch):
    state = _dining_state()
    anchor = state["plan"]["itinerary"][0]
    anchor["time_of_day"], anchor["duration_minutes"] = "12:00", 60
    selected = _restaurant(cost="88")
    _routes(monkeypatch)
    station = _item(1, "return", 960, "返程车次", "杭州站", "intercity_transport", 90, entry_buffer=60)
    [_, after, returning], _, _ = xhs_dining._try_meal([anchor, station], [], 0, "lunch", selected, date(2026, 11, 27), {})
    assert after["time_of_day"] == "13:10"
    assert after["duration_minutes"] == 60
    assert returning["time_of_day"] == "16:00"
    station["time_of_day"] = "15:15"
    assert xhs_dining._try_meal([anchor, station], [], 0, "lunch", selected, date(2026, 11, 27), {}) is None
    assert station["time_of_day"] == "15:15"


def test_zero_dining_cost_is_known(monkeypatch):
    from service.travel.planning import budget_summary

    state = _dining_state()
    state["plan"]["itinerary"] = state["plan"]["itinerary"][:1]
    state["plan"]["routes"] = []
    state["candidates"]["food"] = [_restaurant(cost="0")]
    state.update(xhs_dining.select_dining_anchors(state))
    _routes(monkeypatch)
    plan = xhs_dining.mount_dining(state)["plan"]
    budget = budget_summary(plan)
    [meal] = [item for item in budget["items"] if item["category"] == "food"]
    assert (meal["estimate"], meal["source"], meal["cost_unknown"]) == (0, "高德地图", False)
    assert budget["has_unknown_food_costs"] is False


@pytest.mark.parametrize("when", ["14:01", "09:59"])
def test_lunch_rejects_outside_anchor_range_and_travel(when):
    state = _dining_state()
    spot = state["plan"]["itinerary"][0]
    spot.update(time_of_day=when, duration_minutes=0)
    assert xhs_dining.find_anchor([spot], "lunch") is None
    spot["time_of_day"] = "12:00"
    inbound = _item(1, "outbound", 720, "去程飞机", "上海", "intercity_transport", 90, exit_buffer=30)
    assert xhs_dining.find_anchor([inbound, spot], "lunch") is None


def test_single_page_fetch_stops_at_first_usable_detail(monkeypatch):
    from service.integrations import xiaohongshu
    from evals.recorder import CassetteRecorder
    from evals.player import CassettePlayer
    from service.utils.replay_hooks import activate_replay_hooks

    class Client:
        def search_notes(self, **params):
            assert (params["keyword"], params["page"]) == ("早上景点 附近美食", 1)
            return {"data": {"items": [{"model_type": "note", "id": str(i)} for i in range(1, 21)]}}

        def get_note_detail(self, note_id, _token):
            return {"data": {"items": [{"note_card": {"desc": f"正文{note_id}"}}]}}

    state = _dining_state()
    state["plan"]["itinerary"] = state["plan"]["itinerary"][:1]
    state["plan"]["routes"] = []
    state.update(xhs_dining.select_dining_anchors(state))
    _routes(monkeypatch)
    monkeypatch.setattr(xiaohongshu, "get_xhs_client", lambda: nullcontext(Client()))
    monkeypatch.setattr(xhs_dining, "extract_candidates",
                        lambda notes, **_: [{"category": "food", "name": notes[0].text}])

    def locate(_city, _days, entities, *, anchor):
        assert anchor == (120.1, 30.0)
        restaurant = _restaurant()
        return {"food": ({"F1": restaurant} if entities[0]["name"] == "正文2" else {})}, []

    monkeypatch.setattr(xhs_dining, "locate_batch", locate)
    recorder = CassetteRecorder()
    with activate_replay_hooks(xhs=recorder):
        first = xhs_dining.mount_dining(state)
    assert [e["method"] for e in recorder.xhs] == ["search", "detail", "detail"]
    monkeypatch.setattr(xiaohongshu, "get_xhs_client", lambda: pytest.fail("回放不应构造小红书客户端"))
    with activate_replay_hooks(xhs=CassettePlayer({"interactions": {"xhs": recorder.xhs}})):
        assert xhs_dining.mount_dining(state) == first


def test_cookie_error_uses_amap_and_warns_without_retrying_xhs(monkeypatch):
    from service.integrations.xiaohongshu import XHSCookieExpiredError

    state = _dining_state()
    state.update(xhs_dining.select_dining_anchors(state))
    _routes(monkeypatch)
    searches = []

    def expired(query, **_):
        searches.append(query)
        raise XHSCookieExpiredError("测试风控")
        yield

    calls = []
    def around(city, query, *, kind, location):
        calls.append((city, query, kind, location))
        raw = _poi(f"F{len(calls)}", f"正餐{len(calls)}", float(location.split(",")[0]), "餐饮服务")
        return [(raw, _candidate(raw)["place"])]

    monkeypatch.setattr(xhs_dining, "iter_xhs_notes", expired)
    monkeypatch.setattr(xhs_dining, "search_city", around)
    monkeypatch.setattr(xhs_dining, "save_match", lambda _city, _days, _category, raw, _place: _candidate(raw))
    outcome = xhs_dining.mount_dining(state)
    assert len(searches) == 1
    assert len(calls) == 2
    assert all(value[:3] == ("杭州", "餐厅", "food") for value in calls)
    assert outcome["xhs_status"] == "dining_fallback"
    assert "风控" in outcome["plan"]["planning"]["generation_warnings"][0]
    assert len([item for item in outcome["plan"]["itinerary"] if item["category"] == "food"]) == 2


def test_photo_cache_rejects_untrusted_host_and_never_follows_redirect(tmp_path, monkeypatch):
    import httpx

    requested = []
    def respond(request):
        requested.append(str(request.url))
        return httpx.Response(302, headers={"location": "https://example.test/other.png"})

    monkeypatch.setattr(xhs_images, "CACHE_DIR", tmp_path)
    with pytest.raises(ValueError):
        xhs_images.download_image("https://xhscdn.com.example.test/test.png")
    with pytest.raises(xhs_images.ImageDownloadError):
        xhs_images.download_image("https://cdn.xhscdn.com/p.png", transport=httpx.MockTransport(respond))
    assert requested == ["https://cdn.xhscdn.com/p.png"]


def test_photo_stream_enforces_size_and_binary_type(monkeypatch):
    import httpx

    url = "https://cdn.xhscdn.com/p.png"
    monkeypatch.setattr(xhs_images, "MAX_BYTES", 16)
    with pytest.raises(xhs_images.ImageDownloadError, match="体积"):
        xhs_images.download_image(url, transport=httpx.MockTransport(lambda _: httpx.Response(
            200, headers={"content-type": "image/png"}, content=b"0" * 17)))
    with pytest.raises(xhs_images.ImageDownloadError, match="内容"):
        xhs_images.download_image(url, transport=httpx.MockTransport(lambda _: httpx.Response(
            200, headers={"content-type": "image/png"}, content=b"<html>")))


def test_photo_deadline_applies_to_small_transfer_chunks(monkeypatch):
    import httpx
    from types import SimpleNamespace

    clock = [0]
    class SlowStream(httpx.SyncByteStream):
        def __iter__(self):
            for _ in range(10):
                clock[0] += 4
                yield b"."

    monkeypatch.setattr(xhs_images, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    with pytest.raises(xhs_images.ImageDownloadError, match="时间"):
        xhs_images.download_image("https://cdn.xhscdn.com/p.png", transport=httpx.MockTransport(lambda _: httpx.Response(
            200, headers={"content-type": "image/png"}, stream=SlowStream())))
    assert clock[0] == 16


def test_non_2xx_xhs_search_recognizes_cookie_risk(monkeypatch):
    import httpx
    from service.xhs_sign import xhs_service

    monkeypatch.setattr(xhs_service, "generate_request_params", lambda *_: ({}, {}, b"{}"))
    with xhs_service.XhsNativeClient("test=value") as client:
        original = client._client
        original.close()
        client._client = httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(
            403, json={"code": 300011, "msg": "account restricted"})))
        with pytest.raises(xhs_service.XHSCookieExpiredError, match="403"):
            client.search_notes("西湖", sort_type=1)


def test_photo_is_recorded_without_signed_url_and_replayed_without_live_client(tmp_path, monkeypatch):
    from service.integrations import xiaohongshu
    from service.storage import xhs_photo_queue
    from service.travel import xhs_photos
    from service.utils.replay_hooks import activate_replay_hooks
    from evals.recorder import CassetteRecorder
    from evals.player import CassettePlayer

    class Client:
        def search_notes(self, **params):
            assert params["sort_type"] == 1
            return {"data": {"items": [{"model_type": "note", "id": "abc",
                                       "note_card": {"display_title": "实景",
                                                     "cover": {"url_default": "https://cdn.xhscdn.com/p.jpg?token=example"}}}]}}

    monkeypatch.setattr(xhs_images, "CACHE_DIR", tmp_path / "record")
    monkeypatch.setattr(xiaohongshu, "get_xhs_client", lambda: nullcontext(Client()))
    monkeypatch.setattr(xhs_photo_queue, "run_search", lambda callback: callback())
    monkeypatch.setattr(xhs_images, "download_image", lambda _: (b"\xff\xd8\xffimage", "image/jpeg"))
    recorder = CassetteRecorder()
    with activate_replay_hooks(xhs=recorder):
        token, first = xhs_photos.keyword_image("西湖")
    assert [entry["method"] for entry in recorder.xhs] == ["image_search", "image_download"]
    assert "url" not in recorder.xhs[0]["response"]
    assert xhs_images.read_cached_image(token) == first

    def unexpected(*_a):
        pytest.fail("回放必须跳过小红书网络和实时节流连接")
    monkeypatch.setattr(xhs_images, "CACHE_DIR", tmp_path / "replay")
    monkeypatch.setattr(xiaohongshu, "get_xhs_client", unexpected)
    monkeypatch.setattr(xhs_images, "download_image", unexpected)
    monkeypatch.setattr(xhs_photo_queue, "run_search", unexpected)
    with activate_replay_hooks(xhs=CassettePlayer({"interactions": {"xhs": recorder.xhs}})):
        assert xhs_photos.keyword_image("西湖") == (token, first)


def test_place_photo_prefers_saved_bytes_then_persisted_amap(tmp_path, monkeypatch):
    import os
    from pathlib import Path
    from fastapi.testclient import TestClient
    from service.api import server
    from service.storage import xhs_candidates

    monkeypatch.setattr(server, "initialize_generation_storage", lambda: None)
    monkeypatch.setattr(xhs_images, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(xhs_candidates, "persisted_amap_photo",
                        lambda poi: "https://example.test/amap.png" if poi == "A1" else None)
    from service.integrations import travel_amap
    monkeypatch.setattr(travel_amap, "request_amap", lambda *_a, **_kw: pytest.fail("照片接口不能向高德实时回源"))
    monkeypatch.setattr(travel_amap, "read_map_cache", lambda *_a, **_kw: None)
    monkeypatch.setattr(travel_amap.poi_cache, "read_poi_cache", lambda *_: ("miss", None))
    with TestClient(server.create_app(Path("api_server.py")), follow_redirects=False) as client:
        path = "/api/maps/place-photos/A1"
        first = client.get(path)
        assert first.status_code == 307 and first.headers["location"] == "https://example.test/amap.png"
        assert "no-cache" in first.headers["cache-control"]
        token = xhs_images.cache_token("spot:A1")
        image = xhs_images.CachedImage(b"\xff\xd8\xffimage", "image/jpeg")
        xhs_images.store_image(token, image)
        ready = client.get(path)
        assert ready.status_code == 200 and ready.content == image.content
        assert ready.headers["content-type"] == "image/jpeg"
        os.utime(tmp_path / f"{token}.img", (1, 1))
        assert client.get(path).status_code == 307
        assert client.get("/api/maps/place-photos/A2").status_code == 404
        assert client.get("/api/xiaohongshu/images/invalid-token").status_code == 404


def test_job_enqueues_only_after_successful_commit(monkeypatch):
    from unittest.mock import Mock
    from agent.planning.runtime import xhs_graph
    from service.travel import generation_jobs, xhs_photos

    plan = _trip(1)
    payload = {"mode": "xhs_auto", "pace": "moderate", "hotel_strategy": "single"}
    monkeypatch.setenv("TRAVEL_XHS_GENERATION", "on")
    monkeypatch.setenv("TRAVEL_REPLAY_RECORD_DIR", "")
    monkeypatch.setattr(generation_jobs.store, "update_job", Mock())
    monkeypatch.setattr(xhs_graph, "run_xhs_generation", lambda *_a, **_kw: {"plan": plan})
    events = []
    enqueue = Mock(side_effect=lambda _: events.append("enqueue"))
    commit = Mock(side_effect=lambda *_a, **_kw: events.append("commit"))
    monkeypatch.setattr(xhs_photos, "enqueue_plan_photos", enqueue)
    monkeypatch.setattr(generation_jobs.store, "commit_result", commit)
    generation_jobs.execute_job(plan["plan_id"], "job", plan, payload)
    assert events == ["commit", "enqueue"]
    commit.side_effect = generation_jobs.store.LeaseLost
    generation_jobs.execute_job(plan["plan_id"], "another-job", plan, payload)
    assert enqueue.call_count == 1
    commit.side_effect = None
    enqueue.side_effect = OSError("Redis offline")
    generation_jobs.store.update_job.reset_mock()
    generation_jobs.execute_job(plan["plan_id"], "third-job", plan, payload)
    assert all(call.args[2] != "failed" for call in generation_jobs.store.update_job.call_args_list)


def test_enqueue_only_uncached_spots_with_itinerary_priority(monkeypatch):
    from service.storage import xhs_photo_queue
    from service.travel import xhs_photos

    state = _dining_state()
    items = state["plan"]["itinerary"]
    state["plan"]["destination"] = "杭州市"
    state["plan"]["planning"]["unscheduled_items"] = [items[2], items[0]]
    state["plan"]["itinerary"] = items[:2]
    monkeypatch.setattr(xhs_photos, "read_spot_image", lambda poi: object() if poi == "A1" else None)
    jobs = []
    monkeypatch.setattr(xhs_photo_queue, "enqueue", lambda payload: jobs.extend(payload) or 0)
    xhs_photos.enqueue_plan_photos(state["plan"])
    assert [(j["city"], j["poi_id"], j["scheduled"]) for j in jobs] == [("杭州", "A0", True), ("杭州", "A2", False)]


@pytest.fixture
def photo_redis(monkeypatch):
    """为并发回归提供独立的真实 Redis 键空间，仅清理本用例拥有的键。"""
    import os
    import redis
    from service.storage import xhs_photo_queue

    url = os.getenv("TRAVEL_STORAGE_TEST_REDIS_URL")
    if not url:
        pytest.skip("需要隔离 Redis：TRAVEL_STORAGE_TEST_REDIS_URL")
    prefix = f"photo-test:{uuid4().hex}"
    keys = tuple(f"{prefix}:{name}" for name in ("scheduled", "pending", "seen", "payloads", "lease", "search", "paused"))
    with redis.Redis.from_url(url, socket_timeout=2) as client:
        monkeypatch.setattr(xhs_photo_queue, "_connection", lambda: (client, keys))
        try:
            yield client, keys
        finally:
            client.delete(*keys)


def _photo_job(poi, *, scheduled=True):
    """构造一条后台可重领的景点补图消息。"""
    return {"poi_id": poi, "city": "杭州", "name": poi, "scheduled": scheduled, "attempt": 0}


def test_redis_workers_share_priority_dedup_guard_and_lease(photo_redis, tmp_path, monkeypatch):
    from service.storage import xhs_candidates, xhs_photo_queue, poi_cache
    from service.travel import xhs_photos

    client, keys = photo_redis
    monkeypatch.setattr(xhs_images, "CACHE_DIR", tmp_path)
    published = []
    monkeypatch.setattr(xhs_candidates, "record_spot_photo", lambda *args: published.append(args))
    monkeypatch.setattr(poi_cache, "write_poi_cache", lambda *_a, **_kw: None)
    assert xhs_photo_queue.enqueue([_photo_job("backup", scheduled=False), _photo_job("scheduled"),
                                    _photo_job("scheduled")]) == 0
    assert client.scard(keys[2]) == 2
    started, release = Event(), Event()
    searches = []

    def search(query):
        searches.append(query)
        started.set()
        assert release.wait(5)
        return {"title": "西湖", "note_url": "https://www.xiaohongshu.com/explore/demo"}

    monkeypatch.setattr(xhs_photos, "search_xhs_attractions_images", search)
    monkeypatch.setattr(xhs_photos, "fetch_cover", lambda *_: xhs_images.CachedImage(b"\xff\xd8\xffimage", "image/jpeg"))
    completed = []
    first = Thread(target=lambda: completed.append(xhs_photos.consume_one()))
    first.start()
    try:
        assert started.wait(5)
        assert not xhs_photos.consume_one()
        with pytest.raises(xhs_photo_queue.PhotoSearchBusy):
            xhs_photo_queue.run_search(lambda: pytest.fail("另一个入口不该越过全局锁"))
    finally:
        release.set()
        first.join(timeout=5)
    assert completed == [True]
    assert searches == ["杭州 scheduled"]
    assert published[0][:2] == ("杭州", "scheduled")
    assert xhs_photos.read_spot_image("scheduled").content == b"\xff\xd8\xffimage"
    assert 29000 <= client.pttl(keys[5]) <= 30000
    assert not xhs_photos.consume_one()
    client.delete(keys[5])  # 模拟冷却已到，继续验收失租接管的去重行为。
    old_token, job = xhs_photo_queue.claim()
    client.delete(keys[4])
    new_token, replacement = xhs_photo_queue.claim()
    assert replacement == job and replacement["poi_id"] == "backup"
    xhs_photo_queue.finish(old_token, job, "done")
    assert client.sismember(keys[2], "backup")
    xhs_photo_queue.finish(new_token, job, "done")
    assert not client.sismember(keys[2], "backup")


def test_403_retry_waits_for_next_slot_and_cookie_risk_pauses(photo_redis, tmp_path, monkeypatch):
    from unittest.mock import Mock
    from service.integrations.xiaohongshu import XHSCookieExpiredError
    from service.storage import xhs_photo_queue
    from service.travel import xhs_photos

    client, keys = photo_redis
    monkeypatch.setattr(xhs_images, "CACHE_DIR", tmp_path)
    cover = {"title": "实景", "note_url": "https://www.xiaohongshu.com/explore/test"}
    search = Mock(side_effect=[cover, XHSCookieExpiredError("测试风控")])
    monkeypatch.setattr(xhs_photos, "search_xhs_attractions_images", search)
    monkeypatch.setattr(xhs_photos, "fetch_cover", Mock(side_effect=xhs_images.ImageDownloadError("直链过期", 403)))
    xhs_photo_queue.enqueue([_photo_job("A1")])
    assert xhs_photos.consume_one() and search.call_count == 1
    assert not xhs_photos.consume_one()
    client.delete(keys[5])
    assert xhs_photos.consume_one() and search.call_count == 2
    assert client.ttl(keys[6]) > 0 and client.sismember(keys[2], "A1")
    client.delete(keys[5])
    assert not xhs_photos.consume_one()
    assert xhs_photos.read_spot_image("A1") is None


def test_consumer_publishes_mysql_and_redis_only_after_atomic_photo_write(
        photo_redis, isolated_db, tmp_path, monkeypatch):
    from service.storage import poi_cache, xhs_photo_queue
    from service.travel import xhs_photos

    storage, _, _ = isolated_db
    client, keys = photo_redis
    monkeypatch.setattr(xhs_images, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(poi_cache, "_client", lambda: client)
    monkeypatch.setattr(poi_cache, "redis_prefix", lambda _: keys[0])
    poi_id = "A1"
    cache_key = poi_cache._key("xhs-photo", poi_id)
    storage.upsert_candidate("spot", "杭州", _poi(poi_id, "西湖", 120.1, "风景名胜"), trip_days=1)
    image = xhs_images.CachedImage(b"\xff\xd8\xffimage", "image/jpeg")
    monkeypatch.setattr(xhs_photos, "_search_and_download", lambda _: image)
    try:
        xhs_photo_queue.enqueue([_photo_job(poi_id)])
        assert xhs_photos.consume_one()
        [row] = storage.list_candidates("spot", "杭州", trip_days=1)
        assert row["photo_fetched_at"] is not None
        assert poi_cache.read_poi_cache("xhs-photo", poi_id) == ("hit", row["photo_cache_key"])
        assert xhs_images.read_cached_image(row["photo_cache_key"]) == image
    finally:
        client.delete(cache_key)


def test_generation_worker_starts_and_stops_its_daemon(monkeypatch):
    from threading import current_thread
    from service.travel import generation_worker

    started, stopped = Event(), Event()
    def consume(stop):
        assert current_thread().daemon
        started.set()
        if stop.wait(5):
            stopped.set()

    monkeypatch.setattr(generation_worker, "initialize_generation_storage", lambda: None)
    monkeypatch.setattr(generation_worker, "flush", lambda: None)
    monkeypatch.setattr(generation_worker, "run_photo_consumer", consume)
    monkeypatch.setattr(generation_worker, "_run_worker_loop", lambda *_: started.wait(5))
    generation_worker.run_worker()
    assert started.is_set() and stopped.is_set()
