"""Three-layer evaluation engine: hard gates, trajectory/quality scoring, and baseline diff verdicts."""

from __future__ import annotations

import re
from typing import Any, Protocol

from evals.metrics import extract_metrics, metrics_from_cassette_baseline
from service.travel.itinerary_audit import audit_plan

_CORE_SCHEDULE_ISSUES = frozenset(
    {
        "time_conflict",
        "transport_buffer",
        "schedule_overflow",
        "date_conflict",
        "missing_schedule_time",
        "missing_start_anchor",
        "missing_end_anchor",
        "missing_route",
        "stale_route",
    }
)
_MEAL_ISSUES = frozenset({"meal_window", "meal_spacing"})
_FALLBACK_ISSUES = frozenset({"ordering_fallback", "revision_failed"})
_PLACE_REF_RE = re.compile(r"^pl_[a-f0-9]{32}$")


class SemanticJudge(Protocol):
    """Optional pluggable semantic rubric judge (disabled by default for zero-cost deterministic evals)."""

    def evaluate(self, cassette: dict[str, Any], run_result: dict[str, Any]) -> dict[str, Any]: ...


def _gate(rule: str, passed: bool, detail: str) -> dict[str, Any]:
    return {"rule": rule, "passed": bool(passed), "severity": "critical", "detail": detail}


def evaluate_planning_hard_gates(
    cassette: dict[str, Any],
    run_result: dict[str, Any],
    metrics: dict[str, Any],
) -> list[dict[str, Any]]:
    expected = (cassette.get("metadata") or {}).get("expected") or {}
    baseline_status = (cassette.get("baseline_outcome") or {}).get("status", "completed")
    expected_status = expected.get("status") or baseline_status or "completed"

    status = metrics["status"]
    gates = [
        _gate(
            "execution_status",
            status == expected_status,
            f"status={status} (expected={expected_status})",
        )
    ]
    if status != "completed":
        return gates

    issue_types = metrics.get("issue_types") or {}
    gates.append(
        _gate(
            "place_coverage",
            metrics["missing_places"] == 0 and metrics["duplicate_places"] == 0,
            f"scheduled={metrics['scheduled_places']}/{metrics['eligible_places']}, "
            f"missing={metrics['missing_places']}, duplicate={metrics['duplicate_places']}",
        )
    )
    fallback_count = sum(issue_types.get(kind, 0) for kind in _FALLBACK_ISSUES)
    gates.append(
        _gate(
            "no_ordering_fallback",
            fallback_count == 0,
            f"fallback_or_revision_failed={fallback_count}",
        )
    )
    core_schedule_count = sum(issue_types.get(kind, 0) for kind in _CORE_SCHEDULE_ISSUES)
    allow_core = bool(expected.get("allow_schedule_issues", False))
    gates.append(
        _gate(
            "core_schedule_invariants",
            allow_core or core_schedule_count == 0,
            f"core_schedule_issues={core_schedule_count}",
        )
    )
    meal_count = sum(issue_types.get(kind, 0) for kind in _MEAL_ISSUES)
    allow_meal = bool(expected.get("allow_meal_issues", False))
    gates.append(
        _gate(
            "meal_rules",
            allow_meal or meal_count == 0,
            f"meal_issues={meal_count}",
        )
    )
    allow_unmet = bool(expected.get("allow_unmet_hard_constraints", False))
    gates.append(
        _gate(
            "hard_guide_constraints",
            allow_unmet or metrics["hard_constraints_satisfied"] == metrics["hard_constraints_total"],
            f"satisfied={metrics['hard_constraints_satisfied']}/{metrics['hard_constraints_total']}",
        )
    )
    unresolved_sim = issue_types.get("unresolved_activity", 0)
    gates.append(
        _gate(
            "no_unverified_simulation",
            unresolved_sim == 0,
            f"unresolved_activity={unresolved_sim}",
        )
    )
    return gates


