"""Cassette schema, canonical request hashing, sanitization, and typed error codecs."""

from __future__ import annotations

import json
import re
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from typing import Any

import httpx

from service.integrations.travel_amap import AmapHttpError, AmapRequestError, cache_key as amap_cache_key
from service.utils.jsonl_log import to_jsonable
from service.utils.model_client import StructuredOutputError
from service.utils.runtime_log import redact

CASSETTE_SCHEMA_VERSION = 1

_CREDENTIAL_PATTERNS = (
    re.compile(r"Bearer\s+(?!\[REDACTED\])[A-Za-z0-9._\-]{12,}", re.I),
    re.compile(r"([?&]key=)(?!\[REDACTED\])[A-Za-z0-9]{16,}", re.I),
)


class CassetteMissError(LookupError):
    """Raised in strict replay mode when no recorded interaction matches an outbound call."""

    def __init__(self, kind: str, key: str, message: str = "", *, details: dict[str, Any] | None = None) -> None:
        self.kind = kind
        self.key = key
        self.details = details or {}
        super().__init__(message or f"Cassette miss for {kind} ({key})")


def canonical_json(value: Any) -> str:
    return json.dumps(to_jsonable(value), ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def llm_request_key(
    *,
    stage: str | None,
    role: str | None,
    messages: list[Any],
    tools: list[Any],
    format: Any,
    tool_choice: Any,
) -> str:
    payload = {
        "stage": stage or "",
        "role": role or "",
        "messages": messages,
        "tools": tools,
        "format": format,
        "tool_choice": tool_choice,
    }
    return sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def amap_request_key(path: str, params: dict[str, Any], *, image: bool = False) -> str:
    base = amap_cache_key(path, params)
    return f"{base}:img" if image else base


def ocr_request_key(image_bytes: bytes) -> str:
    return sha256(image_bytes).hexdigest()


def serialize_error(exc: BaseException) -> dict[str, Any]:
    if isinstance(exc, AmapRequestError):
        return {"type": "AmapRequestError", "code": exc.code, "info": exc.info, "message": str(exc)}
    if isinstance(exc, AmapHttpError):
        return {
            "type": "AmapHttpError",
            "status": exc.status,
            "retry_after": exc.retry_after,
            "message": str(exc),
        }
    if isinstance(exc, StructuredOutputError):
        return {
            "type": "StructuredOutputError",
            "code": exc.code,
            "message": str(exc),
            "content": exc.content,
            "path": exc.path,
        }
    if isinstance(exc, httpx.TimeoutException):
        return {"type": "TimeoutException", "message": str(exc)}
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code if exc.response is not None else 500
        retry_after = exc.response.headers.get("Retry-After") if exc.response is not None else None
        body = ""
        if exc.response is not None:
            try:
                body = exc.response.text[:2000]
            except Exception:
                body = ""
        return {
            "type": "HTTPStatusError",
            "status": status,
            "retry_after": retry_after,
            "body": body,
            "message": str(exc),
        }
    if isinstance(exc, TimeoutError):
        return {"type": "TimeoutError", "message": str(exc)}
    if isinstance(exc, ConnectionError):
        return {"type": "ConnectionError", "message": str(exc)}
    if isinstance(exc, ValueError):
        return {"type": "ValueError", "message": str(exc)}
    return {"type": type(exc).__name__, "message": str(exc)}


def deserialize_error(err: dict[str, Any]) -> Exception:
    kind = str(err.get("type") or "RuntimeError")
    message = str(err.get("message") or kind)
    if kind == "AmapRequestError":
        return AmapRequestError(err.get("code", "10000"), err.get("info", message))
    if kind == "AmapHttpError":
        retry_after = err.get("retry_after")
        return AmapHttpError(int(err.get("status", 500)), str(int(retry_after)) if retry_after is not None else None)
    if kind == "StructuredOutputError":
        return StructuredOutputError(
            str(err.get("code") or "invalid_model_response"),
            message,
            content=str(err.get("content") or ""),
            path=str(err.get("path") or "$"),
        )
    if kind == "TimeoutException":
        return httpx.ReadTimeout(message)
    if kind == "HTTPStatusError":
        status = int(err.get("status", 500))
        headers = {}
        if err.get("retry_after"):
            headers["Retry-After"] = str(err["retry_after"])
        request = httpx.Request("POST", "http://replay.local/chat/completions")
        response = httpx.Response(status, headers=headers, text=str(err.get("body") or message), request=request)
        return httpx.HTTPStatusError(message, request=request, response=response)
    if kind == "TimeoutError":
        return TimeoutError(message)
    if kind == "ConnectionError":
        return ConnectionError(message)
    if kind == "ValueError":
        return ValueError(message)
    return RuntimeError(message)


def _strip_raw_images(data: Any) -> Any:
    if isinstance(data, dict):
        cleaned = {}
        for key, value in data.items():
            if key == "image_base64" and isinstance(value, str) and value:
                import base64
                try:
                    raw = base64.b64decode(value, validate=True)
                    cleaned["image_sha256"] = sha256(raw).hexdigest()
                    cleaned["image_byte_len"] = len(raw)
                except Exception:
                    cleaned["image_sha256"] = sha256(value.encode("utf-8")).hexdigest()
                continue
            cleaned[key] = _strip_raw_images(value)
        return cleaned
    if isinstance(data, list):
        return [_strip_raw_images(item) for item in data]
    return data


def sanitize_cassette(cassette: dict[str, Any]) -> dict[str, Any]:
    """Redact credentials, drop raw image payloads, and verify no secrets remain."""
    cleaned = redact(to_jsonable(_strip_raw_images(deepcopy(cassette))))
    serialized = json.dumps(cleaned, ensure_ascii=False)
    for pattern in _CREDENTIAL_PATTERNS:
        if pattern.search(serialized):
            raise ValueError("Cassette contains unredacted credential material")
    return cleaned


def validate_cassette(cassette: Any) -> dict[str, Any]:
    if not isinstance(cassette, dict):
        raise ValueError("Cassette root must be a JSON object")
    if cassette.get("schema_version") != CASSETTE_SCHEMA_VERSION:
        raise ValueError(f"Unsupported cassette schema_version: {cassette.get('schema_version')!r}")
    for field in ("case_id", "workflow", "input", "interactions"):
        if field not in cassette:
            raise ValueError(f"Cassette missing required field: {field}")
    if cassette["workflow"] not in {"planning", "review"}:
        raise ValueError(f"Unsupported cassette workflow: {cassette['workflow']!r}")
    interactions = cassette["interactions"]
    if not isinstance(interactions, dict):
        raise ValueError("Cassette interactions must be an object")
    for bucket in ("llm", "amap", "ocr", "xhs"):
        entries = interactions.get(bucket, [])
        if not isinstance(entries, list):
            raise ValueError(f"Cassette interactions.{bucket} must be a list")
    return cassette


def load_cassette(path: str | Path) -> dict[str, Any]:
    file_path = Path(path)
    data = json.loads(file_path.read_text(encoding="utf-8"))
    return validate_cassette(data)


def save_cassette(cassette: dict[str, Any], path: str | Path) -> Path:
    validated = validate_cassette(sanitize_cassette(cassette))
    file_path = Path(path)
    file_path.parent.mkdir(parents=True, exist_ok=True)
    file_path.write_text(json.dumps(validated, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return file_path


def discover_cassettes(
    root: str | Path,
    *,
    suite: str | None = None,
    case_ids: list[str] | None = None,
    tags: list[str] | None = None,
) -> list[Path]:
    base = Path(root)
    if suite and suite != "all":
        candidate = base / suite
        search_root = candidate if candidate.is_dir() else base
    else:
        search_root = base
    if not search_root.exists():
        return []
    wanted_ids = set(case_ids or ())
    wanted_tags = set(tags or ())
    matched: list[Path] = []
    for file_path in sorted(search_root.rglob("*.json")):
        try:
            data = load_cassette(file_path)
        except Exception:
            continue
        if suite and suite != "all" and data.get("workflow") != suite:
            continue
        if wanted_ids and data.get("case_id") not in wanted_ids:
            continue
        if wanted_tags:
            case_tags = set((data.get("metadata") or {}).get("tags") or ())
            if not wanted_tags.issubset(case_tags):
                continue
        matched.append(file_path)
    return matched
