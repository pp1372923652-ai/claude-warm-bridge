#!/usr/bin/env python3
"""Claude 暖风伴读（Windows 原生贴边版）— 零 WSLg 窗口病、零常驻、原生 DWM 精密磁吸。

架构特性：
1. 独立单实例轻量服务（默认 127.0.0.1:18769），二次启动瞬间把已有窗口拉到前台并退出。
2. Edge --app 独立窗口渲染真 Chromium Markdown 富文本，与控制中心共享暖风视觉基因。
3. Win32 原生引擎：
   - 精确锁定 WSLg Claude Desktop 窗口（RAIL_WINDOW + "...Claude (claude-cage)"）
   - 自动补偿 Win11 DWM 7px 隐形阴影边框，SWP_NOACTIVATE 绝不抢焦点、绝不干扰其他窗口
   - 跟随移动/缩放/最小化，手动拖离自动解吸附、拖近重磁吸
   - PrintWindow 原生采样 Claude 顶栏亮度，自动同步深浅色给伴读窗与笼内输入法
   - 仅当前台窗口是 Claude 时才响应 Ctrl+C 划段翻译，100% 物理屏蔽其他 Windows 软件剪贴板
   - Claude 退出或用户点 × 关窗后自动清理并归零退出
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import hashlib
import json
import os
import pathlib
import queue
import re
import secrets
import struct
import subprocess
import sys
import threading
import time
import urllib.request
import zlib
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

SCRIPTS_DIR = pathlib.Path(__file__).resolve().parent
BASE_DIR = SCRIPTS_DIR.parent
WORKSPACE_DIR = BASE_DIR / "workspace"
UPLOADS_DIR = WORKSPACE_DIR / "uploads"
ICON_FILE = SCRIPTS_DIR / "claude-center.ico"
READER_HTML = SCRIPTS_DIR / "ui" / "reader.html"
PROFILE_DIR = SCRIPTS_DIR / ".reader-profile"
STATE_FILE = SCRIPTS_DIR / ".reader_instance.json"
WSL_TRANSLATOR = "http://127.0.0.1:18765"
DEFAULT_PORT = 18769
MAX_UPLOAD_BYTES = 2 * 1024 * 1024 * 1024  # 单文件上限 2GB（1MB 流式写盘，不占内存）
UPLOAD_EXPIRE_SEC = 7 * 24 * 3600          # 仅自动清理 uploads/ 下超 7 天中转文件
NO_WIN = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
WIN_TITLE = "暖风伴读"


def has_cjk(text: str) -> bool:
    """判断文本是否包含中文汉字（纯英文/数字走 0ms 原样直通，不调用翻译模型）。"""
    return bool(re.search(r"[\u3400-\u4dbf\u4e00-\u9fff]", text or ""))


def sanitize_filename(raw_name: str) -> str:
    """安全清洗上传文件名，去除路径段与非法字符，保留可读中文与扩展名。"""
    base = os.path.basename(str(raw_name or "").replace("\\", "/")).strip()
    base = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", base).strip(". ")
    if not base or base in (".", ".."):
        base = f"file_{time.strftime('%H%M%S')}"
    if len(base) > 120:
        stem, ext = os.path.splitext(base)
        base = stem[: max(1, 120 - len(ext))] + ext
    return base


def unique_upload_path(filename: str) -> pathlib.Path:
    """在安全隔离区 workspace/uploads 下生成不覆盖旧文件的落盘路径，并顺手清理 7 天前旧中转文件。"""
    UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    now = time.time()
    try:
        for old in UPLOADS_DIR.iterdir():
            if old.is_file() and (now - old.stat().st_mtime) > UPLOAD_EXPIRE_SEC:
                old.unlink(missing_ok=True)
    except OSError:
        pass
    clean = sanitize_filename(filename)
    target = UPLOADS_DIR / clean
    if not target.exists():
        return target
    stem, ext = os.path.splitext(clean)
    for idx in range(1, 1000):
        cand = UPLOADS_DIR / f"{stem}_{idx}{ext}"
        if not cand.exists():
            return cand
    return UPLOADS_DIR / f"{stem}_{int(now)}{ext}"


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", zlib.crc32(chunk_type + data) & 0xFFFFFFFF)


def dib_to_png(dib: bytes) -> bytes | None:
    """纯标准库零依赖将 Windows CF_DIB / CF_DIBV5（24/32位）位图无损编码为标准 PNG。"""
    if not dib or len(dib) < 40:
        return None
    bi_size, width, height, _planes, bpp, comp = struct.unpack_from("<IiiHHI", dib, 0)
    if bi_size < 40 or width <= 0 or height == 0 or width > 12000 or abs(height) > 12000:
        return None
    if bpp not in (24, 32) or comp not in (0, 3):  # BI_RGB / BI_BITFIELDS
        return None
    clr_used = struct.unpack_from("<I", dib, 32)[0]
    offset = bi_size
    if comp == 3 and bi_size == 40:
        offset += 12
    elif clr_used:
        offset += clr_used * 4

    top_down = height < 0
    h = abs(height)
    stride = ((width * bpp + 31) // 32) * 4
    if offset + stride * h > len(dib):
        return None

    # 统一输出标准 24-bit RGB PNG（避免微信/Windows 32-bit DIB 中 Alpha 字节为 0 导致透明黑图）
    raw_rows = bytearray()
    row_range = range(h) if top_down else range(h - 1, -1, -1)
    step = 4 if bpp == 32 else 3
    for y in row_range:
        base = offset + y * stride
        raw_rows.append(0)  # PNG filter type None
        row = dib[base : base + width * step]
        out_row = bytearray(width * 3)
        out_row[0::3] = row[2::step]  # R
        out_row[1::3] = row[1::step]  # G
        out_row[2::3] = row[0::step]  # B
        raw_rows.extend(out_row)

    ihdr = struct.pack(">IIBBBBB", width, h, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes(raw_rows), level=1)
    return b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", idat) + _png_chunk(b"IEND", b"")


TOKEN = secrets.token_urlsafe(24)
SHUTDOWN_EVENT = threading.Event()
LAST_PING = time.monotonic()

# 共享给前端的窗口附加状态（吸附态、主题）
WIN_STATE_LOCK = threading.Lock()
WIN_STATE = {"snapped": True, "claude_found": False, "theme": "claude-dark"}
LOCAL_SUBS: set[queue.Queue] = set()


def broadcast_local(event: str, payload: dict) -> None:
    with WIN_STATE_LOCK:
        dead = []
        for q in LOCAL_SUBS:
            try:
                q.put_nowait((event, payload))
            except queue.Full:
                dead.append(q)
        for q in dead:
            LOCAL_SUBS.discard(q)


def wsl_json(path: str, method: str = "GET", body: dict | None = None, timeout: float = 3.0) -> dict | None:
    try:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            f"{WSL_TRANSLATOR}{path}",
            data=data,
            headers={"Content-Type": "application/json"},
            method=method,
        )
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:
        return None


# ==============================================================================
#  Windows 原生 Win32 窗口磁吸、深浅色采样与 Claude 专属剪贴板监听
# ==============================================================================
class Win32Bridge:
    DWMWA_EXTENDED_FRAME_BOUNDS = 9
    DWMWA_USE_IMMERSIVE_DARK_MODE = 20
    DWMWA_CAPTION_COLOR = 35
    DWMWA_TEXT_COLOR = 36
    SWP_NOSIZE = 0x0001
    SWP_NOMOVE = 0x0002
    SWP_NOZORDER = 0x0004
    SWP_NOACTIVATE = 0x0010
    SWP_FRAMECHANGED = 0x0020
    SW_SHOWNOACTIVATE = 4
    SW_RESTORE = 9
    SW_MINIMIZE = 6
    WM_CLOSE = 0x0010
    WM_SETICON = 0x0080
    IMAGE_ICON = 1
    LR_LOADFROMFILE = 0x0010
    LR_DEFAULTSIZE = 0x0040
    CF_DIB = 8
    CF_UNICODETEXT = 13
    CF_DIBV5 = 17
    SRCCOPY = 0x00CC0020
    PW_RENDERFULLCONTENT = 0x00000002

    def __init__(self) -> None:
        self.enabled = os.name == "nt"
        if not self.enabled:
            return
        self.u32 = ctypes.windll.user32
        self.dwm = ctypes.windll.dwmapi
        self.gdi = ctypes.windll.gdi32
        self.k32 = ctypes.windll.kernel32
        # 显式声明 64 位 Win32 剪贴板与内存句柄签名，避免 HGLOBAL 指针被默认 c_int 截断
        self.u32.RegisterClipboardFormatW.argtypes = [wt.LPCWSTR]
        self.u32.RegisterClipboardFormatW.restype = wt.UINT
        self.u32.IsClipboardFormatAvailable.argtypes = [wt.UINT]
        self.u32.IsClipboardFormatAvailable.restype = wt.BOOL
        self.u32.OpenClipboard.argtypes = [wt.HWND]
        self.u32.OpenClipboard.restype = wt.BOOL
        self.u32.CloseClipboard.argtypes = []
        self.u32.CloseClipboard.restype = wt.BOOL
        self.u32.GetClipboardData.argtypes = [wt.UINT]
        self.u32.GetClipboardData.restype = ctypes.c_void_p
        self.u32.EmptyClipboard.argtypes = []
        self.u32.EmptyClipboard.restype = wt.BOOL
        self.u32.SetClipboardData.argtypes = [wt.UINT, ctypes.c_void_p]
        self.u32.SetClipboardData.restype = ctypes.c_void_p
        self.u32.GetClipboardSequenceNumber.argtypes = []
        self.u32.GetClipboardSequenceNumber.restype = wt.DWORD
        self.u32.GetAsyncKeyState.argtypes = [ctypes.c_int]
        self.u32.GetAsyncKeyState.restype = ctypes.c_short
        self.k32.GlobalAlloc.argtypes = [wt.UINT, ctypes.c_size_t]
        self.k32.GlobalAlloc.restype = ctypes.c_void_p
        self.k32.GlobalFree.argtypes = [ctypes.c_void_p]
        self.k32.GlobalFree.restype = ctypes.c_void_p
        self.k32.GlobalSize.argtypes = [ctypes.c_void_p]
        self.k32.GlobalSize.restype = ctypes.c_size_t
        self.k32.GlobalLock.argtypes = [ctypes.c_void_p]
        self.k32.GlobalLock.restype = ctypes.c_void_p
        self.k32.GlobalUnlock.argtypes = [ctypes.c_void_p]
        self.k32.GlobalUnlock.restype = wt.BOOL
        self.fmt_mime_png = int(self.u32.RegisterClipboardFormatW("image/png"))
        self.fmt_win_png = int(self.u32.RegisterClipboardFormatW("PNG"))
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            try:
                self.u32.SetProcessDPIAware()
            except Exception:
                pass
        self._enum_cb_t = ctypes.WINFUNCTYPE(ctypes.c_bool, wt.HWND, wt.LPARAM)

        self.snapped = True
        self.force_dock = True
        self.prog_move_until = 0.0
        self.last_claude_rect: tuple[int, int, int, int] | None = None
        self.last_reader_rect: tuple[int, int, int, int] | None = None
        self.last_reader_hwnd = 0
        self.last_claude_hwnd = 0
        self.last_fg_hwnd = 0
        self.styled_reader_hwnd = 0
        self.styled_theme = ""
        self._hicon_sm = 0
        self._hicon_lg = 0
        self.was_claude_iconic = False
        self.saw_claude = False
        self.saw_reader = False
        self.reader_gone_ticks = 0
        self.claude_gone_ticks = 0
        self.last_theme_check = 0.0
        self.last_theme = ""
        self.last_clip_seq = int(self.u32.GetClipboardSequenceNumber())
        self.last_clip_text = ""
        self.last_clip_ts = 0.0
        self.clip_img_pending = False
        self.clip_img_seen_at = 0.0
        self.last_clip_img_hash = ""
        self.ignore_clip_until = 0.0

    def _window_text(self, hwnd: int) -> str:
        ln = self.u32.GetWindowTextLengthW(hwnd)
        if ln <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(ln + 1)
        self.u32.GetWindowTextW(hwnd, buf, ln + 1)
        return buf.value

    def _class_name(self, hwnd: int) -> str:
        buf = ctypes.create_unicode_buffer(128)
        self.u32.GetClassNameW(hwnd, buf, 128)
        return buf.value

    def get_rects(self, hwnd: int) -> tuple[tuple[int, int, int, int], tuple[int, int, int, int]] | None:
        """返回 (win_rect, dwm_visible_rect)，精确补偿 Win11 隐形阴影边框。"""
        rw, rd = wt.RECT(), wt.RECT()
        if not self.u32.GetWindowRect(hwnd, ctypes.byref(rw)):
            return None
        win_r = (rw.left, rw.top, rw.right, rw.bottom)
        hr = self.dwm.DwmGetWindowAttribute(hwnd, self.DWMWA_EXTENDED_FRAME_BOUNDS, ctypes.byref(rd), ctypes.sizeof(rd))
        dwm_r = (rd.left, rd.top, rd.right, rd.bottom) if hr == 0 else win_r
        return win_r, dwm_r

    def get_work_area(self, hwnd: int) -> tuple[int, int, int, int]:
        class MONITORINFO(ctypes.Structure):
            _fields_ = [("cbSize", wt.DWORD), ("rcMonitor", wt.RECT), ("rcWork", wt.RECT), ("dwFlags", wt.DWORD)]

        hmon = self.u32.MonitorFromWindow(hwnd, 2)  # MONITOR_DEFAULTTONEAREST
        mi = MONITORINFO(cbSize=ctypes.sizeof(MONITORINFO))
        if hmon and self.u32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
            r = mi.rcWork
            return (r.left, r.top, r.right, r.bottom)
        return (0, 0, self.u32.GetSystemMetrics(0), self.u32.GetSystemMetrics(1) - 48)

    def find_windows(self) -> tuple[int, int]:
        """一次 EnumWindows 精确找出 (claude_hwnd, reader_hwnd)。"""
        if not self.enabled:
            return 0, 0
        found = [0, 0]

        def cb(hwnd, _lp):
            if not self.u32.IsWindowVisible(hwnd):
                return True
            cls = self._class_name(hwnd)
            if cls == "RAIL_WINDOW":
                title = self._window_text(hwnd)
                if title.endswith(" (claude-cage)") and "claude" in title.lower() and WIN_TITLE not in title:
                    if self.u32.IsIconic(hwnd):
                        found[0] = hwnd
                    elif rects := self.get_rects(hwnd):
                        _, dr = rects
                        if (dr[2] - dr[0]) >= 360 and (dr[3] - dr[1]) >= 260:
                            found[0] = hwnd
            elif cls == "Chrome_WidgetWin_1":
                title = self._window_text(hwnd)
                if title == WIN_TITLE or title.startswith(f"{WIN_TITLE} -"):
                    found[1] = hwnd
            return True

        self.u32.EnumWindows(self._enum_cb_t(cb), 0)
        return found[0], found[1]

    def calc_target_visible(self, claude_hwnd: int, cur_vis_w: int) -> tuple[int, int, int, int] | None:
        rects = self.get_rects(claude_hwnd)
        if not rects:
            return None
        _, (cl, ct, cr, cb) = rects
        wl, wt_, wr, wb = self.get_work_area(claude_hwnd)
        w = max(350, min(560, cur_vis_w if 350 <= cur_vis_w <= 560 else 412))
        h = max(460, min(wb - wt_ - 8, cb - ct))
        gap = 4
        if cr + gap + w <= wr - 2:
            x = cr + gap
        elif cl - gap - w >= wl + 2:
            x = cl - gap - w
        else:
            x = max(wl + 4, wr - w - 4)
        y = max(wt_ + 2, min(ct, wb - h - 2))
        return (x, y, x + w, y + h)

    def move_reader_to_visible(self, reader_hwnd: int, target_vis: tuple[int, int, int, int]) -> None:
        rects = self.get_rects(reader_hwnd)
        if not rects:
            return
        win_r, dwm_r = rects
        ml = dwm_r[0] - win_r[0]
        mt = dwm_r[1] - win_r[1]
        mr = win_r[2] - dwm_r[2]
        mb = win_r[3] - dwm_r[3]
        tx, ty, tr, tb = target_vis
        rx = tx - ml
        ry = ty - mt
        rw = (tr - tx) + ml + mr
        rh = (tb - ty) + mt + mb
        if (rx, ry, rx + rw, ry + rh) == win_r:
            return
        self.prog_move_until = time.monotonic() + 0.35
        self.u32.SetWindowPos(reader_hwnd, 0, int(rx), int(ry), int(rw), int(rh), self.SWP_NOZORDER | self.SWP_NOACTIVATE)

    def bring_reader_front(self) -> bool:
        if not self.enabled:
            return False
        ch, rh = self.find_windows()
        if not rh:
            return False
        if self.u32.IsIconic(rh):
            self.u32.ShowWindow(rh, self.SW_RESTORE)
        if ch and self.snapped:
            rects = self.get_rects(rh)
            cur_w = (rects[1][2] - rects[1][0]) if rects else 412
            if tv := self.calc_target_visible(ch, cur_w):
                self.move_reader_to_visible(rh, tv)
        self.u32.SetForegroundWindow(rh)
        return True

    def apply_native_chrome(self, reader_hwnd: int, theme: str) -> None:
        """为伴读窗换上专属暖风图标，并把 Win11 原生标题栏着色为与画布完全融合的一体色。"""
        if not self.enabled or not reader_hwnd:
            return
        t = theme if theme in ("claude-dark", "claude-light") else "claude-dark"
        if reader_hwnd == self.styled_reader_hwnd and t == self.styled_theme:
            return
        self.styled_reader_hwnd = reader_hwnd
        self.styled_theme = t
        try:
            # 1. Win11 原生沉浸深浅色 + 标题栏底色/字色融合 + SWP_FRAMECHANGED 强制立刻重绘
            dark = wt.BOOL(1 if t == "claude-dark" else 0)
            self.dwm.DwmSetWindowAttribute(reader_hwnd, self.DWMWA_USE_IMMERSIVE_DARK_MODE, ctypes.byref(dark), ctypes.sizeof(dark))
            cap_bgr = wt.DWORD(0x001A1B1C if t == "claude-dark" else 0x00F5F9FA)
            txt_bgr = wt.DWORD(0x00E9EFF2 if t == "claude-dark" else 0x001D1E1F)
            self.dwm.DwmSetWindowAttribute(reader_hwnd, self.DWMWA_CAPTION_COLOR, ctypes.byref(cap_bgr), ctypes.sizeof(cap_bgr))
            self.dwm.DwmSetWindowAttribute(reader_hwnd, self.DWMWA_TEXT_COLOR, ctypes.byref(txt_bgr), ctypes.sizeof(txt_bgr))
            self.u32.SetWindowPos(reader_hwnd, 0, 0, 0, 0, 0, self.SWP_NOMOVE | self.SWP_NOSIZE | self.SWP_NOZORDER | self.SWP_NOACTIVATE | self.SWP_FRAMECHANGED)
        except Exception:
            pass
        try:
            # 2. 用专属暖风 .ico 替换默认地球图标（左上角与任务栏同步）
            if ICON_FILE.exists():
                if not self._hicon_sm:
                    self.u32.LoadImageW.restype = ctypes.c_void_p
                    self._hicon_sm = self.u32.LoadImageW(0, str(ICON_FILE), self.IMAGE_ICON, 16, 16, self.LR_LOADFROMFILE)
                    self._hicon_lg = self.u32.LoadImageW(0, str(ICON_FILE), self.IMAGE_ICON, 32, 32, self.LR_LOADFROMFILE)
                if self._hicon_sm:
                    self.u32.SendMessageW(reader_hwnd, self.WM_SETICON, 0, self._hicon_sm)
                if self._hicon_lg:
                    self.u32.SendMessageW(reader_hwnd, self.WM_SETICON, 1, self._hicon_lg)
        except Exception:
            pass

    def focus_claude(self) -> bool:
        """文件安全中转完成后，自动把焦点温和交还给旁边的 Claude 窗口，用户直接 Ctrl+V 即可粘贴。"""
        if not self.enabled:
            return False
        ch, _ = self.find_windows()
        if not ch:
            return False
        if self.u32.IsIconic(ch):
            self.u32.ShowWindow(ch, self.SW_RESTORE)
        return bool(self.u32.SetForegroundWindow(ch))

    def request_snap(self) -> None:
        self.snapped = True
        self.force_dock = True
        with WIN_STATE_LOCK:
            WIN_STATE["snapped"] = True
        broadcast_local("win_state", {"snapped": True})

    def sample_claude_theme(self, claude_hwnd: int) -> str | None:
        """用 Win32 PrintWindow 原生读取 Claude 顶栏像素亮度，零闪屏、不依赖 X11。"""
        if not self.enabled or not claude_hwnd or self.u32.IsIconic(claude_hwnd):
            return None
        rects = self.get_rects(claude_hwnd)
        if not rects:
            return None
        wr, _ = rects
        w, h = wr[2] - wr[0], wr[3] - wr[1]
        if w < 300 or h < 200:
            return None

        class BITMAPINFOHEADER(ctypes.Structure):
            _fields_ = [
                ("biSize", wt.DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG),
                ("biPlanes", wt.WORD), ("biBitCount", wt.WORD), ("biCompression", wt.DWORD),
                ("biSizeImage", wt.DWORD), ("biXPelsPerMeter", wt.LONG), ("biYPelsPerMeter", wt.LONG),
                ("biClrUsed", wt.DWORD), ("biClrImportant", wt.DWORD),
            ]

        hdc_scr = self.u32.GetDC(0)
        hdc_mem = self.gdi.CreateCompatibleDC(hdc_scr)
        hbmp = self.gdi.CreateCompatibleBitmap(hdc_scr, w, min(h, 120))
        if not hbmp:
            self.gdi.DeleteDC(hdc_mem)
            self.u32.ReleaseDC(0, hdc_scr)
            return None
        old = self.gdi.SelectObject(hdc_mem, hbmp)
        try:
            sample_h = min(h, 120)
            ok = self.u32.PrintWindow(claude_hwnd, hdc_mem, self.PW_RENDERFULLCONTENT)
            bmi = BITMAPINFOHEADER(
                biSize=ctypes.sizeof(BITMAPINFOHEADER),
                biWidth=w,
                biHeight=-sample_h,
                biPlanes=1,
                biBitCount=32,
                biCompression=0,
            )
            buf = (ctypes.c_ubyte * (w * sample_h * 4))()

            def _avg_lum() -> float:
                if not self.gdi.GetDIBits(hdc_mem, hbmp, 0, sample_h, buf, ctypes.byref(bmi), 0):
                    return 0.0
                sx0 = max(20, min(w - 30, int(w * 0.48)))
                sy0 = min(sample_h - 16, 68)
                lum_sum = cnt = 0
                for yy in range(sy0, sy0 + 10):
                    row = yy * w * 4
                    for xx in range(sx0, sx0 + 10):
                        off = row + xx * 4
                        b, g, r = buf[off], buf[off + 1], buf[off + 2]
                        lum_sum += 0.299 * r + 0.587 * g + 0.114 * b
                        cnt += 1
                return (lum_sum / cnt) if cnt else 0.0

            avg = _avg_lum() if ok else 0.0
            # WSLg GPU 硬件加速窗口有时让 PrintWindow 返回全黑帧：当前台正是 Claude 时回退屏幕 DC 采样
            if avg < 2.0 and int(self.u32.GetForegroundWindow()) == claude_hwnd:
                if self.gdi.BitBlt(hdc_mem, 0, 0, w, sample_h, hdc_scr, wr[0], wr[1], self.SRCCOPY):
                    avg = _avg_lum()
            if avg < 2.0:
                return None
            return "claude-dark" if avg < 135.0 else "claude-light"
        except Exception:
            return None
        finally:
            self.gdi.SelectObject(hdc_mem, old)
            self.gdi.DeleteObject(hbmp)
            self.gdi.DeleteDC(hdc_mem)
            self.u32.ReleaseDC(0, hdc_scr)

    def _open_clipboard(self, retries: int = 5, delay: float = 0.025) -> bool:
        """带短重试打开 Windows 剪贴板，避免刚好撞上微信/系统写入锁导致丢图或读空。"""
        if not self.enabled:
            return False
        for idx in range(retries):
            if self.u32.OpenClipboard(0):
                return True
            if idx + 1 < retries:
                time.sleep(delay)
        return False

    def read_clipboard_text(self) -> str:
        if not self._open_clipboard(retries=3, delay=0.015):
            return ""
        try:
            h = self.u32.GetClipboardData(self.CF_UNICODETEXT)
            if not h:
                return ""
            ptr = self.k32.GlobalLock(h)
            if not ptr:
                return ""
            try:
                return ctypes.wstring_at(ptr)
            finally:
                self.k32.GlobalUnlock(h)
        except Exception:
            return ""
        finally:
            self.u32.CloseClipboard()

    def set_clipboard_text(self, text: str) -> bool:
        """安全写入 UTF-16LE 文本到 Windows 剪贴板（兼作直发兜底备份）。"""
        if not self.enabled or not text:
            return False
        data = text.encode("utf-16-le") + b"\x00\x00"
        if not self._open_clipboard(retries=5, delay=0.02):
            return False
        h = None
        try:
            self.u32.EmptyClipboard()
            h = self.k32.GlobalAlloc(0x0002, len(data))  # GMEM_MOVEABLE
            if not h:
                return False
            ptr = self.k32.GlobalLock(h)
            if not ptr:
                self.k32.GlobalFree(h)
                h = None
                return False
            try:
                ctypes.memmove(ptr, data, len(data))
            finally:
                self.k32.GlobalUnlock(h)
            if not self.u32.SetClipboardData(self.CF_UNICODETEXT, h):
                self.k32.GlobalFree(h)
                h = None
                return False
            h = None  # 所有权已移交系统
            return True
        except Exception:
            if h:
                self.k32.GlobalFree(h)
            return False
        finally:
            self.u32.CloseClipboard()

    def _wait_keys_released(self, max_wait: float = 0.16) -> None:
        """发送自动粘贴前短暂等待 Enter/Shift/Ctrl/Alt 松开，避免物理串键。"""
        vks = (0x0D, 0x10, 0x11, 0x12)  # VK_RETURN, VK_SHIFT, VK_CONTROL, VK_MENU
        deadline = time.monotonic() + max_wait
        while time.monotonic() < deadline:
            if not any(self.u32.GetAsyncKeyState(vk) & 0x8000 for vk in vks):
                return
            time.sleep(0.015)

    def _send_ctrl_v(self) -> bool:
        """用 Win32 原生 SendInput 向当前获焦的 Claude 窗口发送干净的 Ctrl+V。"""
        if not self.enabled:
            return False
        ULONG_PTR = ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_uint32

        class MOUSEINPUT(ctypes.Structure):
            _fields_ = [("dx", wt.LONG), ("dy", wt.LONG), ("mouseData", wt.DWORD), ("dwFlags", wt.DWORD), ("time", wt.DWORD), ("dwExtraInfo", ULONG_PTR)]

        class KEYBDINPUT(ctypes.Structure):
            _fields_ = [("wVk", wt.WORD), ("wScan", wt.WORD), ("dwFlags", wt.DWORD), ("time", wt.DWORD), ("dwExtraInfo", ULONG_PTR)]

        class HARDWAREINPUT(ctypes.Structure):
            _fields_ = [("uMsg", wt.DWORD), ("wParamL", wt.WORD), ("wParamH", wt.WORD)]

        class INPUT_U(ctypes.Union):
            _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]

        class INPUT(ctypes.Structure):
            _fields_ = [("type", wt.DWORD), ("u", INPUT_U)]

        INPUT_KEYBOARD = 1
        KEYEVENTF_KEYUP = 0x0002
        VK_CONTROL = 0x11
        VK_V = 0x56
        seq = (INPUT * 4)(
            INPUT(type=INPUT_KEYBOARD, u=INPUT_U(ki=KEYBDINPUT(wVk=VK_CONTROL, dwFlags=0))),
            INPUT(type=INPUT_KEYBOARD, u=INPUT_U(ki=KEYBDINPUT(wVk=VK_V, dwFlags=0))),
            INPUT(type=INPUT_KEYBOARD, u=INPUT_U(ki=KEYBDINPUT(wVk=VK_V, dwFlags=KEYEVENTF_KEYUP))),
            INPUT(type=INPUT_KEYBOARD, u=INPUT_U(ki=KEYBDINPUT(wVk=VK_CONTROL, dwFlags=KEYEVENTF_KEYUP))),
        )
        sent = int(self.u32.SendInput(4, ctypes.byref(seq), ctypes.sizeof(INPUT)))
        return sent == 4

    def _send_vk(self, vk: int) -> bool:
        """用 Win32 原生 SendInput 发送单次干净按键（如一步直发时的 VK_RETURN）。"""
        if not self.enabled:
            return False
        ULONG_PTR = ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_uint32

        class MOUSEINPUT(ctypes.Structure):
            _fields_ = [("dx", wt.LONG), ("dy", wt.LONG), ("mouseData", wt.DWORD), ("dwFlags", wt.DWORD), ("time", wt.DWORD), ("dwExtraInfo", ULONG_PTR)]

        class KEYBDINPUT(ctypes.Structure):
            _fields_ = [("wVk", wt.WORD), ("wScan", wt.WORD), ("dwFlags", wt.DWORD), ("time", wt.DWORD), ("dwExtraInfo", ULONG_PTR)]

        class HARDWAREINPUT(ctypes.Structure):
            _fields_ = [("uMsg", wt.DWORD), ("wParamL", wt.WORD), ("wParamH", wt.WORD)]

        class INPUT_U(ctypes.Union):
            _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]

        class INPUT(ctypes.Structure):
            _fields_ = [("type", wt.DWORD), ("u", INPUT_U)]

        seq = (INPUT * 2)(
            INPUT(type=1, u=INPUT_U(ki=KEYBDINPUT(wVk=vk, dwFlags=0))),
            INPUT(type=1, u=INPUT_U(ki=KEYBDINPUT(wVk=vk, dwFlags=0x0002))),
        )
        return int(self.u32.SendInput(2, ctypes.byref(seq), ctypes.sizeof(INPUT))) == 2

    def deliver_text_to_claude(self, text: str, auto_paste: bool = True, auto_submit: bool = False) -> dict:
        """将译好的地道美式英语经单源 Windows 剪贴板无损同步至 Claude 并自动填入（避免双端争抢触发 WSLg weston SIGABRT）。"""
        clean = str(text or "")
        if not clean:
            return {"staged": False, "focused": False, "pasted": False, "submitted": False}
        # 提前登记防划译回环，避免刚发出的译文被伴读窗误判为手动 Ctrl+C 划译
        now = time.monotonic()
        self.ignore_clip_until = now + 2.5
        self.last_clip_text = clean.strip()
        self.last_clip_ts = now

        # 关键防崩铁律（规避 WSLg weston xwayland/selection.c:610 SIGABRT）：
        # 纯文本仅单向写入 Windows CF_UNICODETEXT 由 WSLg 原生同步进 X11，严禁紧接着调 xclip 反向强抢 X11 所有权！
        win_ok = self.set_clipboard_text(clean)
        staged = win_ok
        if not win_ok:
            x11_res = wsl_json("/clipboard/stage-text", "POST", {"text": clean}, timeout=3.0)
            staged = bool(x11_res and x11_res.get("ok"))

        ch, _ = self.find_windows()
        focused = self.focus_claude()
        pasted = False
        submitted = False
        if staged and focused and auto_paste:
            self._wait_keys_released(0.18)
            # 留 95ms 让 WSLg RDP 桥接单向把纯文本同步就位且焦点稳落在 Claude 输入框
            time.sleep(0.095)
            pasted = self._send_ctrl_v()
            if pasted and auto_submit:
                # 留 115ms 让 Claude 输入框完成粘贴内容挂载，再二次确认前台确是 Claude 后才发送回车
                time.sleep(0.115)
                if ch and int(self.u32.GetForegroundWindow()) == ch:
                    submitted = self._send_vk(0x0D)  # VK_RETURN
        return {"staged": staged, "focused": focused, "pasted": pasted, "submitted": submitted}

    def has_clipboard_image(self) -> bool:
        """零数据读取检测 Windows 剪贴板当前是否包含截图/位图（兼容微信 Alt+A image/png 与 CF_DIB/V5）。"""
        if not self.enabled:
            return False
        for fmt in (self.fmt_mime_png, self.fmt_win_png, self.CF_DIBV5, self.CF_DIB):
            if fmt and self.u32.IsClipboardFormatAvailable(fmt):
                return True
        return False

    def _read_clip_bytes(self, fmt: int) -> bytes:
        h = self.u32.GetClipboardData(fmt)
        if not h:
            return b""
        sz = int(self.k32.GlobalSize(h))
        if sz <= 0 or sz > 64 * 1024 * 1024:
            return b""
        ptr = self.k32.GlobalLock(h)
        if not ptr:
            return b""
        try:
            return ctypes.string_at(ptr, sz)
        finally:
            self.k32.GlobalUnlock(h)

    def read_clipboard_image_png(self) -> bytes | None:
        """无损读取剪贴板截图为标准 PNG（微信 Alt+A 直取 image/png，其他软件自动由 CF_DIB/V5 无损编码）。"""
        if not self._open_clipboard(retries=6, delay=0.025):
            return None
        try:
            for fmt in (self.fmt_mime_png, self.fmt_win_png):
                if fmt and self.u32.IsClipboardFormatAvailable(fmt):
                    raw = self._read_clip_bytes(fmt)
                    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
                        return raw
            for fmt in (self.CF_DIBV5, self.CF_DIB):
                if self.u32.IsClipboardFormatAvailable(fmt):
                    dib = self._read_clip_bytes(fmt)
                    if png := dib_to_png(dib):
                        return png
            return None
        except Exception:
            return None
        finally:
            self.u32.CloseClipboard()

    def _sync_clipboard_image_to_cage(self) -> None:
        """在用户切回 Claude 窗口时，将刚截好的微信/系统截图秒级桥接进笼内 X11 剪贴板以便直接 Ctrl+V。"""
        png = self.read_clipboard_image_png()
        if not png:
            return
        digest = hashlib.sha1(png).hexdigest()[:12]
        if digest == self.last_clip_img_hash:
            return
        self.last_clip_img_hash = digest
        self.ignore_clip_until = time.monotonic() + 1.6
        dest = unique_upload_path(f"screenshot_{time.strftime('%H%M%S')}.png")
        try:
            dest.write_bytes(png)
        except OSError:
            return
        rel = f"uploads/{dest.name}"

        def _stage():
            res = wsl_json("/clipboard/stage-files", "POST", {"rel_paths": [rel], "mode": "files"}, timeout=4.0)
            if res and res.get("ok"):
                broadcast_local("clip_image_ready", {"name": dest.name})

        threading.Thread(target=_stage, daemon=True).start()

    def check_claude_clipboard(self, claude_hwnd: int) -> None:
        """双模式安全剪贴板协同：
        1. 微信 Alt+A / 系统截图直粘桥接：仅记录剪贴板有新图标记，等用户切回 Claude 前台时瞬间同步进笼内 X11；
        2. 英文划段翻译：物理白名单，仅当前台焦点正是 Claude Desktop 时才读取文本，绝不读其他软件文字。
        """
        if not self.enabled or not claude_hwnd:
            return
        now = time.monotonic()
        fg = int(self.u32.GetForegroundWindow())
        seq = int(self.u32.GetClipboardSequenceNumber())

        if seq != self.last_clip_seq:
            self.last_clip_seq = seq
            if now < self.ignore_clip_until:
                return
            if self.has_clipboard_image():
                self.clip_img_pending = True
                self.clip_img_seen_at = now
                if fg == claude_hwnd:
                    self.clip_img_pending = False
                    self._sync_clipboard_image_to_cage()
                return
            self.clip_img_pending = False
            if fg != claude_hwnd:
                self.last_clip_text = ""
                return
            txt = self.read_clipboard_text().strip()
            # 仅对 1.2 秒内 WSLg X11 剪贴板桥接的双重序号跳变防抖；用户隔一会再次复制同一段或清空后重复制均正常划译
            if len(txt) < 2 or (txt == self.last_clip_text and (now - self.last_clip_ts) < 1.2):
                return
            self.last_clip_text = txt
            self.last_clip_ts = now
            if re.match(r"^\s*https?://\S+\s*$", txt):
                return
            digest = hashlib.sha1(txt.encode("utf-8")).hexdigest()[:12]
            unique_key = f"clip#{digest}#{int(time.time() * 1000)}"
            threading.Thread(
                target=lambda: wsl_json(
                    "/reader/ingest",
                    "POST",
                    {
                        "msg_key": unique_key,
                        "seq": 0,
                        "seg": txt,
                        "sep": "\n\n",
                        "full_en": txt,
                        "final": True,
                        "source": "selection",
                        "ts": time.strftime("%H:%M"),
                    },
                    timeout=3.0,
                ),
                daemon=True,
            ).start()
            return

        # 刚在微信/桌面截完图、用户点回 Claude 准备按 Ctrl+V 时（3 分钟内新图）自动无缝桥接进笼内 X11
        if self.clip_img_pending and fg == claude_hwnd and now >= self.ignore_clip_until:
            self.clip_img_pending = False
            if (now - self.clip_img_seen_at) <= 180.0 and self.has_clipboard_image():
                self._sync_clipboard_image_to_cage()

    def close_reader_window(self) -> None:
        if not self.enabled:
            return
        _, rh = self.find_windows()
        if rh:
            self.u32.PostMessageW(rh, self.WM_CLOSE, 0, 0)

    def tick(self) -> None:
        if not self.enabled:
            return
        ch, rh = self.find_windows()
        self.last_claude_hwnd = ch
        self.last_reader_hwnd = rh
        now = time.monotonic()

        # 1. 伴读窗自身生命周期检测（用户点 × 关闭 -> 立刻干净退出）
        if rh:
            self.saw_reader = True
            self.reader_gone_ticks = 0
        elif self.saw_reader:
            self.reader_gone_ticks += 1
            if self.reader_gone_ticks >= 5:
                SHUTDOWN_EVENT.set()
                return

        # 2. Claude 生命周期联动（Claude 彻底退出 -> 自动清显存并关闭伴读窗）
        if ch:
            self.saw_claude = True
            self.claude_gone_ticks = 0
        elif self.saw_claude:
            self.claude_gone_ticks += 1
            if self.claude_gone_ticks >= 16:
                st = wsl_json("/health", timeout=1.5)
                if st is None or not st.get("claude_alive", False):
                    wsl_json("/unload", "POST", {}, timeout=2.0)
                    self.close_reader_window()
                    SHUTDOWN_EVENT.set()
                    return
                self.claude_gone_ticks = 0

        if not (ch and rh):
            return

        # 2.5 应用 Win11 原生一体标题栏着色与专属暖风图标
        with WIN_STATE_LOCK:
            cur_theme = WIN_STATE["theme"]
        self.apply_native_chrome(rh, cur_theme)

        # 3. 仅响应 Claude 前台复制的划段翻译
        self.check_claude_clipboard(ch)

        # 4. 最小化联动
        c_iconic = bool(self.u32.IsIconic(ch))
        r_iconic = bool(self.u32.IsIconic(rh))
        if c_iconic and not self.was_claude_iconic:
            self.was_claude_iconic = True
            if not r_iconic:
                self.u32.ShowWindow(rh, self.SW_MINIMIZE)
            return
        if not c_iconic and self.was_claude_iconic:
            self.was_claude_iconic = False
            if r_iconic:
                self.u32.ShowWindow(rh, self.SW_SHOWNOACTIVATE)
            self.force_dock = True

        if c_iconic or r_iconic:
            return

        # 5. DWM 精确磁吸 + 拖离自动解吸附 / 拖近重吸附
        c_rects = self.get_rects(ch)
        r_rects = self.get_rects(rh)
        if not (c_rects and r_rects):
            return
        c_vis = c_rects[1]
        r_vis = r_rects[1]
        r_w = r_vis[2] - r_vis[0]
        target = self.calc_target_visible(ch, r_w)
        if not target:
            return

        claude_moved = (c_vis != self.last_claude_rect)
        reader_moved = (self.last_reader_rect is not None and r_vis != self.last_reader_rect)
        fg = int(self.u32.GetForegroundWindow())
        dist = abs(r_vis[0] - target[0]) + abs(r_vis[1] - target[1])

        # 5.5 Z-Order 一体浮层联动：点 Claude 时伴读窗同步浮到紧贴 Claude 的同一层级（绝不抢焦点）
        if fg != self.last_fg_hwnd:
            prev_fg = self.last_fg_hwnd
            self.last_fg_hwnd = fg
            if self.snapped and fg == ch and prev_fg != rh:
                self.u32.SetWindowPos(rh, ch, 0, 0, 0, 0, self.SWP_NOMOVE | self.SWP_NOSIZE | self.SWP_NOACTIVATE)
            elif self.snapped and fg == rh and prev_fg != ch:
                self.u32.SetWindowPos(ch, rh, 0, 0, 0, 0, self.SWP_NOMOVE | self.SWP_NOSIZE | self.SWP_NOACTIVATE)

        if self.snapped:
            # 只有前台确实是伴读窗、伴读窗自己被拖走且 Claude 没动时，才解除吸附（绝不因拖动 Claude 误脱钩）
            if (fg == rh) and reader_moved and (not claude_moved) and now >= self.prog_move_until and dist > 68:
                self.snapped = False
                self.last_reader_rect = r_vis
                with WIN_STATE_LOCK:
                    WIN_STATE["snapped"] = False
                broadcast_local("win_state", {"snapped": False})
            elif self.force_dock or claude_moved or (now >= self.prog_move_until and dist > 6):
                self.force_dock = False
                self.last_claude_rect = c_vis
                self.move_reader_to_visible(rh, target)
                self.last_reader_rect = target
            else:
                self.last_reader_rect = r_vis
        else:
            self.last_claude_rect = c_vis
            self.last_reader_rect = r_vis
            if (fg == rh) and reader_moved and now >= self.prog_move_until and dist <= 40:
                self.snapped = True
                with WIN_STATE_LOCK:
                    WIN_STATE["snapped"] = True
                broadcast_local("win_state", {"snapped": True})
                self.move_reader_to_visible(rh, target)
                self.last_reader_rect = target

        # 6. 每 2.5 秒原生采样 Claude 顶栏深浅色并同步给翻译中心 & 输入法
        if now - self.last_theme_check >= 2.5:
            self.last_theme_check = now
            theme = self.sample_claude_theme(ch)
            if theme and theme != self.last_theme:
                self.last_theme = theme
                with WIN_STATE_LOCK:
                    WIN_STATE["theme"] = theme
                self.apply_native_chrome(rh, theme)
                threading.Thread(
                    target=lambda t=theme: wsl_json("/reader/theme", "POST", {"theme": t}, timeout=2.0),
                    daemon=True,
                ).start()


BRIDGE = Win32Bridge()
OVERLAY_REF = None


class WorkspaceWatcher:
    """轻量工作区产出物监听器：感知 Claude Code 新生成的文件并通知前端一键打开/定位。"""

    SKIP_DIRS = {"uploads", ".git", "node_modules", "__pycache__", ".venv", "venv"}
    SKIP_NAMES = {"README.txt", "desktop.ini", ".DS_Store"}
    SKIP_EXTS = {".tmp", ".part", ".crdownload", ".swp", ".lock"}

    def __init__(self, root: pathlib.Path) -> None:
        self.root = root
        self.known: dict[str, tuple[int, float]] = {}
        self.pending: dict[str, tuple[int, float, float]] = {}
        self.inited = False

    def _scan(self) -> dict[str, tuple[int, float]]:
        out: dict[str, tuple[int, float]] = {}
        if not self.root.exists():
            return out
        root_depth = len(self.root.parts)
        for dirpath, dirnames, filenames in os.walk(self.root):
            dp = pathlib.Path(dirpath)
            if len(dp.parts) - root_depth >= 3:
                dirnames[:] = []
            else:
                dirnames[:] = [d for d in dirnames if d not in self.SKIP_DIRS and not d.startswith(".")]
            for fn in filenames:
                if fn in self.SKIP_NAMES or fn.startswith(".") or pathlib.Path(fn).suffix.lower() in self.SKIP_EXTS:
                    continue
                fp = dp / fn
                try:
                    st = fp.stat()
                    if st.st_size > 0:
                        rel = fp.relative_to(self.root).as_posix()
                        out[rel] = (st.st_size, round(st.st_mtime, 1))
                except OSError:
                    continue
        return out

    def poll(self) -> list[tuple[str, str]]:
        cur = self._scan()
        if not self.inited:
            self.known = cur
            self.inited = True
            return []
        now = time.monotonic()
        ready: list[tuple[str, str]] = []
        for rel, sig in cur.items():
            if self.known.get(rel) == sig:
                continue
            prev = self.pending.get(rel)
            if prev is None or (prev[0], prev[1]) != sig:
                self.pending[rel] = (sig[0], sig[1], now)
            elif now - prev[2] >= 0.8:
                # 连续稳定超过 0.8 秒视为写入完成，推送成果通知
                self.known[rel] = sig
                self.pending.pop(rel, None)
                ready.append((rel, pathlib.Path(rel).name))
        # 同步清理已删除文件
        for gone in list(self.known):
            if gone not in cur:
                self.known.pop(gone, None)
        return ready


def resolve_workspace_file(rel_path: str) -> pathlib.Path | None:
    """严格白名单解析 workspace/ 内文件，防止越权打开任意路径。"""
    try:
        root = WORKSPACE_DIR.resolve()
        clean = str(rel_path or "").replace("\\", "/").lstrip("/")
        p = (root / clean).resolve()
        if p.is_file() and (p == root or root in p.parents):
            return p
    except Exception:
        pass
    return None


# ==============================================================================
#  轻量本机 HTTP/SSE 桥接服务（零跨域，服务 reader.html 与 SSE 流透明转发）
# ==============================================================================
class ReaderHttpHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_a): return

    def _auth(self) -> bool:
        q = parse_qs(urlparse(self.path).query).get("token", [""])[0]
        return secrets.compare_digest(q, TOKEN) or secrets.compare_digest(self.headers.get("X-Reader-Token", ""), TOKEN)

    def _json(self, data: dict, code: int = 200) -> None:
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length", "0"))
        return json.loads(self.rfile.read(n).decode("utf-8")) if n > 0 else {}

    def _sse(self, ev: str, payload: dict) -> None:
        self.wfile.write(f"event: {ev}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8"))
        self.wfile.flush()

    def do_GET(self):
        global LAST_PING
        LAST_PING = time.monotonic()
        p = urlparse(self.path)
        if p.path == "/":
            if not self._auth():
                return self.send_error(HTTPStatus.FORBIDDEN)
            st = wsl_json("/reader/state", timeout=1.2) or {}
            init_theme = st.get("theme") if st.get("theme") in ("claude-dark", "claude-light") else "claude-dark"
            with WIN_STATE_LOCK:
                WIN_STATE["theme"] = init_theme
            init_hex = "#1C1B1A" if init_theme == "claude-dark" else "#FAF9F5"
            raw = (
                READER_HTML.read_text("utf-8")
                .replace("__READER_TOKEN__", TOKEN)
                .replace('data-theme="claude-dark"', f'data-theme="{init_theme}"', 1)
                .replace('content="#1C1B1A"', f'content="{init_hex}"', 1)
                .encode("utf-8")
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return self.wfile.write(raw)

        if p.path == "/manifest.json":
            with WIN_STATE_LOCK:
                t = WIN_STATE["theme"]
            bg = "#1C1B1A" if t == "claude-dark" else "#FAF9F5"
            manifest = {
                "name": WIN_TITLE,
                "short_name": WIN_TITLE,
                "display": "standalone",
                "theme_color": bg,
                "background_color": bg,
            }
            return self._json(manifest)

        if not self._auth():
            return self._json({"error": "unauthorized"}, 403)

        if p.path == "/api/state":
            st = wsl_json("/reader/state", timeout=2.5) or {"ok": False, "items": [], "paused": False, "theme": "claude-dark"}
            with WIN_STATE_LOCK:
                st["snapped"] = WIN_STATE["snapped"]
            if OVERLAY_REF is not None:
                try:
                    st["overlay"] = OVERLAY_REF.status_dict()
                except Exception:
                    pass
            return self._json(st)

        if p.path == "/api/events":
            return self._proxy_sse()

        self.send_error(HTTPStatus.NOT_FOUND)

    def _proxy_sse(self) -> None:
        """双路合一 SSE 推流：合并 WSL 翻译事件流与 Windows 侧吸附状态事件。"""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()

        out_q: queue.Queue = queue.Queue(maxsize=256)
        stop = threading.Event()
        with WIN_STATE_LOCK:
            LOCAL_SUBS.add(out_q)
            snap_snapped = WIN_STATE["snapped"]

        def pump_wsl() -> None:
            while not stop.is_set() and not SHUTDOWN_EVENT.is_set():
                try:
                    req = urllib.request.Request(f"{WSL_TRANSLATOR}/reader/stream", headers={"Accept": "text/event-stream"})
                    with urllib.request.urlopen(req, timeout=30) as resp:
                        ev_name = "message"
                        for raw in resp:
                            if stop.is_set() or SHUTDOWN_EVENT.is_set():
                                break
                            ln = raw.decode("utf-8", "ignore").rstrip("\r\n")
                            if ln.startswith("event:"):
                                ev_name = ln[6:].strip()
                            elif ln.startswith("data:"):
                                try:
                                    data = json.loads(ln[5:].strip())
                                except Exception:
                                    continue
                                if ev_name == "init":
                                    with WIN_STATE_LOCK:
                                        data["snapped"] = WIN_STATE["snapped"]
                                        if data.get("theme") in ("claude-dark", "claude-light"):
                                            WIN_STATE["theme"] = data["theme"]
                                elif ev_name == "theme" and data.get("theme") in ("claude-dark", "claude-light"):
                                    with WIN_STATE_LOCK:
                                        WIN_STATE["theme"] = data["theme"]
                                try:
                                    out_q.put_nowait((ev_name, data))
                                except queue.Full:
                                    pass
                except Exception:
                    try:
                        out_q.put_nowait(("conn", {"connected": False}))
                    except queue.Full:
                        pass
                    stop.wait(1.2)

        threading.Thread(target=pump_wsl, daemon=True).start()
        try:
            self._sse("win_state", {"snapped": snap_snapped})
            while not SHUTDOWN_EVENT.is_set():
                try:
                    ev, data = out_q.get(timeout=12.0)
                    self._sse(ev, data)
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            stop.set()
            with WIN_STATE_LOCK:
                LOCAL_SUBS.discard(out_q)

    def do_POST(self):
        global LAST_PING
        LAST_PING = time.monotonic()
        if not self._auth():
            return self._json({"error": "unauthorized"}, 403)
        path = urlparse(self.path).path

        if path == "/api/focus":
            ok = BRIDGE.bring_reader_front()
            return self._json({"ok": ok})
        if path == "/api/snap":
            BRIDGE.request_snap()
            return self._json({"ok": True, "snapped": True})
        if path == "/api/pause":
            b = self._body()
            return self._json(wsl_json("/reader/pause", "POST", b) or {"ok": False})
        if path == "/api/clear":
            return self._json(wsl_json("/history/clear", "POST", {}) or {"ok": False})
        if path == "/api/restore":
            return self._json(wsl_json("/history/restore", "POST", {}) or {"ok": False})
        if path == "/api/theme":
            b = self._body()
            if b.get("theme") in ("claude-dark", "claude-light"):
                with WIN_STATE_LOCK:
                    WIN_STATE["theme"] = b["theme"]
            return self._json(wsl_json("/reader/theme", "POST", b) or {"ok": False})
        if path == "/api/upload-file":
            try:
                q = parse_qs(urlparse(self.path).query)
                raw_name = unquote(q.get("name", ["file"])[0])
                total = int(self.headers.get("Content-Length", "0"))
                if total < 0 or total > MAX_UPLOAD_BYTES:
                    return self._json({"ok": False, "error": "单个文件不能超过 2 GB"}, 413)
                dest = unique_upload_path(raw_name)
                rem = total
                with open(dest, "wb") as fp:
                    while rem > 0:
                        chunk = self.rfile.read(min(1048576, rem))
                        if not chunk:
                            break
                        fp.write(chunk)
                        rem -= len(chunk)
                rel = f"uploads/{dest.name}"
                return self._json({"ok": True, "rel_path": rel, "saved_name": dest.name, "size": dest.stat().st_size})
            except Exception as e:
                return self._json({"ok": False, "error": str(e)}, 500)
        if path == "/api/stage-uploads":
            try:
                b = self._body()
                rel_paths = [str(x) for x in (b.get("rel_paths") or []) if x]
                req_mode = str(b.get("mode", "auto"))
                if not rel_paths:
                    return self._json({"ok": False, "error": "没有可投递的文件"}, 400)
                BRIDGE.ignore_clip_until = time.monotonic() + 2.5
                res = wsl_json("/clipboard/stage-files", "POST", {"rel_paths": rel_paths, "mode": req_mode}, timeout=5.0)
                staged = bool(res and res.get("ok"))
                eff_mode = (res or {}).get("mode", "files")
                focused = False
                if staged and b.get("focus_claude", True):
                    # 留出 80ms 让笼内 X11 剪贴板完成注册，再把焦点交还给 Claude
                    time.sleep(0.08)
                    focused = BRIDGE.focus_claude()
                return self._json({
                    "ok": staged,
                    "staged": staged,
                    "mode": eff_mode,
                    "count": len(rel_paths),
                    "linux_paths": (res or {}).get("linux_paths", []),
                    "claude_focused": focused,
                    "error": "" if staged else ((res or {}).get("error") or "笼内剪贴板暂存失败（文件已存入安全工作目录，可在 Claude 点 + 选择）"),
                })
            except Exception as e:
                return self._json({"ok": False, "error": str(e)}, 500)
        if path == "/api/open-uploads":
            UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
            subprocess.Popen(["explorer.exe", str(UPLOADS_DIR)], creationflags=NO_WIN)
            return self._json({"ok": True})
        if path == "/api/open-output":
            b = self._body()
            p = resolve_workspace_file(str(b.get("rel_path", "")))
            if not p:
                return self._json({"ok": False, "error": "文件不存在"}, 404)
            try:
                os.startfile(str(p))
                return self._json({"ok": True})
            except Exception as e:
                return self._json({"ok": False, "error": str(e)}, 500)
        if path == "/api/reveal-output":
            b = self._body()
            p = resolve_workspace_file(str(b.get("rel_path", "")))
            if not p:
                return self._json({"ok": False, "error": "文件不存在"}, 404)
            subprocess.Popen(["explorer.exe", f"/select,{p}"], creationflags=NO_WIN)
            return self._json({"ok": True})
        if path == "/api/open-url":
            b = self._body()
            url = str(b.get("url", "")).strip()
            parsed = urlparse(url)
            if parsed.scheme not in ("http", "https") or not parsed.netloc or any(ord(c) < 32 for c in url):
                return self._json({"ok": False, "error": "仅支持打开 http/https 网页链接"}, 400)
            import webbrowser
            webbrowser.open(url)
            return self._json({"ok": True})
        if path == "/api/bye":
            self._json({"ok": True})
            try:
                if STATE_FILE.exists():
                    STATE_FILE.unlink()
            except OSError:
                pass
            BRIDGE.close_reader_window()
            threading.Timer(0.15, SHUTDOWN_EVENT.set).start()
            return
        self.send_error(HTTPStatus.NOT_FOUND)


def try_focus_existing() -> bool:
    """若已有伴读实例在运行，直接将其唤到前台贴边并返回 True（防双开）。"""
    if not STATE_FILE.exists():
        return False
    try:
        info = json.loads(STATE_FILE.read_text("utf-8"))
        port, tok = int(info["port"]), str(info["token"])
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/focus?token={tok}",
            data=b"{}",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=1.2) as r:
            res = json.loads(r.read().decode("utf-8"))
            return bool(res.get("ok"))
    except Exception:
        return False


def main() -> None:
    no_browser = "--no-browser" in sys.argv
    if not no_browser and try_focus_existing():
        return

    port_ov = next((int(a.split("=", 1)[1]) for a in sys.argv[1:] if a.startswith("--port=")), 0)
    try:
        server = ThreadingHTTPServer(("127.0.0.1", port_ov or DEFAULT_PORT), ReaderHttpHandler)
    except OSError:
        server = ThreadingHTTPServer(("127.0.0.1", 0), ReaderHttpHandler)

    port = server.server_address[1]
    url = f"http://127.0.0.1:{port}/?token={TOKEN}"
    try:
        STATE_FILE.write_text(json.dumps({"port": port, "token": TOKEN, "pid": os.getpid()}), encoding="utf-8")
    except OSError:
        pass

    if no_browser:
        print(f"READY_URL={url}", flush=True)
    else:
        edge = next(
            (p for p in (
                r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
                r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
            ) if os.path.exists(p)),
            None,
        )
        if edge:
            # 计算初始打开位置（尽量一出来就在 Claude 右侧，减少首帧跳动）
            init_pos = "--window-position=1441,65"
            init_sz = "--window-size=426,870"
            if BRIDGE.enabled:
                ch, _ = BRIDGE.find_windows()
                if ch and not BRIDGE.u32.IsIconic(ch) and (tv := BRIDGE.calc_target_visible(ch, 412)):
                    init_pos = f"--window-position={max(0, tv[0] - 7)},{max(0, tv[1])}"
                    init_sz = f"--window-size={(tv[2] - tv[0]) + 14},{(tv[3] - tv[1]) + 7}"
            subprocess.Popen(
                [
                    edge,
                    f"--app={url}",
                    init_pos,
                    init_sz,
                    f"--user-data-dir={PROFILE_DIR}",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--disable-background-timer-throttling",
                    "--disable-renderer-backgrounding",
                ],
                creationflags=NO_WIN,
            )
        else:
            import webbrowser
            webbrowser.open(url)

    def bridge_loop() -> None:
        t0 = time.monotonic()
        watcher = WorkspaceWatcher(WORKSPACE_DIR)
        last_watch = 0.0
        while not SHUTDOWN_EVENT.is_set():
            now = time.monotonic()
            if not no_browser:
                BRIDGE.tick()
                if not BRIDGE.saw_reader and now - t0 > 20 and now - LAST_PING > 18:
                    SHUTDOWN_EVENT.set()
                    break
            if now - last_watch >= 1.8:
                last_watch = now
                for rel, name in watcher.poll():
                    broadcast_local("workspace_output", {"rel_path": rel, "name": name})
            time.sleep(0.06)
        server.shutdown()

    global OVERLAY_REF
    overlay = None
    if not no_browser and BRIDGE.enabled:
        try:
            from claude_host_ime_overlay import HostImeOverlay

            def _cur_theme() -> str:
                with WIN_STATE_LOCK:
                    return str(WIN_STATE.get("theme", "claude-dark"))

            overlay = HostImeOverlay(
                BRIDGE,
                wsl_json,
                _cur_theme,
                on_notice_fn=lambda msg: broadcast_local("ime_notice", {"msg": msg}),
            )
            overlay.start()
            OVERLAY_REF = overlay
        except Exception:
            overlay = None
            OVERLAY_REF = None

    threading.Thread(target=bridge_loop, daemon=True).start()
    try:
        server.serve_forever()
    finally:
        if overlay is not None:
            overlay.stop()
        server.server_close()
        try:
            if STATE_FILE.exists():
                cur = json.loads(STATE_FILE.read_text("utf-8"))
                if int(cur.get("pid", 0)) == os.getpid():
                    STATE_FILE.unlink()
        except Exception:
            pass


if __name__ == "__main__":
    main()
