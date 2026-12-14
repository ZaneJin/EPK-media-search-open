#!/usr/bin/env bash
# 阶段57 附加：给 EPK数据库.app 签名 + 公证。
#
# 跑法：
#     ./sign_app.sh                 # 签本地这版的 .app
#     ./sign_app.sh --notarize      # 签完顺便公证（要在外网）
#
# ⚠️ **这一步需要 Apple 开发者账号**（每年 $99 的 Apple Developer Program）。
#    没有账号就**先别跑** —— 阶段57 的未签名版已经能用
#    （右键 → 「打开」就能绕过 Gatekeeper）。
#
# ⚠️ **签名解决的是三件事**：
#    1. Gatekeeper 一打开就拦（未签名：右键「打开」绕过；
#       已签名：双击直接开）；
#    2. **外接盘授权会保留** —— TCC 的授权是按 app 记的，
#       重新构建（哪怕签名没变，binary 变了）授权就可能失效，要重新点一次；
#       签了名 + 公证之后，授权更稳定；
#    3. 能分发给别人（没公证的包对方机器上一样会被拦）。
#
# ── 需要准备什么 ────────────────────────────────────────────
#
#   1) Developer ID 证书（"Developer ID Application"，不是 Apple Development）
#      装在本机钥匙串里：
#          security find-identity -v -p codesigning
#      能看到一行带 "(Developer ID Application: 你的名字)" 的就是。
#
#   2) 公证用的凭据。**不要把密码写进这个文件或者 git** ——
#      用钥匙串里存好的 notarytool 档案：
#          xcrun notarytool store-credentials "epk-notary" \
#            --apple-id "you@example.com" \
#            --team-id "XXXXXXXXXX" \
#            --password "app-specific-password"
#      （app-specific-password 在 appleid.apple.com 上生成，
#        不是你的 Apple ID 密码。）
#
#   3) 装好 Xcode 命令行工具（`xcode-select --install`）。
#
# ── 不想公证？ ──────────────────────────────────────────────
#    不公证也能签，签名和公证是**两件独立的事**：
#      签名   → 让 Gatekeeper 认得这是谁做的
#      公证   → 让 Gatekeeper 验得过 Apple 的「通行证」
#    少了公证，对方机器上还是要右键「打开」。
#    但**外接盘授权那件事，签名本身就有效**，不必等公证。
set -euo pipefail
cd "$(dirname "$0")"

STAGE_DIR="$(pwd -P)"
APP_NAME="EPK数据库"
BUNDLE_ID="com.epkdb.desktop"
APP="$STAGE_DIR/dist/$APP_NAME.app"
KEYCHAIN_PROFILE="epk-notary"      # notarytool 的凭据档案名

NOTARIZE=0
[ "${1:-}" = "--notarize" ] && NOTARIZE=1

# ── 前置检查 ────────────────────────────────────────────────
if [ ! -d "$APP" ]; then
  echo "❌ 找不到 $APP —— 先跑 ./build_app.sh"
  exit 1
fi

echo "── 找证书 ──────────────────────────────────────────"
# ⚠️ **只认 Developer ID Application** ——
#    Apple Development 证书签出来的包分发不了（Gatekeeper 不认）。
IDENTITY="$(security find-identity -v -p codesigning \
  | grep 'Developer ID Application' \
  | head -1 | sed 's/.*"\(.*\)"/\1/')"
if [ -z "$IDENTITY" ]; then
  echo "❌ 没找到 Developer ID Application 证书。"
  echo "   看看有哪些：security find-identity -v -p codesigning"
  echo "   （Apple Development 证书不能用 —— 分发不了）"
  exit 1
fi
echo "   用这张：$IDENTITY"

# ⚠️ **entitlements** ——
#    打包出来的 app 要用摄像头 / 麦克风吗？暂时不要。
#    但**加固运行时**（hardened runtime）必须开，
#    不开公证会直接被拒。
#
#    这里只放一条最小权限：**允许用户选文件夹**（TCC 的
#    NSOpenPanel 需要，否则选了也读不了）。
ENTITLEMENTS="$STAGE_DIR/dist/entitlements.plist"
cat > "$ENTITLEMENTS" <<'EOF'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <!-- 用户自己选文件夹（素材库在外接盘上）-->
    <key>com.apple.security.files.user-selected.read-write</key>
    <true/>
    <!-- app 要调 Finder（打开项目、在访达中显示素材）-->
    <key>com.apple.security.automation.apple-events</key>
    <true/>
