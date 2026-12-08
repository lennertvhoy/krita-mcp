#!/usr/bin/env bash
# install.sh: install krita-mcp into the current user's Krita profile. Idempotent.
#
#   ./install.sh             link the plugin, enable it in kritarc (only while Krita is closed), link the launcher
#   ./install.sh --dry-run   say what would happen, change nothing
#   ./install.sh --remove    unlink plugin and launcher, disable the plugin in kritarc (while Krita is closed)
#
# Krita rewrites ~/.config/kritarc when it exits, so the plugin switch is only written while Krita is not
# running; otherwise the script prints what to do. Backups: <file>.pre-krita-mcp-<date> (once per day).
set -euo pipefail

here="$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")"
mode=install
case "${1:-}" in
  "") ;;
  --dry-run) mode=dry ;;
  --remove) mode=remove ;;
  --remove-dry-run) mode=remove-dry ;;
  -h|--help) sed -n '2,10p' "$0"; exit 0 ;;
  *) echo "usage: $0 [--dry-run|--remove|--remove-dry-run]" >&2; exit 2 ;;
esac
dry=false; [[ $mode == dry || $mode == remove-dry ]] && dry=true
removing=false; [[ $mode == remove || $mode == remove-dry ]] && removing=true

plugin_dir="$HOME/.local/share/krita/pykrita"
kritarc="${XDG_CONFIG_HOME:-$HOME/.config}/kritarc"
bin_dir="$HOME/.local/bin"
stamp="$(date +%Y%m%d)"

say() { printf '%s\n' "$*"; }
run() { if $dry; then say "  would run: $*"; else "$@"; fi; }

link() {  # link <target> <link path>
  local target="$1" path="$2"
  if [[ -L $path && "$(readlink -f "$path")" == "$(readlink -f "$target")" ]]; then
    say "ok      $path -> $target (already)"
  elif [[ -e $path || -L $path ]]; then
    say "SKIP    $path exists and is not our link; move it away first"
    return 1
  else
    say "link    $path -> $target"
    run mkdir -p "$(dirname "$path")"
    run ln -s "$target" "$path"
  fi
}

unlink_ours() {
  local path="$1"
  if [[ -L $path && "$(readlink -f "$path")" == "$here"/* ]]; then
    say "remove  $path"
    run rm -f "$path"
  elif [[ -e $path || -L $path ]]; then
    say "SKIP    $path is not our link; left alone"
  else
    say "ok      $path not present"
  fi
}

krita_running() { pgrep -u "$(id -u)" -x krita >/dev/null 2>&1; }

set_switch() {  # set_switch true|false
  local value="$1"
  if krita_running; then
    say "WAIT    Krita is running, so $kritarc is not touched (Krita rewrites it on exit)."
    say "        Either close Krita and run this again, or in Krita: Settings > Configure Krita >"
    say "        Python Plugin Manager > tick/untick 'Agent Bridge (krita-mcp)', then restart Krita."
    return 0
  fi
  local current
  current="$(python3 "$here/kritarc_switch.py" get "$kritarc" 2>/dev/null || true)"
  if [[ $current == "$value" ]]; then
    say "ok      [python] enable_agent_bridge=$value in $kritarc (already)"
    return 0
  fi
  say "set     [python] enable_agent_bridge=$value in $kritarc"
  if ! $dry; then
    if [[ -f $kritarc && ! -e $kritarc.pre-krita-mcp-$stamp ]]; then
      cp -p "$kritarc" "$kritarc.pre-krita-mcp-$stamp"
      say "backup  $kritarc.pre-krita-mcp-$stamp"
    fi
    python3 "$here/kritarc_switch.py" set "$kritarc" "$value"
  fi
}

if $removing; then
  unlink_ours "$plugin_dir/agent_bridge"
  unlink_ours "$plugin_dir/agent_bridge.desktop"
  unlink_ours "$bin_dir/krita-mcp"
  set_switch false
  say "done. Agent registrations are separate: ./register.sh --remove"
  exit 0
fi

status=0
link "$here/pykrita/agent_bridge" "$plugin_dir/agent_bridge" || status=1
link "$here/pykrita/agent_bridge.desktop" "$plugin_dir/agent_bridge.desktop" || status=1
link "$here/krita-mcp" "$bin_dir/krita-mcp" || status=1
set_switch true
if krita_running; then
  say "note    Krita must be restarted once before the bridge listens (krita-mcp --check tells)."
fi
say "next    ./register.sh   (registers the krita server with every installed agent CLI)"
exit $status
