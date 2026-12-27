"""wlroots Wayland backend (Sway, Hyprland, River, Niri) via grim + ydotool/wtype."""

from __future__ import annotations

import io
import json
import math
import shutil
import subprocess
import time
from typing import Any

from PIL import Image

from .. import imaging, keymap
from . import base
from .base import MonitorInfo

# ydotool 1.x mouse button masks
_YDOTOOL_BUTTONS: dict[str, int] = {
    "left": 0x00,
    "lmb": 0x00,
    "right": 0x01,
    "rmb": 0x01,
    "middle": 0x02,
    "mmb": 0x02,
    "side": 0x03,
    "back": 0x03,
    "extra": 0x04,
    "forward": 0x04,
}


def parse_wlr_randr_json(raw: str) -> list[MonitorInfo]:
    data = json.loads(raw)
    monitors: list[MonitorInfo] = []
    for item in data:
        if not item.get("enabled", True):
            continue
        pos = item.get("position") or {}
        modes = item.get("modes") or []
        cur_mode = next((m for m in modes if m.get("current")), modes[0] if modes else {})
        scale = float(item.get("scale", 1.0) or 1.0)
        pw = int(cur_mode.get("width", 0))
        ph = int(cur_mode.get("height", 0))
        lw = int(round(pw / scale)) if scale > 0 and pw > 0 else pw
        lh = int(round(ph / scale)) if scale > 0 and ph > 0 else ph
        monitors.append(
            MonitorInfo(
                index=len(monitors),
                name=str(item.get("name", f"output-{len(monitors)}")),
                origin_x=int(pos.get("x", 0)),
                origin_y=int(pos.get("y", 0)),
                logical_w=lw,
                logical_h=lh,
                buffer_w=pw,
                buffer_h=ph,
                has_frame=True,
            )
        )
    return monitors


def parse_hyprctl_monitors_json(raw: str) -> list[MonitorInfo]:
    data = json.loads(raw)
    monitors: list[MonitorInfo] = []
    for item in data:
        scale = float(item.get("scale", 1.0) or 1.0)
        pw = int(item.get("width", 0))
        ph = int(item.get("height", 0))
        lw = int(round(pw / scale)) if scale > 0 and pw > 0 else pw
        lh = int(round(ph / scale)) if scale > 0 and ph > 0 else ph
        monitors.append(
            MonitorInfo(
                index=len(monitors),
                name=str(item.get("name", f"output-{len(monitors)}")),
                origin_x=int(item.get("x", 0)),
                origin_y=int(item.get("y", 0)),
                logical_w=lw,
                logical_h=lh,
                buffer_w=pw,
                buffer_h=ph,
                has_frame=True,
            )
        )
    return monitors


