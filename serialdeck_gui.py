"""
serialdeck_gui.py -- SerialDeck 串口副屏仪表盘的图形控制台（tkinter）。

套在 serialdeck_dash.py 外面，不改变原有推屏逻辑：

  * 实时预览 1920x440 渲染结果（不插屏也能看）
  * 选择串口 / 旋转 / 帧率 / JPEG 画质，一键开始 / 停止推屏
  * 发送校准测试卡、保存单帧 PNG
  * 底部日志与帧数 / 帧率 / 流量统计
  * 关闭窗口后驻留系统托盘，托盘菜单可显示窗口 / 开始停止推屏 / 退出

Usage
-----
    python serialdeck_gui.py

用之前先退出官方上位机软件，串口同一时间只能被一个程序占用。
"""
from __future__ import annotations

import ctypes
import queue
import tempfile
import threading
import time
from ctypes import wintypes
from datetime import datetime
from pathlib import Path

import psutil
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from PIL import Image, ImageDraw, ImageTk

APP_DIR = Path(__file__).resolve().parent

# ---- palette（与仪表盘一致）----
BG = "#080B12"
CARD = "#0D1119"
EDGE = "#1C2733"
FIELD = "#0A0F17"
TEXT = "#E2EBF5"
DIM = "#7C8DA0"
FAINT = "#4A5A6C"
CYAN = "#22D3EE"
GREEN = "#34D399"
AMBER = "#FBBF24"
RED = "#F87171"
VIOLET = "#A78BFA"

UI_FONT = "Microsoft YaHei UI"
MONO_FONT = "Consolas"

# 缺依赖时不让 GUI 直接退出，而是把错误显示在窗口里
_IMPORT_ERROR: str | None = None
try:
    import dash_data as dd
    import serialdeck_dash as vd
    from serialdeck_d13 import D13Display, find_ports
except (Exception, SystemExit) as exc:  # SystemExit: serialdeck_d13 缺 pyserial 时会 sys.exit
    _IMPORT_ERROR = str(exc) or exc.__class__.__name__


def human_bytes(n: float) -> str:
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024.0
    return f"{n:.1f} GB"


def make_button(parent, text, command, *, bg="#141C27", fg=TEXT,
                hover="#1E2937", font_size=10, bold=False, pady=7):
    btn = tk.Button(
        parent, text=text, command=command, bg=bg, fg=fg,
        activebackground=hover, activeforeground=fg,
        disabledforeground=FAINT, relief="flat", bd=0, highlightthickness=0,
        cursor="hand2", padx=10, pady=pady,
        font=(UI_FONT, font_size, "bold" if bold else "normal"),
    )

    def on_enter(_e):
        if btn["state"] != "disabled":
            btn.configure(bg=hover)

    def on_leave(_e):
        if btn["state"] != "disabled":
            btn.configure(bg=bg)

    btn.bind("<Enter>", on_enter)
    btn.bind("<Leave>", on_leave)
    return btn


def make_card(parent, title, accent):
    """带彩色标题条的卡片，返回 (外框, 标题行, 内容区)。"""
    outer = tk.Frame(parent, bg=CARD, highlightbackground=EDGE, highlightthickness=1)
    head = tk.Frame(outer, bg=CARD)
    head.pack(fill="x", padx=12, pady=(10, 8))
    tk.Frame(head, bg=accent, width=3, height=13).pack(side="left")
    tk.Label(head, text=title, bg=CARD, fg=TEXT,
             font=(UI_FONT, 10, "bold")).pack(side="left", padx=(7, 0))
    body = tk.Frame(outer, bg=CARD)
    body.pack(fill="both", expand=True, padx=12, pady=(0, 12))
    return outer, head, body


# ---------------------------------------------------------------- 系统托盘
_WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT,
                              wintypes.WPARAM, wintypes.LPARAM)


class _GUID(ctypes.Structure):
    _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD),
                ("Data3", wintypes.WORD), ("Data4", ctypes.c_ubyte * 8)]


class _NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", wintypes.HWND),
        ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT),
        ("uCallbackMessage", wintypes.UINT),
        ("hIcon", wintypes.HANDLE),
        ("szTip", wintypes.WCHAR * 128),
        ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD),
        ("szInfo", wintypes.WCHAR * 256),
        ("uVersion", wintypes.UINT),
        ("szInfoTitle", wintypes.WCHAR * 64),
        ("dwInfoFlags", wintypes.DWORD),
        ("guidItem", _GUID),
        ("hBalloonIcon", wintypes.HANDLE),
    ]


class _WNDCLASSW(ctypes.Structure):
    _fields_ = [
        ("style", wintypes.UINT),
        ("lpfnWndProc", _WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HANDLE),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HANDLE),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
    ]


