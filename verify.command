#!/bin/bash
# Default checks never allocate Colab compute.
set -euo pipefail
umask 077
cd "$(dirname "$0")"
base="$HOME/.local/share/colab-agent"
ca="$HOME/.local/bin/colab-agent"
[[ -x "$ca" ]] || { echo "请先执行 bash install.command" >&2; exit 1; }
case "${1:-}" in
    ""|--offline|--cpu) [[ $# -le 1 ]] || exit 2 ;;
    --drive-probe) [[ $# == 2 ]] || { echo "请提供测试数据别名" >&2; exit 2; } ;;
    *) echo "用法 bash verify.command [--offline | --cpu | --drive-probe ALIAS]" >&2; exit 2 ;;
esac
for file in agent.py transfer.py remote.py colab_data.py drive_auth.py drive_upload.py assets.py; do
    cmp "$file" "$base/$file" || { echo "本机程序与安装包不同，请重新安装" >&2; exit 1; }
done
cmp colab-agent "$ca"
"$ca" --version
cmp skills/colab-agent/SKILL.md "${CODEX_HOME:-$HOME/.codex}/skills/colab-agent/SKILL.md"
"$base/venv/bin/python" -Es -m unittest discover -s tests -v
"$ca" --json plan --auto --expect outputs/summary.json examples smoke.py | "$base/venv/bin/python" -I -c '
import json,sys
plan=json.load(sys.stdin)["plan"]
assert plan["hardware"]=="CPU" and plan["files"]==["smoke.py"] and not plan["blockers"]
print("Automatic plan OK")'

[[ "${1:-}" != --offline ]] || exit 0
"$ca" doctor
if [[ -f "$HOME/.local/state/colab-agent/drive-project.json" ]]; then
    "$ca" drive-project
fi
if [[ -f "$HOME/.local/state/colab-agent/drive.json" ]]; then
    "$ca" drive-check
else
    echo "未配置专用 Drive 读盘账号，跳过目录检查"
fi
case "${1:-}" in
    --cpu|--drive-probe)
        folder="$(mktemp -d "$base/verification.XXXXXXXX")"
        if [[ "$1" == --cpu ]]; then
            cp examples/smoke.py "$folder"
            "$ca" run --auto --repair-minutes 0 --max-minutes 10 --expect outputs/summary.json "$folder" smoke.py
            report=summary.json
        else
            cp examples/drive_probe.py "$folder"
            "$ca" run --data "$2" "$folder" drive_probe.py "$2"
            report=probe.json
        fi
        "$base/venv/bin/python" -I - "$folder" "$report" <<'PY'
import json, sys
from pathlib import Path
[file] = Path(sys.argv[1]).glob("colab-runs/*/result/outputs/" + sys.argv[2])
data = json.loads(file.read_text())
if file.name == "summary.json":
    assert data["total"] == sum(x*x for x in range(1000)) and data["os"] == "Linux"
else:
    assert 0 <= data["bytes"] <= 1024**2 and len(data["sha256"]) == 64
print(file, data)
PY
        ;;
esac
