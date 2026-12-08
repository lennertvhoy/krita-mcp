#!/usr/bin/env python3
"""krita-mcp: MCP stdio server for inspecting and editing documents in Krita.

It forwards MCP tool calls to the `agent_bridge` plugin running inside Krita, over
a private Unix socket ($KRITA_MCP_SOCKET, default $XDG_RUNTIME_DIR/krita-mcp.sock,
mode 0600). No TCP, no network, no telemetry. It never starts Krita: when Krita is
not running or the plugin is not enabled, every tool answers with one sentence
saying so.

Standard library only. MCP stdio transport: newline-delimited JSON-RPC 2.0 on
stdin/stdout; stdout carries protocol traffic only, diagnostics go to stderr.

  krita-mcp            serve MCP on stdio (what agents run)
  krita-mcp --check    ping the bridge once and print Krita's status (for people)
  krita-mcp --help
"""

from __future__ import annotations

import importlib.util
import json
import os
import socket
import sys
from pathlib import Path

SERVER_NAME = "krita"
SERVER_VERSION = "1.0.0"
DEFAULT_PROTOCOL = "2025-06-18"
SUPPORTED_PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")

HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("krita_mcp_rules", HERE / "pykrita" / "agent_bridge" / "rules.py")
rules = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rules)

CONNECT_TIMEOUT = 3.0
DEFAULT_TIMEOUT = 60.0
SLOW_TIMEOUT = 300.0          # filters, open, save, export on big documents
SLOW_OPS = {"filter", "document_open", "document_save", "document_export", "run_script", "view"}
MAX_REPLY_BYTES = 64 << 20


class ToolError(Exception):
    """A tool call that cannot be completed; reported to the client as an error."""


def socket_path() -> str:
    override = os.environ.get("KRITA_MCP_SOCKET")
    if override:
        return override
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return os.path.join(runtime, "krita-mcp.sock")


def not_reachable(path: str, why: str) -> str:
    return (f"Krita is not reachable: {why} at {path}, so Krita is not running or its Agent Bridge plugin "
            "(agent_bridge) is not enabled; start Krita yourself if you want to use it (this server never "
            "starts it).")


_seq = 0


def bridge(op: str, args: dict | None = None, timeout: float | None = None) -> dict:
    """Send one request to the Krita plugin and return its result, or raise ToolError."""
    global _seq
    _seq += 1
    path = socket_path()
    if not os.path.exists(path):
        raise ToolError(not_reachable(path, "there is no bridge socket"))
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(CONNECT_TIMEOUT)
    try:
        try:
            sock.connect(path)
        except (ConnectionRefusedError, FileNotFoundError):
            raise ToolError(not_reachable(path, "nothing answers on the bridge socket")) from None
        except PermissionError:
            raise ToolError(f"The Krita bridge socket {path} belongs to another user; refusing to use it.") from None
        wait = timeout or (SLOW_TIMEOUT if op in SLOW_OPS else DEFAULT_TIMEOUT)
        sock.settimeout(wait)
        request = json.dumps({"id": _seq, "op": op, "args": args or {}}, separators=(",", ":")) + "\n"
        if len(request) > rules.MAX_REQUEST_BYTES:
            raise ToolError(f"the request is larger than {rules.MAX_REQUEST_BYTES} bytes.")
        try:
            sock.sendall(request.encode())
            buf = bytearray()
            while b"\n" not in buf:
                chunk = sock.recv(1 << 16)
                if not chunk:
                    raise ToolError("Krita closed the bridge connection without an answer (it may be quitting).")
                buf.extend(chunk)
                if len(buf) > MAX_REPLY_BYTES:
                    raise ToolError("Krita's answer was larger than the allowed maximum.")
        except socket.timeout:
            raise ToolError(f"Krita did not answer within {wait:.0f} s (it may be busy or showing a dialog); the "
                            "request may still complete inside Krita, so check with krita_status.") from None
    finally:
        sock.close()
    try:
        reply = json.loads(bytes(buf).split(b"\n", 1)[0])
    except json.JSONDecodeError:
        raise ToolError("Krita's bridge sent an answer that is not JSON.") from None
    if not reply.get("ok"):
        raise ToolError(str(reply.get("error") or "Krita reported an unknown error."))
    return reply.get("result") or {}