class WinTrayIcon:
    """Windows 原生托盘图标，纯 ctypes 实现，不依赖第三方库。"""

    _WM_TRAY = 0x8000 + 20
    _WM_CLOSE = 0x0010
    _WM_DESTROY = 0x0002
    _WM_NULL = 0x0000
    _WM_LBUTTONUP = 0x0202
    _WM_RBUTTONUP = 0x0205
    _NIM_ADD = 0
    _NIM_DELETE = 2
    _NIF_MESSAGE, _NIF_ICON, _NIF_TIP = 0x1, 0x2, 0x4
    _MF_STRING, _MF_SEPARATOR = 0x0, 0x800
    _TPM_RIGHTBUTTON, _TPM_RETURNCMD = 0x2, 0x100

    def __init__(self, tooltip: str, icon_path: str, on_show,
                 on_window_toggle, on_toggle, is_streaming, on_quit) -> None:
        self._tooltip = tooltip
        self._icon_path = icon_path
        self._on_show = on_show
        self._on_window_toggle = on_window_toggle
        self._on_toggle = on_toggle
        self._is_streaming = is_streaming
        self._on_quit = on_quit
        self.ok = False
        self._ready = threading.Event()
        self._stopped = threading.Event()
        self._hwnd = None
        self._hicon = None
        self._thread = None
        self._wndproc_cb = None

    def start(self) -> bool:
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        return self._ready.wait(3.0) and self.ok

    def stop(self) -> None:
        hwnd = self._hwnd
        if hwnd:
            try:
                ctypes.windll.user32.PostMessageW(hwnd, self._WM_CLOSE, 0, 0)
            except Exception:
                pass
            self._stopped.wait(0.6)

    def _run(self) -> None:
        user32 = ctypes.windll.user32
        shell32 = ctypes.windll.shell32
        kernel32 = ctypes.windll.kernel32
        nid = None
        try:
            user32.CreateWindowExW.argtypes = [
                wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR,
                wintypes.DWORD, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                ctypes.c_int, wintypes.HWND, wintypes.HANDLE,
                wintypes.HINSTANCE, wintypes.LPVOID]
            user32.CreateWindowExW.restype = wintypes.HWND
            user32.RegisterClassW.argtypes = [
                ctypes.POINTER(_WNDCLASSW)]
            shell32.Shell_NotifyIconW.argtypes = [
                wintypes.DWORD, ctypes.POINTER(_NOTIFYICONDATAW)]
            shell32.Shell_NotifyIconW.restype = wintypes.BOOL
            user32.LoadImageW.argtypes = [
                wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT,
                ctypes.c_int, ctypes.c_int, wintypes.UINT]
            user32.LoadImageW.restype = wintypes.HANDLE
            user32.DestroyWindow.argtypes = [wintypes.HWND]
            user32.DestroyIcon.argtypes = [wintypes.HANDLE]
            user32.PostMessageW.argtypes = [
                wintypes.HWND, wintypes.UINT, wintypes.WPARAM,
                wintypes.LPARAM]
            user32.PostQuitMessage.argtypes = [ctypes.c_int]
            user32.GetMessageW.argtypes = [
                ctypes.POINTER(wintypes.MSG), wintypes.HWND,
                wintypes.UINT, wintypes.UINT]
            user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
            user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
            user32.DefWindowProcW.argtypes = [
                wintypes.HWND, wintypes.UINT, wintypes.WPARAM,
                wintypes.LPARAM]
            user32.DefWindowProcW.restype = ctypes.c_ssize_t
            user32.CreatePopupMenu.restype = wintypes.HANDLE
            user32.AppendMenuW.argtypes = [
                wintypes.HANDLE, wintypes.UINT, ctypes.c_size_t,
                wintypes.LPCWSTR]
            user32.TrackPopupMenu.argtypes = [
                wintypes.HANDLE, wintypes.UINT, ctypes.c_int, ctypes.c_int,
                ctypes.c_int, wintypes.HWND, wintypes.LPVOID]
            user32.TrackPopupMenu.restype = ctypes.c_int
            user32.DestroyMenu.argtypes = [wintypes.HANDLE]
            user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
            user32.SetForegroundWindow.argtypes = [wintypes.HWND]
            kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
            kernel32.GetModuleHandleW.restype = wintypes.HANDLE

            hinst = kernel32.GetModuleHandleW(None)
            cls_name = f"SerialDeckTrayWnd{id(self):x}"
            self._wndproc_cb = _WNDPROC(self._handle_message)
            wc = _WNDCLASSW()
            wc.lpfnWndProc = self._wndproc_cb
            wc.hInstance = hinst
            wc.lpszClassName = cls_name
            user32.RegisterClassW(ctypes.byref(wc))

            hwnd = user32.CreateWindowExW(
                0, cls_name, "SerialDeckTray", 0, 0, 0, 0, 0,
                None, None, hinst, None)
            if not hwnd:
                return
            self._hwnd = hwnd

            self._hicon = user32.LoadImageW(
                None, self._icon_path, 1, 0, 0, 0x10 | 0x40)  # 从 .ico 文件加载
            nid = _NOTIFYICONDATAW()
            nid.cbSize = ctypes.sizeof(_NOTIFYICONDATAW)
            nid.hWnd = hwnd
            nid.uID = 1
            nid.uFlags = self._NIF_MESSAGE | self._NIF_ICON | self._NIF_TIP
            nid.uCallbackMessage = self._WM_TRAY
            nid.hIcon = self._hicon
            nid.szTip = self._tooltip
            if not shell32.Shell_NotifyIconW(self._NIM_ADD,
                                             ctypes.byref(nid)):
                return
            self.ok = True
            self._ready.set()

            msg = wintypes.MSG()
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        except Exception:
            pass
        finally:
            try:
                if nid is not None and self._hwnd:
                    shell32.Shell_NotifyIconW(self._NIM_DELETE,
                                              ctypes.byref(nid))
            except Exception:
                pass
            try:
                if self._hicon:
                    user32.DestroyIcon(self._hicon)
            except Exception:
                pass
            self._hicon = None
            self._hwnd = None
            self._ready.set()
            self._stopped.set()

    def _handle_message(self, hwnd, msg, wparam, lparam):
        user32 = ctypes.windll.user32
        if msg == self._WM_TRAY:
            event = lparam & 0xFFFF
            if event == self._WM_LBUTTONUP:
                self._safe(self._on_window_toggle)
            elif event == self._WM_RBUTTONUP:
                self._popup(hwnd)
            return 0
        if msg == self._WM_CLOSE:
            user32.DestroyWindow(hwnd)
            return 0
        if msg == self._WM_DESTROY:
            user32.PostQuitMessage(0)
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _popup(self, hwnd) -> None:
        user32 = ctypes.windll.user32
        menu = user32.CreatePopupMenu()
        cmd = 0
        try:
            user32.AppendMenuW(menu, self._MF_STRING, 1, "显示主窗口")
            user32.AppendMenuW(menu, self._MF_SEPARATOR, 0, None)
            label = "停止推屏" if self._is_streaming() else "开始推屏"
            user32.AppendMenuW(menu, self._MF_STRING, 2, label)
            user32.AppendMenuW(menu, self._MF_SEPARATOR, 0, None)
            user32.AppendMenuW(menu, self._MF_STRING, 3, "退出")
            pt = wintypes.POINT()
            user32.GetCursorPos(ctypes.byref(pt))
            user32.SetForegroundWindow(hwnd)
            cmd = user32.TrackPopupMenu(
                menu, self._TPM_RIGHTBUTTON | self._TPM_RETURNCMD,
                pt.x, pt.y, 0, hwnd, None)
            user32.PostMessageW(hwnd, self._WM_NULL, 0, 0)
        finally:
            user32.DestroyMenu(menu)
        if cmd == 1:
            self._safe(self._on_show)
        elif cmd == 2:
            self._safe(self._on_toggle)
        elif cmd == 3:
            self._safe(self._on_quit)

    @staticmethod
    def _safe(fn) -> None:
        try:
            fn()
        except Exception:
            pass


