"""Trajectory, cost, and itinerary quality metric extraction for offline evaluation."""

from __future__ import annotations

from collections import Counter, defaultdict
from typing import Any

from service.travel.itinerary_audit import audit_plan
from service.travel.map_planning import has_coordinates


def _count_issues(audit: dict[str, Any] | None) -> tuple[int, int, int, dict[str, int]]:
    issues = (audit or {}).get("issues") or []
    high = sum(1 for item in issues if item.get("severity") == "high")
    medium = sum(1 for item in issues if item.get("severity") == "medium")
    low = sum(1 for item in issues if item.get("severity") == "low")
    by_type = dict(sorted(Counter(str(item.get("type") or "unknown") for item in issues).items()))
    return high, medium, low, by_type


def _constraint_stats(audit: dict[str, Any] | None) -> dict[str, Any]:
    results = (audit or {}).get("guide_constraints") or []
    hard = [item for item in results if item.get("hard", True)]
    soft = [item for item in results if not item.get("hard", True)]
    hard_ok = sum(1 for item in hard if item.get("satisfied"))
    soft_ok = sum(1 for item in soft if item.get("satisfied"))
    return {
        "hard_constraints_total": len(hard),
        "hard_constraints_satisfied": hard_ok,
        "hard_constraint_pass_rate": round(hard_ok / len(hard), 4) if hard else 1.0,
        "soft_constraints_total": len(soft),
        "soft_constraints_satisfied": soft_ok,
    }


def _place_coverage(plan: dict[str, Any] | None) -> dict[str, int]:
    if not isinstance(plan, dict):
        return {"eligible_places": 0, "scheduled_places": 0, "missing_places": 0, "duplicate_places": 0}
    planning = plan.get("planning") or {}
    pending_ids = {
        x.get("reference_id")
        for x in planning.get("unscheduled_items") or ()
        if x.get("manual_pending")
    }
    eligible = [
        item["id"]
        for item in planning.get("activities") or ()
        if item.get("choice") != "exclude"
        and item.get("category") != "hotel"
        and item.get("id") not in pending_ids
        and has_coordinates(item.get("place"))
    ]
    scheduled_refs = [
        item.get("reference_id")
        for item in plan.get("itinerary") or ()
        if item.get("category") in {"attraction", "food", "other"} and item.get("reference_id")
    ]
    ref_counts = Counter(scheduled_refs)
    eligible_set = set(eligible)
    scheduled_eligible = [ref for ref in scheduled_refs if ref in eligible_set]
    missing = len(eligible_set - set(scheduled_eligible))
    duplicates = sum(count - 1 for ref, count in ref_counts.items() if ref in eligible_set and count > 1)
    return {
        "eligible_places": len(eligible_set),
        "scheduled_places": len(set(scheduled_eligible)),
        "missing_places": missing,
        "duplicate_places": duplicates,
    }


