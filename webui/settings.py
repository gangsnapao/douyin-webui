"""Web 控制台设置存储（data/settings.json）。

只暴露白名单配置项，避免前端把任意键值注入下载引擎配置。
"""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any, Dict, List

DEFAULT_SETTINGS: Dict[str, Any] = {
    # 任务文件夹的父目录；留空时使用 WEBUI_DOWNLOADS 环境变量或 data/downloads
    "download_root": "",
    "concurrent_tasks": 1,      # 同时执行的任务数（重启服务后生效）
    "thread": 5,                # 单任务内并发下载线程
    "retry_times": 3,
    "rate_limit": 2,            # 抖音 API 请求限速（次/秒）
    "video_quality": "highest",
    "video": True,
    "music": False,
    "cover": False,
    "avatar": False,
    "json": False,
    "subfolders_by_author": True,   # 按作者建目录：下载根目录/博主名/作品文件
    "organize_by_author": True,     # 新功能开关；兼容旧 settings.json 的平铺配置
    "author_dir": "nickname",
    "download_pinned": True,    # 同时下载主页置顶作品（“全部视频”需要）
    "proxy": "",
    "browser_fallback": True,    # 作品列表被风控时启用浏览器兔底
    "browser_max_scrolls": 3000, # 浏览器采集最大滚动轮数（万条级列表需要）
    "browser_timeout_s": 3600,   # 浏览器采集总超时（秒）
    "min_free_gb": 1.0,         # 任务入队、执行及阶段开始前的空间保护
}

_QUALITY_VALUES = {
    "original",
    "highest",
    "lowest",
    "1440p",
    "1080p",
    "720p",
    "540p",
    "480p",
    "360p",
}

_INT_RANGES = {
    "concurrent_tasks": (1, 4),
    "thread": (1, 16),
    "retry_times": (0, 10),
    "browser_max_scrolls": (20, 10000),
    "browser_timeout_s": (60, 21600),
}

_FLOAT_RANGES = {
    "min_free_gb": (0.0, 10240.0),
    "rate_limit": (0.1, 20.0),
}


def _parse_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in ("true", "1", "yes", "on"):
            return True
        if normalized in ("false", "0", "no", "off", ""):
            return False
    raise ValueError("布尔设置必须是 true/false、1/0、yes/no 或 on/off")


class SettingsStore:
    def __init__(self, data_dir: Path):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.data_dir / "settings.json"
        self._lock = threading.RLock()
        self.settings: Dict[str, Any] = dict(DEFAULT_SETTINGS)
        self._load()

    # ---------- 持久化 ----------
    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                raw = json.load(f) or {}
        except (OSError, ValueError):
            return
        for key in DEFAULT_SETTINGS:
            if key in raw:
                self.settings[key] = raw[key]
        # 旧版本只保存 subfolders_by_author；仅在新键缺失时迁移，避免默认值覆盖用户选择。
        if "organize_by_author" not in raw and "subfolders_by_author" in raw:
            try:
                self.settings["organize_by_author"] = _parse_bool(raw["subfolders_by_author"])
            except ValueError:
                pass

    def _save(self) -> None:
        tmp = self.path.with_suffix(".json.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.settings, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)

    # ---------- 读写 ----------
    def get_all(self) -> Dict[str, Any]:
        with self._lock:
            return dict(self.settings)

    def get(self, key: str, default: Any = None) -> Any:
        with self._lock:
            return self.settings.get(key, default)

    def update(self, patch: Dict[str, Any]) -> Dict[str, Any]:
        cleaned = self._validate(patch)
        with self._lock:
            self.settings.update(cleaned)
            self._save()
            return dict(self.settings)

    def _validate(self, patch: Dict[str, Any]) -> Dict[str, Any]:
        if not isinstance(patch, dict):
            raise ValueError("设置格式错误")
        cleaned: Dict[str, Any] = {}
        for key, value in patch.items():
            if key not in DEFAULT_SETTINGS:
                continue
            if key == "video_quality":
                value = str(value or "").strip().lower()
                if value not in _QUALITY_VALUES:
                    raise ValueError(f"不支持的画质：{value}")
            elif key in _INT_RANGES:
                low, high = _INT_RANGES[key]
                try:
                    value = int(value)
                except (TypeError, ValueError):
                    raise ValueError(f"{key} 必须是整数")
                value = max(low, min(high, value))
            elif key in _FLOAT_RANGES:
                low, high = _FLOAT_RANGES[key]
                try:
                    value = float(value)
                except (TypeError, ValueError):
                    raise ValueError(f"{key} 必须是数字")
                import math
                if not math.isfinite(value):
                    raise ValueError(f"{key} 必须是有限数字")
                value = max(low, min(high, value))
            elif isinstance(DEFAULT_SETTINGS[key], bool):
                value = _parse_bool(value)
            elif key == "subfolders_by_author":
                value = _parse_bool(value)
            elif key == "download_root":
                value = str(value or "").strip()
                if value:
                    self._validate_download_root(Path(value).expanduser())
            else:
                value = str(value or "").strip()
                if key == "author_dir" and value not in ("nickname", "sec_uid", "nickname_uid"):
                    value = "nickname"
            cleaned[key] = value
        return cleaned

    # ---------- 派生路径 ----------
    def allowed_download_root(self) -> Path:
        env = str(os.getenv("WEBUI_DOWNLOADS") or "").strip()
        root = Path(env).expanduser() if env else (self.data_dir / "downloads")
        return root.resolve()

    def _validate_download_root(self, candidate: Path) -> Path:
        resolved = candidate.resolve()
        allowed = self.allowed_download_root()
        try:
            resolved.relative_to(allowed)
        except ValueError:
            raise ValueError(f"download_root 必须位于允许的下载目录内：{allowed}")
        return resolved

    def download_root(self) -> Path:
        raw = str(self.get("download_root") or "").strip()
        if raw:
            try:
                root = self._validate_download_root(Path(raw).expanduser())
            except ValueError:
                # A legacy or hand-edited settings file must never widen the file boundary.
                root = self.allowed_download_root()
        else:
            root = self.allowed_download_root()
        root.mkdir(parents=True, exist_ok=True)
        return root.resolve()

    def cookie_file(self) -> Path:
        return self.data_dir / ".cookies.json"
