import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

logger = logging.getLogger("travel.generation")
CHECKPOINT_SCHEMA_VERSION = 5
if not logger.handlers:
    directory = Path(__file__).resolve().parents[2] / "logs"
    directory.mkdir(exist_ok=True)
    handler = RotatingFileHandler(directory / "generation.log", maxBytes=5_000_000, backupCount=5, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)

from agent.planning.implementations.schedule import after_audit
from agent.planning.implementations.itinerary_nodes import after_itinerary
from agent.planning.runtime.context import generation_job_id
from agent.planning.planner import run_planning_action
from service.travel.guide import GuideNeedsInput
from service.storage import planning_jobs as store
from service.storage.travel_db import compact_routes
import json
import math
import time
from observability import span
from observability.context import use_trace_context


def next_stage(stage, state):
    stages = {"coordinator": "generate_guide", "activity_agent": "search_places",
              "place_match_agent": "default_choices", "default_choices": "prepare_draft",
              "prepare_draft": "itinerary_agent", "route_agent": "schedule_agent", "schedule_agent": "audit_agent"}
    if stage == "itinerary_agent":
        return after_itinerary(state)
    if stage == "audit_agent":
        return after_audit(state)
    return stages.get(stage, "done")


def execute_claimed_job(lease):
    with use_trace_context(lease.get('trace_context') or {}):
        with span("worker_attempt", metadata={"task_id": lease['job_id'], "plan_id": lease['plan_id'],
                 "worker_id": lease['worker_id'], "attempt": lease['lease_version'],
                 "fencing_token": lease['lease_version'],
                 "failover": lease['lease_version'] > 1}) as observation:
            execute_job(lease['plan_id'], lease['job_id'], lease['plan'], lease['payload'],
                        retry=True, lease=lease, _observation=observation)


def _record_lease_lost(observation):
    # 无论主路径还是异常写库阶段发生租约丢失，都统一记录为 WARNING/lease_lost，方便追踪接管过程。
    if observation is not None:
        observation.update(level="WARNING", metadata={"status": "lease_lost"})


def _record_job_outcome(observation, status, lease):
    if observation is None:
        return
    metadata = {"status": status}
    queued_at = lease.get("trace_queued_at") if lease else None
    try:
        if isinstance(queued_at, (int, float)) and math.isfinite(queued_at):
            duration = (time.time() - queued_at) * 1000
            if duration >= 0 and math.isfinite(duration):
                metadata["task_duration_ms"] = round(duration, 2)
    except (OverflowError, ValueError):
        pass
    observation.update(metadata=metadata, **({"level": "ERROR"} if status == "failed" else {}))


