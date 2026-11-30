"""在显式指定的本机隔离 MySQL 上验证偏好存储的事务契约。"""

import asyncio
import os
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from threading import Barrier
from uuid import uuid4

import pytest

from service.storage import planning_jobs, travel_db

SCENARIO = "pair:medium:single"
ACTOR = "测试用户"


@pytest.fixture
def isolated_db(monkeypatch):
    port = os.getenv("TRAVEL_STORAGE_TEST_MYSQL_PORT")
    if not port:
        pytest.skip("需要本机隔离 MySQL：TRAVEL_STORAGE_TEST_MYSQL_PORT")
    name = "test_memory_" + uuid4().hex
    monkeypatch.setattr(travel_db, "DB_HOST", "127.0.0.1")
    monkeypatch.setattr(travel_db, "DB_PORT", int(port))
    monkeypatch.setattr(travel_db, "DB_USER", os.getenv("TRAVEL_STORAGE_TEST_MYSQL_USER", "root"))
    monkeypatch.setattr(travel_db, "DB_PASSWORD", os.getenv("TRAVEL_STORAGE_TEST_MYSQL_PASSWORD", ""))
    monkeypatch.setattr(travel_db, "DB_NAME", name)
    monkeypatch.setattr(planning_jobs, "connect", partial(travel_db.connect, database=name))
    with travel_db.connect(database=None) as conn, conn.cursor() as cur:
        cur.execute(f"CREATE DATABASE `{name}` CHARACTER SET utf8mb4")
        try:
            yield name
        finally:
            cur.execute(f"DROP DATABASE `{name}`")


@pytest.fixture
def store(isolated_db):
    from service.storage.memory import MySQLMemoryStore, ensure_schema

    try:
        yield MySQLMemoryStore(lease_seconds=60)
    finally:
        ensure_schema.cache_clear()


def enqueue(store, message, actor=ACTOR, scenario=SCENARIO):
    return store.enqueue(actor, "trip", "conversation", message, scenario, {"message": message})


def mutation(decision="ADD", **kwargs):
    return {"decision": decision, "memory_id": uuid4().hex, "category": "dietary_restriction",
            "content": "花生过敏", "confidence": 95, "embedding_model": "model-a",
            "embedding_dim": 2, "embedding_json": [1.0, 0.0], **kwargs}


def test_same_scope_claim_is_exclusive_and_message_is_idempotent(store):
    assert enqueue(store, "same")
    assert not enqueue(store, "same")
    assert enqueue(store, "next")
    ready = Barrier(2)

    def claim():
        ready.wait(timeout=5)
        return store.claim()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [pool.submit(claim) for _ in range(2)]
        [job] = [job for result in results if (job := result.result(timeout=10)) is not None]

    assert job["actor_id"] == ACTOR
    assert job["payload"] == {"message": "same"}
    assert enqueue(store, "other", actor="其他用户")
    other_job = store.claim()
    assert other_job["actor_id"] == "其他用户"
    assert store.commit(job, 0, [])
    assert store.claim()["message_id"] == "next"


def test_review_turn_reaches_worker_and_scoped_retrieval_in_mysql(store, monkeypatch):
    from agent.chat.review.rewrite import RewrittenPlan
    from agent.chat.review.workflow import ReviewWorkflow
    from service.storage import review_conversations
    from service.travel.memory_retrieval import read_review_memory
    from service.travel.memory_worker import process_one_memory_job

    monkeypatch.setenv("TRAVEL_MEMORY_ENABLED", "1")
    monkeypatch.setenv("TRAVEL_MEMORY_READ_ENABLED", "1")
    monkeypatch.setenv("TRAVEL_SESSION_SUMMARY_ENABLED", "0")
    # Dialogue and preference tables share the disposable schema; no itinerary writes are involved.
    monkeypatch.setattr(review_conversations, "ensure_schema", lambda: None)
    review_conversations.ensure_review_conversations.cache_clear()
    raw_text = ('请记住我对花生过敏，手机号13912345678，密码为 fixture-other，'
                '{"password":"fixture-secret","refresh_token":"fixture-refresh","token":"fixture-token"}')
    plan = {"plan_id": "trip", "trip_days": 3, "travelers": 2, "planning": {}}
    workflow = ReviewWorkflow(lambda: None, lambda _: (plan, None))
    key = (ACTOR, "trip", "conversation")

    async def respond(run, plan, ledger):
        return workflow._reply(run, "done", [], "已了解")

    class Model:
        def request(self, kind, payload, schema):
            assert kind == "extract"
            assert "13912345678" not in payload["query"]
            assert "fixture-secret" not in payload["query"]
            assert "fixture-other" not in payload["query"]
            assert "fixture-refresh" not in payload["query"]
            assert "fixture-token" not in payload["query"]
            return schema.model_validate({"memories": [
                {"category": "dietary_restriction", "content": "对花生过敏",
                 "is_temporary": False, "confidence": 99},
            ]})

    class Embedder:
        model_key = "fixture"

        def embed(self, texts):
            assert texts == ["对花生过敏"]
            return [[1.0, 0.0]]

    async def send():
        payload = {"conversation_id": "conversation", "message_id": "message",
                   "plan_version": planning_jobs.fingerprint(plan), "text": raw_text}
        reply = await workflow._message(ACTOR, "trip", payload)
        assert reply["status"] == "done"
        assert workflow._store.find_reply(key, "message")[1] == reply
        await asyncio.gather(*workflow._background)

    monkeypatch.setattr(workflow, "_respond", respond)
    try:
        asyncio.run(send())
        assert process_one_memory_job(store, Model(), Embedder())
        assert not process_one_memory_job(store, Model(), Embedder())
        intent = RewrittenPlan(rewritten_prompt="查找餐厅", tasks=[{"type": "search", "category": "food", "goal": "查找餐厅"}])
        assert read_review_memory(ACTOR, plan, intent).preferences == [
            {"category": "dietary_restriction", "content": "对花生过敏"}
        ]
        assert not read_review_memory("其他用户", plan, intent).preferences
        assert not read_review_memory(ACTOR, {**plan, "travelers": 1}, intent).preferences
    finally:
        review_conversations.ensure_review_conversations.cache_clear()


