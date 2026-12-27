#!/usr/bin/env bash
# bambu-muse 云电脑一键安装（Linux，无需 root，除 apt 装系统包外）
# 用法：bash install.sh [--with-engine] [--service]
#   --with-engine  顺便克隆并构建云引擎 bambu-cloud-mcp（云上传/起打/状态靠它）
#   --service      把 MCP HTTP 服务注册成 systemd 用户服务并立即启动
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY="${PYTHON:-python3}"
WITH_ENGINE=0
SERVICE=0
for a in "$@"; do
  case "$a" in
    --with-engine) WITH_ENGINE=1 ;;
    --service) SERVICE=1 ;;
    -h|--help) sed -n '2,6p' "$0"; exit 0 ;;
    *) echo "未知参数：$a"; exit 2 ;;
  esac
done

say() { printf '\n\033[1;36m== %s\033[0m\n' "$*"; }
warn() { printf '\033[1;33m[!] %s\033[0m\n' "$*"; }

say "1/6 检查 Python"
if ! command -v "$PY" >/dev/null 2>&1; then
  echo "找不到 $PY，请先安装 Python 3.10+（sudo apt install -y python3）"; exit 1
fi
"$PY" - <<'EOF'
import sys
if sys.version_info < (3, 10):
    raise SystemExit("需要 Python 3.10+，当前是 " + sys.version.split()[0])
print("Python", sys.version.split()[0], "OK")
EOF

say "2/6 检查图形环境（Bambu Studio 命令行需要 X 显示）"
if command -v xvfb-run >/dev/null 2>&1; then
  echo "xvfb-run 已就绪"
else
  warn "没装 xvfb-run。Bambu Studio 的 CLI 在没有桌面的服务器上也要图形环境：sudo apt install -y xvfb"
  warn "（若云电脑本身有桌面会话在跑，可忽略；或装完 xvfb 再继续）"
fi

say "3/6 生成配置与访问令牌"
PYTHONPATH="$DIR" "$PY" -m bambu_muse token >/dev/null
PYTHONPATH="$DIR" "$PY" -m bambu_muse doctor || true

say "4/6 安装云引擎（bambu-cloud-mcp）"
CFG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/bambu-muse"
CFG_FILE="$CFG_DIR/config.json"
if [ "$WITH_ENGINE" = "1" ]; then
  bash "$DIR/scripts/install_engine.sh" || warn "引擎安装未完成，可稍后重试：bash scripts/install_engine.sh"
else
  echo "跳过（加 --with-engine 可自动安装；没有引擎时只能切片，不能起打）"
fi

say "5/6 安装 bambu-muse 命令"
BIN_DIR="$HOME/.local/bin"
mkdir -p "$BIN_DIR"
cat > "$BIN_DIR/bambu-muse" <<EOF
#!/usr/bin/env bash
PYTHONPATH="$DIR" exec "$PY" -m bambu_muse "\$@"
EOF
chmod +x "$BIN_DIR/bambu-muse"
echo "已写入 $BIN_DIR/bambu-muse"
case ":$PATH:" in *":$BIN_DIR:"*) ;; *) warn "$BIN_DIR 不在 PATH 里：echo 'export PATH=\"\$HOME/.local/bin:\$PATH\"' >> ~/.bashrc" ;; esac

say "6/6 注册 MCP 服务"
if [ "$SERVICE" = "1" ]; then
  UNIT_DIR="$HOME/.config/systemd/user"
  mkdir -p "$UNIT_DIR"
  cat > "$UNIT_DIR/bambu-muse.service" <<EOF
[Unit]
Description=bambu-muse MCP server (Bambu Studio slicer + cloud print for Muse)
After=network-online.target

[Service]
Type=simple
WorkingDirectory=$DIR
Environment=PYTHONPATH=$DIR
ExecStart=$PY -m bambu_muse serve
Restart=on-failure
RestartSec=3

[Install]
WantedBy=default.target
EOF
  if command -v systemctl >/dev/null 2>&1; then
    systemctl --user daemon-reload
    systemctl --user enable --now bambu-muse.service
    loginctl enable-linger "$USER" >/dev/null 2>&1 || warn "loginctl enable-linger 失败：重启后需登录一次用户服务才会自启"
    systemctl --user --no-pager status bambu-muse.service | head -5 || true
  else
    warn "没有 systemd（容器/精简系统）：手动后台运行：PYTHONPATH=$DIR $PY -m bambu_muse serve"
  fi
else
  echo "未注册服务。两种跑法："
  echo "  systemd 用户服务：bash install.sh --service"
  echo "  前台/手动：      PYTHONPATH=$DIR $PY -m bambu_muse serve"
fi

say "完成。Muse 接入配置（把 <云电脑地址> 换成公网 IP 或 SSH 隧道后的 127.0.0.1）："
PYTHONPATH="$DIR" "$PY" - <<'EOF'
import json, os, socket
from bambu_muse import config as C
cfg = C.load_config()
port = cfg["server"]["port"]
host = cfg["server"]["host"]
snippet = {
    "bambu-muse": {
        "type": "streamableHttp",
        "url": f"http://<云电脑地址>:{port}/mcp",
        "headers": {"Authorization": "Bearer " + cfg["server"]["token"]},
        "timeout": 600000,
    }
}
print(json.dumps(snippet, ensure_ascii=False, indent=2))
print(f"\n服务监听 {host}:{port}；云电脑内网 IP（公网 IP 以云控制台为准）：", end=" ")
try:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.connect(("223.5.5.5", 80)); print(s.getsockname()[0]); s.close()
except Exception:
    print("未知")
EOF
echo
echo "下一步：1) 云电脑安全组放行 ${CFG_FILE} 里 server.port 对应端口（最好只放行你自己的 IP）；"
echo "        2) 运行 bambu-muse doctor 确认全绿；3) 之后从 Muse 调 bambu_doctor 做最终确认。"
