#!/usr/bin/env bash
# 重新构建 web/tailwind.css。
#
# 什么时候需要跑：改了 web/index.html 里的 class 名之后。
# 静态 CSS 里只包含「构建那一刻 index.html 里出现过的」class，
# 新加的 class 不重建就不会生效。
#
# ⚠️ 生成的 web/tailwind.css **要提交进版本库** ——
#    它是页面的一部分。装了 node 的机器才需要重建。
#
# 用法：
#    ./build_css.sh              # 构建一次
#    ./build_css.sh --watch      # 改一个字就重编（开发时用）
set -euo pipefail
cd "$(dirname "$0")"

OUT="web/tailwind.css"
# 残废版的特征：只剩 preflight，没有 .grid{display:grid}
# 为什么要有这个检查 —— 踩过：
#   content 路径写错（相对 CWD 而不是相对配置文件）时，
#   Tailwind 找不到 index.html，**只打印一个 warning**，
#   然后照样写出「成功」的 CSS —— 一个只有 preflight 的空壳。
#   那个空壳覆盖掉好的之后，页面所有布局全塌，而且不报错。
#   所以：先构建到临时文件，验一下，再覆盖。
MIN_BYTES=8000

if ! command -v npx >/dev/null 2>&1; then
  echo "❌ 找不到 npx（node 没装）。"
  echo "   装 node：https://nodejs.org  或者  brew install node"
  echo "   不想装 node 也行 —— tailwind.css 已经生成好了，只是改 class 后要手动更新。"
  exit 1
fi

build() {
  npx --yes tailwindcss@3.4.17 \
    -c web/tailwind.config.js \
    -i web/tailwind.input.css \
    -o "$1" \
    --minify
}

echo "构建 $OUT ..."
TMP="$(mktemp -t tailwind_build).css"
trap 'rm -f "$TMP"' EXIT

if [ "${1:-}" = "--watch" ]; then
  # watch 模式没法先验再落盘 —— 但 watch 本来就是开发时盯着看的，
  # 错了马上会看出来。直接写目标文件。
  exec npx --yes tailwindcss@3.4.17 \
    -c web/tailwind.config.js \
    -i web/tailwind.input.css \
    -o "$OUT" \
    --minify --watch
fi

build "$TMP"

# ---- 校验：太小 = 没扫到 class = 残废版 ----
size=$(wc -c < "$TMP" | tr -d ' ')
if [ "$size" -lt "$MIN_BYTES" ]; then
  echo "❌ 构建出来的 CSS 只有 ${size} 字节（正常应该 > ${MIN_BYTES}）。"
  echo "   大概率是 content 路径没匹配到 index.html ——"
  echo "   生成的会是一个只有 preflight 的空壳，覆盖上去页面就塌了。"
  echo "   已放弃覆盖，原文件保持不变。检查 web/tailwind.config.js 的 content 字段。"
  exit 1
fi

# ---- 再验：关键 class 必须在 ----
for cls in '.grid{display:grid}' '.hidden{display:none}'; do
  if ! grep -qF "$cls" "$TMP"; then
    echo "❌ 构建出来的 CSS 里找不到 $cls —— 不是完整的 Tailwind 输出。"
    echo "   已放弃覆盖，原文件保持不变。"
    exit 1
  fi
done

mv "$TMP" "$OUT"
trap - EXIT
echo "✅ 完成：$(wc -c < "$OUT" | tr -d ' ') 字节"
