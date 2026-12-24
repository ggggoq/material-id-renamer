"""显式开启的真实客户端自检；正常启动无测试文件、无自动操作。"""

import ctypes
import json
import os
import struct
import time
import tkinter.font as tkfont
import zlib
from pathlib import Path
from typing import Any

from .export import export_csv, to_tsv
from .gui import COLORS, OUTPUT_PLACEHOLDER, Workbench
from .executor import _fingerprint
from .parser import normalized_path


def capture_bmp(app: Workbench, path: Path, *, outer: bool = False) -> None:
    """通过 Windows GDI 捕获真实客户端，不引入图像依赖。"""
    from ctypes import wintypes as wt
    user, gdi = ctypes.windll.user32, ctypes.windll.gdi32
    # 模式切换后先处理真实 WM_PAINT，避免截图读到几何变化前的旧像素。
    app.root.update()
    hwnd = app.root.winfo_id()
    if outer:
        user.GetAncestor.argtypes, user.GetAncestor.restype = [wt.HWND, wt.UINT], wt.HWND
        hwnd = user.GetAncestor(hwnd, 2) or hwnd
    user.RedrawWindow.argtypes = [wt.HWND, ctypes.c_void_p, ctypes.c_void_p, wt.UINT]
    user.UpdateWindow.argtypes = [wt.HWND]
    user.RedrawWindow(hwnd, None, None, 0x0185)
    user.UpdateWindow(hwnd)
    app.root.update_idletasks()
    user.GetDC.argtypes, user.GetDC.restype = [wt.HWND], wt.HDC
    user.ReleaseDC.argtypes = [wt.HWND, wt.HDC]
    gdi.CreateCompatibleDC.argtypes, gdi.CreateCompatibleDC.restype = [wt.HDC], wt.HDC
    gdi.CreateCompatibleBitmap.argtypes, gdi.CreateCompatibleBitmap.restype = [wt.HDC, ctypes.c_int, ctypes.c_int], wt.HBITMAP
    gdi.SelectObject.argtypes, gdi.SelectObject.restype = [wt.HDC, wt.HGDIOBJ], wt.HGDIOBJ
    gdi.BitBlt.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.HDC, ctypes.c_int, ctypes.c_int, wt.DWORD]
    gdi.GetDIBits.argtypes = [wt.HDC, wt.HBITMAP, wt.UINT, wt.UINT, ctypes.c_void_p, ctypes.c_void_p, wt.UINT]
    gdi.DeleteObject.argtypes = [wt.HGDIOBJ]
    gdi.DeleteDC.argtypes = [wt.HDC]
    width, height = app.root.winfo_width(), app.root.winfo_height()
    if outer:
        rect = wt.RECT()
        user.GetWindowRect.argtypes, user.GetWindowRect.restype = [wt.HWND, ctypes.POINTER(wt.RECT)], wt.BOOL
        if not user.GetWindowRect(hwnd, ctypes.byref(rect)):
            raise OSError("无法读取窗口外框")
        width, height = rect.right - rect.left, rect.bottom - rect.top
        user.GetWindowDC.argtypes, user.GetWindowDC.restype = [wt.HWND], wt.HDC
        dc = user.GetWindowDC(hwnd)
    else:
        dc = user.GetDC(hwnd)
    memory = gdi.CreateCompatibleDC(dc)
    bitmap = gdi.CreateCompatibleBitmap(dc, width, height)
    previous = gdi.SelectObject(memory, bitmap)
    try:
        if not gdi.BitBlt(memory, 0, 0, width, height, dc, 0, 0, 0x00CC0020):
            raise OSError("GDI BitBlt 截图失败")
        gdi.SelectObject(memory, previous)
        stride = ((width * 24 + 31) // 32) * 4
        size = stride * height
        info = struct.pack("<IiiHHIIiiII", 40, width, height, 1, 24, 0, size, 0, 0, 0, 0)
        buffer, header = ctypes.create_string_buffer(size), ctypes.create_string_buffer(info)
        if not gdi.GetDIBits(memory, bitmap, 0, height, buffer, header, 0):
            raise OSError("GDI GetDIBits 截图失败")
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.suffix.lower() == ".png":
            def chunk(kind: bytes, data: bytes) -> bytes:
                return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
            rows = []
            for y in reversed(range(height)):
                bgr = buffer.raw[y * stride:y * stride + width * 3]
                rgb = bytearray(width * 3)
                rgb[0::3], rgb[1::3], rgb[2::3] = bgr[2::3], bgr[1::3], bgr[0::3]
                rows.append(b"\0" + rgb)
            png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
                   + chunk(b"IDAT", zlib.compress(b"".join(rows))) + chunk(b"IEND", b""))
            path.write_bytes(png)
        else:
            path.write_bytes(struct.pack("<2sIHHI", b"BM", 54 + size, 0, 0, 54) + info + buffer.raw)
    finally:
        gdi.DeleteObject(bitmap)
        gdi.DeleteDC(memory)
        user.ReleaseDC(hwnd, dc)


