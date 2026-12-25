"""异步桥接与缓存回归；仅虚构素材及隔离临时目录。"""
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from app.controller import FileRow, Preview, Settings, clean_path, preview_rows
from app.naming import invalidate_directory_cache, scan_sequences
from app.parser import parse_paths, split_pasted_paths
from app.web_api import WebAPI
from app.parser import normalized_path
from app.storage import atomic_json
from app.naming import VideoRequest, plan_batch
from app.executor import execute_batch


class AsyncBackendTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="fictional-media-")
        self.root = Path(self.temp.name)
        self.env = patch.dict(os.environ, {
            "VIDEO_ID_DATA_DIR": str(self.root / "state"),
            "VIDEO_ID_CONFIG_PATH": str(self.root / "state" / "config.json"),
            "VIDEO_ID_HISTORY_PATH": str(self.root / "state" / "history.json"),
        })
        self.env.start()
        self.api = WebAPI()
        self.api._queue.join()
        self.source = self.root / "ZX123456.mp4"
        self.source.write_bytes(b"fictional-media")

    def tearDown(self):
        self.api._queue.join()
        self.env.stop()
        self.temp.cleanup()

    def wait(self, response):
        self.assertTrue(response["ok"], response)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            result = self.api.call("get_job_status", {"job_id": response["job_id"]})
            if result["job"]["status"] in ("completed", "failed"):
                result["state"] = self.api.call("state")["state"]
                return result
            threading.Event().wait(.005)
        self.fail("异步任务未完成")

    def submit(self, action, payload=None):
        result = self.wait(self.api.call(action, payload))
        self.assertEqual(result["job"]["status"], "completed", result)
        return result

    def mixed_execution(self):
        self.submit("clear")
        other = self.root / "YY654321.mp4"
        other.write_bytes(b"fictional-second")
        self.submit("import", {"text": f"{self.source}\n{other}"})
        self.submit("settings", {"output_dir": str(self.root / "mixed-output"),
                                 "channel": "TM", "date": "2026-01-01"})
        from app.executor import _copy_no_replace

        def one_fails(source, target):
            if source == other:
                raise OSError("fictional second-copy denied")
            return _copy_no_replace(source, target)

        with patch("app.executor._copy_no_replace", side_effect=one_fails):
            result = self.submit("execute")
        return other, result

    def test_mixed_result_kpi_conservation_and_retry_keeps_success_and_undo(self):
        other, result = self.mixed_execution()
        state = result["state"]
        summary = state["execution_summary"]
        self.assertEqual((state["pending_count"], state["completed_count"], summary["failed"], summary["skipped"]),
                         (0, 1, 1, 0))
        self.assertEqual(state["pending_count"] + state["completed_count"] +
                         summary["failed"] + summary["skipped"], summary["total"])
        self.assertEqual(self.api.call("get_job_status", {"job_id": result["job"]["job_id"]})
                         ["state"]["pending_count"], 0)
        old_batch = self.api.last_batch
        old_target = self.api.rows[0].source
        edited = self.submit("row", {"id": normalized_path(other), "sku": "YY765432"})
        self.assertEqual(edited["state"]["mode"], "preview")
        self.assertEqual(edited["state"]["execution_summary"]["failed_items"], [])
        self.assertEqual(edited["state"]["pending_count"], 1)
        self.assertEqual(edited["state"]["ledger_count"], 1)
        self.assertIs(self.api.last_batch, old_batch)
        self.assertTrue(edited["state"]["can_undo"])
        self.assertTrue(edited["state"]["rows"][0]["completed"])
        self.assertEqual(edited["state"]["rows"][1]["status"], "ready")
        self.assertIn("YY765432", edited["state"]["rows"][1]["id_text"])
        retried = self.submit("execute")
        self.assertEqual(retried["state"]["completed_count"], 2)
        self.assertEqual(retried["state"]["pending_count"], 0)
        self.assertTrue(all(row["completed"] for row in retried["state"]["rows"]))
        self.assertEqual(retried["state"]["ledger_count"], 2)
        self.assertEqual(self.api.last_batch.succeeded, 2)
        undone = self.submit("undo")
        self.assertEqual(undone["job"]["progress"]["succeeded"], 2)
        self.assertFalse(old_target.exists())
        self.assertTrue(self.source.exists())
        self.assertTrue(other.exists())
        self.assertFalse(any(row["completed"] for row in undone["state"]["rows"]))

    def test_failed_mask_reopens_for_row_batch_selection_and_settings_edits(self):
        changes = [
            ("row", {"sku": "YY765432"}),
            ("row", {"method": "S"}),
            ("row", {"selected": False}),
            ("batch", {"sku": "YY765432", "method": "H"}),
            ("select", {"mode": "none"}),
            ("settings", {"output_dir": str(self.root / "new-output")}),
            ("settings", {"channel": "SY"}),
            ("settings", {"date": "2026-04-02"}),
        ]
        for action, payload in changes:
            with self.subTest(action=action, payload=payload):
                other, _ = self.mixed_execution()
                batch = self.api.last_batch
                if action == "row":
                    payload = dict(payload, id=normalized_path(other))
                edited = self.submit(action, payload)
                state = edited["state"]
                self.assertEqual(state["mode"], "preview")
                self.assertEqual(state["execution_summary"]["failed_items"], [])
                self.assertTrue(state["rows"][0]["completed"])
                self.assertFalse(state["rows"][1]["completed"])
                self.assertIs(self.api.last_batch, batch)
                self.assertTrue(state["can_undo"])
                self.assertEqual(state["ledger_count"], sum(r.status == "success" and not r.undone
                                                            for r in self.api.ledger.records))

    def test_skipped_record_also_finishes_execution_pending(self):
        from app.executor import BatchActionRecord, BatchResult
        self.submit("import", {"text": str(self.source)})

        def skipped(plans, progress):
            plan = plans[0]
            record = BatchActionRecord(plan.source, plan.target, "copy", plan.target.stem,
                                       plan.sku, plan.channel, "2026-01-01", plan.method,
                                       status="skipped", error="fictional skipped")
            progress(1, 1, record)
            return BatchResult(records=[record])

        with patch("app.web_api.execute_batch", side_effect=skipped):
            done = self.submit("execute")
        self.assertEqual(done["state"]["pending_count"], 0)
        self.assertEqual(done["state"]["execution_summary"]["skipped"], 1)
        self.assertEqual(done["state"]["execution_summary"]["total"], 1)

    def test_edit_only_clears_affected_failure_and_standard_import_stays_visible(self):
        second, third = self.root / "YY654321.mp4", self.root / "WW765432.mp4"
        second.write_bytes(b"fictional-second")
        third.write_bytes(b"fictional-third")
        self.submit("import", {"text": f"{self.source}\n{second}\n{third}"})
        self.submit("settings", {"output_dir": str(self.root / "partial-output")})
        from app.executor import _copy_no_replace

        def two_fail(source, target):
            if source != self.source:
                raise OSError("fictional per-item denied")
            return _copy_no_replace(source, target)

        with patch("app.executor._copy_no_replace", side_effect=two_fail):
            self.submit("execute")
        edited = self.submit("row", {"id": normalized_path(second), "sku": "YY999999"})
        self.assertEqual(edited["state"]["mode"], "preview")
        self.assertEqual(edited["state"]["execution_summary"]["failed_items"],
                         [{"id": normalized_path(third), "error": "fictional per-item denied"}])
        self.assertTrue(edited["state"]["rows"][0]["completed"])
        self.submit("clear")
        standard = self.root / "ZX123456-TM-260101-VA01.mp4"
        standard.write_bytes(b"fictional-standard")
        imported = self.submit("import", {"text": str(standard)})
        self.assertTrue(imported["state"]["rows"][0]["locked"])
        self.assertFalse(imported["state"]["rows"][0]["completed"])

    def test_single_output_normalizes_duplicate_unc_and_drive_without_resolving_empty_output(self):
        paths = [r"\\fictional-host\assets\folder with spaces", r"Q:\fictional\folder with spaces"]
        for path in paths:
            with self.subTest(path=path):
                repeated = f'"{path}""{path}"'
                with patch.object(Path, "resolve", side_effect=AssertionError("空列表不应resolve输出")), \
                     patch("app.web_api.parse_paths", side_effect=AssertionError("不应导入虚构共享目录")), \
                     patch("app.naming.os.scandir", side_effect=AssertionError("空列表不应扫描输出")):
                    result = self.submit("settings", {"output_dir": repeated})
                    self.assertEqual(result["state"]["settings"]["output_dir"], path)
                    entered = self.submit("output_enter", {"text": repeated})
                    self.assertEqual(entered["state"]["quick_path"], path)
                self.assertEqual(clean_path(repeated), path)
        self.assertEqual(clean_path('  ""  '), "")

    def test_reject_multiple_outputs_before_any_io_or_model_mutation(self):
        before, quick, generation = self.api.settings.copy(), self.api.quick_path, self.api._generation
        multiple = r"\\fictional-host\assets\one" + r"Q:\fictional\two"
        with patch.object(Path, "resolve", side_effect=AssertionError("非法输入不得resolve")), \
             patch.object(Path, "stat", side_effect=AssertionError("非法输入不得stat")), \
             patch("os.scandir", side_effect=AssertionError("非法输入不得scandir")), \
             patch("app.web_api.save_config", side_effect=AssertionError("非法输入不得写配置")), \
             patch.object(self.api, "_start", side_effect=AssertionError("非法输入不得排磁盘任务")):
            for action, payload in [("settings", {"output_dir": multiple, "channel": "SY"}),
                                    ("output_enter", {"text": multiple}),
                                    ("import", {"text": multiple})]:
                response = self.api.call(action, payload)
                self.assertFalse(response["ok"])
                self.assertIn("只能填写一个路径", response["message"])
                self.assertEqual(self.api.settings, before)
                self.assertEqual(self.api.quick_path, quick)
                self.assertEqual(self.api._generation, generation)

    def test_controller_rejects_multiple_outputs_before_resolving_sources(self):
        multiple = r"\\fictional-host\assets\one" + r"Q:\fictional\two"
        settings = Settings("TM", "2026-01-01", False, multiple, "copy")
        rows = [FileRow(self.source, "ZX123456", "A")]
        with patch.object(Path, "resolve", side_effect=AssertionError("非法输出不得访问文件系统")), \
             patch.object(Path, "stat", side_effect=AssertionError("非法输出不得stat")), \
             patch("os.scandir", side_effect=AssertionError("非法输出不得scandir")):
            preview = preview_rows(rows, settings)
        self.assertIn("只能填写一个路径", preview.errors[normalized_path(self.source)])

    def test_plain_file_preview_does_not_resolve_output(self):
        output = r"\\fictional-host\assets\output"
        original_resolve = Path.resolve

        def guard(path, *args, **kwargs):
            if normalized_path(path) == normalized_path(output):
                raise AssertionError("普通文件不应resolve输出目录")
            return original_resolve(path, *args, **kwargs)

        with patch.object(Path, "resolve", guard), \
             patch("app.naming.os.scandir", side_effect=OSError("fictional offline target")):
            preview = preview_rows([FileRow(self.source, "ZX123456", "A")],
                                   Settings("TM", "2026-01-01", False, output, "copy"))
        self.assertFalse(preview.errors)
        self.assertEqual(len(preview.plans), 1)

    def test_single_line_quick_path_deduplicates_before_parser(self):
        repeated = f'"{self.source}""{self.source}"'
        result = self.submit("import", {"text": repeated})
        self.assertEqual(result["state"]["quick_path"], str(self.source))
        self.assertEqual(len(result["state"]["rows"]), 1)

    def test_import_returns_before_io_and_polling_is_memory_only(self):
        entered, release = threading.Event(), threading.Event()
        original = parse_paths

        def blocked(*args, **kwargs):
            self.assertNotEqual(threading.current_thread(), threading.main_thread())
            entered.set()
            self.assertTrue(release.wait(3))
            return original(*args, **kwargs)

        with patch("app.web_api.parse_paths", side_effect=blocked):
            response = self.api.call("start_add_paths", {"text": str(self.source)})
            try:
                self.assertIn("job_id", response)
                self.assertTrue(entered.wait(2))
                with patch("app.web_api.preview_rows", side_effect=AssertionError("轮询不得预览")), \
                     patch("os.scandir", side_effect=AssertionError("轮询不得扫盘")), \
                     patch.object(Path, "stat", side_effect=AssertionError("轮询不得读取文件")):
                    self.assertTrue(self.api.call("state")["state"]["busy"])
                    job = self.api.call("get_job_status", {"job_id": response["job_id"]})
                    self.assertEqual(job["job"]["status"], "running")
            finally:
                release.set()
            self.assertEqual(self.wait(response)["job"]["status"], "completed")

    def test_job_poll_has_no_rows_and_never_calls_full_snapshot(self):
        completed = self.submit("import", {"text": str(self.source)})
        expected = {"busy", "progress", "mode", "execution_summary", "pending_count",
                    "completed_count", "message", "details", "can_undo", "ledger_count",
                    "update", "program_error", "auto_update_running"}
        with patch.object(self.api, "_snapshot", side_effect=AssertionError("轮询不得复制全部行")):
            result = self.api.call("get_job_status", {"job_id": completed["job"]["job_id"]})
            self.assertTrue(result["ok"])
            self.assertEqual(set(result["state"]), expected)
            self.assertNotIn("rows", result["state"])
            self.assertFalse(self.api.call("get_job_status", {"job_id": "fictional-missing"})["ok"])

    def test_burst_changes_debounce_and_stale_preview_is_not_applied(self):
        self.submit("import", {"text": str(self.source)})
        entered, release = threading.Event(), threading.Event()
        real_preview = __import__("app.web_api", fromlist=["preview_rows"]).preview_rows
        calls = []

        def blocked(rows, settings, **kwargs):
            calls.append(settings.date)
            if len(calls) == 1:
                entered.set()
                self.assertTrue(release.wait(3))
                return Preview(errors={"stale": "must-not-apply"})
            return real_preview(rows, settings, **kwargs)

        with patch("app.web_api.preview_rows", side_effect=blocked):
            first = self.api.call("settings", {"date": "2026-01-01"})
            try:
                self.assertTrue(entered.wait(2))
                replies = [self.api.call("settings", {"date": f"2026-02-{day:02d}"})
                           for day in range(1, 21)]
            finally:
                release.set()
            self.wait(first)
            last = self.wait(replies[-1])
        self.assertEqual(calls, ["2026-01-01", "2026-02-20"])
        self.assertEqual(last["state"]["settings"]["date"], "2026-02-20")
        self.assertNotIn("stale", self.api._preview.errors)

    def test_ui_only_changes_reuse_directory_scan(self):
        self.submit("import", {"text": str(self.source)})
        key = self.api.call("state")["state"]["rows"][0]["id"]
        with patch("app.naming.os.scandir", side_effect=AssertionError("轻量修改不应重复扫描")):
            self.submit("row", {"id": key, "sku": "YY765432"})
            self.submit("settings", {"date": "2026-03-01"})

    def test_execute_and_undo_report_current_item_before_operation(self):
        self.submit("import", {"text": str(self.source)})
        self.submit("settings", {"output_dir": str(self.root / "output")})
        from app.executor import _copy_no_replace
        entered, release = threading.Event(), threading.Event()

        def blocked_copy(*args):
            entered.set()
            self.assertTrue(release.wait(3))
            return _copy_no_replace(*args)

        with patch("app.executor._copy_no_replace", side_effect=blocked_copy):
            response = self.api.call("start_execute")
            try:
                self.assertTrue(entered.wait(2))
                progress = self.api.call("state")["state"]["progress"]
                self.assertEqual(progress["current_item"],
                                 f"{self.source.name} → {self.api._preview.plans[normalized_path(self.source)].target.name}")
                self.assertEqual((progress["phase"], progress["done"]), ("execute", 0))
            finally:
                release.set()
            completed = self.wait(response)
        self.assertEqual(completed["job"]["progress"]["succeeded"], 1)
        self.assertEqual(completed["job"]["progress"]["completed_ids"], [normalized_path(self.source)])
        self.assertEqual(completed["state"]["mode"], "execution")
        self.assertTrue(completed["state"]["rows"][0]["completed"])
        self.assertEqual(completed["state"]["rows"][0]["original_id"], normalized_path(self.source))
        self.assertEqual(completed["state"]["completed_count"], 1)
        original_fingerprint = __import__("app.executor", fromlist=["_fingerprint"])._fingerprint
        entered.clear()
        release.clear()

        def blocked_fingerprint(path):
            entered.set()
            self.assertTrue(release.wait(3))
            return original_fingerprint(path)

        target = self.api.rows[0].source
        with patch("app.executor._fingerprint", side_effect=blocked_fingerprint):
            response = self.api.call("undo")
            try:
                self.assertTrue(entered.wait(2))
                progress = self.api.call("state")["state"]["progress"]
                self.assertEqual((progress["phase"], progress["current_item"]),
                                 ("undo", f"{target.name} → {self.source.name}"))
            finally:
                release.set()
            completed = self.wait(response)
        self.assertEqual(completed["job"]["progress"]["succeeded"], 1)
        self.assertEqual(completed["state"]["mode"], "preview")
        self.assertIsNone(completed["state"]["execution_summary"])
        self.assertFalse(target.exists())
        self.assertTrue(self.source.exists())
        required = {"job_id", "phase", "label", "done", "total", "current_item",
                    "succeeded", "skipped", "failed", "errors"}
        self.assertTrue(required <= completed["job"]["progress"].keys())

    def test_audit_four_does_not_seed_empty_output_but_real_files_do(self):
        history = self.root / "state" / "history.json"
        key = "ZX123456-TM-260101-VA"
        atomic_json(history, {key: 4})
        output = self.root / "destination"
        options = dict(channel="TM", method="A", date="2026-01-01",
                       same_as_input=False, output_dir=output, history_path=history)
        plans = plan_batch([VideoRequest(self.source)], **options)
        self.assertEqual(plans[0].sequence, 1)
        result = execute_batch(plans, history_path=history)
        self.assertEqual(result.records[0].sequence, 1)
        for number in (2, 3, 4):
            (output / f"{key}{number:02d}.mp4").write_bytes(b"fictional")
        self.assertEqual(plan_batch([self.source], **options)[0].sequence, 5)
        (output / f"{key}09.mp4").write_bytes(b"fictional")
        self.assertEqual(execute_batch(plan_batch([self.source], **options),
                                       history_path=history).records[0].sequence, 10)

    def test_failed_audit_does_not_block_next_web_execution(self):
        self.submit("import", {"text": str(self.source)})
        self.submit("settings", {"output_dir": str(self.root / "destination")})
        with patch("app.executor.atomic_json", side_effect=PermissionError("fictional audit denied")):
            first = self.submit("execute")
        self.assertEqual(first["job"]["progress"]["succeeded"], 1)
        self.assertFalse(self.api.history_blocked)
        other = self.root / "ZX123456_second.mp4"
        other.write_bytes(b"fictional")
        self.submit("import", {"text": str(other)})
        self.assertIsNone(self.api.call("state")["state"]["execution_summary"])
        self.assertEqual(self.submit("execute")["job"]["progress"]["succeeded"], 1)

    def test_completed_ids_publish_before_next_item_finishes(self):
        other = self.root / "ZX123456_second.mp4"
        other.write_bytes(b"fictional")
        self.submit("import", {"text": f"{self.source}\n{other}"})
        self.submit("settings", {"output_dir": str(self.root / "destination")})
        from app.executor import _copy_no_replace
        entered, release = threading.Event(), threading.Event()
        calls = []

        def second_is_slow(source, target):
            calls.append(source)
            if len(calls) == 2:
                entered.set()
                self.assertTrue(release.wait(3))
            return _copy_no_replace(source, target)

        with patch("app.executor._copy_no_replace", side_effect=second_is_slow):
            response = self.api.call("execute")
            try:
                self.assertTrue(entered.wait(2))
                state = self.api.call("state")["state"]
                self.assertTrue(state["busy"])
                self.assertEqual(state["progress"]["completed_ids"], [normalized_path(self.source)])
                self.assertEqual(state["progress"]["current_item"],
                                 f"{other.name} → {self.api._preview.plans[normalized_path(other)].target.name}")
                self.assertEqual(state["execution_summary"]["succeeded"], 1)
                self.assertEqual([r["completed"] for r in state["rows"]], [True, False])
            finally:
                release.set()
            done = self.wait(response)
        self.assertEqual(done["state"]["completed_count"], 2)
        self.assertEqual(done["state"]["pending_count"], 0)

    def test_audit_lock_failure_is_nonblocking_and_progress_reports_failed_ids(self):
        self.submit("import", {"text": str(self.source)})
        self.submit("settings", {"output_dir": str(self.root / "destination")})
        with patch("app.executor.history_lock", side_effect=RuntimeError("fictional audit lock busy")):
            completed = self.submit("execute")
        self.assertEqual(completed["job"]["progress"]["succeeded"], 1)
        self.assertTrue(completed["job"]["progress"]["errors"])
        self.submit("undo")
        with patch("app.executor._copy_no_replace", side_effect=OSError("fictional copy failure")):
            failed = self.submit("execute")
        self.assertEqual(failed["job"]["progress"]["completed_ids"], [])
        self.assertEqual(failed["job"]["progress"]["failed_items"],
                         [{"id": normalized_path(self.source), "error": "fictional copy failure"}])
        self.assertEqual(failed["state"]["mode"], "execution")
        self.assertEqual(failed["state"]["execution_summary"]["failed"], 1)
        self.submit("clear")
        self.assertIsNone(self.api.call("state")["state"]["execution_summary"])

    def test_directory_cache_normalization_ttl_and_precise_invalidation(self):
        left, right = self.root / "left", self.root / "right"
        left.mkdir()
        right.mkdir()
        key = "ZX123456-TM-260101-VA"
        (left / (key + "03.mp4")).write_bytes(b"x")
        self.assertEqual(scan_sequences(left, key, use_cache=True).maximum, 3)
        self.assertEqual(scan_sequences(right, key, use_cache=True).maximum, 0)
        (left / (key + "08.mp4")).write_bytes(b"x")
        with patch("app.naming.os.scandir", side_effect=AssertionError("应命中缓存")):
            self.assertEqual(scan_sequences(left / ".", key, use_cache=True).maximum, 3)
        invalidate_directory_cache(left)
        self.assertEqual(scan_sequences(left, key, use_cache=True).maximum, 8)
        with patch("app.naming.os.scandir", side_effect=AssertionError("其他目录缓存应保留")):
            self.assertEqual(scan_sequences(right, key, use_cache=True).maximum, 0)
        with patch("app.naming.DIRECTORY_CACHE_TTL", 0):
            (left / (key + "09.mp4")).write_bytes(b"x")
            self.assertEqual(scan_sequences(left, key, use_cache=True).maximum, 9)

    def test_parser_splits_deduplicates_before_first_filesystem_access(self):
        first = r"\\fictional-host\assets\one.mp4"
        second = r"Q:\fictional\two.mp4"
        pasted = f'"{first}""{second}"{first}{second}'
        self.assertEqual(split_pasted_paths(pasted), [first, second])
        checked, reports = [], []

        def missing(path):
            checked.append(str(path))
            return False

        with patch.object(Path, "is_dir", missing), patch.object(Path, "is_file", missing):
            result = parse_paths(pasted, progress=lambda *args: reports.append(args))
        self.assertEqual(checked, [first, first, second, second])
        self.assertEqual(len(result.issues), 2)
        self.assertEqual([r[2] for r in reports], [first, second])

    def test_scanning_reports_each_entry(self):
        folder = self.root / "input"
        folder.mkdir()
        for i in range(4):
            (folder / f"ZX12345{i}.mp4").write_bytes(b"x")
        reports = []
        result = parse_paths(str(folder), progress=lambda *args: reports.append(args))
        self.assertEqual(len(result.videos), 4)
        self.assertEqual(len(reports), 5)
        self.assertEqual([p[0] for p in reports], list(range(1, 6)))


if __name__ == "__main__":
    unittest.main()
