"""Cross-platform filesystem paths, permissions, and persistent state helpers."""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

IS_WINDOWS = sys.platform == "win32"


def ensure_private_dir(path: Path) -> Path:
    """Create a directory restricted to the current user (0700 on POSIX)."""
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not IS_WINDOWS:
        try:
            os.chmod(path, 0o700)
        except OSError:
            pass
    return path


def get_runtime_dir() -> Path:
    if IS_WINDOWS:
        base = os.environ.get("LOCALAPPDATA", "").strip()
        if base:
            return Path(base) / "agy-cursor" / "run"
        return Path(tempfile.gettempdir()) / "agy-cursor-run"

    xdg_runtime = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    if xdg_runtime and os.path.isdir(xdg_runtime) and os.access(xdg_runtime, os.W_OK):
        return Path(xdg_runtime) / "agy-cursor"
    uid = os.getuid() if hasattr(os, "getuid") else 0
    return Path(tempfile.gettempdir()) / f"agy-cursor-{uid}"


def get_state_dir() -> Path:
    if IS_WINDOWS:
        base = os.environ.get("LOCALAPPDATA", "").strip() or os.environ.get("APPDATA", "").strip()
        if base:
            return Path(base) / "agy-cursor" / "state"
        return Path.home() / ".local" / "state" / "agy-cursor"

    xdg_state = os.environ.get("XDG_STATE_HOME", "").strip()
    if xdg_state:
        return Path(xdg_state) / "agy-cursor"
    return Path.home() / ".local" / "state" / "agy-cursor"


RUNTIME_DIR = get_runtime_dir()
SOCKET_PATH = RUNTIME_DIR / "daemon.sock"
ENDPOINT_FILE = RUNTIME_DIR / "daemon.json"
LOCK_PATH = RUNTIME_DIR / "daemon.lock"
PID_PATH = RUNTIME_DIR / "daemon.pid"

STATE_DIR = get_state_dir()
STATE_FILE = STATE_DIR / "state.json"
LOG_FILE = STATE_DIR / "daemon.log"

CONNECT_TIMEOUT_SEC = 120.0
RPC_TIMEOUT_SEC = 30.0
FRAME_WAIT_INITIAL_SEC = 5.0
MAX_MESSAGE_BYTES = 64 * 1024 * 1024  # 64 MiB for PNG screenshots over local IPC
MAX_LOG_BYTES = 2 * 1024 * 1024


def atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    """Atomically write JSON with 0600 permissions on POSIX."""
    ensure_private_dir(path.parent)
    payload = json.dumps(data, indent=2, sort_keys=True).encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}-", suffix=".tmp", dir=str(path.parent))
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def load_state() -> dict[str, Any]:
    """Load persisted daemon state (such as portal restore_token)."""
    try:
        raw = STATE_FILE.read_text(encoding="utf-8")
        data = json.loads(raw)
        if isinstance(data, dict):
            return data
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError):
        return {}
    return {}


def save_state(data: dict[str, Any]) -> None:
    """Atomically write state JSON with 0600 permissions on POSIX."""
    atomic_write_json(STATE_FILE, data)


def get_restore_token() -> str | None:
    token = load_state().get("restore_token")
    if isinstance(token, str) and token.strip():
        return token.strip()
    return None


def set_restore_token(token: str | None) -> None:
    state = load_state()
    if token and token.strip():
        state["restore_token"] = token.strip()
    else:
        state.pop("restore_token", None)
    save_state(state)
