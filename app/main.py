"""原生 WebView2 桌面入口；冷启动不读取旧目录。"""
import argparse
import ctypes
import json
import os
import sys
import time
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def main():
    parser = argparse.ArgumentParser(description="素材id命名工具")
    parser.add_argument("--smoke-check", type=Path)
    parser.add_argument("--capture", type=Path)
    parser.add_argument("--smoke-exercise", action="store_true")
    parser.add_argument("--smoke-minimum", action="store_true")
    parser.add_argument("--smoke-stress", action="store_true")
    args = parser.parse_args()
    if (args.smoke_exercise or args.smoke_stress) and not args.smoke_check:
        parser.error("自测操作必须配合 --smoke-check")
    import webview
    from app.web_api import JSBridge, WebAPI
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent)) / "app"
    ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("MaterialIDRenamer.App.V2")
    api = WebAPI()
    # 主屏工作区内居中，避免任务栏遮挡底部入口。
    from ctypes import wintypes
    rect = wintypes.RECT()
    ctypes.windll.user32.SystemParametersInfoW(0x30, 0, ctypes.byref(rect), 0)
    width, height = min(1440, rect.right-rect.left-32), min(920, rect.bottom-rect.top-48)
    if args.smoke_minimum:
        width, height = 1060, 680
    window = webview.create_window("素材id命名工具", str(base / "web_ui" / "index.html"),
                                    js_api=JSBridge(api), width=width, height=height,
                                    min_size=(1060, 680), background_color="#2125e0",
                                    hidden=os.environ.get("VIDEO_ID_HIDDEN") == "1")
    api.window = window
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
                time.sleep(1)
                from app.web_diagnostics import native_evidence
                evidence = native_evidence(window, None if os.environ.get("VIDEO_ID_HIDDEN") == "1" else args.capture)
                evidence["hidden"] = os.environ.get("VIDEO_ID_HIDDEN") == "1"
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
                window.destroy()
        window.events.loaded += lambda: __import__("threading").Thread(target=smoke, daemon=True).start()
    webview.start(gui="edgechromium", icon=str(base / "assets" / "app_icon.ico"), private_mode=True)


if __name__ == "__main__":
    main()
