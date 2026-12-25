"""批内整目录快照回归：无界面、虚构素材、真实独占复制。"""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import executor
from app.controller import FileRow, Settings, preview_rows
from app.naming import VideoRequest, plan_batch, scan_sequences
from app.parser import normalized_path


class DirectorySnapshotTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="fictional-snapshot-")
        self.root = Path(self.temp.name)
        self.inputs, self.output = self.root / "input", self.root / "output"
        self.inputs.mkdir()
        self.output.mkdir()
        self.history = self.root / "audit" / "history.json"
        self.requests = []
        for index in range(40):
            sku = f"ZX{100000 + index % 4}"
            source = self.inputs / f"{sku}_sample_{index:03d}.mp4"
            source.write_bytes(f"fictional-{index}".encode())
            self.requests.append(VideoRequest(source, sku, "video_file"))
        self.options = dict(channel="TM", method="A", date="2026-01-01",
                            same_as_input=False, output_dir=self.output)
        self.scanned = []
        self.real_scandir = os.scandir

    def tearDown(self):
        self.temp.cleanup()

    def count_scandir(self, directory):
        self.scanned.append(normalized_path(directory))
        return self.real_scandir(directory)

    def seed(self, method="A", number=4, directory=None):
        folder = directory or self.output
        for index in range(4):
            (folder / f"ZX{100000 + index}-TM-260101-V{method}{number:02d}.mp4").write_bytes(b"existing")

    def test_default_and_zero_ttl_planning_scan_40_items_mixed_prefixes_once(self):
        self.seed()
        for use_cache in (False, True):
            with self.subTest(use_cache=use_cache):
                self.scanned.clear()
                # TTL 为零模拟慢共享盘跨过过期点；批内仍只能扫描一次。
                with patch("app.naming.DIRECTORY_CACHE_TTL", 0), \
                     patch("app.naming.os.scandir", side_effect=self.count_scandir):
                    cache_options = {"directory_cache": True} if use_cache else {}
                    plans = plan_batch(self.requests, **cache_options, **self.options)
                self.assertEqual(self.scanned, [normalized_path(self.output)])
                self.assertEqual(len(plans), 40)
                for index in range(4):
                    matching = [p.sequence for p in plans if p.sku == f"ZX{100000 + index}"]
                    self.assertEqual(matching, list(range(5, 15)))

    def test_preview_all_method_groups_and_hints_share_one_snapshot(self):
        for method in ("A", "S", "H"):
            self.seed(method)
        rows = [FileRow(Path(request.source), request.sku, ("A", "S", "H")[index % 3])
                for index, request in enumerate(self.requests)]
        settings = Settings("TM", "2026-01-01", False, str(self.output), "copy")
        for use_cache in (False, True):
            self.scanned.clear()
            with patch("app.naming.DIRECTORY_CACHE_TTL", 0), \
                 patch("app.naming.os.scandir", side_effect=self.count_scandir):
                preview = preview_rows(rows, settings, directory_cache=use_cache)
            self.assertFalse(preview.errors)
            self.assertEqual(len(preview.plans), 40)
            self.assertEqual(self.scanned, [normalized_path(self.output)])
            self.assertIn("输出目录已有VA04 → 顺延VA05", preview.hints.values())

    def test_execute_40_mixed_prefixes_scans_once_and_keeps_atomic_collision_retry(self):
        self.seed()
        plans = plan_batch(self.requests, **self.options)
        first_target = plans[0].target
        real_copy = executor._copy_no_replace
        attempted = []

        def race(source, target):
            attempted.append(target)
            if len(attempted) == 1:
                target.write_bytes(b"fictional-external-owner")
            return real_copy(source, target)

        with patch("app.naming.os.scandir", side_effect=self.count_scandir), \
             patch("app.executor._copy_no_replace", side_effect=race):
            result = executor.execute_batch(plans, history_path=self.history)
        self.assertEqual(result.succeeded, 40)
        self.assertEqual(result.failed, 0)
        self.assertEqual(self.scanned, [normalized_path(self.output)])
        self.assertEqual(first_target.read_bytes(), b"fictional-external-owner")
        self.assertEqual(result.records[0].sequence, 6)
        self.assertEqual(len({normalized_path(r.target) for r in result.records}), 40)
        for record in result.records:
            self.assertEqual(record.source.read_bytes(), record.target.read_bytes())

    def test_execution_refreshes_stale_preview_once_and_maintains_local_counter(self):
        plans = plan_batch(self.requests, **self.options)
        self.seed(number=4)
        with patch("app.naming.os.scandir", side_effect=self.count_scandir):
            result = executor.execute_batch(plans, history_path=self.history)
        self.assertEqual(self.scanned, [normalized_path(self.output)])
        self.assertEqual(result.succeeded, 40)
        for index in range(4):
            matching = [r.sequence for r in result.records if r.sku == f"ZX{100000 + index}"]
            self.assertEqual(matching, list(range(5, 15)))

    def test_each_nested_directory_scanned_once_and_nested_hint_is_explicit(self):
        nested = self.output / "nested"
        nested.mkdir()
        self.seed(directory=nested)
        rows = [FileRow(Path(r.source), r.sku, "A") for r in self.requests]
        settings = Settings("TM", "2026-01-01", False, str(self.output), "copy")
        with patch("app.naming.os.scandir", side_effect=self.count_scandir):
            preview = preview_rows(rows, settings)
        self.assertEqual(self.scanned, [normalized_path(self.output), normalized_path(nested)])
        self.assertIn("输出子目录已有VA04 → 顺延VA05", preview.hints.values())

    def test_batch_end_invalidates_snapshot_without_rescanning_each_file(self):
        self.seed()
        # 预热全局 TTL；执行必须刷新一次，完成后也不能留下过期快照。
        key = "ZX100000-TM-260101-VA"
        self.assertEqual(scan_sequences(self.output, key, use_cache=True).maximum, 4)
        plans = plan_batch(self.requests, **self.options)
        with patch("app.naming.os.scandir", side_effect=self.count_scandir):
            executor.execute_batch(plans, history_path=self.history)
            self.assertEqual(self.scanned, [normalized_path(self.output)])
            self.assertEqual(scan_sequences(self.output, key, use_cache=True).maximum, 14)
        self.assertEqual(self.scanned, [normalized_path(self.output)] * 2)


if __name__ == "__main__":
    unittest.main()
