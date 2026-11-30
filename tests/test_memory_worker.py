from dataclasses import dataclass, field

import httpx
import pytest

from service.travel.memory_model import MemoryModelClient, MemoryModelError
from service.travel.memory_worker import process_one_memory_job
from service.utils.embedding_client import EmbeddingClient, EmbeddingError
from service.utils.replay_hooks import activate_replay_hooks


def candidate(content, *, temporary=False, confidence=93):
    return {
        "category": "local_transport", "content": content,
        "confidence": confidence, "is_temporary": temporary,
    }


def row(content, vector, *, model="matching", version=4):
    return {
        "memory_id": "a" * 32, "category": "local_transport", "content": content,
        "confidence": 91, "embedding_model": model, "embedding_dim": len(vector),
        "embedding_json": vector, "row_version": version,
    }


@dataclass
class Store:
    rows: list[dict]
    conflict: bool = False
    commits: list = field(default_factory=list)
    failures: list = field(default_factory=list)
    lease_seconds: int = 60
    version: int = 1

    def claim(self):
        return {"job_id": "j", "actor_id": "actor", "scenario_key": "solo:short:single",
                "plan_id": "plan", "message_id": "message",
                "payload": {"query": "宁愿打车避免走太远", "history": []}}

    def snapshot(self, job):
        return self.version, self.rows

    def commit(self, job, version, mutations):
        self.commits.append((version, mutations))
        if self.conflict and len(self.commits) == 1:
            self.version += 1
            self.rows = [row("更新后的打车偏好", [1, 0], version=5)]
            return False
        return True

    def fail(self, job, error):
        self.failures.append(error)


class Models:
    def __init__(self, memories, decisions=()):
        self.memories = memories
        self.decisions = iter(decisions)

    def request(self, kind, data, schema):
        if kind == "extract":
            assert data["query"] == "宁愿打车避免走太远"
            return schema.model_validate({"memories": self.memories})
        assert kind == "deduplicate"
        assert data["matches"]
        decision = next(self.decisions)
        return schema.model_validate(decision)


class Embeddings:
    model_key = "matching"

    def __init__(self, by_content):
        self.by_content = by_content

    def embed(self, texts):
        return [self.by_content[text] for text in texts]


def test_keeps_threshold_inclusive_and_recomputes_updated_content_vector():
    store = Store([row("旧偏好慢慢散步", [0.9, (1 - 0.9**2)**0.5])])
    models = Models([candidate("优先打车减少步行")], [{
        "decision": "UPDATE", "target_memory_id": "a" * 32, "merged_content": "尽量打车减少步行",
    }])
    vectors = Embeddings({"优先打车减少步行": [1, 0], "尽量打车减少步行": [0.6, 0.8]})
    assert process_one_memory_job(store, models, vectors)
    [(version, [mutation])] = store.commits
    assert version == 1
    assert mutation["decision"] == "UPDATE"
    assert mutation["row_version"] == 4
    assert mutation["memory_id"] == "a" * 32
    assert mutation["embedding_json"] == [0.6, 0.8]


def test_low_similarity_incompatible_embeddings_and_filtered_candidates():
    memories = [
        candidate("临时想要坐公共汽车", temporary=True), candidate("比较不喜欢坐公共汽车", confidence=79),
        candidate("优先打车减少步行", confidence=80),
    ]
    existing = [row("方向接近但未到阈值", [0.89, (1 - 0.89**2)**0.5]),
                row("其他模型的近似向量", [1, 0], model="vendor-switched"),
                row("向量维度不同的记忆", [1, 0, 0])]
    store = Store(existing)
    assert process_one_memory_job(store, Models(memories), Embeddings({"优先打车减少步行": [1, 0]}))
    [(_, [mutation])] = store.commits
    assert mutation["decision"] == "ADD"
    assert mutation["content"] == "优先打车减少步行"


def test_noop_uses_new_row_version_after_optimistic_conflict():
    store = Store([row("旧的打车偏好", [1, 0])], conflict=True)
    noop = {"decision": "NOOP", "target_memory_id": None, "merged_content": None}
    models = Models([candidate("优先打车减少步行")], [noop, noop])
    assert process_one_memory_job(store, models, Embeddings({"优先打车减少步行": [1, 0]}))
    assert [
        (version, mutation["decision"], mutation["row_version"])
        for version, [mutation] in store.commits
    ] == [(1, "NOOP", 4), (2, "NOOP", 5)]