def _check_review_evidence(run_result: dict[str, Any]) -> tuple[bool, str]:
    outcome = run_result.get("outcome") or {}
    turns = outcome.get("turns") or []
    for turn in turns:
        if turn.get("rejected"):
            continue
        reply = turn.get("reply") or {}
        if reply.get("error") == "INVALID_REVIEW_BLOCKS":
            return False, "INVALID_REVIEW_BLOCKS returned"
        for block in reply.get("blocks") or ():
            if block.get("kind") == "candidates":
                for cand in block.get("candidates") or ():
                    pid = str(cand.get("place_id") or "")
                    if not _PLACE_REF_RE.match(pid):
                        return False, f"Invalid candidate place_id {pid!r}"
                    if cand.get("source") != "amap":
                        return False, f"Candidate source not grounded to amap: {cand.get('source')!r}"
    return True, "all delivered candidates grounded with valid ledger refs"


def _new_high_audit_issues(initial_plan: dict[str, Any] | None, final_plan: dict[str, Any] | None) -> int:
    if not isinstance(initial_plan, dict) or not isinstance(final_plan, dict) or not final_plan.get("itinerary"):
        return 0
    before = {
        (i["type"], repr(i.get("target")), i.get("message"))
        for i in audit_plan(initial_plan).get("issues", ())
        if i.get("severity") == "high"
    }
    after = [
        i
        for i in audit_plan(final_plan).get("issues", ())
        if i.get("severity") == "high"
        and i.get("type") != "budget_overrun"
        and (i["type"], repr(i.get("target")), i.get("message")) not in before
    ]
    return len(after)


def evaluate_review_hard_gates(
    cassette: dict[str, Any],
    run_result: dict[str, Any],
    metrics: dict[str, Any],
) -> list[dict[str, Any]]:
    expected = (cassette.get("metadata") or {}).get("expected") or {}
    status = metrics["status"]
    gates = [
        _gate(
            "execution_completed",
            status == "completed",
            f"status={status}",
        )
    ]
    if status != "completed":
        return gates

    gates.append(
        _gate(
            "public_blocks_valid",
            bool(metrics.get("blocks_valid", True)),
            f"blocks_valid={metrics.get('blocks_valid')}",
        )
    )
    ev_ok, ev_detail = _check_review_evidence(run_result)
    gates.append(_gate("evidence_grounded", ev_ok, ev_detail))

    initial_plan = (cassette.get("input") or {}).get("plan")
    final_plan = (run_result.get("outcome") or {}).get("final_plan")
    new_high = _new_high_audit_issues(initial_plan, final_plan)
    allow_new_high = bool(expected.get("allow_new_high_issues", False))
    gates.append(
        _gate(
            "no_new_high_audit_blockers",
            allow_new_high or new_high == 0,
            f"new_high_blockers={new_high}",
        )
    )

    cut_mode = (run_result.get("cut_point") or {}).get("mode", "full_turn")
    if cut_mode != "commit_only":
        if "final_turn_status" in expected:
            actual = metrics.get("final_turn_status")
            gates.append(
                _gate(
                    "expected_turn_status",
                    actual == expected["final_turn_status"],
                    f"final_turn_status={actual} (expected={expected['final_turn_status']})",
                )
            )
        if "expected_rejected" in expected:
            turns = metrics.get("normalized_turns") or []
            actual_rejected = bool(turns and turns[-1].get("rejected"))
            gates.append(
                _gate(
                    "expected_rejection",
                    actual_rejected == bool(expected["expected_rejected"]),
                    f"rejected={actual_rejected} (expected={expected['expected_rejected']})",
                )
            )
        if "expected_error" in expected:
            actual_err = metrics.get("final_turn_error")
            gates.append(
                _gate(
                    "expected_error_code",
                    actual_err == expected["expected_error"],
                    f"error={actual_err} (expected={expected['expected_error']})",
                )
            )
        if "min_commits" in expected:
            gates.append(
                _gate(
                    "expected_commits",
                    metrics["commits_count"] >= int(expected["min_commits"]),
                    f"commits={metrics['commits_count']} (min={expected['min_commits']})",
                )
            )
        if "required_block_kinds" in expected:
            turns = metrics.get("normalized_turns") or []
            seen_kinds = {kind for t in turns for kind in t.get("block_kinds") or ()}
            req = set(expected["required_block_kinds"])
            gates.append(
                _gate(
                    "required_block_kinds",
                    req.issubset(seen_kinds),
                    f"seen={sorted(seen_kinds)}, required={sorted(req)}",
                )
            )
    else:
        gates.append(
            _gate(
                "commit_acceptance",
                metrics["commit_acceptance_rate"] == 1.0,
                f"commit_acceptance_rate={metrics['commit_acceptance_rate']}",
            )
        )
    return gates


