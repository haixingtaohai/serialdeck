"""
serialdeck_dash.py -- 1920x440 dashboard for the USB serial secondary display,
mounted horizontally.

视觉参考「系统性能」悬浮窗：深色圆角卡片、彩色分类圆点、峰值标注、
大号数字、曲线填充和进程排行。布局会随渲染分辨率自动重排：

  * 超宽（默认 1920x440）：七列仪表墙，底部带 CPU / 内存 / GPU / 显存排行
  * 较方的分辨率：像参考图一样三行堆叠（指标 / 磁盘网络 / 进程榜）

Rendered at 1920x440 (or --size WxH), then rotated to the panel's 440x1920
scan direction before being sent as one JPEG.

Usage
-----
    python serialdeck_dash.py --calibrate     # find the right --rotate for your mount
    python serialdeck_dash.py                 # run the dashboard
    python serialdeck_dash.py --save out.png  # render one frame to a file, no panel
    python serialdeck_dash.py --save a.png --size 1280x800   # 另一种排版
"""
from __future__ import annotations

import argparse
import colorsys
import ctypes
import math
import sys
import time
from ctypes import wintypes
from datetime import datetime
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

import dash_data as dd
from serialdeck_d13 import D13Display, find_ports

W, H = 1920, 440          # 默认渲染尺寸，实际由 --size 决定
BASE_W, BASE_H = 1920, 440
APP_DIR = Path(__file__).resolve().parent
ICON_DIR = APP_DIR / "icons"

# ---- palette（浅色液态玻璃：纯色，无渐变）----
BG = (233, 239, 247)          # 淡蓝灰底
CARD = (252, 253, 255)        # 磨砂白卡片
EDGE = (255, 255, 255)        # 玻璃高光边
TRACK = (226, 234, 244)       # 浅色轨道
TEXT = (24, 34, 51)
DIM = (94, 112, 133)
FAINT = (148, 162, 180)
CYAN = (8, 145, 178)
GREEN = (5, 150, 105)
AMBER = (217, 119, 6)
RED = (220, 38, 38)
VIOLET = (124, 58, 237)
BLUE = (37, 99, 235)
PINK = (219, 39, 119)

_FONT_CACHE: dict = {}


def F(size: int, bold: bool = False, mono: bool = False) -> ImageFont.FreeTypeFont:
    key = (size, bold, mono)
    if key in _FONT_CACHE:
        return _FONT_CACHE[key]
    if mono:
        path = r"C:\Windows\Fonts\consolab.ttf" if bold else r"C:\Windows\Fonts\consola.ttf"
    else:
        path = r"C:\Windows\Fonts\msyhbd.ttc" if bold else r"C:\Windows\Fonts\msyh.ttc"
    f = ImageFont.truetype(path, size)
    _FONT_CACHE[key] = f
    return f


def NUM(size: int) -> ImageFont.FreeTypeFont:
    """Condensed techy numeral font."""
    key = ("num", size)
    if key in _FONT_CACHE:
        return _FONT_CACHE[key]
    try:
        f = ImageFont.truetype(r"C:\Windows\Fonts\bahnschrift.ttf", size)
        try:
            f.set_variation_by_name("SemiBold")
        except Exception:
            pass
    except Exception:
        f = ImageFont.truetype(r"C:\Windows\Fonts\seguisb.ttf", size)
    _FONT_CACHE[key] = f
    return f


def color_for(pct: float) -> tuple[int, int, int]:
    if pct >= 85:
        return RED
    if pct >= 60:
        return AMBER
    return GREEN


def blend(c: tuple[int, int, int], bg: tuple[int, int, int],
          k: float) -> tuple[int, int, int]:
    return tuple(int(a * k + b * (1 - k)) for a, b in zip(c, bg))


# ---------------------------------------------------------------- 背景图标
def draw_cpu_icon(d, cx: float, cy: float, size: float, color, lw: int) -> None:
    body = size * 0.62
    x0, y0 = cx - body / 2, cy - body / 2
    d.rounded_rectangle((x0, y0, x0 + body, y0 + body), radius=body * 0.12,
                        outline=color, width=lw)
    inner = body * 0.40
    d.rounded_rectangle((cx - inner / 2, cy - inner / 2,
                         cx + inner / 2, cy + inner / 2),
                        radius=inner * 0.14, outline=color, width=lw)
    pin = size * 0.10
    for i in range(4):
        off = -body * 0.33 + i * body * 0.22
        d.line((cx + off, y0 - pin, cx + off, y0), fill=color, width=lw)
        d.line((cx + off, y0 + body, cx + off, y0 + body + pin),
               fill=color, width=lw)
        d.line((x0 - pin, cy + off, x0, cy + off), fill=color, width=lw)
        d.line((x0 + body, cy + off, x0 + body + pin, cy + off),
               fill=color, width=lw)


def draw_gpu_icon(d, cx: float, cy: float, size: float, color, lw: int) -> None:
    w, h = size, size * 0.44
    x0, y0 = cx - w / 2, cy - h / 2
    d.rounded_rectangle((x0, y0, x0 + w, y0 + h), radius=h * 0.16,
                        outline=color, width=lw)
    fr = h * 0.30
    for fx in (cx - w * 0.21, cx + w * 0.19):
        d.ellipse((fx - fr, cy - fr, fx + fr, cy + fr), outline=color,
                  width=lw)
        d.ellipse((fx - fr * 0.16, cy - fr * 0.16,
                   fx + fr * 0.16, cy + fr * 0.16), fill=color)
        for ang in (-55, 0, 55):
            a = math.radians(ang)
            d.line((fx + math.cos(a) * fr * 0.30, cy + math.sin(a) * fr * 0.30,
                    fx + math.cos(a) * fr * 0.86, cy + math.sin(a) * fr * 0.86),
                   fill=color, width=max(1, lw - 1))
    tab_w, tab_h = w * 0.30, h * 0.14
    d.rectangle((x0 + w * 0.14, y0 + h, x0 + w * 0.14 + tab_w,
                 y0 + h + tab_h), outline=color, width=lw)


def draw_ram_icon(d, cx: float, cy: float, size: float, color, lw: int) -> None:
    w, h = size, size * 0.34
    x0, y0 = cx - w / 2, cy - h / 2
    d.rounded_rectangle((x0, y0, x0 + w, y0 + h), radius=h * 0.18,
                        outline=color, width=lw)
    cw, ch = w * 0.15, h * 0.34
    for i in range(4):
        bx = x0 + w * 0.13 + i * w * 0.20
        d.rounded_rectangle((bx, y0 + h * 0.17, bx + cw, y0 + h * 0.17 + ch),
                            radius=2, outline=color, width=max(1, lw - 1))
    for i in range(9):
        px = x0 + w * 0.11 + i * w * 0.095
        d.line((px, y0 + h, px, y0 + h + h * 0.16), fill=color,
               width=max(1, lw - 1))


def fit_text(d: ImageDraw.ImageDraw, text: str, font, max_w: float) -> str:
    if d.textlength(text, font=font) <= max_w:
        return text
    while text and d.textlength(text + "…", font=font) > max_w:
        text = text[:-1]
    return text + "…"


def chip_color(name: str) -> tuple[int, int, int]:
    h = (sum(ord(c) for c in name) * 37 + 11) % 360
    r, g, b = colorsys.hsv_to_rgb(h / 360.0, 0.28, 0.97)
    return int(r * 255), int(g * 255), int(b * 255)


# ---------------------------------------------------------------- process icons
ICON_SIZE = 22
_ICON_CACHE: dict[str, Image.Image | None] = {}


class _SHFILEINFOW(ctypes.Structure):
    _fields_ = [
        ("hIcon", wintypes.HICON),
        ("iIcon", ctypes.c_int),
        ("dwAttributes", wintypes.DWORD),
        ("szDisplayName", wintypes.WCHAR * 260),
        ("szTypeName", wintypes.WCHAR * 80),
    ]


class _ICONINFO(ctypes.Structure):
    _fields_ = [
        ("fIcon", wintypes.BOOL),
        ("xHotspot", wintypes.DWORD),
        ("yHotspot", wintypes.DWORD),
        ("hbmMask", wintypes.HBITMAP),
        ("hbmColor", wintypes.HBITMAP),
    ]