# --------------------------------------------------------------------------
# tool table
# --------------------------------------------------------------------------

TOOLS: list[dict] = []
COLOR = {"type": "string", "pattern": "^#([0-9a-fA-F]{6}|[0-9a-fA-F]{8})$",
         "description": "Colour as #rrggbb or #rrggbbaa (aa = alpha, ff = opaque)."}
LAYER = {"type": "string",
         "description": "Layer id (or a unique 6+ character id prefix, or the exact layer name) from krita_layers. "
                        "Omit for the active layer."}
RECT = {"type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 4,
        "description": "[x, y, width, height] in document pixels."}
POINT = {"type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 2, "description": "[x, y]"}


def tool(name: str, op: str, description: str, properties: dict, required: list[str] | None = None,
         render=None, check=None) -> None:
    TOOLS.append({
        "name": name,
        "description": description,
        "inputSchema": {"type": "object", "properties": properties, "required": required or [],
                        "additionalProperties": False},
        "op": op,
        "render": render,
        "check": check,
    })


def _text(result: dict) -> str:
    if "text" in result and len(result) <= 2:
        return result["text"]
    text = result.get("text")
    rest = {k: v for k, v in result.items() if k != "text"}
    body = json.dumps(rest, indent=1, ensure_ascii=False)
    return f"{text}\n{body}" if text else body


def _check_open(args):
    args["path"] = rules.check_path(args.get("path"), must_exist=True, extensions=rules.OPEN_EXTENSIONS)


def _check_export(args):
    args["path"] = rules.check_export_target(args.get("path"), args.get("overwrite") is True)


def _check_paste(args):
    args["path"] = rules.check_path(args.get("path"), must_exist=True, extensions=rules.PASTE_EXTENSIONS)


def _render_view(result: dict) -> list[dict]:
    return [
        {"type": "image", "data": result["png_base64"], "mimeType": "image/png"},
        {"type": "text", "text": result.get("text", "")},
    ]


def _render_script(result: dict) -> str:
    parts = []
    if result.get("output"):
        parts.append(result["output"].rstrip())
    if result.get("result") is not None:
        parts.append("result = " + json.dumps(result["result"], ensure_ascii=False)[:20000])
    if not parts:
        parts.append("(no output; assign to `result` or print to see values)")
    return ("Script raised an exception:\n" if result.get("failed") else "") + "\n".join(parts)


tool("krita_status", "status",
     "Krita's version, the open documents (index, name, path, size, colour model, modified flag), the active "
     "document and layer, the selection box, and how many krita-mcp changes can be undone. Start here.",
     {})

tool("krita_document_new", "document_new",
     "Create a new 8-bit RGBA document, show it in Krita and make it active. It starts with one paint layer "
     "'Background' filled with the background colour.",
     {"width": {"type": "integer", "minimum": 1, "maximum": rules.MAX_DOC_SIDE, "description": "Width in pixels."},
      "height": {"type": "integer", "minimum": 1, "maximum": rules.MAX_DOC_SIDE, "description": "Height in pixels."},
      "name": {"type": "string", "description": "Document title (default 'Untitled')."},
      "resolution": {"type": "number", "description": "Pixels per inch (default 300)."},
      "background": {"type": "string",
                     "description": "#rrggbb / #rrggbbaa colour or 'transparent' (default #ffffff)."}},
     ["width", "height"])

tool("krita_document_open", "document_open",
     "Open an image file (.kra, .png, .jpg, .psd, .ora, .tif, .webp, ...) in Krita and make it the active "
     "document. The path must be under the home directory or /tmp. Import dialogs are suppressed.",
     {"path": {"type": "string", "description": "Absolute path (or ~/...)."}}, ["path"], check=_check_open)

tool("krita_document_select", "document_select",
     "Make another open document the active one (index from krita_status). Other tools act on the active document.",
     {"index": {"type": "integer", "minimum": 0}}, ["index"])

tool("krita_document_save", "document_save",
     "Save the active document to the file it already has (never to a new place: use krita_document_export for "
     "that). A .kra keeps layers; a flat format such as .png stores the flattened image.",
     {})

tool("krita_document_export", "document_export",
     "Export the active document (flattened, unless the format keeps layers like .kra/.ora/.psd) to a new file. "
     "The format follows the extension (.png .jpg .webp .tif .kra .ora .psd ...). Refuses to replace an existing "
     "file unless overwrite is true; the path must be under the home directory or /tmp and its folder must exist. "
     "The document keeps its own file name.",
     {"path": {"type": "string", "description": "Absolute target path (or ~/...)."},
      "overwrite": {"type": "boolean", "description": "Replace an existing file (default false)."}},
     ["path"], check=_check_export)

tool("krita_view", "view",
     "Look at the canvas: returns a PNG of the whole document (all visible layers) or of one layer, scaled so the "
     "long side is at most max_size (default 1024). Coordinates in the other tools are document pixels, so divide "
     "by the returned scale to map from the picture back to the document.",
     {"layer": {"type": "string", "description": "Show only this layer (id or name); omit for the whole image."},
      "max_size": {"type": "integer", "minimum": 16, "maximum": rules.MAX_VIEW_SIDE,
                   "description": "Longest side of the picture in pixels (default 1024)."},
      "background": dict(COLOR, description="Composite onto this colour (useful for transparent layers); "
                                            "default keeps transparency.")},
     render=_render_view)

tool("krita_pixel_info", "pixel_info",
     "Colour of one pixel of the composited image (or of one layer) as #rrggbbaa.",
     {"x": {"type": "integer", "minimum": 0}, "y": {"type": "integer", "minimum": 0}, "layer": LAYER},
     ["x", "y"])

tool("krita_layers", "layers",
     "The layer tree of the active document, top of the stack first: id, name, type (paintlayer, grouplayer, "
     "filllayer, vectorlayer, ...), visible, opacity (0-100), blend mode, locked, alpha_locked, bounds "
     "[x, y, w, h] and children of groups; also which layer is active.",
     {})

tool("krita_layer_add", "layer_add",
     "Add a layer and make it active. Default place: directly above the active layer (like Krita's own 'add "
     "layer'); or give exactly one of above, below, position.",
     {"type": {"type": "string", "enum": ["paint", "group", "fill"],
               "description": "paint (pixels you can draw on), group, or fill (a solid colour layer)."},
      "name": {"type": "string"},
      "color": dict(COLOR, description="Fill layer colour (type 'fill' only); its alpha becomes the layer "
                                       "opacity. Default #ffffff."),
      "above": {"type": "string", "description": "Put it directly above this layer (id or name)."},
      "below": {"type": "string", "description": "Put it directly below this layer (id or name)."},
      "position": {"type": "string", "enum": ["top", "bottom"],
                   "description": "Top or bottom of the stack (or of `parent`)."},
      "parent": {"type": "string", "description": "Group layer for position top/bottom (default: the image)."}})

tool("krita_layer_remove", "layer_remove",
     "Delete one layer (and its children if it is a group). krita_undo brings it back.",
     {"layer": dict(LAYER, description="Layer id or exact name (required).")}, ["layer"])

tool("krita_layer_set", "layer_set",
     "Change layer properties: name, visible, opacity (percent 0-100), blend_mode (Krita ids such as normal, "
     "multiply, screen, overlay, darken, lighten, dodge, burn, add, subtract, diff, hard_light, soft_light_svg, "
     "color, luminize), locked, alpha_locked. Only the given ones change.",
     {"layer": LAYER, "name": {"type": "string"}, "visible": {"type": "boolean"},
      "opacity": {"type": "number", "minimum": 0, "maximum": 100},
      "blend_mode": {"type": "string"}, "locked": {"type": "boolean"}, "alpha_locked": {"type": "boolean"}})

tool("krita_layer_move", "layer_move",
     "Change a layer's place in the stack: to 'up' or 'down' by one, or above / below another layer (which may be "
     "inside a group), or position 'top' / 'bottom' (of `parent` or the image).",
     {"layer": dict(LAYER, description="Layer to move (id or exact name, required)."),
      "to": {"type": "string", "enum": ["up", "down"]},
      "above": {"type": "string"}, "below": {"type": "string"},
      "position": {"type": "string", "enum": ["top", "bottom"]}, "parent": {"type": "string"}},
     ["layer"])

tool("krita_layer_select", "layer_select",
     "Make a layer the active one (the default target of the drawing tools and of krita_action).",
     {"layer": dict(LAYER, description="Layer id or exact name (required).")}, ["layer"])

SHAPE = {
    "type": "object",
    "description": (
        "One shape. type rect: x, y, width, height, optional radius (rounded corners). type ellipse: either "
        "x, y, width, height (bounding box) or cx, cy and r or rx, ry. type line: x1, y1, x2, y2. type polyline "
        "(open) / polygon (closed): points [[x, y], ...]. type path: d = SVG path data with M L H V C S Q T Z "
        "(upper or lower case; no arcs), e.g. 'M 10 80 C 40 10 65 10 95 80 Z'. Styling: stroke colour, "
        "stroke_width (px, default 2), fill colour (closed shapes only), opacity 0-1. With neither stroke nor "
        "fill the shape is outlined in black."),
    "properties": {
        "type": {"type": "string", "enum": ["rect", "ellipse", "line", "polyline", "polygon", "path"]},
        "x": {"type": "number"}, "y": {"type": "number"}, "width": {"type": "number"}, "height": {"type": "number"},
        "radius": {"type": "number"}, "cx": {"type": "number"}, "cy": {"type": "number"}, "r": {"type": "number"},
        "rx": {"type": "number"}, "ry": {"type": "number"},
        "x1": {"type": "number"}, "y1": {"type": "number"}, "x2": {"type": "number"}, "y2": {"type": "number"},
        "points": {"type": "array", "items": POINT}, "d": {"type": "string"},
        "stroke": COLOR, "stroke_width": {"type": "number", "minimum": 0.1}, "fill": COLOR,
        "opacity": {"type": "number", "minimum": 0, "maximum": 1}},
    "required": ["type"],
}

tool("krita_draw_shapes", "draw_shapes",
     f"Draw antialiased vector-style shapes onto a paint layer (rasterised into its pixels), in list order, as "
     f"one change that one krita_undo reverts. Up to {rules.MAX_SHAPES} shapes per call. Coordinates in document "
     "pixels, origin top-left. The selection is ignored.",
     {"shapes": {"type": "array", "items": SHAPE, "minItems": 1, "maxItems": rules.MAX_SHAPES},
      "layer": LAYER, "antialias": {"type": "boolean", "description": "Default true."}},
     ["shapes"])

tool("krita_draw_text", "draw_text",
     "Write text onto a paint layer (rasterised, antialiased). x, y is the top-left corner of the text box; "
     "newlines start new lines; give width to wrap and align within that width. Returns the text box so you can "
     "place things around it.",
     {"text": {"type": "string"}, "x": {"type": "number"}, "y": {"type": "number"},
      "size": {"type": "number", "minimum": 1, "description": "Font size in pixels (default 32)."},
      "font": {"type": "string", "description": "Font family, e.g. 'DejaVu Sans', 'Liberation Serif' "
                                                 "(default: the system sans font)."},
      "color": dict(COLOR, description="Text colour (default #000000)."),
      "bold": {"type": "boolean"}, "italic": {"type": "boolean"},
      "align": {"type": "string", "enum": ["left", "center", "right"]},
      "width": {"type": "number", "description": "Wrap width in pixels."},
      "layer": LAYER},
     ["text", "x", "y"])

tool("krita_fill", "fill",
     "Fill the whole layer or a rectangle of it with a colour or a linear gradient. mode 'over' paints on top "
     "(default); 'replace' overwrites the pixels including their transparency.",
     {"color": COLOR,
      "gradient": {"type": "object", "description": "Linear gradient from point `from` to point `to`.",
                   "properties": {"from": POINT, "to": POINT,
                                  "stops": {"type": "array", "description": "[[offset 0..1, '#rrggbb'], ...], "
                                                                            "at least two."}},
                   "required": ["from", "to", "stops"]},
      "rect": RECT, "mode": {"type": "string", "enum": ["over", "replace"]}, "layer": LAYER})

tool("krita_erase_rect", "erase_rect",
     "Make a rectangle of a paint layer fully transparent.",
     {"rect": RECT, "layer": LAYER}, ["rect"])

tool("krita_paste_image", "paste_image",
     "Paint a PNG/JPEG/WebP/BMP/GIF file onto a paint layer at x, y (top-left), optionally scaled (scale, or width "
     "and/or height keeping the aspect ratio when only one is given) and with opacity 0-1. The file must be under "
     "the home directory or /tmp.",
     {"path": {"type": "string"}, "x": {"type": "number"}, "y": {"type": "number"},
      "scale": {"type": "number", "exclusiveMinimum": 0}, "width": {"type": "number"},
      "height": {"type": "number"}, "opacity": {"type": "number", "minimum": 0, "maximum": 1}, "layer": LAYER},
     ["path"], check=_check_paste)

tool("krita_filters", "filters",
     "Without name: the names of Krita's filters (blur, gaussian blur, sharpen, unsharp, desaturate, invert, "
     "pixelize, oilpaint, posterize, ...). With name: that filter's properties and their defaults, which is what "
     "krita_filter accepts.",
     {"name": {"type": "string"}})

tool("krita_filter", "filter",
     "Apply one Krita filter to a paint layer (whole document area or rect). properties overrides the filter's "
     "defaults (see krita_filters with the name), e.g. gaussian blur {\"horizRadius\": 8, \"vertRadius\": 8}. "
     "Goes into Krita's own undo history.",
     {"name": {"type": "string"}, "properties": {"type": "object"}, "layer": LAYER, "rect": RECT},
     ["name"])

tool("krita_selection", "selection",
     "Set Krita's selection: rect or ellipse (x, y, width, height), all, none or invert. The selection limits "
     "Krita's own actions such as krita_action 'clear'; the krita_draw_* and krita_fill tools ignore it.",
     {"mode": {"type": "string", "enum": ["rect", "ellipse", "all", "none", "invert"]},
      "x": {"type": "integer"}, "y": {"type": "integer"}, "width": {"type": "integer"}, "height": {"type": "integer"}},
     ["mode"])

tool("krita_undo", "undo",
     "Undo the last change made through these tools (one call = one tool call undone, including drawing, which "
     "Krita's Python API keeps outside Krita's own history). With nothing left from krita-mcp it does one step of "
     "Krita's own Undo. Refuses to undo a drawing if those pixels were painted over since.",
     {})

tool("krita_redo", "redo", "Redo what krita_undo undid (or one step of Krita's own Redo).", {})

tool("krita_action", "action",
     "Trigger one of Krita's own menu actions from a fixed allow-list (zoom, view rotation, canvas-only mode, "
     "grids, merge down, flatten, duplicate layer, clear selection contents, select all/none, mirror or rotate the "
     "image or layer). Nothing that quits, closes, saves or opens a dialog. Acts on the active document and layer. "
     "Choices: " + "; ".join(f"{k}: {v[0]}" for k, v in rules.ACTIONS.items()),
     {"name": {"type": "string", "enum": list(rules.ACTIONS)}}, ["name"])

tool("krita_run_script", "run_script",
     "Run Python inside Krita (names available: Krita, krita, doc = the active document; set `result` or print). "
     "OFF unless Krita was started with KRITA_MCP_ALLOW_SCRIPT=1; when off it says how to turn it on. "
     "Prefer the specific tools; scripts run with the user's full permissions.",
     {"code": {"type": "string"}}, ["code"], render=_render_script)


# --------------------------------------------------------------------------
# protocol
# --------------------------------------------------------------------------

def _result_text(text: str, is_error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


def handle_call(name: str, args: dict) -> dict:
    entry = next((t for t in TOOLS if t["name"] == name), None)
    if entry is None:
        return _result_text(f"Unknown tool {name!r}.", is_error=True)
    if not isinstance(args, dict):
        return _result_text("Tool arguments must be a JSON object.", is_error=True)
    args = dict(args)
    try:
        if entry["check"] is not None:
            entry["check"](args)
        result = bridge(entry["op"], args)
        rendered = entry["render"](result) if entry["render"] else _text(result)
    except rules.RuleError as err:
        return _result_text(str(err), is_error=True)
    except ToolError as err:
        return _result_text(str(err), is_error=True)
    except Exception as err:  # noqa: BLE001 - never crash the stdio loop
        return _result_text(f"{name} failed unexpectedly: {err}", is_error=True)
    if isinstance(rendered, list):
        return {"content": rendered, "isError": False}
    return _result_text(rendered)


def handle(request_json: dict) -> dict | None:
    rid = request_json.get("id")
    method = request_json.get("method")
    params = request_json.get("params") or {}

    if method == "initialize":
        requested = params.get("protocolVersion")
        version = requested if requested in SUPPORTED_PROTOCOLS else DEFAULT_PROTOCOL
        return {"jsonrpc": "2.0", "id": rid, "result": {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            "instructions": "Drive a running Krita instance. Start with krita_status, look with krita_view, "
                            "undo your own mistakes with krita_undo. Never assume Krita is running.",
        }}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": rid, "result": {}}
    if method == "tools/list":
        public = [{k: t[k] for k in ("name", "description", "inputSchema")} for t in TOOLS]
        return {"jsonrpc": "2.0", "id": rid, "result": {"tools": public}}
    if method == "tools/call":
        return {"jsonrpc": "2.0", "id": rid,
                "result": handle_call(str(params.get("name") or ""), params.get("arguments") or {})}
    if method in ("resources/list", "prompts/list"):
        key = "resources" if method.startswith("resources") else "prompts"
        return {"jsonrpc": "2.0", "id": rid, "result": {key: []}}
    if rid is None:
        return None  # notifications/initialized and friends need no reply
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"method not found: {method}"}}


def serve(stdin=None, stdout=None) -> None:
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    print(f"{SERVER_NAME} mcp v{SERVER_VERSION} ready (bridge socket {socket_path()})", file=sys.stderr, flush=True)
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            request_json = json.loads(line)
        except json.JSONDecodeError as err:
            response = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(err)}}
        else:
            if isinstance(request_json, dict):
                response = handle(request_json)
            else:
                response = {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request"}}
        if response is not None:
            stdout.write(json.dumps(response) + "\n")
            stdout.flush()


def check() -> int:
    try:
        info = bridge("ping", timeout=10)
        status = bridge("status", timeout=10)
    except ToolError as err:
        print(err)
        return 1
    print(f"Krita {info.get('krita')} (pid {info.get('pid')}), agent_bridge {info.get('plugin')}, "
          f"socket {info.get('socket')}, script {'ON' if info.get('script_enabled') else 'off'}")
    print(json.dumps(status, indent=1))
    return 0


def main(argv: list[str]) -> int:
    if len(argv) > 1 and argv[1] in ("--help", "-h"):
        print(__doc__)
        return 0
    if len(argv) > 1 and argv[1] in ("--check", "check"):
        return check()
    serve()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
