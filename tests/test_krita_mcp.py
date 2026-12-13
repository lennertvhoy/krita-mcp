"""Unit tests of the krita MCP stdio server against a fake bridge socket (no Krita needed)."""

from __future__ import annotations

import base64
import importlib.util
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


kmcp = _load("krita_mcp_under_test", ROOT / "krita_mcp.py")
rules = kmcp.rules

PNG_1x1 = base64.b64encode(bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
    "1f15c4890000000d49444154789c63f8cfc0f01f0005000201a5e3a7c80000000049454e44ae426082")).decode()


class FakeBridge:
    """AF_UNIX server speaking the bridge protocol; `responder(op, args)` returns the reply dict."""

    def __init__(self, path: str, responder):
        self.path = path
        self.responder = responder
        self.requests: list[dict] = []
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.bind(path)
        self.sock.listen(8)
        self.sock.settimeout(0.2)
        self.stop_flag = False
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        while not self.stop_flag:
            try:
                conn, _ = self.sock.accept()
            except (socket.timeout, OSError):
                continue
            with conn:
                buf = b""
                while b"\n" not in buf:
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    buf += chunk
                if not buf:
                    continue
                req = json.loads(buf.split(b"\n")[0])
                self.requests.append(req)
                reply = self.responder(req["op"], req["args"])
                if reply is None:  # simulate a hung Krita
                    threading.Event().wait(2)
                    continue
                reply = dict(reply, id=req["id"])
                conn.sendall((json.dumps(reply) + "\n").encode())

    def close(self):
        self.stop_flag = True
        self.thread.join(timeout=2)
        self.sock.close()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="kmcp-ut-", dir="/tmp")
        self.sock_path = os.path.join(self.tmp, "b.sock")
        self._old_env = os.environ.get("KRITA_MCP_SOCKET")
        os.environ["KRITA_MCP_SOCKET"] = self.sock_path
        self.fake = None

    def tearDown(self):
        if self.fake:
            self.fake.close()
        if self._old_env is None:
            os.environ.pop("KRITA_MCP_SOCKET", None)
        else:
            os.environ["KRITA_MCP_SOCKET"] = self._old_env
        subprocess.run(["rm", "-rf", self.tmp], check=False)

    def serve(self, responder):
        self.fake = FakeBridge(self.sock_path, responder)
        return self.fake

    def call(self, name, args=None):
        return kmcp.handle_call(name, args or {})

    def text(self, result):
        return "\n".join(c["text"] for c in result["content"] if c["type"] == "text")


class ProtocolTests(Base):
    def test_initialize_and_tool_list_are_well_formed(self):
        init = kmcp.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                            "params": {"protocolVersion": "2025-03-26"}})
        self.assertEqual(init["result"]["protocolVersion"], "2025-03-26")
        self.assertEqual(init["result"]["serverInfo"]["name"], "krita")
        tools = kmcp.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})["result"]["tools"]
        names = [t["name"] for t in tools]
        self.assertEqual(len(names), len(set(names)))
        for expected in ("krita_status", "krita_document_new", "krita_document_open", "krita_document_save",
                         "krita_document_export", "krita_view", "krita_pixel_info", "krita_layers",
                         "krita_layer_add", "krita_layer_remove", "krita_layer_set", "krita_layer_move",
                         "krita_layer_select", "krita_draw_shapes", "krita_draw_text", "krita_fill",
                         "krita_paste_image", "krita_erase_rect", "krita_filter", "krita_filters", "krita_undo",
                         "krita_redo", "krita_selection", "krita_action", "krita_run_script"):
            self.assertIn(expected, names)
        for t in tools:
            self.assertTrue(t["name"].startswith("krita_"))
            self.assertGreater(len(t["description"]), 30, t["name"])
            schema = t["inputSchema"]
            self.assertEqual(schema["type"], "object")
            self.assertFalse(schema["additionalProperties"])
            for req in schema["required"]:
                self.assertIn(req, schema["properties"], f"{t['name']} requires unknown {req}")
            self.assertNotIn("op", t)
            self.assertNotIn("check", t)

    def test_action_enum_is_the_allow_list_and_has_nothing_dangerous(self):
        tools = {t["name"]: t for t in kmcp.TOOLS}
        enum = tools["krita_action"]["inputSchema"]["properties"]["name"]["enum"]
        self.assertEqual(set(enum), set(rules.ACTIONS))
        for bad in ("file_quit", "file_close", "file_close_all", "file_save", "file_save_as", "file_open",
                    "file_new", "python_scripter", "options_configure", "imagesize", "remove_layer"):
            self.assertNotIn(bad, enum)

    def test_serve_loop_parse_error_notification_and_stdout_only_protocol(self):
        stdin = io.StringIO("not json\n"
                            '{"jsonrpc":"2.0","method":"notifications/initialized"}\n'
                            '{"jsonrpc":"2.0","id":7,"method":"ping"}\n'
                            '{"jsonrpc":"2.0","id":8,"method":"nope"}\n')
        stdout = io.StringIO()
        kmcp.serve(stdin, stdout)
        lines = [json.loads(line) for line in stdout.getvalue().splitlines()]
        self.assertEqual(len(lines), 3)
        self.assertEqual(lines[0]["error"]["code"], -32700)
        self.assertEqual(lines[1], {"jsonrpc": "2.0", "id": 7, "result": {}})
        self.assertEqual(lines[2]["error"]["code"], -32601)

    def test_unknown_tool(self):
        result = self.call("krita_nope")
        self.assertTrue(result["isError"])