def window_icon_metrics(app: Workbench) -> dict[str, Any]:
    """记录真实顶层 HWND 的 WM_GETICON / 类图标句柄，不仅检查 Python 属性。"""
    from ctypes import wintypes as wt
    image = getattr(app, "_icon_image", None)
    result = dict(photo_size=[image.width(), image.height()] if image is not None else None,
                  native_icon_nonempty=False, native_window_title="", handles={})
    if os.name != "nt":
        return result
    user = ctypes.windll.user32
    user.GetAncestor.argtypes, user.GetAncestor.restype = [wt.HWND, wt.UINT], wt.HWND
    hwnd = user.GetAncestor(app.root.winfo_id(), 2) or app.root.winfo_id()
    user.SendMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
    user.SendMessageW.restype = ctypes.c_ssize_t
    get_class_icon = user.GetClassLongPtrW if ctypes.sizeof(ctypes.c_void_p) == 8 else user.GetClassLongW
    get_class_icon.argtypes, get_class_icon.restype = [wt.HWND, ctypes.c_int], ctypes.c_size_t
    handles = {name: int(user.SendMessageW(hwnd, 0x007F, kind, 0))
               for name, kind in (("wm_small", 0), ("wm_big", 1), ("wm_small2", 2))}
    handles.update(class_small=int(get_class_icon(hwnd, -34)), class_big=int(get_class_icon(hwnd, -14)))
    user.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
    user.GetWindowTextW.restype = ctypes.c_int
    title = ctypes.create_unicode_buffer(512)
    user.GetWindowTextW(hwnd, title, len(title))
    result.update(hwnd=int(hwnd), handles=handles, native_icon_nonempty=any(handles.values()),
                  native_window_title=title.value)
    return result


