"""Commit a chat-linked manual change and restore its exact persisted values."""

import json
from dataclasses import dataclass
from typing import Literal

from service.storage.planning_jobs import PlanConflict, fingerprint, transaction, write_review_changes
from service.storage.review_checkpoints import ensure_review_checkpoints
from service.storage.travel_db import row_to_plan
from service.travel.memory_audit import record_manual_edit
from uuid import NAMESPACE_URL, uuid5

_COLUMNS = ("budget", "itinerary", "routes", "planning")
_CONFLICT = "行程已更新，或撤回卡已失效。请重新读取行程。"


@dataclass(frozen=True)
class EditIntent:
    action_id: str
    actor_id: str
    conversation_id: str
    plan_version: str
    kind: Literal["budget", "activity"]
    activity_id: str | None = None


def _business_version(plan: dict) -> str:
    return fingerprint({key: value for key, value in plan.items() if key != "updated_at"})


def _read_row(cursor, plan_id: str, *, lock: bool = False) -> dict:
    query = "SELECT * FROM travel_plans WHERE plan_id=%s"
    cursor.execute(query + (" FOR UPDATE" if lock else ""), (plan_id,))
    row = cursor.fetchone()
    if not row:
        raise PlanConflict(_CONFLICT)
    return row


def _write_columns(cursor, plan_id: str, values: dict) -> None:
    assignments = ",".join(f"{key}=%s" for key in _COLUMNS if key in values)
    cursor.execute(f"UPDATE travel_plans SET {assignments},updated_at="
                   "GREATEST(UTC_TIMESTAMP(),updated_at + INTERVAL 1 SECOND) WHERE plan_id=%s",
                   (*[values[key] for key in _COLUMNS if key in values], plan_id))


def _summary(intent: EditIntent, original: dict, saved: dict) -> list[dict]:
    if intent.kind == "budget":
        return [{"field": "预算", "before": original["budget"], "after": saved["budget"]}]
    before, after = (
        next((item for item in plan.get("planning", {}).get("activities", ())
              if item.get("id") == intent.activity_id), {})
        for plan in (original, saved)
    )
    changes = [{"field": label, "before": before.get(key), "after": after.get(key)}
               for key, label in (("duration_minutes", "停留分钟"), ("estimated_cost", "预计费用"))
               if before.get(key) != after.get(key)]
    if before.get("ticket_required") != after.get("ticket_required"):
        ticket = {None: "待确认", True: "需要", False: "不需要"}
        changes.append({"field": "门票", "before": ticket[before.get("ticket_required")],
                        "after": ticket[after.get("ticket_required")]})
    if before.get("visit_tips") != after.get("visit_tips"):
        changes.append({"field": "停留注意事项已修改"})
    return changes


def save(plan_id: str, intent: EditIntent, updated: dict) -> tuple[dict, dict | None]:
    """Persist an eligible single edit and its undo card in the same transaction."""
    ensure_review_checkpoints()
    with transaction() as conn, conn.cursor() as cursor:
        row = _read_row(cursor, plan_id, lock=True)
        return save_locked_edit(cursor, plan_id, row, row_to_plan(row), intent, updated)


def save_locked_edit(cursor, plan_id: str, row: dict, original: dict, intent: EditIntent,
                     updated: dict) -> tuple[dict, dict | None]:
    """Record an undo-eligible edit under an already acquired plan row lock."""
    if (fingerprint(original) != intent.plan_version
            or original.get("planning", {}).get("stage") not in {"review", "confirmed"}):
        raise PlanConflict(_CONFLICT)
    budget_only = intent.kind == "budget"
    if (budget_only and original["budget"] == updated["budget"]) or (
        not budget_only and (original == updated or _business_version(original) == _business_version(updated))
    ):
        return original, None
    write_review_changes(cursor, plan_id, updated, budget_only=budget_only)
    saved = row_to_plan(_read_row(cursor, plan_id))
    if _business_version(original) == _business_version(saved):
        return saved, None
    card = {"action_id": intent.action_id, "kind": intent.kind, "plan_version": fingerprint(saved),
            "status": "ready", "changes": _summary(intent, original, saved)}
    columns = ("budget",) if budget_only else _COLUMNS
    state = {"actor_id": intent.actor_id, "card": card, "before": {key: row[key] for key in columns},
             "original_business_version": _business_version(original)}
    cursor.execute("DELETE FROM review_checkpoints WHERE expires_at <= UTC_TIMESTAMP() LIMIT 100")
    cursor.execute("""INSERT INTO review_checkpoints VALUES
                   (%s,%s,%s,'undo_ready',%s,UTC_TIMESTAMP() + INTERVAL 1 DAY)""",
                   (intent.action_id, plan_id, intent.conversation_id, json.dumps(state, ensure_ascii=False, default=str)))
    return saved, card


