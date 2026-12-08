"""Operations of the agent bridge. Each takes an args dict and returns a JSON-able dict.

All of them run on Krita's GUI thread (called from bridge.Bridge). Errors meant
for the caller are raised as RuleError with one plain sentence.

Undo, as measured on Krita 6.0.4: Node.setPixelData, Node.setName/setOpacity/
setVisible/setBlendingMode/setLocked and Filter.apply write outside Krita's undo
history, while Node.addChildNode, Node.remove and Filter.startFilter each push one
Krita undo command. So the bridge keeps its own small journal per document:
pixel edits keep a snapshot of the pixels they replaced, property edits keep the
old values, and operations that pushed Krita commands remember how many. One
krita_undo call reverts exactly one bridge call (or, with an empty journal, does
one step of Krita's own Undo, for example the user's last brush stroke).
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import io
import os
import traceback

import krita as krita_module
from krita import InfoObject, Krita, Selection
from PyQt6.QtCore import QBuffer, QIODevice, QPointF, QRect, QRectF, Qt
from PyQt6.QtGui import (QBrush, QColor, QFont, QFontInfo, QFontMetricsF, QImage, QLinearGradient, QPainter,
                         QPainterPath, QPen, QPolygonF)

from .rules import (ACTIONS, DEFAULT_VIEW_SIDE, MAX_DOC_PIXELS, MAX_DOC_SIDE, MAX_PASTE_BYTES, MAX_PASTE_PIXELS, MAX_POINTS,
                    MAX_SCRIPT_CHARS, MAX_SCRIPT_OUTPUT, MAX_SHAPES, MAX_TEXT_CHARS, MAX_VIEW_SIDE, OPEN_EXTENSIONS,
                    PASTE_EXTENSIONS, RuleError, as_int, as_number, check_export_target, check_path, format_color,
                    parse_color, parse_svg_path)

FULL_READ_PIXELS = 25_000_000      # above this, views use Krita's thumbnail instead of a full projection
JOURNAL_ENTRY_BYTES = 48 << 20     # bigger pixel edits are applied but cannot be undone by the bridge
JOURNAL_TOTAL_BYTES = 192 << 20
JOURNAL_MAX_ENTRIES = 200


def script_enabled() -> bool:
    return os.environ.get("KRITA_MCP_ALLOW_SCRIPT") == "1"


def app():
    return Krita.instance()


# =============================================================================
# documents and layers
# =============================================================================

def _documents() -> list:
    return list(app().documents())


def _doc_index(doc) -> int | None:
    for i, d in enumerate(_documents()):
        if d == doc:
            return i
    return None


def _doc(args: dict | None = None):
    doc = app().activeDocument()
    if doc is None:
        docs = _documents()
        if not docs:
            raise RuleError("No document is open in Krita; create one with krita_document_new or open one with "
                            "krita_document_open.")
        raise RuleError("No document is active in Krita; pick one with krita_document_select.")
    return doc


def _doc_key(doc) -> str:
    root = doc.rootNode()
    return root.uniqueId().toString() if root is not None else str(id(doc))


def _node_id(node) -> str:
    return node.uniqueId().toString().strip("{}")


def _walk(node):
    """Yield (node, depth) for every descendant, top of the stack first (as the Layers docker shows it)."""
    def rec(n, depth):
        for child in reversed(n.childNodes()):
            yield child, depth
            yield from rec(child, depth + 1)
    yield from rec(node, 0)


def _node(doc, ref, *, allow_active: bool = True, what: str = "layer"):
    if ref is None or (isinstance(ref, str) and not ref.strip()):
        if not allow_active:
            raise RuleError(f"{what} is required (an id or exact name from krita_layers).")
        node = doc.activeNode()
        if node is None:
            raise RuleError("The document has no active layer; pass a layer id from krita_layers.")
        return node
    if not isinstance(ref, str):
        raise RuleError(f"{what} must be a layer id or exact name (string).")
    text = ref.strip().strip("{}").lower()
    nodes = [n for n, _ in _walk(doc.rootNode())]
    exact = [n for n in nodes if _node_id(n).lower() == text]
    if exact:
        return exact[0]
    if len(text) >= 6:
        prefix = [n for n in nodes if _node_id(n).lower().startswith(text)]
        if len(prefix) == 1:
            return prefix[0]
    named = [n for n in nodes if n.name() == ref.strip()]
    if len(named) == 1:
        return named[0]
    if len(named) > 1:
        raise RuleError(f"{len(named)} layers are named {ref!r}; use the id from krita_layers instead.")
    raise RuleError(f"No layer {ref!r} in document {doc.name()!r}; krita_layers lists ids and names.")


def _bounds(rect: QRect) -> list[int]:
    return [rect.x(), rect.y(), rect.width(), rect.height()]


def _opacity_pct(node) -> int:
    return round(node.opacity() * 100 / 255)


def _layer_info(node) -> dict:
    info = {
        "id": _node_id(node),
        "name": node.name(),
        "type": node.type(),
        "visible": node.visible(),
        "opacity": _opacity_pct(node),
        "blend_mode": node.blendingMode(),
        "locked": node.locked(),
        "alpha_locked": node.alphaLocked(),
        "bounds": _bounds(node.bounds()),
    }
    children = node.childNodes()
    if children:
        info["children"] = [_layer_info(c) for c in reversed(children)]
    return info


def _doc_info(doc, index: int, active) -> dict:
    return {
        "index": index,
        "name": doc.name(),
        "path": doc.fileName() or None,
        "width": doc.width(),
        "height": doc.height(),
        "resolution": doc.resolution(),
        "color_model": doc.colorModel(),
        "color_depth": doc.colorDepth(),
        "profile": doc.colorProfile(),
        "modified": doc.modified(),
        "active": active is not None and doc == active,
    }


def _show(doc) -> None:
    """Give the document a view in the active window (if it has none) and make it current."""
    win = app().activeWindow()
    if win is None:
        wins = app().windows()
        win = wins[0] if wins else None
    if win is None:
        return
    for view in win.views():
        if view.document() == doc:
            win.showView(view)
            return
    win.addView(doc)


def _paint_layer(doc, ref):
    node = _node(doc, ref)
    if node.type() != "paintlayer":
        raise RuleError(f"Layer {node.name()!r} is a {node.type()}; drawing works on paint layers "
                        "(add one with krita_layer_add type 'paint').")
    if node.locked():
        raise RuleError(f"Layer {node.name()!r} is locked; unlock it with krita_layer_set locked=false.")
    if node.colorModel() != "RGBA" or node.colorDepth() != "U8":
        raise RuleError(f"Layer {node.name()!r} is {node.colorModel()}/{node.colorDepth()}; the drawing tools "
                        "support 8-bit RGBA layers only.")
    return node


def _doc_rect(doc) -> QRect:
    return QRect(0, 0, doc.width(), doc.height())


def _rect_arg(doc, args, key="rect", default_full=True) -> QRect:
    value = args.get(key)
    if value is None:
        if default_full:
            return _doc_rect(doc)
        raise RuleError(f"{key} is required as [x, y, width, height].")
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        raise RuleError(f"{key} must be [x, y, width, height].")
    x, y, w, h = (as_int(v, f"{key}[{i}]") for i, v in enumerate(value))
    if w <= 0 or h <= 0:
        raise RuleError(f"{key} width and height must be positive.")
    rect = QRect(x, y, w, h).intersected(_doc_rect(doc))
    if rect.isEmpty():
        raise RuleError(f"{key} {[x, y, w, h]} lies outside the document ({doc.width()} x {doc.height()}).")
    return rect


def _color(value, what="colour") -> QColor:
    r, g, b, a = parse_color(value, what)
    return QColor(r, g, b, a)


# =============================================================================
# pixels and the undo journal
# =============================================================================

class Journal:
    def __init__(self):
        self.done: list[dict] = []
        self.undone: list[dict] = []

    def size(self) -> int:
        return sum(len(e.get("before") or b"") for e in self.done + self.undone)

    def push(self, entry: dict) -> None:
        self.done.append(entry)
        self.undone.clear()
        while len(self.done) > JOURNAL_MAX_ENTRIES or (self.size() > JOURNAL_TOTAL_BYTES and len(self.done) > 1):
            self.done.pop(0)


JOURNALS: dict[str, Journal] = {}


def _journal(doc) -> Journal:
    key = _doc_key(doc)
    open_keys = {_doc_key(d) for d in _documents()}
    for stale in [k for k in JOURNALS if k not in open_keys and k != key]:
        del JOURNALS[stale]
    return JOURNALS.setdefault(key, Journal())


def _forget_all_journals() -> None:
    JOURNALS.clear()


def _image_bytes(img: QImage) -> bytes:
    img = img.convertToFormat(QImage.Format.Format_ARGB32)
    ptr = img.constBits()
    ptr.setsize(img.sizeInBytes())
    return bytes(ptr)


def _commit_pixels(doc, node, rect: QRect, before: bytes, after: bytes, label: str) -> bool:
    """Write pixels, journal the edit, refresh the canvas. Returns True when the edit can be undone."""
    node.setPixelData(after, rect.x(), rect.y(), rect.width(), rect.height())
    undoable = len(before) <= JOURNAL_ENTRY_BYTES
    journal = _journal(doc)
    if undoable:
        journal.push({"kind": "pixels", "label": label, "node": _node_id(node), "rect": _bounds(rect),
                      "before": before, "after_sha": hashlib.sha1(after).hexdigest()})
    else:
        journal.push({"kind": "barrier", "label": label})
    doc.setModified(True)
    doc.refreshProjection()
    doc.waitForDone()
    return undoable


def _paint(doc, node, rect: QRect, label: str, painter_fn) -> bool:
    before = bytes(node.pixelData(rect.x(), rect.y(), rect.width(), rect.height()))
    img = QImage(before, rect.width(), rect.height(), rect.width() * 4, QImage.Format.Format_ARGB32).copy()
    img = img.convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)
    painter = QPainter(img)
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        painter.translate(-rect.x(), -rect.y())
        painter_fn(painter)
    finally:
        painter.end()
    return _commit_pixels(doc, node, rect, before, _image_bytes(img), label)


def _krita_steps(doc, label: str, steps: int) -> None:
    if steps > 0:
        _journal(doc).push({"kind": "krita", "label": label, "steps": steps})


def _undo_note(undoable: bool) -> str:
    return "" if undoable else " (too large for an undo snapshot: krita_undo cannot revert it)"


# =============================================================================
# status and documents
# =============================================================================

def op_status(args):
    docs = _documents()
    active = app().activeDocument()
    result = {
        "krita": app().version(),
        "script_enabled": script_enabled(),
        "documents": [_doc_info(d, i, active) for i, d in enumerate(docs)],
        "active_document": _doc_index(active) if active is not None else None,
        "active_layer": None,
        "selection": None,
    }
    if active is not None:
        node = active.activeNode()
        if node is not None:
            result["active_layer"] = {"id": _node_id(node), "name": node.name(), "type": node.type()}
        sel = active.selection()
        if sel is not None and sel.width() > 0:
            result["selection"] = [sel.x(), sel.y(), sel.width(), sel.height()]
        journal = JOURNALS.get(_doc_key(active))
        result["bridge_undo_available"] = len(journal.done) if journal else 0
    return result


def op_document_new(args):
    width = as_int(args.get("width"), "width", 1, MAX_DOC_SIDE)
    height = as_int(args.get("height"), "height", 1, MAX_DOC_SIDE)
    if width * height > MAX_DOC_PIXELS:
        raise RuleError(f"{width} x {height} is more than {MAX_DOC_PIXELS:,} pixels.")
    name = str(args.get("name") or "Untitled")[:200]
    resolution = as_number(args.get("resolution", 300), "resolution", 1, 10000)
    background = args.get("background", "#ffffff")
    bg_color = None if background == "transparent" else _color(background, "background")
    doc = app().createDocument(width, height, name, "RGBA", "U8", "", float(resolution))
    if doc is None:
        raise RuleError("Krita could not create the document.")
    _show(doc)
    layers = doc.topLevelNodes()
    if layers:
        base = layers[0]
        if bg_color is None:
            base.setPixelData(bytes(width * height * 4), 0, 0, width, height)
        elif bg_color != QColor(255, 255, 255, 255):
            img = QImage(width, height, QImage.Format.Format_ARGB32)
            img.fill(bg_color)
            base.setPixelData(_image_bytes(img), 0, 0, width, height)
        doc.refreshProjection()
        doc.waitForDone()
    return {"index": _doc_index(doc), "name": doc.name(), "width": width, "height": height,
            "layer": _node_id(layers[0]) if layers else None,
            "text": f"Created {name!r} ({width} x {height} px, {resolution:g} ppi) and made it the active document."}


def op_document_open(args):
    path = check_path(args.get("path"), must_exist=True, extensions=OPEN_EXTENSIONS, what="path")
    for doc in _documents():
        if doc.fileName() and os.path.realpath(doc.fileName()) == path:
            _show(doc)
            return {"index": _doc_index(doc), "text": f"{path} was already open; it is now the active document."}
    previous = app().batchmode()
    app().setBatchmode(True)  # no import-option dialogs
    try:
        doc = app().openDocument(path)
    finally:
        app().setBatchmode(previous)
    if doc is None:
        raise RuleError(f"Krita could not open {path}.")
    _show(doc)
    return {"index": _doc_index(doc), "name": doc.name(), "width": doc.width(), "height": doc.height(),
            "text": f"Opened {path} ({doc.width()} x {doc.height()} px) as the active document."}


def op_document_select(args):
    docs = _documents()
    if not docs:
        raise RuleError("No document is open in Krita.")
    index = as_int(args.get("index"), "index", 0, len(docs) - 1)
    doc = docs[index]
    _show(doc)
    app().setActiveDocument(doc)
    return {"index": index, "text": f"Document {index} ({doc.name()!r}) is now active."}


def op_document_save(args):
    doc = _doc(args)
    path = doc.fileName()
    if not path:
        raise RuleError(f"Document {doc.name()!r} has never been saved, so it has no path; use krita_document_export "
                        "with a .kra path to create a file.")
    real = check_path(path, what="the document's path")
    previous = doc.batchmode()
    doc.setBatchmode(True)  # no "this format loses layers" dialog
    try:
        ok = doc.save()
    finally:
        doc.setBatchmode(previous)
    doc.waitForDone()
    if not ok:
        raise RuleError(f"Krita could not save {real}.")
    return {"path": real, "text": f"Saved {doc.name()!r} to {real}."}


def op_document_export(args):
    doc = _doc(args)
    overwrite = args.get("overwrite") is True
    path = check_export_target(args.get("path"), overwrite)
    existed = os.path.exists(path)
    info = InfoObject()
    ext = os.path.splitext(path)[1].lower()
    if ext in (".jpg", ".jpeg"):
        info.setProperty("quality", 92)
    elif ext == ".png":
        info.setProperty("alpha", True)
        info.setProperty("compression", 6)
    previous = doc.batchmode()
    doc.setBatchmode(True)
    try:
        doc.waitForDone()
        ok = doc.exportImage(path, info)
    finally:
        doc.setBatchmode(previous)
    if not ok or not os.path.isfile(path) or os.path.getsize(path) == 0:
        raise RuleError(f"Krita could not export to {path}.")
    size = os.path.getsize(path)
    return {"path": path, "bytes": size,
            "text": f"Exported {doc.name()!r} to {path} ({size:,} bytes{', replaced the old file' if existed else ''})."}


# =============================================================================
# looking at the canvas
# =============================================================================

def _png_b64(img: QImage) -> str:
    buf = QBuffer()
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    img.save(buf, "PNG")
    data = bytes(buf.data())
    buf.close()
    return base64.b64encode(data).decode("ascii")


def op_view(args):
    doc = _doc(args)
    max_side = as_int(args.get("max_size", DEFAULT_VIEW_SIDE), "max_size", 16, MAX_VIEW_SIDE)
    w, h = doc.width(), doc.height()
    scale = min(1.0, max_side / max(w, h))
    tw, th = max(1, round(w * scale)), max(1, round(h * scale))
    doc.waitForDone()
    layer_ref = args.get("layer")
    if layer_ref:
        node = _node(doc, layer_ref)
        source = f"layer {node.name()!r}"
        if node.colorModel() == "RGBA" and node.colorDepth() == "U8" and w * h <= FULL_READ_PIXELS:
            img = _read_image_proj(node, QRect(0, 0, w, h))
        else:
            img = node.thumbnail(tw, th)
    else:
        source = "document"
        doc.refreshProjection()
        doc.waitForDone()
        img = doc.projection(0, 0, w, h) if w * h <= FULL_READ_PIXELS else doc.thumbnail(tw, th)
    if img.width() != tw or img.height() != th:
        img = img.scaled(tw, th, Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.SmoothTransformation)
    background = args.get("background")
    if background:
        base = QImage(img.width(), img.height(), QImage.Format.Format_ARGB32_Premultiplied)
        base.fill(_color(background, "background"))
        p = QPainter(base)
        p.drawImage(0, 0, img)
        p.end()
        img = base
    return {"png_base64": _png_b64(img), "width": tw, "height": th, "scale": round(scale, 6),
            "text": f"{source} of {doc.name()!r}: {w} x {h} px shown at {tw} x {th} (scale {scale:.4g})."}


def _read_image_proj(node, rect: QRect) -> QImage:
    data = bytes(node.projectionPixelData(rect.x(), rect.y(), rect.width(), rect.height()))
    return QImage(data, rect.width(), rect.height(), rect.width() * 4, QImage.Format.Format_ARGB32).copy()


def op_pixel_info(args):
    doc = _doc(args)
    x = as_int(args.get("x"), "x", 0, doc.width() - 1)
    y = as_int(args.get("y"), "y", 0, doc.height() - 1)
    doc.waitForDone()
    layer_ref = args.get("layer")
    if layer_ref:
        node = _node(doc, layer_ref)
        data = bytes(node.pixelData(x, y, 1, 1))
        model, depth, source = node.colorModel(), node.colorDepth(), f"layer {node.name()!r}"
    else:
        data = bytes(doc.pixelData(x, y, 1, 1))
        model, depth, source = doc.colorModel(), doc.colorDepth(), "document"
    if model == "RGBA" and depth == "U8" and len(data) >= 4:
        b, g, r, a = data[0], data[1], data[2], data[3]
        color = format_color(r, g, b, a)
        return {"color": color, "rgba": [r, g, b, a], "text": f"{source} at ({x}, {y}): {color}"}
    return {"raw": data.hex(), "color_model": model, "color_depth": depth,
            "text": f"{source} at ({x}, {y}) is {model}/{depth}; raw channel bytes {data.hex()}"}


# =============================================================================
# layers
# =============================================================================

def op_layers(args):
    doc = _doc(args)
    active = doc.activeNode()
    return {"document": doc.name(), "active_layer": _node_id(active) if active is not None else None,
            "order": "top of the stack first", "layers": [_layer_info(n) for n in reversed(doc.topLevelNodes())]}


def _place(parent, node, index_from_bottom: int) -> int:
    """Insert node (not currently in the tree) into parent at index (0 = bottom). Returns Krita undo steps."""
    kids = list(parent.childNodes())
    index = max(0, min(index_from_bottom, len(kids)))
    if not kids:
        parent.addChildNode(node, None)
        return 1
    if index >= 1:
        parent.addChildNode(node, kids[index - 1])
        return 1
    # addChildNode can only place a node above another one: go above the bottom one, then lift that one over.
    bottom = kids[0]
    parent.addChildNode(node, bottom)
    bottom.remove()
    parent.addChildNode(bottom, node)
    return 3


def _target_position(doc, args, moving=None):
    """Return (parent, index_from_bottom) from above / below / position args."""
    above, below, position = args.get("above"), args.get("below"), args.get("position")
    given = [k for k in ("above", "below", "position") if args.get(k) not in (None, "")]
    if len(given) > 1:
        raise RuleError("give only one of above, below or position.")
    if above or below:
        ref = _node(doc, above or below, allow_active=False, what="above" if above else "below")
        if moving is not None:
            if ref == moving:
                raise RuleError("a layer cannot be placed relative to itself.")
            p = ref.parentNode()
            while p is not None:
                if p == moving:
                    raise RuleError("a group cannot be moved inside itself.")
                p = p.parentNode()
        parent = ref.parentNode()
        siblings = [k for k in parent.childNodes() if moving is None or k != moving]
        idx = next(i for i, k in enumerate(siblings) if k == ref)
        return parent, idx + 1 if above else idx
    if position in ("top", "bottom"):
        parent_ref = args.get("parent")
        parent = doc.rootNode() if not parent_ref else _node(doc, parent_ref, allow_active=False, what="parent")
        if parent.type() not in ("grouplayer", "") and parent != doc.rootNode():
            raise RuleError(f"parent {parent.name()!r} is not a group layer.")
        count = len([k for k in parent.childNodes() if moving is None or k != moving])
        return parent, count if position == "top" else 0
    if position not in (None, ""):
        raise RuleError("position must be 'top' or 'bottom' (or use above / below with a layer id).")
    return None, None


def op_layer_add(args):
    doc = _doc(args)
    kind = args.get("type", "paint")
    name = str(args.get("name") or {"paint": "Paint Layer", "group": "Group", "fill": "Fill"}.get(kind, "Layer"))[:200]
    if kind == "paint":
        node = doc.createNode(name, "paintlayer")
    elif kind == "group":
        node = doc.createGroupLayer(name)
    elif kind == "fill":
        r, g, b, a = parse_color(args.get("color", "#ffffff"), "color")
        xml = ('<!DOCTYPE color><color channeldepth="U8"><sRGB r="%.6f" g="%.6f" b="%.6f" '
               'space="sRGB-elle-V2-srgbtrc.icc"/></color>' % (r / 255, g / 255, b / 255))
        config = InfoObject()
        config.setProperty("color", xml)
        selection = Selection()
        selection.select(0, 0, doc.width(), doc.height(), 255)
        node = doc.createFillLayer(name, "color", config, selection)
        if node is not None and a < 255:
            node.setOpacity(a)
    else:
        raise RuleError("type must be 'paint', 'group' or 'fill'.")
    if node is None:
        raise RuleError(f"Krita could not create the {kind} layer.")
    parent, index = _target_position(doc, args)
    if parent is None:  # default: right above the active layer, like Krita's own "add layer"
        active = doc.activeNode()
        if active is not None and active.parentNode() is not None:
            parent = active.parentNode()
            index = next(i for i, k in enumerate(parent.childNodes()) if k == active) + 1
        else:
            parent, index = doc.rootNode(), len(doc.rootNode().childNodes())
    steps = _place(parent, node, index)
    doc.waitForDone()
    doc.setActiveNode(node)
    _krita_steps(doc, f"add layer {name!r}", steps)
    return {"id": _node_id(node), "name": node.name(), "type": node.type(),
            "text": f"Added {kind} layer {name!r} (id {_node_id(node)}); it is now the active layer."}


def op_layer_remove(args):
    doc = _doc(args)
    node = _node(doc, args.get("layer"), allow_active=False)
    name, nid = node.name(), _node_id(node)
    if not node.remove():
        raise RuleError(f"Krita refused to remove layer {name!r}.")
    doc.waitForDone()
    _krita_steps(doc, f"remove layer {name!r}", 1)
    return {"text": f"Removed layer {name!r} ({nid}); krita_undo brings it back."}


# Blend-mode ids of Krita 6.0.4 (KoCompositeOpRegistry; checked against libkritapigment's strings).
# Node.setBlendingMode accepts any string without complaint, so the bridge checks the id itself.
BLEND_MODES = frozenset(
    "normal erase alphadarken behind greater dissolve copy clear destination-in destination-atop "
    "add subtract inverse_subtract diff multiply divide plus minus arc_tangent geometric_mean additive_subtractive "
    "negation divisive_modulo divisive_modulo_continuous modulo_shift modulo_shift_continuous equivalence allanon "
    "parallel grain_merge grain_extract exclusion overlay darken burn linear_burn gamma_dark shade_ifs_illusions "
    "fog_darken_ifs_illusions lighten dodge linear_dodge screen hard_light soft_light soft_light_svg "
    "soft_light_ifs_illusions soft_light_pegtop_delphi gamma_light gamma_illumination vivid_light vivid_light_hdr "
    "flat_light pin_light pnorm_a pnorm_b super_light tint_ifs_illusions fog_lighten_ifs_illusions luminosity_sai "
    "tint hue color saturation luminize inc_saturation dec_saturation inc_luminosity dec_luminosity hue_hsv "
    "color_hsv inc_saturation_hsv dec_saturation_hsv inc_value dec_value hue_hsl color_hsl inc_saturation_hsl "
    "dec_saturation_hsl inc_lightness dec_lightness hue_hsi color_hsi inc_saturation_hsi dec_saturation_hsi "
    "inc_intensity dec_intensity copy_red copy_green copy_blue dodge_hdr hard_mix_hdr hard_mix_photoshop "
    "hard_mix_softer_photoshop hard_overlay_hdr glow_heat heat_glow reflect_freeze freeze_reflect xor or and "
    "nand nor xnor implication not_implication converse not_converse".split()
) | {"hard mix", "hard overlay", "linear light", "darker color", "lighter color", "easy burn",
     "easy dodge", "interpolation 2x", "penumbra a", "penumbra b", "penumbra c", "penumbra d"}
BLEND_HINT = ("normal, multiply, screen, overlay, darken, lighten, dodge, burn, linear_dodge, linear_burn, add, "
              "subtract, diff, exclusion, hard_light, soft_light_svg, hue, saturation, color, luminize, behind, erase")


def _props(node) -> dict:
    return {"name": node.name(), "visible": node.visible(), "opacity": node.opacity(),
            "blend_mode": node.blendingMode(), "locked": node.locked(), "alpha_locked": node.alphaLocked()}


def _apply_props(node, props: dict) -> None:
    if "name" in props:
        node.setName(props["name"])
    if "visible" in props:
        node.setVisible(props["visible"])
    if "opacity" in props:
        node.setOpacity(props["opacity"])
    if "blend_mode" in props:
        node.setBlendingMode(props["blend_mode"])
    if "alpha_locked" in props:
        node.setAlphaLocked(props["alpha_locked"])
    if "locked" in props:
        node.setLocked(props["locked"])


def op_layer_set(args):
    doc = _doc(args)
    node = _node(doc, args.get("layer"))
    change = {}
    if "name" in args and args["name"] is not None:
        if not str(args["name"]).strip():
            raise RuleError("name must not be empty.")
        change["name"] = str(args["name"])[:200]
    for key in ("visible", "locked", "alpha_locked"):
        if key in args and args[key] is not None:
            if not isinstance(args[key], bool):
                raise RuleError(f"{key} must be true or false.")
            change[key] = args[key]
    if "opacity" in args and args["opacity"] is not None:
        change["opacity"] = round(as_number(args["opacity"], "opacity (percent)", 0, 100) * 255 / 100)
    if "blend_mode" in args and args["blend_mode"] is not None:
        mode = str(args["blend_mode"]).strip()
        if mode not in BLEND_MODES:
            raise RuleError(f"Krita has no blend mode {mode!r}; common ids: {BLEND_HINT}.")
        change["blend_mode"] = mode
    if not change:
        raise RuleError("nothing to change: give name, visible, opacity, blend_mode, locked or alpha_locked.")
    before = _props(node)
    _apply_props(node, change)
    doc.refreshProjection()
    doc.waitForDone()
    after = _props(node)
    _journal(doc).push({"kind": "props", "label": f"change layer {before['name']!r}", "node": _node_id(node),
                        "before": {k: before[k] for k in change}, "after": {k: after[k] for k in change}})
    doc.setModified(True)
    shown = {k: (_opacity_pct(node) if k == "opacity" else after[k]) for k in change}
    return {"id": _node_id(node), "changed": shown,
            "text": f"Layer {after['name']!r}: " + ", ".join(f"{k}={v}" for k, v in shown.items()) + "."}


def op_layer_move(args):
    doc = _doc(args)
    node = _node(doc, args.get("layer"), allow_active=False)
    direction = args.get("to")
    if direction in ("up", "down"):
        if any(args.get(k) for k in ("above", "below", "position")):
            raise RuleError("give either to ('up'/'down') or one of above, below, position.")
        parent = node.parentNode()
        kids = list(parent.childNodes())
        idx = next(i for i, k in enumerate(kids) if k == node)
        target = idx + 1 if direction == "up" else idx - 1
        if target < 0 or target >= len(kids):
            return {"text": f"Layer {node.name()!r} is already at the {'top' if direction == 'up' else 'bottom'} "
                            "of its group; nothing moved."}
        index = target
    elif direction not in (None, ""):
        raise RuleError("to must be 'up' or 'down'.")
    else:
        parent, index = _target_position(doc, args, moving=node)
        if parent is None:
            raise RuleError("say where to: to ('up'/'down'), above (layer), below (layer) or position "
                            "('top'/'bottom').")
    was_active = doc.activeNode() == node
    if not node.remove():
        raise RuleError(f"Krita refused to move layer {node.name()!r}.")
    steps = 1 + _place(parent, node, index)
    doc.waitForDone()
    if was_active:
        doc.setActiveNode(node)
    _krita_steps(doc, f"move layer {node.name()!r}", steps)
    order = [k.name() for k in reversed(parent.childNodes())]
    return {"id": _node_id(node), "siblings_top_first": order,
            "text": f"Moved {node.name()!r}; order in its group, top first: {', '.join(order)}."}


def op_layer_select(args):
    doc = _doc(args)
    node = _node(doc, args.get("layer"), allow_active=False)
    doc.setActiveNode(node)
    doc.waitForDone()
    return {"id": _node_id(node), "text": f"Layer {node.name()!r} is now the active layer."}


# =============================================================================
# drawing
# =============================================================================

def _point(value, what):
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise RuleError(f"{what} must be [x, y].")
    return QPointF(as_number(value[0], f"{what}[0]"), as_number(value[1], f"{what}[1]"))


def _points(value, what, minimum):
    if not isinstance(value, list) or len(value) < minimum:
        raise RuleError(f"{what} needs at least {minimum} points as [[x, y], ...].")
    if len(value) > MAX_POINTS:
        raise RuleError(f"{what} has more than {MAX_POINTS} points.")
    return [_point(p, f"{what}[{i}]") for i, p in enumerate(value)]


def _shape_path(shape: dict, label: str) -> tuple[QPainterPath, bool, int]:
    """Return (path, closed, point count)."""
    kind = shape.get("type")
    path = QPainterPath()
    if kind == "rect":
        x, y = as_number(shape.get("x"), f"{label}.x"), as_number(shape.get("y"), f"{label}.y")
        w = as_number(shape.get("width"), f"{label}.width", 0)
        h = as_number(shape.get("height"), f"{label}.height", 0)
        radius = as_number(shape.get("radius", 0), f"{label}.radius", 0)
        if radius > 0:
            path.addRoundedRect(QRectF(x, y, w, h), radius, radius)
        else:
            path.addRect(QRectF(x, y, w, h))
        return path, True, 4
    if kind == "ellipse":
        if "cx" in shape:
            cx, cy = as_number(shape.get("cx"), f"{label}.cx"), as_number(shape.get("cy"), f"{label}.cy")
            rx = as_number(shape.get("rx", shape.get("r")), f"{label}.rx", 0)
            ry = as_number(shape.get("ry", shape.get("r", shape.get("rx"))), f"{label}.ry", 0)
            path.addEllipse(QPointF(cx, cy), rx, ry)
        else:
            path.addEllipse(QRectF(as_number(shape.get("x"), f"{label}.x"), as_number(shape.get("y"), f"{label}.y"),
                                   as_number(shape.get("width"), f"{label}.width", 0),
                                   as_number(shape.get("height"), f"{label}.height", 0)))
        return path, True, 4
    if kind == "line":
        path.moveTo(as_number(shape.get("x1"), f"{label}.x1"), as_number(shape.get("y1"), f"{label}.y1"))
        path.lineTo(as_number(shape.get("x2"), f"{label}.x2"), as_number(shape.get("y2"), f"{label}.y2"))
        return path, False, 2
    if kind in ("polyline", "polygon"):
        pts = _points(shape.get("points"), f"{label}.points", 2 if kind == "polyline" else 3)
        if kind == "polygon":
            path.addPolygon(QPolygonF(pts))
            path.closeSubpath()
        else:
            path.moveTo(pts[0])
            for p in pts[1:]:
                path.lineTo(p)
        return path, kind == "polygon", len(pts)
    if kind == "path":
        commands = parse_svg_path(shape.get("d"))
        closed = False
        for c in commands:
            if c[0] == "M":
                path.moveTo(c[1], c[2])
            elif c[0] == "L":
                path.lineTo(c[1], c[2])
            elif c[0] == "C":
                path.cubicTo(c[1], c[2], c[3], c[4], c[5], c[6])
            elif c[0] == "Q":
                path.quadTo(c[1], c[2], c[3], c[4])
            elif c[0] == "Z":
                path.closeSubpath()
                closed = True
        return path, closed, len(commands)
    raise RuleError(f"{label}.type must be rect, ellipse, line, polyline, polygon or path, got {kind!r}.")


def op_draw_shapes(args):
    doc = _doc(args)
    node = _paint_layer(doc, args.get("layer"))
    shapes = args.get("shapes")
    if not isinstance(shapes, list) or not shapes:
        raise RuleError("shapes must be a non-empty list.")
    if len(shapes) > MAX_SHAPES:
        raise RuleError(f"at most {MAX_SHAPES} shapes per call.")
    antialias = args.get("antialias", True) is not False
    plans = []
    total = 0
    area = QRectF()
    for i, shape in enumerate(shapes):
        label = f"shapes[{i}]"
        if not isinstance(shape, dict):
            raise RuleError(f"{label} must be an object.")
        path, closed, count = _shape_path(shape, label)
        total += count
        if total > MAX_POINTS:
            raise RuleError(f"more than {MAX_POINTS} points in one call.")
        stroke, fill = shape.get("stroke"), shape.get("fill")
        if stroke is None and fill is None:
            stroke = "#000000"
        width = as_number(shape.get("stroke_width", 2), f"{label}.stroke_width", 0.1, 2000)
        pen = None
        if stroke is not None:
            pen = QPen(_color(stroke, f"{label}.stroke"), width)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        brush = QBrush(_color(fill, f"{label}.fill")) if fill is not None and closed else None
        if fill is not None and not closed:
            raise RuleError(f"{label} is an open {shape.get('type')}; fill needs a closed shape (polygon, rect, "
                            "ellipse or a path ending in Z).")
        opacity = as_number(shape.get("opacity", 1), f"{label}.opacity", 0, 1)
        grow = (width / 2 + 2) if pen is not None else 2
        area = area.united(path.boundingRect().adjusted(-grow, -grow, grow, grow))
        plans.append((path, pen, brush, opacity))
    rect = area.toAlignedRect().intersected(_doc_rect(doc))
    if rect.isEmpty():
        raise RuleError(f"all shapes lie outside the document ({doc.width()} x {doc.height()}).")

    def draw(p: QPainter):
        p.setRenderHint(QPainter.RenderHint.Antialiasing, antialias)
        for path, pen, brush, opacity in plans:
            p.setOpacity(opacity)
            p.setPen(pen if pen is not None else Qt.PenStyle.NoPen)
            p.setBrush(brush if brush is not None else Qt.BrushStyle.NoBrush)
            p.drawPath(path)

    undoable = _paint(doc, node, rect, f"draw {len(plans)} shape(s)", draw)
    return {"layer": _node_id(node), "area": _bounds(rect),
            "text": f"Drew {len(plans)} shape(s) on {node.name()!r} in area {_bounds(rect)}{_undo_note(undoable)}."}


def op_draw_text(args):
    doc = _doc(args)
    node = _paint_layer(doc, args.get("layer"))
    text = args.get("text")
    if not isinstance(text, str) or not text:
        raise RuleError("text is required.")
    if len(text) > MAX_TEXT_CHARS:
        raise RuleError(f"text is longer than {MAX_TEXT_CHARS} characters.")
    x, y = as_number(args.get("x"), "x"), as_number(args.get("y"), "y")
    size = as_number(args.get("size", 32), "size", 1, 2000)
    color = _color(args.get("color", "#000000"), "color")
    font = QFont(str(args["font"])) if args.get("font") else QFont()
    font.setPixelSize(max(1, round(size)))
    font.setBold(args.get("bold") is True)
    font.setItalic(args.get("italic") is True)
    align_name = args.get("align", "left")
    aligns = {"left": Qt.AlignmentFlag.AlignLeft, "center": Qt.AlignmentFlag.AlignHCenter,
              "right": Qt.AlignmentFlag.AlignRight}
    if align_name not in aligns:
        raise RuleError("align must be left, center or right.")
    flags = int(aligns[align_name].value) | int(Qt.AlignmentFlag.AlignTop.value)
    metrics = QFontMetricsF(font)
    box_w = args.get("width")
    if box_w is not None:
        box_w = as_number(box_w, "width", 1, 100000)
        flags |= int(Qt.TextFlag.TextWordWrap.value)
    else:
        box_w = max(metrics.horizontalAdvance(line) for line in text.split("\n")) + 2
    bound = metrics.boundingRect(QRectF(x, y, box_w, 1e6), flags, text)
    box = QRectF(x, y, box_w, bound.height())
    rect = box.adjusted(-size / 4 - 2, -size / 4 - 2, size / 4 + 2, size / 4 + 2).toAlignedRect() \
        .intersected(_doc_rect(doc))
    if rect.isEmpty():
        raise RuleError(f"the text box lies outside the document ({doc.width()} x {doc.height()}).")

    def draw(p: QPainter):
        p.setFont(font)
        p.setPen(color)
        p.drawText(box, flags, text)

    undoable = _paint(doc, node, rect, "draw text", draw)
    family = QFontInfo(font).family()
    box_list = [round(box.x()), round(box.y()), round(box.width()), round(box.height())]
    return {"layer": _node_id(node), "box": box_list, "font": family,
            "text": f"Wrote {len(text)} character(s) in {family} {size:g}px on {node.name()!r}, text box {box_list}"
                    f"{_undo_note(undoable)}."}


def op_fill(args):
    doc = _doc(args)
    node = _paint_layer(doc, args.get("layer"))
    rect = _rect_arg(doc, args)
    mode = args.get("mode", "over")
    if mode not in ("over", "replace"):
        raise RuleError("mode must be 'over' (paint on top) or 'replace' (overwrite, alpha included).")
    gradient = args.get("gradient")
    if (args.get("color") is None) == (gradient is None):
        raise RuleError("give exactly one of color or gradient.")
    if gradient is not None:
        if not isinstance(gradient, dict):
            raise RuleError("gradient must be an object with from, to and stops.")
        start, end = _point(gradient.get("from"), "gradient.from"), _point(gradient.get("to"), "gradient.to")
        stops = gradient.get("stops")
        if not isinstance(stops, list) or len(stops) < 2:
            raise RuleError("gradient.stops needs at least two [offset, '#rrggbb'] pairs.")
        grad = QLinearGradient(start, end)
        for i, stop in enumerate(stops):
            if not isinstance(stop, (list, tuple)) or len(stop) != 2:
                raise RuleError(f"gradient.stops[{i}] must be [offset 0..1, colour].")
            grad.setColorAt(as_number(stop[0], f"gradient.stops[{i}][0]", 0, 1),
                            _color(stop[1], f"gradient.stops[{i}][1]"))
        brush = QBrush(grad)
        what = "a linear gradient"
    else:
        brush = QBrush(_color(args.get("color"), "color"))
        what = args.get("color")

    def draw(p: QPainter):
        if mode == "replace":
            p.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
        p.fillRect(QRectF(rect), brush)

    undoable = _paint(doc, node, rect, "fill", draw)
    return {"layer": _node_id(node), "area": _bounds(rect),
            "text": f"Filled {_bounds(rect)} of {node.name()!r} with {what} ({mode}){_undo_note(undoable)}."}


def op_erase_rect(args):
    doc = _doc(args)
    node = _paint_layer(doc, args.get("layer"))
    rect = _rect_arg(doc, args, default_full=False)
    before = bytes(node.pixelData(rect.x(), rect.y(), rect.width(), rect.height()))
    undoable = _commit_pixels(doc, node, rect, before, bytes(len(before)), "erase")
    return {"layer": _node_id(node), "area": _bounds(rect),
            "text": f"Erased {_bounds(rect)} on {node.name()!r} to transparent{_undo_note(undoable)}."}


def op_paste_image(args):
    doc = _doc(args)
    node = _paint_layer(doc, args.get("layer"))
    path = check_path(args.get("path"), must_exist=True, extensions=PASTE_EXTENSIONS, what="path")
    if os.path.getsize(path) > MAX_PASTE_BYTES:
        raise RuleError(f"{path} is larger than {MAX_PASTE_BYTES >> 20} MB.")
    img = QImage(path)
    if img.isNull():
        raise RuleError(f"{path} is not a readable image.")
    if img.width() * img.height() > MAX_PASTE_PIXELS:
        raise RuleError(f"{path} has more than {MAX_PASTE_PIXELS:,} pixels.")
    x, y = as_number(args.get("x", 0), "x"), as_number(args.get("y", 0), "y")
    w, h = float(img.width()), float(img.height())
    if args.get("scale") is not None:
        s = as_number(args["scale"], "scale", 0.001, 100)
        w, h = w * s, h * s
    if args.get("width") is not None or args.get("height") is not None:
        if args.get("width") is not None and args.get("height") is not None:
            w, h = as_number(args["width"], "width", 1), as_number(args["height"], "height", 1)
        elif args.get("width") is not None:
            nw = as_number(args["width"], "width", 1)
            w, h = nw, h * nw / w
        else:
            nh = as_number(args["height"], "height", 1)
            w, h = w * nh / h, nh
    opacity = as_number(args.get("opacity", 1), "opacity", 0, 1)
    target = QRectF(x, y, w, h)
    rect = target.toAlignedRect().intersected(_doc_rect(doc))
    if rect.isEmpty():
        raise RuleError(f"the image would land outside the document ({doc.width()} x {doc.height()}).")

    def draw(p: QPainter):
        p.setOpacity(opacity)
        p.drawImage(target, img)

    undoable = _paint(doc, node, rect, "paste image", draw)
    return {"layer": _node_id(node), "area": [round(x), round(y), round(w), round(h)],
            "text": f"Pasted {os.path.basename(path)} ({img.width()} x {img.height()}) onto {node.name()!r} at "
                    f"({x:g}, {y:g}) size {w:.0f} x {h:.0f}{_undo_note(undoable)}."}


# =============================================================================
# filters, selection, undo, actions, script
# =============================================================================

def _jsonable(value):
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    return str(value)


def op_filters(args):
    name = args.get("name")
    if name:
        f = app().filter(str(name))
        if f is None:
            raise RuleError(f"Krita has no filter {name!r}; call krita_filters without a name for the list.")
        cfg = f.configuration()
        props = _jsonable(cfg.properties()) if cfg is not None else {}
        return {"name": name, "properties": props,
                "text": f"Filter {name!r} default properties: {props}"}
    names = sorted(app().filters())
    return {"filters": names, "text": f"{len(names)} filters: {', '.join(names)}"}


def op_filter(args):
    doc = _doc(args)
    name = args.get("name")
    if not isinstance(name, str) or not name:
        raise RuleError("name is required; krita_filters lists them.")
    f = app().filter(name)
    if f is None:
        raise RuleError(f"Krita has no filter {name!r}; krita_filters lists them.")
    node = _paint_layer(doc, args.get("layer"))
    rect = _rect_arg(doc, args)
    props = args.get("properties") or {}
    if not isinstance(props, dict):
        raise RuleError("properties must be an object.")
    cfg = f.configuration()
    if props:
        known = cfg.properties() if cfg is not None else {}
        unknown = [k for k in props if k not in known]
        if unknown:
            raise RuleError(f"filter {name!r} has no propert{'y' if len(unknown) == 1 else 'ies'} "
                            f"{', '.join(unknown)}; known: {', '.join(sorted(known)) or '(none)'}.")
        for k, v in props.items():
            cfg.setProperty(k, v)
        f.setConfiguration(cfg)
    if not f.startFilter(node, rect.x(), rect.y(), rect.width(), rect.height()):
        raise RuleError(f"Krita could not start filter {name!r} on {node.name()!r}.")
    doc.waitForDone()
    doc.refreshProjection()
    doc.waitForDone()
    _krita_steps(doc, f"filter {name}", 1)
    return {"layer": _node_id(node), "area": _bounds(rect),
            "text": f"Applied filter {name!r} to {node.name()!r} in {_bounds(rect)}."}


def op_selection(args):
    doc = _doc(args)
    mode = args.get("mode")
    # Measured on 6.0.4: Document.setSelection pushes one Krita undo command, so it is journaled.
    if mode == "none":
        if doc.selection() is None:
            return {"selection": None, "text": "There was no selection; nothing changed."}
        doc.setSelection(None)
        doc.waitForDone()
        _krita_steps(doc, "deselect", 1)
        return {"selection": None, "text": "Selection cleared."}
    if mode == "all":
        sel = Selection()
        sel.select(0, 0, doc.width(), doc.height(), 255)
    elif mode == "invert":
        current = doc.selection()
        if current is None:
            raise RuleError("there is no selection to invert.")
        sel = current.duplicate()
        sel.invert()
    elif mode in ("rect", "ellipse"):
        rect = _rect_arg(doc, {"rect": [args.get("x"), args.get("y"), args.get("width"), args.get("height")]})
        sel = Selection()
        if mode == "rect":
            sel.select(rect.x(), rect.y(), rect.width(), rect.height(), 255)
        else:
            full = QRect(as_int(args.get("x"), "x"), as_int(args.get("y"), "y"),
                         as_int(args.get("width"), "width", 1), as_int(args.get("height"), "height", 1))
            mask = QImage(rect.width(), rect.height(), QImage.Format.Format_Grayscale8)
            mask.fill(0)
            p = QPainter(mask)
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(255, 255, 255))
            p.translate(-rect.x(), -rect.y())
            p.drawEllipse(QRectF(full))
            p.end()
            ptr = mask.constBits()
            ptr.setsize(mask.sizeInBytes())
            raw = bytes(ptr)
            stride = mask.bytesPerLine()
            data = b"".join(raw[r * stride: r * stride + rect.width()] for r in range(rect.height()))
            sel.setPixelData(data, rect.x(), rect.y(), rect.width(), rect.height())
    else:
        raise RuleError("mode must be rect, ellipse, all, none or invert.")
    doc.setSelection(sel)
    doc.waitForDone()
    _krita_steps(doc, f"select {mode}", 1)
    current = doc.selection()
    box = [current.x(), current.y(), current.width(), current.height()] if current is not None else None
    return {"selection": box, "text": f"Selection set ({mode}); bounding box {box}."}


def _trigger(name: str) -> None:
    action = app().action(name)
    if action is None:
        raise RuleError(f"Krita has no action {name!r}.")
    action.trigger()


def _restore_pixels(doc, entry, *, undo: bool) -> str:
    node = _node(doc, entry["node"], allow_active=False)
    x, y, w, h = entry["rect"]
    current = bytes(node.pixelData(x, y, w, h))
    if undo:
        if hashlib.sha1(current).hexdigest() != entry["after_sha"]:
            raise RuleError(f"the pixels of {node.name()!r} in {entry['rect']} changed after '{entry['label']}' "
                            "(someone painted there), so the bridge will not overwrite them; use Krita's own "
                            "undo history instead.")
        entry["after"] = current
        node.setPixelData(entry["before"], x, y, w, h)
    else:
        if current != entry["before"]:
            raise RuleError(f"the pixels of {node.name()!r} changed since the undo, so redo is refused.")
        node.setPixelData(entry["after"], x, y, w, h)
    doc.setModified(True)
    doc.refreshProjection()
    doc.waitForDone()
    return node.name()


def op_undo(args):
    doc = _doc(args)
    journal = _journal(doc)
    if not journal.done:
        _trigger("edit_undo")
        doc.waitForDone()
        return {"text": "Nothing from krita-mcp left to undo; triggered one step of Krita's own Undo."}
    entry = journal.done[-1]
    kind = entry["kind"]
    if kind == "barrier":
        journal.done.pop()
        raise RuleError(f"'{entry['label']}' was too large to snapshot and cannot be undone by the bridge.")
    if kind == "pixels":
        _restore_pixels(doc, entry, undo=True)
    elif kind == "props":
        node = _node(doc, entry["node"], allow_active=False)
        _apply_props(node, entry["before"])
        doc.refreshProjection()
        doc.waitForDone()
    elif kind == "krita":
        for _ in range(entry["steps"]):
            _trigger("edit_undo")
            doc.waitForDone()
    journal.done.pop()
    journal.undone.append(entry)
    return {"undone": entry["label"], "text": f"Undid '{entry['label']}'."}


def op_redo(args):
    doc = _doc(args)
    journal = _journal(doc)
    if not journal.undone:
        _trigger("edit_redo")
        doc.waitForDone()
        return {"text": "Nothing from krita-mcp left to redo; triggered one step of Krita's own Redo."}
    entry = journal.undone[-1]
    kind = entry["kind"]
    if kind == "pixels":
        _restore_pixels(doc, entry, undo=False)
    elif kind == "props":
        node = _node(doc, entry["node"], allow_active=False)
        _apply_props(node, entry["after"])
        doc.refreshProjection()
        doc.waitForDone()
    elif kind == "krita":
        for _ in range(entry["steps"]):
            _trigger("edit_redo")
            doc.waitForDone()
    journal.undone.pop()
    journal.done.append(entry)
    return {"redone": entry["label"], "text": f"Redid '{entry['label']}'."}


def op_actions(args):
    return {"actions": {k: v[0] for k, v in ACTIONS.items()}}


def op_action(args):
    name = args.get("name")
    if name not in ACTIONS:
        raise RuleError(f"action {name!r} is not on the allow-list; allowed: {', '.join(ACTIONS)}.")
    _, steps = ACTIONS[name]
    if steps == "undo":
        return op_undo(args)
    if steps == "redo":
        return op_redo(args)
    doc = app().activeDocument()
    if doc is None and steps is not None:
        raise RuleError("No document is active in Krita.")
    action = app().action(name)
    if action is None:
        raise RuleError(f"Krita has no action {name!r} in this version.")
    if not action.isEnabled():
        raise RuleError(f"action {name!r} is not available right now (for example nothing to merge or no "
                        "selection).")
    action.trigger()
    if doc is not None:
        doc.waitForDone()
        doc.refreshProjection()
        doc.waitForDone()
        if steps:
            _krita_steps(doc, name, steps)
    state = f" (now {'on' if action.isChecked() else 'off'})" if action.isCheckable() else ""
    return {"text": f"Triggered {name}{state}."}


SCRIPT_OFF = ("krita_run_script is off. It runs arbitrary Python inside Krita with the user's full rights, so it "
              "is only available when Krita itself was started with KRITA_MCP_ALLOW_SCRIPT=1 in its environment "
              "(for example: KRITA_MCP_ALLOW_SCRIPT=1 krita); ask the user to do that if a task really needs it.")


def op_run_script(args):
    if not script_enabled():
        raise RuleError(SCRIPT_OFF)
    code = args.get("code")
    if not isinstance(code, str) or not code.strip():
        raise RuleError("code is required.")
    if len(code) > MAX_SCRIPT_CHARS:
        raise RuleError(f"code is longer than {MAX_SCRIPT_CHARS} characters.")
    out = io.StringIO()
    namespace = {"__name__": "__krita_mcp__", "Krita": Krita, "krita": krita_module,
                 "doc": app().activeDocument(), "result": None}
    failed = False
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        try:
            exec(compile(code, "<krita_run_script>", "exec"), namespace)
        except Exception:  # noqa: BLE001 - the traceback is the answer
            failed = True
            traceback.print_exc(file=out)
    # A script can change anything, including Krita's undo stack: the bridge journal no longer matches it.
    _forget_all_journals()
    text = out.getvalue()
    if len(text) > MAX_SCRIPT_OUTPUT:
        text = "...(cut)...\n" + text[-MAX_SCRIPT_OUTPUT:]
    result = namespace.get("result")
    return {"output": text, "result": _jsonable(result) if result is not None else None, "failed": failed}


OPS = {
    "status": op_status,
    "document_new": op_document_new,
    "document_open": op_document_open,
    "document_select": op_document_select,
    "document_save": op_document_save,
    "document_export": op_document_export,
    "view": op_view,
    "pixel_info": op_pixel_info,
    "layers": op_layers,
    "layer_add": op_layer_add,
    "layer_remove": op_layer_remove,
    "layer_set": op_layer_set,
    "layer_move": op_layer_move,
    "layer_select": op_layer_select,
    "draw_shapes": op_draw_shapes,
    "draw_text": op_draw_text,
    "fill": op_fill,
    "erase_rect": op_erase_rect,
    "paste_image": op_paste_image,
    "filters": op_filters,
    "filter": op_filter,
    "selection": op_selection,
    "undo": op_undo,
    "redo": op_redo,
    "actions": op_actions,
    "action": op_action,
    "run_script": op_run_script,
}
