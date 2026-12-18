#!/usr/bin/env bash
# 阶段57：打包成 EPK数据库.app（能双击打开的 Mac 应用）。
#
# 跑法：
#     ./build_app.sh
#
# 产物：dist/EPK数据库.app
# 装到「应用程序」：**用 ditto**，别用 cp ——
#     ditto "dist/EPK数据库.app" "/Applications/EPK数据库.app"
#     xattr -dr com.apple.quarantine "/Applications/EPK数据库.app"
# （这个盘是 exFAT，cp 会把 AppleDouble 文件一起拷进 .app）
#
# ⚠️ **安装有三条坑（都实测踩过）** ——
#    1. **目标路径要写全**：`ditto src.app /Applications/`（带斜杠）实测
#       **不会落地**（exit 0，但 /Applications 下压根没有这个 .app）。
#       必须写 `ditto src.app "/Applications/EPK数据库.app"`。
#    2. **先把旧程序退掉**：旧进程还开着的时候 ditto 不会替换成功 ——
#       结果是「装了个寂寞」，跑起来还是旧二进制。
#       先 `osascript -e 'tell application "EPK数据库" to quit'`，
#       等 pgrep 查不到再装。
#    3. **装完必须核对 hash**：光看「装好了」不算数 ——
#         shasum -a 256 "dist/EPK数据库.app/Contents/MacOS/EPK数据库" \
#                  "/Applications/EPK数据库.app/Contents/MacOS/EPK数据库"
#       两行 sha256 必须一样。不一样就是没替换成功。
#       （踩过这个坑：Info.plist 写着 1.0.0，但 /api/version 一调就 500。）
#
# ⚠️ **这一版是未签名的** ——
#    macOS 第一次打开会拦（"无法验证开发者"）。
#    绕过：右键点 .app → 「打开」→ 再点「打开」；
#    或者：xattr -dr com.apple.quarantine "/Applications/EPK数据库.app"
#    要签名 + 公证需要 Apple 开发者账号，见 sign_app.sh（仓库里带）。
#
# ⚠️ **打包必须在「干净路径」下做** ——
#    这个项目的目录名里有**空格和引号**：
#      一个 200 行以内的小程序，跑通"扫文件夹 → 写 SQLite → …"
#    PyInstaller 生成的脚本 / 各种路径拼接在这种路径下会出问题。
#    所以这里**先拷到临时目录**再打包。
#    （实测：不这么做会出各种说不清的错。）
set -euo pipefail
cd "$(dirname "$0")"

STAGE_DIR="$(pwd -P)"
# ⚠️ 公开仓里代码就在仓库根 → 项目根 = 仓库根，venv 在里面。
PROJECT_DIR="$STAGE_DIR"
VENV="$PROJECT_DIR/.venv"
PY="$VENV/bin/python"
BUILD_REQ="$STAGE_DIR/requirements/build.txt"

APP_NAME="EPK数据库"
BUNDLE_ID="com.epkdb.desktop"
OUT_DIR="$STAGE_DIR/dist"

# ── 版本号（单一真相源 = version.py）───────────────────────
# ⚠️ **不要在这里写死版本号** —— 以前是 `VERSION="1.0.0"` 写死在这，
#    结果版本号分散在三个地方（打包 / 界面 / GitHub tag），
#    改一处就容易对不上。
#    现在只有 version.py 一个来源。
VERSION="$("$PY" -c "import sys; sys.path.insert(0, '$STAGE_DIR'); import version; print(version.VERSION)")"
echo "版本：${VERSION}"

# ── 环境检查 ────────────────────────────────────────────────
if [ ! -x "$PY" ]; then
  echo "❌ 还没建主 venv。先跑一次 ./run_api.sh。"
  exit 1
fi
if ! "$PY" -c "import PyInstaller" >/dev/null 2>&1; then
  echo "装 PyInstaller（打包用）..."
  "$PY" -m pip install -q -r "$BUILD_REQ"
