"""End-to-end test: MCP server -> socket -> agent_bridge plugin inside a real, private, invisible Krita.

The Krita under test runs in a bubblewrap sandbox with its own profile, /tmp, runtime dir and X server
(see private_krita.py); it can never reach the user's Krita or desktop. Skips with a reason when Krita
cannot be started that way.

Krita 6.x headless behavior & overrides:
  * Some Krita 6.x builds (for example 6.0.5) may stall inside the isolated bwrap + Xvfb + dummy D-Bus
    namespace without loading Python plugins or opening the bridge socket, causing these tests to skip
    once the startup timeout expires.
  * Override the startup timeout (default 150s) with KRITA_MCP_TEST_TIMEOUT=<seconds> (e.g. 30).
  * Skip explicitly with KRITA_MCP_SKIP_INTEGRATION=1.
  * Try offscreen Qt platform instead of Xvfb with KRITA_MCP_TEST_DISPLAY=offscreen.
  * To verify against your already-running Krita instance instead of the headless sandbox, launch Krita
    with the Agent Bridge plugin enabled and run: ./krita-mcp --check (optionally setting KRITA_MCP_SOCKET).
"""

from __future__ import annotations

import base64
import importlib.util
import json
import os
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from pngread import read_png  # noqa: E402
from private_krita import KritaUnavailable, PrivateKrita  # noqa: E402

_spec = importlib.util.spec_from_file_location("krita_mcp_it", HERE.parent / "krita_mcp.py")
kmcp = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(kmcp)


def near(rgba, expected, tol=8):
    return all(abs(a - b) <= tol for a, b in zip(rgba, expected))


