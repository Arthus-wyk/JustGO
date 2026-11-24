"""模型传输边界：重试、流式降级与响应规范化，不负责 Agent 决策。"""

from __future__ import annotations

import asyncio
import json
import random
import httpx
import uuid
from service.utils.runtime_log import record_event
from service.utils.model_client import StructuredOutputError, decode_structured_output
from observability import span
from dataclasses import dataclass
from time import perf_counter
from typing import Any, Awaitable, Callable



StreamCallback = Callable[[str], Awaitable[None]]


# ============================================================
# Retry configuration
# ============================================================


@dataclass
class RetryConfig:
    max_attempts: int = 10

    # Exponential backoff:
    # delay = min(base_delay * 2 ** retry_index, max_delay)
    base_delay_seconds: float = 1.0
    max_delay_seconds: float = 32.0
    jitter_seconds: float = 0.5

    # Switch to fallback model after this many consecutive 529 errors.
    fallback_after_529: int = 2

    # Only compress the context this many times.
    max_context_compressions: int = 1

    # Only attempt authentication recovery this many times.
    max_auth_recoveries: int = 1
    repair_structured_output: bool = True


# ============================================================
# Normalized model response
# ============================================================


@dataclass
class NormalizedMessage:
    role: str
    content: str
    tool_calls: list[Any]


@dataclass
class NormalizedResponse:
    message: NormalizedMessage
    model: str
    streamed: bool
    usage: dict[str, Any]
    finish_reason: str | None = None
    usage_available: bool = False
    usage_fields: frozenset[str] = frozenset()


# ============================================================
# Error helpers
# ============================================================


def get_status_code(exc: Exception) -> int | None:
    """
    Try to extract an HTTP status code from different SDK exceptions.
    """

    status_code = getattr(exc, "status_code", None)
    if isinstance(status_code, int):
        return status_code

    response = getattr(exc, "response", None)
    if response is not None:
        status_code = getattr(response, "status_code", None)
        if isinstance(status_code, int):
            return status_code

    return None


def get_error_text(exc: Exception) -> str:
    text = str(exc)
    if isinstance(exc, httpx.HTTPStatusError):
        try:
            text += " " + exc.response.text
        except httpx.ResponseNotRead:
            pass
    return text.lower()


def is_auth_error(exc: Exception) -> bool:
    status = get_status_code(exc)
    text = get_error_text(exc)

    return status in {401, 403} or any(
        keyword in text
        for keyword in (
            "unauthorized",
            "authentication",
            "invalid api key",
            "expired token",
            "access token expired",
            "permission denied",
        )
    )


def is_prompt_too_long_error(exc: Exception) -> bool:
    status = get_status_code(exc)
    text = get_error_text(exc)

    return status == 413 or any(
        keyword in text
        for keyword in (
            "context length",
            "context window",
            "prompt is too long",
            "prompt too long",
            "maximum context",
            "maximum sequence length",
            "too many tokens",
            "input length exceeds",
            "request too large",
        )
    )


def is_network_error(exc: Exception) -> bool:
    text = get_error_text(exc)

    return isinstance(
        exc,
        (
            TimeoutError,
            ConnectionError,
            asyncio.TimeoutError,
            httpx.TransportError,
        ),
    ) or any(
        keyword in text
        for keyword in (
            "connection refused",
            "connection reset",
            "connection aborted",
            "network error",
            "timed out",
            "timeout",
            "temporary failure",
            "server disconnected",
            "remote protocol error",
        )
    )


def is_retryable_error(exc: Exception) -> bool:
    status = get_status_code(exc)

    if is_network_error(exc):
        return True

    if status == 429:
        return True

    if status is not None and 500 <= status <= 599:
        return True

    return False


def calculate_retry_delay(
    retry_index: int,
    config: RetryConfig,
) -> float:
    delay = min(
        config.base_delay_seconds * (2**retry_index),
        config.max_delay_seconds,
    )

    return delay + random.uniform(0, config.jitter_seconds)


