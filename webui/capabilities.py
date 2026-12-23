"""Runtime capability probes for optional downloader features.

Probes are local and bounded: they inspect executables/modules only and never
open a browser or contact Douyin.  The result is diagnostic, not a promise that
an account or a particular endpoint will pass platform anti-bot gates.
"""
from __future__ import annotations

import importlib.util
import platform
import shutil
from typing import Any, Dict


def _module(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError, AttributeError):
        return False


def probe() -> Dict[str, Any]:
    chromium = shutil.which("chromium") or shutil.which("chromium-browser") or shutil.which("google-chrome")
    ffmpeg = shutil.which("ffmpeg")
    return {
        "platform": {"system": platform.system(), "release": platform.release(), "machine": platform.machine()},
        "executables": {
            "chromium": {"available": bool(chromium), "path": chromium or ""},
            "ffmpeg": {"available": bool(ffmpeg), "path": ffmpeg or ""},
        },
        "modules": {
            "playwright": _module("playwright"),
            "whisper": _module("whisper"),
            "aiohttp": _module("aiohttp"),
            "httpx": _module("httpx"),
        },
        "features": {
            "browser_collection": bool(chromium and _module("playwright")),
            "live_recording_prerequisites": bool(ffmpeg),
            "transcription_prerequisites": bool(ffmpeg and _module("whisper")),
            "api_collection": True,
        },
        "limitations": [
            "作品、点赞、收藏列表依赖 Chromium 页面采集；Argus/WAF、Cookie 和验证码仍由抖音决定。",
            "合集/音乐仍可能受到引擎 HTTP API 的 Argus 门禁影响。",
            "能力探测只检查本机依赖，不验证账号权限、网络出口或实际下载成功。",
        ],
    }
