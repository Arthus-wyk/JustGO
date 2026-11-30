"""独立处理长期偏好 outbox，耗时模型操作始终在 MySQL 事务之外。"""

from __future__ import annotations

import logging
import signal
import threading
from math import fsum
from uuid import uuid4

from service.config import get_env_or_dotenv as env
from service.storage.memory import MySQLMemoryStore
from service.travel.memory import ExtractedMemories, MemoryCandidate, MemoryDecision, redact_memory_text
from service.travel.memory_model import MemoryModelClient, MemoryModelError
from service.utils.embedding_client import EmbeddingClient, EmbeddingError, normalize_vector
from service.utils.replay_hooks import memory_interceptor


logger = logging.getLogger(__name__)
_MAX_CONFLICT_RETRIES = 3
_EMPTY_POLL_SECONDS = 2


class InvalidMemoryDecision(ValueError):
    pass


def _lease_heartbeat(store, job: dict, done: threading.Event, lost: threading.Event) -> None:
    delay = max(0.1, getattr(store, "lease_seconds", 60) / 3)
    while not done.wait(delay):
        try:
            if not store.renew(job):
                lost.set()
                return
        except Exception:
            # 暂时故障时仍可提交，事务会重新校验租约。
            logger.warning("memory lease renewal request failed job_id=%s", job["job_id"])


def _extract_payload(payload: dict) -> dict:
    def safe_text(value: str) -> str:
        return redact_memory_text(value) if isinstance(value, str) else ""

    history = payload.get("history") or []
    return {
        "query": safe_text(payload.get("query")),
        "history": [
            {"user": safe_text(turn.get("user")), "assistant": safe_text(turn.get("assistant"))}
            for turn in history if isinstance(turn, dict)
        ],
    }


def _similar_matches(rows, vector: list[float], model_key: str, threshold: float) -> list[tuple[float, dict]]:
    matches = []
    for row in rows:
        if row["embedding_model"] != model_key or row["embedding_dim"] != len(vector):
            continue
        try:
            previous = normalize_vector(row["embedding_json"])
        except EmbeddingError:
            continue
        if len(previous) != len(vector):
            continue
        score = fsum(left * right for left, right in zip(vector, previous))
        if score >= threshold:
            matches.append((min(score, 1.0), row))
    return sorted(matches, key=lambda match: (-match[0], match[1]["memory_id"]))[:5]


def _decide(llm_client, candidate: MemoryCandidate, matches: list[tuple[float, dict]]) -> MemoryDecision:
    if not matches:
        return MemoryDecision(decision="ADD", target_memory_id=None, merged_content=None)
    payload = {
        "candidate": {"category": candidate.category, "content": candidate.content,
                      "confidence": candidate.confidence},
        "matches": [
            {"memory_id": row["memory_id"], "category": row["category"],
             "content": redact_memory_text(row["content"]), "similarity": score}
            for score, row in matches
        ],
    }
    decision = llm_client.request("deduplicate", payload, MemoryDecision)
    valid_ids = {row["memory_id"] for _, row in matches}
    if decision.target_memory_id is not None and decision.target_memory_id not in valid_ids:
        raise InvalidMemoryDecision
    return decision


def _embed(client, content: str) -> list[float]:
    vectors = client.embed([content])
    if len(vectors) != 1:
        raise EmbeddingError("invalid_response")
    return normalize_vector(vectors[0])