class _BITMAP(ctypes.Structure):
    _fields_ = [
        ("bmType", wintypes.LONG),
        ("bmWidth", wintypes.LONG),
        ("bmHeight", wintypes.LONG),
        ("bmWidthBytes", wintypes.LONG),
        ("bmPlanes", wintypes.WORD),
        ("bmBitsPixel", wintypes.WORD),
        ("bmBits", ctypes.c_void_p),
    ]


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


_user32 = ctypes.windll.user32
_gdi32 = ctypes.windll.gdi32
_shell32 = ctypes.windll.shell32
_user32.GetDC.argtypes = [wintypes.HWND]
_user32.GetDC.restype = wintypes.HDC
_user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
_user32.DestroyIcon.argtypes = [wintypes.HICON]
_user32.GetIconInfo.argtypes = [wintypes.HICON, ctypes.POINTER(_ICONINFO)]
_user32.GetIconInfo.restype = wintypes.BOOL
_gdi32.GetObjectW.argtypes = [wintypes.HANDLE, ctypes.c_int,
                              ctypes.c_void_p]
_gdi32.GetObjectW.restype = ctypes.c_int
_gdi32.GetDIBits.argtypes = [wintypes.HDC, wintypes.HBITMAP, wintypes.UINT,
                             wintypes.UINT, ctypes.c_void_p,
                             ctypes.POINTER(_BITMAPINFOHEADER), wintypes.UINT]
_gdi32.GetDIBits.restype = ctypes.c_int
_gdi32.DeleteObject.argtypes = [wintypes.HANDLE]
_shell32.SHGetFileInfoW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD,
                                    ctypes.POINTER(_SHFILEINFOW),
                                    wintypes.UINT, wintypes.UINT]
_shell32.SHGetFileInfoW.restype = ctypes.c_size_t


def _icon_from_exe(path: str, size: int = ICON_SIZE) -> Image.Image | None:
    """从 exe 自身的资源里取 32x32 图标，失败返回 None。"""
    if not path:
        return None
    try:
        info = _SHFILEINFOW()
        res = _shell32.SHGetFileInfoW(
            path, 0, ctypes.byref(info), ctypes.sizeof(info), 0x100)  # ICON
        if not res or not info.hIcon:
            return None
        try:
            ii = _ICONINFO()
            if not _user32.GetIconInfo(info.hIcon, ctypes.byref(ii)):
                return None
            try:
                if not ii.hbmColor:
                    return None
                bmp = _BITMAP()
                _gdi32.GetObjectW(ii.hbmColor, ctypes.sizeof(bmp),
                                  ctypes.byref(bmp))
                w, h = int(bmp.bmWidth), int(bmp.bmHeight)
                if w <= 0 or h <= 0:
                    return None
                hdc = _user32.GetDC(None)
                if not hdc:
                    return None
                try:
                    bmi = _BITMAPINFOHEADER()
                    bmi.biSize = ctypes.sizeof(bmi)
                    bmi.biWidth = w
                    bmi.biHeight = -h
                    bmi.biPlanes = 1
                    bmi.biBitCount = 32
                    bmi.biCompression = 0                 # BI_RGB
                    buf = ctypes.create_string_buffer(w * h * 4)
                    if not _gdi32.GetDIBits(hdc, ii.hbmColor, 0, h, buf,
                                            ctypes.byref(bmi), 0):
                        return None
                    im = Image.frombuffer("RGBA", (w, h), bytes(buf),
                                          "raw", "BGRA", 0, 1)
                    if im.getchannel("A").getextrema()[1] == 0:
                        im.putalpha(255)
                    return im.resize((size, size), Image.LANCZOS)
                finally:
                    _user32.ReleaseDC(None, hdc)
            finally:
                if ii.hbmColor:
                    _gdi32.DeleteObject(ii.hbmColor)
                if ii.hbmMask:
                    _gdi32.DeleteObject(ii.hbmMask)
        finally:
            _user32.DestroyIcon(info.hIcon)
    except Exception:
        return None


def process_icon(exe: str, name: str) -> Image.Image | None:
    """优先用 icons/<进程名>.png，其次取 exe 自带图标，均失败返回 None。"""
    key = (exe or name).lower()
    if key in _ICON_CACHE:
        return _ICON_CACHE[key]
    icon = None
    if name:
        for suffix in (".png", ".ico"):
            path = ICON_DIR / f"{name}{suffix}"
            try:
                if path.is_file():
                    icon = Image.open(path).convert("RGBA").resize(
                        (ICON_SIZE, ICON_SIZE), Image.LANCZOS)
                    break
            except Exception:
                icon = None
    if icon is None and exe:
        icon = _icon_from_exe(exe)
    _ICON_CACHE[key] = icon
    return icon


def link_text(speed: float) -> str:
    if not speed:
        return ""
    if speed >= 1000:
        return f"{speed / 1000:.1f} Gbps"
    return f"{speed:.0f} Mbps"


# ---------------------------------------------------------------- primitives
def rrect(d: ImageDraw.ImageDraw, box, r: int, fill=None, outline=None, width=1):
    d.rounded_rectangle(box, radius=max(1, r), fill=fill, outline=outline, width=width)


def bar(d: ImageDraw.ImageDraw, x: int, y: int, w: int, h: int, pct: float,
        color, track=None, radius: int | None = None,
        min_px: int | None = None) -> None:
    pct = max(0.0, min(100.0, pct))
    r = h // 2 if radius is None else radius
    rrect(d, (x, y, x + w, y + h), r, fill=track or TRACK)
    fw = int(w * pct / 100.0)
    lo = h if min_px is None else min_px
    if fw >= 1:
        rrect(d, (x, y, x + max(fw, lo), y + h), r, fill=color)


def spark(d: ImageDraw.ImageDraw, x: int, y: int, w: int, h: int,
          series: list[tuple[list[float], tuple[int, int, int]]],
          top: float | None = None, bg=CARD, lw: int = 2) -> None:
    """无边框曲线 + 半透明填充，风格同参考图。"""
    if w <= 4 or h <= 4 or not series:
        return
    if top is None:
        vals = [v for pts, _ in series for v in pts[-90:]]
        if not vals:
            return
        top = max(vals + [1e-9])
    top = max(top, 1e-9)
    for pts, col in series:
        pts = pts[-90:]
        if len(pts) < 2:
            continue
        n = len(pts)
        poly = []
        for i, v in enumerate(pts):
            fx = x + w * i / (n - 1)
            fy = y + h - 2 - min(1.0, v / top) * (h - 4)
            poly.append((fx, fy))
        fill = blend(col, bg, 0.11)
        d.polygon(poly + [(x + w, y + h), (x, y + h)], fill=fill)
        d.line(poly, fill=col, width=lw, joint="curve")


