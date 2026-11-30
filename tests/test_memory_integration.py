from dataclasses import dataclass
import asyncio

from agent.planning.implementations.itinerary import _input_snapshot
from service.travel import generation_jobs, memory_retrieval
from service.storage.planning_jobs import fingerprint, generation_input_hash
from service.travel import review
from test_xhs_candidate_storage import isolated_db


PREFERENCES = [{"category": "pace_and_schedule", "content": "偏好晚点出发"}]


def test_itinerary_input_includes_only_frozen_preference_projection():
    plan = {"start_date": "2026-11-30", "end_date": "2026-12-01", "planning": {}}
    inputs, _, _ = _input_snapshot(plan, None, memory_snapshot=PREFERENCES)
    assert inputs["user_preferences"] == PREFERENCES
    assert "user_preferences" not in _input_snapshot(plan, None)[0]


def test_generation_freezes_preferences_before_execution_and_reuses_on_takeover(monkeypatch):
    monkeypatch.setenv("TRAVEL_MEMORY_READ_ENABLED", "1")
    selected = []
    checkpoints = {}
    seen = []
    plan = {"plan_id": "plan-1", "planning": {}, "routes": []}
    payload = {"text": "西湖"}

    @dataclass
    class Read:
        preferences: list

    def read_memory(actor, plan):
        selected.append(actor)
        return Read(PREFERENCES)

    def run_action(plan, action, payload, *, progress, resume):
        assert checkpoints[generation_input_hash(plan, payload, "alice")]["memory_snapshot"] == PREFERENCES
        seen.append(resume["memory_snapshot"])
        return {"plan": plan}

    monkeypatch.setattr(memory_retrieval, "read_planning_memory", read_memory)
    monkeypatch.setattr(generation_jobs, "run_planning_action", run_action)
    monkeypatch.setattr(generation_jobs.store, "save_checkpoint",
                        lambda plan_id, digest, state, **kwargs: checkpoints.update({digest: state}))
    monkeypatch.setattr(generation_jobs.store, "read_checkpoint", lambda plan_id, digest: checkpoints.get(digest))
    monkeypatch.setattr(generation_jobs.store, "update_job", lambda *args, **kwargs: None)
    monkeypatch.setattr(generation_jobs.store, "commit_result", lambda *args, **kwargs: None)

    generation_jobs.execute_job("plan-1", "job-1", plan, payload, memory_actor_id="alice")
    generation_jobs.execute_job("plan-1", "job-1", plan, payload, retry=True, memory_actor_id="alice")
    assert selected == ["alice"]
    assert seen == [PREFERENCES, PREFERENCES]


def test_manual_save_logs_actual_persisted_diff_then_returns_receipt(monkeypatch):
    from service.storage import memory

    monkeypatch.setenv("TRAVEL_MEMORY_ENABLED", "1")
    plan = {"plan_id": "plan-1", "trip_days": 2, "travelers": 2, "budget": 1000, "planning": {}}
    saved = {**plan, "budget": 1100, "updated_at": "after"}
    operations = [{"action": "update_budget", "payload": {"budget": 1100, "note": "private"}}]
    event_log = []

    class Store:
        def log_edit(self, **event):
            event_log.append(event)

    monkeypatch.setattr(memory, "MySQLMemoryStore", Store)
    monkeypatch.setattr(review, "preview_review_action", lambda *args: {"plan": {**plan, "budget": 1100}})
    monkeypatch.setattr(review.planning_jobs, "save_review_changes", lambda *args, **kwargs: saved)
    receipt = review.save_review_action(plan, "review_changes", {"operations": operations})
    assert receipt["plan"] == saved
    assert event_log[0]["source"] == "review_ui"
    assert event_log[0]["new_version"] == fingerprint(saved)
    assert event_log[0]["diff"]["fields"]["budget"] == {"before": 1000, "after": 1100}
    assert "private" not in str(event_log)


