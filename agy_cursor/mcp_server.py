"""Zero-dependency stdio MCP server exposing Wayland screen & cursor control tools."""

from __future__ import annotations

import base64
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

from . import __version__, a11y, client, config, imaging, semantic

SUPPORTED_PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL_VERSION = "2025-03-26"

COORD_SPACE_PROP = {
    "type": "string",
    "enum": ["image", "logical", "normalized"],
    "description": (
        'Coordinate space: "image" (default; pixel coordinates directly on the most '
        'recent screen_capture image for this monitor, auto-mapped through any resize '
        'or crop region), "logical" (compositor stream logical coords), or '
        '"normalized" (0..1000 across the monitor).'
    ),
}

_WINDOW_PROP = {
    "type": "string",
    "description": "Part of a window title or app name. Default: the focused window.",
}

SEMANTIC_TOOLS: list[dict[str, Any]] = [
    {
        "name": "see",
        "description": (
            "START HERE. Read a window as text in milliseconds: visible text plus numbered "
            "controls with their state, e.g. [12] button \"Save\". No screenshot, no second "
            "call to open an image. If the window exposes no text it returns a screenshot instead."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "window": _WINDOW_PROP,
                "find": {"type": "string", "description": "Show only lines containing this text."},
                "toolbar": {"type": "boolean", "default": False, "description": "Include browser toolbar controls."},
                "max_lines": {"type": "integer", "minimum": 10, "maximum": 1000, "default": 150},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "act",
        "description": (
            "Do a whole sequence in ONE call and get back what changed on screen as text, so no "
            "follow-up see/screenshot is needed. Put every step you can already predict into one "
            "call, including steps on screens that have not appeared yet: targets given by name "
            "are waited for automatically. Example steps: "
            "[{\"do\":\"click\",\"ref\":12},{\"do\":\"type\",\"name\":\"Email\",\"text\":\"a@b.c\"},"
            "{\"do\":\"click\",\"name\":\"Next\"},{\"do\":\"wait_for\",\"text\":\"Welcome\"}]"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "steps": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": semantic.MAX_STEPS,
                    "items": {
                        "type": "object",
                        "properties": {
                            "do": {
                                "type": "string",
                                "enum": ["click", "type", "key", "scroll", "wait_for", "wait", "move", "drag", "button"],
                            },
                            "ref": {"type": "integer", "description": "Element number from see/act output."},
                            "name": {"type": "string", "description": "Element label, instead of ref."},
                            "text": {
                                "type": "string",
                                "description": "type: text to enter (replaces the target field's content). wait_for: text to appear.",
                            },
                            "enter": {"type": "boolean", "description": "type: press Enter afterwards."},
                            "combo": {"type": "string", "description": "key: e.g. ctrl+l, Return, alt+Tab."},
                            "gone": {"type": "boolean", "description": "wait_for: wait until the text disappears."},
                            "timeout_ms": {"type": "integer", "minimum": 0, "maximum": 30000},
                            "ms": {"type": "integer", "minimum": 0, "maximum": 10000, "description": "wait: duration."},
                            "x": {"type": "number", "description": "Pixel target on the last screen_capture, when there is no element."},
                            "y": {"type": "number"},
                            "dx": {"type": "number"},
                            "dy": {"type": "number", "description": "scroll: positive = down."},
                        },
                        "required": ["do"],
                        "additionalProperties": True,
                    },
                },
                "window": _WINDOW_PROP,
                "screenshot": {
                    "type": "boolean",
                    "default": False,
                    "description": "Also return an image; only for judging visuals.",
                },
            },
            "required": ["steps"],
            "additionalProperties": False,
        },
    },
]

