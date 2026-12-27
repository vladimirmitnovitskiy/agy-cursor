"""Unit and integration tests for agy-cursor (no live Wayland portal required)."""

from __future__ import annotations

import base64
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from agy_cursor import backends, client, config, daemon, imaging, keymap, mcp_server  # noqa: E402
from agy_cursor.backends import portal, windows, wlroots, x11  # noqa: E402


class TestKeymap(unittest.TestCase):
    def test_mouse_buttons(self) -> None:
        self.assertEqual(keymap.resolve_button("left"), 0x110)
        self.assertEqual(keymap.resolve_button("right"), 0x111)
        self.assertEqual(keymap.resolve_button("middle"), 0x112)
        self.assertEqual(keymap.resolve_button("back"), 0x113)
        self.assertEqual(keymap.resolve_button("forward"), 0x114)
        with self.assertRaises(ValueError):
            keymap.resolve_button("unknown_btn")

    def test_evdev_combos_layout_independent(self) -> None:
        specs = keymap.parse_combo("ctrl+shift+t")
        self.assertEqual([(s.is_keysym, s.code) for s in specs], [(False, 29), (False, 42), (False, 20)])

        specs2 = keymap.parse_combo("alt+F4")
        self.assertEqual([(s.is_keysym, s.code) for s in specs2], [(False, 56), (False, 62)])

        specs3 = keymap.parse_combo("super")
        self.assertEqual([(s.is_keysym, s.code) for s in specs3], [(False, 125)])

        specs_plus = keymap.parse_combo("ctrl++")
        self.assertEqual(specs_plus[0].code, 29)
        self.assertTrue(specs_plus[1].is_keysym)
        self.assertEqual(specs_plus[1].code, 0x002B)

    def test_typing_method_selection(self) -> None:
        self.assertFalse(keymap.should_use_clipboard("hello world", "auto"))
        self.assertTrue(keymap.should_use_clipboard("Привет, мир!", "auto"))
        self.assertTrue(keymap.should_use_clipboard("line1\nline2", "auto"))
        self.assertTrue(keymap.should_use_clipboard("x" * 60, "auto"))
        self.assertTrue(keymap.should_use_clipboard("hi", "clipboard"))
        self.assertFalse(keymap.should_use_clipboard("Привет", "keysym"))


class TestImaging(unittest.TestCase):
    def test_hidpi_resize_and_mapping(self) -> None:
        raw = Image.new("RGB", (3840, 2160), (40, 80, 120))
        data, mime, mapping = imaging.process_capture(
            raw,
            monitor=0,
            stream_id=42,
            origin_x=0,
            origin_y=0,
            logical_w=1920,
            logical_h=1080,
            fmt="jpeg",
            quality=80,
            max_width=1280,
            grid=True,
        )
        self.assertEqual(mime, "image/jpeg")
        decoded = Image.open(io.BytesIO(data))
        self.assertEqual(decoded.size, (1280, 720))
        self.assertEqual(mapping.image_w, 1280)
        self.assertEqual(mapping.logical_w, 1920)

        lx, ly = mapping.to_logical(640, 360, "image")
        self.assertAlmostEqual(lx, 960.0)
        self.assertAlmostEqual(ly, 540.0)

        nx, ny = mapping.to_logical(500, 250, "normalized")
        self.assertAlmostEqual(nx, 960.0)
        self.assertAlmostEqual(ny, 270.0)

    def test_region_crop_mapping(self) -> None:
        raw = Image.new("RGB", (1920, 1080), (10, 20, 30))
        data, mime, mapping = imaging.process_capture(
            raw,
            monitor=1,
            stream_id=77,
            origin_x=1920,
            origin_y=0,
            logical_w=1920,
            logical_h=1080,
            fmt="png",
            max_width=1440,
            region={"x": 400, "y": 200, "width": 400, "height": 300},
        )
        self.assertEqual(mime, "image/png")
        decoded = Image.open(io.BytesIO(data))
        self.assertEqual(decoded.size, (400, 300))
        self.assertTrue(mapping.is_cropped)

        lx, ly = mapping.to_logical(200, 150, "image")
        self.assertAlmostEqual(lx, 600.0)
        self.assertAlmostEqual(ly, 350.0)

    def test_reject_non_finite_coords(self) -> None:
        mapping = imaging.CaptureMapping(
            monitor=0,
            stream_id=1,
            origin_x=0,
            origin_y=0,
            logical_w=1920,
            logical_h=1080,
            crop_x=0,
            crop_y=0,
            crop_w=1920,
            crop_h=1080,
            image_w=1280,
            image_h=720,
            buffer_w=1920,
            buffer_h=1080,
        )
        with self.assertRaises(ValueError):
            mapping.to_logical(float("nan"), 10.0, "image")


