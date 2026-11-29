#!/data/data/com.termux/files/usr/bin/bash
# 一键部署 body-sense-bridge 到 Termux 私有目录。
# 安装范围完全限定在 Termux 私有目录 ~/body-sense-bridge。
set -e
cd "$(dirname "$0")"

BASE="$HOME/body-sense-bridge"
UPSTREAM_REPO="${MI_FITNESS_REPO:-https://github.com/This-weiyuqing/mi-fitness-health.git}"
UPSTREAM_REF="${MI_FITNESS_REF:-640a563}"
PIP_MIRROR="${PIP_INDEX_URL:-https://pypi.tuna.tsinghua.edu.cn/simple}"

echo "==> [1/5] 配置软件源并更新包列表"
if [ "${USE_TUNA_TERMUX:-1}" = "1" ] && ! grep -q "tuna.tsinghua.edu.cn" "$PREFIX/etc/apt/sources.list" 2>/dev/null; then
  sed -i 's@^\(deb.*stable main\)$@#\1\ndeb https://mirrors.tuna.tsinghua.edu.cn/termux/apt/termux-main stable main@' "$PREFIX/etc/apt/sources.list" 2>/dev/null || true
fi
yes | pkg update -y >/dev/null 2>&1 || pkg update -y

echo "==> [2/5] 安装 python、git、termux-api 及 TUR 仓库"
pkg install -y python git termux-api tur-repo

echo "==> [3/5] 安装预编译 python-pydantic（避开手机端从源码编译 Rust）"
if ! pkg install -y python-pydantic; then
  echo "  未找到预编译 python-pydantic，准备源码编译依赖（首次约 10~25 分钟）"
  pkg install -y rust clang binutils
fi

echo "==> [4/5] 创建虚拟环境并安装固定版本的上游依赖（MIT）"
mkdir -p "$BASE"
python -m venv --system-site-packages "$BASE/venv"
if [ -d "./vendor/mi-fitness-health" ]; then
  "$BASE/venv/bin/pip" install -i "$PIP_MIRROR" "./vendor/mi-fitness-health"
else
  "$BASE/venv/bin/pip" install -i "$PIP_MIRROR" "git+${UPSTREAM_REPO}@${UPSTREAM_REF}"
fi

echo "==> [5/5] 拷贝脚本与初始化配置，并执行导入自检"
cp poll.py run.sh "$BASE/"
if [ ! -f "$BASE/config.json" ] && [ -f "config.example.json" ]; then
  cp config.example.json "$BASE/config.json"
fi
"$BASE/venv/bin/python" - <<'PYEOF'
import keyring, httpx, platformdirs
from mi_fitness_mcp.adapters.mi_fitness_cloud import MiFitnessCloudAdapter
from mi_fitness_mcp.services.sync_service import SyncService
from mi_fitness_mcp.services.query_service import QueryService
print("依赖自检通过")
PYEOF

cat <<'EOF'

------------------------------------------------------
部署完成！接下来三步：
  1. 按需编辑配置（设置称呼、天气城市、前端插座模式）：
       nano ~/body-sense-bridge/config.json
  2. 登录小米健康账号（会自动弹出浏览器，由你本人点击确认）：
       ~/body-sense-bridge/venv/bin/python ~/body-sense-bridge/poll.py login
  3. 跑一次体检 + 启动常驻轮询：
       ~/body-sense-bridge/venv/bin/python ~/body-sense-bridge/poll.py doctor
       bash ~/body-sense-bridge/run.sh
------------------------------------------------------
EOF
