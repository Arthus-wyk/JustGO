"""Thread-safe recorder for LLM, AMap, OCR interactions and stage checkpoints."""

from __future__ import annotations

import os
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from time import perf_counter
from typing import Any, Awaitable, Callable

from evals.cassette import (
    CASSETTE_SCHEMA_VERSION,
    amap_request_key,
    llm_request_key,
    ocr_request_key,
    sanitize_cassette,
    save_cassette,
    serialize_error,
)
from service.utils.jsonl_log import to_jsonable
from service.utils.request_log import context as request_context, model_wire_policy


def _current_stage_and_role() -> tuple[str | None, str | None]:
    fields = request_context.get() or {}
    stage = fields.get("stage")
    policy = model_wire_policy.get()
    role = (policy.metadata.get("role") if policy and isinstance(policy.metadata, dict) else None) or fields.get("role")
    return stage, role


def _extract_llm_response(response: Any) -> dict[str, Any]:
    message = getattr(response, "message", None)
    content = getattr(message, "content", "") or ""
    raw_calls = list(getattr(message, "tool_calls", None) or [])
    tool_calls = [
        call.model_dump(exclude_none=True) if hasattr(call, "model_dump") else to_jsonable(call)
        for call in raw_calls
    ]
    finish_reason = getattr(response, "finish_reason", None) or getattr(response, "done_reason", None)
    if not finish_reason:
        finish_reason = "tool_calls" if tool_calls else "stop"
    usage: dict[str, Any] = {}
    prompt_tokens = getattr(response, "prompt_eval_count", None)
    completion_tokens = getattr(response, "eval_count", None)
    if prompt_tokens is not None:
        usage["prompt_tokens"] = int(prompt_tokens)
    if completion_tokens is not None:
        usage["completion_tokens"] = int(completion_tokens)
    if prompt_tokens is not None or completion_tokens is not None:
        usage["total_tokens"] = int(prompt_tokens or 0) + int(completion_tokens or 0)
    cached = getattr(response, "cache_read_tokens", None)
    if cached:
        usage["prompt_tokens_details"] = {"cached_tokens": int(cached)}
    result: dict[str, Any] = {
        "content": content,
        "tool_calls": tool_calls,
        "finish_reason": finish_reason,
        "usage": usage,
    }
    reasoning = getattr(message, "reasoning_content", None)
    if reasoning:
        result["reasoning_content"] = reasoning
    return result


