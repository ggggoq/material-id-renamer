"""v2 三实体、共用 P 发号、限深扫描、整夹保全与混合界面回归。"""

import csv
import errno
import io
import os
import shutil
import sys
import tempfile
import time
import tkinter as tk
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app import execute_batch, undo_batch, plan_batch, VideoRequest, to_tsv, export_csv
from app import executor, folder_ops
from app.controller import FileRow, Settings, preview_rows
from app.gui import Workbench, enable_dpi_awareness
from app.tests.hidden_tk_helpers import assert_hidden_structure
from app.naming import scan_sequences
from app.parser import inspect_video, parse_paths, normalized_path
from app.storage import atomic_json

ROOT = Path(tempfile.gettempdir()) / "test_material_id_v2"


class V2Tests(unittest.TestCase):
    def setUp(self) -> None:
        ROOT.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=ROOT, prefix="case-")
        self.root = Path(self.temp.name)
        self.history = self.root / "state/history.json"
        self.env = patch.dict(os.environ, {
            "VIDEO_ID_DATA_DIR": str(self.root / "state"),
            "VIDEO_ID_HISTORY_PATH": str(self.history),
            "VIDEO_ID_CONFIG_PATH": str(self.root / "state/config.json"),
            "VIDEO_ID_UI_SCALE": "1",
        })
        self.env.start()

    def tearDown(self) -> None:
        self.env.stop()
        self.temp.cleanup()
        try:
            ROOT.rmdir()
        except OSError:
            pass

    def asset(self, kind: str, name: str | None = None) -> Path:
        path = self.root / "input" / (name or {"video_file": "K261201.mp4",
                      "image_file": "K261201.jpg", "image_folder": "K261201_套图"}[kind])
        path.parent.mkdir(parents=True, exist_ok=True)
        if kind == "image_folder":
            path.mkdir()
            (path / "原始照片.JPG").write_bytes(b"original-image")
            (path / "子文件夹").mkdir()
            (path / "子文件夹" / "不改名.png").write_bytes(b"original-nested-image")
            (path / "空文件夹").mkdir()
        else:
            path.write_bytes(b"original-media")
        return path

    def plans(self, sources: list, **kwargs):
        options = dict(channel="TM", method="A", date="2026-12-24", history_path=self.history)
        options.update(kwargs)
        return plan_batch(sources, **options)

    def test_all_six_codes(self) -> None:
        video = self.asset("video_file")
        image = self.asset("image_file")
        for material, path in (("V", video), ("P", image)):
            for method in ("A", "S", "H"):
                with self.subTest(material=material, method=method):
                    plan = self.plans([path], method=method)[0]
                    self.assertIn(f"-{material}{method}01", plan.target.name)
                    self.assertEqual(len(plan.target.stem.split("-")), 4)

    def test_new_standard_three_kinds_and_legacy_not_standard(self) -> None:
        for kind, name in (
            ("video_file", "K261201-TM-261224-VA01.mp4"),
            ("image_file", "K261201-XH-261224-PS01.jpg"),
            ("image_folder", "K261201-SY-261224-PH01"),
        ):
            path = self.asset(kind, name)
            self.assertTrue(inspect_video(path).already_standard)
            result = execute_batch(self.plans([path]), history_path=self.history)
            self.assertEqual(result.skipped, 1)
            self.assertTrue(path.exists())
        for name in ("K261201-TM-261224-A01.mp4", "K261201-TM-261224-M01.mp4",
                     "K261201-TM-261224-VA01_备注.mp4"):
            self.assertFalse(inspect_video(self.asset("video_file", name)).already_standard)

    def test_three_kinds_all_operations_and_undo(self) -> None:
        for kind in ("video_file", "image_folder", "image_file"):
            for operation in ("rename", "copy", "move"):
                with self.subTest(kind=kind, operation=operation):
                    extension = {"video_file": ".MP4", "image_file": ".JPG", "image_folder": ""}[kind]
                    source = self.asset(kind, f"K261201_{kind}_{operation}{extension}")
                    before = folder_ops.folder_manifest(source) if kind == "image_folder" else source.read_bytes()
                    plans = self.plans([source], same_as_input=operation == "rename",
                                       output_dir=self.root / "output", operation="copy" if operation == "rename" else operation)
                    result = execute_batch(plans, history_path=self.history)
                    self.assertEqual(result.succeeded, 1, result.records)
                    target = result.records[0].target
                    self.assertEqual(result.records[0].target_kind, kind)
                    self.assertEqual(target.suffix, "" if kind == "image_folder" else extension.lower())
                    self.assertEqual(folder_ops.folder_manifest(target) if kind == "image_folder" else target.read_bytes(), before)
                    self.assertEqual(source.exists(), operation == "copy")
                    self.assertEqual(undo_batch(result).succeeded, 1)
                    self.assertEqual(folder_ops.folder_manifest(source) if kind == "image_folder" else source.read_bytes(), before)
                    self.assertFalse(target.exists())

    def test_folder_and_single_image_share_p_sequence_both_directions(self) -> None:
        folder = self.asset("image_folder")
        image = self.asset("image_file")
        output = self.root / "output"
        output.mkdir()
        (output / "K261201-TM-261224-PA01").mkdir()
        self.assertEqual(self.plans([image], same_as_input=False, output_dir=output)[0].sequence, 2)
        (output / "K261201-TM-261224-PA05.jpg").write_bytes(b"existing")
        self.assertEqual(self.plans([folder], same_as_input=False, output_dir=output)[0].sequence, 6)
        plans = self.plans([folder, image], same_as_input=False, output_dir=output)
        self.assertEqual([p.sequence for p in plans], [6, 7])

    def test_directory_v_and_p_independent_and_100_999(self) -> None:
        video, image = self.asset("video_file"), self.asset("image_file")
        atomic_json(self.history, {"K261201-TM-261224-VA": 99, "K261201-TM-261224-PA": 8})
        self.asset("video_file", "K261201-TM-261224-VA99.mp4")
        self.asset("image_file", "K261201-TM-261224-PA08.jpg")
        plans = self.plans([video, image])
        self.assertEqual([p.sequence for p in plans], [100, 9])
        atomic_json(self.history, {"K261201-TM-261224-PA": 999})
        self.assertEqual(self.plans([image])[0].sequence, 9)
        self.asset("image_file", "K261201-TM-261224-PA999.jpg")
        with self.assertRaises(ValueError):
            self.plans([image])

    def test_three_levels_scan_and_fourth_level_excluded(self) -> None:
        output = self.root / "output"
        (output / "a/b/c/d").mkdir(parents=True)
        (output / "a/b/c/K261201-TM-261224-PA07.jpg").write_bytes(b"third")
        (output / "a/b/c/d/K261201-TM-261224-PA99.jpg").write_bytes(b"fourth")
        scan = scan_sequences(output, "K261201-TM-261224-PA")
        self.assertEqual((scan.current, scan.nested, scan.maximum), (0, 7, 7))

    def test_standard_folder_contents_not_scanned(self) -> None:
        output = self.root / "output"
        standard = output / "K261201-TM-261224-PA03"
        standard.mkdir(parents=True)
        (standard / "K261201-TM-261224-PA99.jpg").write_bytes(b"ignore-internal")
        scan = scan_sequences(output, "K261201-TM-261224-PA")
        self.assertEqual(scan.maximum, 3)
        self.assertEqual(scan.visited, 1)

    def test_scan_budget_and_permission_denied(self) -> None:
        output = self.root / "output"
        output.mkdir()
        for i in range(5):
            (output / str(i)).mkdir()
        self.assertTrue(scan_sequences(output, "key", max_entries=2).limited)
        original = os.scandir

        def denied(path):
            if Path(path) != output:
                raise PermissionError("denied")
            return original(path)

        with patch("app.naming.os.scandir", side_effect=denied):
            self.assertEqual(scan_sequences(output, "key").maximum, 0)

    def test_parent_child_conflicts_and_output_inside_source(self) -> None:
        folder = self.asset("image_folder")
        child = folder / "原始照片.JPG"
        with self.assertRaisesRegex(ValueError, "父子"):
            self.plans([folder, child])
        with self.assertRaisesRegex(ValueError, "输出目录"):
            self.plans([folder], same_as_input=False, output_dir=folder / "output")
        imported = parse_paths(f'"{folder}"\n"{child}"', target_kind="image_folder")
        self.assertFalse(imported.videos)
        self.assertIn("父子", imported.issues[-1].message)

    def test_root_directory_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "根目录"):
            self.plans([Path(self.root.anchor)])

    def test_cross_row_destination_inside_selected_folder_rejected(self) -> None:
        folder, image = self.asset("image_folder"), self.asset("image_file")
        preview = preview_rows([FileRow.from_path(folder), FileRow.from_path(image)],
                               Settings("TM", "2026-12-24", False, str(folder), "copy"))
        self.assertFalse(preview.plans)
        self.assertEqual(len(preview.errors), 2)
        plans = self.plans([folder, image])
        forged = [plans[0], replace(plans[1], target=folder / plans[1].target.name)]
        with self.assertRaisesRegex(ValueError, "任一输入套图"):
            execute_batch(forged, history_path=self.history)
        self.assertTrue(folder.exists())
        self.assertTrue(image.exists())

    def test_image_paste_auto_kind_and_scan_parent(self) -> None:
        folder = self.asset("image_folder")
        image = self.asset("image_file")
        video = self.asset("video_file")
        result = parse_paths(f"{folder}\n{image}\n{video}", target_kind="image_folder")
        self.assertEqual(set(result.kinds.values()), {"image_folder", "image_file", "video_file"})
        scanned = parse_paths(str(folder), target_kind="image_file")
        self.assertEqual(scanned.videos, [folder / "原始照片.JPG"])
        children = parse_paths(str(folder.parent), target_kind="image_folder", scan_children=True)
        self.assertEqual(children.videos, [folder])

    def test_supported_image_and_added_video_extensions(self) -> None:
        for extension in (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff", ".gif", ".heic", ".avif"):
            path = self.asset("image_file", "K261201" + extension.upper())
            self.assertEqual(len(parse_paths(str(path), target_kind="image_file").videos), 1)
        for extension in (".mpg", ".mpeg"):
            self.assertEqual(self.plans([self.asset("video_file", "K261201" + extension)])[0].material, "V")

    def test_preview_distinguishes_current_nested_and_ignores_history(self) -> None:
        source = self.asset("image_file")
        output = self.root / "output"
        (output / "nested").mkdir(parents=True)
        settings = Settings("TM", "2026-12-24", False, str(output), "copy")
        (output / "nested/K261201-TM-261224-PA01.jpg").write_bytes(b"existing")
        preview = preview_rows([FileRow.from_path(source)], settings)
        self.assertIn("子目录已有PA01", next(iter(preview.hints.values())))
        (output / "K261201-TM-261224-PA03").mkdir()
        preview = preview_rows([FileRow.from_path(source)], settings)
        self.assertIn("目录已有PA03", next(iter(preview.hints.values())))
        atomic_json(self.history, {"K261201-TM-261224-PA": 5})
        preview = preview_rows([FileRow.from_path(source)], settings)
        self.assertIn("目录已有PA03", next(iter(preview.hints.values())))

    def test_folder_race_never_overwrites_other_folder(self) -> None:
        source = self.asset("image_folder")
        plans = self.plans([source], same_as_input=False, output_dir=self.root / "output")
        original = executor.copy_folder
        calls = 0

        def race(src, dst):
            nonlocal calls
            calls += 1
            if calls == 1:
                dst.mkdir()
                (dst / "external.txt").write_bytes(b"external")
            original(src, dst)

        with patch.object(executor, "copy_folder", side_effect=race):
            result = execute_batch(plans, history_path=self.history)
        self.assertEqual(result.records[0].sequence, 2)
        self.assertEqual((plans[0].target / "external.txt").read_bytes(), b"external")

    def test_folder_partial_copy_failure_rolls_back_only_owned_target(self) -> None:
        source = self.asset("image_folder")
        before = folder_ops.folder_manifest(source)
        plans = self.plans([source], same_as_input=False, output_dir=self.root / "output")

        def broken(src, dst, **kwargs):
            (Path(dst) / "partial.jpg").write_bytes(b"partial")
            raise OSError("simulated disk full")

        with patch.object(folder_ops.shutil, "copytree", side_effect=broken):
            result = execute_batch(plans, history_path=self.history)
        self.assertEqual(result.failed, 1)
        self.assertFalse(plans[0].target.exists())
        self.assertEqual(folder_ops.folder_manifest(source), before)

    def test_folder_cross_disk_move_and_undo(self) -> None:
        source = self.asset("image_folder")
        before = folder_ops.folder_manifest(source)
        original = executor._rename_no_replace

        def cross(src, dst):
            if ".asset-id-source-" not in str(dst.parent) and src.parent != dst.parent:
                raise OSError(errno.EXDEV, "cross-device")
            original(src, dst)

        with patch.object(executor, "_rename_no_replace", side_effect=cross):
            result = execute_batch(self.plans([source], same_as_input=False,
                                   output_dir=self.root / "output", operation="move"), history_path=self.history)
            self.assertEqual(result.succeeded, 1, result.records[0].error)
            self.assertFalse(source.exists())
            self.assertEqual(undo_batch(result).succeeded, 1)
        self.assertEqual(folder_ops.folder_manifest(source), before)

    def test_cross_disk_delete_partial_failure_restores_original_tree(self) -> None:
        source = self.asset("image_folder")
        before = folder_ops.folder_manifest(source)
        original_rename, original_remove = executor._rename_no_replace, shutil.rmtree

        def cross(src, dst):
            if src == source and ".asset-id-source-" not in str(dst.parent):
                raise OSError(errno.EXDEV, "cross-device")
            original_rename(src, dst)

        def partial_remove(path, *args, **kwargs):
            path = Path(path)
            if ".asset-id-source-" in str(path.parent):
                (path / "原始照片.JPG").unlink()
                raise PermissionError("simulated partial source removal")
            return original_remove(path, *args, **kwargs)

        plans = self.plans([source], same_as_input=False, output_dir=self.root / "output", operation="move")
        with patch.object(executor, "_rename_no_replace", side_effect=cross), patch.object(folder_ops.shutil, "rmtree", side_effect=partial_remove):
            result = execute_batch(plans, history_path=self.history)
        self.assertEqual(result.failed, 1)
        self.assertEqual(folder_ops.folder_manifest(source), before)
        self.assertFalse(plans[0].target.exists())
        self.assertIn("源目录已完整恢复", result.records[0].error)

    def test_folder_undo_detects_content_edit_and_source_occupation(self) -> None:
        source = self.asset("image_folder")
        result = execute_batch(self.plans([source]), history_path=self.history)
        target = result.records[0].target
        (target / "原始照片.JPG").write_bytes(b"modified")
        self.assertEqual(undo_batch(result).failed, 1)
        self.assertTrue(target.exists())

    def test_export_includes_types_for_all_three_kinds(self) -> None:
        paths = [self.asset(kind) for kind in ("video_file", "image_folder", "image_file")]
        result = execute_batch(self.plans(paths), history_path=self.history)
        self.assertEqual(result.succeeded, 3)
        rows = list(csv.reader(io.StringIO(to_tsv(result)), delimiter="\t"))
        self.assertEqual(len(rows[0]), 16)
        self.assertEqual(rows[0][-3:], ["素材类型", "素材码", "对象形态"])
        self.assertEqual([row[-1] for row in rows[1:]], ["视频文件", "套图文件夹", "单张图片"])
        file = export_csv(result, self.root / "ledger.csv")
        self.assertTrue(file.read_bytes().startswith(b"\xef\xbb\xbf"))


class MixedGuiTests(unittest.TestCase):
    setUp = V2Tests.setUp
    asset = V2Tests.asset

    def tearDown(self) -> None:
        if hasattr(self, "app") and not self.app.closed:
            self.wait()
            self.app.close()
        V2Tests.tearDown(self)

    def wait(self) -> None:
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            self.window.update()
            self.assertEqual(self.window.state(), "withdrawn", "混合素材回归必须始终隐藏")
            self.assertFalse(self.window.winfo_ismapped())
            if not self.app.busy and not self.app.preview_pending:
                self.assertFalse(self.app.runtime_errors)
                return
            time.sleep(.01)
        self.fail("GUI task timed out")

    def test_mixed_rows_keep_own_kind_and_nested_import_blocked(self) -> None:
        enable_dpi_awareness()
        self.window = tk.Tk()
        self.window.withdraw()
        self.app = Workbench(self.window)
        self.wait()
        video = self.asset("video_file")
        folder = self.asset("image_folder")
        image = self.asset("image_file")
        self.app.import_text(str(video))
        self.wait()
        self.app.material.set("P")
        self.app.import_text(f"{folder}\n{image}")
        self.wait()
        self.assertEqual([row.target_kind for row in self.app.rows], ["video_file", "image_folder", "image_file"])
        self.assertEqual([p.material for p in self.app.preview.plans.values()], ["V", "P", "P"])
        self.app.import_text(str(folder / "原始照片.JPG"))
        self.wait()
        self.assertEqual(len(self.app.rows), 3)
        self.assertIn("父子路径冲突", self.app.feedback.cget("text"))
        self.app.execute()
        self.wait()
        self.assertEqual(self.app.last_batch.succeeded, 3)
        self.app.undo()
        self.wait()
        self.assertTrue(all(record.undone for record in self.app.last_batch.records))

    def test_picture_modes_minimum_layout_all_scales(self) -> None:
        enable_dpi_awareness()
        for scale in (1, 1.25, 1.5):
            os.environ["VIDEO_ID_UI_SCALE"] = str(scale)
            self.window = tk.Tk()
            self.window.withdraw()
            self.app = Workbench(self.window)
            self.app.material.set("P")
            self.window.geometry(f"{round(1160 * scale)}x{round(660 * scale)}")
            for kind in ("image_folder", "image_file"):
                self.app.image_object.set(kind)
                self.app.output.set(str(self.root / "output"))
                self.wait()
                assert_hidden_structure(self, self.app)
                self.assertEqual(self.app.current_kind(), kind)
                expected_label = "添加图片文件夹" if kind == "image_folder" else "导入单张图片"
                self.assertEqual(self.app.import_files_button.cget("text"), expected_label)
                self.assertEqual(self.app.image_options.winfo_manager(), "pack")
            self.app.close()


if __name__ == "__main__":
    unittest.main()
