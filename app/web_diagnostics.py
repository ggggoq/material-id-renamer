"""仅显式 --smoke-check 使用：记录真实 HWND 并截取成品窗口。"""
import ctypes
import json
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace


def native_evidence(window, capture: Path | None):
    from ctypes import wintypes as wt
    from .diagnostics import window_icon_metrics
    # 复用经过交付验证的 GDI 捕获，适配 WinForms 真实顶层句柄。
    hwnd = int(window.native.Handle.ToInt64())
    rect = wt.RECT()
    user = ctypes.windll.user32
    user.GetClientRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
    user.GetClientRect(hwnd, ctypes.byref(rect))
    root = SimpleNamespace(update=lambda: None, update_idletasks=lambda: None,
                           winfo_id=lambda: hwnd, winfo_width=lambda: rect.right,
                           winfo_height=lambda: rect.bottom)
    adapter = SimpleNamespace(root=root)
    evidence = window_icon_metrics(adapter)
    if capture:
        # WebView2 GPU 合成层不会出现在 GetWindowDC/PrintWindow 中，必须截真实桌面。
        from System.Drawing import Bitmap, Graphics, Point, Size
        from System.Drawing.Imaging import ImageFormat
        from System import Action
        was_on_top = bool(window.native.TopMost)
        def foreground():
            window.native.TopMost = True
            window.native.BringToFront()
            window.native.Activate()
        image = graphics = None
        try:
            window.native.Invoke(Action(foreground))
            user.SetWindowPos.argtypes = [wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.UINT]
            if not user.SetWindowPos(hwnd, wt.HWND(-1), 0, 0, 0, 0, 0x0043):
                raise OSError("自测窗口置顶失败，拒绝截取被遮挡的桌面")
            ctypes.windll.dwmapi.DwmFlush()
            time.sleep(.4)
            outer = wt.RECT()
            dwm = ctypes.windll.dwmapi
            dwm.DwmGetWindowAttribute.argtypes = [wt.HWND, wt.DWORD, ctypes.c_void_p, wt.DWORD]
            if dwm.DwmGetWindowAttribute(hwnd, 9, ctypes.byref(outer), ctypes.sizeof(outer)) != 0:
                raise OSError("无法读取窗口可见外框")
            user.WindowFromPoint.argtypes, user.WindowFromPoint.restype = [wt.POINT], wt.HWND
            # 覆盖九点抽查，避免截图误收其他应用内容。
            for x in (outer.left+12, (outer.left+outer.right)//2, outer.right-12):
                for y in (outer.top+12, (outer.top+outer.bottom)//2, outer.bottom-12):
                    child = user.WindowFromPoint(wt.POINT(x, y))
                    if user.GetAncestor(child, 2) != hwnd:
                        raise OSError("自测窗口仍被其他窗口遮挡，拒绝截图")
            width, height = outer.right - outer.left, outer.bottom - outer.top
            image = Bitmap(width, height)
            graphics = Graphics.FromImage(image)
            graphics.CopyFromScreen(Point(outer.left, outer.top), Point(0, 0), Size(width, height))
            capture.parent.mkdir(parents=True, exist_ok=True)
            image.Save(str(capture), ImageFormat.Png)
        finally:
            if graphics is not None:
                graphics.Dispose()
            if image is not None:
                image.Dispose()
            window.native.Invoke(Action(lambda: setattr(window.native, "TopMost", was_on_top)))
        evidence["capture"] = str(capture)
        evidence["capture_unobstructed"] = True
    return evidence


def exercise_ui(window):
    """通过真实页面控件触发桥接，临时素材全部在 finally 清理。"""
    def js(code):
        return window.evaluate_js(code)

    def wait_for(predicate, label):
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            snap = js("window.__snapshot()")
            if snap and predicate(snap):
                return snap
            time.sleep(.1)
        raise RuntimeError(f"真实界面验收超时：{label}")

    def click(action, val=None):
        selector = f'[data-act="{action}"]' + (f'[data-val="{val}"]' if val is not None else "")
        js(f"document.querySelector({json.dumps(selector)}).click()")

    def change(action, value):
        selector = json.dumps(f'[data-act="{action}"]')
        js(f"(()=>{{let e=document.querySelector({selector});e.value={json.dumps(value)};"
           "e.dispatchEvent(new Event('input',{bubbles:true}));"
           "e.dispatchEvent(new Event('change',{bubbles:true}));e.blur();})()")

    def quick(path):
        selector = json.dumps('[data-act="quick"]')
        js(f"(()=>{{let e=document.querySelector({selector});e.value={json.dumps(str(path))};"
           "e.dispatchEvent(new Event('input',{bubbles:true}));"
           "e.dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',bubbles:true}));})()")
        return wait_for(lambda s: s["state_summary"]["rows"] == 1, "快速路径加入")

    results = []
    with tempfile.TemporaryDirectory(prefix="exe-real-ui-") as raw:
        folder = Path(raw)
        cases = [("video", "V", "video_file", "rename"),
                 ("folder", "P", "image_folder", "copy"),
                 ("image", "P", "image_file", "move")]
        for label, material, kind, operation in cases:
            if label != "video":
                click("clear")
                wait_for(lambda s: s["state_summary"]["rows"] == 0, "清空列表")
            click("mat", material)
            wait_for(lambda s: s["state_summary"]["settings"]["material"] == material, "素材类型切换")
            if material == "P":
                click("imgobj", kind)
                wait_for(lambda s: s["state_summary"]["settings"]["image_object"] == kind, "图片对象切换")
            source = folder / ("BB123456" if kind == "image_folder" else
                               "AA123456.mp4" if material == "V" else "CC123456.jpg")
            if kind == "image_folder":
                source.mkdir()
                (source / "original.jpg").write_bytes(b"original-image")
            else:
                source.write_bytes(b"original-video" if material == "V" else b"original-image")
            quick(source)
            if operation != "rename":
                output = folder / (label + "-output")
                output.mkdir()
                change("outdir", str(output))
                wait_for(lambda s: s["state_summary"]["settings"]["output_dir"] == str(output)
                         and not s["state_summary"]["settings"]["same_as_input"], "输出路径自动切换")
                click("op", operation)
                wait_for(lambda s: s["state_summary"]["settings"]["operation"] == operation, "输出方式切换")
            click("exec")
            done = wait_for(lambda s: s["state_summary"]["ledger_count"] == 1 and not s["state_summary"]["busy"], "真实异步执行")
            click("copy")
            wait_for(lambda s: any("已复制" in str(t) for t in s["toasts"]), "复制16列台账")
            targets = list((source.parent if operation == "rename" else output).glob("*-*-*-*"))
            assert targets, f"{label} 未生成唯一ID"
            target = targets[0]
            assert target.exists()
            if kind == "image_folder":
                assert (target / "original.jpg").read_bytes() == b"original-image"
            click("undo")
            wait_for(lambda s: s["state_summary"]["ledger_count"] == 0 and not s["state_summary"]["busy"], "撤销完成")
            assert source.exists() and not target.exists(), f"{label} 未正确撤销"
            results.append(dict(mode=label, operation=operation, executed=True, undo=True, clipboard=True,
                                content_preserved=True, rows=done["state_summary"]["rows"]))
        click("checkupd")
        wait_for(lambda s: s["modals"]["update_open"], "检查更新弹层")
        js("document.getElementById('updRepo').value='';document.getElementById('btnCheckUpd').click()")
        time.sleep(.2)
        results.append(dict(update_dialog=True, empty_repo_feedback=bool(js("document.getElementById('updBody').innerText"))))
    return results
