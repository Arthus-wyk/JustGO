"""Langfuse SDK integration; no business module imports the SDK."""
import json
import math
import os
import re
from threading import Lock
from langfuse import Langfuse
from langfuse.types import MaskOtelSpansResult, OtelSpanPatch
from observability.sanitization import configured_secrets, sanitize
from service.config import get_env_or_dotenv

_SAFE_METADATA = {"task_id", "plan_id", "worker_id", "attempt", "checkpoint_id", "fencing_token",
                  "status", "stage", "route", "error_code", "validation", "permission", "retry_count", "failover",
                  "task_duration_ms", "recovery_duration_ms", "role"}
_SAFE_ATTRIBUTES = {"langfuse.observation.type", "langfuse.observation.level",
                    "langfuse.observation.completion_start_time"}
_NUMERIC_ATTRIBUTES = {"langfuse.observation.usage_details", "langfuse.observation.cost_details"}
_METADATA_PREFIX = "langfuse.observation.metadata."
_CONTENT_OMITTED = "[CONTENT OMITTED]"
_ENV_LOCK = Lock()


def _create_langfuse_client(**kwargs):
    """在禁用自动媒体上传的前提下初始化 Langfuse 客户端。"""
    # Langfuse 4.18 的 MediaManager 默认开启自动上传，且早于 mask_otel_spans 执行；
    # 若不禁用，data:<mime>;base64,...（如高德静态地图）会绕过正文关闭开关与脱敏直接上传。
    with _ENV_LOCK:
        previous = os.environ.get("LANGFUSE_MEDIA_UPLOAD_ENABLED")
        os.environ["LANGFUSE_MEDIA_UPLOAD_ENABLED"] = "false"
        try:
            client = Langfuse(**kwargs)
        finally:
            if previous is None:
                os.environ.pop("LANGFUSE_MEDIA_UPLOAD_ENABLED", None)
            else:
                os.environ["LANGFUSE_MEDIA_UPLOAD_ENABLED"] = previous

    # 防止同进程内已存在同 public_key 的单例资源管理器仍保留媒体上传开关。
    resources = getattr(client, "_resources", None)
    if resources is not None:
        resources._media_upload_enabled = False
        media_manager = getattr(resources, "_media_manager", None)
        if media_manager is not None:
            media_manager._enabled = False
    return client


class _ContentGuardObservation:
    """在关闭正文采集时，阻止原始 input/output 在 update 阶段进入 Langfuse SDK。"""

    def __init__(self, inner):
        self._inner = inner

    def update(self, **kwargs):
        # 在调用 SDK 前先替换原文，避免内部媒体扫描或缓冲阶段接触敏感内容。
        filtered = dict(kwargs)
        for field in ("input", "output"):
            if field in filtered and filtered[field] is not None:
                filtered[field] = _CONTENT_OMITTED
        return self._inner.update(**filtered)


class _ContentGuardManager:
    """包装 Observation 上下文管理器，为进入后的对象挂载前置正文拦截。"""

    def __init__(self, inner):
        self._inner = inner

    def __enter__(self):
        return _ContentGuardObservation(self._inner.__enter__())

    def __exit__(self, exc_type, exc, tb):
        return self._inner.__exit__(exc_type, exc, tb)


def _encode_capped(value, max_length):
    serialized = json.dumps(value, ensure_ascii=False, default=str)
    if len(serialized) <= max_length:
        return serialized
    low, high = 0, min(len(serialized), max_length)
    while low < high:
        middle = (low + high + 1) // 2
        if len(json.dumps(serialized[:middle], ensure_ascii=False)) <= max_length:
            low = middle
        else:
            high = middle - 1
    return json.dumps(serialized[:low], ensure_ascii=False)


