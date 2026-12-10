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
import json
import os
import queue
import tempfile
import threading
import time
from ctypes import wintypes
from datetime import datetime
from pathlib import Path

import psutil
import tkinter as tk
from tkinter import filedialog, font as tkfont, messagebox, ttk

from PIL import Image, ImageDraw, ImageTk

APP_DIR = Path(__file__).resolve().parent
CONFIG_PATH = (Path(os.getenv("APPDATA") or Path.home())
               / "SerialDeck" / "config.json")

# ---- 原生 ttk 界面的辅助配色（只用于文字与日志标签）----
UI_FONT = "Microsoft YaHei UI"
MONO_FONT = "Consolas"
MUTED = "#5F5F5F"
STATUS_IDLE = "#6B6B6B"
STATUS_OK = "#0F7B0F"
STATUS_BUSY = "#9D5D00"
STATUS_PREVIEW = "#005FB8"
STATUS_ERROR = "#C42B1C"
LOG_COLORS = {
    "stamp": "#8A8A8A",
    "dim": "#555555",
    "ok": "#0F7B0F",
    "warn": "#9D5D00",
    "err": "#C42B1C",
    "info": "#005FB8",
}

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


# ---------------------------------------------------------------- 配置持久化
def load_config() -> dict:
    """读取 %APPDATA%/SerialDeck/config.json，缺失或损坏时返回空配置。"""
    try:
        with CONFIG_PATH.open("r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_config(data: dict) -> None:
    """先写临时文件再替换，避免中途退出留下半个 JSON。"""
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG_PATH.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    tmp.replace(CONFIG_PATH)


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

        self.config = load_config()
        self._saved_port = str(self.config.get("port") or "").strip()
        self._detected_devices: list[str] = []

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
        self.notify_enabled = self.config.get("notify", True) is not False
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
        r.minsize(940, 660)
        self._center(1160, 780)

        style = ttk.Style(r)
        # 系统原生主题（Windows 10/11 为 vista），不可用时逐级回退
        for theme in ("vista", "winnative", "xpnative", "default"):
            if theme in style.theme_names():
                try:
                    style.theme_use(theme)
                    break
                except tk.TclError:
                    continue

        for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont"):
            try:
                tkfont.nametofont(name).configure(family=UI_FONT, size=10)
            except tk.TclError:
                pass
        style.configure("Title.TLabel", font=(UI_FONT, 14, "bold"))
        style.configure("Subtitle.TLabel", font=(UI_FONT, 9), foreground=MUTED)
        style.configure("Status.TLabel", font=(UI_FONT, 10, "bold"))
        style.configure("StatCaption.TLabel", font=(UI_FONT, 9),
                        foreground=MUTED)
        style.configure("StatValue.TLabel", font=(MONO_FONT, 13, "bold"))
        style.configure("Accent.TButton", font=(UI_FONT, 11, "bold"))
        style.configure("TLabelframe.Label", font=(UI_FONT, 10, "bold"))

        # ---- 顶栏 ----
        header = ttk.Frame(r, padding=(16, 8, 16, 6))
        header.pack(fill="x")
        ttk.Label(header, text="SerialDeck 串口副屏控制台",
                  style="Title.TLabel").pack(side="left")
        ttk.Label(header, text="1920 × 440 · USB-CDC",
                  style="Subtitle.TLabel").pack(side="left", padx=(10, 0))
        self.status_label = ttk.Label(header, text="空闲",
                                      style="Status.TLabel",
                                      foreground=STATUS_IDLE)
        self.status_label.pack(side="right")
        ttk.Separator(r, orient="horizontal").pack(fill="x")

        # ---- 主体 ----
        main = ttk.Frame(r, padding=(14, 10, 14, 12))
        main.pack(fill="both", expand=True)

        left = ttk.Frame(main, width=330)
        left.pack(side="left", fill="y")
        left.pack_propagate(False)
        right = ttk.Frame(main)
        right.pack(side="left", fill="both", expand=True, padx=(14, 0))

        self._build_left(left)
        self._build_right(right)
        self._sync_controls()
        self._refresh_status()

    def _build_left(self, parent) -> None:
        # -- 连接 --
        conn = ttk.LabelFrame(parent, text=" 连接 ", padding=(10, 6, 10, 8))
        conn.pack(fill="x")
        ttk.Label(conn, text="串口").pack(anchor="w")
        row = ttk.Frame(conn)
        row.pack(fill="x", pady=(3, 0))
        self.port_var = tk.StringVar(value=self._saved_port)
        self.port_combo = ttk.Combobox(
            row, textvariable=self.port_var, values=[], state="normal",
            height=8)
        self.port_combo.pack(side="left", fill="x", expand=True)
        self.port_combo.bind("<<ComboboxSelected>>",
                             lambda _e: self._save_config())
        self.port_combo.bind("<FocusOut>",
                             lambda _e: self._save_config())
        self.refresh_btn = ttk.Button(row, text="刷新", width=6,
                                      command=self._refresh_ports)
        self.refresh_btn.pack(side="left", padx=(6, 0))
        self.port_hint = ttk.Label(conn, text="未检测到设备", foreground=MUTED)
        self.port_hint.pack(anchor="w", pady=(5, 0))

        # -- 参数 --
        params = ttk.LabelFrame(parent, text=" 参数 ", padding=(10, 6, 10, 8))
        params.pack(fill="x", pady=(8, 0))
        grid = ttk.Frame(params)
        grid.pack(fill="x")
        grid.columnconfigure(1, weight=1)

        cfg = self.config
        rot = str(cfg.get("rotate") or "270")
        if rot not in ("270", "90", "180", "0"):
            rot = "270"
        ttk.Label(grid, text="旋转").grid(row=0, column=0, sticky="w", pady=2)
        self.rotate_var = tk.StringVar(value=rot)
        self.rotate_combo = ttk.Combobox(
            grid, textvariable=self.rotate_var,
            values=["270", "90", "180", "0"], state="readonly", width=6)
        self.rotate_combo.grid(row=0, column=1, sticky="w", padx=(8, 0), pady=2)
        self.rotate_combo.bind("<<ComboboxSelected>>",
                               lambda _e: self._save_config())
        ttk.Label(grid, text="横装 270 · 竖装 90",
                  foreground=MUTED).grid(row=0, column=2, sticky="e", pady=2)

        fps = str(cfg.get("fps") or "2.0")
        try:
            if not 0.5 <= float(fps) <= 10.0:
                raise ValueError
        except ValueError:
            fps = "2.0"
        ttk.Label(grid, text="帧率").grid(row=1, column=0, sticky="w", pady=2)
        self.fps_var = tk.StringVar(value=fps)
        self.fps_spin = self._spinbox(grid, self.fps_var, 0.5, 10.0, 0.5)
        self.fps_spin.grid(row=1, column=1, sticky="w", padx=(8, 0), pady=2)
        self.fps_spin.bind("<FocusOut>", lambda _e: self._save_config())
        self.fps_spin.bind("<Return>", lambda _e: self._save_config())
        ttk.Label(grid, text="fps", foreground=MUTED).grid(
            row=1, column=2, sticky="e", pady=2)

        quality = str(cfg.get("quality") or "82")
        try:
            if not 20 <= int(quality) <= 95:
                raise ValueError
        except ValueError:
            quality = "82"
        ttk.Label(grid, text="画质").grid(row=2, column=0, sticky="w", pady=2)
        self.quality_var = tk.StringVar(value=quality)
        self.quality_spin = self._spinbox(grid, self.quality_var, 20, 95, 1)
        self.quality_spin.grid(row=2, column=1, sticky="w", padx=(8, 0), pady=2)
        self.quality_spin.bind("<FocusOut>", lambda _e: self._save_config())
        self.quality_spin.bind("<Return>", lambda _e: self._save_config())
        ttk.Label(grid, text="JPEG", foreground=MUTED).grid(
            row=2, column=2, sticky="e", pady=2)

        # -- 操作 --
        ops = ttk.LabelFrame(parent, text=" 操作 ", padding=(10, 6, 10, 8))
        ops.pack(fill="x", pady=(8, 0))
        self.start_btn = ttk.Button(ops, text="开始推屏",
                                    command=self._start_stream,
                                    style="Accent.TButton")
        self.start_btn.pack(fill="x")
        self.stop_btn = ttk.Button(ops, text="停止推屏",
                                   command=self._stop_stream)
        self.stop_btn.pack(fill="x", pady=(4, 0))
        ttk.Separator(ops, orient="horizontal").pack(fill="x", pady=6)
        self.calibrate_btn = ttk.Button(
            ops, text="校准屏幕（发送 4 张测试卡）", command=self._calibrate)
        self.calibrate_btn.pack(fill="x")
        self.save_btn = ttk.Button(ops, text="保存当前帧 PNG",
                                   command=self._save_frame)
        self.save_btn.pack(fill="x", pady=(4, 0))
        self.preview_var = tk.BooleanVar(
            value=cfg.get("preview", True) is not False)
        self.preview_chk = ttk.Checkbutton(
            ops, text="实时预览（1 fps）", variable=self.preview_var,
            command=self._toggle_preview)
        self.preview_chk.pack(anchor="w", pady=(6, 0))
        self.notify_var = tk.BooleanVar(
            value=cfg.get("notify", True) is not False)
        self.notify_chk = ttk.Checkbutton(
            ops, text="系统通知时整屏显示 4 秒", variable=self.notify_var,
            command=self._toggle_notify)
        self.notify_chk.pack(anchor="w", pady=(4, 0))
        self.notify_enabled = bool(self.notify_var.get())

        # -- 统计（填满左栏剩余空间）--
        stats = ttk.LabelFrame(parent, text=" 运行统计 ",
                               padding=(10, 4, 10, 6))
        stats.pack(fill="both", expand=True, pady=(8, 0))
        self.frames_var = tk.StringVar(value="0")
        self.fps_stat_var = tk.StringVar(value="0.0")
        self.bytes_var = tk.StringVar(value="0 B")
        self.ms_var = tk.StringVar(value="—")
        grid2 = ttk.Frame(stats)
        grid2.pack(fill="x", expand=True)
        for i, (key, var) in enumerate((
                ("帧数", self.frames_var),
                ("平均帧率", self.fps_stat_var),
                ("已发送", self.bytes_var),
                ("单帧耗时", self.ms_var))):
            grid2.columnconfigure(i, weight=1)
            cell = ttk.Frame(grid2)
            cell.grid(row=0, column=i, sticky="w", padx=(0, 6))
            ttk.Label(cell, text=key, style="StatCaption.TLabel").pack(
                anchor="w")
            ttk.Label(cell, textvariable=var,
                      style="StatValue.TLabel").pack(anchor="w")

    def _build_right(self, parent) -> None:
        # -- 预览 --
        pv = ttk.LabelFrame(parent, text=" 实时预览 ", padding=(8, 6, 8, 8))
        pv.pack(fill="x")
        self.preview_canvas = tk.Canvas(
            pv, bg="#FFFFFF", height=200, highlightthickness=1,
            highlightbackground="#C8C8C8", bd=0)
        self.preview_canvas.pack(fill="x")
        self.preview_canvas.bind("<Configure>", self._schedule_redraw)

        # -- 日志 --
        logf = ttk.LabelFrame(parent, text=" 日志 ", padding=(8, 6, 8, 8))
        logf.pack(fill="both", expand=True, pady=(10, 0))
        wrap = ttk.Frame(logf)
        wrap.pack(fill="both", expand=True)
        self.log_text = tk.Text(
            wrap, height=6, wrap="word", state="disabled", relief="sunken",
            bd=1, bg="#FFFFFF", fg="#202020", insertbackground="#202020",
            font=(UI_FONT, 9), padx=6, pady=4)
        scroll = ttk.Scrollbar(wrap, orient="vertical",
                               command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.log_text.pack(side="left", fill="both", expand=True)
        for tag, color in LOG_COLORS.items():
            self.log_text.tag_configure(tag, foreground=color)

    def _spinbox(self, parent, var, lo, hi, step):
        return ttk.Spinbox(
            parent, textvariable=var, from_=lo, to=hi, increment=step,
            width=6)

    # ------------------------------------------------------------ 启动
    def _center(self, w: int, h: int) -> None:
        self.root.update_idletasks()
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        # 小屏幕上收窄窗口，避免超出屏幕可用区域
        w = min(w, max(900, sw - 80))
        h = min(h, max(660, sh - 100))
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

        if self.preview_var.get():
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
        if (not self._selected_port()
                or self._selected_port() not in self._detected_devices):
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
        self._save_config()

    def _save_config(self) -> None:
        data = {
            "version": 1,
            "rotate": self.rotate_var.get(),
            "fps": self.fps_var.get(),
            "quality": self.quality_var.get(),
            "port": self._selected_port() or self._saved_port,
            "preview": bool(self.preview_var.get()),
            "notify": bool(self.notify_var.get()),
        }
        try:
            write_config(data)
            self._saved_port = data["port"]
        except OSError as exc:
            self._append_log(f"保存配置失败：{exc}", "warn")

    def _notification_frame(self, info: dict,
                            remaining: float = 4.0) -> Image.Image:
        """把通知内容渲染成整屏 1920x440 画面（线框强调，不做底色填充）。"""
        w, h = vd.BASE_W, vd.BASE_H
        img = Image.new("RGB", (w, h), vd.BG)
        d = ImageDraw.Draw(img)

        # 双线框：与仪表盘明显区分，又不用整屏铺色
        d.rounded_rectangle((10, 10, w - 11, h - 11), radius=32,
                            outline=vd.CYAN, width=6)
        d.rounded_rectangle((26, 26, w - 27, h - 27), radius=20,
                            outline=vd.blend(vd.CYAN, vd.BG, 0.30), width=1)

        app = (info.get("app") or "").strip() or "Windows"
        title = (info.get("title") or "").strip() or "系统通知"
        body = (info.get("body") or "").strip() or "收到一条新的 Windows 通知"

        # 左侧大号铃铛与响铃波纹
        br = 100
        bcx, bcy = 224, h // 2 + 6
        self._draw_bell(d, bcx, bcy, br * 2, vd.CYAN, 9)
        self._draw_ring_waves(d, bcx, bcy, br)

        tx = 466
        max_w = w - tx - 370
        chip_f = vd.F(24, bold=True)
        title_f = vd.F(64, bold=True)
        body_f = vd.F(28)
        chip_h = 44
        chip_w = int(d.textlength("系统通知", font=chip_f)) + 44
        title_lines = self._wrap_text(d, title, title_f, max_w, 2)
        body_lines = self._wrap_text(d, body, body_f, max_w, 3)

        title_lh, body_lh = 78, 38
        total = chip_h + 16 + len(title_lines) * title_lh
        if body_lines:
            total += 12 + len(body_lines) * body_lh
        y = max(46.0, (h - total) / 2 - 4)

        # 顶部：线框徽章 + 应用名
        d.rounded_rectangle((tx, y, tx + chip_w, y + chip_h),
                            radius=chip_h // 2, outline=vd.CYAN, width=2)
        d.text((tx + chip_w / 2, y + chip_h / 2), "系统通知",
               font=chip_f, fill=vd.CYAN, anchor="mm")
        app_f = vd.F(26, bold=True)
        d.text((tx + chip_w + 18, y + chip_h / 2),
               vd.fit_text(d, app, app_f,
                           w - (tx + chip_w + 18) - 400),
               font=app_f, fill=vd.DIM, anchor="lm")

        y += chip_h + 16
        for line in title_lines:
            d.text((tx, y), line, font=title_f, fill=vd.TEXT, anchor="lt")
            y += title_lh
        if body_lines:
            y += 12
            for line in body_lines:
                d.text((tx, y), line, font=body_f, fill=vd.DIM, anchor="lt")
                y += body_lh

        # 右侧大号时间与日期
        now = datetime.now()
        d.text((w - 84, h // 2 - 20), now.strftime("%H:%M"),
               font=vd.NUM(76), fill=vd.TEXT, anchor="rm")
        weekday = f"{now.month}月{now.day}日 周{'一二三四五六日'[now.weekday()]}"
        d.text((w - 84, h // 2 + 34), weekday, font=vd.F(24), fill=vd.DIM,
               anchor="rm")
        d.text((w - 84, h // 2 + 70), "将自动返回仪表盘", font=vd.F(20),
               fill=vd.FAINT, anchor="rm")

        # 底部剩余时间细线
        bx0, bx1, by = 84, w - 84, h - 34
        d.rounded_rectangle((bx0, by, bx1, by + 6), radius=3,
                            fill=vd.blend(vd.CYAN, vd.BG, 0.20))
        frac = max(0.0, min(1.0, remaining / 4.0))
        if frac > 0.01:
            d.rounded_rectangle((bx0, by, bx0 + (bx1 - bx0) * frac, by + 6),
                                radius=3, fill=vd.CYAN)
        return img

    @staticmethod
    def _draw_ring_waves(d, cx: float, cy: float, r: float) -> None:
        """铃铛两侧的响铃弧线。"""
        for rad, width, alpha in ((r * 1.62, 7, 0.55),
                                  (r * 1.92, 5, 0.30)):
            color = vd.blend(vd.CYAN, vd.BG, alpha)
            for a0, a1 in ((-34, 34), (146, 214)):
                d.arc((cx - rad, cy - rad, cx + rad, cy + rad), a0, a1,
                      fill=color, width=width)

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
            text, color = "依赖缺失", STATUS_ERROR
        elif self.streaming:
            text, color = f"推屏中  {self._stream_port}", STATUS_OK
        elif self.calibrating:
            text, color = "校准中", STATUS_BUSY
        elif self.preview_var.get():
            text, color = "实时预览", STATUS_PREVIEW
        else:
            text, color = "空闲", STATUS_IDLE
        self.status_label.configure(text=text, foreground=color)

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
        self._detected_devices = devices
        if current in devices:
            wanted = current
        elif self._saved_port in devices:
            wanted = self._saved_port
        elif not self._saved_port:
            wanted = devices[0] if devices else ""
        else:
            wanted = ""          # 上次的串口不在线：不自动改选别的设备
        if wanted:
            pick = next((v for v in values
                         if v.split("·")[0].strip() == wanted), "")
            if pick:
                self.port_var.set(pick)
        if values:
            self.port_hint.configure(text=f"已发现 {len(values)} 个候选串口",
                                     foreground=MUTED)
            if announce:
                self._append_log(
                    f"发现 {len(values)} 个候选串口：" + "，".join(devices), "ok")
        else:
            self.port_hint.configure(text="未检测到设备", foreground="#8A8A8A")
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
        self._save_config()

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
                    img = self._notification_frame(
                        self._notification or {},
                        self._notice_until - time.time())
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
        self._save_config()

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
            cv.create_text(w // 2, h // 2, text="等待第一帧数据",
                           fill=MUTED, font=(UI_FONT, 10))
            return
        img = self.last_img
        scale = min((w - 16) / img.width, (h - 16) / img.height)
        nw = max(1, int(img.width * scale))
        nh = max(1, int(img.height * scale))
        want = max(120, nh + 18)
        if abs(h - want) > 2:      # 让预览高度贴合画面比例，减少空白
            cv.configure(height=want)
        self.photo = ImageTk.PhotoImage(img.resize((nw, nh), Image.LANCZOS))
        cv.create_image(w // 2, h // 2, image=self.photo)
        cv.create_rectangle(w // 2 - nw // 2 - 1, h // 2 - nh // 2 - 1,
                            w // 2 + nw // 2 + 1, h // 2 + nh // 2 + 1,
                            outline="#C8C8C8")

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
        self._save_config()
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
