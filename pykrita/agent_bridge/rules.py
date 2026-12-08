"""Pure rules shared by the Krita bridge plugin and the MCP stdio server.

No Krita and no Qt imports here: the MCP server loads this file directly
(importlib, by path) and the unit tests exercise it without Krita.
"""

from __future__ import annotations

import os
import re

PROTOCOL_VERSION = 1
MAX_REQUEST_BYTES = 1 << 20          # one request line, JSON
MAX_DOC_SIDE = 16384                 # krita_document_new
MAX_DOC_PIXELS = 100_000_000
MAX_VIEW_SIDE = 2048                 # krita_view max_size upper bound
DEFAULT_VIEW_SIDE = 1024
MAX_SHAPES = 500
MAX_POINTS = 20_000
MAX_TEXT_CHARS = 5000
MAX_PASTE_BYTES = 64 << 20
MAX_PASTE_PIXELS = 64_000_000
MAX_SCRIPT_CHARS = 100_000
MAX_SCRIPT_OUTPUT = 20_000

EXPORT_EXTENSIONS = {
    ".png", ".jpg", ".jpeg", ".webp", ".tif", ".tiff", ".bmp",
    ".gif", ".kra", ".ora", ".psd", ".tga", ".exr", ".heif", ".heic", ".avif", ".jxl",
}
OPEN_EXTENSIONS = EXPORT_EXTENSIONS | {".svg", ".xcf", ".ppm", ".pgm", ".pbm", ".webm"}
PASTE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif"}

# krita_action allow-list: name -> (description, Krita undo steps it pushes; None = view only,
# 'undo'/'redo' = routed to the bridge's own undo). Nothing that quits, closes, saves or opens a
# dialog that blocks is on it.
ACTIONS = {
    "zoom_to_fit": ("Zoom so the whole image fits the view.", None),
    "zoom_to_fit_width": ("Zoom to fit the image width.", None),
    "zoom_to_fit_height": ("Zoom to fit the image height.", None),
    "zoom_to_100pct": ("Zoom to 100 %.", None),
    "view_zoom_in": ("Zoom in one step.", None),
    "view_zoom_out": ("Zoom out one step.", None),
    "rotate_canvas_left": ("Rotate the view (not the image) left.", None),
    "rotate_canvas_right": ("Rotate the view (not the image) right.", None),
    "reset_canvas_rotation": ("Reset the view rotation.", None),
    "mirror_canvas": ("Mirror the view (not the image) on/off.", None),
    "view_show_canvas_only": ("Canvas-only mode on/off (hides dockers and toolbars).", None),
    "view_grid": ("Show/hide the grid.", None),
    "view_pixel_grid": ("Show/hide the pixel grid.", None),
    "view_ruler": ("Show/hide the rulers.", None),
    "edit_undo": ("Undo (same as krita_undo).", "undo"),
    "edit_redo": ("Redo (same as krita_redo).", "redo"),
    "merge_layer": ("Merge the active layer down into the one below.", 1),
    "flatten_image": ("Flatten all layers into one.", 1),
    "flatten_layer": ("Flatten the active layer (bake its masks and style).", 1),
    "duplicatelayer": ("Duplicate the active layer.", 1),
    "clear": ("Delete the selected pixels of the active layer.", 1),
    "select_all": ("Select the whole image.", 1),
    "deselect": ("Remove the selection.", 1),
    "reselect": ("Bring back the last selection.", 1),
    "invert_selection": ("Invert the selection.", 1),
    "mirrorImageHorizontal": ("Mirror the whole image horizontally.", 1),
    "mirrorImageVertical": ("Mirror the whole image vertically.", 1),
    "rotateImageCW90": ("Rotate the whole image 90 degrees clockwise.", 1),
    "rotateImageCCW90": ("Rotate the whole image 90 degrees counter-clockwise.", 1),
    "rotateImage180": ("Rotate the whole image 180 degrees.", 1),
    "mirrorNodeX": ("Mirror the active layer horizontally.", 1),
    "mirrorNodeY": ("Mirror the active layer vertically.", 1),
}

_HEX = re.compile(r"^#([0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")


