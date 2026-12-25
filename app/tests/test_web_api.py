"""真实临时素材验证 WebView 业务边界，不触碰真实 AppData。"""
import datetime as dt
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from app.web_api import JSBridge, WebAPI


class WebAPITests(unittest.TestCase):
    def test_install_uses_current_executable_not_remote_ascii_asset_name(self):
        target = self.root / "素材id命名工具.exe"
        downloaded = target.with_name(target.name + ".new")
        self.api.update = {"available": True, "asset_url": "https://example.com/material-id-renamer.exe"}
        self.api.window = Mock()
        with patch("app.web_api.sys.executable", str(target)), patch(
                "app.updater.download_update", return_value=downloaded) as download, patch(
                "app.updater.install_update") as install:
            self.api._install()
        download.assert_called_once_with(self.api.update, target, self.api._progress)
        install.assert_called_once_with(downloaded, target, os.getpid())
        self.api.window.destroy.assert_called_once_with()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="web-api-")
        self.root = Path(self.temp.name)
        self.env = patch.dict(os.environ, {
            "VIDEO_ID_DATA_DIR": str(self.root / "state"),
            "VIDEO_ID_CONFIG_PATH": str(self.root / "state" / "config.json"),
            "VIDEO_ID_HISTORY_PATH": str(self.root / "state" / "history.json"),
        })
        self.env.start()
        self.api = WebAPI()
        self.api._queue.join()
        self.raw_call = self.api.call
        self.api.call = self.call_and_wait
        self.source = self.root / "AB123456.mp4"
        self.source.write_bytes(b"true-video-fixture")

    def tearDown(self):
        self.api._queue.join()
        self.env.stop()
        self.temp.cleanup()

    def call_and_wait(self, action, payload=None):
        response = self.raw_call(action, payload)
        if not response.get("job_id"):
            return response
        job_id = response["job_id"]
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            response = self.raw_call("get_job_status", {"job_id": job_id})
            job = response["job"]
            if job["status"] in ("completed", "failed"):
                result = job["result"] or {}
                return dict(ok=job["status"] == "completed", state=self.raw_call("state")["state"],
                            message=job["error"] or result.get("message", ""),
                            details=result.get("details", ""),
                            **{k: v for k, v in result.items() if k not in ("message", "details")})
            time.sleep(.005)
        self.fail("后台任务未按期完成")

    def test_clean_start_ignores_saved_directory(self):
        self.api.call("settings", {"output_dir": str(self.root)})
        other = WebAPI()
        other._queue.join()
        self.assertEqual(other.rows, [])
        self.assertEqual(other.settings["output_dir"], "")
        self.assertEqual(other.settings["date"], dt.date.today().isoformat())

    def test_import_duplicate_and_missing_sku(self):
        result = self.api.call("import", {"text": str(self.source)})
        self.assertTrue(result["ok"])
        self.api.call("import", {"text": str(self.source)})
        self.assertEqual(len(self.api.rows), 1)
        self.assertEqual(result["state"]["rows"][0]["status"], "ready")
        raw = self.root / "IMG_001.mp4"
        raw.write_bytes(b"x")
        result = self.api.call("import", {"text": str(raw)})
        self.assertEqual(result["state"]["rows"][1]["error"], "缺款号·待补")

    def test_output_edit_and_same_path_auto_import(self):
        self.api.call("settings", {"output_dir": '"' + str(self.root) + '"'})
        self.assertFalse(self.api.settings["same_as_input"])
        result = self.api.call("settings", {"same_as_input": True})
        self.assertTrue(result["ok"])
        self.assertEqual(len(self.api.rows), 1)
        self.assertEqual(result["state"]["quick_path"], str(self.root))
        self.api.call("clear")
        self.api.call("output_enter")
        self.assertEqual(len(self.api.rows), 1)

    def test_row_selection_batch_and_validation(self):
        self.api.call("import", {"text": str(self.source)})
        key = self.api.call("state")["state"]["rows"][0]["id"]
        self.api.call("row", {"id": key, "sku": "ZZ99", "method": "H"})
        self.api.call("select", {"mode": "none"})
        self.assertFalse(self.api.rows[0].selected)
        self.api.call("select", {"mode": "invert"})
        self.api.call("batch", {"method": "S", "sku": "CC88"})
        self.assertEqual((self.api.rows[0].method, self.api.rows[0].sku), ("S", "CC88"))
        result = self.api.call("settings", {"date": "bad"})
        self.assertTrue(result["ok"])
        self.assertTrue(result["state"]["rows"][0]["error"])
        self.assertFalse(self.api.call("execute")["ok"])

    def test_execute_copy_undo_and_ledger(self):
        self.api.call("import", {"text": str(self.source)})
        self.api.call("settings", {"output_dir": str(self.root / "out")})
        # 精确验证同一执行函数，避免测试依赖线程调度。
        result = self.api.call("execute")
        self.assertTrue(result["ok"], result)
        self.assertTrue(self.source.exists())
        self.assertEqual(result["state"]["ledger_count"], 1)
        self.assertTrue(self.api.rows[0].locked)
        target = self.api.rows[0].source
        self.assertTrue(target.exists())
        with patch("app.web_api.set_clipboard") as clipboard:
            self.assertTrue(self.api.call("copy_ledger")["ok"])
            self.assertEqual(len(clipboard.call_args.args[0].splitlines()[0].split("\t")), 16)
        with patch.object(self.api, "_dialog", return_value=(str(self.root / "ledger.csv"),)):
            self.assertTrue(self.api.call("export")["ok"])
        self.assertTrue((self.root / "ledger.csv").read_bytes().startswith(b"\xef\xbb\xbf"))
        self.assertTrue(self.api.call("undo")["ok"])
        self.assertFalse(target.exists())
        self.assertTrue(self.source.exists())
        self.assertFalse(self.api.rows[0].locked)
        self.assertEqual(self.api.call("state")["state"]["ledger_count"], 0)

    def test_busy_blocks_mutation(self):
        self.api.busy = True
        self.assertFalse(self.api.call("clear")["ok"])
        self.assertTrue(self.api.call("state")["ok"])

    def test_js_bridge_does_not_expose_native_window(self):
        bridge = JSBridge(self.api)
        self.assertEqual([name for name in dir(bridge) if not name.startswith("_")], ["call"])
        self.assertTrue(bridge.call("state")["ok"])

    def test_native_dialog_and_open_output(self):
        self.api.settings["output_dir"] = str(self.root)
        self.api.settings["same_as_input"] = False
        with patch("app.web_api.os.startfile") as opened:
            self.assertTrue(self.api.call("open_output")["ok"])
            opened.assert_called_once_with(str(self.root))
        with patch.object(self.api, "_dialog", return_value=(str(self.root),)):
            self.api.call("choose_output")
        self.assertFalse(self.api.settings["same_as_input"])

    def test_nested_source_conflict_is_atomic(self):
        folder = self.root / "set"
        folder.mkdir()
        child = folder / "a.jpg"
        child.write_bytes(b"image")
        self.api.call("settings", {"material": "P"})
        self.api.call("import", {"text": str(folder)})
        self.assertFalse(self.api.call("import", {"text": str(child)})["ok"])
        self.assertEqual(len(self.api.rows), 1)

    def test_invalid_repo_not_persisted_and_missing_row_explained(self):
        self.assertFalse(self.api.call("check_update", {"repo": "bad format"})["ok"])
        self.assertEqual(self.api.github_repo, "ggggoq/material-id-renamer")
        self.assertIn("路径已变化", self.api.call("row", {"id": "stale", "sku": "AA11"})["message"])

    def test_cold_start_checks_default_repo_and_allows_override(self):
        self.assertEqual(self.api.call("state")["state"]["github_repo"],
                         "ggggoq/material-id-renamer")
        with patch("app.updater.check_update", return_value={"available": False}) as check:
            self.assertTrue(self.api.call("check_update")["ok"])
            check.assert_called_once_with("ggggoq/material-id-renamer")
        with patch("app.updater.check_update", return_value={"available": False}) as check:
            self.assertTrue(self.api.call("check_update", {"repo": "example/custom"})["ok"])
            check.assert_called_once_with("example/custom")

    def test_empty_config_repo_uses_default(self):
        from app.web_api import WebAPI
        with patch("app.web_api.load_config", return_value={"github_repo": ""}):
            other = WebAPI()
            other._queue.join()
            self.assertEqual(other.github_repo, "ggggoq/material-id-renamer")

    def test_same_input_opens_input_not_old_output(self):
        self.api.call("import", {"text": str(self.source)})
        self.api.settings["output_dir"] = str(self.root / "old")
        with patch("app.web_api.os.startfile") as opened:
            self.assertTrue(self.api.call("open_output")["ok"])
            opened.assert_called_once_with(str(self.root))


if __name__ == "__main__":
    unittest.main()
