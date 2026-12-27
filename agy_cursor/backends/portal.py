"""Wayland backend using xdg-desktop-portal (libportal or pure Gio.DBus fallback) + PipeWire."""

from __future__ import annotations

import logging
import math
import os
import queue
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable

from PIL import Image

from .. import config, imaging, keymap
from . import base

log = logging.getLogger("agy_cursor.portal")

PORTAL_BUS = "org.freedesktop.portal.Desktop"
PORTAL_PATH = "/org/freedesktop/portal/desktop"
IFACE_RD = "org.freedesktop.portal.RemoteDesktop"
IFACE_SC = "org.freedesktop.portal.ScreenCast"
IFACE_SESSION = "org.freedesktop.portal.Session"
IFACE_REQUEST = "org.freedesktop.portal.Request"
IFACE_PROPS = "org.freedesktop.DBus.Properties"

DEVICE_KEYBOARD = 1
DEVICE_POINTER = 2
DEVICE_TOUCHSCREEN = 4
DEVICE_INPUT_MASK = DEVICE_KEYBOARD | DEVICE_POINTER


def resolve_pointer_coord_space(env_value: str | None = None) -> str:
    """Choose strategy for absolute pointer moves ('anchor', 'logical', or 'buffer').

    On GNOME Shell/Mutter 51.x with fractional scaling (e.g. logical 1920x1200,
    PipeWire buffer 3200x2000), NotifyPointerMotionAbsolute validates coordinates
    against logical bounds [0..logical_w, 0..logical_h] (rejecting buffer coords
    with 'Invalid position'), yet scales them internally by logical/buffer (0.6x).
    Anchoring at an interior point (logical_w/2, logical_h/2) and finishing with
    exact 1:1 relative NotifyPointerMotion reaches 100% of the screen cleanly
    without triggering the top-left hot corner.
    """
    raw = (
        env_value
        if env_value is not None
        else os.environ.get("AGY_CURSOR_POINTER_SPACE", "auto")
    )
    mode = raw.strip().lower() or "auto"
    if mode in ("anchor", "logical", "buffer"):
        return mode
    if mode != "auto":
        log.warning("Unknown AGY_CURSOR_POINTER_SPACE=%r; falling back to 'auto'", raw)
    desktop = (
        os.environ.get("XDG_CURRENT_DESKTOP", "")
        + " "
        + os.environ.get("DESKTOP_SESSION", "")
    ).lower()
    if "gnome" in desktop or "mutter" in desktop or os.environ.get("GNOME_DESKTOP_SESSION_ID"):
        return "anchor"
    return "logical"


def format_devices_mask(mask: int | None) -> list[str]:
    if mask is None:
        return []
    names: list[str] = []
    if mask & DEVICE_KEYBOARD:
        names.append("keyboard")
    if mask & DEVICE_POINTER:
        names.append("pointer")
    if mask & DEVICE_TOUCHSCREEN:
        names.append("touchscreen")
    return names


def _load_gi() -> tuple[Any, Any, Any, Any, Any]:
    import gi

    gi.require_version("GLib", "2.0")
    gi.require_version("Gio", "2.0")
    gi.require_version("Gst", "1.0")
    from gi.repository import GLib, Gio, Gst

    Xdp = None
    try:
        gi.require_version("Xdp", "1.0")
        from gi.repository import Xdp as _Xdp

        Xdp = _Xdp
    except Exception:
        pass

    GstVideo = None
    try:
        gi.require_version("GstVideo", "1.0")
        from gi.repository import GstVideo as _GstVideo

        GstVideo = _GstVideo
    except Exception:
        pass

    return GLib, Gio, Xdp, Gst, GstVideo


_RAW_FORMATS: dict[str, tuple[str, int]] = {
    "RGB": ("RGB", 3),
    "BGR": ("BGR", 3),
    "BGRx": ("BGRX", 4),
    "BGRA": ("BGRX", 4),
    "RGBx": ("RGBX", 4),
    "RGBA": ("RGBX", 4),
}


def _extract_rowstride(sample: Any, width: int, bpp: int, GstVideo: Any) -> int:
    if GstVideo is not None:
        caps = sample.get_caps()
        if caps is not None:
            try:
                info = GstVideo.VideoInfo.new_from_caps(caps)
                if info is not None and info.stride[0] >= width * bpp:
                    return int(info.stride[0])
            except Exception:
                pass
    return ((width * bpp) + 3) & ~3


def _sample_dimensions(sample: Any) -> tuple[int, int] | None:
    caps = sample.get_caps()
    if caps is None or caps.get_size() == 0:
        return None
    struct = caps.get_structure(0)
    ok_w, width = struct.get_int("width")
    ok_h, height = struct.get_int("height")
    if not (ok_w and ok_h and width > 0 and height > 0):
        return None
    return (int(width), int(height))


def _sample_to_pil(sample: Any, GstVideo: Any) -> Image.Image | None:
    caps = sample.get_caps()
    buf = sample.get_buffer()
    if caps is None or buf is None or caps.get_size() == 0:
        return None
    struct = caps.get_structure(0)
    ok_w, width = struct.get_int("width")
    ok_h, height = struct.get_int("height")
    if not (ok_w and ok_h and width > 0 and height > 0):
        return None
    fmt_name = struct.get_string("format") or "RGB"
    raw_mode, bpp = _RAW_FORMATS.get(fmt_name, ("RGB", 3))
    buf_size = int(buf.get_size())
    if buf_size <= 0:
        return None
    # Use extract_dup() instead of buf.map()/MapInfo to avoid PyGObject MapInfo
    # lifetime/heap corruption and handle multi-memory PipeWire buffers cleanly.
    data = buf.extract_dup(0, buf_size)
    if not data:
        return None

    stride = _extract_rowstride(sample, width, bpp, GstVideo)
    if stride * height > len(data):
        if width * bpp * height <= len(data):
            stride = width * bpp
        else:
            return None
    return Image.frombytes("RGB", (width, height), data, "raw", raw_mode, stride, 1)


def _build_pipewiresrc_spec(
    Gst: Any,
    pw_fd: int,
    node_id: int,
    serial: str | None,
) -> str:
    """Build pipewiresrc launch description compatible with old and new PipeWire versions."""
    props = ["pipewiresrc", f"fd={pw_fd}", "do-timestamp=true"]
    supported: set[str] = set()
    try:
        elem = Gst.ElementFactory.make("pipewiresrc", None)
        if elem is not None:
            supported = {p.name for p in elem.list_properties()}
    except Exception:
        pass

    if "keepalive-time" in supported or not supported:
        props.append("keepalive-time=1000")
    if "on-disconnect" in supported:
        props.append("on-disconnect=1")
    if serial and ("target-object" in supported or not supported):
        props.append(f'target-object="{serial}"')
    else:
        props.append(f'path="{node_id}"')
    return " ".join(props)


