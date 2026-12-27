"""Cross-distro backend selection and environment diagnostics (doctor)."""

from __future__ import annotations

import importlib.util
import os
import platform
import shutil
import sys
from typing import Any

from .base import detect_clipboard_tool


def _has_gi_ns(ns: str, *versions: str) -> str | None:
    try:
        import gi
    except Exception:
        return None
    for ver in versions:
        try:
            gi.require_version(ns, ver)
            return ver
        except Exception:
            continue
    return None


def _has_gst_element(name: str) -> bool:
    try:
        import gi

        gi.require_version("Gst", "1.0")
        from gi.repository import Gst

        Gst.init(None)
        return Gst.ElementFactory.find(name) is not None
    except Exception:
        return False


def _detect_distro() -> str:
    os_release = "/etc/os-release"
    if not os.path.exists(os_release):
        return platform.system().lower()
    data: dict[str, str] = {}
    try:
        with open(os_release, encoding="utf-8") as fh:
            for line in fh:
                if "=" in line:
                    k, v = line.strip().split("=", 1)
                    data[k] = v.strip('"')
    except OSError:
        return "linux"
    ident = (data.get("ID", "") + " " + data.get("ID_LIKE", "")).lower()
    if any(tok in ident for tok in ("fedora", "rhel", "centos")):
        return "fedora"
    if any(tok in ident for tok in ("ubuntu", "debian", "linuxmint", "pop")):
        return "debian"
    if any(tok in ident for tok in ("arch", "manjaro", "endeavouros", "cachyos")):
        return "arch"
    if any(tok in ident for tok in ("suse", "opensuse")):
        return "suse"
    return data.get("ID", "linux").lower()


def _install_hints(backend: str, distro: str) -> list[str]:
    hints: dict[str, dict[str, str]] = {
        "portal": {
            "fedora": (
                "sudo dnf install python3-gobject python3-pillow gstreamer1-plugins-base "
                "pipewire-gstreamer libportal wl-clipboard xdg-desktop-portal"
            ),
            "debian": (
                "sudo apt install python3-gi python3-pil gir1.2-glib-2.0 "
                "gir1.2-gstreamer-1.0 gstreamer1.0-pipewire gstreamer1.0-plugins-base "
                "wl-clipboard xdg-desktop-portal"
            ),
            "arch": (
                "sudo pacman -S python-gobject python-pillow gst-plugins-base "
                "gst-plugin-pipewire libportal wl-clipboard xdg-desktop-portal"
            ),
            "suse": (
                "sudo zypper install python3-gobject python3-Pillow gstreamer-plugins-base "
                "pipewire-gstreamer typelib-1_0-Xdp-1_0 wl-clipboard xdg-desktop-portal"
            ),
        },
        "wlroots": {
            "fedora": "sudo dnf install grim ydotool wlr-randr wl-clipboard python3-pillow",
            "debian": "sudo apt install grim ydotool wlr-randr wl-clipboard python3-pil",
            "arch": "sudo pacman -S grim ydotool wlr-randr wl-clipboard python-pillow",
            "suse": "sudo zypper install grim ydotool wlr-randr wl-clipboard python3-Pillow",
        },
        "x11": {
            "fedora": "sudo dnf install xdotool scrot xclip xrandr python3-pillow",
            "debian": "sudo apt install xdotool scrot xclip x11-xserver-utils python3-pil",
            "arch": "sudo pacman -S xdotool scrot xclip xorg-xrandr python-pillow",
            "suse": "sudo zypper install xdotool scrot xclip xrandr python3-Pillow",
        },
    }
    group = hints.get(backend, {})
    if distro in group:
        return [group[distro]]
    return [f"{k}: {v}" for k, v in group.items()]


