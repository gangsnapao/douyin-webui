"""把下载过程中的进度事件写入任务记录。

实现 douyin-downloader 的 ProgressReporter 协议（core.downloader_base）：
- update_step / set_item_total / advance_item 为协议必需；
- on_item_progress / on_output_dir / on_author 为可选扩展，引擎通过 getattr 调用。
"""
from __future__ import annotations

import time
from typing import Any, Dict, Optional

from .task_store import append_log

_OUTCOME_MAP = {
    "ok": "success",
    "success": "success",
    "succeeded": "success",
    "skip": "skipped",
    "skipped": "skipped",
}


class TaskProgressReporter:
    def __init__(self, task: Dict[str, Any], store, phase_label: str):
        self.task = task
        self.store = store
        self.phase_label = phase_label
        self._last_save = 0.0

    # ---------- 内部 ----------
    def _flush(self, force: bool = False) -> None:
        now = time.monotonic()
        if force or (now - self._last_save) >= 1.0:
            self._last_save = now
            self.store.touch()

    def _progress(self) -> Dict[str, Any]:
        progress = self.task.setdefault("progress", {})
        progress.setdefault("step", "")
        progress.setdefault("detail", "")
        progress.setdefault("item_total", 0)
        progress.setdefault("item_done", 0)
        progress.setdefault("success", 0)
        progress.setdefault("failed", 0)
        progress.setdefault("skipped", 0)
        return progress

    # ---------- 协议方法 ----------
    def update_step(self, step: str, detail: str = "") -> None:
        progress = self._progress()
        progress["step"] = step or ""
        progress["detail"] = detail or ""
        if step:
            message = f"{self.phase_label} | {step}"
            if detail:
                message += f"：{detail}"
            append_log(self.task, message)
        self._flush(force=True)

    def set_item_total(self, total: int, detail: str = "") -> None:
        progress = self._progress()
        try:
            progress["item_total"] = int(total or 0)
        except (TypeError, ValueError):
            progress["item_total"] = 0
        progress["item_done"] = 0
        progress["success"] = 0
        progress["failed"] = 0
        progress["skipped"] = 0
        if detail:
            progress["detail"] = detail
        append_log(self.task, f"{self.phase_label} | 待下载 {progress['item_total']} 项")
        self._flush(force=True)

    def advance_item(self, status: str, detail: str = "", reason: str = "") -> None:
        progress = self._progress()
        bucket = _OUTCOME_MAP.get((status or "").strip().lower(), "failed")
        progress["item_done"] = int(progress.get("item_done", 0)) + 1
        progress[bucket] = int(progress.get(bucket, 0)) + 1
        label = {"success": "完成", "skipped": "跳过", "failed": "失败"}.get(bucket, bucket)
        message = f"{self.phase_label} | {label}"
        if detail:
            message += f"：{detail}"
        if reason:
            message += f"（{reason}）"
        append_log(self.task, message)
        self._flush()

    # ---------- 可选扩展 ----------
    def on_item_progress(
        self,
        aweme_id: Optional[str] = None,
        bytes_read: int = 0,
        bytes_total: int = 0,
    ) -> None:
        progress = self._progress()
        progress["aweme_id"] = aweme_id or ""
        progress["bytes_read"] = int(bytes_read or 0)
        progress["bytes_total"] = int(bytes_total or 0)
        self._flush()

    def on_output_dir(self, path: str = "") -> None:
        if not path:
            return
        dirs = self.task.setdefault("output_dirs", [])
        if path not in dirs:
            dirs.append(path)
        self._flush()

    def on_author(self, nickname: Optional[str] = None, sec_uid: Optional[str] = None) -> None:
        if not nickname and not sec_uid:
            return
        self.task["author"] = {
            "nickname": nickname or "",
            "sec_uid": sec_uid or "",
        }
        append_log(self.task, f"{self.phase_label} | 作者：{nickname or sec_uid}")
        self._flush(force=True)
