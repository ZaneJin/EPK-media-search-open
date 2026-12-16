#!/usr/bin/env bash
# EPK数据库 —— 一键安装。
#
# 用法：
#     ./setup.sh              建主 venv + 装主程序依赖
#     ./setup.sh --ml         再建三套机器学习 venv（视觉 / 语音 / 人脸）
#     ./setup.sh --models     再下载模型权重（约 6.7 GB）
#     ./setup.sh --all        以上全做
#
# ⚠️ **为什么要拆成三步** ——
#    主程序很轻（几十 MB），秒装完就能跑起来搜文字、扫文件夹。
#    ML 环境和模型很重（6.7 GB），第一次下要很久。
#    分开才能让你「先能用起来」，再慢慢补功能。
#
# ⚠️ **Python 版本** ——
#    · 主程序：3.12 ~ 3.15 都行（用你机器上的 python3）
#    · ML 环境：**必须 3.12** —— MLX 生态没有 3.13+ 的轮子，
#      onnxruntime 也只到 cp314。脚本会自动找 3.12。
#
# ⚠️ **模型不在仓库里** ——
#    6.7 GB 太重，而且每个权重都有自己的许可声明
#    （其中 InsightFace buffalo_l 是「仅限非商业研究用途」）。
#    --models 会把每一条许可打印出来再问你。
set -euo pipefail
cd "$(dirname "$0")"

REPO_DIR="$(pwd -P)"
VENV="$REPO_DIR/.venv"
REQ_DIR="$REPO_DIR/requirements"
SUPPORT="$HOME/Library/Application Support/MiniMedia"
MODELS="$SUPPORT/models"

DO_MAIN=0
DO_ML=0
DO_MODELS=0

for arg in "$@"; do
  case "$arg" in
    --ml)     DO_ML=1 ;;
    --models) DO_MODELS=1 ;;
    --all)    DO_MAIN=1; DO_ML=1; DO_MODELS=1 ;;
    -h|--help)
      sed -n '2,22p' "$0" | sed 's/^# \{0,1\}//'
      exit 0 ;;
    *) echo "不认识的参数：$arg（用 --help 看用法）"; exit 1 ;;
  esac
done
[ "$DO_MAIN$DO_ML$DO_MODELS" = "000" ] && DO_MAIN=1

# ── 小工具 ──────────────────────────────────────────────
say()  { printf '\n\033[1m%s\033[0m\n' "$*"; }
info() { printf '  %s\n' "$*"; }
warn() { printf '\033[33m  ⚠️  %s\033[0m\n' "$*"; }
die()  { printf '\033[31m❌ %s\033[0m\n' "$*" >&2; exit 1; }

have() { command -v "$1" >/dev/null 2>&1; }

