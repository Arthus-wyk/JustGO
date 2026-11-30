"""跨 Run 的审核对话历史：只把脱敏的历史摘要交给模型。

历史记录只用于指代消解和语义理解，绝不恢复上一 Run 的 EvidenceLedger。
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class HistoryTurn:
    user: str
    assistant: str
    context: dict[str, Any]
    turn_id: int = 0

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
        "travel_mode": item.get("travel_mode"),
        "travel_minutes": item.get("travel_minutes"),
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
    for field in ("day", "item_id", "anchor_item_id", "category", "query", "travel_mode", "radius_meters"):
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
        event["result"] = {k: payload.get(k) for k in ("walk_minutes", "travel_mode", "travel_minutes") if payload.get(k) is not None}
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


def _compact_candidate_block(block: dict) -> dict:
    """只保留指代所需的候选顺序和名称，候选 ID 仅在本轮账本中有效。"""
    category = block.get("category")
    candidates = []
    for index, item in enumerate(block.get("candidates", [])[:8], 1):
        if not isinstance(item, dict) or not item.get("name"):
            continue
        candidate = _safe_candidate(item, item.get("index", index))
        if category:
            candidate["category"] = category
        candidates.append(candidate)
    return {"kind": "candidates", "category": category, "city": block.get("city"),
            "anchor_item_id": block.get("anchor_item_id"), "candidates": candidates,
            "historical_only": True}


def project_history(turns: list[HistoryTurn], *, keep_details: int = 2) -> list[HistoryTurn]:
    """缩小模型历史投影，过滤无有效上下文的纯系统失败轮，原始记录留在数据库。"""
    usable = [
        turn for turn in turns
        if not (
            turn.context.get("status") == "failed"
            and not turn.context.get("resolved_intent")
            and not turn.context.get("blocks")
            and not turn.context.get("tool_events")
        )
    ]
    projected = []
    detail_start = max(0, len(usable) - keep_details)
    for index, turn in enumerate(usable):
        source = turn.context
        context = {key: source[key] for key in ("status", "resolved_intent") if key in source}
        if index >= detail_start:
            blocks = [
                _compact_candidate_block(block) if block.get("kind") == "candidates" else block
                for block in source.get("blocks", [])
                if isinstance(block, dict) and block.get("kind") != "day"
            ]
            events = [event for event in source.get("tool_events", []) if isinstance(event, dict)]
            if not any(block.get("kind") == "candidates" and block.get("candidates") for block in blocks):
                result = next((
                    event["result"] for event in reversed(events)
                    if isinstance(event.get("result"), dict) and event["result"].get("candidates")
                ), None)
                if result:
                    blocks.append(_compact_candidate_block(result))
            if blocks:
                context["blocks"] = blocks
            # 查询结果可能已出现在交付块中，仅留有独立语义的动作及步行核验。
            independent_events = [event for event in events
                                  if event.get("tool") in {"apply_review_changes", "estimate_review_walk"}]
            if independent_events:
                context["tool_events"] = independent_events
        projected.append(HistoryTurn(turn.user, turn.assistant, context, turn.turn_id))
    return projected
