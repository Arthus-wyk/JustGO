from datetime import datetime, timezone
import asyncio
import json
import time
from types import SimpleNamespace

import pytest

from service.travel.memory_retrieval import (
    read_planning_memory,
    read_review_memory,
    review_preferences_json,
)
from service.utils.replay_hooks import activate_replay_hooks


def rewritten(kind="search", category="food"):
    return SimpleNamespace(tasks=[SimpleNamespace(type=kind, category=category)], rewritten_prompt="找吃的")


def row(index, category="dining_preference", content=None):
    return {"memory_id": f"{index:032x}", "category": category, "content": content or f"偏好记录 {index}",
            "confidence": 90, "seen_count": 3, "last_seen_at": datetime.now(timezone.utc)}


class Store:
    def __init__(self, rows):
        self.rows = rows
        self.version = 1
        self.reads = []

    def read_version(self, actor, scenario_key, *, timeout):
        self.reads.append(("version", actor, scenario_key))
        return self.version

    def read_candidates(self, actor, scenario_key, categories, *, timeout):
        self.reads.append(("candidates", actor, scenario_key, set(categories)))
        return self.version, [entry for entry in self.rows if entry["category"] in categories]

    def read_vectors(self, actor, scenario_key, memory_ids, *, timeout):
        self.reads.append(("vectors", actor, scenario_key))
        return [{"memory_id": value, "embedding_model": "model", "embedding_dim": 2,
                 "embedding_json": [0, 1] if value == f"{30:032x}" else [1, 0]} for value in memory_ids]


class Embedder:
    model_key = "model"

    def __init__(self, fail=False):
        self.fail = fail

    def embed(self, texts, *, timeout):
        if self.fail:
            raise TimeoutError
        return [[0, 1]]


@pytest.fixture
def plan():
    return {"destination": "杭州", "start_date": "2026-11-30", "end_date": "2026-12-02",
            "travelers": 2, "planning": {"hotel_strategy": "single"}}


def test_disabled_read_and_read_only_intent_do_not_query_storage(monkeypatch, plan):
    monkeypatch.setenv("TRAVEL_MEMORY_READ_ENABLED", "0")
    store = Store([])
    assert not read_review_memory("alice", plan, rewritten(), store=store).preferences
    monkeypatch.setenv("TRAVEL_MEMORY_READ_ENABLED", "1")
    assert not read_review_memory("alice", plan, rewritten("read"), store=store).preferences
    assert not store.reads


def test_review_reuses_recorded_scope_version_and_preserves_allergy(monkeypatch, plan):
    monkeypatch.setenv("TRAVEL_MEMORY_READ_ENABLED", "1")
    store = Store([row(1), row(2, "dietary_restriction", "花生过敏"), row(3, "lodging_preference")])
    first = read_review_memory("alice", plan, rewritten("edit"), store=store)
    assert first.preferences[0] == {"category": "dietary_restriction", "content": "花生过敏"}
    assert store.reads[0] == ("candidates", "alice", "pair:medium:single",
                              {"dietary_restriction", "dining_preference", "budget_and_accessibility", "local_transport"})
    same = read_review_memory("alice", plan, rewritten("edit"), store=store, previous=first)
    assert same.preferences == first.preferences
    assert [call[0] for call in store.reads] == ["candidates", "version"]
    store.version += 1
    store.rows.clear()
    changed = read_review_memory("alice", plan, rewritten("edit"), store=store, previous=first)
    assert not changed.preferences


def test_review_only_reranks_over_threshold_and_recovers_on_timeout(monkeypatch, plan):
    monkeypatch.setenv("TRAVEL_MEMORY_READ_ENABLED", "1")
    store = Store([row(index) for index in range(30)])
    read_review_memory("alice", plan, rewritten(), store=store, embedder=Embedder())
    assert [call[0] for call in store.reads] == ["candidates"]
    store.rows.extend([row(30), row(31, "dietary_restriction", "花生过敏")])
    result = read_review_memory("alice", plan, rewritten(), store=store, embedder=Embedder())
    assert result.preferences[0]["content"] == "花生过敏"
    assert result.preferences[1]["content"] == "偏好记录 30"
    fallback = read_review_memory("alice", plan, rewritten(), store=store, embedder=Embedder(fail=True))
    assert fallback.mode == "deterministic"
    assert fallback.preferences[0]["content"] == "花生过敏"


def test_projection_respects_item_and_json_limits(monkeypatch, plan):
    monkeypatch.setenv("TRAVEL_MEMORY_READ_ENABLED", "1")
    rows = [row(index, content="比较偏好" * 28) for index in range(20)]
    store = Store(rows)
    result = read_review_memory("alice", plan, rewritten(), store=store)
    assert 0 < len(result.preferences) <= 6
    assert len(review_preferences_json(result.preferences)) <= 400
    result = read_planning_memory("alice", plan, store=Store([row(index) for index in range(11)]))
    assert len(result.preferences) == 2
    assert set(result.preferences[0]) == {"category", "content"}


def test_replay_read_uses_scope_snapshot_exclusively(monkeypatch, plan):
    from evals.memory_store import OfflineMemoryStore

    monkeypatch.setenv("TRAVEL_MEMORY_READ_ENABLED", "1")
    live_store = Store([row(1)])
    offline = OfflineMemoryStore(snapshots={("alice", "pair:medium:single"):
                                            (3, [row(2, "dietary_restriction", "花生过敏")])})
    with activate_replay_hooks(memory=offline):
        result = read_review_memory("alice", plan, rewritten(), store=live_store)
    assert result.scope_version == 3
    assert result.preferences == [{"category": "dietary_restriction", "content": "花生过敏"}]
    assert not live_store.reads


def test_review_vector_wall_clock_timeout_keeps_sql_hard_restrictions(monkeypatch, plan):
    from agent.chat.review import workflow

    monkeypatch.setenv("TRAVEL_MEMORY_READ_ENABLED", "1")
    monkeypatch.setenv("MEMORY_READ_TIMEOUT_SECONDS", "0.2")
    store = Store([row(index) for index in range(31)] + [row(31, "dietary_restriction", "花生过敏")])

    class SlowEmbedding(Embedder):
        def embed(self, texts, *, timeout):
            time.sleep(0.4)
            return [[0, 1]]

    monkeypatch.setattr(workflow, "read_review_memory",
                        lambda *args, **kwargs: read_review_memory(*args, **kwargs, store=store, embedder=SlowEmbedding()))
    run = SimpleNamespace(memory_read=None, run_id="run")
    runtime = SimpleNamespace(run=run, plan=plan, ledger=SimpleNamespace(scope=SimpleNamespace(actor_id="alice")))
    review = workflow.ReviewWorkflow(lambda: None, lambda _: (plan, None), store=object())
    message = asyncio.run(review._preferences_message(runtime, rewritten()))
    assert json.loads(message["content"])["user_preferences"][0] == {
        "category": "dietary_restriction", "content": "花生过敏"}
    assert run.memory_metrics["retrieval_mode"] == "deterministic"