def create_tray_icon() -> str:
    """生成托盘用 .ico（深色圆角 + 三根数据柱），不依赖外部图片。"""
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((3, 3, 60, 60), radius=15, fill="#0D1119",
                        outline="#22D3EE", width=2)
    for x, height, color in ((14, 17, "#22D3EE"),
                             (26, 28, "#A78BFA"),
                             (38, 21, "#FBBF24")):
        d.rounded_rectangle((x, 48 - height, x + 8, 48), radius=2, fill=color)
    d.ellipse((12, 10, 19, 17), fill="#22D3EE")
    path = Path(tempfile.gettempdir()) / "serialdeck_tray.ico"
    img.save(path, format="ICO",
             sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64)])
    return str(path)


class SerialDeckGui:
    PREVIEW_FPS = 1.0

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.inbox: queue.Queue = queue.Queue()
        self.sampler = None
        self.dash = None
        self.disp = None

        self.streaming = False
        self.calibrating = False
        self._stream_port = ""
        self.send_stop = threading.Event()
        self.send_thread: threading.Thread | None = None
        self.alive = threading.Event()
        self.preview_wanted = threading.Event()
        self.preview_thread: threading.Thread | None = None
        self.last_img: Image.Image | None = None
        self.photo = None
        self.tray: WinTrayIcon | None = None
        self.hidden = False
        self._quitting = False

        self._redraw_pending = False

        self._build_ui()
        self._startup()
        self._setup_tray()

        self.root.protocol("WM_DELETE_WINDOW", self._hide_to_tray)
        self.root.after(80, self._drain)

    # ------------------------------------------------------------ UI 搭建
    def _build_ui(self) -> None:
        r = self.root
        r.title("SerialDeck 串口副屏控制台")
        r.configure(bg=BG)
        r.minsize(1000, 700)
        self._center(1180, 800)

        style = ttk.Style(r)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure(
            "SerialDeck.TCombobox",
            fieldbackground=FIELD, background="#141C27", foreground=TEXT,
            arrowcolor=DIM, bordercolor=EDGE, lightcolor=EDGE, darkcolor=EDGE,
            padding=4,
        )
        style.map(
            "SerialDeck.TCombobox",
            fieldbackground=[("readonly", FIELD), ("disabled", CARD)],
            foreground=[("readonly", TEXT), ("disabled", FAINT)],
            selectbackground=[("readonly", FIELD)],
            selectforeground=[("readonly", TEXT)],
            arrowcolor=[("disabled", FAINT)],
        )
        r.option_add("*TCombobox*Listbox.background", FIELD)
        r.option_add("*TCombobox*Listbox.foreground", TEXT)
        r.option_add("*TCombobox*Listbox.selectBackground", "#1C2733")
        r.option_add("*TCombobox*Listbox.selectForeground", CYAN)

        # ---- 顶栏 ----
        header = tk.Frame(r, bg="#0A0E15")
        header.pack(fill="x")
        hrow = tk.Frame(header, bg="#0A0E15")
        hrow.pack(fill="x", padx=18, pady=13)
        tk.Label(hrow, text="SERIALDECK", bg="#0A0E15", fg=CYAN,
                 font=(UI_FONT, 17, "bold")).pack(side="left")
        tk.Label(hrow, text="副屏控制台", bg="#0A0E15", fg=TEXT,
                 font=(UI_FONT, 12, "bold")).pack(side="left", padx=(10, 0))
        tk.Label(hrow, text="1920 × 440  ·  USB-CDC", bg="#0A0E15", fg=FAINT,
                 font=(UI_FONT, 9)).pack(side="left", padx=(12, 0))
        self.status_label = tk.Label(
            hrow, text="○ 空闲", bg="#101826", fg=FAINT,
            font=(UI_FONT, 9, "bold"), padx=12, pady=5)
        self.status_label.pack(side="right")
        tk.Frame(r, bg=EDGE, height=1).pack(fill="x")

        # ---- 主体 ----
        main = tk.Frame(r, bg=BG)
        main.pack(fill="both", expand=True, padx=14, pady=14)

        left = tk.Frame(main, bg=BG, width=336)
        left.pack(side="left", fill="y")
        left.pack_propagate(False)
        right = tk.Frame(main, bg=BG)
        right.pack(side="left", fill="both", expand=True, padx=(14, 0))

        self._build_left(left)
        self._build_right(right)
        self._sync_controls()
        self._refresh_status()

    def _build_left(self, parent) -> None:
        # -- 连接 --
        card, _head, body = make_card(parent, "连接", CYAN)
        card.pack(fill="x")
        tk.Label(body, text="串口", bg=CARD, fg=DIM,
                 font=(UI_FONT, 9)).pack(anchor="w")
        row = tk.Frame(body, bg=CARD)
        row.pack(fill="x", pady=(5, 0))
        self.port_var = tk.StringVar()
        self.port_combo = ttk.Combobox(
            row, textvariable=self.port_var, values=[], state="normal",
            style="SerialDeck.TCombobox", font=(UI_FONT, 9), height=8)
        self.port_combo.pack(side="left", fill="x", expand=True)
        self.refresh_btn = make_button(row, "刷新", self._refresh_ports,
                                       font_size=9, pady=5)
        self.refresh_btn.pack(side="left", padx=(6, 0))
        self.port_hint = tk.Label(body, text="未检测到设备", bg=CARD, fg=FAINT,
                                  font=(UI_FONT, 8), anchor="w")
        self.port_hint.pack(fill="x", pady=(7, 0))

        # -- 参数 --
        card, _head, body = make_card(parent, "参数", VIOLET)
        card.pack(fill="x", pady=(12, 0))
        grid = tk.Frame(body, bg=CARD)
        grid.pack(fill="x")
        grid.columnconfigure(1, weight=1)

        tk.Label(grid, text="旋转", bg=CARD, fg=DIM, font=(UI_FONT, 9),
                 anchor="w").grid(row=0, column=0, sticky="w", pady=3)
        self.rotate_var = tk.StringVar(value="270")
        self.rotate_combo = ttk.Combobox(
            grid, textvariable=self.rotate_var, values=["270", "90", "180", "0"],
            state="readonly", style="SerialDeck.TCombobox", font=(UI_FONT, 9), width=8)
        self.rotate_combo.grid(row=0, column=1, sticky="w", padx=(8, 0), pady=3)
        tk.Label(grid, text="横装 270 · 竖装 90", bg=CARD, fg=FAINT,
                 font=(UI_FONT, 8)).grid(row=0, column=2, sticky="e", pady=3)

        tk.Label(grid, text="帧率", bg=CARD, fg=DIM, font=(UI_FONT, 9),
                 anchor="w").grid(row=1, column=0, sticky="w", pady=3)
        self.fps_var = tk.StringVar(value="2.0")
        self.fps_spin = self._spinbox(grid, self.fps_var, 0.5, 10.0, 0.5)
        self.fps_spin.grid(row=1, column=1, sticky="w", padx=(8, 0), pady=3)
        tk.Label(grid, text="fps", bg=CARD, fg=FAINT,
                 font=(UI_FONT, 8)).grid(row=1, column=2, sticky="e", pady=3)

        tk.Label(grid, text="画质", bg=CARD, fg=DIM, font=(UI_FONT, 9),
                 anchor="w").grid(row=2, column=0, sticky="w", pady=3)
        self.quality_var = tk.StringVar(value="82")
        self.quality_spin = self._spinbox(grid, self.quality_var, 20, 95, 1)
        self.quality_spin.grid(row=2, column=1, sticky="w", padx=(8, 0), pady=3)
        tk.Label(grid, text="JPEG", bg=CARD, fg=FAINT,
                 font=(UI_FONT, 8)).grid(row=2, column=2, sticky="e", pady=3)

        # -- 操作 --
        card, _head, body = make_card(parent, "操作", GREEN)
        card.pack(fill="x", pady=(12, 0))
        self.start_btn = make_button(
            body, "▶  开始推屏", self._start_stream,
            bg=CYAN, fg="#04121A", hover="#67E8F9",
            font_size=11, bold=True, pady=10)
        self.start_btn.pack(fill="x")
        self.stop_btn = make_button(
            body, "■  停止推屏", self._stop_stream, pady=8)
        self.stop_btn.pack(fill="x", pady=(8, 0))
        tk.Frame(body, bg=EDGE, height=1).pack(fill="x", pady=10)
        self.calibrate_btn = make_button(body, "校准屏幕（发 4 张测试卡）",
                                         self._calibrate, font_size=9, pady=7)
        self.calibrate_btn.pack(fill="x")
        self.save_btn = make_button(body, "保存当前帧 PNG",
                                    self._save_frame, font_size=9, pady=7)
        self.save_btn.pack(fill="x", pady=(8, 0))
        self.preview_var = tk.BooleanVar(value=True)
        self.preview_chk = tk.Checkbutton(
            body, text="实时预览（1 fps）", variable=self.preview_var,
            command=self._toggle_preview, bg=CARD, fg=DIM,
            activebackground=CARD, activeforeground=TEXT, selectcolor=FIELD,
            disabledforeground=FAINT, highlightthickness=0, bd=0,
            font=(UI_FONT, 9))
        self.preview_chk.pack(anchor="w", pady=(10, 0))

    def _build_right(self, parent) -> None:
        # -- 预览 --
        card, head, body = make_card(parent, "实时预览", CYAN)
        self.preview_card = card
        card.pack(fill="both", expand=True)
        tk.Label(head, text="1920 × 440", bg=CARD, fg=FAINT,
                 font=(UI_FONT, 8)).pack(side="right")
        self.preview_canvas = tk.Canvas(body, bg="#05070C", highlightthickness=1,
                                        highlightbackground=EDGE, bd=0)
        self.preview_canvas.pack(fill="both", expand=True)
        self.preview_canvas.bind("<Configure>", self._schedule_redraw)

        # -- 统计 --
        stats = tk.Frame(parent, bg=BG, height=64)
        stats.pack(fill="x", pady=(12, 0))
        self.frames_var = tk.StringVar(value="0")
        self.fps_stat_var = tk.StringVar(value="0.0")
        self.bytes_var = tk.StringVar(value="0 B")
        self.ms_var = tk.StringVar(value="—")
        for i, (key, var) in enumerate((
                ("帧数", self.frames_var),
                ("平均帧率", self.fps_stat_var),
                ("已发送", self.bytes_var),
                ("单帧耗时", self.ms_var))):
            block = tk.Frame(stats, bg=CARD, highlightbackground=EDGE,
                             highlightthickness=1)
            block.pack(side="left", fill="both", expand=True,
                       padx=(0, 10 if i < 3 else 0))
            tk.Label(block, text=key, bg=CARD, fg=FAINT,
                     font=(UI_FONT, 8)).pack(anchor="w", padx=12, pady=(7, 0))
            tk.Label(block, textvariable=var, bg=CARD, fg=TEXT,
                     font=(MONO_FONT, 15, "bold")).pack(anchor="w", padx=11,
                                                       pady=(0, 6))

        # -- 日志 --
        card, _head, body = make_card(parent, "日志", AMBER)
        card.pack(fill="x", pady=(12, 0))
        self.log_text = tk.Text(
            body, height=7, bg=FIELD, fg=DIM, insertbackground=TEXT,
            relief="flat", bd=0, wrap="word", state="disabled",
            font=(UI_FONT, 9), padx=8, pady=6)
        self.log_text.pack(fill="both", expand=True)
        for tag, color in (("stamp", FAINT), ("dim", DIM), ("ok", GREEN),
                           ("warn", AMBER), ("err", RED), ("info", CYAN)):
            self.log_text.tag_configure(tag, foreground=color)

    def _spinbox(self, parent, var, lo, hi, step):
        return tk.Spinbox(
            parent, textvariable=var, from_=lo, to=hi, increment=step,
            width=8, bg=FIELD, fg=TEXT, insertbackground=TEXT, relief="flat",
            buttonbackground="#141C27", highlightthickness=1,
            highlightbackground=EDGE, highlightcolor=CYAN,
            disabledbackground=CARD, disabledforeground=FAINT,
            font=(MONO_FONT, 10), justify="left")

    # ------------------------------------------------------------ 启动
    def _center(self, w: int, h: int) -> None:
        self.root.update_idletasks()
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        x = max(0, (sw - w) // 2)
        y = max(0, (sh - h) // 3)
        self.root.geometry(f"{w}x{h}+{x}+{y}")

    def _startup(self) -> None:
        if _IMPORT_ERROR:
            self._append_log(f"依赖导入失败：{_IMPORT_ERROR}", "err")
            self._append_log("请先安装：pip install pyserial pillow psutil", "warn")
            self._sync_controls()
            self._refresh_status()
            self.root.after(250, lambda: messagebox.showerror(
                "依赖缺失",
                f"无法加载仪表盘模块：\n\n{_IMPORT_ERROR}\n\n"
                f"请先安装依赖：pip install pyserial pillow psutil"))
            return

        try:
            self.sampler = dd.Sampler().start()
            self.dash = vd.Dashboard()
        except Exception as exc:
            self._append_log(f"数据采集启动失败：{exc}", "err")
            self._sync_controls()
            self._refresh_status()
            return

        self.preview_wanted.set()
        self.preview_thread = threading.Thread(target=self._preview_loop,
                                               daemon=True)
        self.preview_thread.start()

        self._refresh_ports(announce=True)
        self._append_log("控制台已就绪：检测到屏幕后会自动开始推屏。", "ok")
        self._sync_controls()
        self._refresh_status()
        self.root.after(500, self._auto_start)

    def _auto_start(self) -> None:
        if (_IMPORT_ERROR or self.sampler is None or self.streaming
                or self.calibrating):
            return
        if not self._selected_port():
            self._append_log("未检测到屏幕串口，暂不自动推屏。", "warn")
            return
        self._append_log("自动开始推屏。", "info")
        self._start_stream()

    # ------------------------------------------------------------ 状态
    def _refresh_status(self) -> None:
        if _IMPORT_ERROR or self.sampler is None:
            text, color = "● 依赖缺失", RED
        elif self.streaming:
            text, color = f"● 推屏中  {self._stream_port}", GREEN
        elif self.calibrating:
            text, color = "● 校准中", AMBER
        elif self.preview_var.get():
            text, color = "● 实时预览", CYAN
        else:
            text, color = "○ 空闲", FAINT
        self.status_label.configure(text=text, fg=color)

    def _sync_controls(self) -> None:
        ok = _IMPORT_ERROR is None and self.sampler is not None
        running = self.streaming
        busy = running or self.calibrating

        def st(on: bool) -> str:
            return tk.NORMAL if on else tk.DISABLED

        self.start_btn.configure(state=st(ok and not busy))
        self.stop_btn.configure(state=st(ok and running))
        self.calibrate_btn.configure(state=st(ok and not busy))
        self.save_btn.configure(state=st(ok))
        self.refresh_btn.configure(state=st(ok and not busy))
        self.port_combo.configure(state="normal" if ok and not busy else "disabled")
        self.rotate_combo.configure(state="readonly" if ok and not busy else "disabled")
        self.fps_spin.configure(state=st(ok and not busy))
        self.quality_spin.configure(state=st(ok and not busy))
        self.preview_chk.configure(state=st(ok and not running))

    # ------------------------------------------------------------ 串口
    def _refresh_ports(self, announce: bool = True) -> None:
        if _IMPORT_ERROR or self.sampler is None:
            return
        try:
            ports = find_ports()
        except Exception as exc:
            self._append_log(f"扫描串口失败：{exc}", "err")
            return
        values = [f"{p.device} · {p.description}" if p.description else p.device
                  for p in ports]
        self.port_combo.configure(values=values)
        current = self._selected_port()
        devices = [p.device for p in ports]
        if values and current not in devices:
            self.port_var.set(values[0])
        if values:
            self.port_hint.configure(text=f"已发现 {len(values)} 个候选串口", fg=DIM)
            if announce:
                self._append_log(
                    f"发现 {len(values)} 个候选串口：" + "，".join(devices), "ok")
        else:
            self.port_hint.configure(text="未检测到设备", fg=FAINT)
            if announce:
                self._append_log(
                    "未检测到串口屏设备，检查 USB 连接（使用前请退出官方上位机软件）。",
                    "warn")

    def _selected_port(self) -> str:
        raw = self.port_var.get().strip()
        return raw.split("·")[0].strip() if raw else ""

    # ------------------------------------------------------------ 推屏
    def _start_stream(self) -> None:
        if _IMPORT_ERROR or self.sampler is None or self.streaming:
            return
        port = self._selected_port()
        if not port:
            messagebox.showwarning("没有串口", "未选择串口。请插好串口屏后点“刷新”。")
            return
        try:
            fps = float(self.fps_var.get())
            if not 0.2 <= fps <= 30:
                raise ValueError
        except ValueError:
            messagebox.showwarning("参数错误", "帧率需要是 0.2–30 之间的数字。")
            return
        try:
            quality = int(self.quality_var.get())
            if not 20 <= quality <= 95:
                raise ValueError
        except ValueError:
            messagebox.showwarning("参数错误", "画质需要是 20–95 之间的整数。")
            return
        rotate = int(self.rotate_var.get())

        self._stream_port = port
        self.streaming = True
        self.send_stop = threading.Event()
        self._reset_stats()
        self._sync_controls()
        self._refresh_status()
        self._append_log(f"正在连接 {port} …", "info")
        self.send_thread = threading.Thread(
            target=self._stream_loop, args=(port, fps, quality, rotate),
            daemon=True)
        self.send_thread.start()

    def _stream_loop(self, port: str, fps: float, quality: int,
                     rotate: int) -> None:
        disp = None
        n = 0
        t0 = time.time()
        last_preview = 0.0
        try:
            disp = D13Display(port)
        except Exception as exc:
            self.log(f"打开 {port} 失败：{exc}", "err")
            self.log("串口同一时间只能被一个程序占用，请先退出官方上位机软件。", "warn")
            self.inbox.put(("stream_end", None))
            return
        self.disp = disp
        try:
            self.log(f"已连接 {port}：{fps:g} fps · 画质 {quality} · 旋转 {rotate}",
                     "ok")
            period = 1.0 / fps
            while not self.send_stop.is_set():
                t = time.perf_counter()
                img = self.dash.render(self.sampler.get())
                ms = vd.send_frame(disp, img, rotate, quality)
                n += 1
                now = time.time()
                if now - last_preview >= 0.45:
                    last_preview = now
                    self.inbox.put(("frame", img))
                self.inbox.put(("stats", {
                    "frames": n,
                    "fps": n / max(1e-6, now - t0),
                    "bytes": disp.bytes_sent,
                    "ms": ms,
                }))
                self.send_stop.wait(max(0.0, period - (time.perf_counter() - t)))
        except Exception as exc:
            self.log(f"推屏中断：{exc}", "err")
        finally:
            try:
                disp.close()
            except Exception:
                pass
            self.disp = None
            self.inbox.put(("stream_end",
                            {"frames": n, "bytes": disp.bytes_sent}))

    def _stop_stream(self) -> None:
        if self.streaming:
            self._append_log("正在停止推屏…", "dim")
            self.send_stop.set()

    # ------------------------------------------------------------ 预览
    def _preview_loop(self) -> None:
        period = 1.0 / self.PREVIEW_FPS
        while not self.alive.is_set():
            if (not self.preview_wanted.is_set() or self.streaming
                    or self.hidden):
                time.sleep(0.12)
                continue
            t0 = time.perf_counter()
            try:
                img = self.dash.render(self.sampler.get())
                self.inbox.put(("frame", img))
            except Exception as exc:
                self.log(f"预览渲染失败：{exc}", "err")
                time.sleep(1.0)
                continue
            self.alive.wait(max(0.05, period - (time.perf_counter() - t0)))

    def _toggle_preview(self) -> None:
        if self.preview_var.get():
            self.preview_wanted.set()
        else:
            self.preview_wanted.clear()
        self._refresh_status()

    def _schedule_redraw(self, _evt=None) -> None:
        if self._redraw_pending:
            return
        self._redraw_pending = True
        self.root.after(60, self._redraw_now)

    def _redraw_now(self) -> None:
        self._redraw_pending = False
        self._draw_preview()

    def _draw_preview(self) -> None:
        cv = self.preview_canvas
        cv.delete("all")
        w, h = cv.winfo_width(), cv.winfo_height()
        if w < 30 or h < 30:
            return
        if self.last_img is None:
            cv.create_text(w // 2, h // 2, text="等待第一帧数据…",
                           fill=FAINT, font=(UI_FONT, 10))
            return
        img = self.last_img
        scale = min((w - 20) / img.width, (h - 20) / img.height)
        nw = max(1, int(img.width * scale))
        nh = max(1, int(img.height * scale))
        self.photo = ImageTk.PhotoImage(img.resize((nw, nh), Image.LANCZOS))
        cv.create_image(w // 2, h // 2, image=self.photo)
        cv.create_rectangle(w // 2 - nw // 2 - 1, h // 2 - nh // 2 - 1,
                            w // 2 + nw // 2 + 1, h // 2 + nh // 2 + 1,
                            outline=EDGE)

    # ------------------------------------------------------------ 工具
    def _calibrate(self) -> None:
        if _IMPORT_ERROR or self.streaming or self.calibrating:
            return
        port = self._selected_port()
        if not port:
            messagebox.showwarning("没有串口", "未选择串口。请插好串口屏后点“刷新”。")
            return
        self.calibrating = True
        self._sync_controls()
        self._refresh_status()
        self._append_log(f"开始校准：向 {port} 依次发送 4 张测试卡（约 11 秒）", "info")
        threading.Thread(target=self._calibrate_loop, args=(port,),
                         daemon=True).start()

    def _calibrate_loop(self, port: str) -> None:
        disp = None
        try:
            disp = D13Display(port)
            for n in (0, 90, 180, 270):
                self.log(f"发送校准卡 rotate={n} …", "dim")
                vd.send_frame(disp, vd.make_calibration(n), n, 85)
                time.sleep(2.6)
            self.log("校准完成：屏幕上哪张字是正的，就把“旋转”设成那个数字。", "ok")
        except Exception as exc:
            self.log(f"校准失败：{exc}", "err")
            self.log("串口可能被占用，请先退出官方上位机软件。", "warn")
        finally:
            if disp is not None:
                try:
                    disp.close()
                except Exception:
                    pass
            self.inbox.put(("calibrate_end", None))

    def _save_frame(self) -> None:
        if _IMPORT_ERROR or self.sampler is None:
            return
        img = self.dash.render(self.sampler.get())
        path = filedialog.asksaveasfilename(
            parent=self.root, title="保存当前帧",
            defaultextension=".png",
            filetypes=[("PNG 图片", "*.png"), ("JPEG 图片", "*.jpg")],
            initialdir=str(APP_DIR),
            initialfile=datetime.now().strftime("serialdeck_%Y%m%d_%H%M%S.png"))
        if not path:
            return
        try:
            if path.lower().endswith((".jpg", ".jpeg")):
                img.save(path, quality=92)
            else:
                img.save(path)
            self._append_log(f"已保存：{path}", "ok")
        except Exception as exc:
            self._append_log(f"保存失败：{exc}", "err")

    # ------------------------------------------------------------ 队列
    def log(self, msg: str, tag: str = "dim") -> None:
        """线程安全：任何线程都可以调用。"""
        self.inbox.put(("log", (msg, tag)))

    def _append_log(self, msg: str, tag: str = "dim") -> None:
        t = self.log_text
        t.configure(state="normal")
        t.insert("end", datetime.now().strftime("%H:%M:%S  "), "stamp")
        t.insert("end", msg + "\n", tag)
        t.see("end")
        t.configure(state="disabled")

    def _drain(self) -> None:
        if self._quitting:
            return
        try:
            while True:
                kind, payload = self.inbox.get_nowait()
                if self._quitting:
                    break
                if kind == "log":
                    self._append_log(*payload)
                elif kind == "frame":
                    self.last_img = payload
                    self._draw_preview()
                elif kind == "stats":
                    self._apply_stats(payload)
                elif kind == "stream_end":
                    self.streaming = False
                    self._stream_port = ""
                    if payload:
                        self._append_log(
                            f"推屏已停止：共 {payload.get('frames', 0)} 帧 / "
                            f"{human_bytes(payload.get('bytes', 0))}", "dim")
                    self._sync_controls()
                    self._refresh_status()
                elif kind == "calibrate_end":
                    self.calibrating = False
                    self._sync_controls()
                    self._refresh_status()
                elif kind == "tray":
                    if payload == "show":
                        self._show_window()
                    elif payload == "window":
                        self._toggle_window()
                    elif payload == "toggle":
                        self._toggle_stream()
                    elif payload == "quit":
                        self._quit()
        except queue.Empty:
            pass
        if not self._quitting:
            self.root.after(80, self._drain)

    def _reset_stats(self) -> None:
        self.frames_var.set("0")
        self.fps_stat_var.set("0.0")
        self.bytes_var.set("0 B")
        self.ms_var.set("—")

    def _apply_stats(self, d: dict) -> None:
        self.frames_var.set(f"{d.get('frames', 0):,}")
        self.fps_stat_var.set(f"{d.get('fps', 0):.1f}")
        self.bytes_var.set(human_bytes(d.get("bytes", 0)))
        self.ms_var.set(f"{d.get('ms', 0):.0f} ms")

    # ------------------------------------------------------------ 托盘 / 关闭
    def _setup_tray(self) -> None:
        try:
            icon_path = create_tray_icon()
            tray = WinTrayIcon(
                "SerialDeck 串口副屏控制台（关闭窗口后仍在托盘运行）",
                icon_path,
                on_show=lambda: self.inbox.put(("tray", "show")),
                on_window_toggle=lambda: self.inbox.put(("tray", "window")),
                on_toggle=lambda: self.inbox.put(("tray", "toggle")),
                is_streaming=lambda: self.streaming,
                on_quit=lambda: self.inbox.put(("tray", "quit")),
            )
            if tray.start():
                self.tray = tray
                self._append_log(
                    "托盘图标已启用：点关闭会隐藏在托盘，右键图标可显示或退出。",
                    "dim")
            else:
                self._append_log("托盘图标创建失败，关闭窗口将直接退出。", "warn")
        except Exception as exc:
            self._append_log(f"托盘图标初始化失败：{exc}", "warn")

    def _hide_to_tray(self) -> None:
        if self.tray is None:
            self._quit()
            return
        self.hidden = True
        self.root.withdraw()

    def _show_window(self) -> None:
        self.hidden = False
        self.root.deiconify()
        self.root.lift()
        try:
            self.root.focus_force()
        except Exception:
            pass
        self._schedule_redraw()

    def _toggle_window(self) -> None:
        if self.hidden:
            self._show_window()
        else:
            self._hide_to_tray()

    def _toggle_stream(self) -> None:
        if self.streaming:
            self._stop_stream()
        else:
            self._start_stream()

    def _quit(self) -> None:
        if self._quitting:
            return
        self._quitting = True
        self.alive.set()
        self.preview_wanted.clear()
        self.send_stop.set()
        try:
            if self.disp is not None:
                self.disp.close()
        except Exception:
            pass
        if self.sampler is not None:
            self.sampler.stop()
        if self.tray is not None:
            try:
                self.tray.stop()
            except Exception:
                pass
        self.root.destroy()


def enable_dpi_awareness() -> None:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def main() -> None:
    enable_dpi_awareness()
    root = tk.Tk()
    SerialDeckGui(root)
    root.mainloop()


if __name__ == "__main__":
    main()
