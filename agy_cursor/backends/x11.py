"""Linux X11 backend using xrandr, scrot/import/ffmpeg, xdotool, and xclip/xsel."""

from __future__ import annotations

import io
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
from typing import Any

from PIL import Image, ImageGrab

from .. import imaging, keymap
from . import base
from .base import MonitorInfo

_XRANDR_RE = re.compile(
    r"^(?P<name>\S+)\s+connected(?:\s+primary)?\s+"
    r"(?P<w>\d+)x(?P<h>\d+)\+(?P<x>-?\d+)\+(?P<y>-?\d+)"
)

_XDOTOOL_BUTTONS: dict[str, str] = {
    "left": "1",
    "lmb": "1",
    "middle": "2",
    "mmb": "2",
    "right": "3",
    "rmb": "3",
    "back": "8",
    "side": "8",
    "forward": "9",
    "extra": "9",
}

_XDOTOOL_KEY_MAP: dict[str, str] = {
    "ctrl": "ctrl",
    "control": "ctrl",
    "lctrl": "Control_L",
    "ctrl_l": "Control_L",
    "control_l": "Control_L",
    "rctrl": "Control_R",
    "ctrl_r": "Control_R",
    "control_r": "Control_R",
    "shift": "shift",
    "lshift": "Shift_L",
    "shift_l": "Shift_L",
    "rshift": "Shift_R",
    "shift_r": "Shift_R",
    "alt": "alt",
    "lalt": "Alt_L",
    "alt_l": "Alt_L",
    "ralt": "Alt_R",
    "alt_r": "Alt_R",
    "altgr": "ISO_Level3_Shift",
    "super": "super",
    "meta": "super",
    "win": "super",
    "cmd": "super",
    "logo": "super",
    "lsuper": "Super_L",
    "super_l": "Super_L",
    "rsuper": "Super_R",
    "super_r": "Super_R",
    "enter": "Return",
    "return": "Return",
    "ret": "Return",
    "esc": "Escape",
    "escape": "Escape",
    "bs": "BackSpace",
    "backspace": "BackSpace",
    "tab": "Tab",
    "space": "space",
    "spacebar": "space",
    "del": "Delete",
    "delete": "Delete",
    "ins": "Insert",
    "insert": "Insert",
    "home": "Home",
    "end": "End",
    "up": "Up",
    "down": "Down",
    "left": "Left",
    "right": "Right",
    "pageup": "Prior",
    "page_up": "Prior",
    "pgup": "Prior",
    "prior": "Prior",
    "pagedown": "Next",
    "page_down": "Next",
    "pgdn": "Next",
    "next": "Next",
    "capslock": "Caps_Lock",
    "caps_lock": "Caps_Lock",
    "print": "Print",
    "printscreen": "Print",
    "prtsc": "Print",
    "sysrq": "Print",
    "menu": "Menu",
}


def parse_xrandr_output(output: str) -> list[MonitorInfo]:
    monitors: list[MonitorInfo] = []
    for line in output.splitlines():
        m = _XRANDR_RE.match(line.strip())
        if not m:
            continue
        idx = len(monitors)
        w = int(m.group("w"))
        h = int(m.group("h"))
        monitors.append(
            MonitorInfo(
                index=idx,
                name=m.group("name"),
                origin_x=int(m.group("x")),
                origin_y=int(m.group("y")),
                logical_w=w,
                logical_h=h,
                buffer_w=w,
                buffer_h=h,
                has_frame=True,
            )
        )
    return monitors


def format_xdotool_combo(combo: str) -> str:
    if combo == "+":
        return "plus"
    if combo == " ":
        return "space"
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
    mapped: list[str] = []
    for p in parts:
        low = p.lower()
        if low in _XDOTOOL_KEY_MAP:
            mapped.append(_XDOTOOL_KEY_MAP[low])
        elif re.fullmatch(r"f([1-9]|1[0-2])", low):
            mapped.append(low.upper())
        else:
            mapped.append(p)
    return "+".join(mapped)