class RuleError(ValueError):
    """A request that breaks a rule; the message is a plain sentence for the caller."""


def parse_color(value, what: str = "colour") -> tuple[int, int, int, int]:
    """'#rrggbb' or '#rrggbbaa' -> (r, g, b, a)."""
    if not isinstance(value, str) or not _HEX.match(value.strip()):
        raise RuleError(f"{what} must be '#rrggbb' or '#rrggbbaa', got {value!r}.")
    text = value.strip()[1:]
    r, g, b = int(text[0:2], 16), int(text[2:4], 16), int(text[4:6], 16)
    a = int(text[6:8], 16) if len(text) == 8 else 255
    return r, g, b, a


def format_color(r: int, g: int, b: int, a: int = 255) -> str:
    return "#%02x%02x%02x%02x" % (r, g, b, a)


def allowed_roots(home: str | None = None) -> list[str]:
    home = home or os.path.expanduser("~")
    roots = []
    for root in (home, "/tmp"):
        real = os.path.realpath(root)
        if real not in roots:
            roots.append(real)
    return roots


def check_path(path, *, home: str | None = None, must_exist: bool = False,
               extensions: set[str] | None = None, what: str = "path") -> str:
    """Return the resolved absolute path, or raise RuleError with one sentence.

    Rules: absolute (or ~-relative), resolves (symlinks included) to a place
    under the home directory or /tmp, optional extension allow-list, and when
    must_exist the file exists and is a regular file.
    """
    if not isinstance(path, str) or not path.strip():
        raise RuleError(f"{what} is required.")
    raw = os.path.expanduser(path.strip())
    if not os.path.isabs(raw):
        raise RuleError(f"{what} must be absolute (or start with ~/), got {path!r}.")
    if "\x00" in raw:
        raise RuleError(f"{what} contains a NUL byte.")
    real = os.path.realpath(raw)
    roots = allowed_roots(home)
    if not any(real == root or real.startswith(root.rstrip("/") + "/") for root in roots):
        raise RuleError(f"{what} {real} is outside the allowed places ({' and '.join(roots)}).")
    if extensions is not None:
        ext = os.path.splitext(real)[1].lower()
        if ext not in extensions:
            raise RuleError(f"{what} has extension {ext or '(none)'!r}; allowed: {', '.join(sorted(extensions))}.")
    if must_exist and not os.path.isfile(real):
        raise RuleError(f"{what} {real} does not exist or is not a regular file.")
    return real


def check_export_target(path, overwrite: bool, *, home: str | None = None) -> str:
    real = check_path(path, home=home, extensions=EXPORT_EXTENSIONS, what="export path")
    parent = os.path.dirname(real)
    if not os.path.isdir(parent):
        raise RuleError(f"the folder {parent} does not exist; create it first.")
    if os.path.lexists(real) and not overwrite:
        raise RuleError(f"{real} already exists; pass overwrite: true to replace it.")
    if os.path.isdir(real):
        raise RuleError(f"{real} is a directory.")
    return real


# --------------------------------------------------------------------------
# SVG path data (subset) -> absolute commands
# --------------------------------------------------------------------------

_TOKEN = re.compile(r"[MmLlHhVvCcSsQqTtZzAa]|[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?")
_ARGC = {"M": 2, "L": 2, "H": 1, "V": 1, "C": 6, "S": 4, "Q": 4, "T": 2, "Z": 0}


