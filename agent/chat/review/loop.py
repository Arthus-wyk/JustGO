"""受共享预算约束的模型/MCP 工具循环；保留角色权限、错误纠正、超时和取消透传。"""

import asyncio
import json
from collections.abc import Callable
from copy import deepcopy
from hashlib import sha256
from random import uniform
from time import perf_counter

from agent.chat.review.compaction import compact_loop_messages
from agent.chat.review.questions import ReviewPaused
from agent.chat.review.model_adapter import ModelAdapter, ModelTurn, ReviewModelError, Role, RunBudget
from agent.chat.review.history import safe_tool_event
from agent.tools.context import ToolContext
from agent.tools.dispatcher import ToolExecutor
from agent.tools.registry import ToolRegistry
from agent.tools.mcp import private_tool_session
from agent.tools.schemas.errors import ErrorCode
from agent.tools.schemas.outputs import ToolResult
from service.utils.replay_hooks import fast_retry_sleep
from service.utils.request_log import write_event
from service.utils.runtime_log import record_event
from agent.chat.review.tracing import agent_fields, trace_agent
from observability import span

_FATAL_TOOL_REASONS = frozenset({
    "STALE_PLAN_VERSION",
    "MAP_BUDGET_EXHAUSTED",
    "BUDGET_EXHAUSTED",
    "MAP_CANCELLED",
})
_ISOLATED_RETRY_REASONS = frozenset({
    "INSUFFICIENT_EVIDENCE",
    "ITEM_NOT_FOUND",
    "DELEGATION_FAILED",
})


def _tool_reply(result: ToolResult, fields: set[str]) -> str:
    """
    将工具执行结果包装为给模型的标准化 JSON 回复报文。

    【职能与场景】
    当工具执行完毕（无论成功、部分成功还是失败）后，生成供 LLM 理解的下一轮系统/工具输入。
    
    【设计思路】
    1. 屏蔽底层技术细节：对模型暴露易懂的业务错误码（如 ITEM_NOT_FOUND, STALE_PLAN_VERSION 等），屏蔽 Python 异常堆栈；
    2. 参数校验定向引导：当发生 Pydantic 校验错误（validation_error）时，解析出具体出错的字段路径（issue['path']），
       动态生成精准的纠错提示（如“请检查字段：day, item_id”），指导模型在下一轮有针对性地修复入参；
    3. 标准信封结构：统一返回 {"ok": bool, "data": ..., "warnings": [...], "error": ...}，让模型形成稳定的条件反射。

    :param result: 底层工具执行器返回的 ToolResult 结构；
    :param fields: 该工具 input_schema 中声明的合法字段集合，用于生成校验提示。
    :return: 序列化后的 JSON 字符串（ensure_ascii=False, allow_nan=False 防止异常浮点数污染）。
    [注意副作用]：无副作用。
    """
    error = result.error
    failure = None
    warnings = []
    # 处理工具执行彻底失败的场景
    if result.status == "error" and error is not None:
        reason = error.details.get("reason")
        # 优先采用业务明确的错误原因（如未找到地点、版本过期、委派失败、证据不足），否则降级使用错误码枚举名
        code = reason if reason in {"ITEM_NOT_FOUND", "STALE_PLAN_VERSION", "DELEGATION_FAILED",
                                    "INSUFFICIENT_EVIDENCE", "SEARCH_BUDGET_EXHAUSTED"} else error.code.value
        failure = {"code": code, "message": error.message, "hint": error.details.get("hint"),
                   "retryable": error.retryable}
        if error.details.get("tried"):
            failure["tried"] = error.details["tried"]
        # 若是子助手委派失败，保留子任务的底层阶段与错误原因，供父助手和外部决策
        if code == "DELEGATION_FAILED":
            failure["cause"] = {key: error.details[key] for key in ("code", "stage", "role") if key in error.details}
        # 若是参数校验失败，精确定位出错字段并生成友好提示
        elif reason == "validation_error":
            invalid = sorted({issue["path"][0] for issue in error.details.get("issues", [])
                              if issue["path"] and issue["path"][0] in fields})
            hint = f"请检查字段：{', '.join(invalid or sorted(fields))}。" if fields else "此工具无需额外参数。"
            failure.update(message="工具参数不符合约定。", hint=hint)
    # 处理工具部分成功的场景，收集警告信息
    if result.status == "partial" and error is not None:
        warnings.append(error.message)
    return json.dumps({"ok": failure is None, "data": result.data, "warnings": warnings, "error": failure},
                      ensure_ascii=False, allow_nan=False)


