"""v2.0.2 更新并发、诊断边界与隔离导出，无可见窗口或公网请求。"""
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
import shutil
import subprocess
from unittest.mock import patch

from app.error_log import ErrorLog, desktop_dir, redact
from app.web_api import WebAPI


class V202Tests(unittest.TestCase):
    def test_ui_server_listens_synchronously_without_fqdn_and_serves_nocache(self):
        from app.main import _start_ui_server
        from http.client import HTTPConnection
        import socket
        import socketserver
        static = self.root / "static"
        static.mkdir()
        (static / "index.html").write_text("<title>isolated-ui</title>", encoding="utf-8")
        caller, bind_threads = threading.get_ident(), []
        original = socketserver.TCPServer.server_bind
        def bind(server):
            bind_threads.append(threading.get_ident())
            return original(server)
        with patch("socket.getfqdn", side_effect=AssertionError("禁止反向 DNS")), patch(
                "socketserver.TCPServer.server_bind", bind):
            server = _start_ui_server(static)
            try:
                self.assertEqual(bind_threads, [caller])
                self.assertEqual(server.server_name, "127.0.0.1")
                self.assertGreater(server.server_port, 0)
                self.assertEqual(server.socket.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN), 1)
                self.assertTrue(server.daemon_threads)
                self.assertTrue(server._ui_thread.daemon)
                connection = HTTPConnection("127.0.0.1", server.server_port, timeout=2)
                try:
                    connection.request("GET", "/index.html")
                    response = connection.getresponse()
                    self.assertEqual(response.status, 200)
                    self.assertEqual(response.getheader("Cache-Control"), "no-cache, no-store, must-revalidate")
                    self.assertIn(b"isolated-ui", response.read())
                finally:
                    connection.close()
            finally:
                server.shutdown()
                server.server_close()
                server._ui_thread.join(1)
            self.assertFalse(server._ui_thread.is_alive())

    def test_ui_server_isolates_directory_and_releases_listener(self):
        from app.main import _start_ui_server
        from http.client import HTTPConnection
        import socket
        static = self.root / "static"
        static.mkdir()
        (self.root / "outside.txt").write_text("outside-private-fixture", encoding="utf-8")
        server = _start_ui_server(static)
        port = server.server_port
        try:
            for path in ("/../outside.txt", "/%2e%2e/outside.txt"):
                connection = HTTPConnection("127.0.0.1", port, timeout=2)
                try:
                    connection.request("GET", path)
                    response = connection.getresponse()
                    self.assertEqual(response.status, 404)
                    self.assertNotIn(b"outside-private-fixture", response.read())
                finally:
                    connection.close()
        finally:
            server.shutdown()
            server.server_close()
            server._ui_thread.join(1)
        self.assertEqual(server.socket.fileno(), -1)
        self.assertFalse(server._ui_thread.is_alive())
        with socket.socket() as client:
            client.settimeout(.5)
            self.assertNotEqual(client.connect_ex(("127.0.0.1", port)), 0)

    def test_hidden_cbt_installed_before_handle_and_unhooked(self):
        from types import SimpleNamespace, ModuleType
        from unittest.mock import Mock
        from app.hidden_mode import prepare
        class Event:
            def __init__(self):
                self.handlers = []
            def __iadd__(self, callback):
                self.handlers.append(callback)
                return self
        class Window:
            def __init__(self):
                self.native = None
                self.events = SimpleNamespace(closed=Event(), before_show=Event())
        user = Mock()
        user.SetWindowsHookExW.return_value = 123
        user.UnhookWindowsHookEx.return_value = True
        user.CallNextHookEx.return_value = 0
        kernel = Mock()
        kernel.GetCurrentThreadId.return_value = 456
        forms = ModuleType("System.Windows.Forms")
        forms.FormStartPosition = SimpleNamespace(Manual="manual")
        modules = {"System": ModuleType("System"), "System.Windows": ModuleType("System.Windows"),
                   "System.Windows.Forms": forms}
        with patch("app.hidden_mode.ctypes.windll.user32", user), patch(
                "app.hidden_mode.ctypes.windll.kernel32", kernel), patch.dict(sys.modules, modules):
            window = Window()
            prepare(window)
            user.SetWindowsHookExW.assert_not_called()
            native = SimpleNamespace(IsHandleCreated=False)
            window.native = native
            self.assertFalse(native.ShowInTaskbar)
            self.assertEqual((native.Left, native.Top, native.Opacity), (-32000, -32000, 0.0))
            self.assertEqual(native.StartPosition, "manual")
            self.assertTrue(window._hidden_hook_state["pre_handle"])
            args = user.SetWindowsHookExW.call_args.args
            self.assertEqual((args[0], args[2], args[3]), (5, None, 456))
            self.assertEqual(args[1](5, 0, 0), 1)
            self.assertEqual(args[1](2, 0, 0), 0)
            self.assertEqual(window._hidden_hook_state["blocked_activations"], 1)
            window.events.closed.handlers[0]()
            window._hidden_cleanup()
            user.UnhookWindowsHookEx.assert_called_once_with(123)
            self.assertTrue(window._hidden_hook_state["unhooked"])
            self.assertIsNone(window._hidden_hook_callback)

    def test_hidden_guard_production_noop(self):
        from app.hidden_mode import prepare
        from types import SimpleNamespace
        with patch.dict(os.environ, VIDEO_ID_HIDDEN="0"):
            prepare(SimpleNamespace())  # 生产分支不得触碰 native 或 event。
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="v202-")
        self.root = Path(self.temp.name)
        self.env = patch.dict(os.environ, {
            "VIDEO_ID_DATA_DIR": str(self.root / "data"),
            "VIDEO_ID_CONFIG_PATH": str(self.root / "data/config.json"),
            "VIDEO_ID_DESKTOP_DIR": str(self.root / "desktop"),
            "VIDEO_ID_HISTORY_PATH": str(self.root / "data/history.json"),
            "VIDEO_ID_DISABLE_AUTO_UPDATE": "0", "VIDEO_ID_HIDDEN": "1"})
        self.env.start()
        self.api = WebAPI()
        self.api._queue.join()

    def tearDown(self):
        self.api._queue.join()
        self.env.stop()
        self.temp.cleanup()

    def job(self, action, payload=None):
        response = self.api.call(action, payload)
        self.api._queue.join()
        return self.api._jobs[response["job_id"]] if response.get("job_id") else response

    def test_auto_independent_daemon_not_busy_and_cached(self):
        entered, release = threading.Event(), threading.Event()
        info = dict(available=True, version="v2.0.3", notes="test")
        observed = []
        def slow(repo, **kwargs):
            self.assertEqual(kwargs["timeout"], 8)
            observed.append(threading.current_thread())
            entered.set()
            release.wait(3)
            return info
        with patch("app.updater.check_update", side_effect=slow) as check:
            try:
                start = time.monotonic()
                self.assertTrue(self.api.call("auto_check_update")["ok"])
                self.assertLess(time.monotonic() - start, .2)
                self.assertTrue(entered.wait(1))
                self.assertFalse(self.api.busy)
                self.assertTrue(observed[0].daemon)
                self.assertNotEqual(observed[0].name, "material-id-worker")
                self.assertEqual(self.job("clear")["status"], "completed")
                self.api.call("auto_check_update")
                self.assertEqual(check.call_count, 1)
            finally:
                release.set()
                observed[0].join(2)
        self.assertEqual(self.api.call("state")["state"]["update"], info)

    def test_auto_offline_silent(self):
        with patch("app.updater.check_update", side_effect=RuntimeError("offline")):
            self.api.call("auto_check_update")
            deadline = time.monotonic() + 2
            while self.api._auto_running and time.monotonic() < deadline:
                time.sleep(.01)
        self.assertIsNone(self.api.program_error)
        self.assertFalse(self.api.error_log.errors)
        self.assertEqual(self.api.message, "")
        self.assertIsNone(self.api.update)

    def test_disable_and_manual_prevent_auto(self):
        with patch("app.updater.check_update", return_value={}) as check:
            with patch.dict(os.environ, VIDEO_ID_DISABLE_AUTO_UPDATE="1"):
                self.api.call("auto_check_update")
            check.assert_not_called()
            self.job("check_update", {"repo": "invalid"})
            self.api.call("auto_check_update")
            check.assert_not_called()
        self.assertIsNone(self.api.program_error)

    def test_business_and_network_errors_not_program_crash(self):
        self.assertFalse(self.api.call("settings", {"output_dir": '"X:/one" "X:/two"'})["ok"])
        self.job("execute")
        self.job("import", {"text": str(self.root / "missing")})
        file = self.root / "unrecognized.mp4"
        file.write_bytes(b"test")
        self.job("import", {"text": str(file)})
        self.job("execute")
        with patch("app.updater.check_update", side_effect=RuntimeError("network")):
            self.job("check_update", {"repo": "owner/repo"})
        self.assertIsNone(self.api.program_error)

    def test_row_permission_failure_stays_inline(self):
        file = self.root / "DEMO123456.mp4"
        file.write_bytes(b"test")
        self.job("import", {"text": str(file)})
        with patch("app.executor._rename_no_replace", side_effect=PermissionError("in use")):
            self.job("execute")
        self.assertIsNone(self.api.program_error)
        self.assertEqual(self.api.execution_summary["failed"], 1)

    def test_internal_worker_sync_and_frontend_errors(self):
        with patch.object(self.api, "_dispatch", side_effect=KeyError("internal")):
            self.assertEqual(self.job("clear")["status"], "failed")
        self.assertEqual(self.api.program_error["type"], "KeyError")
        with patch.object(self.api.error_log, "export", side_effect=RuntimeError("disk")):
            response = self.api.call("export_error_log")
        self.assertEqual(response["program_error"]["type"], "RuntimeError")
        self.api.call("report_frontend_error", dict(source="window.onerror", type="TypeError",
                                                  message="frontend", stack="full-stack"))
        self.assertEqual(self.api.program_error["stack"], "full-stack")
        self.assertEqual(len(self.api.error_log.errors), 3)

    def test_frontend_error_id_preserved_across_state_and_normal_operation(self):
        error = dict(id="js-regression-123", source="window.onerror", type="TypeError",
                     message="frontend", stack="test-stack")
        response = self.api.call("report_frontend_error", error)
        self.assertEqual(response["program_error"]["id"], error["id"])
        self.job("clear")
        self.assertEqual(self.api.call("state")["state"]["program_error"]["id"], error["id"])
        again = self.api.call("report_frontend_error", error)
        self.assertEqual(again["program_error"]["id"], error["id"])
        self.assertEqual(len(self.api.error_log.errors), 1)
        bad = self.api.error_log.record("frontend", message="test", error_id="invalid\nid")
        self.assertNotEqual(bad["id"], "invalid\nid")
        self.assertEqual(len(bad["id"]), 32)

    def test_empty_internal_exception_always_has_summary(self):
        with patch.object(self.api, "_dispatch", side_effect=AssertionError()):
            self.job("clear")
        self.assertEqual(self.api.program_error["type"], "AssertionError")
        self.assertIn("AssertionError", self.api.program_error["message"])
        self.assertIn("AssertionError", self.api.program_error["stack"])
        self.assertTrue(self.api.error_log.record("test", RuntimeError())["message"])

    def test_manual_update_failure_clears_stale_available_cache(self):
        self.api.update = dict(available=True, version="v2.0.3")
        with patch("app.updater.check_update", side_effect=RuntimeError("offline")):
            self.job("check_update", {"repo": "owner/repo"})
        self.assertIsNone(self.api.update)
        self.assertIsNone(self.api.call("state")["state"]["update"])
        self.job("clear")
        self.assertIsNone(self.api.call("state")["state"]["update"])
        self.assertIsNone(self.api.program_error)

    def test_auto_timeout_message_uses_actual_timeout(self):
        from app import updater
        with patch("app.updater.urlopen", side_effect=TimeoutError()):
            with self.assertRaisesRegex(RuntimeError, r"8 秒"):
                updater._open("https://example.test", timeout=8.0)

    @unittest.skipUnless(shutil.which("node"), "前端回归需要 Node.js")
    def test_frontend_crash_ids_empty_summary_cache_and_quiet_toasts(self):
        source = Path(__file__).parents[1] / "web_ui/app.js"
        script = r"""
const fs = require('node:fs'), vm = require('node:vm'), assert = require('node:assert/strict');
const elements = {};
function el(id) { return elements[id] ||= {textContent:'', classList:{
  values:new Set(['hidden']), add(x){this.values.add(x)}, remove(x){this.values.delete(x)},
  contains(x){return this.values.has(x)}}}; }
let clock=100000;
class ClockDate extends Date { static now(){return clock;} }
const context = {window:{}, document:{readyState:'loading',addEventListener(){},getElementById:el},
  Date:ClockDate, console, Promise, Set, WeakSet, Map, setTimeout(){}, clearTimeout(){}, setInterval(){}, clearInterval(){}};
let src = fs.readFileSync(process.argv[1],'utf8');
const marker="  if (document.readyState === 'loading')";
assert.ok(src.includes(marker));
src=src.replace(marker, `window.test={S,showCrash,takeUpdate,frontendError,call,applyState,finishJob,versionLabel};
render=function(){};syncModals=function(){};startPoll=function(){};stopPoll=function(){};
toast=function(t,m){S.toastLog.push({tone:t,message:m})};
`+marker);
vm.createContext(context);vm.runInContext(src,context);
(async()=>{
 const t=context.window.test,S=t.S;
 let item={id:'js-regression',type:'TypeError',message:'frontend',time:'2026-01-01T12:00:00',source:'test'};
 t.showCrash(item);el('crashModal').classList.add('hidden');clock+=6001;
 t.showCrash({...item});assert.equal(el('crashModal').classList.contains('hidden'),true);
 context.window.pywebview={api:{call:async()=>({ok:true,program_error:{...item,id:'canonical-id'}})}};
 t.frontendError('window.onerror',new Error('canonical-probe'));await Promise.resolve();await Promise.resolve();
 el('crashModal').classList.add('hidden');clock+=6001;t.showCrash({...item,id:'canonical-id'});
 assert.equal(el('crashModal').classList.contains('hidden'),true);
 t.showCrash({id:'blank-error',type:'AssertionError',message:'',time:'2026-01-01T12:00:00',source:'test'});
 assert.equal(el('crashModal').classList.contains('hidden'),false);
 assert.ok(el('crashSummary').textContent.includes('AssertionError'));
 assert.ok(el('crashSummary').textContent.includes('2026-01-01 12:00:00'));
 assert.equal(t.versionLabel('vv2.0.3'),'v2.0.3');
 S.update={available:true};t.takeUpdate({update:null});assert.equal(S.update,null);
 const st={rows:[],settings:{},busy:false,update:null,progress:null};
 S.state={...st,busy:true};S.sawBusy=true;
 t.finishJob({status:'failed',action:'settings',program_error:{id:'internal'}});
 t.applyState({...st,message:'internal'});
 assert.equal(S.toastLog.length,0);
 S.state={...st,busy:true};S.sawBusy=true;t.finishJob({status:'failed',action:'check_update'});
 t.applyState({...st,message:'offline'});assert.equal(S.toastLog.length,0);
 context.window.pywebview.api.call=async()=>({ok:false,message:'internal',program_error:{id:'sync-error',type:'Error',message:'internal'},state:st});
 await t.call('settings',{});assert.equal(S.toastLog.length,0);
 context.window.pywebview.api.call=async()=>({ok:false,message:'offline',state:st});
 await t.call('check_update',{});assert.equal(S.toastLog.length,0);
 console.log('FRONTEND_REGRESSIONS_OK');
})().catch(e=>{console.error(e);process.exitCode=1});
"""
        result = subprocess.run([shutil.which("node"), "-e", script, str(source)], capture_output=True,
                                encoding="utf-8", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                                timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("FRONTEND_REGRESSIONS_OK", result.stdout)

    def test_config_save_failure_is_internal(self):
        with patch("app.web_api.save_config", side_effect=OSError("cannot save")):
            self.job("settings", {"channel": "TM"})
        self.assertEqual(self.api.program_error["source"], "save_config")

    def test_config_read_failure_is_internal_but_missing_is_normal(self):
        self.assertIsNone(self.api.program_error)
        folder = self.root / "data"
        folder.mkdir(exist_ok=True)
        (folder / "config.json").write_text("{broken", encoding="utf-8")
        other = WebAPI()
        other._queue.join()
        self.assertEqual(other.program_error["source"], "load_config")
        self.assertEqual(other.program_error["type"], "JSONDecodeError")
        self.assertFalse(other.busy)

    def test_export_isolated_content_unique_and_utf8(self):
        self.assertEqual(desktop_dir(), self.root / "desktop")
        self.api.error_log.trace("settings")
        try:
            raise TypeError("token=private-value failure")
        except TypeError as exc:
            self.api._internal_error("test", exc)
        first = self.api.call("export_error_log")["exported"]
        second = self.api.call("export_error_log")["exported"]
        self.assertNotEqual(first["path"], second["path"])
        path = Path(first["path"])
        self.assertEqual(path.parent, self.root / "desktop")
        self.assertTrue(path.name.startswith("素材id命名工具_错误日志_"))
        content = path.read_text(encoding="utf-8-sig")
        for text in ("2.0.2", "exported_at", "TypeError", "Traceback", "recent_operations", "runtime"):
            self.assertIn(text, content)
        self.assertNotIn("private-value", content)
        with patch("app.error_log.subprocess.Popen") as popen:
            self.api.call("open_error_location")
            popen.assert_not_called()

    def test_known_folder_fallback(self):
        with patch.dict(os.environ):
            os.environ.pop("VIDEO_ID_DESKTOP_DIR", None)
            if os.name == "nt":
                with patch("ctypes.windll.shell32.SHGetKnownFolderPath", return_value=-1):
                    self.assertEqual(desktop_dir(), Path.home() / "Desktop")
            else:
                self.assertEqual(desktop_dir(), Path.home() / "Desktop")

    @unittest.skipUnless(os.name == "nt", "Windows Known Folder API")
    def test_known_folder_redirect_success(self):
        import ctypes
        expected = str(self.root / "redirected-desktop")
        value = ctypes.c_wchar_p(expected)
        def get(_guid, _flags, _token, output):
            ctypes.cast(output, ctypes.POINTER(ctypes.c_wchar_p))[0] = value
            return 0
        with patch.dict(os.environ):
            os.environ.pop("VIDEO_ID_DESKTOP_DIR", None)
            with patch("ctypes.windll.shell32.SHGetKnownFolderPath", side_effect=get), patch(
                    "ctypes.windll.ole32.CoTaskMemFree") as free:
                self.assertEqual(desktop_dir(), Path(expected))
                free.assert_called_once()

    def test_rotation_bounded_and_redaction(self):
        log = ErrorLog()
        log.MAX_BYTES = 2048
        for _ in range(60):
            log.record("test", message="x" * 900, kind="Test", stack="token=do-not-leak")
        self.assertEqual(len(log.errors), 30)
        logs = list((self.root / "data/logs").glob("error.log*"))
        self.assertLessEqual(len(logs), 3)
        self.assertTrue(all(p.stat().st_size <= 2048 for p in logs))
        self.assertNotIn("do-not-leak", "".join(p.read_text(encoding="utf-8") for p in logs))
        for value in ("token=abc", "Authorization: Bearer abc", "https://user:pass@example.test", "ghp_abc123"):
            self.assertNotIn("abc", redact(value))

    def test_process_hooks_record_and_notify(self):
        old_sys, old_thread = sys.excepthook, threading.excepthook
        received = []
        try:
            self.api.error_log.install_hooks(received.append)
            sys.excepthook(RuntimeError, RuntimeError("process"), None)
            from types import SimpleNamespace
            threading.excepthook(SimpleNamespace(exc_type=TypeError, exc_value=TypeError("thread"), exc_traceback=None))
        finally:
            sys.excepthook, threading.excepthook = old_sys, old_thread
        self.assertEqual([i["source"] for i in received], ["sys.excepthook", "threading.excepthook"])
