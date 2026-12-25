"""仅 VIDEO_ID_HIDDEN=1 的静默验收保护，不介入正常生产窗口。"""
import ctypes
from ctypes import wintypes as wt
import os
import threading


def prepare(window):
    if os.environ.get("VIDEO_ID_HIDDEN") != "1":
        return

    state = dict(handle=None, thread_id=0, blocked_activations=0, pre_handle=False,
                 unhooked=False, cleanup_error="")
    window._hidden_hook_state = state
    window._hidden_hook_callback = None
    cleanup_lock = threading.Lock()
    user = ctypes.windll.user32
    callback_type = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int, wt.WPARAM, wt.LPARAM)
    user.SetWindowsHookExW.argtypes = [ctypes.c_int, callback_type, wt.HINSTANCE, wt.DWORD]
    user.SetWindowsHookExW.restype = wt.HANDLE
    user.CallNextHookEx.argtypes = [wt.HANDLE, ctypes.c_int, wt.WPARAM, wt.LPARAM]
    user.CallNextHookEx.restype = ctypes.c_ssize_t
    user.UnhookWindowsHookEx.argtypes = [wt.HANDLE]
    user.UnhookWindowsHookEx.restype = wt.BOOL
    ctypes.windll.kernel32.GetCurrentThreadId.restype = wt.DWORD

    def cleanup():
        with cleanup_lock:
            if state["handle"]:
                if not user.UnhookWindowsHookEx(state["handle"]):
                    state["cleanup_error"] = "UnhookWindowsHookEx failed"
                    return
                state["handle"] = None
                state["unhooked"] = True
                window._hidden_hook_callback = None

    window._hidden_cleanup = cleanup
    window.events.closed += cleanup

    def prepare_native(native):
        if native.IsHandleCreated:
            raise RuntimeError("隐藏验收必须在 HWND 创建前安装激活保护")
        state["pre_handle"] = True
        state["thread_id"] = ctypes.windll.kernel32.GetCurrentThreadId()

        def intercept(code, wparam, lparam):
            if code == 5:  # HCBT_ACTIVATE：阻断激活，绝不阻断创建或显示。
                state["blocked_activations"] += 1
                return 1
            return user.CallNextHookEx(state["handle"], code, wparam, lparam)

        callback = callback_type(intercept)
        state["handle"] = user.SetWindowsHookExW(5, callback, None, state["thread_id"])
        if not state["handle"]:
            raise ctypes.WinError()
        window._hidden_hook_callback = callback
        # 此处尚无 HWND，属性修改不重建句柄，不打断 WebView2 初始化。
        from System.Windows.Forms import FormStartPosition
        native.ShowInTaskbar = False
        native.StartPosition = FormStartPosition.Manual
        native.Left = native.Top = -32000
        native.Opacity = 0.0
        window._hidden_guard = "pre-handle-thread-WH_CBT"

    original_type = type(window)

    class HiddenWindow(original_type):
        def __setattr__(self, name, value):
            if name == "native" and value is not None and not state["pre_handle"]:
                prepare_native(value)
            super().__setattr__(name, value)

    window.__class__ = HiddenWindow

    def before_show():
        native = window.native
        hwnd = int(native.Handle.ToInt64())
        get = user.GetWindowLongPtrW if ctypes.sizeof(ctypes.c_void_p) == 8 else user.GetWindowLongW
        put = user.SetWindowLongPtrW if ctypes.sizeof(ctypes.c_void_p) == 8 else user.SetWindowLongW
        get.argtypes, get.restype = [wt.HWND, ctypes.c_int], ctypes.c_ssize_t
        put.argtypes, put.restype = [wt.HWND, ctypes.c_int, ctypes.c_ssize_t], ctypes.c_ssize_t
        style = get(hwnd, -20)
        put(hwnd, -20, (style | 0x08000000 | 0x00000080) & ~0x00040000)
        window._hidden_visibility_events = []
        user.GetForegroundWindow.restype = wt.HWND
        user.IsWindowVisible.argtypes = [wt.HWND]
        user.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]

        def observe(_sender, _event):
            rect = wt.RECT()
            user.GetWindowRect(hwnd, ctypes.byref(rect))
            window._hidden_visibility_events.append(dict(
                visible=bool(user.IsWindowVisible(hwnd)), opacity=float(native.Opacity),
                show_in_taskbar=bool(native.ShowInTaskbar), foreground=user.GetForegroundWindow() == hwnd,
                rect=[rect.left, rect.top, rect.right, rect.bottom], exstyle=get(hwnd, -20)))
            del window._hidden_visibility_events[:-20]

        # 仅观察原生生命周期，不拦截消息、不替换 pywebview 或 CLR 方法。
        native.VisibleChanged += observe
        native.Shown += observe
        window._hidden_observer = observe

    window.events.before_show += before_show
