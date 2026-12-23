"""任务记录存储（data/tasks.json）。

任务量很小，整表 JSON 原子落盘即可；日志保留最近若干行随任务一起持久化，
重启后仍能在任务卡片里看到上次执行到哪一步。
"""
from __future__ import annotations

import os
import shutil
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import json

from .redaction import redact_text

LOG_LIMIT = 400


def _atomic_backup(source: Path, destination: Path) -> None:
    """Copy a valid JSON file to ``.bak`` through a synced private temp file."""
    tmp = destination.with_name(f".{destination.name}.{os.getpid()}.tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as out, open(source, "rb") as src:
            shutil.copyfileobj(src, out)
            out.flush()
            os.fsync(out.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, destination)
        os.chmod(destination, 0o600)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def append_log(task: Dict[str, Any], line: str, limit: int = LOG_LIMIT) -> None:
    stamp = datetime.now().strftime("%H:%M:%S")
    log = task.setdefault("log", [])
    log.append(f"[{stamp}] {redact_text(line)}")
    if len(log) > limit:
        del log[: len(log) - limit]


class TaskStore:
    def __init__(self, data_dir: Path):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.data_dir / "tasks.json"
        self.backup_path = self.data_dir / "tasks.json.bak"
        self._lock = threading.RLock()
        self.tasks: Dict[str, Dict[str, Any]] = {}
        self.load_warning: Optional[str] = None
        self._preserve_backup_once = False
        self.load()
        for private_path in (self.path, self.backup_path):
            try:
                if private_path.exists():
                    os.chmod(private_path, 0o600)
            except OSError:
                pass

    # ---------- 持久化 ----------
    def load(self) -> None:
        if not self.path.exists():
            return
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if not isinstance(raw, dict):
                raise ValueError("当前文件根节点不是对象")
            raw = raw or {}
        except (OSError, ValueError) as exc:
            # 保留损坏文件，优先从最近一次成功保存的备份恢复。不要静默丢失
            # 任务记录；load_warning 由 API 层按需展示给用户。
            corrupt_path = self.path.with_name(
                f"{self.path.name}.corrupt-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}"
            )
            try:
                shutil.copy2(self.path, corrupt_path)
            except OSError:
                corrupt_path = None
            try:
                with open(self.backup_path, "r", encoding="utf-8") as f:
                    raw = json.load(f) or {}
                if not isinstance(raw, dict):
                    raise ValueError("备份根节点不是对象")
                self.load_warning = (
                    f"任务记录文件损坏，已从备份恢复：{exc}"
                    + (f"；损坏文件已保留为 {corrupt_path.name}" if corrupt_path else "")
                )
                self._preserve_backup_once = True
            except (OSError, ValueError) as backup_exc:
                self.load_warning = f"任务记录文件损坏且备份不可用：{exc}；{backup_exc}"
                # Never rotate this corrupt file into .bak on the first save.
                # The original remains available under the timestamped copy
                # above, while the next valid JSON becomes the main file.
                self._preserve_backup_once = True
                return
        if isinstance(raw, dict):
            for task_id, task in raw.items():
                if isinstance(task, dict):
                    self.tasks[str(task_id)] = task

    def save(self) -> None:
        with self._lock:
            tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self.tasks, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp, 0o600)
            # 当前文件有效时才轮换备份。恢复流程的第一次保存必须保留有效
            # 的 .bak，避免把损坏的 tasks.json 覆盖掉唯一可恢复副本。
            if self.path.exists() and not self._preserve_backup_once:
                _atomic_backup(self.path, self.backup_path)
            os.replace(tmp, self.path)
            os.chmod(self.path, 0o600)
            self._preserve_backup_once = False

    # ---------- 读写 ----------
    def add(self, task: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            task_id = str(task["id"])
            if task_id in self.tasks:
                raise ValueError(f"任务 ID 已存在：{task_id}")
            task["id"] = task_id
            self.tasks[task_id] = task
            self.save()
            return task

    def get(self, task_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            return self.tasks.get(task_id)

    def all(self) -> List[Dict[str, Any]]:
        with self._lock:
            items = list(self.tasks.values())
        items.sort(key=lambda t: t.get("created_at") or "", reverse=True)
        return items

    def page(
        self,
        *,
        page: int = 1,
        page_size: int = 50,
        status: Optional[str] = None,
        query: str = "",
    ) -> Dict[str, Any]:
        """Return a bounded, newest-first page without exposing the whole table."""
        page = max(1, int(page or 1))
        page_size = max(1, min(200, int(page_size or 50)))
        needle = str(query or "").strip().lower()
        allowed = {"active", "history", "queued", "running", "success", "partial", "failed", "cancelled", "interrupted"}
        status = str(status).strip().lower() if status else None
        if status and status not in allowed:
            raise ValueError("无效的任务状态")
        items = self.all()
        filtered = []
        for task in items:
            task_status = task.get("status")
            if status == "active" and task_status not in ("queued", "running"):
                continue
            if status == "history" and task_status in ("queued", "running"):
                continue
            if status and status not in ("active", "history") and task_status != status:
                continue
            if needle:
                haystack = " ".join(
                    str(task.get(key) or "") for key in ("id", "name", "error", "subscription_id")
                ).lower()
                if needle not in haystack:
                    continue
            filtered.append(task)
        start = (page - 1) * page_size
        return {
            "tasks": filtered[start : start + page_size],
            "page": page,
            "page_size": page_size,
            "total": len(filtered),
            "pages": (len(filtered) + page_size - 1) // page_size,
            "has_next": start + page_size < len(filtered),
        }

    def remove(self, task_id: str) -> bool:
        with self._lock:
            existed = self.tasks.pop(task_id, None) is not None
            if existed:
                self.save()
            return existed

    def touch(self) -> None:
        self.save()

    # ---------- 启动恢复 ----------
    def mark_interrupted(self) -> int:
        """服务重启后，把上次遗留的排队/执行中任务标记为中断。"""
        changed = 0
        with self._lock:
            for task in self.tasks.values():
                if task.get("status") in ("queued", "running"):
                    task["status"] = "interrupted"
                    task["interrupted"] = True
                    task["error"] = "服务重启导致任务中断（进程退出前未完成），可重新提交"
                    task["incomplete_reason"] = "服务重启导致任务中断"
                    task["finished_at"] = now_iso()
                    task["checkpoint"] = {
                        "status": "interrupted",
                        "updated_at": now_iso(),
                        "reason": "服务重启",
                    }
                    append_log(task, "服务重启，任务中断")
                    changed += 1
            if changed:
                self.save()
        return changed
