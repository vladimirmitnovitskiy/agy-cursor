"""Windows 10/11 desktop backend using Win32 ctypes APIs (SendInput, GDI BitBlt, Clipboard).

No extra packages beyond Pillow are required. All ctypes.windll access is lazy so this
module imports cleanly on Linux/macOS for cross-platform unit testing.
"""

from __future__ import annotations

import ctypes
import math
import struct
import time
from typing import Any

from PIL import Image, ImageGrab

from .. import imaging
from .base import MonitorInfo

ULONG_PTR = ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_uint32
WORD = ctypes.c_uint16
DWORD = ctypes.c_uint32
LONG = ctypes.c_int32
BOOL = ctypes.c_int32
UINT = ctypes.c_uint32
HANDLE = ctypes.c_void_p

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_XDOWN = 0x0080
MOUSEEVENTF_XUP = 0x0100
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x1000
MOUSEEVENTF_VIRTUALDESK = 0x4000
MOUSEEVENTF_ABSOLUTE = 0x8000

XBUTTON1 = 0x0001
XBUTTON2 = 0x0002
WHEEL_DELTA = 120

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004

SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79

MONITORINFOF_PRIMARY = 0x00000001
CURSOR_SHOWING = 0x00000001
SRCCOPY = 0x00CC0020
CAPTUREBLT = 0x40000000
DI_NORMAL = 0x0003
DIB_RGB_COLORS = 0
BI_RGB = 0
CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002

# Win32 Virtual-Key codes (layout-independent for hotkeys and navigation).
VK_MAP: dict[str, int] = {
    "backspace": 0x08,
    "bs": 0x08,
    "tab": 0x09,
    "enter": 0x0D,
    "return": 0x0D,
    "ret": 0x0D,
    "shift": 0x10,
    "lshift": 0xA0,
    "shift_l": 0xA0,
    "rshift": 0xA1,
    "shift_r": 0xA1,
    "ctrl": 0x11,
    "control": 0x11,
    "lctrl": 0xA2,
    "ctrl_l": 0xA2,
    "control_l": 0xA2,
    "rctrl": 0xA3,
    "ctrl_r": 0xA3,
    "control_r": 0xA3,
    "alt": 0x12,
    "lalt": 0xA4,
    "alt_l": 0xA4,
    "ralt": 0xA5,
    "alt_r": 0xA5,
    "altgr": 0xA5,
    "pause": 0x13,
    "capslock": 0x14,
    "caps_lock": 0x14,
    "caps": 0x14,
    "esc": 0x1B,
    "escape": 0x1B,
    "space": 0x20,
    "spacebar": 0x20,
    " ": 0x20,
    "pageup": 0x21,
    "page_up": 0x21,
    "pgup": 0x21,
    "prior": 0x21,
    "pagedown": 0x22,
    "page_down": 0x22,
    "pgdn": 0x22,
    "next": 0x22,
    "end": 0x23,
    "home": 0x24,
    "left": 0x25,
    "up": 0x26,
    "right": 0x27,
    "down": 0x28,
    "print": 0x2C,
    "printscreen": 0x2C,
    "prtsc": 0x2C,
    "sysrq": 0x2C,
    "insert": 0x2D,
    "ins": 0x2D,
    "delete": 0x2E,
    "del": 0x2E,
    "super": 0x5B,
    "lsuper": 0x5B,
    "super_l": 0x5B,
    "meta": 0x5B,
    "meta_l": 0x5B,
    "win": 0x5B,
    "lwin": 0x5B,
    "logo": 0x5B,
    "cmd": 0x5B,
    "rsuper": 0x5C,
    "super_r": 0x5C,
    "meta_r": 0x5C,
    "rwin": 0x5C,
    "menu": 0x5D,
    "apps": 0x5D,
    "compose": 0x5D,
    "semicolon": 0xBA,
    ";": 0xBA,
    "equal": 0xBB,
    "equals": 0xBB,
    "=": 0xBB,
    "plus": 0xBB,
    "comma": 0xBC,
    ",": 0xBC,
    "minus": 0xBD,
    "-": 0xBD,
    "dot": 0xBE,
    "period": 0xBE,
    ".": 0xBE,
    "slash": 0xBF,
    "/": 0xBF,
    "grave": 0xC0,
    "backtick": 0xC0,
    "`": 0xC0,
    "leftbrace": 0xDB,
    "bracketleft": 0xDB,
    "[": 0xDB,
    "backslash": 0xDC,
    "\\": 0xDC,
    "rightbrace": 0xDD,
    "bracketright": 0xDD,
    "]": 0xDD,
    "apostrophe": 0xDE,
    "quote": 0xDE,
    "'": 0xDE,
}
for _i, _ch in enumerate("0123456789"):
    VK_MAP[_ch] = 0x30 + _i
for _i, _ch in enumerate("abcdefghijklmnopqrstuvwxyz"):
    VK_MAP[_ch] = 0x41 + _i
for _i in range(1, 13):
    VK_MAP[f"f{_i}"] = 0x70 + (_i - 1)

