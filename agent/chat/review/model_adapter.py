"""
受控模型适配层与预算弹性管理器 (Model Adapter)

【核心职责】
本文件是行程审核助手 (Review Assistant) 的“模型通信网关与韧性中枢”。
在对接不同大语言模型供应商（OpenAI 兼容接口、本地 Ollama 实例）以及面对真实网络环境时，
本模块承担了以下关键业务职能：
1. 全局预算管控 (RunBudget)：全生命周期统一配额管理，防止模型陷入死循环或无节制消耗 Token/API 费用
   （限定共享推理最多 14 轮、模型发包最多 22 次、工具调用最多 24 次、地图出站最多 24 次、全局时限 180 秒、单次调用 25 秒）；
2. 异常归一化与安全隔离 (ReviewModelError)：将供应商返回的各类网络超时、状态码、截断或协议异常归一化为类型化错误码，
   坚决不向上层或日志泄露原始未脱敏的提示词与请求正文；
3. 自适应弹性降级与纠错 (Self-Healing)：
   - 原样重试 (retry)：针对网络抖动、空候选、429/5xx 限流；
   - 参数降级 (degrade)：当模型供应商报错不支持 tool_choice='required' 或 response_format 时，自动退回为 'auto' 或纯文本输出，并在本地强制执行 Schema 校验；
   - 纠错轮注入 (correct)：当模型输出非法 JSON 或格式不匹配时，自动注入带精准字段路径反馈的系统提示，要求模型在不调用工具的前提下重新交卷。

【上下游依赖】
- 上游调用方：
  - 工具执行循环 (loop.py)：通过 adapter.request 发起单次推理；
  - 工作流中枢 (workflow.py)：创建 RunBudget 并向子助手共享配额；
  - 试算与检索 (edit_tools.py / search.py)：通过 budget 扣减地图与试算配额。
- 下游依赖：
  - 模型底层客户端：service.utils.model_client (OllamaClient, OpenAICompatibleClient, StructuredOutputError)
  - 审计日志：service.utils.request_log (ModelWirePolicy, model_wire_policy, context)
  - 运行时指标：service.utils.runtime_log (record_event)
"""

from __future__ import annotations

import asyncio
import json
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from random import uniform
from threading import Event, Lock
from time import monotonic
from typing import Callable, Iterator, Literal
from uuid import uuid4

import httpx
from ollama import ResponseError

from service.utils.model_client import (
    OllamaClient, OpenAICompatibleClient, StructuredOutputError, decode_structured_output, structured_messages,
)
from service.utils.replay_hooks import fast_retry_sleep
from service.utils.request_log import ModelWirePolicy, context as request_context, model_wire_policy
from service.utils.runtime_log import record_event
from agent.chat.review.tracing import agent_fields

# 助手角色标识枚举：父助手 (parent) 负责总控编排，搜索子助手 (search) 负责地图周边检索
Role = Literal["parent", "search", "rewriter"]

# 瞬时可重试故障类别：超时、服务暂时不可用、空模型回包
_TEMPORARY = {"MODEL_TIMEOUT", "MODEL_UNAVAILABLE", "EMPTY_MODEL_RESPONSE"}
# 报文协议异常类别：外壳格式错误、回复被最大长度截断、工具调用协议错乱
_PROTOCOL = {"MODEL_ENVELOPE_INVALID", "MODEL_OUTPUT_TRUNCATED", "MODEL_TOOL_CALL_INVALID"}
# 最终交付结构异常类别：最终 JSON 语法非法、最终 Schema 校验失败
_FINAL = {"MODEL_JSON_INVALID", "MODEL_SCHEMA_INVALID"}


