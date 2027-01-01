#!/usr/bin/env bash
# 冒烟测试：只切片、不碰打印机。验证云电脑上的 Bambu Studio 命令行 + 预设展开是否可用。
# 用法：bash scripts/smoke.sh            （在 bambu-muse 目录里跑）
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="${PYTHON:-python3}"
export PYTHONPATH="$DIR"
STL="$DIR/samples/cube_20mm.stl"

echo "== doctor =="
"$PY" -m bambu_muse doctor || true

for p in x2d a1; do
  echo
  echo "== slice samples/cube_20mm.stl for $p =="
  "$PY" -m bambu_muse slice "$STL" --printer "$p" || {
    echo "切片失败（$p），请检查上方报错和 doctor 输出。请勿分享含有访问令牌的配置文件。"
    exit 1
  }
done
echo
echo "冒烟通过：两台机型的预设都能被 Bambu Studio 命令行切出 .gcode.3mf。"