</dict>
</plist>
EOF

echo
echo "── 签名 ────────────────────────────────────────────"
# ⚠️ **--options runtime** = 加固运行时（公证的硬性要求）。
# ⚠️ **--timestamp** = 时间戳服务器签名 ——
#    证书过期之后签名依然有效（对方不会突然看到「证书已过期」）。
codesign --force --deep --options runtime --timestamp \
  --entitlements "$ENTITLEMENTS" \
  --sign "$IDENTITY" "$APP"

echo "── 验签 ────────────────────────────────────────────"
# ⚠️ **--strict** —— 不带这个它对一部分问题会放水。
codesign --verify --deep --strict --verbose=2 "$APP"
# ⚠️ **--test-requirement '=designated => anchor apple generic'** ——
#    验的是「Apple 认得这个签名」，不是「文件没被改过」。
codesign --verify --test-requirement '=designized => anchor apple generic' \
  --verbose=2 "$APP" 2>&1 | tail -2

# ⚠️ **Gatekeeper 自己怎么看这个 app** ——
#    这一步能提前看出「对方机器上会被不会拦」。
echo "── Gatekeeper 评估 ───────────────────────────────"
spctl --assess --type execute --verbose=4 "$APP" 2>&1 | tail -3 || true

if [ "$NOTARIZE" -eq 0 ]; then
  echo
  echo "✅ 签好了（没公证）。"
  echo "   装到「应用程序」："
  echo "     cp -R \"$APP\" /Applications/"
  echo
  echo "   要公证就跑：./sign_app.sh --notarize"
  exit 0
fi

# ── 公证 ────────────────────────────────────────────────────
echo
echo "── 公证 ────────────────────────────────────────────"
# ⚠️ **公证只能对「打包好的 zip」做**，不能对 .app 目录做。
#    而且 zip 里**顶层就是 .app**（多套一层目录 Apple 会拒）。
WORK="$(mktemp -d "${TMPDIR:-/tmp}/epk-notarize.XXXXXX")"
trap 'rm -rf "$WORK"' EXIT
ditto -c -k --keepParent "$APP" "$WORK/EPK.zip"

# ⚠️ **凭据从钥匙串里的档案读** —— 密码不落在这个仓库里。
if ! xcrun notarytool history "$KEYCHAIN_PROFILE" >/dev/null 2>&1; then
  echo "❌ 钥匙串里没有 notarytool 凭据档案 '$KEYCHAIN_PROFILE'。"
  echo "   建一个："
  echo "     xcrun notarytool store-credentials \"$KEYCHAIN_PROFILE\" \\"
  echo "       --apple-id \"you@example.com\" --team-id \"XXXXXXXXXX\" \\"
  echo "       --password \"app-specific-password\""
  exit 1
fi

xcrun notarytool submit "$WORK/EPK.zip" \
  --keychain-profile "$KEYCHAIN_PROFILE" \
  --wait

# ⚠️ **staple** —— 把「公证凭据」钉在 app 里。
#    不 staple 的话，对方机器上第一次打开还要联网让 Apple 验一次
#    （离线环境就开不了）。
echo "── stapling ───────────────────────────────────────"
xcrun stapler staple "$APP"
xcrun stapler validate "$APP"

echo "── 最终确认 ────────────────────────────────────────"
codesign --verify --deep --strict --verbose=2 "$APP"
spctl --assess --type execute --verbose=4 "$APP"

echo
echo "✅ 签名 + 公证都完成了。"
echo "   装到「应用程序」："
echo "     cp -R \"$APP\" /Applications/"
echo
echo "   ⚠️ **公证之后建议重装一次** —— 之前那个未签名的副本"
echo "      在「应用程序」里的话，先删掉再拷新的。"