def _tool_fields(registry: ToolRegistry, name: str, result: ToolResult) -> set[str]:
    if result.error is not None and result.error.code == ErrorCode.INVALID_ARGUMENT and name in registry.names:
        return set(registry.get(name).input_schema.get("properties", {}))
    return set()


def _safe_tried_summary(name: str, arguments: dict, result: ToolResult) -> dict:
    """提炼一次已尝试的脱敏参数摘要，供主上下文感知并避免重复试错。"""
    picked = {
        key: arguments[key]
        for key in ("anchor_item_id", "city", "category", "query", "travel_mode", "radius_meters", "day", "item_id")
        if key in arguments
    }
    reason = result.error.details.get("reason") if result.error else None
    code = reason or (result.error.code.value if result.error else "ERROR")
    return {"tool": name, "arguments": picked, "error": code}


async def _execute_tool_with_backoff(
    executor: ToolExecutor,
    role: Role,
    name: str,
    arguments: dict,
    call_id: str,
    context: ToolContext,
    allowed: set[str],
    budget: RunBudget,
) -> ToolResult:
    """执行单次工具调用；对可安全重试的瞬时故障做有限指数退避重试，不打扰模型。"""
    fields = {**agent_fields(), "tool": name, "toolCallId": call_id}
    hashed_id = sha256(call_id.encode("utf-8", "surrogatepass")).hexdigest()
    max_transient_retries = 2
    for attempt in range(max_transient_retries + 1):
        budget.reserve_tool()
        record_event("tool_use", {**fields, "arguments": arguments, "attempt": attempt + 1})
        started = perf_counter()
        timeout = budget.remaining()
        try:
            result = await asyncio.wait_for(
                executor.execute(name, arguments, context, allowed=allowed, timeout_seconds=timeout),
                timeout,
            )
        except asyncio.TimeoutError:
            record_event("tool_result", {**fields, "isError": True, "status": "timeout",
                "result": {"error": {"code": "BUDGET_EXHAUSTED"}}, "durationMs": (perf_counter() - started) * 1000})
            raise ReviewModelError("BUDGET_EXHAUSTED") from None
        except asyncio.CancelledError:
            record_event("tool_result", {**fields, "isError": True, "status": "cancelled",
                "result": None, "durationMs": (perf_counter() - started) * 1000})
            raise
        record_event("tool_result", {**fields, "result": result.to_dict(), "status": result.status,
            "isError": result.error is not None, "durationMs": (perf_counter() - started) * 1000})
        if result.error is None:
            write_event("review.events", {"run_id": budget.run_id, "event": "review_tool_success",
                                          "role": role, "tool": name, "tool_call_id": hashed_id})
            return result
        reason = result.error.details.get("reason")
        write_event("review.events", {"run_id": budget.run_id, "event": "review_tool_error",
                                      "role": role, "tool": name if name in allowed else "unknown",
                                      "tool_call_id": hashed_id, "stage": "tool_execution",
                                      "code": reason or result.error.code.value})
        if reason in _FATAL_TOOL_REASONS:
            raise ReviewModelError(reason)
        if result.error.code == ErrorCode.PERMISSION_DENIED:
            raise ReviewModelError("PERMISSION_DENIED")
        transient = (
            result.error.retryable
            and reason != "SEARCH_BUDGET_EXHAUSTED"
            and result.error.details.get("recovery") not in {"REPLAY_UNSAFE", "RETRY_EXHAUSTED", "DEADLINE_EXCEEDED"}
            and result.error.code in {ErrorCode.UPSTREAM_TIMEOUT, ErrorCode.UPSTREAM_UNAVAILABLE}
        )
        if not transient or attempt >= max_transient_retries or budget.tools >= 23:
            return result
        retry_after = result.error.retry_after_seconds or 0
        delay = retry_after if retry_after > 0 else (0.3 * (2 ** attempt) + uniform(0.0, 0.1))
        if delay >= budget.remaining():
            return result
        if not fast_retry_sleep.get():
            await asyncio.sleep(delay)
    return result


