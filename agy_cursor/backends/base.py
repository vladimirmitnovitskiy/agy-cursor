"""Shared backend protocol, monitor info, and cross-platform clipboard helpers."""

from __future__ import annotations

import logging
import shutil
import subprocess
from dataclasses import dataclass
from typing import Any, Protocol

log = logging.getLogger("agy_cursor.backends")


@dataclass
class MonitorInfo:
    index: int
    name: str
    origin_x: int
    origin_y: int
    logical_w: int
    logical_h: int
    node_id: int = 0
    serial: str | None = None
    source_type: int = 1
    stream_id: str | None = None
    mapping_id: str | None = None
    buffer_w: int = 0
    buffer_h: int = 0
    has_frame: bool = False
    frame_seq: int = 0
    error: str | None = None

    def to_info_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "name": self.name,
            "node_id": self.node_id,
            "serial": self.serial,
            "origin_x": self.origin_x,
            "origin_y": self.origin_y,
            "logical_w": self.logical_w,
            "logical_h": self.logical_h,
            "buffer_w": self.buffer_w,
            "buffer_h": self.buffer_h,
            "source_type": self.source_type,
            "stream_id": self.stream_id,
            "mapping_id": self.mapping_id,
            "has_frame": self.has_frame,
            "frame_seq": self.frame_seq,
            "error": self.error,
        }


class ScreenBackend(Protocol):
    name: str

    def connect(self, reset_token: bool = False, timeout: float = 120.0) -> dict[str, Any]: ...
    def disconnect(self) -> dict[str, Any]: ...
    def shutdown(self) -> None: ...
    def status(self) -> dict[str, Any]: ...
    def capture(self, **kwargs: Any) -> tuple[bytes, str, Any]: ...
    def move(self, **kwargs: Any) -> dict[str, Any]: ...
    def button(self, **kwargs: Any) -> dict[str, Any]: ...
    def click(self, **kwargs: Any) -> dict[str, Any]: ...
    def drag(self, **kwargs: Any) -> dict[str, Any]: ...
    def scroll(self, **kwargs: Any) -> dict[str, Any]: ...
    def key_combo(self, **kwargs: Any) -> dict[str, Any]: ...
    def type_text(self, **kwargs: Any) -> dict[str, Any]: ...
    def clipboard_get(self) -> dict[str, Any]: ...
    def clipboard_set(self, *, text: str) -> dict[str, Any]: ...


def detect_clipboard_tool(prefer: str = "auto") -> str | None:
    """Return available clipboard backend: 'wl-clipboard' | 'xclip' | 'xsel' | 'pbcopy'."""
    order: tuple[str, ...]
    if prefer == "wayland":
        order = ("wl-clipboard", "xclip", "xsel")
    elif prefer == "x11":
        order = ("xclip", "xsel", "wl-clipboard")
    elif prefer == "darwin":
        order = ("pbcopy",)
    else:
        order = ("wl-clipboard", "xclip", "xsel", "pbcopy")

    for tool in order:
        if tool == "wl-clipboard" and shutil.which("wl-copy") and shutil.which("wl-paste"):
            return tool
        if tool == "xclip" and shutil.which("xclip"):
            return tool
        if tool == "xsel" and shutil.which("xsel"):
            return tool
        if tool == "pbcopy" and shutil.which("pbcopy") and shutil.which("pbpaste"):
            return tool
    return None


def clipboard_read(prefer: str = "auto") -> str | None:
    tool = detect_clipboard_tool(prefer)
    if tool is None:
        return None
    try:
        if tool == "wl-clipboard":
            types_proc = subprocess.run(
                ["wl-paste", "--list-types"],
                capture_output=True,
                text=True,
                timeout=1.5,
                check=False,
            )
            if types_proc.returncode != 0:
                return None
            offered = [line.strip() for line in types_proc.stdout.splitlines() if line.strip()]
            mime = next(
                (c for c in ("text/plain;charset=utf-8", "text/plain") if c in offered),
                None,
            )
            if mime is None:
                return None
            proc = subprocess.run(
                ["wl-paste", "--no-newline", "--type", mime],
                capture_output=True,
                timeout=2.0,
                check=False,
            )
        elif tool == "xclip":
            proc = subprocess.run(
                ["xclip", "-selection", "clipboard", "-o"],
                capture_output=True,
                timeout=2.0,
                check=False,
            )
        elif tool == "xsel":
            proc = subprocess.run(
                ["xsel", "--clipboard", "--output"],
                capture_output=True,
                timeout=2.0,
                check=False,
            )
        else:  # pbcopy / pbpaste
            proc = subprocess.run(
                ["pbpaste"],
                capture_output=True,
                timeout=2.0,
                check=False,
            )
        if proc.returncode != 0 or len(proc.stdout) > 1024 * 1024:
            return None
        return proc.stdout.decode("utf-8")
    except Exception as exc:
        log.debug("clipboard read (%s) failed: %s", tool, exc)
        return None


def clipboard_write(text: str, prefer: str = "auto") -> None:
    tool = detect_clipboard_tool(prefer)
    if tool is None:
        raise RuntimeError(
            "No clipboard tool found. Install wl-clipboard (Wayland) or xclip/xsel (X11)."
        )
    data = text.encode("utf-8")
    # Redirect stdout/stderr to DEVNULL so clipboard daemons (wl-copy, xclip)
    # that fork a selection-owner child never hang subprocess.run().
    if tool == "wl-clipboard":
        cmd = ["wl-copy", "--type", "text/plain;charset=utf-8"]
    elif tool == "xclip":
        cmd = ["xclip", "-selection", "clipboard", "-i"]
    elif tool == "xsel":
        cmd = ["xsel", "--clipboard", "--input"]
    else:
        cmd = ["pbcopy"]

    proc = subprocess.run(
        cmd,
        input=data,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=3.0,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"{cmd[0]} failed with exit code {proc.returncode}")