def test_review_enqueues_once_after_reply_is_durable(monkeypatch):
    from agent.chat.review import workflow
    from evals.review_store import OfflineReviewStore
    from service.storage import memory

    monkeypatch.setenv("TRAVEL_MEMORY_ENABLED", "1")
    monkeypatch.setenv("TRAVEL_SESSION_SUMMARY_ENABLED", "0")
    plan = {"plan_id": "plan-1", "trip_days": 2, "travelers": 2, "planning": {}}
    key = ("alice", "plan-1", "chat")
    persisted = OfflineReviewStore()
    events = []

    class Store:
        def enqueue(self, actor, plan_id, conversation_id, message_id, scenario_key, payload):
            assert persisted.find_reply(key, message_id) is not None
            events.append((actor, plan_id, conversation_id, message_id, scenario_key, payload))

    async def respond(run, plan, ledger):
        return workflow.ReviewWorkflow._reply(run, "done", [], "已确认")

    monkeypatch.setattr(memory, "MySQLMemoryStore", Store)
    review_workflow = workflow.ReviewWorkflow(lambda: None, lambda _: (plan, None), store=persisted)
    monkeypatch.setattr(review_workflow, "_respond", respond)
    payload = {
        "conversation_id": "chat", "message_id": "msg-1", "plan_version": fingerprint(plan),
        "text": ('请记住我对花生过敏，手机号13912345678，密码为 fixture-other，'
                 '{"password":"fixture-private","refresh_token":"fixture-refresh","token":"fixture-token"}'),
    }

    async def run():
        first = await review_workflow._message("alice", "plan-1", payload)
        assert first["status"] == "done"
        await asyncio.gather(*review_workflow._background)
        assert await review_workflow._message("alice", "plan-1", payload) == first
        await asyncio.gather(*review_workflow._background)

    asyncio.run(run())
    assert len(events) == 1
    assert events[0][:5] == ("alice", "plan-1", "chat", "msg-1", "pair:short:single")
    assert "13912345678" not in events[0][-1]["query"]
    assert "fixture-private" not in events[0][-1]["query"]
    assert "fixture-other" not in events[0][-1]["query"]
    assert "fixture-refresh" not in events[0][-1]["query"]
    assert "fixture-token" not in events[0][-1]["query"]


def test_private_memory_fields_are_redacted_from_telemetry_only():
    import json
    from observability.sanitization import sanitize
    from service.utils.runtime_log import redact

    prompt = {"role": "system", "content": json.dumps({"user_preferences": PREFERENCES}, ensure_ascii=False)}
    state = {"messages": [prompt], "memory_snapshot": PREFERENCES, "session_summary": {"task_goal": "private"}}
    assert "偏好晚点出发" not in str(redact(state))
    assert "偏好晚点出发" not in str(sanitize(state, capture_content=True, max_length=400))
    assert "偏好晚点出发" in prompt["content"]


def test_review_preserves_prefix_and_refreshes_preferences_on_resume(monkeypatch):
    import json
    from agent.chat.review import workflow
    from agent.chat.review.checkpoints import restore, restore_runtime, snapshot
    from agent.chat.review.evidence import EvidenceLedger, ReviewScope
    from agent.chat.review.prompts import PARENT_PROMPT
    from agent.chat.review.rewrite import RewrittenPlan
    from agent.chat.review.runtime import ReviewRun, ReviewRuntime
    from evals.review_store import OfflineReviewStore

    monkeypatch.setenv("TRAVEL_MEMORY_READ_ENABLED", "1")
    monkeypatch.setenv("TRAVEL_CONTEXT_COMPRESSION_ENABLED", "1")
    monkeypatch.setenv("TRAVEL_SESSION_SUMMARY_ENABLED", "1")
    plan = {"plan_id": "p", "destination": "杭州", "travelers": 2, "trip_days": 2,
            "planning": {"stage": "review"}, "itinerary": [{"title": "西湖", "visit_tips": "private"}]}
    version = fingerprint(plan)
    intent = RewrittenPlan(rewritten_prompt="调整出发时间", tasks=[{"type": "edit", "goal": "调整出发时间"}])
    reads = []
    rewrites = []

    class Store:
        version = 7

        def read_version(self, *args, **kwargs):
            reads.append("version")
            return self.version

        def read_candidates(self, *args, **kwargs):
            from datetime import datetime, timezone
            reads.append("candidates")
            content = "偏好晚点出发" if self.version == 7 else "偏好早点出发"
            return self.version, [{"memory_id": "a", "category": "pace_and_schedule", "content": content,
                                   "confidence": 99, "seen_count": 1, "last_seen_at": datetime.now(timezone.utc)}]

    async def rewrite(adapter, dialogue, plan, budget):
        rewrites.append(dialogue)
        return intent

    store = Store()
    monkeypatch.setattr(workflow, "rewrite_user_intent", rewrite)
    monkeypatch.setattr(workflow, "read_review_memory",
                        lambda *args, **kwargs: memory_retrieval.read_review_memory(*args, store=store, **kwargs))
    review_workflow = workflow.ReviewWorkflow(lambda: None, lambda _: (plan, None), store=OfflineReviewStore())
    run = ReviewRun(version, messages=["改出发时间"], session_summary={"task_goal": "检查首日安排"})
    run.evidence = EvidenceLedger(ReviewScope("alice", "p", "c", run.run_id, version))

    async def run_turns():
        runtime = ReviewRuntime(run, plan, run.evidence, None)
        _, messages = await review_workflow._parent_messages(runtime, True)
        assert messages[0] == {"role": "system", "content": PARENT_PROMPT}
        assert json.loads(messages[1]["content"])["user_preferences"] == PREFERENCES
        assert json.loads(messages[2]["content"])["session_summary"]["task_goal"] == "检查首日安排"
        assert json.loads(messages[3]["content"])["trip"]["destination"] == "杭州"
        assert "private" not in messages[3]["content"]
        assert "检查首日安排" in rewrites[0][0]["content"]

        resumed = restore(snapshot(runtime))
        runtime = ReviewRuntime(resumed, plan, resumed.evidence, None)
        restore_runtime(runtime)
        _, unchanged = await review_workflow._parent_messages(runtime, True)
        assert json.loads(unchanged[1]["content"])["user_preferences"] == PREFERENCES
        assert reads == ["candidates", "version"]

        store.version += 1
        _, updated = await review_workflow._parent_messages(runtime, True)
        assert json.loads(updated[1]["content"])["user_preferences"][0]["content"] == "偏好早点出发"
        assert reads == ["candidates", "version", "version", "candidates"]
        assert updated[0]["content"] == PARENT_PROMPT

    asyncio.run(run_turns())