EXTENDED_VKS = frozenset(
    {
        0x21, 0x22, 0x23, 0x24,  # PgUp, PgDn, End, Home
        0x25, 0x26, 0x27, 0x28,  # Arrows
        0x2C, 0x2D, 0x2E,        # PrintScreen, Insert, Delete
        0x5B, 0x5C, 0x5D,        # LWin, RWin, Menu/Apps
        0xA3, 0xA5,              # RCtrl, RAlt
    }
)


class POINT(ctypes.Structure):
    _fields_ = [("x", LONG), ("y", LONG)]


class RECT(ctypes.Structure):
    _fields_ = [("left", LONG), ("top", LONG), ("right", LONG), ("bottom", LONG)]


class MONITORINFOEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", DWORD),
        ("rcMonitor", RECT),
        ("rcWork", RECT),
        ("dwFlags", DWORD),
        ("szDevice", ctypes.c_wchar * 32),
    ]


class CURSORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", DWORD),
        ("flags", DWORD),
        ("hCursor", HANDLE),
        ("ptScreenPos", POINT),
    ]


class ICONINFO(ctypes.Structure):
    _fields_ = [
        ("fIcon", BOOL),
        ("xHotspot", DWORD),
        ("yHotspot", DWORD),
        ("hbmMask", HANDLE),
        ("hbmColor", HANDLE),
    ]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", DWORD),
        ("biWidth", LONG),
        ("biHeight", LONG),
        ("biPlanes", WORD),
        ("biBitCount", WORD),
        ("biCompression", DWORD),
        ("biSizeImage", DWORD),
        ("biXPelsPerMeter", LONG),
        ("biYPelsPerMeter", LONG),
        ("biClrUsed", DWORD),
        ("biClrImportant", DWORD),
    ]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", DWORD * 3)]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", LONG),
        ("dy", LONG),
        ("mouseData", DWORD),
        ("dwFlags", DWORD),
        ("time", DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", WORD),
        ("wScan", WORD),
        ("dwFlags", DWORD),
        ("time", DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", DWORD), ("wParamL", WORD), ("wParamH", WORD)]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", DWORD), ("u", _INPUT_UNION)]


def resolve_vk(name: str) -> int:
    raw = name.strip()
    if not raw and name == " ":
        return 0x20
    low = raw.lower()
    if low in VK_MAP:
        return VK_MAP[low]
    raise ValueError(f"Unknown Windows key name: {name!r}")


def parse_windows_combo(combo: str) -> list[int]:
    if combo == "+":
        return [VK_MAP["plus"]]
    if combo == " ":
        return [VK_MAP["space"]]
    raw = combo.strip()
    if not raw:
        raise ValueError("Key combo cannot be empty")
    trailing_plus = False
    if raw.endswith("++"):
        raw = raw[:-1]
        trailing_plus = True
    parts = [p.strip() for p in raw.split("+") if p.strip()]
    if trailing_plus:
        parts.append("plus")
    if not parts:
        raise ValueError(f"Invalid key combo: {combo!r}")
    return [resolve_vk(p) for p in parts]


def normalize_virtual_screen_xy(
    gx: float, gy: float, vx: int, vy: int, vw: int, vh: int
) -> tuple[int, int]:
    """Convert global desktop pixel coords to SendInput 0..65535 virtual-desk coords."""
    nx = int(round((float(gx) - vx) * 65535.0 / max(1, vw - 1)))
    ny = int(round((float(gy) - vy) * 65535.0 / max(1, vh - 1)))
    return (max(0, min(65535, nx)), max(0, min(65535, ny)))


def text_to_utf16_units(text: str) -> list[int]:
    """Encode arbitrary Unicode (including Cyrillic and emoji) to UTF-16 code units."""
    raw = text.replace("\r\n", "\n").encode("utf-16-le")
    return [val for (val,) in struct.iter_unpack("<H", raw)]


def mouse_button_flags(button: str, pressed: bool) -> tuple[int, int]:
    key = button.strip().lower()
    if key in ("left", "lmb"):
        return (MOUSEEVENTF_LEFTDOWN if pressed else MOUSEEVENTF_LEFTUP, 0)
    if key in ("right", "rmb"):
        return (MOUSEEVENTF_RIGHTDOWN if pressed else MOUSEEVENTF_RIGHTUP, 0)
    if key in ("middle", "mmb"):
        return (MOUSEEVENTF_MIDDLEDOWN if pressed else MOUSEEVENTF_MIDDLEUP, 0)
    if key in ("back", "side"):
        return (MOUSEEVENTF_XDOWN if pressed else MOUSEEVENTF_XUP, XBUTTON1)
    if key in ("forward", "extra"):
        return (MOUSEEVENTF_XDOWN if pressed else MOUSEEVENTF_XUP, XBUTTON2)
    raise ValueError(f"Unknown mouse button {button!r}. Valid: left, right, middle, back, forward")


def _wheel_mouse_data(delta: float, vertical: bool) -> int:
    # Vertical API convention: dy > 0 = scroll DOWN (Win32 WHEEL expects negative delta).
    # Horizontal API convention: dx > 0 = scroll RIGHT (Win32 HWHEEL expects positive delta).
    signed = int(round((-delta if vertical else delta) * WHEEL_DELTA))
    return ctypes.c_uint32(signed).value


