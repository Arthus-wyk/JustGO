"""Planning and Review offline replay, live recording, and cut-point execution engine."""

from __future__ import annotations

import asyncio
import base64
from copy import deepcopy
from pathlib import Path
from time import perf_counter
from typing import Any, Callable

from evals.review_store import OfflineReviewStore
from evals.memory_store import OfflineMemoryStore
from agent.chat.review.model_adapter import ModelAdapter
from agent.chat.review.output import public_blocks
from agent.chat.review.workflow import ReviewWorkflow
from agent.planning.runtime.agent_loop import GRAPH
from evals.cassette import CassetteMissError, serialize_error
from evals.player import CassettePlayer, FrozenRewriteInterceptor, InMemoryReviewStore
from evals.recorder import CassetteRecorder
from service.storage.planning_jobs import fingerprint
from service.travel.guide import GuideNeedsInput
from service.travel.itinerary_audit import audit_plan
from service.travel.review import preview_review_action, review_acceptance
from service.utils.model_client import AVAILABLE_MODELS, create_model_client, get_model, selected_model, validate_model
from service.utils.replay_hooks import activate_replay_hooks

PLANNING_STAGES: tuple[str, ...] = (
    "coordinator",
    "generate_guide",
    "search_places",
    "default_choices",
    "prepare_draft",
    "itinerary_agent",
    "route_agent",
    "schedule_agent",
    "audit_agent",
)

_PLANNING_PREDECESSOR: dict[str, str] = {
    "generate_guide": "coordinator",
    "search_places": "generate_guide",
    "default_choices": "search_places",
    "prepare_draft": "default_choices",
    "itinerary_agent": "prepare_draft",
    "route_agent": "itinerary_agent",
    "schedule_agent": "route_agent",
    "audit_agent": "schedule_agent",
}

REVIEW_CUT_POINTS: tuple[str, ...] = ("full_turn", "post_rewrite", "commit_only")


def _hydrate_payload(payload: dict[str, Any]) -> dict[str, Any]:
    hydrated = deepcopy(payload or {})
    if not hydrated.get("image_base64") and hydrated.get("image_sha256"):
        marker = f"REPLAY_IMAGE:{hydrated['image_sha256']}".encode("ascii")
        hydrated["image_base64"] = base64.b64encode(marker).decode("ascii")
    return hydrated


def _resolve_model_name(cassette: dict[str, Any], payload: dict[str, Any]) -> str:
    candidate = payload.get("model") or (cassette.get("metadata") or {}).get("model")
    if candidate in AVAILABLE_MODELS:
        return validate_model(candidate)
    return get_model()


def _resolve_cut_point_state(cassette: dict[str, Any], from_stage: str, payload: dict[str, Any]) -> dict[str, Any]:
    stages = PLANNING_STAGES
    predecessor = _PLANNING_PREDECESSOR
    if payload.get("mode") == "xhs_auto":
        from agent.planning.runtime.xhs_graph import XHS_STAGES
        stages = XHS_STAGES
        predecessor = dict(zip(stages[1:], stages))
        if from_stage == "coordinator":
            from_stage = stages[0]
    if from_stage not in stages:
        raise ValueError(f"Unknown planning stage: {from_stage!r}. Expected one of {stages}")
    if from_stage == stages[0]:
        initial_input = cassette["input"]
        return {
            "plan": deepcopy(initial_input["plan"]),
            "action": initial_input.get("action", "generate_from_guide"),
            "payload": payload,
            "trace": [],
        }
    checkpoints = cassette.get("checkpoints") or {}
    state = checkpoints.get(f"before_{from_stage}")
    if state is None:
        prev = predecessor.get(from_stage)
        if prev:
            state = checkpoints.get(f"after_{prev}")
    if state is None:
        raise CassetteMissError(
            "checkpoint",
            from_stage,
            f"Cassette {cassette.get('case_id')!r} has no checkpoint for cut-point stage {from_stage!r}",
        )
    resumed = deepcopy(state)
    resumed["payload"] = payload
    resumed["resume_stage"] = from_stage
    resumed.setdefault("trace", [])
    return resumed