class TestConfigState(unittest.TestCase):
    def test_restore_token_permissions_and_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            state_file = state_dir / "state.json"
            with mock.patch.object(config, "STATE_DIR", state_dir), mock.patch.object(
                config, "STATE_FILE", state_file
            ):
                self.assertIsNone(config.get_restore_token())
                config.set_restore_token("tok-123")
                self.assertEqual(config.get_restore_token(), "tok-123")
                mode = stat.S_IMODE(state_file.stat().st_mode)
                self.assertEqual(mode, 0o600)
                config.set_restore_token(None)
                self.assertIsNone(config.get_restore_token())


class _FakeBackend:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    def status(self) -> dict:
        return {
            "connected": True,
            "connecting": False,
            "cursor_mode": "EMBEDDED",
            "has_restore_token": True,
            "started_at": 1.0,
            "last_error": None,
            "last_pointer": None,
            "pressed_buttons": [],
            "pressed_keys_count": 0,
            "monitors": [
                {
                    "index": 0,
                    "node_id": 42,
                    "serial": "99",
                    "origin_x": 0,
                    "origin_y": 0,
                    "logical_w": 1920,
                    "logical_h": 1080,
                    "buffer_w": 1920,
                    "buffer_h": 1080,
                    "source_type": 1,
                    "has_frame": True,
                    "frame_seq": 3,
                    "error": None,
                }
            ],
        }

    def connect(self, **_kw):
        return self.status()

    def disconnect(self):
        return {"connected": False, "monitors": []}

    def shutdown(self):
        pass

    def capture(self, **kw):
        self.calls.append(("capture", kw))
        img = Image.new("RGB", (1920, 1080), (50, 100, 150))
        return imaging.process_capture(
            img,
            monitor=kw.get("monitor", 0),
            stream_id=42,
            origin_x=0,
            origin_y=0,
            logical_w=1920,
            logical_h=1080,
            fmt=kw.get("fmt", "jpeg"),
            quality=kw.get("quality", 82),
            max_width=kw.get("max_width", 1440),
            region=kw.get("region"),
            grid=kw.get("grid", False),
            grid_step=kw.get("grid_step", 0),
            grid_space=kw.get("grid_space", "image"),
        )

    def click(self, **kw):
        self.calls.append(("click", kw))
        return {"ok": True, "x": kw["x"], "y": kw["y"]}

    def move(self, **kw):
        self.calls.append(("move", kw))
        return {"ok": True, **kw}

    def button(self, **kw):
        return {"ok": True, **kw}

    def drag(self, **kw):
        return {"ok": True, **kw}

    def scroll(self, **kw):
        return {"ok": True, **kw}

    def key_combo(self, **kw):
        return {"ok": True, **kw}

    def type_text(self, **kw):
        return {"ok": True, **kw}

    def clipboard_get(self):
        return {"text": "hello", "available": True}

    def clipboard_set(self, **kw):
        return {"ok": True, "length": len(kw["text"])}


