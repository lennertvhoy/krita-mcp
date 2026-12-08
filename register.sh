#!/usr/bin/env bash
# register.sh: register the `krita` MCP server with installed MCP-capable agent CLIs.
# Idempotent; prints one line per agent.
#
#   ./register.sh               register where missing
#   ./register.sh --dry-run     say what would happen, change nothing
#   ./register.sh --remove      unregister everywhere
#   ./register.sh --remove --dry-run
#
# Files edited directly (omp, cursor-agent, crush, OpenCode, and kilo on --remove) are backed up
# once per day as <file>.pre-krita-mcp-<date>.
set -uo pipefail

here="$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")"
NAME=krita
LAUNCHER="${KRITA_MCP_LAUNCHER:-$HOME/.local/bin/krita-mcp}"
dry=false
remove=false
for arg in "$@"; do
  case "$arg" in
    --dry-run) dry=true ;;
    --remove) remove=true ;;
    -h|--help) sed -n '2,11p' "$0"; exit 0 ;;
    *) echo "usage: $0 [--dry-run] [--remove]" >&2; exit 2 ;;
  esac
done

failures=0
line() { printf '%-13s %s\n' "$1:" "$2"; }
have() { command -v "$1" >/dev/null 2>&1; }
cli() {  # cli <agent> <command...>: run (or show) an agent's own mcp command
  local agent="$1"; shift
  if $dry; then
    line "$agent" "would run: $*"
    return 0
  fi
  local out
  if out="$(timeout 90 "$@" </dev/null 2>&1)"; then
    line "$agent" "$($remove && echo removed || echo registered) ($*)"
  else
    line "$agent" "FAILED: $* -> $(printf '%s' "$out" | tail -n 2 | tr '\n' ' ' | cut -c1-200)"
    failures=$((failures + 1))
  fi
}
jsonfile() {  # jsonfile <agent> <file> <key path> <entry json>: add/remove an entry in a JSON config file
  local agent="$1" file="$2" keypath="$3" entry="$4" out
  out="$(python3 "$here/mcp_json_entry.py" "$file" "$keypath" "$NAME" "$entry" \
         "$($remove && echo remove || echo add)" "$($dry && echo dry || echo apply)" 2>&1)"
  local rc=$?
  line "$agent" "$out"
  [[ $rc -eq 0 ]] || failures=$((failures + 1))
}
registered_in() {  # registered_in <file> <regex>
  [[ -f $1 ]] && grep -Eq "$2" "$1"
}
json_has() {  # json_has <file> <dotted key path>  (exit 0 when <path>.krita exists)
  [[ -f $1 ]] && python3 "$here/mcp_json_entry.py" "$1" "$2" "$NAME" '{}' has dry >/dev/null 2>&1
}

# agent, presence check, CLI add, CLI remove ----------------------------------------------------
do_cli_agent() {  # do_cli_agent <agent> <binary> <is-registered cmd> <add cmd> <remove cmd>
  local agent="$1" bin="$2" check="$3" add="$4" rm="$5"
  if ! have "$bin"; then line "$agent" "not installed"; return; fi
  if eval "$check"; then
    if $remove; then cli "$agent" $rm; else line "$agent" "already registered"; fi
  else
    if $remove; then line "$agent" "not registered"; else cli "$agent" $add; fi
  fi
}

# claude: avoid invoking unhydrated mise shims/wrappers (which hang downloading binaries in a fresh HOME)
is_mise_shim() {
  local p="$1"
  [[ -n $p && -e $p ]] || return 1
  [[ $p == */mise/shims/* || "$(readlink -f "$p" 2>/dev/null)" == */mise ]] && return 0
  grep -IqE '(^|[[:space:]])mise[[:space:]]|exec[[:space:]].*[[:space:]]claude([[:space:]]|$)' "$p" 2>/dev/null
}

claude_bin=claude
if ! $dry && have claude; then
  claude_path="$(command -v claude)"
  if is_mise_shim "$claude_path" || ! timeout 10 claude --version >/dev/null 2>&1; then
    newest="$(ls -d "${XDG_DATA_HOME:-$HOME/.local/share}"/mise/installs/claude/*/claude \
                    "${XDG_DATA_HOME:-$HOME/.local/share}"/mise/installs/claude/*/bin/claude \
                    "$HOME"/.local/share/mise/installs/claude/*/claude \
                    "$HOME"/.local/share/mise/installs/claude/*/bin/claude 2>/dev/null | sort -V | tail -n1)"
    if [[ -n $newest && -x $newest ]]; then
      claude_bin="$newest"
    else
      fallback=""
      while IFS= read -r cand; do
        is_mise_shim "$cand" && continue
        fallback="$cand"
        break
      done < <(type -ap claude 2>/dev/null || true)
      if [[ -n $fallback ]]; then
        claude_bin="$fallback"
      elif is_mise_shim "$claude_path"; then
        claude_bin=""
      fi
    fi
  fi