# ── 找 Python 3.12（ML 环境专用）────────────────────────
find_py312() {
  for c in python3.12 /opt/homebrew/bin/python3.12 /usr/local/bin/python3.12; do
    if have "$c"; then echo "$c"; return 0; fi
  done
  # pyenv / conda 之类装在别处的
  for d in "$HOME/.pyenv/versions"/*/bin/python3.12 \
           /opt/homebrew/opt/python@3.12/bin/python3.12 \
           /usr/local/opt/python@3.12/bin/python3.12; do
    [ -x "$d" ] && { echo "$d"; return 0; }
  done
  return 1
}

# ══════════════════════════════════════════════════════════
# 1. 主程序
# ══════════════════════════════════════════════════════════
setup_main() {
  say "1/3 主程序环境"
  local PY
  PY="$(command -v python3)" || die "没找到 python3。装一个 Python 3.12 ~ 3.15。"

  if [ ! -x "$VENV/bin/python" ]; then
    info "建 venv：$VENV"
    "$PY" -m venv "$VENV"
    "$VENV/bin/python" -m pip install -q --upgrade pip
  else
    info "venv 已存在：$VENV"
  fi

  info "装依赖（requirements/main.txt）"
  "$VENV/bin/python" -m pip install -q -r "$REQ_DIR/main.txt"
  info "✓ 主程序环境好了"
}

# ══════════════════════════════════════════════════════════
# 2. 机器学习环境（三套，各自独立）
# ══════════════════════════════════════════════════════════
setup_ml() {
  say "2/3 机器学习环境（三套独立的 venv）"

  local PY312
  if ! PY312="$(find_py312)"; then
    die "找不到 Python 3.12。
   MLX 生态（语音转写）没有 3.13+ 的轮子，必须用 3.12。
   macOS 装法：brew install python@3.12"
  fi
  info "用 $PY312"

  mkdir -p "$SUPPORT"

  # ── 视觉（SigLIP + YOLOE）──
  local V="$SUPPORT/vision_env"
  if [ ! -x "$V/bin/python" ]; then
    info "建 vision_env（视觉向量 + 目标检测）…"
    "$PY312" -m venv "$V"
    "$V/bin/python" -m pip install -q --upgrade pip
    "$V/bin/python" -m pip install -q -r "$REQ_DIR/vision.txt"
  else
    info "vision_env 已存在"
  fi

  # ── 语音（Whisper / MLX）──
  local A="$SUPPORT/ai_env"
  if [ ! -x "$A/bin/python" ]; then
    info "建 ai_env（语音转写）…"
    "$PY312" -m venv "$A"
    "$A/bin/python" -m pip install -q --upgrade pip
    "$A/bin/python" -m pip install -q -r "$REQ_DIR/asr.txt"
  else
    info "ai_env 已存在"
  fi

  # ── 人脸（ONNX）──
  local F="$SUPPORT/face_env"
  if [ ! -x "$F/bin/python" ]; then
    info "建 face_env（人脸识别）…"
    "$PY312" -m venv "$F"
    "$F/bin/python" -m pip install -q --upgrade pip
    "$F/bin/python" -m pip install -q -r "$REQ_DIR/face.txt"
  else
    info "face_env 已存在"
  fi

  info "✓ 三套 ML 环境好了"
}

# ══════════════════════════════════════════════════════════
# 3. 模型权重
# ══════════════════════════════════════════════════════════
# ⚠️ **每一条都先讲许可，再问要不要下** ——
#    尤其是 buffalo_l：上游写死了「仅限非商业研究用途」。
setup_models() {
  say "3/3 模型权重（约 6.7 GB）"
  mkdir -p "$MODELS"

  # ════════════════════════════════════════════════════════
  # ⚠️ **这里曾经有五个静默失败**（阶段64 查出来的，全世界都中招，
  #    不只是国内）：
  #
  #   1. **silero-vad** —— 靠 `from silero_vad.utils_vad import download_files`，
  #      但 `silero_vad` 不在 requirements/asr.txt 里 → ModuleNotFoundError；
  #      而且当前 utils_vad.py 里**根本没有 download_files 这个函数**。
  #   2. **buffalo_l** —— 靠 `from insightface.utils import storage`，
  #      但 face_env **故意不装** insightface 包（face_worker 自己跑 onnxruntime）。
  #   3. **SigLIP** —— 靠主 venv 的 `huggingface-cli`，但主 venv 没装 huggingface_hub。
  #   4. **mobileclip2_b.ts**（253 MB）—— YOLOE 设类别要用，**从来没下过**。
  #   5. **Whisper** —— 下的是 `openai/whisper-large-v3-turbo`，
  #      里面叫 `model.safetensors`；而 `mlx_whisper/load_models.py:29` 只找
  #      **`weights.safetensors`** → 下完也加载不了。
  #      正确的是 `mlx-community/whisper-large-v3-turbo`（MLX 转换版）。
  #
  #   这五条都被 `2>/dev/null || warn` 吞了，用户只看到一行警告，
  #   然后功能「就是没反应」，根本不知道模型压根没下到。
  #
  # ⚠️ **现在全部改成「直接下文件」** —— 不再依赖某个 python 包，
  #    也不再有静默失败：下不成就明说，最后汇总。
  # ════════════════════════════════════════════════════════

  # ── 下载小工具 ──────────────────────────────────────────
  # MINIMEDIA_GH_PREFIX：给 GitHub 地址加前缀（国内镜像用），空 = 直连。
  # HF_ENDPOINT：huggingface_hub 自己认这个变量（constants.py）。
  local GH_PREFIX="${MINIMEDIA_GH_PREFIX:-}"
  local OK_LIST="" FAIL_LIST=""

  note_ok()   { OK_LIST="${OK_LIST}  ✓ ${1}"$'\n'; }
  note_fail() { FAIL_LIST="${FAIL_LIST}  ✗ ${1} —— ${2}"$'\n'; }

  # ⚠️ **必须 --http1.1** —— HTTP/2 抓 GitHub 会撞
  #    `curl: (16) Error in the HTTP2 framing layer`（实测会随机出现）。
  fetch() {   # fetch <url> <目标文件>
    local url="$1" dest="$2"
    mkdir -p "$(dirname "$dest")"
    if [ -n "$GH_PREFIX" ]; then
      if curl -fsSL --http1.1 --retry 3 --retry-all-errors --retry-delay 2 \
           --connect-timeout 20 -o "$dest.part" \
           "${GH_PREFIX}${url}" 2>/dev/null; then
        mv "$dest.part" "$dest"; return 0
      fi
      info "镜像不通，退回直连"
    fi
    if curl -fsSL --http1.1 --retry 3 --retry-all-errors --retry-delay 2 \
         --connect-timeout 20 -o "$dest.part" "$url" 2>/dev/null; then
      mv "$dest.part" "$dest"; return 0
    fi
    rm -f "$dest.part"
    return 1
  }

  # ── SigLIP（Apache-2.0）──
  local SIG="$MODELS/siglip"
  if [ -f "$SIG/open_clip_model.safetensors" ]; then
    info "SigLIP 已有"
    note_ok "SigLIP"
  else
    info ""
    info "SigLIP ViT-SO400M-16-SigLIP-i18n-256 —— 许可 Apache-2.0，可以商用"
    info "  来源：https://huggingface.co/timm/ViT-SO400M-16-SigLIP-i18n-256"
    info "  只下要用的 5 个文件（约 4.5 GB）——"
    info "  ⚠️ 仓库里还有一份同权重的 open_clip_pytorch_model.bin（又 4.5 GB），"
    info "     两种格式存的是同一份权重，用不上，白占地方，不下。"
    if [ -x "$SUPPORT/vision_env/bin/python" ]; then
      if "$SUPPORT/vision_env/bin/python" - <<PY 2>&1 | tail -2
from huggingface_hub import snapshot_download
snapshot_download(
    "timm/ViT-SO400M-16-SigLIP-i18n-256",
    local_dir="$SIG",
    allow_patterns=["*.json", "open_clip_model.safetensors"],
)
PY
      then
        note_ok "SigLIP"
      else
        note_fail "SigLIP" "下载失败（国内先 export HF_ENDPOINT=https://hf-mirror.com）"
      fi
    else
      note_fail "SigLIP" "vision_env 还没建（先跑 ./setup.sh --ml）"
    fi
  fi

  # ── YOLOE（AGPL-3.0）+ mobileclip ──
  local YOLO="$MODELS/yoloe26-l-seg"
  if [ -f "$YOLO/weights/yoloe-26l-seg.pt" ] && [ -f "$YOLO/mobileclip2_b.ts" ]; then
    info "YOLOE 已有"
    note_ok "YOLOE"
  else
    info ""
    info "YOLOE 26l-seg —— 许可 AGPL-3.0（随 ultralytics 分发），可以商用"
    info "  来源：https://docs.ultralytics.com/models/yoloe/"
    info "  两个文件：权重 yoloe-26l-seg.pt（79 MB）+ mobileclip2_b.ts（253 MB）"
    info "  ⚠️ mobileclip 是 YOLOE「设类别」用的文字编码器 —— 少了它"
    info "     检测能跑，但「有没有人 / 是不是空镜」判不出来。"
    local U="https://github.com/ultralytics/assets/releases/download/v8.4.0"
    if fetch "$U/yoloe-26l-seg.pt" "$YOLO/weights/yoloe-26l-seg.pt"; then
      if fetch "$U/mobileclip2_b.ts" "$YOLO/mobileclip2_b.ts"; then
        note_ok "YOLOE"
      else
        note_fail "YOLOE" "权重下了，但 mobileclip2_b.ts 失败 —— 空镜判定不可用"
      fi
    else
      note_fail "YOLOE" "下载失败，见上面的地址手动下到 $YOLO/weights/"
    fi
  fi

  # ── Whisper（MIT）──
  # ⚠️ **必须用 mlx-community 的转换版** —— openai 原版是 `model.safetensors`，
  #    mlx_whisper 只认 `weights.safetensors`（load_models.py:29）。
  local WH="$MODELS/whisper-large-v3-turbo"
  if [ -f "$WH/weights.safetensors" ]; then
    info "Whisper 已有"
    note_ok "Whisper"
  else
    info ""
    info "Whisper large-v3-turbo —— 许可 MIT，可以商用"
    info "  来源：https://huggingface.co/mlx-community/whisper-large-v3-turbo"
    info "  （MLX 转换版 —— openai 原版的文件名 mlx_whisper 认不出来）"
    if [ -x "$SUPPORT/ai_env/bin/python" ]; then
      if "$SUPPORT/ai_env/bin/python" - <<PY 2>&1 | tail -2
from huggingface_hub import snapshot_download
snapshot_download("mlx-community/whisper-large-v3-turbo", local_dir="$WH")
PY
      then
        note_ok "Whisper"
      else
        note_fail "Whisper" "下载失败（国内先 export HF_ENDPOINT=https://hf-mirror.com）"
      fi
    else
      note_fail "Whisper" "ai_env 还没建（先跑 ./setup.sh --ml）"
    fi
  fi

  # ── silero-vad（MIT）──
  # ⚠️ 要两个文件：utils_vad.py（asr_worker 拿它加载模型）+ data/silero_vad.jit
  local VAD="$MODELS/silero-vad"
  if [ -f "$VAD/data/silero_vad.jit" ] && [ -f "$VAD/utils_vad.py" ]; then
    info "silero-vad 已有"
    note_ok "silero-vad"
  else
    info ""
    info "silero-vad —— 许可 MIT，可以商用"
    info "  来源：https://github.com/snakers4/silero-vad"
    local R="https://raw.githubusercontent.com/snakers4/silero-vad/master/src/silero_vad"
    if fetch "$R/utils_vad.py" "$VAD/utils_vad.py" \
       && fetch "$R/data/silero_vad.jit" "$VAD/data/silero_vad.jit"; then
      note_ok "silero-vad"
    else
      note_fail "silero-vad" "下载失败（国内设 MINIMEDIA_GH_PREFIX 用镜像）"
    fi
  fi

  # ── InsightFace buffalo_l ⚠️ 商用要另行授权 ──
  local FACE="$MODELS/insightface/buffalo_l"
  if [ -f "$FACE/det_10g.onnx" ] && [ -f "$FACE/w600k_r50.onnx" ]; then
    info "buffalo_l 已有"
    note_ok "buffalo_l"
  else
    info ""
    warn "InsightFace buffalo_l —— ⚠️ 上游声明「仅限非商业研究用途」"
    warn "   （non-commercial research use only）"
    info "   来源：https://github.com/deepinsight/insightface/tree/master/examples/inference"
    info "   商用 / 公司项目请先跟 InsightFace 确认授权。"
    printf '  要现在下吗？(y/N) '
    read -r ans
    case "$ans" in
      [yY]*)
        local ZIP="$MODELS/insightface/buffalo_l.zip"
        if fetch "https://github.com/deepinsight/insightface/releases/download/v0.7/buffalo_l.zip" "$ZIP"; then
          mkdir -p "$FACE"
          if unzip -oq "$ZIP" -d "$FACE"; then
            rm -f "$ZIP"
            note_ok "buffalo_l"
          else
            note_fail "buffalo_l" "解压失败 —— 手动解 $ZIP 到 $FACE"
          fi
        else
          note_fail "buffalo_l" "下载失败（国内设 MINIMEDIA_GH_PREFIX 用镜像）"
        fi
        ;;
      *) info "跳过 buffalo_l。「搜人物」板块会提示你把模型目录填到「设置」里。" ;;
    esac
  fi

  # ── 汇总（不再静默）──
  say "模型安装结果"
  printf '%s' "$OK_LIST"
  if [ -n "$FAIL_LIST" ]; then
    printf '\033[31m%s\033[0m' "$FAIL_LIST"
    info ""
    info "没装上的模型，对应的功能会「没反应」或报错。"
    info "国内网络：export HF_ENDPOINT=https://hf-mirror.com"
    info "          export MINIMEDIA_GH_PREFIX=https://ghproxy.net/"
    info "          export PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple"
    info "然后重跑 ./setup.sh --models（已经装好的会跳过）。"
  else
    info ""
    info "都装好了 🎉"
  fi
  info "模型放在：$MODELS"
  info "「设置 → 模型目录」里能看到它们；改了要重启服务才生效。"
}

# ══════════════════════════════════════════════════════════
[ "$DO_MAIN" = "1" ]   && setup_main
[ "$DO_ML" = "1" ]     && setup_ml
[ "$DO_MODELS" = "1" ] && setup_models

say "完成 🎉"
info "跑起来：./run_desktop.sh"
# ⚠️ **别写成 `[ "$DO_ML" = "0" ] && info ...`** ——
#    带 --ml 跑的时候这个测试是假的，整条 `&&` 返回 1，
#    加上 `set -e` → 整个脚本以退出码 1 结束（尽管全装成功了）。
#    实测：./setup.sh --ml 必返回 1 → 外面的 .command 以为失败。
if [ "$DO_ML" = "0" ]; then
  info "想要「看画面 / 搜台词 / 搜人物」：./setup.sh --ml --models"
fi
