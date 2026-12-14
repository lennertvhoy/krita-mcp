# krita-mcp

A zero-dependency [Model Context Protocol (MCP)](https://modelcontextprotocol.io/) server and Krita 6 (Qt6) Python plugin (`agent_bridge`) that lets local AI coding agents inspect and edit documents in a running Krita instance over a private Unix socket.

**Why stdio + a private Unix socket beats localhost HTTP:** An HTTP server on `localhost` exposes your editor to any browser tab or local process that can reach the port, and requires token management to keep it locked down. Pairing MCP over stdio with an owner-only (`0600`) Unix domain socket delegates authentication directly to Linux file permissions, opens zero network ports, and fails cleanly when Krita is closed.

Example agent workflow against a running Krita window:

1. `krita_status` checks which document and layer are currently active.
2. `krita_view` renders a downscaled PNG of the canvas so the agent can inspect the artwork.
3. `krita_layer_add` creates a fresh paint layer above the background.
4. `krita_draw_shapes` and `krita_draw_text` paint vector callouts and labels onto the new layer.
5. `krita_view` verifies the visual result (or `krita_undo` reverts the edit immediately).
6. `krita_document_export` writes the finished PNG under `$HOME` or `/tmp`.

## Highlights

- **Zero third-party dependencies:** ~2,700 lines of pure Python standard library plus Krita's bundled Qt6/PyQt6, small enough to read and audit end to end.
- **26 focused `krita_*` tools:** Inspect status/pixels/layers, render PNG views, create/open/save/export documents, manage layer trees, draw vector/SVG shapes and text, fill/erase/paste images, apply filters, edit selections, run allow-listed Krita actions, and undo/redo.
- **Local-only safety model:** Communicates over a `0600` Unix domain socket (no TCP ports, no telemetry), restricts file I/O to `$HOME` and `/tmp`, enforces document/shape/image caps, exposes no quit/close tools, and keeps `krita_run_script` disabled unless explicitly opted in.
- **Predictable undo journal:** Bridges Krita's Python pixel-API undo gap with a per-document undo/redo journal and SHA-1 overwrite verification.
- **Idempotent setup:** Includes `--dry-run` and `--remove` install/registration scripts for Krita 6 and common MCP-capable agent CLIs.

## Architecture

```mermaid
flowchart LR
    CLI["MCP Client / Agent CLI"] -->|"JSON-RPC 2.0 (stdio)"| MCP["krita_mcp.py (stdlib)"]
    MCP -->|"JSON lines (Unix socket, 0600)"| BRIDGE["agent_bridge (QLocalServer)"]
    BRIDGE -->|"Sequential GUI-thread ops + undo journal"| KRITA["Running Krita 6 Instance"]
```

| File | Role |
|---|---|
| `pykrita/agent_bridge.desktop`, `pykrita/agent_bridge/` | Krita 6 Python plugin: `bridge.py` (`QLocalServer` on Qt's event loop), `ops.py` (document/layer/drawing/filter/undo operations), `rules.py` (shared validation rules, SVG path parser, size caps, action allow-list) |
| `krita_mcp.py`, `krita-mcp` | MCP stdio server (JSON-RPC 2.0, stdlib only) and portable launcher (`krita-mcp --check` pings the bridge) |
| `install.sh`, `kritarc_switch.py` | Symlinks plugin into `~/.local/share/krita/pykrita/` and launcher into `~/.local/bin/krita-mcp`, and toggles `[python] enable_agent_bridge` in `~/.config/kritarc` |
| `register.sh`, `mcp_json_entry.py` | Registers or unregisters the `krita` MCP server across installed MCP-capable agent CLIs |
| `tests/` | Pure-Python unit tests (fake Unix socket bridge, no Krita required) and an isolated headless integration test (`bwrap` + `Xvfb`) |

## Quick start

**Requirements:** Linux, **Krita 6** (Qt6 / PyQt6 Python plugin support), **Python 3.10+**. Optional for end-to-end tests: `bwrap` (bubblewrap) and `Xvfb`.

```bash
git clone https://github.com/lennertvhoy/krita-mcp.git
cd krita-mcp

./install.sh --dry-run   # preview symlinks and kritarc changes
./install.sh             # symlink plugin + launcher; updates kritarc ONLY while Krita is closed
```

If Krita was running during `./install.sh`, `~/.config/kritarc` is left untouched (Krita overwrites it on exit). Either close Krita and re-run `./install.sh`, or enable **Agent Bridge (krita-mcp)** under **Settings > Configure Krita > Python Plugin Manager**, then restart Krita once.

Verify the bridge is listening (ensure `~/.local/bin` is on your `PATH`, or invoke `./krita-mcp --check`):

```bash
krita-mcp --check
```

### Register with MCP clients

`./register.sh` registers the `krita` MCP server with supported agent CLIs detected on `PATH` (Claude Code, Codex CLI, Gemini CLI, Qwen Code, Copilot CLI, Cursor Agent, Kilo Code, Grok CLI, Crush, OpenCode, and smaller terminal agent CLIs (see `register.sh`)). Direct config edits are backed up once per day as `<file>.pre-krita-mcp-<YYYYMMDD>`.

```bash
./register.sh --dry-run  # preview without writing
./register.sh            # register with installed CLIs
```

Manual registration examples:

```bash
# Claude Code
claude mcp add --scope user krita -- ~/.local/bin/krita-mcp

# Codex CLI
codex mcp add krita -- ~/.local/bin/krita-mcp

# Gemini CLI
gemini mcp add -s user krita ~/.local/bin/krita-mcp
```

Generic JSON `mcpServers` entry (if your client does not expand `~`, use the full path; `/path/to/krita-mcp/krita-mcp` also works if running straight from a checkout):

```json
{
  "mcpServers": {
    "krita": {
      "command": "~/.local/bin/krita-mcp"
    }
  }
}
```

Override the socket path on both Krita and client sides via `KRITA_MCP_SOCKET` (default: `$XDG_RUNTIME_DIR/krita-mcp.sock`).

## Tools (26)

All tools are prefixed with `krita_`. Colours use `#rrggbb` or `#rrggbbaa`; coordinates are document pixels with top-left origin. Layers accept an ID (from `krita_layers`, or a unique 6+ char prefix) or exact name, defaulting to the active layer.

| Tool | What it does |
|---|---|
| `krita_status` | Krita version, open documents (index, name, path, size, colour model, modified), active document/layer, selection, undo depth |
| `krita_document_new` | New 8-bit RGBA document (width, height, name, resolution, background colour or `transparent`) |
| `krita_document_open` | Open an image file under `$HOME` or `/tmp` (import dialogs suppressed) |
| `krita_document_select` | Switch the active open document |
| `krita_document_save` | Save to the document's existing path only |
| `krita_document_export` | Export by extension under `$HOME` or `/tmp`; refuses overwrite unless `overwrite: true` |
| `krita_view` | Return a PNG of the document or a single layer as MCP image content (`max_size` default 1024, max 2048 px) |
| `krita_pixel_info` | Sample colour at `x, y` (composited image or single layer) |
| `krita_layers` | Layer tree top-to-bottom: id, name, type, visibility, opacity %, blend mode, locks, bounds |
| `krita_layer_add` | Add a `paint`, `group`, or `fill` layer relative to another layer or top/bottom |
| `krita_layer_remove`, `krita_layer_set`, `krita_layer_move`, `krita_layer_select` | Delete a layer; update name/visibility/opacity/blend mode/locks; reorder (`up`, `down`, `above`, `below`, `top`, `bottom`); set active layer |
| `krita_draw_shapes` | Draw `rect` (rounded), `ellipse`, `line`, `polyline`, `polygon`, or SVG `path` (`M L H V C S Q T Z`); stroke, width, fill, opacity, antialiased |
| `krita_draw_text` | Draw text at `x, y` with font, size, colour, bold, italic, alignment, and wrap width |
| `krita_fill` | Fill a layer or rectangle with a solid colour or linear gradient (`over` or `replace`) |
| `krita_erase_rect` | Clear a rectangle to transparent |
| `krita_paste_image` | Composite a PNG/JPEG/WebP/BMP/GIF onto a layer at `x, y` with scale/size and opacity |
| `krita_filters`, `krita_filter` | List filters or inspect a filter's properties; apply a filter with property overrides |
| `krita_selection` | Set selection: `rect`, `ellipse`, `all`, `none`, or `invert` |
| `krita_undo`, `krita_redo` | Revert or redo one tool call (falls back to native Krita undo/redo when the journal is empty) |
| `krita_action` | Allow-listed actions: zoom, view rotate/mirror, canvas-only, grids, rulers, merge down, flatten, duplicate layer, clear, selection ops, mirror/rotate image or layer |
| `krita_run_script` | Execute Python inside Krita; **disabled by default** unless Krita is launched with `KRITA_MCP_ALLOW_SCRIPT=1` |

## Safety rules and undo model

Rules are enforced inside `pykrita/agent_bridge/rules.py` and mirrored on the MCP server for clearer errors:

- **Private local transport:** Unix domain socket (`QLocalServer.SocketOption.UserAccessOption`, `chmod 0600`). A live socket from another Krita instance is never hijacked; a stale socket is replaced.
- **No destructive lifecycle tools:** No quit or close-document tool; `krita_action` uses a strict allow-list excluding quit, close, save, open, new, configure, and modal dialogs.
- **Path & resource bounds:** Symlink-resolved paths must stay under `$HOME` or `/tmp`. Caps: 16384 px/side and 100 MP per new document, 500 shapes / 20,000 points per call, 5,000 text characters, 64 MB / 64 MP per pasted image, 1 MB request payload, and 2048 px max `krita_view` long side.
- **`krita_run_script` opt-in:** Arbitrary Python execution runs with your user account's full privileges and clears the undo journal. Enable only for a dedicated session (`KRITA_MCP_ALLOW_SCRIPT=1 krita`) and close Krita when done.
- **Per-document undo journal:** Because Krita 6's Python pixel/property APIs (`Node.setPixelData`, `setOpacity`, `Filter.apply`, etc.) bypass Krita's native undo stack, `agent_bridge` snapshots replaced pixels (up to 48 MB/edit, 192 MB/document) and previous property values. `krita_undo` verifies a SHA-1 checksum before restoring pixels so manual edits are not silently overwritten.

## Status & limits

- **Verified environment:** Tested on Linux with **Krita 6.0.4** (Qt6 / PyQt6) and Python 3.10+. Pure-Python unit tests run in CI without Krita or X11.
- **Linux & Krita 6 only:** Uses Unix domain sockets and Qt6/PyQt6 APIs; Krita 5 (Qt5), macOS, and Windows are unsupported/untested.
- **Does not auto-launch Krita:** Krita must already be running with `agent_bridge` enabled; otherwise every tool returns a plain one-sentence error.
- **Native `Ctrl+Z` vs. `krita_undo`:** Pixel edits made via `setPixelData` are tracked by `agent_bridge`'s journal rather than Krita's native `Ctrl+Z` stack. If you paint manually between agent calls, undo via `krita_undo` immediately after an agent call rather than interleaving manual strokes.
- **Single-threaded GUI execution:** All bridge requests execute sequentially on Krita's main Qt thread; heavy filters or large canvases block subsequent calls until finished.
- **Integration test prerequisites:** The isolated end-to-end test suite requires `krita`, `bwrap`, and `Xvfb` (Krita 6.0.4 crashes under `QT_QPA_PLATFORM=offscreen` due to a null clipboard at startup). Note that some Krita 6.x builds (including 6.0.5) can stall inside the isolated `bwrap` + `Xvfb` + dummy D-Bus namespace without loading the Python plugin or opening the socket; in that case `tests.test_integration` skips cleanly once the startup timeout expires.

## Development & verification

```bash
# Pure-Python unit tests (27 tests, fake Unix socket bridge, no Krita required)
python3 -B -m unittest -v tests.test_krita_mcp

# Isolated end-to-end integration tests (2 tests, private headless Krita via bwrap + Xvfb)
python3 -B -m unittest -v tests.test_integration

# Syntax checks
bash -n install.sh register.sh krita-mcp
python3 -B -m py_compile krita_mcp.py kritarc_switch.py mcp_json_entry.py pykrita/agent_bridge/*.py tests/*.py
```

`tests/test_integration.py` never touches your running Krita instance or `~/.config`: `tests/private_krita.py` sandboxes Krita in `bubblewrap` with private tmpfs mounts, `--unshare-net`/`--unshare-ipc`/`--unshare-pid`, a temporary `HOME`/`XDG_*` tree, and a private `Xvfb` display.

Integration test controls and live verification:
- Override the startup timeout (default `150` seconds) via `KRITA_MCP_TEST_TIMEOUT=30` (useful on Krita 6.x builds where headless `bwrap`+`Xvfb` stalls before opening the socket).
- Skip the integration suite explicitly with `KRITA_MCP_SKIP_INTEGRATION=1`.
- Test Qt's offscreen platform instead of `Xvfb` with `KRITA_MCP_TEST_DISPLAY=offscreen`.
- Verify against a **running Krita instance** instead of the headless sandbox: enable **Agent Bridge** in Krita, then run `./krita-mcp --check` (or `KRITA_MCP_SOCKET=/path/to/krita-mcp.sock ./krita-mcp --check` if overridden).

## Uninstall

```bash
./register.sh --remove   # unregister from agent CLIs
./install.sh --remove    # unlink plugin/launcher and disable in kritarc (while Krita is closed)
```

## Further reading

- **[Building Zero-Dep MCP Servers](https://lennertvhoy.github.io/Lenny_Guides/local-ai/building-zero-dep-mcp-servers/):** design notes on stdlib-only JSON-RPC stdio bridges, Unix socket isolation, and explicit tool boundaries in *Lenny Guides*.
- **[lennertvhoy.github.io](https://lennertvhoy.github.io/):** guides, interactive labs, and companion local-AI tools.

## License

MIT: see [LICENSE](LICENSE).