# Shown by default next to see/act. The single-step mouse_*/keyboard_* tools stay callable but
# unlisted: they cost a model turn per step, and `act` covers all of them.
CORE_PIXEL_TOOLS = {
    "screen_capture", "screen_status", "screen_connect", "screen_disconnect",
    "clipboard_get", "clipboard_set",
}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "screen_status",
        "description": (
            "Inspect agy-cursor daemon, active backend (portal/wlroots/x11/windows), "
            "desktop session status, granted input devices, connected monitors, "
            "logical dimensions, warnings, and restore token availability. "
            "Does not trigger a permission dialog."
        ),
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "screen_connect",
        "description": (
            "Open or restore the desktop capture/control session (on GNOME/KDE Wayland "
            "via xdg-desktop-portal, with one-time sharing dialog and saved restore_token; "
            "on X11/wlroots/Windows connects directly). On GNOME/KDE, make sure to enable "
            "the remote interaction/control toggle in the dialog. Other tools connect lazily "
            "if needed."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "reset_token": {
                    "type": "boolean",
                    "description": "Ignore saved restore_token and force a fresh GNOME sharing dialog.",
                    "default": False,
                }
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "screen_disconnect",
        "description": (
            "Release all held keys/buttons, stop PipeWire capture streams, and close "
            "the active GNOME portal session."
        ),
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "screen_capture",
        "description": (
            "Capture a screenshot of a monitor via the active PipeWire stream and return "
            "the image plus exact coordinate metadata. Supports JPEG/PNG, resizing, "
            "region crop/zoom, and optional labeled coordinate grid overlay."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "monitor": {"type": "integer", "minimum": 0, "default": 0},
                "format": {"type": "string", "enum": ["jpeg", "png"], "default": "jpeg"},
                "quality": {"type": "integer", "minimum": 1, "maximum": 95, "default": 76},
                "max_width": {
                    "type": "integer",
                    "minimum": 0,
                    "default": 1280,
                    "description": "Maximum image width in pixels (0 = full logical resolution).",
                },
                "region": {
                    "type": "object",
                    "description": "Optional crop/zoom rectangle {x, y, width, height}.",
                    "properties": {
                        "x": {"type": "number"},
                        "y": {"type": "number"},
                        "width": {"type": "number"},
                        "height": {"type": "number"},
                    },
                    "required": ["x", "y", "width", "height"],
                    "additionalProperties": False,
                },
                "coord_space": COORD_SPACE_PROP,
                "grid": {
                    "type": "boolean",
                    "default": False,
                    "description": "Overlay a translucent labeled coordinate grid for precise clicking.",
                },
                "grid_step": {
                    "type": "integer",
                    "minimum": 0,
                    "default": 0,
                    "description": "Grid spacing in units (0 = automatic).",
                },
                "fresh": {
                    "type": "boolean",
                    "default": True,
                    "description": "Wait briefly for a frame newer than the last input action.",
                },
                "save_path": {
                    "type": "string",
                    "description": "Optional local path to also save the captured image.",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "mouse_move",
        "description": (
            "Move the cursor to (x, y) on a monitor, or by relative delta (dx, dy) when "
            "relative=true. Defaults to image coordinates from the last screen_capture."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "x": {"type": "number"},
                "y": {"type": "number"},
                "dx": {"type": "number", "description": "Relative X movement."},
                "dy": {"type": "number", "description": "Relative Y movement."},
                "relative": {"type": "boolean", "default": False},
                "monitor": {"type": "integer", "minimum": 0, "default": 0},
                "coord_space": COORD_SPACE_PROP,
                "smooth": {"type": "boolean", "default": False},
                "duration_ms": {"type": "integer", "minimum": 0, "maximum": 5000, "default": 120},
                "screenshot_after": {"type": "boolean", "default": False},
                "delay_ms": {"type": "integer", "minimum": 0, "maximum": 3000, "default": 40},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "mouse_click",
        "description": (
            "Click a mouse button (optionally moving to x, y first). Supports single, "
            "double, or triple click, and optional screenshot_after=true to see the "
            "updated screen in the same turn."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "x": {"type": "number"},
                "y": {"type": "number"},
                "monitor": {"type": "integer", "minimum": 0, "default": 0},
                "button": {
                    "type": "string",
                    "enum": ["left", "right", "middle", "back", "forward"],
                    "default": "left",
                },
                "clicks": {"type": "integer", "minimum": 1, "maximum": 5, "default": 1},
                "hold_ms": {"type": "integer", "minimum": 5, "maximum": 2000, "default": 15},
                "coord_space": COORD_SPACE_PROP,
                "screenshot_after": {"type": "boolean", "default": False},
                "delay_ms": {"type": "integer", "minimum": 0, "maximum": 3000, "default": 40},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "mouse_button",
        "description": "Low-level mouse button press ('down') or release ('up').",
        "inputSchema": {
            "type": "object",
            "properties": {
                "button": {
                    "type": "string",
                    "enum": ["left", "right", "middle", "back", "forward"],
                    "default": "left",
                },
                "action": {"type": "string", "enum": ["down", "up"]},
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    },
    {
        "name": "mouse_drag",
        "description": (
            "Press a mouse button at (start_x, start_y), drag smoothly to (end_x, end_y), "
            "and release."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "start_x": {"type": "number"},
                "start_y": {"type": "number"},
                "end_x": {"type": "number"},
                "end_y": {"type": "number"},
                "monitor": {"type": "integer", "minimum": 0, "default": 0},
                "button": {
                    "type": "string",
                    "enum": ["left", "right", "middle"],
                    "default": "left",
                },
                "duration_ms": {"type": "integer", "minimum": 0, "maximum": 5000, "default": 150},
                "steps": {"type": "integer", "minimum": 2, "maximum": 120, "default": 10},
                "coord_space": COORD_SPACE_PROP,
                "screenshot_after": {"type": "boolean", "default": False},
                "delay_ms": {"type": "integer", "minimum": 0, "maximum": 3000, "default": 40},
            },
            "required": ["start_x", "start_y", "end_x", "end_y"],
            "additionalProperties": False,
        },
    },
    {
        "name": "mouse_scroll",
        "description": (
            "Scroll vertically (dy: positive=down, negative=up) and/or horizontally "
            "(dx: positive=right, negative=left), optionally moving to (x, y) first."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "dy": {"type": "number", "default": 0},
                "dx": {"type": "number", "default": 0},
                "x": {"type": "number"},
                "y": {"type": "number"},
                "monitor": {"type": "integer", "minimum": 0, "default": 0},
                "coord_space": COORD_SPACE_PROP,
                "smooth": {"type": "boolean", "default": False},
                "screenshot_after": {"type": "boolean", "default": False},
                "delay_ms": {"type": "integer", "minimum": 0, "maximum": 3000, "default": 40},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "keyboard_key",
        "description": (
            "Press/release a single key or shortcut combo (e.g. 'Return', 'Escape', "
            "'Tab', 'ctrl+c', 'ctrl+shift+t', 'alt+Tab', 'super', 'F5'). Uses Linux "
            "evdev keycodes for layout-independent hotkeys (works identically in EN/RU)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "combo": {"type": "string"},
                "action": {"type": "string", "enum": ["tap", "down", "up"], "default": "tap"},
                "hold_ms": {"type": "integer", "minimum": 5, "maximum": 2000, "default": 15},
                "screenshot_after": {"type": "boolean", "default": False},
                "delay_ms": {"type": "integer", "minimum": 0, "maximum": 3000, "default": 40},
                "monitor": {"type": "integer", "minimum": 0, "default": 0},
            },
            "required": ["combo"],
            "additionalProperties": False,
        },
    },
    {
        "name": "keyboard_type",
        "description": (
            "Type arbitrary UTF-8 text (including Russian/Cyrillic and multiline text). "
            "On Windows uses KEYEVENTF_UNICODE directly (layout-independent, keeps "
            "clipboard intact). On Linux method='auto' uses keysym injection for short "
            "single-line ASCII and clipboard paste for Unicode/multiline/long strings. "
            "For Linux terminals when pasting, set paste_shortcut='ctrl+shift+v'."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string"},
                "method": {"type": "string", "enum": ["auto", "keysym", "clipboard"], "default": "auto"},
                "paste_shortcut": {"type": "string", "default": "ctrl+v"},
                "restore_clipboard": {"type": "boolean", "default": True},
                "press_enter": {"type": "boolean", "default": False},
                "delay_ms": {"type": "integer", "minimum": 0, "maximum": 200, "default": 4},
                "screenshot_after": {"type": "boolean", "default": False},
                "screenshot_delay_ms": {"type": "integer", "minimum": 0, "maximum": 3000, "default": 60},
                "monitor": {"type": "integer", "minimum": 0, "default": 0},
            },
            "required": ["text"],
            "additionalProperties": False,
        },
    },
    {
        "name": "clipboard_get",
        "description": "Read plain UTF-8 text from the desktop clipboard (wl-paste/xclip/xsel/pbpaste/Win32).",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "clipboard_set",
        "description": "Write plain UTF-8 text to the desktop clipboard (wl-copy/xclip/xsel/pbcopy/Win32).",
        "inputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
            "additionalProperties": False,
        },
    },
    {
        "name": "batch_actions",
        "description": (
            "Execute a sequence of UI actions in a single tool call to avoid extra "
            "round-trips. Each step is an object with 'action': 'move', 'click', "
            "'button', 'drag', 'scroll', 'key', 'type', 'wait' (ms), or 'capture', "
            "plus that tool's parameters. Optionally appends a final screenshot via "
            "screenshot_after=true."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "actions": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 50,
                    "items": {
                        "type": "object",
                        "properties": {
                            "action": {
                                "type": "string",
                                "enum": ["move", "click", "button", "drag", "scroll", "key", "type", "wait", "capture"],
                            },
                            "ms": {"type": "integer", "minimum": 0, "maximum": 10000},
                        },
                        "required": ["action"],
                        "additionalProperties": True,
                    },
                },
                "stop_on_error": {"type": "boolean", "default": True},
                "screenshot_after": {"type": "boolean", "default": True},
                "delay_ms": {"type": "integer", "minimum": 0, "maximum": 3000, "default": 40},
                "monitor": {"type": "integer", "minimum": 0, "default": 0},
                "max_width": {"type": "integer", "minimum": 0, "default": 1280},
                "quality": {"type": "integer", "minimum": 1, "maximum": 95, "default": 76},
                "grid": {"type": "boolean", "default": False},
            },
            "required": ["actions"],
            "additionalProperties": False,
        },
    },
]


