"""可复现 WebView2 单文件构建。"""

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

EXCLUDES = (
    "numpy", "pandas", "matplotlib", "openpyxl", "PIL", "PyQt5", "PyQt6",
    "PySide6", "scipy", "torch", "pytest", "IPython", "notebook", "jupyter",
    "sympy", "tensorflow", "cv2",
)


def build_command() -> list[str]:
    app = Path(__file__).resolve().parent
    work = Path(os.environ.get("PYINSTALLER_WORK_DIR") or
                Path(tempfile.gettempdir()) / "material_id_renamer_build")
    work.mkdir(parents=True, exist_ok=True)
    return [
        sys.executable, "-m", "PyInstaller", "--onefile", "--windowed", "--noconsole",
        "--clean", "--noconfirm", "--workpath", str(work / "work"),
        "--specpath", str(work / "spec"),
        "--distpath", os.environ.get("PYINSTALLER_DIST_DIR", str(app.parent)), "--name", "素材id命名工具",
        "--paths", str(app.parent),
        "--icon", str(app / "assets" / "app_icon.ico"),
        "--add-data", f"{app / 'assets' / 'app_icon.ico'};app/assets",
        "--add-data", f"{app / 'assets' / 'app_icon_64.png'};app/assets",
        "--add-data", f"{app / 'web_ui'};app/web_ui",
        "--collect-all", "webview", "--collect-all", "pythonnet",
        "--collect-all", "clr_loader", "--hidden-import", "clr",
        "--hidden-import", "webview.platforms.edgechromium",
        "--hidden-import", "webview.platforms.winforms",
        *(argument for module in EXCLUDES for argument in ("--exclude-module", module)),
        str(app / "main.py"),
    ]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="构建 Windows 单文件应用")
    parser.add_argument("--sha256", action="store_true", help="同时生成同名 SHA256 校验文件")
    args = parser.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    target = Path(os.environ.get("PYINSTALLER_DIST_DIR") or
                  Path(__file__).resolve().parent.parent) / "素材id命名工具.exe"
    if target.exists():
        # Windows 写共享模式检查；不强杀、不关闭用户窗口。
        import ctypes
        from ctypes import wintypes
        create = ctypes.windll.kernel32.CreateFileW
        create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                           wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        create.restype = wintypes.HANDLE
        handle = create(str(target), 0x40000000, 0, None, 3, 0, None)
        if handle == wintypes.HANDLE(-1).value:
            staging = Path(os.environ.get("VIDEO_ID_STAGING_DIR") or
                           Path(tempfile.gettempdir()) / "v202_staging")
            staging.mkdir(parents=True, exist_ok=True)
            os.environ["PYINSTALLER_DIST_DIR"] = str(staging)
            target = staging / target.name
            print("根目录 EXE 被占用，完整成品暂存，未关闭或终止任何用户进程。", flush=True)
        else:
            ctypes.windll.kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            ctypes.windll.kernel32.CloseHandle(handle)
    command = build_command()
    print(subprocess.list2cmdline(command), flush=True)
    result = subprocess.run(command, creationflags=subprocess.CREATE_NO_WINDOW, check=False,
                            capture_output=True, encoding="utf-8", errors="replace",
                            env={**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"})
    evidence = Path(os.environ.get("PYINSTALLER_WORK_DIR") or
                    Path(tempfile.gettempdir()) / "material_id_renamer_build")
    evidence.mkdir(parents=True, exist_ok=True)
    (evidence / "build.log").write_text(result.stdout + result.stderr, encoding="utf-8")
    (evidence / "build.json").write_text(json.dumps(
        dict(command=command, command_line=subprocess.list2cmdline(command), exit_code=result.returncode),
        ensure_ascii=False, indent=2), encoding="utf-8")
    print("\n".join((result.stdout + result.stderr).splitlines()[-8:]), flush=True)
    print(f"PYINSTALLER_EXIT_CODE={result.returncode}", flush=True)
    if result.returncode == 0 and args.sha256:
        digest = hashlib.file_digest(target.open("rb"), "sha256").hexdigest()
        target.with_name(target.name + ".sha256").write_text(
            f"{digest}  {target.name}\n", encoding="utf-8")
    raise SystemExit(result.returncode)