class _DBusPortalSession:
    """Pure Gio.DBus implementation of xdg-desktop-portal RemoteDesktop + ScreenCast.

    Used automatically when libportal (gir1.2-xdp-1.0) is not installed, e.g. on
    default Ubuntu/Debian/Arch setups.
    """

    def __init__(
        self,
        GLib: Any,
        Gio: Any,
        bus: Any,
        on_closed: Callable[[], None],
    ) -> None:
        self._GLib = GLib
        self._Gio = Gio
        self._bus = bus
        self._on_closed = on_closed
        self._sender_token = bus.get_unique_name().lstrip(":").replace(".", "_")
        self._session_handle: str | None = None
        self._closed_sub_id: int | None = None
        self._streams_variant: Any = None
        self._streams_raw: list[Any] = []
        self._restore_token: str | None = None
        self.granted_devices: int | None = None
        self.clipboard_enabled: bool = False
        self.cursor_mode_used: str = "HIDDEN"

    def _new_token(self, prefix: str) -> str:
        return f"agy_{prefix}_{uuid.uuid4().hex[:12]}"

    def _get_portal_prop(self, iface: str, prop: str, default: Any) -> Any:
        try:
            res = self._bus.call_sync(
                PORTAL_BUS,
                PORTAL_PATH,
                IFACE_PROPS,
                "Get",
                self._GLib.Variant("(ss)", (iface, prop)),
                self._GLib.VariantType("(v)"),
                self._Gio.DBusCallFlags.NONE,
                5000,
                None,
            )
            return res.unpack()[0]
        except Exception:
            return default

    def _portal_request(
        self,
        iface: str,
        method: str,
        make_params: Callable[[str], Any],
        timeout_sec: float = 120.0,
    ) -> dict[str, Any]:
        GLib = self._GLib
        Gio = self._Gio
        token = self._new_token(method.lower())
        expected_path = (
            f"/org/freedesktop/portal/desktop/request/{self._sender_token}/{token}"
        )
        done: list[tuple[int, dict[str, Any]]] = []
        sub_holder: list[int] = []
        inner_loop = GLib.MainLoop()

        def _on_response(
            _conn: Any,
            _sender: str,
            _path: str,
            _iface: str,
            _signal: str,
            params: Any,
        ) -> None:
            code, results = params.unpack()
            done.append((int(code), dict(results)))
            if inner_loop.is_running():
                inner_loop.quit()

        # Subscribe before sending the D-Bus call to avoid missing fast responses.
        sub_id = self._bus.signal_subscribe(
            PORTAL_BUS,
            IFACE_REQUEST,
            "Response",
            expected_path,
            None,
            Gio.DBusSignalFlags.NONE,
            _on_response,
        )
        sub_holder.append(sub_id)

        def _on_timeout() -> bool:
            if inner_loop.is_running():
                inner_loop.quit()
            return False

        timer_id = GLib.timeout_add(int(max(1, timeout_sec * 1000)), _on_timeout)
        try:
            call_res = self._bus.call_sync(
                PORTAL_BUS,
                PORTAL_PATH,
                iface,
                method,
                make_params(token),
                GLib.VariantType("(o)"),
                Gio.DBusCallFlags.NONE,
                15000,
                None,
            )
            returned_path = str(call_res.unpack()[0])
            if returned_path and returned_path != expected_path:
                # Older xdg-desktop-portal versions may return a different handle path.
                alt_sub = self._bus.signal_subscribe(
                    PORTAL_BUS,
                    IFACE_REQUEST,
                    "Response",
                    returned_path,
                    None,
                    Gio.DBusSignalFlags.NONE,
                    _on_response,
                )
                sub_holder.append(alt_sub)
            if not done:
                inner_loop.run()
        finally:
            try:
                GLib.source_remove(timer_id)
            except Exception:
                pass
            for sid in sub_holder:
                try:
                    self._bus.signal_unsubscribe(sid)
                except Exception:
                    pass

        if not done:
            req_path = locals().get("returned_path") or expected_path
            try:
                self._bus.call_sync(
                    PORTAL_BUS,
                    req_path,
                    IFACE_REQUEST,
                    "Close",
                    None,
                    None,
                    Gio.DBusCallFlags.NONE,
                    2000,
                    None,
                )
            except Exception:
                pass
            raise TimeoutError(f"Portal request {iface}.{method} timed out")
        code, results = done[0]
        if code != 0:
            raise RuntimeError(
                f"Portal request {iface}.{method} declined or failed (response={code})"
            )
        return results

    def start(
        self,
        restore_token: str | None = None,
        timeout_sec: float = 120.0,
        allow_persist: bool = True,
    ) -> None:
        GLib = self._GLib
        Gio = self._Gio

        rd_version = int(self._get_portal_prop(IFACE_RD, "version", 1))
        avail_cursors = int(self._get_portal_prop(IFACE_SC, "AvailableCursorModes", 1))
        cursor_mode = 2 if (avail_cursors & 2) else 1
        self.cursor_mode_used = "EMBEDDED" if cursor_mode == 2 else "HIDDEN"
        use_persist = bool(allow_persist and rd_version >= 2)

        # 1. CreateSession
        sess_token = self._new_token("sess")
        created = self._portal_request(
            IFACE_RD,
            "CreateSession",
            lambda htok: GLib.Variant(
                "(a{sv})",
                (
                    {
                        "handle_token": GLib.Variant("s", htok),
                        "session_handle_token": GLib.Variant("s", sess_token),
                    },
                ),
            ),
            timeout_sec=15.0,
        )
        sess_handle = created.get("session_handle")
        if not sess_handle:
            raise RuntimeError("Portal CreateSession did not return session_handle")
        self._session_handle = str(sess_handle)

        self._closed_sub_id = self._bus.signal_subscribe(
            PORTAL_BUS,
            IFACE_SESSION,
            "Closed",
            self._session_handle,
            None,
            Gio.DBusSignalFlags.NONE,
            lambda *_args: self._on_closed(),
        )

        # 2. SelectDevices (KEYBOARD=1 | POINTER=2)
        def _sel_dev_params(htok: str) -> Any:
            opts: dict[str, Any] = {
                "handle_token": GLib.Variant("s", htok),
                "types": GLib.Variant("u", 1 | 2),
            }
            if use_persist:
                opts["persist_mode"] = GLib.Variant("u", 2)
                if restore_token:
                    opts["restore_token"] = GLib.Variant("s", restore_token)
            return GLib.Variant("(oa{sv})", (self._session_handle, opts))

        try:
            self._portal_request(IFACE_RD, "SelectDevices", _sel_dev_params, timeout_sec=15.0)
        except Exception as exc:
            err_text = str(exc).lower()
            if use_persist and ("cannot persist" in err_text or "invalidargument" in err_text):
                log.warning("Portal rejected persist_mode (%s); retrying without persistence", exc)
                self.close()
                self.start(restore_token=None, timeout_sec=timeout_sec, allow_persist=False)
                return
            raise

        # 3. SelectSources (MONITOR=1) — per ScreenCast spec, never pass persist_mode
        # or restore_token here for a RemoteDesktop session.
        def _sel_src_params(htok: str) -> Any:
            opts: dict[str, Any] = {
                "handle_token": GLib.Variant("s", htok),
                "types": GLib.Variant("u", 1),
                "multiple": GLib.Variant("b", True),
                "cursor_mode": GLib.Variant("u", cursor_mode),
            }
            return GLib.Variant("(oa{sv})", (self._session_handle, opts))

        self._portal_request(IFACE_SC, "SelectSources", _sel_src_params, timeout_sec=15.0)

        # 4. Start (shows GNOME/KDE sharing dialog on first run)
        started = self._portal_request(
            IFACE_RD,
            "Start",
            lambda htok: GLib.Variant(
                "(osa{sv})",
                (self._session_handle, "", {"handle_token": GLib.Variant("s", htok)}),
            ),
            timeout_sec=timeout_sec,
        )
        new_token = started.get("restore_token")
        if isinstance(new_token, str) and new_token.strip():
            self._restore_token = new_token.strip()
        raw_devices = started.get("devices")
        self.granted_devices = int(raw_devices) if raw_devices is not None else None
        self.clipboard_enabled = bool(started.get("clipboard_enabled", False))
        self._streams_raw = started.get("streams") or []
        log.info(
            "Portal session started: rd_version=%d cursor_mode=%s persist=%s "
            "restored=%s devices=%s (%s) clipboard=%s streams=%d",
            rd_version,
            self.cursor_mode_used,
            use_persist,
            bool(restore_token),
            self.granted_devices,
            ",".join(format_devices_mask(self.granted_devices)) or "none",
            self.clipboard_enabled,
            len(self._streams_raw),
        )

    def get_restore_token(self) -> str | None:
        return self._restore_token

    def get_parsed_streams(self) -> list[dict[str, Any]]:
        streams: list[dict[str, Any]] = []
        for entry in self._streams_raw:
            node_id = int(entry[0])
            props = dict(entry[1]) if len(entry) > 1 and isinstance(entry[1], dict) else {}
            streams.append({"node_id": node_id, "props": props})
        return streams

    def open_pipewire_remote(self) -> int:
        res, fd_list = self._bus.call_with_unix_fd_list_sync(
            PORTAL_BUS,
            PORTAL_PATH,
            IFACE_SC,
            "OpenPipeWireRemote",
            self._GLib.Variant("(oa{sv})", (self._session_handle, {})),
            self._GLib.VariantType("(h)"),
            self._Gio.DBusCallFlags.NONE,
            10000,
            None,
            None,
        )
        fd_idx = int(res.unpack()[0])
        return int(fd_list.get(fd_idx))

    def _notify(self, method: str, sig: str, args: tuple[Any, ...]) -> None:
        self._bus.call_sync(
            PORTAL_BUS,
            PORTAL_PATH,
            IFACE_RD,
            method,
            self._GLib.Variant(sig, args),
            None,
            self._Gio.DBusCallFlags.NONE,
            5000,
            None,
        )

    def pointer_position(self, stream: int, x: float, y: float) -> None:
        self._notify(
            "NotifyPointerMotionAbsolute",
            "(oa{sv}udd)",
            (self._session_handle, {}, int(stream), float(x), float(y)),
        )

    def pointer_motion(self, dx: float, dy: float) -> None:
        self._notify(
            "NotifyPointerMotion",
            "(oa{sv}dd)",
            (self._session_handle, {}, float(dx), float(dy)),
        )

    def pointer_button(self, button: int, pressed: bool) -> None:
        self._notify(
            "NotifyPointerButton",
            "(oa{sv}iu)",
            (self._session_handle, {}, int(button), 1 if pressed else 0),
        )

    def pointer_axis(self, finish: bool, dx: float, dy: float) -> None:
        self._notify(
            "NotifyPointerAxis",
            "(oa{sv}dd)",
            (self._session_handle, {"finish": self._GLib.Variant("b", bool(finish))}, float(dx), float(dy)),
        )

    def pointer_axis_discrete(self, horizontal: bool, steps: int) -> None:
        self._notify(
            "NotifyPointerAxisDiscrete",
            "(oa{sv}ui)",
            (self._session_handle, {}, 1 if horizontal else 0, int(steps)),
        )

    def keyboard_key(self, is_keysym: bool, code: int, pressed: bool) -> None:
        method = "NotifyKeyboardKeysym" if is_keysym else "NotifyKeyboardKeycode"
        self._notify(
            method,
            "(oa{sv}iu)",
            (self._session_handle, {}, int(code), 1 if pressed else 0),
        )

    def close(self) -> None:
        if self._closed_sub_id is not None:
            try:
                self._bus.signal_unsubscribe(self._closed_sub_id)
            except Exception:
                pass
            self._closed_sub_id = None
        if self._session_handle:
            try:
                self._bus.call_sync(
                    PORTAL_BUS,
                    self._session_handle,
                    IFACE_SESSION,
                    "Close",
                    None,
                    None,
                    self._Gio.DBusCallFlags.NONE,
                    2000,
                    None,
                )
            except Exception:
                pass
            self._session_handle = None