def listed_tools() -> list[dict[str, Any]]:
    if sys.platform != "win32" and not sys.platform.startswith("linux"):
        return TOOLS  # see/act need UI Automation or AT-SPI
    if os.environ.get("AGY_CURSOR_ALL_TOOLS", "").strip() == "1":
        return SEMANTIC_TOOLS + TOOLS
    return SEMANTIC_TOOLS + [t for t in TOOLS if t["name"] in CORE_PIXEL_TOOLS]


class McpServer:
    def __init__(self) -> None:
        self._semantic = semantic.SemanticSession(self._send_input)
        # Per-client capture mappings prevent concurrent CLI and GUI sessions
        # sharing the daemon from overwriting each other's image coordinate frames.
        self._last_captures: dict[int, imaging.CaptureMapping] = {}

    def _resolve_xy(
        self, monitor: int, x: float, y: float, coord_space: str | None
    ) -> tuple[float, float]:
        mapping = self._last_captures.get(monitor)
        space = (coord_space or ("image" if mapping is not None else "logical")).strip().lower()
        if space == "logical":
            return (float(x), float(y))
        if mapping is None:
            if space == "normalized":
                status = client.call("status")
                monitors = status.get("monitors") or []
                if not status.get("connected") or monitor >= len(monitors):
                    client.call("connect", timeout=config.CONNECT_TIMEOUT_SEC)
                    status = client.call("status")
                    monitors = status.get("monitors") or []
                if monitor >= len(monitors):
                    raise ValueError(f"Monitor index {monitor} out of range")
                lw = monitors[monitor]["logical_w"] or monitors[monitor]["buffer_w"]
                lh = monitors[monitor]["logical_h"] or monitors[monitor]["buffer_h"]
                return ((float(x) / 1000.0) * lw, (float(y) / 1000.0) * lh)
            raise ValueError(
                f'coord_space="image" requires a prior screen_capture for monitor {monitor}, '
                'or pass coord_space="logical" / "normalized".'
            )
        return mapping.to_logical(x, y, coord_space=space)

    def _capture_content(self, params: dict[str, Any], save_path: str | None = None) -> list[dict[str, Any]]:
        monitor = int(params.get("monitor", 0))
        res = client.call("capture", params=params, timeout=config.CONNECT_TIMEOUT_SEC)
        mapping = imaging.CaptureMapping.from_dict(res["mapping"])
        self._last_captures[monitor] = mapping
        image_b64 = res["image_b64"]
        mime_type = res["mime_type"]

        notes = [mapping.describe(default_coord_space="image")]
        notes.append(f"Format: {mime_type}, size={res['size_bytes']} bytes.")
        if save_path:
            out_path = Path(save_path).expanduser()
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(base64.b64decode(image_b64))
            notes.append(f"Saved copy to: {out_path}")

        return [
            {"type": "image", "data": image_b64, "mimeType": mime_type},
            {"type": "text", "text": "\n".join(notes)},
        ]

    def _maybe_after_shot(
        self, args: dict[str, Any], base_result: Any, delay_key: str = "delay_ms"
    ) -> list[dict[str, Any]]:
        content: list[dict[str, Any]] = [
            {"type": "text", "text": json.dumps(base_result, ensure_ascii=False, indent=2)}
        ]
        if args.get("screenshot_after"):
            default_delay = 60 if delay_key == "screenshot_delay_ms" else 40
            delay_ms = int(args.get(delay_key, default_delay))
            if delay_ms > 0:
                time.sleep(delay_ms / 1000.0)
            monitor = int(args.get("monitor", 0))
            shot_params: dict[str, Any] = {
                "monitor": monitor,
                "fresh": True,
                "max_width": int(args.get("max_width", 1280)),
                "quality": int(args.get("quality", 76)),
                "grid": bool(args.get("grid", False)),
            }
            content.extend(self._capture_content(shot_params))
        return content

    def _send_input(self, tool: str, args: dict[str, Any]) -> None:
        content, is_error = self.call_tool(tool, args)
        if is_error:
            raise RuntimeError(content[0]["text"].removeprefix("Error: "))

    def _see(self, args: dict[str, Any]) -> tuple[list[dict[str, Any]], bool]:
        try:
            return ([{"type": "text", "text": self._semantic.see(args)}], False)
        except a11y.A11yUnavailable as exc:
            note = f"{exc}\nScreenshot instead; target it with x/y in act steps."
            return ([{"type": "text", "text": note}, *self._capture_content({"monitor": 0})], False)

    def _act(self, args: dict[str, Any]) -> tuple[list[dict[str, Any]], bool]:
        text, had_error, need_image = self._semantic.act(args)
        content: list[dict[str, Any]] = [{"type": "text", "text": text}]
        if need_image or args.get("screenshot"):
            try:
                content.extend(self._capture_content({"monitor": 0, "fresh": True}))
            except Exception as exc:
                # The steps already ran: report that rather than inviting a blind retry.
                content.append({"type": "text", "text": f"Screenshot failed: {exc}"})
        return (content, had_error)

    def call_tool(self, name: str, args: dict[str, Any]) -> tuple[list[dict[str, Any]], bool]:
        try:
            if name == "see":
                return self._see(args)
            if name == "act":
                return self._act(args)
            if name == "screen_status":
                if not client.is_running():
                    res = {
                        "connected": False,
                        "daemon_running": False,
                        "has_restore_token": config.get_restore_token() is not None,
                        "socket": str(config.SOCKET_PATH),
                        "note": "Daemon is not running yet; call screen_connect or screen_capture to start.",
                    }
                else:
                    res = client.call("status", auto_start=False)
                    res["daemon_running"] = True
                return ([{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}], False)

            if name == "screen_connect":
                res = client.call(
                    "connect",
                    {"reset_token": bool(args.get("reset_token", False))},
                    timeout=config.CONNECT_TIMEOUT_SEC + 10.0,
                )
                return ([{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}], False)

            if name == "screen_disconnect":
                if not client.is_running():
                    res = {"connected": False, "daemon_running": False}
                else:
                    res = client.call("disconnect", auto_start=False)
                self._last_captures.clear()
                return ([{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}], False)

            if name == "screen_capture":
                monitor = int(args.get("monitor", 0))
                region = args.get("region")
                logical_region = None
                if region is not None:
                    space = args.get("coord_space")
                    x0, y0 = self._resolve_xy(monitor, region["x"], region["y"], space)
                    x1, y1 = self._resolve_xy(
                        monitor,
                        region["x"] + region["width"],
                        region["y"] + region["height"],
                        space,
                    )
                    logical_region = {
                        "x": min(x0, x1),
                        "y": min(y0, y1),
                        "width": abs(x1 - x0),
                        "height": abs(y1 - y0),
                    }
                params = {
                    "monitor": monitor,
                    "format": args.get("format", "jpeg"),
                    "quality": int(args.get("quality", 76)),
                    "max_width": int(args.get("max_width", 1280)),
                    "region": logical_region,
                    "grid": bool(args.get("grid", False)),
                    "grid_step": int(args.get("grid_step", 0)),
                    "grid_space": "image",
                    "fresh": bool(args.get("fresh", True)),
                }
                return (self._capture_content(params, save_path=args.get("save_path")), False)

            if name == "mouse_move":
                monitor = int(args.get("monitor", 0))
                if args.get("relative"):
                    res = client.call(
                        "move",
                        {
                            "dx": float(args.get("dx", 0.0)),
                            "dy": float(args.get("dy", 0.0)),
                            "monitor": monitor,
                        },
                    )
                else:
                    if "x" not in args or "y" not in args:
                        raise ValueError("mouse_move requires x and y unless relative=true")
                    lx, ly = self._resolve_xy(
                        monitor, args["x"], args["y"], args.get("coord_space")
                    )
                    res = client.call(
                        "move",
                        {
                            "x": lx,
                            "y": ly,
                            "monitor": monitor,
                            "smooth": bool(args.get("smooth", False)),
                            "duration_ms": int(args.get("duration_ms", 120)),
                        },
                    )
                return (self._maybe_after_shot(args, res), False)

            if name == "mouse_click":
                monitor = int(args.get("monitor", 0))
                lx = ly = None
                if args.get("x") is not None and args.get("y") is not None:
                    lx, ly = self._resolve_xy(
                        monitor, args["x"], args["y"], args.get("coord_space")
                    )
                res = client.call(
                    "click",
                    {
                        "x": lx,
                        "y": ly,
                        "monitor": monitor,
                        "button": args.get("button", "left"),
                        "clicks": int(args.get("clicks", 1)),
                        "hold_ms": int(args.get("hold_ms", 15)),
                    },
                )
                return (self._maybe_after_shot(args, res), False)

            if name == "mouse_button":
                res = client.call(
                    "button",
                    {"button": args.get("button", "left"), "action": args["action"]},
                )
                return ([{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}], False)

            if name == "mouse_drag":
                monitor = int(args.get("monitor", 0))
                space = args.get("coord_space")
                sx, sy = self._resolve_xy(monitor, args["start_x"], args["start_y"], space)
                ex, ey = self._resolve_xy(monitor, args["end_x"], args["end_y"], space)
                res = client.call(
                    "drag",
                    {
                        "start_x": sx,
                        "start_y": sy,
                        "end_x": ex,
                        "end_y": ey,
                        "monitor": monitor,
                        "button": args.get("button", "left"),
                        "duration_ms": int(args.get("duration_ms", 150)),
                        "steps": int(args.get("steps", 10)),
                    },
                )
                return (self._maybe_after_shot(args, res), False)

            if name == "mouse_scroll":
                monitor = int(args.get("monitor", 0))
                lx = ly = None
                if args.get("x") is not None and args.get("y") is not None:
                    lx, ly = self._resolve_xy(
                        monitor, args["x"], args["y"], args.get("coord_space")
                    )
                res = client.call(
                    "scroll",
                    {
                        "dx": float(args.get("dx", 0.0)),
                        "dy": float(args.get("dy", 0.0)),
                        "x": lx,
                        "y": ly,
                        "monitor": monitor,
                        "smooth": bool(args.get("smooth", False)),
                    },
                )
                return (self._maybe_after_shot(args, res), False)

            if name == "keyboard_key":
                res = client.call(
                    "key_combo",
                    {
                        "combo": args["combo"],
                        "action": args.get("action", "tap"),
                        "hold_ms": int(args.get("hold_ms", 15)),
                    },
                )
                return (self._maybe_after_shot(args, res), False)

            if name == "keyboard_type":
                res = client.call(
                    "type_text",
                    {
                        "text": args["text"],
                        "method": args.get("method", "auto"),
                        "paste_shortcut": args.get("paste_shortcut", "ctrl+v"),
                        "restore_clipboard": bool(args.get("restore_clipboard", True)),
                        "press_enter": bool(args.get("press_enter", False)),
                        "delay_ms": int(args.get("delay_ms", 4)),
                    },
                )
                return (
                    self._maybe_after_shot(args, res, delay_key="screenshot_delay_ms"),
                    False,
                )

            if name == "clipboard_get":
                res = client.call("clipboard_get")
                return ([{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}], False)

            if name == "clipboard_set":
                res = client.call("clipboard_set", {"text": args["text"]})
                return ([{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}], False)

            if name == "batch_actions":
                return self._run_batch(args)

            return ([{"type": "text", "text": f"Unknown tool: {name}"}], True)
        except Exception as exc:
            return ([{"type": "text", "text": f"Error: {exc}"}], True)

    def _run_batch(self, args: dict[str, Any]) -> tuple[list[dict[str, Any]], bool]:
        action_map = {
            "move": "mouse_move",
            "click": "mouse_click",
            "button": "mouse_button",
            "drag": "mouse_drag",
            "scroll": "mouse_scroll",
            "key": "keyboard_key",
            "type": "keyboard_type",
            "capture": "screen_capture",
        }
        steps = args.get("actions") or []
        if not isinstance(steps, list) or not steps:
            raise ValueError("batch_actions requires a non-empty 'actions' list")
        stop_on_error = bool(args.get("stop_on_error", True))
        results: list[dict[str, Any]] = []
        extra_images: list[dict[str, Any]] = []
        had_error = False

        for idx, raw_step in enumerate(steps):
            if not isinstance(raw_step, dict) or "action" not in raw_step:
                err_msg = f"Step {idx} must be an object with an 'action' field"
                results.append({"step": idx, "ok": False, "error": err_msg})
                had_error = True
                if stop_on_error:
                    break
                continue
            act = str(raw_step["action"]).strip().lower()
            step_args = {k: v for k, v in raw_step.items() if k != "action"}
            # Prevent accidental nested screenshots unless step itself is 'capture'.
            step_args.pop("screenshot_after", None)
            if act == "wait":
                ms = max(0, min(10000, int(step_args.get("ms", 100))))
                time.sleep(ms / 1000.0)
                results.append({"step": idx, "action": "wait", "ms": ms, "ok": True})
                continue
            tool_name = action_map.get(act)
            if tool_name is None:
                results.append({"step": idx, "action": act, "ok": False, "error": f"Unknown action: {act!r}"})
                had_error = True
                if stop_on_error:
                    break
                continue
            step_content, step_err = self.call_tool(tool_name, step_args)
            if step_err:
                had_error = True
                txt = step_content[0].get("text", "") if step_content else "error"
                results.append({"step": idx, "action": act, "ok": False, "error": txt})
                if stop_on_error:
                    break
            else:
                text_parts = [c["text"] for c in step_content if c.get("type") == "text"]
                img_parts = [c for c in step_content if c.get("type") == "image"]
                extra_images.extend(img_parts)
                results.append({"step": idx, "action": act, "ok": True, "result": "\n".join(text_parts)})

        content: list[dict[str, Any]] = [
            {"type": "text", "text": json.dumps({"steps": results, "ok": not had_error}, ensure_ascii=False, indent=2)}
        ]
        if args.get("screenshot_after", True) and not (had_error and stop_on_error and not results):
            delay_ms = int(args.get("delay_ms", 40))
            if delay_ms > 0:
                time.sleep(delay_ms / 1000.0)
            shot_params: dict[str, Any] = {
                "monitor": int(args.get("monitor", 0)),
                "fresh": True,
                "max_width": int(args.get("max_width", 1280)),
                "quality": int(args.get("quality", 76)),
                "grid": bool(args.get("grid", False)),
            }
            try:
                content.extend(self._capture_content(shot_params))
            except Exception as exc:
                had_error = True
                content.append({"type": "text", "text": f"Final screenshot error: {exc}"})
        elif extra_images:
            content.extend(extra_images[-1:])
        return (content, had_error)

    def handle_message(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        method = msg.get("method")
        req_id = msg.get("id")
        params = msg.get("params") or {}

        # Notifications have no id and must not receive a response.
        if req_id is None:
            return None

        if method == "initialize":
            requested = str(params.get("protocolVersion", ""))
            version = (
                requested
                if requested in SUPPORTED_PROTOCOL_VERSIONS
                else DEFAULT_PROTOCOL_VERSION
            )
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": version,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "agy-cursor", "version": __version__},
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": listed_tools()}}

        if method == "tools/call":
            name = str(params.get("name", ""))
            args = params.get("arguments") or {}
            if not isinstance(args, dict):
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": "Tool arguments must be an object"},
                }
            content, is_error = self.call_tool(name, args)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"content": content, "isError": is_error},
            }

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }


def serve_stdio() -> int:
    server = McpServer()
    stdin = sys.stdin.buffer
    stdout = sys.stdout.buffer

    while True:
        line = stdin.readline()
        if not line:
            break
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line.decode("utf-8"))
        except Exception as exc:
            err = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse error: {exc}"},
            }
            stdout.write((json.dumps(err) + "\n").encode("utf-8"))
            stdout.flush()
            continue

        resp = server.handle_message(msg)
        if resp is not None:
            stdout.write((json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8"))
            stdout.flush()

    return 0


if __name__ == "__main__":
    raise SystemExit(serve_stdio())
