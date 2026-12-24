"""WebView2 的真实业务桥接；前端不持有文件操作权限。"""
import datetime as dt
import json
import os
import sys
import threading
import traceback
import webbrowser
from pathlib import Path

from .constants import CHANNELS, VIDEO_EXTENSIONS, IMAGE_EXTENSIONS
from .controller import FileRow, Settings, clean_path, preview_rows
from .executor import BatchResult, execute_batch, undo_batch
from .export import export_csv, to_tsv
from .parser import assert_no_nested, normalized_path, parse_paths
from .storage import load_config, save_config
from .updater import DEFAULT_GITHUB_REPO


class JSBridge:
    """只暴露单一 RPC；绝不让 pywebview 遍历 WinForms/COM 原生对象。"""
    def __init__(self, api):
        self._api = api

    def call(self, action, payload=None):
        return self._api.call(action, payload)


class WebAPI:
    def __init__(self):
        self.window = None
        self.lock = threading.RLock()
        self.rows = []
        self.settings = dict(material="V", image_object="image_folder", channel="TM",
                             date=dt.date.today().isoformat(), same_as_input=True,
                             output_dir="", operation="copy")
        self.busy = False
        self.progress = dict(done=0, total=0, label="")
        self.last_batch = None
        self.ledger = BatchResult()
        self.quick_path = ""
        self.message = ""
        self.details = ""
        self.update = None
        self.history_blocked = False
        self.github_repo = load_config().get("github_repo", "") or DEFAULT_GITHUB_REPO

    def _save(self):
        save_config({**self.settings, "github_repo": self.github_repo})

    def _snapshot(self):
        from .updater import APP_VERSION
        preview = preview_rows(self.rows, Settings(**{k: self.settings[k] for k in
                               ("channel", "date", "same_as_input", "output_dir", "operation")}))
        items = []
        for row in self.rows:
            key = normalized_path(row.source)
            plan = preview.plans.get(key)
            error = preview.errors.get(key, "")
            items.append(dict(id=key, name=row.source.name, path=str(row.source), sku=row.sku,
                              method=row.method, selected=row.selected, locked=row.locked,
                              target=str(plan.target) if plan else "", id_text=plan.target.stem if plan else "",
                              status="error" if error else "ready" if plan else "skip",
                              hint=preview.hints.get(key, ""), error=error))
        return dict(rows=items, settings=self.settings.copy(), channels=CHANNELS, busy=self.busy,
                    progress=self.progress.copy(), can_undo=bool(self.last_batch),
                    ledger_count=sum(r.status == "success" and not r.undone for r in self.ledger.records),
                    version=APP_VERSION, github_repo=self.github_repo, quick_path=self.quick_path,
                    message=self.message, details=self.details)

    def call(self, action, payload=None):
        payload = payload or {}
        with self.lock:
            try:
                if self.busy and action != "state":
                    raise ValueError("任务正在进行，请稍候")
                self.message = "" if action != "state" else self.message
                if action != "state":
                    self.details = ""
                extra = self._dispatch(action, payload) or {}
                return dict(ok=True, state=self._snapshot(), message=self.message, details=self.details, **extra)
            except Exception as exc:
                return dict(ok=False, state=self._snapshot(), message=str(exc), details=traceback.format_exc())

    def _import(self, text, recursive=False, scan_children=False):
        self.quick_path = clean_path(text) if "\n" not in text else self.quick_path
        kind = "video_file" if self.settings["material"] == "V" else self.settings["image_object"]
        result = parse_paths(text, recursive=recursive, target_kind=kind, scan_children=scan_children)
        known = {normalized_path(r.source) for r in self.rows}
        added = [FileRow.from_path(p) for p in result.videos if normalized_path(p) not in known]
        assert_no_nested([r.source for r in self.rows + added])
        self.rows.extend(added)
        self.message = f"加入 {len(added)} 项，忽略重复 {len(result.videos)-len(added)} 项"
        self.details = "\n".join(f"{i.path}：{i.message}" for i in result.issues)
        if result.issues:
            self.message += f"，{len(result.issues)} 项未导入（展开详情）"

    def _dialog(self, kind, **kwargs):
        if self.window is None:
            raise ValueError("原生窗口尚未准备好")
        import webview
        return self.window.create_file_dialog(getattr(webview.FileDialog, kind), **kwargs)

    def _dispatch(self, action, p):
        if action == "state":
            return
        if action == "settings":
            allowed = set(self.settings)
            values = {k: v for k, v in p.items() if k in allowed}
            if "channel" in values and values["channel"] not in CHANNELS.values():
                raise ValueError("无效渠道")
            if values.get("material", "V") not in ("V", "P"):
                raise ValueError("无效素材类型")
            if values.get("image_object", "image_folder") not in ("image_folder", "image_file"):
                raise ValueError("无效图片对象")
            if values.get("operation", "copy") not in ("copy", "move"):
                raise ValueError("无效操作")
            if "output_dir" in values:
                values["output_dir"] = clean_path(values["output_dir"])
                values["same_as_input"] = False
            self.settings.update(values)
            self._save()
            if p.get("same_as_input") is True and self.settings["output_dir"]:
                self._import(self.settings["output_dir"])
        elif action == "output_enter":
            self.settings["output_dir"] = clean_path(p.get("text", self.settings["output_dir"]))
            self.quick_path = self.settings["output_dir"]
            if self.settings["same_as_input"] and self.settings["output_dir"]:
                self._import(self.settings["output_dir"])
            self._save()
        elif action == "import":
            self._import(p.get("text", ""), p.get("recursive", False))
        elif action == "choose_import":
            folder = p.get("mode") == "folder" or (
                self.settings["material"] == "P" and self.settings["image_object"] == "image_folder")
            extensions = VIDEO_EXTENSIONS if self.settings["material"] == "V" else IMAGE_EXTENSIONS
            files = self._dialog("FOLDER" if folder else "OPEN", allow_multiple=not folder,
                                 **({} if folder else {"file_types": ("素材 (" + ";".join("*"+x for x in sorted(extensions)) + ")",)}))
            if files:
                self._import("\n".join(files), p.get("recursive", False),
                             scan_children=folder and p.get("scan_children", False))
        elif action == "choose_output":
            paths = self._dialog("FOLDER")
            if paths:
                self.settings.update(output_dir=clean_path(paths[0]), same_as_input=False)
                self._save()
        elif action == "row":
            row = next((r for r in self.rows if normalized_path(r.source) == p["id"]), None)
            if row is None:
                raise ValueError("该行路径已变化，请使用刷新后的列表重试")
            if not row.locked:
                if "sku" in p:
                    row.sku = str(p["sku"]).strip().upper()
                if "method" in p:
                    if p["method"] not in ("A", "S", "H"):
                        raise ValueError("无效制作方式")
                    row.method = p["method"]
                if "selected" in p:
                    row.selected = bool(p["selected"])
        elif action == "select":
            for row in self.rows:
                if not row.locked:
                    row.selected = not row.selected if p.get("mode") == "invert" else p.get("mode") == "all"
        elif action == "batch":
            for row in self.rows:
                if row.selected and not row.locked:
                    if "sku" in p:
                        row.sku = str(p["sku"]).strip().upper()
                    if "method" in p:
                        if p["method"] not in ("A", "S", "H"):
                            raise ValueError("无效制作方式")
                        row.method = p["method"]
        elif action == "clear":
            self.rows.clear()
            self.quick_path = ""
        elif action in ("execute", "undo"):
            if action == "execute":
                if self.history_blocked:
                    raise ValueError("历史保存失败，请先保留台账并排查后重启")
                preview = preview_rows(self.rows, Settings(**{k: self.settings[k] for k in
                                       ("channel", "date", "same_as_input", "output_dir", "operation")}))
                if preview.errors:
                    raise ValueError("请先修正列表中的错误，再执行")
                plans = list(preview.plans.values())
                if not plans:
                    raise ValueError("没有可执行的素材")
                self._start("正在执行", lambda: self._execute(plans))
            else:
                if not self.last_batch:
                    raise ValueError("没有可撤销的批次")
                self._start("正在撤销", self._undo)
        elif action == "copy_ledger":
            set_clipboard(to_tsv(self.ledger))
            self.message = "已复制 16 列台账，可直接粘贴至 Excel"
        elif action == "export":
            paths = self._dialog("SAVE", save_filename="素材发号台账.csv",
                                 file_types=("CSV (*.csv)",))
            if paths:
                export_csv(self.ledger, paths[0])
                self.message = "台账已导出（UTF-8-SIG）"
        elif action == "open_output":
            folder = "" if self.settings["same_as_input"] else clean_path(self.settings["output_dir"])
            if not folder and self.rows:
                folder = str(self.rows[0].source.parent)
            if not folder or not Path(folder).is_dir():
                raise ValueError("输出目录不存在")
            os.startfile(folder)
        elif action == "check_update":
            from .updater import check_update, DEFAULT_GITHUB_REPO
            import re
            repo = str(p.get("repo", self.github_repo or DEFAULT_GITHUB_REPO)).strip()
            if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
                raise ValueError("请填写有效的 GitHub 仓库：owner/repo")
            self.github_repo = repo
            self._save()
            self.update = check_update(self.github_repo)
            return {"update": self.update}
        elif action == "open_release":
            if not self.update:
                raise ValueError("请先检查更新")
            webbrowser.open(self.update["url"])
        elif action == "install_update":
            if not getattr(sys, "frozen", False):
                raise ValueError("请在打包后的 EXE 中安装更新")
            if not self.update or not self.update["available"]:
                raise ValueError("当前没有可安装的新版本")
            self._start("下载更新", self._install)
        else:
            raise ValueError(f"不支持的操作：{action}")

    def _start(self, label, work):
        self.busy = True
        self.progress = dict(done=0, total=0, label=label)
        self.details = ""
        def run():
            try:
                work()
            except Exception as exc:
                with self.lock:
                    self.message, self.details = str(exc), traceback.format_exc()
            finally:
                with self.lock:
                    self.busy = False
        threading.Thread(target=run, daemon=True, name="material-id-task").start()

    def _progress(self, done, total, record=None):
        with self.lock:
            self.progress.update(done=done, total=total)

    def _execute(self, plans):
        result = execute_batch(plans, progress=self._progress)
        with self.lock:
            self.last_batch = result
            self.ledger.records.extend(result.records)
            for record in result.records:
                if record.status == "success":
                    row = next((r for r in self.rows if normalized_path(r.source) == normalized_path(record.source)), None)
                    if row:
                        row.origin = row.source
                        row.source = record.target
                        row.locked, row.selected = True, False
            self.history_blocked = any("历史保存失败" in e for e in result.errors)
            self.message = f"执行完成：成功 {result.succeeded} 项，失败 {result.failed} 项"
            self.details = "\n".join(result.errors + [r.error for r in result.records if r.error])

    def _undo(self):
        batch = self.last_batch
        result = undo_batch(batch, progress=self._progress)
        with self.lock:
            for record in batch.records:
                if record.undone:
                    row = next((r for r in self.rows if normalized_path(r.source) == normalized_path(record.target)), None)
                    if row:
                        row.source, row.locked, row.selected = record.source, False, True
            self.last_batch = batch if any(r.status == "success" and not r.undone for r in batch.records) else None
            self.message = f"撤销完成：成功 {result.succeeded} 项，失败 {result.failed} 项"
            self.details = "\n".join(result.errors + [r.error for r in result.records if r.error])

    def _install(self):
        from .updater import download_update, install_update
        target = Path(sys.executable)
        downloaded = download_update(self.update, target, self._progress)
        install_update(downloaded, target, os.getpid())
        self.window.destroy()


def set_clipboard(text):
    """CF_UNICODETEXT，不借助 Excel/子进程，不触碰业务文件。"""
    import ctypes
    from ctypes import wintypes
    user, kernel = ctypes.windll.user32, ctypes.windll.kernel32
    kernel.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel.GlobalLock.restype = ctypes.c_void_p
    kernel.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel.GlobalFree.argtypes = [wintypes.HGLOBAL]
    user.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    user.SetClipboardData.restype = wintypes.HANDLE
    data = (text + "\0").encode("utf-16-le")
    handle = kernel.GlobalAlloc(0x0002, len(data))
    if not handle:
        raise OSError("无法分配剪贴板内存")
    transferred = False
    try:
        pointer = kernel.GlobalLock(handle)
        if not pointer:
            raise OSError("无法锁定剪贴板内存")
        ctypes.memmove(pointer, data, len(data))
        kernel.GlobalUnlock(handle)
        if not user.OpenClipboard(None):
            raise OSError("剪贴板正在使用，请重试")
        try:
            user.EmptyClipboard()
            if not user.SetClipboardData(13, handle):
                raise OSError("写入剪贴板失败")
            transferred = True
        finally:
            user.CloseClipboard()
    finally:
        if not transferred:
            kernel.GlobalFree(handle)