@dataclass
class MonitorStream:
    index: int
    node_id: int
    serial: str | None
    origin_x: int
    origin_y: int
    logical_w: int
    logical_h: int
    source_type: int
    stream_id: str | None = None
    mapping_id: str | None = None
    pipeline: Any = None
    appsink: Any = None
    bus_watch_id: int | None = None
    latest_sample: Any = None
    latest_frame: Image.Image | None = None
    decoded_seq: int = -1
    latest_size: tuple[int, int] = (0, 0)
    frame_seq: int = 0
    frame_ts: float = 0.0
    error: str | None = None

    def to_info_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "name": self.stream_id or f"monitor-{self.index}",
            "node_id": self.node_id,
            "serial": self.serial,
            "origin_x": self.origin_x,
            "origin_y": self.origin_y,
            "logical_w": self.logical_w,
            "logical_h": self.logical_h,
            "buffer_w": self.latest_size[0],
            "buffer_h": self.latest_size[1],
            "source_type": self.source_type,
            "stream_id": self.stream_id,
            "mapping_id": self.mapping_id,
            "has_frame": (self.latest_sample is not None or self.latest_frame is not None),
            "frame_seq": self.frame_seq,
            "error": self.error,
        }


def parse_stream_entries(entries: list[dict[str, Any]]) -> list[MonitorStream]:
    """Convert raw portal stream dicts into MonitorStream objects."""
    result: list[MonitorStream] = []
    for idx, entry in enumerate(entries):
        node_id = int(entry["node_id"])
        props = entry.get("props") or {}
        pos = props.get("position", (0, 0))
        size = props.get("size", (0, 0))
        serial_raw = props.get("pipewire-serial")
        serial = str(int(serial_raw)) if serial_raw is not None else None
        result.append(
            MonitorStream(
                index=idx,
                node_id=node_id,
                serial=serial,
                origin_x=int(pos[0]) if isinstance(pos, (tuple, list)) and len(pos) >= 2 else 0,
                origin_y=int(pos[1]) if isinstance(pos, (tuple, list)) and len(pos) >= 2 else 0,
                logical_w=int(size[0]) if isinstance(size, (tuple, list)) and len(size) >= 2 else 0,
                logical_h=int(size[1]) if isinstance(size, (tuple, list)) and len(size) >= 2 else 0,
                source_type=int(props.get("source_type", 1)),
                stream_id=str(props["id"]) if "id" in props else None,
                mapping_id=str(props["mapping_id"]) if "mapping_id" in props else None,
            )
        )
    return result


