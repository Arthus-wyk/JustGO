"""
行程审核多轮对话协调工作流中枢 (Review Workflow - 无试算直接执行版)
"""

from __future__ import annotations

import asyncio
import json
import os
from collections import OrderedDict
from collections.abc import Callable
from copy import deepcopy
from pathlib import Path
from time import time
from uuid import uuid4

from agent.chat.review.contracts import CancelReviewRun, Delivery, ParentDelivery, ReviewMessage
from agent.chat.review.questions import ReviewPaused, answer_text, question_block, clarification
from agent.chat.review.checkpoints import WAIT_SECONDS, snapshot, restore, restore_runtime
from agent.chat.review.output import public_blocks
from pydantic import ValidationError
from agent.chat.review.delivery import task_delivery
from agent.chat.review.evidence import EvidenceLedger, ReviewScope
from agent.chat.review.guards import delivery_blocks
from agent.chat.review.history import HistoryTurn, build_context
from agent.chat.review.rewrite import RewrittenPlan, rewrite_user_intent
from agent.chat.review.runtime import ReviewRun, ReviewRuntime
from agent.chat.review.catalog import review_tool_session
from agent.chat.review.loop import run_agent
from agent.chat.review.model_adapter import ModelAdapter, ReviewModelError
from agent.chat.review.prompts import PARENT_PROMPT
from agent.chat.review.tracing import finish_review_trace, review_trace
from service.storage.planning_jobs import fingerprint
from service.storage.review_conversations import MySQLReviewStore, ReviewRunConflict
from service.utils.request_log import write_event
from observability import span

