#!/usr/bin/env python3
"""阶段29：「搜说过的内容」也带筛选条件 —— 前端 UI 测试。

跑法：
    python3 -I tests/test_ui_content_filter.py

测什么（对应《阶段29验收标准.md》§六 的 B1/B2/B3）：
  B1. 前端把 dir / ext / sort 发给 /api/search-content
      B1a 请求 URL 里有 dir=
      B1b 结果真的少了（不是照旧全量）
      B1c ext 也跟着发
  B2. 模式切换后筛选条件仍然生效
      B2a 内容模式 → 文件名模式 → 内容模式，条件还在
      B2b 切到「看画面」再切回来，条件还在
  B3. 没结果时的提示说清是筛选挡掉的
  C.  没有 JS 报错

⚠️ 不跑真模型、不读任何图像。转写句子直接写进库。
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

from _common import Report  # noqa: E402
from _ui_common import (  # noqa: E402
    TestServer, console_errors_filtered, failed_requests_filtered,
    find_playwright_python, playwright_available,
)

R = Report("阶段29 前端 UI：内容搜索带筛选")


def seed_db(root: Path, db: Path, data_dir: Path) -> None:
    """造一个带多层目录 + 转写句子的库。

    ⚠️ 目录必须有多层 —— 要验「选父目录连带命中子目录」。
    ⚠️ 转写句子写在**不同素材**里 —— write_transcript 是「先删后插」，
       同一个素材写第二句会把第一句冲掉。
    """
    import mini_media_db as mdb
    import transcript as tx

    files = [
        "4月份/a.mp4",
        "4月份/4月21号/b.mp4",
        "01/c.mp4",
        "人物参考照测试/导演乙/d.jpg",
    ]
    for rel in files:
        full = root / rel
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_bytes(b"X" * 50)

    con = mdb.connect(str(db))
    try:
        tx.ensure_transcript_schema(con)
        # ⚠️ 必须跳过数据目录 ——
        #    项目模式下数据目录在素材目录里面（<项目>/.素材库/），
        #    不跳过的话 .素材库 会被当成素材扫进库，目录树里会多一个节点。
        #    应用里的扫描一直带着 skip_dirs（jobs._skip_dirs_for），这里跟应用一致。
        mdb.scan(str(root), con, skip_dirs=[str(data_dir)])
        for rel in ("4月份/a.mp4", "4月份/4月21号/b.mp4", "01/c.mp4"):
            aid = int(con.execute("SELECT asset_id FROM assets WHERE path=?",
                                   (rel,)).fetchone()[0])
            tx.write_transcript(con, aid,
                                [{"start_ms": 0, "end_ms": 1000, "text": "今天下雨了"}],
                                sha256="x")
        con.commit()
    finally:
        con.close()


def open_filter_panel(page) -> None:
    """确保筛选面板是打开的（点按钮是**切换**）。"""
    if page.is_visible("#filter-panel"):
        return
    page.click("#btn-filter-toggle")
    page.wait_for_selector("#filter-panel:not(.hidden)", timeout=8000)
    page.wait_for_timeout(300)


def open_dir_tree(page) -> None:
    """确保目录树是打开的（点按钮是切换，先看状态再决定点不点）。"""
    if page.is_visible("#filter-dir-tree"):
        return
    page.click("#filter-dir-btn")
    page.wait_for_selector("#filter-dir-tree:not(.hidden)", timeout=8000)
    page.wait_for_timeout(300)


def pick_dir(page, path: str) -> None:
    """在目录树里**换**一个目录（这个 helper 的语义是「换」）。

    ⚠️ 阶段49：目录改成**多选**了 —— 点一下是**加**进去，
       再点同一个才是去掉。
       这个 helper 以前是单选（点一下就换掉了），
       所以现在要先点「全部目录」清掉，再选新的。
       （多选本身由 test_ui_filter_panel.py 的 G2~G5 测。）
    """
    open_filter_panel(page)
    open_dir_tree(page)
    page.click("#filter-dir-tree-body [data-dir-clear]")
    page.wait_for_timeout(400)
    page.click(f"#filter-dir-tree-body [data-dir='{path}']")
    page.wait_for_timeout(1200)


def main() -> int:
    py = find_playwright_python()
    if not playwright_available(py):
        R.skip("整个套件", f"{py} 里没有 playwright + pillow")
        return R.finish()
    return subprocess.run([py, "-I", __file__],
                          env={**os.environ, "MM_UI_INNER": "1"}).returncode


def inner_main() -> int:
    from playwright.sync_api import sync_playwright

    tmp = Path(tempfile.mkdtemp(prefix="mmcfilter_"))
    try:
        root = tmp / "素材"
        root.mkdir(parents=True)
        data_dir = root / ".素材库"
        data_dir.mkdir()
        db = data_dir / "mini_media.db"
        seed_db(root, db, data_dir)

        with TestServer(root, db, data_dir / "thumbs", data_dir=data_dir) as srv:
            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                page = browser.new_page(viewport={"width": 1400, "height": 1000})
                errors = console_errors_filtered(page)
                failed = failed_requests_filtered(page)
                content_urls: list[str] = []
                page.on("request", lambda r: content_urls.append(r.url)
                        if "/api/search-content" in r.url else None)

                page.goto(srv.base, wait_until="domcontentloaded")
                page.wait_for_timeout(900)

                # ── 切到「搜说过的内容」 ──
                page.click("#mode-content")
                page.wait_for_timeout(600)
                page.fill("#search-input", "下雨")
                page.press("#search-input", "Enter")
                page.wait_for_timeout(1600)

                R.section("A. 不带筛选 → 全部命中")
                R.check("命中 3 个素材", page.inner_text("#count-num").strip(), "3")
                rows = page.query_selector_all("#content-list > div")
                R.check("列表有 3 行", len(rows), 3)
                R.check_true("请求发出去了", len(content_urls) > 0, str(content_urls[-1:]))
                R.check_true("请求里**没有** dir（还没筛）",
                             "dir=" not in content_urls[-1], content_urls[-1])
                # ⚠️ 阶段62：排序功能已删 —— 请求里**不该**再有 sort。
                R.check_true("请求里**没有** sort（排序已删）",
                             "sort=" not in content_urls[-1], content_urls[-1])

                # ── B1a/B1b. 选目录 → 请求带 dir，结果变少 ──
                R.section("B1. 前端把 dir 发给 /api/search-content")
                content_urls.clear()
                pick_dir(page, "4月份")
                R.check("按钮上显示选中的目录",
                        page.inner_text("#filter-dir-label"), "4月份")
                R.check_true("请求 URL 里有 dir=",
                             "dir=" in content_urls[-1], content_urls[-1])
                R.check_true("dir 的值是 4月份（URL 编码）",
                             "4%E6%9C%88%E4%BB%BD" in content_urls[-1],
                             content_urls[-1])
                R.check("筛选后命中 2 个素材",
                        page.inner_text("#count-num").strip(), "2")
                rows = page.query_selector_all("#content-list > div")
                R.check("列表只剩 2 行", len(rows), 2)
                # 命中的确实都在 4月份 下面
                folders = page.eval_on_selector_all(
                    "#content-list > div p.text-\\[11px\\]",
                    "els => els.map(e => e.getAttribute('title'))")
                R.check_true("命中的都在 4月份 下",
                             all(f and f.startswith("4月份") for f in folders),
                             str(folders))

                R.section("B1c. ext 也跟着发")
                content_urls.clear()
                page.select_option("#filter-ext", "jpg")
                page.wait_for_timeout(1400)
                R.check_true("请求 URL 里有 ext=jpg",
                             "ext=jpg" in content_urls[-1], content_urls[-1])
                R.check("jpg + 4月份 → 0 个（库里 4月份 下只有 mp4）",
                        page.inner_text("#count-num").strip(), "0")
                # 撤掉 ext 筛选
                page.select_option("#filter-ext", "")
                page.wait_for_timeout(1400)
                R.check("撤掉 ext → 回到 2 个",
                        page.inner_text("#count-num").strip(), "2")

                # ── B2a. 模式切换 ──
                #
                # ⚠️ 阶段32：切模式现在会**清空输入框**（不再拿旧词重搜），
                #    所以这里不能再断言「切回来还是 2 个」。
                #    筛选项是**另一个东西** —— 它在顶栏，两个模式共用，
                #    切模式不影响它。
                R.section("B2a. 文件名模式 ↔ 内容模式，筛选条件还在")
                content_urls.clear()
                page.click("#mode-name")
                page.wait_for_timeout(1500)
                R.check("切到文件名模式后目录筛选还在",
                        page.inner_text("#filter-dir-label"), "4月份")
                R.check("切到文件名模式后输入框被清空了（阶段32）",
                        page.input_value("#search-input"), "")
                page.click("#mode-content")
                page.wait_for_timeout(1600)
                R.check("切回内容模式后目录筛选还在",
                        page.inner_text("#filter-dir-label"), "4月份")
                R.check("切回内容模式后输入框还是空的（阶段32）",
                        page.input_value("#search-input"), "")
                R.check_true("切模式不拿旧词重搜（没发请求）",
                             len(content_urls) == 0, str(content_urls))
                # 重新搜一次，把状态恢复回来（后面的 B2b 要测「切板块回来」）
                page.fill("#search-input", "下雨")
                page.press("#search-input", "Enter")
                page.wait_for_timeout(1600)
                R.check("重新搜「下雨」→ 还是 2 个（筛选还在）",
                        page.inner_text("#count-num").strip(), "2")

                # ── B2b. 切到「看画面」再回来 ──
                R.section("B2b. 切到「看画面」再切回来，筛选条件还在")
                page.click("#tab-vision")
                page.wait_for_timeout(1400)
                R.check("看画面板块里目录筛选还是「4月份」",
                        page.inner_text("#filter-dir-label"), "4月份")
                page.click("#tab-dialogue")
                page.wait_for_timeout(1400)
                R.check("切回搜台词板块目录筛选还是「4月份」",
                        page.inner_text("#filter-dir-label"), "4月份")
                R.check("内容列表还是 2 行",
                        len(page.query_selector_all("#content-list > div")), 2)

                # ── B3. 空状态提示 ──
                R.section("B3. 没结果时提示说清是筛选挡掉的")
                # 换到一个**没有转写**的目录（人物参考照测试/导演乙/d.jpg 没句子）
                pick_dir(page, "人物参考照测试")
                page.wait_for_timeout(800)
                R.check("换个目录后命中 0 个",
                        page.inner_text("#count-num").strip(), "0")
                R.check_true("空状态可见", page.is_visible("#content-empty"), "")
                hint = page.inner_text("#content-empty-hint")
                print(f"     空状态提示: {hint}")
                R.check_true("提示里写了「当前筛选」", "当前筛选" in hint, hint)
                R.check_true("提示里写了是哪个目录",
                             "人物参考照测试" in hint, hint)

                # ── C. 控制台 ──
                R.section("C. 控制台")
                real_errors = [e for e in errors if "Failed to load resource" not in e]
                R.check_true("没有 JS 报错", not real_errors, str(real_errors[:3]))
                real_failed = [f for f in failed
                               if "ERR_ABORTED" not in str(f)
                               and "/api/preview" not in str(f)
                               and "/api/frames" not in str(f)]
                R.check_true("没有失败请求", not real_failed, str(real_failed[:3]))
                browser.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return R.finish()


if __name__ == "__main__":
    sys.exit(inner_main() if os.environ.get("MM_UI_INNER") == "1" else main())