fi
if ! "$PY" -c "import PyInstaller" >/dev/null 2>&1; then
  echo "❌ 装不上 PyInstaller。看 $BUILD_REQ"
  exit 1
fi

# ── 图标 ────────────────────────────────────────────────────
# ⚠️ **logo.png 是 512×512**（从 web/logo.svg 转的）。
#    .icns 需要一整套尺寸，用 sips 从同一张图缩出来 —— 形状完全一致。
# ⚠️ **1024 那档从 SVG 重新渲染**（不是放大）——
#    放大 512 会糊，而 1024 是 macOS 图标的主尺寸。
ICON_SRC="$STAGE_DIR/web/logo.png"
if [ ! -f "$ICON_SRC" ]; then
  echo "❌ 找不到 $ICON_SRC —— 先跑 ./build_logo.sh"
  exit 1
fi

# ── 在临时目录里准备源码 ────────────────────────────────────
# ⚠️ **必须是干净路径**（见文件头的说明）。
BUILD_ROOT="$(mktemp -d "${TMPDIR:-/tmp}/epk-app-build.XXXXXX")"
cleanup() { rm -rf "$BUILD_ROOT"; }
trap cleanup EXIT

BUILD_SRC="$BUILD_ROOT/src"
mkdir -p "$BUILD_SRC"
cp "$STAGE_DIR"/*.py "$BUILD_SRC/"
cp -R "$STAGE_DIR/web" "$BUILD_SRC/web"
# sample/ 是默认的素材目录（17MB）—— 不带的话新装的应用第一次打开是空的。
[ -d "$STAGE_DIR/sample" ] && cp -R "$STAGE_DIR/sample" "$BUILD_SRC/sample"

# ⚠️ **清掉 AppleDouble 文件**（`._*`）——
#    这个项目在 **exFAT** 上，macOS 把扩展属性存成 `._` 开头的旁文件。
#    `cp` 会把它们一起拷进来 → PyInstaller 再打进 .app →
#    .app 里就多出**几百个垃圾文件**。
#    （同理还有 `.DS_Store`。）
find "$BUILD_SRC" \( -name '._*' -o -name '.DS_Store' \) -delete

echo "构建目录：$BUILD_ROOT"

# ── 生成 .icns ──────────────────────────────────────────────
ICONSET="$BUILD_ROOT/AppIcon.iconset"
mkdir -p "$ICONSET"
SVG_PY="$HOME/.cache/mini-media-svgvenv/bin/python"
if [ -x "$SVG_PY" ] && "$SVG_PY" -c "import cairosvg" >/dev/null 2>&1; then
  "$SVG_PY" - "$STAGE_DIR/web/logo.svg" "$ICONSET/icon_512x512@2x.png" <<'PYEOF'
import sys, cairosvg
cairosvg.svg2png(url=sys.argv[1], write_to=sys.argv[2],
                 output_width=1024, output_height=1024)
PYEOF
else
  echo "  （没装 cairosvg，1024 那档用 512 放大 —— 会有点软）"
  sips -z 1024 1024 "$ICON_SRC" --out "$ICONSET/icon_512x512@2x.png" >/dev/null
fi
# iconutil 认的是这 10 个文件名（少一个都报错）。
for s in 16 32 128 256 512; do
  sips -z "$s" "$s" "$ICON_SRC" --out "$ICONSET/icon_${s}x${s}.png" >/dev/null
done
cp "$ICONSET/icon_256x256.png" "$ICONSET/icon_32x32@2x.png"
cp "$ICONSET/icon_512x512@2x.png" "$ICONSET/icon_256x256@2x.png"
cp "$ICONSET/icon_512x512@2x.png" "$ICONSET/icon_128x128@2x.png"
cp "$ICONSET/icon_32x32.png" "$ICONSET/icon_16x16@2x.png"
ICNS="$BUILD_ROOT/app.icns"
iconutil -c icns "$ICONSET" -o "$ICNS"
echo "图标：${ICNS}（$(wc -c < "$ICNS" | tr -d ' ') 字节）"

# ── PyInstaller ─────────────────────────────────────────────
# ⚠️ **--windowed**：不弹终端窗口（.app 就该这样）。
#    代价是** stdout/stderr 没人看** → 所以 desktop.py 会写日志文件。
#
# ⚠️ **--add-data 的 worker 脚本**：detect_worker / embed_worker /
#    face_worker / asr_batch_worker 是**用别的 venv 的 python 跑子进程**的，
#    冻结之后它们不在磁盘上 → 必须送进去，否则「空镜检测 / 视觉向量 /
#    人脸识别 / 语音转写」四个功能全废。
#    ⚠️ asr_batch_worker.py 会 `import asr_worker` → **两个都得送**。
#
# ⚠️ **uvicorn 的 hidden-import**：它的 loop / protocol 是**运行时动态 import** 的
#    （"auto" 模块按环境挑实现），PyInstaller 静态分析看不见 → 必须点名。
#    ⚠️ pywebview 的后端同理（cocoa / gtk / qt 是运行时挑的）。
echo "跑 PyInstaller（几分钟）..."
cd "$BUILD_ROOT"
"$PY" -m PyInstaller \
  --noconfirm --clean \
  --windowed \
  --name "$APP_NAME" \
  --osx-bundle-identifier "$BUNDLE_ID" \
  --icon "$ICNS" \
  --distpath "$BUILD_ROOT/dist" \
  --workpath "$BUILD_ROOT/work" \
  --specpath "$BUILD_ROOT" \
  --add-data "$BUILD_SRC/web:web" \
  --add-data "$BUILD_SRC/sample:sample" \
  --add-data "$BUILD_SRC/detect_worker.py:." \
  --add-data "$BUILD_SRC/embed_worker.py:." \
  --add-data "$BUILD_SRC/face_worker.py:." \
  --add-data "$BUILD_SRC/asr_batch_worker.py:." \
  --add-data "$BUILD_SRC/asr_worker.py:." \
  --hidden-import uvicorn.logging \
  --hidden-import uvicorn.loops.auto \
  --hidden-import uvicorn.protocols.http.auto \
  --hidden-import uvicorn.protocols.websockets.auto \
  --hidden-import uvicorn.lifespan.on \
  --hidden-import webview.platforms.cocoa \
  --hidden-import webview \
  --hidden-import webview.events \
  --hidden-import opencc \
  "$BUILD_SRC/desktop.py"

APP="$BUILD_ROOT/dist/$APP_NAME.app"
if [ ! -d "$APP" ]; then
  echo "❌ 没生成 .app（看看上面的报错）"
  exit 1
fi

# ── Info.plist ──────────────────────────────────────────────
PLIST="$APP/Contents/Info.plist"
/usr/libexec/PlistBuddy -c "Set :CFBundleName $APP_NAME" "$PLIST" 2>/dev/null \
  || /usr/libexec/PlistBuddy -c "Add :CFBundleName string $APP_NAME" "$PLIST"
/usr/libexec/PlistBuddy -c "Set :CFBundleDisplayName $APP_NAME" "$PLIST" 2>/dev/null \
  || /usr/libexec/PlistBuddy -c "Add :CFBundleDisplayName string $APP_NAME" "$PLIST"
/usr/libexec/PlistBuddy -c "Set :CFBundleShortVersionString $VERSION" "$PLIST" 2>/dev/null \
  || /usr/libexec/PlistBuddy -c "Add :CFBundleShortVersionString string $VERSION" "$PLIST"
/usr/libexec/PlistBuddy -c "Set :CFBundleVersion $VERSION" "$PLIST" 2>/dev/null \
  || /usr/libexec/PlistBuddy -c "Add :CFBundleVersion string $VERSION" "$PLIST"

# ⚠️ **NSAppleEventsUsageDescription** ——
#    app 要调 Finder（打开项目、在访达中显示素材）、调 osascript 选文件夹。
#    macOS 13+ 缺这一条会**直接拒绝**自动化调用（不是弹个框，是不给用）。
/usr/libexec/PlistBuddy -c "Set :NSAppleEventsUsageDescription EPK数据库 需要访问你的文件（选择文件夹、在访达中显示素材）。" "$PLIST" 2>/dev/null \
  || /usr/libexec/PlistBuddy -c "Add :NSAppleEventsUsageDescription string EPK数据库 需要访问你的文件（选择文件夹、在访达中显示素材）。" "$PLIST"

# ⚠️ **LSMinimumSystemVersion** —— 别让老系统去开它。
/usr/libexec/PlistBuddy -c "Set :LSMinimumSystemVersion 11.0" "$PLIST" 2>/dev/null \
  || /usr/libexec/PlistBuddy -c "Add :LSMinimumSystemVersion string 11.0" "$PLIST"

# ⚠️ **改完 Info.plist 必须重新签名** ——
#    PyInstaller 打包的时候签过一次；上面这几条 PlistBuddy 又把
#    Info.plist 改了 → 签名和内容对不上，macOS 会认为这个 app 被篡改：
#        $ spctl -a -vvv dist/EPK数据库.app
#        ... invalid Info.plist (plist or signature have been modified)
#    重新做一次 ad-hoc 签名就好（不需要 Apple 开发者账号）。
#    签完 spctl 会说 "rejected" —— 那是正常的（没公证票，不是坏了）。
#
# ⚠️ **签名失败不能只打一行警告就往下走** ——
#    签名坏掉的 app 装到机器上，「用别的 app 打开」这类功能会被 macOS
#    **直接拒掉**（报错 -1743「未获得授权将 Apple 事件发送给…」），
#    而且这个错极难查：它报的是「没权限」，**不是**「签名无效」。
#    所以这里签完立刻验一次，验不过就地停下，别把坏包流出去。
#
# ⚠️ **签名这一步必须在 APFS 上做** ——
#    在 exFAT/FAT 外接盘上 codesign 会直接失败：
#        Operation not permitted
#        In subcomponent: .../Contents/MacOS/._EPK数据库
#    （FAT/exFAT 撑不住 codesign 要写的扩展属性 / AppleDouble 伴生文件。）
#    好在签名发生在 $BUILD_ROOT（mktemp 在 /tmp，APFS）——
#    **别把签名挪到 OUT_DIR 那边去签**，挪过去必挂。
if ! codesign --force --deep --sign - "$APP"; then
  echo "❌ 重新签名失败 —— 这个 app 装出去会「没权限」调 QuickTime Player"
  exit 1
fi
# ⚠️ **codesign 成功 ≠ 签名有效** ——
#    「有效」= 签名和文件内容对得上。分两步：
#    codesign 写签名（成功）/ codesign 验签名（通过）。
if ! codesign -v --strict --deep "$APP"; then
  echo "❌ 签名验不过 —— 装出去会报 invalid Info.plist"
  exit 1
fi
echo "✓ 签名自检通过"

# ⚠️ **看一眼打包进去的 Python 要求多新的 macOS** ——
#    Homebrew 的 Python 是**跟着当前 macOS 编的**：在 macOS 27 上装
#    python@3.12，装出来的是从源码编的（minos 27.0），这个 framework
#    会被原样打进 .app —— 于是一个写着「支持 macOS 11」的 app，
#    实际**只有 macOS 27 跑得起来**（dyld 拒绝加载 minos 更高的 dylib）。
#    自家机器上用没问题；要给用旧 macOS 的人，得换个部署目标更低的
#    Python 来打包（python.org 的 python-3.12.10-macos11.pkg 是 minos 11.0）。
FW_PY="$APP/Contents/Frameworks/Python.framework/Versions/Current/Python"
if [ -f "$FW_PY" ]; then
  PY_MINOS="$(otool -l "$FW_PY" 2>/dev/null | grep -A4 LC_BUILD_VERSION | awk '/minos/{print $2; exit}')"
  PY_MINOS_MAJOR="${PY_MINOS%%.*}"
  if [ -n "$PY_MINOS_MAJOR" ] && [ "$PY_MINOS_MAJOR" -gt 13 ]; then
    echo
    echo "⚠️  打包进去的 Python 要求 macOS ${PY_MINOS} —— 这个 app 在旧 macOS 上跑不起来"
    echo "   （自家机器没问题；要给别人用，换个部署目标更低的 Python 来打包）"
  fi
fi

# ── 产物 ────────────────────────────────────────────────────
mkdir -p "$OUT_DIR"
rm -rf "$OUT_DIR/$APP_NAME.app"
cp -R "$APP" "$OUT_DIR/"

# ⚠️ **产物落在 exFAT 上 → 又会冒出 AppleDouble 文件** ——
#    在这里清掉，别让几百个 `._*` 混在 .app 里。
find "$OUT_DIR/$APP_NAME.app" \( -name '._*' -o -name '.DS_Store' \) -delete

# ⚠️ **产物本身也要验一遍签名** ——
#    拷贝本身不破坏签名（实测：cp -R 到 exFAT 后验签照样过），
#    但这一步最靠近「交付」—— 装之前不用再验，验过了。
#    必须在上面删完 ._ 之后再验：那些 ._ 文件不在签名封印里，
#    留着会被 --strict 判成「unsealed contents」。
if ! codesign -v --strict --deep "$OUT_DIR/$APP_NAME.app"; then
  echo "❌ 产物签名验不过 —— 别发"
  exit 1
fi

# ⚠️ **报大小不能用 `du`** ——
#    这个盘是 exFAT，簇大小 1MB，`du` 会把每个文件都往上凑到整簇
#    （实测报 610MB，真实 85MB）。用 python 算真实大小。
REAL_SIZE="$("$PY" - "$OUT_DIR/$APP_NAME.app" <<'PYEOF'
import os, sys
total = 0
for root, _dirs, files in os.walk(sys.argv[1]):
    for name in files:
        try:
            total += os.path.getsize(os.path.join(root, name))
        except OSError:
            pass
print(f"{total / 1024 / 1024:.0f}MB")
PYEOF
)"

echo
echo "✅ 打好了：${OUT_DIR}/${APP_NAME}.app（真实大小 ${REAL_SIZE}）"
echo
echo "   装到「应用程序」（⚠️ 用 ditto，别用 cp —— 这个盘上的"
echo "   AppleDouble 文件会被一起拷进去）："
echo "     osascript -e 'tell application \"${APP_NAME}\" to quit'   # 先退旧的！"
echo "     ditto \"$OUT_DIR/$APP_NAME.app\" \"/Applications/${APP_NAME}.app\""
echo "     xattr -dr com.apple.quarantine \"/Applications/${APP_NAME}.app\""
echo
echo "   ⚠️ **目标路径要写全**（写 \"/Applications/\" 实测不会落地），"
echo "      **装完核对 hash**，两行 sha256 必须一样："
echo "        shasum -a 256 \"$OUT_DIR/$APP_NAME.app/Contents/MacOS/$APP_NAME\" \\"
echo "                     \"/Applications/${APP_NAME}.app/Contents/MacOS/$APP_NAME\""
echo
echo "   ⚠️ 已做 ad-hoc 签名，但**没公证** —— 第一次打开会被拦："
echo "     右键点 .app → 「打开」→ 再点「打开」"
echo "     或者上面那条 xattr 命令"
echo
echo "   ⚠️ 模型和三套 ML venv **没有打包**（2.8GB）——"
echo "     它们还在 ~/Library/Application Support/MiniMedia/ 和配置指的目录里。"
echo "     换机器用要先装那三套环境（见 requirements/）。"
