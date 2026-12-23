"""Small, conservative redaction helpers for persisted Web UI logs.

Only credential-bearing fields are changed.  URL paths and ordinary query
parameters (including Douyin media IDs) are preserved so a log remains useful
for diagnosing a failed task.
"""
from __future__ import annotations

import re
from typing import Any

_REDACTED = "[REDACTED]"

# Header style values.  Keep the field name and hide the complete value.
_AUTH_HEADER_RE = re.compile(
    r"(?i)(\b(?:authorization|proxy-authorization)\s*[:=]\s*)((?:Bearer\s+)?[^\s,;]+)"
)
_COOKIE_HEADER_RE = re.compile(
    r"(?i)(\bcookie\s*[:=]\s*)([^\r\n]*?(?:[^\s;=]+=[^\s;]+(?:;\s*[^\s;=]+=[^\s;]+)*))"
)
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[^\s,;]+")
# Credentials in proxy URLs: preserve scheme, user, host and port.
_PROXY_PASSWORD_RE = re.compile(r"(?i)(\b(?:https?|socks[45]?)://[^\s/@:]+:)([^\s/@]+)(@)")
# Query keys are deliberately narrow.  Do not replace path IDs or unrelated
# values: e.g. /video/123456789012345 remains fully visible.
_SENSITIVE_QUERY_RE = re.compile(
    r"(?i)([?&](?:[^=&#\s]*?(?:cookie|sessionid|token|access_token|refresh_token|auth_token|proxy_password|proxy_pass)[^=&#\s]*=))([^&#\s]*)"
)
_PROXY_PASSWORD_FIELD_RE = re.compile(
    r"(?i)(\bproxy(?:[_-]?password|[_-]?pass)\b\s*[:=]\s*[\"']?)([^\"'\s,}]+)"
)


def redact_text(value: Any) -> str:
    """Return *value* with common credentials removed from diagnostic text."""

    text = str(value)
    text = _AUTH_HEADER_RE.sub(rf"\1{_REDACTED}", text)
    text = _COOKIE_HEADER_RE.sub(rf"\1{_REDACTED}", text)
    text = _BEARER_RE.sub(f"Bearer {_REDACTED}", text)
    text = _PROXY_PASSWORD_RE.sub(rf"\1{_REDACTED}\3", text)
    text = _PROXY_PASSWORD_FIELD_RE.sub(rf"\1{_REDACTED}", text)
    text = _SENSITIVE_QUERY_RE.sub(rf"\1{_REDACTED}", text)
    return text


__all__ = ["redact_text"]
