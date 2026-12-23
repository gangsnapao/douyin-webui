"""博主订阅持久化（data/subscriptions.json）。"""
from __future__ import annotations

import json
import os
import shutil
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional


def _atomic_backup(source: Path, destination: Path) -> None:
    """Copy a valid JSON file to ``.bak`` via fsynced mode-600 temp file."""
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


class SubscriptionStore:
    """小规模订阅表；使用原子替换避免调度过程中留下半份 JSON。"""

    def __init__(self, data_dir: Path):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.data_dir / "subscriptions.json"
        self.backup_path = self.data_dir / "subscriptions.json.bak"
        self._lock = threading.RLock()
        self.subscriptions: Dict[str, Dict[str, Any]] = {}
        self.load_warning: Optional[str] = None
        self._preserve_backup_once = False
        self.load()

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
                    f"订阅记录文件损坏，已从备份恢复：{exc}"
                    + (f"；损坏文件已保留为 {corrupt_path.name}" if corrupt_path else "")
                )
                self._preserve_backup_once = True
            except (OSError, ValueError) as backup_exc:
                self.load_warning = f"订阅记录文件损坏且备份不可用：{exc}；{backup_exc}"
                # Do not copy the corrupt main file into a new .bak during the
                # first recovery save.  The timestamped corrupt copy remains
                # available for forensics.
                self._preserve_backup_once = True
                return
        if isinstance(raw, dict):
            for key, value in raw.items():
                if isinstance(value, dict):
                    self.subscriptions[str(key)] = value

    def save(self) -> None:
        with self._lock:
            tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self.subscriptions, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp, 0o600)
            if self.path.exists() and not self._preserve_backup_once:
                _atomic_backup(self.path, self.backup_path)
            os.replace(tmp, self.path)
            os.chmod(self.path, 0o600)
            self._preserve_backup_once = False

    def all(self) -> List[Dict[str, Any]]:
        with self._lock:
            values = list(self.subscriptions.values())
        values.sort(key=lambda item: item.get("created_at") or "", reverse=True)
        return values

    def get(self, subscription_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            return self.subscriptions.get(subscription_id)

    def add(self, subscription: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            self.subscriptions[subscription["id"]] = subscription
            self.save()
            return subscription

    def update(self, subscription_id: str, patch: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        with self._lock:
            item = self.subscriptions.get(subscription_id)
            if item is None:
                return None
            item.update(patch)
            item["updated_at"] = now_iso()
            self.save()
            return item

    def remove(self, subscription_id: str) -> bool:
        with self._lock:
            existed = self.subscriptions.pop(subscription_id, None) is not None
            if existed:
                self.save()
            return existed
