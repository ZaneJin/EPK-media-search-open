#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""重发公开仓 EPK-media-search-open 的 v1.0.0 Release（源码 tarball）。

⚠️ 附件名必须 ASCII（GitHub 上传接口不吃中文名）。
⚠️ 大附件用 urllib 传会被对端断连 → 用 curl。
"""
import hashlib
import json
import os
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

REPO = "ZaneJin/EPK-media-search-open"
TAG = "v1.0.0"
API = f"https://api.github.com/repos/{REPO}"
TARBALL = "dist/EPK-media-search-open-1.0.0-source.tar.gz"

TOKEN = subprocess.run(
    ["security", "find-internet-password", "-s", "github.com",
     "-a", "x-access-token", "-w"],
    capture_output=True, text=True).stdout.strip()
if not TOKEN:
    sys.exit("拿不到 token")


def sha256_of(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for blk in iter(lambda: fh.read(1 << 20), b""):
            h.update(blk)
    return h.hexdigest()


def api(method, url, data=None):
    hdr = {
        "Authorization": f"Bearer {TOKEN}",
        "Accept": "application/vnd.github+json",
        "User-Agent": "epk-release",
    }
    body = json.dumps(data).encode() if data is not None else None
    if body is not None:
        hdr["Content-Type"] = "application/json"
    r = urllib.request.Request(url, data=body, headers=hdr, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(r, timeout=120) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        print(e.status, e.read().decode()[:800], file=sys.stderr)
        raise


def curl_upload(url, path, name):
    url = f"{url}?name={urllib.parse.quote(name)}"
    cmd = ["curl", "-sS", "--fail-with-body", "--http1.1", "--retry", "4",
           "--retry-all-errors", "--retry-delay", "3", "-X", "POST",
           "-H", f"Authorization: Bearer {TOKEN}",
           "-H", "Content-Type: application/octet-stream",
           "--data-binary", f"@{path}", url]
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode != 0:
        print(p.stdout[:800], p.stderr[:800], file=sys.stderr)
        raise SystemExit(f"上传 {name} 失败")
    return json.loads(p.stdout)


SHA = sha256_of(TARBALL)
SIZE = os.path.getsize(TARBALL)
print(f"{TARBALL}  {SIZE} 字节  sha256 = {SHA}")

NOTES = """## EPK数据库 1.0.0 —— 源码包

**不想自己打包？** 直接下现成的成品：
**[EPK-media-search-open-app](https://github.com/ZaneJin/EPK-media-search-open-app)**
—— 解压就是 `EPK数据库.app`，拖进「应用程序」就能用。

这个包是**源码**：解包后照 README 走 `./setup.sh` 就能跑，
或者 `./build_app.sh` 自己打成 .app。

### 装起来

```bash
tar xzf EPK-media-search-open-1.0.0-source.tar.gz
cd EPK-media-search-open-1.0.0
./setup.sh            # 主程序依赖
./setup.sh --ml --models   # 机器学习环境 + 模型（约 6.7 GB，可选）
./run_desktop.sh      # 跑起来
```

### 国内网络 ⚠️

`huggingface.co` 和 `raw.githubusercontent.com` 在国内直连是**完全不通**的
（实测连接直接失败），模型基本都在这两个地方。装模型前先设镜像：

```bash
export HF_ENDPOINT=https://hf-mirror.com
export MINIMEDIA_GH_PREFIX=https://ghproxy.net/
export PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple
./setup.sh --ml --models
```

不想手动设的话，去 [app 仓](https://github.com/ZaneJin/EPK-media-search-open-app)
下 **`install-models（CN地区）.command`** —— 双击就行，镜像已经配好。

### 这一版修了什么

- **`build_app.sh` 改完 `Info.plist` 没重新签名** —— PyInstaller 打包时签过一次，
  脚本后面又用 PlistBuddy 改了 `Info.plist`，签名和内容对不上，
  macOS 会报 `invalid Info.plist (plist or signature have been modified)`。
  现在会补一次 ad-hoc 签名（不需要 Apple 开发者账号）。
- **打包进去的 Python 会锁死「能用哪些 macOS」** —— Homebrew 的 Python 跟着当前
  macOS 编，在 macOS 27 上编出来的部署目标是 macOS 27，打进 app 就只有
  macOS 27 跑得起来。脚本现在会检查并提醒。
- **模型下载有六个静默失败**（全世界都中招，不只是国内网络）——
  silero-vad / buffalo_l / SigLIP 三个下载方式引用的东西压根不存在或没装，
  Whisper 下的是错的仓库（文件名叫 `model.safetensors`，而 mlx 只认 `weights.safetensors`），
  YOLOE 要用的 `mobileclip2_b.ts` 从来没下过。
  这些失败全被 `|| warn` 吞掉，用户只看到一行警告，功能「就是没反应」。
  现在全部修好，而且**失败会明说是哪个模型、为什么**。
- **`setup.sh --ml` 总是返回退出码 1** —— 最后一行 `[ "$DO_ML" = "0" ] && info ...`
  在带 `--ml` 时条件为假，`set -e` 就整个脚本退出 1 —— **装成功了也报「❌ 装的时候出错了」**。

### 校验

```
EPK-media-search-open-1.0.0-source.tar.gz
sha256  {SHA}
```

### 许可

[AGPL-3.0](LICENSE)（源码与程序本体）。
模型权重各有各的许可 —— **InsightFace buffalo_l 上游声明仅限非商业研究用途，
商用要另行授权**；其余（SigLIP / YOLOE / Whisper / silero-vad）商用没问题。
完整清单见 [MODEL_LICENSES.md](https://github.com/ZaneJin/EPK-media-search-open/blob/main/MODEL_LICENSES.md)。
""".replace("{SHA}", SHA)

# 1. 同名的 release 先删掉重发
try:
    st, rel = api("GET", f"{API}/releases/tags/{TAG}")
    print(f"删掉旧 release id={rel['id']}")
    api("DELETE", f"{API}/releases/{rel['id']}")
except urllib.error.HTTPError as e:
    if e.code != 404:
        raise

# 2. 建 release
st, rel = api("POST", f"{API}/releases", {
    "tag_name": TAG,
    "target_commitish": "main",
    "name": "EPK数据库 1.0.0 —— 源码包",
    "body": NOTES,
    "draft": False,
    "prerelease": False,
})
print(f"release 建好了：{rel['html_url']}  id={rel['id']}")
upload_url = rel["upload_url"].split("{")[0]

# 3. 传附件
name = os.path.basename(TARBALL)
print(f"上传 {name}（{SIZE} 字节）…")
out = curl_upload(upload_url, TARBALL, name)
print(f"  → {out.get('name')}  {out.get('size')} 字节")
print(f"    {out.get('browser_download_url')}")

print("\n完成 ✅")