class _Win32API:
    def __init__(self) -> None:
        if not hasattr(ctypes, "windll"):
            raise RuntimeError("Windows backend is only available on Windows.")
        self.user32 = ctypes.windll.user32
        self.gdi32 = ctypes.windll.gdi32
        self.kernel32 = ctypes.windll.kernel32
        self._configure_signatures()
        self._enable_dpi_awareness()

    def _configure_signatures(self) -> None:
        u = self.user32
        g = self.gdi32
        k = self.kernel32

        u.GetSystemMetrics.argtypes = [ctypes.c_int]
        u.GetSystemMetrics.restype = ctypes.c_int
        u.SendInput.argtypes = [UINT, ctypes.POINTER(INPUT), ctypes.c_int]
        u.SendInput.restype = UINT
        u.GetMonitorInfoW.argtypes = [HANDLE, ctypes.POINTER(MONITORINFOEXW)]
        u.GetMonitorInfoW.restype = BOOL
        u.GetDC.argtypes = [HANDLE]
        u.GetDC.restype = HANDLE
        u.ReleaseDC.argtypes = [HANDLE, HANDLE]
        u.ReleaseDC.restype = ctypes.c_int
        u.GetCursorInfo.argtypes = [ctypes.POINTER(CURSORINFO)]
        u.GetCursorInfo.restype = BOOL
        u.GetIconInfo.argtypes = [HANDLE, ctypes.POINTER(ICONINFO)]
        u.GetIconInfo.restype = BOOL
        u.DrawIconEx.argtypes = [
            HANDLE, ctypes.c_int, ctypes.c_int, HANDLE,
            ctypes.c_int, ctypes.c_int, UINT, HANDLE, UINT,
        ]
        u.DrawIconEx.restype = BOOL
        u.OpenClipboard.argtypes = [HANDLE]
        u.OpenClipboard.restype = BOOL
        u.CloseClipboard.argtypes = []
        u.CloseClipboard.restype = BOOL
        u.EmptyClipboard.argtypes = []
        u.EmptyClipboard.restype = BOOL
        u.GetClipboardData.argtypes = [UINT]
        u.GetClipboardData.restype = HANDLE
        u.SetClipboardData.argtypes = [UINT, HANDLE]
        u.SetClipboardData.restype = HANDLE

        g.CreateCompatibleDC.argtypes = [HANDLE]
        g.CreateCompatibleDC.restype = HANDLE
        g.DeleteDC.argtypes = [HANDLE]
        g.DeleteDC.restype = BOOL
        g.CreateCompatibleBitmap.argtypes = [HANDLE, ctypes.c_int, ctypes.c_int]
        g.CreateCompatibleBitmap.restype = HANDLE
        g.SelectObject.argtypes = [HANDLE, HANDLE]
        g.SelectObject.restype = HANDLE
        g.DeleteObject.argtypes = [HANDLE]
        g.DeleteObject.restype = BOOL
        g.BitBlt.argtypes = [
            HANDLE, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            HANDLE, ctypes.c_int, ctypes.c_int, DWORD,
        ]
        g.BitBlt.restype = BOOL
        g.GetDIBits.argtypes = [
            HANDLE, HANDLE, UINT, UINT, ctypes.c_void_p,
            ctypes.POINTER(BITMAPINFO), UINT,
        ]
        g.GetDIBits.restype = ctypes.c_int

        k.GlobalAlloc.argtypes = [UINT, ctypes.c_size_t]
        k.GlobalAlloc.restype = HANDLE
        k.GlobalLock.argtypes = [HANDLE]
        k.GlobalLock.restype = ctypes.c_void_p
        k.GlobalUnlock.argtypes = [HANDLE]
        k.GlobalUnlock.restype = BOOL
        k.GlobalFree.argtypes = [HANDLE]
        k.GlobalFree.restype = HANDLE

    def _enable_dpi_awareness(self) -> None:
        try:
            fn = self.user32.SetProcessDpiAwarenessContext
            fn.argtypes = [HANDLE]
            fn.restype = BOOL
            if fn(HANDLE(-4)):  # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2
                return
        except Exception:
            pass
        try:
            shcore = ctypes.windll.shcore
            shcore.SetProcessDpiAwareness.argtypes = [ctypes.c_int]
            shcore.SetProcessDpiAwareness.restype = ctypes.c_long
            if shcore.SetProcessDpiAwareness(2) == 0:  # PROCESS_PER_MONITOR_DPI_AWARE
                return
        except Exception:
            pass
        try:
            self.user32.SetProcessDPIAware()
        except Exception:
            pass


