from copy import deepcopy

from agent.planning.planner import run_planning_action
from service.storage import planning_jobs, review_checkpoints, review_undo
from service.storage.travel_db import get_plan
from service.travel.itinerary_audit import audit_plan
from service.travel.memory_audit import manual_edit_logging_enabled, record_manual_edit
from service.travel.planning import REVIEW_EDIT_STAGES, update_legacy_activity_details, validate_budget
from service.utils.model_client import validate_model
from service.utils.replay_hooks import review_commit_interceptor


REVIEW_ACTIONS = frozenset({"review_changes", "optimize_routes", "recalculate_routes", "confirm"})


# ============试算审核变更 ============
def preview_review_action(plan: dict, action: str, payload: dict) -> dict:
    """Compute an audit operation against a snapshot without persisting it."""
    recalculate_candidates = action == "candidates" and plan.get("planning", {}).get("stage") in REVIEW_EDIT_STAGES
    if action not in REVIEW_ACTIONS and not recalculate_candidates:
        raise ValueError("不支持的路线审核操作")
    if "plan_version" in payload:
        matches = payload["plan_version"] == planning_jobs.fingerprint(plan)
    else:
        matches = action in {"recalculate_routes", "confirm"} or recalculate_candidates or payload.get("base_plan") == plan
    if not matches:
        raise planning_jobs.PlanConflict("行程已在其他页面修改，请重新读取后保存")

    operations = payload.get("operations")
    if (action != "review_changes" or plan.get("planning", {}).get("stage") not in REVIEW_EDIT_STAGES
            or not isinstance(operations, list) or not 1 <= len(operations) <= 1000
            or not all(isinstance(operation, dict) and isinstance(operation.get("payload"), dict)
                       for operation in operations)):
        return run_planning_action(plan, action, payload)

    if "model" in payload:
        validate_model(payload["model"])
    budget = plan["budget"]
    legacy_edits = []
    for edit in operations:
        name, values = edit.get("action"), edit["payload"]
        if name == "update_budget":
            budget = validate_budget(values.get("budget"))
        elif name == "update_activity" and "day_departures" not in plan["planning"] and "time_of_day" not in values:
            legacy_edits.append((values.get("activity_id", ""), values))
        else:
            return run_planning_action(plan, action, payload)
    updated = update_legacy_activity_details(plan, legacy_edits) if legacy_edits else deepcopy(plan)
    updated["budget"] = budget
    return {"plan": updated, "audit": audit_plan(updated), "trace": []}


# ============验收试算结果 ============
def review_acceptance(original: dict, outcome: dict) -> dict:
    audit = outcome.get("audit") or audit_plan(outcome["plan"])
    existing = {
        (issue["type"], repr(issue.get("target")), issue.get("message"))
        for issue in audit_plan(original)["issues"] if issue["severity"] == "high"
    }
    blockers = [
        issue for issue in audit["issues"] if issue["severity"] == "high"
        and (issue["type"], repr(issue.get("target")), issue.get("message")) not in existing
    ]
    return {
        "accepted": not blockers and outcome.get("optimization_applied", True),
        "blocking_issues": blockers,
        "audit": audit,
    }


def _budget_only(action: str, payload: dict) -> bool:
    operations = payload.get("operations", ())
    return action == "review_changes" and bool(operations) and all(edit["action"] == "update_budget" for edit in operations)


def commit_review_preview(key: review_checkpoints.ReviewCommitKey, action: str, payload: dict,
                          updated: dict, response: dict, *, intent: review_undo.EditIntent | None = None) -> dict:
    """确认时保存共享试算已展示的行程，避免再次计算得到不同路线或时刻。"""
    return review_checkpoints.commit_review_preview(key, updated, response,
                                                    budget_only=_budget_only(action, payload), intent=intent)


def commit_review_changes(key: review_checkpoints.ReviewCommitKey, action: str, payload: dict,
                          updated: dict, response: dict, *, intent: review_undo.EditIntent | None = None,
                          original: dict | None = None) -> tuple[dict, dict]:
    """直接修改工具使用事务内读回快照，避免更新版本时混入其他并发写入。"""
    interceptor = review_commit_interceptor.get()
    if interceptor is not None:
        receipt, saved = interceptor(
            key, action, payload, updated, response,
            budget_only=_budget_only(action, payload), intent=intent,
        )
    else:
        receipt, saved = review_checkpoints.commit_review_changes(key, updated, response,
                                                                 budget_only=_budget_only(action, payload), intent=intent)
    if saved is None or planning_jobs.fingerprint(saved) != receipt["plan_version"]:
        raise planning_jobs.PlanConflict("已保存的行程又发生变化，请重新读取。")
    if original is not None and interceptor is None:
        ref = (receipt.get("undo_card") or {}).get("action_id") or key.draft_id
        record_manual_edit(key.actor_id, key.plan_id, original, saved, source="review_assistant", action=action,
                           operations=payload.get("operations"), commit_ref=ref, event_id=key.draft_id)
    return receipt, saved


# ============保存审核变更 ============
def save_review_action(plan: dict, action: str, payload: dict, *, require_acceptance: bool = False,
                       intent: review_undo.EditIntent | None = None) -> dict:
    """Persist the shared preview, optionally recording an eligible undo card."""
    outcome = preview_review_action(plan, action, payload)
    if require_acceptance:
        acceptance = review_acceptance(plan, outcome)
        if not acceptance["accepted"]:
            return {**outcome, **acceptance}
    if not outcome.get("optimization_applied", True):
        return {**outcome, "plan": plan}
    plan_id = plan["plan_id"]
    if intent:
        saved, card = review_undo.save(plan_id, intent, outcome["plan"])
        ref = card["action_id"] if card else None
        record_manual_edit(intent.actor_id, plan_id, plan, saved, source="review_ui", action=action,
                           operations=payload.get("operations"), commit_ref=ref, event_id=ref)
        return {**outcome, "plan": saved, "audit": audit_plan(saved), "undo_card": card}
    options = {}
    if _budget_only(action, payload):
        options["budget_only"] = True
    elif action == "review_changes" and outcome["plan"] == plan:
        options["skip_unchanged"] = True
    if manual_edit_logging_enabled():
        options["return_snapshot"] = True
    saved = planning_jobs.save_review_changes(plan_id, plan, outcome["plan"], **options)
    error = None
    if not options.get("return_snapshot"):
        saved, error = get_plan(plan_id)
    if error or saved is None:
        raise RuntimeError("修改已保存，但读取结果失败，请重新读取核实")
    record_manual_edit("local", plan_id, plan, saved, source="review_ui", action=action,
                       operations=payload.get("operations"))
    return {**outcome, "plan": saved}
