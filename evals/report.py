"""JSON and GitHub-Flavored Markdown report rendering for offline replay evaluations."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def build_report(
    *,
    suite: str,
    config: dict[str, Any],
    summary: dict[str, Any],
    cases: list[dict[str, Any]],
    comparisons: list[dict[str, Any]],
) -> dict[str, Any]:
    comp_by_id = {c["case_id"]: c for c in comparisons}
    merged = []
    for item in cases:
        merged.append({**item, "comparison": comp_by_id.get(item["case_id"])})
    return {
        "schema_version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "suite": suite,
        "config": config,
        "summary": summary,
        "cases": merged,
    }


def render_markdown_report(report: dict[str, Any]) -> str:
    summary = report["summary"]
    counts = summary["verdict_counts"]
    lines = [
        f"# Offline Replay Evaluation Report — `{summary['overall_verdict']}`",
        "",
        f"- **Generated at**: {report['generated_at']}",
        f"- **Suite**: `{report['suite']}`",
        f"- **Cases**: {summary['total_cases']} "
        f"(Hard Gates Passed: {summary['hard_gates_passed']}/{summary['total_cases']}, "
        f"Avg Score: {summary['average_score']})",
        f"- **Verdicts**: IMPROVED={counts.get('IMPROVED', 0)}, "
        f"UNCHANGED={counts.get('UNCHANGED', 0)}, "
        f"REGRESSED={counts.get('REGRESSED', 0)}, "
        f"BLOCKED={counts.get('BLOCKED', 0)}",
        "",
        "## Case Summary",
        "",
        "| Case ID | Workflow | Verdict | Hard Gates | Score | High Issues | LLM / AMap | Travel (min) | Notes |",
        "| :--- | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :--- |",
    ]

    for case in report["cases"]:
        comp = case.get("comparison") or {}
        metrics = case.get("metrics") or {}
        verdict = comp.get("verdict", "N/A")
        gates_ok = "PASS" if case.get("hard_passed") else "FAIL"
        notes = "; ".join(comp.get("reasons") or [])
        travel = metrics.get("total_travel_minutes", "-") if case["workflow"] == "planning" else "-"
        lines.append(
            f"| `{case['case_id']}` | {case['workflow']} | **{verdict}** | {gates_ok} | "
            f"{case['score']:.2f} | {metrics.get('high_issues', 0)} | "
            f"{metrics.get('llm_calls', 0)} / {metrics.get('amap_calls', 0)} | {travel} | {notes} |"
        )

    flagged = [
        case for case in report["cases"]
        if (case.get("comparison") or {}).get("verdict") in {"REGRESSED", "BLOCKED", "IMPROVED"}
        or not case.get("hard_passed")
    ]
    if flagged:
        lines.extend(["", "## Detailed Findings", ""])
        for case in flagged:
            comp = case.get("comparison") or {}
            deltas = comp.get("deltas") or {}
            lines.append(f"### `{case['case_id']}` ({comp.get('verdict', 'N/A')})")
            for reason in comp.get("reasons") or []:
                lines.append(f"- {reason}")
            failed_gates = [g for g in case.get("hard_gates") or () if not g["passed"]]
            for gate in failed_gates:
                lines.append(f"- Hard Gate FAILED `{gate['rule']}`: {gate['detail']}")
            issue_changes = deltas.get("issue_changes") or {}
            if issue_changes.get("added"):
                lines.append(f"- Added audit issues: `{issue_changes['added']}`")
            if issue_changes.get("resolved"):
                lines.append(f"- Resolved audit issues: `{issue_changes['resolved']}`")
            lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def write_report_files(
    report: dict[str, Any],
    *,
    json_path: str | Path | None = None,
    md_path: str | Path | None = None,
) -> None:
    if json_path is not None:
        target = Path(json_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if md_path is not None:
        target = Path(md_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(render_markdown_report(report), encoding="utf-8")
