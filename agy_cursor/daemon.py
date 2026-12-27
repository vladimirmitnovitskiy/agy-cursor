"""Singleton local IPC daemon sharing one desktop backend across CLI and GUI.

- POSIX (Linux/macOS): AF_UNIX socket (0600) + fcntl.flock.
- Windows: loopback TCP 127.0.0.1 ephemeral port with 256-bit auth token + msvcrt.locking.
"""

from __future__ import annotations

import base64
import hmac
import json
import logging
import os
import secrets
import signal
import socketserver
import sys
import threading
import time
from typing import Any

from . import __version__, backends, config

log = logging.getLogger("agy_cursor.daemon")


def _configure_logging() -> None:
    config.ensure_private_dir(config.STATE_DIR)
    try:
        if config.LOG_FILE.exists() and config.LOG_FILE.stat().st_size > config.MAX_LOG_BYTES:
            rotated = config.LOG_FILE.with_suffix(".log.old")
            os.replace(config.LOG_FILE, rotated)
    except OSError:
        pass

    handler = logging.FileHandler(config.LOG_FILE, encoding="utf-8")
    handler.setFormatter(
        logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    )
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.handlers.clear()
    root.addHandler(handler)


class _RequestHandler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        app: CursorDaemon = self.server.daemon_app  # type: ignore[attr-defined]
        app.touch()
        raw = self.rfile.readline(config.MAX_MESSAGE_BYTES)
        if not raw:
            return
        req_id: Any = None
        method = ""
        try:
            req = json.loads(raw.decode("utf-8"))
            if not isinstance(req, dict):
                raise ValueError("Request must be a JSON object")
            req_id = req.get("id")
            if app.auth_token is not None:
                supplied = str(req.get("token", ""))
                if not hmac.compare_digest(supplied, app.auth_token):
                    raise PermissionError("Invalid IPC auth token")
            method = str(req.get("method", ""))
            params = req.get("params") or {}
            if not isinstance(params, dict):
                raise ValueError("Request params must be an object")
            result = app.dispatch(method, params)
            resp: dict[str, Any] = {"id": req_id, "ok": True, "result": result}
        except Exception as exc:
            log.warning("RPC error (method=%s, id=%s): %s", method, req_id, exc)
            resp = {"id": req_id, "ok": False, "error": str(exc)}
        finally:
            app.touch()

        payload = (json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8")
        try:
            self.wfile.write(payload)
            self.wfile.flush()
        except BrokenPipeError:
            pass


if hasattr(socketserver, "UnixStreamServer"):
    class _ThreadingUnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
        daemon_threads = True
        allow_reuse_address = True

        def __init__(self, socket_path: str, handler_cls: type, daemon_app: CursorDaemon) -> None:
            self.daemon_app = daemon_app
            super().__init__(socket_path, handler_cls)
else:
    _ThreadingUnixServer = None  # type: ignore[assignment,misc]


class _ThreadingLoopbackServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr: tuple[str, int], handler_cls: type, daemon_app: CursorDaemon) -> None:
        self.daemon_app = daemon_app
        super().__init__(addr, handler_cls)


def _try_lock_file(fh: Any) -> bool:
    if sys.platform == "win32":
        import msvcrt

        fh.seek(0)
        if fh.read(1) == "":
            fh.write("0")
            fh.flush()
        fh.seek(0)
        try:
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False
    else:
        import fcntl

        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return False


def _unlock_file(fh: Any) -> None:
    if sys.platform == "win32":
        import msvcrt

        try:
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
    else:
        import fcntl

        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass


