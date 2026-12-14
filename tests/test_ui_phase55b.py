#!/usr/bin/env python3
"""阶段55 补充小修改：改名（「本地媒体数据库」/「迷你素材库」→「EPK数据库」）。

跑法：
    python3 -I tests/test_ui_phase55b.py

测什么：
  A. 界面三处（<title> / 顶栏主标题 / 页脚）都显示 EPK数据库
  B. 界面上**不再出现**旧名字
  C. /docs 的标题是「EPK数据库 API」
  D. **源码级**：整个 stage0/ 里（除了阶段文档）搜不到旧名字
  E. 磁盘路径**没被动过** —— MiniMedia / mini-media / .素材库 还在原处

⚠️ 只看 DOM 和文本，不读任何图像。
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
STAGE0_DIR = TESTS_DIR.parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
if str(STAGE0_DIR) not in sys.path:
    sys.path.insert(0, str(STAGE0_DIR))

from _common import Report, STAGE0_DIR as _STAGE0  # noqa: E402
from _ui_common import (  # noqa: E402
    TestServer, console_errors_filtered, failed_requests_filtered,
    find_playwright_python, playwright_available,
)

R = Report("阶段55 补充小修改：改名 EPK数据库")

# 旧名字 —— 界面上、代码里都不该再有
OLD_NAMES = ("本地媒体数据库", "迷你素材库")
NEW_NAME = "EPK数据库"


def main() -> int:
    py = find_playwright_python()
    if not playwright_available(py):
        R.skip("整个套件", f"{py} 里没有 playwright + pillow")
        return R.finish()
    return subprocess.run([py, "-I", __file__],
                          env={**os.environ, "MM_UI_INNER": "1"}).returncode


def inner_main() -> int:
    from playwright.sync_api import sync_playwright

    tmp = Path(tempfile.mkdtemp(prefix="mm-p55b-"))
    try:
        root = tmp / "素材"
        root.mkdir(parents=True)
        (root / "镜头.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"0" * 80)
        data_dir = root / ".素材库"
        data_dir.mkdir()

        with TestServer(root, data_dir / "mini_media.db", data_dir / "thumbs",
                        data_dir=data_dir) as srv:
            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                page = browser.new_page()
                errors = console_errors_filtered(page)
                failed = failed_requests_filtered(page)

                page.goto(srv.base, wait_until="domcontentloaded")
                page.wait_for_timeout(900)

                # ══════════════ A. 界面三处 ══════════════
                R.section("A. 界面三处都显示 EPK数据库")
                title = page.title()
                R.check_true("<title> 是 EPK数据库",
                             NEW_NAME in title, title)

                header_text = page.inner_text("header")
                R.check_true("顶栏主标题是 EPK数据库",
                             NEW_NAME in header_text, header_text[:120])

                footer_text = page.inner_text("footer")
                R.check_true("页脚是 EPK数据库",
                             NEW_NAME in footer_text, footer_text[:120])
                R.check_true("页脚有影视向的副标题",
                             "影视资料" in footer_text, footer_text[:120])

                # ══════════════ A2. 字距 ══════════════
                R.section("A2. 标题的字距是 tracking-wider（不是负的 tight）")
                # ⚠️ 原来用 tracking-tight = -0.025em（**负**字距）——
                #    中英混排（「EPK」+「数据库」）挤在一起，很小气。
                #    改成 tracking-wider = 0.05em。
                #
                # 这条断言防的是「谁哪天顺手改回 tracking-tight」——
                # 那是**负**的，不测出来根本看不出来。
                ls = page.evaluate(
                    """() => {
                        const el = document.querySelector('header span.text-xl');
                        if (!el) return null;
                        return {
                            ls: getComputedStyle(el).letterSpacing,
                            fs: getComputedStyle(el).fontSize,
                        };
                    }""")
                R.check_true("标题元素找得到", ls is not None, "")
                if ls:
                    ls_px = float(ls["ls"].replace("px", ""))
                    fs_px = float(ls["fs"].replace("px", ""))
                    R.check_true("字距是正的（不是 tracking-tight）",
                                 ls_px > 0, f"{ls['ls']} @ {ls['fs']}")
                    # tracking-wider = 0.05em；容差 ±0.3px 够浮点误差用
                    R.check_true("字距 ≈ 0.05em（tracking-wider）",
                                 abs(ls_px - fs_px * 0.05) < 0.3,
                                 f"{ls['ls']} @ {ls['fs']}（期望 {fs_px*0.05:.2f}px）")

                # ══════════════ B. 旧名字没了 ══════════════
                R.section("B. 界面上不再出现旧名字")
                body_text = page.inner_text("body")
                for old in OLD_NAMES:
                    R.check_true(f"页面上没有「{old}」",
                                 old not in body_text, body_text[:200])

                # ══════════════ C. /docs 的标题 ══════════════
                R.section("C. /docs 的标题是「EPK数据库 API」")
                import urllib.request
                with urllib.request.urlopen(f"{srv.base}/openapi.json",
                                            timeout=30) as r:
                    import json
                    spec = json.loads(r.read().decode("utf-8"))
                R.check("OpenAPI 的 title",
                        spec.get("info", {}).get("title"),
                        "EPK数据库 API")
                for old in OLD_NAMES:
                    R.check_true(f"OpenAPI 里没有「{old}」",
                                 old not in str(spec.get("info", {})), "")

                # ══════════════ I. 没有 JS 报错 ══════════════
                R.section("I. 控制台没有 JS 报错")
                R.check("控制台没有报错", list(errors), [])
                R.check("没有失败的请求", list(failed), [])

                browser.close()

        # ══════════════ D. 源码级：搜不到旧名字 ══════════════
        R.section("D. 源码里搜不到旧名字（除了阶段文档）")
        # ⚠️ 阶段文档是**历史记录** —— 阶段22 那篇就是描述
        #    「合并成『本地媒体数据库』」这件事的。
        #    历史记录不改（改了就是在篡改历史）。
        #    所以这一段扫的时候跳过所有 *.md。
        skip_suffixes = {".md"}
        hits: list[str] = []
        for path in sorted(_STAGE0.rglob("*")):
            if not path.is_file():
                continue
            if path.suffix in skip_suffixes:
                continue
            if path.name.endswith((".pyc", ".db", ".zip")):
                continue
            # ⚠️ **跳过这个文件自己** —— 它按设计就写着旧名字
            #    （不然拿什么去搜别人？）。
            if path.resolve() == Path(__file__).resolve():
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            for old in OLD_NAMES:
                if old in text:
                    # 行号帮定位
                    for i, line in enumerate(text.splitlines(), 1):
                        if old in line:
                            hits.append(f"{path.relative_to(_STAGE0)}:{i} 「{old}」")
        R.check("源码里没有旧名字", hits, [])

        # ══════════════ E. 磁盘路径没被动过 ══════════════
        R.section("E. 磁盘上的路径没被改（改名只改名字，不迁数据）")
        # ⚠️ 这是**约定**，不是代码保证 —— 写成断言才不会被忘掉。
        #    以后有人顺手把 Application Support/MiniMedia 也改成 EPK，
        #    这段就会红。
        app_support = Path.home() / "Library/Application Support/MiniMedia"
        R.check_true("Application Support/MiniMedia 还在",
                     app_support.is_dir(), str(app_support))
        # ⚠️ **不能只靠「本机这个目录在不在」来判断「路径有没有被改名」** ——
        #    新装的机器 / CI runner 上那三个 ML venv 压根不存在
        #    （还没装 ML 环境），断言会红，但跟「路径被改名了」毫无关系。
        #    （CI 上就是这么红的 —— 第一次跑 CI。）
        #    所以分两层：**本机有才查**（目录确实还在）
        #    + **源码级**（路径名没被改 —— 这才是「约定」本身）。
        if all((app_support / v).is_dir()
               for v in ("ai_env", "vision_env", "face_env")):
            R.check_true("三套 ML venv 还在", True, str(app_support))
        else:
            R.skip("三套 ML venv 还在", "本机没装 ML 环境（CI / 新机器）")
        if (Path.home() / "Library/Application Support/mini-media").is_dir():
            R.check_true("默认数据目录 mini-media 还在", True, "")
        else:
            R.skip("默认数据目录 mini-media 还在",
                   "本机没有默认数据目录（CI / 新机器）")

        # ⚠️ **源码级的才是约定本身** —— 路径名不许被改。
        #    （不管本机有没有那些目录，这条都得成立。）
        _all_src = "\n".join(
            f.read_text(encoding="utf-8", errors="replace")
            for f in sorted(_STAGE0.glob("*.py"))
        )
        R.check_true("源码里所有 Application Support 都还是 MiniMedia",
                     "Application Support/EPK" not in _all_src, "")
        R.check_true("源码里没有把数据目录改成新名字",
                     "Application Support/epk-media" not in _all_src
                     and "Application Support/epk_media" not in _all_src, "")
        # 代码里也不该出现「改名后的路径」
        api_text = (_STAGE0 / "api.py").read_text(encoding="utf-8")
        R.check_true("api.py 里的支持目录还是 MiniMedia",
                     "Application Support/MiniMedia" in api_text, "")
        R.check_true("api.py 里没有 EPK 路径",
                     "Application Support/EPK" not in api_text, "")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return R.finish()


if __name__ == "__main__":
    if os.environ.get("MM_UI_INNER"):
        sys.exit(inner_main())
    sys.exit(main())