class ReviewModelError(Exception):
    """
    脱敏类型化模型异常。

    【安全设计意图】
    杜绝将供应商原始返回的错误堆栈、未脱敏用户数据或私有密钥向外部抛出，
    仅封装标准业务错误码 (code)，并提供故障阶段 (stage) 映射及证据降级可行性判定。
    """

    def __init__(self, code: str, *, detail_code: str | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.detail_code = detail_code

    @property
    def stage(self) -> str:
        """根据错误码推断最先失败的业务/执行阶段。"""
        if self.code in _FINAL:
            return "final_output"
        if self.code in _PROTOCOL or self.code == "REQUIRED_TOOL_MISSING":
            return "model_protocol"
        if self.code in {"BUDGET_EXHAUSTED", "MAP_BUDGET_EXHAUSTED"}:
            return "budget"
        if self.code == "MODEL_PARAMETER_REJECTED":
            return "provider_parameters"
        if self.code == "TOOL_ARGUMENT_INVALID":
            return "tool_input"
        if self.code in {"STALE_PLAN_VERSION", "PERMISSION_DENIED"}:
            return "run_state"
        return "model_request"

    @property
    def allows_evidence_fallback(self) -> bool:
        """
        判断当前错误是否允许降级交付已有的已核验证据。
        
        【业务意图】
        如果搜索子助手已经成功通过高德地图检索到了真实 POI 且核验了步行时间，
        但在最后一轮交卷整理清单时因为格式错误或配额耗尽而失败，
        系统应允许直接从证据账本中提取唯一匹配的一组候选呈现给用户，而不是直接粗暴报错。
        """
        return self.code in _FINAL | _PROTOCOL | _TEMPORARY | {"BUDGET_EXHAUSTED", "MAP_BUDGET_EXHAUSTED"}


class RunBudget:
    """
    单次端到端 Run 的全局多维运行预算管理器。

    【核心设计意图与配额阈值（魔法数字业务说明）】
    1. _remaining = 180.0 秒：单次会话端到端总时限（超时则整次 Run 熔断）；
    2. requests <= 22 次：底层实际向 LLM HTTP API 发包的最大总次数（包含初次调用、重试与降级请求）；
    3. rounds <= 14 轮：父子助手共享的最高逻辑推理回合数（避免 Prompt 循环膨胀）；
    4. _role_rounds: 父助手可使用剩余共享回合，搜索子助手累计最多 8 轮；
    5. tools <= 24 次：逻辑工具执行调用总次数上限；
    6. map_requests <= 24 次：高德地图外部 API 出站调用总上限（防止短时间打满地图服务商 QPS/额度）；
    7. active 上下文管理器：支持嵌套调用中共享同一截止时间，且在等待用户输入澄清时冻结计时器。
    """

    def __init__(self, *, clock: Callable[[], float] = monotonic) -> None:
        self._clock = clock
        self.run_id: str | None = None
        self._deadline: float | None = None
        self._active_calls = 0
        self._remaining = 180.0
        self._role_rounds: dict[Role, int] = {"parent": 0, "search": 0, "rewriter": 0}
        self.requests = 0
        self.tools = 0
        self.map_requests = 0
        self._map_lock = Lock()
        self._required_claimed = False

    def checkpoint(self) -> dict:
        """Serialize frozen counters only; active deadlines and locks never cross requests."""
        if self._active_calls:
            raise RuntimeError("Cannot checkpoint an active review budget")
        return {"remaining": self._remaining, "rounds": dict(self._role_rounds),
                "requests": self.requests, "tools": self.tools, "map_requests": self.map_requests,
                "required_claimed": self._required_claimed}

    def restore(self, state: dict) -> None:
        """Restore a host-owned checkpoint into a fresh, inactive budget."""
        if self._active_calls:
            raise RuntimeError("Cannot restore an active review budget")
        self._remaining = state["remaining"]
        self._role_rounds = dict(state["rounds"])
        self.requests, self.tools, self.map_requests = state["requests"], state["tools"], state["map_requests"]
        self._required_claimed = state["required_claimed"]

    @property
    def rounds(self) -> int:
        """获取当前已发生的总逻辑推理轮数。"""
        return sum(self._role_rounds.values())

    @contextmanager
    def active(self) -> Iterator[None]:
        """
        激活预算倒计时上下文管理器。

        【特性与时钟管理】
        - 首次进入时，基于剩余秒数建立绝对截止时钟 deadline；
        - 支持嵌套进入（如父助手调用中嵌套子助手调用），通过 _active_calls 计数共享同一个 deadline；
        - 在完全退出最外层上下文时，记录消耗并将未用时限暂存回 _remaining，支持在多轮澄清之间“暂停秒表”。
        """
        if self._deadline is None:
            self._deadline = self._clock() + self._remaining
        deadline = self._deadline
        self._active_calls += 1
        try:
            yield
        finally:
            self._active_calls -= 1
            if not self._active_calls:
                self._remaining = max(0, deadline - self._clock())
                self._deadline = None

    def remaining(self) -> float:
        """
        计算并返回当前剩余可用秒数。
        
        :raises ReviewModelError: 若已超时（<= 0 秒），立即抛出 BUDGET_EXHAUSTED 异常。
        """
        remaining = self._remaining if self._deadline is None else self._deadline - self._clock()
        if remaining <= 0:
            raise ReviewModelError("BUDGET_EXHAUSTED")
        return remaining

    def claim_required(self) -> bool:
        """
        尝试抢占 tool_choice='required' 的单次使用配额。

        【业务意图】
        部分供应商对 'required' 支持有限，为防止供应商兼容性风险，
        在同一个 Run 的整个生命周期内，系统至多允许在纠错轮次中使用一次 'required'。
        若已被抢占则返回 False，自动退化使用 'auto' 并由程序进行后验。
        """
        if self._required_claimed:
            return False
        self._required_claimed = True
        return True

    def reserve_request(self, role: Role, *, new_round: bool) -> None:
        """
        原子扣减并记录一次模型网络发包配额。

        【限额校验】
        1. 累计发包数达到 22 次时熔断；
        2. 新的一轮开启时，若总轮数达 14 轮或搜索角色已达 8 轮上限时熔断。

        :param role: 发起发包的角色；
        :param new_round: 是否代表开启了全新的一轮推理（而非同轮内的网络重试）。
        [注意副作用]：修改 self.requests 与 self._role_rounds 内部计数。
        """
        self.remaining()
        if self.requests >= 22 or (new_round and (self.rounds >= 14 or role == "search" and self._role_rounds[role] >= 8)):
            raise ReviewModelError("BUDGET_EXHAUSTED")
        self.requests += 1
        if new_round:
            self._role_rounds[role] += 1

    def reserve_tool(self) -> None:
        """
        原子扣减一次逻辑工具执行配额。

        【限额校验】
        整个 Run 内工具调用累计达到 24 次时熔断。
        [注意副作用]：修改 self.tools 计数。
        """
        self.remaining()
        if self.tools >= 24:
            raise ReviewModelError("BUDGET_EXHAUSTED")
        self.tools += 1

    def reserve_map_request(self, cancelled: Event) -> float:
        """
        线程安全地原子扣减一次高德地图外部出站请求配额。

        【并发控制与取消响应】
        使用 _map_lock 互斥锁，确保并发子协程抢占出站名额时的原子性：
        1. 若外部已触发任务取消信号 (cancelled.is_set())，抛出 MAP_CANCELLED；
        2. 若出站请求数达到 24 次，抛出 MAP_BUDGET_EXHAUSTED；
        3. 成功扣减后返回当前剩余可用耗时（秒）。

        [注意副作用]：修改 self.map_requests 计数。
        """
        with self._map_lock:
            if cancelled.is_set():
                raise ReviewModelError("MAP_CANCELLED")
            remaining = self.remaining()
            if self.map_requests >= 24:
                raise ReviewModelError("MAP_BUDGET_EXHAUSTED")
            self.map_requests += 1
            return remaining


@dataclass(frozen=True)
class ModelTurn:
    """
    单次模型推理响应结果包装。

    【字段说明】
    - content: 模型的文本回复正文（若是结构化输出，则是序列化后的 JSON 字符串）；
    - calls: 模型发起的工具调用元组；
    - corrected_final: 标识该结果是否是经过纠错轮 (correct) 成功修复后提交的最终产物。
    """
    content: str
    calls: tuple[dict, ...]
    corrected_final: bool = False


class ModelAdapter:
    """
    模型通信网关与弹性适配器。

    【设计模式与技术细节】
    - 适配器模式 (Adapter Pattern)：抹平 OpenAI 兼容接口与本地 Ollama 之间的报文协议差异
      （如 Ollama 的工具协议回填、finish_reason 差异、不支持 tool_choice 等）；
    - 有限自愈状态机：针对单次逻辑调用，最多执行 3 次尝试（attempt 1..3），并在重试 (retry)、
      参数降级 (degrade) 与精准纠错 (correct) 之间受控流转；
    - 严格脱敏埋点：通过 model_wire_policy 在发包底层注入回调，审计日志仅记录元数据，屏蔽实际正文。
    """

    def __init__(self, client: OpenAICompatibleClient | OllamaClient, model: str, *,
                 supports_required: bool = False) -> None:
        """
        初始化模型适配器。

        :param client: 底层通信客户端实例；
        :param model: 目标模型名称（如 qwen2.5, gpt-4o 等）；
        :param supports_required: 供应商是否原生支持 tool_choice='required'（Ollama 默认关闭）。
        """
        self._client = client
        self._model = model
        self._ollama = isinstance(client, OllamaClient)
        self._supports_required = supports_required and not self._ollama

    async def aclose(self) -> None:
        """异步关闭客户端释放连接池资源。"""
        if isinstance(self._client, OllamaClient):
            await self._client.aclose()

    async def request(
        self, role: Role, messages: list[dict], tools: list[dict], budget: RunBudget, *,
        schema: dict | None = None, required_tool: str | None = None,
    ) -> ModelTurn:
        """
        向大语言模型发起受控推理请求（包含重试、降级与纠错）。

        【核心执行流程与状态机】
        1. 工具选择模式判定 (choice)：
           - 若指定了 required_tool 且供应商支持并成功抢占单次额度，使用 'required'；
           - 否则若有工具且非 Ollama，默认使用 'auto'；
        2. 结构化消息包装：若指定了目标 JSON Schema，使用 structured_messages 将其附加到对话中；
        3. 三次尝试有限自愈循环 (attempt 1..3)：
           a. 预算与发包拦截：通过 ModelWirePolicy 在物理网络发包前扣减发包配额；
           b. 超时控制：单次请求超时受 min(25, budget.remaining()) 约束；
           c. 报文归一化与本地校验：_normalize 校验截断、合法 tool_call_id 与 JSON 语法；
           d. 故障自愈分支流转：
              - 瞬时错误 (MODEL_TIMEOUT / MODEL_UNAVAILABLE) -> 原样 retry 一次；
              - 参数被供应商拒绝 (MODEL_PARAMETER_REJECTED) -> degrade，移除 required 改用 auto，或移除 format_schema 回退为本地校验；
              - 协议格式错乱 / 缺少工具调用 -> correct，向模型注入反馈要求重新交卷；
              - 最终 JSON 字段错误 -> correct，关闭新工具调用，将具体出错路径 (path) 告知模型，要求仅用已有证据重交；
           e. 延迟控制：遵循上游 Retry-After 标头安全休眠。

        :return: 归一化后的 ModelTurn 实例。
        [注意副作用]：
        - 会在重试/纠错过程中原地向 messages 追加纠错系统提示词；
        - 会调用 budget 累加请求消耗；
        - 会记录审计日志与运行时指标。
        """
        # 如果指定了必须调用的工具，预先过滤工具列表，仅保留目标工具
        if required_tool is not None:
            tools = [tool for tool in tools if tool["function"]["name"] == required_tool]
            if not tools:
                raise ReviewModelError("REQUIRED_TOOL_UNAVAILABLE")
            messages = [*messages, {"role": "system", "content":
                f"本轮只调用 {required_tool}，使用原生 function tool_calls 和完整参数。不要输出最终 JSON 或文字答复。"}]
        # 决定 tool_choice 策略
        choice = ("required" if required_tool and self._supports_required and budget.claim_required()
                  else "auto" if tools and not self._ollama else None)
        # 若指定了目标 Schema，将 Schema 约束注入到提示词消息中
        tool_execution = role == "parent" and bool(tools)
        if schema is not None and not tool_execution:
            messages = structured_messages(messages, schema)
        format_schema = None if tool_execution else schema
        sent_round = False
        recoveries = set()
        retry_count = 0
        corrected_final = False

        with budget.active():
            # 有限尝试循环：最多尝试 3 次（包含初次发包和两次恢复）
            for attempt in range(1, 4):
                def reserve() -> None:
                    nonlocal sent_round
                    # 确保首个发包计为新一轮，后续同轮内的重试发包不重复计新轮次
                    budget.reserve_request(role, new_round=not sent_round)
                    sent_round = True

                options = {"role": role, "model": self._model, "tool_choice": choice,
                           "response_format": format_schema is not None, "attempt": attempt, "call_id": uuid4().hex}
                options.update(agent_fields())
                if budget.run_id:
                    options["run_id"] = budget.run_id
                # 挂载底层物理发包拦截器，实现原子扣费与审计埋点
                token = model_wire_policy.set(ModelWirePolicy(reserve, options))
                try:
                    # 单次模型请求最长不得超过 25 秒或剩余总预算时限
                    timeout = min(25, budget.remaining())
                    started = monotonic()
                    record_event("model_request", {**options, "messages": messages, "tools": tools,
                        "parameters": {"tool_choice": choice, "format": format_schema}})
                    result = await asyncio.wait_for(self._client.chat(
                        model=self._model, tools=tools, stream=False, tool_choice=choice, format=format_schema,
                        messages=messages,
                    ), timeout)
                    record_event("model_response", {**options, "content": result.message.content,
                        "tool_calls": result.message.tool_calls or [], "durationMs": (monotonic() - started) * 1000})
                    # 归一化并校验响应
                    turn = self._normalize(result, schema, budget.requests)
                    # 约束：如果在 final_only/已关闭工具的轮次中模型仍然返回了 tool_calls，视为非法
                    if turn.calls and not tools:
                        raise StructuredOutputError("invalid_tool_response", "此轮禁止调用工具。")
                    # 约束：如果指定了 required_tool，必须精准产生且只产生一个该工具调用
                    if required_tool and (len(turn.calls) != 1 or turn.calls[0]["function"]["name"] != required_tool):
                        raise StructuredOutputError("required_tool_missing", "缺少指定工具调用。")
                    record_event("review_model_success", options)
                    return ModelTurn(turn.content, turn.calls, corrected_final)
                except ReviewModelError:
                    raise
                except (httpx.HTTPError, ResponseError, ConnectionError, TimeoutError, asyncio.TimeoutError, ValueError,
                        AttributeError, TypeError, KeyError, RecursionError) as exc:
                    # 异常分类与参数拒绝识别
                    parameter = _rejected_parameter(exc)
                    if parameter:
                        failure = ReviewModelError("MODEL_PARAMETER_REJECTED", detail_code=parameter)
                    else:
                        code_name = _classify(exc)
                        failure = ReviewModelError(code_name, detail_code=_classify_detail(exc))
                    path = getattr(exc, "path", "$") if failure.code in _FINAL else None
                    retry_after = _retry_delay(exc) if failure.code in _TEMPORARY else 0
                    delay = (
                        retry_after if retry_after > 0
                        else (_backoff_delay(retry_count) if failure.code in _TEMPORARY else 0)
                    )
                finally:
                    model_wire_policy.reset(token)

                # === 自适应自愈与降级决策 ===
                code = failure.code
                action = None
                if attempt < 3 and delay < budget.remaining():
                    # 决策 1：网络抖动/超时/429/5xx -> 指数退避重试（最多 2 次）；空响应先原样重试 1 次
                    if (
                        code in {"MODEL_TIMEOUT", "MODEL_UNAVAILABLE"}
                        and choice != "required"
                        and retry_count < 2
                    ):
                        action = "retry"
                    elif code == "EMPTY_MODEL_RESPONSE" and choice != "required" and retry_count == 0:
                        action = "retry"
                    # 决策 2：required 参数被拒或报错 -> 降级为 auto
                    elif (code in _TEMPORARY or parameter == "tool_choice") and choice == "required":
                        action = "degrade"
                        choice = "auto"
                    # 决策 3：结构化 format 参数被拒或导致空响应 -> 降级移除供应商 format 参数，转为本地严格校验
                    elif (code == "EMPTY_MODEL_RESPONSE" or parameter in {"response_format", "format"}) and format_schema is not None:
                        action = "degrade"
                        format_schema = None
                    # 决策 4：工具协议错乱 -> 注入提示词纠错重试
                    elif code in _PROTOCOL or code == "REQUIRED_TOOL_MISSING":
                        action = "correct"
                        feedback = (f"没有执行工具。请只通过原生 tool_calls 调用 {required_tool}，不要以文字或 JSON 描述调用。"
                                    if required_tool else "上次回复不完整或工具协议无效。请重新提交完整回复，工具调用使用唯一 ID。")
                    # 决策 5：最终 JSON 不符合 Schema -> 注入字段错误反馈，并关闭工具调用，要求仅用已有结果提交
                    elif code in _FINAL and not required_tool:
                        action = "correct"
                        feedback = f"最终 JSON 在 {path} 无效。只用已有工具结果重交完整清单，不再调用工具。"
                        if action not in recoveries:
                            tools, choice = [], None
                            corrected_final = True
                            messages = structured_messages(messages, schema)
                # 非 retry 类自愈动作最多执行一次，防止陷入相同策略的死循环
                if action != "retry" and action in recoveries:
                    action = None
                fields = request_context.get()
                log_token = request_context.set({key: fields[key] for key in ("request_id",) if key in fields})
                try:
                    record_event("review_model_error", {**options, "code": code, "detail_code": failure.detail_code,
                                                        "stage": failure.stage, "action": action or "stop",
                                                        "path": path, "retry_delay_s": round(delay, 3) if action == "retry" else 0})
                finally:
                    request_context.reset(log_token)
                # 无法继续自愈时，直接向上抛出归一化异常
                if action is None:
                    raise failure from None
                if action == "retry":
                    retry_count += 1
                else:
                    recoveries.add(action)
                if choice == "required":
                    choice = "auto"
                # [副作用]：向上下文追加纠错提示消息
                if action == "correct":
                    messages = [*messages, {"role": "system", "content": feedback}]
                # 瞬时故障重试按 Retry-After 或指数退避休眠（回放模式下跳过真实等待）
                if action == "retry" and delay and not fast_retry_sleep.get():
                    await asyncio.sleep(delay)

    def _normalize(self, response, schema: dict | None, request_number: int) -> ModelTurn:
        """
        严格归一化模型报文并核验工具调用与结构化格式。

        【防异常输入与协议清洗】
        1. 截断检测：若 finish_reason == 'length'，判定模型输出不完整，直接抛出 truncated_output 错误；
        2. 工具调用协议核验：
           - 强制校验 tool_call_id 非空、唯一；
           - 兼容 Ollama：若缺失 ID，自动分配 call_{request_number}_{index} 保证协议闭环；
           - 强制解析 arguments 为合法 JSON 字典，并用 allow_nan=False 杜绝 NaN/Infinity 等非标 JSON 污染；
        3. 最终内容核验：若要求了 schema，调用 decode_structured_output 进行严格的本地校验。
        """
        finish = getattr(response, "done_reason" if self._ollama else "finish_reason", None)
        if finish == "length":
            raise StructuredOutputError("truncated_output", "模型回复被截断。")
        if finish not in {"stop", "tool_calls"}:
            raise ValueError("Incomplete model turn")
        message = response.message
        content = message.content or ""
        if not isinstance(content, str):
            raise ValueError("Invalid model content")
        calls = []
        ids = set()
        for index, raw in enumerate(message.tool_calls or ()):
            call = raw.model_dump(exclude_none=True) if self._ollama else raw
            if not self._ollama and call.get("type", "function") != "function":
                raise StructuredOutputError("invalid_tool_response", "Unsupported tool call type")
            function = call["function"]
            # 为 Ollama 等缺失标准 tool_call_id 的供应商稳定生成唯一 ID
            call_id = call.get("id") or (f"call_{request_number}_{index}" if self._ollama else None)
            name = function["name"]
            arguments = function["arguments"]
            # 严格防线：ID 为空、名称为空或 ID 重复，均判定为非法工具调用
            if not isinstance(call_id, str) or not call_id.strip() or call_id in ids or not isinstance(name, str) or not name.strip():
                raise StructuredOutputError("invalid_tool_response", "Unpaired tool call")
            # 参数字符串反序列化与非法值拦截
            if isinstance(arguments, str):
                try:
                    arguments = json.loads(arguments)
                except ValueError:
                    raise StructuredOutputError("invalid_tool_response", "Invalid tool arguments") from None
            if not isinstance(arguments, dict):
                raise StructuredOutputError("invalid_tool_response", "Invalid tool arguments")
            try:
                json.dumps(arguments, allow_nan=False)
            except ValueError:
                raise StructuredOutputError("invalid_tool_response", "Invalid tool arguments") from None
            ids.add(call_id)
            calls.append({"id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}})
        # 若未发起任何工具调用，核验文本内容与结构化输出
        if not calls:
            if finish == "tool_calls":
                raise StructuredOutputError("invalid_tool_response", "Missing tool calls")
            if not content.strip():
                raise StructuredOutputError("empty_output", "Empty model turn")
            if schema is not None:
                # 禁用容错修复 (allow_repair=False)，确保最终输出完全符合 Schema 约定
                parsed, _ = decode_structured_output(content, schema, allow_repair=False)
                try:
                    json.dumps(parsed, ensure_ascii=False, allow_nan=False).encode("utf-8")
                except ValueError:
                    raise StructuredOutputError("invalid_json", "最终结果含非法 JSON 数值或字符。") from None
        return ModelTurn(content, tuple(calls))


def _classify(exc: Exception) -> str:
    """根据底层异常实例映射为标准化错误码。"""
    if isinstance(exc, (httpx.TimeoutException, TimeoutError, asyncio.TimeoutError)):
        return "MODEL_TIMEOUT"
    if isinstance(exc, (httpx.NetworkError, httpx.RemoteProtocolError, ConnectionError)):
        return "MODEL_UNAVAILABLE"
    if isinstance(exc, (httpx.HTTPStatusError, ResponseError)):
        status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else exc.status_code
        if status == 402:
            return "MODEL_PAYMENT_REQUIRED"
        if status == 429 or status >= 500:
            return "MODEL_UNAVAILABLE"
        return "MODEL_REJECTED"
    if isinstance(exc, StructuredOutputError):
        return {
            "empty_model_choices": "EMPTY_MODEL_RESPONSE",
            "empty_output": "EMPTY_MODEL_RESPONSE",
            "invalid_json": "MODEL_JSON_INVALID",
            "invalid_schema": "MODEL_SCHEMA_INVALID",
            "invalid_tool_response": "MODEL_TOOL_CALL_INVALID",
            "truncated_output": "MODEL_OUTPUT_TRUNCATED",
            "required_tool_missing": "REQUIRED_TOOL_MISSING",
            "model_refused": "MODEL_REJECTED",
        }.get(exc.code, "MODEL_ENVELOPE_INVALID")
    return "MODEL_ENVELOPE_INVALID"


def _rejected_parameter(exc: Exception) -> str | None:
    """
    检查 HTTP 400/422 报错是否是由于供应商不支持某项特定参数引起。

    【检测范围】
    识别 tool_choice、response_format、format 等高级参数是否被供应商显式拒绝，
    以便驱动模型适配层精准执行参数剔除降级。
    """
    if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in {400, 422}:
        try:
            body = exc.response.json()
        except ValueError:
            return None
        error = body.get("error") if isinstance(body, dict) else None
    elif isinstance(exc, ResponseError) and exc.status_code in {400, 422}:
        error = exc.error
    else:
        return None
    if isinstance(error, dict):
        param = error.get("param")
        if error.get("code") in ("unsupported_parameter", "unsupported_value") and param in (
            "tool_choice", "response_format", "format",
        ):
            return param
        error = error.get("message")
    if isinstance(error, str):
        message = error.lower()
        if any(term in message for term in ("not supported", "unsupported", "unrecognized parameter", "不支持")):
            for param in ("tool_choice", "response_format"):
                if param in message:
                    return param
    return None


def _classify_detail(exc: Exception) -> str | None:
    """提取脱敏细分故障标识，用于向用户解释失败原因（不泄露原始响应正文）。"""
    if isinstance(exc, (httpx.TimeoutException, TimeoutError, asyncio.TimeoutError)):
        return "MODEL_TIMEOUT"
    if isinstance(exc, (httpx.NetworkError, httpx.RemoteProtocolError, ConnectionError)):
        return "MODEL_NETWORK_ERROR"
    if isinstance(exc, (httpx.HTTPStatusError, ResponseError)):
        status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else exc.status_code
        if status == 402:
            return "MODEL_PAYMENT_REQUIRED"
        if status in {401, 403}:
            return "MODEL_AUTH_FAILED"
        if status == 429:
            return "MODEL_RATE_LIMITED"
        if status >= 500:
            return f"HTTP_{status}"
        return f"HTTP_{status}"
    if isinstance(exc, StructuredOutputError):
        return exc.code
    return None


def _backoff_delay(retry_count: int) -> float:
    """计算瞬时模型故障的指数退避 + 抖动休眠时长（秒）。"""
    return 0.3 * (2 ** retry_count) + uniform(0.0, 0.1)


def _retry_delay(exc: Exception) -> float:
    """从 HTTP 429/503 响应头提取 Retry-After 推荐休眠秒数。"""
    value = exc.response.headers.get("Retry-After") if isinstance(exc, httpx.HTTPStatusError) else None
    if not value:
        return 0
    try:
        return float(int(value)) if value.isascii() and value.isdigit() else max(
            0, (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds()
        )
    except (ValueError, TypeError, OverflowError):
        return 0
