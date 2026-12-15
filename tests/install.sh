#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/.."
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
if [[ "${1:-}" == --offline ]]; then
    export UV_OFFLINE=1
    export UV_CACHE_DIR="${UV_CACHE_DIR:-$HOME/.cache/uv}"
    export UV_PYTHON_INSTALL_DIR="${UV_PYTHON_INSTALL_DIR:-$HOME/.local/share/uv/python}"
    command -v uv >/dev/null
    export COLAB_AGENT_PRIVATE_UV=0
else
    export COLAB_AGENT_PRIVATE_UV=1
fi
export HOME="$tmp/new Mac 测试"
export CODEX_HOME="$HOME/.codex"
mkdir -p "$CODEX_HOME"
printf 'keep prior instructions\n' > "$CODEX_HOME/AGENTS.md"
bash install.command --no-login
cp "$CODEX_HOME/AGENTS.md" "$tmp/first"
bash install.command --no-login
cmp "$CODEX_HOME/AGENTS.md" "$tmp/first"
grep 'keep prior instructions' "$tmp/first"
test "$(grep -c 'colab-agent:start' "$tmp/first")" = 1
bash verify.command --offline
test -f "$CODEX_HOME/skills/colab-agent/SKILL.md"
echo "clean install + reinstall OK"
