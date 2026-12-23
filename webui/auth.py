"""Shared-token authentication helpers for the WebUI API."""
from __future__ import annotations

import os
import secrets


def configured_api_token() -> str:
    return str(os.getenv("WEBUI_API_TOKEN") or "").strip()


def token_is_valid(candidate: str, expected: str) -> bool:
    return bool(expected) and secrets.compare_digest(candidate.encode("utf-8"), expected.encode("utf-8"))