# ============================================================
# Message conversion
# ============================================================


def normalize_non_stream_response(
    response: Any,
    model: str,
) -> NormalizedResponse:
    message = response.message

    return NormalizedResponse(
        message=NormalizedMessage(
            role=getattr(message, "role", "assistant"),
            content=getattr(message, "content", "") or "",
            tool_calls=list(getattr(message, "tool_calls", None) or []),
        ),
        model=model,
        streamed=False,
        usage=extract_usage_summary(response, model),
        usage_available=bool(_model_usage_fields(response)),
        usage_fields=_model_usage_fields(response),
        finish_reason=getattr(response, "finish_reason", None) or getattr(response, "done_reason", None),
    )


async def collect_stream_response(
    stream: Any,
    model: str,
    onText: StreamCallback | None = None,
) -> NormalizedResponse:
    """
    Collect an Ollama streaming response into the same structure used by
    non-streaming responses.

    Tool calls are collected from stream chunks when present.
    """

    content_parts: list[str] = []
    tool_calls: list[Any] = []
    usage_source: Any | None = None

    async for chunk in stream:
        usage_source = chunk
        message = getattr(chunk, "message", None)
        if message is None:
            continue

        content = getattr(message, "content", None)
        if content:
            content_parts.append(content)
            if onText is not None:
                await onText(content)

        chunk_tool_calls = getattr(message, "tool_calls", None)
        if chunk_tool_calls:
            tool_calls.extend(chunk_tool_calls)

    return NormalizedResponse(
        message=NormalizedMessage(
            role="assistant",
            content="".join(content_parts),
            tool_calls=tool_calls,
        ),
        model=model,
        streamed=True,
        usage=extract_usage_summary(usage_source, model),
        usage_available=bool(_model_usage_fields(usage_source)),
        usage_fields=_model_usage_fields(usage_source),
        finish_reason=getattr(usage_source, "finish_reason", None) or getattr(usage_source, "done_reason", None),
    )


def _model_usage_fields(response: Any) -> frozenset[str]:
    fields = getattr(response, "usage_fields", None)
    if fields is not None:
        return frozenset(fields)
    return frozenset(name for name, field in (("input", "prompt_eval_count"), ("output", "eval_count"))
                     if getattr(response, field, None) is not None)


def extract_usage_summary(response: Any, model: str) -> dict[str, Any]:
    """从 Ollama 响应里提取统一的 token / 耗时统计。

    Ollama 的字段名通常是：
    - prompt_eval_count: 输入 token 数
    - eval_count: 输出 token 数
    - total_duration: 总耗时，单位纳秒
    本函数统一转换成 /usage 和 API 事件都能直接使用的字段。
    """

    input_tokens = int(getattr(response, "prompt_eval_count", 0) or 0)
    output_tokens = int(getattr(response, "eval_count", 0) or 0)
    total_duration_ns = int(getattr(response, "total_duration", 0) or 0)

    return {
        "model": model,
        "inputTokens": input_tokens,
        "outputTokens": output_tokens,
        "totalTokens": input_tokens + output_tokens,
        "cacheReadTokens": int(getattr(response, "cache_read_tokens", 0) or 0),
        "modelDurationMs": round(total_duration_ns / 1_000_000, 2)
        if total_duration_ns
        else None,
    }


# ============================================================
# Retry wrapper
# ============================================================


