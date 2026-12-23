"""Regression tests for Web UI persistence, retry and cleanup hardening."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from webui.manager import TaskManager
from webui.redaction import redact_text
from webui.subscription_store import SubscriptionStore
from webui.task_store import TaskStore


class RecoveryTests(unittest.TestCase):
    def test_log_redaction_keeps_media_id(self) -> None:
        sentinel = "sentinel-" + str(19 * 37)
        text = (
            "Authorization: Bearer " + sentinel + "\nCookie: sessionid=" + sentinel + "; uid=" + sentinel + "\n"
            "https://www.douyin.com/video/123456789012345?token=" + sentinel + "&modal_id=77 "
            "http://proxy-user:" + sentinel + "@127.0.0.1:8080"
        )
        redacted = redact_text(text)
        self.assertNotIn(sentinel, redacted)
        self.assertIn("/video/123456789012345", redacted)
        self.assertIn("?token=[REDACTED]", redacted)
        self.assertIn("[REDACTED]@127.0.0.1", redacted)

    def test_corrupt_task_file_without_backup_is_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "tasks.json").write_text("{broken", encoding="utf-8")
            store = TaskStore(root)
            store.touch()
            self.assertEqual(json.loads((root / "tasks.json").read_text()), {})
            self.assertFalse((root / "tasks.json.bak").exists())
            self.assertTrue(list(root.glob("tasks.json.corrupt-*")))
            self.assertEqual((root / "tasks.json").stat().st_mode & 0o777, 0o600)

    def test_corrupt_subscription_file_without_backup_is_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "subscriptions.json").write_text("{broken", encoding="utf-8")
            store = SubscriptionStore(root)
            store.save()
            self.assertEqual(json.loads((root / "subscriptions.json").read_text()), {})
            self.assertFalse((root / "subscriptions.json.bak").exists())
            self.assertTrue(list(root.glob("subscriptions.json.corrupt-*")))
            self.assertEqual((root / "subscriptions.json").stat().st_mode & 0o777, 0o600)

    def test_retry_drops_folder_hint_and_rejects_shared_delete(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data = root / "data"
            data.mkdir()
            old_folder = data / "old"
            old_folder.mkdir()
            store = TaskStore(root / "store")
            store.tasks["T-old"] = {
                "id": "T-old",
                "status": "failed",
                "folder": str(old_folder),
                "payload": {"urls": ["https://example.test"], "modes": ["post"], "_folder": str(old_folder)},
            }
            manager = TaskManager(store, SimpleNamespace(download_root=lambda: data))
            submitted = []
            manager.submit = lambda payload: submitted.append(payload) or payload  # type: ignore[method-assign]
            manager.retry("T-old", reuse_folder=False)
            self.assertNotIn("_folder", submitted[-1])

            child = old_folder / "author"
            child.mkdir()
            store.tasks["T-other"] = {"id": "T-other", "status": "success", "folder": str(child), "output_dirs": []}
            self.assertFalse(manager._delete_task_files(store.tasks["T-old"]))
            self.assertTrue(old_folder.exists())

    def test_subscription_failure_streak_sets_alert(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = TaskStore(Path(directory) / "tasks")
            from webui.subscription_store import SubscriptionStore
            subscriptions = SubscriptionStore(Path(directory) / "subs")
            subscriptions.add({"id": "S1", "interval_minutes": 60, "failure_streak": 2})
            manager = TaskManager(store, SimpleNamespace(download_root=lambda: Path(directory)), subscriptions)
            manager._sync_subscription_result({
                "subscription_id": "S1", "status": "failed", "error": "offline",
                "counts": {"failed": 1},
            })
            item = subscriptions.get("S1")
            self.assertEqual(item["failure_streak"], 3)
            self.assertEqual(item["alert"], "连续失败 3 次")


if __name__ == "__main__":
    unittest.main()
