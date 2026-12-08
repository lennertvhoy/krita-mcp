"""Start a private, invisible Krita for tests, fully apart from the user's Krita.

Isolation, layer by layer:
  * bubblewrap mount namespace: a fresh tmpfs over /tmp (hides the user's
    QtSingleApplication socket /tmp/qtsingleapp-Krita*, so this Krita can never
    hand its command line over to the running one) and over /run/user/<uid>
    (hides the user's Wayland socket and D-Bus session bus);
  * --unshare-net: no network at all, abstract sockets of the host unreachable;
  * private HOME, XDG_CONFIG_HOME (own kritarc), XDG_DATA_HOME (own pykrita and
    resources), XDG_CACHE_HOME, XDG_STATE_HOME, XDG_RUNTIME_DIR, TMPDIR;
  * a private Xvfb started inside the namespace (QT_QPA_PLATFORM=xcb, DISPLAY=:77
    of that namespace only): no window on any real screen. Plain
    QT_QPA_PLATFORM=offscreen crashes Krita 6.0.4 at start-up (null clipboard);
  * --unshare-pid: when bwrap goes, everything inside goes with it;
  * a private KRITA_MCP_SOCKET inside the private runtime dir.
Only the Krita process this module started is ever signalled (by its pid,
after checking that it descends from our bubblewrap process).
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import subprocess
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
PYKRITA = HERE.parent / "pykrita"


class KritaUnavailable(RuntimeError):
    pass


def _parents(pid: int) -> list[int]:
    chain = []
    while pid > 1:
        try:
            stat = Path(f"/proc/{pid}/stat").read_text()
        except OSError:
            break
        pid = int(stat.rsplit(")", 1)[1].split()[1])
        chain.append(pid)
    return chain


def _default_start_timeout() -> float:
    raw = os.environ.get("KRITA_MCP_TEST_TIMEOUT", "").strip()
    if raw:
        try:
            value = float(raw)
            if value > 0:
                return value
        except ValueError:
            pass
    return 150.0


class PrivateKrita:
    def __init__(self, allow_script: bool = False, start_timeout: float | None = None, broken_socket: bool = False):
        self.allow_script = allow_script
        self.broken_socket = broken_socket  # point KRITA_MCP_SOCKET into a folder that does not exist
        self.start_timeout = _default_start_timeout() if start_timeout is None else start_timeout
        self.root: Path | None = None
        self.proc: subprocess.Popen | None = None
        self.krita_pid: int | None = None
        self.sock_path: str | None = None
        self.log_path: Path | None = None
        self._seq = 0

    # ------------------------------------------------------------------ setup
    def start(self) -> dict:
        krita = shutil.which("krita")
        bwrap = shutil.which("bwrap")
        if not krita:
            raise KritaUnavailable("krita is not installed")
        if not bwrap:
            raise KritaUnavailable("bubblewrap (bwrap) is missing, so the test Krita cannot be isolated")
        # short path: AF_UNIX socket paths are limited to about 100 bytes
        self.root = Path(tempfile.mkdtemp(prefix="kmcp-", dir="/tmp"))
        root = self.root
        for sub in ("home", "config", "data/krita/pykrita", "cache", "state", "run", "tmp", "out"):
            (root / sub).mkdir(parents=True, exist_ok=True)
        os.chmod(root / "run", 0o700)
        (root / "data/krita/pykrita/agent_bridge").symlink_to(PYKRITA / "agent_bridge")
        (root / "data/krita/pykrita/agent_bridge.desktop").symlink_to(PYKRITA / "agent_bridge.desktop")
        (root / "config/kritarc").write_text("[python]\nenable_agent_bridge=true\n")
        self.sock_path = str(root / ("run/no-such-folder/krita-mcp.sock" if self.broken_socket else "run/krita-mcp.sock"))
        self.log_path = root / "krita.log"

        env = {k: v for k, v in os.environ.items()
               if k not in ("WAYLAND_DISPLAY", "DISPLAY", "DBUS_SESSION_BUS_ADDRESS", "KRITA_MCP_ALLOW_SCRIPT",
                            "QT_QPA_PLATFORM", "QT_QPA_PLATFORMTHEME", "XAUTHORITY", "SESSION_MANAGER")}
        env.update({
            "HOME": str(root / "home"),
            "XDG_CONFIG_HOME": str(root / "config"),
            "XDG_DATA_HOME": str(root / "data"),
            "XDG_CACHE_HOME": str(root / "cache"),
            "XDG_STATE_HOME": str(root / "state"),
            "XDG_RUNTIME_DIR": str(root / "run"),
            "TMPDIR": str(root / "tmp"),
            "KRITA_MCP_SOCKET": self.sock_path,
            "DBUS_SESSION_BUS_ADDRESS": f"unix:path={root}/run/no-bus",
            "KRITA_NO_STYLE_OVERRIDE": "1",
        })
        if self.allow_script:
            env["KRITA_MCP_ALLOW_SCRIPT"] = "1"
        uid = os.getuid()
        mode = os.environ.get("KRITA_MCP_TEST_DISPLAY", "xvfb")
        if mode == "offscreen":
            # Krita 6.0.4 segfaults here at start-up (KisClipboard gets a null QMimeData from the
            # offscreen platform), kept only to re-check on later Krita versions.
            env["QT_QPA_PLATFORM"] = "offscreen"
            inner = [krita, "--nosplash"]
        else:
            xvfb = shutil.which("Xvfb")
            if not xvfb:
                raise KritaUnavailable("Xvfb is missing and Krita 6.0.4 cannot start with QT_QPA_PLATFORM=offscreen")
            env["QT_QPA_PLATFORM"] = "xcb"
            # Xvfb lives inside the namespace: its /tmp/.X11-unix socket is on the private tmpfs and
            # its abstract socket in the private network namespace. Nothing is ever shown on a screen.
            script = ('"$1" :77 -nolisten tcp -screen 0 1600x1000x24 >/dev/null 2>&1 & x=$!; '
                      'i=0; while [ ! -e /tmp/.X11-unix/X77 ] && [ $i -lt 100 ]; do sleep 0.1; i=$((i+1)); done; '
                      'DISPLAY=:77 "$2" --nosplash; status=$?; kill $x 2>/dev/null; exit $status')
            inner = ["/bin/sh", "-c", script, "sh", xvfb, krita]
        argv = [bwrap, "--dev-bind", "/", "/",
                "--tmpfs", "/tmp", "--bind", str(root), str(root),
                "--tmpfs", f"/run/user/{uid}",
                "--unshare-net", "--unshare-ipc", "--unshare-pid", "--die-with-parent",
                *inner]
        self._log = open(self.log_path, "wb")
        self.proc = subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=self._log, stderr=subprocess.STDOUT,
                                     start_new_session=True)
        deadline = time.monotonic() + self.start_timeout
        last_err = "socket never appeared"
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise KritaUnavailable(f"Krita exited during start-up (code {self.proc.returncode}); "
                                       f"log: {self.tail_log()}")
            if self.broken_socket and "agent_bridge:" in self.tail_log(100_000):
                self.krita_pid = self._own_krita_pid(None)
                return {"log": self.tail_log()}
            if os.path.exists(self.sock_path):
                try:
                    info = self.call("ping", timeout=5)
                    self.krita_pid = self._own_krita_pid(int(info["pid"]))
                    if self.krita_pid is None:
                        raise KritaUnavailable("the bridge that answered is not the Krita this test started")
                    return info
                except (OSError, ValueError) as err:
                    last_err = str(err)
            time.sleep(0.5)
        message = (f"Krita did not open its bridge socket within {self.start_timeout:.0f}s "
                   f"({last_err}); log: {self.tail_log()}")
        self.stop()
        raise KritaUnavailable(message)

    def _own_krita_pid(self, ns_pid: int | None) -> int | None:
        """Host pid of the krita process under our bwrap whose namespace pid is ns_pid (None: any)."""
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            try:
                status = (entry / "status").read_text()
            except OSError:
                continue
            fields = dict(line.split(":", 1) for line in status.splitlines() if ":" in line)
            if fields.get("Name", "").strip() != "krita":
                continue
            nspids = fields.get("NSpid", "").split()
            if nspids and (ns_pid is None or int(nspids[-1]) == ns_pid) and self.proc.pid in _parents(pid):
                return pid
        return None

    def tail_log(self, n: int = 1500) -> str:
        try:
            return self.log_path.read_bytes()[-n:].decode(errors="replace")
        except Exception:  # noqa: BLE001
            return "(no log)"

    # ------------------------------------------------------------------ calls
    def call(self, op: str, args: dict | None = None, timeout: float = 60) -> dict:
        reply = self.call_raw(op, args, timeout)
        if not reply.get("ok"):
            raise RuntimeError(reply.get("error"))
        return reply["result"]

    def call_raw(self, op: str, args: dict | None = None, timeout: float = 60) -> dict:
        self._seq += 1
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(timeout)
        try:
            s.connect(self.sock_path)
            s.sendall((json.dumps({"id": self._seq, "op": op, "args": args or {}}) + "\n").encode())
            buf = b""
            while b"\n" not in buf:
                chunk = s.recv(1 << 16)
                if not chunk:
                    raise ValueError("bridge closed the connection")
                buf += chunk
        finally:
            s.close()
        return json.loads(buf.split(b"\n", 1)[0])

    # ------------------------------------------------------------------ teardown
    def stop(self, keep_root: bool = False) -> None:
        pid = self.krita_pid
        if pid and self.proc is not None and self.proc.pid in _parents(pid):
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        if self.proc is not None:
            try:
                self.proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                if pid and self.proc.pid in _parents(pid):
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                try:
                    self.proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    self.proc.kill()  # our own bwrap process (--die-with-parent takes Krita along)
                    self.proc.wait(timeout=10)
        self.proc = None
        if getattr(self, "_log", None) is not None:
            self._log.close()
            self._log = None
        if self.root is not None and not keep_root:
            shutil.rmtree(self.root, ignore_errors=True)