def _should_isolate_retry(role: Role, name: str, result: ToolResult, allowed: set[str]) -> bool:
    """判断失败的工具调用是否适合在隔离沙箱中让模型换参重试。"""
    if role != "parent" or name not in allowed or result.error is None:
        return False
    reason = result.error.details.get("reason")
    if reason in _FATAL_TOOL_REASONS or reason == "SEARCH_BUDGET_EXHAUSTED":
        return False
    if result.error.code == ErrorCode.PERMISSION_DENIED:
        return False
    return (
        result.error.code in {ErrorCode.INVALID_ARGUMENT, ErrorCode.NOT_FOUND}
        or reason in _ISOLATED_RETRY_REASONS
    )


def _retry_guidance(name: str, result: ToolResult) -> str:
    reason = result.error.details.get("reason") if result.error else None
    if result.error and result.error.code == ErrorCode.INVALID_ARGUMENT:
        return (
            f"刚才调用 {name} 参数校验未通过。请严格依据工具 Schema 修正参数后仅重新调用 {name}，"
            "禁止重复完全相同的错误参数。"
        )
    if name == "search_and_pick" and reason == "INSUFFICIENT_EVIDENCE":
        return (
            "当前出行方式或范围下未搜到符合条件的地点。请调整参数后重新调用 search_and_pick："
            "可优先将 travel_mode 从 walk 改为 transit（公交）或 drive（打车）并适当放大 radius_meters，"
            "或更换锚点/精简关键词；严禁重复已尝试过的相同参数。若已无法进一步放宽，请直接停止调用工具。"
        )
    return (
        f"刚才调用 {name} 未取得有效结果。请换一组更合理的参数重新调用 {name}，"
        "严禁重复相同参数；若无法通过调整参数解决，请直接停止调用工具。"
    )


def _build_retry_scratchpad(
    messages: list[dict],
    call: dict,
    tool_reply_text: str,
    name: str,
    result: ToolResult,
) -> list[dict]:
    """构造隔离的临时重试上下文，不污染主 runtime 消息历史。"""
    scratch: list[dict] = []
    # 只提取当前行程快照/锚点上下文与最新用户输入，避免把整段主对话拖入沙箱。
    for entry in messages:
        if entry.get("role") == "system" and str(entry.get("content", "")).startswith('{"plan_version":'):
            scratch.append(deepcopy(entry))
            break
    latest_user = next((entry for entry in reversed(messages) if entry.get("role") == "user"), None)
    if latest_user is not None:
        scratch.append(deepcopy(latest_user))
    scratch.append({"role": "system", "content": _retry_guidance(name, result)})
    scratch.append({"role": "assistant", "content": "", "tool_calls": [deepcopy(call)]})
    scratch.append({"role": "tool", "tool_name": name, "tool_call_id": call["id"], "content": tool_reply_text})
    return scratch


