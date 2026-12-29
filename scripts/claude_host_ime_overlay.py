#!/usr/bin/env python3
"""Claude 原地无感 Windows 原生暖风输入条（Seamless Host-IME Overlay）。

第一性原理设计：
- 解决 WSLg Linux 窗口无法使用 Windows 宿主机商用神经网络输入法（微软拼音/微信/搜狗/Win+H 语音）的物理鸿沟；
- 仅在 Claude Desktop 处于前台时动态挂载切中热键（默认与控制中心 ime_prefs.json 同步，如 Ctrl+Space），
  切去微信/浏览器等任何其他 Windows 软件时毫秒级自动卸载热键，对其他软件 0 干扰；
- 使用 Windows 11 原生无边框圆角工具窗（WS_POPUP + WS_EX_TOOLWINDOW + DWM 圆角阴影）与 Msftedit (RICHEDIT50W)，
  0.5ms 极速原地浮现于 Claude 输入框正上方、自动开启中文态，打完 Enter 离线译成地道美式英语并自动隐身填入 Claude 输入框。
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import json
import os
import pathlib
import re
import threading
import time
from typing import Callable

SCRIPTS_DIR = pathlib.Path(__file__).resolve().parent
BASE_DIR = SCRIPTS_DIR.parent
PREFS_FILE = BASE_DIR / "config" / "ime_prefs.json"

# Win32 常量
WS_POPUP = 0x80000000
WS_VISIBLE = 0x10000000
WS_CHILD = 0x40000000
WS_CLIPCHILDREN = 0x02000000
WS_VSCROLL = 0x00200000
ES_MULTILINE = 0x0004
ES_AUTOVSCROLL = 0x0040
ES_WANTRETURN = 0x1000

WS_EX_TOPMOST = 0x00000008
WS_EX_TOOLWINDOW = 0x00000080

SW_HIDE = 0
SW_SHOW = 5
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
HWND_TOPMOST = ctypes.c_void_p(-1) if os.name == "nt" else -1

WM_DESTROY = 0x0002
WM_SIZE = 0x0005
WM_ACTIVATE = 0x0006
WM_SETFOCUS = 0x0007
WM_PAINT = 0x000F
WM_ERASEBKGND = 0x0014
WM_SETFONT = 0x0030
WM_NCHITTEST = 0x0084
WM_NCLBUTTONDBLCLK = 0x00A3
WM_LBUTTONDOWN = 0x0201
WM_EXITSIZEMOVE = 0x0232
WM_COMMAND = 0x0111
WM_TIMER = 0x0113
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_CHAR = 0x0102
WM_SYSKEYDOWN = 0x0104
WM_SYSKEYUP = 0x0105
WM_IME_STARTCOMPOSITION = 0x010D
WM_IME_ENDCOMPOSITION = 0x010E
WM_HOTKEY = 0x0312
WM_USER = 0x0400

HTCLIENT = 1
HTCAPTION = 2

WM_APP_SYNC_RESULT = WM_USER + 41
WM_APP_SHOW_TOGGLE = WM_USER + 42
WM_APP_QUIT = WM_USER + 43
WM_APP_WAKE_CHAR = WM_USER + 44
WM_APP_BOX_UPDATED = WM_USER + 45

WH_KEYBOARD_LL = 13
LLKHF_LOWER_IL_INJECTED = 0x00000002
LLKHF_INJECTED = 0x00000010
INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002
MAPVK_VK_TO_VSC = 0
MAGIC_REPLAY_TAG = 0x4357494D  # 'CWIM'，标记本模块重放按键防重入

WA_INACTIVE = 0

EN_CHANGE = 0x0300
EM_SETBKGNDCOLOR = WM_USER + 67
EM_SETCHARFORMAT = WM_USER + 68
EM_SETEVENTMASK = WM_USER + 69
EM_SETEDITSTYLE = WM_USER + 204
SES_USECTF = 0x00010000
SES_CTFALLOWEMBED = 0x00200000
SES_CTFALLOWSMARTTAG = 0x00400000
SES_CTFALLOWPROOFING = 0x00800000
EM_GETLINECOUNT = 0x00BA
EM_SETSEL = 0x00B1
ENM_CHANGE = 0x00000001
SCF_ALL = 0x0004
SCF_DEFAULT = 0x0000
CFM_COLOR = 0x40000000
CFM_FACE = 0x20000000
CFM_SIZE = 0x80000000
CFM_CHARSET = 0x08000000

VK_TAB = 0x09
VK_RETURN = 0x0D
VK_SHIFT = 0x10
VK_CONTROL = 0x11
VK_MENU = 0x12
VK_CAPITAL = 0x14
VK_ESCAPE = 0x1B
VK_SPACE = 0x20
VK_UP = 0x26
VK_V = 0x56
VK_LWIN = 0x5B
VK_RWIN = 0x5C
VK_OEM_1 = 0xBA  # ;

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_NOREPEAT = 0x4000

DWMWA_USE_IMMERSIVE_DARK_MODE = 20
DWMWA_WINDOW_CORNER_PREFERENCE = 33
DWMWA_BORDER_COLOR = 34
DWMWCP_ROUND = 2

GCS_COMPSTR = 0x0008
DT_LEFT = 0x0000
DT_RIGHT = 0x0002
DT_VCENTER = 0x0004
DT_SINGLELINE = 0x0020
DT_CENTER = 0x0001
TRANSPARENT = 1
PS_SOLID = 0
FW_NORMAL = 400
FW_SEMIBOLD = 600
CLEARTYPE_QUALITY = 5

HOTKEY_ID = 0x4357
TIMER_SYNC_ID = 101

PALETTES = {
    "claude-dark": {
        "bg": 0x232526,        # #262523 (BGR)
        "border": 0x49669A,    # 柔和暖陶暗金描边 #9A6649
        "fg": 0xE9EFF2,        # #F2EFE9
        "fg2": 0x9098A2,       # #A29890
        "accent": 0x5A7CDE,    # #DE7C5A
        "badge_bg": 0x333742,  # 柔暖徽章底
        "badge_fg": 0x6D8CE8,
        "pill_off_bg": 0x2E3033,
        "pill_off_fg": 0xA0A6AF,
    },
    "claude-light": {
        "bg": 0xF5F9FA,        # #FAF9F5 (BGR)
        "border": 0xB4C5DA,    # 柔和暖陶浅描边 #DAC5B4
        "fg": 0x1D1E1F,        # #1F1E1D
        "fg2": 0x6B747E,       # #7E746B
        "accent": 0x496BCC,    # #CC6B49
        "badge_bg": 0xE4ECF5,  # 柔和暖杏徽章底
        "badge_fg": 0x3E5EC0,
        "pill_off_bg": 0xE5EAEF,
        "pill_off_fg": 0x5F666E,
    },
}


def read_overlay_auto_submit() -> bool:
    """读取用户偏好的发送模式：True = 回车一步直发（默认），False = 回车只填入框不自动发送。"""
    try:
        if PREFS_FILE.exists():
            d = json.loads(PREFS_FILE.read_text("utf-8-sig"))
            if "overlay_auto_submit" in d:
                return bool(d["overlay_auto_submit"])
    except Exception:
        pass
    return True


def save_overlay_auto_submit(val: bool) -> None:
    try:
        PREFS_FILE.parent.mkdir(parents=True, exist_ok=True)
        d = json.loads(PREFS_FILE.read_text("utf-8-sig")) if PREFS_FILE.exists() else {}
        if not isinstance(d, dict):
            d = {}
        d["overlay_auto_submit"] = bool(val)
        PREFS_FILE.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def parse_hotkey_spec(spec: str) -> tuple[int, int]:
    """将 ime_prefs.json 中的热键名（如 Control+space / Alt+space / Control+semicolon）解析为 Win32 (mods, vk)。"""
    s = (spec or "Control+space").strip().lower()
    mods = MOD_NOREPEAT
    vk = VK_SPACE
    for part in [p.strip() for p in s.split("+") if p.strip()]:
        if part in ("control", "ctrl"):
            mods |= MOD_CONTROL
        elif part == "alt":
            mods |= MOD_ALT
        elif part == "shift":
            mods |= MOD_SHIFT
        elif part == "space":
            vk = VK_SPACE
        elif part in ("semicolon", ";"):
            vk = VK_OEM_1
        elif len(part) == 1 and "a" <= part <= "z":
            vk = ord(part.upper())
    if mods == MOD_NOREPEAT:
        mods |= MOD_CONTROL
    return mods, vk


def read_configured_hotkey() -> tuple[int, int]:
    try:
        if PREFS_FILE.exists():
            d = json.loads(PREFS_FILE.read_text("utf-8-sig"))
            return parse_hotkey_spec(str(d.get("hotkey", "Control+space")))
    except Exception:
        pass
    return parse_hotkey_spec("Control+space")


def has_cjk(text: str) -> bool:
    return bool(re.search(r"[\u3400-\u4dbf\u4e00-\u9fff]", text or ""))


def calc_overlay_rect(
    claude_vis_rect: tuple[int, int, int, int],
    work_area: tuple[int, int, int, int],
    dpi: int = 96,
    lines: int = 1,
    input_box: dict | None = None,
) -> tuple[int, int, int, int]:
    """根据 Claude 真实输入框实时坐标计算原地暖风输入条位置：新对话页贴正中、聊天页贴底部、编辑框随光标走。"""
    cl, ct, cr, cb = claude_vis_rect
    wl, wt_, wr, wb = work_area
    scale = max(1.0, dpi / 96.0)
    cw, ch = max(360, cr - cl), max(260, cb - ct)

    vis_lines = max(1, min(3, int(lines)))
    h = int((56 + vis_lines * 24) * scale)

    # 优先使用无障碍树实时回报的 Claude 真实输入框精确坐标（误差 0 像素）
    if input_box and int(input_box.get("w", 0)) >= 100 and int(input_box.get("win_w", 0)) >= 200:
        win_w = int(input_box["win_w"])
        win_h = int(input_box["win_h"])
        rel_x = int(input_box["rel_x"])
        rel_y = int(input_box["rel_y"])
        bw = int(input_box["w"])
        bh = int(input_box.get("h", 48))

        # 精确还原 WSLg 四周隐形阴影帧偏移（如 1262 vs 1198 -> 单边 32px）
        pad_x = max(0, (cw - win_w) // 2) if cw >= win_w else 0
        pad_y = max(0, (ch - win_h) // 2) if ch >= win_h else 0
        bx = cl + pad_x + rel_x
        by = ct + pad_y + rel_y

        w = int(max(360 * scale, min(680 * scale, bw)))
        w = min(w, max(320, wr - wl - 24))
        x = int(bx + (bw - w) / 2)
        x = max(wl + 10, min(x, wr - w - 10))

        # 紧贴真实输入框正上方 10px（若靠顶不够高则自动贴到正下方）
        gap = int(10 * scale)
        y = by - h - gap
        if y < wt_ + 12:
            y = by + bh + gap
        y = max(wt_ + 12, min(y, wb - h - 12))
        return x, y, w, h

    # 兜底（仅当采集器尚未同步输入框坐标时）：居中贴合聊天区
    w = int(max(360 * scale, min(620 * scale, cw * 0.56)))
    w = min(w, max(320, wr - wl - 24))
    center_x = cl + cw * (0.56 if cw >= int(860 * scale) else 0.50)
    x = int(center_x - w / 2)
    x = max(wl + 10, min(x, wr - w - 10))
    y = int(cb - h - 122 * scale)
    y = max(wt_ + 20, min(y, wb - h - 16))
    return x, y, w, h


def is_ime_or_shell_window(cls_name: str, title: str = "") -> bool:
    """识别系统输入法切换器、任务栏及第三方输入法（豆包/微信/搜狗等）候选窗，切输入法绝不误隐浮条。"""
    c = (cls_name or "").lower()
    t = (title or "").lower()
    shell_classes = (
        "shell_traywnd",
        "shell_inputswitchtoplevelwindow",
        "notifyiconoverflowwindow",
        "tasklistthumbnailwnd",
        "windows.ui.core.corewindow",
        "xamlexplorerhostislandwindow",
        "top-level window for",
        "msctfime ui",
        "ime",
    )
    if any(k in c for k in shell_classes):
        return True
    ime_hints = ("ime", "input", "candidate", "doubao", "wetype", "sogou", "baidu", "rime", "ifly", "ctfmon", "tip")
    return any(k in c or k in t for k in ime_hints)


def should_wake_on_key(
    msg: int,
    vk: int,
    flags: int,
    extra_info: int,
    *,
    chinese_mode: bool,
    visible: bool,
    busy: bool,
    waking: bool,
    muted: bool,
    fg_is_claude: bool,
    ctrl: bool,
    alt: bool,
    shift: bool,
    win: bool,
    caps_lock: bool,
) -> bool:
    """判断底层键盘事件是否应触发「中文连聊 · 首键 0 吞字无感瞬唤」或唤起途中极速连敲保序缓冲。"""
    if msg != WM_KEYDOWN:
        return False
    if (flags & (LLKHF_INJECTED | LLKHF_LOWER_IL_INJECTED)) or extra_info == MAGIC_REPLAY_TAG:
        return False
    if not chinese_mode or busy or muted:
        return False
    if ctrl or alt or shift or win or caps_lock:
        return False
    if waking:
        return (0x41 <= vk <= 0x5A) or vk == VK_SPACE
    if visible or not fg_is_claude:
        return False
    return 0x41 <= vk <= 0x5A


if os.name == "nt":
    LRESULT = ctypes.c_ssize_t
    WPARAM = ctypes.c_size_t
    LPARAM = ctypes.c_ssize_t
    UINT_PTR = ctypes.c_size_t
    DWORD_PTR = ctypes.c_size_t
    ULONG_PTR = ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_uint32

    WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wt.HWND, wt.UINT, WPARAM, LPARAM)
    SUBCLASSPROC = ctypes.WINFUNCTYPE(LRESULT, wt.HWND, wt.UINT, WPARAM, LPARAM, UINT_PTR, DWORD_PTR)
    HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, WPARAM, LPARAM)

    class KBDLLHOOKSTRUCT(ctypes.Structure):
        _fields_ = [
            ("vkCode", wt.DWORD),
            ("scanCode", wt.DWORD),
            ("flags", wt.DWORD),
            ("time", wt.DWORD),
            ("dwExtraInfo", ULONG_PTR),
        ]

    class MOUSEINPUT(ctypes.Structure):
        _fields_ = [
            ("dx", wt.LONG),
            ("dy", wt.LONG),
            ("mouseData", wt.DWORD),
            ("dwFlags", wt.DWORD),
            ("time", wt.DWORD),
            ("dwExtraInfo", ULONG_PTR),
        ]

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [
            ("wVk", wt.WORD),
            ("wScan", wt.WORD),
            ("dwFlags", wt.DWORD),
            ("time", wt.DWORD),
            ("dwExtraInfo", ULONG_PTR),
        ]

    class HARDWAREINPUT(ctypes.Structure):
        _fields_ = [
            ("uMsg", wt.DWORD),
            ("wParamL", wt.WORD),
            ("wParamH", wt.WORD),
        ]

    class INPUT_U(ctypes.Union):
        _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]

    class INPUT(ctypes.Structure):
        _fields_ = [("type", wt.DWORD), ("u", INPUT_U)]

    class WNDCLASSEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wt.UINT),
            ("style", wt.UINT),
            ("lpfnWndProc", WNDPROC),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", wt.HINSTANCE),
            ("hIcon", wt.HICON),
            ("hCursor", wt.HANDLE),
            ("hbrBackground", wt.HBRUSH),
            ("lpszMenuName", wt.LPCWSTR),
            ("lpszClassName", wt.LPCWSTR),
            ("hIconSm", wt.HICON),
        ]

    class PAINTSTRUCT(ctypes.Structure):
        _fields_ = [
            ("hdc", wt.HDC),
            ("fErase", wt.BOOL),
            ("rcPaint", wt.RECT),
            ("fRestore", wt.BOOL),
            ("fIncUpdate", wt.BOOL),
            ("rgbReserved", ctypes.c_byte * 32),
        ]

    class CHARFORMAT2W(ctypes.Structure):
        _fields_ = [
            ("cbSize", wt.UINT),
            ("dwMask", wt.DWORD),
            ("dwEffects", wt.DWORD),
            ("yHeight", wt.LONG),
            ("yOffset", wt.LONG),
            ("crTextColor", wt.COLORREF),
            ("bCharSet", ctypes.c_byte),
            ("bPitchAndFamily", ctypes.c_byte),
            ("szFaceName", wt.WCHAR * 32),
            ("wWeight", wt.WORD),
            ("sSpacing", ctypes.c_short),
            ("crBackColor", wt.COLORREF),
            ("lcid", wt.LCID),
            ("dwReserved", wt.DWORD),
            ("sStyle", ctypes.c_short),
            ("wKerning", wt.WORD),
            ("bUnderlineType", ctypes.c_byte),
            ("bAnimation", ctypes.c_byte),
            ("bRevAuthor", ctypes.c_byte),
            ("bUnderlineColor", ctypes.c_byte),
        ]


class HostImeOverlay:
    """跑在独立 Win32 消息循环线程内的原地无感 Windows 原生暖风输入条。"""

    def __init__(
        self,
        bridge,
        wsl_json_fn: Callable,
        get_theme_fn: Callable[[], str],
        on_notice_fn: Callable[[str], None] | None = None,
    ) -> None:
        self.enabled = os.name == "nt"
        self.bridge = bridge
        self.wsl_json = wsl_json_fn
        self.get_theme = get_theme_fn
        self.on_notice = on_notice_fn

        self.hwnd = 0
        self.owner_hwnd = 0
        self.edit_hwnd = 0
        self.thread: threading.Thread | None = None
        self.ready_ev = threading.Event()
        self.stop_ev = threading.Event()

        self.visible = False
        self.chinese_mode = True  # 默认开启中文连聊态：发完一句后直接敲拼音 0 吞字瞬唤
        self.user_dragged = False
        self.custom_offset: tuple[int, int] | None = None
        self.auto_submit = read_overlay_auto_submit()
        self.busy = False
        self._busy_phase = 0
        self.ime_composing = False
        self.preview_origin_zh = ""
        self.last_sent_zh = ""
        self.status_badge = "中→EN"
        self.status_hint = "Tab 预览 · Ctrl+Space 切英文 · Esc 收起"
        self.theme = "claude-dark"
        self.dpi = 96
        self.cur_lines = 1
        self.warmed = False
        self.last_claude_hwnd = 0
        self.cached_input_box: dict | None = None
        self.last_box_fetch = 0.0
        self._box_fetching = False
        self.last_cage_deact = 0.0
        self._mode_btn_rect = (0, 0, 0, 0)

        self.hotkey_registered = False
        self.hotkey_spec: tuple[int, int] = read_configured_hotkey()
        self.last_prefs_check = 0.0

        # 超轻 WH_KEYBOARD_LL 首键瞬唤与 0 吞字保序缓冲状态
        self._kb_hook = 0
        self._kb_proc_ref = None
        self._wake_lock = threading.Lock()
        self._wake_vks: list[int] = []
        self._swallowed_vks: set[int] = set()
        self._waking = False
        self._waking_deadline = 0.0
        self.hook_mute_until = 0.0

        self._pending_lock = threading.Lock()
        self._pending_action: tuple | None = None
        self._wndproc_ref = None
        self._subproc_ref = None
        self._hfont_badge = 0
        self._hfont_hint = 0
        self._hfont_edit = 0

    def status_dict(self) -> dict:
        return {
            "hwnd": int(self.hwnd),
            "kb_hook_ok": bool(self._kb_hook),
            "chinese_mode": bool(self.chinese_mode),
            "visible": bool(self.visible),
            "auto_submit": bool(self.auto_submit),
            "last_claude_hwnd": int(self.last_claude_hwnd),
        }

    def start(self) -> None:
        if not self.enabled or self.thread is not None:
            return
        self.thread = threading.Thread(target=self._run_loop, name="HostImeOverlay", daemon=True)
        self.thread.start()
        self.ready_ev.wait(timeout=3.0)

    def stop(self) -> None:
        if not self.enabled:
            return
        self.stop_ev.set()
        if self.hwnd:
            try:
                self.u32.PostMessageW(self.hwnd, WM_APP_QUIT, 0, 0)
            except Exception:
                pass

    def toggle_show(self) -> None:
        if self.enabled and self.hwnd:
            self.u32.PostMessageW(self.hwnd, WM_APP_SHOW_TOGGLE, 0, 0)

    def _init_winapi(self) -> None:
        self.u32 = ctypes.windll.user32
        self.gdi = ctypes.windll.gdi32
        self.dwm = ctypes.windll.dwmapi
        self.k32 = ctypes.windll.kernel32
        self.ole = ctypes.windll.ole32
        self.comctl = ctypes.windll.comctl32
        self.imm = ctypes.windll.imm32
        # 必须为线程初始化 STA OLE/COM，现代纯 TSF 输入法（如豆包输入法）才能挂载到 RICHEDIT50W！
        self.ole.OleInitialize.argtypes = [ctypes.c_void_p]
        self.ole.OleInitialize.restype = wt.LONG
        self.ole.OleUninitialize.argtypes = []
        self.ole.OleUninitialize.restype = None
        self.ole.OleInitialize(None)
        self.k32.LoadLibraryW("Msftedit.dll")

        self.u32.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, WPARAM, LPARAM]
        self.u32.DefWindowProcW.restype = LRESULT
        self.u32.CreateWindowExW.argtypes = [
            wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID,
        ]
        self.u32.CreateWindowExW.restype = wt.HWND
        self.u32.SendMessageW.argtypes = [wt.HWND, wt.UINT, WPARAM, LPARAM]
        self.u32.SendMessageW.restype = LRESULT
        self.u32.PostMessageW.argtypes = [wt.HWND, wt.UINT, WPARAM, LPARAM]
        self.u32.PostMessageW.restype = wt.BOOL
        self.u32.RegisterHotKey.argtypes = [wt.HWND, ctypes.c_int, wt.UINT, wt.UINT]
        self.u32.RegisterHotKey.restype = wt.BOOL
        self.u32.UnregisterHotKey.argtypes = [wt.HWND, ctypes.c_int]
        self.u32.UnregisterHotKey.restype = wt.BOOL
        self.u32.GetWindowTextLengthW.argtypes = [wt.HWND]
        self.u32.GetWindowTextLengthW.restype = ctypes.c_int
        self.u32.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
        self.u32.GetWindowTextW.restype = ctypes.c_int
        self.u32.SetWindowTextW.argtypes = [wt.HWND, wt.LPCWSTR]
        self.u32.SetWindowTextW.restype = wt.BOOL
        self.u32.GetAsyncKeyState.argtypes = [ctypes.c_int]
        self.u32.GetAsyncKeyState.restype = ctypes.c_short
        self.u32.GetKeyState.argtypes = [ctypes.c_int]
        self.u32.GetKeyState.restype = ctypes.c_short
        self.u32.MapVirtualKeyW.argtypes = [wt.UINT, wt.UINT]
        self.u32.MapVirtualKeyW.restype = wt.UINT
        self.u32.SendInput.argtypes = [wt.UINT, ctypes.c_void_p, ctypes.c_int]
        self.u32.SendInput.restype = wt.UINT
        self.u32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wt.HINSTANCE, wt.DWORD]
        self.u32.SetWindowsHookExW.restype = ctypes.c_void_p
        self.u32.UnhookWindowsHookEx.argtypes = [ctypes.c_void_p]
        self.u32.UnhookWindowsHookEx.restype = wt.BOOL
        self.u32.CallNextHookEx.argtypes = [ctypes.c_void_p, ctypes.c_int, WPARAM, LPARAM]
        self.u32.CallNextHookEx.restype = LRESULT
        self.u32.GetForegroundWindow.argtypes = []
        self.u32.GetForegroundWindow.restype = wt.HWND
        self.u32.SetForegroundWindow.argtypes = [wt.HWND]
        self.u32.SetForegroundWindow.restype = wt.BOOL
        self.u32.SetFocus.argtypes = [wt.HWND]
        self.u32.SetFocus.restype = wt.HWND
        self.u32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
        self.u32.GetWindowThreadProcessId.restype = wt.DWORD
        self.u32.AttachThreadInput.argtypes = [wt.DWORD, wt.DWORD, wt.BOOL]
        self.u32.AttachThreadInput.restype = wt.BOOL
        self.k32.GetCurrentThreadId.argtypes = []
        self.k32.GetCurrentThreadId.restype = wt.DWORD
        self.k32.GetModuleHandleW.argtypes = [wt.LPCWSTR]
        self.k32.GetModuleHandleW.restype = wt.HMODULE

        self.comctl.SetWindowSubclass.argtypes = [wt.HWND, SUBCLASSPROC, UINT_PTR, DWORD_PTR]
        self.comctl.SetWindowSubclass.restype = wt.BOOL
        self.comctl.DefSubclassProc.argtypes = [wt.HWND, wt.UINT, WPARAM, LPARAM]
        self.comctl.DefSubclassProc.restype = LRESULT

        self.imm.ImmGetContext.argtypes = [wt.HWND]
        self.imm.ImmGetContext.restype = wt.HANDLE
        self.imm.ImmReleaseContext.argtypes = [wt.HWND, wt.HANDLE]
        self.imm.ImmReleaseContext.restype = wt.BOOL
        self.imm.ImmSetOpenStatus.argtypes = [wt.HANDLE, wt.BOOL]
        self.imm.ImmSetOpenStatus.restype = wt.BOOL
        self.imm.ImmGetCompositionStringW.argtypes = [wt.HANDLE, wt.DWORD, ctypes.c_void_p, wt.DWORD]
        self.imm.ImmGetCompositionStringW.restype = wt.LONG

        self.u32.BeginPaint.argtypes = [wt.HWND, ctypes.POINTER(PAINTSTRUCT)]
        self.u32.BeginPaint.restype = wt.HDC
        self.u32.EndPaint.argtypes = [wt.HWND, ctypes.POINTER(PAINTSTRUCT)]
        self.u32.EndPaint.restype = wt.BOOL
        self.u32.GetClientRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
        self.u32.GetClientRect.restype = wt.BOOL
        self.u32.FillRect.argtypes = [wt.HDC, ctypes.POINTER(wt.RECT), wt.HBRUSH]
        self.u32.FillRect.restype = ctypes.c_int
        self.u32.DrawTextW.argtypes = [wt.HDC, wt.LPCWSTR, ctypes.c_int, ctypes.POINTER(wt.RECT), wt.UINT]
        self.u32.DrawTextW.restype = ctypes.c_int
        self.u32.InvalidateRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT), wt.BOOL]
        self.u32.InvalidateRect.restype = wt.BOOL
        self.u32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
        self.u32.ShowWindow.restype = wt.BOOL
        self.u32.MoveWindow.argtypes = [wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.BOOL]
        self.u32.MoveWindow.restype = wt.BOOL
        self.u32.SetWindowPos.argtypes = [wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.UINT]
        self.u32.SetWindowPos.restype = wt.BOOL
        self.u32.DestroyWindow.argtypes = [wt.HWND]
        self.u32.DestroyWindow.restype = wt.BOOL
        self.u32.SetTimer.argtypes = [wt.HWND, UINT_PTR, wt.UINT, ctypes.c_void_p]
        self.u32.SetTimer.restype = UINT_PTR
        self.u32.IsIconic.argtypes = [wt.HWND]
        self.u32.IsIconic.restype = wt.BOOL
        self.u32.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
        self.u32.GetWindowRect.restype = wt.BOOL
        self.u32.GetClassNameW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
        self.u32.GetClassNameW.restype = ctypes.c_int

        self.gdi.CreateFontW.restype = wt.HFONT
        self.gdi.CreateSolidBrush.argtypes = [wt.COLORREF]
        self.gdi.CreateSolidBrush.restype = wt.HBRUSH
        self.gdi.CreatePen.argtypes = [ctypes.c_int, ctypes.c_int, wt.COLORREF]
        self.gdi.CreatePen.restype = wt.HANDLE
        self.gdi.SelectObject.argtypes = [wt.HDC, wt.HANDLE]
        self.gdi.SelectObject.restype = wt.HANDLE
        self.gdi.DeleteObject.argtypes = [wt.HANDLE]
        self.gdi.DeleteObject.restype = wt.BOOL
        self.gdi.SetBkMode.argtypes = [wt.HDC, ctypes.c_int]
        self.gdi.SetBkMode.restype = ctypes.c_int
        self.gdi.SetTextColor.argtypes = [wt.HDC, wt.COLORREF]
        self.gdi.SetTextColor.restype = wt.COLORREF
        self.gdi.RoundRect.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int]
        self.gdi.RoundRect.restype = wt.BOOL

    def _run_loop(self) -> None:
        self._init_winapi()
        hinst = self.k32.GetModuleHandleW(None)
        cls_name = f"ClaudeWarmHostImeOverlay_{os.getpid()}"
        self._wndproc_ref = WNDPROC(self._wndproc)

        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.lpfnWndProc = self._wndproc_ref
        wc.hInstance = hinst
        wc.hCursor = self.u32.LoadCursorW(0, 32512)  # IDC_ARROW
        wc.lpszClassName = cls_name
        self.u32.RegisterClassExW(ctypes.byref(wc))

        # 先建一个隐藏的 ToolWindow 充当 Owner：让主输入条既 0 任务栏图标，又不带 WS_EX_TOOLWINDOW，
        # 彻底解除豆包/微信/搜狗等纯 TSF 第三方输入法拒绝挂载 ToolWindow 的限制！
        self.owner_hwnd = self.u32.CreateWindowExW(
            WS_EX_TOOLWINDOW,
            cls_name,
            "",
            WS_POPUP,
            0, 0, 0, 0,
            0, 0, hinst, None,
        )

        self.hwnd = self.u32.CreateWindowExW(
            WS_EX_TOPMOST,
            cls_name,
            "暖风直输",
            WS_POPUP | WS_CLIPCHILDREN,
            200, 200, 520, 82,
            self.owner_hwnd, 0, hinst, None,
        )
        if not self.hwnd:
            self.ready_ev.set()
            return

        # 启用 Win11 原生硬件圆角 + 阴影
        pref = wt.DWORD(DWMWCP_ROUND)
        self.dwm.DwmSetWindowAttribute(self.hwnd, DWMWA_WINDOW_CORNER_PREFERENCE, ctypes.byref(pref), ctypes.sizeof(pref))

        # 嵌入 Windows 官方原生 RICHEDIT50W 并显式开启 TSF (SES_USECTF)，100% 满血支持豆包/微软/微信/搜狗/语音
        self.edit_hwnd = self.u32.CreateWindowExW(
            0,
            "RICHEDIT50W",
            "",
            WS_CHILD | WS_VISIBLE | ES_MULTILINE | ES_AUTOVSCROLL | ES_WANTRETURN,
            14, 34, 492, 34,
            self.hwnd, 1001, hinst, None,
        )
        tsf_flags = SES_USECTF | SES_CTFALLOWPROOFING | SES_CTFALLOWSMARTTAG | SES_CTFALLOWEMBED
        self.u32.SendMessageW(self.edit_hwnd, EM_SETEDITSTYLE, tsf_flags, tsf_flags)
        self.u32.SendMessageW(self.edit_hwnd, EM_SETEVENTMASK, 0, ENM_CHANGE)

        self._subproc_ref = SUBCLASSPROC(self._edit_subclass)
        self.comctl.SetWindowSubclass(self.edit_hwnd, self._subproc_ref, 1, 0)

        self._refresh_dpi_and_fonts()
        self._apply_theme(self.get_theme())
        ch0 = self.bridge.last_claude_hwnd
        if not ch0:
            ch0, _ = self.bridge.find_windows()
        if ch0:
            self.last_claude_hwnd = ch0
        self._install_kb_hook(hinst)
        self.u32.SetTimer(self.hwnd, TIMER_SYNC_ID, 50, None)
        self._deactivate_cage_ime()
        self._fetch_input_box_async(force=True)
        self.ready_ev.set()

        msg = wt.MSG()
        while self.u32.GetMessageW(ctypes.byref(msg), 0, 0, 0) > 0:
            self.u32.TranslateMessage(ctypes.byref(msg))
            self.u32.DispatchMessageW(ctypes.byref(msg))

        self._uninstall_kb_hook()
        self._unregister_hotkey()
        if self.owner_hwnd:
            self.u32.DestroyWindow(self.owner_hwnd)
        for hf in (self._hfont_badge, self._hfont_hint, self._hfont_edit):
            if hf:
                self.gdi.DeleteObject(hf)
        self.ole.OleUninitialize()

    def _get_dpi(self) -> int:
        try:
            d = int(self.u32.GetDpiForWindow(self.hwnd))
            return d if d >= 72 else 96
        except Exception:
            return 96

    def _refresh_dpi_and_fonts(self) -> None:
        dpi = self._get_dpi()
        if dpi == self.dpi and self._hfont_badge:
            return
        self.dpi = dpi
        scale = dpi / 96.0
        for hf in (self._hfont_badge, self._hfont_hint, self._hfont_edit):
            if hf:
                self.gdi.DeleteObject(hf)
        self._hfont_badge = self.gdi.CreateFontW(-int(11 * scale), 0, 0, 0, FW_SEMIBOLD, 0, 0, 0, 1, 0, 0, CLEARTYPE_QUALITY, 0, "Microsoft YaHei UI")
        self._hfont_hint = self.gdi.CreateFontW(-int(11 * scale), 0, 0, 0, FW_NORMAL, 0, 0, 0, 1, 0, 0, CLEARTYPE_QUALITY, 0, "Microsoft YaHei UI")
        self._hfont_edit = self.gdi.CreateFontW(-int(15 * scale), 0, 0, 0, FW_NORMAL, 0, 0, 0, 1, 0, 0, CLEARTYPE_QUALITY, 0, "Microsoft YaHei UI")
        if self.edit_hwnd:
            self.u32.SendMessageW(self.edit_hwnd, WM_SETFONT, self._hfont_edit, 1)

    def _apply_theme(self, theme: str) -> None:
        t = theme if theme in PALETTES else "claude-dark"
        self.theme = t
        pal = PALETTES[t]
        dark = wt.BOOL(1 if t == "claude-dark" else 0)
        self.dwm.DwmSetWindowAttribute(self.hwnd, DWMWA_USE_IMMERSIVE_DARK_MODE, ctypes.byref(dark), ctypes.sizeof(dark))
        bcol = wt.DWORD(pal["border"])
        self.dwm.DwmSetWindowAttribute(self.hwnd, DWMWA_BORDER_COLOR, ctypes.byref(bcol), ctypes.sizeof(bcol))
        if self.edit_hwnd:
            self.u32.SendMessageW(self.edit_hwnd, EM_SETBKGNDCOLOR, 0, pal["bg"])
            cf = CHARFORMAT2W()
            cf.cbSize = ctypes.sizeof(CHARFORMAT2W)
            cf.dwMask = CFM_COLOR | CFM_FACE | CFM_SIZE
            cf.crTextColor = pal["fg"]
            cf.yHeight = 220  # 11pt (twips)
            cf.szFaceName = "Microsoft YaHei UI"
            self.u32.SendMessageW(self.edit_hwnd, EM_SETCHARFORMAT, SCF_DEFAULT, ctypes.addressof(cf))
            self.u32.SendMessageW(self.edit_hwnd, EM_SETCHARFORMAT, SCF_ALL, ctypes.addressof(cf))
        if self.hwnd:
            self.u32.InvalidateRect(self.hwnd, None, True)

    def _register_hotkey(self) -> None:
        if self.hotkey_registered or not self.hwnd:
            return
        mods, vk = self.hotkey_spec
        if self.u32.RegisterHotKey(self.hwnd, HOTKEY_ID, mods, vk):
            self.hotkey_registered = True

    def _unregister_hotkey(self) -> None:
        if not self.hotkey_registered or not self.hwnd:
            return
        self.u32.UnregisterHotKey(self.hwnd, HOTKEY_ID)
        self.hotkey_registered = False

    def _install_kb_hook(self, hinst) -> None:
        if self._kb_hook:
            return
        self._kb_proc_ref = HOOKPROC(self._ll_kb_proc)
        hh = self.u32.SetWindowsHookExW(WH_KEYBOARD_LL, self._kb_proc_ref, hinst, 0)
        if not hh:
            hh = self.u32.SetWindowsHookExW(WH_KEYBOARD_LL, self._kb_proc_ref, 0, 0)
        self._kb_hook = int(hh or 0)

    def _uninstall_kb_hook(self) -> None:
        if not self._kb_hook:
            return
        try:
            self.u32.UnhookWindowsHookEx(self._kb_hook)
        finally:
            self._kb_hook = 0

    def _ll_kb_proc(self, nCode, wp, lp):
        """零阻塞低级键盘守门员：仅在 Claude 前台且处于中文连聊态时截获首敲小写字母，对其他所有软件 0 干扰。"""
        try:
            if nCode >= 0 and lp:
                kb = ctypes.cast(lp, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                msg = int(wp)
                vk = int(kb.vkCode)
                flags = int(kb.flags)
                extra = int(kb.dwExtraInfo)

                if (flags & (LLKHF_INJECTED | LLKHF_LOWER_IL_INJECTED)) or extra == MAGIC_REPLAY_TAG:
                    return self.u32.CallNextHookEx(self._kb_hook, nCode, wp, lp)

                if msg in (WM_KEYUP, WM_SYSKEYUP):
                    with self._wake_lock:
                        if vk in self._swallowed_vks:
                            self._swallowed_vks.discard(vk)
                            return 1
                    return self.u32.CallNextHookEx(self._kb_hook, nCode, wp, lp)

                now = time.monotonic()
                waking = self._waking and (now < self._waking_deadline)
                if self._waking and not waking:
                    self._waking = False

                if msg == WM_KEYDOWN and self.chinese_mode and not self.busy and now >= self.hook_mute_until:
                    fg = int(self.u32.GetForegroundWindow())
                    fg_is_claude = bool(self.last_claude_hwnd and fg == self.last_claude_hwnd)
                    if waking or (not self.visible and fg_is_claude):
                        ctrl = bool(self.u32.GetAsyncKeyState(VK_CONTROL) & 0x8000)
                        alt = bool(self.u32.GetAsyncKeyState(VK_MENU) & 0x8000)
                        shift = bool(self.u32.GetAsyncKeyState(VK_SHIFT) & 0x8000)
                        win = bool((self.u32.GetAsyncKeyState(VK_LWIN) & 0x8000) or (self.u32.GetAsyncKeyState(VK_RWIN) & 0x8000))
                        caps = bool(self.u32.GetKeyState(VK_CAPITAL) & 1)
                        if should_wake_on_key(
                            msg, vk, flags, extra,
                            chinese_mode=self.chinese_mode,
                            visible=self.visible,
                            busy=self.busy,
                            waking=waking,
                            muted=(now < self.hook_mute_until),
                            fg_is_claude=fg_is_claude,
                            ctrl=ctrl, alt=alt, shift=shift, win=win, caps_lock=caps,
                        ):
                            need_post = False
                            with self._wake_lock:
                                if len(self._wake_vks) < 16:
                                    self._wake_vks.append(vk)
                                self._swallowed_vks.add(vk)
                                if not self._waking:
                                    self._waking = True
                                    self._waking_deadline = now + 0.45
                                    need_post = True
                            if need_post and self.hwnd:
                                self.u32.PostMessageW(self.hwnd, WM_APP_WAKE_CHAR, 0, 0)
                            return 1
        except Exception:
            pass
        return self.u32.CallNextHookEx(self._kb_hook, nCode, wp, lp)

    def _send_replay_vk(self, vk: int) -> None:
        scan = int(self.u32.MapVirtualKeyW(vk, MAPVK_VK_TO_VSC))
        seq = (INPUT * 2)(
            INPUT(type=INPUT_KEYBOARD, u=INPUT_U(ki=KEYBDINPUT(wVk=vk, wScan=scan, dwFlags=0, time=0, dwExtraInfo=MAGIC_REPLAY_TAG))),
            INPUT(type=INPUT_KEYBOARD, u=INPUT_U(ki=KEYBDINPUT(wVk=vk, wScan=scan, dwFlags=KEYEVENTF_KEYUP, time=0, dwExtraInfo=MAGIC_REPLAY_TAG))),
        )
        self.u32.SendInput(2, ctypes.byref(seq), ctypes.sizeof(INPUT))

    def _handle_wake_char(self) -> None:
        if not self.chinese_mode or self.busy:
            with self._wake_lock:
                self._wake_vks.clear()
                self._waking = False
            return
        if not self.visible:
            self._show_overlay()
        threading.Thread(target=self._replay_buffered_keys, name="ImeWakeReplay", daemon=True).start()

    def _replay_buffered_keys(self) -> None:
        """在独立后台线程将首敲及极速连打的缓冲字母原序注入获焦的暖风输入条（0 吞字、不阻塞钩子线程）。"""
        try:
            deadline = time.monotonic() + 0.16
            while time.monotonic() < deadline:
                if self.visible and int(self.u32.GetForegroundWindow()) == self.hwnd:
                    break
                time.sleep(0.006)
            if not (self.visible and int(self.u32.GetForegroundWindow()) == self.hwnd):
                with self._wake_lock:
                    self._wake_vks.clear()
                    self._waking = False
                return
            # 给 TSF 输入法（豆包等）极短焦点附着时间，确保第 1 个字母稳稳进入拼音候选栏
            time.sleep(0.018)
            for _ in range(4):
                with self._wake_lock:
                    batch = list(self._wake_vks)
                    self._wake_vks.clear()
                    if not batch:
                        self._waking = False
                        return
                for i, vk in enumerate(batch):
                    if not (self.visible and int(self.u32.GetForegroundWindow()) == self.hwnd):
                        with self._wake_lock:
                            self._wake_vks.clear()
                            self._waking = False
                        return
                    self._send_replay_vk(vk)
                    if i + 1 < len(batch):
                        time.sleep(0.004)
                time.sleep(0.004)
            with self._wake_lock:
                self._waking = False
        except Exception:
            with self._wake_lock:
                self._wake_vks.clear()
                self._waking = False

    def _fetch_input_box_async(self, force: bool = False) -> None:
        """非阻塞异步刷新 Claude 真实输入框坐标，保证钩子与 UI 主线程永远 0ms 零网络阻塞。"""
        now = time.monotonic()
        if self._box_fetching or (not force and (now - self.last_box_fetch) < 1.0):
            return
        self._box_fetching = True
        self.last_box_fetch = now

        def _worker() -> None:
            try:
                res = self.wsl_json("/reader/input-box", "GET", None, timeout=0.45)
                if res and res.get("ok") and isinstance(res.get("box"), dict):
                    new_box = res["box"]
                    old_box = self.cached_input_box
                    self.cached_input_box = new_box
                    if self.visible and not self.user_dragged and self.custom_offset is None and self.hwnd:
                        changed = (
                            not old_box
                            or abs(int(new_box.get("rel_x", 0)) - int(old_box.get("rel_x", 0))) > 8
                            or abs(int(new_box.get("rel_y", 0)) - int(old_box.get("rel_y", 0))) > 8
                            or abs(int(new_box.get("w", 0)) - int(old_box.get("w", 0))) > 12
                        )
                        if changed:
                            self.u32.PostMessageW(self.hwnd, WM_APP_BOX_UPDATED, 0, 0)
            finally:
                self._box_fetching = False

        threading.Thread(target=_worker, daemon=True).start()

    def _deactivate_cage_ime(self) -> None:
        """伴读与原生输入条运行时静默将笼内旧版 fcitx5 锁回英文态，彻底杜绝两套输入法打架。"""
        now = time.monotonic()
        if now - self.last_cage_deact < 1.2:
            return
        self.last_cage_deact = now
        threading.Thread(
            target=lambda: self.wsl_json("/ime/deactivate", "POST", {}, timeout=1.2),
            daemon=True,
        ).start()

    def _sync_hotkey_and_geometry(self) -> None:
        now = time.monotonic()
        if self.visible and self.busy:
            self._busy_phase = (self._busy_phase + 1) % 32
            top_rc = wt.RECT(0, 0, 2000, max(4, int(4 * self.dpi / 96.0)))
            self.u32.InvalidateRect(self.hwnd, ctypes.byref(top_rc), False)

        if now - self.last_prefs_check >= 3.0:
            self.last_prefs_check = now
            new_spec = read_configured_hotkey()
            if new_spec != self.hotkey_spec:
                self._unregister_hotkey()
                self.hotkey_spec = new_spec

        ch = self.bridge.last_claude_hwnd
        if ch:
            self.last_claude_hwnd = ch
        fg = int(self.u32.GetForegroundWindow())
        # 严格白名单：仅当 Claude 或浮条自身在前台时接管切中热键，其他所有 Windows 软件 0 干扰
        want_hk = bool(ch and (fg == ch or fg == self.hwnd))
        if want_hk and not self.hotkey_registered:
            self._register_hotkey()
            self._deactivate_cage_ime()
        elif not want_hk and self.hotkey_registered:
            self._unregister_hotkey()

        cur_t = self.get_theme()
        if cur_t != self.theme:
            self._apply_theme(cur_t)

        # 无论浮条是否可见，只要 Claude 在前台就静默保鲜真实输入框坐标，确保首键瞬唤 0ms 精准落位
        if ch and not self.u32.IsIconic(ch) and (self.visible or fg == ch):
            if now - self.last_box_fetch >= 1.2:
                self._fetch_input_box_async(force=False)

    def _reposition(self, claude_hwnd: int, refresh_box: bool = False) -> None:
        rects = self.bridge.get_rects(claude_hwnd)
        if not rects:
            return
        win_r, _ = rects
        work = self.bridge.get_work_area(claude_hwnd)
        self._refresh_dpi_and_fonts()
        if refresh_box:
            self._fetch_input_box_async(force=True)
        box = self.cached_input_box
        x, y, w, h = calc_overlay_rect(win_r, work, self.dpi, self.cur_lines, input_box=box)
        if self.custom_offset is not None:
            wl, wt_, wr, wb = work
            x = max(wl + 8, min(win_r[0] + self.custom_offset[0], wr - w - 8))
            y = max(wt_ + 8, min(win_r[1] + self.custom_offset[1], wb - h - 8))
        self.u32.SetWindowPos(self.hwnd, HWND_TOPMOST, x, y, w, h, SWP_NOACTIVATE)
        self._layout_edit(w, h)

    def _layout_edit(self, w: int, h: int) -> None:
        if not self.edit_hwnd:
            return
        scale = self.dpi / 96.0
        pad_x = int(14 * scale)
        top_y = int(34 * scale)
        bot_pad = int(10 * scale)
        ew = max(100, w - pad_x * 2)
        eh = max(24, h - top_y - bot_pad)
        self.u32.MoveWindow(self.edit_hwnd, pad_x, top_y, ew, eh, True)

    def _get_edit_text(self) -> str:
        n = int(self.u32.GetWindowTextLengthW(self.edit_hwnd))
        if n <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(n + 2)
        self.u32.GetWindowTextW(self.edit_hwnd, buf, n + 2)
        return buf.value.replace("\r\n", "\n").replace("\r", "\n")

    def _set_edit_text(self, text: str) -> None:
        self.u32.SetWindowTextW(self.edit_hwnd, text.replace("\n", "\r\n"))
        n = len(text)
        self.u32.SendMessageW(self.edit_hwnd, EM_SETSEL, n, n)
        self._update_line_height()

    def _update_line_height(self) -> None:
        lines = max(1, min(3, int(self.u32.SendMessageW(self.edit_hwnd, EM_GETLINECOUNT, 0, 0))))
        if lines != self.cur_lines:
            self.cur_lines = lines
            if not self.visible:
                return
            if self.user_dragged:
                rc = wt.RECT()
                if self.u32.GetWindowRect(self.hwnd, ctypes.byref(rc)):
                    scale = max(1.0, self.dpi / 96.0)
                    new_h = int((56 + self.cur_lines * 24) * scale)
                    w = rc.right - rc.left
                    self.u32.SetWindowPos(self.hwnd, HWND_TOPMOST, rc.left, rc.bottom - new_h, w, new_h, SWP_NOACTIVATE)
                    self._layout_edit(w, new_h)
            else:
                ch = self.bridge.last_claude_hwnd or self.last_claude_hwnd
                if ch:
                    self._reposition(ch, refresh_box=False)

    def _is_ime_actively_composing(self) -> bool:
        if self.ime_composing:
            return True
        himc = self.imm.ImmGetContext(self.edit_hwnd)
        if not himc:
            return False
        try:
            return int(self.imm.ImmGetCompositionStringW(himc, GCS_COMPSTR, None, 0)) > 0
        finally:
            self.imm.ImmReleaseContext(self.edit_hwnd, himc)

    def _window_cls_and_title(self, hwnd: int) -> tuple[str, str]:
        if not hwnd:
            return "", ""
        cbuf = ctypes.create_unicode_buffer(128)
        self.u32.GetClassNameW(hwnd, cbuf, 128)
        n = int(self.u32.GetWindowTextLengthW(hwnd))
        tbuf = ctypes.create_unicode_buffer(min(128, n + 1)) if n > 0 else None
        if tbuf is not None:
            self.u32.GetWindowTextW(hwnd, tbuf, len(tbuf))
        return cbuf.value, (tbuf.value if tbuf is not None else "")

    def _force_foreground(self, target_hwnd: int) -> None:
        fg = self.u32.GetForegroundWindow()
        if fg == target_hwnd:
            return
        cur_tid = self.k32.GetCurrentThreadId()
        fg_tid = self.u32.GetWindowThreadProcessId(fg, None) if fg else 0
        attached = False
        if fg_tid and fg_tid != cur_tid:
            attached = bool(self.u32.AttachThreadInput(fg_tid, cur_tid, True))
        try:
            self.u32.SetForegroundWindow(target_hwnd)
        finally:
            if attached:
                self.u32.AttachThreadInput(fg_tid, cur_tid, False)

    def _show_overlay(self) -> None:
        ch = self.bridge.last_claude_hwnd or self.last_claude_hwnd
        if not ch:
            ch, _ = self.bridge.find_windows()
        self.user_dragged = False
        if ch:
            self.last_claude_hwnd = ch
            self._reposition(ch, refresh_box=True)
        self._apply_theme(self.get_theme())
        self.visible = True
        self.u32.ShowWindow(self.hwnd, SW_SHOW)
        self._force_foreground(self.hwnd)
        self.u32.SetFocus(self.edit_hwnd)
        # 尊重用户当前所选的任何 Windows 输入法（豆包/微软/微信/搜狗），并确保笼内旧拼音保持英文态
        self._deactivate_cage_ime()
        self.u32.InvalidateRect(self.hwnd, None, True)
        if not self.warmed:
            self.warmed = True
            threading.Thread(
                target=lambda: self.wsl_json("/warmup?async=1", "POST", {}, timeout=2.0),
                daemon=True,
            ).start()

    def _hide_overlay(self, clear_text: bool = False, refocus_claude: bool = False) -> None:
        self.visible = False
        self.user_dragged = False
        self.ime_composing = False
        if clear_text:
            self.preview_origin_zh = ""
            self.status_badge = "中→EN"
            self.status_hint = "Tab 预览 · Ctrl+Space 切英文 · Esc 收起"
            self._set_edit_text("")
        self.u32.ShowWindow(self.hwnd, SW_HIDE)
        if refocus_claude:
            self.bridge.focus_claude()

    def _set_status(self, badge: str, hint: str) -> None:
        self.status_badge = badge
        self.status_hint = hint
        if self.hwnd:
            self.u32.InvalidateRect(self.hwnd, None, True)

    def _start_translate(self, preview_only: bool = False, raw_mode: bool = False, force_submit: bool = False) -> None:
        if self.busy:
            return
        text = self._get_edit_text().strip()
        if not text:
            if not preview_only:
                self._hide_overlay(clear_text=False, refocus_claude=True)
            return
        if preview_only and not has_cjk(text):
            return

        origin_zh = self.preview_origin_zh
        will_submit = bool(force_submit or self.auto_submit)
        self.busy = True
        self._busy_phase = 0
        self._set_status(
            "美式预览…" if preview_only else ("发送中文…" if raw_mode else ("直发美式…" if will_submit else "译为美式…")),
            "正在离线翻译并同步至 Claude…",
        )

        def _worker() -> None:
            try:
                if preview_only:
                    res = self.wsl_json(
                        "/translate", "POST",
                        {"direction": "zh2en", "text": text, "record_history": False},
                        timeout=45.0,
                    )
                    if res and res.get("ok") and res.get("text"):
                        self._post_result(("preview_ok", text, str(res["text"])))
                    else:
                        self._post_result(("err", (res or {}).get("error") or "离线翻译暂未就绪"))
                    return

                if raw_mode or not has_cjk(text):
                    out_text = text
                    zh_rec = origin_zh if (origin_zh and not raw_mode) else out_text
                    self.wsl_json(
                        "/history/append", "POST",
                        {"role": "user", "zh": zh_rec, "en": out_text, "source": "ime"},
                        timeout=3.0,
                    )
                else:
                    res = self.wsl_json(
                        "/translate", "POST",
                        {"direction": "zh2en", "text": text, "record_history": True},
                        timeout=45.0,
                    )
                    if not res or not res.get("ok"):
                        self._post_result(("err", (res or {}).get("error") or "离线翻译暂未就绪"))
                        return
                    out_text = str(res.get("text", "")).strip() or text

                self._post_result(("send_ready", origin_zh or text, out_text, will_submit))
            except Exception as e:
                self._post_result(("err", str(e)))

        threading.Thread(target=_worker, daemon=True).start()

    def _post_result(self, payload: tuple) -> None:
        with self._pending_lock:
            self._pending_action = payload
        if self.hwnd:
            self.u32.PostMessageW(self.hwnd, WM_APP_SYNC_RESULT, 0, 0)

    def _handle_result(self) -> None:
        with self._pending_lock:
            act = self._pending_action
            self._pending_action = None
        self.busy = False
        if not act:
            return
        kind = act[0]
        if kind == "preview_ok":
            _, orig_zh, en = act
            self.preview_origin_zh = orig_zh
            self._set_edit_text(en)
            self._set_status("美式预览", f"Enter {'直接发出' if self.auto_submit else '填入框内'} · Esc 还原中文")
            self.u32.SetFocus(self.edit_hwnd)
        elif kind == "send_ready":
            _, sent_zh, out_text, will_submit = act
            self.last_sent_zh = sent_zh
            # 发送期间短暂静音首键守门员（0.55s），防止自动贴入/回车尾音误唤醒，发完后保持中文连聊态
            self.hook_mute_until = time.monotonic() + 0.55
            # 黄金焦点交接顺序：先将焦点交还 Claude，再隐身并触发填入（可选一步回车直发）
            self.bridge.focus_claude()
            self._hide_overlay(clear_text=True, refocus_claude=False)
            self._deactivate_cage_ime()

            def _deliver() -> None:
                res = self.bridge.deliver_text_to_claude(out_text, auto_paste=True, auto_submit=will_submit)
                if self.on_notice:
                    if res.get("submitted"):
                        msg = "已译为美式并直发给 Claude · 下一句直接敲字即可"
                    elif res.get("pasted"):
                        msg = "已译并填入 Claude · 回车发送后直接敲字续聊"
                    else:
                        msg = "已译并复制 · 在 Claude 按 Ctrl+V 粘贴"
                    self.on_notice(msg)

            threading.Thread(target=_deliver, daemon=True).start()
        elif kind == "err":
            self._set_status("连接失败", f"{act[1]}（按 Esc 收起）")

    def _edit_subclass(self, hwnd, msg, wp, lp, _uid, _ref):
        if msg == WM_IME_STARTCOMPOSITION:
            self.ime_composing = True
        elif msg == WM_IME_ENDCOMPOSITION:
            self.ime_composing = False
        elif msg == WM_KEYDOWN:
            vk = int(wp)
            if self.busy:
                if vk == VK_ESCAPE:
                    self.busy = False
                    self._hide_overlay(clear_text=False, refocus_claude=True)
                return 0
            # 双保险识别 Windows 原生输入法选词态，绝不拦截选词回车与 Esc
            if self._is_ime_actively_composing():
                return self.comctl.DefSubclassProc(hwnd, msg, wp, lp)
            ctrl = bool(self.u32.GetAsyncKeyState(VK_CONTROL) & 0x8000)
            alt = bool(self.u32.GetAsyncKeyState(VK_MENU) & 0x8000)
            shift = bool(self.u32.GetAsyncKeyState(VK_SHIFT) & 0x8000)

            # 在浮条里顺手 Ctrl+V 贴微信截图/图片时直接中转进笼内剪贴板，不往文本框糊乱码位图
            if vk == VK_V and ctrl and not alt and not shift and self.bridge.has_clipboard_image():
                self.bridge._sync_clipboard_image_to_cage()
                if self.on_notice:
                    self.on_notice("已同步剪贴板截图 · 回 Claude 直接 Ctrl+V 粘贴")
                return 0
            if vk == VK_RETURN and not alt:
                if ctrl and not shift:
                    self._start_translate(preview_only=False, raw_mode=False, force_submit=True)
                elif not ctrl:
                    self._start_translate(preview_only=False, raw_mode=shift, force_submit=False)
                return 0
            if vk == VK_TAB and not ctrl and not alt and not shift:
                self._start_translate(preview_only=True, raw_mode=False, force_submit=False)
                return 0
            if vk == VK_ESCAPE:
                if self.preview_origin_zh:
                    orig = self.preview_origin_zh
                    self.preview_origin_zh = ""
                    self._set_edit_text(orig)
                    self._set_status("中→EN", "Tab 预览 · Ctrl+Space 切英文 · Esc 收起")
                else:
                    self._hide_overlay(clear_text=True, refocus_claude=True)
                return 0
            if vk == VK_UP and not ctrl and not alt and not shift:
                if not self._get_edit_text().strip() and self.last_sent_zh:
                    self._set_edit_text(self.last_sent_zh)
                    return 0
        elif msg == WM_CHAR:
            if wp in (0x0D, 0x09, 0x1B) and not self._is_ime_actively_composing():
                return 0
        return self.comctl.DefSubclassProc(hwnd, msg, wp, lp)

    def _paint(self, hwnd) -> None:
        ps = PAINTSTRUCT()
        hdc = self.u32.BeginPaint(hwnd, ctypes.byref(ps))
        if not hdc:
            return
        try:
            rc = wt.RECT()
            self.u32.GetClientRect(hwnd, ctypes.byref(rc))
            pal = PALETTES.get(self.theme, PALETTES["claude-dark"])
            scale = self.dpi / 96.0

            bg_br = self.gdi.CreateSolidBrush(pal["bg"])
            self.u32.FillRect(hdc, ctypes.byref(rc), bg_br)
            self.gdi.DeleteObject(bg_br)

            # 翻译期间顶部柔和滑动暖陶微光进度条（2.5px）
            if self.busy and rc.right > 60:
                bar_h = max(2, int(2.5 * scale))
                seg_w = max(72, int(rc.right * 0.28))
                span = rc.right + seg_w
                x0 = int((self._busy_phase / 32.0) * span) - seg_w
                b_rc = wt.RECT(max(0, x0), 0, min(rc.right, x0 + seg_w), bar_h)
                acc_br = self.gdi.CreateSolidBrush(pal["accent"])
                self.u32.FillRect(hdc, ctypes.byref(b_rc), acc_br)
                self.gdi.DeleteObject(acc_br)

            self.gdi.SetBkMode(hdc, TRANSPARENT)

            # 左侧暖陶色圆角微徽章
            pad_x = int(14 * scale)
            top_y = int(8 * scale)
            badge_h = int(20 * scale)
            badge_w = int((56 if len(self.status_badge) <= 4 else 78) * scale)
            r_rad = int(6 * scale)

            def _draw_pill(x1: int, y1: int, x2: int, y2: int, bg_c: int, fg_c: int, label: str) -> None:
                br = self.gdi.CreateSolidBrush(bg_c)
                pen = self.gdi.CreatePen(PS_SOLID, 1, bg_c)
                obr = self.gdi.SelectObject(hdc, br)
                open_ = self.gdi.SelectObject(hdc, pen)
                self.gdi.RoundRect(hdc, x1, y1, x2, y2, r_rad, r_rad)
                self.gdi.SelectObject(hdc, obr)
                self.gdi.SelectObject(hdc, open_)
                self.gdi.DeleteObject(br)
                self.gdi.DeleteObject(pen)
                self.gdi.SetTextColor(hdc, fg_c)
                pr = wt.RECT(x1, y1, x2, y2)
                self.u32.DrawTextW(hdc, label, -1, ctypes.byref(pr), DT_CENTER | DT_VCENTER | DT_SINGLELINE)

            old_f = self.gdi.SelectObject(hdc, self._hfont_badge)
            _draw_pill(pad_x, top_y, pad_x + badge_w, top_y + badge_h, pal["badge_bg"], pal["badge_fg"], self.status_badge)

            # 右上角极简模式切换胶囊（点击即可在「回车直发」与「回车填入」之间无缝切换并记忆）
            mode_w = int(66 * scale)
            mx2 = rc.right - pad_x
            mx1 = max(pad_x + badge_w + int(12 * scale), mx2 - mode_w)
            self._mode_btn_rect = (mx1, top_y, mx2, top_y + badge_h)
            if self.auto_submit:
                _draw_pill(mx1, top_y, mx2, top_y + badge_h, pal["badge_bg"], pal["badge_fg"], "回车直发")
            else:
                _draw_pill(mx1, top_y, mx2, top_y + badge_h, pal["pill_off_bg"], pal["pill_off_fg"], "回车填入")

            # 中间轻盈提示文字
            self.gdi.SelectObject(hdc, self._hfont_hint)
            self.gdi.SetTextColor(hdc, pal["fg2"])
            h_rc = wt.RECT(pad_x + badge_w + int(10 * scale), top_y, mx1 - int(10 * scale), top_y + badge_h)
            if h_rc.right > h_rc.left + 40:
                self.u32.DrawTextW(hdc, self.status_hint, -1, ctypes.byref(h_rc), DT_RIGHT | DT_VCENTER | DT_SINGLELINE)
            self.gdi.SelectObject(hdc, old_f)
        finally:
            self.u32.EndPaint(hwnd, ctypes.byref(ps))

    def _toggle_auto_submit(self) -> None:
        self.auto_submit = not self.auto_submit
        save_overlay_auto_submit(self.auto_submit)
        if self.preview_origin_zh:
            self._set_status("美式预览", f"Enter {'直接发出' if self.auto_submit else '填入框内'} · Esc 还原中文")
        else:
            self.u32.InvalidateRect(self.hwnd, None, True)
        if self.edit_hwnd:
            self.u32.SetFocus(self.edit_hwnd)

    def _wndproc(self, hwnd, msg, wp, lp):
        if self.hwnd and hwnd != self.hwnd:
            return self.u32.DefWindowProcW(hwnd, msg, wp, lp)
        if msg == WM_TIMER and wp == TIMER_SYNC_ID:
            self._sync_hotkey_and_geometry()
            return 0
        if msg == WM_HOTKEY and wp == HOTKEY_ID:
            if self.visible:
                # 浮条可见时按 Ctrl+Space：收起并切回纯英文直输态，方便直接敲英文/代码/命令
                self.chinese_mode = False
                self._hide_overlay(clear_text=False, refocus_claude=True)
                if self.on_notice:
                    self.on_notice("已切回英文直输 · 在 Claude 直接打英文（按 Ctrl+Space 恢复中文）")
            else:
                was_en = not self.chinese_mode
                self.chinese_mode = True
                self._show_overlay()
                if was_en and self.on_notice:
                    self.on_notice("已开启中文连聊 · 发完直接敲字即可续聊")
            return 0
        if msg == WM_APP_WAKE_CHAR:
            self._handle_wake_char()
            return 0
        if msg == WM_APP_BOX_UPDATED:
            if self.visible and not self.user_dragged and self.custom_offset is None:
                ch = self.bridge.last_claude_hwnd or self.last_claude_hwnd
                if ch and not self.u32.IsIconic(ch):
                    self._reposition(ch, refresh_box=False)
            return 0
        if msg == WM_APP_SHOW_TOGGLE:
            if self.visible:
                self._hide_overlay(clear_text=False, refocus_claude=True)
            else:
                self.chinese_mode = True
                self._show_overlay()
            return 0
        if msg == WM_APP_SYNC_RESULT:
            self._handle_result()
            return 0
        if msg == WM_APP_QUIT:
            self._uninstall_kb_hook()
            self._unregister_hotkey()
            self.u32.DestroyWindow(hwnd)
            return 0
        if msg == WM_SETFOCUS and self.edit_hwnd:
            self.u32.SetFocus(self.edit_hwnd)
            return 0
        if msg == WM_NCHITTEST:
            rc = wt.RECT()
            if self.u32.GetWindowRect(hwnd, ctypes.byref(rc)):
                sx = ctypes.c_short(lp & 0xFFFF).value
                sy = ctypes.c_short((lp >> 16) & 0xFFFF).value
                lx, ly = sx - rc.left, sy - rc.top
                mx1, my1, mx2, my2 = self._mode_btn_rect
                # 命中右上角模式胶囊时返回 HTCLIENT 响应点击；抬头其余区域返回 HTCAPTION 支持自由拖动与双击复位
                if mx1 - 4 <= lx <= mx2 + 4 and my1 - 4 <= ly <= my2 + 4:
                    return HTCLIENT
                scale = max(1.0, self.dpi / 96.0)
                if ly <= int(32 * scale):
                    return HTCAPTION
            return HTCLIENT
        if msg == WM_LBUTTONDOWN:
            lx = ctypes.c_short(lp & 0xFFFF).value
            ly = ctypes.c_short((lp >> 16) & 0xFFFF).value
            mx1, my1, mx2, my2 = self._mode_btn_rect
            if mx1 - 4 <= lx <= mx2 + 4 and my1 - 4 <= ly <= my2 + 4:
                self._toggle_auto_submit()
                return 0
        if msg == WM_NCLBUTTONDBLCLK:
            # 双击顶部抬头一键复位位置，重新精准贴合 Claude 真实输入框正上方
            self.custom_offset = None
            self.user_dragged = False
            ch = self.bridge.last_claude_hwnd or self.last_claude_hwnd
            if ch:
                self._reposition(ch, refresh_box=True)
            return 0
        if msg == WM_EXITSIZEMOVE:
            self.user_dragged = True
            ch = self.bridge.last_claude_hwnd or self.last_claude_hwnd
            rc = wt.RECT()
            if ch and self.u32.GetWindowRect(hwnd, ctypes.byref(rc)):
                if rects := self.bridge.get_rects(ch):
                    win_r, _ = rects
                    self.custom_offset = (rc.left - win_r[0], rc.top - win_r[1])
            return 0
        if msg == WM_ACTIVATE:
            if (wp & 0xFFFF) == WA_INACTIVE and self.visible and not self.busy and not self._is_ime_actively_composing():
                next_hwnd = int(lp) if lp else int(self.u32.GetForegroundWindow())
                cls, title = self._window_cls_and_title(next_hwnd)
                if next_hwnd and next_hwnd != self.hwnd and not is_ime_or_shell_window(cls, title):
                    self._hide_overlay(clear_text=False, refocus_claude=False)
            return 0
        if msg == WM_COMMAND and ((wp >> 16) & 0xFFFF) == EN_CHANGE:
            if self.preview_origin_zh and has_cjk(self._get_edit_text()):
                self.preview_origin_zh = ""
                self._set_status("中→EN", "Tab 预览 · Ctrl+Space 切英文 · Esc 收起")
            self._update_line_height()
            return 0
        if msg == WM_ERASEBKGND:
            return 1
        if msg == WM_PAINT:
            self._paint(hwnd)
            return 0
        if msg == WM_SIZE:
            self._layout_edit(lp & 0xFFFF, (lp >> 16) & 0xFFFF)
            return 0
        if msg == WM_DESTROY:
            self.u32.PostQuitMessage(0)
            return 0
        return self.u32.DefWindowProcW(hwnd, msg, wp, lp)
