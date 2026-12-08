"""Krita side of krita-mcp: a Unix-socket listener driven by Krita's Qt event loop.

Protocol: one JSON object per line.
  request  {"id": <any>, "op": "<name>", "args": {...}}
  reply    {"id": <same>, "ok": true,  "result": {...}}
           {"id": <same>, "ok": false, "error": "<one plain sentence>"}

Everything runs on Krita's GUI thread (QLocalServer signals, no threads), one
request at a time: requests that arrive while one is running (for example
during a nested event loop) are queued and served afterwards.

The socket is $KRITA_MCP_SOCKET or $XDG_RUNTIME_DIR/krita-mcp.sock, mode 0600.
If it cannot be created the plugin logs one line to stderr and Krita carries on.
"""

from __future__ import annotations

import json
import os
import socket
import sys
import time
import traceback

from krita import Extension, Krita
from PyQt6.QtCore import QTimer
from PyQt6.QtNetwork import QLocalServer, QLocalSocket

from . import ops
from .rules import MAX_REQUEST_BYTES, PROTOCOL_VERSION, RuleError

PLUGIN_VERSION = "1.0.0"


def log(message: str) -> None:
    try:
        print(f"agent_bridge: {message}", file=sys.stderr, flush=True)
    except Exception:  # noqa: BLE001 - logging must never break Krita
        pass


def socket_path() -> str:
    override = os.environ.get("KRITA_MCP_SOCKET")
    if override:
        return override
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return os.path.join(runtime, "krita-mcp.sock")


def _socket_is_live(path: str) -> bool:
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    probe.settimeout(0.5)
    try:
        probe.connect(path)
        return True
    except OSError:
        return False
    finally:
        probe.close()


class Bridge:
    def __init__(self) -> None:
        self.path = socket_path()
        self.server: QLocalServer | None = None
        self.buffers: dict[QLocalSocket, bytearray] = {}
        self.queue: list[tuple[QLocalSocket, bytes]] = []
        self.busy = False

    # ---------------------------------------------------------------- lifecycle
    def start(self) -> bool:
        path = self.path
        try:
            parent = os.path.dirname(path) or "."
            if not os.path.isdir(parent):
                log(f"socket folder {parent} does not exist; bridge disabled")
                return False
            if os.path.lexists(path):
                if _socket_is_live(path):
                    log(f"another process already serves {path}; bridge disabled in this Krita")
                    return False
                os.unlink(path)  # stale socket from a crashed Krita
            server = QLocalServer()
            # UserAccessOption: Qt binds inside a private temporary folder, sets the socket to the
            # owner only and then moves it into place, so it is never reachable by others.
            server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
            if not server.listen(path):
                log(f"cannot listen on {path}: {server.errorString()}; bridge disabled")
                return False
            os.chmod(path, 0o600)
            server.newConnection.connect(self._on_new_connection)
            self.server = server
            log(f"listening on {path} (plugin {PLUGIN_VERSION}, script {'on' if ops.script_enabled() else 'off'})")
            return True
        except Exception as err:  # noqa: BLE001 - never break Krita start-up
            log(f"could not start ({err}); bridge disabled")
            return False

    def stop(self) -> None:
        if self.server is not None:
            try:
                self.server.close()
            except Exception:  # noqa: BLE001
                pass
            self.server = None

    # ---------------------------------------------------------------- sockets
    def _on_new_connection(self) -> None:
        while self.server is not None and self.server.hasPendingConnections():
            conn = self.server.nextPendingConnection()
            if conn is None:
                break
            self.buffers[conn] = bytearray()
            conn.readyRead.connect(lambda c=conn: self._on_ready_read(c))
            conn.disconnected.connect(lambda c=conn: self._on_disconnected(c))

    def _on_disconnected(self, conn: QLocalSocket) -> None:
        self.buffers.pop(conn, None)
        self.queue = [(c, line) for c, line in self.queue if c is not conn]
        conn.deleteLater()

    def _on_ready_read(self, conn: QLocalSocket) -> None:
        buf = self.buffers.get(conn)
        if buf is None:
            return
        buf.extend(bytes(conn.readAll()))
        while True:
            nl = buf.find(b"\n")
            if nl < 0:
                break
            line = bytes(buf[:nl])
            del buf[: nl + 1]
            if line.strip():
                self.queue.append((conn, line))
        if len(buf) > MAX_REQUEST_BYTES:
            self._send(conn, {"id": None, "ok": False,
                              "error": f"request is larger than {MAX_REQUEST_BYTES} bytes; connection closed."})
            buf.clear()
            conn.disconnectFromServer()
        if self.queue and not self.busy:
            QTimer.singleShot(0, self._pump)

    def _pump(self) -> None:
        if self.busy:
            return
        while self.queue:
            conn, line = self.queue.pop(0)
            if conn not in self.buffers:
                continue
            self.busy = True
            try:
                reply = self._handle_line(line)
            finally:
                self.busy = False
            if conn in self.buffers:
                self._send(conn, reply)

    def _send(self, conn: QLocalSocket, reply: dict) -> None:
        try:
            data = (json.dumps(reply, separators=(",", ":")) + "\n").encode()
            conn.write(data)
            conn.flush()
        except Exception as err:  # noqa: BLE001
            log(f"could not send a reply: {err}")

    # ---------------------------------------------------------------- dispatch
    def _handle_line(self, line: bytes) -> dict:
        try:
            request = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as err:
            return {"id": None, "ok": False, "error": f"request is not valid JSON ({err})."}
        if not isinstance(request, dict):
            return {"id": None, "ok": False, "error": "request must be a JSON object."}
        rid = request.get("id")
        op = request.get("op")
        args = request.get("args") or {}
        if not isinstance(args, dict):
            return {"id": rid, "ok": False, "error": "args must be a JSON object."}
        if op == "ping":
            return {"id": rid, "ok": True, "result": {
                "protocol": PROTOCOL_VERSION, "plugin": PLUGIN_VERSION, "pid": os.getpid(),
                "krita": Krita.instance().version(), "script_enabled": ops.script_enabled(),
                "socket": self.path}}
        handler = ops.OPS.get(op) if isinstance(op, str) else None
        if handler is None:
            return {"id": rid, "ok": False, "error": f"unknown operation {op!r}."}
        started = time.monotonic()
        try:
            result = handler(args)
        except RuleError as err:
            return {"id": rid, "ok": False, "error": str(err)}
        except Exception as err:  # noqa: BLE001 - report, never crash Krita
            log(f"{op} failed: {err!r}\n{traceback.format_exc(limit=4)}")
            return {"id": rid, "ok": False, "error": f"{op} failed inside Krita: {err}"}
        elapsed = time.monotonic() - started
        if elapsed > 2.0:
            log(f"{op} took {elapsed:.1f}s")
        return {"id": rid, "ok": True, "result": result}


class AgentBridgeExtension(Extension):
    def __init__(self, parent):
        super().__init__(parent)
        self.bridge = Bridge()

    def setup(self):
        if self.bridge.start():
            try:
                Krita.instance().notifier().applicationClosing.connect(self.bridge.stop)
            except Exception:  # noqa: BLE001
                pass

    def createActions(self, window):
        pass
