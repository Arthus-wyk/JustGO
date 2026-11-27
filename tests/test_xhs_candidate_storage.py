"""使用隔离 MySQL/Redis 验收候选存储。显式设置本机测试端口后运行。"""

import os
import socket
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pymysql
import pytest
import redis
from fastapi.testclient import TestClient

from service.storage import travel_db


def test_api_and_worker_fail_startup_when_redis_unavailable():
    from service.api.server import create_app
    from service.storage import redis_cache
    from service.travel import generation_worker

    unavailable = MagicMock()
    unavailable.__enter__.return_value = unavailable
    unavailable.ping.side_effect = redis.ConnectionError("refused")
    with patch.object(redis_cache, "connect_redis", return_value=unavailable), \
         patch("service.storage.xhs_candidates.ensure_schema") as ensure, \
         patch.object(generation_worker, "_run_worker_loop") as loop:
        with pytest.raises(RuntimeError, match="必需的 Redis"):
            with TestClient(create_app(Path("api_server.py"))):
                pytest.fail("不可在 Redis 未就绪时启动 API")
        with pytest.raises(RuntimeError, match="必需的 Redis"):
            generation_worker.run_worker(Event())
    ensure.assert_not_called()
    loop.assert_not_called()


@pytest.fixture
def isolated_db(monkeypatch):
    port = os.getenv("TRAVEL_STORAGE_TEST_MYSQL_PORT")
    if not port:
        pytest.skip("需要本机隔离 MySQL：TRAVEL_STORAGE_TEST_MYSQL_PORT")
    name = "test_xhs_" + uuid4().hex
    credentials = {
        "host": "127.0.0.1", "port": int(port),
        "user": os.getenv("TRAVEL_STORAGE_TEST_MYSQL_USER", "root"),
        "password": os.getenv("TRAVEL_STORAGE_TEST_MYSQL_PASSWORD", ""),
    }
    env = {**os.environ, **{f"TRAVEL_DB_{key.upper()}": str(value) for key, value in credentials.items()},
           "TRAVEL_DB_NAME": name}

    def connect(database=name):
        return pymysql.connect(**credentials, database=database, charset="utf8mb4", autocommit=True,
                               cursorclass=pymysql.cursors.DictCursor, connect_timeout=5,
                               read_timeout=5, write_timeout=5)

    from service.storage import xhs_candidates

    monkeypatch.setattr(travel_db, "DB_NAME", name)
    monkeypatch.setattr(travel_db, "connect", connect)
    travel_db.ensure_schema.cache_clear()
    travel_db._ensure_map_cache.cache_clear()
    xhs_candidates.ensure_schema.cache_clear()
    try:
        yield xhs_candidates, connect, env
    finally:
        xhs_candidates.ensure_schema.cache_clear()
        travel_db.ensure_schema.cache_clear()
        travel_db._ensure_map_cache.cache_clear()
        with connect(None) as conn, conn.cursor() as cursor:
            cursor.execute(f"DROP DATABASE IF EXISTS `{name}`")


def poi(poi_id="B1"):
    return {"id": poi_id, "name": "同名店", "location": "116.3,39.9", "address": "测试路",
            "business": {"opentime_today": "09:00-18:00", "opentime_week": "周一休息",
                         "rating": "4.6", "cost": "88.50"},
            "photos": [{"url": "https://example.com/amap.jpg"}]}


