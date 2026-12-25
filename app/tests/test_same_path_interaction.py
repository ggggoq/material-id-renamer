"""Workbench 输入/输出同路径交互的真实 Tk 回归测试。"""

import os
import sys
import tempfile
import threading
import time
import tkinter as tk
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.gui import Workbench, enable_dpi_awareness
from app.storage import save_config

ROOT = Path(tempfile.gettempdir()) / "test_same_path_interaction"


class SamePathInteractionTests(unittest.TestCase):
    def setUp(self) -> None:
        ROOT.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=ROOT, prefix="case-")
        self.folder = Path(self.temp.name)
        self.env = patch.dict(os.environ, {
            "VIDEO_ID_DATA_DIR": str(self.folder / "state"),
            "VIDEO_ID_HISTORY_PATH": str(self.folder / "state" / "history.json"),
            "VIDEO_ID_CONFIG_PATH": str(self.folder / "state" / "config.json"),
            "VIDEO_ID_UI_SCALE": "1",
        })
        self.env.start()
        self.root: tk.Tk | None = None
        self.app: Workbench | None = None

    def tearDown(self) -> None:
        if self.app is not None and not self.app.closed:
            self.wait_idle()
            self.app.close()
        self.env.stop()
        self.temp.cleanup()
        try:
            ROOT.rmdir()
        except OSError:
            pass

    def launch(self) -> Workbench:
        enable_dpi_awareness()
        self.root = tk.Tk()
        self.root.withdraw()
        self.app = Workbench(self.root)
        self.root.update()
        return self.app

    def wait_idle(self) -> None:
        assert self.root is not None
        assert self.app is not None
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            self.root.update()
            self.assertEqual(self.root.state(), "withdrawn", "同路径交互回归必须始终隐藏")
            self.assertFalse(self.root.winfo_ismapped())
            if not self.app.busy and not self.app.preview_pending:
                self.root.update()
                self.assertEqual(self.app.runtime_errors, [])
                return
            time.sleep(.01)
        self.fail("Tk 后台任务未在截止时间完成")

    def standard_input(self, kind: str, label: str) -> tuple[Path, Path, str, str]:
        """返回输出路径、标准素材路径和 Workbench 类型选择。"""
        base = self.folder / label
        standard_names = {
            "video_file": "K261201-TM-261224-VA01.mp4",
            "image_folder": "K261201-TM-261224-PA01",
            "image_file": "K261201-TM-261224-PA01.jpg",
        }
        source_name = standard_names[kind]
        if kind == "image_folder":
            source = base / "套图 输出" / source_name
            source.mkdir(parents=True)
            (source / "原始照片.JPG").write_bytes(b"isolated-image")
            output = source
            material, image_object = "P", "image_folder"
        else:
            output = base / ("视频 输出" if kind == "video_file" else "单图 输出")
            output.mkdir(parents=True)
            source = output / source_name
            source.write_bytes(b"isolated-media")
            material = "V" if kind == "video_file" else "P"
            image_object = "image_folder" if kind == "video_file" else "image_file"
        return output, source, material, image_object

    def unstandardized_input(self, kind: str, label: str) -> tuple[Path, Path, str, str]:
        """创建可由预览生成标准 ID 的视频、套图或单图。"""
        base = self.folder / label
        source_names = {
            "video_file": "K261201.mp4",
            "image_folder": "K261201_套图",
            "image_file": "K261201.jpg",
        }
        if kind == "image_folder":
            source = base / "套图 输出" / source_names[kind]
            source.mkdir(parents=True)
            (source / "原始照片.JPG").write_bytes(b"isolated-image")
            output = source
            material, image_object = "P", "image_folder"
        else:
            output = base / ("视频 输出" if kind == "video_file" else "单图 输出")
            output.mkdir(parents=True)
            source = output / source_names[kind]
            source.write_bytes(b"isolated-media")
            material = "V" if kind == "video_file" else "P"
            image_object = "image_folder" if kind == "video_file" else "image_file"
        return output, source, material, image_object

    def test_explicit_same_toggle_imports_standard_preview_for_all_kinds(self) -> None:
        app = self.launch()
        for kind in ("video_file", "image_folder", "image_file"):
            with self.subTest(kind=kind):
                if app.rows:
                    app.clear_rows()
                    self.wait_idle()
                output, source, material, image_object = self.standard_input(kind, kind)
                app.material.set(material)
                app.image_object.set(image_object)
                app.same.set(True)
                app.output.set(f'  "{output}"  ')
                self.assertFalse(app.same.get(), "输入非空输出路径应退出原地重命名模式")

                app.same_check.invoke()
                self.assertTrue(app.same.get(), "主动勾选后应保持 same=True")
                self.assertEqual(app.output.get(), str(output))
                self.assertEqual(app.quick.get(), str(output))

                self.wait_idle()
                self.assertEqual(len(app.rows), 1)
                self.assertEqual(app.rows[0].source, source)
                self.assertTrue(app.rows[0].locked, "标准 ID 素材应作为合规跳过项预览")
                self.assertEqual(app.row_views[0]["target"].cget("text"), source.name)
                self.assertIn("已合规跳过 1", app.counts_label.cget("text"))

    def test_explicit_same_toggle_generates_standard_preview_for_all_kinds(self) -> None:
        app = self.launch()
        app.channel.set("TM")
        app.day.set("2026-12-24")
        expected_names = {
            "video_file": "K261201-TM-261224-VA01.mp4",
            "image_folder": "K261201-TM-261224-PA01",
            "image_file": "K261201-TM-261224-PA01.jpg",
        }
        for kind in ("video_file", "image_folder", "image_file"):
            with self.subTest(kind=kind):
                if app.rows:
                    app.clear_rows()
                    self.wait_idle()
                output, source, material, image_object = self.unstandardized_input(kind, kind)
                app.material.set(material)
                app.image_object.set(image_object)
                app.same.set(True)
                app.output.set(f'  "{output}"  ')
                self.assertFalse(app.same.get(), "输入非空输出路径应自动取消原地重命名")

                app.same_check.invoke()
                self.assertTrue(app.same.get())
                self.assertEqual(app.output.get(), str(output))
                self.assertEqual(app.quick.get(), str(output))
                self.wait_idle()

                self.assertEqual(len(app.rows), 1)
                self.assertEqual(app.rows[0].source, source)
                self.assertFalse(app.rows[0].locked)
                self.assertEqual(len(app.preview.plans), 1)
                plan = next(iter(app.preview.plans.values()))
                self.assertEqual(plan.target.name, expected_names[kind])
                self.assertEqual(app.row_views[0]["target"].cget("text"), expected_names[kind])

    def test_repeated_uncheck_and_check_deduplicates_import(self) -> None:
        app = self.launch()
        output, source, material, image_object = self.standard_input("video_file", "dedupe")
        app.material.set(material)
        app.image_object.set(image_object)
        app.output.set(str(output))
        self.assertFalse(app.same.get())

        for _ in range(3):
            app.same_check.invoke()
            self.assertTrue(app.same.get())
            self.wait_idle()
            app.same_check.invoke()
            self.assertFalse(app.same.get())

        app.same_check.invoke()
        self.wait_idle()
        self.assertTrue(app.same.get())
        self.assertEqual(len(app.rows), 1)
        self.assertEqual(app.rows[0].source, source)
        self.assertIn("已加入 0 条 · 重复 1 条", app.feedback.cget("text"))

    def test_empty_output_toggle_preserves_quick_path_without_error(self) -> None:
        app = self.launch()
        app.same.set(False)
        app.output.set("")
        previous_quick = str(self.folder / "previous" / "K261201.mp4")
        app.quick.set(previous_quick)

        app.same_check.invoke()
        self.wait_idle()

        self.assertTrue(app.same.get())
        self.assertEqual(app.quick.get(), previous_quick)
        self.assertEqual(app.rows, [])
        self.assertEqual(app.runtime_errors, [])
        self.assertFalse(app.busy)

    def test_saved_same_true_and_output_do_not_import_on_cold_start(self) -> None:
        output, source, _material, _image_object = self.standard_input("video_file", "cold-start")
        save_config({
            "channel": "TM",
            "same_as_input": True,
            "output_dir": str(output),
            "operation": "copy",
            "material": "V",
            "image_object": "image_folder",
        })

        app = self.launch()
        self.wait_idle()
        self.root.update()

        self.assertTrue(app.same.get())
        self.assertEqual(app.output.get(), str(output))
        self.assertEqual(app.quick.get(), "")
        self.assertEqual(app.rows, [], f"冷启动不应导入配置路径中的素材：{source}")
        self.assertTrue(app.tasks.empty())

    def test_output_focusout_quote_cleanup_does_not_uncheck_or_import(self) -> None:
        app = self.launch()
        output, _source, _material, _image_object = self.standard_input("video_file", "focusout")
        app.quick.set("之前的快速路径")
        app.same.set(True)
        app.output.set(f'  "{output}"  ')
        self.assertFalse(app.same.get(), "编辑非空输出路径应先取消原地重命名")
        app.same.set(True)

        app._output_focus_out(None)
        self.wait_idle()

        self.assertTrue(app.same.get(), "去引号触发的 StringVar trace 不应取消勾选")
        self.assertEqual(app.output.get(), str(output))
        self.assertEqual(app.quick.get(), "之前的快速路径")
        self.assertEqual(app.rows, [], "FocusOut 只清理路径，不应自动导入")
        self.assertEqual(app.runtime_errors, [])

    def test_output_entry_return_imports_when_same_is_checked(self) -> None:
        app = self.launch()
        output, source, material, image_object = self.standard_input("video_file", "return-key")
        app.material.set(material)
        app.image_object.set(image_object)
        app.output.set(str(output))
        self.assertFalse(app.same.get())
        app.same.set(True)
        app.quick.set("之前的快速路径")

        # 隐藏窗口不投递键盘事件，也不请求焦点；确认真实绑定后调用同一处理器。
        self.assertIn("_on_output_return", app.output_entry.bind("<Return>"))
        self.assertEqual(app._on_output_return(None), "break")
        self.assertTrue(app.busy, "Return 应立即进入导入流程")
        self.wait_idle()

        self.assertTrue(app.same.get())
        self.assertEqual(app.quick.get(), str(output))
        self.assertEqual([row.source for row in app.rows], [source])
        self.assertTrue(app.rows[0].locked)
        self.assertEqual(app.row_views[0]["target"].cget("text"), source.name)

    def test_busy_return_does_not_queue_a_second_import(self) -> None:
        app = self.launch()
        output, source, material, image_object = self.standard_input("video_file", "busy")
        app.material.set(material)
        app.image_object.set(image_object)
        app.output.set(str(output))
        app.same.set(True)

        entered = threading.Event()
        release = threading.Event()
        calls = []
        from app.parser import parse_paths as parse_paths_impl

        def delayed_parse(*args, **kwargs):
            calls.append(args)
            entered.set()
            if not release.wait(3):
                raise AssertionError("测试未释放后台导入")
            return parse_paths_impl(*args, **kwargs)

        with patch("app.gui.parse_paths", side_effect=delayed_parse):
            try:
                app._on_same_toggled()
                self.assertTrue(entered.wait(3), "首个后台导入未启动")
                self.assertTrue(app.busy)
                app._on_output_return(None)
                app.import_text(str(source))
                self.assertEqual(len(calls), 1, "busy 期间 Return/再次导入不得排队第二个任务")
            finally:
                release.set()

        self.wait_idle()
        self.assertEqual(len(app.rows), 1)
        self.assertEqual(app.rows[0].source, source)
        self.assertEqual(app.runtime_errors, [])


if __name__ == "__main__":
    unittest.main()
