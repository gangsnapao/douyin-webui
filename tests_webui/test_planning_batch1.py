"""Offline regression tests for task visibility, disk guard and SMTP alerts."""
import asyncio
import os
import tempfile
import unittest
from collections import namedtuple
from pathlib import Path
from unittest.mock import patch

from webui.task_store import TaskStore
from webui.settings import SettingsStore
from webui.manager import TaskManager
from webui.notifications import MailAlerts


class PlanningTests(unittest.TestCase):
    def test_old_active_and_paginated_history(self):
        with tempfile.TemporaryDirectory() as directory:
            store = TaskStore(Path(directory))
            for index in range(125):
                store.tasks[str(index)] = {"id": str(index), "status": "running" if index == 0 else "success",
                                          "created_at": str(index).zfill(4), "name": "demo"}
            active = store.page(status="active")
            self.assertEqual([row["id"] for row in active["tasks"]], ["0"])
            ids = []
            for page in range(1, 6):
                result = store.page(status="history", page=page, page_size=25)
                self.assertEqual(result["total"], 124)
                ids.extend(row["id"] for row in result["tasks"])
            self.assertEqual(len(set(ids)), 124)
            manager = TaskManager(store, SettingsStore(Path(directory)))
            self.assertEqual(manager.summary(), {"total": 125, "running": 1, "queued": 0, "history": 124})

    def test_disk_guard_and_disable(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = TaskManager(TaskStore(Path(directory)), SettingsStore(Path(directory)))
            usage = namedtuple("Usage", "total used free")(100, 99, 1)
            with patch("shutil.disk_usage", return_value=usage):
                with self.assertRaisesRegex(RuntimeError, "保护阈值"):
                    manager.submit({"modes": ["post"]})
                self.assertEqual(manager.store.all(), [])
                manager.settings.update({"min_free_gb": 0})
                manager._check_disk()
            with self.assertRaises(ValueError):
                manager.settings.update({"min_free_gb": float("nan")})

    def test_mail_cooldown_tls_and_no_network(self):
        async def check():
            alerts = MailAlerts()
            # A worker marker enables enqueueing without starting a network worker.
            alerts.worker = True
            alerts.queue = asyncio.Queue(maxsize=50)
            with patch.dict(os.environ, {"WEBUI_SMTP_HOST": "smtp.example.invalid", "WEBUI_SMTP_FROM": "a@example.invalid",
                                         "WEBUI_SMTP_TO": "b@example.invalid", "WEBUI_SMTP_SECURITY": "starttls"}):
                alerts.emit("low_disk", "disk")
                alerts.emit("low_disk", "disk")
                self.assertEqual(alerts.queue.qsize(), 1)
                with patch("smtplib.SMTP") as smtp:
                    alerts._send("disk")
                    client = smtp.return_value.__enter__.return_value
                    client.starttls.assert_called_once()
                    client.send_message.assert_called_once()
        asyncio.run(check())

    def test_mail_failure_does_not_escape_worker(self):
        async def check():
            alerts = MailAlerts()
            await alerts.start()
            with patch.object(alerts, "_send", side_effect=RuntimeError("secret")):
                alerts.queue.put_nowait("test")
                await asyncio.wait_for(alerts.queue.join(), timeout=2)
                self.assertNotIn("secret", alerts.last_error)
            await alerts.close()
        asyncio.run(check())
