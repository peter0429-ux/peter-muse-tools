#!/usr/bin/env bash
# bili-muse 安装脚本（Linux / macOS / Git Bash）
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$DIR"

PY="${PYTHON:-python3}"
if [ ! -x ".venv/bin/python" ]; then
  echo "[1/3] creating venv in $DIR/.venv ..."
  "$PY" -m venv .venv
fi

echo "[2/3] installing dependencies ..."
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -r requirements.txt

chmod +x "$DIR/bili-muse" 2>/dev/null || true
echo "[3/3] checking CLI ..."
"$DIR/bili-muse" --version

echo
echo "Installed. Launcher: $DIR/bili-muse"
echo "Try: $DIR/bili-muse whoami"
echo "If pip is slow in China: PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple ./install.sh"
