"""受共享预算约束的模型/MCP 工具循环；保留角色权限、错误纠正、超时和取消透传。"""

import asyncio
import json
from hashlib import sha256
from time import perf_counter

from agent.chat.review.questions import ReviewPaused
from agent.chat.review.model_adapter import ModelAdapter, ModelTurn, ReviewModelError, Role, RunBudget
from agent.chat.review.history import safe_tool_event
from agent.tools.context import ToolContext
from agent.tools.dispatcher import ToolExecutor
from agent.tools.registry import ToolRegistry
from agent.tools.mcp import private_tool_session
from agent.tools.schemas.errors import ErrorCode
from agent.tools.schemas.outputs import ToolResult
from service.utils.request_log import write_event
from service.utils.runtime_log import record_event
from agent.chat.review.tracing import agent_fields, trace_agent
from observability import span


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
                                    "INSUFFICIENT_EVIDENCE"} else error.code.value
        failure = {"code": code, "message": error.message, "hint": error.details.get("hint"),
                   "retryable": error.retryable}
        # 若是子助手委派失败，保留子任务的底层阶段与错误原因，供父助手和外部决策
        if code == "DELEGATION_FAILED":
            failure["cause"] = {key: error.details[key] for key in ("code", "stage", "role")}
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


async def run_agent(
    adapter: ModelAdapter, role: Role, messages: list[dict], registry: ToolRegistry,
    context: ToolContext, budget: RunBudget, *,
    schema: dict | None = None, required_tool: str | None = None, final_only: bool = False,
    tool_events: list[dict] | None = None,
) -> ModelTurn:
    """
    驱动受控 Agent 工具交互循环，直至获得最终内容或耗尽预算。

    【职能与高复用场景】
    本函数是整个 review 系统的通用推理核心，复用于两个截然不同的角色：
    - 父助手 ("parent")：多轮读取日程、地点详情、预算、审核报告，或委派搜索与试算修改草稿；
    - 搜索子助手 ("search")：多轮调整地图关键词检索与步行核验。

    【核心运行流程与熔断逻辑】
    1. 工具集预处理：若 final_only=True，强制清空可用工具，迫使模型直接根据已有上下文生成最终结构化交付物；
    2. 循环交互：
       a. 向 adapter 发起受控模型请求，若模型无 tool_calls，说明已输出最终答案，直接返回该 ModelTurn；
       b. 若有 tool_calls，依次执行工具并扣减配额（每轮最多 24 次工具调用）；
       c. 超时监控：单次工具执行超时受剩余总预算约束，超时则抛出 BUDGET_EXHAUSTED；
       d. 致命错误熔断：若工具返回 STALE_PLAN_VERSION、MAP_BUDGET_EXHAUSTED、PERMISSION_DENIED 等，立即终止 Agent；
       e. 重复参数错误熔断：如果某个工具连续两轮出现参数无效（name in previous_invalid），判定模型无法自行摆脱困境，立即抛出 TOOL_ARGUMENT_INVALID；
       f. 强制步骤只约束当前一轮，执行后仍允许调用其他工具完成剩余任务。

    :param adapter: 封装了供应商通信、重试与降级的模型适配器；
    :param role: 当前运行角色 ('parent' 或 'search')；
    :param messages: 消息对话上下文列表；
    :param registry: 当前允许调用的私有工具注册表；
    :param context: 工具执行上下文（包含 actor_id 租户身份等）；
    :param budget: 共享的运行预算管理器（包含时限、发包次数与工具配额）；
    :param schema: 期望模型最终输出满足的 JSON Schema；
    :param required_tool: 是否强制要求调用某个指定工具（如 search_and_pick）；
    :param final_only: 是否禁止本轮调用任何工具。
    :return: 包含最终文本内容或结构化交付对象的 ModelTurn。

    [注意副作用]：
    1. 会原地向传入的 messages 列表中追加 assistant 消息（包含 tool_calls）以及 tool 角色的执行结果回复；
    2. 会通过 budget 累加消耗的工具调用次数与发包请求数，直接修改 budget 内部计数器状态；
    3. 会向审计日志通道 write_event 写入工具执行成功或失败的事件记录。
    """
    if not final_only and any(not spec.via_mcp for spec in registry.all()):
        async with private_tool_session(registry, context) as connected:
            return await run_agent(adapter, role, messages, connected, context, budget,
                                   schema=schema, required_tool=required_tool, final_only=final_only,
                                   tool_events=tool_events)
    executor = ToolExecutor(registry)
    # 若指定 final_only 则不给模型暴露任何工具，迫使模型利用已有信息做最终交付
    tools = [] if final_only else registry.ollama_schemas()
    allowed = registry.names
    previous_invalid: set[str] = set()
    # 审核助手因向用户提问而暂停属于预期流程，显式标记为 waiting_user 而非错误。
    with span(f"review_{role}_agent", kind="agent", input=messages, metadata={"role": role},
              expected_exceptions=(ReviewPaused,), expected_status="waiting_user") as observation, \
         trace_agent(role), budget.active():
        while True:
            # 向模型发起单次带预算管控的请求
            # 工具执行轮与最终 JSON 交付分开，避免供应商同时施加两种输出格式。
            turn = await adapter.request(role, messages, tools, budget,
                                         schema=None if required_tool else schema, required_tool=required_tool)
            # 若模型本轮未发起任何工具调用，说明已得出最终交付结果，跳出循环直接返回
            if not turn.calls:
                observation.update(output={"content": turn.content, "tool_calls": turn.calls})
                return turn
            # [副作用]：在上下文末尾追加助手的 tool_calls 声明
            messages.append({"role": "assistant", "content": turn.content, "tool_calls": list(turn.calls)})
            invalid: set[str] = set()
            for call_index, call in enumerate(turn.calls):
                # 扣减逻辑工具调用额度，防止单次会话内发起过多工具调用打满系统
                budget.reserve_tool()
                function = call["function"]
                name = function["name"]
                fields = {**agent_fields(), "tool": name, "toolCallId": call["id"]}
                record_event("tool_use", {**fields, "arguments": function["arguments"]})
                started = perf_counter()
                timeout = budget.remaining()
                try:
                    # 单次工具执行受剩余总时限约束
                    result = await asyncio.wait_for(
                        executor.execute(name, function["arguments"], context,
                                         allowed=allowed, timeout_seconds=timeout),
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
                if tool_events is not None:
                    tool_events.append(safe_tool_event(name, function["arguments"], result.to_dict()))
                # 计算工具调用 ID 的哈希值用于审计埋点关联
                call_id = sha256(call["id"].encode("utf-8", "surrogatepass")).hexdigest()
                if result.error is not None:
                    reason = result.error.details.get("reason")
                    write_event("review.events", {"run_id": budget.run_id, "event": "review_tool_error",
                                                  "role": role, "tool": name if name in allowed else "unknown",
                                                  "tool_call_id": call_id,
                                                  "stage": "tool_execution",
                                                  "code": reason or result.error.code.value})
                    # 严重业务或配额错误，立即终止 Agent 执行，避免无效重试
                    if reason in {"STALE_PLAN_VERSION", "MAP_BUDGET_EXHAUSTED", "BUDGET_EXHAUSTED", "MAP_CANCELLED"}:
                        raise ReviewModelError(reason)
                    if result.error.code == ErrorCode.PERMISSION_DENIED:
                        raise ReviewModelError("PERMISSION_DENIED")
                    # 参数校验失败处理
                    if result.error.code == ErrorCode.INVALID_ARGUMENT:
                        # 核心防死循环机制：如果同一工具连续两轮参数出错，说明模型已陷入死循环，果断熔断
                        if name in previous_invalid:
                            raise ReviewModelError("TOOL_ARGUMENT_INVALID")
                        invalid.add(name)
                else:
                    write_event("review.events", {"run_id": budget.run_id, "event": "review_tool_success",
                                                  "role": role, "tool": name, "tool_call_id": call_id})
                # 提取出错工具的字段集合，用于生成针对性字段提示
                fields = set(registry.get(name).input_schema.get("properties", {})) if name in invalid else set()
                # [副作用]：在上下文末尾追加工具执行结果
                messages.append({"role": "tool", "tool_name": name, "tool_call_id": call["id"],
                                 "content": _tool_reply(result, fields)})
                if name == "ask_review_question" and result.error is None:
                    # Complete the tool protocol without executing the rest of this batch.
                    for skipped in turn.calls[call_index + 1:]:
                        messages.append({"role": "tool", "tool_name": skipped["function"]["name"],
                            "tool_call_id": skipped["id"],
                            "content": '{"ok":false,"error":{"code":"WAITING_USER","message":"未执行；回答后重新决定。"}}'})
                    raise ReviewPaused()
            previous_invalid = invalid
            # 必须执行某一步不代表整批任务结束，后续仍可读取、搜索和继续完成本轮剩余任务。
            required_tool = None
