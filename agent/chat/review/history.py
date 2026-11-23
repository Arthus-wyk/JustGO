"""跨 Run 的审核对话历史：SQLite 持久化；只把脱敏的历史摘要交给模型。

历史记录只用于指代消解和语义理解，绝不恢复上一 Run 的 EvidenceLedger。
SQLite 是单机参考实现；多实例部署时应替换为业务数据库实现。
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class HistoryTurn:
    user: str
    assistant: str
    context: dict[str, Any]

    def as_messages(self) -> list[dict[str, str]]:
        # 必须使用对话角色；历史工具结果不能直接作为孤立的 role=tool 重放。
        summary = json.dumps(self.context, ensure_ascii=False, separators=(",", ":"))
        return [
            {"role": "user", "content": self.user},
            {"role": "assistant", "content": f"{self.assistant}\n[上轮结果摘要，非本轮可信证据]\n{summary}"},
        ]


def _safe_candidate(item: Any, index: int) -> dict[str, Any]:
    if not isinstance(item, dict):
        return {}
    # 不保存 pl_xxx 为可执行权限凭证；跨 Run 必须重新查找并生成新的引用。
    return {key: value for key, value in {
        "index": index,
        "name": item.get("name"),
        "walk_minutes": item.get("walk_minutes"),
        "cost_per_person": item.get("cost_per_person"),
    }.items() if value is not None}


def _safe_block(block: dict) -> dict[str, Any] | None:
    kind = block.get("kind")
    if kind == "candidates":
        return {
            "kind": "candidates",
            "city": block.get("city"),
            "category": block.get("category"),
            "anchor_item_id": block.get("anchor_item_id"),
            "candidates": [_safe_candidate(value, index) for index, value in
                           enumerate(block.get("candidates", [])[:8], start=1)],
            "historical_only": True,
        }
    if kind == "day":
        return {"kind": "day", "day": block.get("day"),
                "items": [{key: item.get(key) for key in ("item_id", "title", "time_of_day", "duration_minutes")}
                          for item in block.get("items", [])[:30] if isinstance(item, dict)]}
    if kind == "budget":
        return {"kind": "budget", "budget": block.get("budget"), "currency": block.get("currency")}
    if kind == "audit":
        return {"kind": "audit", "estimated_total": block.get("estimated_total"),
                "remaining": block.get("remaining"),
                "issues": [{key: issue.get(key) for key in ("index", "type", "severity", "message")}
                           for issue in block.get("issues", [])[:10] if isinstance(issue, dict)]}
    if kind == "place_detail":
        # 刻意排除 visit_tips / note 等不应进 LLM 上下文的私人备注。
        return {"kind": "place_detail", **{key: block.get(key) for key in
                ("day", "item_id", "duration_minutes", "ticket_required", "estimated_cost", "currency")}}
    if kind == "question":
        return {"kind": "question", "title": str(block.get("title") or "")[:200],
                "multiple": bool(block.get("multiple")),
                "options": [{"index": i, "label": str(opt.get("label") or "")[:100]}
                            for i, opt in enumerate(block.get("options", [])[:8], start=1)
                            if isinstance(opt, dict)]}
    if kind == "task_status":
        return {"kind": "task_status", "tasks": [
            {key: task.get(key) for key in ("kind", "label", "status", "message") if task.get(key) is not None}
            for task in block.get("tasks", [])[:10] if isinstance(task, dict)]}
    # guide, question 等可能包含用户私人自由文本；历史上下文不直接保存原文。
    return None


def safe_tool_event(name: str, arguments: dict, result: dict) -> dict[str, Any]:
    """严格按工具白名单投影结果，不保存未知 payload / 搜索原始响应 / 用户备注。"""
    safe_args: dict[str, Any] = {}
    for field in ("day", "item_id", "anchor_item_id", "category", "query"):
        value = arguments.get(field)
        if isinstance(value, (str, int)):
            safe_args[field] = str(value)[:100] if isinstance(value, str) else value
    if name == "apply_review_changes":
        safe_args["operations"] = [
            {key: op.get(key) for key in ("action", "item_id", "target_day", "day") if op.get(key) is not None}
            for op in arguments.get("operations", [])[:24] if isinstance(op, dict)]

    status = result.get("status")
    event: dict[str, Any] = {"tool": name, "status": status, "arguments": safe_args}
    payload = result.get("data")
    if not isinstance(payload, dict):
        payload = {}
    if name in {"search_and_pick", "search_review_place_name", "search_review_places"}:
        event["result"] = {
            "category": payload.get("category"),
            "city": payload.get("city"),
            "candidates": [_safe_candidate(p, i) for i, p in
                           enumerate(payload.get("candidates", [])[:8], 1) if isinstance(p, dict)],
        }
    elif name == "apply_review_changes":
        event["result"] = {k: payload.get(k) for k in ("status", "operation_count")}
    elif name.startswith("read_review_"):
        projected = _safe_block(payload)
        if projected:
            event["result"] = projected
    elif name == "estimate_review_walk":
        event["result"] = {"walk_minutes": payload.get("walk_minutes")}
    # 错误只用于历史解释，不推送原始异常或内部 stack trace。
    if status == "error":
        error = result.get("error")
        if isinstance(error, dict):
            event["error_code"] = error.get("code")
    return event


def build_context(reply: dict, tool_events: list[dict], rewritten_prompt: str | None) -> dict[str, Any]:
    blocks = []
    for block in reply.get("blocks", [])[:20]:
        if isinstance(block, dict) and (safe := _safe_block(block)) is not None:
            blocks.append(safe)
    return {
        "status": reply.get("status"),
        "resolved_intent": rewritten_prompt[:1000] if rewritten_prompt else None,
        "plan_version_at_reply": reply.get("plan_version"),
        "blocks": blocks,
        "tool_events": tool_events[-14:],
    }


class SQLiteConversationHistory:
    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        if self.path == ":memory:":
            raise ValueError("Use a file-backed SQLite database for persistent conversation history")
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS review_conversation_turns (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    actor_id TEXT NOT NULL,
                    plan_id TEXT NOT NULL,
                    conversation_id TEXT NOT NULL,
                    message_id TEXT NOT NULL,
                    request_digest TEXT NOT NULL,
                    user_text TEXT NOT NULL,
                    assistant_text TEXT NOT NULL,
                    context_json TEXT NOT NULL,
                    reply_json TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE (actor_id, plan_id, conversation_id, message_id)
                )
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_review_turns_conversation
                ON review_conversation_turns(actor_id, plan_id, conversation_id, id)
            """)

    @contextmanager
    def _connect(self):
        conn = sqlite3.connect(self.path, timeout=10)
        try:
            conn.execute("PRAGMA busy_timeout=10000")
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def find_reply(self, key: tuple[str, str, str], message_id: str) -> tuple[str, dict] | None:
        with self._connect() as conn:
            row = conn.execute("""
                SELECT request_digest, reply_json FROM review_conversation_turns
                WHERE actor_id=? AND plan_id=? AND conversation_id=? AND message_id=?
            """, (*key, message_id)).fetchone()
        return (row[0], json.loads(row[1])) if row else None

    def recent(self, key: tuple[str, str, str], limit: int = 8) -> list[HistoryTurn]:
        with self._connect() as conn:
            rows = conn.execute("""
                SELECT user_text, assistant_text, context_json FROM review_conversation_turns
                WHERE actor_id=? AND plan_id=? AND conversation_id=?
                ORDER BY id DESC LIMIT ?
            """, (*key, limit)).fetchall()
        return [HistoryTurn(user, assistant, json.loads(context))
                for user, assistant, context in reversed(rows)]

    def append(self, key: tuple[str, str, str], message_id: str, digest: str,
               user_text: str, reply: dict, tool_events: list[dict],
               rewritten_prompt: str | None) -> None:
        # 完整 reply 仅用于幂等重放，可能含当前用户有权查看的详情。
        # 存储目录必须按包含私人行程数据的数据库进行权限、备份和保留策略管理。
        context = build_context(reply, tool_events, rewritten_prompt)
        with self._connect() as conn:
            conn.execute("""
                INSERT INTO review_conversation_turns
                (actor_id, plan_id, conversation_id, message_id, request_digest,
                 user_text, assistant_text, context_json, reply_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (*key, message_id, digest, user_text, str(reply.get("message") or ""),
                  json.dumps(context, ensure_ascii=False), json.dumps(reply, ensure_ascii=False)))