class CursorDaemon:
    def __init__(
        self,
        backend_name: str | None = None,
        idle_disconnected_timeout: float = 600.0,
    ) -> None:
        self.backend = backends.create_backend(backend_name)
        self.started_at = time.time()
        self.last_activity = time.monotonic()
        self.idle_disconnected_timeout = idle_disconnected_timeout
        self.auth_token: str | None = None
        self.endpoint_desc: str = str(config.SOCKET_PATH)
        self._stop_event = threading.Event()
        self._server: Any = None
        self._lock_fh: Any = None

    def touch(self) -> None:
        self.last_activity = time.monotonic()

    def request_stop(self) -> None:
        if self._stop_event.is_set():
            return
        self._stop_event.set()
        server = self._server
        if server is not None:
            threading.Thread(target=server.shutdown, daemon=True).start()

    def dispatch(self, method: str, params: dict[str, Any]) -> Any:
        if method == "ping":
            return {"pong": True, "pid": os.getpid(), "version": __version__}
        if method == "status":
            data = self.backend.status()
            data["daemon"] = {
                "pid": os.getpid(),
                "version": __version__,
                "socket": self.endpoint_desc,
                "log_file": str(config.LOG_FILE),
                "started_at": self.started_at,
            }
            return data
        if method == "connect":
            return self.backend.connect(
                reset_token=bool(params.get("reset_token", False)),
                timeout=float(params.get("timeout", config.CONNECT_TIMEOUT_SEC)),
            )
        if method == "disconnect":
            return self.backend.disconnect()
        if method == "stop":
            threading.Timer(0.05, self.request_stop).start()
            return {"stopping": True, "pid": os.getpid()}
        if method == "capture":
            image_bytes, mime_type, mapping = self.backend.capture(
                monitor=int(params.get("monitor", 0)),
                fmt=str(params.get("format", "jpeg")),
                quality=int(params.get("quality", 82)),
                max_width=int(params.get("max_width", 1440)),
                region=params.get("region"),
                grid=bool(params.get("grid", False)),
                grid_step=int(params.get("grid_step", 0)),
                grid_space=str(params.get("grid_space", "image")),
                fresh=bool(params.get("fresh", True)),
                wait_ms=int(params.get("wait_ms", 350)),
            )
            return {
                "image_b64": base64.b64encode(image_bytes).decode("ascii"),
                "mime_type": mime_type,
                "size_bytes": len(image_bytes),
                "mapping": mapping.to_dict(),
            }
        if method == "move":
            return self.backend.move(
                x=params.get("x"),
                y=params.get("y"),
                dx=params.get("dx"),
                dy=params.get("dy"),
                monitor=int(params.get("monitor", 0)),
                smooth=bool(params.get("smooth", False)),
                duration_ms=int(params.get("duration_ms", 200)),
                steps=int(params.get("steps", 12)),
            )
        if method == "button":
            return self.backend.button(
                button=str(params.get("button", "left")),
                action=str(params.get("action", "down")),
            )
        if method == "click":
            return self.backend.click(
                x=params.get("x"),
                y=params.get("y"),
                monitor=int(params.get("monitor", 0)),
                button=str(params.get("button", "left")),
                clicks=int(params.get("clicks", 1)),
                hold_ms=int(params.get("hold_ms", 25)),
                interval_ms=int(params.get("interval_ms", 60)),
            )
        if method == "drag":
            return self.backend.drag(
                start_x=float(params["start_x"]),
                start_y=float(params["start_y"]),
                end_x=float(params["end_x"]),
                end_y=float(params["end_y"]),
                monitor=int(params.get("monitor", 0)),
                button=str(params.get("button", "left")),
                duration_ms=int(params.get("duration_ms", 300)),
                steps=int(params.get("steps", 18)),
            )
        if method == "scroll":
            return self.backend.scroll(
                dy=float(params.get("dy", 0.0)),
                dx=float(params.get("dx", 0.0)),
                x=params.get("x"),
                y=params.get("y"),
                monitor=int(params.get("monitor", 0)),
                smooth=bool(params.get("smooth", False)),
            )
        if method == "key_combo":
            return self.backend.key_combo(
                combo=str(params["combo"]),
                action=str(params.get("action", "tap")),
                hold_ms=int(params.get("hold_ms", 20)),
            )
        if method == "type_text":
            return self.backend.type_text(
                text=str(params["text"]),
                method=str(params.get("method", "auto")),
                paste_shortcut=str(params.get("paste_shortcut", "ctrl+v")),
                restore_clipboard=bool(params.get("restore_clipboard", True)),
                press_enter=bool(params.get("press_enter", False)),
                delay_ms=int(params.get("delay_ms", 8)),
            )
        if method == "clipboard_get":
            return self.backend.clipboard_get()
        if method == "clipboard_set":
            return self.backend.clipboard_set(text=str(params["text"]))
        raise ValueError(f"Unknown daemon method: {method!r}")

    def _acquire_lock(self) -> bool:
        config.ensure_private_dir(config.RUNTIME_DIR)
        fh = open(config.LOCK_PATH, "a+", encoding="utf-8")
        if not _try_lock_file(fh):
            fh.close()
            return False
        self._lock_fh = fh
        return True

    def _idle_watchdog(self) -> None:
        if self.idle_disconnected_timeout <= 0:
            return
        while not self._stop_event.wait(timeout=15.0):
            st = self.backend.status()
            if not st["connected"] and not st["connecting"]:
                if time.monotonic() - self.last_activity > self.idle_disconnected_timeout:
                    log.info("Idle while disconnected; exiting daemon")
                    self.request_stop()
                    return

    def run(self) -> int:
        _configure_logging()
        if not self._acquire_lock():
            log.info("Another agy-cursor daemon instance is already running")
            return 0

        try:
            config.PID_PATH.write_text(f"{os.getpid()}\n", encoding="utf-8")
            if not config.IS_WINDOWS:
                os.chmod(config.PID_PATH, 0o600)
        except OSError:
            pass

        signal.signal(signal.SIGTERM, lambda _s, _f: self.request_stop())
        signal.signal(signal.SIGINT, lambda _s, _f: self.request_stop())

        try:
            if not config.IS_WINDOWS and _ThreadingUnixServer is not None:
                try:
                    if config.SOCKET_PATH.exists():
                        config.SOCKET_PATH.unlink()
                except OSError:
                    pass
                self._server = _ThreadingUnixServer(
                    str(config.SOCKET_PATH), _RequestHandler, self
                )
                os.chmod(config.SOCKET_PATH, 0o600)
                self.endpoint_desc = str(config.SOCKET_PATH)
            else:
                self.auth_token = secrets.token_hex(32)
                self._server = _ThreadingLoopbackServer(
                    ("127.0.0.1", 0), _RequestHandler, self
                )
                host, port = self._server.server_address[:2]
                config.atomic_write_json(
                    config.ENDPOINT_FILE,
                    {
                        "transport": "tcp",
                        "host": host,
                        "port": int(port),
                        "token": self.auth_token,
                        "pid": os.getpid(),
                    },
                )
                self.endpoint_desc = f"tcp://{host}:{port}"

            log.info(
                "agy-cursor daemon v%s listening on %s (backend=%s, pid=%d)",
                __version__,
                self.endpoint_desc,
                getattr(self.backend, "name", "unknown"),
                os.getpid(),
            )
            threading.Thread(target=self._idle_watchdog, daemon=True).start()
            self._server.serve_forever(poll_interval=0.25)
        except OSError as exc:
            log.exception("Daemon server failed: %s", exc)
            return 1
        finally:
            log.info("Shutting down agy-cursor daemon")
            self.backend.shutdown()
            if self._server is not None:
                try:
                    self._server.server_close()
                except Exception:
                    pass
            for p in (config.SOCKET_PATH, config.ENDPOINT_FILE, config.PID_PATH):
                try:
                    p.unlink()
                except OSError:
                    pass
            if self._lock_fh is not None:
                _unlock_file(self._lock_fh)
                try:
                    self._lock_fh.close()
                except OSError:
                    pass
        return 0


def main(backend_name: str | None = None) -> int:
    return CursorDaemon(backend_name=backend_name).run()


if __name__ == "__main__":
    raise SystemExit(main())
