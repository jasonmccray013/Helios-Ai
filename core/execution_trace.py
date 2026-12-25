import re


_SECRET_KEY = re.compile(
    r"(?:api[_-]?key|access[_-]?token|refresh[_-]?token|token|password|passwd|pin|secret|credential|authorization)",
    re.IGNORECASE,
)
_BEARER = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+")
_SECRET_TEXT = re.compile(
    r"(?i)(\b(?:api[_-]?key|access[_-]?token|refresh[_-]?token|token|password|passwd|pin|secret|credential|authorization)"
    r"['\"]?\s*[:=]\s*)(?:\"[^\"]*\"|'[^']*'|[^\s,;}\]]+)"
)


def redact_secrets(value):
    if isinstance(value, dict):
        return {
            key: "[REDACTED]" if _SECRET_KEY.search(str(key)) else redact_secrets(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact_secrets(item) for item in value]
    if isinstance(value, str):
        return _SECRET_TEXT.sub(r"\1[REDACTED]", _BEARER.sub("******", value))
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return redact_secrets(str(value))


def build_step_model(event):
    started = event.get("started_at")
    ended = event.get("ended_at")
    latency = max(0, round((ended - started) * 1000)) if started is not None and ended is not None else None
    status = str(event.get("status", "RUNNING")).upper()
    if status not in {"RUNNING", "COMPLETED", "FAILED"}:
        status = "FAILED"
    return {
        "id": str(event.get("id", "")),
        "name": str(event.get("name") or "Step"),
        "status": status,
        "latency_ms": latency,
        "parameters": redact_secrets(event.get("parameters") or {}),
        "result": redact_secrets(event.get("result")),
        "error": redact_secrets(event.get("error")),
    }


def is_failure_result(result):
    if isinstance(result, dict):
        if result.get("success") is False:
            return True
        if str(result.get("status", "")).lower() in {"failed", "failure", "error"}:
            return True
        if result.get("error"):
            return True
        return any(is_failure_result(value) for value in result.values() if isinstance(value, dict))
    if isinstance(result, str):
        return result.strip().lower().startswith((
            "error", "failed", "failure", "tool execution failed:", "unknown tool:",
        )) or (" failed:" in result.lower() and result.lower().startswith("tool "))
    return False