fi

if [[ -n $claude_bin ]]; then
  do_cli_agent claude "$claude_bin" "json_has $HOME/.claude.json mcpServers" \
    "$claude_bin mcp add --scope user $NAME -- $LAUNCHER" "$claude_bin mcp remove --scope user $NAME"
else
  line claude "not installed (unhydrated mise shim)"
fi
do_cli_agent codex codex "registered_in $HOME/.codex/config.toml '^\[mcp_servers\.$NAME\]'" \
  "codex mcp add $NAME -- $LAUNCHER" "codex mcp remove $NAME"

# gemini: the mise shim may have no version selected; fall back to the newest installed copy
gemini_bin=gemini
if ! $dry && have gemini && ! timeout 30 gemini --version >/dev/null 2>&1; then
  newest="$(ls -d "$HOME"/.local/share/mise/installs/gemini/*/node_modules/.bin/gemini 2>/dev/null | sort -V | tail -n1)"
  [[ -n $newest ]] && gemini_bin="$newest"
fi
do_cli_agent gemini "$gemini_bin" "json_has $HOME/.gemini/settings.json mcpServers" \
  "$gemini_bin mcp add -s user $NAME $LAUNCHER" "$gemini_bin mcp remove -s user $NAME"
do_cli_agent qwen qwen "json_has $HOME/.qwen/settings.json mcpServers" \
  "qwen mcp add -s user $NAME $LAUNCHER" "qwen mcp remove -s user $NAME"
do_cli_agent copilot copilot \
  "json_has $HOME/.copilot/mcp-config.json mcpServers || json_has $HOME/.copilot/config.json mcpServers" \
  "copilot mcp add $NAME -- $LAUNCHER" "copilot mcp remove $NAME"
do_cli_agent pi pi "json_has $HOME/.pi/agent/mcp.json mcpServers" \
  "pi mcp add $NAME -- $LAUNCHER" "pi mcp remove $NAME"

if have omp; then
  jsonfile omp "$HOME/.omp/agent/mcp.json" mcpServers "{\"command\": \"$LAUNCHER\"}"
else
  line omp "not installed"
fi

if have cursor-agent; then
  jsonfile cursor-agent "$HOME/.cursor/mcp.json" mcpServers "{\"command\": \"$LAUNCHER\"}"
  if $remove; then
    $dry && line cursor-agent "would run: cursor-agent mcp disable $NAME" \
         || timeout 60 cursor-agent mcp disable "$NAME" </dev/null >/dev/null 2>&1 || true
  else
    cli cursor-agent cursor-agent mcp enable "$NAME"
  fi
else
  line cursor-agent "not installed"
fi

# kilo CLI only provides add/list/auth/logout/debug (no `kilo mcp remove`), so --remove edits kilo.jsonc directly
kilo_cfg="${XDG_CONFIG_HOME:-$HOME/.config}/kilo/kilo.jsonc"
if $remove; then
  if ! have kilo && [[ ! -f $kilo_cfg ]]; then
    line kilo "not installed"
  elif registered_in "$kilo_cfg" "\"$NAME\"[[:space:]]*:[[:space:]]*\{"; then
    if json_has "$kilo_cfg" mcp; then
      jsonfile kilo "$kilo_cfg" mcp '{}'
    else
      line kilo "remove mcp.$NAME manually from $kilo_cfg (kilo CLI has no 'mcp remove' subcommand)"
    fi
  else
    line kilo "not registered"
  fi
else
  if ! have kilo; then
    line kilo "not installed"
  elif registered_in "$kilo_cfg" "\"$NAME\"[[:space:]]*:[[:space:]]*\{"; then
    line kilo "already registered"
  else
    cli kilo kilo mcp add "$NAME" -- "$LAUNCHER"
  fi
fi
do_cli_agent grok grok "registered_in $HOME/.grok/config.toml '^\[mcp_servers\.$NAME\]'" \
  "grok mcp add $NAME $LAUNCHER" "grok mcp remove $NAME"

if have crush; then
  jsonfile crush "$HOME/.config/crush/crush.json" mcp \
    "{\"type\": \"stdio\", \"command\": \"$LAUNCHER\", \"timeout\": 300}"
else
  line crush "not installed"
fi

if have opencode; then
  jsonfile opencode "$HOME/.config/opencode/opencode.json" mcp \
    "{\"type\": \"local\", \"command\": [\"$LAUNCHER\"], \"enabled\": true, \"timeout\": 300000}"
else
  line opencode "not installed"
fi

if [[ ! -x $LAUNCHER ]] && ! $remove; then
  echo "note: $LAUNCHER does not exist yet; run ./install.sh first" >&2
fi
exit $(( failures > 0 ? 1 : 0 ))
