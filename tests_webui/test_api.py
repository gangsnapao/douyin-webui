"""Offline boundary tests: no real platform credentials or browser required."""
import importlib
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient


class ApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.test_token = "offline-" + str(17 * 23)
        cls.env = patch.dict(os.environ, {
            "WEBUI_DATA": cls.tmp.name,
            "WEBUI_DOWNLOADS": str(Path(cls.tmp.name) / "media"),
            "WEBUI_API_TOKEN": cls.test_token,
        })
        cls.env.start()
        cls.api = importlib.import_module("webui.app")
        cls.client = TestClient(cls.api.app)
        cls.headers = {"Authorization": "Bearer " + cls.test_token}

    @classmethod
    def tearDownClass(cls):
        cls.env.stop()
        cls.tmp.cleanup()

    def test_auth_health_and_files(self):
        with patch.object(self.api.engine, "engine_info", return_value={"ok": True}), patch.object(
            self.api, "_cookie_status", return_value={"valid": False}
        ):
            public = self.client.get("/api/health").json()
            self.assertNotIn("engine", public)
            private = self.client.get("/api/health", headers=self.headers).json()
            self.assertTrue(private["engine"]["ok"])
        for path in ("/api/tasks", "/api/settings", "/api/cookie", "/api/tasks/x/file?path=x"):
            self.assertEqual(self.client.get(path).status_code, 401)
        from webui.auth import token_is_valid
        self.assertFalse(token_is_valid("错误", self.test_token))

    def test_limits_and_retry_route(self):
        for value in (-1, 10001, 1.5, "2", True):
            result = self.client.post("/api/tasks", headers=self.headers, json={"number": value})
            self.assertEqual(result.status_code, 422, value)
        self.assertEqual(self.client.post("/api/tasks", headers=self.headers, json={"text": "a" * 20001}).status_code, 422)
        self.assertEqual(self.client.post("/api/tasks/missing/retry", headers=self.headers).status_code, 404)

    def test_settings_boundary_and_bool(self):
        res = self.client.put("/api/settings", headers=self.headers, json={"cover": "false"})
        self.assertFalse(res.json()["cover"])
        res = self.client.put("/api/settings", headers=self.headers, json={"download_root": "/tmp/escape"})
        self.assertEqual(res.status_code, 400)
        root = Path(self.tmp.name) / "media"
        root.mkdir(exist_ok=True)
        (root / "escape").symlink_to(Path(self.tmp.name))
        self.assertEqual(self.client.put("/api/settings", headers=self.headers, json={"download_root": str(root / "escape")}).status_code, 400)

    def test_cookie_backup_and_logout(self):
        from webui import cookie_vault
        path = Path(self.tmp.name) / "vault" / ".cookies.json"
        cookie_vault.save(path, {"sessionid": "old"})
        cookie_vault.save(path, {"sessionid": "new"})
        path.write_text("broken")
        self.assertTrue(cookie_vault.recover(path))
        self.assertEqual(cookie_vault._read(path)["sessionid"], "old")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        cookie_vault.clear(path)
        self.assertFalse(path.exists())
        self.assertFalse(cookie_vault.recover(path))

    def test_task_pagination_and_diagnostics(self):
        for index in range(3):
            self.api.task_store.tasks[f"T-page-{index}"] = {
                "id": f"T-page-{index}", "name": f"demo-{index}",
                "status": "failed" if index == 0 else "success", "created_at": f"2026-01-0{index + 1}",
            }
        page = self.client.get("/api/tasks?page=1&page_size=2&status=success", headers=self.headers)
        self.assertEqual(page.status_code, 200)
        body = page.json()
        self.assertEqual(body["total"], 2)
        self.assertEqual(body["page_size"], 2)
        self.assertEqual(len(body["tasks"]), 2)
        self.assertEqual(self.client.get("/api/tasks?status=wat", headers=self.headers).status_code, 400)
        diagnostics = self.client.get("/api/diagnostics", headers=self.headers)
        self.assertEqual(diagnostics.status_code, 200)
        self.assertIn("disk", diagnostics.json())
        capabilities = self.client.get("/api/capabilities", headers=self.headers)
        self.assertEqual(capabilities.status_code, 200)
        self.assertIn("features", capabilities.json())

    def test_subscription_history_contract(self):
        self.api.subscription_store.subscriptions["S-test"] = {
            "id": "S-test", "nickname": "offline", "enabled": True,
        }
        for task_id, created_at in (("T-sub-old", "2026-01-01T00:00:00Z"), ("T-sub-new", "2026-01-03T00:00:00Z")):
            self.api.task_store.tasks[task_id] = {
                "id": task_id, "subscription_id": "S-test", "status": "failed",
                "created_at": created_at, "counts": {"failed": 1},
                "error": "offline", "checkpoint": {"status": "failed"},
            }
        response = self.client.get("/api/subscriptions/S-test/tasks", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual([row["id"] for row in response.json()["tasks"]], ["T-sub-new", "T-sub-old"])

    def test_batch_delete_returns_per_id_results(self):
        self.api.task_store.tasks["T-batch"] = {"id": "T-batch", "status": "success"}
        response = self.client.post(
            "/api/tasks/batch", headers=self.headers,
            json={"ids": ["T-batch", "T-missing"], "action": "delete"},
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(len(body["results"]), 1)
        self.assertEqual(body["errors"][0]["id"], "T-missing")
        self.assertIsNone(self.api.task_store.get("T-batch"))

    def test_active_history_status_and_auth_diagnostics(self):
        rows = {str(index): {"id": str(index), "status": "queued" if index == 0 else "success",
                            "created_at": str(index).zfill(3)} for index in range(125)}
        with patch.dict(self.api.task_store.tasks, rows, clear=True):
            response = self.client.get("/api/tasks?status=active", headers=self.headers).json()
            self.assertEqual([row["id"] for row in response["tasks"]], ["0"])
            self.assertEqual(response["summary"]["total"], 125)
            history = self.client.get("/api/tasks?status=history&page=5&page_size=25", headers=self.headers).json()
            self.assertEqual(history["total"], 124)
            self.assertEqual(len(history["tasks"]), 24)
        diagnostics = self.client.get("/api/diagnostics", headers=self.headers).json()
        self.assertTrue(diagnostics["authentication"]["enabled"])
        self.assertIn("disk_guard", diagnostics)
        self.assertNotIn("WEBUI_SMTP_PASSWORD", str(diagnostics))

    def test_file_list_reports_file_limit_and_skips_symlink_directories(self):
        root = self.api.settings_store.download_root() / "T-files"
        nested = root / "nested"
        nested.mkdir(parents=True, exist_ok=True)
        (root / "b.mp4").write_bytes(b"video")
        (nested / "a.mp4").write_bytes(b"video")
        outside = Path(self.tmp.name) / "outside-files"
        outside.mkdir(exist_ok=True)
        (outside / "secret.mp4").write_bytes(b"secret")
        try:
            (root / "linked").symlink_to(outside, target_is_directory=True)
        except OSError:
            self.skipTest("directory symlinks are unavailable")
        self.api.task_store.tasks["T-files"] = {"id": "T-files", "folder": str(root)}
        with patch.object(self.api, "MAX_FILE_LIST_FILES", 1):
            response = self.client.get("/api/tasks/T-files/files", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body["truncated"])
        self.assertEqual(body["truncated_reason"], "file_limit")
        self.assertEqual(len(body["files"]), 1)
        self.assertNotIn("secret.mp4", str(body["files"]))

    def test_file_list_reports_scan_limit(self):
        root = self.api.settings_store.download_root() / "T-scan-limit"
        root.mkdir(parents=True, exist_ok=True)
        (root / "one.mp4").write_bytes(b"video")
        self.api.task_store.tasks["T-scan-limit"] = {"id": "T-scan-limit", "folder": str(root)}
        with patch.object(self.api, "MAX_FILE_LIST_ENTRIES", 1):
            response = self.client.get("/api/tasks/T-scan-limit/files", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body["truncated"])
        self.assertEqual(body["truncated_reason"], "scan_limit")


if __name__ == "__main__":
    unittest.main()
