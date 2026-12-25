"""真实 Tk 主循环测试；所有素材、配置、台账均位于批准临时目录。"""

import os
import sys
import tempfile
import threading
import time
import tkinter as tk
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.controller import FileRow, Settings, clean_path, guess_method, preview_rows
from app.gui import Workbench, centered_geometry, enable_dpi_awareness
from app.parser import normalized_path
from app.tests.hidden_tk_helpers import assert_hidden_structure

ROOT = Path(tempfile.gettempdir()) / "test_video_id_gui"


class GuiTests(unittest.TestCase):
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
        enable_dpi_awareness()
        self.root = tk.Tk()
        self.root.withdraw()
        self.app = Workbench(self.root)
        self.root.update()

    def tearDown(self) -> None:
        if not self.app.closed:
            self.wait_idle()
            self.app.close()
        self.env.stop()
        self.temp.cleanup()
        try:
            ROOT.rmdir()
        except OSError:
            pass

    def wait_idle(self) -> None:
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            self.root.update()
            self.assertEqual(self.root.state(), "withdrawn", "兼容 Tk 回归必须始终隐藏")
            self.assertFalse(self.root.winfo_ismapped())
            if not self.app.busy and not self.app.preview_pending:
                self.root.update()
                self.assertEqual(self.app.runtime_errors, [])
                return
            time.sleep(.01)
        self.fail("Tk 后台任务未在截止时间完成")

    def source(self, name: str = "K261201.mp4") -> Path:
        path = self.folder / "input" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"isolated-video")
        return path

    def load(self, *names: str) -> list[Path]:
        paths = [self.source(name) for name in names]
        self.app.import_text("\n".join(f'"{path}"' for path in paths))
        self.wait_idle()
        return paths

    def assert_layout(self) -> None:
        assert_hidden_structure(self, self.app)

    def test_clean_launch_and_minimum_layout(self) -> None:
        self.assertEqual(self.root.title(), "素材id命名工具")
        self.assertEqual(self.app.rows, [])
        self.assertEqual(self.app.execute_button.cget("state"), "disabled")
        self.assert_layout()
        self.root.geometry("1160x660")
        self.root.update()
        self.assert_layout()
        self.assertEqual(int(self.app.rail.cget("width")), 304)

    def test_execute_button_readable_in_all_enable_states(self) -> None:
        self.assertEqual(self.app.execute_button.cget("bg"), "#E2E8F0")
        self.assertEqual(self.app.execute_button.cget("disabledforeground"), "#64748B")
        self.load("K261201.mp4")
        self.assertEqual(self.app.execute_button.cget("bg"), "#1D4ED8")
        self.assertEqual(self.app.execute_button.cget("fg"), "#FFFFFF")
        self.app.schedule_preview()
        self.assertEqual(self.app.execute_button.cget("bg"), "#E2E8F0")
        self.wait_idle()
        self.app._set_busy(True)
        self.assertEqual(self.app.execute_button.cget("bg"), "#E2E8F0")
        self.app._set_busy(False)
        self.assertEqual(self.app.execute_button.cget("bg"), "#1D4ED8")
        self.app.clear_rows()
        self.wait_idle()
        self.assertEqual(self.app.execute_button.cget("bg"), "#E2E8F0")

    def test_batch_h_copy_tracks_material_without_changing_rows(self) -> None:
        self.load("K261201.mp4")
        self.assertEqual(self.app.batch_h_button.cget("text"), "混剪 H")
        self.app.material.set("P")
        self.root.update()
        self.assertEqual(self.app.batch_h_button.cget("text"), "混修 H")
        self.assertEqual(self.app.row_views[0]["buttons"]["H"].cget("text"), "混剪 H")
        self.app.image_object.set("image_file")
        self.assertEqual(self.app.batch_h_button.cget("text"), "混修 H")
        self.app.material.set("V")
        self.assertEqual(self.app.batch_h_button.cget("text"), "混剪 H")

    def test_csv_dialog_uses_material_ledger_default(self) -> None:
        with patch("app.gui.filedialog.asksaveasfilename", return_value="") as dialog:
            self.app.save_ledger()
        self.assertEqual(dialog.call_args.kwargs["initialfile"], "素材发号台账.csv")

    def test_small_1080p_high_dpi_startup_with_taskbar(self) -> None:
        self.app.close()
        os.environ["VIDEO_ID_UI_SCALE"] = "1.5"
        self.root = tk.Tk()
        self.root.withdraw()
        with patch("app.gui.desktop_work_area", return_value=((0, 0, 1920, 1040), (24, 58))):
            self.app = Workbench(self.root)
        self.app.material.set("P")
        self.app.output.set(str(self.folder / "output"))
        self.wait_idle()
        requested_height = int(self.root.geometry().split("+")[0].split("x")[1])
        self.assertEqual(requested_height, 966)
        self.assert_layout()
        requested_y = centered_geometry(1.5, (0, 0, 1920, 1040), (24, 58))[3]
        self.assertLessEqual(requested_y + requested_height + 58, 1040)
        self.assertGreaterEqual(requested_y, 0)

    def test_output_always_visible_and_quoted_auto_mode(self) -> None:
        self.assertTrue(self.app.same.get())
        self.app.output.set(f'  "{self.folder / "output"}"  ')
        self.assertFalse(self.app.same.get())
        self.app._output_focus_out(None)
        self.assertEqual(self.app.output.get(), str(self.folder / "output"))
        self.wait_idle()
        self.assert_layout()
        self.app.same.set(True)
        self.wait_idle()
        self.assert_layout()
        self.assertEqual(self.app.output_modes.winfo_manager(), "")
        with patch("app.gui.filedialog.askdirectory", return_value=str(self.folder / "picked")):
            self.app.pick_output()
        self.wait_idle()
        self.assertFalse(self.app.same.get())
        self.assertEqual(self.app.output_modes.winfo_manager(), "pack")

    def test_date_platform_and_sku_inline_live_preview(self) -> None:
        self.load("K261201.mp4")
        self.app.channel.set("JZ")
        self.app.day.set("2026-12-24")
        self.app.row_views[0]["sku"].set(" ab123456 ")
        self.wait_idle()
        plan = next(iter(self.app.preview.plans.values()))
        self.assertEqual(plan.target.name, "AB123456-JZ-261224-VA01.mp4")
        self.app.day.set("2026-02-30")
        self.wait_idle()
        self.assertEqual(len(self.app.preview.plans), 0)
        self.assertEqual(self.app.execute_button.cget("state"), "disabled")
        self.app.day.set("2026-12-24")
        self.wait_idle()
        self.assertEqual(len(self.app.preview.plans), 1)

    def test_guess_methods_locked_rows_and_missing_sku(self) -> None:
        self.load("K261201_实拍.mp4", "K261201_AI+实拍.mp4", "K261201_混剪.mp4",
                  "IMG_8842.mp4", "K261201-SY-261222-VS01.mp4")
        self.assertEqual([r.method for r in self.app.rows], ["S", "H", "H", "A", "S"])
        self.assertTrue(self.app.rows[-1].locked)
        self.assertEqual(self.app.row_views[-1]["entry"].cget("state"), "readonly")
        self.assertEqual(self.app.row_views[-1]["buttons"]["S"].cget("state"), "disabled")
        self.assertEqual(len(self.app.preview.errors), 1)
        self.assertIn("缺款号", self.app.summary.cget("text"))
        self.app.batch_sku.set("K261201")
        self.app.fill_sku()
        self.wait_idle()
        self.assertEqual(len(self.app.preview.errors), 0)

    def test_selection_batch_and_remove(self) -> None:
        self.load("K261201.mp4", "K261201 (1).mp4")
        self.app.invert_selection()
        self.wait_idle()
        self.assertEqual(len(self.app.preview.plans), 0)
        self.app.select_all_var.set(True)
        self.app.select_all()
        self.app.batch_method("H")
        self.wait_idle()
        self.assertEqual([p.method for p in self.app.preview.plans.values()], ["H", "H"])
        self.app._remove(self.app.rows[0])
        self.wait_idle()
        self.assertEqual(len(self.app.rows), 1)
        self.app.clear_rows()
        self.wait_idle()
        self.assertEqual(self.app.empty.winfo_manager(), "place")
        self.assertIn("列表为空", self.app.empty.cget("text"))

    def test_copy_execute_undo_ledger_and_open_directory(self) -> None:
        paths = self.load("K261201.mp4", "K261201 (1).mp4")
        self.app.output.set(str(self.folder / "output"))
        self.wait_idle()
        self.app.execute()
        self.wait_idle()
        self.assertEqual(self.app.last_batch.succeeded, 2)
        self.assertTrue(all(path.exists() for path in paths))
        self.assertTrue(all(row.locked for row in self.app.rows))
        self.assertTrue(all(view["entry"].cget("state") == "readonly" for view in self.app.row_views))
        self.app.copy_ledger()
        self.assertEqual(len(self.root.clipboard_get().splitlines()[0].split("\t")), 16)
        with patch("app.gui.os.startfile") as open_mock:
            self.app.open_output()
            open_mock.assert_called_once_with(str(self.folder / "output"))
        with patch("app.gui.filedialog.asksaveasfilename", return_value=str(self.folder / "ledger.csv")):
            self.app.save_ledger()
        self.wait_idle()
        self.assertTrue((self.folder / "ledger.csv").read_bytes().startswith(b"\xef\xbb\xbf"))
        self.app.undo()
        self.wait_idle()
        self.assertTrue(all(record.undone for record in self.app.last_batch.records))
        self.assertTrue(all(path.exists() for path in paths))
        self.assertFalse(any((self.folder / "output").iterdir()))

    def test_missing_sku_is_explicitly_skipped_and_worker_never_reads_tk(self) -> None:
        self.load("K261201.mp4", "IMG_8842.mp4")
        main_thread = threading.get_ident()

        def guarded(function):
            def invoke(variable, *args):
                if threading.get_ident() != main_thread:
                    raise AssertionError("工作线程读写 Tk Variable")
                return function(variable, *args)
            return invoke

        # StringVar/BooleanVar 各自覆写 get，不能仅拦截 Variable.get。
        with ExitStack() as stack:
            for variable_type in (tk.Variable, tk.StringVar, tk.BooleanVar, tk.IntVar, tk.DoubleVar):
                for method in ("get", "set"):
                    stack.enter_context(patch.object(variable_type, method, guarded(getattr(variable_type, method))))
            self.app.execute()
            self.wait_idle()
        self.assertEqual(self.app.last_batch.succeeded, 1)
        self.assertTrue((self.folder / "input" / "IMG_8842.mp4").exists())
        self.assertIn("跳过 1", self.app.feedback.cget("text"))

    def test_paste_is_nonblocking_and_busy_close_is_rejected(self) -> None:
        self.app.toggle_paste()
        self.root.update()
        self.assertEqual(self.app.paste_panel.winfo_manager(), "pack")
        self.assertIsNone(self.root.grab_current())
        self.app.toggle_paste()
        self.assertEqual(self.app.paste_panel.winfo_manager(), "")
        self.app._set_busy(True)
        self.app.close()
        self.assertFalse(self.app.closed)
        self.assertIn("等待", self.app.feedback.cget("text"))
        self.app._set_busy(False)

    def test_row_alignment_and_long_name_preview(self) -> None:
        # 最大合法款号为 20 字符，旧样例 21 字符实际只验证了错误占位文本。
        self.load("A1234567890123456789.mp4")
        self.app.rows[0].sku = "A1234567890123456789"
        self.app.schedule_preview()
        self.wait_idle()
        self.root.geometry("1160x660")
        self.root.update()
        view = self.app.row_views[0]
        # 真实布局处理器可在隐藏窗口上运行；断言其 place 配置而非映射像素。
        self.app._layout_table()
        self.assertEqual(view["entry"].place_info()["x"], self.app.header_labels[2].place_info()["x"])
        self.assertEqual(view["target"].place_info()["x"], self.app.header_labels[4].place_info()["x"])
        self.assertEqual(int(view["frame"].cget("height")), 72)
        font = __import__("tkinter.font", fromlist=["Font"]).Font(font=view["target"].cget("font"))
        self.assertLessEqual(font.measure(view["target"].cget("text")), int(view["target"].place_info()["width"]))
        self.assertEqual(view["target"].cget("text"), next(iter(self.app.preview.plans.values())).target.name)

    def test_125_and_150_percent_minimum_layout(self) -> None:
        self.app.close()
        for scale in (1.25, 1.5):
            with self.subTest(scale=scale):
                os.environ["VIDEO_ID_UI_SCALE"] = str(scale)
                self.root = tk.Tk()
                self.root.withdraw()
                self.app = Workbench(self.root)
                self.root.geometry(f"{round(1160 * scale)}x{round(660 * scale)}")
                self.root.update()
                self.assert_layout()
                self.assertEqual(self.app.invert_button.pack_info()["padx"],
                                 (self.app.p(6), self.app.p(10)))
                self.app.output.set(str(self.folder / "output"))
                self.wait_idle()
                self.assert_layout()
                self.app.close()


