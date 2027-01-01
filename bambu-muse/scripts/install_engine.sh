#!/usr/bin/env bash
# 安装云引擎 bambu-cloud-mcp（第三方开源，MIT）：负责经拓竹云把切片文件发到打印机并起打。
# 它直接加载本机 Bambu Studio 自带的网络插件（所以你云电脑上的 Studio 必须已登录拓竹账号）。
# 用法：bash scripts/install_engine.sh
set -euo pipefail

ENGINE_DIR="${ENGINE_DIR:-$HOME/bambu-cloud-mcp}"
REPO="${ENGINE_REPO:-https://github.com/abdel-darwish-27/bambu-cloud-mcp.git}"

say() { printf '\n\033[1;36m== %s\033[0m\n' "$*"; }
warn() { printf '\033[1;33m[!] %s\033[0m\n' "$*"; }

say "检查依赖（Node 18+ / npm / make / g++ / git / python3）"
missing=0
for c in node npm git make g++ python3; do
  if command -v "$c" >/dev/null 2>&1; then echo "  ✓ $c ($($c --version 2>/dev/null | head -1))"; else echo "  ✗ 缺 $c"; missing=1; fi
done
if [ "$missing" = "1" ]; then
  echo "请先安装（Ubuntu/Debian）：sudo apt install -y git build-essential python3 python3-pil curl ffmpeg"
  echo "Node.js 18+ 可用 NodeSource 或 nvm 安装"
  exit 1
fi
node_major="$(node -p 'process.versions.node.split(".")[0]')"
if [ "$node_major" -lt 18 ]; then echo "Node.js 需要 18+，当前 $(node --version)"; exit 1; fi

say "获取源码到 $ENGINE_DIR"
if [ -d "$ENGINE_DIR/.git" ]; then
  git -C "$ENGINE_DIR" pull --ff-only || warn "git pull 失败，沿用现有代码"
else
  git clone --depth 1 "$REPO" "$ENGINE_DIR"
fi

say "安装依赖并构建（npm ci / build / build:agent）"
cd "$ENGINE_DIR"
npm ci
npm run build
npm run build:agent

say "检查引擎入口与插件"
test -f "$ENGINE_DIR/dist/index.js" && echo "  ✓ dist/index.js"
if [ -x "$ENGINE_DIR/agent/bambu_agent" ]; then
  "$ENGINE_DIR/agent/bambu_agent" --check-plugin || warn "插件检查没通过：确认云电脑上的 Bambu Studio 已启动过一次并登录拓竹账号"
fi

cat <<EOF

引擎已就绪：$ENGINE_DIR
把 bambu-muse 的配置 engine.dir 设成这个路径（默认 ~/bambu-cloud-mcp 时可不管）。

云打印还需要在云电脑上完成以下设置（见 README「云引擎」一节）：
  1. 用 Bambu Studio 图形界面登录你的拓竹账号（引擎复用它的登录态和网络插件）；Studio 平时不用一直开着。
  2. 导出切片预设：cd $ENGINE_DIR && python3 scripts/export-presets.py --list
     （按提示导出 machine / process / filament 预设，供引擎的 slice_for_print 使用）
  3. 在 Muse 里调 bambu_engine_tools 看 add_printer 的参数，把 X2D 和 A1 各添加一次（IP + 访问码 + 序列号）。

如需通过云引擎下载 MakerWorld 国际站模型，请在 $ENGINE_DIR 下运行 npm run login。
国内站下载授权请参阅 README「从 MakerWorld 下载模型」。
EOF
