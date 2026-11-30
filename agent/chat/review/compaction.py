"""审核交接摘要与过期工具结果的模型上下文压缩。"""

import json
import logging
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from agent.chat.review.history import HistoryTurn, project_history
from service.config import get_env_or_dotenv
from service.utils import replay_hooks

logger = logging.getLogger(__name__)

ShortText = Annotated[str, StringConstraints(max_length=50)]
RejectedText = Annotated[str, StringConstraints(max_length=40)]


class SessionHandoffSummary(BaseModel):
    """仅承载当前审核会话的交接事实。"""

    model_config = ConfigDict(strict=True, extra="forbid")

    task_goal: Annotated[str, StringConstraints(max_length=120)]
    completed_actions: list[ShortText] = Field(max_length=6)
    session_constraints: list[ShortText] = Field(max_length=5)
    rejected_options: list[RejectedText] = Field(max_length=8)
    next_steps: list[ShortText] = Field(max_length=4)


def _positive_setting(name: str, default: int) -> int:
    try:
        value = int(get_env_or_dotenv(name, str(default)))
    except ValueError:
        return default
    return value if value > 0 else default


def compression_enabled() -> bool:
    return get_env_or_dotenv("TRAVEL_CONTEXT_COMPRESSION_ENABLED", "1") == "1"


def summary_enabled() -> bool:
    return compression_enabled() and get_env_or_dotenv("TRAVEL_SESSION_SUMMARY_ENABLED", "0") == "1"


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _redact(value):
    """保持 JSON 数据与结构，仅清理字符串字段。"""
    from service.travel.memory import redact_memory_text

    if isinstance(value, str):
        return redact_memory_text(value, replacement="").strip()
    if isinstance(value, list):
        return [_redact(item) for item in value]
    if isinstance(value, dict):
        return {key: _redact(item) for key, item in value.items()}
    return value


def clean_summary(summary: SessionHandoffSummary, *, max_chars: int) -> dict:
    """保留完整 Schema，按优先级缩减至可序列化的字符预算。"""
    result = _redact(summary.model_dump())
    for key, value in result.items():
        if isinstance(value, list):
            result[key] = [entry for entry in value if entry]
    for key in ("next_steps", "completed_actions", "rejected_options", "session_constraints"):
        while result[key] and len(_json(result)) > max_chars:
            result[key].pop()
    while result["task_goal"] and len(_json(result)) > max_chars:
        result["task_goal"] = result["task_goal"][:-1]
    if len(_json(result)) > max_chars:
        raise ValueError("REVIEW_SUMMARY_MAX_CHARS cannot fit the summary schema")
    if not any(result.values()):
        raise ValueError("Empty summary cannot replace original dialogue")
    return result


def _summary_snapshot(store, key) -> tuple[int, dict | None]:
    row = store.get_summary(key)
    if row is None:
        return 0, None
    mark, value = row
    return mark, clean_summary(SessionHandoffSummary.model_validate(value),
                               max_chars=_positive_setting("REVIEW_SUMMARY_MAX_CHARS", 500))


def load_history(store, key) -> tuple[dict | None, int, list[HistoryTurn]]:
    """读取已验证的交接单和全部水位后原文；摘要延迟时继续提供待摘要轮次。"""
    if not summary_enabled() or not hasattr(store, "get_summary"):
        return None, 0, [HistoryTurn(*row) for row in store.recent(key, 8)]
    replay = replay_hooks.memory_interceptor.get()
    summary_store = replay if replay is not None else store
    watermark, summary = 0, None
    if hasattr(summary_store, "get_summary"):
        try:
            watermark, summary = _summary_snapshot(summary_store, key)
        except Exception as exc:
            logger.warning("review.summary_read_failed", extra={"error_class": type(exc).__name__})
    return summary, watermark, [HistoryTurn(*row) for row in store.recent(key, None, after_id=watermark)]