def test_expired_lease_can_be_reclaimed_and_original_worker_is_fenced(store, isolated_db):
    assert enqueue(store, "lease")
    old_job = store.claim()
    assert store.renew(old_job)
    with travel_db.connect(database=isolated_db) as conn, conn.cursor() as cur:
        cur.execute("UPDATE memory_extraction_jobs SET lease_expires_at=UTC_TIMESTAMP(6)")
    new_job = store.claim()
    assert old_job["job_id"] == new_job["job_id"]
    assert old_job["lease_token"] != new_job["lease_token"]
    assert not store.renew(old_job)
    assert not store.fail(old_job, "LEASE_LOST")
    assert not store.commit(old_job, 0, [mutation()])
    assert store.commit(new_job, 0, [mutation()])


def test_claim_skips_locked_scope_and_can_process_another_scenario(store, isolated_db):
    other_scenario = "pair:medium:multi"
    assert enqueue(store, "locked")
    assert enqueue(store, "ready", scenario=other_scenario)
    with travel_db.connect(database=isolated_db) as conn, conn.cursor() as cur:
        conn.begin()
        cur.execute("""SELECT version FROM memory_scope_versions
            WHERE actor_id=%s AND scenario_key=%s FOR UPDATE""", (ACTOR, SCENARIO))
        try:
            assert store.claim()["scenario_key"] == other_scenario
        finally:
            conn.rollback()
    assert store.claim()["message_id"] == "locked"


def test_scope_and_row_conflicts_roll_back_entire_commit(store):
    assert enqueue(store, "initial")
    add = mutation()
    assert store.commit(store.claim(), 0, [add])
    assert enqueue(store, "change")
    job = store.claim()
    version, [row] = store.snapshot(job)
    assert version == 1 and row["row_version"] == 1
    assert row["embedding_json"] == [1.0, 0.0]
    stale = mutation("UPDATE", memory_id=add["memory_id"], row_version=99, content="对花生严重过敏")
    assert not store.commit(job, version - 1, [mutation()])
    assert not store.commit(job, version, [mutation(), stale])
    assert store.snapshot(job) == (version, [row])
    update = {**stale, "row_version": 1, "embedding_json": [0.0, 1.0]}
    noop = {"decision": "NOOP", "memory_id": add["memory_id"], "row_version": 2}
    assert store.commit(job, version, [update, noop])
    assert store.read_version(ACTOR, SCENARIO, timeout=1) == 2
    assert store.read_version(ACTOR, "pair:medium:multi", timeout=1) == 0
    updated_version, [updated] = store.read_candidates(ACTOR, SCENARIO, {"dietary_restriction"}, timeout=1)
    assert updated_version == 2 and updated["content"] == "对花生严重过敏"
    assert updated["seen_count"] == 3
    assert "embedding_json" not in updated
    [vector] = store.read_vectors(ACTOR, SCENARIO, [add["memory_id"]], timeout=1)
    assert vector["embedding_json"] == [0.0, 1.0]
    assert store.read_candidates("其他用户", SCENARIO, {"dietary_restriction"}, timeout=1) == (0, [])


def test_read_can_run_before_optional_memory_schema_exists(store):
    assert store.read_version(ACTOR, SCENARIO, timeout=1) == 0
    assert store.read_candidates(ACTOR, SCENARIO, {"dietary_restriction"}, timeout=1) == (0, [])
    assert store.read_vectors(ACTOR, SCENARIO, ["nonexistent"], timeout=1) == []


def test_incompatible_existing_column_fails_without_altering_table(store, isolated_db):
    with travel_db.connect(database=isolated_db) as conn, conn.cursor() as cur:
        cur.execute("""CREATE TABLE memory_scope_versions
            (actor_id VARBINARY(512) NOT NULL,scenario_key VARCHAR(64) NOT NULL,version TEXT,
             updated_at DATETIME(6) NOT NULL,PRIMARY KEY(actor_id,scenario_key))
            ENGINE=InnoDB DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_bin""")
        with pytest.raises(RuntimeError, match="memory_scope_versions"):
            enqueue(store, "incompatible")
        cur.execute("SHOW COLUMNS FROM memory_scope_versions LIKE 'version'")
        assert cur.fetchone()["Type"] == "text"


def test_undo_audit_can_arrive_first_and_is_idempotent(store, isolated_db):
    common = {"actor_id": ACTOR, "plan_id": "trip", "commit_ref": "commit1",
              "scenario_key": SCENARIO, "operations": [], "diff": {}}
    undo = {**common, "event_id": uuid4().hex, "source": "review_undo", "action": "undo",
            "base_version": "b" * 64, "new_version": "c" * 64}
    edit = {**common, "event_id": uuid4().hex, "source": "review_assistant", "action": "remove",
            "base_version": "a" * 64, "new_version": "b" * 64}
    store.log_edit(**undo)
    store.log_edit(**edit)
    store.log_edit(**edit)
    with travel_db.connect(database=isolated_db) as conn, conn.cursor() as cur:
        cur.execute("SELECT source,undone FROM plan_manual_edit_logs ORDER BY source")
        assert [(row["source"], row["undone"]) for row in cur.fetchall()] == [
            ("review_assistant", 1), ("review_undo", 0),
        ]
