"""把审核会话及父子执行段写入现有运行日志，诊断数据不参与推理。"""

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from hashlib import sha256
from pathlib import Path
from time import perf_counter
from uuid import uuid4

from agent.chat.review.questions import ReviewPaused
from service.utils.runtime_log import RunTrace, record_event, trace_run
from service.utils.transcript_log import TranscriptLogger

_agent = ContextVar("review_log_agent", default=None)


def review_trace(actor: str, plan_id: str, conversation_id: str, text: str):
    """每次消息/确认各为一轮，同一行程会话合并展示；不同操作者和行程分开。"""
    identity = sha256(repr((actor, plan_id, conversation_id)).encode()).hexdigest()[:32]
    transcript = TranscriptLogger(Path(__file__).resolve().parents[3], session_id=f"review-{identity}")
    return trace_run(transcript, model="", text=text, metadata={
        "source": "review", "planId": plan_id, "conversationId": conversation_id})


def finish_review_trace(trace: RunTrace, result: dict) -> None:
    status = {"done": "completed", "preview": "needs_input", "clarify": "needs_input", "waiting_user": "needs_input", "cancelled": "cancelled", "expired": "interrupted", "stale": "interrupted"}.get(result["status"], "failed")
    if result.get("error") in {"BUDGET_EXHAUSTED", "MAP_BUDGET_EXHAUSTED"}:
        status = "limit_reached"
    record_event("review_result", {"reviewRunId": result.get("run_id"), "status": result["status"],
        "error": result.get("error"), "usage": result.get("usage"),
        "blockKinds": [block["kind"] for block in result.get("blocks", [])]})
    trace.finish(status, result.get("message", ""))


def agent_fields() -> dict:
    return _agent.get() or {}


@contextmanager
def trace_agent(role: str):
    """保留每段 Agent 的独立编号和父子关系，异常/取消也有收尾事件。"""
    parent = _agent.get()
    fields = {"role": role, "agentId": uuid4().hex, "parentAgentId": parent["agentId"] if parent else None}
    token = _agent.set(fields)
    started = perf_counter()
    record_event("agent_start", fields)
    try:
        yield
    except BaseException as exc:
        record_event("agent_end", {**fields, "status": "needs_input" if isinstance(exc, ReviewPaused) else "cancelled" if isinstance(exc, asyncio.CancelledError) else "failed",
            "errorType": type(exc).__name__, "durationMs": (perf_counter() - started) * 1000})
        raise
    else:
        record_event("agent_end", {**fields, "status": "completed", "durationMs": (perf_counter() - started) * 1000})
    finally:
        _agent.reset(token)