class CassetteRecorder:
    """Captures external I/O interactions and intermediate checkpoints into Cassette v1."""

    is_record = True
    is_replay = False

    def __init__(self) -> None:
        self._lock = Lock()
        self.llm: list[dict[str, Any]] = []
        self.amap: list[dict[str, Any]] = []
        self.ocr: list[dict[str, Any]] = []
        self.xhs: list[dict[str, Any]] = []
        self.checkpoints: dict[str, Any] = {}
        self.review_rewrites: list[dict[str, Any]] = []
        self.review_commits: list[dict[str, Any]] = []

    async def record_chat(
        self,
        live_call: Callable[[], Awaitable[Any]],
        *,
        model: str | None,
        messages: list[Any],
        tools: list[Any],
        format: Any,
        tool_choice: Any,
        options: dict[str, Any] | None,
        stream: bool,
    ) -> Any:
        stage, role = _current_stage_and_role()
        req_key = llm_request_key(
            stage=stage,
            role=role,
            messages=messages,
            tools=tools,
            format=format,
            tool_choice=tool_choice,
        )
        started = perf_counter()
        try:
            response = await live_call()
        except Exception as exc:
            duration_ms = round((perf_counter() - started) * 1000, 2)
            self._append_llm(
                stage=stage,
                role=role,
                request_key=req_key,
                request={
                    "model": model,
                    "messages": to_jsonable(messages),
                    "tools": to_jsonable(tools),
                    "format": to_jsonable(format),
                    "tool_choice": tool_choice,
                    "options": to_jsonable(options),
                    "stream": stream,
                },
                outcome="error",
                response=None,
                error=serialize_error(exc),
                duration_ms=duration_ms,
            )
            raise
        duration_ms = round((perf_counter() - started) * 1000, 2)
        self._append_llm(
            stage=stage,
            role=role,
            request_key=req_key,
            request={
                "model": model,
                "messages": to_jsonable(messages),
                "tools": to_jsonable(tools),
                "format": to_jsonable(format),
                "tool_choice": tool_choice,
                "options": to_jsonable(options),
                "stream": stream,
            },
            outcome="ok",
            response=_extract_llm_response(response),
            error=None,
            duration_ms=duration_ms,
        )
        return response

    def _append_llm(self, **entry: Any) -> None:
        with self._lock:
            seq = len(self.llm) + 1
            self.llm.append({"seq": seq, **entry})

    def record_amap(
        self,
        live_call: Callable[[], Any],
        *,
        path: str,
        params: dict[str, Any],
        image: bool,
        cache_key: str,
    ) -> Any:
        key = amap_request_key(path, params, image=image)
        started = perf_counter()
        try:
            data = live_call()
        except Exception as exc:
            duration_ms = round((perf_counter() - started) * 1000, 2)
            with self._lock:
                self.amap.append(
                    {
                        "seq": len(self.amap) + 1,
                        "path": path,
                        "params": to_jsonable(params),
                        "cache_key": key,
                        "raw_cache_key": cache_key,
                        "image": image,
                        "outcome": "error",
                        "response": None,
                        "error": serialize_error(exc),
                        "duration_ms": duration_ms,
                    }
                )
            raise
        duration_ms = round((perf_counter() - started) * 1000, 2)
        with self._lock:
            self.amap.append(
                {
                    "seq": len(self.amap) + 1,
                    "path": path,
                    "params": to_jsonable(params),
                    "cache_key": key,
                    "raw_cache_key": cache_key,
                    "image": image,
                    "outcome": "ok",
                    "response": to_jsonable(data),
                    "error": None,
                    "duration_ms": duration_ms,
                }
            )
        return data

    def handle_ocr(self, image_bytes: bytes, live_call: Callable[[], str]) -> str:
        digest = ocr_request_key(image_bytes)
        started = perf_counter()
        try:
            text = live_call()
        except Exception as exc:
            duration_ms = round((perf_counter() - started) * 1000, 2)
            with self._lock:
                self.ocr.append(
                    {
                        "seq": len(self.ocr) + 1,
                        "image_sha256": digest,
                        "byte_len": len(image_bytes),
                        "outcome": "error",
                        "text": None,
                        "error": serialize_error(exc),
                        "duration_ms": duration_ms,
                    }
                )
            raise
        duration_ms = round((perf_counter() - started) * 1000, 2)
        with self._lock:
            self.ocr.append(
                {
                    "seq": len(self.ocr) + 1,
                    "image_sha256": digest,
                    "byte_len": len(image_bytes),
                    "outcome": "ok",
                    "text": text,
                    "error": None,
                    "duration_ms": duration_ms,
                }
            )
        return text

    async def handle_rewrite(
        self,
        dialogue: list[dict[str, str]],
        plan: dict[str, Any],
        budget: Any,
        live_call: Callable[[], Awaitable[Any]],
    ) -> Any:
        rewritten = await live_call()
        with self._lock:
            self.review_rewrites.append(
                {
                    "seq": len(self.review_rewrites) + 1,
                    "rewritten_plan": rewritten.model_dump(mode="json"),
                }
            )
        return rewritten

    def handle_xhs(self, method, parameters, live_call):
        """记录去除鉴权信息的小红书交互，图片数据使用可重放的 JSON 表示。"""
        # 录制接口结果和错误类别，不保存 Cookie、签名或详情请求的令牌。
        def strip_tokens(value):
            if isinstance(value, dict):
                return {key: strip_tokens(item) for key, item in value.items()
                        if key.lower() not in {"xsec_token", "cookie", "authorization", "x-s", "x-t"}}
            if isinstance(value, list):
                return [strip_tokens(item) for item in value]
            return value

        entry = {"method": method, "parameters": parameters}
        try:
            response = live_call()
            # 搜图直链可能在路径中携带时效签名，回放只需保留图片下载结果和公开笔记身份。
            entry["response"] = (
                {key: value for key, value in response.items() if key != "url"}
                if method == "image_search" and isinstance(response, dict) else strip_tokens(response)
            )
            return response
        except Exception as exc:
            entry["error_type"] = type(exc).__name__
            if method == "image_download":
                entry["status_code"] = getattr(exc, "status_code", None)
            raise
        finally:
            with self._lock:
                self.xhs.append(entry)

    def record_checkpoint(self, name: str, state: dict[str, Any]) -> None:
        with self._lock:
            self.checkpoints[name] = to_jsonable(deepcopy(state))

    def record_review_commit(self, action: str, payload: dict[str, Any], before_plan: dict[str, Any]) -> None:
        with self._lock:
            self.review_commits.append(
                {
                    "seq": len(self.review_commits) + 1,
                    "action": action,
                    "payload": to_jsonable(deepcopy(payload)),
                    "before_plan": to_jsonable(deepcopy(before_plan)),
                }
            )

    def build_cassette(
        self,
        *,
        case_id: str,
        workflow: str,
        initial_input: dict[str, Any],
        baseline_outcome: dict[str, Any],
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            checkpoints = deepcopy(self.checkpoints)
            if self.review_rewrites:
                checkpoints["review_rewrites"] = deepcopy(self.review_rewrites)
            if self.review_commits:
                checkpoints["review_commits"] = deepcopy(self.review_commits)
            cassette = {
                "schema_version": CASSETTE_SCHEMA_VERSION,
                "case_id": case_id,
                "workflow": workflow,
                "metadata": {
                    "recorded_at": datetime.now(timezone.utc).isoformat(),
                    **(metadata or {}),
                },
                "input": deepcopy(initial_input),
                "interactions": {
                    "llm": deepcopy(self.llm),
                    "amap": deepcopy(self.amap),
                    "ocr": deepcopy(self.ocr),
                    **({"xhs": deepcopy(self.xhs)} if self.xhs else {}),
                },
                "checkpoints": checkpoints,
                "baseline_outcome": deepcopy(baseline_outcome),
            }
        return sanitize_cassette(cassette)


def env_record_dir() -> Path | None:
    raw = os.getenv("TRAVEL_REPLAY_RECORD_DIR", "").strip()
    return Path(raw) if raw else None


def save_recorded_cassette(cassette: dict[str, Any], directory: Path) -> Path:
    workflow = cassette.get("workflow", "misc")
    case_id = cassette.get("case_id", "recorded")
    safe_id = "".join(ch if ch.isalnum() or ch in {"-", "_"} else "_" for ch in str(case_id))[:80]
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return save_cassette(cassette, directory / workflow / f"{safe_id}_{stamp}.json")
