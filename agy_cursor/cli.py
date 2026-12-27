"""Command-line interface for agy-cursor."""

from __future__ import annotations

import argparse
import base64
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from . import a11y, backends, client, config, daemon, imaging, mcp_server, semantic


def _print_json(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _parse_region(raw: str) -> dict[str, float]:
    parts = [p.strip() for p in raw.split(",")]
    if len(parts) != 4:
        raise ValueError("Region must be 'x,y,width,height'")
    x, y, w, h = (float(p) for p in parts)
    return {"x": x, "y": y, "width": w, "height": h}


def _resolve_cli_xy(monitor: int, x: float, y: float, space: str) -> tuple[float, float]:
    if space == "logical":
        return (x, y)
    if space == "normalized":
        status = client.call("status")
        monitors = status.get("monitors") or []
        if not status.get("connected") or monitor >= len(monitors):
            client.call("connect", timeout=config.CONNECT_TIMEOUT_SEC + 10.0)
            status = client.call("status")
            monitors = status.get("monitors") or []
        if monitor >= len(monitors):
            raise ValueError(f"Monitor index {monitor} out of range")
        lw = monitors[monitor]["logical_w"] or monitors[monitor]["buffer_w"]
        lh = monitors[monitor]["logical_h"] or monitors[monitor]["buffer_h"]
        return ((x / 1000.0) * lw, (y / 1000.0) * lh)
    raise ValueError(f"CLI supports --space logical or normalized (got {space!r})")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agy-cursor",
        description="Wayland (GNOME) screen capture and cursor/keyboard control for Antigravity.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_daemon = sub.add_parser("daemon", help="Run the shared background daemon in the foreground.")
    p_daemon.add_argument(
        "--backend",
        choices=["auto", "portal", "wlroots", "x11", "windows"],
        default=None,
        help="Force desktop backend instead of auto-detection.",
    )
    sub.add_parser("mcp", help="Run the stdio MCP server.")

    p_doctor = sub.add_parser(
        "doctor", help="Inspect desktop environment, dependencies, and selected backend."
    )
    p_doctor.add_argument("--json", action="store_true", help="Output JSON.")

    p_see = sub.add_parser("see", help="Read a window as text via the accessibility tree.")
    p_see.add_argument("window", nargs="?", default=None, help="Part of a title or app name (default: focused).")
    p_see.add_argument("--find", default=None)
    p_see.add_argument("--toolbar", action="store_true", help="Include browser toolbar controls.")

    p_a11y = sub.add_parser("a11y", help="Show or switch desktop accessibility (lets browsers expose page text).")
    p_a11y.add_argument("state", nargs="?", choices=["status", "on", "off"], default="status")

    p_status = sub.add_parser("status", help="Show daemon and portal session status.")
    p_status.add_argument("--json", action="store_true", help="Output JSON.")

    p_connect = sub.add_parser("connect", help="Open or restore the GNOME portal session.")
    p_connect.add_argument(
        "--reset-token",
        action="store_true",
        help="Ignore saved restore_token and request a fresh GNOME sharing dialog.",
    )

    sub.add_parser("disconnect", help="Close the active GNOME portal session.")
    sub.add_parser("stop", help="Stop the running agy-cursor daemon.")

    p_screens = sub.add_parser("screens", help="List connected monitor streams.")
    p_screens.add_argument("--json", action="store_true")

    p_shot = sub.add_parser("screenshot", help="Capture a screenshot to a file.")
    p_shot.add_argument("output", nargs="?", default="screenshot.png", help="Output file path.")
    p_shot.add_argument("--monitor", type=int, default=0)
    p_shot.add_argument("--format", choices=["png", "jpeg"], default=None)
    p_shot.add_argument("--quality", type=int, default=85)
    p_shot.add_argument("--max-width", type=int, default=0, help="0 = full logical resolution.")
    p_shot.add_argument("--region", type=str, default=None, help="Crop region: x,y,width,height")
    p_shot.add_argument("--grid", action="store_true", help="Overlay coordinate grid.")
    p_shot.add_argument("--grid-step", type=int, default=0)
    p_shot.add_argument("--grid-space", choices=["logical", "image"], default="logical")
    p_shot.add_argument("--no-fresh", action="store_true")

    p_move = sub.add_parser("move", help="Move cursor to (x, y) or by relative delta.")
    p_move.add_argument("x", type=float)
    p_move.add_argument("y", type=float)
    p_move.add_argument("--monitor", type=int, default=0)
    p_move.add_argument("--relative", action="store_true")
    p_move.add_argument("--smooth", action="store_true")
    p_move.add_argument("--duration-ms", type=int, default=200)
    p_move.add_argument("--space", choices=["logical", "normalized"], default="logical")

    p_click = sub.add_parser("click", help="Click mouse button (optionally at x y).")
    p_click.add_argument("coords", nargs="*", type=float, help="Optional X Y coordinates.")
    p_click.add_argument("--monitor", type=int, default=0)
    p_click.add_argument(
        "--button", choices=["left", "right", "middle", "back", "forward"], default="left"
    )
    p_click.add_argument("--clicks", type=int, default=1)
    p_click.add_argument("--hold-ms", type=int, default=25)
    p_click.add_argument("--space", choices=["logical", "normalized"], default="logical")

    p_drag = sub.add_parser("drag", help="Drag from (x1, y1) to (x2, y2).")
    p_drag.add_argument("x1", type=float)
    p_drag.add_argument("y1", type=float)
    p_drag.add_argument("x2", type=float)
    p_drag.add_argument("y2", type=float)
    p_drag.add_argument("--monitor", type=int, default=0)
    p_drag.add_argument("--button", choices=["left", "right", "middle"], default="left")
    p_drag.add_argument("--duration-ms", type=int, default=300)
    p_drag.add_argument("--steps", type=int, default=18)
    p_drag.add_argument("--space", choices=["logical", "normalized"], default="logical")

    p_scroll = sub.add_parser("scroll", help="Scroll vertically/horizontally.")
    p_scroll.add_argument("--dy", type=float, default=0.0, help="Positive=down, negative=up.")
    p_scroll.add_argument("--dx", type=float, default=0.0, help="Positive=right, negative=left.")
    p_scroll.add_argument("--x", type=float, default=None)
    p_scroll.add_argument("--y", type=float, default=None)
    p_scroll.add_argument("--monitor", type=int, default=0)
    p_scroll.add_argument("--smooth", action="store_true")
    p_scroll.add_argument("--space", choices=["logical", "normalized"], default="logical")

    p_key = sub.add_parser("key", help="Press a key or shortcut combo (e.g. ctrl+c, Return).")
    p_key.add_argument("combo")
    p_key.add_argument("--action", choices=["tap", "down", "up"], default="tap")
    p_key.add_argument("--hold-ms", type=int, default=20)

    p_type = sub.add_parser("type", help="Type UTF-8 text (ASCII keysym or clipboard paste).")
    p_type.add_argument("text")
    p_type.add_argument("--method", choices=["auto", "keysym", "clipboard"], default="auto")
    p_type.add_argument("--paste-shortcut", default="ctrl+v")
    p_type.add_argument("--no-restore-clipboard", action="store_true")
    p_type.add_argument("--enter", action="store_true")
    p_type.add_argument("--delay-ms", type=int, default=8)

    p_clip = sub.add_parser("clipboard", help="Read or write Wayland clipboard text.")
    clip_sub = p_clip.add_subparsers(dest="clip_cmd", required=True)
    clip_sub.add_parser("get")
    p_clip_set = clip_sub.add_parser("set")
    p_clip_set.add_argument("text")

    return parser


def main(argv: list[str] | None = None) -> int:
    if config.IS_WINDOWS:
        for stream in (sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure"):
                try:
                    stream.reconfigure(encoding="utf-8", errors="replace")
                except Exception:
                    pass
    parser = build_parser()
    args = parser.parse_args(argv)
    cmd = args.command

    if cmd == "daemon":
        return daemon.main(backend_name=args.backend)
    if cmd == "mcp":
        return mcp_server.serve_stdio()
    if cmd == "doctor":
        report = backends.probe_environment()
        if args.json:
            _print_json(report)
        else:
            print(
                f"OS: {report['os']} ({report['distro']}) | Python: {report['python']} | "
                f"Session: {report['session_type']} | Desktop: {report['desktop']}"
            )
            print(
                f"Backend: {report['selected_backend']} "
                f"({'ready' if report['selected_ready'] else 'missing deps'}) | "
                f"Clipboard: {report['clipboard_tool'] or 'none'}"
            )
            print(
                f"  portal:  {'ready' if report['backends']['portal']['ready'] else 'no'} "
                f"({report['backends']['portal']['mode']})"
            )
            print(f"  wlroots: {'ready' if report['backends']['wlroots']['ready'] else 'no'}")
            print(f"  x11:     {'ready' if report['backends']['x11']['ready'] else 'no'}")
            print(f"  windows: {'ready' if report['backends']['windows']['ready'] else 'no'}")
            if report["missing"]:
                print("Missing dependencies:")
                for item in report["missing"]:
                    print(f"  - {item}")
            if report["install_hints"]:
                print("Install command:")
                for hint in report["install_hints"]:
                    print(f"  {hint}")
        return 0 if report["selected_ready"] else 1

    try:
        if cmd == "see":
            started = time.perf_counter()
            session = semantic.SemanticSession(lambda *_a: None)
            print(session.see({"window": args.window, "find": args.find, "toolbar": args.toolbar}))
            print(f"[{(time.perf_counter() - started) * 1000:.0f} ms]", file=sys.stderr)
            return 0

        if cmd == "a11y" and config.IS_WINDOWS:
            print("UI Automation is always on in Windows; nothing to switch.")
            print(f"Readable windows: {a11y.describe_windows(a11y.open_desktop().windows()) or 'none'}")
            return 0

        if cmd == "a11y":
            key = ["org.gnome.desktop.interface", "toolkit-accessibility"]
            if args.state != "status":
                value = "true" if args.state == "on" else "false"
                subprocess.run(["gsettings", "set", *key, value], check=True)
            out = subprocess.run(["gsettings", "get", *key], capture_output=True, text=True, check=True)
            enabled = out.stdout.strip() == "true"
            print(f"toolkit-accessibility: {'on' if enabled else 'off'}")
            if args.state != "status":
                print("Restart browsers for the change to take effect.")
            print(f"Readable windows: {a11y.describe_windows(a11y.Desktop().windows()) or 'none'}")
            return 0

        if cmd == "status":
            if not client.is_running():
                info = {
                    "daemon_running": False,
                    "connected": False,
                    "has_restore_token": config.get_restore_token() is not None,
                    "socket": str(config.ENDPOINT_FILE if config.IS_WINDOWS else config.SOCKET_PATH),
                }
            else:
                info = client.call("status", auto_start=False)
                info["daemon_running"] = True
            if args.json:
                _print_json(info)
            else:
                print(
                    f"daemon: {'running' if info['daemon_running'] else 'stopped'} | "
                    f"backend: {info.get('backend', 'auto')} | "
                    f"connected: {info.get('connected', False)} | "
                    f"restore_token: {'saved' if info.get('has_restore_token') else 'none'}"
                )
                if info.get("granted_devices") is not None and info.get("backend") == "portal":
                    devs = ",".join(info["granted_devices"]) or "none"
                    print(f"  granted_devices: {devs}")
                for warn in info.get("warnings") or []:
                    print(f"  WARNING: {warn}")
                for m in info.get("monitors") or []:
                    print(
                        f"  monitor {m['index']} (node {m['node_id']}): "
                        f"logical={m['logical_w']}x{m['logical_h']} "
                        f"buffer={m['buffer_w']}x{m['buffer_h']} "
                        f"origin=({m['origin_x']},{m['origin_y']})"
                    )
            return 0

        if cmd == "connect":
            res = client.call(
                "connect",
                {"reset_token": args.reset_token},
                timeout=config.CONNECT_TIMEOUT_SEC + 10.0,
            )
            _print_json(res)
            return 0

        if cmd == "disconnect":
            if not client.is_running():
                _print_json({"connected": False, "daemon_running": False})
                return 0
            _print_json(client.call("disconnect", auto_start=False))
            return 0

        if cmd == "stop":
            if not client.is_running():
                print("agy-cursor daemon is not running.")
                return 0
            _print_json(client.call("stop", auto_start=False))
            return 0

        if cmd == "screens":
            info = client.call("status")
            if not info.get("connected"):
                info = client.call("connect", timeout=config.CONNECT_TIMEOUT_SEC + 10.0)
            monitors = info.get("monitors") or []
            if args.json:
                _print_json(monitors)
            else:
                for m in monitors:
                    print(
                        f"monitor {m['index']} (node {m['node_id']}): "
                        f"logical={m['logical_w']}x{m['logical_h']} "
                        f"buffer={m['buffer_w']}x{m['buffer_h']} "
                        f"origin=({m['origin_x']},{m['origin_y']})"
                    )
            return 0

        if cmd == "screenshot":
            out_path = Path(args.output).expanduser()
            fmt = args.format
            if fmt is None:
                fmt = "jpeg" if out_path.suffix.lower() in (".jpg", ".jpeg") else "png"
            region = _parse_region(args.region) if args.region else None
            res = client.call(
                "capture",
                {
                    "monitor": args.monitor,
                    "format": fmt,
                    "quality": args.quality,
                    "max_width": args.max_width,
                    "region": region,
                    "grid": args.grid,
                    "grid_step": args.grid_step,
                    "grid_space": args.grid_space,
                    "fresh": not args.no_fresh,
                },
                timeout=config.CONNECT_TIMEOUT_SEC + 10.0,
            )
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(base64.b64decode(res["image_b64"]))
            mapping = imaging.CaptureMapping.from_dict(res["mapping"])
            print(f"Saved {out_path} ({res['size_bytes']} bytes, {res['mime_type']})")
            print(mapping.describe(default_coord_space="logical"))
            return 0

        if cmd == "move":
            if args.relative:
                res = client.call("move", {"dx": args.x, "dy": args.y, "monitor": args.monitor})
            else:
                lx, ly = _resolve_cli_xy(args.monitor, args.x, args.y, args.space)
                res = client.call(
                    "move",
                    {
                        "x": lx,
                        "y": ly,
                        "monitor": args.monitor,
                        "smooth": args.smooth,
                        "duration_ms": args.duration_ms,
                    },
                )
            _print_json(res)
            return 0

        if cmd == "click":
            if len(args.coords) not in (0, 2):
                raise ValueError("click accepts either 0 or 2 coordinate arguments (X Y)")
            lx = ly = None
            if len(args.coords) == 2:
                lx, ly = _resolve_cli_xy(args.monitor, args.coords[0], args.coords[1], args.space)
            res = client.call(
                "click",
                {
                    "x": lx,
                    "y": ly,
                    "monitor": args.monitor,
                    "button": args.button,
                    "clicks": args.clicks,
                    "hold_ms": args.hold_ms,
                },
            )
            _print_json(res)
            return 0

        if cmd == "drag":
            sx, sy = _resolve_cli_xy(args.monitor, args.x1, args.y1, args.space)
            ex, ey = _resolve_cli_xy(args.monitor, args.x2, args.y2, args.space)
            res = client.call(
                "drag",
                {
                    "start_x": sx,
                    "start_y": sy,
                    "end_x": ex,
                    "end_y": ey,
                    "monitor": args.monitor,
                    "button": args.button,
                    "duration_ms": args.duration_ms,
                    "steps": args.steps,
                },
            )
            _print_json(res)
            return 0

        if cmd == "scroll":
            lx = ly = None
            if args.x is not None and args.y is not None:
                lx, ly = _resolve_cli_xy(args.monitor, args.x, args.y, args.space)
            res = client.call(
                "scroll",
                {
                    "dy": args.dy,
                    "dx": args.dx,
                    "x": lx,
                    "y": ly,
                    "monitor": args.monitor,
                    "smooth": args.smooth,
                },
            )
            _print_json(res)
            return 0

        if cmd == "key":
            res = client.call(
                "key_combo",
                {"combo": args.combo, "action": args.action, "hold_ms": args.hold_ms},
            )
            _print_json(res)
            return 0

        if cmd == "type":
            res = client.call(
                "type_text",
                {
                    "text": args.text,
                    "method": args.method,
                    "paste_shortcut": args.paste_shortcut,
                    "restore_clipboard": not args.no_restore_clipboard,
                    "press_enter": args.enter,
                    "delay_ms": args.delay_ms,
                },
            )
            _print_json(res)
            return 0

        if cmd == "clipboard":
            if args.clip_cmd == "get":
                res = client.call("clipboard_get")
                print(res["text"], end="")
            else:
                res = client.call("clipboard_set", {"text": args.text})
                _print_json(res)
            return 0

        parser.error(f"Unknown command: {cmd}")
        return 2
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