class TestDaemonAndMcp(unittest.TestCase):
    def test_daemon_socket_and_mcp_per_client_mappings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sock_path = Path(tmp) / "daemon.sock"
            app = daemon.CursorDaemon(idle_disconnected_timeout=0)
            fake = _FakeBackend()
            app.backend = fake  # type: ignore[assignment]
            server = daemon._ThreadingUnixServer(str(sock_path), daemon._RequestHandler, app)
            os.chmod(sock_path, 0o600)
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            thread.start()
            try:
                orig_call = client.call

                def _patched_call(method, params=None, **kw):
                    kw["socket_path"] = sock_path
                    kw["auto_start"] = False
                    return orig_call(method, params, **kw)

                with mock.patch.object(client, "call", side_effect=_patched_call), mock.patch.object(
                    client, "is_running", side_effect=lambda **kw: True
                ):
                    srv_cli = mcp_server.McpServer()
                    srv_gui = mcp_server.McpServer()

                    # MCP initialize handshake
                    init_resp = srv_cli.handle_message(
                        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}}
                    )
                    self.assertEqual(init_resp["result"]["protocolVersion"], "2025-03-26")

                    # Notification produces no response
                    self.assertIsNone(
                        srv_cli.handle_message({"jsonrpc": "2.0", "method": "notifications/initialized"})
                    )

                    # CLI client captures full screen resized to 960x540
                    content_cli, is_err = srv_cli.call_tool("screen_capture", {"max_width": 960})
                    self.assertFalse(is_err)
                    self.assertEqual(content_cli[0]["type"], "image")
                    raw_img = base64.b64decode(content_cli[0]["data"])
                    self.assertEqual(Image.open(io.BytesIO(raw_img)).size, (960, 540))

                    # GUI client captures zoomed region [400..800, 200..500]
                    content_gui, is_err2 = srv_gui.call_tool(
                        "screen_capture",
                        {
                            "region": {"x": 400, "y": 200, "width": 400, "height": 300},
                            "coord_space": "logical",
                        },
                    )
                    self.assertFalse(is_err2)
                    self.assertEqual(content_gui[0]["type"], "image")

                    # Each client's click maps independently through its own capture frame
                    _, err_c = srv_cli.call_tool("mouse_click", {"x": 480, "y": 270})
                    self.assertFalse(err_c)
                    _, err_g = srv_gui.call_tool("mouse_click", {"x": 200, "y": 150})
                    self.assertFalse(err_g)

                    clicks = [params for name, params in fake.calls if name == "click"]
                    self.assertAlmostEqual(clicks[0]["x"], 960.0)
                    self.assertAlmostEqual(clicks[0]["y"], 540.0)
                    self.assertAlmostEqual(clicks[1]["x"], 600.0)
                    self.assertAlmostEqual(clicks[1]["y"], 350.0)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2.0)

    def test_mcp_stdio_subprocess_list_tools(self) -> None:
        proc = subprocess.Popen(
            [str(REPO_ROOT / "bin" / "agy-cursor"), "mcp"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            reqs = [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            ]
            assert proc.stdin and proc.stdout
            for r in reqs:
                proc.stdin.write(json.dumps(r) + "\n")
            proc.stdin.flush()
            resp1 = json.loads(proc.stdout.readline())
            resp2 = json.loads(proc.stdout.readline())
            proc.stdin.close()
            proc.wait(timeout=3.0)
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()

            self.assertEqual(resp1["id"], 1)
            self.assertEqual(resp1["result"]["serverInfo"]["name"], "agy-cursor")
            self.assertEqual(resp2["id"], 2)
            names = {t["name"] for t in resp2["result"]["tools"]}
            self.assertIn("screen_capture", names)
            if sys.platform.startswith("linux"):
                self.assertLessEqual({"see", "act"}, names)
                # Per-step tools stay callable but unlisted, so models use act.
                self.assertNotIn("mouse_click", names)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2.0)
            if proc.stdout and not proc.stdout.closed:
                proc.stdout.close()
            if proc.stderr and not proc.stderr.closed:
                proc.stderr.close()

    def test_gstreamer_sample_to_pil_odd_stride(self) -> None:
        _GLib, _Gio, _Xdp, Gst, GstVideo = portal._load_gi()
        Gst.init(None)
        pipeline = Gst.parse_launch(
            "videotestsrc num-buffers=1 ! video/x-raw,format=RGB,width=333,height=222 "
            "! appsink name=sink sync=false"
        )
        sink = pipeline.get_by_name("sink")
        pipeline.set_state(Gst.State.PLAYING)
        try:
            sample = sink.emit("try-pull-sample", 3 * Gst.SECOND)
            self.assertIsNotNone(sample)
            img = portal._sample_to_pil(sample, GstVideo)
            self.assertIsNotNone(img)
            assert img is not None
            self.assertEqual(img.size, (333, 222))
            self.assertEqual(img.mode, "RGB")
        finally:
            pipeline.set_state(Gst.State.NULL)


class TestPortabilityAndBackends(unittest.TestCase):
    def test_xrandr_and_xdotool_helpers(self) -> None:
        sample = (
            "Screen 0: minimum 320 x 200, current 4480 x 1440\n"
            "DP-1 connected primary 1920x1080+0+0 (normal left) 527mm x 296mm\n"
            "HDMI-1 connected 2560x1440+1920+0 (normal left) 597mm x 336mm\n"
            "DP-2 disconnected\n"
        )
        mons = x11.parse_xrandr_output(sample)
        self.assertEqual(len(mons), 2)
        self.assertEqual((mons[0].name, mons[0].logical_w, mons[0].origin_x), ("DP-1", 1920, 0))
        self.assertEqual((mons[1].name, mons[1].logical_w, mons[1].origin_x), ("HDMI-1", 2560, 1920))
        self.assertEqual(x11.format_xdotool_combo("ctrl+shift+t"), "ctrl+shift+t")
        self.assertEqual(x11.format_xdotool_combo("alt+F4"), "alt+F4")
        self.assertEqual(x11.format_xdotool_combo("ctrl++"), "ctrl+plus")
        self.assertEqual(x11.format_xdotool_combo("enter"), "Return")

    def test_wlroots_parsers(self) -> None:
        wlr_json = json.dumps(
            [
                {
                    "name": "DP-1",
                    "enabled": True,
                    "position": {"x": 0, "y": 0},
                    "scale": 2.0,
                    "modes": [{"width": 3840, "height": 2160, "current": True}],
                },
                {"name": "HDMI-1", "enabled": False, "modes": []},
            ]
        )
        mons = wlroots.parse_wlr_randr_json(wlr_json)
        self.assertEqual(len(mons), 1)
        self.assertEqual((mons[0].name, mons[0].logical_w, mons[0].buffer_w), ("DP-1", 1920, 3840))

        hypr_json = json.dumps(
            [{"name": "eDP-1", "x": 0, "y": 0, "width": 2560, "height": 1600, "scale": 1.6}]
        )
        hmons = wlroots.parse_hyprctl_monitors_json(hypr_json)
        self.assertEqual((hmons[0].logical_w, hmons[0].logical_h), (1600, 1000))

    def test_portal_stream_entry_parser_and_pipewiresrc_spec(self) -> None:
        streams = portal.parse_stream_entries(
            [
                {
                    "node_id": 42,
                    "props": {
                        "position": (1920, 0),
                        "size": (1920, 1080),
                        "pipewire-serial": 999,
                        "source_type": 1,
                        "id": "stream-0",
                    },
                }
            ]
        )
        self.assertEqual(len(streams), 1)
        self.assertEqual((streams[0].node_id, streams[0].serial, streams[0].origin_x), (42, "999", 1920))

        # Older GStreamer without target-object / on-disconnect falls back to path=
        class _FakeProp:
            def __init__(self, name: str) -> None:
                self.name = name

        class _FakeElem:
            def list_properties(self):
                return [_FakeProp("fd"), _FakeProp("path")]

        class _FakeFactory:
            @staticmethod
            def make(_name, _alias):
                return _FakeElem()

        class _FakeGst:
            ElementFactory = _FakeFactory

        spec = portal._build_pipewiresrc_spec(_FakeGst, 7, 42, "999")
        self.assertIn("fd=7", spec)
        self.assertIn('path="42"', spec)
        self.assertNotIn("target-object", spec)
        self.assertNotIn("on-disconnect", spec)

    def test_backend_auto_detection(self) -> None:
        with mock.patch.dict(
            os.environ,
            {
                "AGY_CURSOR_BACKEND": "auto",
                "XDG_SESSION_TYPE": "x11",
                "WAYLAND_DISPLAY": "",
                "DISPLAY": ":0",
                "XDG_CURRENT_DESKTOP": "XFCE",
            },
            clear=False,
        ), mock.patch.object(
            backends.shutil, "which", side_effect=lambda n: f"/usr/bin/{n}" if n in ("xdotool", "scrot", "xclip") else None
        ):
            report = backends.probe_environment()
            self.assertEqual(report["selected_backend"], "x11")
            self.assertTrue(report["selected_ready"])

        with mock.patch.dict(
            os.environ,
            {
                "AGY_CURSOR_BACKEND": "auto",
                "XDG_SESSION_TYPE": "wayland",
                "WAYLAND_DISPLAY": "wayland-1",
                "DISPLAY": "",
                "XDG_CURRENT_DESKTOP": "Hyprland",
            },
            clear=False,
        ), mock.patch.object(
            backends.shutil, "which", side_effect=lambda n: f"/usr/bin/{n}" if n in ("grim", "ydotool", "wl-copy", "wl-paste") else None
        ):
            report2 = backends.probe_environment()
            self.assertEqual(report2["selected_backend"], "wlroots")
            self.assertTrue(report2["selected_ready"])

        with mock.patch.dict(os.environ, {"AGY_CURSOR_BACKEND": "x11"}, clear=False):
            report3 = backends.probe_environment()
            self.assertEqual(report3["selected_backend"], "x11")

    def test_dbus_portal_persist_only_on_select_devices_and_fallback(self) -> None:
        GLib, Gio, _Xdp, _Gst, _GstVideo = portal._load_gi()

        class _FakeBus:
            def __init__(self) -> None:
                self.subs: list[int] = []

            def get_unique_name(self) -> str:
                return ":1.42"

            def signal_subscribe(self, *_args):
                sid = len(self.subs) + 1
                self.subs.append(sid)
                return sid

            def signal_unsubscribe(self, _sid) -> None:
                pass

        for fail_persist in (False, True):
            calls: list[tuple[str, str, dict]] = []
            sess = portal._DBusPortalSession(GLib, Gio, _FakeBus(), lambda: None)

            def _fake_prop(iface, prop, default):
                if iface == portal.IFACE_RD and prop == "version":
                    return 2
                if iface == portal.IFACE_SC and prop == "AvailableCursorModes":
                    return 2
                return default

            def _fake_req(iface, method, make_params, timeout_sec=120.0):
                del timeout_sec
                unpacked = make_params("tok").unpack()
                opts = unpacked[-1]
                calls.append((iface, method, opts))
                if method == "CreateSession":
                    return {"session_handle": "/org/freedesktop/portal/desktop/session/1_42/s1"}
                if method == "SelectDevices" and fail_persist and "persist_mode" in opts:
                    raise RuntimeError(
                        "GDBus.Error:org.freedesktop.portal.Error.InvalidArgument: "
                        "Remote desktop sessions cannot persist"
                    )
                if method == "Start":
                    return {
                        "restore_token": "new-tok",
                        "streams": [(55, {"size": (1920, 1080), "position": (0, 0)})],
                    }
                return {}

            with mock.patch.object(sess, "_get_portal_prop", side_effect=_fake_prop), mock.patch.object(
                sess, "_portal_request", side_effect=_fake_req
            ), mock.patch.object(sess, "close"):
                sess.start(restore_token="old-tok")

            sel_src = [opts for iface, method, opts in calls if method == "SelectSources"]
            self.assertEqual(len(sel_src), 1)
            self.assertNotIn("persist_mode", sel_src[0])
            self.assertNotIn("restore_token", sel_src[0])

            sel_dev = [opts for iface, method, opts in calls if method == "SelectDevices"]
            if fail_persist:
                self.assertEqual(len(sel_dev), 2)
                self.assertIn("persist_mode", sel_dev[0])
                self.assertNotIn("persist_mode", sel_dev[1])
                self.assertNotIn("restore_token", sel_dev[1])
            else:
                self.assertEqual(len(sel_dev), 1)
                self.assertEqual(sel_dev[0]["persist_mode"], 2)
                self.assertEqual(sel_dev[0]["restore_token"], "old-tok")
            self.assertEqual(sess.get_restore_token(), "new-tok")

    def test_plugin_and_repo_have_no_hardcoded_user_paths(self) -> None:
        cfg = json.loads((REPO_ROOT / "plugin" / "mcp_config.json").read_text(encoding="utf-8"))
        self.assertEqual(cfg["mcpServers"]["agy-cursor"]["command"], "agy-cursor")
        import tomllib

        pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(pyproject["project"]["scripts"]["agy-cursor"], "agy_cursor.cli:main")
        for path in REPO_ROOT.rglob("*"):
            if (
                path.is_file()
                and "__pycache__" not in path.parts
                and ".git" not in path.parts
                and path.name != "test_unit.py"
            ):
                text = path.read_text(encoding="utf-8")
                self.assertNotIn("/home/", text, f"Hardcoded /home/ path in {path}")


class TestPortalPermissionsAndEosRecovery(unittest.TestCase):
    def test_record_granted_devices_clears_view_only_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            state_file = state_dir / "state.json"
            with mock.patch.object(config, "STATE_DIR", state_dir), mock.patch.object(
                config, "STATE_FILE", state_file
            ):
                config.set_restore_token("stale-tok")
                be = portal.PortalBackend()
                be._portal_mode = "dbus"
                be._record_granted_devices(0, False, "bad-tok", had_token=True)
                self.assertIsNone(config.get_restore_token())
                self.assertTrue(be.status()["warnings"])
                self.assertEqual(be.status()["granted_devices"], [])

                with self.assertRaises(RuntimeError) as ctx:
                    be._require_input_permission(portal.DEVICE_POINTER, "mouse_move")
                self.assertIn("reset_token=true", str(ctx.exception))

                # Full permission saves the rotated token and clears warnings.
                be._record_granted_devices(3, True, "good-tok", had_token=False)
                self.assertEqual(config.get_restore_token(), "good-tok")
                self.assertEqual(be.status()["granted_devices"], ["keyboard", "pointer"])
                self.assertEqual(be.status()["warnings"], [])
                be._require_input_permission(portal.DEVICE_KEYBOARD, "keyboard_key")

    def test_wrap_input_error_translates_notify_pointer(self) -> None:
        be = portal.PortalBackend()
        be._granted_devices = 0
        err = be._wrap_input_error(
            RuntimeError("GDBus.Error: Session is not allowed to call NotifyPointer methods (0)"),
            portal.DEVICE_KEYBOARD,
            "keyboard_key",
        )
        self.assertIn("keyboard", str(err))
        self.assertIn("reset_token=true", str(err))

    def test_hidpi_pointer_scaling_anchor_buffer_and_logical(self) -> None:
        with mock.patch.dict(
            os.environ,
            {"AGY_CURSOR_POINTER_SPACE": "auto", "XDG_CURRENT_DESKTOP": "GNOME"},
            clear=False,
        ):
            self.assertEqual(portal.resolve_pointer_coord_space(), "anchor")
        with mock.patch.dict(
            os.environ,
            {"AGY_CURSOR_POINTER_SPACE": "auto", "XDG_CURRENT_DESKTOP": "KDE", "DESKTOP_SESSION": "plasma", "GNOME_DESKTOP_SESSION_ID": ""},
            clear=False,
        ):
            self.assertEqual(portal.resolve_pointer_coord_space(), "logical")
        with mock.patch.dict(os.environ, {"AGY_CURSOR_POINTER_SPACE": "buffer"}, clear=False):
            self.assertEqual(portal.resolve_pointer_coord_space(), "buffer")
        with mock.patch.dict(os.environ, {"AGY_CURSOR_POINTER_SPACE": "logical"}, clear=False):
            self.assertEqual(portal.resolve_pointer_coord_space(), "logical")

        st = portal.MonitorStream(
            index=0,
            node_id=126,
            serial=None,
            origin_x=0,
            origin_y=0,
            logical_w=1920,
            logical_h=1200,
            latest_size=(3200, 2000),
            source_type=1,
        )
        sent: list[tuple[str, tuple]] = []

        be = portal.PortalBackend()
        be._connected = True
        be._granted_devices = 3
        be._pointer_coord_space = "anchor"
        be._streams = [st]
        be._call_on_loop = lambda fn, timeout=30.0: fn()  # type: ignore[assignment]
        be._active_session_present = lambda: True  # type: ignore[assignment]
        be._sess_pointer_position = lambda sid, x, y: sent.append(("pos", (sid, x, y)))  # type: ignore[assignment]
        be._sess_pointer_motion = lambda dx, dy: sent.append(("rel", (dx, dy)))  # type: ignore[assignment]
        be._sess_pointer_button = lambda code, pressed: sent.append(("btn", (code, pressed)))  # type: ignore[assignment]

        # Anchor mode (default on GNOME/Mutter): anchor at interior (960, 600) which
        # Mutter lands at (576, 360), then exact 1:1 relative motion to (1440, 400).
        res = be.move(x=1440, y=400)
        self.assertAlmostEqual(res["x"], 1440.0)
        self.assertAlmostEqual(res["y"], 400.0)
        self.assertEqual(sent[0], ("pos", (126, 960.0, 600.0)))
        self.assertEqual(sent[1][0], "rel")
        self.assertAlmostEqual(sent[1][1][0], 864.0, places=2)
        self.assertAlmostEqual(sent[1][1][1], 40.0, places=2)

        # Bottom-right logical pixel (1919, 1199) is fully reachable without Invalid position
        sent.clear()
        be.move(x=1919, y=1199)
        self.assertEqual(sent[0], ("pos", (126, 960.0, 600.0)))
        self.assertAlmostEqual(sent[1][1][0], 1343.0, places=2)
        self.assertAlmostEqual(sent[1][1][1], 839.0, places=2)

        # Smooth move anchors once at start, then emits pure relative deltas
        sent.clear()
        be.move(x=100, y=100, smooth=True, duration_ms=10, steps=3)
        self.assertEqual([e[0] for e in sent], ["pos", "rel", "rel", "rel", "rel"])
        self.assertAlmostEqual(be._last_pointer["x"], 100.0)

        # Drag anchors once at start, presses button, drags via pure relative deltas, releases
        sent.clear()
        be.drag(start_x=100, start_y=100, end_x=1440, end_y=400, duration_ms=10, steps=3)
        self.assertEqual([e[0] for e in sent], ["pos", "rel", "btn", "rel", "rel", "rel", "btn"])
        total_drag_dx = sum(e[1][0] for e in sent[3:6])
        total_drag_dy = sum(e[1][1] for e in sent[3:6])
        self.assertAlmostEqual(total_drag_dx, 1340.0, places=2)
        self.assertAlmostEqual(total_drag_dy, 300.0, places=2)

        # Explicit buffer mode scales directly to 3200x2000
        sent.clear()
        be._pointer_coord_space = "buffer"
        be.move(x=1440, y=400)
        self.assertAlmostEqual(sent[-1][1][1], 2400.0, places=2)
        self.assertAlmostEqual(sent[-1][1][2], 666.67, places=2)

        # Logical mode leaves coordinates unscaled even when buffer != logical
        sent.clear()
        be._pointer_coord_space = "logical"
        be.move(x=1440, y=400)
        self.assertAlmostEqual(sent[-1][1][1], 1440.0, places=2)
        self.assertAlmostEqual(sent[-1][1][2], 400.0, places=2)

    def test_wait_for_frame_restarts_pipeline_on_eos(self) -> None:
        be = portal.PortalBackend()
        be._connected = True
        st = portal.MonitorStream(
            index=0,
            node_id=75,
            serial=None,
            origin_x=0,
            origin_y=0,
            logical_w=1920,
            logical_h=1200,
            source_type=1,
            error="PipeWire stream ended (EOS)",
        )
        be._streams = [st]

        def _fake_restart(mon: int) -> None:
            self.assertEqual(mon, 0)
            with be._frame_cond:
                st.error = None
                st.latest_frame = Image.new("RGB", (64, 64), (1, 2, 3))
                st.frame_seq = 1
                st.frame_ts = 10.0
                be._frame_cond.notify_all()

        with mock.patch.object(be, "_restart_stream_pipeline", side_effect=_fake_restart) as m_restart:
            got = be._wait_for_frame(0, min_seq=1, timeout=1.0, allow_restart=True)
            self.assertEqual(got.frame_seq, 1)
            m_restart.assert_called_once_with(0)


class TestWindowsBackendAndTcpIpc(unittest.TestCase):
    def test_windows_struct_sizes_and_helpers(self) -> None:
        import ctypes

        if ctypes.sizeof(ctypes.c_void_p) == 8:
            self.assertEqual(ctypes.sizeof(windows.INPUT), 40)
            self.assertEqual(ctypes.sizeof(windows.MOUSEINPUT), 32)
            self.assertEqual(ctypes.sizeof(windows.KEYBDINPUT), 24)
            self.assertEqual(ctypes.sizeof(windows.CURSORINFO), 24)
        self.assertEqual(ctypes.sizeof(windows.BITMAPINFOHEADER), 40)

        # Virtual screen with a monitor to the left (-1920..1920)
        self.assertEqual(windows.normalize_virtual_screen_xy(-1920, 0, -1920, 0, 3840, 1080), (0, 0))
        self.assertEqual(windows.normalize_virtual_screen_xy(1919, 1079, -1920, 0, 3840, 1080), (65535, 65535))

        self.assertEqual(windows.parse_windows_combo("ctrl+shift+t"), [0x11, 0x10, 0x54])
        self.assertEqual(windows.parse_windows_combo("win+d"), [0x5B, 0x44])
        self.assertEqual(windows.parse_windows_combo("ctrl++"), [0x11, 0xBB])

        # UTF-16LE encoding keeps Cyrillic and emoji surrogate pairs intact
        units = windows.text_to_utf16_units("Привет 😀\r\n")
        self.assertEqual(units[-1], 0x000A)
        self.assertGreater(len(units), len("Привет 😀\n"))

        # Scroll sign: dy>0 (down) -> negative Win32 WHEEL_DELTA as uint32
        self.assertEqual(windows._wheel_mouse_data(1, vertical=True), 0xFFFFFF88)
        self.assertEqual(windows._wheel_mouse_data(1, vertical=False), 120)

    def test_windows_backend_mocked_actions(self) -> None:
        sent_events: list[tuple[int, int, int, int]] = []
        send_calls: list[int] = []

        class _FakeUser32:
            def GetSystemMetrics(self, idx: int) -> int:
                return {76: 0, 77: 0, 78: 1920, 79: 1080}[idx]

            def SendInput(self, count: int, arr, _size: int) -> int:
                send_calls.append(count)
                for i in range(count):
                    inp = arr[i]
                    if inp.type == windows.INPUT_MOUSE:
                        sent_events.append((0, inp.u.mi.dwFlags, inp.u.mi.dx, inp.u.mi.mouseData))
                    else:
                        sent_events.append((1, inp.u.ki.dwFlags, inp.u.ki.wVk, inp.u.ki.wScan))
                return count

        class _FakeApi:
            user32 = _FakeUser32()
            gdi32 = object()
            kernel32 = object()

        be = windows.WindowsBackend(api=_FakeApi())
        be._monitors = [
            windows.MonitorInfo(
                index=0, name="DISPLAY1", origin_x=0, origin_y=0, logical_w=1920, logical_h=1080
            )
        ]
        be.move(x=960, y=540)
        be.click(button="right", clicks=1)
        be.scroll(dy=2)
        be.key_combo(combo="ctrl+c")
        send_calls.clear()
        be.type_text(text="Привет 😀")
        # All UTF-16 events (including surrogate pair) batched into a single SendInput call.
        self.assertEqual(len(send_calls), 1)
        self.assertGreater(send_calls[0], 10)

        self.assertTrue(any(e[0] == 0 and (e[1] & windows.MOUSEEVENTF_ABSOLUTE) for e in sent_events))
        self.assertTrue(any(e[0] == 0 and e[1] == windows.MOUSEEVENTF_RIGHTDOWN for e in sent_events))
        self.assertTrue(any(e[0] == 0 and e[1] == windows.MOUSEEVENTF_WHEEL for e in sent_events))
        self.assertTrue(any(e[0] == 1 and e[2] == 0x11 for e in sent_events))
        self.assertTrue(any(e[0] == 1 and (e[1] & windows.KEYEVENTF_UNICODE) and e[3] == ord("П") for e in sent_events))
        # Emoji surrogate pair sent in a single batch (high+low down, high+low up)
        self.assertTrue(any(e[0] == 1 and (e[1] & windows.KEYEVENTF_UNICODE) and e[3] == 0xD83D for e in sent_events))
        self.assertTrue(any(e[0] == 1 and (e[1] & windows.KEYEVENTF_UNICODE) and e[3] == 0xDE00 for e in sent_events))

    def test_windows_auto_detection(self) -> None:
        with mock.patch.object(backends.platform, "system", return_value="Windows"), mock.patch.dict(
            os.environ, {"AGY_CURSOR_BACKEND": "auto"}, clear=False
        ):
            report = backends.probe_environment()
            self.assertEqual(report["selected_backend"], "windows")
            self.assertTrue(report["selected_ready"])
            self.assertEqual(report["clipboard_tool"], "win32")

    def test_tcp_loopback_ipc_auth(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ep_file = Path(tmp) / "daemon.json"
            app = daemon.CursorDaemon(idle_disconnected_timeout=0)
            app.backend = _FakeBackend()  # type: ignore[assignment]
            app.auth_token = "secret-token-xyz"
            server = daemon._ThreadingLoopbackServer(("127.0.0.1", 0), daemon._RequestHandler, app)
            host, port = server.server_address[:2]
            config.atomic_write_json(
                ep_file,
                {"transport": "tcp", "host": host, "port": port, "token": app.auth_token},
            )
            t = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            t.start()
            try:
                res = client.call("ping", auto_start=False, endpoint_file=ep_file)
                self.assertTrue(res["pong"])

                bad_ep = Path(tmp) / "bad.json"
                config.atomic_write_json(
                    bad_ep, {"transport": "tcp", "host": host, "port": port, "token": "wrong"}
                )
                with self.assertRaises(client.DaemonError):
                    client.call("ping", auto_start=False, endpoint_file=bad_ep)
            finally:
                server.shutdown()
                server.server_close()
                t.join(timeout=2.0)


class TestPerformanceOptimizations(unittest.TestCase):
    def test_client_fast_path_skips_redundant_ping(self) -> None:
        calls: list[str] = []

        def _fake_send(method, **_kw):
            calls.append(method)
            return {"ok": True}

        with mock.patch.object(client, "_send_once", side_effect=_fake_send), mock.patch.object(
            client, "ensure_daemon"
        ) as m_ensure:
            client.call("status", auto_start=True)
            self.assertEqual(calls, ["status"])
            m_ensure.assert_not_called()

    def test_portal_sample_to_pil_bgrx_channel_order_and_lazy_cache(self) -> None:
        _GLib, _Gio, _Xdp, Gst, GstVideo = portal._load_gi()
        Gst.init(None)
        pipe = Gst.parse_launch(
            "videotestsrc num-buffers=1 pattern=solid-color foreground-color=4294901760 "
            "! video/x-raw,format=BGRx,width=64,height=48 "
            "! videoconvert ! video/x-raw,format={BGRx,BGRA,RGBx,RGBA,RGB,BGR} "
            "! appsink name=sink sync=false"
        )
        sink = pipe.get_by_name("sink")
        pipe.set_state(Gst.State.PLAYING)
        try:
            sample = sink.emit("try-pull-sample", 3 * Gst.SECOND)
            self.assertIsNotNone(sample)
            self.assertEqual(portal._sample_dimensions(sample), (64, 48))

            be = portal.PortalBackend()
            be._GstVideo = GstVideo
            be._connected = True
            be._active_session_present = lambda: True  # type: ignore[assignment]
            st = portal.MonitorStream(
                index=0,
                node_id=1,
                serial=None,
                origin_x=0,
                origin_y=0,
                logical_w=64,
                logical_h=48,
                source_type=1,
                latest_sample=sample,
                latest_size=(64, 48),
                frame_seq=1,
                frame_ts=1.0,
            )
            be._streams = [st]

            with mock.patch.object(
                portal, "_sample_to_pil", wraps=portal._sample_to_pil
            ) as m_decode:
                b1, mime1, _m1 = be.capture(monitor=0, fmt="png", fresh=False)
                b2, _mime2, _m2 = be.capture(monitor=0, fmt="png", fresh=False)
                self.assertEqual(mime1, "image/png")
                self.assertEqual(m_decode.call_count, 1)  # second capture hits cache
                img = Image.open(io.BytesIO(b1))
                r, g, b = img.getpixel((0, 0))
                self.assertGreater(r, 240)
                self.assertLess(g, 15)
                self.assertLess(b, 15)
                self.assertEqual(len(b1), len(b2))
        finally:
            pipe.set_state(Gst.State.NULL)

    def test_batch_actions_runs_sequence_and_returns_one_screenshot(self) -> None:
        fake = _FakeBackend()
        srv = mcp_server.McpServer()
        calls: list[tuple[str, dict]] = []

        def _fake_call(method, params=None, **_kw):
            calls.append((method, params or {}))
            if method == "capture":
                data, mime, mapping = fake.capture(**(params or {}))
                return {
                    "image_b64": base64.b64encode(data).decode("ascii"),
                    "mime_type": mime,
                    "size_bytes": len(data),
                    "mapping": mapping.to_dict(),
                }
            return {"ok": True, "method": method}

        with mock.patch.object(client, "call", side_effect=_fake_call):
            content, is_err = srv.call_tool(
                "batch_actions",
                {
                    "actions": [
                        {"action": "move", "x": 100, "y": 200, "coord_space": "logical"},
                        {"action": "click", "x": 100, "y": 200, "coord_space": "logical"},
                        {"action": "wait", "ms": 5},
                        {"action": "key", "combo": "Return"},
                        {"action": "type", "text": "ok"},
                    ],
                    "screenshot_after": True,
                    "delay_ms": 0,
                },
            )
        self.assertFalse(is_err)
        self.assertEqual(
            [c[0] for c in calls],
            ["move", "click", "key_combo", "type_text", "capture"],
        )
        self.assertEqual(sum(1 for c in content if c.get("type") == "image"), 1)
        # Default capture width is now 1280 for faster encode + lower LLM payload.
        img_part = next(c for c in content if c.get("type") == "image")
        self.assertEqual(Image.open(io.BytesIO(base64.b64decode(img_part["data"]))).size, (1280, 720))

    def test_batch_actions_stops_on_error(self) -> None:
        srv = mcp_server.McpServer()
        with mock.patch.object(client, "call") as m_call:
            content, is_err = srv.call_tool(
                "batch_actions",
                {
                    "actions": [
                        {"action": "nonexistent"},
                        {"action": "key", "combo": "Return"},
                    ],
                    "stop_on_error": True,
                    "screenshot_after": False,
                },
            )
        self.assertTrue(is_err)
        m_call.assert_not_called()
        payload = json.loads(content[0]["text"])
        self.assertEqual(len(payload["steps"]), 1)


if __name__ == "__main__":
    unittest.main()
