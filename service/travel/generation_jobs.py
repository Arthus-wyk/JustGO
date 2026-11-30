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
from service.travel import memory_retrieval
from service.storage import planning_jobs as store
from service.storage.travel_db import compact_routes
from service.xhs_sign.xhs_service import XHSCookieExpiredError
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


def execute_job(plan_id, job_id, plan, payload, *, retry=False, lease=None, memory_actor_id=None, _observation=None):
    """在租约内运行生成图并保存检查点，原子提交后再安排可选的后台补图。"""
    from agent.planning.runtime.xhs_graph import XHS_STAGES, next_xhs_stage, run_xhs_generation
    from service.config import get_env_or_dotenv

    mode = payload.get("mode", "manual")
    lease_arg = {"lease": lease} if lease is not None else {}
    if lease is not None:
        memory_actor_id = lease.get("memory_actor_id")
    def check_emergency_stop():
        if mode == "xhs_auto" and get_env_or_dotenv("TRAVEL_XHS_GENERATION", "off") == "abort":
            raise RuntimeError("小红书自动生成已紧急暂停")

    logger.info("started plan_id=%s job_id=%s", plan_id, job_id)
    digest = store.generation_input_hash(plan, payload, memory_actor_id)
    def progress(stage, state):
        check_emergency_stop()
        following = next_xhs_stage(stage, state) if mode == "xhs_auto" else next_stage(stage, state)
        logger.info("checkpoint plan_id=%s job_id=%s stage=%s next=%s attempts=%s",
                    plan_id, job_id, stage, following, state.get("attempts", 0))
        current = state["plan"]
        checkpoint = {**state, "plan": {**current, "routes": compact_routes(current.get("routes") or [])},
                                                "payload": {}, "resume_stage": following,
                                                "schema_version": CHECKPOINT_SCHEMA_VERSION,
                                                **({"generation_mode": mode} if mode == "xhs_auto" else {})}
        active_stage = stage if following == "done" else following
        with span("checkpoint_save", metadata={"task_id": job_id, "checkpoint_id": plan_id, "stage": stage}):
            if lease is None:
                store.save_checkpoint(plan_id, digest, checkpoint)
                store.update_job(plan_id, job_id, "running", active_stage)
            else:
                store.save_checkpoint(plan_id, digest, checkpoint, job_id=job_id, lease=lease)
                store.update_job(plan_id, job_id, "running", active_stage, lease=lease)
    try:
        check_emergency_stop()
        recovery_started = time.monotonic()
        if retry:
            with span("checkpoint_lookup", metadata={"task_id": job_id, "checkpoint_id": plan_id}):
                resume = store.read_checkpoint(plan_id, digest)
        else:
            resume = None
        # 已存在的无模式检查点属于手动图。显式拒绝跨图恢复。
        if resume and (resume.get("schema_version") != CHECKPOINT_SCHEMA_VERSION
                       or resume.get("generation_mode", "manual") != mode):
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
        entry = XHS_STAGES[0] if mode == "xhs_auto" else "coordinator"
        fresh_start = resume is None
        initial_stage = resume.get("resume_stage") if resume and resume.get("resume_stage") != "done" else entry
        store.update_job(plan_id, job_id, "running", initial_stage, **lease_arg)
        if fresh_start and memory_actor_id is not None and memory_retrieval.memory_read_enabled():
            read_plan = plan
            if mode == "xhs_auto" and payload.get("hotel_strategy") in {"single", "multi"}:
                read_plan = {**plan, "planning": {**(plan.get("planning") or {}),
                                                  "hotel_strategy": payload["hotel_strategy"]}}
            memory = memory_retrieval.read_planning_memory(memory_actor_id, read_plan)
            if _observation is not None:
                _observation.update(metadata={"memory": memory.metadata()})
            # Persist the selected data before the first graph node so takeover never reselects it.
            resume = {"plan": plan, "payload": {}, "trace": [], "action": "generate_from_guide",
                      "resume_stage": entry, "schema_version": CHECKPOINT_SCHEMA_VERSION,
                      "generation_mode": mode, "memory_snapshot": memory.preferences}
            store.save_checkpoint(plan_id, digest, resume,
                                  **({"job_id": job_id, "lease": lease} if lease is not None else {}))
            resume["payload"] = payload
        token = generation_job_id.set(job_id)
        try:
            def run_graph(on_progress):
                if mode == "xhs_auto":
                    return run_xhs_generation(plan, payload, progress=on_progress, resume=resume)
                return run_planning_action(plan, "generate_from_guide", payload,
                                           progress=on_progress, resume=resume)

            import os
            record_dir_raw = os.getenv("TRAVEL_REPLAY_RECORD_DIR", "").strip()
            if record_dir_raw and fresh_start:
                from pathlib import Path as _Path
                from evals.recorder import CassetteRecorder, save_recorded_cassette
                from service.utils.replay_hooks import activate_replay_hooks

                recorder = CassetteRecorder()

                def _recording_progress(stage, state):
                    recorder.record_checkpoint(f"after_{stage}", state)
                    progress(stage, state)

                with activate_replay_hooks(llm=recorder, amap=recorder, ocr=recorder, xhs=recorder, deterministic=True):
                    outcome = run_graph(_recording_progress)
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
                outcome = run_graph(progress)
        finally:
            generation_job_id.reset(token)
        check_emergency_stop()
        result = outcome["plan"]
        if mode == "xhs_auto":
            from service.travel.planning import selected_hotel_ids

            # 只有图执行成功才会将本次生成偏好交给事务提交。
            planning = result["planning"]
            hotels = selected_hotel_ids(planning)
            if payload["hotel_strategy"] == "single" and len(hotels) > 1:
                raise ValueError("单酒店模式生成了多家住宿")
            result = {**result, "pace": payload["pace"], "planning": {
                **planning, "stage": "review", "hotel_strategy": payload["hotel_strategy"],
                "selected_hotel": hotels,
            }}
        store.commit_result(plan_id, job_id, plan, result, **lease_arg)
        if mode == "xhs_auto":
            # 先完成 MySQL 提交再提示补图。Redis 临时故障时仍保留成功计划和高德兜底。
            from service.travel.xhs_photos import enqueue_plan_photos

            try:
                enqueue_plan_photos(result)
            except Exception as exc:
                logger.warning("计划已提交但补图入队失败 job_id=%s error_type=%s", job_id, type(exc).__name__)
        _record_job_outcome(_observation, "completed", lease)
        for event in outcome["plan"]["planning"].get("place_events", []):
            logger.info("place_event plan_id=%s job_id=%s event=%s", plan_id, job_id, event)
        logger.info("completed plan_id=%s job_id=%s", plan_id, job_id)
    except store.LeaseLost:
        _record_lease_lost(_observation)
        logger.info("lease_lost plan_id=%s job_id=%s", plan_id, job_id)
    except XHSCookieExpiredError:
        # 未被住宿或餐饮节点降级处理的风控属于阻断错误，原计划不提交。
        try:
            store.update_job(plan_id, job_id, "failed", "failed",
                             "小红书 Cookie 未配置、已过期或触发风控，请更换后重试", **lease_arg)
            _record_job_outcome(_observation, "failed", lease)
        except store.LeaseLost:
            _record_lease_lost(_observation)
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
