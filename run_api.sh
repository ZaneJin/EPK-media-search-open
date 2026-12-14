#!/usr/bin/env bash
# 启动阶段1/2 的 API + 页面。首次运行会自动装依赖。
#
# ⚠️ 依赖清单在 requirements/main.txt —— 装什么、改版本都改那个文件，
#    这里只负责「按清单装」+「检查装上没有」。
set -euo pipefail
cd "$(dirname "$0")"

# ⚠️ 路径都锚定在**脚本所在目录**，不依赖调用时的工作目录。
#    `cd "$(dirname "$0")"` 已经切过来了，这里再用绝对路径存一份，
#    后面就不用担心「当前目录变了」这类问题（打包成 .app 后尤其重要）。
STAGE_DIR="$(pwd -P)"
# ⚠️ venv 在**仓库根**里（不是仓库外面）——
#    公开仓 clone 下来就能直接跑，不用在上级目录留东西。
VENV="$STAGE_DIR/.venv"
PY="$VENV/bin/python"
REQ="$STAGE_DIR/requirements/main.txt"

# 端口。⚠️ 打包成 app 之后这里要改成「探测可用端口」（阶段56）。
#    可以用环境变量覆盖：PORT=8849 ./run_api.sh
PORT="${PORT:-8848}"

# ── 主 venv ────────────────────────────────────────────────
if [ ! -x "$PY" ]; then
  echo "创建虚拟环境..."
  python3 -m venv "$VENV"
  "$PY" -m pip install -q --upgrade pip
fi

# ⚠️ 装依赖的判据是「**能不能 import**」，不是「目录在不在」。
#
# 为什么：以前只查 `import PIL`（Pillow 缺了会直接崩，容易发现），
# 但 **opencc 缺了不报错** —— transcript.py 那里是 try/except 兜底，
# 没装就静默退化成「繁体查询搜不到」。目录在、pip 说装好了，
# 但功能少了一块，还没有任何提示。
#
# 所以这里逐个 import 试，缺哪个补哪个。
ensure() {
  # ⚠️ 三个 local 写三行，不合并成 `local a=1 b=2` ——
  #    macOS 自带的 bash 3.2 在这种写法下，值里含全角括号时词分割会出问题
  #    （实测报 `label?: unbound variable`）。写开就没这个坑。
  local module="$1"
  local pkg="$2"
  local label="$3"
  if "$PY" -c "import $module" >/dev/null 2>&1; then
    return 0
  fi
  echo "缺少 ${label}（${module}）—— 安装中..."
  "$PY" -m pip install -q -r "$REQ" || {
    echo "❌ 装 ${label} 失败。手动跑："
    echo "   $PY -m pip install -r $REQ"
    exit 1
  }
  # 装完再验一次 —— 装了还 import 不到就是真的坏了，要说清楚。
  if ! "$PY" -c "import $module" >/dev/null 2>&1; then
    echo "❌ 装完还是 import 不到 ${module}（${label}）。"
    echo "   版本可能对不上，看 requirements/main.txt 的版本约束。"
    exit 1
  fi
}

ensure fastapi fastapi "FastAPI"
ensure uvicorn uvicorn "uvicorn"
ensure PIL Pillow "Pillow（缩略图缓存）"
ensure opencc opencc "opencc（繁体 → 简体）"

# ⚠️ opencc 缺失是**静默降级**：不报错，只是繁体查询搜不到。
#    上面 ensure 已经保证了它在 —— 这条只作为兜底的说明。
#    阶段12 引入 opencc 时忘了加进安装清单，靠 import 检查才补上。

# ── pywebview（可选） ─────────────────────────────────────
# 只有**桌面外壳**（desktop.py，阶段56）需要它 —— 纯服务器模式用不到。
# ⚠️ 装不上**不该拦住服务**（这只是个附加功能），所以这里不 exit，只警告。
#    装的时候按**清单**装（requirements/main.txt），不是单独装一个包 ——
#    免得版本跟清单对不上。
if ! "$PY" -c "import webview" >/dev/null 2>&1; then
  echo "装 pywebview（桌面外壳用）..."
  if ! "$PY" -m pip install -q -r "$REQ"; then
    echo "⚠️  装不上 pywebview —— 桌面外壳（run_desktop.sh）用不了，服务不受影响。"
  fi
  "$PY" -c "import webview" >/dev/null 2>&1 || \
    echo "   手动装：$PY -m pip install -r $REQ"
fi

# ── ffmpeg（可选） ─────────────────────────────────────────
# ffmpeg 是视频抽帧的依赖（阶段5.1）。缺了也能跑，只是视频没有预览帧。
if ! command -v ffmpeg >/dev/null 2>&1; then
  echo "⚠️  没找到 ffmpeg —— 视频不会有预览帧。"
  echo "    brew install ffmpeg"
  echo "    （不装不影响其他功能）"
  echo
fi

# ── ML 环境（可选） ───────────────────────────────────────
# 语音转写 / 视觉向量 / 人脸 各用一套独立的 venv（依赖互相打架）。
# 缺了不影响主功能，只是那几个板块用不了。
# 装法见 requirements/asr.txt、vision.txt、face.txt 里的注释。
for pair in \
  "ai_env:转写" \
  "vision_env:视觉向量/空镜检测" \
  "face_env:人脸识别"; do
  env_dir="${pair%%:*}"
  env_label="${pair##*:}"
  env_path="$HOME/Library/Application Support/MiniMedia/$env_dir"
  if [ -x "$env_path/bin/python" ]; then
    :
  else
    echo "ℹ️  没装 $env_label 环境（$env_dir）—— 那个板块用不了。"
    echo "    装法见 requirements/ 里的对应清单。"
  fi
done

# ── 端口占用（只提示，不动手） ─────────────────────────────
# ⚠️ **绝对不要在这里杀进程或自动换端口** ——
#    8848 上跑的可能是用户自己在用的服务（而且这个脚本自己是用户手动起的，
#    「端口被占」最常见的原因是「已经开着一个了」）。
#    这里只说清楚，让用户自己决定。
#
# 用 python 试 bind（不试 connect）—— connect 成功才说明有人在监听，
# bind 成功只说明「现在没人占」；我们要判断的是「能不能占」。
if ! "$PY" -c "
import socket, sys
s = socket.socket()
s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
try:
    s.bind(('127.0.0.1', int(sys.argv[1])))
except OSError:
    sys.exit(1)
finally:
    s.close()
" "$PORT" >/dev/null 2>&1; then
  echo "⚠️  端口 ${PORT} 已被占用。"
  echo "    可能是已经开着一个实例了 —— 直接访问 http://127.0.0.1:${PORT} 看看。"
  echo "    要换端口：PORT=8849 ./run_api.sh"
  echo
fi

echo "页面: http://127.0.0.1:${PORT}        (Ctrl+C 停止)"
echo "文档: http://127.0.0.1:${PORT}/docs"
exec "$PY" -m uvicorn api:app --host 127.0.0.1 --port "$PORT" --reload