def test_city_days_authoritative_fields_and_photo_expiry(isolated_db):
    storage, connect, _ = isolated_db
    for category in ("spot", "hotel", "restaurant"):
        storage.upsert_candidate(category, "北京市", poi(), trip_days=3,
                                 notes={"duration_minutes": 80, "rating": "5",
                                        "cost": "1", "opentime_today": "全天",
                                        "sources": {"https://example.com/n1": {"summary": "推荐"}}})
    second_branch = poi("B2")
    second_branch["business"]["cost"] = "1e-50000"
    storage.upsert_candidate("restaurant", "北京", second_branch, trip_days=4,
                             notes={"sources": {"https://example.com/n2": {"anchor_poi_id": "A1"}}})
    assert storage.list_candidates("spot", " 北京 ", trip_days=4) == []
    [spot] = storage.list_candidates("spot", "北京", trip_days=3)
    assert spot["duration_minutes"] == 80
    assert spot["location"] == "116.300000,39.900000"
    assert spot["opentime_today"] == "09:00-18:00"
    assert spot["opentime_week"] == "周一休息"
    assert float(spot["rating"]) == 4.6 and float(spot["cost"]) == 88.5
    assert spot["amap_photo_urls"] == ["https://example.com/amap.jpg"]
    assert storage.persisted_amap_photo("B1") == "https://example.com/amap.jpg"
    assert storage.persisted_amap_photo("Unknown") is None
    assert storage.list_candidates("hotel", "北京", trip_days=4)[0]["poi_id"] == "B1"
    restaurants = {row["poi_id"]: row for row in storage.list_candidates("restaurant", "北京", trip_days=7)}
    assert restaurants.keys() == {"B1", "B2"}
    assert restaurants["B2"]["cost"] == 0
    assert restaurants["B2"]["sources"]["https://example.com/n2"]["anchor_poi_id"] == "A1"
    assert not storage.upsert_candidate("spot", "北京", {"id": "B1", "location": "bad"}, trip_days=3)
    assert storage.list_candidates("spot", "北京", trip_days=3)[0]["expires_at"] == spot["expires_at"]
    assert storage.record_spot_photo("北京", "B1", "keyword:北京景点")
    [updated] = storage.list_candidates("spot", "北京", trip_days=3)
    assert updated["photo_cache_key"] == "keyword:北京景点"
    assert updated["photo_fetched_at"] and updated["expires_at"] == spot["expires_at"]
    current = poi()
    current.pop("photos")
    current.pop("business")
    with ThreadPoolExecutor(2) as pool:
        results = [pool.submit(storage.upsert_candidate, "spot", "北京", current, trip_days=3,
                               notes={"sources": {f"https://example.com/n{n}": {"summary": str(n)}}})
                   for n in (2, 3)]
        assert all(result.result() for result in results)
    [merged] = storage.list_candidates("spot", "北京", trip_days=3)
    assert len(merged["sources"]) == 3
    assert merged["amap_photo_urls"] == spot["amap_photo_urls"]
    assert merged["photo_cache_key"] == updated["photo_cache_key"]
    with connect() as conn, conn.cursor() as cursor:
        cursor.execute("UPDATE xhs_spot_candidates SET expires_at=UTC_TIMESTAMP(6)")
    assert storage.list_candidates("spot", "北京", trip_days=3) == []


def test_legacy_schema_is_upgraded_without_discarding_rows(isolated_db, monkeypatch):
    storage, connect, _ = isolated_db
    travel_db.ensure_schema()
    with connect() as conn, conn.cursor() as cursor:
        cursor.execute("""CREATE TABLE xhs_hotel_candidates (
            city VARCHAR(128) NOT NULL, poi_id VARCHAR(64) NOT NULL, name VARCHAR(255) NOT NULL,
            PRIMARY KEY (city, poi_id)) CHARACTER SET utf8mb4""")
        cursor.execute("INSERT INTO xhs_hotel_candidates VALUES (%s,%s,%s)", ("北京", "B1", "旧记录"))

    initialize = storage._ensure_table

    def fail_midway(cursor, category):
        if category == "hotel":
            raise RuntimeError("DDL interrupted")
        initialize(cursor, category)

    with monkeypatch.context() as patch:
        patch.setattr(storage, "_ensure_table", fail_midway)
        with pytest.raises(RuntimeError, match="DDL interrupted"):
            storage.ensure_schema()
    assert storage.ensure_schema.cache_info().currsize == 0
    storage.ensure_schema()
    with connect() as conn, conn.cursor() as cursor:
        cursor.execute("SELECT name, expires_at FROM xhs_hotel_candidates WHERE poi_id='B1'")
        assert cursor.fetchone() == {"name": "旧记录", "expires_at": None}
    storage.upsert_candidate("hotel", "北京", poi())
    storage.upsert_candidate("hotel", "北京", poi("b1"))
    assert {row["poi_id"] for row in storage.list_candidates("hotel", "北京")} == {"B1", "b1"}


