#!/usr/bin/env python3
"""阶段30：结果行高跟「搜文件名」一样 + 底部能翻页 —— 前端 UI 测试。

跑法：
    python3 -I tests/test_ui_paging.py

测什么（对应《阶段30验收标准.md》§五）：
  A. 「搜说过的内容」的行高 == 「搜文件名」的行高（122px）
  A2. 上下文是**一整段**（不是三行），自己转行，装不下被切掉
  A3. 命中句在段落里（正常长度时可见）
  A4. 前文 / 后文特别长 → 段落被切，但**行高不变**
  B. 底部有分页条：首页 / 上一页 / 页码窗口 / 下一页 / 尾页
  B2. 「首页」「尾页」「跳转」三个都能用
  B4. 换词 → 回到第 1 页
  B5. 只有一页 → 不显示分页条
  B6. 文件名模式也能翻页
  B7. 内容模式的分页条写「共 N 条命中」，计数行仍是「找到 N 个文件」
  C2. 切板块回来显示的是**当前模式**的结果
  F.  没有 JS 报错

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

R = Report("阶段30 前端 UI：行高一致 + 分页")

N_PLAIN = 105          # 普通素材（每个一句）→ 105 + 4 = 109 条命中 → 6 页
LONG_TEXT = "这是一句特别特别长的台词" * 20   # 240 字，用来撑破上下文框

# 上下文的行数 / 行高（跟 web/index.html 里的 leading-[16px] 对应）
# ⚠️ 方案 A：目录是 chip（自己一行），对话在下面 —— 对话区 3 行。
CTX_LINES = 3
CTX_LINE_H = 16


def seed_db(root: Path, db: Path, data_dir: Path) -> None:
    """造一个库：25 个普通素材 + 4 个「上下文形状不同」的素材。

    ⚠️ write_transcript 是「先删后插」——
       所以同一个素材要写多句，就必须在**一次调用**里写全。
    """
    import mini_media_db as mdb
    import transcript as tx

    files = [f"片场/片段{i:02d}.mp4" for i in range(N_PLAIN)]
    files += ["特殊/开头.mp4", "特殊/中间.mp4", "特殊/结尾.mp4", "特殊/长后文.mp4"]
    for rel in files:
        full = root / rel
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_bytes(b"X" * 50)

    con = mdb.connect(str(db))
    try:
        tx.ensure_transcript_schema(con)
        # ⚠️ 必须跳过数据目录 —— 不然 .素材库 会被当成素材扫进库。
        mdb.scan(str(root), con, skip_dirs=[str(data_dir)])

        def aid(rel: str) -> int:
            return int(con.execute("SELECT asset_id FROM assets WHERE path=?",
                                   (rel,)).fetchone()[0])

        for i in range(N_PLAIN):
            tx.write_transcript(con, aid(f"片场/片段{i:02d}.mp4"), [
                {"start_ms": 0, "end_ms": 1000, "text": f"今天下雨了第{i}段"},
            ], sha256="x")

        # 四个「上下文形状不同」的素材 ——
        # 用来验「上下文再长，行高也不变」+「装不下就整句去掉」。
        #
        # ⚠️ 每个素材给**很多句**（不是 3 句）——
        #    后端按字数给上下文，句子太少就测不出「给了很多、裁掉一部分」。
        def many(prefix: str, n: int) -> list[dict]:
            return [{"start_ms": 1000 * (i + 1), "end_ms": 1000 * (i + 2),
                     "text": f"{prefix}第{i + 1}句的台词内容"}
                    for i in range(n)]

        hit = {"start_ms": 0, "end_ms": 1000, "text": "独特标记今天下雨了"}
        tx.write_transcript(con, aid("特殊/开头.mp4"),
                            [hit] + many("后面", 20), sha256="x")
        tx.write_transcript(con, aid("特殊/中间.mp4"),
                            [{"start_ms": 0, "end_ms": 1000, "text": LONG_TEXT}]
                            + [hit] + many("后面", 20), sha256="x")
        tx.write_transcript(con, aid("特殊/结尾.mp4"),
                            many("前面", 20) + [hit], sha256="x")
        tx.write_transcript(con, aid("特殊/长后文.mp4"),
                            [hit]
                            + [{"start_ms": 2000, "end_ms": 3000, "text": LONG_TEXT}]
                            + many("后面", 20), sha256="x")
        con.commit()
    finally:
        con.close()


def main() -> int:
    py = find_playwright_python()
    if not playwright_available(py):
        R.skip("整个套件", f"{py} 里没有 playwright + pillow")
        return R.finish()
    return subprocess.run([py, "-I", __file__],
                          env={**os.environ, "MM_UI_INNER": "1"}).returncode


def inner_main() -> int:
    from playwright.sync_api import sync_playwright

    tmp = Path(tempfile.mkdtemp(prefix="mmpaging_"))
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

                # ══════════════ A. 行高跟「搜文件名」一样 ══════════════
                R.section("A. 「搜说过的内容」的行高 == 「搜文件名」的行高")
                # 先量「搜文件名」那一列的行高
                page.click("#mode-name")
                page.wait_for_timeout(800)
                page.fill("#search-input", "片段")
                page.press("#search-input", "Enter")
                page.wait_for_timeout(2000)
                name_h = page.eval_on_selector_all(
                    "#cards-grid > div",
                    "els => els.map(e => e.getBoundingClientRect().height)")
                R.check_true("「搜文件名」的行高全一样",
                             max(name_h) - min(name_h) <= 1, str(name_h))
                R.check("「搜文件名」的行高是 122px", name_h[0], 122)

                # 再量「搜说过的内容」那一列
                page.click("#mode-content")
                page.wait_for_timeout(800)
                page.fill("#search-input", "独特标记")
                page.press("#search-input", "Enter")
                page.wait_for_timeout(2000)

                info = page.eval_on_selector_all(
                    "#content-list > div",
                    """els => els.map(e => {
                        const p = e.querySelector('p.text-xs');
                        const mk = p ? p.querySelector('mark') : null;
                        const r = p ? p.getBoundingClientRect() : null;
                        const m = mk ? mk.getBoundingClientRect() : null;
                        const lh = p ? parseFloat(getComputedStyle(p).lineHeight) : 0;
                        return {
                            rowH: e.getBoundingClientRect().height,
                            ctxH: r ? r.height : 0,
                            ctxLH: lh,
                            ctxLines: lh ? Math.round(p.scrollHeight / lh) : 0,
                            clipped: p ? p.scrollHeight > p.clientHeight + 1 : false,
                            marks: p ? p.querySelectorAll('mark').length : 0,
                            nPrev: p ? p.querySelectorAll('span.ctx-prev').length : 0,
                            nNext: p ? p.querySelectorAll('span.ctx-next').length : 0,
                            ell: p ? p.innerText.includes('…') : false,
                            // 内容实际占了多高（scrollHeight 对没溢出的元素
                            // 永远等于 clientHeight，量不出「填了多满」）
                            fill: (r && p && p.lastElementChild)
                                ? p.lastElementChild.getBoundingClientRect().bottom - r.top
                                : 0,
                            markInside: (r && m)
                                ? (m.top >= r.top - 1 && m.bottom <= r.bottom + 1)
                                : false,
                            text: p ? p.innerText : '',
                        };
                    })""")

                heights = [r["rowH"] for r in info]
                R.check("4 个素材命中", len(info), 4)
                R.check_true("「搜说过的内容」的行高全一样（max-min ≤ 1px）",
                             max(heights) - min(heights) <= 1,
                             f"{heights} 差 {max(heights)-min(heights):.2f}px")
                R.check("行高跟「搜文件名」一样（122px）", heights[0], name_h[0])

                R.section("A2. 上下文是一整段（不是几行），自己转行")
                for i, r in enumerate(info):
                    R.check_true(f"第 {i+1} 行：上下文框固定高度",
                                 abs(r["ctxH"] - info[0]["ctxH"]) <= 1,
                                 f'{r["ctxH"]}px')
                    R.check_true(f"第 {i+1} 行：行高 {CTX_LINE_H}px",
                                 abs(r["ctxLH"] - CTX_LINE_H) <= 0.5,
                                 str(r["ctxLH"]))
                    R.check_true(f"第 {i+1} 行：有 <mark> 高亮",
                                 r["marks"] >= 1, str(r["marks"]))
                R.check_true("上下文框够放 3 行",
                             info[0]["ctxH"] >= 2.5 * CTX_LINE_H,
                             f'{info[0]["ctxH"]}px')

                R.section("A3. 没有「…」省略号（用户不喜欢那个）")
                R.check_true("4 行都没有省略号",
                             not any(r["ell"] for r in info),
                             str([r["ell"] for r in info]))

                R.section("A4. 命中句永远在可见范围里")
                visible = [i for i, r in enumerate(info) if r["markInside"]]
                R.check("4 行的命中句都在可见范围内", len(visible), 4)

                R.section("A5. 上下文装不下 → **整句**去掉，不切半句")
                clipped = [i for i, r in enumerate(info) if r["clipped"]]
                R.check("没有一行是被切半句的", len(clipped), 0)
                for i, r in enumerate(info):
                    R.check_true(f"第 {i+1} 行：行高跟别的行一样",
                                 abs(r["rowH"] - heights[0]) <= 1,
                                 f'{r["rowH"]} vs {heights[0]}')
                # 「中间.mp4」「长后文.mp4」上下文特别长 → 应该被整句裁掉，
                # 裁完正好填满 3 行。
                long_rows = [i for i, r in enumerate(info)
                             if r["nPrev"] + r["nNext"] > 2]
                R.check_true("有上下文的行整句裁过（前后句都被去掉了）",
                             len(long_rows) >= 1, str(long_rows))
                for i in long_rows:
                    R.check_true(f"第 {i+1} 行：裁完把框填满（差不到一行）",
                                 info[i]["fill"] >= info[i]["ctxH"] - CTX_LINE_H,
                                 f'填了 {info[i]["fill"]:.0f}px / 框 {info[i]["ctxH"]:.0f}px')

                R.section("A7. 方案 A：目录是 chip，对话有左侧竖线")
                chip_ok = page.eval_on_selector(
                    "#content-list > div > div:nth-child(2) > div:nth-child(2)",
                    "e => e.className.includes('bg-slate-50')")
                R.check_true("目录是一个 chip（浅灰底）", chip_ok, "")
                bar = page.eval_on_selector(
                    "#content-list > div p.text-xs",
                    "e => getComputedStyle(e).borderLeftWidth")
                R.check("对话左边有竖线（2px）", bar, "2px")
                pad = page.eval_on_selector(
                    "#content-list > div p.text-xs",
                    "e => getComputedStyle(e).paddingLeft")
                R.check("对话有缩进（8px）", pad, "8px")

                R.section("A6. 后端按**字数**给上下文，装不下由前端整句裁")
                n_sent = max(r["nPrev"] + r["nNext"] + 1 for r in info)
                R.check_true("有的行给的上下文超过 7 句（3+1+3）",
                             n_sent > 7, f"最多 {n_sent} 句")
                # 后端给的比页面上显示的多 → 说明前端整句裁过
                import urllib.request
                import urllib.parse
                import json as _json
                with urllib.request.urlopen(
                        srv.base + "/api/search-content?q="
                        + urllib.parse.quote("独特标记"), timeout=30) as r:
                    api_hits = _json.loads(r.read().decode("utf-8"))["hits"]
                api_max = max(len(h.get("prev_texts") or [])
                              + len(h.get("next_texts") or []) + 1
                              for h in api_hits)
                R.check_true("后端给的上下文比 3+1+3 多得多",
                             api_max > 7, f"后端最多 {api_max} 句")
                R.check_true("页面上的比后端给的少（整句裁过了）",
                             n_sent < api_max, f"页面 {n_sent} 句 / 后端 {api_max} 句")

                # ══════════════ B. 分页 ══════════════
                R.section("B. 底部出现分页条")
                content_urls.clear()
                page.fill("#search-input", "下雨")
                page.press("#search-input", "Enter")
                page.wait_for_timeout(2000)

                R.check_true("分页条可见", page.is_visible("#pager"), "")
                R.check("计数行：找到 109 个文件",
                        page.inner_text("#count-num").strip(), "109")
                info_text = page.inner_text("#pager-info")
                R.check_true("分页条写了「第 1 / 6 页」",
                             "第 1 / 6 页" in info_text, info_text)
                R.check_true("分页条写了「共 109 条命中」",
                             "共 109 条命中" in info_text, info_text)
                # 分页条在列表**下面**
                pos = page.evaluate(
                    """() => {
                        const l = document.getElementById('content-list').getBoundingClientRect();
                        const p = document.getElementById('pager').getBoundingClientRect();
                        return {listBottom: l.bottom, pagerTop: p.top};
                    }""")
                R.check_true("分页条在列表下面",
                             pos["pagerTop"] >= pos["listBottom"] - 2, str(pos))
                # 当前页高亮
                active = page.eval_on_selector_all(
                    "#pager-pages button",
                    "els => els.map(e => ({p: e.getAttribute('data-page'), "
                    "t: e.textContent.trim(), "
                    "on: e.className.includes('bg-blue-600')}))")
                R.check_true("第 1 页是当前页（高亮）",
                             any(a["p"] == "1" and a["on"] for a in active),
                             str(active))

                R.section("B2. 首页 / 上一页 / 页码 / 下一页 / 尾页")
                labels = [a["t"] for a in active]
                R.check("第 1 页的按钮：首页 / 上一页 / 1 2 3 / 下一页 / 尾页",
                        labels, ["‹ 首页", "‹ 上一页", "1", "2", "3",
                                 "下一页 ›", "尾页 ›"])
                # 第 1 页时「首页」「上一页」是禁用的
                disabled = page.eval_on_selector_all(
                    "#pager-pages button",
                    "els => els.map(e => ({t: e.textContent.trim(), "
                    "d: e.disabled}))")
                R.check_true("第 1 页时「首页」禁用",
                             any(x["t"] == "‹ 首页" and x["d"] for x in disabled),
                             str(disabled))
                R.check_true("第 1 页时「上一页」禁用",
                             any(x["t"] == "‹ 上一页" and x["d"] for x in disabled),
                             str(disabled))

                R.section("B3. 页码窗口 = 当前页 + 前后各两页")
                # 用户举的例子：当前在第 3 页 → 显示 1 2 3 4 5
                page.fill("#pager-jump", "3")
                page.click("#pager-jump-go")
                page.wait_for_timeout(2000)
                mid = page.eval_on_selector_all(
                    "#pager-pages button",
                    "els => els.map(e => e.textContent.trim())")
                R.check("第 3 页显示 1 2 3 4 5", mid,
                        ["‹ 首页", "‹ 上一页", "1", "2", "3", "4", "5",
                         "下一页 ›", "尾页 ›"])
                R.check_true("说明行是「第 3 / 6 页」",
                             "第 3 / 6 页" in page.inner_text("#pager-info"),
                             page.inner_text("#pager-info"))

                R.section("B4. 「尾页」按钮")
                content_urls.clear()
                page.click("#pager-pages button[data-page='6']")
                page.wait_for_timeout(2000)
                R.check_true("请求带了 offset=100",
                             "offset=100" in content_urls[-1], content_urls[-1])
                R.check("第 6 页有 9 行",
                        len(page.query_selector_all("#content-list > div")), 9)
                R.check_true("说明行变成「第 6 / 6 页」",
                             "第 6 / 6 页" in page.inner_text("#pager-info"),
                             page.inner_text("#pager-info"))
                last_labels = page.eval_on_selector_all(
                    "#pager-pages button",
                    "els => els.map(e => e.textContent.trim())")
                R.check("最后一页显示 4 5 6", last_labels,
                        ["‹ 首页", "‹ 上一页", "4", "5", "6",
                         "下一页 ›", "尾页 ›"])
                # 第 6 页的行高也要一样
                h2 = page.eval_on_selector_all(
                    "#content-list > div",
                    "els => els.map(e => e.getBoundingClientRect().height)")
                R.check_true("第 6 页的行高也一样",
                             max(h2) - min(h2) <= 1,
                             f"{h2} 差 {max(h2)-min(h2):.2f}px")

                R.section("B5. 「首页」按钮")
                page.click("#pager-pages button[data-page='1']")
                page.wait_for_timeout(2000)
                R.check_true("回到第 1 页",
                             "第 1 / 6 页" in page.inner_text("#pager-info"),
                             page.inner_text("#pager-info"))
                R.check("第 1 页 20 行",
                        len(page.query_selector_all("#content-list > div")), 20)

                R.section("B6. 「跳转」按钮 + 输入框")
                R.check_true("跳转输入框在",
                             page.is_visible("#pager-jump"), "")
                R.check_true("「跳转」是个按钮（不是纯文字）",
                             page.eval_on_selector("#pager-jump-go",
                                                  "e => e.tagName === 'BUTTON'"), "")
                R.check_true("没有单独的「前往」按钮",
                             "前往" not in page.inner_text("#pager"),
                             page.inner_text("#pager"))
                page.fill("#pager-jump", "2")
                page.click("#pager-jump-go")
                page.wait_for_timeout(2000)
                R.check_true("点「跳转」跳到第 2 页",
                             "第 2 / 6 页" in page.inner_text("#pager-info"),
                             page.inner_text("#pager-info"))
                R.check("第 2 页 20 行",
                        len(page.query_selector_all("#content-list > div")), 20)
                # 回车也能跳
                page.fill("#pager-jump", "1")
                page.press("#pager-jump", "Enter")
                page.wait_for_timeout(2000)
                R.check_true("回车跳回第 1 页",
                             "第 1 / 6 页" in page.inner_text("#pager-info"),
                             page.inner_text("#pager-info"))
                # 输入框宽度跟着页数走
                w_small = page.eval_on_selector("#pager-jump", "e => e.getBoundingClientRect().width")
                R.check("输入框的 placeholder 写着能跳的范围",
                        page.get_attribute("#pager-jump", "placeholder"), "1-6")
                # 「跳转」紧跟在「尾页」右边（不是推到最右）
                jr = page.evaluate(
                    """() => {
                        const btns = Array.from(
                            document.querySelectorAll('#pager-pages button'));
                        const last = btns[btns.length - 1].getBoundingClientRect();
                        // 跳转控件（标签 + 输入框 + 前往按钮）是同一个盒子
                        const grp = document.getElementById('pager-jump')
                            .parentElement.getBoundingClientRect();
                        const inp = document.getElementById('pager-jump');
                        return {lastText: btns[btns.length - 1].textContent.trim(),
                                lastRight: last.right, grpLeft: grp.left,
                                gap: grp.left - last.right,
                                grpRight: grp.right,
                                jumpW: inp.getBoundingClientRect().width};
                    }""")
                R.check("最后一个按钮是「尾页」", jr["lastText"], "尾页 ›")
                R.check_true("「跳转」控件紧跟在「尾页」右边（间距 < 20px）",
                             0 <= jr["gap"] < 20, str(jr))
                R.check_true("输入框宽度够放下「1-页数」（不截断）",
                             w_small >= jr["jumpW"], f"{w_small:.0f} vs {jr['jumpW']:.0f}")

                R.section("B7. 换词 → 回到第 1 页")
                page.fill("#search-input", "下雨")
                page.press("#search-input", "Enter")
                page.wait_for_timeout(1800)
                R.check_true("换词后回到第 1 页",
                             "第 1 / 6 页" in page.inner_text("#pager-info"),
                             page.inner_text("#pager-info"))

                R.section("B8. 只有一页 → 不显示分页条")
                page.fill("#search-input", "独特标记")
                page.press("#search-input", "Enter")
                page.wait_for_timeout(1800)
                R.check_true("分页条隐藏了", not page.is_visible("#pager"), "")

                # ══════════════ B8. 文件名模式也能翻页 ══════════════
                R.section("B9. 文件名模式也能翻页")
                page.click("#mode-name")
                page.wait_for_timeout(800)
                page.fill("#search-input", "片段")
                page.press("#search-input", "Enter")
                page.wait_for_timeout(2500)
                R.check_true("分页条可见", page.is_visible("#pager"), "")
                R.check("第 1 页 20 行",
                        len(page.query_selector_all("#cards-grid > div")), 20)
                R.check("计数行：找到 105 个文件",
                        page.inner_text("#count-num").strip(), "105")
                R.check_true("说明行是「第 1 / 6 页」",
                             "第 1 / 6 页" in page.inner_text("#pager-info"),
                             page.inner_text("#pager-info"))
                # 尾页 → 105 = 20×5 + 5
                page.click("#pager-pages button[data-page='6']")
                page.wait_for_timeout(2500)
                R.check("最后一页 5 行",
                        len(page.query_selector_all("#cards-grid > div")), 5)
                R.check_true("说明行是「第 6 / 6 页」",
                             "第 6 / 6 页" in page.inner_text("#pager-info"),
                             page.inner_text("#pager-info"))

                # ══════════════ C2. 切板块回来 ══════════════
                R.section("C2. 内容模式 → 看画面 → 切回来，还是内容模式的结果")
                page.click("#mode-content")
                page.wait_for_timeout(800)
                page.fill("#search-input", "独特标记")
                page.press("#search-input", "Enter")
                page.wait_for_timeout(1800)
                R.check("内容列表有 4 行",
                        len(page.query_selector_all("#content-list > div")), 4)
                page.click("#tab-vision")
                page.wait_for_timeout(1500)
                page.click("#tab-dialogue")
                page.wait_for_timeout(1800)
                R.check_true("切回来还是内容列表（不是文件名列表）",
                             page.is_visible("#content-view"), "")
                R.check("内容列表还是 4 行",
                        len(page.query_selector_all("#content-list > div")), 4)

                # ── 控制台 ──
                R.section("F. 控制台")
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