def layout_metrics(app: Workbench) -> dict[str, Any]:
    root = app.root
    root.update_idletasks()
    critical = {
        "output_entry": app.output_entry, "pick_output": app.pick_output_button,
        "same_checkbox": app.same_check, "date_entry": app.date_entry,
        "execute": app.execute_button, "batch_sku": app.batch_entry,
        "undo": app.undo_button, "copy_ledger": app.copy_button,
        "export": app.export_button, "open_output": app.open_button,
        "table": app.canvas, "template": app.template, "summary": app.summary,
        "template_hint": app.template_hint,
        "batch_h": app.batch_h_button, "invert_selection": app.invert_button,
    }
    critical.update({f"material_{code}": button for code, button in app.material_buttons.items()})
    if app.material.get() == "P":
        critical.update({f"image_object_{kind}": button for kind, button in app.image_buttons.items()})
    controls = {}
    for name, widget in critical.items():
        x, y = widget.winfo_rootx() - root.winfo_rootx(), widget.winfo_rooty() - root.winfo_rooty()
        width, height = widget.winfo_width(), widget.winfo_height()
        controls[name] = dict(x=x, y=y, width=width, height=height, visible=bool(widget.winfo_ismapped()),
                              within_client=x >= 0 and y >= 0 and x + width <= root.winfo_width() + 1 and y + height <= root.winfo_height() + 1)
    placeholder_width = tkfont.Font(font=app.output_placeholder.cget("font")).measure(OUTPUT_PLACEHOLDER)
    button_fit = {}
    for name, widget in critical.items():
        if widget.winfo_class() in ("Button", "Checkbutton", "Label") and widget.cget("text"):
            measured = tkfont.Font(font=widget.cget("font")).measure(widget.cget("text"))
            extra = app.p(22) if widget.winfo_class() == "Checkbutton" else app.p(8)
            button_fit[name] = measured + extra <= widget.winfo_width()
    outer_left = root.winfo_rootx() - app.window_chrome[0] // 2
    outer_top = root.winfo_rooty() - (app.window_chrome[1] - app.window_chrome[0] // 2)
    outer_right = outer_left + root.winfo_width() + app.window_chrome[0]
    outer_bottom = outer_top + root.winfo_height() + app.window_chrome[1]
    left, top, right, bottom = app.work_area
    return dict(window_title=root.title(), window_icon=window_icon_metrics(app),
                width=root.winfo_width(), height=root.winfo_height(), scale=app.scale,
                work_area=app.work_area, window_outer_bounds=(outer_left, outer_top, outer_right, outer_bottom),
                window_within_work_area=(outer_left >= left and outer_top >= top and
                                         outer_right <= right and outer_bottom <= bottom),
                select_invert_gap=app.invert_button.winfo_x() - app.all_check.winfo_x() - app.all_check.winfo_width(),
                batch_h_text=app.batch_h_button.cget("text"),
                execute_button_colors=dict(state=app.execute_button.cget("state"), bg=app.execute_button.cget("bg"),
                                           fg=app.execute_button.cget("fg"),
                                           disabledforeground=app.execute_button.cget("disabledforeground")),
                rail_width=app.rail.winfo_width(), row_height=app.p(72),
                output_controls_always_visible=bool(app.output_entry.winfo_ismapped() and app.pick_output_button.winfo_ismapped()),
                placeholder_width=placeholder_width, placeholder_available=app.output_entry.winfo_width() - app.p(12),
                placeholder_fits=placeholder_width <= app.output_entry.winfo_width() - app.p(12),
                controls=controls, button_text_fits=button_fit, row_count=len(app.rows),
                ready_count=len(app.preview.plans), colors=COLORS, runtime_errors=list(app.runtime_errors))


class SmokeRunner:
    def __init__(self, app: Workbench, output: Path, folder: Path | None,
                 capture: Path | None, exercise: bool) -> None:
        self.app, self.output, self.folder = app, output, folder
        self.capture, self.exercise = capture, exercise
        self.report: dict[str, Any] = {"checks": [], "operations": [], "ok": False}
        self.started = time.monotonic()
        self.phase = "load"
        self.mode = 0
        self.modes = ("copy", "rename", "move")
        self.originals: dict[str, Any] = {}

    def start(self) -> None:
        self.app.root.after(500, self.tick)

    def check(self, condition: bool, name: str) -> None:
        self.report["checks"].append(dict(name=name, passed=bool(condition)))
        if not condition:
            raise AssertionError(name)

    def tick(self) -> None:
        app = self.app
        try:
            if time.monotonic() - self.started > 90:
                raise TimeoutError(f"真实客户端自检超时，阶段：{self.phase}")
            if self.phase == "load":
                self.check(app.root.title() == "素材id命名工具", "窗口标题精确为素材id命名工具")
                self.report["initial_layout"] = layout_metrics(app)
                icon = self.report["initial_layout"]["window_icon"]
                self.check(icon["photo_size"] == [64, 64], "真实 PhotoImage 图标为64×64")
                self.check(icon["native_icon_nonempty"], "真实 Windows 顶层窗口图标句柄非空")
                self.check(icon["native_window_title"] == "素材id命名工具", "真实 Windows 标题准确")
                self.check(not app.rows, "正常启动零预填测试数据")
                if self.folder:
                    if self.exercise:
                        app.material.set("V")
                    app.import_text(str(self.folder / "videos") if self.exercise else str(self.folder))
                self.phase = "loaded"
            elif app.busy or app.preview_pending:
                pass
            elif self.phase == "loaded":
                self.report["loaded_layout"] = layout_metrics(app)
                if self.capture:
                    capture_bmp(app, self.capture)
                    self.report["capture"] = str(self.capture)
                    outer_capture = self.capture.with_name(self.capture.stem + "-outer.png")
                    capture_bmp(app, outer_capture, outer=True)
                    self.report["capture_outer"] = str(outer_capture)
                if not self.exercise:
                    self.finish()
                    return
                self.check(bool(os.environ.get("VIDEO_ID_DATA_DIR")), "实际操作必须隔离状态目录")
                self.check(bool(self.folder and self.folder.resolve().is_relative_to(Path(__import__("tempfile").gettempdir()).resolve())),
                           "实际操作必须限于批准临时目录")
                self.check(len(app.rows) >= 3, "测试素材成功导入")
                app.material.set("P")
                app.image_object.set("image_folder")
                app.import_text(f'{self.folder / "pictures" / "K261201_套图"}\n{self.folder / "singles" / "K261201.jpg"}')
                self.phase = "mixed"
            elif self.phase == "mixed":
                self.check({r.target_kind for r in app.rows} == {"video_file", "image_folder", "image_file"},
                           "混合导入三类实体且保留自身类型")
                self.originals = {normalized_path(row.source): _fingerprint(row.source) for row in app.rows if not row.locked}
                if self.capture:
                    capture_bmp(app, self.capture.with_name(self.capture.stem + "-mixed.png"))
                app.output.set(f'  "{self.folder.parent / "output"}"  ')
                self.check(not app.same.get(), "输入带引号地址自动切换自定义输出")
                app._output_focus_out(None)
                self.check('"' not in app.output.get(), "输出路径首尾引号自动剥离")
                app.same.set(True)
                self.check(app.output_entry.winfo_ismapped() and app.pick_output_button.winfo_ismapped(),
                           "重新勾选原地改名后输出输入框及选择按钮仍可见")
                app.day.set("2026-02-30")
                self.phase = "invalid_date"
            elif self.phase == "invalid_date":
                self.check(not app.preview.plans, "无效日期阻止执行")
                app.day.set("2026-12-24")
                app.channel.set("SY")
                app.batch_sku.set("QW123456")
                app.fill_sku()
                app.batch_method("H")
                self.phase = "configured"
            elif self.phase == "configured":
                self.check(all(p.channel == "SY" and p.method == "H" for p in app.preview.plans.values()),
                           "平台、行内款号及批量方式实时联动")
                self._prepare_operation()
            elif self.phase == "ready":
                self.check(bool(app.preview.plans), "存在可执行计划")
                if self.mode == 0:
                    self.check(any("子目录已有PH07" in hint for hint in app.preview.hints.values()),
                               "真实子目录已有PH07，套图/单图从PH08共用顺延")
                    if self.capture:
                        app.canvas.yview_moveto(1)
                        capture_bmp(app, self.capture.with_name(self.capture.stem + "-configured.png"))
                        app.canvas.yview_moveto(0)
                self.check({p.target_kind for p in app.preview.plans.values()} ==
                           {"video_file", "image_folder", "image_file"}, "每批均包含三类实体")
                app.execute()
                self.phase = "executed"
            elif self.phase == "executed":
                result = app.last_batch
                self.check(bool(result and result.succeeded and not result.failed and not result.errors),
                           f"{self.modes[self.mode]} 实际执行成功")
                assert result is not None
                self.report["operations"].append(dict(operation=self.modes[self.mode], succeeded=result.succeeded,
                                                     target_kinds=[r.target_kind for r in result.records],
                                                     targets=[str(r.target) for r in result.records]))
                self.check(all(r.target.exists() for r in result.records if r.status == "success"), "实际输出文件/目录存在")
                self.check(all(_fingerprint(r.target) == self.originals[normalized_path(r.source)]
                               for r in result.records if r.status == "success"),
                           "套图内部名称/目录/字节/时间戳及全部文件内容原样不动")
                self.check(len(to_tsv(app.ledger).splitlines()[0].split("\t")) == 16, "台账完整16列含素材与对象")
                app.copy_ledger()
                self.check(app.root.clipboard_get().startswith("序号\t款号\t归属渠道"), "GUI 剪贴板含完整台账")
                export_csv(app.ledger, self.folder.parent / f"ledger-{self.mode}.csv")
                app.undo()
                self.phase = "undone"
            elif self.phase == "undone":
                assert app.last_batch is not None
                self.check(all(r.undone for r in app.last_batch.records if r.status == "success"),
                           f"{self.modes[self.mode]} 实际撤销成功")
                self.check(all(r.source.exists() and not r.target.exists() for r in app.last_batch.records
                                if r.status == "success"), "撤销恢复源素材且清除新目标")
                self.check(all(_fingerprint(r.source) == self.originals[normalized_path(r.source)]
                               for r in app.last_batch.records if r.status == "success"), "撤销后所有源内容原样恢复")
                self.mode += 1
                if self.mode < len(self.modes):
                    self._prepare_operation()
                else:
                    self.finish()
                    return
        except Exception:
            import traceback
            self.report["error"] = traceback.format_exc()
            self.finish()
            return
        app.root.after(70, self.tick)

    def _prepare_operation(self) -> None:
        mode = self.modes[self.mode]
        self.app.same.set(mode == "rename")
        if mode != "rename":
            self.app.operation.set(mode)
        self.app.schedule_preview()
        self.phase = "ready"

    def finish(self) -> None:
        self.report["final_layout"] = layout_metrics(self.app)
        self.report["elapsed_seconds"] = round(time.monotonic() - self.started, 3)
        metrics = self.report["final_layout"]
        layout_ok = (metrics["output_controls_always_visible"] and metrics["placeholder_fits"]
                     and metrics["window_title"] == "素材id命名工具"
                     and metrics["window_icon"]["photo_size"] == [64, 64]
                     and metrics["window_icon"]["native_icon_nonempty"]
                     and metrics["window_icon"]["native_window_title"] == "素材id命名工具"
                     and metrics["window_within_work_area"]
                     and metrics["select_invert_gap"] >= self.app.p(6)
                     and all(c["visible"] and c["within_client"] for c in metrics["controls"].values())
                     and all(metrics["button_text_fits"].values()))
        self.report["ok"] = (not self.report.get("error") and not self.app.runtime_errors and layout_ok
                             and all(c["passed"] for c in self.report["checks"]))
        self.output.parent.mkdir(parents=True, exist_ok=True)
        self.output.write_text(json.dumps(self.report, ensure_ascii=False, indent=2), encoding="utf-8")
        self.app.close()