def mask_exported_spans(params, *, capture_content: bool, max_length: int, secret_values=()):
    """Filter final SDK and callback attributes before any export takes place."""
    patches = {}
    for identifier, span_data in params.spans.items():
        values, deleted = {}, []
        for key, value in span_data.attributes.items():
            if key in _SAFE_ATTRIBUTES:
                continue
            if key in _NUMERIC_ATTRIBUTES:
                try:
                    entries = json.loads(value)
                    safe = {name: number for name, number in entries.items()
                            if isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", name)
                            and not any(secret in name for secret in secret_values)
                            and type(number) in (int, float) and math.isfinite(number)}
                    values[key] = json.dumps(safe)
                except (AttributeError, TypeError, ValueError, OverflowError):
                    deleted.append(key)
                continue
            if key == "langfuse.observation.model.name":
                values[key] = sanitize(value, capture_content=True, max_length=max_length, secret_values=secret_values)
                continue
            # 仅放行白名单内的顶层元数据键，避免按末段后缀匹配时误放行任意嵌套字段（如 metadata.xxx.status）。
            if key.startswith(_METADATA_PREFIX) and key.removeprefix(_METADATA_PREFIX) in _SAFE_METADATA:
                values[key] = sanitize(value, capture_content=True, max_length=max_length, secret_values=secret_values)
            elif key in {"langfuse.observation.input", "langfuse.observation.output",
                         "langfuse.trace.input", "langfuse.trace.output"}:
                if not capture_content:
                    values[key] = _encode_capped(_CONTENT_OMITTED, max_length)
                    continue
                try:
                    decoded = json.loads(value)
                except (TypeError, ValueError):
                    decoded = value
                values[key] = _encode_capped(sanitize(decoded, capture_content=True, max_length=max_length,
                                                      secret_values=secret_values), max_length)
            else:
                deleted.append(key)
        patches[identifier] = OtelSpanPatch(set_attributes=values, delete_attributes=deleted)
    return MaskOtelSpansResult(span_patches=patches)


class LangfuseBackend:
    # 兼容测试中通过 __new__ 构造实例的场景，默认仍关闭正文采集。
    capture_content: bool = False

    def __init__(self, *, public_key=None, secret_key=None, base_url=None,
                 capture_content=None, max_length=None, secret_values=None, **client_kwargs):
        if capture_content is None:
            self.capture_content = get_env_or_dotenv("OBSERVABILITY_CAPTURE_CONTENT", "false").lower() in {"1", "true", "yes"}
        else:
            self.capture_content = bool(capture_content)
        raw_max_length = get_env_or_dotenv("OBSERVABILITY_MAX_LENGTH", "2000") if max_length is None else max_length
        self.max_length = max(2, int(raw_max_length))
        resolved_secrets = configured_secrets() if secret_values is None else tuple(secret_values)
        self.public_key = get_env_or_dotenv("LANGFUSE_PUBLIC_KEY") if public_key is None else public_key
        resolved_secret_key = get_env_or_dotenv("LANGFUSE_SECRET_KEY") if secret_key is None else secret_key
        resolved_base_url = get_env_or_dotenv("LANGFUSE_BASE_URL") if base_url is None else base_url
        self.client = _create_langfuse_client(
            public_key=self.public_key or None,
            secret_key=resolved_secret_key or None,
            base_url=resolved_base_url or None,
            mask_otel_spans=lambda params: mask_exported_spans(
                params, capture_content=self.capture_content, max_length=self.max_length, secret_values=resolved_secrets),
            **client_kwargs,
        )

    def start(self, name, *, kind, input, metadata, model):
        # 关闭正文采集时，在进入 SDK 前直接替换 input，并用前置拦截包装 update。
        safe_input = input if (self.capture_content or input is None) else _CONTENT_OMITTED
        manager = self.client.start_as_current_observation(name=name, as_type=kind, input=safe_input,
                                                           metadata=metadata, model=model)
        return manager if self.capture_content else _ContentGuardManager(manager)

    def flush(self):
        self.client.flush()

    def callback(self):
        from observability.langchain_callback import SafeCallbackHandler
        return SafeCallbackHandler(public_key=self.public_key or None)