class ControllerTests(unittest.TestCase):
    def test_path_cleanup_and_method_precedence(self) -> None:
        self.assertEqual(clean_path(' "\\\\example-server\\素材" '), r"\\example-server\素材")
        self.assertEqual(guess_method("K261201_AI＋实拍.mp4"), "H")
        self.assertEqual(guess_method("K261201_实拍.mp4"), "S")
        self.assertEqual(guess_method("K261201-TM-261222-VH01.mp4"), "H")


class WindowGeometryTests(unittest.TestCase):
    @unittest.skip("隐藏 Tk 不验证最终像素裁切/占位文字容纳；正式前端布局改由 Edge 无头验收，禁止映射桌面窗")
    def test_rendered_pixel_bounds_require_headless_frontend_acceptance(self) -> None:
        """明确保留已退出本套件的映射像素验收边界，不冒充同等覆盖。"""

    def test_centered_on_offset_work_area(self) -> None:
        for scale in (1, 1.25, 1.5):
            area, chrome = (48, 32, 2400, 1440), (16, 39)
            width, height, x, y, minimum_width, minimum_height = centered_geometry(scale, area, chrome)
            self.assertEqual(minimum_width, round(1160 * scale))
            self.assertEqual(minimum_height, round(660 * scale))
            self.assertGreaterEqual(x, area[0])
            self.assertGreaterEqual(y, area[1])
            self.assertLessEqual(x + width + chrome[0], area[2])
            self.assertLessEqual(y + height + chrome[1], area[3])
            self.assertLessEqual(abs((x - area[0]) - (area[2] - x - width - chrome[0])), 1)
            self.assertLessEqual(abs((y - area[1]) - (area[3] - y - height - chrome[1])), 1)

    def test_1080p_150_percent_excludes_taskbar_and_window_frame(self) -> None:
        width, height, x, y, min_width, min_height = centered_geometry(1.5, (0, 0, 1920, 1040), (24, 58))
        self.assertEqual((width, height, min_width, min_height), (1860, 966, 1740, 966))
        self.assertEqual(y, 8)
        self.assertLessEqual(y + height + 58, 1040)


if __name__ == "__main__":
    unittest.main()