def update_session_summary(store, key, *, model=None) -> None:
    """后台合并最早的待摘要批次；外部模型调用位于 MySQL 事务之外。"""
    if not summary_enabled() or replay_hooks.memory_interceptor.get() is not None:
        return
    if not hasattr(store, "upsert_summary"):
        return
    try:
        keep = _positive_setting("REVIEW_HISTORY_KEEP_RECENT_TURNS", 4)
        batch = _positive_setting("REVIEW_SUMMARY_BATCH_TURNS", 6)
        max_chars = _positive_setting("REVIEW_SUMMARY_MAX_CHARS", 500)
        previous = -1
        while summary_enabled():
            watermark, prior = _summary_snapshot(store, key)
            if watermark <= previous:
                return
            previous = watermark
            rows = store.recent(key, keep + batch, after_id=watermark, oldest=True)
            if len(rows) < keep + batch:
                return
            covered = [HistoryTurn(*row) for row in rows[:batch]]
            dialogue = project_history(covered, keep_details=batch)
            payload = {"prior_summary": prior, "turns": [
                {"user_text": turn.user, "assistant_text": turn.assistant, **turn.context} for turn in dialogue
            ]}
            if model is None:
                from service.travel.memory_model import MemoryModelClient
                model = MemoryModelClient()
            result = model.request("review_summary", _redact(payload), SessionHandoffSummary)
            summary = clean_summary(SessionHandoffSummary.model_validate(result), max_chars=max_chars)
            store.upsert_summary(key, covered[-1].turn_id, summary)
    except Exception as exc:
        logger.warning("review.summary_update_failed", extra={"error_class": type(exc).__name__})


def _tool_payload(message: dict) -> dict:
    try:
        payload = json.loads(message.get("content", ""))
    except (TypeError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def compact_loop_messages(messages: list[dict], *, version_advanced: bool) -> int:
    """压缩过期版本工具正文及超预算时的早期工具载荷，保持消息顺序与 tool_call_id 配对。"""
    if not compression_enabled():
        return 0
    tools = [(index, entry) for index, entry in enumerate(messages) if entry.get("role") == "tool"]
    if len(tools) <= 2:
        return 0
    max_chars = _positive_setting("REVIEW_LOOP_MAX_CHARS", 12_000)
    over_char_budget = len(_json(messages)) > max_chars
    if (not version_advanced and len(tools) <= _positive_setting("REVIEW_LOOP_TOOL_COMPACT_COUNT", 4)
            and not over_char_budget):
        return 0
    last_commit = -1
    for index, entry in reversed(tools):
        if entry.get("tool_name") != "apply_review_changes":
            continue
        payload = _tool_payload(entry)
        data = payload.get("data")
        if payload.get("ok") is True and isinstance(data, dict) and data.get("status") == "committed":
            last_commit = index
            break
    count = 0
    # 1. 版本推进后，优先压缩提交点之前已过期的只读/搜索结果。
    for index, entry in tools[:-2]:
        if index >= last_commit:
            break
        name = entry.get("tool_name", "")
        if not name.startswith(("read_review_", "search_")):
            continue
        payload = _tool_payload(entry)
        if payload.get("ok") is not True or payload.get("compacted"):
            continue
        entry["content"] = _json({"ok": True, "compacted": True, "tool": name, "stale": True})
        count += 1
    # 2. 即使尚未提交修改，总字符超出上限时也压缩更早期的冗余只读/搜索/失败工具正文，
    #    但保留最近 2 条完整结果与有效候选 ID，不破坏当前版本证据。
    if len(_json(messages)) > max_chars:
        for index, entry in tools[:-2]:
            if len(_json(messages)) <= max_chars:
                break
            name = entry.get("tool_name", "")
            if not name.startswith(("read_review_", "search_")):
                continue
            payload = _tool_payload(entry)
            if payload.get("compacted"):
                continue
            if payload.get("ok") is False:
                error_code = (payload.get("error") or {}).get("code") if isinstance(payload.get("error"), dict) else None
                entry["content"] = _json({"ok": False, "compacted": True, "tool": name, "error_code": error_code})
                count += 1
            elif payload.get("ok") is True:
                data = payload.get("data")
                candidates = data.get("candidates") if isinstance(data, dict) else None
                if isinstance(candidates, list):
                    slim = [
                        {k: item[k] for k in ("place_id", "name", "travel_mode", "travel_minutes", "walk_minutes")
                         if item.get(k) is not None}
                        for item in candidates if isinstance(item, dict) and item.get("place_id")
                    ]
                    entry["content"] = _json({"ok": True, "compacted": True, "tool": name, "candidates": slim})
                else:
                    entry["content"] = _json({"ok": True, "compacted": True, "tool": name, "stale": False})
                count += 1
    return count
