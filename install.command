#!/bin/bash
# macOS /bin/bash 3.2 compatible. Run from Terminal or double-click in Finder.
set -euo pipefail
umask 077
cd "$(dirname "$0")"
base="$HOME/.local/share/colab-agent"
launcher="$HOME/.local/bin/colab-agent"
codex="${CODEX_HOME:-$HOME/.codex}"
skill="$codex/skills/colab-agent"
login=1
global=1
project=""
reader=""
for arg in "$@"; do
    case "$arg" in
        --no-login) login=0 ;;
        --no-global) global=0 ;;
        --project=?*) project="${arg#*=}" ;;
        --reader=?*) reader="${arg#*=}" ;;
        *) echo "用法 $0 [--no-login] [--no-global] [--project=PROJECT_ID] [--reader=EMAIL]" >&2; exit 2 ;;
    esac
done
if [[ "$login" == 0 && ( -n "$project" || -n "$reader" ) ]]; then
    echo "项目和只读账号需要在线验证，请移除 --no-login" >&2; exit 2
fi
[[ "$(uname -s)" == Darwin ]] || { echo "此安装器适用于 macOS" >&2; exit 1; }
if [[ -L "$launcher" || ( -e "$launcher" && ! -f "$launcher" ) ]] ||
   { [[ -f "$launcher" ]] && ! grep -q '^# Managed by colab-agent/install.command$' "$launcher"; }; then
    echo "$launcher 已存在且不属于本安装器，未覆盖" >&2; exit 1
fi
if [[ -L "$skill" || ( -e "$skill" && ! -f "$skill/.installed-by-colab-agent" ) ]]; then
    echo "$skill 已存在且不属于本安装器，未覆盖" >&2; exit 1
fi
mkdir -p "$base" "$(dirname "$launcher")"
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
unset PYTHONPATH PYTHONHOME VIRTUAL_ENV
uv_bin="$(command -v uv || true)"
if [[ -z "$uv_bin" || "${COLAB_AGENT_PRIVATE_UV:-0}" == 1 ]]; then
    uv_bin="$base/uv"
    if [[ ! -x "$uv_bin" ]]; then
        # Official PyPI wheels include the native uv executable. No system Python needed.
        case "$(uname -m)" in
            arm64)
                url="https://files.pythonhosted.org/packages/a5/f7/31d62c17837c9ae79cc6d5351fc5d54e8926e78b0315b4b6c187e0d1d50d/uv-0.11.21-py3-none-macosx_11_0_arm64.whl"
                sha="9c11169a049ec8bf9ddc6a9f55fba9a240942ec8005faaaf4393f00ff7a4c16e" ;;
            x86_64)
                url="https://files.pythonhosted.org/packages/9b/8c/66d22f9152a014fbb17b1308394efe274e860b8beb4933f051396f96dd9f/uv-0.11.21-py3-none-macosx_10_12_x86_64.whl"
                sha="88d8283f6ea9f0cdbb7717e6e08e916c32a8b8b7e11c72fcc6426a4c4eeb89e0" ;;
            *) echo "不支持的 Mac 架构" >&2; exit 1 ;;
        esac
        scratch="$(mktemp -d "$base/bootstrap.XXXXXXXX")"
        trap 'rm -rf "$scratch"' EXIT
        /usr/bin/curl --fail --silent --show-error --location --retry 3 --proto '=https' "$url" -o "$scratch/uv.whl"
        echo "$sha  $scratch/uv.whl" | /usr/bin/shasum -a 256 -c -
        /usr/bin/unzip -p "$scratch/uv.whl" 'uv-0.11.21.data/scripts/uv' > "$scratch/uv"
        chmod 700 "$scratch/uv"
        mv "$scratch/uv" "$uv_bin"
    fi
fi
if [[ ! -x "$base/venv/bin/python" ]]; then
    "$uv_bin" --no-config venv --python 3.12 "$base/venv"
fi
"$uv_bin" --no-config pip sync --quiet --python "$base/venv/bin/python" --require-hashes --only-binary :all: requirements.lock
"$base/venv/bin/colab" version
mkdir -p "$skill/agents"
install -m 600 agent.py transfer.py remote.py drive_auth.py drive_upload.py assets.py colab_data.py "$base/"
install -m 700 colab-agent "$launcher"
install -m 600 skills/colab-agent/SKILL.md "$skill/SKILL.md"
install -m 600 skills/colab-agent/agents/openai.yaml "$skill/agents/openai.yaml"
touch "$skill/.installed-by-colab-agent"
if [[ "$global" == 1 ]]; then
    "$base/venv/bin/python" -I - "$codex/AGENTS.md" <<'PY'
from pathlib import Path
import sys
target = Path(sys.argv[1])
block = Path("global.md").read_text()
original = target.read_text() if target.exists() else ""
start, end = block.splitlines()[0], block.splitlines()[-1]
if start not in original and end not in original:
    with target.open("a") as out:
        out.write(("\n\n" if original else "") + block)
elif block.strip() not in original:
    sys.exit(f"{target} 里已有不同版本的 colab-agent 段落，已保留原文，请核对 global.md")
PY
fi
echo "已安装 $launcher 和 $skill"
if [[ "$login" == 1 ]]; then
    "$launcher" login
    if [[ -n "$project" ]]; then "$launcher" drive-project "$project"; fi
    if [[ -n "$reader" ]]; then "$launcher" drive-init "$reader"; fi
else
    echo "跳过联网验证。首次授权请在本机终端执行 ~/.local/bin/colab-agent login"
fi