class WindowsBackend:
    """Windows 10/11 screen capture and input control backend."""

    name = "windows"

    def __init__(self, api: Any | None = None) -> None:
        self._api = api
        self._monitors: list[MonitorInfo] = []
        self._last_pointer: dict[str, Any] | None = None
        self._pressed_buttons: set[str] = set()
        self._pressed_vks: set[int] = set()
        self._started_at: float | None = None

    def _ensure_api(self) -> Any:
        if self._api is None:
            self._api = _Win32API()
        return self._api

    def _virtual_rect(self) -> tuple[int, int, int, int]:
        u = self._ensure_api().user32
        vx = int(u.GetSystemMetrics(SM_XVIRTUALSCREEN))
        vy = int(u.GetSystemMetrics(SM_YVIRTUALSCREEN))
        vw = int(u.GetSystemMetrics(SM_CXVIRTUALSCREEN))
        vh = int(u.GetSystemMetrics(SM_CYVIRTUALSCREEN))
        return (vx, vy, max(1, vw), max(1, vh))

    def _detect_monitors(self) -> list[MonitorInfo]:
        u = self._ensure_api().user32
        raw: list[tuple[bool, MonitorInfo]] = []
        cb_type = ctypes.WINFUNCTYPE(BOOL, HANDLE, HANDLE, ctypes.POINTER(RECT), ctypes.c_ssize_t)

        def _enum_cb(hmon: HANDLE, _hdc: HANDLE, _rect: Any, _data: int) -> int:
            info = MONITORINFOEXW()
            info.cbSize = ctypes.sizeof(MONITORINFOEXW)
            if u.GetMonitorInfoW(hmon, ctypes.byref(info)):
                r = info.rcMonitor
                w = int(r.right - r.left)
                h = int(r.bottom - r.top)
                is_primary = bool(info.dwFlags & MONITORINFOF_PRIMARY)
                raw.append(
                    (
                        is_primary,
                        MonitorInfo(
                            index=0,
                            name=info.szDevice or f"display-{len(raw)}",
                            origin_x=int(r.left),
                            origin_y=int(r.top),
                            logical_w=w,
                            logical_h=h,
                            buffer_w=w,
                            buffer_h=h,
                            has_frame=True,
                        ),
                    )
                )
            return 1

        u.EnumDisplayMonitors.argtypes = [HANDLE, HANDLE, cb_type, ctypes.c_ssize_t]
        u.EnumDisplayMonitors.restype = BOOL
        u.EnumDisplayMonitors(None, None, cb_type(_enum_cb), 0)

        # Put primary monitor first (index 0).
        raw.sort(key=lambda pair: (not pair[0], pair[1].origin_x, pair[1].origin_y))
        monitors = [pair[1] for pair in raw]
        for idx, mon in enumerate(monitors):
            mon.index = idx
        if not monitors:
            vx, vy, vw, vh = self._virtual_rect()
            monitors.append(
                MonitorInfo(
                    index=0,
                    name="DISPLAY0",
                    origin_x=vx,
                    origin_y=vy,
                    logical_w=vw,
                    logical_h=vh,
                    buffer_w=vw,
                    buffer_h=vh,
                    has_frame=True,
                )
            )
        return monitors

    def _require_monitor(self, monitor: int) -> MonitorInfo:
        if not self._monitors:
            self.connect()
        if monitor < 0 or monitor >= len(self._monitors):
            raise ValueError(f"Monitor index {monitor} out of range (0..{len(self._monitors) - 1})")
        return self._monitors[monitor]

    def _send_inputs(self, inputs: list[INPUT]) -> None:
        if not inputs:
            return
        u = self._ensure_api().user32
        arr = (INPUT * len(inputs))(*inputs)
        sent = int(u.SendInput(len(inputs), arr, ctypes.sizeof(INPUT)))
        if sent != len(inputs):
            raise RuntimeError(
                f"Win32 SendInput inserted {sent}/{len(inputs)} events. "
                "The target window may be elevated (admin/UAC) or the desktop may be locked."
            )

    def _make_mouse_input(self, flags: int, dx: int = 0, dy: int = 0, mouse_data: int = 0) -> INPUT:
        inp = INPUT()
        inp.type = INPUT_MOUSE
        inp.u.mi = MOUSEINPUT(dx=dx, dy=dy, mouseData=mouse_data, dwFlags=flags, time=0, dwExtraInfo=0)
        return inp

    def _make_key_input(self, vk: int, pressed: bool) -> INPUT:
        flags = 0 if pressed else KEYEVENTF_KEYUP
        if vk in EXTENDED_VKS:
            flags |= KEYEVENTF_EXTENDEDKEY
        inp = INPUT()
        inp.type = INPUT_KEYBOARD
        inp.u.ki = KEYBDINPUT(wVk=vk, wScan=0, dwFlags=flags, time=0, dwExtraInfo=0)
        return inp

    def _make_unicode_input(self, code_unit: int, pressed: bool) -> INPUT:
        flags = KEYEVENTF_UNICODE | (0 if pressed else KEYEVENTF_KEYUP)
        inp = INPUT()
        inp.type = INPUT_KEYBOARD
        inp.u.ki = KEYBDINPUT(wVk=0, wScan=code_unit, dwFlags=flags, time=0, dwExtraInfo=0)
        return inp

    def _release_all_inputs(self) -> None:
        if self._api is None:
            self._pressed_buttons.clear()
            self._pressed_vks.clear()
            return
        for btn in list(self._pressed_buttons):
            try:
                flags, data = mouse_button_flags(btn, False)
                self._send_inputs([self._make_mouse_input(flags, mouse_data=data)])
            except Exception:
                pass
        self._pressed_buttons.clear()
        for vk in list(self._pressed_vks):
            try:
                self._send_inputs([self._make_key_input(vk, False)])
            except Exception:
                pass
        self._pressed_vks.clear()

    def connect(self, reset_token: bool = False, timeout: float = 120.0) -> dict[str, Any]:
        del reset_token, timeout
        self._ensure_api()
        self._monitors = self._detect_monitors()
        self._started_at = time.time()
        return self.status()

    def disconnect(self) -> dict[str, Any]:
        self._release_all_inputs()
        self._started_at = None
        return self.status()

    def shutdown(self) -> None:
        self.disconnect()

    def status(self) -> dict[str, Any]:
        return {
            "backend": self.name,
            "connected": bool(self._monitors),
            "connecting": False,
            "cursor_mode": "EMBEDDED",
            "has_restore_token": False,
            "started_at": self._started_at,
            "last_error": None,
            "last_pointer": self._last_pointer,
            "pressed_buttons": sorted(self._pressed_buttons),
            "pressed_keys_count": len(self._pressed_vks),
            "monitors": [m.to_info_dict() for m in self._monitors],
        }

    def _grab_gdi_with_cursor(self, mon: MonitorInfo) -> Image.Image:
        api = self._ensure_api()
        u, g = api.user32, api.gdi32
        ox, oy, w, h = mon.origin_x, mon.origin_y, mon.logical_w, mon.logical_h
        hdc_src = u.GetDC(None)
        if not hdc_src:
            raise RuntimeError("Win32 GetDC(None) failed")
        hdc_mem = None
        hbm = None
        old_obj = None
        try:
            hdc_mem = g.CreateCompatibleDC(hdc_src)
            hbm = g.CreateCompatibleBitmap(hdc_src, w, h)
            if not hdc_mem or not hbm:
                raise RuntimeError("Win32 CreateCompatibleBitmap failed")
            old_obj = g.SelectObject(hdc_mem, hbm)
            if not g.BitBlt(hdc_mem, 0, 0, w, h, hdc_src, ox, oy, SRCCOPY | CAPTUREBLT):
                raise RuntimeError("Win32 BitBlt failed")

            # Draw the live mouse cursor into the captured monitor image.
            ci = CURSORINFO()
            ci.cbSize = ctypes.sizeof(CURSORINFO)
            if u.GetCursorInfo(ctypes.byref(ci)) and (ci.flags & CURSOR_SHOWING) and ci.hCursor:
                ii = ICONINFO()
                if u.GetIconInfo(ci.hCursor, ctypes.byref(ii)):
                    try:
                        cx = int(ci.ptScreenPos.x - ox - ii.xHotspot)
                        cy = int(ci.ptScreenPos.y - oy - ii.yHotspot)
                        u.DrawIconEx(hdc_mem, cx, cy, ci.hCursor, 0, 0, 0, None, DI_NORMAL)
                    finally:
                        if ii.hbmColor:
                            g.DeleteObject(ii.hbmColor)
                        if ii.hbmMask:
                            g.DeleteObject(ii.hbmMask)

            bmi = BITMAPINFO()
            bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
            bmi.bmiHeader.biWidth = w
            bmi.bmiHeader.biHeight = -h  # negative = top-down DIB
            bmi.bmiHeader.biPlanes = 1
            bmi.bmiHeader.biBitCount = 32
            bmi.bmiHeader.biCompression = BI_RGB
            buf = ctypes.create_string_buffer(w * h * 4)
            rows = g.GetDIBits(hdc_mem, hbm, 0, h, buf, ctypes.byref(bmi), DIB_RGB_COLORS)
            if rows != h:
                raise RuntimeError(f"Win32 GetDIBits returned {rows}/{h} rows")
            return Image.frombytes("RGB", (w, h), buf.raw, "raw", "BGRX", w * 4, 1)
        finally:
            if hdc_mem and old_obj:
                g.SelectObject(hdc_mem, old_obj)
            if hbm:
                g.DeleteObject(hbm)
            if hdc_mem:
                g.DeleteDC(hdc_mem)
            u.ReleaseDC(None, hdc_src)

    def _grab_raw_image(self, mon: MonitorInfo) -> Image.Image:
        try:
            return self._grab_gdi_with_cursor(mon)
        except Exception:
            bbox = (mon.origin_x, mon.origin_y, mon.origin_x + mon.logical_w, mon.origin_y + mon.logical_h)
            return ImageGrab.grab(bbox=bbox, all_screens=True).convert("RGB")

    def capture(
        self,
        *,
        monitor: int = 0,
        fmt: str = "jpeg",
        quality: int = 76,
        max_width: int = 1280,
        region: dict[str, Any] | None = None,
        grid: bool = False,
        grid_step: int = 0,
        grid_space: str = "image",
        fresh: bool = True,
        wait_ms: int = 350,
    ) -> tuple[bytes, str, imaging.CaptureMapping]:
        del fresh, wait_ms
        mon = self._require_monitor(monitor)
        raw = self._grab_raw_image(mon)
        mon.buffer_w, mon.buffer_h = raw.size
        return imaging.process_capture(
            raw,
            monitor=mon.index,
            stream_id=mon.index,
            origin_x=mon.origin_x,
            origin_y=mon.origin_y,
            logical_w=mon.logical_w or raw.width,
            logical_h=mon.logical_h or raw.height,
            fmt=fmt,
            quality=quality,
            max_width=max_width,
            region=region,
            grid=grid,
            grid_step=grid_step,
            grid_space=grid_space,
        )

    def _global_xy(self, mon: MonitorInfo, x: float, y: float) -> tuple[int, int]:
        if not (math.isfinite(x) and math.isfinite(y)):
            raise ValueError(f"Coordinates must be finite, got ({x}, {y})")
        lx = max(0.0, min(float(max(0, mon.logical_w - 1)), float(x)))
        ly = max(0.0, min(float(max(0, mon.logical_h - 1)), float(y)))
        return (int(round(mon.origin_x + lx)), int(round(mon.origin_y + ly)))

    def move(
        self,
        *,
        x: float | None = None,
        y: float | None = None,
        dx: float | None = None,
        dy: float | None = None,
        monitor: int = 0,
        smooth: bool = False,
        duration_ms: int = 120,
        steps: int = 8,
    ) -> dict[str, Any]:
        mon = self._require_monitor(monitor)
        if dx is not None or dy is not None:
            rdx = float(dx or 0.0)
            rdy = float(dy or 0.0)
            if not (math.isfinite(rdx) and math.isfinite(rdy)):
                raise ValueError("Relative motion deltas must be finite")
            self._send_inputs(
                [self._make_mouse_input(MOUSEEVENTF_MOVE, dx=int(round(rdx)), dy=int(round(rdy)))]
            )
            return {"mode": "relative", "dx": rdx, "dy": rdy, "monitor": monitor}

        if x is None or y is None:
            raise ValueError("Provide either (x, y) or (dx, dy)")
        gx, gy = self._global_xy(mon, x, y)
        vx, vy, vw, vh = self._virtual_rect()
        abs_flags = MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK

        if smooth and self._last_pointer and duration_ms > 0:
            sx = int(round(self._last_pointer["global_x"]))
            sy = int(round(self._last_pointer["global_y"]))
            count = max(2, min(120, int(steps)))
            interval = max(0.0, (duration_ms / 1000.0) / count)
            for i in range(1, count + 1):
                t = i / count
                ix = sx + (gx - sx) * t
                iy = sy + (gy - sy) * t
                nx, ny = normalize_virtual_screen_xy(ix, iy, vx, vy, vw, vh)
                self._send_inputs([self._make_mouse_input(abs_flags, dx=nx, dy=ny)])
                if i < count and interval > 0:
                    time.sleep(interval)
        else:
            nx, ny = normalize_virtual_screen_xy(gx, gy, vx, vy, vw, vh)
            self._send_inputs([self._make_mouse_input(abs_flags, dx=nx, dy=ny)])

        self._last_pointer = {
            "monitor": monitor,
            "x": gx - mon.origin_x,
            "y": gy - mon.origin_y,
            "global_x": gx,
            "global_y": gy,
        }
        return {"mode": "absolute", "monitor": monitor, "x": gx - mon.origin_x, "y": gy - mon.origin_y}

    def button(self, *, button: str = "left", action: str = "down") -> dict[str, Any]:
        self._require_monitor(0)
        act = action.strip().lower()
        if act not in ("down", "up"):
            raise ValueError(f"Unknown button action {action!r}. Valid: down, up")
        pressed = act == "down"
        flags, data = mouse_button_flags(button, pressed)
        self._send_inputs([self._make_mouse_input(flags, mouse_data=data)])
        key = button.strip().lower()
        if pressed:
            self._pressed_buttons.add(key)
        else:
            self._pressed_buttons.discard(key)
        return {"button": button, "action": act}

    def click(
        self,
        *,
        x: float | None = None,
        y: float | None = None,
        monitor: int = 0,
        button: str = "left",
        clicks: int = 1,
        hold_ms: int = 15,
        interval_ms: int = 40,
    ) -> dict[str, Any]:
        moved = None
        if x is not None and y is not None:
            moved = self.move(x=x, y=y, monitor=monitor)
            time.sleep(0.01)
        else:
            self._require_monitor(monitor)

        down_f, data = mouse_button_flags(button, True)
        up_f, _ = mouse_button_flags(button, False)
        n = max(1, min(5, int(clicks)))
        hold_s = max(0.005, min(2.0, hold_ms / 1000.0))
        gap_s = max(0.01, min(1.0, interval_ms / 1000.0))
        for i in range(n):
            self._send_inputs([self._make_mouse_input(down_f, mouse_data=data)])
            self._pressed_buttons.add(button.strip().lower())
            try:
                time.sleep(hold_s)
            finally:
                self._send_inputs([self._make_mouse_input(up_f, mouse_data=data)])
                self._pressed_buttons.discard(button.strip().lower())
            if i + 1 < n:
                time.sleep(gap_s)
        return {"button": button, "clicks": n, "monitor": monitor, "position": moved or self._last_pointer}

    def drag(
        self,
        *,
        start_x: float,
        start_y: float,
        end_x: float,
        end_y: float,
        monitor: int = 0,
        button: str = "left",
        duration_ms: int = 150,
        steps: int = 10,
    ) -> dict[str, Any]:
        mon = self._require_monitor(monitor)
        sx, sy = self._global_xy(mon, start_x, start_y)
        ex, ey = self._global_xy(mon, end_x, end_y)
        vx, vy, vw, vh = self._virtual_rect()
        abs_flags = MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK
        down_f, data = mouse_button_flags(button, True)
        up_f, _ = mouse_button_flags(button, False)

        self.move(x=start_x, y=start_y, monitor=monitor)
        time.sleep(0.03)
        btn_key = button.strip().lower()
        self._send_inputs([self._make_mouse_input(down_f, mouse_data=data)])
        self._pressed_buttons.add(btn_key)
        try:
            count = max(2, min(120, int(steps)))
            interval = max(0.005, (max(0, duration_ms) / 1000.0) / count)
            for i in range(1, count + 1):
                t = i / count
                ix = sx + (ex - sx) * t
                iy = sy + (ey - sy) * t
                nx, ny = normalize_virtual_screen_xy(ix, iy, vx, vy, vw, vh)
                self._send_inputs([self._make_mouse_input(abs_flags, dx=nx, dy=ny)])
                time.sleep(interval)
        finally:
            self._send_inputs([self._make_mouse_input(up_f, mouse_data=data)])
            self._pressed_buttons.discard(btn_key)

        self._last_pointer = {
            "monitor": monitor,
            "x": ex - mon.origin_x,
            "y": ey - mon.origin_y,
            "global_x": ex,
            "global_y": ey,
        }
        return {
            "button": button,
            "monitor": monitor,
            "start": {"x": sx - mon.origin_x, "y": sy - mon.origin_y},
            "end": {"x": ex - mon.origin_x, "y": ey - mon.origin_y},
        }

    def scroll(
        self,
        *,
        dy: float = 0.0,
        dx: float = 0.0,
        x: float | None = None,
        y: float | None = None,
        monitor: int = 0,
        smooth: bool = False,
    ) -> dict[str, Any]:
        del smooth
        if not (math.isfinite(dx) and math.isfinite(dy)):
            raise ValueError("Scroll deltas must be finite")
        if x is not None and y is not None:
            self.move(x=x, y=y, monitor=monitor)
            time.sleep(0.02)
        else:
            self._require_monitor(monitor)

        events: list[INPUT] = []
        if dy != 0:
            events.append(self._make_mouse_input(MOUSEEVENTF_WHEEL, mouse_data=_wheel_mouse_data(dy, True)))
        if dx != 0:
            events.append(self._make_mouse_input(MOUSEEVENTF_HWHEEL, mouse_data=_wheel_mouse_data(dx, False)))
        self._send_inputs(events)
        return {"monitor": monitor, "dx": dx, "dy": dy}

    def key_combo(
        self,
        *,
        combo: str,
        action: str = "tap",
        hold_ms: int = 20,
    ) -> dict[str, Any]:
        self._require_monitor(0)
        vks = parse_windows_combo(combo)
        act = action.strip().lower()
        if act not in ("tap", "down", "up"):
            raise ValueError(f"Unknown key action {action!r}. Valid: tap, down, up")

        if act == "down":
            for vk in vks:
                self._send_inputs([self._make_key_input(vk, True)])
                self._pressed_vks.add(vk)
        elif act == "up":
            for vk in reversed(vks):
                self._send_inputs([self._make_key_input(vk, False)])
                self._pressed_vks.discard(vk)
        else:
            pressed_so_far: list[int] = []
            try:
                for vk in vks:
                    self._send_inputs([self._make_key_input(vk, True)])
                    pressed_so_far.append(vk)
                    self._pressed_vks.add(vk)
                    if len(vks) > 1:
                        time.sleep(0.012)
                time.sleep(max(0.005, min(2.0, hold_ms / 1000.0)))
            finally:
                for vk in reversed(pressed_so_far):
                    try:
                        self._send_inputs([self._make_key_input(vk, False)])
                    except Exception:
                        pass
                    self._pressed_vks.discard(vk)
                    if len(pressed_so_far) > 1:
                        time.sleep(0.008)

        return {"combo": combo, "action": act, "vks": vks}

    def _open_clipboard(self) -> None:
        u = self._ensure_api().user32
        for _ in range(10):
            if u.OpenClipboard(None):
                return
            time.sleep(0.015)
        raise RuntimeError("Failed to open Windows clipboard")

    def clipboard_get(self) -> dict[str, Any]:
        api = self._ensure_api()
        u, k = api.user32, api.kernel32
        self._open_clipboard()
        try:
            handle = u.GetClipboardData(CF_UNICODETEXT)
            if not handle:
                return {"text": "", "available": False}
            ptr = k.GlobalLock(handle)
            if not ptr:
                return {"text": "", "available": False}
            try:
                text = ctypes.wstring_at(ptr)
                return {"text": text, "available": True}
            finally:
                k.GlobalUnlock(handle)
        finally:
            u.CloseClipboard()

    def clipboard_set(self, *, text: str) -> dict[str, Any]:
        api = self._ensure_api()
        u, k = api.user32, api.kernel32
        encoded = text.encode("utf-16-le") + b"\x00\x00"
        self._open_clipboard()
        try:
            u.EmptyClipboard()
            hmem = k.GlobalAlloc(GMEM_MOVEABLE, len(encoded))
            if not hmem:
                raise RuntimeError("Win32 GlobalAlloc failed")
            ptr = k.GlobalLock(hmem)
            if not ptr:
                k.GlobalFree(hmem)
                raise RuntimeError("Win32 GlobalLock failed")
            try:
                ctypes.memmove(ptr, encoded, len(encoded))
            finally:
                k.GlobalUnlock(hmem)
            if not u.SetClipboardData(CF_UNICODETEXT, hmem):
                k.GlobalFree(hmem)
                raise RuntimeError("Win32 SetClipboardData failed")
            return {"length": len(text), "ok": True}
        finally:
            u.CloseClipboard()

    def type_text(
        self,
        *,
        text: str,
        method: str = "auto",
        paste_shortcut: str = "ctrl+v",
        restore_clipboard: bool = True,
        press_enter: bool = False,
        delay_ms: int = 0,
    ) -> dict[str, Any]:
        self._require_monitor(0)
        m = method.strip().lower()
        if m not in ("auto", "keysym", "clipboard"):
            raise ValueError(f"Unknown typing method {method!r}. Valid: auto, keysym, clipboard")

        clipboard_restored: bool | None = None
        if m == "clipboard":
            prev_info = self.clipboard_get() if restore_clipboard else {"available": False, "text": ""}
            self.clipboard_set(text=text)
            time.sleep(0.02)
            self.key_combo(combo=paste_shortcut, action="tap")
            if restore_clipboard and prev_info["available"]:
                time.sleep(0.15)
                try:
                    self.clipboard_set(text=prev_info["text"])
                    clipboard_restored = True
                except Exception:
                    clipboard_restored = False
            elif restore_clipboard:
                clipboard_restored = False
            used = "clipboard"
        else:
            # KEYEVENTF_UNICODE types ASCII, Cyrillic, and emoji directly without
            # depending on keyboard layout or clobbering the user's clipboard.
            units = text_to_utf16_units(text)
            delay_s = max(0.0, min(0.2, delay_ms / 1000.0))
            if delay_s == 0.0:
                # Batch events into chunks of 256 INPUT structs for instant typing.
                batch: list[INPUT] = []
                i = 0
                while i < len(units):
                    unit = units[i]
                    if unit == 0x000A:
                        batch.extend([self._make_key_input(0x0D, True), self._make_key_input(0x0D, False)])
                    elif unit == 0x0009:
                        batch.extend([self._make_key_input(0x09, True), self._make_key_input(0x09, False)])
                    elif 0xD800 <= unit <= 0xDBFF and i + 1 < len(units) and 0xDC00 <= units[i + 1] <= 0xDFFF:
                        low = units[i + 1]
                        batch.extend([
                            self._make_unicode_input(unit, True),
                            self._make_unicode_input(low, True),
                            self._make_unicode_input(unit, False),
                            self._make_unicode_input(low, False),
                        ])
                        i += 1
                    else:
                        batch.extend([
                            self._make_unicode_input(unit, True),
                            self._make_unicode_input(unit, False),
                        ])
                    if len(batch) >= 256:
                        self._send_inputs(batch)
                        batch.clear()
                    i += 1
                if batch:
                    self._send_inputs(batch)
            else:
                i = 0
                while i < len(units):
                    unit = units[i]
                    if unit == 0x000A:  # \n
                        self._send_inputs([self._make_key_input(0x0D, True), self._make_key_input(0x0D, False)])
                    elif unit == 0x0009:  # \t
                        self._send_inputs([self._make_key_input(0x09, True), self._make_key_input(0x09, False)])
                    elif 0xD800 <= unit <= 0xDBFF and i + 1 < len(units) and 0xDC00 <= units[i + 1] <= 0xDFFF:
                        low = units[i + 1]
                        self._send_inputs([
                            self._make_unicode_input(unit, True),
                            self._make_unicode_input(low, True),
                            self._make_unicode_input(unit, False),
                            self._make_unicode_input(low, False),
                        ])
                        i += 1
                    else:
                        self._send_inputs([
                            self._make_unicode_input(unit, True),
                            self._make_unicode_input(unit, False),
                        ])
                    time.sleep(delay_s)
                    i += 1
            used = "unicode"

        if press_enter:
            time.sleep(0.01)
            self.key_combo(combo="Return", action="tap")

        res: dict[str, Any] = {
            "length": len(text),
            "method_used": used,
            "press_enter": press_enter,
        }
        if used == "clipboard":
            res["paste_shortcut"] = paste_shortcut
            res["clipboard_restored"] = clipboard_restored
        return res