class PortalBackend:
    """Thread-safe controller for a GNOME/KDE RemoteDesktop + ScreenCast portal session."""

    name = "portal"

    def __init__(self) -> None:
        self._GLib: Any = None
        self._Gio: Any = None
        self._Xdp: Any = None
        self._Gst: Any = None
        self._GstVideo: Any = None

        self._loop: Any = None
        self._loop_thread: threading.Thread | None = None
        self._loop_ready = threading.Event()
        self._connect_lock = threading.Lock()
        self._frame_cond = threading.Condition()

        self._portal: Any = None
        self._xdp_session: Any = None
        self._dbus_session: _DBusPortalSession | None = None
        self._portal_mode: str | None = None
        self._closed_handler_id: int | None = None
        self._streams: list[MonitorStream] = []
        self._cursor_mode_used: str | None = None
        self._pointer_coord_space: str = resolve_pointer_coord_space()
        self._granted_devices: int | None = None
        self._clipboard_enabled: bool = False
        self._warnings: list[str] = []
        self._connected = False
        self._connecting = False
        self._last_error: str | None = None
        self._last_action_ts: float = 0.0
        self._last_pointer: dict[str, Any] | None = None
        self._pressed_buttons: set[int] = set()
        self._pressed_keys: set[tuple[bool, int]] = set()
        self._started_at: float | None = None

    def _ensure_loop(self) -> None:
        if self._loop_thread is not None and self._loop_thread.is_alive():
            return
        GLib, Gio, Xdp, Gst, GstVideo = _load_gi()
        self._GLib = GLib
        self._Gio = Gio
        self._Xdp = Xdp
        self._Gst = Gst
        self._GstVideo = GstVideo
        self._Gst.init(None)

        self._loop_ready.clear()
        self._loop = GLib.MainLoop()

        def _runner() -> None:
            self._loop_ready.set()
            try:
                self._loop.run()
            except Exception:
                log.exception("GLib main loop crashed")

        self._loop_thread = threading.Thread(target=_runner, name="agy-cursor-glib", daemon=True)
        self._loop_thread.start()
        self._loop_ready.wait(timeout=5.0)

    def _call_on_loop(self, fn: Callable[[], Any], timeout: float = 30.0) -> Any:
        self._ensure_loop()
        if threading.current_thread() is self._loop_thread:
            return fn()
        result_q: queue.Queue[tuple[bool, Any]] = queue.Queue(maxsize=1)

        def _wrapper() -> bool:
            try:
                result_q.put((True, fn()))
            except Exception as exc:
                result_q.put((False, exc))
            return False

        self._GLib.idle_add(_wrapper)
        try:
            ok, value = result_q.get(timeout=timeout)
        except queue.Empty as exc:
            raise TimeoutError(
                f"Timed out after {timeout:.0f}s waiting for portal event loop"
            ) from exc
        if ok:
            return value
        raise value

    def shutdown(self) -> None:
        try:
            self.disconnect()
        except Exception:
            log.debug("disconnect during shutdown raised", exc_info=True)
        if self._loop is not None and self._loop.is_running():
            self._GLib.idle_add(self._loop.quit)
        if self._loop_thread is not None:
            self._loop_thread.join(timeout=2.0)

    def _active_session_present(self) -> bool:
        return self._xdp_session is not None or self._dbus_session is not None

    def _sess_open_pipewire_remote(self) -> int:
        if self._xdp_session is not None:
            return int(self._xdp_session.open_pipewire_remote())
        assert self._dbus_session is not None
        return self._dbus_session.open_pipewire_remote()

    def _sess_pointer_position(self, stream_id: int, x: float, y: float) -> None:
        if self._xdp_session is not None:
            self._xdp_session.pointer_position(stream_id, x, y)
        elif self._dbus_session is not None:
            self._dbus_session.pointer_position(stream_id, x, y)

    def _sess_pointer_motion(self, dx: float, dy: float) -> None:
        if self._xdp_session is not None:
            self._xdp_session.pointer_motion(dx, dy)
        elif self._dbus_session is not None:
            self._dbus_session.pointer_motion(dx, dy)

    def _sess_pointer_button(self, code: int, pressed: bool) -> None:
        if self._xdp_session is not None:
            state = self._Xdp.ButtonState.PRESSED if pressed else self._Xdp.ButtonState.RELEASED
            self._xdp_session.pointer_button(code, state)
        elif self._dbus_session is not None:
            self._dbus_session.pointer_button(code, pressed)

    def _sess_pointer_axis(self, finish: bool, dx: float, dy: float) -> None:
        if self._xdp_session is not None:
            self._xdp_session.pointer_axis(finish, dx, dy)
        elif self._dbus_session is not None:
            self._dbus_session.pointer_axis(finish, dx, dy)

    def _sess_pointer_axis_discrete(self, horizontal: bool, steps: int) -> None:
        if self._xdp_session is not None:
            axis = (
                self._Xdp.DiscreteAxis.HORIZONTAL_SCROLL
                if horizontal
                else self._Xdp.DiscreteAxis.VERTICAL_SCROLL
            )
            self._xdp_session.pointer_axis_discrete(axis, steps)
        elif self._dbus_session is not None:
            self._dbus_session.pointer_axis_discrete(horizontal, steps)

    def _sess_keyboard_key(self, is_keysym: bool, code: int, pressed: bool) -> None:
        if self._xdp_session is not None:
            state = self._Xdp.KeyState.PRESSED if pressed else self._Xdp.KeyState.RELEASED
            self._xdp_session.keyboard_key(is_keysym, code, state)
        elif self._dbus_session is not None:
            self._dbus_session.keyboard_key(is_keysym, code, pressed)

    def _release_all_inputs_on_loop(self) -> None:
        if not self._active_session_present() or not self._connected:
            self._pressed_buttons.clear()
            self._pressed_keys.clear()
            return
        for btn in list(self._pressed_buttons):
            try:
                self._sess_pointer_button(btn, False)
            except Exception:
                pass
        self._pressed_buttons.clear()
        for is_keysym, code in list(self._pressed_keys):
            try:
                self._sess_keyboard_key(is_keysym, code, False)
            except Exception:
                pass
        self._pressed_keys.clear()

    def _teardown_pipelines_on_loop(self) -> None:
        Gst = self._Gst
        for st in self._streams:
            if st.pipeline is not None:
                try:
                    bus = st.pipeline.get_bus()
                    if bus is not None:
                        if st.bus_watch_id is not None:
                            try:
                                bus.disconnect(st.bus_watch_id)
                            except Exception:
                                pass
                        try:
                            bus.remove_signal_watch()
                        except Exception:
                            pass
                except Exception:
                    pass
                st.bus_watch_id = None
                try:
                    st.pipeline.set_state(Gst.State.NULL)
                except Exception:
                    pass
                st.pipeline = None
                st.appsink = None

    def _cleanup_session_on_loop(self, close_portal_session: bool = True) -> None:
        self._release_all_inputs_on_loop()
        self._teardown_pipelines_on_loop()
        xdp_sess = self._xdp_session
        dbus_sess = self._dbus_session
        handler_id = self._closed_handler_id
        self._xdp_session = None
        self._dbus_session = None
        self._closed_handler_id = None
        self._connected = False
        self._started_at = None
        self._granted_devices = None
        self._clipboard_enabled = False
        self._warnings = []
        self._streams = []
        if xdp_sess is not None:
            if handler_id is not None:
                try:
                    xdp_sess.disconnect(handler_id)
                except Exception:
                    pass
            if close_portal_session:
                try:
                    xdp_sess.close()
                except Exception:
                    pass
        if dbus_sess is not None:
            if close_portal_session:
                try:
                    dbus_sess.close()
                except Exception:
                    pass
        with self._frame_cond:
            self._frame_cond.notify_all()

    def _on_session_closed(self, *_args: Any) -> None:
        log.info("Portal session closed by compositor/user")
        self._last_error = "Portal session was closed (for example via desktop Stop Sharing)."
        self._cleanup_session_on_loop(close_portal_session=False)

    def _start_stream_pipeline_on_loop(self, stream: MonitorStream) -> None:
        Gst = self._Gst
        pw_fd = self._sess_open_pipewire_remote()
        if pw_fd < 0:
            raise RuntimeError(f"open_pipewire_remote returned invalid fd {pw_fd}")

        src_spec = _build_pipewiresrc_spec(Gst, pw_fd, stream.node_id, stream.serial)
        # Accept native compositor RGB/BGRx formats so videoconvert operates in
        # zero-cost passthrough mode on Wayland (still converts exotic formats).
        pipeline_desc = (
            f"{src_spec} ! videoconvert ! video/x-raw,format={{BGRx,BGRA,RGBx,RGBA,RGB,BGR}}"
            " ! appsink name=sink emit-signals=true max-buffers=1 drop=true sync=false"
        )
        log.info("Starting PipeWire pipeline for monitor %d: %s", stream.index, pipeline_desc)
        pipeline = Gst.parse_launch(pipeline_desc)
        appsink = pipeline.get_by_name("sink")
        if appsink is None:
            pipeline.set_state(Gst.State.NULL)
            raise RuntimeError("Failed to create GStreamer appsink")

        def _on_new_sample(sink: Any) -> Any:
            if stream.appsink is not sink:
                return Gst.FlowReturn.OK
            sample = sink.emit("pull-sample")
            if sample is not None:
                # Store raw Gst.Sample lazily — zero buffer copies or PIL decode while idle.
                dims = _sample_dimensions(sample)
                if dims is not None:
                    now = time.monotonic()
                    with self._frame_cond:
                        stream.latest_sample = sample
                        stream.latest_size = dims
                        stream.frame_seq += 1
                        stream.frame_ts = now
                        stream.error = None
                        if stream.logical_w <= 0 or stream.logical_h <= 0:
                            stream.logical_w, stream.logical_h = dims
                        self._frame_cond.notify_all()
            return Gst.FlowReturn.OK

        appsink.connect("new-sample", _on_new_sample)

        bus = pipeline.get_bus()
        bus.add_signal_watch()

        def _on_bus_message(_bus: Any, message: Any) -> bool:
            if stream.pipeline is not pipeline:
                return True
            mtype = message.type
            if mtype == Gst.MessageType.ERROR:
                err, dbg = message.parse_error()
                stream.error = f"PipeWire stream error: {err.message}"
                log.error("Monitor %d error: %s (%s)", stream.index, err.message, dbg)
                with self._frame_cond:
                    self._frame_cond.notify_all()
            elif mtype == Gst.MessageType.EOS:
                stream.error = "PipeWire stream ended (EOS)"
                log.info("Monitor %d received EOS", stream.index)
                with self._frame_cond:
                    self._frame_cond.notify_all()
            return True

        watch_id = bus.connect("message", _on_bus_message)
        stream.pipeline = pipeline
        stream.appsink = appsink
        stream.bus_watch_id = watch_id

        ret = pipeline.set_state(Gst.State.PLAYING)
        if ret == Gst.StateChangeReturn.FAILURE:
            self._cleanup_stream_on_loop(stream)
            raise RuntimeError(f"Failed to start PipeWire pipeline for monitor {stream.index}")

    def _cleanup_stream_on_loop(self, stream: MonitorStream) -> None:
        if stream.pipeline is not None:
            try:
                bus = stream.pipeline.get_bus()
                if bus is not None:
                    if stream.bus_watch_id is not None:
                        try:
                            bus.disconnect(stream.bus_watch_id)
                        except Exception:
                            pass
                    try:
                        bus.remove_signal_watch()
                    except Exception:
                        pass
            except Exception:
                pass
            stream.bus_watch_id = None
            try:
                stream.pipeline.set_state(self._Gst.State.NULL)
            except Exception:
                pass
            stream.pipeline = None
            stream.appsink = None
            stream.latest_sample = None

    def _restart_stream_pipeline(self, monitor: int) -> None:
        def _do_restart() -> None:
            if not self._connected or not self._active_session_present():
                raise RuntimeError(self._last_error or "Portal session is not connected")
            if monitor < 0 or monitor >= len(self._streams):
                raise RuntimeError(f"Monitor {monitor} is no longer available")
            st = self._streams[monitor]
            log.info(
                "Restarting PipeWire pipeline for monitor %d (previous error=%s)",
                monitor,
                st.error,
            )
            self._cleanup_stream_on_loop(st)
            with self._frame_cond:
                st.error = None
            self._start_stream_pipeline_on_loop(st)

        self._call_on_loop(_do_restart, timeout=10.0)

    def _record_granted_devices(
        self,
        devices_mask: int | None,
        clipboard_enabled: bool,
        new_token: str | None,
        had_token: bool,
    ) -> None:
        self._granted_devices = devices_mask
        self._clipboard_enabled = clipboard_enabled
        self._warnings = []
        if devices_mask is not None and (devices_mask & DEVICE_INPUT_MASK) != DEVICE_INPUT_MASK:
            granted_names = ",".join(format_devices_mask(devices_mask)) or "none"
            missing_names = ",".join(
                name
                for bit, name in ((DEVICE_KEYBOARD, "keyboard"), (DEVICE_POINTER, "pointer"))
                if not (devices_mask & bit)
            )
            msg = (
                f"Portal session is missing remote input permission(s): {missing_names} "
                f"(granted_devices={granted_names}). Call screen_connect(reset_token=true) "
                "and enable remote interaction/control in the desktop sharing dialog."
            )
            self._warnings.append(msg)
            log.warning(msg)

        # Avoid locking future connects into a view-only (devices=0) restore_token.
        if devices_mask is not None and (devices_mask & DEVICE_INPUT_MASK) == 0:
            if had_token:
                log.warning("Clearing stale restore_token that returned devices=0")
                config.set_restore_token(None)
            else:
                log.warning("Not saving view-only restore_token (devices=0)")
            return

        if new_token:
            config.set_restore_token(new_token)
            log.info("Saved updated portal restore_token (%s)", self._portal_mode)

    def _connect_via_dbus(self, token: str | None, timeout: float) -> list[MonitorStream]:
        bus = self._Gio.bus_get_sync(self._Gio.BusType.SESSION, None)
        dbus_sess = _DBusPortalSession(self._GLib, self._Gio, bus, self._on_session_closed)
        self._dbus_session = dbus_sess
        self._portal_mode = "dbus"
        dbus_sess.start(restore_token=token, timeout_sec=max(1.0, timeout - 0.5))
        self._cursor_mode_used = dbus_sess.cursor_mode_used
        self._record_granted_devices(
            dbus_sess.granted_devices,
            dbus_sess.clipboard_enabled,
            dbus_sess.get_restore_token(),
            had_token=bool(token),
        )
        streams = parse_stream_entries(dbus_sess.get_parsed_streams())
        for st in streams:
            log.info(
                "Granted stream %d: node_id=%d serial=%s logical=%dx%d origin=(%d,%d) mapping_id=%s",
                st.index,
                st.node_id,
                st.serial,
                st.logical_w,
                st.logical_h,
                st.origin_x,
                st.origin_y,
                st.mapping_id,
            )
        return streams

    def connect(
        self, reset_token: bool = False, timeout: float = config.CONNECT_TIMEOUT_SEC
    ) -> dict[str, Any]:
        with self._connect_lock:
            if self._connected and self._active_session_present() and not reset_token:
                return self.status()

            if reset_token:
                config.set_restore_token(None)

            self._ensure_loop()
            self._connecting = True
            self._last_error = None
            done_q: queue.Queue[tuple[bool, Any]] = queue.Queue(maxsize=1)
            token = None if reset_token else config.get_restore_token()

            def _finish_err(exc: Exception) -> None:
                self._connecting = False
                self._last_error = str(exc)
                if not done_q.full():
                    done_q.put((False, exc))

            def _activate_streams(streams: list[MonitorStream]) -> None:
                if not streams:
                    raise RuntimeError(
                        "No screen streams were granted. Select at least one monitor "
                        "in the desktop sharing dialog."
                    )
                self._streams = streams
                for st in self._streams:
                    self._start_stream_pipeline_on_loop(st)
                self._connected = True
                self._connecting = False
                self._started_at = time.time()
                if not done_q.full():
                    done_q.put((True, None))

            # Prefer the built-in pure Gio.DBus portal implementation by default:
            # libportal 0.11.0 triggers "Remote desktop sessions cannot persist" on
            # xdg-desktop-portal 1.22+ by forwarding persist_mode to SelectSources().
            # Set AGY_CURSOR_USE_LIBPORTAL=1 to opt back into libportal explicitly.
            use_libportal = (
                self._Xdp is not None
                and os.environ.get("AGY_CURSOR_USE_LIBPORTAL", "").strip() == "1"
            )

            if not use_libportal:
                def _run_dbus() -> bool:
                    try:
                        self._cleanup_session_on_loop(close_portal_session=True)
                        streams = self._connect_via_dbus(token, timeout)
                        _activate_streams(streams)
                    except Exception as exc:
                        self._cleanup_session_on_loop(close_portal_session=True)
                        _finish_err(exc)
                    return False

                self._GLib.idle_add(_run_dbus)
            else:
                def _start_xdp(cursor_mode_name: str, persist_mode_name: str) -> None:
                    self._cleanup_session_on_loop(close_portal_session=True)
                    Xdp = self._Xdp
                    if self._portal is None:
                        self._portal = Xdp.Portal.new()
                    self._portal_mode = "libportal"
                    devices = Xdp.DeviceType.POINTER | Xdp.DeviceType.KEYBOARD
                    outputs = Xdp.OutputType.MONITOR
                    flags = Xdp.RemoteDesktopFlags.MULTIPLE
                    cursor_mode = getattr(Xdp.CursorMode, cursor_mode_name)
                    persist_mode = getattr(Xdp.PersistMode, persist_mode_name)
                    rtok = token if persist_mode_name == "PERSISTENT" else None

                    def _on_created(source: Any, result: Any, _data: Any) -> None:
                        try:
                            session = source.create_remote_desktop_session_finish(result)
                        except Exception as exc:
                            err_text = str(exc).lower()
                            if persist_mode_name == "PERSISTENT" and (
                                "cannot persist" in err_text or "invalidargument" in err_text
                            ):
                                log.warning(
                                    "libportal persist_mode rejected (%s); retrying with NONE", exc
                                )
                                _start_xdp(cursor_mode_name, "NONE")
                                return
                            if cursor_mode_name == "EMBEDDED":
                                log.warning("EMBEDDED cursor mode failed (%s), retrying HIDDEN", exc)
                                _start_xdp("HIDDEN", persist_mode_name)
                                return
                            _finish_err(RuntimeError(f"Failed to create portal session: {exc}"))
                            return

                        self._xdp_session = session
                        self._cursor_mode_used = cursor_mode_name
                        self._closed_handler_id = session.connect("closed", self._on_session_closed)

                        def _on_started(sess: Any, start_res: Any, _ud: Any) -> None:
                            try:
                                if not sess.start_finish(start_res):
                                    raise RuntimeError("Portal session start was declined")
                            except Exception as exc:
                                self._cleanup_session_on_loop(close_portal_session=True)
                                _finish_err(
                                    RuntimeError(
                                        f"Portal session denied or failed: {exc}. "
                                        "Approve the desktop screen/input sharing dialog to enable control."
                                    )
                                )
                                return

                            try:
                                new_token = sess.get_restore_token()
                            except Exception as exc:
                                log.warning("Could not read restore_token: %s", exc)
                                new_token = None
                            try:
                                dev_flags = int(sess.get_devices())
                            except Exception:
                                dev_flags = None
                            try:
                                clip_ok = bool(sess.is_clipboard_enabled())
                            except Exception:
                                clip_ok = False
                            self._record_granted_devices(
                                dev_flags, clip_ok, new_token, had_token=bool(token)
                            )

                            try:
                                variant = sess.get_streams()
                                entries: list[dict[str, Any]] = []
                                if variant is not None:
                                    for i in range(variant.n_children()):
                                        item = variant.get_child_value(i)
                                        entries.append(
                                            {
                                                "node_id": int(item.get_child_value(0).get_uint32()),
                                                "props": item.get_child_value(1).unpack(),
                                            }
                                        )
                                _activate_streams(parse_stream_entries(entries))
                            except Exception as exc:
                                self._cleanup_session_on_loop(close_portal_session=True)
                                _finish_err(exc)

                        session.start(None, None, _on_started, None)

                    try:
                        self._portal.create_remote_desktop_session_full(
                            devices,
                            outputs,
                            flags,
                            cursor_mode,
                            persist_mode,
                            rtok,
                            None,
                            _on_created,
                            None,
                        )
                    except Exception as exc:
                        _finish_err(RuntimeError(f"create_remote_desktop_session_full failed: {exc}"))

                self._GLib.idle_add(lambda: (_start_xdp("EMBEDDED", "PERSISTENT"), False)[1])

            try:
                ok, err = done_q.get(timeout=timeout)
            except queue.Empty as exc:
                self._connecting = False
                self._last_error = (
                    f"Timed out after {timeout:.0f}s waiting for desktop permission dialog"
                )
                self._call_on_loop(lambda: self._cleanup_session_on_loop(True), timeout=5.0)
                raise TimeoutError(self._last_error) from exc

            if not ok:
                raise err

            self._wait_for_frame(
                0, min_seq=1, timeout=config.FRAME_WAIT_INITIAL_SEC, allow_restart=True
            )
            return self.status()

    def disconnect(self) -> dict[str, Any]:
        if self._loop_thread is not None and self._loop_thread.is_alive():
            self._call_on_loop(lambda: self._cleanup_session_on_loop(True), timeout=5.0)
        return self.status()

    def status(self) -> dict[str, Any]:
        return {
            "backend": self.name,
            "portal_mode": self._portal_mode or "dbus",
            "connected": self._connected,
            "connecting": self._connecting,
            "cursor_mode": self._cursor_mode_used,
            "pointer_coord_space": self._pointer_coord_space,
            "granted_devices": format_devices_mask(self._granted_devices),
            "granted_devices_mask": self._granted_devices,
            "clipboard_enabled": self._clipboard_enabled,
            "warnings": list(self._warnings),
            "has_restore_token": config.get_restore_token() is not None,
            "started_at": self._started_at,
            "last_error": self._last_error,
            "last_pointer": self._last_pointer,
            "pressed_buttons": sorted(self._pressed_buttons),
            "pressed_keys_count": len(self._pressed_keys),
            "monitors": [st.to_info_dict() for st in self._streams],
        }

    def _require_input_permission(self, need_mask: int, action: str) -> None:
        if self._granted_devices is None:
            return
        if (self._granted_devices & need_mask) != need_mask:
            granted = ",".join(format_devices_mask(self._granted_devices)) or "none"
            needed = ",".join(format_devices_mask(need_mask))
            raise RuntimeError(
                f"Cannot perform {action}: portal session lacks {needed} permission "
                f"(granted_devices={granted}). Reconnect with screen_connect(reset_token=true) "
                "and enable remote interaction/control in the GNOME/KDE sharing dialog."
            )

    def _wrap_input_error(self, exc: Exception, need_mask: int, action: str) -> RuntimeError:
        text = str(exc)
        if "not allowed to call notify" in text.lower():
            granted = ",".join(format_devices_mask(self._granted_devices)) or "none"
            needed = ",".join(format_devices_mask(need_mask))
            return RuntimeError(
                f"Cannot perform {action}: desktop portal rejected {needed} input "
                f"(granted_devices={granted}). Reconnect with screen_connect(reset_token=true) "
                f"and enable remote interaction/control in the sharing dialog. Original error: {text}"
            )
        return RuntimeError(text)

    def _require_stream(self, monitor: int) -> MonitorStream:
        if not self._connected or not self._active_session_present():
            self.connect()
        if not self._streams:
            raise RuntimeError("No active monitor streams available")
        if monitor < 0 or monitor >= len(self._streams):
            raise ValueError(
                f"Monitor index {monitor} out of range (0..{len(self._streams) - 1})"
            )
        return self._streams[monitor]

    def _wait_for_frame(
        self,
        monitor: int,
        *,
        min_seq: int = 1,
        after_ts: float | None = None,
        timeout: float = 0.35,
        allow_restart: bool = False,
    ) -> MonitorStream:
        restarts = 0
        max_restarts = 3 if allow_restart else 0
        deadline = time.monotonic() + max(0.0, timeout)
        with self._frame_cond:
            while True:
                if not self._connected or monitor >= len(self._streams):
                    raise RuntimeError(self._last_error or "Portal session is not connected")
                st = self._streams[monitor]
                has_any = st.latest_sample is not None or st.latest_frame is not None
                ready = has_any and st.frame_seq >= min_seq
                if ready and (after_ts is None or st.frame_ts >= after_ts):
                    return st
                if st.error and restarts < max_restarts:
                    err_msg = st.error
                    restarts += 1
                    self._frame_cond.release()
                    try:
                        time.sleep(0.25 * restarts)
                        log.warning(
                            "Stream %d hit %r before ready; restart attempt %d/%d",
                            monitor,
                            err_msg,
                            restarts,
                            max_restarts,
                        )
                        self._restart_stream_pipeline(monitor)
                    finally:
                        self._frame_cond.acquire()
                    deadline = time.monotonic() + max(2.0, timeout)
                    continue
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    if has_any and not st.error:
                        return st
                    if has_any and after_ts is not None:
                        return st
                    raise RuntimeError(
                        st.error or f"Timed out waiting for first video frame on monitor {monitor}"
                    )
                self._frame_cond.wait(timeout=remaining)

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
        wait_ms: int = 120,
    ) -> tuple[bytes, str, imaging.CaptureMapping]:
        st = self._require_stream(monitor)
        with self._frame_cond:
            current_seq = st.frame_seq
            has_frame = st.latest_sample is not None or st.latest_frame is not None
            had_error = st.error is not None
            action_ts = self._last_action_ts

        if had_error:
            try:
                self._restart_stream_pipeline(monitor)
                st = self._wait_for_frame(
                    monitor,
                    min_seq=current_seq + 1,
                    timeout=config.FRAME_WAIT_INITIAL_SEC,
                    allow_restart=True,
                )
            except Exception:
                if config.get_restore_token():
                    log.warning("Pipeline recovery failed; reconnecting portal session once")
                    self.disconnect()
                    self.connect()
                    st = self._require_stream(monitor)
                else:
                    raise
        elif not has_frame:
            st = self._wait_for_frame(
                monitor,
                min_seq=1,
                timeout=config.FRAME_WAIT_INITIAL_SEC,
                allow_restart=True,
            )
        elif fresh and action_ts > 0 and st.frame_ts < action_ts:
            st = self._wait_for_frame(
                monitor,
                min_seq=current_seq + 1,
                after_ts=action_ts,
                timeout=max(0.03, wait_ms / 1000.0),
            )

        with self._frame_cond:
            sample = st.latest_sample
            seq = st.frame_seq
            cached = st.latest_frame
            cached_seq = st.decoded_seq
            logical_w = st.logical_w
            logical_h = st.logical_h
            origin_x = st.origin_x
            origin_y = st.origin_y
            stream_id = st.node_id

        # Lazy decode outside lock; reuse cached PIL image if frame_seq has not changed.
        if cached is not None and (sample is None or cached_seq == seq):
            frame = cached
        elif sample is not None:
            frame = _sample_to_pil(sample, self._GstVideo)
            if frame is None:
                raise RuntimeError(st.error or "Failed to decode PipeWire video frame")
            with self._frame_cond:
                if st.frame_seq == seq:
                    st.latest_frame = frame
                    st.decoded_seq = seq
        else:
            raise RuntimeError(st.error or "No frame available yet")

        logical_w = logical_w or frame.width
        logical_h = logical_h or frame.height

        return imaging.process_capture(
            frame,
            monitor=monitor,
            stream_id=stream_id,
            origin_x=origin_x,
            origin_y=origin_y,
            logical_w=logical_w,
            logical_h=logical_h,
            fmt=fmt,
            quality=quality,
            max_width=max_width,
            region=region,
            grid=grid,
            grid_step=grid_step,
            grid_space=grid_space,
        )

    def _clamp_coords(self, st: MonitorStream, x: float, y: float) -> tuple[float, float]:
        if not (math.isfinite(x) and math.isfinite(y)):
            raise ValueError(f"Coordinates must be finite, got ({x}, {y})")
        max_x = float(max(0, (st.logical_w or st.latest_size[0] or 1) - 1))
        max_y = float(max(0, (st.logical_h or st.latest_size[1] or 1) - 1))
        return (max(0.0, min(max_x, float(x))), max(0.0, min(max_y, float(y))))

    def _logical_to_stream_xy(self, st: MonitorStream, lx: float, ly: float) -> tuple[float, float]:
        """Map clamped logical monitor coords to NotifyPointerMotionAbsolute coords."""
        if self._pointer_coord_space != "buffer":
            return (lx, ly)
        logical_w = st.logical_w
        logical_h = st.logical_h
        buf_w, buf_h = st.latest_size
        if buf_w <= 0 or buf_h <= 0 or logical_w <= 0 or logical_h <= 0:
            return (lx, ly)
        if buf_w == logical_w and buf_h == logical_h:
            return (lx, ly)
        px = lx * (buf_w / logical_w)
        py = ly * (buf_h / logical_h)
        max_bx = float(max(0, buf_w - 1))
        max_by = float(max(0, buf_h - 1))
        return (max(0.0, min(max_bx, px)), max(0.0, min(max_by, py)))

    def _uses_anchor_relative(self, st: MonitorStream) -> bool:
        if self._pointer_coord_space != "anchor":
            return False
        buf_w, buf_h = st.latest_size
        return (
            st.logical_w > 0
            and st.logical_h > 0
            and buf_w > 0
            and buf_h > 0
            and (buf_w != st.logical_w or buf_h != st.logical_h)
        )

    def _move_pointer_absolute_on_loop(self, st: MonitorStream, tx: float, ty: float) -> dict[str, Any]:
        """Move pointer to clamped logical (tx, ty) on stream st (must run on GLib loop)."""
        if self._uses_anchor_relative(st):
            buf_w, buf_h = st.latest_size
            # Safe interior anchor avoids GNOME top-left hot corner and stays inside logical bounds.
            ax = float(st.logical_w) * 0.5
            ay = float(st.logical_h) * 0.5
            landed_x = ax * (float(st.logical_w) / float(buf_w))
            landed_y = ay * (float(st.logical_h) / float(buf_h))
            dx = tx - landed_x
            dy = ty - landed_y
            self._sess_pointer_position(st.node_id, ax, ay)
            if abs(dx) > 0.01 or abs(dy) > 0.01:
                self._sess_pointer_motion(dx, dy)
            return {"anchor_xy": [round(ax, 2), round(ay, 2)], "rel_dxy": [round(dx, 2), round(dy, 2)]}

        stx, sty = self._logical_to_stream_xy(st, tx, ty)
        self._sess_pointer_position(st.node_id, stx, sty)
        return {"stream_x": round(stx, 2), "stream_y": round(sty, 2)}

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
        st = self._require_stream(monitor)
        self._require_input_permission(DEVICE_POINTER, "mouse_move")
        if dx is not None or dy is not None:
            rdx = float(dx or 0.0)
            rdy = float(dy or 0.0)
            if not (math.isfinite(rdx) and math.isfinite(rdy)):
                raise ValueError("Relative motion deltas must be finite")
            try:
                self._call_on_loop(lambda: self._sess_pointer_motion(rdx, rdy))
            except Exception as exc:
                raise self._wrap_input_error(exc, DEVICE_POINTER, "mouse_move") from exc
            self._last_action_ts = time.monotonic()
            if self._last_pointer and self._last_pointer.get("monitor") == monitor:
                nx, ny = self._clamp_coords(
                    st, self._last_pointer["x"] + rdx, self._last_pointer["y"] + rdy
                )
                self._last_pointer = {"monitor": monitor, "x": nx, "y": ny, "estimated": True}
            return {"mode": "relative", "dx": rdx, "dy": rdy, "monitor": monitor}

        if x is None or y is None:
            raise ValueError("Provide either (x, y) or (dx, dy)")

        tx, ty = self._clamp_coords(st, x, y)
        meta: dict[str, Any] = {}
        try:
            if smooth and self._last_pointer and self._last_pointer.get("monitor") == monitor and duration_ms > 0:
                sx = float(self._last_pointer["x"])
                sy = float(self._last_pointer["y"])
                count = max(2, min(120, int(steps)))
                interval = max(0.0, (duration_ms / 1000.0) / count)
                if self._uses_anchor_relative(st):
                    meta = self._call_on_loop(lambda: self._move_pointer_absolute_on_loop(st, sx, sy))
                    prev_x, prev_y = sx, sy
                    for i in range(1, count + 1):
                        t = i / count
                        ix = sx + (tx - sx) * t
                        iy = sy + (ty - sy) * t
                        step_dx, step_dy = ix - prev_x, iy - prev_y
                        self._call_on_loop(
                            lambda step_dx=step_dx, step_dy=step_dy: self._sess_pointer_motion(step_dx, step_dy)
                        )
                        prev_x, prev_y = ix, iy
                        if i < count and interval > 0:
                            time.sleep(interval)
                else:
                    for i in range(1, count + 1):
                        t = i / count
                        ix = sx + (tx - sx) * t
                        iy = sy + (ty - sy) * t
                        meta = self._call_on_loop(
                            lambda ix=ix, iy=iy: self._move_pointer_absolute_on_loop(st, ix, iy)
                        )
                        if i < count and interval > 0:
                            time.sleep(interval)
            else:
                meta = self._call_on_loop(lambda: self._move_pointer_absolute_on_loop(st, tx, ty))
        except Exception as exc:
            raise self._wrap_input_error(exc, DEVICE_POINTER, "mouse_move") from exc

        self._last_pointer = {"monitor": monitor, "x": tx, "y": ty, "estimated": False}
        self._last_action_ts = time.monotonic()
        res: dict[str, Any] = {
            "mode": "absolute",
            "monitor": monitor,
            "x": round(tx, 2),
            "y": round(ty, 2),
            "pointer_coord_space": self._pointer_coord_space,
        }
        res.update(meta)
        return res

    def button(self, *, button: str = "left", action: str = "down") -> dict[str, Any]:
        self._require_stream(0)
        self._require_input_permission(DEVICE_POINTER, "mouse_button")
        code = keymap.resolve_button(button)
        act = action.strip().lower()
        if act not in ("down", "up"):
            raise ValueError(f"Unknown button action {action!r}. Valid: down, up")
        pressed = act == "down"

        def _do() -> None:
            self._sess_pointer_button(code, pressed)
            if pressed:
                self._pressed_buttons.add(code)
            else:
                self._pressed_buttons.discard(code)

        try:
            self._call_on_loop(_do)
        except Exception as exc:
            raise self._wrap_input_error(exc, DEVICE_POINTER, "mouse_button") from exc
        self._last_action_ts = time.monotonic()
        return {"button": button, "code": code, "action": act}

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
            self._require_stream(monitor)
            self._require_input_permission(DEVICE_POINTER, "mouse_click")

        code = keymap.resolve_button(button)
        n = max(1, min(5, int(clicks)))
        hold_s = max(0.005, min(2.0, hold_ms / 1000.0))
        gap_s = max(0.01, min(1.0, interval_ms / 1000.0))

        for i in range(n):
            def _press() -> None:
                self._sess_pointer_button(code, True)
                self._pressed_buttons.add(code)

            def _release() -> None:
                self._sess_pointer_button(code, False)
                self._pressed_buttons.discard(code)

            self._call_on_loop(_press)
            time.sleep(hold_s)
            self._call_on_loop(_release)
            if i + 1 < n:
                time.sleep(gap_s)

        self._last_action_ts = time.monotonic()
        return {
            "button": button,
            "clicks": n,
            "monitor": monitor,
            "position": moved or self._last_pointer,
        }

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
        st = self._require_stream(monitor)
        self._require_input_permission(DEVICE_POINTER, "mouse_drag")
        sx, sy = self._clamp_coords(st, start_x, start_y)
        ex, ey = self._clamp_coords(st, end_x, end_y)
        code = keymap.resolve_button(button)

        self.move(x=sx, y=sy, monitor=monitor)
        time.sleep(0.02)

        def _press() -> None:
            self._sess_pointer_button(code, True)
            self._pressed_buttons.add(code)

        def _release() -> None:
            self._sess_pointer_button(code, False)
            self._pressed_buttons.discard(code)

        try:
            self._call_on_loop(_press)
            try:
                count = max(2, min(120, int(steps)))
                interval = max(0.005, (max(0, duration_ms) / 1000.0) / count)
                if self._uses_anchor_relative(st):
                    prev_x, prev_y = sx, sy
                    for i in range(1, count + 1):
                        t = i / count
                        ix = sx + (ex - sx) * t
                        iy = sy + (ey - sy) * t
                        step_dx, step_dy = ix - prev_x, iy - prev_y
                        self._call_on_loop(
                            lambda step_dx=step_dx, step_dy=step_dy: self._sess_pointer_motion(step_dx, step_dy)
                        )
                        prev_x, prev_y = ix, iy
                        self._last_pointer = {"monitor": monitor, "x": ix, "y": iy, "estimated": False}
                        time.sleep(interval)
                else:
                    for i in range(1, count + 1):
                        t = i / count
                        ix = sx + (ex - sx) * t
                        iy = sy + (ey - sy) * t
                        self._call_on_loop(
                            lambda ix=ix, iy=iy: self._move_pointer_absolute_on_loop(st, ix, iy)
                        )
                        self._last_pointer = {"monitor": monitor, "x": ix, "y": iy, "estimated": False}
                        time.sleep(interval)
                time.sleep(0.015)
            finally:
                self._call_on_loop(_release)
        except Exception as exc:
            raise self._wrap_input_error(exc, DEVICE_POINTER, "mouse_drag") from exc

        self._last_action_ts = time.monotonic()
        return {
            "button": button,
            "monitor": monitor,
            "start": {"x": round(sx, 2), "y": round(sy, 2)},
            "end": {"x": round(ex, 2), "y": round(ey, 2)},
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
        if not (math.isfinite(dx) and math.isfinite(dy)):
            raise ValueError("Scroll deltas must be finite")
        if x is not None and y is not None:
            self.move(x=x, y=y, monitor=monitor)
            time.sleep(0.02)
        else:
            self._require_stream(monitor)
            self._require_input_permission(DEVICE_POINTER, "mouse_scroll")

        try:
            if smooth:
                self._call_on_loop(lambda: self._sess_pointer_axis(True, float(dx), float(dy)))
            else:
                if int(round(dy)) != 0:
                    vsteps = int(round(dy))
                    self._call_on_loop(lambda: self._sess_pointer_axis_discrete(False, vsteps))
                if int(round(dx)) != 0:
                    hsteps = int(round(dx))
                    self._call_on_loop(lambda: self._sess_pointer_axis_discrete(True, hsteps))
        except Exception as exc:
            raise self._wrap_input_error(exc, DEVICE_POINTER, "mouse_scroll") from exc
        self._last_action_ts = time.monotonic()
        return {"monitor": monitor, "dx": dx, "dy": dy, "smooth": smooth}

    def _emit_key(self, spec: keymap.KeySpec, pressed: bool) -> None:
        pair = (spec.is_keysym, spec.code)

        def _do() -> None:
            self._sess_keyboard_key(spec.is_keysym, spec.code, pressed)
            if pressed:
                self._pressed_keys.add(pair)
            else:
                self._pressed_keys.discard(pair)

        try:
            self._call_on_loop(_do)
        except Exception as exc:
            raise self._wrap_input_error(exc, DEVICE_KEYBOARD, "keyboard_key") from exc

    def key_combo(
        self,
        *,
        combo: str,
        action: str = "tap",
        hold_ms: int = 15,
    ) -> dict[str, Any]:
        self._require_stream(0)
        self._require_input_permission(DEVICE_KEYBOARD, "keyboard_key")
        specs = keymap.parse_combo(combo)
        act = action.strip().lower()
        if act not in ("tap", "down", "up"):
            raise ValueError(f"Unknown key action {action!r}. Valid: tap, down, up")

        hold_s = max(0.005, min(2.0, hold_ms / 1000.0))
        if act in ("down", "up"):
            pressed = act == "down"
            ordered = specs if pressed else list(reversed(specs))

            def _do_batch() -> None:
                for s in ordered:
                    self._sess_keyboard_key(s.is_keysym, s.code, pressed)
                    pair = (s.is_keysym, s.code)
                    if pressed:
                        self._pressed_keys.add(pair)
                    else:
                        self._pressed_keys.discard(pair)

            try:
                self._call_on_loop(_do_batch)
            except Exception as exc:
                raise self._wrap_input_error(exc, DEVICE_KEYBOARD, "keyboard_key") from exc
        else:
            pressed_so_far: list[keymap.KeySpec] = []
            try:
                for spec in specs:
                    self._emit_key(spec, True)
                    pressed_so_far.append(spec)
                    if len(specs) > 1:
                        time.sleep(0.008)
                time.sleep(hold_s)
            finally:
                for spec in reversed(pressed_so_far):
                    try:
                        self._emit_key(spec, False)
                    except Exception:
                        pass
                    if len(pressed_so_far) > 1:
                        time.sleep(0.006)

        self._last_action_ts = time.monotonic()
        return {
            "combo": combo,
            "action": act,
            "keys": [
                {"name": s.name, "mode": "keysym" if s.is_keysym else "evdev", "code": s.code}
                for s in specs
            ],
        }

    def type_text(
        self,
        *,
        text: str,
        method: str = "auto",
        paste_shortcut: str = "ctrl+v",
        restore_clipboard: bool = True,
        press_enter: bool = False,
        delay_ms: int = 4,
    ) -> dict[str, Any]:
        self._require_stream(0)
        self._require_input_permission(DEVICE_KEYBOARD, "keyboard_type")
        use_clip = keymap.should_use_clipboard(text, method)
        if use_clip and base.detect_clipboard_tool("wayland") is None:
            if method.strip().lower() == "clipboard":
                raise RuntimeError("wl-clipboard is required for clipboard typing mode")
            use_clip = False

        clipboard_restored: bool | None = None
        if use_clip:
            previous = base.clipboard_read("wayland") if restore_clipboard else None
            base.clipboard_write(text, "wayland")
            time.sleep(0.02)
            self.key_combo(combo=paste_shortcut, action="tap")
            if restore_clipboard and previous is not None:
                time.sleep(0.15)
                try:
                    base.clipboard_write(previous, "wayland")
                    clipboard_restored = True
                except Exception:
                    clipboard_restored = False
            elif restore_clipboard:
                clipboard_restored = False
        else:
            delay_s = max(0.0, min(0.2, delay_ms / 1000.0))
            for ch in text:
                spec = keymap.char_to_keyspec(ch)
                self._emit_key(spec, True)
                time.sleep(0.004)
                self._emit_key(spec, False)
                if delay_s > 0:
                    time.sleep(delay_s)

        if press_enter:
            time.sleep(0.01)
            self.key_combo(combo="Return", action="tap")

        self._last_action_ts = time.monotonic()
        result: dict[str, Any] = {
            "length": len(text),
            "method_used": "clipboard" if use_clip else "keysym",
            "press_enter": press_enter,
        }
        if use_clip:
            result["paste_shortcut"] = paste_shortcut
            result["clipboard_restored"] = clipboard_restored
        return result

    def clipboard_get(self) -> dict[str, Any]:
        text = base.clipboard_read("wayland")
        return {"text": text if text is not None else "", "available": text is not None}

    def clipboard_set(self, *, text: str) -> dict[str, Any]:
        base.clipboard_write(text, "wayland")
        return {"length": len(text), "ok": True}
