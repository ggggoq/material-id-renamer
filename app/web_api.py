"""WebView2 的真实业务桥接；前端不持有文件操作权限。"""
import datetime as dt
import json
import os
import sys
import threading
import traceback
import webbrowser
import copy
import queue
import uuid
from dataclasses import replace
from pathlib import Path

from .constants import CHANNELS, VIDEO_EXTENSIONS, IMAGE_EXTENSIONS
from .controller import FileRow, Preview, Settings, clean_path, preview_rows
from .naming import invalidate_directory_cache
from .executor import BatchResult, execute_batch, undo_batch
from .export import export_csv, to_tsv
from .parser import assert_no_nested, normalized_path, parse_paths
from .storage import load_config, save_config
from .updater import DEFAULT_GITHUB_REPO
from .error_log import ErrorLog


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
        self.progress = self._new_progress("", "")
        self._preview = Preview()
        self._generation = 0
        self._preview_generation = 0
        self._jobs = {}
        self._queue = queue.Queue()
        self._wake = threading.Event()
        self._active_job = None
        self._pending = 0
        self._dirty_config = False
        self.execution_summary = None
        self._pending_count = 0
        self._ledger_count = 0
        self.last_batch = None
        self.ledger = BatchResult()
        self.quick_path = ""
        self.message = ""
        self.details = ""
        self.update = None
        self.error_log = ErrorLog()
        self.program_error = None
        self._manual_update = False
        self._auto_started = False
        self._auto_running = False
        self.history_blocked = False
        self.github_repo = DEFAULT_GITHUB_REPO
        self._queue.put((None, lambda: self._load_config()))
        threading.Thread(target=self._worker, daemon=True, name="material-id-worker").start()

    @staticmethod
    def _new_progress(job_id, phase):
        return dict(job_id=job_id, phase=phase, label=phase, done=0, total=0,
                    current_item="", succeeded=0, skipped=0, failed=0, errors=[],
                    completed_ids=[], failed_items=[])

    def _load_config(self):
        self.github_repo = load_config(strict=True).get("github_repo", "") or DEFAULT_GITHUB_REPO

    def _save(self):
        self._dirty_config = True

    def _refresh_counts(self):
        """仅后台在模型变更后汇总，轮询不遍历行或台账。"""
        with self.lock:
            if self._execution_mode():
                self._pending_count = max(0, self.execution_summary["total"] - self.execution_summary["done"])
            else:
                self._pending_count = sum(row.selected and not row.locked for row in self.rows)
            self._ledger_count = sum(r.status == "success" and not r.undone for r in self.ledger.records)

    def _execution_mode(self):
        return self.execution_summary is not None and self.execution_summary["status"] != "editing"

    def _reopen_failed_preview(self, ids=None):
        """编辑只清除受影响失败遮罩；成功记录及撤销批次不变。"""
        with self.lock:
            summary = self.execution_summary
            if summary is None:
                return
            if ids is not None:
                ids = set(ids)
                if not any(item["id"] in ids for item in summary["failed_items"]):
                    return
                summary["failed_items"] = [item for item in summary["failed_items"] if item["id"] not in ids]
            else:
                summary["failed_items"] = []
            summary.update(status="editing", failed=len(summary["failed_items"]))

    def _poll_snapshot(self):
        return dict(busy=self.busy, progress=copy.deepcopy(self.progress),
                    update=copy.deepcopy(self.update), program_error=copy.deepcopy(self.program_error),
                    auto_update_running=self._auto_running,
                    mode="execution" if self._execution_mode() else "preview",
                    execution_summary=copy.deepcopy(self.execution_summary),
                    pending_count=self._pending_count,
                    completed_count=len(self.execution_summary["completed_ids"]) if self.execution_summary else 0,
                    message=self.message, details=self.details, can_undo=bool(self.last_batch),
                    ledger_count=self._ledger_count)

    def _snapshot(self):
        from .updater import APP_VERSION
        preview = self._preview if self._preview_generation == self._generation else Preview()
        items = []
        completed_ids = set(self.execution_summary["completed_ids"]) if self.execution_summary else set()
        for row in self.rows:
            key = normalized_path(row.source)
            original_id = normalized_path(row.origin or row.source)
            plan = preview.plans.get(key)
            error = preview.errors.get(key, "")
            completed = original_id in completed_ids or (row.locked and row.origin is not None)
            items.append(dict(id=key, original_id=original_id, completed=completed,
                              name=row.source.name, path=str(row.source), sku=row.sku,
                              method=row.method, selected=row.selected, locked=row.locked,
                              target=str(plan.target) if plan else "", id_text=plan.target.stem if plan else "",
                               status="error" if error else "ready" if plan else
                               "pending" if self.busy and row.selected and not row.locked else "skip",
                              hint=preview.hints.get(key, ""), error=error))
        return dict(rows=items, settings=self.settings.copy(), channels=CHANNELS,
                    version=APP_VERSION, github_repo=self.github_repo, quick_path=self.quick_path,
                    **self._poll_snapshot())

    def call(self, action, payload=None):
        payload = payload or {}
        action = {"start_execute": "execute", "start_add_paths": "import"}.get(action, action)
        with self.lock:
            try:
                if action == "auto_check_update":
                    self._auto_check_update()
                    return dict(ok=True)
                if action == "report_frontend_error":
                    self.program_error = self.error_log.record(
                        payload.get("source", "frontend"), message=payload.get("message", ""),
                        kind=payload.get("type", "FrontendError"), stack=payload.get("stack", ""),
                        error_id=payload.get("error_id", payload.get("id")))
                    return dict(ok=True, program_error=self.program_error)
                if action == "export_error_log":
                    return dict(ok=True, exported=self.error_log.export())
                if action == "open_error_location":
                    self.error_log.open_export()
                    return dict(ok=True)
                if action == "state":
                    return dict(ok=True, state=self._snapshot(), message=self.message, details=self.details)
                if action == "get_job_status":
                    job_id = payload.get("job_id", self.progress["job_id"])
                    if job_id not in self._jobs:
                        raise ValueError("任务不存在")
                    return dict(ok=True, job=copy.deepcopy(self._jobs[job_id]), state=self._poll_snapshot())
                light = {"settings", "row", "select", "batch", "clear", "output_enter"}
                if action == "check_update":
                    self._manual_update = True
                    self.update = None
                if self.busy and (not self._pending or action not in light or
                                  any(j["status"] in ("queued", "running") and j["action"] not in light
                                      for j in self._jobs.values())):
                    raise ValueError("任务正在进行，请稍候")
                # 单输出框先纯字符串校验，拒绝时不改模型、不排后台磁盘任务。
                payload = payload.copy()
                if action == "settings" and "output_dir" in payload:
                    payload["output_dir"] = clean_path(payload["output_dir"])
                elif action == "output_enter" and "text" in payload:
                    payload["text"] = clean_path(payload["text"])
                elif action == "import" and "\n" not in payload.get("text", ""):
                    payload["text"] = clean_path(payload.get("text", ""))
                self._generation += 1
                self.error_log.trace(action)
                job_id = self._start(action, lambda: self._dispatch(action, payload))
                return dict(ok=True, job_id=job_id, state=self._snapshot(), message="", details="")
            except Exception as exc:
                error = None
                if not isinstance(exc, ValueError) and action != "check_update":
                    error = self._internal_error(action, exc)
                try:
                    state = self._poll_snapshot() if action in ("get_job_status", "state") else self._snapshot()
                except Exception:
                    state = None
                return dict(ok=False, state=state,
                            message=str(exc), details=traceback.format_exc(), program_error=error)

    def _internal_error(self, source, exc):
        self.program_error = self.error_log.record(source, exc)
        return self.program_error

    def _auto_check_update(self):
        if (os.environ.get("VIDEO_ID_DISABLE_AUTO_UPDATE") == "1" or
                self._manual_update or self._auto_started):
            return
        self._auto_started = True
        self._auto_running = True
        def run():
            try:
                from .updater import check_update
                repo = self.github_repo
                if not repo or self._manual_update:
                    return
                info = check_update(repo, timeout=8)
                with self.lock:
                    if not self._manual_update:
                        self.update = info
            except Exception:
                pass  # 自动联网的任何失败完全静默，不进入程序异常日志。
            finally:
                self._auto_running = False
        threading.Thread(target=run, daemon=True, name="material-id-auto-update").start()

    def _import(self, text, recursive=False, scan_children=False):
        quick_path = clean_path(text) if "\n" not in text else self.quick_path
        self.execution_summary = None
        self.quick_path = quick_path
        kind = "video_file" if self.settings["material"] == "V" else self.settings["image_object"]
        self._phase("scan", "正在扫描")
        result = parse_paths(text, recursive=recursive, target_kind=kind, scan_children=scan_children,
                             progress=self._scan_progress)
        known = {normalized_path(r.source) for r in self.rows}
        added = [FileRow.from_path(p) for p in result.videos if normalized_path(p) not in known]
        assert_no_nested([r.source for r in self.rows + added])
        invalidate_directory_cache(*(p.parent for p in result.videos),
                                   *(p for p in result.videos if result.kinds.get(normalized_path(p)) == "image_folder"))
        self.rows.extend(added)
        self.message = f"加入 {len(added)} 项，忽略重复 {len(result.videos)-len(added)} 项"
        self.details = "\n".join(f"{i.path}：{i.message}" for i in result.issues)
        if result.issues:
            self.message += f"，{len(result.issues)} 项未导入（展开详情）"
        with self.lock:
            self.progress.update(total=self.progress["done"], succeeded=len(added),
                                 skipped=len(result.videos) - len(added), failed=len(result.issues),
                                 errors=[f"{issue.path}：{issue.message}" for issue in result.issues])

    def _dialog(self, kind, **kwargs):
        if self.window is None:
            raise ValueError("原生窗口尚未准备好")
        import webview
        return self.window.create_file_dialog(getattr(webview.FileDialog, kind), **kwargs)

    def _dispatch(self, action, p):
        if action == "state":
            return
        if action == "settings":
            previous_output = self.settings["output_dir"]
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
            changed = any(self.settings[k] != value for k, value in values.items())
            self.settings.update(values)
            if changed:
                self._reopen_failed_preview()
            if "output_dir" in values and previous_output != values["output_dir"]:
                invalidate_directory_cache(previous_output, values["output_dir"])
            self._save()
            if p.get("same_as_input") is True and self.settings["output_dir"]:
                self._import(self.settings["output_dir"])
        elif action == "output_enter":
            previous_output = self.settings["output_dir"]
            output = clean_path(p.get("text", self.settings["output_dir"]))
            self.settings["output_dir"] = output
            if previous_output != self.settings["output_dir"]:
                self._reopen_failed_preview()
                invalidate_directory_cache(previous_output, self.settings["output_dir"])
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
                output = clean_path(paths[0])
                invalidate_directory_cache(self.settings["output_dir"], output)
                self.settings.update(output_dir=output, same_as_input=False)
                self._reopen_failed_preview()
                self._save()
        elif action == "row":
            row = next((r for r in self.rows if normalized_path(r.source) == p["id"]), None)
            if row is None:
                raise ValueError("该行路径已变化，请使用刷新后的列表重试")
            if not row.locked:
                if "method" in p and p["method"] not in ("A", "S", "H"):
                    raise ValueError("无效制作方式")
                if "sku" in p:
                    row.sku = str(p["sku"]).strip().upper()
                if "method" in p:
                    if p["method"] not in ("A", "S", "H"):
                        raise ValueError("无效制作方式")
                    row.method = p["method"]
                if "selected" in p:
                    row.selected = bool(p["selected"])
                self._reopen_failed_preview([normalized_path(row.source)])
        elif action == "select":
            changed = []
            for row in self.rows:
                if not row.locked:
                    row.selected = not row.selected if p.get("mode") == "invert" else p.get("mode") == "all"
                    changed.append(normalized_path(row.source))
            self._reopen_failed_preview(changed)
        elif action == "batch":
            if "method" in p and p["method"] not in ("A", "S", "H"):
                raise ValueError("无效制作方式")
            changed = []
            for row in self.rows:
                if row.selected and not row.locked:
                    if "sku" in p:
                        row.sku = str(p["sku"]).strip().upper()
                    if "method" in p:
                        if p["method"] not in ("A", "S", "H"):
                            raise ValueError("无效制作方式")
                        row.method = p["method"]
                    changed.append(normalized_path(row.source))
            self._reopen_failed_preview(changed)
        elif action == "clear":
            self.rows.clear()
            self.quick_path = ""
            self.execution_summary = None
        elif action in ("execute", "undo"):
            if action == "execute":
                preview = preview_rows(self.rows, Settings(**{k: self.settings[k] for k in
                                       ("channel", "date", "same_as_input", "output_dir", "operation")}))
                if preview.errors:
                    raise ValueError("请先修正列表中的错误，再执行")
                plans = list(preview.plans.values())
                if not plans:
                    raise ValueError("没有可执行的素材")
                self._phase("execute", "正在执行")
                self._execute(plans)
            else:
                if not self.last_batch:
                    raise ValueError("没有可撤销的批次")
                self._phase("undo", "正在撤销")
                self._undo()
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
            self.update = None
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
            self._phase("download", "下载更新")
            self._install()
        else:
            raise ValueError(f"不支持的操作：{action}")

    def _start(self, label, work):
        job_id = uuid.uuid4().hex
        self.busy = True
        self._pending += 1
        progress = self._new_progress(job_id, label)
        self._jobs[job_id] = dict(job_id=job_id, action=label, status="queued",
                                 generation=self._generation, progress=progress, result=None, error="")
        if self._active_job is None:
            self.progress = progress
        self.details = ""
        self._queue.put((job_id, work))
        self._wake.set()
        return job_id

    def _worker(self):
        while True:
            job_id, work = self._queue.get()
            if job_id is None:
                try:
                    work()
                except Exception as exc:
                    self._internal_error("load_config", exc)
                self._queue.task_done()
                continue
            with self.lock:
                self._active_job = job_id
                job = self._jobs[job_id]
                job["status"] = "running"
                self.progress = job["progress"]
                self.message = self.details = ""
                generation = job["generation"]
            status = "completed"
            stage = job["action"]
            # 禁止持有 self.lock 做磁盘/网络、对话框或预览工作。
            try:
                extra = work() or {}
                self._refresh_counts()
                # 后到输入立即唤醒，旧输入不累计固定等待或重复扫描。
                self._wake.clear()
                if self._queue.empty():
                    self._wake.wait(0.12)
                if self._queue.empty() and generation == self._generation:
                    with self.lock:
                        rows = [replace(row) for row in self.rows]
                        settings = Settings(**{k: self.settings[k] for k in
                                             ("channel", "date", "same_as_input", "output_dir", "operation")})
                    if self._dirty_config:
                        stage = "save_config"
                        save_config({**self.settings, "github_repo": self.github_repo})
                        self._dirty_config = False
                    stage = "preview"
                    self._phase("preview", "正在更新预览")
                    preview = preview_rows(rows, settings, directory_cache=True)
                    with self.lock:
                        if generation == self._generation:
                            self._preview = preview
                            self._preview_generation = generation
                with self.lock:
                    job["result"] = dict(message=self.message, details=self.details, **extra)
            except Exception as exc:
                with self.lock:
                    if stage == "save_config" or (stage != "check_update" and not isinstance(exc, ValueError)):
                        job["program_error"] = self._internal_error(stage, exc)
                    self.message, self.details = str(exc), traceback.format_exc()
                    status, job["error"] = "failed", str(exc)
                    job["progress"]["errors"].append(str(exc))
                    if self.execution_summary and self.execution_summary["job_id"] == job_id:
                        self.execution_summary.update(status="failed", error=str(exc))
            finally:
                self._refresh_counts()
                with self.lock:
                    job["status"] = status
                    job["progress"]["phase"] = status
                    self._pending -= 1
                    self.busy = bool(self._pending)
                    self._active_job = None
                    # 有界保留最近已完成任务；未完成任务绝不移除。
                    for old in list(self._jobs)[:-100]:
                        if self._jobs[old]["status"] in ("completed", "failed"):
                            self._jobs.pop(old, None)
                self._queue.task_done()

    def _phase(self, phase, label):
        with self.lock:
            self.progress.update(phase=phase, label=label)

    def _scan_progress(self, done, total, path):
        with self.lock:
            self.progress.update(done=done, total=total, current_item=path)

    def _progress(self, done, total, record=None):
        with self.lock:
            self.progress.update(done=done, total=total)
            if self.progress["phase"] == "execute":
                self._pending_count = max(0, total - done)
            if record is not None:
                source, target = record.source, record.target
                if self.progress["phase"] == "undo":
                    source, target = target, source
                self.progress["current_item"] = f"{source.name} → {target.name}"
                if record.status != "pending":
                    count = {"success": "succeeded", "skipped": "skipped", "failed": "failed"}.get(record.status)
                    if count:
                        self.progress[count] += 1
                    if record.error:
                        self.progress["errors"].append(record.error)
                    item_id = normalized_path(record.source)
                    if record.status == "success" and self.progress["phase"] == "execute":
                        self.progress["completed_ids"].append(item_id)
                        self._ledger_count += 1
                    elif record.status == "success" and self.progress["phase"] == "undo":
                        self._ledger_count = max(0, self._ledger_count - 1)
                    elif record.status == "failed":
                        self.progress["failed_items"].append(dict(id=item_id, error=record.error))
                    if self.execution_summary is not None and self.progress["phase"] == "execute":
                        self.execution_summary.update(
                            done=done + self._execution_base, total=total + self._execution_base,
                            succeeded=len(self.progress["completed_ids"]),
                            skipped=self.progress["skipped"], failed=self.progress["failed"],
                            completed_ids=list(self.progress["completed_ids"]),
                            failed_items=copy.deepcopy(self.progress["failed_items"]))

    def _execute(self, plans):
        with self.lock:
            previous = list(self.execution_summary["completed_ids"]) if self.execution_summary else []
            self._execution_base = len(previous)
            self._pending_count = len(plans)
            self.progress["completed_ids"] = previous
            self.execution_summary = dict(job_id=self.progress["job_id"], status="running",
                                          done=len(previous), total=len(plans) + len(previous),
                                          succeeded=len(previous), skipped=0, failed=0,
                                          completed_ids=list(previous), failed_items=[])
        result = execute_batch(plans, progress=self._progress)
        for exc in result.internal_errors:
            self._internal_error("execute", exc)
        with self.lock:
            retained = [record for record in self.last_batch.records
                        if record.status == "success" and not record.undone and
                        normalized_path(record.source) in previous] if self.last_batch and previous else []
            self.last_batch = BatchResult(records=retained + result.records,
                                          errors=self.last_batch.errors + result.errors) if retained else result
            self.ledger.records.extend(result.records)
            for record in result.records:
                if record.status == "success":
                    row = next((r for r in self.rows if normalized_path(r.source) == normalized_path(record.source)), None)
                    if row:
                        row.origin = row.source
                        row.source = record.target
                        row.locked, row.selected = True, False
            self.history_blocked = False
            self.execution_summary["status"] = "completed"
            self.message = f"执行完成：成功 {result.succeeded} 项，失败 {result.failed} 项"
            self.details = "\n".join(result.errors + [r.error for r in result.records if r.error])
            self.progress["errors"].extend(result.errors)

    def _undo(self):
        self.execution_summary = None
        batch = self.last_batch
        result = undo_batch(batch, progress=self._progress)
        for exc in result.internal_errors:
            self._internal_error("undo", exc)
        with self.lock:
            for record in batch.records:
                if record.undone:
                    row = next((r for r in self.rows if normalized_path(r.source) == normalized_path(record.target)), None)
                    if row:
                        row.source, row.locked, row.selected = record.source, False, True
            self.last_batch = batch if any(r.status == "success" and not r.undone for r in batch.records) else None
            self.message = f"撤销完成：成功 {result.succeeded} 项，失败 {result.failed} 项"
            self.details = "\n".join(result.errors + [r.error for r in result.records if r.error])
            self.progress["errors"].extend(result.errors)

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