class WlrootsBackend:
    """wlroots compositor backend (Sway, Hyprland, River, Niri, labwc)."""

    name = "wlroots"

    def __init__(self) -> None:
        self._monitors: list[MonitorInfo] = []
        self._last_pointer: dict[str, Any] | None = None
        self._started_at: float | None = None

    def _run(self, cmd: list[str], timeout: float = 10.0) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(cmd, capture_output=True, timeout=timeout, check=False)

    def _detect_monitors(self) -> list[MonitorInfo]:
        if shutil.which("wlr-randr"):
            proc = self._run(["wlr-randr", "--json"], timeout=5.0)
            if proc.returncode == 0 and proc.stdout.strip():
                try:
                    mons = parse_wlr_randr_json(proc.stdout.decode("utf-8"))
                    if mons:
                        return mons
                except Exception:
                    pass
        if shutil.which("hyprctl"):
            proc = self._run(["hyprctl", "monitors", "-j"], timeout=5.0)
            if proc.returncode == 0 and proc.stdout.strip():
                try:
                    mons = parse_hyprctl_monitors_json(proc.stdout.decode("utf-8"))
                    if mons:
                        return mons
                except Exception:
                    pass
        if shutil.which("swaymsg"):
            proc = self._run(["swaymsg", "-t", "get_outputs"], timeout=5.0)
            if proc.returncode == 0 and proc.stdout.strip():
                try:
                    raw = json.loads(proc.stdout.decode("utf-8"))
                    mons: list[MonitorInfo] = []
                    for item in raw:
                        if not item.get("active", True):
                            continue
                        rect = item.get("rect") or {}
                        mode = item.get("current_mode") or {}
                        mons.append(
                            MonitorInfo(
                                index=len(mons),
                                name=str(item.get("name", f"output-{len(mons)}")),
                                origin_x=int(rect.get("x", 0)),
                                origin_y=int(rect.get("y", 0)),
                                logical_w=int(rect.get("width", 0)),
                                logical_h=int(rect.get("height", 0)),
                                buffer_w=int(mode.get("width", 0)),
                                buffer_h=int(mode.get("height", 0)),
                                has_frame=True,
                            )
                        )
                    if mons:
                        return mons
                except Exception:
                    pass
        return []

    def _require_monitor(self, monitor: int) -> MonitorInfo:
        if not self._monitors:
            self.connect()
        if monitor < 0 or monitor >= len(self._monitors):
            raise ValueError(f"Monitor index {monitor} out of range (0..{len(self._monitors) - 1})")
        return self._monitors[monitor]

    def _require_ydotool(self) -> None:
        if not shutil.which("ydotool"):
            raise RuntimeError(
                "ydotool is required for pointer control on wlroots compositors "
                "(ensure ydotoold is running as well)."
            )

    def _ydotool(self, args: list[str]) -> None:
        self._require_ydotool()
        proc = self._run(["ydotool", *args], timeout=10.0)
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(
                f"ydotool {' '.join(args)} failed: {err} (is ydotoold running with access to /dev/uinput?)"
            )

    def connect(self, reset_token: bool = False, timeout: float = 120.0) -> dict[str, Any]:
        del reset_token, timeout
        if not shutil.which("grim"):
            raise RuntimeError("grim is not installed (run `agy-cursor doctor` for install commands).")
        self._monitors = self._detect_monitors()
        if not self._monitors:
            raw = self._grab_raw_image(None)
            self._monitors = [
                MonitorInfo(
                    index=0,
                    name="default",
                    origin_x=0,
                    origin_y=0,
                    logical_w=raw.width,
                    logical_h=raw.height,
                    buffer_w=raw.width,
                    buffer_h=raw.height,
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
            "cursor_mode": "EMBEDDED",
            "has_restore_token": False,
            "started_at": self._started_at,
            "last_error": None,
            "last_pointer": self._last_pointer,
            "pressed_buttons": [],
            "pressed_keys_count": 0,
            "monitors": [m.to_info_dict() for m in self._monitors],
        }

    def _grab_raw_image(self, mon: MonitorInfo | None) -> Image.Image:
        cmd = ["grim", "-c"]
        if mon is not None and mon.name and mon.name != "default":
            cmd += ["-o", mon.name]
        cmd.append("-")
        proc = self._run(cmd, timeout=10.0)
        if proc.returncode != 0 or not proc.stdout:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"grim failed: {err}")
        with Image.open(io.BytesIO(proc.stdout)) as im:
            return im.convert("RGB")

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
        duration_ms: int = 200,
        steps: int = 12,
    ) -> dict[str, Any]:
        mon = self._require_monitor(monitor)
        if dx is not None or dy is not None:
            rdx = float(dx or 0.0)
            rdy = float(dy or 0.0)
            self._ydotool(["mousemove", "-x", str(int(round(rdx))), "-y", str(int(round(rdy)))])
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
                self._ydotool(["mousemove", "--absolute", "-x", str(ix), "-y", str(iy)])
                if i < count and interval > 0:
                    time.sleep(interval)
        else:
            self._ydotool(["mousemove", "--absolute", "-x", str(gx), "-y", str(gy)])
        self._last_pointer = {
            "monitor": monitor,
            "x": gx - mon.origin_x,
            "y": gy - mon.origin_y,
            "global_x": gx,
            "global_y": gy,
        }
        return {"mode": "absolute", "monitor": monitor, "x": gx - mon.origin_x, "y": gy - mon.origin_y}

    def button(self, *, button: str = "left", action: str = "down") -> dict[str, Any]:
        code = _YDOTOOL_BUTTONS.get(button.strip().lower())
        if code is None:
            raise ValueError(f"Unknown mouse button {button!r}")
        act = action.strip().lower()
        if act == "down":
            self._ydotool(["click", hex(0x40 | code)])
        elif act == "up":
            self._ydotool(["click", hex(0x80 | code)])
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
        moved = None
        if x is not None and y is not None:
            moved = self.move(x=x, y=y, monitor=monitor)
        else:
            self._require_monitor(monitor)
        code = _YDOTOOL_BUTTONS.get(button.strip().lower())
        if code is None:
            raise ValueError(f"Unknown mouse button {button!r}")
        n = max(1, min(5, int(clicks)))
        self._ydotool(
            [
                "click",
                "--repeat",
                str(n),
                "--next-delay",
                str(max(10, int(interval_ms))),
                hex(0xC0 | code),
            ]
        )
        del hold_ms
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
        code = _YDOTOOL_BUTTONS.get(button.strip().lower())
        if code is None:
            raise ValueError(f"Unknown mouse button {button!r}")
        sx, sy = self._global_xy(mon, start_x, start_y)
        ex, ey = self._global_xy(mon, end_x, end_y)
        self._ydotool(["mousemove", "--absolute", "-x", str(sx), "-y", str(sy)])
        self._ydotool(["click", hex(0x40 | code)])
        try:
            count = max(2, min(120, int(steps)))
            interval = max(0.005, (max(0, duration_ms) / 1000.0) / count)
            for i in range(1, count + 1):
                t = i / count
                ix = int(round(sx + (ex - sx) * t))
                iy = int(round(sy + (ey - sy) * t))
                self._ydotool(["mousemove", "--absolute", "-x", str(ix), "-y", str(iy)])
                time.sleep(interval)
        finally:
            self._ydotool(["click", hex(0x80 | code)])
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
        # In ydotool mousemove -w, positive Y scrolls up, so negate to match dy>0 = down.
        self._ydotool(
            ["mousemove", "--wheel", "-x", str(int(round(dx))), "-y", str(int(round(-dy)))]
        )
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
        specs = keymap.parse_combo(combo)
        evdev_specs = [s for s in specs if not s.is_keysym]
        if len(evdev_specs) == len(specs) and shutil.which("ydotool"):
            act = action.strip().lower()
            if act == "down":
                seq = [f"{s.code}:1" for s in evdev_specs]
            elif act == "up":
                seq = [f"{s.code}:0" for s in reversed(evdev_specs)]
            elif act == "tap":
                seq = [f"{s.code}:1" for s in evdev_specs] + [f"{s.code}:0" for s in reversed(evdev_specs)]
            else:
                raise ValueError(f"Unknown key action {action!r}. Valid: tap, down, up")
            self._ydotool(["key", *seq])
            return {"combo": combo, "action": act, "tool": "ydotool"}

        if shutil.which("wtype"):
            mods: list[str] = []
            keys: list[str] = []
            for s in specs:
                low = s.name.lower()
                if low in ("ctrl", "control", "lctrl", "ctrl_l", "control_l"):
                    mods += ["-M", "ctrl"]
                elif low in ("shift", "lshift", "shift_l"):
                    mods += ["-M", "shift"]
                elif low in ("alt", "lalt", "alt_l"):
                    mods += ["-M", "alt"]
                elif low in ("super", "meta", "win", "cmd", "logo", "super_l"):
                    mods += ["-M", "logo"]
                else:
                    keys += ["-k", s.name]
            proc = self._run(["wtype", *mods, *keys], timeout=5.0)
            if proc.returncode != 0:
                err = proc.stderr.decode("utf-8", errors="replace").strip()
                raise RuntimeError(f"wtype failed: {err}")
            return {"combo": combo, "action": action, "tool": "wtype"}

        raise RuntimeError(f"Cannot send key combo {combo!r} without ydotool or wtype.")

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
        if use_clip and base.detect_clipboard_tool("wayland") is None:
            if method.strip().lower() == "clipboard":
                raise RuntimeError("wl-clipboard is required for clipboard typing mode")
            use_clip = False

        clipboard_restored: bool | None = None
        if use_clip:
            previous = base.clipboard_read("wayland") if restore_clipboard else None
            base.clipboard_write(text, "wayland")
            time.sleep(0.04)
            self.key_combo(combo=paste_shortcut, action="tap")
            if restore_clipboard and previous is not None:
                time.sleep(0.25)
                try:
                    base.clipboard_write(previous, "wayland")
                    clipboard_restored = True
                except Exception:
                    clipboard_restored = False
            elif restore_clipboard:
                clipboard_restored = False
            used = "clipboard"
        elif shutil.which("wtype"):
            proc = self._run(["wtype", "-d", str(max(0, int(delay_ms))), "--", text], timeout=15.0)
            if proc.returncode != 0:
                raise RuntimeError(f"wtype failed: {proc.stderr.decode('utf-8', errors='replace')}")
            used = "wtype"
        else:
            self._ydotool(["type", "--key-delay", str(max(0, int(delay_ms))), "--", text])
            used = "ydotool"

        if press_enter:
            self.key_combo(combo="Return", action="tap")

        res: dict[str, Any] = {
            "length": len(text),
            "method_used": used,
            "press_enter": press_enter,
        }
        if use_clip:
            res["paste_shortcut"] = paste_shortcut
            res["clipboard_restored"] = clipboard_restored
        return res

    def clipboard_get(self) -> dict[str, Any]:
        text = base.clipboard_read("wayland")
        return {"text": text if text is not None else "", "available": text is not None}

    def clipboard_set(self, *, text: str) -> dict[str, Any]:
        base.clipboard_write(text, "wayland")
        return {"length": len(text), "ok": True}
