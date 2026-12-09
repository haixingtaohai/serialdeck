"""
serialdeck_gui.py -- SerialDeck 串口副屏仪表盘的图形控制台（tkinter）。

套在 serialdeck_dash.py 外面，不改变原有推屏逻辑：

  * 实时预览 1920x440 渲染结果（不插屏也能看）
  * 选择串口 / 旋转 / 帧率 / JPEG 画质，一键开始 / 停止推屏
  * 发送校准测试卡、保存单帧 PNG
  * 监听 Windows 系统通知：有通知时副屏整屏显示通知内容 4 秒再恢复面板（可关闭）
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


# ---------------------------------------------------------------- 系统通知
# Windows 通知弹出时，UIA 会抛出「窗口打开」事件：
#   * 元素类名 FlexibleToastView（通知气泡本体）
#   * 元素类名 Windows.UI.Core.CoreWindow、标题为“新通知”/“New notification”
# 这里用纯 ctypes 实现 IUIAutomationEventHandler，不引入额外依赖。
_UIA_WINDOW_OPENED = 20016
_UIA_NAME = 23
_UIA_AUTOMATION_ID = 29
_UIA_CLASS_NAME = 30
_UIA_TEXT_CONTROL = 50020
_UIA_E_NOINTERFACE = -2147467262

_CLSID_CUIAUTOMATION = "{FF48DBA4-60EF-4201-AA87-54103EEF594E}"
_IID_IUIAUTOMATION = "{30CBE57D-D9D0-452A-AB13-7AC5AC4825EE}"
_IID_IUIAUTOMATION_EVENT_HANDLER = "{146C3C17-F12E-4E22-8C27-F894B9B79C69}"
_IID_IUNKNOWN = "{00000000-0000-0000-C000-000000000046}"

_NOTIFY_TITLES = frozenset({
    "新通知", "New notification", "新しい通知", "새 알림",
    "Neue Benachrichtigung", "Nouvelle notification", "Nueva notificación",
    "Nuova notifica", "Nova notificação", "Новое уведомление",
    "Yeni bildirim", "Nieuwe melding", "Nowe powiadomienie",
})

_HRESULT = ctypes.c_long
_UIA_EVENT_CB = ctypes.WINFUNCTYPE(_HRESULT, ctypes.c_void_p,
                                   ctypes.c_void_p, ctypes.c_int)
_UIA_QI_CB = ctypes.WINFUNCTYPE(_HRESULT, ctypes.c_void_p,
                                ctypes.POINTER(_GUID),
                                ctypes.POINTER(ctypes.c_void_p))
_UIA_ADDREF_CB = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)
_UIA_BSTR_CB = ctypes.WINFUNCTYPE(_HRESULT, ctypes.c_void_p,
                                  ctypes.POINTER(ctypes.c_void_p))
_UIA_GET_ROOT_CB = ctypes.WINFUNCTYPE(_HRESULT, ctypes.c_void_p,
                                      ctypes.POINTER(ctypes.c_void_p))
_UIA_ADD_EVENT_CB = ctypes.WINFUNCTYPE(
    _HRESULT, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p, ctypes.c_int,
    ctypes.c_void_p, ctypes.c_void_p)
_UIA_REMOVE_EVENT_CB = ctypes.WINFUNCTYPE(
    _HRESULT, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p,
    ctypes.c_void_p)
_UIA_RELEASE_CB = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)
_UIA_INT_CB = ctypes.WINFUNCTYPE(_HRESULT, ctypes.c_void_p,
                                 ctypes.POINTER(ctypes.c_int))
_UIA_FIND_ALL_CB = ctypes.WINFUNCTYPE(
    _HRESULT, ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p,
    ctypes.POINTER(ctypes.c_void_p))
_UIA_GET_ELEMENT_CB = ctypes.WINFUNCTYPE(
    _HRESULT, ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p))
_UIA_CREATE_TRUE_CB = ctypes.WINFUNCTYPE(
    _HRESULT, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))


def _make_guid(text: str) -> _GUID:
    g = _GUID()
    ctypes.windll.ole32.CLSIDFromString(ctypes.c_wchar_p(text),
                                        ctypes.byref(g))
    return g


def _same_guid(a: _GUID, b: _GUID) -> bool:
    size = ctypes.sizeof(_GUID)
    return ctypes.string_at(ctypes.byref(a), size) == \
        ctypes.string_at(ctypes.byref(b), size)


def _uia_text(element, index: int) -> str:
    """读取 IUIAutomationElement 的字符串属性（BSTR）。"""
    try:
        vtbl = ctypes.cast(element, ctypes.POINTER(
            ctypes.POINTER(ctypes.c_void_p))).contents
        get = _UIA_BSTR_CB(vtbl[index])
        out = ctypes.c_void_p()
        if get(element, ctypes.byref(out)) != 0 or not out.value:
            return ""
        text = ctypes.wstring_at(out.value)
        ctypes.windll.oleaut32.SysFreeString(out)
        return text
    except Exception:
        return ""


def _uia_release(obj) -> None:
    try:
        vtbl = ctypes.cast(obj, ctypes.POINTER(
            ctypes.POINTER(ctypes.c_void_p))).contents
        _UIA_RELEASE_CB(vtbl[2])(obj)
    except Exception:
        pass


class WinNotificationWatcher:
    """监听 Windows 系统通知，收到通知时调用 on_notify。"""

    def __init__(self, on_notify) -> None:
        self._on_notify = on_notify
        self.ok = False
        self._ready = threading.Event()
        self._stopped = threading.Event()
        self._thread: threading.Thread | None = None
        self._com_ready = False
        self._uia = ctypes.c_void_p()
        self._uia_vtbl = None
        self._root = ctypes.c_void_p()
        self._handler_ptr: int | None = None
        self._added = False
        self._refs = 1
        self._condition = ctypes.c_void_p()
        self._callbacks = []
        self._clsid = _make_guid(_CLSID_CUIAUTOMATION)
        self._iid = _make_guid(_IID_IUIAUTOMATION)
        self._iid_handler = _make_guid(_IID_IUIAUTOMATION_EVENT_HANDLER)
        self._iid_unknown = _make_guid(_IID_IUNKNOWN)

    def start(self) -> bool:
        if self._thread is not None:
            return self.ok
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="SerialDeckNotify")
        self._thread.start()
        return self._ready.wait(3.0) and self.ok

    def stop(self) -> None:
        self._stopped.set()
        if self._thread is not None:
            self._thread.join(1.0)

    # -------------------------------------------------------- COM 事件处理
    def _build_handler(self) -> None:
        self._qi = _UIA_QI_CB(self._query_interface)
        self._addref = _UIA_ADDREF_CB(self._add_ref)
        self._release = _UIA_ADDREF_CB(self._release_obj)
        self._event = _UIA_EVENT_CB(self._handle_event)
        self._callbacks = [self._qi, self._addref, self._release, self._event]
        vtbl = (ctypes.c_void_p * 4)()
        vtbl[0] = ctypes.cast(self._qi, ctypes.c_void_p)
        vtbl[1] = ctypes.cast(self._addref, ctypes.c_void_p)
        vtbl[2] = ctypes.cast(self._release, ctypes.c_void_p)
        vtbl[3] = ctypes.cast(self._event, ctypes.c_void_p)
        self._vtable = vtbl
        obj = (ctypes.c_void_p * 4)()
        obj[0] = ctypes.cast(vtbl, ctypes.c_void_p).value
        self._object = obj
        self._handler_ptr = ctypes.addressof(obj)

    def _query_interface(self, this, riid, ppv):
        wanted = riid.contents
        if _same_guid(wanted, self._iid_unknown) or \
                _same_guid(wanted, self._iid_handler):
            if ppv:
                ppv[0] = this
                self._refs += 1
            return 0
        if ppv:
            ppv[0] = None
        return _UIA_E_NOINTERFACE

    def _add_ref(self, this):
        self._refs += 1
        return self._refs

    def _release_obj(self, this):
        self._refs -= 1
        return self._refs

    def _handle_event(self, this, sender, event_id):
        try:
            if event_id != _UIA_WINDOW_OPENED or not sender:
                return 0
            cls = _uia_text(sender, _UIA_CLASS_NAME)
            payload = None
            if "ToastView" in cls:
                payload = self._extract_payload(sender)
            elif cls == "Windows.UI.Core.CoreWindow" and \
                    _uia_text(sender, _UIA_NAME) in _NOTIFY_TITLES:
                payload = {}
            if payload is not None:
                self._on_notify(payload)
        except Exception:
            pass
        return 0

    def _extract_payload(self, sender) -> dict:
        """从通知气泡的文本子项里取出应用名、标题、正文。"""
        info = {"app": "", "title": "", "body": ""}
        if not self._condition.value:
            return self._fallback_payload(sender)
        arr = ctypes.c_void_p()
        try:
            vtbl = ctypes.cast(sender, ctypes.POINTER(
                ctypes.POINTER(ctypes.c_void_p))).contents
            find_all = _UIA_FIND_ALL_CB(vtbl[6])
            if find_all(sender, 4, self._condition,
                        ctypes.byref(arr)) != 0 or not arr.value:
                return self._fallback_payload(sender)
            avtbl = ctypes.cast(arr, ctypes.POINTER(
                ctypes.POINTER(ctypes.c_void_p))).contents
            length = ctypes.c_int()
            _UIA_INT_CB(avtbl[3])(arr, ctypes.byref(length))
            extras = []
            for i in range(max(0, length.value)):
                child = ctypes.c_void_p()
                if _UIA_GET_ELEMENT_CB(avtbl[4])(
                        arr, i, ctypes.byref(child)) != 0 or not child.value:
                    continue
                try:
                    cv = ctypes.cast(child, ctypes.POINTER(
                        ctypes.POINTER(ctypes.c_void_p))).contents
                    ctype = ctypes.c_int()
                    _UIA_INT_CB(cv[21])(child, ctypes.byref(ctype))
                    if ctype.value != _UIA_TEXT_CONTROL:
                        continue
                    name = _uia_text(child, _UIA_NAME)
                    if not name:
                        continue
                    aid = _uia_text(child, _UIA_AUTOMATION_ID)
                    if aid == "SenderName":
                        info["app"] = name
                    elif aid == "Title":
                        info["title"] = name
                    elif aid == "MessageText":
                        info["body"] = f"{info['body']}\n{name}".strip()
                    else:
                        extras.append(name)
                finally:
                    _uia_release(child)
            if not info["title"] and extras:
                info["title"] = extras[0]
            if not info["body"] and len(extras) > 1:
                info["body"] = "\n".join(extras[1:])
        except Exception:
            pass
        finally:
            if arr.value:
                _uia_release(arr)
        if not (info["app"] or info["title"] or info["body"]):
            return self._fallback_payload(sender)
        return info

    def _fallback_payload(self, sender) -> dict:
        name = _uia_text(sender, _UIA_NAME)
        return {"app": "", "title": "系统通知", "body": name}

    # ------------------------------------------------------------- 线程
    def _run(self) -> None:
        ole32 = ctypes.windll.ole32
        try:
            ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
            ole32.CoCreateInstance.argtypes = [
                ctypes.POINTER(_GUID), ctypes.c_void_p, wintypes.DWORD,
                ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)]
            ole32.CoCreateInstance.restype = _HRESULT
            if ole32.CoInitializeEx(None, 0) < 0:   # MTA：回调走 COM 线程
                return
            self._com_ready = True

            if ole32.CoCreateInstance(
                    ctypes.byref(self._clsid), None, 1,
                    ctypes.byref(self._iid),
                    ctypes.byref(self._uia)) != 0 or not self._uia.value:
                return
            self._uia_vtbl = ctypes.cast(
                self._uia, ctypes.POINTER(
                    ctypes.POINTER(ctypes.c_void_p))).contents
            get_root = _UIA_GET_ROOT_CB(self._uia_vtbl[5])
            if get_root(self._uia, ctypes.byref(self._root)) != 0 \
                    or not self._root.value:
                return

            condition = ctypes.c_void_p()
            create_true = _UIA_CREATE_TRUE_CB(self._uia_vtbl[21])
            if create_true(self._uia, ctypes.byref(condition)) == 0 \
                    and condition.value:
                self._condition = condition

            self._build_handler()
            add = _UIA_ADD_EVENT_CB(self._uia_vtbl[32])
            if add(self._uia, _UIA_WINDOW_OPENED, self._root, 7, None,
                   self._handler_ptr) != 0:
                return
            self._added = True
            self.ok = True
        except Exception:
            self.ok = False
        finally:
            self._ready.set()

        if not self.ok:
            self._teardown()
            return
        self._stopped.wait()
        self._teardown()

    def _teardown(self) -> None:
        if self._added and self._uia_vtbl:
            try:
                remove = _UIA_REMOVE_EVENT_CB(self._uia_vtbl[33])
                remove(self._uia, _UIA_WINDOW_OPENED, self._root,
                       self._handler_ptr)
            except Exception:
                pass
            self._added = False
        if self._condition.value:
            _uia_release(self._condition)
            self._condition = ctypes.c_void_p()
        for ptr in (self._root, self._uia):
            if ptr:
                _uia_release(ptr)
        if self._com_ready:
            try:
                ctypes.windll.ole32.CoUninitialize()
            except Exception:
                pass
            self._com_ready = False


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
        self.notify_watcher: WinNotificationWatcher | None = None
        self.notify_enabled = True
        self._notice_until = 0.0
        self._notification: dict | None = None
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
        self.notify_var = tk.BooleanVar(value=True)
        self.notify_chk = tk.Checkbutton(
            body, text="系统通知时整屏显示 4 秒", variable=self.notify_var,
            command=self._toggle_notify, bg=CARD, fg=DIM,
            activebackground=CARD, activeforeground=TEXT, selectcolor=FIELD,
            disabledforeground=FAINT, highlightthickness=0, bd=0,
            font=(UI_FONT, 9))
        self.notify_chk.pack(anchor="w", pady=(6, 0))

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
        self._setup_notifier()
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

    # ------------------------------------------------------------ 通知联动
    def _setup_notifier(self) -> None:
        try:
            watcher = WinNotificationWatcher(self._on_notification)
        except Exception as exc:
            self._append_log(f"系统通知监听初始化失败：{exc}", "warn")
            return
        if watcher.start():
            self.notify_watcher = watcher
            self._append_log(
                "系统通知监听已启用：收到通知后整屏显示通知内容 4 秒（可在“操作”里关闭）。",
                "dim")
        else:
            self._append_log("系统通知监听不可用（UIA 初始化失败）。", "warn")

    def _on_notification(self, payload: dict) -> None:
        """监听线程回调：在副屏整屏展示通知内容 4 秒。"""
        if not self.notify_enabled:
            return
        if not self.streaming:
            self.log("检测到系统通知（推屏未运行，忽略）。", "dim")
            return
        now = time.time()
        current = self._notification or {}
        has_content = bool(payload.get("title") or payload.get("body"))
        if now < self._notice_until:      # 正在展示：只更新内容，不重复计时
            if has_content and payload != current:
                self._notification = payload
                if current.get("title") or current.get("body"):
                    self._notice_until = now + 4.0
                    self.log("收到新的系统通知：重新计时 4 秒。", "info")
            return
        self._notification = payload
        self._notice_until = now + 4.0
        self.log("检测到系统通知：整屏显示通知内容 4 秒。", "info")

    def _toggle_notify(self) -> None:
        self.notify_enabled = bool(self.notify_var.get())
        if self.notify_enabled:
            if self.notify_watcher is None:
                self._append_log("通知监听未就绪，开关暂不生效。", "warn")
            else:
                self._append_log("系统通知联动已开启。", "info")
        else:
            self._append_log("系统通知联动已关闭。", "dim")

    def _notification_frame(self, info: dict) -> Image.Image:
        """把通知内容渲染成整屏 1920x440 画面。"""
        w, h = vd.BASE_W, vd.BASE_H
        img = Image.new("RGB", (w, h), vd.BG)
        d = ImageDraw.Draw(img)
        d.rectangle((0, 0, 14, h - 1), fill=vd.CYAN)
        self._draw_bell(d, w - 260, h // 2, 360,
                        vd.blend(vd.CYAN, vd.BG, 0.10), 10)
        self._draw_bell(d, 112, h // 2, 104, vd.CYAN, 5)

        app = (info.get("app") or "").strip() or "Windows"
        title = (info.get("title") or "").strip() or "系统通知"
        body = (info.get("body") or "").strip() or "收到一条新的 Windows 通知"

        tx = 222
        max_w = w - tx - 96
        title_f = vd.F(54, bold=True)
        body_f = vd.F(29)
        title_lines = self._wrap_text(d, title, title_f, max_w, 2)
        body_lines = self._wrap_text(d, body, body_f, max_w, 3)

        meta_h, title_lh, body_lh = 30, 64, 40
        total = meta_h + 10 + len(title_lines) * title_lh
        if body_lines:
            total += 12 + len(body_lines) * body_lh
        y = max(48.0, (h - total) / 2)
        meta_y = y + meta_h / 2
        d.text((tx, meta_y), f"{app}   ·   系统通知",
               font=vd.F(24, bold=True), fill=vd.DIM, anchor="lm")
        d.text((w - 72, meta_y), datetime.now().strftime("%H:%M"),
               font=vd.NUM(38), fill=vd.FAINT, anchor="rm")

        y += meta_h + 10
        for line in title_lines:
            d.text((tx, y), line, font=title_f, fill=vd.TEXT, anchor="lt")
            y += title_lh
        if body_lines:
            y += 12
            for line in body_lines:
                d.text((tx, y), line, font=body_f, fill=vd.DIM, anchor="lt")
                y += body_lh
        return img

    @staticmethod
    def _wrap_text(d, text: str, font, max_w: int, max_lines: int) -> list[str]:
        """中英文混排的逐字换行，超出时末尾省略号。"""
        text = " ".join(str(text).replace("\r", " ").split())
        lines, cur, idx = [], "", 0
        while idx < len(text):
            ch = text[idx]
            if d.textlength(cur + ch, font=font) <= max_w or not cur:
                cur += ch
                idx += 1
                continue
            lines.append(cur.rstrip())
            if len(lines) >= max_lines:
                break
            cur = ""
        if len(lines) < max_lines and cur.strip():
            lines.append(cur.rstrip())
        if len(lines) >= max_lines and idx < len(text):
            last = lines[-1]
            while last and d.textlength(last + "…", font=font) > max_w:
                last = last[:-1]
            lines[-1] = (last + "…") if last else "…"
        return lines

    @staticmethod
    def _draw_bell(d, cx: float, cy: float, size: float, color, lw: int) -> None:
        """矢量铃铛图标。"""
        r = size / 2
        d.arc((cx - r, cy - r, cx + r, cy + r * 0.55), 180, 360,
              fill=color, width=lw)
        d.line((cx - r, cy - r * 0.2, cx - r * 1.3, cy + r * 0.62),
               fill=color, width=lw)
        d.line((cx + r, cy - r * 0.2, cx + r * 1.3, cy + r * 0.62),
               fill=color, width=lw)
        d.line((cx - r * 1.42, cy + r * 0.62, cx + r * 1.42, cy + r * 0.62),
               fill=color, width=lw)
        d.ellipse((cx - r * 0.19, cy + r * 0.58, cx + r * 0.19,
                   cy + r * 0.96), outline=color, width=lw)
        d.arc((cx - r * 0.24, cy - r * 1.3, cx + r * 0.24, cy - r * 0.88),
              180, 360, fill=color, width=lw)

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
        self.notify_chk.configure(state=st(_IMPORT_ERROR is None))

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
        self._notice_until = 0.0
        self._notification = None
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
                if time.time() < self._notice_until:
                    img = self._notification_frame(self._notification or {})
                else:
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
            self._notice_until = 0.0
            self._notification = None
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
        if self.notify_watcher is not None:
            try:
                self.notify_watcher.stop()
            except Exception:
                pass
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