def parse_svg_path(d: str, max_points: int = MAX_POINTS) -> list[tuple]:
    """Parse SVG path data into absolute commands.

    Returns tuples: ('M', x, y), ('L', x, y), ('C', x1, y1, x2, y2, x, y),
    ('Q', x1, y1, x, y), ('Z',). H/V/S/T are expanded. Arcs (A) are refused.
    """
    if not isinstance(d, str) or not d.strip():
        raise RuleError("path 'd' is required (SVG path data such as 'M 10 10 C 20 0 40 0 50 10 Z').")
    tokens = _TOKEN.findall(d)
    leftover = _TOKEN.sub("", d).replace(",", "").strip()
    if leftover:
        raise RuleError(f"path data has characters it cannot read: {leftover[:20]!r}.")
    out: list[tuple] = []
    i = 0
    cmd = None
    cx = cy = sx = sy = 0.0
    last_c2 = None  # previous cubic control point (for S)
    last_q = None   # previous quadratic control point (for T)
    points = 0

    def num(k):
        try:
            return float(tokens[k])
        except (IndexError, ValueError):
            raise RuleError("path data ends early or has a command where a number was expected.") from None

    while i < len(tokens):
        tok = tokens[i]
        if tok.isalpha():
            cmd = tok
            i += 1
            if cmd in "Aa":
                raise RuleError("path arc commands (A) are not supported; approximate the arc with C curves.")
            if cmd in "Zz":
                out.append(("Z",))
                cx, cy = sx, sy
                last_c2 = last_q = None
                continue
        elif cmd is None:
            raise RuleError("path data must start with a command such as M.")
        upper = cmd.upper()
        rel = cmd.islower()
        argc = _ARGC[upper]
        args = [num(i + k) for k in range(argc)]
        i += argc
        points += 1
        if points > max_points:
            raise RuleError(f"path has more than {max_points} points.")
        ox, oy = (cx, cy) if rel else (0.0, 0.0)
        if upper == "M":
            cx, cy = args[0] + ox, args[1] + oy
            sx, sy = cx, cy
            out.append(("M", cx, cy))
            cmd = "l" if rel else "L"  # implicit lineto after moveto
            last_c2 = last_q = None
        elif upper == "L":
            cx, cy = args[0] + ox, args[1] + oy
            out.append(("L", cx, cy))
            last_c2 = last_q = None
        elif upper == "H":
            cx = args[0] + (cx if rel else 0.0)
            out.append(("L", cx, cy))
            last_c2 = last_q = None
        elif upper == "V":
            cy = args[0] + (cy if rel else 0.0)
            out.append(("L", cx, cy))
            last_c2 = last_q = None
        elif upper == "C":
            x1, y1, x2, y2, x, y = (args[0] + ox, args[1] + oy, args[2] + ox, args[3] + oy,
                                    args[4] + ox, args[5] + oy)
            out.append(("C", x1, y1, x2, y2, x, y))
            last_c2 = (x2, y2)
            last_q = None
            cx, cy = x, y
        elif upper == "S":
            x1, y1 = (2 * cx - last_c2[0], 2 * cy - last_c2[1]) if last_c2 else (cx, cy)
            x2, y2, x, y = args[0] + ox, args[1] + oy, args[2] + ox, args[3] + oy
            out.append(("C", x1, y1, x2, y2, x, y))
            last_c2 = (x2, y2)
            last_q = None
            cx, cy = x, y
        elif upper == "Q":
            x1, y1, x, y = args[0] + ox, args[1] + oy, args[2] + ox, args[3] + oy
            out.append(("Q", x1, y1, x, y))
            last_q = (x1, y1)
            last_c2 = None
            cx, cy = x, y
        elif upper == "T":
            x1, y1 = (2 * cx - last_q[0], 2 * cy - last_q[1]) if last_q else (cx, cy)
            x, y = args[0] + ox, args[1] + oy
            out.append(("Q", x1, y1, x, y))
            last_q = (x1, y1)
            last_c2 = None
            cx, cy = x, y
    if not out or out[0][0] != "M":
        raise RuleError("path data must start with M (moveto).")
    return out


def as_number(value, what: str, lo: float | None = None, hi: float | None = None) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RuleError(f"{what} must be a number, got {value!r}.")
    v = float(value)
    if v != v or v in (float("inf"), float("-inf")):
        raise RuleError(f"{what} must be a finite number.")
    if lo is not None and v < lo:
        raise RuleError(f"{what} must be at least {lo:g}, got {v:g}.")
    if hi is not None and v > hi:
        raise RuleError(f"{what} must be at most {hi:g}, got {v:g}.")
    return v


def as_int(value, what: str, lo: int | None = None, hi: int | None = None) -> int:
    v = as_number(value, what, lo, hi)
    if v != int(v):
        raise RuleError(f"{what} must be a whole number, got {value!r}.")
    return int(v)