def compute_quality_score(
    workflow: str,
    gates: list[dict[str, Any]],
    metrics: dict[str, Any],
) -> float:
    """Deterministic 0..100 composite score (never overrides a Layer 1 hard-gate regression)."""
    if metrics.get("status") in {"blocked", "error"}:
        return 0.0
    score = 100.0
    failed_gates = sum(1 for g in gates if not g["passed"])
    score -= failed_gates * 25.0
    score -= metrics.get("high_issues", 0) * 12.0
    score -= metrics.get("medium_issues", 0) * 3.0
    score -= metrics.get("low_issues", 0) * 0.5
    if workflow == "planning":
        unmet_hard = max(0, metrics.get("hard_constraints_total", 0) - metrics.get("hard_constraints_satisfied", 0))
        score -= unmet_hard * 15.0
        score -= float(metrics.get("provisional_route_ratio", 0.0)) * 10.0
        score -= max(0, metrics.get("revision_attempts", 1) - 1) * 3.0
        score -= max(0, metrics.get("attempts", 1) - 1) * 2.0
    else:
        score -= max(0, metrics.get("rounds", 0) - 6) * 2.0
    return round(max(0.0, min(100.0, score)), 2)


def evaluate_run(
    cassette: dict[str, Any],
    run_result: dict[str, Any],
    *,
    semantic_judge: SemanticJudge | None = None,
) -> dict[str, Any]:
    """Run Layer 1 (hard gates) and Layer 2 (metrics & quality score) on a replay run."""
    workflow = run_result["workflow"]
    metrics = extract_metrics(run_result)
    if workflow == "review":
        gates = evaluate_review_hard_gates(cassette, run_result, metrics)
    else:
        gates = evaluate_planning_hard_gates(cassette, run_result, metrics)
    hard_passed = all(g["passed"] for g in gates)
    score = compute_quality_score(workflow, gates, metrics)
    semantic = semantic_judge.evaluate(cassette, run_result) if semantic_judge is not None else None
    return {
        "case_id": run_result["case_id"],
        "workflow": workflow,
        "cut_point": run_result.get("cut_point"),
        "status": run_result.get("status"),
        "error": run_result.get("error"),
        "hard_gates": gates,
        "hard_passed": hard_passed,
        "score": score,
        "metrics": metrics,
        "semantic": semantic,
    }


def evaluate_cassette_baseline(cassette: dict[str, Any]) -> dict[str, Any] | None:
    """Produce a baseline evaluation record directly from the cassette's recorded baseline_outcome."""
    metrics = metrics_from_cassette_baseline(cassette)
    if metrics is None:
        return None
    baseline_outcome = cassette.get("baseline_outcome") or {}
    synthetic_run = {
        "case_id": cassette["case_id"],
        "workflow": cassette["workflow"],
        "cut_point": {"mode": "baseline"},
        "status": baseline_outcome.get("status", "completed"),
        "error": baseline_outcome.get("error"),
        "outcome": baseline_outcome,
    }
    if cassette["workflow"] == "review":
        gates = evaluate_review_hard_gates(cassette, synthetic_run, metrics)
    else:
        gates = evaluate_planning_hard_gates(cassette, synthetic_run, metrics)
    return {
        "case_id": cassette["case_id"],
        "workflow": cassette["workflow"],
        "status": metrics["status"],
        "hard_gates": gates,
        "hard_passed": all(g["passed"] for g in gates),
        "score": compute_quality_score(cassette["workflow"], gates, metrics),
        "metrics": metrics,
    }


