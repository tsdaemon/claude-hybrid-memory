#!/bin/sh
# Load the memory store in Codex and Antigravity: hooks, skills, the always-loaded layer, and `mem`
# on PATH. Run it from a checkout; safe to re-run. It never edits a file it does not own: it stops
# at an existing hooks file or global instructions file that is not its own.
set -eu
root=$(cd "$(dirname "$0")/.." && pwd -P)
store="$HOME/.claude/memory"
[ -d "$store" ] || { echo "no store at $store" >&2; exit 1; }

link() { # link <target> <path>
  mkdir -p "$(dirname "$2")"
  if [ -e "$2" ] && [ ! -L "$2" ] && [ -s "$2" ]; then
    echo "$2 exists and is not a link: merge it by hand" >&2
    exit 1
  fi
  ln -sfn "$1" "$2"
}
write() { # write <path>, content on stdin
  mkdir -p "$(dirname "$1")"
  if [ -s "$1" ] && ! grep -q mem-agent "$1"; then
    echo "$1 exists and has other hooks: merge it by hand" >&2
    exit 1
  fi
  cat >"$1"
}

mkdir -p "$HOME/.local/bin"
printf '#!/bin/sh\nexec "%s/bin/mem" "$@"\n' "$root" >"$HOME/.local/bin/mem"
chmod 755 "$HOME/.local/bin/mem"
for s in "$root"/skills/*/; do link "${s%/}" "$HOME/.agents/skills/$(basename "$s")"; done
link "$store/ALWAYS.md" "$HOME/.codex/AGENTS.md"
link "$store/ALWAYS.md" "$HOME/.gemini/AGENTS.md"

a="$root/bin/mem-agent"
write "$HOME/.codex/hooks.json" <<EOF
{
  "hooks": {
    "SessionStart": [{ "matcher": "startup|resume|clear|compact", "hooks": [{ "type": "command", "command": "'$a' codex session-start", "timeout": 60, "statusMessage": "Loading memory" }] }],
    "UserPromptSubmit": [{ "hooks": [{ "type": "command", "command": "'$a' codex prompt", "timeout": 15 }] }],
    "PostToolUse": [{ "matcher": "^(Bash|apply_patch)$", "hooks": [{ "type": "command", "command": "'$a' codex post-tool", "timeout": 10, "async": true }] }],
    "Stop": [{ "hooks": [{ "type": "command", "command": "'$a' codex stop", "timeout": 15 }] }]
  }
}
EOF
write "$HOME/.gemini/config/hooks.json" <<EOF
{
  "hybrid-memory": {
    "SessionStart": [{ "type": "command", "command": "'$a' antigravity session-start", "timeout": 60 }],
    "PreInvocation": [{ "type": "command", "command": "'$a' antigravity prompt", "timeout": 15 }],
    "PostToolUse": [{ "matcher": "run_command|read_file|view_file|write_file|edit_file|write_to_file|replace_file_content", "hooks": [{ "type": "command", "command": "'$a' antigravity post-tool", "timeout": 10 }] }],
    "Stop": [{ "type": "command", "command": "'$a' antigravity stop", "timeout": 15 }]
  }
}
EOF
# Codex's sandbox keeps writes to the project: let them reach the store too, and nothing else.
c="$HOME/.codex/config.toml"
touch "$c"
if ! grep -q '^\[sandbox_workspace_write\]' "$c"; then
  mkdir -p "$HOME/.cache/claude-hybrid-memory"
  printf '\n[sandbox_workspace_write]\nwritable_roots = ["%s", "%s.git", "%s"]\n' \
    "$store" "$store" "$HOME/.cache/claude-hybrid-memory" >>"$c"
elif ! grep -q "$store" "$c"; then
  echo "add $store, $store.git and ~/.cache/claude-hybrid-memory to writable_roots in $c" >&2
fi
echo '{}' | CLAUDE_PROJECT_DIR="$HOME" "$root/bin/mem" hook session-start >/dev/null
echo "memory is loaded by Codex and Antigravity; in Codex, trust the hooks once with /hooks"