class StdioSubprocessTests(Base):
    """End-to-end stdio MCP regression test against the actual Python subprocess."""

    def test_stdio_initialize_ping_and_clean_stdout(self):
        requests = [
            {
                "jsonrpc": "2.0",
                "id": 101,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "stdio-regression", "version": "1.0"},
                },
            },
            {
                "jsonrpc": "2.0",
                "method": "notifications/initialized",
            },
            {
                "jsonrpc": "2.0",
                "id": "ping-42",
                "method": "ping",
            },
            {
                "jsonrpc": "2.0",
                "id": 103,
                "method": "tools/list",
            },
        ]
        payload = "".join(json.dumps(req) + "\n" for req in requests)
        env = {**os.environ, "KRITA_MCP_SOCKET": self.sock_path}
        proc = subprocess.Popen(
            [sys.executable, "-B", str(ROOT / "krita_mcp.py")],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        stdout, stderr = proc.communicate(payload, timeout=10)
        self.assertEqual(proc.returncode, 0, f"server exited with {proc.returncode}: {stderr}")

        # Startup diagnostics belong strictly on stderr, never on stdout.
        banner = f"{kmcp.SERVER_NAME} mcp v{kmcp.SERVER_VERSION} ready"
        self.assertIn(banner, stderr)
        self.assertIn(self.sock_path, stderr)
        self.assertNotIn(banner, stdout)
        self.assertNotIn(self.sock_path, stdout)

        raw_lines = stdout.splitlines()
        self.assertEqual(len(raw_lines), 3, f"unexpected stdout lines: {raw_lines!r}")

        responses = []
        for idx, line in enumerate(raw_lines):
            try:
                msg = json.loads(line)
            except json.JSONDecodeError as exc:
                self.fail(f"non-JSON diagnostic contamination on stdout line {idx}: {line!r} ({exc})")
            self.assertIsInstance(msg, dict)
            self.assertEqual(msg.get("jsonrpc"), "2.0")
            responses.append(msg)

        # Verify exact JSON-RPC ID matching and payload structure.
        self.assertEqual([r["id"] for r in responses], [101, "ping-42", 103])

        init_res = responses[0]["result"]
        self.assertEqual(init_res["protocolVersion"], "2025-06-18")
        self.assertEqual(init_res["serverInfo"]["name"], "krita")
        self.assertIn("tools", init_res["capabilities"])

        self.assertEqual(responses[1]["result"], {})

        tool_names = [t["name"] for t in responses[2]["result"]["tools"]]
        self.assertIn("krita_status", tool_names)


class AbsentKritaTests(Base):
    def test_every_tool_says_krita_is_not_reachable_without_a_socket(self):
        for t in kmcp.TOOLS:
            if t["check"] is not None:
                continue  # path tools refuse bad paths first; covered below
            result = self.call(t["name"], {})
            self.assertTrue(result["isError"], t["name"])
            msg = self.text(result)
            self.assertIn("Krita is not reachable", msg)
            self.assertIn("never starts it", msg)
            self.assertNotIn("\n", msg)

    def test_path_tool_with_valid_path_also_says_not_reachable(self):
        out = os.path.join(self.tmp, "x.png")
        msg = self.text(self.call("krita_document_export", {"path": out}))
        self.assertIn("Krita is not reachable", msg)

    def test_stale_socket_file_is_reported_as_nothing_answering(self):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.bind(self.sock_path)
        s.close()  # file stays, nobody listens
        msg = self.text(self.call("krita_status"))
        self.assertIn("nothing answers", msg)

    def test_check_cli_exit_code(self):
        proc = subprocess.run([sys.executable, str(ROOT / "krita_mcp.py"), "--check"],
                              capture_output=True, text=True, env={**os.environ, "KRITA_MCP_SOCKET": self.sock_path})
        self.assertEqual(proc.returncode, 1)
        self.assertIn("not reachable", proc.stdout)


class ForwardingTests(Base):
    def test_arguments_and_ops_are_forwarded(self):
        fake = self.serve(lambda op, args: {"ok": True, "result": {"text": f"did {op}"}})
        result = self.call("krita_layer_add", {"type": "group", "name": "G", "position": "top"})
        self.assertFalse(result["isError"])
        self.assertEqual(self.text(result), "did layer_add")
        self.assertEqual(fake.requests[-1]["op"], "layer_add")
        self.assertEqual(fake.requests[-1]["args"], {"type": "group", "name": "G", "position": "top"})

    def test_bridge_error_becomes_tool_error_text(self):
        self.serve(lambda op, args: {"ok": False, "error": "Layer 'x' is locked."})
        result = self.call("krita_draw_shapes", {"shapes": [{"type": "rect", "x": 0, "y": 0, "width": 1,
                                                            "height": 1}]})
        self.assertTrue(result["isError"])
        self.assertEqual(self.text(result), "Layer 'x' is locked.")

    def test_structured_result_is_text_with_json(self):
        self.serve(lambda op, args: {"ok": True, "result": {"text": "2 layers", "layers": [{"name": "a"}],
                                                             "active_layer": "id1"}})
        msg = self.text(self.call("krita_layers"))
        self.assertTrue(msg.startswith("2 layers\n"))
        self.assertEqual(json.loads(msg.split("\n", 1)[1])["layers"][0]["name"], "a")

    def test_view_returns_image_content(self):
        self.serve(lambda op, args: {"ok": True, "result": {"png_base64": PNG_1x1, "width": 1, "height": 1,
                                                             "scale": 1, "text": "document 1 x 1"}})
        result = self.call("krita_view", {"max_size": 64})
        self.assertFalse(result["isError"])
        image = result["content"][0]
        self.assertEqual(image["type"], "image")
        self.assertEqual(image["mimeType"], "image/png")
        self.assertTrue(base64.b64decode(image["data"]).startswith(b"\x89PNG"))
        self.assertEqual(result["content"][1]["text"], "document 1 x 1")

    def test_script_output_rendering(self):
        self.serve(lambda op, args: {"ok": True, "result": {"output": "hi\n", "result": [1, 2], "failed": False}})
        self.assertEqual(self.text(self.call("krita_run_script", {"code": "print('hi')"})), "hi\nresult = [1, 2]")

    def test_hung_krita_times_out_with_a_sentence(self):
        self.serve(lambda op, args: None)
        old = kmcp.DEFAULT_TIMEOUT
        kmcp.DEFAULT_TIMEOUT = 0.5
        try:
            msg = self.text(self.call("krita_status"))
        finally:
            kmcp.DEFAULT_TIMEOUT = old
        self.assertIn("did not answer within", msg)


class PathRuleTests(Base):
    def setUp(self):
        super().setUp()
        self.fake = self.serve(lambda op, args: {"ok": True, "result": {"text": "ok"}})

    def refused(self, name, args, needle):
        result = self.call(name, args)
        self.assertTrue(result["isError"], self.text(result))
        self.assertIn(needle, self.text(result))
        self.assertEqual(self.fake.requests, [], "a refused path must never reach Krita")

    def test_export_outside_home_and_tmp_is_refused(self):
        self.refused("krita_document_export", {"path": "/etc/krita-mcp-test.png"}, "outside the allowed places")

    def test_export_relative_path_is_refused(self):
        self.refused("krita_document_export", {"path": "out.png"}, "must be absolute")

    def test_export_existing_file_needs_overwrite(self):
        target = os.path.join(self.tmp, "exists.png")
        Path(target).write_bytes(b"x")
        self.refused("krita_document_export", {"path": target}, "already exists")
        result = self.call("krita_document_export", {"path": target, "overwrite": True})
        self.assertFalse(result["isError"])
        self.assertEqual(self.fake.requests[-1]["args"]["path"], target)

    def test_export_symlink_escaping_allowed_roots_is_refused(self):
        link = os.path.join(self.tmp, "escape")
        os.symlink("/etc", link)
        self.refused("krita_document_export", {"path": os.path.join(link, "x.png")}, "outside the allowed places")

    def test_export_unknown_extension_and_missing_folder(self):
        self.refused("krita_document_export", {"path": os.path.join(self.tmp, "x.exe")}, "extension")
        self.refused("krita_document_export", {"path": os.path.join(self.tmp, "nope", "x.png")}, "does not exist")

    def test_open_and_paste_need_existing_files(self):
        self.refused("krita_document_open", {"path": os.path.join(self.tmp, "missing.kra")}, "does not exist")
        bad = os.path.join(self.tmp, "a.txt")
        Path(bad).write_text("x")
        self.refused("krita_paste_image", {"path": bad}, "extension")

    def test_home_tilde_is_expanded(self):
        real = rules.check_path("~/x.png", home=os.path.expanduser("~"))
        self.assertEqual(real, os.path.realpath(os.path.expanduser("~/x.png")))


class RuleTests(unittest.TestCase):
    def test_colours(self):
        self.assertEqual(rules.parse_color("#ff8000"), (255, 128, 0, 255))
        self.assertEqual(rules.parse_color("#ff800080"), (255, 128, 0, 128))
        for bad in ("red", "#fff", "#ggg000", None, 5):
            with self.assertRaises(rules.RuleError):
                rules.parse_color(bad)
        self.assertEqual(rules.format_color(1, 2, 3, 4), "#01020304")

    def test_svg_path_absolute_relative_and_shorthands(self):
        cmds = rules.parse_svg_path("M10 10 l 10 0 h5 v5 C 1 2 3 4 5 6 s 1 1 2 2 Q 0 0 1 1 t 2 2 z")
        kinds = [c[0] for c in cmds]
        self.assertEqual(kinds, ["M", "L", "L", "L", "C", "C", "Q", "Q", "Z"])
        self.assertEqual(cmds[1], ("L", 20.0, 10.0))
        self.assertEqual(cmds[2], ("L", 25.0, 10.0))
        self.assertEqual(cmds[3], ("L", 25.0, 15.0))
        # s: first control point mirrors the previous second control point (3,4) around (5,6)
        self.assertEqual(cmds[5][:3], ("C", 7.0, 8.0))
        self.assertEqual(cmds[5][5:], (7.0, 8.0))
        # implicit lineto after moveto
        self.assertEqual(rules.parse_svg_path("M0 0 5 5")[1], ("L", 5.0, 5.0))

    def test_svg_path_refusals(self):
        for bad in ("", "L 1 1", "M 0 0 A 5 5 0 0 1 10 10", "M 0 0 L 1", "M 0 0 # 1"):
            with self.assertRaises(rules.RuleError):
                rules.parse_svg_path(bad)

    def test_numbers(self):
        self.assertEqual(rules.as_int(3.0, "n"), 3)
        for bad in (True, "3", float("nan"), 2.5):
            with self.assertRaises(rules.RuleError):
                rules.as_int(bad, "n")
        with self.assertRaises(rules.RuleError):
            rules.as_number(-1, "n", 0)


class ScriptsTests(unittest.TestCase):
    """install.sh and register.sh: dry runs only, against an empty fake HOME."""

    def run_script(self, *argv):
        with tempfile.TemporaryDirectory(prefix="kmcp-home-") as home:
            env = {**os.environ, "HOME": home}
            proc = subprocess.run([str(ROOT / argv[0]), *argv[1:]], capture_output=True, text=True, env=env,
                                  timeout=120)
            left = sorted(str(p.relative_to(home)) for p in Path(home).rglob("*"))
            return proc, left

    def test_install_dry_run_changes_nothing(self):
        proc, left = self.run_script("install.sh", "--dry-run")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("pykrita", proc.stdout)
        self.assertIn("krita-mcp", proc.stdout)
        self.assertEqual(left, [])

    def test_register_dry_run_changes_nothing_and_reports_each_agent(self):
        proc, left = self.run_script("register.sh", "--dry-run")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        lines = [line for line in proc.stdout.splitlines() if line.strip()]
        for agent in ("claude", "codex", "gemini", "qwen", "copilot", "pi", "omp", "cursor-agent", "kilo", "grok",
                      "crush", "opencode"):
            self.assertTrue(any(line.startswith(agent + ":") for line in lines), f"no line for {agent}")
        self.assertEqual(left, [])


if __name__ == "__main__":
    unittest.main()