def test_generation_endpoint_scopes_only_loopback_requests(monkeypatch):
    from pathlib import Path
    from fastapi.testclient import TestClient
    from service.api import server

    monkeypatch.setenv("TRAVEL_MEMORY_READ_ENABLED", "1")
    jobs = []

    def create_job(plan_id, payload, **options):
        jobs.append((payload, options))
        return "job", None

    monkeypatch.setattr(server.planning_jobs, "create_job", create_job)
    app = server.create_app(Path("api_server.py"), review_enabled=True)
    payload = {"text": "西湖", "actor_id": "alice", "memory_actor_id": "alice"}
    for host in ("203.0.113.1", "127.0.0.1"):
        with_client = TestClient(app, base_url="http://localhost", client=(host, 50000))
        assert with_client.post("/api/plans/p/generation", json=payload).status_code == 200
    assert jobs == [({"text": "西湖"}, {"retry": False}),
                    ({"text": "西湖"}, {"retry": False, "memory_actor_id": "local"})]


def test_generation_lease_stores_actor_separately_from_untrusted_payload(isolated_db, monkeypatch):
    from service.storage import planning_jobs, travel_db
    from service.travel.planning import create_draft

    _, connect, _ = isolated_db
    monkeypatch.setattr(planning_jobs, "connect", connect)
    planning_jobs.ensure_jobs.cache_clear()
    plan = create_draft({"destination": "杭州", "departure_city": "上海", "start_date": "2026-11-30",
                         "trip_days": 3, "travelers": 2}, "test-plan")
    payload = {"text": "西湖", "actor_id": "forged", "memory_actor_id": "forged"}
    try:
        travel_db.save_plan(plan)
        job_id, original = planning_jobs.create_job("test-plan", payload, memory_actor_id="local")
        lease = planning_jobs.claim_job("worker")
        assert lease["job_id"] == job_id and lease["memory_actor_id"] == "local"
        assert lease["payload"]["actor_id"] == "forged"
        planning_jobs.save_checkpoint("test-plan", generation_input_hash(original, payload, "local"),
                                      {"memory_snapshot": PREFERENCES}, job_id=job_id, lease=lease)
        assert planning_jobs.read_checkpoint("test-plan", generation_input_hash(original, payload)) is None
    finally:
        planning_jobs.ensure_jobs.cache_clear()


def test_rollback_skips_snapshot_at_model_boundary(monkeypatch):
    import pytest
    from agent.planning.implementations import itinerary_nodes
    from agent.planning.implementations.itinerary import ItineraryInputError

    monkeypatch.setenv("TRAVEL_MEMORY_READ_ENABLED", "0")
    calls = []

    def model(plan, feedback, **kwargs):
        calls.append(kwargs)
        raise ItineraryInputError("stop")

    monkeypatch.setattr(itinerary_nodes, "generate_itinerary_proposal", model)
    with pytest.raises(ItineraryInputError, match="stop"):
        itinerary_nodes.itinerary_agent({"plan": {"planning": {}}, "trace": [], "memory_snapshot": PREFERENCES,
                                         "itinerary_retry_history": [["偏好晚点出发", "invalid"]]})
    assert calls == [{}]