def _execute_planning_graph(
    initial: dict[str, Any],
    *,
    model: str,
    to_stage: str | None = None,
    recorder: CassetteRecorder | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    graph, stages = GRAPH, PLANNING_STAGES
    if (initial.get("payload") or {}).get("mode") == "xhs_auto":
        from agent.planning.runtime.xhs_graph import XHS_GRAPH, XHS_STAGES
        graph, stages = XHS_GRAPH, XHS_STAGES
    if to_stage is not None and to_stage not in stages:
        raise ValueError(f"Unknown planning to_stage: {to_stage!r}")
    token = selected_model.set(model)
    latest = deepcopy(initial)
    node_timings: list[dict[str, Any]] = []
    seen_before: set[str] = set()
    step_started = perf_counter()
    try:
        for mode, chunk in graph.stream(initial, stream_mode=["updates", "values"]):
            if mode == "updates" and isinstance(chunk, dict):
                elapsed_ms = round((perf_counter() - step_started) * 1000, 2)
                for node_name in chunk.keys():
                    if recorder is not None and node_name not in seen_before:
                        recorder.record_checkpoint(f"before_{node_name}", latest)
                        seen_before.add(node_name)
                    node_timings.append({"stage": node_name, "duration_ms": elapsed_ms})
                step_started = perf_counter()
            elif mode == "values" and isinstance(chunk, dict):
                latest = chunk
                if node_timings:
                    last_stage = node_timings[-1]["stage"]
                    if recorder is not None:
                        recorder.record_checkpoint(f"after_{last_stage}", latest)
                    if to_stage is not None and last_stage == to_stage:
                        break
    finally:
        selected_model.reset(token)
    return latest, node_timings


def record_planning_run(
    *,
    case_id: str,
    plan: dict[str, Any],
    action: str = "generate_from_guide",
    payload: dict[str, Any] | None = None,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run the planning graph live while recording all external I/O and stage checkpoints."""
    payload_copy = deepcopy(payload or {})
    model = validate_model(payload_copy["model"]) if "model" in payload_copy else get_model()
    initial = {"plan": deepcopy(plan), "action": action, "payload": payload_copy, "trace": []}
    recorder = CassetteRecorder()
    status = "completed"
    error_info = None
    outcome_state: dict[str, Any] = initial
    with activate_replay_hooks(llm=recorder, amap=recorder, ocr=recorder, xhs=recorder, deterministic=True):
        try:
            outcome_state, _ = _execute_planning_graph(initial, model=model, recorder=recorder)
        except GuideNeedsInput as exc:
            status = "needs_input"
            error_info = serialize_error(exc)
            if getattr(exc, "plan", None) is not None:
                outcome_state = {**outcome_state, "plan": exc.plan}
        except Exception as exc:
            status = "error"
            error_info = serialize_error(exc)

    final_plan = outcome_state.get("plan") or deepcopy(plan)
    final_audit = outcome_state.get("audit") or (audit_plan(final_plan) if final_plan.get("itinerary") else None)
    baseline_outcome = {
        "status": status,
        "error": error_info,
        "plan": final_plan,
        "audit": final_audit,
        "trace": list(outcome_state.get("trace") or []),
        "attempts": int(outcome_state.get("attempts") or 0),
        "revision_attempts": int(outcome_state.get("revision_attempts") or 0),
        "optimization_applied": outcome_state.get("optimization_applied"),
        "optimization_message": outcome_state.get("optimization_message"),
    }
    return recorder.build_cassette(
        case_id=case_id,
        workflow="planning",
        initial_input={"action": action, "plan": deepcopy(plan), "payload": payload_copy},
        baseline_outcome=baseline_outcome,
        metadata={"model": model, **(metadata or {})},
    )


def replay_planning_cassette(
    cassette: dict[str, Any],
    *,
    from_stage: str | None = None,
    to_stage: str | None = None,
    match_mode: str = "exact",
    on_miss: str = "strict",
    overrides: dict[str, Any] | None = None,
    plan_patch: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Replay a planning cassette offline, optionally starting/stopping at any graph cut-point."""
    start_stage = from_stage or "coordinator"
    player = CassettePlayer(cassette, match_mode=match_mode, on_miss=on_miss, overrides=overrides)
    raw_payload = (cassette.get("input") or {}).get("payload") or {}
    payload = _hydrate_payload(raw_payload)
    model = _resolve_model_name(cassette, payload)

    started = perf_counter()
    node_timings: list[dict[str, Any]] = []
    status = "completed"
    error_info = None
    outcome_state: dict[str, Any] = {}

    try:
        initial = _resolve_cut_point_state(cassette, start_stage, payload)
        if plan_patch is not None:
            initial["plan"] = plan_patch(deepcopy(initial["plan"]))
        with activate_replay_hooks(
            llm=player,
            amap=player,
            ocr=player,
            xhs=player,
            memory=OfflineMemoryStore(),
            deterministic=True,
            fast_sleep=True,
        ):
            outcome_state, node_timings = _execute_planning_graph(initial, model=model, to_stage=to_stage)
    except CassetteMissError as exc:
        status = "blocked"
        error_info = {"type": "CassetteMissError", "kind": exc.kind, "key": exc.key, "message": str(exc), "details": exc.details}
    except GuideNeedsInput as exc:
        status = "needs_input"
        error_info = serialize_error(exc)
        if getattr(exc, "plan", None) is not None:
            outcome_state = {**outcome_state, "plan": exc.plan}
    except Exception as exc:
        status = "error"
        error_info = serialize_error(exc)

    if player.first_miss is not None and status != "blocked":
        exc = player.first_miss
        status = "blocked"
        error_info = {"type": "CassetteMissError", "kind": exc.kind, "key": exc.key, "message": str(exc), "details": exc.details}

    total_ms = round((perf_counter() - started) * 1000, 2)
    final_plan = outcome_state.get("plan")
    final_audit = outcome_state.get("audit")
    if final_audit is None and isinstance(final_plan, dict) and final_plan.get("itinerary"):
        final_audit = audit_plan(final_plan)

    return {
        "case_id": cassette["case_id"],
        "workflow": "planning",
        "cut_point": {"from_stage": start_stage, "to_stage": to_stage},
        "match_mode": match_mode,
        "status": status,
        "error": error_info,
        "outcome": {
            "plan": final_plan,
            "audit": final_audit,
            "trace": list(outcome_state.get("trace") or []),
            "attempts": int(outcome_state.get("attempts") or 0),
            "revision_attempts": int(outcome_state.get("revision_attempts") or 0),
            "optimization_applied": outcome_state.get("optimization_applied"),
            "optimization_message": outcome_state.get("optimization_message"),
        },
        "node_timings_ms": node_timings,
        "total_duration_ms": total_ms,
        "player_stats": player.snapshot_stats(),
    }


async def _replay_review_async(
    cassette: dict[str, Any],
    *,
    cut_point: str,
    player: CassettePlayer,
    plan_patch: Callable[[dict[str, Any]], dict[str, Any]] | None,
) -> dict[str, Any]:
    spec = cassette["input"]
    initial_plan = deepcopy(spec["plan"])
    if plan_patch is not None:
        initial_plan = plan_patch(initial_plan)

    store = InMemoryReviewStore(initial_plan)
    model = _resolve_model_name(cassette, spec)
    metadata = cassette.get("metadata") or {}
    supports_required = bool(metadata.get("supports_required", False))
    amap_hook = None if metadata.get("amap_disabled") else player

    if cut_point == "commit_only":
        commits = (cassette.get("checkpoints") or {}).get("review_commits") or []
        if not commits:
            raise CassetteMissError(
                "checkpoint",
                "review_commits",
                f"Cassette {cassette.get('case_id')!r} has no review_commits checkpoint for commit_only cut-point",
            )
        commit_results = []
        with activate_replay_hooks(
            llm=player,
            amap=amap_hook,
            review_commit=store.commit,
            memory=OfflineMemoryStore(),
            deterministic=True,
            fast_sleep=True,
        ):
            for entry in commits:
                before_plan = deepcopy(entry.get("before_plan") or store.plan)
                payload = deepcopy(entry["payload"])
                if "plan_version" in payload:
                    payload["plan_version"] = fingerprint(before_plan)
                outcome = preview_review_action(before_plan, entry["action"], payload)
                acceptance = review_acceptance(before_plan, outcome)
                store.plan = deepcopy(outcome["plan"])
                commit_results.append(
                    {
                        "action": entry["action"],
                        "accepted": acceptance["accepted"],
                        "blocking_issues": acceptance["blocking_issues"],
                        "audit": acceptance["audit"],
                        "trace": outcome.get("trace", []),
                        "optimization_applied": outcome.get("optimization_applied"),
                    }
                )
        final_plan = deepcopy(store.plan)
        return {
            "status": "completed",
            "turns": [],
            "commit_results": commit_results,
            "final_plan": final_plan,
            "final_audit": audit_plan(final_plan) if final_plan.get("itinerary") else None,
            "commits": deepcopy(store.commits),
            "usage": {"rounds": 0, "model_requests": 0, "tool_calls": 0, "map_requests": player.snapshot_stats()["amap_calls"]},
        }

    rewrite_hook = None
    if cut_point == "post_rewrite":
        rewrites = (cassette.get("checkpoints") or {}).get("review_rewrites") or []
        if not rewrites:
            raise CassetteMissError(
                "checkpoint",
                "review_rewrites",
                f"Cassette {cassette.get('case_id')!r} has no review_rewrites checkpoint for post_rewrite cut-point",
            )
        rewrite_hook = FrozenRewriteInterceptor(rewrites)

    workflow = ReviewWorkflow(
        adapter=lambda: ModelAdapter(create_model_client(), model, supports_required=supports_required),
        load_plan=store.load_plan,
        store=OfflineReviewStore(),
    )
    actor = spec.get("actor", "eval-user")
    plan_id = initial_plan["plan_id"]
    conversation_id = spec.get("conversation_id", f"eval-conv-{cassette['case_id']}")
    turns_out: list[dict[str, Any]] = []
    total_usage = {"rounds": 0, "model_requests": 0, "tool_calls": 0, "map_requests": 0}
    prev_run_id: str | None = None
    prev_question_id: str | None = None

    with activate_replay_hooks(
        llm=player,
        amap=amap_hook,
        ocr=player,
        review_commit=store.commit,
        review_rewrite=rewrite_hook,
        memory=OfflineMemoryStore(),
        deterministic=True,
        fast_sleep=True,
    ):
        for idx, turn in enumerate(spec.get("turns") or (), 1):
            turn_payload: dict[str, Any] = {
                "conversation_id": conversation_id,
                "message_id": turn.get("message_id") or f"eval-msg-{idx}",
                "plan_version": turn.get("force_plan_version") or fingerprint(store.plan),
                "text": turn.get("text", ""),
            }
            if turn.get("resume_run_id") == "__PREV_RUN_ID__" and prev_run_id:
                turn_payload["resume_run_id"] = prev_run_id
            elif turn.get("resume_run_id"):
                turn_payload["resume_run_id"] = turn["resume_run_id"]
            if turn.get("answer"):
                answer = deepcopy(turn["answer"])
                if answer.get("question_id") == "__PREV_QUESTION_ID__" and prev_question_id:
                    answer["question_id"] = prev_question_id
                turn_payload["answer"] = answer

            try:
                reply = await workflow.message(actor, plan_id, turn_payload)
            except ValueError as exc:
                turns_out.append({"turn": idx, "rejected": True, "error": str(exc), "reply": None})
                continue

            # Validate public_blocks contract independently.
            blocks_valid = True
            try:
                public_blocks(reply.get("blocks") or [])
            except Exception:
                blocks_valid = False

            prev_run_id = reply.get("run_id")
            q_block = next((b for b in reply.get("blocks") or () if b.get("kind") == "question"), None)
            if q_block:
                prev_question_id = q_block.get("question_id")

            usage = reply.get("usage") or {}
            for k in total_usage:
                total_usage[k] += int(usage.get(k) or 0)

            turns_out.append({"turn": idx, "rejected": False, "blocks_valid": blocks_valid, "reply": reply})

    final_plan = deepcopy(store.plan)
    return {
        "status": "completed",
        "turns": turns_out,
        "commit_results": [],
        "final_plan": final_plan,
        "final_audit": audit_plan(final_plan) if final_plan.get("itinerary") else None,
        "commits": deepcopy(store.commits),
        "usage": total_usage,
    }


def replay_review_cassette(
    cassette: dict[str, Any],
    *,
    cut_point: str = "full_turn",
    match_mode: str = "exact",
    on_miss: str = "strict",
    overrides: dict[str, Any] | None = None,
    plan_patch: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Replay a ReviewWorkflow cassette offline with zero MySQL or network calls."""
    if cut_point not in REVIEW_CUT_POINTS:
        raise ValueError(f"Unknown review cut_point: {cut_point!r}. Expected one of {REVIEW_CUT_POINTS}")
    player = CassettePlayer(cassette, match_mode=match_mode, on_miss=on_miss, overrides=overrides)
    started = perf_counter()
    status = "completed"
    error_info = None
    outcome: dict[str, Any] = {}
    try:
        outcome = asyncio.run(
            _replay_review_async(cassette, cut_point=cut_point, player=player, plan_patch=plan_patch)
        )
    except CassetteMissError as exc:
        status = "blocked"
        error_info = {"type": "CassetteMissError", "kind": exc.kind, "key": exc.key, "message": str(exc), "details": exc.details}
    except Exception as exc:
        status = "error"
        error_info = serialize_error(exc)

    if player.first_miss is not None and status != "blocked":
        exc = player.first_miss
        status = "blocked"
        error_info = {"type": "CassetteMissError", "kind": exc.kind, "key": exc.key, "message": str(exc), "details": exc.details}

    total_ms = round((perf_counter() - started) * 1000, 2)
    return {
        "case_id": cassette["case_id"],
        "workflow": "review",
        "cut_point": {"mode": cut_point},
        "match_mode": match_mode,
        "status": status,
        "error": error_info,
        "outcome": outcome,
        "node_timings_ms": [],
        "total_duration_ms": total_ms,
        "player_stats": player.snapshot_stats(),
    }


def replay_cassette(
    cassette: dict[str, Any],
    *,
    from_stage: str | None = None,
    to_stage: str | None = None,
    review_cut_point: str = "full_turn",
    match_mode: str = "exact",
    on_miss: str = "strict",
    overrides: dict[str, Any] | None = None,
    plan_patch: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Dispatch replay by cassette workflow ('planning' or 'review')."""
    workflow = cassette.get("workflow")
    if workflow == "planning":
        return replay_planning_cassette(
            cassette,
            from_stage=from_stage,
            to_stage=to_stage,
            match_mode=match_mode,
            on_miss=on_miss,
            overrides=overrides,
            plan_patch=plan_patch,
        )
    if workflow == "review":
        return replay_review_cassette(
            cassette,
            cut_point=review_cut_point,
            match_mode=match_mode,
            on_miss=on_miss,
            overrides=overrides,
            plan_patch=plan_patch,
        )
    raise ValueError(f"Unsupported cassette workflow: {workflow!r}")
