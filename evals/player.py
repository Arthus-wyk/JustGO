"""Thread-safe offline cassette player and in-memory review persistence stub."""

from __future__ import annotations

from collections import defaultdict, deque
from copy import deepcopy
from threading import Lock
from typing import Any, Awaitable, Callable

from evals.cassette import (
    CassetteMissError,
    amap_request_key,
    deserialize_error,
    llm_request_key,
    ocr_request_key,
)
from service.storage.planning_jobs import PlanConflict, fingerprint
from service.utils.request_log import context as request_context, model_wire_policy


def _current_stage_and_role() -> tuple[str | None, str | None]:
    fields = request_context.get() or {}
    stage = fields.get("stage")
    policy = model_wire_policy.get()
    role = (policy.metadata.get("role") if policy and isinstance(policy.metadata, dict) else None) or fields.get("role")
    return stage, role


class CassettePlayer:
    """Replays recorded LLM, AMap, and OCR responses with configurable matching and overrides."""

    is_replay = True
    is_record = False

    def handle_xhs(self, method, parameters, _live_call):
        """按稳定请求键重放小红书 JSON 或图片结果，并保留降级所需的错误类型。"""
        from service.xhs_sign.xhs_service import XHSCookieExpiredError, XHSFetchError

        # 严格按搜索参数或笔记 ID 回放，缺失时记录阻塞原因。
        key = (method, tuple(parameters))
        with self._lock:
            queue = self._xhs_by_request.get(key)
            if not queue:
                miss = CassetteMissError("xhs", str(key))
                if self.first_miss is None:
                    self.first_miss = miss
                raise miss
            entry = queue.popleft()
        if entry.get("error_type") == "XHSCookieExpiredError":
            raise XHSCookieExpiredError("回放的小红书 Cookie 错误")
        if entry.get("error_type") == "ImageDownloadError":
            from service.integrations.xhs_images import ImageDownloadError
            raise ImageDownloadError("回放的小红书图片下载错误", entry.get("status_code"))
        if entry.get("error_type"):
            raise XHSFetchError("回放的小红书请求错误")
        return deepcopy(entry["response"])

    def __init__(
        self,
        cassette: dict[str, Any],
        *,
        match_mode: str = "exact",
        on_miss: str = "strict",
        overrides: dict[str, Any] | None = None,
    ) -> None:
        if match_mode not in {"exact", "stage_seq"}:
            raise ValueError(f"Unsupported match_mode: {match_mode!r}")
        if on_miss not in {"strict", "error_stub"}:
            raise ValueError(f"Unsupported on_miss policy: {on_miss!r}")
        self.cassette = deepcopy(cassette)
        self.match_mode = match_mode
        self.on_miss = on_miss
        self.overrides = deepcopy(overrides or {})
        self._lock = Lock()

        interactions = self.cassette.get("interactions") or {}
        self._xhs_by_request = defaultdict(deque)
        for entry in interactions.get("xhs") or ():
            self._xhs_by_request[(entry["method"], tuple(entry["parameters"]))].append(entry)

        # LLM indices: exact request_key queue + (stage, role) sequence queue + global fallback queue.
        self._llm_by_key: dict[str, deque[dict[str, Any]]] = defaultdict(deque)
        self._llm_by_stage_role: dict[tuple[str, str], deque[dict[str, Any]]] = defaultdict(deque)
        self._llm_seq: deque[dict[str, Any]] = deque()
        for entry in interactions.get("llm") or ():
            key = entry.get("request_key")
            if not key and isinstance(entry.get("request"), dict):
                req = entry["request"]
                key = llm_request_key(
                    stage=entry.get("stage"),
                    role=entry.get("role"),
                    messages=req.get("messages") or [],
                    tools=req.get("tools") or [],
                    format=req.get("format"),
                    tool_choice=req.get("tool_choice"),
                )
            if key:
                self._llm_by_key[key].append(entry)
            self._llm_by_stage_role[(str(entry.get("stage") or ""), str(entry.get("role") or ""))].append(entry)
            self._llm_seq.append(entry)

        # AMap index: cache_key queue (keeps last entry reusable for idempotent lookups like cache hits).
        self._amap_by_key: dict[str, deque[dict[str, Any]]] = defaultdict(deque)
        self._amap_last_ok: dict[str, dict[str, Any]] = {}
        for entry in interactions.get("amap") or ():
            key = entry.get("cache_key") or amap_request_key(
                entry["path"], entry.get("params") or {}, image=bool(entry.get("image")),
            )
            self._amap_by_key[key].append(entry)

        # OCR index: image_sha256 queue + sequential fallback for placeholder replay.
        self._ocr_by_hash: dict[str, deque[dict[str, Any]]] = defaultdict(deque)
        self._ocr_seq: deque[dict[str, Any]] = deque()
        for entry in interactions.get("ocr") or ():
            digest = entry.get("image_sha256")
            if digest:
                self._ocr_by_hash[digest].append(entry)
            self._ocr_seq.append(entry)

        # Overrides indexed by kind ("llm", "amap", "ocr").
        self._llm_overrides: list[dict[str, Any]] = list(self.overrides.get("llm") or ())
        self._amap_overrides: list[dict[str, Any]] = list(self.overrides.get("amap") or ())
        self._ocr_overrides: list[dict[str, Any]] = list(self.overrides.get("ocr") or ())
        self.first_miss: CassetteMissError | None = None

        self.stats: dict[str, Any] = {
            "llm_calls": 0,
            "llm_hits": 0,
            "llm_misses": 0,
            "amap_calls": 0,
            "amap_hits": 0,
            "amap_misses": 0,
            "amap_by_endpoint": defaultdict(int),
            "ocr_calls": 0,
            "ocr_hits": 0,
            "ocr_misses": 0,
            "overrides_applied": 0,
            "errors_replayed": 0,
            "tokens": {"input": 0, "output": 0, "total": 0},
            "recorded_duration_ms": {"llm": 0.0, "amap": 0.0, "ocr": 0.0},
            "call_log": [],
        }

    def snapshot_stats(self) -> dict[str, Any]:
        with self._lock:
            result = deepcopy(self.stats)
            result["amap_by_endpoint"] = dict(self.stats["amap_by_endpoint"])
            return result

    def _match_override(self, rules: list[dict[str, Any]], *, seq: int, **attrs: Any) -> dict[str, Any] | None:
        for index, rule in enumerate(rules):
            if "seq" in rule and rule["seq"] != seq:
                continue
            matched = True
            for key, expected in rule.items():
                if key in {"seq", "outcome", "response", "error", "text", "once"}:
                    continue
                if attrs.get(key) != expected:
                    matched = False
                    break
            if matched:
                if rule.get("once", True):
                    rules.pop(index)
                return rule
        return None

    async def replay_chat(
        self,
        *,
        model: str | None,
        messages: list[Any],
        tools: list[Any],
        format: Any,
        tool_choice: Any,
        options: dict[str, Any] | None,
        stream: bool,
    ) -> dict[str, Any]:
        stage, role = _current_stage_and_role()
        req_key = llm_request_key(
            stage=stage,
            role=role,
            messages=messages,
            tools=tools,
            format=format,
            tool_choice=tool_choice,
        )
        with self._lock:
            self.stats["llm_calls"] += 1
            call_seq = self.stats["llm_calls"]

            override = self._match_override(
                self._llm_overrides, seq=call_seq, stage=stage, role=role, request_key=req_key,
            )
            if override is not None:
                self.stats["overrides_applied"] += 1
                entry = override
                source = "override"
            else:
                entry = self._pop_llm(req_key, stage, role)
                source = "cassette"

            if entry is None:
                self.stats["llm_misses"] += 1
                self.stats["call_log"].append(
                    {"kind": "llm", "seq": call_seq, "stage": stage, "role": role, "status": "miss"}
                )
                if self.on_miss == "error_stub":
                    self.stats["errors_replayed"] += 1
                    raise ConnectionError("Offline replay stub: unrecorded LLM call")
                miss = CassetteMissError(
                    "llm",
                    req_key,
                    f"LLM cassette miss at call #{call_seq} (stage={stage!r}, role={role!r}, match_mode={self.match_mode})",
                    details={"seq": call_seq, "stage": stage, "role": role},
                )
                if self.first_miss is None:
                    self.first_miss = miss
                raise miss

            self.stats["llm_hits"] += 1
            self.stats["recorded_duration_ms"]["llm"] += float(entry.get("duration_ms") or entry.get("recorded_duration_ms") or 0.0)
            outcome = entry.get("outcome", "ok")
            self.stats["call_log"].append(
                {"kind": "llm", "seq": call_seq, "stage": stage, "role": role, "status": outcome, "source": source}
            )
            if outcome == "error":
                self.stats["errors_replayed"] += 1
                raise deserialize_error(entry.get("error") or {"type": "RuntimeError", "message": "Recorded LLM error"})
            response = deepcopy(entry.get("response") or {})
            usage = response.get("usage") or {}
            inp = int(usage.get("prompt_tokens") or 0)
            out = int(usage.get("completion_tokens") or 0)
            self.stats["tokens"]["input"] += inp
            self.stats["tokens"]["output"] += out
            self.stats["tokens"]["total"] += int(usage.get("total_tokens") or (inp + out))
            return response

    def _pop_llm(self, req_key: str, stage: str | None, role: str | None) -> dict[str, Any] | None:
        exact_queue = self._llm_by_key.get(req_key)
        if exact_queue:
            entry = exact_queue.popleft()
            self._remove_from_deque(self._llm_by_stage_role[(str(entry.get("stage") or ""), str(entry.get("role") or ""))], entry)
            self._remove_from_deque(self._llm_seq, entry)
            return entry
        if self.match_mode == "stage_seq":
            sr_key = (str(stage or ""), str(role or ""))
            sr_queue = self._llm_by_stage_role.get(sr_key)
            if sr_queue:
                entry = sr_queue.popleft()
                self._remove_from_deque(self._llm_seq, entry)
                if entry.get("request_key"):
                    self._remove_from_deque(self._llm_by_key[entry["request_key"]], entry)
                return entry
            if self._llm_seq:
                entry = self._llm_seq.popleft()
                self._remove_from_deque(
                    self._llm_by_stage_role[(str(entry.get("stage") or ""), str(entry.get("role") or ""))], entry
                )
                if entry.get("request_key"):
                    self._remove_from_deque(self._llm_by_key[entry["request_key"]], entry)
                return entry
        return None

    @staticmethod
    def _remove_from_deque(queue: deque[dict[str, Any]], target: dict[str, Any]) -> None:
        for idx, item in enumerate(queue):
            if item is target:
                del queue[idx]
                return

    def replay_amap(
        self,
        path: str,
        params: dict[str, Any],
        *,
        image: bool = False,
        cache_key: str | None = None,
        keep_cached: bool = False,
        refresh: bool = False,
    ) -> Any:
        key = amap_request_key(path, params, image=image)
        with self._lock:
            self.stats["amap_calls"] += 1
            self.stats["amap_by_endpoint"][path] += 1
            call_seq = self.stats["amap_calls"]

            override = self._match_override(
                self._amap_overrides, seq=call_seq, path=path, cache_key=key,
            )
            if override is not None:
                self.stats["overrides_applied"] += 1
                entry = override
                source = "override"
            else:
                queue = self._amap_by_key.get(key)
                # 旧手动行程录制使用 POI v3。只有等价的 v5 搜索参数才允许复用旧响应。
                if (not queue and key not in self._amap_last_ok and path in {"/v5/place/text", "/v5/place/around"}
                        and params.get("show_fields") == "business,photos"
                        and set(params) <= {"keywords", "region", "page_size", "location", "radius", "show_fields"}):
                    aliases = {"region": "city", "page_size": "offset"}
                    legacy_params = {aliases.get(name, name): value for name, value in params.items() if name != "show_fields"}
                    legacy_params["extensions"] = "all"
                    legacy_key = amap_request_key(path.replace("/v5/", "/v3/"), legacy_params, image=image)
                    if legacy_key in self._amap_by_key or legacy_key in self._amap_last_ok:
                        key = legacy_key
                        queue = self._amap_by_key.get(key)
                if queue:
                    entry = queue.popleft()
                    if entry.get("outcome", "ok") == "ok":
                        self._amap_last_ok[key] = entry
                    source = "cassette"
                elif key in self._amap_last_ok:
                    entry = self._amap_last_ok[key]
                    source = "cassette_cache"
                else:
                    entry = None
                    source = "miss"

            if entry is None:
                self.stats["amap_misses"] += 1
                self.stats["call_log"].append({"kind": "amap", "seq": call_seq, "path": path, "status": "miss"})
                if self.on_miss == "error_stub":
                    self.stats["errors_replayed"] += 1
                    raise RuntimeError(f"Offline replay stub: unrecorded AMap call {path}")
                miss = CassetteMissError(
                    "amap",
                    key,
                    f"AMap cassette miss at call #{call_seq} ({path} params={params})",
                    details={"seq": call_seq, "path": path, "params": params},
                )
                if self.first_miss is None:
                    self.first_miss = miss
                raise miss

            self.stats["amap_hits"] += 1
            self.stats["recorded_duration_ms"]["amap"] += float(entry.get("duration_ms") or entry.get("recorded_duration_ms") or 0.0)
            outcome = entry.get("outcome", "ok")
            self.stats["call_log"].append(
                {"kind": "amap", "seq": call_seq, "path": path, "status": outcome, "source": source}
            )
            if outcome == "error":
                self.stats["errors_replayed"] += 1
                raise deserialize_error(entry.get("error") or {"type": "RuntimeError", "message": "Recorded AMap error"})
            return deepcopy(entry.get("response"))

    def handle_ocr(self, image_bytes: bytes, live_call: Callable[[], str]) -> str:
        if image_bytes.startswith(b"REPLAY_IMAGE:"):
            digest = image_bytes[len(b"REPLAY_IMAGE:"):].decode("ascii", errors="ignore").strip()
        else:
            digest = ocr_request_key(image_bytes)
        with self._lock:
            self.stats["ocr_calls"] += 1
            call_seq = self.stats["ocr_calls"]

            override = self._match_override(self._ocr_overrides, seq=call_seq, image_sha256=digest)
            if override is not None:
                self.stats["overrides_applied"] += 1
                entry = override
                source = "override"
            else:
                queue = self._ocr_by_hash.get(digest)
                if queue:
                    entry = queue.popleft()
                    self._remove_from_deque(self._ocr_seq, entry)
                    source = "cassette"
                elif self._ocr_seq:
                    entry = self._ocr_seq.popleft()
                    source = "cassette_seq"
                else:
                    entry = None
                    source = "miss"

            if entry is None:
                self.stats["ocr_misses"] += 1
                self.stats["call_log"].append({"kind": "ocr", "seq": call_seq, "status": "miss"})
                if self.on_miss == "error_stub":
                    self.stats["errors_replayed"] += 1
                    raise ValueError("Unable to recognize text in this image")
                raise CassetteMissError("ocr", digest, f"OCR cassette miss at call #{call_seq}")

            self.stats["ocr_hits"] += 1
            self.stats["recorded_duration_ms"]["ocr"] += float(entry.get("duration_ms") or entry.get("recorded_duration_ms") or 0.0)
            outcome = entry.get("outcome", "ok")
            self.stats["call_log"].append({"kind": "ocr", "seq": call_seq, "status": outcome, "source": source})
            if outcome == "error":
                self.stats["errors_replayed"] += 1
                raise deserialize_error(entry.get("error") or {"type": "ValueError", "message": "Recorded OCR error"})
            return str(entry.get("text") or "")