def undo(plan_id: str, actor_id: str, conversation_id: str, action_id: str, plan_version: str) -> dict:
    """Restore an unchanged draft exactly once, with a replayable receipt."""
    ensure_review_checkpoints()
    with transaction() as conn, conn.cursor() as cursor:
        current = row_to_plan(_read_row(cursor, plan_id, lock=True))
        cursor.execute("""SELECT status,state_json FROM review_checkpoints
                       WHERE checkpoint_id=%s AND plan_id=%s AND conversation_id=%s
                       AND status IN ('undo_ready','undo_done') AND expires_at > UTC_TIMESTAMP() FOR UPDATE""",
                       (action_id, plan_id, conversation_id))
        row = cursor.fetchone()
        if not row:
            raise PlanConflict(_CONFLICT)
        state = json.loads(row["state_json"])
        if state["actor_id"] != actor_id or state["card"]["plan_version"] != plan_version:
            raise PlanConflict(_CONFLICT)
        if row["status"] == "undo_done":
            return state["receipt"]
        if (current.get("planning", {}).get("stage") not in {"review", "confirmed"}
                or fingerprint(current) != plan_version):
            raise PlanConflict(_CONFLICT)
        _write_columns(cursor, plan_id, state["before"])
        restored = row_to_plan(_read_row(cursor, plan_id))
        if _business_version(restored) != state["original_business_version"]:
            raise PlanConflict(_CONFLICT)
        receipt = {"action_id": action_id, "status": "undone", "plan_version": fingerprint(restored)}
        completed = {"actor_id": actor_id, "card": state["card"], "receipt": receipt}
        cursor.execute("UPDATE review_checkpoints SET status='undo_done',state_json=%s WHERE checkpoint_id=%s",
                       (json.dumps(completed, ensure_ascii=False), action_id))
    event_id = uuid5(NAMESPACE_URL, f"travel-review-undo:{actor_id}:{plan_id}:{action_id}").hex
    record_manual_edit(actor_id, plan_id, current, restored, source="review_undo", action="undo",
                       commit_ref=action_id, event_id=event_id)
    return receipt


def cards(plan_id: str, actor_id: str, conversation_id: str) -> list[dict]:
    """Read public cards without exposing saved draft values."""
    ensure_review_checkpoints()
    with transaction() as conn, conn.cursor() as cursor:
        current = row_to_plan(_read_row(cursor, plan_id))
        version = fingerprint(current)
        cursor.execute("""SELECT status,state_json FROM review_checkpoints
                       WHERE plan_id=%s AND conversation_id=%s AND status IN ('undo_ready','undo_done')
                       AND expires_at > UTC_TIMESTAMP() ORDER BY expires_at DESC,checkpoint_id LIMIT 50""",
                       (plan_id, conversation_id))
        cards = []
        for row in cursor.fetchall():
            state = json.loads(row["state_json"])
            if state["actor_id"] != actor_id:
                continue
            card = state["card"]
            status = ("undone" if row["status"] == "undo_done" else "ready"
                      if card["plan_version"] == version
                      and current.get("planning", {}).get("stage") in {"review", "confirmed"}
                      else "stale")
            cards.append({**card, "status": status})
        return cards