async def _retry_tool_isolated(
    adapter: ModelAdapter,
    role: Role,
    messages: list[dict],
    tools: list[dict],
    registry: ToolRegistry,
    executor: ToolExecutor,
    context: ToolContext,
    allowed: set[str],
    budget: RunBudget,
    call: dict,
    initial_result: ToolResult,
) -> tuple[dict, ToolResult]:
    """在隔离沙箱中让模型换参重试失败工具：成功返回最终生效调用，失败返回精简汇总错误。"""
    name = call["function"]["name"]
    single_tool = [spec for spec in tools if spec["function"]["name"] == name]
    if not single_tool:
        return call, initial_result

    initial_invalid = initial_result.error is not None and initial_result.error.code == ErrorCode.INVALID_ARGUMENT
    max_attempts = 1 if initial_invalid else 2
    initial_reply = _tool_reply(initial_result, _tool_fields(registry, name, initial_result))
    scratch = _build_retry_scratchpad(messages, call, initial_reply, name, initial_result)

    def canonical(args: dict) -> str:
        return json.dumps(args, sort_keys=True, ensure_ascii=False)

    tried_keys = {canonical(call["function"]["arguments"])}
    tried_summaries = [_safe_tried_summary(name, call["function"]["arguments"], initial_result)]
    last_result = initial_result

    for attempt_index in range(max_attempts):
        # 留出至少 1 轮给父助手做最终自然语言回复，避免隔离重试把总预算打光。
        if budget.rounds >= 13 or budget.requests >= 21 or budget.tools >= 23:
            break
        try:
            retry_turn = await adapter.request(role, scratch, single_tool, budget, schema=None, required_tool=None)
        except ReviewModelError as exc:
            if exc.code == "BUDGET_EXHAUSTED":
                break
            raise
        next_call = next((entry for entry in retry_turn.calls if entry["function"]["name"] == name), None)
        if next_call is None:
            break
        next_args = next_call["function"]["arguments"]
        arg_key = canonical(next_args)
        if arg_key in tried_keys:
            scratch.append({"role": "assistant", "content": retry_turn.content, "tool_calls": [next_call]})
            scratch.append({
                "role": "tool", "tool_name": name, "tool_call_id": next_call["id"],
                "content": json.dumps(
                    {"ok": False, "error": {"code": "DUPLICATE_RETRY_ARGS", "message": "请勿重复相同参数，换一组参数或停止重试。"}},
                    ensure_ascii=False,
                ),
            })
            continue
        tried_keys.add(arg_key)
        next_result = await _execute_tool_with_backoff(
            executor, role, name, next_args, next_call["id"], context, allowed, budget,
        )
        if next_result.error is None:
            effective_call = {
                **call,
                "function": {"name": name, "arguments": next_args},
            }
            return effective_call, next_result
        if initial_invalid and next_result.error.code == ErrorCode.INVALID_ARGUMENT:
            raise ReviewModelError("TOOL_ARGUMENT_INVALID")
        tried_summaries.append(_safe_tried_summary(name, next_args, next_result))
        last_result = next_result
        if next_result.error.details.get("reason") == "SEARCH_BUDGET_EXHAUSTED":
            break
        if attempt_index + 1 < max_attempts:
            scratch.append({"role": "assistant", "content": retry_turn.content, "tool_calls": [next_call]})
            scratch.append({
                "role": "tool", "tool_name": name, "tool_call_id": next_call["id"],
                "content": _tool_reply(next_result, _tool_fields(registry, name, next_result)),
            })

    if last_result.error is not None:
        details = {**last_result.error.details, "tried": tried_summaries}
        summarized = ToolResult(
            status=last_result.status,
            data=last_result.data,
            error=type(last_result.error)(
                code=last_result.error.code,
                message=last_result.error.message,
                retryable=last_result.error.retryable,
                retry_after_seconds=last_result.error.retry_after_seconds,
                details=details,
            ),
        ).for_tool(last_result.tool or name)
        return call, summarized
    return call, last_result