class InMemoryReviewStore:
    """Offline in-memory plan & optimistic-lock commit store for ReviewWorkflow replay."""

    def __init__(self, initial_plan: dict[str, Any]) -> None:
        self._lock = Lock()
        self.plan: dict[str, Any] = deepcopy(initial_plan)
        self.commits: list[dict[str, Any]] = []

    def load_plan(self, plan_id: str) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        with self._lock:
            if self.plan.get("plan_id") != plan_id:
                return None, {"message": "Plan not found"}
            return deepcopy(self.plan), None

    def commit(
        self,
        key: Any,
        action: str,
        payload: dict[str, Any],
        updated: dict[str, Any],
        response: dict[str, Any],
        *,
        budget_only: bool = False,
        intent: Any = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        with self._lock:
            current_version = fingerprint(self.plan)
            if current_version != key.plan_version:
                raise PlanConflict("行程已在其他页面修改，请重新读取后保存")
            saved = deepcopy(self.plan) if budget_only else deepcopy(updated)
            if budget_only:
                saved["budget"] = updated["budget"]
            self.plan = saved
            new_version = fingerprint(saved)
            receipt = {
                "commit_id": key.draft_id,
                "plan_version": new_version,
                "response": deepcopy(response),
            }
            self.commits.append(
                {
                    "commit_id": key.draft_id,
                    "action": action,
                    "payload": deepcopy(payload),
                    "plan_version": new_version,
                }
            )
            return receipt, deepcopy(saved)


class FrozenRewriteInterceptor:
    """Serves recorded RewrittenPlan outputs directly for review post_rewrite cut-point replay."""

    def __init__(self, rewrites: list[dict[str, Any]]) -> None:
        self._queue: deque[dict[str, Any]] = deque(deepcopy(rewrites))

    async def handle_rewrite(
        self,
        dialogue: list[dict[str, str]],
        plan: dict[str, Any],
        budget: Any,
        live_call: Callable[[], Awaitable[Any]],
    ) -> Any:
        from agent.chat.review.rewrite import RewrittenPlan

        if not self._queue:
            raise CassetteMissError("review_rewrite", "post_rewrite", "No recorded RewrittenPlan left in cassette")
        entry = self._queue.popleft()
        payload = entry.get("rewritten_plan", entry)
        return RewrittenPlan.model_validate(payload)
