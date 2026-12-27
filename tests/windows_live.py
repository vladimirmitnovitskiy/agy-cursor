"""Live check of see/act on Windows: drives a real Win32 form through the MCP server.

    python tests/windows_live.py

Opens a small window for a few seconds. No mouse or keyboard input is generated.
"""

from __future__ import annotations

import ctypes
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

TITLE = "agy-cursor live test"


def run_form() -> None:
    """A plain Win32 form. Submit answers after 300 ms, like a page would."""
    u, k = ctypes.WinDLL("user32"), ctypes.WinDLL("kernel32")
    vp, uint = ctypes.c_void_p, ctypes.c_uint
    wndproc_t = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, vp, uint, ctypes.c_size_t, ctypes.c_ssize_t)

    class WNDCLASS(ctypes.Structure):
        _fields_ = [
            ("style", uint), ("proc", wndproc_t), ("cls", ctypes.c_int), ("wnd", ctypes.c_int),
            ("inst", vp), ("icon", vp), ("cursor", vp), ("brush", vp),
            ("menu", ctypes.c_wchar_p), ("name", ctypes.c_wchar_p),
        ]

    u.DefWindowProcW.argtypes = (vp, uint, ctypes.c_size_t, ctypes.c_ssize_t)
    u.DefWindowProcW.restype = ctypes.c_ssize_t
    u.CreateWindowExW.argtypes = (
        uint, ctypes.c_wchar_p, ctypes.c_wchar_p, uint, *(ctypes.c_int,) * 4, vp, vp, vp, vp
    )
    u.CreateWindowExW.restype = vp
    u.SetWindowTextW.argtypes = (vp, ctypes.c_wchar_p)
    u.GetWindowTextW.argtypes = (vp, ctypes.c_wchar_p, ctypes.c_int)
    u.SetTimer.argtypes = (vp, ctypes.c_size_t, uint, vp)
    u.KillTimer.argtypes = (vp, ctypes.c_size_t)
    u.DestroyWindow.argtypes = (vp,)
    u.SendMessageW.argtypes = (vp, uint, ctypes.c_size_t, ctypes.c_ssize_t)
    u.GetMessageW.argtypes = (vp, vp, uint, uint)
    u.DispatchMessageW.argtypes = u.TranslateMessage.argtypes = (vp,)
    k.GetModuleHandleW.argtypes = (ctypes.c_wchar_p,)
    k.GetModuleHandleW.restype = vp

    ctl: dict[str, int] = {}

    def proc(hwnd: int, msg: int, wp: int, lp: int) -> int:
        if msg == 0x0111 and wp & 0xFFFF == 100:  # WM_COMMAND from Submit
            u.SetTimer(hwnd, 1, 300, None)
            return 0
        if msg == 0x0111 and wp & 0xFFFF == 101:  # Close
            u.DestroyWindow(hwnd)
            return 0
        if msg == 0x0113:  # WM_TIMER
            u.KillTimer(hwnd, 1)
            buf = ctypes.create_unicode_buffer(256)
            u.GetWindowTextW(ctl["edit"], buf, 256)
            picked = next((n for n in ("Red", "Green") if u.SendMessageW(ctl[n], 0x00F0, 0, 0) == 1), "none")
            agreed = u.SendMessageW(ctl["Agree"], 0x00F0, 0, 0)
            u.SetWindowTextW(ctl["out"], f"Sent {picked} {agreed} {buf.value}")
            return 0
        if msg == 0x0002:
            u.PostQuitMessage(0)
            return 0
        return u.DefWindowProcW(hwnd, msg, wp, lp)

    cb = wndproc_t(proc)
    inst = k.GetModuleHandleW(None)
    wc = WNDCLASS(proc=cb, inst=inst, brush=16, name="AgyLiveForm")
    u.RegisterClassW(ctypes.byref(wc))
    main = u.CreateWindowExW(0, "AgyLiveForm", TITLE, 0x00CF0000 | 0x10000000, 80, 80, 420, 320, None, None, inst, None)

    def add(key: str, cls: str, text: str, style: int, y: int, cid: int = 0) -> None:
        ctl[key] = u.CreateWindowExW(0, cls, text, 0x50000000 | style, 10, y, 300, 24, main, cid or None, inst, None)

    add("label", "STATIC", "Your name", 0, 10)
    add("edit", "EDIT", "", 0x00810000, 36)
    add("Red", "BUTTON", "Red", 0x00030009, 70)
    add("Green", "BUTTON", "Green", 0x9, 96)
    add("Agree", "BUTTON", "Agree", 0x00030003, 122)
    add("submit", "BUTTON", "Submit", 0x00010000, 150, 100)
    add("close", "BUTTON", "Close form", 0x00010000, 180, 101)
    add("out", "STATIC", "Nothing yet", 0, 214)

    msg = ctypes.create_string_buffer(64)
    while u.GetMessageW(msg, None, 0, 0) > 0:
        u.TranslateMessage(msg)
        u.DispatchMessageW(msg)


def main() -> int:
    from agy_cursor.mcp_server import McpServer

    form = subprocess.Popen([sys.executable, __file__, "--form"])
    server = McpServer()
    failures = 0

    def tool(name: str, expect: str, **args: object) -> str:
        nonlocal failures
        start = time.perf_counter()
        content, is_error = server.call_tool(name, args)
        text = "\n".join(c.get("text", "<image>") for c in content)
        ok = not is_error and expect in text
        failures += not ok
        print(f"\n{'PASS' if ok else 'FAIL'} {name} [{(time.perf_counter() - start) * 1000:.0f} ms]\n{text}")
        return text

    try:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if any(w.title == TITLE for w in server._semantic.desktop.windows()):
                break
            time.sleep(0.1)
        time.sleep(0.5)
        tool("see", 'button "Submit"', window=TITLE)
        tool("see", 'radio "Red"', window=TITLE)
        tool("act", "Sent Green 1 Привет, 🎯", window=TITLE, steps=[
            {"do": "click", "name": "Green"},
            {"do": "click", "name": "Agree"},
            {"do": "type", "name": "Your name", "text": "Привет, 🎯"},
            {"do": "click", "name": "Submit"},
            {"do": "wait_for", "text": "Sent Green"},
        ])
        tool("act", "is closed", window=TITLE, steps=[{"do": "click", "name": "Close form"}])
    finally:
        form.kill()
    print(f"\n{failures} failed" if failures else "\nAll live checks passed")
    return 1 if failures else 0


if __name__ == "__main__":
    if "--form" in sys.argv:
        run_form()
        raise SystemExit(0)
    raise SystemExit(main())