class X11Backend:
    """Linux X11 desktop control backend."""

    name = "x11"

    def __init__(self) -> None:
        self._monitors: list[MonitorInfo] = []
        self._last_pointer: dict[str, Any] | None = None
        self._started_at: float | None = None
        self._last_error: str | None = None

    def _run(self, cmd: list[str], timeout: float = 10.0) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(cmd, capture_output=True, timeout=timeout, check=False)

    def _detect_monitors(self) -> list[MonitorInfo]:
        if shutil.which("xrandr"):
            proc = self._run(["xrandr", "--query"], timeout=5.0)
            if proc.returncode == 0:
                mons = parse_xrandr_output(proc.stdout.decode("utf-8", errors="replace"))
                if mons:
                    return mons
        if shutil.which("xdotool"):
            proc = self._run(["xdotool", "getdisplaygeometry"], timeout=5.0)
            if proc.returncode == 0:
                parts = proc.stdout.decode("utf-8", errors="replace").split()
                if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                    w, h = int(parts[0]), int(parts[1])
                    return [
                        MonitorInfo(
                            index=0,
                            name="x11-default",
                            origin_x=0,
                            origin_y=0,
                            logical_w=w,
                            logical_h=h,
                            buffer_w=w,
                            buffer_h=h,
                            has_frame=True,
                        )
                    ]
        return []

    def _require_monitor(self, monitor: int) -> MonitorInfo:
        if not self._monitors:
            self.connect()
        if not self._monitors:
            raise RuntimeError("No X11 monitors detected (check DISPLAY and xrandr)")
        if monitor < 0 or monitor >= len(self._monitors):
            raise ValueError(f"Monitor index {monitor} out of range (0..{len(self._monitors) - 1})")
        return self._monitors[monitor]

    def _global_xy(self, mon: MonitorInfo, x: float, y: float) -> tuple[int, int]:
        if not (math.isfinite(x) and math.isfinite(y)):
            raise ValueError(f"Coordinates must be finite, got ({x}, {y})")
        lx = max(0.0, min(float(max(0, mon.logical_w - 1)), float(x)))
        ly = max(0.0, min(float(max(0, mon.logical_h - 1)), float(y)))
        return (int(round(mon.origin_x + lx)), int(round(mon.origin_y + ly)))

    def connect(self, reset_token: bool = False, timeout: float = 120.0) -> dict[str, Any]:
        del reset_token, timeout
        if not os.environ.get("DISPLAY"):
            raise RuntimeError("DISPLAY is not set; X11 backend requires an X11 display.")
        if not shutil.which("xdotool"):
            raise RuntimeError("xdotool is not installed (run `agy-cursor doctor` for install commands).")
        self._monitors = self._detect_monitors()
        if not self._monitors:
            img = self._grab_raw_image(None)
            self._monitors = [
                MonitorInfo(
                    index=0,
                    name="x11-default",
                    origin_x=0,
                    origin_y=0,
                    logical_w=img.width,
                    logical_h=img.height,
                    buffer_w=img.width,
                    buffer_h=img.height,
                    has_frame=True,
                )
            ]
        self._started_at = time.time()
        return self.status()

    def disconnect(self) -> dict[str, Any]:
        self._started_at = None
        return self.status()

    def shutdown(self) -> None:
        self.disconnect()

    def status(self) -> dict[str, Any]:
        return {
            "backend": self.name,
            "connected": bool(self._monitors),
            "connecting": False,
            "cursor_mode": "EMBEDDED" if shutil.which("scrot") else "UNKNOWN",
            "has_restore_token": False,
            "started_at": self._started_at,
            "last_error": self._last_error,
            "last_pointer": self._last_pointer,
            "pressed_buttons": [],
            "pressed_keys_count": 0,
            "monitors": [m.to_info_dict() for m in self._monitors],
        }

    def _grab_raw_image(self, mon: MonitorInfo | None) -> Image.Image:
        scrot = shutil.which("scrot")
        if scrot:
            with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tf:
                tmp_path = tf.name
            try:
                cmd = [scrot, "-o", "-p"]
                if mon is not None:
                    cmd += ["-a", f"{mon.origin_x},{mon.origin_y},{mon.logical_w},{mon.logical_h}"]
                cmd.append(tmp_path)
                proc = self._run(cmd, timeout=10.0)
                if proc.returncode == 0 and os.path.getsize(tmp_path) > 0:
                    with Image.open(tmp_path) as im:
                        return im.convert("RGB")
            finally:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

        im_import = shutil.which("import")
        if im_import:
            cmd = [im_import, "-window", "root"]
            if mon is not None:
                cmd += ["-crop", f"{mon.logical_w}x{mon.logical_h}+{mon.origin_x}+{mon.origin_y}"]
            cmd.append("png:-")
            proc = self._run(cmd, timeout=10.0)
            if proc.returncode == 0 and proc.stdout:
                with Image.open(io.BytesIO(proc.stdout)) as im:
                    return im.convert("RGB")

        ffmpeg = shutil.which("ffmpeg")
        if ffmpeg and os.environ.get("DISPLAY"):
            display = os.environ["DISPLAY"]
            src = f"{display}+{mon.origin_x},{mon.origin_y}" if mon else display
            cmd = [ffmpeg, "-y", "-loglevel", "error", "-f", "x11grab"]
            if mon is not None:
                cmd += ["-video_size", f"{mon.logical_w}x{mon.logical_h}"]
            cmd += ["-i", src, "-frames:v", "1", "-f", "image2pipe", "-vcodec", "png", "-"]
            proc = self._run(cmd, timeout=10.0)
            if proc.returncode == 0 and proc.stdout:
                with Image.open(io.BytesIO(proc.stdout)) as im:
                    return im.convert("RGB")

        try:
            bbox = (
                (mon.origin_x, mon.origin_y, mon.origin_x + mon.logical_w, mon.origin_y + mon.logical_h)
                if mon is not None
                else None
            )
            return ImageGrab.grab(bbox=bbox, all_screens=True).convert("RGB")
        except Exception as exc:
            raise RuntimeError(
                "No working X11 screenshot tool found. Install scrot or ImageMagick import."
            ) from exc

    def capture(
        self,
        *,
        monitor: int = 0,
        fmt: str = "jpeg",
        quality: int = 82,
        max_width: int = 1440,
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

    def _xdotool(self, args: list[str]) -> None:
        proc = self._run(["xdotool", *args], timeout=10.0)
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"xdotool {' '.join(args)} failed: {err}")

    def move(
        self,
        *,
        x: float | None = None,
        y: float | None = None,
        dx: float | None = None,
        dy: float | None = None,
        monitor: int = 0,
        smooth: bool = False,
        duration_ms: int = 200,
        steps: int = 12,
    ) -> dict[str, Any]:
        mon = self._require_monitor(monitor)
        if dx is not None or dy is not None:
            rdx = float(dx or 0.0)
            rdy = float(dy or 0.0)
            if not (math.isfinite(rdx) and math.isfinite(rdy)):
                raise ValueError("Relative motion deltas must be finite")
            self._xdotool(["mousemove_relative", "--", str(int(round(rdx))), str(int(round(rdy)))])
            return {"mode": "relative", "dx": rdx, "dy": rdy, "monitor": monitor}

        if x is None or y is None:
            raise ValueError("Provide either (x, y) or (dx, dy)")
        gx, gy = self._global_xy(mon, x, y)
        if smooth and self._last_pointer and duration_ms > 0:
            sx = int(round(self._last_pointer["global_x"]))
            sy = int(round(self._last_pointer["global_y"]))
            count = max(2, min(120, int(steps)))
            interval = max(0.0, (duration_ms / 1000.0) / count)
            for i in range(1, count + 1):
                t = i / count
                ix = int(round(sx + (gx - sx) * t))
                iy = int(round(sy + (gy - sy) * t))
                self._xdotool(["mousemove", "--sync", str(ix), str(iy)])
                if i < count and interval > 0:
                    time.sleep(interval)
        else:
            self._xdotool(["mousemove", "--sync", str(gx), str(gy)])

        self._last_pointer = {
            "monitor": monitor,
            "x": gx - mon.origin_x,
            "y": gy - mon.origin_y,
            "global_x": gx,
            "global_y": gy,
        }
        return {"mode": "absolute", "monitor": monitor, "x": gx - mon.origin_x, "y": gy - mon.origin_y}

    def button(self, *, button: str = "left", action: str = "down") -> dict[str, Any]:
        btn = _XDOTOOL_BUTTONS.get(button.strip().lower())
        if btn is None:
            raise ValueError(f"Unknown mouse button {button!r}")
        act = action.strip().lower()
        if act == "down":
            self._xdotool(["mousedown", btn])
        elif act == "up":
            self._xdotool(["mouseup", btn])
        else:
            raise ValueError(f"Unknown button action {action!r}. Valid: down, up")
        return {"button": button, "action": act}

    def click(
        self,
        *,
        x: float | None = None,
        y: float | None = None,
        monitor: int = 0,
        button: str = "left",
        clicks: int = 1,
        hold_ms: int = 25,
        interval_ms: int = 60,
    ) -> dict[str, Any]:
        del hold_ms
        moved = None
        if x is not None and y is not None:
            moved = self.move(x=x, y=y, monitor=monitor)
        else:
            self._require_monitor(monitor)
        btn = _XDOTOOL_BUTTONS.get(button.strip().lower())
        if btn is None:
            raise ValueError(f"Unknown mouse button {button!r}")
        n = max(1, min(5, int(clicks)))
        self._xdotool(["click", "--repeat", str(n), "--delay", str(max(10, int(interval_ms))), btn])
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
        duration_ms: int = 300,
        steps: int = 18,
    ) -> dict[str, Any]:
        mon = self._require_monitor(monitor)
        btn = _XDOTOOL_BUTTONS.get(button.strip().lower())
        if btn is None:
            raise ValueError(f"Unknown mouse button {button!r}")
        sx, sy = self._global_xy(mon, start_x, start_y)
        ex, ey = self._global_xy(mon, end_x, end_y)
        self._xdotool(["mousemove", "--sync", str(sx), str(sy)])
        self._xdotool(["mousedown", btn])
        try:
            count = max(2, min(120, int(steps)))
            interval = max(0.005, (max(0, duration_ms) / 1000.0) / count)
            for i in range(1, count + 1):
                t = i / count
                ix = int(round(sx + (ex - sx) * t))
                iy = int(round(sy + (ey - sy) * t))
                self._xdotool(["mousemove", str(ix), str(iy)])
                time.sleep(interval)
        finally:
            self._xdotool(["mouseup", btn])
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
        if x is not None and y is not None:
            self.move(x=x, y=y, monitor=monitor)
        else:
            self._require_monitor(monitor)
        v = int(round(dy))
        h = int(round(dx))
        if v > 0:
            self._xdotool(["click", "--repeat", str(v), "--delay", "20", "5"])
        elif v < 0:
            self._xdotool(["click", "--repeat", str(-v), "--delay", "20", "4"])
        if h > 0:
            self._xdotool(["click", "--repeat", str(h), "--delay", "20", "7"])
        elif h < 0:
            self._xdotool(["click", "--repeat", str(-h), "--delay", "20", "6"])
        return {"monitor": monitor, "dx": dx, "dy": dy}

    def key_combo(
        self,
        *,
        combo: str,
        action: str = "tap",
        hold_ms: int = 20,
    ) -> dict[str, Any]:
        del hold_ms
        self._require_monitor(0)
        xcombo = format_xdotool_combo(combo)
        act = action.strip().lower()
        if act == "tap":
            self._xdotool(["key", "--clearmodifiers", xcombo])
        elif act == "down":
            self._xdotool(["keydown", xcombo])
        elif act == "up":
            self._xdotool(["keyup", xcombo])
        else:
            raise ValueError(f"Unknown key action {action!r}. Valid: tap, down, up")
        return {"combo": combo, "xdotool": xcombo, "action": act}

    def type_text(
        self,
        *,
        text: str,
        method: str = "auto",
        paste_shortcut: str = "ctrl+v",
        restore_clipboard: bool = True,
        press_enter: bool = False,
        delay_ms: int = 8,
    ) -> dict[str, Any]:
        self._require_monitor(0)
        use_clip = keymap.should_use_clipboard(text, method)
        if use_clip and base.detect_clipboard_tool("x11") is None:
            if method.strip().lower() == "clipboard":
                raise RuntimeError("xclip or xsel is required for clipboard typing mode")
            use_clip = False

        clipboard_restored: bool | None = None
        if use_clip:
            previous = base.clipboard_read("x11") if restore_clipboard else None
            base.clipboard_write(text, "x11")
            time.sleep(0.04)
            self.key_combo(combo=paste_shortcut, action="tap")
            if restore_clipboard and previous is not None:
                time.sleep(0.25)
                try:
                    base.clipboard_write(previous, "x11")
                    clipboard_restored = True
                except Exception:
                    clipboard_restored = False
            elif restore_clipboard:
                clipboard_restored = False
        else:
            self._xdotool(["type", "--clearmodifiers", "--delay", str(max(0, int(delay_ms))), "--", text])

        if press_enter:
            self.key_combo(combo="Return", action="tap")

        res: dict[str, Any] = {
            "length": len(text),
            "method_used": "clipboard" if use_clip else "xdotool",
            "press_enter": press_enter,
        }
        if use_clip:
            res["paste_shortcut"] = paste_shortcut
            res["clipboard_restored"] = clipboard_restored
        return res

    def clipboard_get(self) -> dict[str, Any]:
        text = base.clipboard_read("x11")
        return {"text": text if text is not None else "", "available": text is not None}

    def clipboard_set(self, *, text: str) -> dict[str, Any]:
        base.clipboard_write(text, "x11")
        return {"length": len(text), "ok": True}