def _route_and_pace_stats(plan: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(plan, dict):
        return {
            "route_count": 0,
            "provisional_route_count": 0,
            "provisional_route_ratio": 0.0,
            "total_travel_minutes": 0,
            "max_day_active_minutes": 0,
        }
    routes = plan.get("routes") or []
    itinerary = plan.get("itinerary") or []
    provisional = sum(1 for r in routes if r.get("source") == "provisional_estimate")
    total_travel = sum(int(r.get("duration_minutes") or 0) for r in routes if not r.get("intercity"))

    by_day_items: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for item in itinerary:
        if isinstance(item.get("day"), int):
            by_day_items[item["day"]].append(item)

    max_day_minutes = 0
    for day, items in by_day_items.items():
        local_items = [x for x in items if x.get("category") in {"attraction", "food", "other"}]
        local_ids = {x.get("item_id") for x in items}
        active = sum(int(x.get("duration_minutes") or 0) for x in local_items) + sum(
            int(r.get("duration_minutes") or 0) for r in routes if r.get("origin_item_id") in local_ids
        )
        max_day_minutes = max(max_day_minutes, active)

    return {
        "route_count": len(routes),
        "provisional_route_count": provisional,
        "provisional_route_ratio": round(provisional / len(routes), 4) if routes else 0.0,
        "total_travel_minutes": total_travel,
        "max_day_active_minutes": max_day_minutes,
    }


def normalize_itinerary(plan: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Build a deterministic, ID-free itinerary summary for structural comparison."""
    if not isinstance(plan, dict):
        return []
    by_day: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for item in plan.get("itinerary") or ():
        if not isinstance(item.get("day"), int):
            continue
        by_day[item["day"]].append(
            {
                "title": str(item.get("title") or ""),
                "category": str(item.get("category") or ""),
                "time_of_day": str(item.get("time_of_day") or ""),
                "day_offset": int(item.get("day_offset") or 0),
                "duration_minutes": int(item.get("duration_minutes") or 0),
            }
        )
    normalized = []
    for day in sorted(by_day):
        stops = sorted(by_day[day], key=lambda s: (s["day_offset"], s["time_of_day"], s["title"]))
        normalized.append({"day": day, "stops": stops})
    return normalized


def _stage_timing(node_timings: list[dict[str, Any]], stage: str) -> float:
    return round(sum(float(item.get("duration_ms") or 0.0) for item in node_timings if item.get("stage") == stage), 2)


def extract_planning_metrics(run_result: dict[str, Any]) -> dict[str, Any]:
    outcome = run_result.get("outcome") or {}
    plan = outcome.get("plan")
    audit = outcome.get("audit")
    if audit is None and isinstance(plan, dict) and plan.get("itinerary"):
        audit = audit_plan(plan)
    high, medium, low, by_type = _count_issues(audit)
    constraints = _constraint_stats(audit)
    coverage = _place_coverage(plan)
    route_pace = _route_and_pace_stats(plan)
    player = run_result.get("player_stats") or {}
    tokens = player.get("tokens") or {}
    timings = run_result.get("node_timings_ms") or []
    trace = outcome.get("trace") or []

    return {
        "status": run_result.get("status", "unknown"),
        "trace_steps": len(trace),
        "attempts": int(outcome.get("attempts") or 0),
        "revision_attempts": int(outcome.get("revision_attempts") or 0),
        "optimization_applied": outcome.get("optimization_applied"),
        "itinerary_items": len((plan or {}).get("itinerary") or []),
        **coverage,
        "high_issues": high,
        "medium_issues": medium,
        "low_issues": low,
        "issue_types": by_type,
        **constraints,
        **route_pace,
        "llm_calls": int(player.get("llm_calls") or 0),
        "amap_calls": int(player.get("amap_calls") or 0),
        "ocr_calls": int(player.get("ocr_calls") or 0),
        "errors_replayed": int(player.get("errors_replayed") or 0),
        "input_tokens": int(tokens.get("input") or 0),
        "output_tokens": int(tokens.get("output") or 0),
        "total_tokens": int(tokens.get("total") or 0),
        "local_duration_ms": float(run_result.get("total_duration_ms") or 0.0),
        "route_stage_ms": _stage_timing(timings, "route_agent"),
        "schedule_stage_ms": _stage_timing(timings, "schedule_agent"),
        "audit_stage_ms": _stage_timing(timings, "audit_agent"),
        "normalized_itinerary": normalize_itinerary(plan),
    }


def extract_review_metrics(run_result: dict[str, Any]) -> dict[str, Any]:
    outcome = run_result.get("outcome") or {}
    turns = outcome.get("turns") or []
    commit_results = outcome.get("commit_results") or []
    final_plan = outcome.get("final_plan")
    final_audit = outcome.get("final_audit")
    if final_audit is None and isinstance(final_plan, dict) and final_plan.get("itinerary"):
        final_audit = audit_plan(final_plan)
    high, medium, low, by_type = _count_issues(final_audit)
    player = run_result.get("player_stats") or {}
    tokens = player.get("tokens") or {}
    usage = outcome.get("usage") or {}

    blocks_valid = all(turn.get("blocks_valid", True) for turn in turns if not turn.get("rejected"))
    normalized_turns = []
    final_turn_status = None
    final_turn_error = None
    for turn in turns:
        reply = turn.get("reply") or {}
        block_kinds = [str(b.get("kind") or "") for b in reply.get("blocks") or ()]
        entry = {
            "turn": turn.get("turn"),
            "rejected": bool(turn.get("rejected")),
            "status": reply.get("status") if reply else None,
            "error": turn.get("error") if turn.get("rejected") else reply.get("error"),
            "block_kinds": block_kinds,
        }
        normalized_turns.append(entry)
        final_turn_status = entry["status"]
        final_turn_error = entry["error"]

    accepted_commits = sum(1 for c in commit_results if c.get("accepted"))
    commit_acceptance_rate = (
        round(accepted_commits / len(commit_results), 4) if commit_results else 1.0
    )

    return {
        "status": run_result.get("status", "unknown"),
        "turn_count": len(turns),
        "final_turn_status": final_turn_status,
        "final_turn_error": final_turn_error,
        "blocks_valid": blocks_valid,
        "commits_count": len(outcome.get("commits") or []) + len(commit_results),
        "commit_acceptance_rate": commit_acceptance_rate,
        "rounds": int(usage.get("rounds") or 0),
        "model_requests": int(usage.get("model_requests") or 0),
        "tool_calls": int(usage.get("tool_calls") or 0),
        "map_requests": int(usage.get("map_requests") or 0),
        "high_issues": high,
        "medium_issues": medium,
        "low_issues": low,
        "issue_types": by_type,
        "llm_calls": int(player.get("llm_calls") or 0),
        "amap_calls": int(player.get("amap_calls") or 0),
        "errors_replayed": int(player.get("errors_replayed") or 0),
        "input_tokens": int(tokens.get("input") or 0),
        "output_tokens": int(tokens.get("output") or 0),
        "total_tokens": int(tokens.get("total") or 0),
        "local_duration_ms": float(run_result.get("total_duration_ms") or 0.0),
        "normalized_turns": normalized_turns,
        "normalized_itinerary": normalize_itinerary(final_plan),
    }


def extract_metrics(run_result: dict[str, Any]) -> dict[str, Any]:
    if run_result.get("workflow") == "review":
        return extract_review_metrics(run_result)
    return extract_planning_metrics(run_result)


def metrics_from_cassette_baseline(cassette: dict[str, Any]) -> dict[str, Any] | None:
    """Convert a cassette's embedded baseline_outcome into the same metric structure."""
    baseline = cassette.get("baseline_outcome")
    if not isinstance(baseline, dict) or not baseline:
        return None
    interactions = cassette.get("interactions") or {}
    llm_entries = interactions.get("llm") or []
    amap_entries = interactions.get("amap") or []
    ocr_entries = interactions.get("ocr") or []
    in_tok = sum(int(((e.get("response") or {}).get("usage") or {}).get("prompt_tokens") or 0) for e in llm_entries)
    out_tok = sum(int(((e.get("response") or {}).get("usage") or {}).get("completion_tokens") or 0) for e in llm_entries)
    synthetic_run = {
        "case_id": cassette["case_id"],
        "workflow": cassette["workflow"],
        "status": baseline.get("status", "completed"),
        "outcome": baseline,
        "node_timings_ms": [],
        "total_duration_ms": 0.0,
        "player_stats": {
            "llm_calls": len(llm_entries),
            "amap_calls": len(amap_entries),
            "ocr_calls": len(ocr_entries),
            "tokens": {"input": in_tok, "output": out_tok, "total": in_tok + out_tok},
        },
    }
    return extract_metrics(synthetic_run)