async def request_model_with_retry(
    *,
    ollama: Any,
    model: str,
    messages: list[Any],
    tools: list[dict[str, Any]],
    config: RetryConfig | None = None,
    fallback_model: str | None = None,
    use_streaming: bool = False,
    on_text: StreamCallback | None = None,
    auth_recovery: Callable[[], Awaitable[None]] | None = None,
    context_compressor: (
        Callable[[list[Any]], list[Any] | Awaitable[list[Any]]] | None
    ) = None,
    api_telemetry: Any | None = None,
    response_format: str | dict[str, Any] | None = None,
    stage: str | None = None,
    max_output_tokens: int | None = None,
    tool_choice: str | None = None,
) -> tuple[NormalizedResponse | None, list[Any], str | None]:
    """
    Request the model with retry and recovery logic.

    Returns:
        response:
            Normalized model response, or None after final failure.

        updated_messages:
            The possibly compressed message list.

        error_message:
            None on success, otherwise a user-facing API error message.
    """

    config = config or RetryConfig()

    current_model = model
    current_messages = list(messages)
    streaming_enabled = use_streaming
    options = {"temperature": 0}
    if max_output_tokens is not None:
        options["num_predict"] = max_output_tokens
    tool_options = {"tool_choice": tool_choice} if tool_choice is not None else {}

    consecutive_529 = 0
    context_compression_count = 0
    auth_recovery_count = 0

    last_exception: Exception | None = None

    for attempt in range(1, config.max_attempts + 1):
        request_started = perf_counter()
        request_id = uuid.uuid4().hex

        try:
            print(
                f"[model request] attempt={attempt}, "
                f"model={current_model}, "
                f"stream={streaming_enabled}"
            )

            if api_telemetry is not None:
                api_telemetry.record_query(
                    model=current_model,
                    message_count=len(current_messages),
                    tool_count=len(tools),
                    attempt=attempt,
                    streamed=streaming_enabled,
                )

            record_event("model_request", {
                "stage": stage,
                "requestId": request_id, "model": current_model, "attempt": attempt,
                "streamed": streaming_enabled, "messages": current_messages,
                "tools": tools, "responseFormat": response_format,
                "maxOutputTokens": max_output_tokens,
            })
            if streaming_enabled:
                with span("model_request", kind="generation", model=current_model, input=current_messages,
                          metadata={"attempt": attempt, "stage": stage}) as observation:
                    stream = await ollama.chat(
                        model=current_model,
                        messages=current_messages,
                        tools=tools,
                        stream=True,
                        options=options,
                        **tool_options,
                        **({"format": response_format} if response_format else {}),
                    )
                    response = await collect_stream_response(stream, current_model, onText=on_text)
                    usage = {name: response.usage[key] for name, key in (("input", "inputTokens"), ("output", "outputTokens"))
                             if name in response.usage_fields}
                    observation.update(output={"content": response.message.content, "tool_calls": response.message.tool_calls},
                                       **({"usage_details": usage} if response.usage_available else {}))

            else:
                raw_response = await ollama.chat(
                    model=current_model,
                    messages=current_messages,
                    tools=tools,
                    stream=False,
                    options=options,
                    **tool_options,
                    **({"format": response_format} if response_format else {}),
                )

                response = normalize_non_stream_response(
                    raw_response,
                    current_model,
                )

            if isinstance(response_format, dict) and response.finish_reason == "length":
                if response.message.tool_calls:
                    raise ValueError("模型工具调用被截断。")
                raise StructuredOutputError("truncated_output", "模型结构化结果被截断。")

            if isinstance(response_format, dict) and not response.message.tool_calls:
                parsed, repaired = decode_structured_output(response.message.content, response_format)
                if repaired:
                    response.message.content = json.dumps(parsed, ensure_ascii=False)

            if api_telemetry is not None:
                api_telemetry.record_success(
                    model=current_model,
                    message_count=len(current_messages),
                    tool_count=len(tools),
                    attempt=attempt,
                    streamed=streaming_enabled,
                    duration_seconds=perf_counter() - request_started,
                    usage=response.usage,
                )

            record_event("model_response", {
                "stage": stage,
                "requestId": request_id, "model": response.model, "attempt": attempt,
                "durationMs": round((perf_counter() - request_started) * 1000, 2),
                "content": response.message.content, "tool_calls": response.message.tool_calls,
                "usage": response.usage, "finishReason": response.finish_reason,
            })
            return response, current_messages, None

        except asyncio.CancelledError:
            record_event("model_cancelled", {
                "stage": stage, "requestId": request_id, "model": current_model, "attempt": attempt,
                "durationMs": round((perf_counter() - request_started) * 1000, 2),
                "status": "cancelled", "message": "模型调用被取消，未收到完整响应。",
            })
            raise
        except StructuredOutputError as exc:
            record_event("model_error", {
                "stage": stage, "requestId": request_id, "model": current_model,
                "attempt": attempt, "durationMs": round((perf_counter() - request_started) * 1000, 2),
                "errorType": exc.code, "message": str(exc),
            })
            if api_telemetry is not None:
                api_telemetry.record_error(
                    model=current_model, message_count=len(current_messages), tool_count=len(tools),
                    attempt=attempt, streamed=streaming_enabled, duration_seconds=perf_counter() - request_started,
                    error=exc, status_code=None, will_retry=False,
                )
            if (config.repair_structured_output and config.max_attempts > 1 and isinstance(response_format, dict)
                    and exc.code in {"invalid_schema", "invalid_json", "empty_output"}):
                correction = [*current_messages]
                if exc.content:
                    correction.append({"role": "assistant", "content": exc.content})
                correction.append({"role": "user", "content": (
                    "上次最终输出格式错误：" + str(exc)
                    + "。请只修正格式并返回完整 JSON，保留已验证事实，不调用业务工具、不新增事实。"
                )})
                corrected, _, error = await request_model_with_retry(
                    ollama=ollama, model=current_model, messages=correction, tools=[],
                    config=RetryConfig(max_attempts=1), use_streaming=False,
                    response_format=response_format, stage=stage, max_output_tokens=max_output_tokens,
                    api_telemetry=api_telemetry,
                )
                if corrected is None or corrected.message.tool_calls:
                    raise StructuredOutputError(exc.code, "结构化输出纠正失败。") from None
                return corrected, current_messages, error
            raise
        except Exception as exc:
            last_exception = exc
            record_event("model_error", {
                "stage": stage,
                "requestId": request_id, "model": current_model, "attempt": attempt,
                "durationMs": round((perf_counter() - request_started) * 1000, 2),
                "errorType": type(exc).__name__, "message": str(exc),
                "statusCode": get_status_code(exc),
            })

            status = get_status_code(exc)
            error_text = str(exc)

            print(
                f"[model error] attempt={attempt}, "
                f"status={status}, "
                f"type={type(exc).__name__}, "
                f"message={error_text}"
            )

            # ------------------------------------------------
            # 1. Recoverable authentication failure
            # ------------------------------------------------

            if (
                is_auth_error(exc)
                and auth_recovery is not None
                and auth_recovery_count < config.max_auth_recoveries
            ):
                if api_telemetry is not None:
                    api_telemetry.record_error(
                        model=current_model,
                        message_count=len(current_messages),
                        tool_count=len(tools),
                        attempt=attempt,
                        streamed=streaming_enabled,
                        duration_seconds=perf_counter() - request_started,
                        error=exc,
                        status_code=status,
                        will_retry=True,
                    )

                auth_recovery_count += 1

                print("[retry] attempting authentication recovery")

                try:
                    await auth_recovery()
                except Exception as recovery_exc:
                    print(f"[retry] authentication recovery failed: {recovery_exc}")

                continue

            # ------------------------------------------------
            # 2. Prompt too long: compress context and retry
            # ------------------------------------------------

            if (
                is_prompt_too_long_error(exc)
                and context_compression_count < config.max_context_compressions
            ):
                if api_telemetry is not None:
                    api_telemetry.record_error(
                        model=current_model,
                        message_count=len(current_messages),
                        tool_count=len(tools),
                        attempt=attempt,
                        streamed=streaming_enabled,
                        duration_seconds=perf_counter() - request_started,
                        error=exc,
                        status_code=status,
                        will_retry=True,
                    )

                context_compression_count += 1

                print("[retry] compressing context")

                if context_compressor is None:
                    raise ValueError("Agent must supply a context compressor")
                compressor = context_compressor
                compressed = compressor(current_messages)

                if asyncio.iscoroutine(compressed):
                    compressed = await compressed

                current_messages = compressed
                consecutive_529 = 0

                continue

            # ------------------------------------------------
            # 3. Streaming failed: downgrade to non-streaming
            # ------------------------------------------------

            if streaming_enabled:
                if api_telemetry is not None:
                    api_telemetry.record_error(
                        model=current_model,
                        message_count=len(current_messages),
                        tool_count=len(tools),
                        attempt=attempt,
                        streamed=streaming_enabled,
                        duration_seconds=perf_counter() - request_started,
                        error=exc,
                        status_code=status,
                        will_retry=True,
                    )

                print("[retry] streaming failed; switching to non-streaming")

                streaming_enabled = False
                consecutive_529 = 0

                continue

            # ------------------------------------------------
            # 4. Track consecutive 529 errors
            # ------------------------------------------------

            if status == 529:
                consecutive_529 += 1
            else:
                consecutive_529 = 0

            # ------------------------------------------------
            # 5. Switch to fallback model after repeated 529
            # ------------------------------------------------

            if (
                status == 529
                and fallback_model
                and current_model != fallback_model
                and consecutive_529 >= config.fallback_after_529
            ):
                if api_telemetry is not None:
                    api_telemetry.record_error(
                        model=current_model,
                        message_count=len(current_messages),
                        tool_count=len(tools),
                        attempt=attempt,
                        streamed=streaming_enabled,
                        duration_seconds=perf_counter() - request_started,
                        error=exc,
                        status_code=status,
                        will_retry=True,
                    )

                print(
                    f"[retry] switching model from {current_model} to {fallback_model}"
                )

                current_model = fallback_model
                consecutive_529 = 0

                continue

            # ------------------------------------------------
            # 6. Network, 429 and server errors: backoff
            # ------------------------------------------------

            if is_retryable_error(exc):
                if attempt >= config.max_attempts:
                    if api_telemetry is not None:
                        api_telemetry.record_error(
                            model=current_model,
                            message_count=len(current_messages),
                            tool_count=len(tools),
                            attempt=attempt,
                            streamed=streaming_enabled,
                            duration_seconds=perf_counter() - request_started,
                            error=exc,
                            status_code=status,
                            will_retry=False,
                        )

                    break

                delay = calculate_retry_delay(
                    retry_index=attempt - 1,
                    config=config,
                )

                if api_telemetry is not None:
                    api_telemetry.record_error(
                        model=current_model,
                        message_count=len(current_messages),
                        tool_count=len(tools),
                        attempt=attempt,
                        streamed=streaming_enabled,
                        duration_seconds=perf_counter() - request_started,
                        error=exc,
                        status_code=status,
                        will_retry=True,
                    )

                print(f"[retry] waiting {delay:.2f} seconds")
                await asyncio.sleep(delay)

                continue

            # Non-retryable error.
            if api_telemetry is not None:
                api_telemetry.record_error(
                    model=current_model,
                    message_count=len(current_messages),
                    tool_count=len(tools),
                    attempt=attempt,
                    streamed=streaming_enabled,
                    duration_seconds=perf_counter() - request_started,
                    error=exc,
                    status_code=status,
                    will_retry=False,
                )

            break

    # ========================================================
    # Final API error
    # ========================================================

    if last_exception is None:
        error_message = "The model request failed for an unknown reason."
    else:
        status = get_status_code(last_exception)

        details = f"{type(last_exception).__name__}: {str(last_exception)}"

        if status is not None:
            error_message = (
                f"API request failed after retries (HTTP {status}). {details}"
            )
        else:
            error_message = f"API request failed after retries. {details}"

    return None, current_messages, error_message
