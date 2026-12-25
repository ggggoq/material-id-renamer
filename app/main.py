"""原生 WebView2 桌面入口；冷启动不读取旧目录。"""
import argparse
import ctypes
import json
import os
import sys
import time
import threading
import socketserver
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def _start_ui_server(directory):
    class _LoopbackServer(ThreadingHTTPServer):
        daemon_threads = True

        def server_bind(self):
            socketserver.TCPServer.server_bind(self)
            self.server_name, self.server_port = self.server_address[:2]

    class _QuietStaticHandler(SimpleHTTPRequestHandler):
        def address_string(self):
            return self.client_address[0]

        def log_message(self, *_args):
            pass

        def end_headers(self):
            self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
            super().end_headers()

    server = _LoopbackServer(("127.0.0.1", 0), partial(_QuietStaticHandler, directory=str(directory)))
    server._ui_thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.2},
                                         daemon=True, name="material-id-ui-http")
    try:
        server._ui_thread.start()
    except BaseException:
        server.server_close()
        raise
    return server


def main():
    started = time.perf_counter()
    parser = argparse.ArgumentParser(description="素材id命名工具")
    parser.add_argument("--smoke-check", type=Path)
    parser.add_argument("--capture", type=Path)
    parser.add_argument("--smoke-exercise", action="store_true")
    parser.add_argument("--smoke-minimum", action="store_true")
    parser.add_argument("--smoke-stress", action="store_true")
    args = parser.parse_args()
    if os.environ.get("VIDEO_ID_SMOKE_REPORT") and os.environ.get("VIDEO_ID_HIDDEN") == "1":
        args.smoke_check = Path(os.environ["VIDEO_ID_SMOKE_REPORT"])
    if (args.smoke_exercise or args.smoke_stress) and not args.smoke_check:
        parser.error("自测操作必须配合 --smoke-check")
    import webview
    from app.web_api import JSBridge, WebAPI
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent)) / "app"
    ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("MaterialIDRenamer.App.V2")
    api = WebAPI()
    def notify_error(item):
        api.program_error = item
        if api.window:
            try:
                api.window.evaluate_js("window.dispatchEvent(new CustomEvent('programerror', {detail:" +
                                       json.dumps(item, ensure_ascii=True) + "}))")
            except Exception:
                pass
    api.error_log.install_hooks(notify_error)
    # 主屏工作区内居中，避免任务栏遮挡底部入口。
    from ctypes import wintypes
    rect = wintypes.RECT()
    ctypes.windll.user32.SystemParametersInfoW(0x30, 0, ctypes.byref(rect), 0)
    width, height = min(1440, rect.right-rect.left-32), min(920, rect.bottom-rect.top-48)
    if args.smoke_minimum:
        width, height = 1060, 680
    hidden_options = {}
    if os.environ.get("VIDEO_ID_HIDDEN") == "1":
        hidden_options = dict(focus=False, x=-32000, y=-32000)
    server_started = time.perf_counter()
    ui_server = _start_ui_server(base / "web_ui")
    ui_server_ready_ms = (time.perf_counter() - server_started) * 1000
    window = None
    try:
        window = webview.create_window("素材id命名工具", f"http://127.0.0.1:{ui_server.server_port}/index.html",
                                        js_api=JSBridge(api), width=width, height=height,
                                        min_size=(1060, 680), background_color="#2125e0",
                                        hidden=os.environ.get("VIDEO_ID_HIDDEN") == "1", **hidden_options)
        api.window = window
        if os.environ.get("VIDEO_ID_HIDDEN") == "1":
            from app.hidden_mode import prepare
            prepare(window)
        if args.smoke_check:
            if not os.environ.get("VIDEO_ID_DATA_DIR"):
                raise RuntimeError("成品自检必须指定隔离 VIDEO_ID_DATA_DIR")
            def smoke():
                try:
                    deadline = time.monotonic() + 45
                    snapshot = None
                    while time.monotonic() < deadline:
                        try:
                            snapshot = window.evaluate_js("window.__snapshot ? window.__snapshot() : null")
                            if snapshot:
                                break
                        except Exception:
                            pass
                        time.sleep(.2)
                    if not snapshot:
                        raise RuntimeError("前端自检超时或白屏")
                    startup_ready_seconds = time.perf_counter() - started
                    time.sleep(1)
                    from app.web_diagnostics import native_evidence
                    evidence = native_evidence(window, None if os.environ.get("VIDEO_ID_HIDDEN") == "1" else args.capture)
                    evidence["startup_ready_seconds"] = round(startup_ready_seconds, 6)
                    evidence["ui_server_ready_ms"] = round(ui_server_ready_ms, 3)
                    evidence["hidden"] = os.environ.get("VIDEO_ID_HIDDEN") == "1"
                    evidence["hidden_guard"] = getattr(window, "_hidden_guard", "")
                    evidence["hidden_visibility_events"] = getattr(window, "_hidden_visibility_events", [])
                    evidence["close_method"] = "WM_CLOSE" if os.environ.get("VIDEO_ID_SMOKE_WM_CLOSE") == "1" else "destroy"
                    evidence.update(frontend=snapshot, state=api.call("state"), backend="edgechromium")
                    if args.smoke_exercise:
                        from app.web_diagnostics import exercise_ui
                        evidence["exercise"] = exercise_ui(window)
                    if args.smoke_stress:
                        from app.web_diagnostics import stress_ui
                        evidence["stress"] = stress_ui(window, api, args.smoke_check.parent)
                    args.smoke_check.parent.mkdir(parents=True, exist_ok=True)
                    args.smoke_check.write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
                except Exception:
                    import traceback
                    args.smoke_check.write_text(json.dumps({"error": traceback.format_exc()}, ensure_ascii=False), encoding="utf-8")
                finally:
                    if os.environ.get("VIDEO_ID_HIDDEN") == "1" and os.environ.get("VIDEO_ID_SMOKE_WM_CLOSE") == "1":
                        ctypes.windll.user32.PostMessageW.argtypes = [
                            wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
                        ctypes.windll.user32.PostMessageW(int(window.native.Handle.ToInt64()), 0x0010, 0, 0)
                    else:
                        window.destroy()
            window.events.loaded += lambda: threading.Thread(target=smoke, daemon=True).start()
        webview.start(gui="edgechromium", icon=str(base / "assets" / "app_icon.ico"), private_mode=True)
    finally:
        try:
            if os.environ.get("VIDEO_ID_HIDDEN") == "1" and hasattr(window, "_hidden_cleanup"):
                window._hidden_cleanup()
                if args.smoke_check and args.smoke_check.exists():
                    evidence = json.loads(args.smoke_check.read_text(encoding="utf-8"))
                    state = window._hidden_hook_state
                    evidence["hidden_hook_cleanup"] = dict(
                        thread_id=state["thread_id"], pre_handle=state["pre_handle"],
                        blocked_activations=state["blocked_activations"], unhooked=state["unhooked"],
                        hook_active=bool(state["handle"]), callback_released=window._hidden_hook_callback is None,
                        cleanup_error=state["cleanup_error"])
                    args.smoke_check.write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
        finally:
            try:
                ui_server.shutdown()
            finally:
                ui_server.server_close()


if __name__ == "__main__":
    main()
