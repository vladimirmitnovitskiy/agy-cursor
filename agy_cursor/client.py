"""Cross-platform IPC client for agy-cursor daemon with automatic background startup."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from . import config

REPO_ROOT = str(Path(__file__).resolve().parent.parent)


class DaemonError(RuntimeError):
    """Raised when the agy-cursor daemon returns an error or cannot be reached."""


def _read_tcp_endpoint(endpoint_file: Path | None = None) -> dict[str, Any]:
    path = endpoint_file or config.ENDPOINT_FILE
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("transport") != "tcp":
        raise DaemonError(f"Invalid daemon endpoint file: {path}")
    return data


def _send_once(
    method: str,
    params: dict[str, Any] | None = None,
    timeout: float = config.RPC_TIMEOUT_SEC,
    socket_path: Path | None = None,
    endpoint_file: Path | None = None,
) -> Any:
    use_tcp = endpoint_file is not None or (socket_path is None and config.IS_WINDOWS)
    req_obj: dict[str, Any] = {"id": 1, "method": method, "params": params or {}}

    if use_tcp:
        ep = _read_tcp_endpoint(endpoint_file)
        req_obj["token"] = ep["token"]
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        sock.connect((str(ep["host"]), int(ep["port"])))
    else:
        path = socket_path or config.SOCKET_PATH
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        sock.connect(str(path))

    payload = json.dumps(req_obj, ensure_ascii=False).encode("utf-8") + b"\n"
    try:
        sock.sendall(payload)
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            nl = chunk.find(b"\n")
            if nl != -1:
                chunks.append(chunk[:nl])
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > config.MAX_MESSAGE_BYTES:
                raise DaemonError("Daemon response exceeded maximum size")
        raw = b"".join(chunks)
    finally:
        sock.close()

    if not raw:
        raise DaemonError("Daemon closed connection without responding")
    resp = json.loads(raw.decode("utf-8"))
    if not resp.get("ok"):
        raise DaemonError(str(resp.get("error", "Unknown daemon error")))
    return resp.get("result")


def is_running(socket_path: Path | None = None, endpoint_file: Path | None = None) -> bool:
    try:
        _send_once("ping", timeout=1.5, socket_path=socket_path, endpoint_file=endpoint_file)
        return True
    except (OSError, DaemonError, json.JSONDecodeError, KeyError, ValueError):
        return False


def ensure_daemon(
    timeout: float = 8.0,
    socket_path: Path | None = None,
    endpoint_file: Path | None = None,
) -> None:
    if is_running(socket_path=socket_path, endpoint_file=endpoint_file):
        return

    env = os.environ.copy()
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [REPO_ROOT, existing_pp]))

    popen_kwargs: dict[str, Any] = {
        "cwd": REPO_ROOT if os.path.isdir(REPO_ROOT) else None,
        "env": env,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if config.IS_WINDOWS:
        flags = (
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
        popen_kwargs["creationflags"] = flags
    else:
        popen_kwargs["start_new_session"] = True

    subprocess.Popen([sys.executable, "-m", "agy_cursor.daemon"], **popen_kwargs)

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if is_running(socket_path=socket_path, endpoint_file=endpoint_file):
            return
        time.sleep(0.05)

    target = endpoint_file or config.ENDPOINT_FILE if config.IS_WINDOWS else (socket_path or config.SOCKET_PATH)
    raise DaemonError(
        f"Failed to start agy-cursor daemon (endpoint={target}). "
        f"Check log at {config.LOG_FILE}."
    )


def call(
    method: str,
    params: dict[str, Any] | None = None,
    *,
    auto_start: bool = True,
    timeout: float = config.RPC_TIMEOUT_SEC,
    socket_path: Path | None = None,
    endpoint_file: Path | None = None,
) -> Any:
    if not auto_start:
        return _send_once(
            method,
            params=params,
            timeout=timeout,
            socket_path=socket_path,
            endpoint_file=endpoint_file,
        )
    # Fast path: connect directly without a separate ping round-trip.
    try:
        return _send_once(
            method,
            params=params,
            timeout=timeout,
            socket_path=socket_path,
            endpoint_file=endpoint_file,
        )
    except (FileNotFoundError, ConnectionRefusedError, ConnectionResetError):
        ensure_daemon(socket_path=socket_path, endpoint_file=endpoint_file)
        return _send_once(
            method,
            params=params,
            timeout=timeout,
            socket_path=socket_path,
            endpoint_file=endpoint_file,
        )
