#!/usr/bin/env python3
"""Add, remove or test one MCP server entry in an agent's JSON config file.

  mcp_json_entry.py <file> <section> <name> <entry-json> add|remove|has dry|apply

<section> is a dotted key path (for example `mcpServers` or `mcp`). Prints one short
status phrase. `has` exits 0 when <section>.<name> exists. The file is rewritten
atomically with a once-per-day backup <file>.pre-krita-mcp-<YYYYMMDD>; a file that is
not plain JSON (comments) is refused rather than reformatted.
"""

from __future__ import annotations

import datetime
import json
import os
import shutil
import sys
import tempfile


def main(argv: list[str]) -> int:
    if len(argv) != 7:
        print(__doc__, file=sys.stderr)
        return 2
    path, section, name, entry_json, action, mode = argv[1:]
    dry = mode == "dry"
    data: dict = {}
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
        except json.JSONDecodeError as err:
            print(f"FAILED: {path} is not plain JSON ({err}); edit it by hand")
            return 1
    node = data
    for key in section.split("."):
        node = node.get(key) if isinstance(node, dict) else None
        if node is None:
            break
    present = isinstance(node, dict) and name in node
    if action == "has":
        print("present" if present else "absent")
        return 0 if present else 1
    if action == "add" and present:
        print("already registered")
        return 0
    if action == "remove" and not present:
        print("not registered")
        return 0
    if dry:
        print(f"would {'add' if action == 'add' else 'remove'} {section}.{name} in {path}")
        return 0
    if action == "add":
        parent = data
        for key in section.split("."):
            parent = parent.setdefault(key, {})
        parent[name] = json.loads(entry_json)
    else:
        node.pop(name)
    if os.path.exists(path):
        backup = f"{path}.pre-krita-mcp-{datetime.date.today():%Y%m%d}"
        if not os.path.exists(backup):
            shutil.copy2(path, backup)
    folder = os.path.dirname(os.path.abspath(path))
    os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".mcp-entry.", dir=folder)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    if os.path.exists(path):
        os.chmod(tmp, os.stat(path).st_mode & 0o777)
    os.replace(tmp, path)
    print(f"{'registered' if action == 'add' else 'removed'} ({section}.{name} in {path})")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
