"""方案 1：冷白左右联动工作台。所有 Tk 调用只发生于主线程。"""

import copy
import datetime as dt
import os
import queue
import sys
import threading
import tkinter as tk
import tkinter.font as tkfont
import traceback
from pathlib import Path
from tkinter import filedialog, ttk
from typing import Any, Callable

from .constants import CHANNELS, VIDEO_EXTENSIONS, IMAGE_EXTENSIONS, KIND_LABELS, TARGET_KINDS
from .controller import FileRow, Preview, Settings, clean_path, preview_rows
from .executor import BatchResult, execute_batch, undo_batch
from .export import export_csv, to_tsv
from .naming import normalize_date
from .parser import assert_no_nested, normalize_sku, normalized_path, parse_paths
from .storage import load_config, save_config

COLORS = dict(bg="#f3f5f8", sf="#ffffff", bd="#dde2e8", bd2="#c8cfd8",
              tx="#19202a", sub="#6a7381", ac="#2456d3", acs="#e8eefc",
              warn="#b25b00", warns="#fff4e3", ok="#16794a", oks="#e6f4ec")
ROW_HEIGHT = 72
RAIL_WIDTH = 304
OUTPUT_PLACEHOLDER = "粘贴输出文件夹地址，或点右侧选择"


def asset_path(name: str) -> Path:
    """兼容源码与单文件解包目录，运行时无需第三方图像库。"""
    bundle = getattr(sys, "_MEIPASS", None)
    base = Path(bundle) / "app" if bundle else Path(__file__).resolve().parent
    return base / "assets" / name


def desktop_work_area(root: tk.Tk) -> tuple[tuple[int, int, int, int], tuple[int, int]]:
    """只读主屏工作区与窗口边框尺寸，排除任务栏；失败时保守回退。"""
    area = (0, 0, root.winfo_screenwidth(), root.winfo_screenheight())
    chrome = (16, 48)
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        try:
            user = ctypes.windll.user32
            rect = wintypes.RECT()
            user.SystemParametersInfoW.argtypes = [wintypes.UINT, wintypes.UINT, ctypes.c_void_p, wintypes.UINT]
            if user.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0):
                area = (rect.left, rect.top, rect.right, rect.bottom)
            frame = wintypes.RECT(0, 0, 100, 100)
            user.AdjustWindowRectEx.argtypes = [ctypes.POINTER(wintypes.RECT), wintypes.DWORD,
                                               wintypes.BOOL, wintypes.DWORD]
            if user.AdjustWindowRectEx(ctypes.byref(frame), 0x00CF0000, False, 0):
                chrome = (frame.right - frame.left - 100, frame.bottom - frame.top - 100)
        except (AttributeError, OSError):
            pass
    return area, chrome


def centered_geometry(scale: float, area: tuple[int, int, int, int],
                      chrome: tuple[int, int], minimum: bool = False) -> tuple[int, int, int, int, int, int]:
    """优先保持既定最小尺寸；物理工作区确实不足时仅限高，避免遮底。"""
    left, top, right, bottom = area
    margin = 8
    available_width = max(1, right - left - chrome[0] - 2 * margin)
    available_height = max(1, bottom - top - chrome[1] - 2 * margin)
    min_width = min(round(1160 * scale), available_width)
    min_height = min(round(660 * scale), available_height)
    width = min(round((1160 if minimum else 1240) * scale), available_width)
    height = min(round((660 if minimum else 740) * scale), available_height)
    x = left + (right - left - width - chrome[0]) // 2
    y = top + (bottom - top - height - chrome[1]) // 2
    return width, height, x, y, min_width, min_height


def enable_dpi_awareness() -> None:
    if os.name != "nt":
        return
    import ctypes
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except (AttributeError, OSError):
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except (AttributeError, OSError):
            pass


class Tooltip:
    def __init__(self, widget: tk.Widget, text: Callable[[], str]) -> None:
        self.widget, self.text = widget, text
        self.window: tk.Toplevel | None = None
        self.timer: str | None = None
        widget.bind("<Enter>", self.enter, add="+")
        widget.bind("<Leave>", self.hide, add="+")
        widget.bind("<ButtonPress>", self.hide, add="+")
        widget.bind("<Destroy>", self.hide, add="+")

    def enter(self, _event: Any) -> None:
        self.timer = self.widget.after(550, self.show)

    def show(self) -> None:
        self.timer = None
        if not self.widget.winfo_exists():
            return
        self.window = tk.Toplevel(self.widget)
        self.window.overrideredirect(True)
        self.window.attributes("-topmost", True)
        label = tk.Label(self.window, text=self.text(), bg=COLORS["tx"], fg="white",
                         font=("Microsoft YaHei UI", 9), padx=8, pady=5, wraplength=650)
        label.pack()
        self.window.update_idletasks()
        x = min(self.widget.winfo_rootx(), self.widget.winfo_screenwidth() - self.window.winfo_reqwidth() - 12)
        y = min(self.widget.winfo_rooty() + self.widget.winfo_height() + 4,
                self.widget.winfo_screenheight() - self.window.winfo_reqheight() - 12)
        self.window.geometry(f"+{max(x, 0)}+{max(y, 0)}")

    def hide(self, _event: Any = None) -> None:
        if self.timer:
            try:
                self.widget.after_cancel(self.timer)
            except tk.TclError:
                pass
            self.timer = None
        if self.window:
            self.window.destroy()
            self.window = None