class KritaIntegration(unittest.TestCase):
    krita: PrivateKrita | None = None

    @classmethod
    def setUpClass(cls):
        if os.environ.get("KRITA_MCP_SKIP_INTEGRATION") == "1":
            raise unittest.SkipTest("KRITA_MCP_SKIP_INTEGRATION=1")
        cls.krita = PrivateKrita(allow_script=False)
        try:
            cls.info = cls.krita.start()
        except KritaUnavailable as err:
            cls.krita.stop()
            raise unittest.SkipTest(f"private headless Krita could not start: {err}")
        cls._old_sock = os.environ.get("KRITA_MCP_SOCKET")
        os.environ["KRITA_MCP_SOCKET"] = cls.krita.sock_path
        cls.out = cls.krita.root / "out"

    @classmethod
    def tearDownClass(cls):
        if cls.krita is not None:
            cls.krita.stop()
        if getattr(cls, "_old_sock", None) is None:
            os.environ.pop("KRITA_MCP_SOCKET", None)
        else:
            os.environ["KRITA_MCP_SOCKET"] = cls._old_sock

    # helpers -------------------------------------------------------------------------------
    def call(self, name, args=None, ok=True):
        result = kmcp.handle_call(name, args or {})
        text = "\n".join(c.get("text", "") for c in result["content"] if c["type"] == "text")
        if ok:
            self.assertFalse(result["isError"], f"{name} failed: {text}")
        else:
            self.assertTrue(result["isError"], f"{name} should have failed: {text}")
        return result, text

    def json_of(self, text):
        try:
            return json.loads(text)  # results without a summary line are plain JSON
        except json.JSONDecodeError:
            return json.loads(text.split("\n", 1)[1])

    def view(self, **args):
        result, _ = self.call("krita_view", args)
        image = next(c for c in result["content"] if c["type"] == "image")
        return read_png(base64.b64decode(image["data"]))

    def pixel(self, x, y, layer=None):
        args = {"x": x, "y": y}
        if layer:
            args["layer"] = layer
        _, text = self.call("krita_pixel_info", args)
        return self.json_of(text)["rgba"]

    def layer_names(self):
        _, text = self.call("krita_layers")
        return [n["name"] for n in self.json_of(text)["layers"]]

    def dark_pixels(self, box):
        w, h, rows = self.view()
        x0, y0, bw, bh = box
        return sum(1 for y in range(y0, min(h, y0 + bh)) for x in range(x0, min(w, x0 + bw))
                   if sum(rows[y][x][:3]) < 300)

    # the scenario ------------------------------------------------------------------------------
    def test_full_scenario(self):
        # isolation: the Krita we talk to is the one we started, with our private profile
        environ = Path(f"/proc/{self.krita.krita_pid}/environ").read_bytes().split(b"\0")
        self.assertIn(f"XDG_CONFIG_HOME={self.krita.root}/config".encode(), environ)
        self.assertIn(b"QT_QPA_PLATFORM=xcb", environ)
        self.assertFalse(any(e.startswith(b"WAYLAND_DISPLAY=") for e in environ))

        _, text = self.call("krita_status")
        self.assertEqual(self.json_of(text)["documents"], [])

        self.call("krita_document_new", {"width": 320, "height": 240, "name": "IT", "background": "#ffffff"})
        self.call("krita_layer_add", {"type": "paint", "name": "Ink"})

        # shapes, then real pixels read back from the composited canvas
        self.call("krita_draw_shapes", {"shapes": [
            {"type": "rect", "x": 20, "y": 20, "width": 100, "height": 60, "fill": "#ff0000"},
            {"type": "ellipse", "cx": 220, "cy": 60, "r": 30, "fill": "#00c000", "stroke": "#000000",
             "stroke_width": 3},
            {"type": "line", "x1": 10, "y1": 230, "x2": 310, "y2": 230, "stroke": "#0000ff", "stroke_width": 4},
            {"type": "path", "d": "M 150 100 L 190 100 L 170 140 Z", "fill": "#ff00ff"},
        ]})
        w, h, rows = self.view()
        self.assertEqual((w, h), (320, 240))
        self.assertTrue(near(rows[50][70], (255, 0, 0, 255)), rows[50][70])
        self.assertTrue(near(rows[60][220], (0, 192, 0, 255)), rows[60][220])
        self.assertTrue(near(rows[230][160], (0, 0, 255, 255)), rows[230][160])
        self.assertTrue(near(rows[110][170], (255, 0, 255, 255)), rows[110][170])
        self.assertTrue(near(rows[5][5], (255, 255, 255, 255)), rows[5][5])
        self.assertEqual(self.pixel(70, 50), [255, 0, 0, 255])
        self.assertEqual(self.pixel(5, 5, layer="Ink"), [0, 0, 0, 0])
        w2, h2, _ = self.view(max_size=160)
        self.assertEqual((w2, h2), (160, 120))

        # text: dark pixels appear in the text box, undo removes them, redo brings them back
        box = (20, 150, 200, 60)
        self.assertEqual(self.dark_pixels(box), 0)
        _, text = self.call("krita_draw_text", {"text": "HELLO", "x": 20, "y": 150, "size": 40,
                                                "color": "#000000", "bold": True})
        with_text = self.dark_pixels(box)
        self.assertGreater(with_text, 200, text)
        self.call("krita_undo")
        self.assertEqual(self.dark_pixels(box), 0)
        self.call("krita_redo")
        self.assertEqual(self.dark_pixels(box), with_text)

        # layers: add on top, reorder, undo the reorder
        self.call("krita_layer_add", {"type": "paint", "name": "Top", "position": "top"})
        self.assertEqual(self.layer_names(), ["Top", "Ink", "Background"])
        self.call("krita_layer_move", {"layer": "Top", "below": "Ink"})
        self.assertEqual(self.layer_names(), ["Ink", "Top", "Background"])
        self.call("krita_undo")
        self.assertEqual(self.layer_names(), ["Top", "Ink", "Background"])
        self.call("krita_layer_move", {"layer": "Top", "position": "bottom"})
        self.assertEqual(self.layer_names(), ["Ink", "Background", "Top"])
        self.call("krita_undo")
        self.assertEqual(self.layer_names(), ["Top", "Ink", "Background"])
        self.call("krita_layer_add", {"type": "group", "name": "Group", "below": "Background"})
        self.assertEqual(self.layer_names(), ["Top", "Ink", "Background", "Group"])
        self.call("krita_layer_remove", {"layer": "Group"})
        self.assertEqual(self.layer_names(), ["Top", "Ink", "Background"])

        # layer properties, with undo
        self.call("krita_layer_set", {"layer": "Ink", "opacity": 50})
        r, g, b, _ = self.pixel(70, 50)
        self.assertTrue(near((r, g, b), (255, 128, 128), 3), (r, g, b))
        self.call("krita_layer_set", {"layer": "Ink", "blend_mode": "no-such-mode"}, ok=False)
        self.call("krita_undo")
        self.assertEqual(self.pixel(70, 50), [255, 0, 0, 255])

        # a filter from Krita, undone through Krita's own history
        _, text = self.call("krita_filters")
        self.assertIn("gaussian blur", text)
        _, text = self.call("krita_filters", {"name": "gaussian blur"})
        self.assertIn("horizRadius", text)
        self.call("krita_filter", {"name": "invert", "layer": "Ink", "rect": [0, 0, 160, 100]})
        self.assertEqual(self.pixel(70, 50, layer="Ink"), [0, 255, 255, 255])
        self.call("krita_undo")
        self.assertEqual(self.pixel(70, 50, layer="Ink"), [255, 0, 0, 255])
        self.call("krita_filter", {"name": "gaussian blur", "layer": "Ink",
                                   "properties": {"horizRadius": 6, "vertRadius": 6}})
        edge = self.pixel(20, 50, layer="Ink")
        self.assertTrue(0 < edge[3] < 255, edge)  # the hard edge got soft
        self.call("krita_undo")
        self.call("krita_filter", {"name": "blur", "properties": {"nonsense": 1}}, ok=False)

        # selection pushes a Krita undo step of its own; undo must take it, not the layer before it
        self.call("krita_selection", {"mode": "rect", "x": 10, "y": 10, "width": 50, "height": 40})
        _, text = self.call("krita_status")
        self.assertEqual(self.json_of(text)["selection"], [10, 10, 50, 40])
        self.call("krita_undo")
        _, text = self.call("krita_status")
        self.assertIsNone(self.json_of(text)["selection"])
        self.assertEqual(self.layer_names(), ["Top", "Ink", "Background"])

        # Krita actions from the allow-list, and refusal of the rest
        self.call("krita_action", {"name": "zoom_to_fit"})
        self.call("krita_action", {"name": "file_quit"}, ok=False)
        self.call("krita_layer_select", {"layer": "Top"})
        self.call("krita_action", {"name": "merge_layer"})
        self.assertEqual(self.layer_names(), ["Ink", "Background"])
        self.call("krita_undo")
        self.assertEqual(self.layer_names(), ["Top", "Ink", "Background"])

        # fill, erase
        self.call("krita_fill", {"layer": "Top", "rect": [0, 200, 320, 20], "gradient": {
            "from": [0, 0], "to": [320, 0], "stops": [[0, "#000000"], [1, "#ffffff"]]}})
        left, right = self.pixel(1, 210, layer="Top"), self.pixel(318, 210, layer="Top")
        self.assertLess(left[0], 20)
        self.assertGreater(right[0], 235)
        self.call("krita_erase_rect", {"layer": "Ink", "rect": [20, 20, 30, 30]})
        self.assertEqual(self.pixel(25, 25, layer="Ink"), [0, 0, 0, 0])
        self.assertEqual(self.pixel(25, 25), [255, 255, 255, 255])

        # export a PNG and check the real file
        target = self.out / "it.png"
        _, text = self.call("krita_document_export", {"path": str(target)})
        self.assertTrue(target.is_file())
        fw, fh, frows = read_png(target.read_bytes())
        self.assertEqual((fw, fh), (320, 240))
        self.assertTrue(near(frows[50][70], (255, 0, 0, 255)), frows[50][70])
        _, text = self.call("krita_document_export", {"path": str(target)}, ok=False)
        self.assertIn("already exists", text)
        self.call("krita_document_export", {"path": str(target), "overwrite": True})
        _, text = self.call("krita_document_export", {"path": "/etc/krita-mcp-test.png"}, ok=False)
        self.assertIn("outside", text)
        raw = self.krita.call_raw("document_export", {"path": "/etc/krita-mcp-test.png"})
        self.assertFalse(raw["ok"])  # the plugin enforces the rule itself, not only the MCP server
        self.assertIn("outside", raw["error"])

        # paste the exported file back in, small, onto a new layer
        self.call("krita_layer_add", {"type": "paint", "name": "Pasted", "position": "top"})
        self.call("krita_paste_image", {"path": str(target), "x": 200, "y": 150, "scale": 0.25})
        self.assertTrue(near(self.pixel(200 + 70 // 4, 150 + 50 // 4, layer="Pasted"), (255, 0, 0, 255), 20))

        # saving needs an existing file; .kra export then save works
        self.call("krita_document_save", ok=False)
        kra = self.out / "it.kra"
        self.call("krita_document_export", {"path": str(kra)})
        self.assertTrue(kra.is_file() and kra.read_bytes()[:2] == b"PK")
        self.call("krita_document_open", {"path": str(kra)})
        _, text = self.call("krita_status")
        status = self.json_of(text)
        self.assertEqual(len(status["documents"]), 2)
        self.assertEqual(status["documents"][status["active_document"]]["path"], str(kra))
        self.call("krita_document_save")
        self.call("krita_document_select", {"index": 0})

        # the script switch is off in this Krita
        _, text = self.call("krita_run_script", {"code": "result = 1"}, ok=False)
        self.assertIn("KRITA_MCP_ALLOW_SCRIPT=1", text)

        # the bridge never quits Krita: it is still alive after everything above
        self.assertTrue(Path(f"/proc/{self.krita.krita_pid}").exists())


class KritaWithoutSocket(unittest.TestCase):
    """The plugin must not break Krita when its socket cannot be created: one log line, Krita carries on."""

    def test_krita_survives_an_unusable_socket_path(self):
        if os.environ.get("KRITA_MCP_SKIP_INTEGRATION") == "1":
            self.skipTest("KRITA_MCP_SKIP_INTEGRATION=1")
        krita = PrivateKrita(broken_socket=True)
        try:
            try:
                krita.start()
            except KritaUnavailable as err:
                self.skipTest(f"private headless Krita could not start: {err}")
            import time
            time.sleep(3)
            self.assertIsNotNone(krita.krita_pid)
            self.assertTrue(Path(f"/proc/{krita.krita_pid}").exists(), krita.tail_log())
            lines = [line for line in krita.tail_log(100_000).splitlines() if line.startswith("agent_bridge:")]
            self.assertEqual(len(lines), 1, lines)
            self.assertIn("bridge disabled", lines[0])
            self.assertFalse(os.path.exists(krita.sock_path))
        finally:
            krita.stop()


if __name__ == "__main__":
    unittest.main()
