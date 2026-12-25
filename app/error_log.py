"""有界、脱敏的本机诊断日志；导出不调用原生对话框。"""
import collections
import ctypes
import datetime as dt
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
import threading
import traceback
import uuid

from .constants import APP_VERSION
from .storage import state_path


def redact(value):
    text = str(value)
    text = re.sub(r"(?i)(authorization[\"']?\s*[:=]\s*[\"']?)(?:bearer\s+)?[^\s,\"'}]+",
                  r"\1[REDACTED]", text)
    text = re.sub(r"(?i)((?:token|password|secret|api[_-]?key)[\"']?\s*[:=]\s*[\"']?)[^\s,\"'}&]+",
                  r"\1[REDACTED]", text)
    text = re.sub(r"\b(?:gh[pousr]_[A-Za-z0-9_]+|github_pat_[A-Za-z0-9_]+)\b", "[REDACTED]", text)
    text = re.sub(r"(https?://)[^/\s:@]+:[^/\s@]+@", r"\1[REDACTED]@", text)
    return text


def desktop_dir():
    override = os.environ.get("VIDEO_ID_DESKTOP_DIR")
    if override:
        return Path(override)
    if os.name == "nt":
        try:
            from ctypes import wintypes
            class GUID(ctypes.Structure):
                _fields_ = [("a", wintypes.DWORD), ("b", wintypes.WORD),
                            ("c", wintypes.WORD), ("d", ctypes.c_ubyte * 8)]
            guid = GUID.from_buffer_copy(uuid.UUID("B4BFCC3A-DB2C-424C-B029-7FE99A87C641").bytes_le)
            result = ctypes.c_wchar_p()
            get = ctypes.windll.shell32.SHGetKnownFolderPath
            get.argtypes = [ctypes.POINTER(GUID), wintypes.DWORD, wintypes.HANDLE,
                            ctypes.POINTER(ctypes.c_wchar_p)]
            get.restype = ctypes.c_long
            if get(ctypes.byref(guid), 0, None, ctypes.byref(result)) == 0:
                try:
                    return Path(result.value)
                finally:
                    free = ctypes.windll.ole32.CoTaskMemFree
                    free.argtypes = [ctypes.c_void_p]
                    free(ctypes.cast(result, ctypes.c_void_p))
        except (OSError, AttributeError, ValueError):
            pass
    return Path.home() / "Desktop"


class ErrorLog:
    MAX_BYTES = 128 * 1024
    BACKUPS = 2

    def __init__(self):
        self.lock = threading.RLock()
        self.events = collections.deque(maxlen=100)
        self.errors = collections.deque(maxlen=30)
        self.handler = None
        self.last_export = None

    def _write(self, value):
        try:
            if self.handler is None:
                path = state_path("config").parent / "logs" / "error.log"
                path.parent.mkdir(parents=True, exist_ok=True)
                self.handler = RotatingFileHandler(path, maxBytes=self.MAX_BYTES,
                                                   backupCount=self.BACKUPS, encoding="utf-8")
            # 单条记录也有界，避免一个超长前端堆栈突破限额。
            text = redact(value)[:24000]
            self.handler.emit(logging.LogRecord("diagnostics", logging.ERROR, "", 0, text, (), None))
            self.handler.close()
        except Exception:
            pass  # 诊断写盘失败不可递归触发异常。

    def trace(self, action):
        with self.lock:
            line = f"{dt.datetime.now().isoformat(timespec='seconds')} 操作：{redact(action)[:200]}"
            self.events.append(line)
            self._write(line)

    def record(self, source, exc=None, *, message="", kind="", stack="", error_id=None):
        with self.lock:
            canonical = error_id if isinstance(error_id, str) and re.fullmatch(
                r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", error_id) else uuid.uuid4().hex
            for previous in self.errors:
                if previous["id"] == canonical:
                    return previous.copy()
            error_type = kind or (type(exc).__name__ if exc is not None else "ProgramError")
            text = str(exc) if exc is not None else str(message or "")
            item = dict(id=canonical, time=dt.datetime.now().isoformat(timespec="seconds"),
                        source=redact(source)[:200], type=error_type,
                        message=redact(text if text.strip() else f"{error_type}（无详细错误消息）")[:4000],
                        stack=redact(stack or (''.join(traceback.format_exception(
                            type(exc), exc, exc.__traceback__)) if exc is not None else ""))[:20000])
            self.errors.append(item)
            self._write(json.dumps(item, ensure_ascii=False))
            return item.copy()

    def export(self):
        with self.lock:
            header = dict(version=APP_VERSION, exported_at=dt.datetime.now().isoformat(),
                          os=platform.platform(), python=sys.version,
                          runtime="EXE" if getattr(sys, "frozen", False) else "Python",
                          current_error=self.errors[-1] if self.errors else None,
                          recent_operations=list(self.events), exceptions=list(self.errors))
            folder = desktop_dir()
            folder.mkdir(parents=True, exist_ok=True)
            stem = "素材id命名工具_错误日志_" + dt.datetime.now().strftime("%Y%m%d_%H%M%S")
            for n in range(10000):
                path = folder / f"{stem}{'_' + str(n) if n else ''}.txt"
                try:
                    with path.open("x", encoding="utf-8-sig") as stream:
                        stream.write("素材id命名工具 · 程序错误诊断日志\n" +
                                     redact(json.dumps(header, ensure_ascii=False, indent=2)))
                    self.last_export = path
                    return dict(name=path.name, path=str(path))
                except FileExistsError:
                    continue
            raise RuntimeError("错误日志文件名冲突过多")

    def open_export(self):
        if not self.last_export or not self.last_export.is_file():
            raise ValueError("请先导出错误日志")
        if os.environ.get("VIDEO_ID_HIDDEN") != "1":
            subprocess.Popen(["explorer.exe", "/select," + str(self.last_export)],
                             creationflags=subprocess.CREATE_NO_WINDOW)

    def install_hooks(self, notify):
        def handle(kind, value, tb, source):
            item = self.record(source, value, stack="".join(traceback.format_exception(kind, value, tb)))
            notify(item)
        sys.excepthook = lambda k, v, tb: handle(k, v, tb, "sys.excepthook")
        threading.excepthook = lambda args: handle(
            args.exc_type, args.exc_value, args.exc_traceback, "threading.excepthook")
