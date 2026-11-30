"""Prepare separate, bounded copies of data for telemetry."""
import re
import json
import os
from pathlib import Path

_SECRET_KEY = re.compile(r"(?:api.?key|secret|password|passwd|authorization|cookie|credential|token)", re.I)
_SECRET_VALUE = re.compile(r"(?i)(bearer\s+|(?:api[_-]?key|(?:access[_-]?|refresh[_-]?)?token|password|secret|authorization|cookie)[\"']?\s*[:=]\s*[\"']?)([^\s,;&\"']+)")
_SECRET_CONFIG = re.compile(r"(?:^|_)(?:api_?key|password|passwd|secret(?:_key)?|(?:access|refresh|auth)_?token|cookie|authorization|credentials?)$", re.I)
# 避免环境变量中的极短占位符（如 TEST_TOKEN=1）触发全局子串误替换，破坏模型名或普通文本。
_MIN_SECRET_VALUE_LENGTH = 6
_PRIVATE_MEMORY_KEYS = {"user_preferences", "memory_snapshot", "session_summary"}


def configured_secrets(dotenv_path: Path | None = None) -> tuple[str, ...]:
    """Collect configured secret values without exposing them in telemetry or logs."""
    values = {value for name, value in os.environ.items()
              if _SECRET_CONFIG.search(name) and len(value) >= _MIN_SECRET_VALUE_LENGTH}
    path = dotenv_path or Path(__file__).resolve().parents[1] / ".env"
    if path.is_file():
        with path.open(encoding="utf-8") as source:
            for raw_line in source:
                line = raw_line.strip()
                # 与 service/config.py 保持一致，跳过空行和 # 注释行，避免将注释示例当成真实密钥。
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, raw = line.partition("=")
                if _SECRET_CONFIG.search(key.strip()):
                    value = raw.strip()
                    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                        value = value[1:-1]
                    if len(value) >= _MIN_SECRET_VALUE_LENGTH:
                        values.add(value)
    return tuple(sorted(values, key=len, reverse=True))


def sanitize(value, *, capture_content: bool, max_length: int, secret_values=(), _depth: int = 0):
    if _depth > 20:
        return "[DEPTH LIMIT]"
    if isinstance(value, dict):
        return {_redact_secrets(str(key), secret_values): "[REDACTED]"
                if _SECRET_KEY.search(str(key)) or key in _PRIVATE_MEMORY_KEYS else
                sanitize(item, capture_content=capture_content, max_length=max_length, secret_values=secret_values, _depth=_depth + 1)
                for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [sanitize(item, capture_content=capture_content, max_length=max_length, secret_values=secret_values, _depth=_depth + 1) for item in value]
    if isinstance(value, str):
        if not capture_content:
            return "[CONTENT OMITTED]"
        if value.lstrip().startswith(("{", "[")):
            try:
                decoded = json.loads(value)
            except (ValueError, RecursionError):
                decoded = None
            if isinstance(decoded, (dict, list)):
                return json.dumps(sanitize(decoded, capture_content=True, max_length=max_length, secret_values=secret_values, _depth=_depth + 1),
                                  ensure_ascii=False)[:max_length]
        return _redact_secrets(_SECRET_VALUE.sub(r"\1[REDACTED]", value), secret_values)[:max_length]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return "[UNSUPPORTED]"


def _redact_secrets(value: str, secrets) -> str:
    for secret in secrets:
        if secret:
            value = value.replace(secret, "[REDACTED]")
    return value
