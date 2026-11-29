#!/data/data/com.termux/files/usr/bin/bash
# 常驻启动器：持有 wake-lock 防止后台被休眠，再启动周期轮询。
# 按 Ctrl+C 停止并释放 wake-lock；手机重启后需重新执行本脚本。
set -u
cd "$(dirname "$0")"

BASE="$HOME/body-sense-bridge"
PYTHON="$BASE/venv/bin/python"

if [ ! -x "$PYTHON" ]; then
  echo "尚未安装虚拟环境，请先运行 bootstrap.sh（说明见 docs/DEPLOY.md）。"
  exit 1
fi

if command -v termux-wake-lock >/dev/null 2>&1; then
  termux-wake-lock
  echo "wake-lock 已持有（后台不会被省电冻结）"
fi

trap 'command -v termux-wake-unlock >/dev/null 2>&1 && termux-wake-unlock; echo "已停止，wake-lock 释放"' EXIT INT TERM

"$PYTHON" poll.py run