def _build_mutations(llm_client, embedding_client, candidates, vectors, rows, threshold, lost) -> list[dict]:
    working = {row["memory_id"]: dict(row) for row in rows}
    mutations = []
    model_key = embedding_client.model_key
    for candidate, vector in zip(candidates, vectors):
        if lost.is_set():
            break
        matches = _similar_matches(working.values(), vector, model_key, threshold)
        decision = _decide(llm_client, candidate, matches)
        if decision.decision == "ADD":
            content = candidate.content
            memory_id = uuid4().hex
            expected_version = 0
            category = candidate.category
        else:
            memory_id = decision.target_memory_id or matches[0][1]["memory_id"]
            target = working[memory_id]
            expected_version = target["row_version"]
            if decision.decision == "NOOP":
                mutations.append({"decision": "NOOP", "memory_id": memory_id, "row_version": expected_version})
                target["row_version"] += 1
                continue
            content = decision.merged_content
            vector = _embed(embedding_client, content)
            if len(vector) != target["embedding_dim"]:
                raise EmbeddingError("invalid_response")
            category = target["category"]

        values = {
            "memory_id": memory_id, "category": category, "content": content,
            "confidence": candidate.confidence, "embedding_model": model_key,
            "embedding_dim": len(vector), "embedding_json": vector,
        }
        mutations.append({**values, "decision": decision.decision, "row_version": expected_version})
        working[memory_id] = {**values, "row_version": expected_version + 1}
    return mutations


def _process_job(store, job, llm_client, embedding_client, lost) -> None:
    base_version, rows = store.snapshot(job)
    threshold = float(env("MEMORY_SIMILARITY_THRESHOLD", "0.9"))
    if not 0 < threshold <= 1:
        raise ValueError("记忆相似度阈值必须在 (0, 1] 内")
    extraction = llm_client.request("extract", _extract_payload(job["payload"]), ExtractedMemories)
    candidates = [candidate for candidate in extraction.memories
                  if not candidate.is_temporary and candidate.confidence >= 80]
    vectors = []
    for candidate in candidates:
        if lost.is_set():
            return
        vectors.append(_embed(embedding_client, candidate.content))
    for attempt in range(_MAX_CONFLICT_RETRIES + 1):
        if lost.is_set():
            return
        if attempt:
            base_version, rows = store.snapshot(job)
        mutations = _build_mutations(llm_client, embedding_client, candidates, vectors, rows, threshold, lost)
        if lost.is_set() or store.commit(job, base_version, mutations):
            return
    store.fail(job, "scope_version_conflict")


def process_one_memory_job(store, llm_client, embedding_client) -> bool:
    """领取并处理一条作业。返回 False 表示队列无工作。"""
    if memory_interceptor.get() is not None and isinstance(store, MySQLMemoryStore):
        return False
    job = store.claim()
    if job is None:
        return False
    done, lost = threading.Event(), threading.Event()
    heartbeat = threading.Thread(target=_lease_heartbeat, args=(store, job, done, lost),
                                 daemon=True, name="memory-lease-heartbeat")
    heartbeat.start()
    try:
        _process_job(store, job, llm_client, embedding_client, lost)
    except Exception as error:
        if isinstance(error, InvalidMemoryDecision):
            code = "invalid_memory_decision"
        elif isinstance(error, (MemoryModelError, EmbeddingError)):
            code = error.code
        else:
            code = "processing_error"
        logger.warning("memory job failed job_id=%s code=%s", job["job_id"], code)
        if not lost.is_set():
            store.fail(job, code)
    finally:
        done.set()
        heartbeat.join()
    return True


def run_worker(stop: threading.Event | None = None) -> None:
    """启用时低频轮询 MySQL。停止后结束在途任务，再退出进程。"""
    if env("TRAVEL_MEMORY_ENABLED", "0") != "1" or memory_interceptor.get() is not None:
        return
    stop = stop or threading.Event()
    store = MySQLMemoryStore()
    model, embedding = MemoryModelClient(), EmbeddingClient()
    while not stop.is_set():
        try:
            if process_one_memory_job(store, model, embedding):
                continue
        except Exception:
            logger.warning("memory worker could not access job storage")
        stop.wait(_EMPTY_POLL_SECONDS)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    stopping = threading.Event()
    signal.signal(signal.SIGINT, lambda *_: stopping.set())
    signal.signal(signal.SIGTERM, lambda *_: stopping.set())
    run_worker(stopping)