class ReviewWorkflow:
    def __init__(
        self,
        adapter: Callable[[], ModelAdapter],
        load_plan: Callable[[str], tuple[dict | None, dict | None]],
        *,
        store=None,
    ) -> None:
        self._adapter = adapter
        self._load_plan = load_plan
        self._store = store if store is not None else MySQLReviewStore()
        self._runs: OrderedDict[tuple[str, str, str], ReviewRun] = OrderedDict()

    async def message(self, actor: str, plan_id: str, payload: dict | ReviewMessage) -> dict:
        request = ReviewMessage.model_validate(payload)
        record_dir_raw = os.getenv("TRAVEL_REPLAY_RECORD_DIR", "").strip()
        recorder = None
        initial_plan_snapshot = None
        if record_dir_raw:
            from evals.recorder import CassetteRecorder
            recorder = CassetteRecorder()
            try:
                initial_plan_snapshot = await self._plan(plan_id)
            except Exception:
                initial_plan_snapshot = None
        with span("review_agent", kind="agent", input=request.model_dump(mode="json"),
                  metadata={"plan_id": plan_id}) as observation:
            with review_trace(actor, plan_id, request.conversation_id, request.text) as trace:
                if recorder is not None:
                    from service.utils.replay_hooks import activate_replay_hooks
                    with activate_replay_hooks(
                        llm=recorder, amap=recorder, ocr=recorder, review_rewrite=recorder, deterministic=True,
                    ):
                        result = await self._message(actor, plan_id, request)
                else:
                    result = await self._message(actor, plan_id, request)
                finish_review_trace(trace, result)
            if recorder is not None and initial_plan_snapshot is not None:
                try:
                    from evals.recorder import save_recorded_cassette
                    cassette = recorder.build_cassette(
                        case_id=f"review_{result.get('run_id', request.message_id)}",
                        workflow="review",
                        initial_input={
                            "actor": actor,
                            "plan_id": plan_id,
                            "conversation_id": request.conversation_id,
                            "plan": initial_plan_snapshot,
                            "turns": [{"message_id": request.message_id, "text": request.text}],
                        },
                        baseline_outcome={
                            "status": "completed",
                            "turns": [{"turn": 1, "rejected": False, "blocks_valid": True, "reply": result}],
                            "usage": result.get("usage") or {},
                        },
                        metadata={"plan_id": plan_id, "run_id": result.get("run_id")},
                    )
                    save_recorded_cassette(cassette, Path(record_dir_raw))
                except Exception:
                    pass
            failed = result.get("status") == "failed"
            observation.update(output=result, metadata={"plan_id": plan_id, "status": result.get("status"),
                                                        "error_code": result.get("error")},
                               **({"level": "ERROR", "status_message": result.get("error") or "failed"} if failed else {}))
            return result

    async def _message(self, actor: str, plan_id: str, payload: dict | ReviewMessage) -> dict:
        request = ReviewMessage.model_validate(payload)
        plan = await self._plan(plan_id)
        version = fingerprint(plan)
        key = actor, plan_id, request.conversation_id
        run = self._runs.get(key)
        digest = fingerprint(request.model_dump(mode="json"))

        if run and request.message_id in run.replies:
            previous_digest, reply = run.replies[request.message_id]
            if previous_digest != digest:
                raise ValueError("REVIEW_RUN_CONFLICT")
            return reply
        # 幂等回放必须优先于版本检查：重复提交原操作不能因已更新版本再次执行。
        previous = await asyncio.to_thread(self._store.find_reply, key, request.message_id)
        if previous is not None:
            previous_digest, reply = previous
            if previous_digest != digest:
                raise ValueError("REVIEW_RUN_CONFLICT")
            return reply

        checkpoint = await asyncio.to_thread(self._store.get, key)
        if checkpoint and checkpoint[1].get("request_id") == request.message_id:
            if checkpoint[1].get("digest") != digest:
                raise ValueError("REVIEW_RUN_CONFLICT")
            if checkpoint[0] != "running":
                return checkpoint[2]
        if checkpoint and checkpoint[0] == "waiting_user" and checkpoint[2]["plan_version"] != version:
            stale = self._stale_reply(checkpoint[2])
            await asyncio.to_thread(self._store.invalidate, key, stale["run_id"], stale)
            checkpoint = ("stale", checkpoint[1], stale)
        if request.plan_version != version:
            raise ValueError("STALE_PLAN_VERSION")

        if run and run.running:
            raise ValueError("REVIEW_RUN_CONFLICT")

        # Resuming keeps the public run ID, but the old worker must lose write access.
        lease_token = uuid4().hex
        if request.answer:
            if not checkpoint or checkpoint[0] != "waiting_user" or not request.resume_run_id:
                raise ValueError("REVIEW_RUN_CONFLICT")
            _, state, previous_reply = checkpoint
            if state["run_id"] != request.resume_run_id or state["version"] != version:
                raise ValueError("REVIEW_RUN_CONFLICT")
            combined = answer_text(request.answer, (state["question"],), request.answer.custom_text or request.text)
            await asyncio.to_thread(self._store.claim, key, request.resume_run_id, request.answer.question_id, lease_token)
            run = restore(state)
            if run.evidence.scope != ReviewScope(actor, plan_id, request.conversation_id, run.run_id, version):
                raise ValueError("REVIEW_RUN_CONFLICT")
            run.latest = previous_reply
            run.messages.append(combined)
            if run.parent_messages:
                run.parent_messages.append({"role": "user", "content": combined})
            run.question = None
            self._runs[key] = run
        elif request.resume_run_id:
            raise ValueError("REVIEW_RUN_CONFLICT")
        else:
            if not request.text.strip() or checkpoint and checkpoint[0] in {"waiting_user", "running"}:
                raise ValueError("REVIEW_RUN_CONFLICT")
            if key not in self._runs and len(self._runs) >= 128:
                old_key = next((entry for entry, state in self._runs.items() if not state.running), None)
                if old_key is None:
                    raise ValueError("REVIEW_RUN_CONFLICT")
                self._runs.pop(old_key)
            run = ReviewRun(version, replies=run.replies if run else {})
            run.messages = [request.text]
            scope = ReviewScope(actor, plan_id, request.conversation_id, run.run_id, version)
            run.evidence = EvidenceLedger(scope)
            replay = await asyncio.to_thread(self._store.start, key, run.run_id, lease_token, version,
                                             request.message_id, digest)
            if replay is not None:
                return replay
            self._runs[key] = run

        self._runs.move_to_end(key)
        run.running = True
        run.state = "running"
        try:
            run.history = [HistoryTurn(*turn) for turn in await asyncio.to_thread(self._store.recent, key, 8)]
            result = await self._respond(run, plan, run.evidence)

            # 即使持久化层异常，也先保存本进程内的真实提交回执，供 status 查询。
            run.latest = result
            run.state = result["status"]
            stored_state = {**(run.saved_runtime or {}), "request_id": request.message_id, "digest": digest}
            context = build_context(result, run.tool_events, run.last_rewritten)
            await asyncio.to_thread(self._store.complete, key, lease_token, run.expires_at,
                                    result, stored_state, run.messages[-1], context)
            run.replies[request.message_id] = (digest, result)
            if len(run.replies) > 64:
                run.replies.pop(next(iter(run.replies)))
            return result
        except asyncio.CancelledError:
            saved = run.version != version
            cancelled = self._reply(run, "clarify" if saved else "failed",
                                    [{"kind": "commit", "commit_id": run.run_id, "plan_version": run.version}] if saved else [],
                                    "行程修改已保存，连接已断开，请重新读取后继续。" if saved else "连接已断开。",
                                    "REQUEST_CANCELLED")
            try:
                await asyncio.to_thread(self._store.save, key, lease_token, run.expires_at, cancelled, {})
            except ReviewRunConflict:
                # The completion thread may already have committed the reply.
                pass
            else:
                run.latest = cancelled
                run.replies[request.message_id] = (digest, cancelled)
            raise
        except Exception as exc:
            write_event("review.events", {"run_id": run.run_id, "event": "review_execution_failed", "type": type(exc).__name__})
            saved_blocks = ([{"kind": "commit", "commit_id": run.run_id, "plan_version": run.version}]
                            if run.version != version else [])
            result = self._reply(run, "failed", saved_blocks,
                "执行中断，已保存的修改仍保留，请重新读取后继续。", "REVIEW_EXECUTION_INTERRUPTED")
            await asyncio.to_thread(self._store.save, key, lease_token, run.expires_at, result, {})
            run.latest = result
            return result
        finally:
            run.running = False

    async def status(self, actor: str, plan_id: str, conversation_id: str, run_id: str | None = None) -> dict:
        plan = await self._plan(plan_id)
        key = actor, plan_id, conversation_id
        run = self._runs.get(key)
        if run and run.running:
            return self._reply(run, "running", [], "正在处理。")
        checkpoint = await asyncio.to_thread(self._store.get, key)
        if checkpoint is None:
            if run is None or run.latest is None or run_id and run.run_id != run_id:
                raise LookupError("REVIEW_RUN_NOT_FOUND")
            return run.latest
        state, _, reply = checkpoint
        if run_id and reply["run_id"] != run_id:
            raise LookupError("REVIEW_RUN_NOT_FOUND")
        if reply["plan_version"] != fingerprint(plan):
            if state == "waiting_user":
                stale = self._stale_reply(reply)
                await asyncio.to_thread(self._store.invalidate, key, stale["run_id"], stale)
                return stale
            if state != "stale":
                raise ValueError("STALE_PLAN_VERSION")
        if state == "running":
            return {**reply, "status": "running", "blocks": [], "message": "正在处理；请勿重复提交。"}
        return reply

    @staticmethod
    def _stale_reply(reply: dict) -> dict:
        return {**reply, "status": "stale", "blocks": [b for b in reply["blocks"] if b["kind"] != "question"],
                "error": "STALE_PLAN_VERSION", "message": "行程已更新，旧问题已失效，请重新提出需求。"}

    async def cancel(self, actor: str, plan_id: str, payload: dict) -> dict:
        request = CancelReviewRun.model_validate(payload)
        key = actor, plan_id, request.conversation_id
        plan = await self._plan(plan_id)
        if fingerprint(plan) != request.plan_version:
            raise ValueError("STALE_PLAN_VERSION")
        checkpoint = await asyncio.to_thread(self._store.get, key)
        if not checkpoint or checkpoint[2]["run_id"] != request.run_id:
            raise ValueError("REVIEW_RUN_CONFLICT")
        status, state, reply = checkpoint
        if status == "cancelled":
            return reply
        if status != "waiting_user":
            raise ValueError("REVIEW_RUN_CONFLICT")
        lease_token = uuid4().hex
        await asyncio.to_thread(self._store.claim, key, request.run_id, state["question"]["question_id"], lease_token)
        run = restore(state)
        result = self._reply(run, "cancelled", [b for b in reply["blocks"] if b["kind"] != "question"],
                             "已取消后续操作，已保存的修改仍保留。")
        await asyncio.to_thread(self._store.save, key, lease_token, run.expires_at, result, {})
        run.latest = result
        self._runs[key] = run
        return result

    async def _plan(self, plan_id: str) -> dict:
        plan, error = await asyncio.to_thread(self._load_plan, plan_id)
        if error or plan is None:
            raise LookupError("PLAN_NOT_FOUND")
        return deepcopy(plan)

    async def _respond(self, run: ReviewRun, plan: dict, ledger: EvidenceLedger) -> dict:
        try:
            adapter = self._adapter()
        except (ValueError, RuntimeError):
            return self._reply(run, "failed", [], "模型尚未配置。", "MODEL_UNAVAILABLE")

        can_edit = plan.get("planning", {}).get("stage") in {"review", "confirmed"}
        runtime = ReviewRuntime(run, plan, ledger, adapter)
        restore_runtime(runtime)
        try:
            with run.budget.active():
                async with review_tool_session(runtime, "parent") as registry:
                    result = await self._run_parent(runtime, registry, can_edit)
                # MCP 超时先结束客户端等待；服务端短事务在会话清理时才收齐结果。
                if runtime.applied is not None and result["plan_version"] != run.version:
                    return self._committed_reply(runtime, result.get("error") or "REQUEST_INTERRUPTED")
                return result
        except ReviewPaused:
            run.expires_at = time() + WAIT_SECONDS
            run.question["expires_at"] = run.expires_at
            blocks = [*runtime.ledger.facts.values(), *runtime.candidate_deliveries]
            groups = list(runtime.ledger.candidate_groups)
            for ref in groups:
                verified = delivery_blocks(Delivery(kind="candidates", refs=[ref]), runtime.ledger) or []
                blocks.extend(b for b in verified if b not in blocks)
            blocks.extend(block for commit in runtime.commits for block in commit.blocks)
            run.saved_runtime = snapshot(runtime)
            return self._reply(run, "waiting_user", [*blocks, run.question], "请回答后继续。")
        finally:
            await adapter.aclose()

    @staticmethod
    def _parent_context(runtime: ReviewRuntime, can_edit: bool) -> dict:
        plan = runtime.plan
        return {
            "plan_version": runtime.run.version, "stage": plan.get("planning", {}).get("stage"),
            "can_edit": can_edit, "rewritten_plan": runtime.rewritten.model_dump(mode="json"),
            "anchors": [{key: item[key] for key in ("day", "item_id", "title", "category") if key in item}
                        for item in plan.get("itinerary", ()) if item.get("category") != "home_anchor"],
            "pending_items": [{key: item[key] for key in ("item_id", "title", "category") if key in item}
                              for item in plan.get("planning", {}).get("unscheduled_items", ()) if item.get("manual_pending")],
            "already_saved": [{"commit_id": commit.commit_id,
                               "operations": [{key: op[key] for key in ("action", "item_id") if key in op}
                                              for op in commit.operations]} for commit in runtime.commits],
        }

    async def _parent_messages(self, runtime: ReviewRuntime, can_edit: bool) -> tuple[RewrittenPlan, list[dict]]:
        """Resolve the latest answer without losing the parent's completed tool transcript."""
        run = runtime.run
        dialogue = [entry for turn in run.history for entry in turn.as_messages()]
        if run.parent_messages:
            completed = self._parent_context(runtime, can_edit)["already_saved"]
            dialogue.append({"role": "assistant", "content": json.dumps({"already_saved": completed}, ensure_ascii=False)})
        dialogue.extend({"role": "user", "content": text} for text in run.messages)
        rewritten = await rewrite_user_intent(runtime.adapter, dialogue, runtime.plan, run.budget)
        runtime.rewritten = rewritten
        run.last_rewritten = rewritten.rewritten_prompt
        if rewritten.needs_clarification:
            run.question = question_block(rewritten.question or clarification(rewritten.clarification_question or "请补充具体要求。"))
            if run.question is None:
                raise ReviewModelError("MODEL_SCHEMA_INVALID")
            raise ReviewPaused()
        current = json.dumps(self._parent_context(runtime, can_edit), ensure_ascii=False)
        if not run.parent_messages:
            run.parent_messages = [{"role": "system", "content": PARENT_PROMPT},
                                   {"role": "system", "content": current}, *dialogue]
        else:
            # Remaining task indexes belong to the new plan, not the pre-answer plan.
            runtime.completed_search_tasks.clear()
            for entry in run.parent_messages:
                if entry["role"] == "system" and entry["content"].startswith('{"plan_version":'):
                    entry["content"] = current
            run.parent_messages.append({"role": "system", "content":
                "仅执行回答后的剩余目标；already_saved已保存，禁止重复提交。最新回答取消的修改不得继续执行。"})
        return rewritten, run.parent_messages

    async def _run_parent(self, runtime: ReviewRuntime, registry, can_edit: bool) -> dict:
        run, plan, ledger, adapter = runtime.run, runtime.plan, runtime.ledger, runtime.adapter
        try:
            with run.budget.active():
                rewritten, messages = await self._parent_messages(runtime, can_edit)
                has_edit_task = any(task.type == "edit" for task in rewritten.tasks)
                if has_edit_task and not can_edit and plan.get("planning", {}).get("stage") is not None:
                    return self._reply(run, "failed", [], "当前行程不可修改，请先进入审核编辑阶段。", "PLAN_NOT_EDITABLE")

                # 3. 执行 ReAct 推理循环（最多 2 轮纠错）
                for attempt in range(2):
                    answer = await run_agent(
                        adapter,
                        "parent",
                        messages,
                        registry,
                        runtime.context,
                        run.budget,
                        schema=ParentDelivery.model_json_schema(),
                        required_tool="apply_review_changes" if (attempt and has_edit_task and runtime.applied is None) else None,
                        tool_events=run.tool_events,
                    )
                    delivery = ParentDelivery.model_validate_json(answer.content)

                    pending_task = next((task for task in delivery.tasks if task.status == "clarify"), None)
                    if pending_task or delivery.kind == "clarify":
                        question = (pending_task.question or clarification(pending_task.message or pending_task.label)) if pending_task else clarification("请补充具体要求。")
                        run.question = question_block(question)
                        if run.question is None:
                            raise ReviewModelError("MODEL_SCHEMA_INVALID")
                        messages.append({"role": "assistant", "content": answer.content})
                        raise ReviewPaused()
                    # 如果已经成功调用 apply_review_changes 落库，直接构造最终成功响应
                    if runtime.applied is not None:
                        incomplete = any(task.status != "done" for task in delivery.tasks)
                        return self._committed_reply(runtime, "TASK_EXECUTION_INCOMPLETE" if incomplete else None, delivery)

                    if delivery.kind == "review":
                        mixed = task_delivery(delivery, ledger)
                        if mixed and not has_edit_task:
                            if mixed.has_failed:
                                return self._reply(run, "failed", mixed.blocks, "部分任务执行失败。", "TASK_EXECUTION_FAILED")
                            if mixed.has_pending:
                                return self._reply(run, "clarify", mixed.blocks, "请补充所需信息。")
                            return self._reply(run, "done", mixed.blocks, "已整理可核验的结果。")
                        blocks = None
                    else:
                        blocks = delivery_blocks(Delivery(kind=delivery.kind, refs=delivery.refs), ledger)

                    if blocks is not None and not has_edit_task:
                        if delivery.kind == "clarify":
                            run.question = question_block(clarification(rewritten.clarification_question or "请补充具体要求。"))
                            raise ReviewPaused()
                        return self._reply(run, "done", blocks, "已整理可核验的结果。")

                    if answer.corrected_final:
                        break

                    if not attempt:
                        write_event("review.events", {"run_id": run.run_id, "event": "parent_evidence_rejected"})
                        correction = (
                            "用户包含修改意图，请先通过搜索/查询获取真实证据 ID，再调用 apply_review_changes 完成修改并落库。"
                            if has_edit_task
                            else "交付引用未通过账本校验，请先调用工具查询或检索，仅引用本轮工具返回的真实 ID。"
                        )
                        messages.append({"role": "system", "content": correction})

        except ReviewModelError as exc:
            if runtime.applied is not None:
                return self._committed_reply(runtime, exc.code)
            if not exc.allows_evidence_fallback:
                message = {
                    "STALE_PLAN_VERSION": "行程已变化，刷新后再操作。",
                    "PERMISSION_DENIED": "当前没有权限操作这份行程。",
                    "TOOL_ARGUMENT_INVALID": "参数校验未通过，请补充日期或地点后重试。",
                }.get(exc.code, "暂时无法完成这次操作。")
                return self._reply(run, "failed", [], message, exc.code)
            error = exc.code
        else:
            error = "UNVERIFIED_RESULT"

        if runtime.applied is not None:
            return self._committed_reply(runtime, error)

        # 故障自愈：若搜索已拿到候选但模型最后一步输出格式异常，降级返回候选列表
        pending_with_evidence = [task for task in runtime.pending if task.candidates]
        if not ledger.candidate_groups and len(pending_with_evidence) == 1:
            task = pending_with_evidence.pop()
            runtime.record_search(task, list(task.candidates))
        has_edit_task = runtime.rewritten is not None and any(task.type == "edit" for task in runtime.rewritten.tasks)
        if not has_edit_task and 0 < len(ledger.candidate_groups) <= 8:
            blocks = delivery_blocks(Delivery(kind="candidates", refs=list(ledger.candidate_groups)), ledger)
            if blocks:
                return self._reply(run, "done", [*ledger.facts.values(), *blocks], "已为您找到以下真实地点：")

        return self._reply(run, "failed", [], "未能完成操作，请稍后重试或补充具体信息。", error)

    def _committed_reply(self, runtime: ReviewRuntime, error: str | None = None,
                         delivery: ParentDelivery | None = None) -> dict:
        blocks = [*runtime.ledger.facts.values(), *runtime.candidate_deliveries]
        blocks.extend({"kind": "place_detail", **detail.model_dump(mode="json")}
                      for detail in runtime.ledger.place_details(runtime.ledger.scope))
        for commit in runtime.commits:
            for block in commit.blocks:
                if block not in blocks:
                    blocks.append(block)
        groups: dict[int, list[str]] = {}
        for ref, group in runtime.ledger.candidate_groups.items():
            groups.setdefault(id(group), []).append(ref)
        for refs in groups.values():
            evidence = delivery_blocks(Delivery(kind="candidates", refs=refs), runtime.ledger)
            if evidence:
                blocks.extend(block for block in evidence if block not in blocks)
        if delivery:
            for task in delivery.tasks:
                if task.kind == "edit":
                    continue
                verified = task_delivery(ParentDelivery(kind="review", tasks=[task]), runtime.ledger)
                if verified:
                    blocks.extend(block for block in verified.blocks
                                  if block["kind"] != "task_status" and block not in blocks)
        message = "部分修改已保存，后续操作未完成，请重新读取后继续。" if error else "已完成修改并更新行程。"
        warnings = list(dict.fromkeys(warning for commit in runtime.commits for warning in commit.warnings))
        if warnings:
            message += f"（提示：{'；'.join(warnings)}）"
        return self._reply(runtime.run, "clarify" if error else "done", blocks, message, error)

    @staticmethod
    def _reply(run: ReviewRun, status: str, blocks: list[dict], message: str, error: str | None = None) -> dict:
        try:
            blocks = public_blocks(blocks)
        except (ValidationError, ValueError, TypeError):
            receipts = []
            for block in blocks:
                if block.get("kind") == "commit":
                    receipts.extend(public_blocks([block]))
            blocks = receipts
            status, message, error = "failed", "结果格式未通过校验；已保存的修改仍保留，请重新读取后重试。", "INVALID_REVIEW_BLOCKS"
        return {
            "schema_version": 1,
            "run_id": run.run_id,
            "plan_version": run.version,
            "status": status,
            "blocks": blocks,
            "message": message,
            "error": error,
            "usage": {
                "rounds": run.budget.rounds,
                "model_requests": run.budget.requests,
                "tool_calls": run.budget.tools,
                "map_requests": run.budget.map_requests,
            },
        }