def test_ensure_schema_rejects_non_utf8mb4_connection_charset(monkeypatch):
    from service.storage import xhs_candidates

    xhs_candidates.ensure_schema.cache_clear()
    monkeypatch.setattr(travel_db, "DB_CHARSET", "utf8")
    try:
        with pytest.raises(RuntimeError, match="TRAVEL_DB_CHARSET=utf8mb4"):
            xhs_candidates.ensure_schema()
        assert xhs_candidates.ensure_schema.cache_info().currsize == 0
    finally:
        xhs_candidates.ensure_schema.cache_clear()


def test_legacy_utf8mb3_table_is_upgraded_for_emoji_and_keeps_text_type(isolated_db):
    storage, connect, _ = isolated_db
    travel_db.ensure_schema()
    with connect() as conn, conn.cursor() as cursor:
        cursor.execute("""CREATE TABLE xhs_hotel_candidates (
            city VARCHAR(128) NOT NULL, poi_id VARCHAR(64) NOT NULL,
            name VARCHAR(255) NOT NULL, summary TEXT NULL,
            PRIMARY KEY (city, poi_id)) ENGINE=InnoDB DEFAULT CHARACTER SET utf8mb3""")
        cursor.execute("INSERT INTO xhs_hotel_candidates VALUES (%s,%s,%s,%s)",
                       ("北京", "LEGACY1", "旧店名", "旧摘要"))

    storage.ensure_schema()
    with connect() as conn, conn.cursor() as cursor:
        cursor.execute("SHOW TABLE STATUS WHERE Name='xhs_hotel_candidates'")
        assert cursor.fetchone()["Collation"] == "utf8mb4_bin"
        cursor.execute("SHOW FULL COLUMNS FROM xhs_hotel_candidates")
        columns = {row["Field"]: row for row in cursor.fetchall()}
        assert columns["summary"]["Type"].lower() == "text"
        for field in ("city", "poi_id", "name", "address", "summary", "area_hint"):
            assert columns[field]["Collation"] == "utf8mb4_bin"
        cursor.execute("SELECT name, summary, expires_at FROM xhs_hotel_candidates WHERE poi_id='LEGACY1'")
        assert cursor.fetchone() == {"name": "旧店名", "summary": "旧摘要", "expires_at": None}

    emoji_poi = poi("EMOJI1")
    emoji_poi["name"] = "西湖打卡酒店🏨✨"
    emoji_poi["address"] = "测试路 1 号📍𠀀"
    assert storage.upsert_candidate(
        "hotel", "北京", emoji_poi,
        notes={
            "summary": "超赞体验🔥🍜𠀀",
            "area_hint": "靠近地铁🚇",
            "sources": {"https://example.com/emoji": {"summary": "必住💯"}},
        },
    )
    [saved] = storage.list_candidates("hotel", "北京")
    assert saved["name"] == "西湖打卡酒店🏨✨"
    assert saved["address"] == "测试路 1 号📍𠀀"
    assert saved["summary"] == "超赞体验🔥🍜𠀀"
    assert saved["area_hint"] == "靠近地铁🚇"
    assert saved["sources"]["https://example.com/emoji"]["summary"] == "必住💯"

    # 验证迁移后二次初始化幂等，不会因 TEXT 列型漂移报错。
    storage.ensure_schema.cache_clear()
    storage.ensure_schema()


