#!/usr/bin/env bash
# 启动阶段56 的桌面外壳 —— 用原生窗口（pywebview）打开 EPK数据库。
#
# 跟 run_api.sh 的区别：
#   run_api.sh    → 起服务，浏览器开（标签页 + 地址栏 + 书签栏）
#   run_desktop.sh → 起服务 + **原生窗口**（就是个 app 的样子）
#
# ⚠️ **端口是自动探测的**（8848 被占就退到 8849、8850……），
#    所以跟你在终端起的那个服务**可以同时跑**，互不打架。
#
# ⚠️ 依赖清单在 requirements/main.txt —— 装什么、改版本都改那个文件，
#    这里只负责「按清单装」+「检查装上没有」。
set -euo pipefail
cd "$(dirname "$0")"

# ⚠️ 路径都锚定在**脚本所在目录**，不依赖调用时的工作目录
#    （打包成 .app 之后尤其重要 —— 那时 CWD 是 /）。
STAGE_DIR="$(pwd -P)"
# ⚠️ venv 在**仓库根**里（不是仓库外面）——
#    公开仓 clone 下来就能直接跑，不用在上级目录留东西。
VENV="$STAGE_DIR/.venv"
PY="$VENV/bin/python"
REQ="$STAGE_DIR/requirements/main.txt"

if [ ! -x "$PY" ]; then
  echo "❌ 还没建主 venv。先跑一次 ./run_api.sh（它会建环境、装依赖）。"
  exit 1
fi

# pywebview 是外壳唯一的额外依赖（主 venv 里其他依赖由 run_api.sh 保证）。
# ⚠️ 这里**不拦**：装不上就说明你还没跑过 run_api.sh，提示一下就行。
if ! "$PY" -c "import webview" >/dev/null 2>&1; then
  echo "装 pywebview（桌面外壳用）..."
  "$PY" -m pip install -q -r "$REQ" || {
    echo "❌ 装不上 pywebview。"
    echo "   $PY -m pip install -r $REQ"
    exit 1
  }
fi

# ⚠️ **-I（isolated 模式）**：不读环境变量、不读用户 site-packages。
#    ⚠️ **副作用**：它会把脚本所在目录从 sys.path 里踢掉 ——
#    所以 desktop.py 自己在开头把 STAGE_DIR 加回了 sys.path
#    （不加的话 uvicorn 报 "Could not import module 'api'"）。
exec "$PY" -I "$STAGE_DIR/desktop.py" "$@"
