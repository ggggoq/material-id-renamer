"""真实文件隔离测试；可从任意工作目录运行 unittest discover。"""

import csv
import datetime as dt
import errno
import io
import os
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app import (  # noqa: E402
    CHANNELS, METHODS, VideoRequest, execute_batch, export_csv, extract_sku,
    inspect_video, load_config, normalize_date, normalize_sku, parse_paths,
    plan_batch, save_config, to_tsv, undo_batch,
)
from app import executor
from app.naming import sequence_name
from app.storage import atomic_json, history_lock, load_history, state_path

ROOT = Path(tempfile.gettempdir()) / "test_video_id_core"


class CoreTests(unittest.TestCase):
    def setUp(self) -> None:
        ROOT.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=ROOT, prefix="case-")
        self.root = Path(self.temp.name)
        self.history = self.root / "state" / "history.json"
        self.config = self.root / "state" / "config.json"
        self.env = patch.dict(os.environ, {
            "VIDEO_ID_DATA_DIR": str(self.root / "state"),
            "VIDEO_ID_HISTORY_PATH": str(self.history),
            "VIDEO_ID_CONFIG_PATH": str(self.config),
        })
        self.env.start()

    def tearDown(self) -> None:
        self.env.stop()
        self.temp.cleanup()
        try:
            ROOT.rmdir()
        except OSError:
            pass  # 只删本测试创建且为空的根目录。

    def video(self, name: str = "K261201.mp4", folder: str = "input",
              content: bytes = b"test-video-content") -> Path:
        path = self.root / folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def plan(self, sources: list[Path | VideoRequest], **kwargs: object) -> list:
        options = dict(channel="TM", method="A", date="2026-12-22",
                       history_path=self.history)
        options.update(kwargs)
        return plan_batch(sources, **options)

    def execute(self, plans: list, **kwargs: object):
        return execute_batch(plans, history_path=self.history, **kwargs)

    def test_fixed_mapping_order(self) -> None:
        self.assertEqual(list(CHANNELS.values()), ["TM", "SY", "DZ", "DS", "WP", "XH", "JP", "JZ"])
        self.assertEqual(list(METHODS.values()), ["A", "S", "H"])

    def test_commerce_sku_examples(self) -> None:
        examples = {
            "K261201.mp4": "K261201", "K261201 (1).mp4": "K261201",
            "M260812_样片实拍.mp4": "M260812",
            "A2512008-测试.mp4": "A2512008", "k261201.mov": "K261201",
            "K261201（2）.mp4": "K261201",
        }
        for filename, expected in examples.items():
            with self.subTest(filename=filename):
                self.assertEqual(extract_sku(filename), expected)

    def test_camera_prefixes_rejected(self) -> None:
        for prefix in ("IMG_", "VID_", "WX_", "MMEXPORT", "MOV", "DSC", "PXL",
                       "REC", "VIDEO", "CLIP", "TEST", "NEW"):
            with self.subTest(prefix=prefix):
                self.assertEqual(extract_sku(prefix + "202612220001.mp4"), "")

    def test_numeric_sku_and_timestamp(self) -> None:
        for filename, sku in (
            ("123456.mp4", "123456"), ("123456789012_样片.mov", "123456789012"),
            ("123456 (1).mp4", "123456"), ("123456-样片.mp4", "123456"),
            ("20261222.mp4", ""), ("20261222_样片.mp4", ""),
            ("12345.mp4", ""), ("1234567890123.mp4", ""), ("123456样片.mp4", ""),
        ):
            with self.subTest(filename=filename):
                self.assertEqual(extract_sku(filename), sku)

    def test_mixed_sku_conservative(self) -> None:
        self.assertEqual(extract_sku("ab12CD.mp4"), "AB12CD")
        for filename in ("中文.mp4", "abc.mp4", "AB12 描述.mp4", "A1234567890描述.mp4"):
            self.assertEqual(extract_sku(filename), "")

    def test_manual_sku_validation(self) -> None:
        self.assertEqual(normalize_sku(" k261201 "), "K261201")
        for sku in ("", "中", "A B", "A/B", "A-B", "A_B", "A", "A" * 21):
            with self.subTest(sku=sku), self.assertRaises(ValueError):
                normalize_sku(sku)

    def test_unknown_sku_requires_explicit_override(self) -> None:
        source = self.video("微信视频.mp4")
        with self.assertRaises(ValueError):
            self.plan([source])
        self.assertEqual(self.plan([VideoRequest(source, " m260812 ")])[0].sku, "M260812")

    def test_already_standard_all_methods_skip(self) -> None:
        for method in ("A", "S", "H"):
            source = self.video(f"k261201-sy-261222-v{method.lower()}01.MP4")
            self.assertTrue(inspect_video(source).already_standard)
            result = self.execute(self.plan([VideoRequest(source, "INVALID-EDIT")]))
            self.assertEqual(result.skipped, 1)
            self.assertEqual(result.records[0].channel, "SY")
            self.assertEqual(result.records[0].error, "已合规素材 ID，遵循一码终身制")
            self.assertTrue(source.exists())
            self.assertEqual(result.records[0].target, source)

    def test_date_validation_and_default(self) -> None:
        self.assertEqual(normalize_date(), dt.date.today())
        self.assertEqual(normalize_date("261222"), dt.date(2026, 12, 22))
        self.assertEqual(normalize_date("2024-02-29"), dt.date(2024, 2, 29))
        self.assertEqual(normalize_date(dt.date(2026, 12, 22)), dt.date(2026, 12, 22))
        for value in ("2026-02-29", "261332", "2026-1-1", "", 42, dt.datetime.now()):
            with self.subTest(value=value), self.assertRaises(ValueError):
                normalize_date(value)

    def test_standard_with_legacy_invalid_date_still_skips(self) -> None:
        source = self.video("K261201-SY-991399-VH01.mp4")
        result = self.execute(self.plan([source]))
        self.assertEqual(result.skipped, 1)
        self.assertTrue(source.exists())

    def test_bad_options(self) -> None:
        source = self.video()
        for options in ({"channel": "NO"}, {"method": "M"}, {"operation": "delete"},
                        {"same_as_input": False}, {"date": "bad"}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.plan([source], **options)

    def test_every_channel_method_combination_and_supported_extensions(self) -> None:
        from app.constants import VIDEO_EXTENSIONS
        files = [self.video(f"K261201_{i}{extension.upper()}")
                 for i, extension in enumerate(sorted(VIDEO_EXTENSIONS))]
        self.assertEqual(len(parse_paths(str(files[0].parent)).videos), 11)
        for channel in CHANNELS:
            for method in METHODS:
                with self.subTest(channel=channel, method=method):
                    plan = self.plan([files[0]], channel=channel, method=method)[0]
                    self.assertEqual(plan.target.name,
                                     f"K261201-{CHANNELS[channel]}-261222-V{METHODS[method]}01.avi")

    def test_path_quotes_dedup_non_video_missing(self) -> None:
        source = self.video("K261201.MP4")
        text_file = self.video("readme.txt")
        result = parse_paths(f'  "{source}" \n \'{source}\' \n {text_file}\n{self.root / "missing.mp4"}\n')
        self.assertEqual(result.videos, [source])
        self.assertEqual(len(result.issues), 2)

    def test_directory_recursive(self) -> None:
        first = self.video()
        second = self.video("K261202.MOV", "input/sub")
        self.video("ignore.txt")
        self.assertEqual(parse_paths(str(first.parent)).videos, [first])
        self.assertEqual(set(parse_paths(str(first.parent), recursive=True).videos), {first, second})

    def test_unc_preserved_and_reported_without_network_access(self) -> None:
        unc = r"\\example-server\素材\K261201.mp4"
        with patch.object(Path, "is_dir", return_value=False), patch.object(Path, "is_file", return_value=False):
            result = parse_paths(f'"{unc}"')
        self.assertEqual(result.issues[0].path, unc)
        with patch.object(Path, "is_dir", return_value=False), patch.object(Path, "is_file", return_value=True):
            result = parse_paths(f'"{unc}"')
        self.assertEqual(str(result.videos[0]), unc)

    def test_rename_clean_name_progress_and_undo(self) -> None:
        source = self.video("K261201_备注 (1).MP4")
        calls = []
        result = self.execute(self.plan([source]), progress=lambda *args: calls.append(args))
        self.assertEqual(result.succeeded, 1)
        record = result.records[0]
        self.assertEqual(record.target.name, "K261201-TM-261222-VA01.mp4")
        self.assertFalse(source.exists())
        self.assertEqual(record.target.read_bytes(), b"test-video-content")
        self.assertEqual((calls[0][0], calls[0][1]), (0, 1))
        self.assertEqual((calls[-1][0], calls[-1][1]), (1, 1))
        self.assertEqual(undo_batch(result).succeeded, 1)
        self.assertTrue(source.exists())
        self.assertFalse(record.target.exists())
        self.assertEqual(undo_batch(result).skipped, 1)

    def test_copy_preserves_source_and_undo_only_deletes_copy(self) -> None:
        source = self.video()
        output = self.root / "new" / "output"
        plans = self.plan([source], same_as_input=False, output_dir=output)
        self.assertFalse(output.exists())
        result = self.execute(plans)
        self.assertEqual(result.succeeded, 1)
        self.assertTrue(source.exists())
        self.assertEqual(result.records[0].target.read_bytes(), source.read_bytes())
        self.assertEqual(undo_batch(result).succeeded, 1)
        self.assertTrue(source.exists())
        self.assertFalse(result.records[0].target.exists())

    def test_move_and_undo(self) -> None:
        source = self.video()
        result = self.execute(self.plan([source], same_as_input=False,
                                      output_dir=self.root / "output", operation="move"))
        self.assertEqual(result.succeeded, 1)
        self.assertEqual(result.records[0].operation, "move")
        self.assertFalse(source.exists())
        self.assertEqual(undo_batch(result).succeeded, 1)
        self.assertTrue(source.exists())

    def test_move_to_input_directory_degrades_to_rename(self) -> None:
        source = self.video()
        plans = self.plan([source], same_as_input=False, output_dir=source.parent, operation="move")
        self.assertEqual(plans[0].operation, "rename")
        self.assertEqual(self.execute(plans).succeeded, 1)

    def test_copy_identical_path_skip(self) -> None:
        source = self.video()
        plan = replace(self.plan([source])[0], target=source, operation="copy")
        result = self.execute([plan])
        self.assertEqual(result.skipped, 1)
        self.assertTrue(source.exists())

    def test_directory_batch_sequence_ignores_audit_history(self) -> None:
        self.video("K261201-TM-261222-VA08.mp4", "output")
        atomic_json(self.history, {"K261201-TM-261222-VA": 12})
        sources = [self.video("K261201 (1).mp4"), self.video("K261201 (2).mov")]
        plans = self.plan(sources, same_as_input=False, output_dir=self.root / "output")
        self.assertEqual([p.sequence for p in plans], [9, 10])
        result = self.execute(plans)
        self.assertEqual(result.succeeded, 2)
        self.assertEqual(load_history(self.history)["K261201-TM-261222-VA"], 12)
        next_plan = self.plan([sources[0]], same_as_input=False, output_dir=self.root / "other")
        self.assertEqual(next_plan[0].sequence, 1)

    def test_each_actual_output_directory_scanned(self) -> None:
        a = self.video(folder="a")
        b = self.video(folder="b")
        self.video("K261201-TM-261222-VA25.webm", "b")
        plans = self.plan([a, b])
        self.assertEqual([p.sequence for p in plans], [1, 26])
        self.assertEqual([p.target.parent for p in plans], [a.parent, b.parent])

    def test_empty_directory_restarts_after_undo_despite_audit(self) -> None:
        source = self.video()
        result = self.execute(self.plan([source]))
        undo_batch(result)
        self.assertEqual(self.plan([source])[0].sequence, 1)

    def test_sequence_99_expands_and_999_limit(self) -> None:
        self.video("K261201-TM-261222-VA99.mp4")
        source = self.video()
        self.assertEqual(self.plan([source])[0].target.name, "K261201-TM-261222-VA100.mp4")
        self.assertEqual(self.execute(self.plan([source])).succeeded, 1)
        with self.assertRaises(ValueError):
            sequence_name("key", 1000, ".mp4")

    def test_new_external_file_after_preview_not_overwritten(self) -> None:
        source = self.video()
        plans = self.plan([source])
        plans[0].target.write_bytes(b"external-original")
        result = self.execute(plans)
        self.assertEqual(result.records[0].sequence, 2)
        self.assertEqual(plans[0].target.read_bytes(), b"external-original")

    def test_changed_audit_after_preview_does_not_change_execution(self) -> None:
        source = self.video()
        plans = self.plan([source])
        atomic_json(self.history, {"K261201-TM-261222-VA": 36})
        result = self.execute(plans)
        self.assertEqual(result.records[0].sequence, 1)

    def test_race_at_actual_rename_retries(self) -> None:
        source = self.video()
        plans = self.plan([source])
        real = executor._rename_no_replace
        calls = 0

        def racing(src: Path, dst: Path) -> None:
            nonlocal calls
            calls += 1
            if calls == 1:
                dst.write_bytes(b"racer")
                raise FileExistsError(str(dst))
            real(src, dst)

        with patch.object(executor, "_rename_no_replace", side_effect=racing):
            result = self.execute(plans)
        self.assertEqual(result.succeeded, 1)
        self.assertEqual(result.records[0].sequence, 2)
        self.assertEqual(plans[0].target.read_bytes(), b"racer")

    def test_race_at_copy_exclusive_create_retries(self) -> None:
        source = self.video()
        plans = self.plan([source], same_as_input=False, output_dir=self.root / "output")
        real = executor._copy_no_replace
        calls = 0

        def racing(src: Path, dst: Path) -> None:
            nonlocal calls
            calls += 1
            if calls == 1:
                dst.write_bytes(b"racer")
            real(src, dst)

        with patch.object(executor, "_copy_no_replace", side_effect=racing):
            result = self.execute(plans)
        self.assertEqual(result.succeeded, 1)
        self.assertEqual(plans[0].target.read_bytes(), b"racer")
        self.assertEqual(result.records[0].sequence, 2)

    def test_cross_device_move_fallback_and_undo(self) -> None:
        source = self.video()
        real = executor._rename_no_replace

        def cross_device(src: Path, dst: Path) -> None:
            if src.parent != dst.parent and not src.parent.name.startswith(".video-id-move-"):
                raise OSError(errno.EXDEV, "simulated cross-device")
            real(src, dst)

        with patch.object(executor, "_rename_no_replace", side_effect=cross_device):
            result = self.execute(self.plan([source], same_as_input=False,
                                          output_dir=self.root / "output", operation="move"))
            self.assertEqual(result.succeeded, 1)
            self.assertEqual(undo_batch(result).succeeded, 1)
        self.assertTrue(source.exists())

    def test_cross_device_publish_collision_restores_then_retries(self) -> None:
        source = self.video()
        plans = self.plan([source], same_as_input=False,
                          output_dir=self.root / "output", operation="move")
        real = executor._rename_no_replace
        collision = False

        def racing(src: Path, dst: Path) -> None:
            nonlocal collision
            if src == source:
                raise OSError(errno.EXDEV, "simulated cross-device")
            if not collision:
                collision = True
                dst.write_bytes(b"external")
                raise FileExistsError(str(dst))
            real(src, dst)

        with patch.object(executor, "_rename_no_replace", side_effect=racing):
            result = self.execute(plans)
        self.assertEqual(result.succeeded, 1)
        self.assertEqual(result.records[0].sequence, 2)
        self.assertEqual(plans[0].target.read_bytes(), b"external")
        self.assertEqual(result.records[0].target.read_bytes(), b"test-video-content")

    def test_cross_device_publish_and_restore_failure_preserves_recovery(self) -> None:
        source = self.video()
        output = self.root / "output"
        plans = self.plan([source], same_as_input=False, output_dir=output, operation="move")

        def blocked(src: Path, dst: Path) -> None:
            if src == source:
                raise OSError(errno.EXDEV, "simulated cross-device")
            source.write_bytes(b"new-source-do-not-overwrite")
            raise PermissionError("simulated publication refusal")

        with patch.object(executor, "_rename_no_replace", side_effect=blocked):
            result = self.execute(plans)
        self.assertEqual(result.failed, 1)
        self.assertIn(".recovery", result.records[0].error)
        recovery = list(output.glob("*.recovery"))
        self.assertEqual(len(recovery), 1)
        self.assertEqual((recovery[0] / source.name).read_bytes(), b"test-video-content")
        self.assertEqual(source.read_bytes(), b"new-source-do-not-overwrite")

    def test_undo_occupied_source_and_modified_target(self) -> None:
        source = self.video()
        result = self.execute(self.plan([source]))
        source.write_bytes(b"new-source")
        self.assertEqual(undo_batch(result).failed, 1)
        self.assertEqual(source.read_bytes(), b"new-source")
        result.records[0].target.write_bytes(b"changed-content-different-size")
        self.assertEqual(undo_batch(result).failed, 1)

    def test_undo_missing_target_skipped(self) -> None:
        source = self.video()
        result = self.execute(self.plan([source]))
        result.records[0].target.unlink()
        self.assertEqual(undo_batch(result).skipped, 1)

    def test_removed_source_failure_and_callback_failure(self) -> None:
        source = self.video()
        plans = self.plan([source])
        source.unlink()
        result = self.execute(plans, progress=lambda *args: (_ for _ in ()).throw(ValueError("callback")))
        self.assertEqual(result.failed, 1)
        self.assertEqual(len(result.errors), 1)

    def test_per_item_failure_does_not_stop_remaining_batch(self) -> None:
        first = self.video("K261201 (1).mp4")
        second = self.video("K261201 (2).mp4")
        plans = self.plan([first, second])
        first.unlink()
        result = self.execute(plans)
        self.assertEqual((result.failed, result.succeeded), (1, 1))
        self.assertTrue(result.records[1].target.exists())

    def test_partial_copy_failure_cleans_only_own_target(self) -> None:
        source = self.video()
        plans = self.plan([source], same_as_input=False, output_dir=self.root / "output")

        def broken_copy(src, dst) -> None:
            dst.write(b"partial")
            raise OSError("simulated disk full")

        with patch.object(executor.shutil, "copyfileobj", side_effect=broken_copy):
            result = self.execute(plans)
        self.assertEqual(result.failed, 1)
        self.assertTrue(source.exists())
        self.assertFalse(plans[0].target.exists())

    def test_stat_failure_keeps_successful_file_action_visible(self) -> None:
        source = self.video()
        plans = self.plan([source])
        with patch.object(executor, "_fingerprint", side_effect=PermissionError("simulated stat refusal")):
            result = self.execute(plans)
        self.assertEqual(result.succeeded, 1)
        self.assertTrue(result.records[0].target.exists())
        self.assertEqual(len(result.errors), 1)
        self.assertEqual(undo_batch(result).failed, 1)

    def test_csv_tsv_export_and_no_clobber(self) -> None:
        source = self.video("K261201_中文描述.mp4")
        result = self.execute(self.plan([source]))
        rows = list(csv.reader(io.StringIO(to_tsv(result)), delimiter="\t"))
        self.assertEqual(len(rows), 2)
        self.assertEqual(len(rows[0]), 16)
        self.assertEqual(rows[1][2:7], ["天猫", "TM", "2026-12-22", "AI生成", "A"])
        self.assertEqual(rows[1][8], "K261201-TM-261222-VA01")
        target = export_csv(result, self.root / "ledger.csv")
        self.assertTrue(target.read_bytes().startswith(b"\xef\xbb\xbf"))
        with target.open(encoding="utf-8-sig", newline="") as stream:
            self.assertEqual(list(csv.reader(stream)), rows)
        with self.assertRaises(FileExistsError):
            export_csv(result, target)
        undo_batch(result)
        self.assertEqual(len(list(csv.reader(io.StringIO(to_tsv(result)), delimiter="\t"))), 1)

    def test_config_defaults_roundtrip_corruption(self) -> None:
        self.assertEqual(load_config(self.config)["operation"], "copy")
        settings = dict(channel="JZ", same_as_input=False, output_dir=r"E:\视频", operation="move")
        save_config(settings, self.config)
        self.assertEqual(load_config(self.config), settings)
        self.config.write_text("{broken", encoding="utf-8")
        self.assertEqual(load_config(self.config)["channel"], "TM")
        atomic_json(self.config, {"channel": "BAD", "same_as_input": "false", "operation": "erase"})
        self.assertTrue(load_config(self.config)["same_as_input"])

    def test_environment_paths_and_corrupt_history(self) -> None:
        self.assertEqual(state_path("history"), self.history)
        self.assertEqual(state_path("config"), self.config)
        self.history.parent.mkdir(parents=True)
        self.history.write_text("not json", encoding="utf-8")
        self.assertEqual(load_history(), {})
        atomic_json(self.history, {"good": 7, "bad": "8", "boolean": True, "negative": -1})
        self.assertEqual(load_history(), {"good": 7})

    def test_history_save_failure_reports_disk_side_effects(self) -> None:
        source = self.video()
        plans = self.plan([source])
        with patch.object(executor, "atomic_json", side_effect=PermissionError("simulated locked history")):
            result = self.execute(plans)
        self.assertEqual(result.succeeded, 1)
        self.assertTrue(result.records[0].target.exists())
        self.assertEqual(len(result.errors), 1)
        self.assertIn("历史保存失败", result.errors[0])

    def test_history_lock_and_atomic_temp_cleanup(self) -> None:
        with history_lock(self.history):
            result = self.execute([])
            self.assertIn("历史保存失败", result.errors[0])
        self.assertFalse(self.history.with_name("history.json.lock").exists())
        atomic_json(self.history, {"key": 1})
        self.assertEqual(list(self.history.parent.glob("*.tmp")), [])

    def test_duplicate_import_request_one_action(self) -> None:
        source = self.video()
        self.assertEqual(len(self.plan([source, source])), 1)


if __name__ == "__main__":
    unittest.main()