def execute_job(plan_id, job_id, plan, payload, *, retry=False, lease=None, _observation=None):
    logger.info("started plan_id=%s job_id=%s", plan_id, job_id)
    digest = store.fingerprint({"plan": plan, "payload": payload})
    def progress(stage, state):
        following = next_stage(stage, state)
        logger.info("checkpoint plan_id=%s job_id=%s stage=%s next=%s attempts=%s",
                    plan_id, job_id, stage, following, state.get("attempts", 0))
        current = state["plan"]
        checkpoint = {**state, "plan": {**current, "routes": compact_routes(current.get("routes") or [])},
                                                "payload": {}, "resume_stage": following,
                                                "schema_version": CHECKPOINT_SCHEMA_VERSION}
        active_stage = stage if following == "done" else following
        with span("checkpoint_save", metadata={"task_id": job_id, "checkpoint_id": plan_id, "stage": stage}):
            if lease is None:
                store.save_checkpoint(plan_id, digest, checkpoint)
                store.update_job(plan_id, job_id, "running", active_stage)
            else:
                store.save_checkpoint(plan_id, digest, checkpoint, job_id=job_id, lease=lease)
                store.update_job(plan_id, job_id, "running", active_stage, lease=lease)
    try:
        recovery_started = time.monotonic()
        if retry:
            with span("checkpoint_lookup", metadata={"task_id": job_id, "checkpoint_id": plan_id}):
                resume = store.read_checkpoint(plan_id, digest)
        else:
            resume = None
        if resume and resume.get("schema_version") != CHECKPOINT_SCHEMA_VERSION:
            resume = None
        if resume:
            with span("checkpoint_restore", metadata={"task_id": job_id, "checkpoint_id": plan_id,
                                                       "stage": resume.get("resume_stage")}) as restore_observation:
                resume["payload"] = payload
                if resume.get("resume_stage") == "itinerary_agent":
                    resume["format_attempts"] = 0
                logger.info("resuming plan_id=%s job_id=%s next=%s", plan_id, job_id, resume["resume_stage"])
                restore_observation.update(metadata={"recovery_duration_ms": round((time.monotonic() - recovery_started) * 1000, 2)})
                if _observation is not None:
                    _observation.update(metadata={"checkpoint_id": plan_id})
        lease_arg = {'lease': lease} if lease is not None else {}
        initial_stage = resume.get("resume_stage") if resume and resume.get("resume_stage") != "done" else "coordinator"
        store.update_job(plan_id, job_id, "running", initial_stage, **lease_arg)
        token = generation_job_id.set(job_id)
        try:
            import os
            record_dir_raw = os.getenv("TRAVEL_REPLAY_RECORD_DIR", "").strip()
            if record_dir_raw and resume is None:
                from pathlib import Path as _Path
                from evals.recorder import CassetteRecorder, save_recorded_cassette
                from service.utils.replay_hooks import activate_replay_hooks

                recorder = CassetteRecorder()

                def _recording_progress(stage, state):
                    recorder.record_checkpoint(f"after_{stage}", state)
                    progress(stage, state)

                with activate_replay_hooks(llm=recorder, amap=recorder, ocr=recorder, deterministic=True):
                    outcome = run_planning_action(plan, "generate_from_guide", payload,
                        progress=_recording_progress, resume=resume)
                try:
                    cassette = recorder.build_cassette(
                        case_id=f"job_{job_id}",
                        workflow="planning",
                        initial_input={"action": "generate_from_guide", "plan": plan, "payload": payload},
                        baseline_outcome={
                            "status": "completed",
                            "plan": outcome["plan"],
                            "audit": outcome.get("audit"),
                            "trace": outcome.get("trace", []),
                            "attempts": int(outcome.get("attempts") or 0),
                            "revision_attempts": int(outcome.get("revision_attempts") or 0),
                        },
                        metadata={"plan_id": plan_id, "job_id": job_id},
                    )
                    save_recorded_cassette(cassette, _Path(record_dir_raw))
                except Exception:
                    logger.warning("Failed to save recorded replay cassette for job_id=%s", job_id)
            else:
                outcome = run_planning_action(plan, "generate_from_guide", payload,
                    progress=progress, resume=resume)
        finally:
            generation_job_id.reset(token)
        store.commit_result(plan_id, job_id, plan, outcome["plan"], **lease_arg)
        _record_job_outcome(_observation, "completed", lease)
        for event in outcome["plan"]["planning"].get("place_events", []):
            logger.info("place_event plan_id=%s job_id=%s event=%s", plan_id, job_id, event)
        logger.info("completed plan_id=%s job_id=%s", plan_id, job_id)
    except store.LeaseLost:
        _record_lease_lost(_observation)
        logger.info("lease_lost plan_id=%s job_id=%s", plan_id, job_id)
    except GuideNeedsInput as exc:
        logger.warning("needs_input plan_id=%s job_id=%s reason=%s", plan_id, job_id, exc)
        if getattr(exc, 'plan', None) is not None:
            try:
                store.commit_result(plan_id, job_id, plan, {**plan, 'planning': exc.plan['planning']}, needs_input=str(exc)[:500], **lease_arg)
                _record_job_outcome(_observation, "needs_input", lease)
            except store.LeaseLost:
                _record_lease_lost(_observation)
                return
            except Exception as save_error:
                logger.exception('failed to save partial generation plan_id=%s', plan_id)
                try:
                    store.update_job(plan_id, job_id, 'failed', 'failed', str(save_error)[:500], **lease_arg)
                    _record_job_outcome(_observation, "failed", lease)
                except store.LeaseLost:
                    _record_lease_lost(_observation)
            return
        try:
            store.update_job(plan_id, job_id, "needs_input", "guide_agent", str(exc)[:500], **lease_arg)
            _record_job_outcome(_observation, "needs_input", lease)
        except store.LeaseLost:
            _record_lease_lost(_observation)
    except Exception as exc:
        from service.utils.request_log import log_error
        log_error(exc, plan_id=plan_id, job_id=job_id, stage="generation_job")
        logger.exception("failed plan_id=%s job_id=%s", plan_id, job_id)
        try:
            store.update_job(plan_id, job_id, "failed", "failed", str(exc)[:500], **({'lease': lease} if lease is not None else {}))
            _record_job_outcome(_observation, "failed", lease)
        except store.LeaseLost:
            _record_lease_lost(_observation)
