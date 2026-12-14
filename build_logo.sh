#!/usr/bin/env bash
# 从 web/logo.svg 生成 web/logo.png。
#
# 什么时候需要跑：改了 web/logo.svg 之后。
#
# ⚠️ **为什么要生成 PNG**：
# SVG 是矢量，一个文件顶所有尺寸（16px favicon / 36px 顶栏 / 512px 图标）。
# 但**不是所有浏览器都认 SVG favicon**（Safari 老版本不认），
# 所以再存一份 PNG 兜底。两份图**形状完全一样** —— PNG 是从 SVG 转的，
# 不是各画各的。
#
# ⚠️ **生成的 PNG 要提交进版本库** —— 它是页面的一部分，
#    不是构建产物（跟 web/tailwind.css 一个道理）。
#
# 装法：cairosvg 依赖系统的 cairo 库（macOS: brew install cairo）。
#    脚本会自己建一个 ~/.cache 下的临时 venv 装它，
#    不往项目主 venv 里塞（主 venv 要保持干净、依赖少）。
set -euo pipefail
cd "$(dirname "$0")"

SVG="web/logo.svg"
OUT="web/logo.png"
SIZE=512

# ── 找一个能 import cairosvg 的 python ──────────────────────
# ⚠️ **venv 放 ~/.cache，不放 /tmp** —— macOS 会定期清空 /tmp，
#    实测清掉过一整个 playwright venv。~/.cache 不会被清。
SVG_VENV="$HOME/.cache/mini-media-svgvenv"

find_python() {
  for p in "$PWD/.venv/bin/python" "$SVG_VENV/bin/python" python3; do
    if [ -x "$p" ] && "$p" -c "import cairosvg" >/dev/null 2>&1; then
      echo "$p"; return 0
    fi
  done
  return 1
}

PY="$(find_python || true)"
if [ -z "$PY" ]; then
  if [ ! -x "$SVG_VENV/bin/python" ]; then
    echo "装 cairosvg（建在 ~/.cache/mini-media-svgvenv）..."
    python3 -m venv "$SVG_VENV"
    "$SVG_VENV/bin/pip" install -q --upgrade pip
    "$SVG_VENV/bin/pip" install -q cairosvg
  else
    "$SVG_VENV/bin/pip" install -q cairosvg
  fi
  PY="$SVG_VENV/bin/python"
  if ! "$PY" -c "import cairosvg" >/dev/null 2>&1; then
    echo "❌ 装不上 cairosvg。"
    echo "   它需要系统的 cairo 库：brew install cairo"
    exit 1
  fi
fi

echo "用 ${PY} 生成 ${OUT}（${SIZE}×${SIZE}）..."
TMP="$(mktemp -t logo).png"
trap 'rm -f "$TMP"' EXIT

"$PY" - "$SVG" "$TMP" "$SIZE" <<'PYEOF'
import sys
import cairosvg

src, dst, size = sys.argv[1], sys.argv[2], int(sys.argv[3])
cairosvg.svg2png(url=src, write_to=dst,
                 output_width=size, output_height=size)
print("  转换完成")
PYEOF

# ---- 校验：尺寸对不对 + 蓝底在不在 ----
# ⚠️ **光「转出来了」不算成功** ——
#    实测 macOS 自带的 qlmanage 转 SVG 会**悄悄转错**：
#    产出是一张 512×512 的白图，蓝色方块只占 1.1%（缩放没生效），
#    不检查就当成功提交上去，图标就成了一张白纸。
#    所以这里量两件事：尺寸 = 512，蓝底(#2563eb)占大头。
"$PY" - "$TMP" <<'PYEOF'
import sys
try:
    from PIL import Image
except ImportError:
    print("  （没装 Pillow，跳过校验）")
    sys.exit(0)

im = Image.open(sys.argv[1]).convert("RGBA")
w, h = im.size
assert (w, h) == (512, 512), f"尺寸不对：{w}×{h}"
total = w * h
colors = im.getcolors(maxcolors=200000) or []
blue = sum(c for c, col in colors if col[:3] == (37, 99, 235) and col[3] > 200)
ratio = blue / total
assert ratio > 0.5, f"蓝色底只占 {ratio:.1%} —— 转换多半是错的（白图）"
print(f"  校验通过：{w}×{h}，蓝色底占 {ratio:.1%}")
PYEOF

mv "$TMP" "$OUT"
trap - EXIT
echo "✅ 完成：${OUT}（$(wc -c < "$OUT" | tr -d ' ') 字节）"