async def run_agent(
    adapter: ModelAdapter, role: Role, messages: list[dict], registry: ToolRegistry,
    context: ToolContext, budget: RunBudget, *,
    schema: dict | None = None, required_tool: str | None = None, final_only: bool = False,
    tool_events: list[dict] | None = None,
    refresh_context: Callable[[], None] | None = None,
    isolate_tool_retry: bool = True,
) -> ModelTurn:
    """
    驱动受控 Agent 工具交互循环，直至获得最终内容或耗尽预算。

    【职能与高复用场景】
    本函数是整个 review 系统的通用推理核心，复用于两个截然不同的角色：
    - 父助手 ("parent")：多轮读取日程、地点详情、预算、审核报告，或委派搜索与保存修改；
    - 搜索子助手 ("search")：多轮调整地图关键词检索与路径核验。

    【核心运行流程与熔断逻辑】
    1. 工具集预处理：若 final_only=True，强制清空可用工具，迫使模型直接根据已有上下文生成最终结果；
    2. 循环交互：
       a. 向 adapter 发起受控模型请求，若模型无 tool_calls，说明已输出最终答案，直接返回该 ModelTurn；
       b. 若有 tool_calls，先逐个执行并在必要时走“指数退避 / 隔离沙箱换参重试”，整批完成后再将干净结果提交至主 messages；
       c. 超时监控：单次工具执行超时受剩余总预算约束，超时则抛出 BUDGET_EXHAUSTED；
       d. 致命错误熔断：若工具返回 STALE_PLAN_VERSION、MAP_BUDGET_EXHAUSTED、PERMISSION_DENIED 等，立即终止 Agent；
       e. 重复参数错误熔断：如果同一工具连续两次参数校验无效，判定模型无法自行摆脱困境，立即抛出 TOOL_ARGUMENT_INVALID；
       f. 强制步骤只约束当前一轮，执行后仍允许调用其他工具完成剩余任务。
    """
    if not final_only and any(not spec.via_mcp for spec in registry.all()):
        async with private_tool_session(registry, context) as connected:
            return await run_agent(adapter, role, messages, connected, context, budget,
                                   schema=schema, required_tool=required_tool, final_only=final_only,
                                   tool_events=tool_events, refresh_context=refresh_context,
                                   isolate_tool_retry=isolate_tool_retry)
    executor = ToolExecutor(registry)
    tools = [] if final_only else registry.ollama_schemas()
    allowed = registry.names
    previous_invalid: set[str] = set()
    # 审核助手因向用户提问而暂停属于预期流程，显式标记为 waiting_user 而非错误。
    with span(f"review_{role}_agent", kind="agent", input=messages,
              metadata={"role": role, "loop_compactions": 0},
              expected_exceptions=(ReviewPaused,), expected_status="waiting_user") as observation, \
         trace_agent(role), budget.active():
        version_advanced, compactions = False, 0

        def compact_transcript() -> None:
            nonlocal version_advanced, compactions
            count = compact_loop_messages(messages, version_advanced=version_advanced)
            version_advanced = False
            if count:
                compactions += count
                observation.update(metadata={"role": role, "loop_compactions": compactions})

        while True:
            compact_transcript()
            turn = await adapter.request(role, messages, tools, budget,
                                         schema=None if required_tool else schema, required_tool=required_tool)
            if not turn.calls:
                observation.update(output={"content": turn.content, "tool_calls": turn.calls})
                return turn

            invalid: set[str] = set()
            effective_calls: list[dict] = []
            tool_messages: list[dict] = []
            paused = False

            for call_index, call in enumerate(turn.calls):
                function = call["function"]
                name = function["name"]
                result = await _execute_tool_with_backoff(
                    executor, role, name, function["arguments"], call["id"], context, allowed, budget,
                )
                effective_call = call
                # 连续跨轮参数错误同样熔断
                if result.error is not None and result.error.code == ErrorCode.INVALID_ARGUMENT and name in previous_invalid:
                    raise ReviewModelError("TOOL_ARGUMENT_INVALID")
                # 可通过换参修复的失败，在隔离沙箱内重试，不污染主 messages 上下文
                if isolate_tool_retry and _should_isolate_retry(role, name, result, allowed):
                    effective_call, result = await _retry_tool_isolated(
                        adapter, role, messages, tools, registry, executor, context, allowed, budget, call, result,
                    )

                if tool_events is not None:
                    tool_events.append(safe_tool_event(name, effective_call["function"]["arguments"], result.to_dict()))

                if result.error is not None and result.error.code == ErrorCode.INVALID_ARGUMENT:
                    if name in previous_invalid:
                        raise ReviewModelError("TOOL_ARGUMENT_INVALID")
                    invalid.add(name)

                fields = _tool_fields(registry, name, result)
                effective_calls.append(effective_call)
                tool_messages.append({
                    "role": "tool", "tool_name": name, "tool_call_id": effective_call["id"],
                    "content": _tool_reply(result, fields),
                })

                if (name == "apply_review_changes" and result.status == "success"
                        and isinstance(result.data, dict) and result.data.get("status") == "committed"
                        and isinstance(result.data.get("plan_version"), str)
                        and result.data["plan_version"] != effective_call["function"]["arguments"].get("plan_version")):
                    version_advanced = True
                    if refresh_context is not None:
                        refresh_context()

                if name == "ask_review_question" and result.error is None:
                    for skipped in turn.calls[call_index + 1:]:
                        effective_calls.append(skipped)
                        tool_messages.append({
                            "role": "tool", "tool_name": skipped["function"]["name"],
                            "tool_call_id": skipped["id"],
                            "content": '{"ok":false,"error":{"code":"WAITING_USER","message":"未执行；回答后重新决定。"}}',
                        })
                    paused = True
                    break

            # 整批工具解析完毕后再写入主 messages，保证只提交干净结果且 tool_call_id 严格配对
            messages.append({"role": "assistant", "content": turn.content, "tool_calls": effective_calls})
            messages.extend(tool_messages)
            if paused:
                compact_transcript()
                raise ReviewPaused()
            previous_invalid = invalid
            required_tool = None