def _issue_diff(base_types: dict[str, int], cand_types: dict[str, int]) -> dict[str, dict[str, int]]:
    added: dict[str, int] = {}
    resolved: dict[str, int] = {}
    for kind in sorted(set(base_types) | set(cand_types)):
        delta = cand_types.get(kind, 0) - base_types.get(kind, 0)
        if delta > 0:
            added[kind] = delta
        elif delta < 0:
            resolved[kind] = -delta
    return {"added": added, "resolved": resolved}


def compare_case(
    baseline: dict[str, Any] | None,
    candidate: dict[str, Any],
    *,
    score_tolerance: float = 1.0,
    call_overhead_ratio: float = 0.2,
    travel_improvement_minutes: int = 5,
) -> dict[str, Any]:
    """Layer 3 verdict comparing candidate evaluation against baseline."""
    if candidate.get("status") == "blocked":
        return {
            "case_id": candidate["case_id"],
            "verdict": "BLOCKED",
            "reasons": [f"Replay blocked: {(candidate.get('error') or {}).get('message', 'unknown')}"],
            "deltas": {},
            "itinerary_changed": False,
        }

    if baseline is None:
        if not candidate["hard_passed"]:
            failed = [g["rule"] for g in candidate["hard_gates"] if not g["passed"]]
            return {
                "case_id": candidate["case_id"],
                "verdict": "REGRESSED",
                "reasons": [f"Hard gates failed (no baseline): {', '.join(failed)}"],
                "deltas": {"score": candidate["score"]},
                "itinerary_changed": False,
            }
        return {
            "case_id": candidate["case_id"],
            "verdict": "UNCHANGED",
            "reasons": ["All hard gates passed (no baseline for comparison)"],
            "deltas": {"score": candidate["score"]},
            "itinerary_changed": False,
        }

    base_m = baseline.get("metrics") or {}
    cand_m = candidate.get("metrics") or {}
    base_gates = {g["rule"]: g["passed"] for g in baseline.get("hard_gates") or ()}
    cand_gates = {g["rule"]: g["passed"] for g in candidate.get("hard_gates") or ()}

    regressed_gates = [rule for rule, ok in cand_gates.items() if not ok and base_gates.get(rule, True)]
    fixed_gates = [rule for rule, ok in cand_gates.items() if ok and rule in base_gates and not base_gates[rule]]

    score_delta = round(candidate["score"] - baseline["score"], 2)
    high_delta = int(cand_m.get("high_issues", 0)) - int(base_m.get("high_issues", 0))
    medium_delta = int(cand_m.get("medium_issues", 0)) - int(base_m.get("medium_issues", 0))
    llm_delta = int(cand_m.get("llm_calls", 0)) - int(base_m.get("llm_calls", 0))
    amap_delta = int(cand_m.get("amap_calls", 0)) - int(base_m.get("amap_calls", 0))
    travel_delta = int(cand_m.get("total_travel_minutes", 0)) - int(base_m.get("total_travel_minutes", 0))
    attempts_delta = int(cand_m.get("attempts", 0)) - int(base_m.get("attempts", 0))
    hard_rate_delta = round(
        float(cand_m.get("hard_constraint_pass_rate", 1.0)) - float(base_m.get("hard_constraint_pass_rate", 1.0)), 4
    )
    issue_changes = _issue_diff(base_m.get("issue_types") or {}, cand_m.get("issue_types") or {})
    itinerary_changed = base_m.get("normalized_itinerary") != cand_m.get("normalized_itinerary")

    deltas = {
        "score_delta": score_delta,
        "high_issues_delta": high_delta,
        "medium_issues_delta": medium_delta,
        "hard_constraint_pass_rate_delta": hard_rate_delta,
        "llm_calls_delta": llm_delta,
        "amap_calls_delta": amap_delta,
        "attempts_delta": attempts_delta,
        "total_travel_minutes_delta": travel_delta,
        "issue_changes": issue_changes,
        "regressed_gates": regressed_gates,
        "fixed_gates": fixed_gates,
    }

    regression_reasons: list[str] = []
    improvement_reasons: list[str] = []

    if candidate.get("status") == "error" and baseline.get("status") != "error":
        regression_reasons.append(f"Candidate crashed: {(candidate.get('error') or {}).get('message', 'error')}")
    if regressed_gates:
        regression_reasons.append(f"Hard gate(s) regressed: {', '.join(regressed_gates)}")
    if high_delta > 0:
        regression_reasons.append(f"High-severity audit issues increased by +{high_delta}")
    if hard_rate_delta < 0:
        regression_reasons.append(f"Hard constraint pass rate dropped by {hard_rate_delta:+.2%}")
    if score_delta < -score_tolerance:
        regression_reasons.append(f"Quality score dropped {baseline['score']} -> {candidate['score']} ({score_delta:+.2f})")

    if fixed_gates:
        improvement_reasons.append(f"Fixed hard gate(s): {', '.join(fixed_gates)}")
    if high_delta < 0:
        improvement_reasons.append(f"Resolved {-high_delta} high-severity audit issue(s)")
    if hard_rate_delta > 0:
        improvement_reasons.append(f"Hard constraint pass rate improved by {hard_rate_delta:+.2%}")
    if score_delta >= score_tolerance:
        improvement_reasons.append(f"Quality score improved {baseline['score']} -> {candidate['score']} ({score_delta:+.2f})")
    if travel_delta <= -travel_improvement_minutes and high_delta <= 0 and not regressed_gates:
        improvement_reasons.append(f"Total travel time reduced by {-travel_delta} min")

    base_cut = baseline.get("cut_point") or {}
    cand_cut = candidate.get("cut_point") or {}
    is_partial_vs_full = (
        cand_cut.get("from_stage") not in {None, "coordinator"}
        or cand_cut.get("to_stage") is not None
        or cand_cut.get("mode") in {"post_rewrite", "commit_only"}
    ) and base_cut != cand_cut
    if llm_delta < 0 and not regression_reasons and not is_partial_vs_full:
        improvement_reasons.append(f"LLM calls reduced by {-llm_delta}")

    # Efficiency regressions only trigger REGRESSED when quality did not meaningfully improve.
    if not improvement_reasons:
        base_llm = max(1, int(base_m.get("llm_calls", 0)))
        if llm_delta > 0 and llm_delta / base_llm > call_overhead_ratio:
            regression_reasons.append(f"LLM calls increased {base_m.get('llm_calls', 0)} -> {cand_m.get('llm_calls', 0)}")
        if attempts_delta > 0:
            regression_reasons.append(f"Ordering retries increased by +{attempts_delta}")

    if regression_reasons:
        verdict = "REGRESSED"
        reasons = regression_reasons
    elif improvement_reasons:
        verdict = "IMPROVED"
        reasons = improvement_reasons
    else:
        verdict = "UNCHANGED"
        reasons = ["Itinerary structure changed within tolerance" if itinerary_changed else "Matches baseline"]

    return {
        "case_id": candidate["case_id"],
        "verdict": verdict,
        "reasons": reasons,
        "deltas": deltas,
        "itinerary_changed": itinerary_changed,
    }


def summarize_suite(case_comparisons: list[dict[str, Any]], case_evals: list[dict[str, Any]]) -> dict[str, Any]:
    counts = {"IMPROVED": 0, "UNCHANGED": 0, "REGRESSED": 0, "BLOCKED": 0}
    for comp in case_comparisons:
        counts[comp["verdict"]] = counts.get(comp["verdict"], 0) + 1
    if counts["REGRESSED"] > 0:
        overall = "REGRESSED"
    elif counts["BLOCKED"] > 0:
        overall = "BLOCKED"
    elif counts["IMPROVED"] > 0:
        overall = "IMPROVED"
    else:
        overall = "UNCHANGED"
    avg_score = (
        round(sum(item["score"] for item in case_evals) / len(case_evals), 2) if case_evals else 0.0
    )
    hard_pass_count = sum(1 for item in case_evals if item["hard_passed"])
    return {
        "overall_verdict": overall,
        "total_cases": len(case_evals),
        "hard_gates_passed": hard_pass_count,
        "average_score": avg_score,
        "verdict_counts": counts,
    }


def verdict_exit_code(overall_verdict: str) -> int:
    if overall_verdict == "REGRESSED":
        return 2
    if overall_verdict == "BLOCKED":
        return 3
    return 0
