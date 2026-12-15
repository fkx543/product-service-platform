#!/usr/bin/env bash
# 启动设备端产品服务与 Web 控制台
# 任何命令失败、引用未定义变量或管道中任一环节失败都立即退出，避免半启动状态。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# 始终以项目根目录为工作目录：服务按相对路径读取 config/、web/ 与 storage/。
cd "$ROOT"

# 端口/监听地址可用环境变量覆盖，systemd 单元里通过 PSP_HOST/PSP_PORT 注入。
PORT="${PSP_PORT:-18080}"
HOST="${PSP_HOST:-127.0.0.1}"

# 优先使用项目虚拟环境，避免污染系统 Python；没有 venv 时回退到 python3。
if [[ -x ".venv/bin/python" ]]; then
  PYTHON=".venv/bin/python"
else
  PYTHON="python3"
fi

# 现场设备可能没网：仅在缺少核心依赖时才尝试安装，已有环境不重复执行 pip。
if ! "$PYTHON" -c "import aiohttp, pydantic" >/dev/null 2>&1; then
  echo "缺少运行依赖，安装 requirements.txt ..."
  "$PYTHON" -m pip install -r requirements.txt
fi

# exec 让 Python 进程接管当前 shell，systemd 能直接管理该进程并正确转发信号。
exec "$PYTHON" -m product_service --port "$PORT" --host "$HOST" "$@"