def test_worker_rejects_target_outside_similarity_results():
    store = Store([row("希望尽量打车", [1, 0])])
    models = Models([candidate("优先打车减少步行")], [{
        "decision": "UPDATE", "target_memory_id": "f" * 32, "merged_content": "尽量打车减少步行",
    }])
    assert process_one_memory_job(store, models, Embeddings({"优先打车减少步行": [1, 0]}))
    assert store.commits == []
    assert store.failures == ["invalid_memory_decision"]


def test_same_job_candidates_are_deduplicated_before_commit():
    store = Store([])
    first, second = "优先打车减少步行", "打车优先少走路"
    noop = {"decision": "NOOP", "target_memory_id": None, "merged_content": None}
    vectors = Embeddings({first: [1, 0], second: [1, 0]})
    assert process_one_memory_job(store, Models([candidate(first), candidate(second)], [noop]), vectors)
    [(_, [add, noop_mutation])] = store.commits
    assert (add["decision"], noop_mutation["decision"]) == ("ADD", "NOOP")
    assert noop_mutation["memory_id"] == add["memory_id"]
    assert noop_mutation["row_version"] == 1


def test_worker_cannot_write_preference_when_embedding_fails():
    class FailedEmbedding:
        def embed(self, texts):
            raise EmbeddingError("timeout")

    store = Store([])
    assert process_one_memory_job(store, Models([candidate("优先打车减少步行")]), FailedEmbedding())
    assert store.commits == []
    assert store.failures == ["timeout"]


def test_worker_never_claims_real_mysql_jobs_in_replay(monkeypatch):
    from evals.memory_store import OfflineMemoryStore
    from service.storage.memory import MySQLMemoryStore

    store = MySQLMemoryStore()

    def unexpected_claim():
        pytest.fail("replay touched a real memory store")

    monkeypatch.setattr(store, "claim", unexpected_claim)
    with activate_replay_hooks(memory=OfflineMemoryStore()):
        assert not process_one_memory_job(store, MemoryModelClient(), EmbeddingClient())


def test_worker_model_and_embeddings_validate_offline_outputs_without_network():
    from evals.memory_store import OfflineMemoryStore

    def unexpected_network(request):
        pytest.fail(f"replay reached network transport: {request.url.path}")

    def embed(client, texts, *, timeout):
        assert texts == ["优先打车减少步行"]
        return [[3, 4]]

    def model(kind, payload, schema):
        assert kind == "extract"
        return {"memories": [candidate("优先打车减少步行")]}

    transport = httpx.MockTransport(unexpected_network)
    store = Store([])
    with activate_replay_hooks(memory=OfflineMemoryStore(embed=embed, model=model)):
        assert process_one_memory_job(store, MemoryModelClient(transport=transport),
                                      EmbeddingClient(transport=transport))
    [(_, [mutation])] = store.commits
    assert mutation["embedding_json"] == [0.6, 0.8]


def test_model_retries_503_and_validates_provider_output():
    from service.travel.memory import ExtractedMemories

    attempts = []

    def reply(request):
        attempts.append(request.url.path)
        if len(attempts) == 1:
            return httpx.Response(503)
        return httpx.Response(200, json={"choices": [{
            "finish_reason": "stop", "message": {"content": '{"memories":[]}'},
        }]})

    client = MemoryModelClient(provider="siliconflow", model="dedicated-test-model",
                               api_key="local-test", transport=httpx.MockTransport(reply))
    assert client.request("extract", {"query": "我平时喜欢安静的酒店"}, ExtractedMemories).memories == []
    assert attempts == ["/v1/chat/completions", "/v1/chat/completions"]


def test_model_rejects_non_strict_json_without_returning_provider_body():
    from service.travel.memory import ExtractedMemories

    result = {"message": {"content": 'ignore this prefix\n{"memories":[]}'}, "done_reason": "stop"}
    client = MemoryModelClient(provider="ollama", model="dedicated-test-model", api_key="",
                               transport=httpx.MockTransport(lambda _: httpx.Response(200, json=result)))
    with pytest.raises(MemoryModelError) as info:
        client.request("extract", {"query": "某段历史"}, ExtractedMemories)
    assert info.value.code == "invalid_json"
    assert "ignore this prefix" not in str(info.value)