def probe_environment() -> dict[str, Any]:
    system_name = platform.system()
    is_windows = system_name == "Windows"
    session_type = os.environ.get("XDG_SESSION_TYPE", "").strip().lower()
    wayland_display = os.environ.get("WAYLAND_DISPLAY", "").strip()
    display = os.environ.get("DISPLAY", "").strip()
    desktop = os.environ.get("XDG_CURRENT_DESKTOP", "").strip()
    if is_windows and not desktop:
        desktop = f"Windows {platform.release()}"
    desktop_low = desktop.lower()

    is_wayland = (not is_windows) and (session_type == "wayland" or bool(wayland_display))
    is_x11 = (not is_windows) and (session_type == "x11" or (bool(display) and not is_wayland))
    is_wlroots = is_wayland and any(
        d in desktop_low for d in ("sway", "hyprland", "river", "niri", "wlroots", "labwc", "wayfire")
    )

    gi_ok = importlib.util.find_spec("gi") is not None
    pil_ok = importlib.util.find_spec("PIL") is not None
    glib_ver = _has_gi_ns("GLib", "2.0") if gi_ok else None
    gio_ver = _has_gi_ns("Gio", "2.0") if gi_ok else None
    xdp_ver = _has_gi_ns("Xdp", "1.0") if gi_ok else None
    gst_ver = _has_gi_ns("Gst", "1.0") if gi_ok else None
    gst_video_ver = _has_gi_ns("GstVideo", "1.0") if gi_ok else None
    gdk_ver = _has_gi_ns("Gdk", "4.0", "3.0") if gi_ok else None
    pipewiresrc_ok = _has_gst_element("pipewiresrc") if gst_ver else False
    videoconvert_ok = _has_gst_element("videoconvert") if gst_ver else False
    appsink_ok = _has_gst_element("appsink") if gst_ver else False

    tools = {
        name: bool(shutil.which(name))
        for name in (
            "wl-copy",
            "wl-paste",
            "xclip",
            "xsel",
            "grim",
            "ydotool",
            "wtype",
            "wlr-randr",
            "swaymsg",
            "hyprctl",
            "xdotool",
            "scrot",
            "import",
            "ffmpeg",
            "xrandr",
        )
    }

    portal_ready = bool(
        is_wayland and pil_ok and glib_ver and gio_ver and gst_ver and pipewiresrc_ok and videoconvert_ok and appsink_ok
    )
    wlroots_ready = bool(is_wayland and pil_ok and tools["grim"] and (tools["ydotool"] or tools["wtype"]))
    x11_ready = bool(
        display
        and pil_ok
        and tools["xdotool"]
        and (tools["scrot"] or tools["import"] or tools["ffmpeg"])
    )

    windows_ready = bool(is_windows and pil_ok)
    requested = os.environ.get("AGY_CURSOR_BACKEND", "auto").strip().lower() or "auto"
    if requested != "auto":
        selected = requested
    elif is_windows:
        selected = "windows"
    elif is_wayland and not is_wlroots and portal_ready:
        selected = "portal"
    elif is_wayland and is_wlroots and wlroots_ready:
        selected = "wlroots"
    elif is_wayland and portal_ready:
        selected = "portal"
    elif is_wayland and wlroots_ready:
        selected = "wlroots"
    elif is_x11 and x11_ready:
        selected = "x11"
    elif x11_ready:
        selected = "x11"
    elif is_wlroots:
        selected = "wlroots"
    elif is_wayland:
        selected = "portal"
    elif is_x11:
        selected = "x11"
    else:
        selected = "portal"

    ready_map = {
        "portal": portal_ready,
        "wlroots": wlroots_ready,
        "x11": x11_ready,
        "windows": windows_ready,
    }
    selected_ready = ready_map.get(selected, False)
    missing: list[str] = []
    if not pil_ok:
        missing.append("Pillow (PIL)")
    if selected == "windows":
        pass
    elif selected == "portal":
        if not glib_ver or not gio_ver:
            missing.append("PyGObject (gi.GLib / gi.Gio)")
        if not gst_ver:
            missing.append("GStreamer GI (Gst 1.0)")
        if not pipewiresrc_ok:
            missing.append("GStreamer pipewiresrc plugin")
        if not videoconvert_ok or not appsink_ok:
            missing.append("GStreamer videoconvert/appsink plugins")
    elif selected == "wlroots":
        if not tools["grim"]:
            missing.append("grim")
        if not (tools["ydotool"] or tools["wtype"]):
            missing.append("ydotool (recommended) or wtype")
    elif selected == "x11":
        if not tools["xdotool"]:
            missing.append("xdotool")
        if not (tools["scrot"] or tools["import"] or tools["ffmpeg"]):
            missing.append("scrot (or ImageMagick import / ffmpeg)")

    distro = "windows" if is_windows else _detect_distro()
    if selected == "windows" and not selected_ready:
        hints = ["py -m pip install Pillow"]
    else:
        hints = [] if selected_ready else _install_hints(selected, distro)
    clip_tool = (
        "win32"
        if is_windows
        else detect_clipboard_tool("wayland" if is_wayland else "x11" if is_x11 else "auto")
    )

    return {
        "os": system_name,
        "distro": distro,
        "python": sys.version.split()[0],
        "session_type": (
            "win32"
            if is_windows
            else session_type or ("wayland" if wayland_display else "x11" if display else "unknown")
        ),
        "desktop": desktop or "unknown",
        "wayland_display": wayland_display or None,
        "display": display or None,
        "requested_backend": requested,
        "selected_backend": selected,
        "selected_ready": selected_ready,
        "backends": {
            "portal": {
                "ready": portal_ready,
                "mode": (
                    "libportal (Xdp)"
                    if xdp_ver and os.environ.get("AGY_CURSOR_USE_LIBPORTAL", "").strip() == "1"
                    else "Gio.DBus (built-in)"
                ),
            },
            "wlroots": {"ready": wlroots_ready},
            "x11": {"ready": x11_ready},
            "windows": {"ready": windows_ready},
        },
        "clipboard_tool": clip_tool,
        "gi": {
            "available": gi_ok,
            "GLib": glib_ver,
            "Gio": gio_ver,
            "Xdp": xdp_ver,
            "Gst": gst_ver,
            "GstVideo": gst_video_ver,
            "Gdk": gdk_ver,
            "pipewiresrc": pipewiresrc_ok,
            "videoconvert": videoconvert_ok,
            "appsink": appsink_ok,
        },
        "pillow": pil_ok,
        "tools": tools,
        "missing": missing,
        "install_hints": hints,
    }


def create_backend(backend_name: str | None = None) -> Any:
    """Instantiate the selected desktop backend."""
    name = (backend_name or os.environ.get("AGY_CURSOR_BACKEND", "auto")).strip().lower()
    if name == "auto":
        name = probe_environment()["selected_backend"]

    if name == "portal":
        from .portal import PortalBackend

        return PortalBackend()
    if name == "wlroots":
        from .wlroots import WlrootsBackend

        return WlrootsBackend()
    if name == "x11":
        from .x11 import X11Backend

        return X11Backend()
    if name == "windows":
        from .windows import WindowsBackend

        return WindowsBackend()
    raise ValueError(
        f"Unknown backend {name!r}. Valid values: auto, portal, wlroots, x11, windows"
    )