# ------------------------------------------------------------------- render
class Dashboard:
    # -- 布局：根据分辨率重新安排组件位置 ------------------------------
    def _layout(self, w: int, h: int) -> dict:
        pad = max(10, int(round(h * 0.031)))
        gap = max(8, int(round(h * 0.027)))
        head = max(44, int(round(h * 0.14)))
        y0 = head + pad
        ch = max(120, h - y0 - pad)
        L = {"pad": pad, "gap": gap, "head": head}

        if w >= h * 2.6:
            # 超宽面板：左边指标 + 右边进程榜
            right_w = max(int(w * 0.28), min(int(round(w * 0.325)), int(w * 0.40)))
            left_w = w - pad * 2 - gap - right_w
            ra = int(round(ch * 0.55))
            rb = ch - ra - gap
            cw = (left_w - gap * 2) // 3
            L["cpu"] = (pad, y0, cw, ra)
            L["gpu"] = (pad + cw + gap, y0, cw, ra)
            L["mem"] = (pad + (cw + gap) * 2, y0, cw, ra)
            dw = (left_w - gap) // 2
            L["disk"] = (pad, y0 + ra + gap, dw, rb)
            L["net"] = (pad + dw + gap, y0 + ra + gap,
                        left_w - dw - gap, rb)
            lh = (ch - gap) // 2
            L["top_cpu"] = (w - pad - right_w, y0, right_w, lh)
            L["top_mem"] = (w - pad - right_w, y0 + lh + gap,
                            right_w, ch - lh - gap)
        else:
            # 较方的屏幕：参考图那样三行堆叠
            r1 = int(round(ch * 0.42))
            r2 = int(round(ch * 0.26))
            r3 = ch - r1 - r2 - gap * 2
            cw = (w - pad * 2 - gap * 2) // 3
            L["cpu"] = (pad, y0, cw, r1)
            L["gpu"] = (pad + cw + gap, y0, cw, r1)
            L["mem"] = (pad + (cw + gap) * 2, y0, cw, r1)
            dw = (w - pad * 2 - gap) // 2
            L["disk"] = (pad, y0 + r1 + gap, dw, r2)
            L["net"] = (pad + dw + gap, y0 + r1 + gap,
                        w - pad * 2 - dw - gap, r2)
            y3 = y0 + r1 + r2 + gap * 2
            bw = (w - pad * 2 - gap) // 2
            L["top_cpu"] = (pad, y3, bw, r3)
            L["top_mem"] = (pad + bw + gap, y3, w - pad * 2 - bw - gap, r3)

        L["hk"] = max(0.7, min(1.1, L["cpu"][2] / 408.0))
        return L

    def render(self, snap: dict, size: tuple[int, int] | None = None) -> Image.Image:
        w, h = size or (BASE_W, BASE_H)
        if w >= h * 2.6:
            return self._render_wide(snap, (w, h))
        return self._render_classic(snap, (w, h))

    def _render_wide(self, snap: dict, size: tuple[int, int]) -> Image.Image:
        """仪表墙按 1920x440 设计，再等比缩放适配。"""
        img = Image.new("RGB", (BASE_W, BASE_H), BG)
        d = ImageDraw.Draw(img)
        self._wide_wall(d, snap, img)
        w, h = size
        if (w, h) == (BASE_W, BASE_H):
            return img
        s = min(w / BASE_W, h / BASE_H)
        nw, nh = max(1, int(round(BASE_W * s))), max(1, int(round(BASE_H * s)))
        out = img.resize((nw, nh), Image.LANCZOS)
        if (nw, nh) == (w, h):
            return out
        canvas = Image.new("RGB", (w, h), BG)
        canvas.paste(out, ((w - nw) // 2, (h - nh) // 2))
        return canvas

    def _render_classic(self, snap: dict,
                        size: tuple[int, int]) -> Image.Image:
        w, h = size
        img = Image.new("RGB", (w, h), BG)
        d = ImageDraw.Draw(img)
        L = self._layout(w, h)
        self._header(d, snap, L, w)
        self._cpu(d, *L["cpu"], snap, L)
        self._gpu(d, *L["gpu"], snap, L)
        self._mem(d, *L["mem"], snap, L)
        self._disk(d, *L["disk"], snap, L)
        self._net(d, *L["net"], snap, L)
        self._top_list(d, *L["top_cpu"], snap, "cpu")
        self._top_list(d, *L["top_mem"], snap, "mem")
        return img

    # -- header ------------------------------------------------------
    def _header(self, d: ImageDraw.ImageDraw, s: dict, L: dict, w: int) -> None:
        head, pad = L["head"], L["pad"]
        cy = head // 2
        hs = max(0.7, min(1.8, head / 62.0))
        d.rectangle((0, 0, w, head - 1), fill=BG)
        d.line((0, head - 1, w, head - 1), fill=(214, 225, 239), width=1)

        now = datetime.now()
        clock = now.strftime("%H:%M")
        d.text((w // 2, cy), clock, font=NUM(max(22, int(round(44 * hs)))),
               fill=TEXT, anchor="mm")

        date_f = F(max(10, int(round(20 * hs))), bold=True)
        sub_f = F(max(8, int(round(14 * hs))))
        off = max(8, int(round(11 * hs)))
        d.text((pad, cy - off), now.strftime("%Y-%m-%d"), font=date_f,
               fill=TEXT, anchor="lm")
        host = s.get("sys", {}).get("host") or ""
        d.text((pad, cy + off), host, font=sub_f, fill=DIM, anchor="lm")

        weekday = f"{now.month}月{now.day}日 周{'一二三四五六日'[now.weekday()]}"
        d.text((w - pad, cy - off), weekday, font=date_f, fill=TEXT,
               anchor="rm")
        up = dd.uptime_str(s.get("sys", {}).get("uptime", 0))
        cores = s.get("cpu", {}).get("cores", 0)
        d.text((w - pad, cy + off), f"运行 {up}   ·   {cores} 线程",
               font=sub_f, fill=DIM, anchor="rm")

    # -- shared card bits -------------------------------------------
    def _shell(self, d, x, y, w, h) -> None:
        r = max(8, min(16, int(round(h * 0.06))))
        rrect(d, (x, y, x + w - 1, y + h - 1), r, fill=CARD, outline=EDGE)

    def _head(self, d, x, y, w, pad, k, title, color, right="") -> None:
        cy = y + int(round(22 * k))
        cx = x + pad
        r = max(2, int(round(5 * k)))
        d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=color)
        d.text((cx + int(round(15 * k)), cy), title,
               font=F(max(9, int(round(22 * k))), bold=True),
               fill=TEXT, anchor="lm")
        if right:
            d.text((x + w - pad, cy), right,
                   font=F(max(8, int(round(15 * k)))), fill=FAINT, anchor="rm")

    def _gauge(self, d, x, y, w, h, pct, color) -> None:
        r = max(2, w // 2)
        rrect(d, (x, y, x + w, y + h), r, fill=TRACK)
        fh = int(h * max(0.0, min(100.0, pct)) / 100.0)
        if fh > 2:
            fh = max(fh, w)
            rrect(d, (x, y + h - fh, x + w, y + h), r, fill=color)

    def _km(self, w, h) -> float:
        return max(0.55, min(1.3, min(w / 408.0, h / 200.0)))

    def _watermark(self, d, x, y, w, h, kind, accent, k, alpha=0.22) -> None:
        size = min(w * 0.46, h * 0.58)
        if size < 40:
            return
        cx = x + w * 0.57
        cy = y + h * 0.44
        color = blend(accent, CARD, alpha)
        lw = max(2, int(round(2.4 * k)))
        if kind == "cpu":
            draw_cpu_icon(d, cx, cy, size, color, lw)
        elif kind == "gpu":
            draw_gpu_icon(d, cx, cy, size, color, lw)
        else:
            draw_ram_icon(d, cx, cy, size, color, lw)

    # -- CPU ---------------------------------------------------------
    def _cpu(self, d, x, y, w, h, s, L) -> None:
        c = s.get("cpu", {})
        k = self._km(w, h)
        pad = int(round(18 * k))
        self._shell(d, x, y, w, h)
        self._watermark(d, x, y, w, h, "cpu", CYAN, k)

        hist = s.get("hist", {}).get("cpu", [])
        total = c.get("total", 0.0) or 0.0
        last_min = hist[-60:]          # 只统计最近一分钟
        peak = max(last_min) if last_min else total
        self._head(d, x, y, w, pad, k, "CPU", CYAN, f"峰值 {peak:.0f}%")

        nf = NUM(max(28, int(round(82 * k))))
        num = f"{total:.0f}"
        ny = y + int(round(76 * k))
        d.text((x + pad, ny), num, font=nf, fill=TEXT, anchor="lm")
        nw = d.textlength(num, font=nf)
        pf = F(max(11, int(round(28 * k))), bold=True)
        d.text((x + pad + nw + int(round(5 * k)), ny + int(round(8 * k))), "%",
               font=pf, fill=CYAN, anchor="lm")

        # 逐核小柱（2 行 x 8 列）
        per = (c.get("per") or [])[:16]
        bw = max(3, int(round(7 * k)))
        gap = max(1, int(round(3 * k)))
        bmax = max(10, int(round(34 * k)))
        step = bmax + max(3, int(round(8 * k)))
        bx0 = x + w - pad - 8 * bw - 7 * gap
        by0 = y + int(round(38 * k))
        for i, v in enumerate(per):
            col, row = i % 8, i // 8
            bx = bx0 + col * (bw + gap)
            bottom = by0 + (row + 1) * step - int(round(4 * k))
            rrect(d, (bx, bottom - bmax, bx + bw - 1, bottom),
                  max(1, bw // 2), fill=TRACK)
            fh = int(bmax * max(0.0, min(100.0, v)) / 100.0)
            if fh >= 2:
                rrect(d, (bx, bottom - fh, bx + bw - 1, bottom),
                      max(1, bw // 2), fill=color_for(v))

        freq = c.get("freq", 0) or 0
        d.text((x + pad, y + int(round(128 * k))),
               f"{freq / 1000:.2f} GHz" if freq else "—",
               font=F(max(9, int(round(20 * k)))), fill=DIM, anchor="lm")
        d.text((x + pad, y + int(round(148 * k))),
               f"逻辑处理器 {c.get('cores', 0)}",
               font=F(max(8, int(round(17 * k)))), fill=FAINT, anchor="lm")

        sy = y + int(round(156 * k))
        spark(d, x + pad, sy, w - pad * 2, max(16, h - (sy - y)
              - int(round(14 * k))), [(hist, CYAN)], top=100, bg=CARD)

    # -- GPU ---------------------------------------------------------
    def _gpu(self, d, x, y, w, h, s, L) -> None:
        g = s.get("gpu", {})
        k = self._km(w, h)
        pad = int(round(18 * k))
        self._shell(d, x, y, w, h)
        self._watermark(d, x, y, w, h, "gpu", VIOLET, k, alpha=0.18)

        ok = bool(g.get("ok"))
        hist = s.get("hist", {}).get("gpu", [])
        util = g.get("util", 0.0) or 0.0
        last_min = hist[-60:]          # 只统计最近一分钟
        peak = max(last_min) if last_min else util
        self._head(d, x, y, w, pad, k, "显卡", VIOLET,
                   f"峰值 {peak:.0f}%" if ok else "")

        gw = max(9, int(round(18 * k)))
        gh = max(24, int(round(78 * k)))
        gx = x + w - pad - gw
        gy = y + int(round(34 * k))

        if ok:
            nf = NUM(max(28, int(round(82 * k))))
            num = f"{util:.0f}"
            ny = y + int(round(76 * k))
            d.text((x + pad, ny), num, font=nf, fill=TEXT, anchor="lm")
            nw = d.textlength(num, font=nf)
            pf = F(max(11, int(round(28 * k))), bold=True)
            d.text((x + pad + nw + int(round(5 * k)), ny + int(round(8 * k))),
                   "%", font=pf, fill=VIOLET, anchor="lm")

            temp = g.get("temp", 0) or 0
            tc = RED if temp >= 75 else (AMBER if temp >= 65 else GREEN)
            tx = x + pad + nw + int(round(5 * k)) + d.textlength("%", font=pf)
            d.text((tx + int(round(16 * k)), ny + int(round(4 * k))),
                   f"{temp:.0f}°C", font=NUM(max(14, int(round(24 * k)))),
                   fill=tc, anchor="lm")

            self._gauge(d, gx, gy, gw, gh, util, VIOLET)

            name = (g.get("name") or "GPU").replace("NVIDIA GeForce ", "")
            name = name.replace("NVIDIA ", "")
            name_f = F(max(9, int(round(19 * k))))
            d.text((x + pad, y + int(round(128 * k))),
                   fit_text(d, name, name_f, w - pad * 2), font=name_f,
                   fill=DIM, anchor="lm")

            vu = (g.get("vram_used", 0) or 0) / 1024
            vt = (g.get("vram_total", 0) or 0) / 1024
            info = f"显存 {vu:.1f} / {vt:.0f} GB"
            power = g.get("power", 0) or 0
            if power:
                info += f"  ·  {power:.0f} W"
            d.text((x + pad, y + int(round(148 * k))), info,
                   font=F(max(8, int(round(16 * k)))), fill=FAINT, anchor="lm")

            sy = y + int(round(156 * k))
            spark(d, x + pad, sy, w - pad * 2,
                  max(16, h - (sy - y) - int(round(14 * k))),
                  [(hist, VIOLET)], top=100, bg=CARD)
        else:
            d.text((x + pad, y + int(round(74 * k))), "--",
                   font=NUM(max(26, int(round(76 * k)))), fill=FAINT,
                   anchor="lm")
            d.text((x + pad, y + int(round(126 * k))), "nvidia-smi 不可用",
                   font=F(max(9, int(round(17 * k)))), fill=FAINT, anchor="lm")
            self._gauge(d, gx, gy, gw, gh, 0, VIOLET)
            spark(d, x + pad, y + h - int(round(50 * k)), w - pad * 2,
                  int(round(34 * k)), [], bg=CARD)

    # -- 内存 --------------------------------------------------------
    def _mem(self, d, x, y, w, h, s, L) -> None:
        m = s.get("mem", {})
        k = self._km(w, h)
        pad = int(round(18 * k))
        self._shell(d, x, y, w, h)
        self._watermark(d, x, y, w, h, "ram", AMBER, k, alpha=0.12)

        pct = m.get("percent", 0.0) or 0.0
        hist = s.get("hist", {}).get("mem", [])
        last_min = hist[-60:]          # 只统计最近一分钟
        peak = max(last_min) if last_min else pct
        self._head(d, x, y, w, pad, k, "内存", AMBER, f"峰值 {peak:.0f}%")

        used = m.get("used", 0) / 2**30
        total = m.get("total", 0) / 2**30
        avail = m.get("avail", 0) / 2**30
        swap = m.get("swap_pct", 0.0) or 0.0

        main = f"{used:.1f} / {total:.1f} GB"
        mf = NUM(max(30, int(round(52 * k))))
        while mf.size > 26 and d.textlength(main, font=mf) > w - pad * 2:
            mf = NUM(mf.size - 2)
        d.text((x + pad, y + int(round(74 * k))), main, font=mf, fill=TEXT,
               anchor="lm")

        pf = F(max(11, int(round(27 * k))), bold=True)
        pct_txt = f"{pct:.0f}%"
        py = y + int(round(116 * k))
        d.text((x + pad, py), pct_txt, font=pf, fill=AMBER, anchor="lm")
        d.text((x + pad + d.textlength(pct_txt, font=pf) + int(round(10 * k)),
                py + int(round(2 * k))),
               f"已用  ·  可用 {avail:.1f} GB  ·  交换 {swap:.0f}%",
               font=F(max(8, int(round(16 * k)))), fill=FAINT, anchor="lm")

        sy = y + int(round(156 * k))
        spark(d, x + pad, sy, w - pad * 2, max(16, h - (sy - y)
              - int(round(14 * k))), [(hist, AMBER)], top=100, bg=CARD)

    # -- 磁盘 --------------------------------------------------------
    def _disk(self, d, x, y, w, h, s, L) -> None:
        dk = s.get("disk", {})
        k = max(0.55, min(1.25, min(w / 500.0, h / 150.0)))
        pad = int(round(16 * k))
        self._shell(d, x, y, w, h)

        vols = dk.get("volumes", [])
        meta = ""
        if vols:
            v0 = vols[0]
            free = (v0.get("total", 0) - v0.get("used", 0)) / 2**30
            meta = f"{v0.get('letter', '')} {free:.0f}G 可用"
        self._head(d, x, y, w, pad, k, "磁盘", PINK, meta)

        sy = y + int(round(47 * k))
        lf = F(max(8, int(round(16 * k))))
        vf = F(max(11, int(round(25 * k))))
        d.text((x + pad, sy), "读", font=lf, fill=FAINT, anchor="lm")
        d.text((x + pad + int(round(26 * k)), sy),
               dd.human_speed(dk.get("read", 0)), font=vf, fill=CYAN,
               anchor="lm")
        d.text((x + pad + int(round(176 * k)), sy), "写", font=lf,
               fill=FAINT, anchor="lm")
        d.text((x + pad + int(round(200 * k)), sy),
               dd.human_speed(dk.get("write", 0)), font=vf, fill=PINK,
               anchor="lm")

        vy = y + int(round(82 * k))
        step = max(16, int(round(25 * k)))
        bar_w = max(40, int(round(124 * k)))
        for i, v in enumerate(vols[:3]):
            yy = vy + i * step
            pct = v.get("pct", 0.0)
            d.text((x + pad, yy), v.get("letter", ""),
                   font=F(max(9, int(round(16 * k))), bold=True),
                   fill=TEXT, anchor="lm")
            bar(d, x + pad + int(round(26 * k)),
                yy - int(round(3 * k)), bar_w, max(4, int(round(8 * k))),
                pct, color_for(pct), radius=3, min_px=4)
            free_gb = (v.get("total", 0) - v.get("used", 0)) / 2**30
            d.text((x + pad + int(round(26 * k)) + bar_w + int(round(8 * k)),
                    yy), f"{free_gb:.0f}G 可用",
                   font=F(max(8, int(round(15 * k)))), fill=DIM,
                   anchor="lm")

        chart_w = max(60, int(round(150 * k)))
        sx = x + w - pad - chart_w
        sw = chart_w
        if sw > 24:
            hist = s.get("hist", {})
            dr = hist.get("disk_r", [])[-90:]
            dw = hist.get("disk_w", [])[-90:]
            top = max(dr + dw + [1.0]) if (dr or dw) else 1.0
            spark(d, sx, y + int(round(33 * k)), sw,
                  h - int(round(44 * k)), [(dr, CYAN), (dw, PINK)],
                  top=top, bg=CARD)

    # -- 网络 --------------------------------------------------------
    def _net(self, d, x, y, w, h, s, L) -> None:
        n = s.get("net", {})
        k = max(0.55, min(1.25, min(w / 500.0, h / 150.0)))
        pad = int(round(16 * k))
        self._shell(d, x, y, w, h)
        self._head(d, x, y, w, pad, k, "网络", BLUE,
                   link_text(n.get("link", 0)))
        chart_w = max(60, int(round(150 * k)))
        sx = x + w - pad - chart_w
        sw = chart_w

        sy = y + int(round(47 * k))
        lf = F(max(8, int(round(16 * k))))
        vf = F(max(11, int(round(25 * k))))
        d.text((x + pad, sy), "↓", font=F(max(11, int(round(22 * k))), bold=True),
               fill=CYAN, anchor="lm")
        d.text((x + pad + int(round(26 * k)), sy),
               dd.human_speed(n.get("rx", 0)), font=vf, fill=TEXT, anchor="lm")
        d.text((x + pad + int(round(176 * k)), sy), "↑",
               font=F(max(11, int(round(22 * k))), bold=True), fill=AMBER,
               anchor="lm")
        d.text((x + pad + int(round(200 * k)), sy),
               dd.human_speed(n.get("tx", 0)), font=vf, fill=TEXT, anchor="lm")

        d.text((x + pad, y + int(round(78 * k))),
               f"累计  ↓{dd.human(n.get('rx_total', 0))}   "
               f"↑{dd.human(n.get('tx_total', 0))}",
               font=F(max(8, int(round(16 * k)))), fill=DIM, anchor="lm")

        lan = s.get("sys", {}).get("lan", [])
        if lan:
            name, addr = lan[0]
            ipf = F(max(8, int(round(15 * k))))
            ipw = max(60, sx - (x + pad) - int(round(8 * k)))
            d.text((x + pad, y + int(round(103 * k))),
                   fit_text(d, f"{name}  {addr}", ipf, ipw),
                   font=ipf, fill=FAINT, anchor="lm")

        if sw > 24:
            hist = s.get("hist", {})
            rx = hist.get("net_rx", [])[-90:]
            tx = hist.get("net_tx", [])[-90:]
            top = max(rx + tx + [1.0]) if (rx or tx) else 1.0
            spark(d, sx, y + int(round(33 * k)), sw,
                  h - int(round(44 * k)), [(rx, CYAN), (tx, AMBER)],
                  top=top, bg=CARD)

    # -- 进程榜 ------------------------------------------------------
    def _top_list(self, d, x, y, w, h, s, kind) -> None:
        k = max(0.55, min(1.25, min(w / 620.0, h / 175.0)))
        pad = int(round(16 * k))
        self._shell(d, x, y, w, h)

        if kind == "cpu":
            title, color = "CPU 最高", CYAN
            rows = s.get("sys", {}).get("top_cpu_list", [])
            items = [(r[0], f"{r[1]:.1f}%") for r in rows]
        else:
            title, color = "内存最多", VIOLET
            rows = s.get("sys", {}).get("top_mem", [])
            items = [(r[0], f"{r[1] / 1024:.1f} GB" if r[1] >= 1024
                      else f"{r[1]:.0f} MB") for r in rows]
        self._head(d, x, y, w, pad, k, title, color)

        if not items:
            d.text((x + w // 2, y + h // 2 + int(round(4 * k))), "采样中…",
                   font=F(max(7, int(round(13 * k)))), fill=FAINT,
                   anchor="mm")
            return

        name_f = F(max(9, int(round(20 * k))))
        chip = max(14, int(round(26 * k)))
        ry = y + int(round(50 * k))
        step = max(18, int(round(32 * k)))
        max_rows = max(1, int((h - int(round(50 * k)) - int(round(12 * k)))
                              // step) + 1)
        for i, (name, val) in enumerate(items[:max_rows]):
            cy = ry + i * step
            cc = chip_color(name)
            rrect(d, (x + pad, cy - chip // 2, x + pad + chip - 1,
                      cy + chip // 2 - 1), max(3, int(round(7 * k))), fill=cc)
            d.text((x + pad + chip // 2, cy), (name[:1] or "?").upper(),
                   font=F(max(8, int(round(12.5 * k))), bold=True),
                   fill=(10, 14, 20), anchor="mm")
            nm_x = x + pad + chip + int(round(14 * k))
            nm_w = x + w - pad - int(round(100 * k)) - nm_x
            d.text((nm_x, cy), fit_text(d, name, name_f, nm_w), font=name_f,
                   fill=DIM, anchor="lm")
            d.text((x + w - pad, cy), val, font=name_f, fill=TEXT, anchor="rm")


    # ============================================================ 高密度布局
    def _wcard(self, d, x, y, w, h) -> None:
        rrect(d, (x, y, x + w - 1, y + h - 1), 13, fill=CARD, outline=EDGE)

    def _whead(self, d, x, y, w, title, color, right="", pad=12,
               size=17) -> None:
        cy = y + 16
        d.ellipse((x + pad, cy - 5, x + pad + 10, cy + 5), fill=color)
        d.text((x + pad + 17, cy), title, font=F(size, bold=True),
               fill=TEXT, anchor="lm")
        if right:
            rf = F(13)
            d.text((x + w - pad, cy),
                   fit_text(d, right, rf, max(40, w * 0.55)),
                   font=rf, fill=FAINT, anchor="rm")

    def _wmeta(self, d, x, y, text, color=DIM, size=14.5) -> None:
        d.text((x, y), text, font=F(size), fill=color, anchor="lm")

    def _wbig(self, d, x, y, value, unit, color, size=44,
              unit_size=None, gap=4) -> float:
        fn = NUM(size)
        d.text((x, y), value, font=fn, fill=TEXT, anchor="lm")
        ex = x + d.textlength(value, font=fn) + gap
        if unit:
            fu = F(unit_size or max(11, int(round(size * 0.34))), bold=True)
            d.text((ex, y + size * 0.16), unit, font=fu, fill=color,
                   anchor="lm")
            ex += d.textlength(unit, font=fu)
        return ex

    def _wbarline(self, d, x, y, w, label, pct, color, right,
                  label_w=46, size=12.5) -> None:
        lf = F(size)
        d.text((x, y), label, font=lf, fill=FAINT, anchor="lm")
        rf = F(size)
        rw = d.textlength(right, font=rf)
        bw = max(20, w - label_w - rw - 12)
        bar(d, x + label_w, y - 4, bw, 7, pct, color, radius=3, min_px=3)
        d.text((x + w, y), right, font=rf, fill=DIM, anchor="rm")

    def _wvol(self, d, x, y, letter, pct, text, bar_w=70) -> None:
        d.text((x, y), letter, font=F(13.5, bold=True), fill=TEXT,
               anchor="lm")
        bar(d, x + 17, y - 3, bar_w, 7, pct, color_for(pct), radius=3,
            min_px=3)
        d.text((x + 17 + bar_w + 8, y), text, font=F(13), fill=DIM,
               anchor="lm")

    def _wprocs(self, d, img, x, y, w, items, step=27, right_w=56,
                empty="采样中…") -> None:
        if not items:
            d.text((x + w / 2, y + 26), empty, font=F(14), fill=FAINT,
                   anchor="mm")
            return
        for i, item in enumerate(items):
            name, val = item[0], item[1]
            exe = item[2] if len(item) > 2 else ""
            cy = y + i * step
            icon = process_icon(exe, name)
            if icon is not None:
                rrect(d, (x, cy - 11, x + 22, cy + 11), 6,
                      fill=(244, 247, 251))
                img.paste(icon, (int(x), int(cy - 11)), icon)
            else:
                rrect(d, (x, cy - 11, x + 22, cy + 11), 6,
                      fill=(238, 243, 249))
                d.rounded_rectangle((x + 5, cy - 6, x + 17, cy + 6),
                                    radius=2, outline=(126, 143, 162),
                                    width=1)
                d.line((x + 5, cy - 2, x + 17, cy - 2),
                       fill=(126, 143, 162), width=1)
                d.ellipse((x + 7, cy - 5, x + 9, cy - 3),
                          fill=(126, 143, 162))
            nf = F(15)
            d.text((x + 31, cy),
                   fit_text(d, name, nf, max(20, w - 31 - right_w)),
                   font=nf, fill=DIM, anchor="lm")
            d.text((x + w, cy), val, font=F(16), fill=TEXT, anchor="rm")

    def _wcoregrid(self, d, x, y, w, h, vals) -> None:
        vals = (list(vals) + [0] * 16)[:16]
        cw = (w - 18) / 4
        ch = (h - 15) / 4
        f = F(12)
        for i, v in enumerate(vals):
            col, row = i % 4, i // 4
            cx = x + col * (cw + 6)
            cy = y + row * (ch + 5)
            d.text((cx, cy + 9), f"C{i}", font=f, fill=FAINT, anchor="lm")
            d.text((cx + cw, cy + 9), f"{v:.0f}%", font=F(13.5, bold=True),
                   fill=DIM, anchor="rm")
            bar(d, cx, cy + ch - 6, cw, 6, v, color_for(v), radius=2,
                min_px=2)

    @staticmethod
    def _peak(hist, key, fallback) -> float:
        last = hist.get(key, [])[-60:]
        return max(last) if last else fallback

    @staticmethod
    def _speed_pair(n: float) -> tuple[str, str]:
        for unit, scale in (("GB/s", 2 ** 30), ("MB/s", 2 ** 20),
                            ("KB/s", 2 ** 10)):
            if n >= scale:
                return f"{n / scale:.1f}", unit
        return f"{n:.0f}", "B/s"

    @staticmethod
    def _pps_text(n: float) -> str:
        return f"{n / 1000:.1f}k" if n >= 1000 else f"{n:.0f}"

    @staticmethod
    def _gpu_short(g) -> str:
        name = (g.get("name") or "GPU").replace("NVIDIA GeForce ", "")
        return name.replace("NVIDIA ", "")

    @staticmethod
    def _cpu_short(name: str) -> str:
        name = (name.replace("(R)", "").replace("(TM)", "")
                .replace("CPU ", "").strip())
        for suffix in (" 16-Core Processor", " 12-Core Processor",
                       " 8-Core Processor", " 6-Core Processor",
                       " 4-Core Processor", " 2-Core Processor",
                       " Processor"):
            name = name.replace(suffix, "")
        return name

    # -- 布局：仪表墙（七列） ----------------------------------------
    def _wide_wall(self, d, s, img) -> None:
        now = datetime.now()
        sy = s.get("sys", {})
        c = s.get("cpu", {})
        g = s.get("gpu", {})
        m = s.get("mem", {})
        dk = s.get("disk", {})
        n = s.get("net", {})
        hist = s.get("hist", {})
        vols = dk.get("volumes", [])
        lan = sy.get("lan", [])
        iface, ip = (lan[0] if lan else ("—", "—"))

        d.line((0, 47, 1919, 47), fill=(214, 225, 239), width=1)
        host = sy.get("host") or "SerialDeck"
        hf = F(16, bold=True)
        d.text((16, 24), host, font=hf, fill=TEXT, anchor="lm")
        mid = f"{sy.get('os') or '—'} · {self._cpu_short(c.get('model') or '—')}"
        d.text((16 + d.textlength(host, font=hf) + 12, 25),
               fit_text(d, mid, F(13), 640), font=F(13), fill=DIM,
               anchor="lm")
        d.text((960, 24), now.strftime("%H:%M"), font=NUM(42), fill=TEXT,
               anchor="mm")
        wd = "一二三四五六日"[now.weekday()]
        d.text((1904, 15),
               f"{now.month}月{now.day}日 周{wd} · 第 {now.isocalendar()[1]} 周",
               font=F(14.5, bold=True), fill=TEXT, anchor="rm")
        d.text((1904, 34),
               f"运行 {dd.uptime_str(sy.get('uptime', 0))} · {sy.get('res', '—')}",
               font=F(12.5), fill=DIM, anchor="rm")

        colw = (1900 - 60) / 7
        xs = [10 + i * (colw + 10) for i in range(7)]
        y1, y2, ch = 58, 249, 181

        # CPU 总览
        x = xs[0]
        total = c.get("total", 0) or 0
        peak = self._peak(hist, "cpu", total)
        self._wcard(d, x, y1, colw, ch)
        self._whead(d, x, y1, colw, "CPU", CYAN, f"峰值 {peak:.0f}%")
        self._wbig(d, x + 12, y1 + 56, f"{total:.0f}", "%", CYAN, 56)
        freq = c.get("freq", 0) or 0
        fmax = c.get("freq_max", 0) or 0
        line = (f"{freq / 1000:.2f} / {fmax / 1000:.2f} GHz · "
                f"{c.get('cores', 0)} 线程") if freq else \
               f"{c.get('cores', 0)} 线程"
        self._wmeta(d, x + 12, y1 + 100, line, DIM, 15)
        if "user" in c:
            self._wmeta(
                d, x + 12, y1 + 123,
                f"用户 {c.get('user', 0):.0f}% · 内核 {c.get('system', 0):.0f}%"
                f" · 空闲 {c.get('idle', 0):.0f}%", FAINT, 13.5)
        spark(d, x + 12, y1 + 136, colw - 24, ch - 148,
              [(hist.get("cpu", []), CYAN)], top=100, lw=3)

        # 逐核
        per = c.get("per") or []
        ti = max(range(len(per)), key=lambda i: per[i]) if per else 0
        tv = per[ti] if per else 0
        self._wcard(d, x, y2, colw, ch)
        self._whead(d, x, y2, colw, "逐核负载", CYAN,
                    f"最高 C{ti} {tv:.0f}%")
        self._wcoregrid(d, x + 12, y2 + 36, colw - 24, ch - 46, per)

        # 显卡总览
        x = xs[1]
        ok = bool(g.get("ok"))
        util = g.get("util", 0) or 0
        gpeak = self._peak(hist, "gpu", util) if ok else 0
        self._wcard(d, x, y1, colw, ch)
        self._whead(d, x, y1, colw, "显卡", VIOLET,
                    f"峰值 {gpeak:.0f}%" if ok else "")
        if ok:
            ex = self._wbig(d, x + 12, y1 + 56, f"{util:.0f}", "%",
                            VIOLET, 56)
            d.text((ex + 10, y1 + 60), f"{g.get('temp', 0):.0f}°C",
                   font=NUM(18), fill=AMBER, anchor="lm")
            vu = (g.get("vram_used", 0) or 0) / 1024
            vt = (g.get("vram_total", 0) or 0) / 1024
            vp = vu / vt * 100 if vt else 0
            self._wbarline(d, x + 12, y1 + 101, colw - 24, "显存", vp,
                           VIOLET, f"{vu:.1f}/{vt:.0f}G")
            pw = g.get("power", 0) or 0
            pl = g.get("power_limit", 0) or 0
            pp = pw / pl * 100 if pl else 0
            self._wbarline(d, x + 12, y1 + 123, colw - 24, "功耗", pp,
                           VIOLET, f"{pw:.0f}/{pl:.0f}W")
            spark(d, x + 12, y1 + 136, colw - 24, ch - 148,
                  [(hist.get("gpu", []), VIOLET)], top=100, lw=3)
        else:
            d.text((x + 12, y1 + 68), "--", font=NUM(52), fill=FAINT,
                   anchor="lm")
            self._wmeta(d, x + 12, y1 + 104, "nvidia-smi 不可用", FAINT, 15)
            self._wmeta(d, x + 12, y1 + 126, "安装 NVIDIA 驱动后自动显示",
                        FAINT, 13.5)
            spark(d, x + 12, y1 + 138, colw - 24, ch - 150, [], top=100)

        # 显卡详情
        self._wcard(d, x, y2, colw, ch)
        self._whead(d, x, y2, colw, "显卡详情", VIOLET,
                    self._gpu_short(g) if ok else "—")
        if ok:
            fan = g.get("fan", 0) or 0
            d.text((x + 12, y2 + 48), "风扇", font=F(13), fill=FAINT,
                   anchor="lm")
            bar(d, x + 50, y2 + 44, 110, 7, fan, VIOLET, radius=3,
                min_px=3)
            d.text((x + colw - 12, y2 + 48), f"{fan:.0f}%",
                   font=F(13), fill=DIM, anchor="rm")
            rows = [
                ("核心频率", f"{g.get('clock', 0):.0f} / "
                             f"{g.get('clock_max', 0):.0f} MHz"),
                ("显存频率", f"{g.get('mem_clock', 0):.0f} MHz"),
                ("功耗上限", f"{g.get('power_limit', 0):.0f} W"),
                ("驱动版本", str(g.get("driver") or "—")),
            ]
            yy = y2 + 70
            for key, val in rows:
                d.text((x + 12, yy), key, font=F(13.5), fill=FAINT,
                       anchor="lm")
                d.text((x + colw - 12, yy),
                       fit_text(d, val, F(13.5), colw - 104),
                       font=F(13.5), fill=DIM, anchor="rm")
                yy += 21
            d.text((x + 12, y2 + ch - 17), "核心负载正常 · 风扇自动调速",
                   font=F(12), fill=FAINT, anchor="lm")
        else:
            self._wmeta(d, x + 12, y2 + 70, "无 GPU 数据", FAINT, 14.5)

        # 内存
        x = xs[2]
        pct = m.get("percent", 0) or 0
        mpeak = self._peak(hist, "mem", pct)
        used = (m.get("used", 0) or 0) / 2 ** 30
        mtot = (m.get("total", 0) or 0) / 2 ** 30
        avail = (m.get("avail", 0) or 0) / 2 ** 30
        swap_gb = (m.get("swap_used", 0) or 0) / 2 ** 30
        self._wcard(d, x, y1, colw, ch)
        self._whead(d, x, y1, colw, "内存", AMBER, f"峰值 {mpeak:.0f}%")
        self._wbig(d, x + 12, y1 + 56, f"{used:.1f}",
                   f"/ {mtot:.1f} GB", AMBER, 48, 16)
        d.text((x + 12, y1 + 92), f"{pct:.0f}%", font=F(13, bold=True),
               fill=AMBER, anchor="lm")
        bar(d, x + 48, y1 + 88, colw - 108, 7, pct, AMBER, radius=3,
            min_px=3)
        d.text((x + colw - 12, y1 + 92), "已用", font=F(13),
               fill=FAINT, anchor="rm")
        self._wmeta(d, x + 12, y1 + 113,
                    f"可用 {avail:.1f} GB · 交换 {swap_gb:.1f} GB", DIM, 14)
        spark(d, x + 12, y1 + 126, colw - 24, ch - 138,
              [(hist.get("mem", []), AMBER)], top=100, lw=3)

        # 交换区
        self._wcard(d, x, y2, colw, ch)
        sp = m.get("swap_pct", 0) or 0
        st = (m.get("swap_total", 0) or 0) / 2 ** 30
        self._whead(d, x, y2, colw, "交换区", AMBER, f"{sp:.0f}%")
        self._wbig(d, x + 12, y2 + 52, f"{swap_gb:.1f}",
                   f"/ {st:.1f} GB", AMBER, 44, 15)
        d.text((x + 12, y2 + 88), "占用", font=F(13, bold=True),
               fill=AMBER, anchor="lm")
        bar(d, x + 48, y2 + 84, colw - 108, 7, sp, AMBER, radius=3,
            min_px=3)
        d.text((x + colw - 12, y2 + 88), f"{sp:.0f}%", font=F(13),
               fill=FAINT, anchor="rm")
        self._wmeta(d, x + 12, y2 + 112,
                    "内存压力低 · 无页面抖动" if sp < 40 else "交换区占用偏高",
                    FAINT, 13)
        spark(d, x + 12, y2 + 126, colw - 24, ch - 138,
              [(hist.get("mem", []), AMBER)], top=100, lw=3)

        # 磁盘
        x = xs[3]
        v0 = vols[0] if vols else {}
        free0 = ((v0.get("total", 0) - v0.get("used", 0)) / 2 ** 30
                 if v0 else 0)
        rd, wr = dk.get("read", 0) or 0, dk.get("write", 0) or 0
        dv, du = self._speed_pair(rd)
        self._wcard(d, x, y1, colw, ch)
        self._whead(d, x, y1, colw, "磁盘", PINK,
                    f"{v0.get('letter', 'C:')} {free0:.0f}G 可用")
        self._wbig(d, x + 12, y1 + 56, dv, du, PINK, 44, 15)
        self._wmeta(d, x + 12, y1 + 96,
                    f"读 {dd.human_speed(rd)} · 写 {dd.human_speed(wr)}",
                    DIM, 14)
        self._wmeta(d, x + 12, y1 + 118,
                    f"IOPS 读 {dk.get('read_iops', 0):.0f} · "
                    f"写 {dk.get('write_iops', 0):.0f}", FAINT, 13.5)
        spark(d, x + 12, y1 + 130, colw - 24, ch - 142,
              [(hist.get("disk_r", []), CYAN),
               (hist.get("disk_w", []), PINK)], bg=CARD, lw=3)

        # 分区
        self._wcard(d, x, y2, colw, ch)
        total_tb = sum(v.get("total", 0) for v in vols) / 2 ** 40
        free_gb = sum(v.get("total", 0) - v.get("used", 0)
                      for v in vols) / 2 ** 30
        self._whead(d, x, y2, colw, "分区", PINK,
                    f"{total_tb:.1f} TB" if vols else "")
        shown = vols[:3]
        yy = y2 + 48
        for v in shown:
            self._wvol(d, x + 12, yy, v.get("letter", ""),
                       v.get("pct", 0),
                       f"{v.get('used', 0) / 2 ** 30:.0f}/"
                       f"{v.get('total', 0) / 2 ** 30:.0f}G", 76)
            yy += 22
        self._wmeta(d, x + 12, y2 + 118,
                    f"总容量 {total_tb:.1f} TB · 可用 {free_gb:.0f} GB",
                    DIM, 13.5)
        if shown:
            vmax = max(shown, key=lambda v: v.get("pct", 0))
            self._wmeta(d, x + 12, y2 + 140,
                        f"占用最高 {vmax.get('letter', '')} "
                        f"{vmax.get('pct', 0):.0f}% · "
                        f"{vmax.get('label', '')}", FAINT, 13)
        spark(d, x + 12, y2 + 152, colw - 24, ch - 164,
              [(hist.get("disk_r", []), CYAN),
               (hist.get("disk_w", []), PINK)], bg=CARD, lw=3)

        # 网络
        x = xs[4]
        rx, tx = n.get("rx", 0) or 0, n.get("tx", 0) or 0
        nv, nu = self._speed_pair(rx)
        self._wcard(d, x, y1, colw, ch)
        self._whead(d, x, y1, colw, "网络", BLUE,
                    link_text(n.get("link", 0)))
        self._wbig(d, x + 12, y1 + 56, nv, nu, BLUE, 44, 15)
        self._wmeta(d, x + 12, y1 + 96,
                    f"↓ {dd.human_speed(rx)} · ↑ {dd.human_speed(tx)}",
                    DIM, 14)
        self._wmeta(d, x + 12, y1 + 118,
                    f"累计 ↓{dd.human(n.get('rx_total', 0))} · "
                    f"↑{dd.human(n.get('tx_total', 0))}", FAINT, 13.5)
        spark(d, x + 12, y1 + 130, colw - 24, ch - 142,
              [(hist.get("net_rx", []), CYAN),
               (hist.get("net_tx", []), AMBER)], bg=CARD, lw=3)

        # 链路详情
        self._wcard(d, x, y2, colw, ch)
        self._whead(d, x, y2, colw, "链路详情", BLUE,
                    fit_text(d, iface, F(12.5), 130))
        self._wmeta(d, x + 12, y2 + 46,
                    f"IP {ip} · MTU {n.get('mtu', 0) or '—'}", DIM, 14)
        self._wmeta(d, x + 12, y2 + 68,
                    f"包速率 ↓{self._pps_text(n.get('rx_pps', 0))}/s · "
                    f"↑{self._pps_text(n.get('tx_pps', 0))}/s", FAINT, 13.5)
        self._wmeta(d, x + 12, y2 + 90,
                    f"错误 {n.get('errors', 0)} · "
                    f"丢包 {n.get('drops', 0)}", FAINT, 13.5)
        self._wmeta(d, x + 12, y2 + 112,
                    f"链路速率 {link_text(n.get('link', 0)) or '—'} · "
                    f"{n.get('duplex') or '—'}", FAINT, 13.5)
        d.text((x + 12, y2 + 136), "状态", font=F(13), fill=FAINT,
               anchor="lm")
        d.text((x + 52, y2 + 136), "在线", font=F(13, bold=True),
               fill=GREEN, anchor="lm")
        spark(d, x + 12, y2 + 150, colw - 24, ch - 162,
              [(hist.get("net_rx", []), CYAN),
               (hist.get("net_tx", []), AMBER)], bg=CARD, lw=3)

        # 进程双榜
        x = xs[5]
        items = [(r[0], f"{r[1]:.1f}%", r[2] if len(r) > 2 else "")
                 for r in (sy.get("top_cpu_list") or [])[:5]]
        self._wcard(d, x, y1, colw, ch)
        self._whead(d, x, y1, colw, "CPU TOP", CYAN,
                    f"{sy.get('procs', 0)} 进程")
        self._wprocs(d, img, x + 12, y1 + 50, colw - 24, items, 27, 50)

        items = [(r[0],
                  f"{r[1] / 1024:.1f}G" if r[1] >= 1024 else f"{r[1]:.0f}M",
                  r[2] if len(r) > 2 else "")
                 for r in (sy.get("top_mem") or [])[:5]]
        threads = sy.get("threads", 0) or 0
        self._wcard(d, x, y2, colw, ch)
        self._whead(d, x, y2, colw, "内存 TOP", VIOLET,
                    f"{threads:,} 线程" if threads else "内存占用")
        self._wprocs(d, img, x + 12, y2 + 50, colw - 24, items, 27, 50)

        # GPU 双榜
        x = xs[6]
        gps = sy.get("gpu_procs") or []
        gpu_empty = ("GPU 空闲" if ok and not gps
                     else "无活跃占用" if ok else "无 GPU 数据")
        sm_items = [(p.get("name") or "?", f"{p.get('sm', 0):.0f}%",
                     p.get("exe") or "")
                    for p in sorted(gps, key=lambda r: r.get("sm", 0),
                                    reverse=True) if p.get("sm", 0) > 0][:5]
        self._wcard(d, x, y1, colw, ch)
        self._whead(d, x, y1, colw, "GPU TOP", GREEN,
                    f"{len(gps)} 进程" if gps else "")
        self._wprocs(d, img, x + 12, y1 + 50, colw - 24, sm_items, 27, 50,
                     empty=gpu_empty)

        vram_total = g.get("vram_total", 0) or 0
        vram_items = []
        for p in sorted(gps, key=lambda r: r.get("mem", 0), reverse=True):
            if p.get("mem", 0) <= 0:
                continue
            mb = p["mem"] / 100 * vram_total
            vram_items.append(
                (p.get("name") or "?",
                 f"{mb / 1024:.1f}G" if mb >= 1024 else f"{mb:.0f}M",
                 p.get("exe") or ""))
            if len(vram_items) >= 5:
                break
        self._wcard(d, x, y2, colw, ch)
        self._whead(d, x, y2, colw, "显存 TOP", VIOLET,
                    f"{vram_total / 1024:.0f} GB" if ok else "—")
        self._wprocs(d, img, x + 12, y2 + 50, colw - 24, vram_items, 27, 50,
                     empty=gpu_empty)

# -------------------------------------------------------------------- panel
def rotate_cw(img: Image.Image, deg: int) -> Image.Image:
    deg %= 360
    if deg == 0:
        return img
    return img.rotate(-deg, expand=True)


def send_frame(disp: D13Display, img: Image.Image, rotate: int, quality: int) -> float:
    from serialdeck_d13 import encode
    out = rotate_cw(img, rotate)
    if out.size != (440, 1920):
        out = out.resize((440, 1920), Image.LANCZOS)
    return disp.send_jpeg(encode(out, quality))


CALIB = """\
┌──────────────────────────────────────────┐
│  如果这段文字是正的，说明 --rotate = {n}   │
│  ↑ 左边缘应该是屏幕上方                    │
└──────────────────────────────────────────┘
"""


def make_calibration(n: int) -> Image.Image:
    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img)
    for i in range(0, W, 120):
        d.line((i, 0, i, H), fill=(223, 232, 244))
    d.rectangle((0, 0, W - 1, H - 1), outline=CYAN, width=3)
    d.text((60, 90), f"--rotate {n}", font=NUM(96), fill=CYAN)
    d.text((60, 220), "如果这行字是正着读的，就用这个数字", font=F(30, bold=True), fill=TEXT)
    d.text((60, 270), "顶部有 ▓ 标记 = 上方", font=F(24), fill=DIM)
    d.rectangle((60, 320, 660, 340), fill=AMBER)
    d.text((680, 320), "← 这条黄条在左边", font=F(22), fill=AMBER)
    d.text((W - 60, H - 40), "SERIALDECK CALIBRATION", font=F(18), fill=FAINT, anchor="rs")
    return img


def parse_size(text: str | None) -> tuple[int, int]:
    if not text:
        return W, H
    try:
        sw, sh = text.lower().replace("*", "x").split("x")
        return max(480, int(sw)), max(240, int(sh))
    except ValueError:
        raise argparse.ArgumentTypeError("size must look like 1920x440")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="SerialDeck dashboard")
    ap.add_argument("--rotate", type=int, default=270, choices=[0, 90, 180, 270],
                    help="clockwise rotation applied before sending (default 270 = 横装)")
    ap.add_argument("--fps", type=float, default=2.0)
    ap.add_argument("--quality", type=int, default=82)
    ap.add_argument("--port")
    ap.add_argument("--size", help="渲染分辨率，例如 1920x440 / 1280x800")
    ap.add_argument("--calibrate", action="store_true",
                    help="send 4 numbered test cards, then exit")
    ap.add_argument("--save", help="render one frame to this PNG and exit (no panel)")
    ap.add_argument("--seconds", type=float, default=0.0)
    args = ap.parse_args(argv)

    try:
        size = parse_size(args.size)
    except argparse.ArgumentTypeError as exc:
        print(exc, file=sys.stderr)
        return 1

    sampler = dd.Sampler().start()
    dash = Dashboard()

    if args.save:
        time.sleep(3.6)
        dash.render(sampler.get(), size).save(args.save)
        sampler.stop()
        print("wrote", args.save)
        return 0

    ports = find_ports()
    port = args.port or (ports[0].device if ports else None)
    if not port:
        print("no serial secondary display found", file=sys.stderr)
        sampler.stop()
        return 2
    try:
        disp = D13Display(port)
    except Exception as e:
        print(f"cannot open {port}: {e}", file=sys.stderr)
        sampler.stop()
        return 3

    try:
        if args.calibrate:
            for n in (0, 90, 180, 270):
                print(f"sending calibration frame --rotate {n} ...")
                send_frame(disp, make_calibration(n), n, 85)
                time.sleep(3.0)
            print("完成。看屏幕，选那个字是正的编号，然后：python serialdeck_dash.py --rotate N")
            return 0

        time.sleep(0.6)
        t0 = time.time()
        period = 1.0 / args.fps
        n = 0
        while True:
            if args.seconds and time.time() - t0 > args.seconds:
                break
            t = time.perf_counter()
            send_frame(disp, dash.render(sampler.get(), size), args.rotate,
                       args.quality)
            n += 1
            if (time.time() - t0) % 10 < period:
                print(f"\r{n} 帧  {n/(time.time()-t0):.1f} fps  "
                      f"{disp.bytes_sent/1e6:.1f} MB", end="", flush=True)
            time.sleep(max(0.0, period - (time.perf_counter() - t)))
    except KeyboardInterrupt:
        pass
    finally:
        sampler.stop()
        disp.close()
        print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