@pytest.mark.parametrize(("column", "definition"), [
    ("expires_at", "VARCHAR(64) NULL"),
    ("query_key", "VARCHAR(64) NOT NULL"),
])
def test_incompatible_legacy_column_is_rejected(isolated_db, column, definition):
    storage, connect, _ = isolated_db
    travel_db.ensure_schema()
    with connect() as conn, conn.cursor() as cursor:
        cursor.execute(f"""CREATE TABLE xhs_hotel_candidates (
            city VARCHAR(128) NOT NULL, poi_id VARCHAR(64) NOT NULL, {column} {definition},
            PRIMARY KEY (city, poi_id)) CHARACTER SET utf8mb4""")
    with pytest.raises(RuntimeError, match=column):
        storage.ensure_schema()
    assert storage.ensure_schema.cache_info().currsize == 0


def test_empty_db_concurrent_process_startup(isolated_db):
    _, connect, env = isolated_db
    redis_url = os.getenv("TRAVEL_STORAGE_TEST_REDIS_URL")
    if not redis_url:
        pytest.skip("需要本机隔离 Redis：TRAVEL_STORAGE_TEST_REDIS_URL")
    env["TRAVEL_REDIS_URL"] = redis_url
    api = ("from fastapi.testclient import TestClient; from service.api import server\n"
           "def serve(app, **kwargs):\n"
           " with TestClient(app) as client:\n"
           "  assert client.get('/api/health').status_code == 200\n"
           "server.uvicorn.run = serve\n"
           "server.main()")
    worker = ("from threading import Event; from service.travel.generation_worker import run_worker; "
              "stop = Event(); stop.set(); run_worker(stop)")
    with ThreadPoolExecutor(2) as pool:
        results = [pool.submit(subprocess.run, [sys.executable, "-c", script], env=env,
                               capture_output=True, text=True, timeout=45)
                   for script in (api, worker)]
        for result in results:
            process = result.result()
            assert process.returncode == 0, process.stderr
    with connect() as conn, conn.cursor() as cursor:
        for table in ("travel_plans", "xhs_spot_candidates", "xhs_hotel_candidates", "xhs_restaurant_candidates"):
            cursor.execute(f"SELECT COUNT(*) AS count FROM `{table}`")
            assert cursor.fetchone()["count"] == 0

    # 占用一个未监听的本机端口以复现实际连接拒绝，无需关闭或改动任何已有 Redis。
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = str(sock.getsockname()[1])
        offline_env = {**env, "TRAVEL_REDIS_URL": f"redis://127.0.0.1:{port}/0", "TRAVEL_DB_PORT": port,
                       "PYTHONIOENCODING": "utf-8"}
        for args in (["api_server.py"], ["-c", worker]):
            process = subprocess.run([sys.executable, *args], env=offline_env,
                                     capture_output=True, encoding="utf-8", timeout=30)
            assert process.returncode != 0
            assert "必需的 Redis 未就绪" in process.stderr


def test_poi_cache_and_worker_share_redis(monkeypatch):
    from service.storage import generation_queue, poi_cache, redis_cache

    url = os.getenv("TRAVEL_STORAGE_TEST_REDIS_URL")
    if not url:
        pytest.skip("需要本机隔离 Redis：TRAVEL_STORAGE_TEST_REDIS_URL")
    prefix = "test-storage-" + uuid4().hex
    monkeypatch.setenv("TRAVEL_REDIS_URL", url)
    monkeypatch.setenv("TRAVEL_REDIS_PREFIX", prefix)
    caches = (redis_cache._redis_url, poi_cache._client, generation_queue._client)
    for cache in caches:
        cache.cache_clear()
    try:
        redis_cache.check_redis_on_startup()
        poi_cache.write_poi_cache("detail", "B1", {"place_id": "B1"}, ttl_seconds=30)
        generation_queue.notify_worker()
        with redis.Redis.from_url(url) as client:
            assert client.exists(f"{prefix}:poi:v1:detail:B1")
            assert client.llen(f"{prefix}:generation:wakeup:v1") == 1
        assert poi_cache.read_poi_cache("detail", "B1") == ("hit", {"place_id": "B1"})
        generation_queue.wait_for_work(Event())
        with redis.Redis.from_url(url) as client:
            assert client.llen(f"{prefix}:generation:wakeup:v1") == 0
    finally:
        for cache in caches:
            cache.cache_clear()
