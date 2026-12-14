#!/usr/bin/env bash
# EPK数据库 —— 一键安装。
#
# 用法：
#     ./setup.sh              建主 venv + 装主程序依赖
#     ./setup.sh --ml         再建三套机器学习 venv（视觉 / 语音 / 人脸）
#     ./setup.sh --models     再下载模型权重（约 2.8 GB）
#     ./setup.sh --all        以上全做
#
# ⚠️ **为什么要拆成三步** ——
#    主程序很轻（几十 MB），秒装完就能跑起来搜文字、扫文件夹。
#    ML 环境和模型很重（2.8 GB），第一次下要很久。
#    分开才能让你「先能用起来」，再慢慢补功能。
#
# ⚠️ **Python 版本** ——
#    · 主程序：3.12 ~ 3.15 都行（用你机器上的 python3）
#    · ML 环境：**必须 3.12** —— MLX 生态没有 3.13+ 的轮子，
#      onnxruntime 也只到 cp314。脚本会自动找 3.12。
#
# ⚠️ **模型不在仓库里** ——
#    2.8 GB 太重，而且每个权重都有自己的许可声明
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
  say "3/3 模型权重（约 2.8 GB）"
  mkdir -p "$MODELS"

  # ── SigLIP（Apache-2.0）──
  local SIG="$MODELS/siglip"
  if [ ! -d "$SIG" ]; then
    info ""
    info "SigLIP ViT-SO400M-16-SigLIP-i18n-256 —— 许可 Apache-2.0，可以商用"
    info "  来源：https://huggingface.co/timm/ViT-SO400M-16-SigLIP-i18n-256"
    if have huggingface-cli || [ -x "$VENV/bin/huggingface-cli" ]; then
      "$VENV/bin/python" -m huggingface_hub.commands.huggingface_cli download \
        timm/ViT-SO400M-16-SigLIP-i18n-256 --local-dir "$SIG" 2>/dev/null \
        || warn "自动下载失败，手动下：把那个仓库的文件放到 $SIG"
    else
      warn "没装 huggingface_hub，跳过 SigLIP。"
      info "  手动下：https://huggingface.co/timm/ViT-SO400M-16-SigLIP-i18n-256"
    fi
  else
    info "SigLIP 已有"
  fi

  # ── YOLOE（AGPL-3.0）──
  local YOLO="$MODELS/yoloe26-l-seg"
  if [ ! -d "$YOLO" ]; then
    info ""
    info "YOLOE 26l-seg —— 许可 AGPL-3.0（随 ultralytics 分发），可以商用"
    info "  来源：https://docs.ultralytics.com/models/yoloe/"
    if [ -x "$SUPPORT/vision_env/bin/python" ]; then
      mkdir -p "$YOLO/weights"
      # ultralytics 认的文件名带连字符：yoloe-26l-seg.pt
      (cd "$YOLO/weights" && "$SUPPORT/vision_env/bin/python" - <<'PY' 2>/dev/null || warn "YOLOE 下载失败，见上面的地址手动下"
from ultralytics.utils.downloads import attempt_download_asset
attempt_download_asset("yoloe-26l-seg.pt")
PY
      )
    else
      warn "vision_env 还没建（先跑 ./setup.sh --ml），跳过 YOLOE。"
    fi
  else
    info "YOLOE 已有"
  fi

  # ── Whisper（MIT）──
  local WH="$MODELS/whisper-large-v3-turbo"
  if [ ! -d "$WH" ]; then
    info ""
    info "Whisper large-v3-turbo —— 许可 MIT，可以商用"
    info "  来源：https://huggingface.co/openai/whisper-large-v3-turbo"
    if [ -x "$SUPPORT/ai_env/bin/python" ]; then
      "$SUPPORT/ai_env/bin/python" -c "
from huggingface_hub import snapshot_download
snapshot_download('openai/whisper-large-v3-turbo', local_dir='$WH')
" 2>/dev/null || warn "自动下载失败，手动下到 $WH"
    else
      warn "ai_env 还没建（先跑 ./setup.sh --ml），跳过 Whisper。"
    fi
  else
    info "Whisper 已有"
  fi

  # ── silero-vad（MIT）──
  local VAD="$MODELS/silero-vad"
  if [ ! -d "$VAD" ]; then
    info ""
    info "silero-vad —— 许可 MIT，可以商用"
    if [ -x "$SUPPORT/ai_env/bin/python" ]; then
      "$SUPPORT/ai_env/bin/python" -c "
from silero_vad.utils_vad import download_files
download_files('$VAD')
" 2>/dev/null || warn "自动下载失败，见 https://github.com/snakers4/silero-vad"
    else
      warn "ai_env 还没建（先跑 ./setup.sh --ml），跳过 silero-vad。"
    fi
  else
    info "silero-vad 已有"
  fi

  # ── InsightFace buffalo_l ⚠️ 商用要另行授权 ──
  local FACE="$MODELS/insightface/buffalo_l"
  if [ ! -d "$FACE" ]; then
    info ""
    warn "InsightFace buffalo_l —— ⚠️ 上游声明「仅限非商业研究用途」"
    warn "   （non-commercial research use only）"
    info "   来源：https://github.com/deepinsight/insightface/tree/master/examples/inference"
    info "   商用 / 公司项目请先跟 InsightFace 确认授权。"
    printf '  要现在下吗？(y/N) '
    read -r ans
    case "$ans" in
      [yY]*)
        if [ -x "$SUPPORT/face_env/bin/python" ]; then
          "$SUPPORT/face_env/bin/python" -c "
from insightface.utils import storage
storage.download_onnx('buffalo_l', root='$SUPPORT/models/insightface')
" 2>/dev/null || warn "自动下载失败（insightface 包可能没装），手动下 buffalo_l 的 5 个 .onnx 到 $FACE"
        else
          warn "face_env 还没建（先跑 ./setup.sh --ml），跳过 buffalo_l。"
        fi
        ;;
      *) info "跳过 buffalo_l。「搜人物」板块会提示你把模型目录填到「设置」里。" ;;
    esac
  else
    info "buffalo_l 已有"
  fi

  say "✓ 模型装好了"
  info "都放在：$MODELS"
  info "「设置 → 模型目录」里能看到它们；改了要重启服务才生效。"
}

# ══════════════════════════════════════════════════════════
[ "$DO_MAIN" = "1" ]   && setup_main
[ "$DO_ML" = "1" ]     && setup_ml
[ "$DO_MODELS" = "1" ] && setup_models

say "完成 🎉"
info "跑起来：./run_desktop.sh"
[ "$DO_ML" = "0" ] && info "想要「看画面 / 搜台词 / 搜人物」：./setup.sh --ml --models"
