"""CLI entry point for offline replay, cut-point testing, and automated evaluation."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from evals.cassette import discover_cassettes, load_cassette, save_cassette
from evals.report import build_report, render_markdown_report, write_report_files
from evals.runner import PLANNING_STAGES, REVIEW_CUT_POINTS, record_planning_run, replay_cassette
from evals.scoring import (
    compare_case,
    evaluate_cassette_baseline,
    evaluate_run,
    summarize_suite,
    verdict_exit_code,
)

DEFAULT_CASSETTE_DIR = Path(__file__).resolve().parent / "cassettes"


def _load_json(path: str | None) -> dict[str, Any] | None:
    if not path:
        return None
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _cmd_replay(args: argparse.Namespace) -> int:
    cassette = load_cassette(args.cassette)
    overrides = _load_json(args.override)
    run_result = replay_cassette(
        cassette,
        from_stage=args.from_stage,
        to_stage=args.to_stage,
        review_cut_point=args.review_cut_point,
        match_mode=args.match,
        on_miss=args.on_miss,
        overrides=overrides,
    )
    evaluation = evaluate_run(cassette, run_result)
    baseline = evaluate_cassette_baseline(cassette)
    comparison = compare_case(baseline, evaluation)
    summary = summarize_suite([comparison], [evaluation])
    report = build_report(
        suite=cassette["workflow"],
        config={
            "cassette": str(args.cassette),
            "from_stage": args.from_stage,
            "to_stage": args.to_stage,
            "review_cut_point": args.review_cut_point,
            "match_mode": args.match,
            "on_miss": args.on_miss,
        },
        summary=summary,
        cases=[evaluation],
        comparisons=[comparison],
    )
    write_report_files(report, json_path=args.out_json, md_path=args.out_md)
    print(render_markdown_report(report))
    return verdict_exit_code(summary["overall_verdict"])


def _cmd_eval(args: argparse.Namespace) -> int:
    paths = discover_cassettes(
        args.cassettes,
        suite=args.suite,
        case_ids=args.case,
        tags=args.tag,
    )
    if not paths:
        print(f"No cassettes found under {args.cassettes} (suite={args.suite})", file=sys.stderr)
        return 3

    overrides = _load_json(args.override)
    baseline_report = _load_json(args.baseline)
    baseline_by_id: dict[str, dict[str, Any]] = {}
    if baseline_report:
        for item in baseline_report.get("cases") or ():
            baseline_by_id[item["case_id"]] = item

    case_evals: list[dict[str, Any]] = []
    comparisons: list[dict[str, Any]] = []
    for path in paths:
        cassette = load_cassette(path)
        run_result = replay_cassette(
            cassette,
            from_stage=args.from_stage if cassette["workflow"] == "planning" else None,
            to_stage=args.to_stage if cassette["workflow"] == "planning" else None,
            review_cut_point=args.review_cut_point,
            match_mode=args.match,
            on_miss=args.on_miss,
            overrides=overrides,
        )
        evaluation = evaluate_run(cassette, run_result)
        baseline = baseline_by_id.get(cassette["case_id"]) or evaluate_cassette_baseline(cassette)
        comparison = compare_case(baseline, evaluation)
        case_evals.append(evaluation)
        comparisons.append(comparison)

    summary = summarize_suite(comparisons, case_evals)
    report = build_report(
        suite=args.suite,
        config={
            "cassettes": str(args.cassettes),
            "from_stage": args.from_stage,
            "to_stage": args.to_stage,
            "review_cut_point": args.review_cut_point,
            "match_mode": args.match,
            "on_miss": args.on_miss,
            "baseline": args.baseline,
        },
        summary=summary,
        cases=case_evals,
        comparisons=comparisons,
    )
    write_report_files(report, json_path=args.out_json, md_path=args.out_md)
    if args.write_baseline:
        write_report_files(report, json_path=args.write_baseline)
    print(render_markdown_report(report))
    return verdict_exit_code(summary["overall_verdict"])


def _cmd_diff(args: argparse.Namespace) -> int:
    baseline_report = _load_json(args.baseline) or {}
    candidate_report = _load_json(args.candidate) or {}
    base_by_id = {c["case_id"]: c for c in baseline_report.get("cases") or ()}
    cand_cases = list(candidate_report.get("cases") or ())
    comparisons = [compare_case(base_by_id.get(c["case_id"]), c) for c in cand_cases]
    summary = summarize_suite(comparisons, cand_cases)
    report = build_report(
        suite=candidate_report.get("suite", "diff"),
        config={"baseline": args.baseline, "candidate": args.candidate},
        summary=summary,
        cases=cand_cases,
        comparisons=comparisons,
    )
    write_report_files(report, json_path=args.out_json, md_path=args.out_md)
    print(render_markdown_report(report))
    return verdict_exit_code(summary["overall_verdict"])


def _cmd_record(args: argparse.Namespace) -> int:
    spec = _load_json(args.input)
    if not spec or "plan" not in spec:
        raise ValueError("Input JSON must contain a 'plan' object")
    cassette = record_planning_run(
        case_id=args.case_id,
        plan=spec["plan"],
        action=spec.get("action", "generate_from_guide"),
        payload=spec.get("payload") or {},
        metadata={"tags": args.tag or []},
    )
    saved = save_cassette(cassette, args.out)
    print(f"Saved cassette to {saved}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m evals", description="Travel Planner Offline Replay & Eval CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_replay = sub.add_parser("replay", help="Replay a single cassette (optionally from/to a cut-point)")
    p_replay.add_argument("cassette", help="Path to cassette JSON file")
    p_replay.add_argument("--from-stage", choices=PLANNING_STAGES, default=None)
    p_replay.add_argument("--to-stage", choices=PLANNING_STAGES, default=None)
    p_replay.add_argument("--review-cut-point", choices=REVIEW_CUT_POINTS, default="full_turn")
    p_replay.add_argument("--match", choices=("exact", "stage_seq"), default="exact")
    p_replay.add_argument("--on-miss", choices=("strict", "error_stub"), default="strict")
    p_replay.add_argument("--override", default=None, help="Optional JSON file with fault/response overrides")
    p_replay.add_argument("--out-json", default=None)
    p_replay.add_argument("--out-md", default=None)
    p_replay.set_defaults(func=_cmd_replay)

    p_eval = sub.add_parser("eval", help="Run automated evaluation over a suite of cassettes")
    p_eval.add_argument("--cassettes", default=str(DEFAULT_CASSETTE_DIR))
    p_eval.add_argument("--suite", choices=("all", "planning", "review"), default="all")
    p_eval.add_argument("--case", action="append", default=None, help="Filter by case_id (repeatable)")
    p_eval.add_argument("--tag", action="append", default=None, help="Filter by tag (repeatable)")
    p_eval.add_argument("--from-stage", choices=PLANNING_STAGES, default=None)
    p_eval.add_argument("--to-stage", choices=PLANNING_STAGES, default=None)
    p_eval.add_argument("--review-cut-point", choices=REVIEW_CUT_POINTS, default="full_turn")
    p_eval.add_argument("--match", choices=("exact", "stage_seq"), default="exact")
    p_eval.add_argument("--on-miss", choices=("strict", "error_stub"), default="strict")
    p_eval.add_argument("--override", default=None)
    p_eval.add_argument("--baseline", default=None, help="Optional baseline report JSON for comparison")
    p_eval.add_argument("--write-baseline", default=None, help="Save current report JSON as baseline")
    p_eval.add_argument("--out-json", default=None)
    p_eval.add_argument("--out-md", default=None)
    p_eval.set_defaults(func=_cmd_eval)

    p_diff = sub.add_parser("diff", help="Compare two saved evaluation report JSON files")
    p_diff.add_argument("baseline", help="Baseline report JSON")
    p_diff.add_argument("candidate", help="Candidate report JSON")
    p_diff.add_argument("--out-json", default=None)
    p_diff.add_argument("--out-md", default=None)
    p_diff.set_defaults(func=_cmd_diff)

    p_rec = sub.add_parser("record", help="Record a live planning run into a sanitized cassette")
    p_rec.add_argument("--input", required=True, help="JSON file containing plan, action, payload")
    p_rec.add_argument("--case-id", required=True)
    p_rec.add_argument("--out", required=True)
    p_rec.add_argument("--tag", action="append", default=None)
    p_rec.set_defaults(func=_cmd_record)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
