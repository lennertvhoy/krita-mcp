#!/usr/bin/env python3
"""Read or set `[python] enable_agent_bridge` in a kritarc without disturbing anything else.

  kritarc_switch.py get <kritarc>            prints true / false / unset
  kritarc_switch.py set <kritarc> true|false

kritarc is a KConfig INI file whose keys are case-sensitive, so this edits lines
in place instead of round-tripping through configparser.
"""

from __future__ import annotations

import os
import sys
import tempfile

KEY = "enable_agent_bridge"
SECTION = "[python]"


def get(lines: list[str]) -> str:
    in_section = False
    for line in lines:
        s = line.strip()
        if s.startswith("["):
            in_section = s == SECTION
        elif in_section and s.split("=", 1)[0].strip() == KEY:
            return s.split("=", 1)[1].strip().lower() if "=" in s else "unset"
    return "unset"


def set_value(lines: list[str], value: str) -> list[str]:
    out = list(lines)
    start = next((i for i, line in enumerate(out) if line.strip() == SECTION), None)
    if start is None:
        if out and out[-1].strip():
            out.append("")
        out += [SECTION, f"{KEY}={value}"]
        return out
    end = next((i for i in range(start + 1, len(out)) if out[i].strip().startswith("[")), len(out))
    for i in range(start + 1, end):
        if out[i].split("=", 1)[0].strip() == KEY:
            out[i] = f"{KEY}={value}"
            return out
    insert = end
    while insert > start + 1 and not out[insert - 1].strip():
        insert -= 1
    out.insert(insert, f"{KEY}={value}")
    return out


def main(argv: list[str]) -> int:
    if len(argv) < 3 or argv[1] not in ("get", "set") or (argv[1] == "set" and argv[3:4] not in (["true"], ["false"])):
        print(__doc__, file=sys.stderr)
        return 2
    path = argv[2]
    try:
        with open(path, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except FileNotFoundError:
        lines = []
    if argv[1] == "get":
        print(get(lines))
        return 0
    new = set_value(lines, argv[3])
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".kritarc.", dir=os.path.dirname(os.path.abspath(path)))
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write("\n".join(new) + "\n")
    if os.path.exists(path):
        os.chmod(tmp, os.stat(path).st_mode & 0o777)
    os.replace(tmp, path)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