class Workbench:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self._icon_image: tk.PhotoImage | None = None
        try:
            root.iconbitmap(default=str(asset_path("app_icon.ico")))
        except (tk.TclError, OSError):
            pass
        try:
            self._icon_image = tk.PhotoImage(file=str(asset_path("app_icon_64.png")))
            root.iconphoto(True, self._icon_image)
        except (tk.TclError, OSError):
            pass
        self.scale = float(os.environ.get("VIDEO_ID_UI_SCALE", root.winfo_fpixels("1i") / 96))
        self.rows: list[FileRow] = []
        self.preview = Preview()
        self.last_batch: BatchResult | None = None
        self.ledger = BatchResult()
        self.details = ""
        self.busy = False
        self._normalizing_output = False
        self.preview_pending = False
        self.generation = 0
        self.runtime_errors: list[str] = []
        self.history_blocked = False
        self.closed = False
        self.tasks: queue.Queue[tuple[str, Callable[[], Any]]] = queue.Queue()
        self.events: queue.Queue[tuple[str, Any]] = queue.Queue()
        self.widgets_to_lock: list[tk.Widget] = []
        self.row_views: list[dict[str, Any]] = []
        self._refresh_timer: str | None = None
        config = load_config()
        self.channel = tk.StringVar(value=config["channel"])
        self.day = tk.StringVar(value=dt.date.today().isoformat())
        self.same = tk.BooleanVar(value=config["same_as_input"])
        self.output = tk.StringVar(value=config["output_dir"])
        self.operation = tk.StringVar(value=config["operation"])
        self.material = tk.StringVar(value=config.get("material", "V"))
        self.image_object = tk.StringVar(value=config.get("image_object", "image_folder"))
        self.batch_sku = tk.StringVar()
        self.select_all_var = tk.BooleanVar()
        self.recursive = tk.BooleanVar()
        self.status_var = tk.StringVar(value="先导入视频；左侧规则变化会实时刷新右侧预览")
        self._build()
        self.root.report_callback_exception = self._tk_error
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        threading.Thread(target=self._worker, daemon=True, name="video-id-worker").start()
        self._poll_id = self.root.after(40, self._poll)
        for variable in (self.channel, self.day, self.same, self.operation):
            variable.trace_add("write", self._rules_changed)
        self.output.trace_add("write", self._output_changed)
        self.material.trace_add("write", self._import_mode_changed)
        self.image_object.trace_add("write", self._import_mode_changed)
        self._import_mode_changed()
        self._paint_rules()
        self._paint_preview()

    def p(self, value: float) -> int:
        return round(value * self.scale)

    def font(self, size: int = 13, mono: bool = False, bold: bool = False) -> tuple:
        return ("Consolas" if mono else "Microsoft YaHei UI", -self.p(size),
                "bold" if bold else "normal")

    def frame(self, parent: tk.Widget, color: str = "sf", **kwargs: Any) -> tk.Frame:
        return tk.Frame(parent, bg=COLORS[color], **kwargs)

    def label(self, parent: tk.Widget, text: str = "", color: str = "tx",
              size: int = 13, **kwargs: Any) -> tk.Label:
        return tk.Label(parent, text=text, bg=parent.cget("bg"), fg=COLORS[color],
                        font=self.font(size), borderwidth=0, anchor="w", **kwargs)

    def button(self, parent: tk.Widget, text: str, command: Callable,
               primary: bool = False, width: int | None = None) -> tk.Button:
        button = tk.Button(parent, text=text, command=command, font=self.font(12),
                           bg=COLORS["ac"] if primary else COLORS["sf"],
                           fg="white" if primary else COLORS["tx"],
                           activebackground=COLORS["acs"], activeforeground=COLORS["ac"],
                           disabledforeground=COLORS["sub"], relief="flat",
                           borderwidth=0, highlightthickness=1,
                           highlightbackground=COLORS["ac" if primary else "bd2"],
                           highlightcolor=COLORS["ac"], cursor="hand2", padx=self.p(9), pady=self.p(4),
                           takefocus=True)
        if width is not None:
            button.configure(width=width)
        self.widgets_to_lock.append(button)
        return button

    def entry(self, parent: tk.Widget, variable: tk.StringVar, mono: bool = False) -> tk.Entry:
        entry = tk.Entry(parent, textvariable=variable, font=self.font(12, mono),
                         relief="flat", bd=0, highlightthickness=1,
                         highlightbackground=COLORS["bd2"], highlightcolor=COLORS["ac"],
                         insertbackground=COLORS["tx"], bg="white", fg=COLORS["tx"])
        self.widgets_to_lock.append(entry)
        return entry

    def divider(self, parent: tk.Widget) -> None:
        tk.Frame(parent, height=1, bg=COLORS["bd"]).pack(fill="x")

    def _build(self) -> None:
        root = self.root
        root.title("素材id命名工具")
        root.configure(bg=COLORS["bg"])
        self.work_area, self.window_chrome = desktop_work_area(root)
        self.position_window()
        root.grid_columnconfigure(1, weight=1)
        root.grid_rowconfigure(0, weight=1)
        rail = self.frame(root, width=self.p(RAIL_WIDTH))
        rail.grid(row=0, column=0, sticky="nsew")
        rail.pack_propagate(False)
        self.rail = rail
        border = tk.Frame(root, width=1, bg=COLORS["bd"])
        border.grid(row=0, column=0, sticky="nse")
        self.main = self.frame(root, "bg")
        self.main.grid(row=0, column=1, sticky="nsew")

        def section(title: str) -> tk.Frame:
            box = self.frame(rail)
            box.pack(fill="x", padx=self.p(14), pady=(self.p(4), self.p(4)))
            self.label(box, title, "sub", 12).pack(fill="x", pady=(0, self.p(4)))
            return box

        types = section("素材类型")
        type_row = self.frame(types)
        type_row.pack(fill="x")
        self.material_buttons = {}
        for material, text in (("V", "视频 (V)"), ("P", "图片 (P)")):
            button = self.button(type_row, text, lambda m=material: self.material.set(m))
            button.pack(side="left", fill="x", expand=True)
            self.material_buttons[material] = button
        self.image_options = self.frame(types)
        self.label(self.image_options, "图片命名对象", "sub", 11).pack(fill="x", pady=(self.p(4), self.p(3)))
        self.image_buttons = {}
        image_modes = self.frame(self.image_options)
        image_modes.pack(fill="x")
        for kind, text in (("image_folder", "改文件夹名（套图）"), ("image_file", "改单张图名（单图）")):
            button = self.button(image_modes, text, lambda k=kind: self.image_object.set(k))
            button.configure(padx=0, pady=self.p(2), font=self.font(11))
            button.pack(side="left", fill="x", expand=True)
            self.image_buttons[kind] = button
        self.label(self.image_options, "套图只改文件夹名，内部图片原样不动。", "sub", 11).pack(fill="x", pady=(self.p(3), 0))
        self.divider(rail)
        channels = section("1   归属平台")
        self.channel_buttons: dict[str, tk.Button] = {}
        grid = self.frame(channels)
        grid.pack(fill="x")
        for column in range(2):
            grid.grid_columnconfigure(column, weight=1, uniform="channels")
        for index, (name, code) in enumerate(CHANNELS.items()):
            btn = self.button(grid, f"{code}   {name}", lambda c=code: self.channel.set(c))
            btn.configure(anchor="w", padx=self.p(9), pady=self.p(1))
            btn.grid(row=index // 2, column=index % 2, sticky="ew",
                     padx=(0 if index % 2 == 0 else self.p(6), 0), pady=(0, self.p(3)))
            self.channel_buttons[code] = btn
        self.divider(rail)
        date = section("2   生成日期")
        date_row = self.frame(date)
        date_row.pack(fill="x")
        self.date_entry = self.entry(date_row, self.day, True)
        self.date_entry.pack(side="left", fill="x", expand=True, ipady=self.p(6))
        self.button(date_row, "今天", lambda: self.day.set(dt.date.today().isoformat())).pack(
            side="left", padx=(self.p(6), 0))
        self.date_hint = self.label(date, "格式：YYYY-MM-DD", "sub", 11)
        self.date_hint.pack(fill="x", pady=(self.p(5), 0))
        self.divider(rail)
        output = section("3   输出位置")
        self.same_check = tk.Checkbutton(
            output, text="输入地址 = 输出地址（原地重命名）", variable=self.same,
            command=self._on_same_toggled,
            bg=COLORS["sf"], fg=COLORS["tx"], activebackground=COLORS["sf"],
            selectcolor="white", font=self.font(12), bd=0, highlightthickness=0, anchor="w")
        self.same_check.pack(fill="x", pady=(0, self.p(8)))
        self.widgets_to_lock.append(self.same_check)
        self.output_holder = self.frame(output)
        self.output_holder.pack(fill="x")
        self.output_entry = self.entry(self.output_holder, self.output)
        self.output_entry.pack(fill="x", ipady=self.p(5))
        self.output_placeholder = self.label(self.output_holder, OUTPUT_PLACEHOLDER, "sub", 12)
        self.output_placeholder.place(x=self.p(6), y=self.p(7))
        self.output_placeholder.bind("<Button-1>", lambda _e: self.output_entry.focus_set())
        self.output_entry.bind("<FocusIn>", lambda _e: self._placeholder(False))
        self.output_entry.bind("<FocusOut>", self._output_focus_out)
        self.output_entry.bind("<Return>", self._on_output_return)
        self.output_actions = self.frame(output)
        self.output_actions.pack(fill="x", pady=(self.p(4), 0))
        self.pick_output_button = self.button(self.output_actions, "选择文件夹", self.pick_output)
        self.pick_output_button.pack(side="right")
        self.output_modes = self.frame(self.output_actions)
        self.mode_buttons: dict[str, tk.Button] = {}
        for operation, text in (("copy", "复制·推荐"), ("move", "移动")):
            btn = self.button(self.output_modes, text, lambda op=operation: self.operation.set(op))
            btn.pack(side="left", fill="x", expand=True)
            self.mode_buttons[operation] = btn
        self.output_hint = self.label(output, "", "sub", 11, wraplength=self.p(276), justify="left")
        self.output_hint.pack(fill="x", pady=(self.p(6), 0))
        self.divider(rail)
        template = section("4   当前编码模板")
        self.template = tk.Text(template, height=2, wrap="char", font=self.font(12, True),
                                bg=COLORS["bg"], relief="flat", bd=0, padx=self.p(9), pady=self.p(8),
                                highlightthickness=1, highlightbackground=COLORS["bd"], takefocus=0)
        self.template.pack(fill="x")
        for tag in ("tx", "ac", "ok"):
            self.template.tag_configure(tag, foreground=COLORS[tag])
        legend = self.frame(template)
        legend.pack(fill="x", pady=(self.p(8), 0))
        for color, text in (("tx", "款号"), ("ac", "平台·日期"), ("ok", "素材+方式+流水")):
            self.label(legend, "■ " + text, color, 10).pack(side="left", padx=(0, self.p(6)))
        self.template_hint = self.label(template, "V视频 P图片 · A生成 S实拍 H混剪/混修",
                   "sub", 10, wraplength=self.p(276))
        self.template_hint.pack(fill="x", pady=(self.p(4), 0))

        toolbar = self.frame(self.main)
        toolbar.pack(fill="x")
        bar = self.frame(toolbar)
        bar.pack(fill="x", padx=self.p(16), pady=self.p(12))
        self.import_files_button = self.button(bar, "导入视频文件", self.pick_files)
        self.import_files_button.pack(side="left", padx=(0, self.p(8)))
        self.import_folder_button = self.button(bar, "导入文件夹(扫视频)", self.pick_folder)
        self.import_folder_button.pack(side="left", padx=(0, self.p(8)))
        self.button(bar, "粘贴地址 ▾", self.toggle_paste).pack(side="left")
        self.button(bar, "清空列表", self.clear_rows).pack(side="right")
        self.quick = tk.StringVar()
        quickrow = self.frame(toolbar)
        quickrow.pack(fill="x", padx=self.p(16), pady=(0, self.p(10)))
        self.label(quickrow, "快速路径", "sub", 12).pack(side="left", padx=(0, self.p(8)))
        quickentry = self.entry(quickrow, self.quick)
        quickentry.pack(side="left", fill="x", expand=True, ipady=self.p(6))
        quickentry.bind("<Return>", lambda _e: self.import_text(self.quick.get()))
        Tooltip(quickentry, lambda: "粘贴文件或文件夹地址，回车导入；支持 UNC 共享盘与带引号路径")
        self.button(quickrow, "加入", lambda: self.import_text(self.quick.get())).pack(side="left", padx=(self.p(6), 0))
        self.divider(self.main)
        self.paste_panel = self.frame(self.main)
        self.paste_text = tk.Text(self.paste_panel, height=3, font=self.font(12, True), relief="flat",
                                  highlightthickness=1, highlightbackground=COLORS["bd2"])
        self.paste_text.pack(fill="x", padx=self.p(16), pady=(self.p(10), self.p(6)))
        actions = self.frame(self.paste_panel)
        actions.pack(fill="x", padx=self.p(16), pady=(0, self.p(10)))
        self.button(actions, "加入列表", lambda: self.import_text(self.paste_text.get("1.0", "end")), True).pack(side="left")
        self.recursive_check = tk.Checkbutton(actions, text="包含子文件夹", variable=self.recursive,
                                              font=self.font(12), bg="white", bd=0)
        self.recursive_check.pack(side="left", padx=self.p(10))
        self.widgets_to_lock.append(self.recursive_check)
        self.label(actions, "每行一个文件或文件夹地址；自动去引号、去重", "sub", 11).pack(side="left")

        self.batch_bar = self.frame(self.main, "bg")
        self.batch_bar.pack(fill="x", padx=self.p(16), pady=(self.p(9), self.p(7)))
        self.all_check = tk.Checkbutton(self.batch_bar, text="全选", variable=self.select_all_var,
                                        command=self.select_all, font=self.font(12), bg=COLORS["bg"],
                                        bd=0, highlightthickness=0)
        self.all_check.pack(side="left")
        self.widgets_to_lock.append(self.all_check)
        self.invert_button = self.button(self.batch_bar, "反选", self.invert_selection)
        self.invert_button.pack(side="left", padx=(self.p(6), self.p(10)))
        self.label(self.batch_bar, "批量设方式", "sub", 12).pack(side="left", padx=(0, self.p(6)))
        for method, text in (("A", "AI A"), ("S", "实拍 S"), ("H", "混剪 H")):
            button = self.button(self.batch_bar, text, lambda m=method: self.batch_method(m))
            button.pack(side="left", padx=(0, self.p(6)))
            if method == "H":
                self.batch_h_button = button
        self.batch_entry = self.entry(self.batch_bar, self.batch_sku, True)
        self.batch_entry.configure(width=12)
        self.batch_entry.pack(side="left", ipady=self.p(6), padx=(self.p(6), self.p(6)))
        self.button(self.batch_bar, "批量填款号", self.fill_sku).pack(side="left")
        self.counts_label = self.label(self.main, "总计 0   ·   就绪 0   ·   缺款号 0   ·   已合规跳过 0", "sub", 12)
        self.counts_label.pack(fill="x", padx=self.p(20), pady=(0, self.p(8)))

        self.bottom = self.frame(self.main)
        self.bottom.pack(side="bottom", fill="x")
        self.divider(self.bottom)
        self.feedback = self.label(self.bottom, "", "ok", 12, cursor="hand2")
        self.feedback.pack(fill="x", padx=self.p(16), pady=(self.p(7), 0))
        self.feedback.bind("<Button-1>", lambda _e: self.show_details())
        footer = self.frame(self.bottom)
        footer.pack(fill="x", padx=self.p(16), pady=self.p(9))
        self.summary = self.label(footer, "", "sub", 12)
        self.summary.pack(side="left", fill="x", expand=True)
        self.execute_button = self.button(footer, "确认执行重命名 (0)", self.execute, True)
        self.execute_button.pack(side="right", padx=(self.p(10), 0))
        second = self.frame(self.bottom)
        second.pack(fill="x", padx=self.p(16), pady=(0, self.p(10)))
        self.undo_button = self.button(second, "撤销上次操作", self.undo)
        self.undo_button.pack(side="left", padx=(0, self.p(8)))
        self.copy_button = self.button(second, "复制台账(贴Excel)", self.copy_ledger)
        self.copy_button.pack(side="left", padx=(0, self.p(8)))
        self.export_button = self.button(second, "导出 CSV 台账", self.save_ledger)
        self.export_button.pack(side="left", padx=(0, self.p(8)))
        self.open_button = self.button(second, "打开输出目录", self.open_output)
        self.open_button.pack(side="left")
        self.bump_label = self.label(self.main, "", "warn", 11)
        self.bump_label.pack(side="bottom", fill="x", padx=self.p(16), pady=self.p(5))
        self.table = self.frame(self.main)
        self.table.pack(fill="both", expand=True)
        self.header = self.frame(self.table)
        self.header.pack(fill="x", padx=self.p(8))
        self.header.configure(height=self.p(35))
        self.header.pack_propagate(False)
        self.header_labels = [self.label(self.header, text, "sub", 12)
                              for text in ("", "原对象 / 所在目录", "款号", "制作方式", "新素材 ID（最终名称）", "")]
        self.divider(self.table)
        self.canvas = tk.Canvas(self.table, bg="white", highlightthickness=0, yscrollincrement=self.p(24))
        self.scrollbar = ttk.Scrollbar(self.table, orient="vertical", command=self.canvas.yview)
        self.scrollbar.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True, padx=(self.p(8), 0))
        self.canvas.configure(yscrollcommand=self.scrollbar.set)
        self.rows_frame = self.frame(self.canvas)
        self.canvas_window = self.canvas.create_window((0, 0), window=self.rows_frame, anchor="nw")
        self.canvas.bind("<Configure>", self._layout_table)
        self.root.bind_all("<MouseWheel>", self._wheel, add="+")
        self.empty = self.label(self.canvas, "", "sub", 13, justify="center")
        self.empty.place(relx=.5, rely=.36, anchor="center")
        self._placeholder()

    def _placeholder(self, show: bool | None = None) -> None:
        visible = not self.output.get() if show is None else show and not self.output.get()
        if visible:
            self.output_placeholder.place(x=self.p(6), y=self.p(7))
        else:
            self.output_placeholder.place_forget()

    def position_window(self, minimum: bool = False) -> None:
        width, height, x, y, min_width, min_height = centered_geometry(
            self.scale, self.work_area, self.window_chrome, minimum)
        self.root.minsize(min_width, min_height)
        self.root.geometry(f"{width}x{height}+{x}+{y}")

    def _set_execute_enabled(self, enabled: bool) -> None:
        background = "#1D4ED8" if enabled else "#E2E8F0"
        self.execute_button.configure(state="normal" if enabled else "disabled",
                                      bg=background, fg="#FFFFFF", disabledforeground="#64748B",
                                      highlightbackground=background,
                                      activebackground="#1D4ED8", activeforeground="#FFFFFF")

    def _output_focus_out(self, _event: Any) -> None:
        self._normalize_output()
        self._placeholder()

    def _normalize_output(self) -> str:
        cleaned = clean_path(self.output.get())
        if cleaned != self.output.get():
            self._normalizing_output = True
            try:
                self.output.set(cleaned)
            finally:
                self._normalizing_output = False
        return cleaned

    def _on_same_toggled(self) -> None:
        # Only explicit user actions import; variable traces also run on startup.
        if not self.same.get():
            return
        cleaned = self._normalize_output()
        if cleaned:
            self.quick.set(cleaned)
            self.import_text(cleaned)

    def _on_output_return(self, _event: Any) -> str:
        self._on_same_toggled()
        return "break"

    def _output_changed(self, *_args: Any) -> None:
        if not self._normalizing_output and clean_path(self.output.get()):
            self.same.set(False)
        self._placeholder()
        self._rules_changed()

    def _rules_changed(self, *_args: Any) -> None:
        self._paint_rules()
        self.schedule_preview()

    def current_kind(self) -> str:
        return "video_file" if self.material.get() == "V" else self.image_object.get()

    def _import_mode_changed(self, *_args: Any) -> None:
        self.image_options.pack_forget()
        if self.material.get() == "P":
            self.image_options.pack(fill="x")
        kind = self.current_kind()
        labels = {"video_file": ("导入视频文件", "导入文件夹(扫视频)", "视频文件"),
                  "image_folder": ("添加图片文件夹", "扫父目录子文件夹", "图片套图文件夹（内部原样不动）"),
                  "image_file": ("导入单张图片", "导入文件夹(扫图片)", "单张图片")}
        first, second, empty = labels[kind]
        self.import_files_button.configure(text=first)
        self.import_folder_button.configure(text=second)
        self.batch_h_button.configure(text="混剪 H" if self.material.get() == "V" else "混修 H")
        self.empty.configure(text=f"列表为空\n\n添加{empty}\n或粘贴多行地址，即可开始")
        for code, button in self.material_buttons.items():
            button.configure(bg=COLORS["acs" if code == self.material.get() else "sf"],
                             fg=COLORS["ac" if code == self.material.get() else "tx"])
        for code, button in self.image_buttons.items():
            button.configure(bg=COLORS["acs" if code == self.image_object.get() else "sf"],
                             fg=COLORS["ac" if code == self.image_object.get() else "tx"])
        if self.rows and any(TARGET_KINDS[row.target_kind] != self.material.get() for row in self.rows):
            self.feedback.configure(text="列表保留原有对象：每行按自身 V/P 编码；当前模式只决定新导入行为。", fg=COLORS["ac"])
        self._paint_preview()

    def _paint_rules(self) -> None:
        for code, btn in self.channel_buttons.items():
            selected = code == self.channel.get()
            btn.configure(bg=COLORS["acs" if selected else "sf"], fg=COLORS["ac" if selected else "tx"],
                          highlightbackground=COLORS["ac" if selected else "bd"])
        try:
            normalize_date(self.day.get())
            self.date_entry.configure(bg="white", highlightbackground=COLORS["bd2"])
            self.date_hint.configure(text="格式：YYYY-MM-DD", fg=COLORS["sub"])
        except ValueError:
            self.date_entry.configure(bg=COLORS["warns"], highlightbackground=COLORS["warn"])
            self.date_hint.configure(text="日期无效，请填写 YYYY-MM-DD", fg=COLORS["warn"])
        self.output_modes.pack_forget()
        if self.same.get():
            self.output_hint.configure(text="粘贴地址或选择文件夹，自动切换为自定义输出。")
        else:
            self.output_modes.pack(side="left", fill="x", expand=True, padx=(0, self.p(5)))
            self.output_hint.configure(text="复制到输出目录会保留原件；移动会剪切原件。")
        for operation, button in self.mode_buttons.items():
            selected = operation == self.operation.get()
            button.configure(bg=COLORS["ac" if selected else "sf"], fg="white" if selected else COLORS["tx"])

    def settings(self) -> Settings:
        return Settings(self.channel.get(), self.day.get(), self.same.get(),
                        clean_path(self.output.get()), self.operation.get())

    def schedule_preview(self) -> None:
        self.generation += 1
        self.preview_pending = True
        self._set_execute_enabled(False)
        if self._refresh_timer:
            self.root.after_cancel(self._refresh_timer)
        self._refresh_timer = self.root.after(120, self._submit_preview)

    def _submit_preview(self) -> None:
        self._refresh_timer = None
        generation = self.generation
        rows, settings = copy.deepcopy(self.rows), self.settings()
        self.tasks.put(("preview", lambda: (generation, preview_rows(rows, settings))))

    def _worker(self) -> None:
        while True:
            name, function = self.tasks.get()
            try:
                self.events.put((name, function()))
            except Exception:
                self.events.put(("error", (name, traceback.format_exc())))
            finally:
                self.tasks.task_done()

    def _poll(self) -> None:
        if self.closed:
            return
        try:
            for _ in range(100):
                name, value = self.events.get_nowait()
                if name == "preview":
                    generation, preview = value
                    if generation == self.generation:
                        self.preview, self.preview_pending = preview, False
                        self._paint_preview()
                elif name == "import":
                    self._import_done(value)
                elif name == "execute":
                    self._execution_done(value)
                elif name == "undo":
                    self._undo_done(value)
                elif name == "export":
                    self._set_busy(False)
                    self.feedback.configure(text=f"台账已导出：{value}", fg=COLORS["ok"])
                elif name == "progress":
                    current, total = value
                    self.feedback.configure(text=f"正在处理 {current}/{total}，请勿关闭程序", fg=COLORS["ac"])
                elif name == "error":
                    task, detail = value
                    self._set_busy(False)
                    self.details = detail
                    self.feedback.configure(text=f"{task} 未完成 · 点击查看完整错误", fg=COLORS["warn"])
                    self.preview_pending = False
                    self.schedule_preview()
        except queue.Empty:
            pass
        self._poll_id = self.root.after(40, self._poll)

    def _tk_error(self, exc_type: type, value: BaseException, tb: Any) -> None:
        detail = "".join(traceback.format_exception(exc_type, value, tb))
        self.runtime_errors.append(detail)
        self.details = detail
        self.feedback.configure(text="界面出现异常 · 点击查看详情", fg=COLORS["warn"])

    def _set_busy(self, busy: bool) -> None:
        self.busy = busy
        for widget in self.widgets_to_lock:
            try:
                widget.configure(state="disabled" if busy else "normal")
            except tk.TclError:
                pass
        if busy:
            self._set_execute_enabled(False)
        else:
            self._paint_preview()

    def import_text(self, text: str, scan_children: bool = False) -> None:
        if self.busy:
            return
        if not text.strip():
            self.feedback.configure(text="请粘贴一个或多个视频 / 文件夹地址", fg=COLORS["warn"])
            return
        recursive = self.recursive.get()
        kind = self.current_kind()
        self._set_busy(True)
        self.feedback.configure(text="正在后台识别素材对象…", fg=COLORS["ac"])
        self.tasks.put(("import", lambda: parse_paths(text, recursive, kind, scan_children)))

    def _import_done(self, result: Any) -> None:
        seen = {normalized_path(row.source) for row in self.rows}
        incoming = [path for path in result.videos if normalized_path(path) not in seen]
        try:
            assert_no_nested([row.source for row in self.rows] + incoming)
        except ValueError as exc:
            self._set_busy(False)
            self.details = str(exc)
            self.feedback.configure(text="导入已拦阻：父子路径冲突 · 点击查看详情", fg=COLORS["warn"])
            return
        added = 0
        for path in result.videos:
            if normalized_path(path) not in seen:
                self.rows.append(FileRow.from_path(path))
                seen.add(normalized_path(path))
                added += 1
        self._set_busy(False)
        self.details = "\n".join(f"{issue.path}：{issue.message}" for issue in result.issues)
        self.feedback.configure(text=f"已加入 {added} 条 · 重复 {len(result.videos) - added} 条 · 无效 {len(result.issues)} 条"
                                + ("（点击查看）" if result.issues else ""), fg=COLORS["sub"])
        self._rebuild_rows()
        self.schedule_preview()

    def pick_files(self) -> None:
        kind = self.current_kind()
        if kind == "image_folder":
            folder = filedialog.askdirectory(parent=self.root, title="添加图片套图文件夹（只改文件夹名）")
            if folder:
                self.import_text(folder)
            return
        extensions = VIDEO_EXTENSIONS if kind == "video_file" else IMAGE_EXTENSIONS
        files = filedialog.askopenfilenames(parent=self.root, title="导入视频文件" if kind == "video_file" else "导入单张图片",
                                            filetypes=[("素材文件", " ".join("*" + ext for ext in sorted(extensions))),
                                                       ("所有文件", "*.*")])
        if files:
            self.import_text("\n".join(files))

    def pick_folder(self) -> None:
        folder = filedialog.askdirectory(parent=self.root, title="导入文件夹")
        if folder:
            self.import_text(folder, scan_children=self.current_kind() == "image_folder")

    def pick_output(self) -> None:
        folder = filedialog.askdirectory(parent=self.root, title="选择输出文件夹", mustexist=False)
        if folder:
            self.output.set(clean_path(folder))

    def toggle_paste(self) -> None:
        if self.paste_panel.winfo_manager():
            self.paste_panel.pack_forget()
        else:
            self.paste_panel.pack(fill="x", before=self.batch_bar)
            self.paste_text.focus_set()

    def clear_rows(self) -> None:
        if self.busy:
            return
        self.rows.clear()
        self._rebuild_rows()
        self.schedule_preview()

    def select_all(self) -> None:
        for row in self.rows:
            if not row.locked:
                row.selected = self.select_all_var.get()
        self._rebuild_rows()
        self.schedule_preview()

    def invert_selection(self) -> None:
        for row in self.rows:
            if not row.locked:
                row.selected = not row.selected
        self._rebuild_rows()
        self.schedule_preview()

    def batch_method(self, method: str) -> None:
        for row in self.rows:
            if row.selected and not row.locked:
                row.method = method
        self._paint_methods()
        self.schedule_preview()

    def fill_sku(self) -> None:
        try:
            sku = normalize_sku(self.batch_sku.get())
        except ValueError as exc:
            self.feedback.configure(text=str(exc), fg=COLORS["warn"])
            return
        selected = [row for row in self.rows if row.selected and not row.locked]
        targets = selected or [row for row in self.rows if not row.locked and not row.sku.strip()]
        for row in targets:
            row.sku = sku
        self._rebuild_rows()
        self.schedule_preview()

    def _remove(self, row: FileRow) -> None:
        if not self.busy:
            self.rows.remove(row)
            self._rebuild_rows()
            self.schedule_preview()

    def _rebuild_rows(self) -> None:
        for child in self.rows_frame.winfo_children():
            child.destroy()
        self.row_views.clear()
        self.widgets_to_lock = [widget for widget in self.widgets_to_lock if widget.winfo_exists()]
        for index, row in enumerate(self.rows):
            frame = self.frame(self.rows_frame, height=self.p(ROW_HEIGHT))
            frame.pack(fill="x")
            frame.pack_propagate(False)
            selected, sku = tk.BooleanVar(value=row.selected), tk.StringVar(value=row.sku)
            check = tk.Checkbutton(frame, variable=selected, bg="white", bd=0, highlightthickness=0)
            self.widgets_to_lock.append(check)
            check.configure(state="disabled" if row.locked else "normal")
            selected.trace_add("write", lambda *_a, r=row, v=selected: self._select_row(r, v.get()))
            original = self.label(frame, f"[{KIND_LABELS[row.target_kind]}] {row.source.name}", "sub" if row.locked else "tx", 12)
            directory = self.label(frame, str(row.source.parent), "sub", 10)
            Tooltip(original, lambda r=row: str(r.source))
            Tooltip(directory, lambda r=row: ("原件保留：" + str(r.origin)) if r.origin else str(r.source.parent))
            entry = self.entry(frame, sku, True)
            if row.locked:
                entry.configure(state="readonly", readonlybackground=COLORS["bg"])
            sku.trace_add("write", lambda *_a, r=row, v=sku: self._sku_changed(r, v.get()))
            modes = self.frame(frame)
            method_buttons: dict[str, tk.Button] = {}
            for method, text in (("A", "AI A"), ("S", "实拍 S"), ("H", "混剪 H" if row.target_kind == "video_file" else "混修 H")):
                button = self.button(modes, text, lambda m=method, r=row: self._row_method(r, m))
                button.configure(padx=0, pady=0, font=self.font(11))
                button.pack(side="left", fill="both", expand=True)
                method_buttons[method] = button
                if row.locked:
                    button.configure(state="disabled")
            target = self.label(frame, "", "ac", 12)
            hint = self.label(frame, "", "sub", 10)
            Tooltip(target, lambda r=row: self._target_tooltip(r))
            Tooltip(hint, lambda r=row: self.preview.errors.get(normalized_path(r.source),
                    self.preview.hints.get(normalized_path(r.source), "")))
            remove = self.button(frame, "×", lambda r=row: self._remove(r))
            remove.configure(padx=0, pady=0, font=self.font(17))
            line = tk.Frame(frame, height=1, bg=COLORS["bd"])
            line.place(relx=0, rely=1, anchor="sw", relwidth=1)
            self.row_views.append(dict(row=row, frame=frame, check=check, selected=selected,
                                       source=original, directory=directory, entry=entry,
                                       modes=modes, buttons=method_buttons, target=target,
                                       hint=hint, remove=remove, sku=sku))
        self.empty.place_forget() if self.rows else self.empty.place(relx=.5, rely=.36, anchor="center")
        self._paint_methods()
        self._layout_table()

    def _select_row(self, row: FileRow, selected: bool) -> None:
        if not row.locked and not self.busy:
            row.selected = selected
            self.schedule_preview()

    def _sku_changed(self, row: FileRow, value: str) -> None:
        if not row.locked and not self.busy:
            row.sku = value.strip().upper()
            self.schedule_preview()

    def _row_method(self, row: FileRow, method: str) -> None:
        if not row.locked and not self.busy:
            row.method = method
            self._paint_methods()
            self.schedule_preview()

    def _paint_methods(self) -> None:
        for view in self.row_views:
            row = view["row"]
            for method, btn in view["buttons"].items():
                selected = row.method == method
                btn.configure(bg=COLORS["bg" if row.locked else ("ac" if selected else "sf")],
                              fg="white" if selected and not row.locked else COLORS["sub"])
                if row.locked:
                    btn.configure(disabledforeground=COLORS["tx"] if selected else COLORS["sub"])

    def _target_tooltip(self, row: FileRow) -> str:
        key = normalized_path(row.source)
        plan = self.preview.plans.get(key)
        return str(plan.target) if plan else self.preview.errors.get(key, str(row.source))

    def _columns(self, width: int) -> list[tuple[int, int]]:
        # 与表头/每一行共享同一套列边界，避免滚动或缩放后错位。
        fixed = [self.p(30), 0, self.p(112), self.p(146), 0, self.p(28)]
        free = max(self.p(300), width - sum(fixed))
        fixed[1], fixed[4] = round(free * .40), free - round(free * .40)
        result, x = [], 0
        for size in fixed:
            result.append((x, size))
            x += size
        return result

    def _fit(self, label: tk.Label, text: str, width: int, mono: bool = False) -> None:
        font = tkfont.Font(font=self.font(12 if mono else 11, mono))
        if mono:
            # 最长合法 ID 完整显示；原文件名和目录使用省略号+完整悬浮提示。
            size = 12
            while font.measure(text) > width - self.p(5) and size > 9:
                size -= 1
                font.configure(size=-self.p(size))
            label.configure(text=text, font=font)
        else:
            short = text
            while short and font.measure(short + ("…" if short != text else "")) > width - self.p(6):
                short = short[:-1]
            label.configure(text=short + ("…" if short != text else ""))
        label._fit_font = font  # type: ignore[attr-defined]

    def _layout_table(self, _event: Any = None) -> None:
        width = max(self.canvas.winfo_width(), self.p(700))
        self.canvas.itemconfigure(self.canvas_window, width=width)
        self.rows_frame.configure(width=width)
        columns = self._columns(width)
        for label, (x, size) in zip(self.header_labels, columns):
            label.place(x=x, y=0, width=size, height=self.p(34))
        for view in self.row_views:
            (check, original, sku, modes, target, remove) = columns
            view["check"].place(x=check[0], y=self.p(22), width=check[1], height=self.p(25))
            view["source"].place(x=original[0], y=self.p(12), width=original[1] - self.p(5), height=self.p(22))
            view["directory"].place(x=original[0], y=self.p(37), width=original[1] - self.p(5), height=self.p(18))
            self._fit(view["source"], f"[{KIND_LABELS[view['row'].target_kind]}] {view['row'].source.name}", original[1])
            prefix = "原件保留 · " if view["row"].origin else ""
            self._fit(view["directory"], prefix + str(view["row"].origin or view["row"].source.parent), original[1])
            view["entry"].place(x=sku[0], y=self.p(21), width=sku[1] - self.p(8), height=self.p(28))
            view["modes"].place(x=modes[0], y=self.p(22), width=modes[1] - self.p(8), height=self.p(26))
            view["target"].place(x=target[0], y=self.p(12), width=target[1] - self.p(5), height=self.p(23))
            view["hint"].place(x=target[0], y=self.p(38), width=target[1] - self.p(5), height=self.p(18))
            self._fit(view["target"], view["target"].cget("text"), target[1], True)
            view["remove"].place(x=remove[0], y=self.p(24), width=self.p(24), height=self.p(24))
        self.rows_frame.configure(height=max(1, len(self.rows) * self.p(ROW_HEIGHT)))
        self.canvas.configure(scrollregion=(0, 0, width, len(self.rows) * self.p(ROW_HEIGHT)))

    def _wheel(self, event: Any) -> None:
        widget = self.root.winfo_containing(event.x_root, event.y_root)
        if widget and (str(widget).startswith(str(self.canvas))):
            self.canvas.yview_scroll(-int(event.delta / 120) or (-1 if event.delta > 0 else 1), "units")

    def _paint_preview(self) -> None:
        plans = self.preview.plans
        ready = len(plans)
        missing = sum(not r.locked and not r.sku.strip() for r in self.rows)
        skipped = sum(r.locked for r in self.rows)
        editable = [r for r in self.rows if not r.locked]
        self.select_all_var.set(bool(editable) and all(r.selected for r in editable))
        self.counts_label.configure(text=f"总计 {len(self.rows)}   ·   就绪 {ready}   ·   缺款号 {missing}   ·   已合规跳过 {skipped}")
        for view in self.row_views:
            row = view["row"]
            key = normalized_path(row.source)
            plan = plans.get(key)
            error = self.preview.errors.get(key)
            bg = COLORS["warns" if error else "sf"]
            for widget_name in ("frame", "source", "directory", "target", "hint"):
                view[widget_name].configure(bg=bg)
            view["entry"].configure(bg=COLORS["warns"] if error else "white")
            view["entry"].configure(state="disabled" if self.busy else ("readonly" if row.locked else "normal"))
            view["check"].configure(state="disabled" if self.busy or row.locked else "normal")
            for button in view["buttons"].values():
                button.configure(state="disabled" if self.busy or row.locked else "normal")
            target = plan.target.name if plan else (row.source.name if row.locked else "— 填好款号后生成 —")
            view["target"].configure(text=target, fg=COLORS["sub" if row.locked else ("warn" if error else "ac")])
            hint = error or self.preview.hints.get(key, "计算预览中…")
            view["hint"].configure(text=hint, fg=COLORS["warn" if error or "顺延" in hint else "sub"])
        names = {"rename": "原地重命名", "copy": "复制到目标目录", "move": "移动到目标目录"}
        operation = "rename" if self.same.get() else self.operation.get()
        self.summary.configure(text=f"{names[operation]} · {ready} 条就绪 · {skipped} 条跳过"
                               + (f" · {missing} 条缺款号将跳过" if missing else ""))
        self.execute_button.configure(text=f"确认{'执行重命名' if operation == 'rename' else ('复制输出' if operation == 'copy' else '移动输出')} ({ready})")
        self._set_execute_enabled(bool(ready and not self.busy and not self.preview_pending and not self.history_blocked))
        for button in (self.copy_button, self.export_button, self.open_button):
            button.configure(state="normal" if self.ledger.succeeded and not self.busy else "disabled")
        self.undo_button.configure(state="normal" if self.last_batch and
                                   any(r.status == "success" and not r.undone for r in self.last_batch.records)
                                   and not self.busy else "disabled")
        first = next((plan for plan in plans.values() if plan.target_kind == self.current_kind()), None)
        try:
            date = f"{normalize_date(self.day.get()):%y%m%d}"
        except ValueError:
            date = "YYMMDD"
        self.template.configure(state="normal")
        self.template.delete("1.0", "end")
        for text, tag in ((first.sku if first else "款号", "tx"), ("-", "tx"),
                          (self.channel.get() + "-" + date + "-", "ac"),
                          (f"{first.material}{first.method}{first.sequence:02d}" if first else self.material.get() + "A01", "ok"),
                          (("（文件夹）" if self.current_kind() == "image_folder" else
                            (first.target.suffix if first else (".mp4" if self.material.get() == "V" else ".jpg"))), "tx")):
            self.template.insert("end", text, tag)
        self.template.configure(state="disabled")
        bump = any("顺延" in hint or "连号" in hint for hint in self.preview.hints.values())
        self.bump_label.configure(text="防撞保护：目标目录 / 本机已发号 / 同批连号，执行前再次检查，绝不覆盖已有文件。" if bump else "")
        self._layout_table()

    def execute(self) -> None:
        if self.busy or self.preview_pending or self.history_blocked or not self.preview.plans:
            return
        plans = [self.preview.plans[normalized_path(row.source)] for row in self.rows
                 if normalized_path(row.source) in self.preview.plans]
        self._set_busy(True)
        self._save_preferences()
        callback = lambda current, total, _record: self.events.put(("progress", (current, total)))
        self.tasks.put(("execute", lambda: execute_batch(plans, progress=callback)))

    def _execution_done(self, result: BatchResult) -> None:
        self.last_batch = result
        self.ledger.records.extend(result.records)
        by_source = {normalized_path(r.source): r for r in result.records}
        for row in self.rows:
            record = by_source.get(normalized_path(row.source))
            if record and record.status == "success":
                row.origin = record.source if record.operation == "copy" else None
                row.source, row.locked, row.selected = record.target, True, False
        if result.errors:
            self.history_blocked = True
        self._set_busy(False)
        self.details = "\n".join([f"{r.source} → {r.target}\n{r.status}：{r.error}"
                                  for r in result.records if r.error] + result.errors)
        skipped = sum(row.locked for row in self.rows) - result.succeeded
        missing = sum(not row.locked and not row.sku.strip() for row in self.rows)
        self.feedback.configure(text=f"完成：成功 {result.succeeded} · 跳过 {max(skipped, 0) + missing} · 错误 {result.failed + len(result.errors)}"
                                + (" · 点击查看完整明细" if self.details else " · 可撤销上次操作"),
                                fg=COLORS["warn" if result.failed or result.errors else "ok"])
        self._rebuild_rows()
        self.schedule_preview()

    def undo(self) -> None:
        if self.busy or not self.last_batch:
            return
        batch = self.last_batch
        self._set_busy(True)
        callback = lambda current, total, _record: self.events.put(("progress", (current, total)))
        self.tasks.put(("undo", lambda: undo_batch(batch, progress=callback)))

    def _undo_done(self, result: BatchResult) -> None:
        for record in result.records:
            if record.status == "success":
                for row in self.rows:
                    if normalized_path(row.source) == normalized_path(record.target):
                        row.source, row.origin, row.locked, row.selected = record.source, None, False, True
        self._set_busy(False)
        self.details = "\n".join(f"{r.target}：{r.error}" for r in result.records if r.error)
        self.feedback.configure(text=f"撤销：成功 {result.succeeded} · 跳过 {result.skipped} · 失败 {result.failed}"
                                + (" · 点击查看详情" if self.details else " · 已发流水号不回收"),
                                fg=COLORS["warn" if result.failed else "ok"])
        self._rebuild_rows()
        self.schedule_preview()

    def copy_ledger(self) -> None:
        self.root.clipboard_clear()
        self.root.clipboard_append(to_tsv(self.ledger))
        self.root.update_idletasks()
        self.feedback.configure(text="台账已复制（16 列，含素材类型/素材码/对象形态），可直接粘贴到 Excel", fg=COLORS["ok"])

    def save_ledger(self) -> None:
        path = filedialog.asksaveasfilename(parent=self.root, title="导出 CSV 台账",
                                           defaultextension=".csv", initialfile="素材发号台账.csv",
                                           filetypes=[("CSV 台账", "*.csv")], confirmoverwrite=False)
        if path:
            if Path(path).exists():
                self.feedback.configure(text="该台账文件已存在，请另选文件名；禁止覆盖已有台账。", fg=COLORS["warn"])
                return
            ledger = copy.deepcopy(self.ledger)
            self._set_busy(True)
            self.tasks.put(("export", lambda: export_csv(ledger, path)))

    def open_output(self) -> None:
        record = next((r for r in reversed(self.ledger.records) if r.status == "success" and not r.undone), None)
        if record:
            try:
                os.startfile(str(record.target.parent))
            except OSError as exc:
                self.feedback.configure(text=f"无法打开输出目录：{exc}", fg=COLORS["warn"])

    def show_details(self) -> None:
        if not self.details:
            return
        window = tk.Toplevel(self.root)
        window.title("处理明细")
        window.geometry(f"{self.p(800)}x{self.p(420)}")
        text = tk.Text(window, wrap="word", font=self.font(12), bg="white", fg=COLORS["tx"], padx=12, pady=12)
        scroll = ttk.Scrollbar(window, command=text.yview)
        scroll.pack(side="right", fill="y")
        text.configure(yscrollcommand=scroll.set)
        text.pack(fill="both", expand=True)
        text.insert("1.0", self.details)
        text.configure(state="disabled")

    def _save_preferences(self) -> None:
        settings = self.settings()
        try:
            save_config(dict(channel=settings.channel, same_as_input=settings.same_as_input,
                             output_dir=settings.output_dir, operation=settings.operation,
                             material=self.material.get(), image_object=self.image_object.get()))
        except OSError as exc:
            self.details = str(exc)
            self.feedback.configure(text="偏好设置保存失败，不影响素材安全 · 点击查看", fg=COLORS["warn"])

    def close(self) -> None:
        if self.busy:
            self.feedback.configure(text="任务正在处理，为保护素材请等待完成后再关闭。", fg=COLORS["warn"])
            return
        self._save_preferences()
        self.closed = True
        self.root.after_cancel(self._poll_id)
        if self._refresh_timer:
            self.root.after_cancel(self._refresh_timer)
        self.root.destroy()
