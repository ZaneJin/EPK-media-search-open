#!/usr/bin/env python3
"""阶段31：搜索历史 + 搜索按钮配色 —— 前端 UI 测试。

跑法：
    python3 -I tests/test_ui_search_history.py

测什么（对应《阶段31验收标准.md》§五）：
  A. 搜一次之后记录就留下了（点进输入框能看到）
  A3. 点进输入框 / 打字 → 弹出下拉
  A4. 下拉能**用鼠标滚轮往下翻**
  A5. 下拉分「最近搜过」「常用」两组，常用那组显示「搜过 N 次」
  A6. 底部有**居中**的「查看所有搜索历史」，颜色比记录淡
  A7. 点它 → 弹出全部历史，**滚轮能一直往下翻**
  A8. 空搜索不记；连续搜同一个词不重复计数
  B1/B2. 搜索框里**没有**「搜索」按钮（阶段33 删掉了）；「开始转写」还是蓝色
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

R = Report("阶段31 前端 UI：搜索历史 + 按钮配色")

N_ASSETS = 8


def seed_db(root: Path, db: Path, data_dir: Path) -> None:
    """造一个小库（搜索历史跟素材没关系，但页面得有东西可显示）。"""
    import mini_media_db as mdb
    import transcript as tx

    files = [f"片场/片段{i:02d}.mp4" for i in range(N_ASSETS)]
    for rel in files:
        full = root / rel
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_bytes(b"X" * 50)

    con = mdb.connect(str(db))
    try:
        tx.ensure_transcript_schema(con)
        mdb.scan(str(root), con, skip_dirs=[str(data_dir)])
        for i in range(N_ASSETS):
            aid = int(con.execute(
                "SELECT asset_id FROM assets WHERE path=?",
                (f"片场/片段{i:02d}.mp4",)).fetchone()[0])
            tx.write_transcript(con, aid, [
                {"start_ms": 0, "end_ms": 1000, "text": f"今天下雨了第{i}段"},
            ], sha256="x")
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


def reopen_history(page) -> None:
    """重新打开搜索历史下拉。

    ⚠️ 必须先 **blur** 再点 ——
       Playwright 的 fill() 如果值没变，**不会**触发 input 事件；
       而且元素已经 focus 的时候 click() 也不会再触发 focus。
       于是「再点一下输入框」根本不会重新打开下拉。
       blur 一下再点，focus 才会重新触发。
    """
    page.evaluate("() => document.getElementById('search-input').blur()")
    page.click("#search-input")
    page.wait_for_timeout(1200)


def inner_main() -> int:
    from playwright.sync_api import sync_playwright

    tmp = Path(tempfile.mkdtemp(prefix="mmhistory_"))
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
                history_posts: list[str] = []
                page.on("request", lambda r: history_posts.append(r.url)
                        if "/api/search-history" in r.url and r.method == "POST"
                        else None)

                page.goto(srv.base, wait_until="domcontentloaded")
                page.wait_for_timeout(900)

                # ══════════════ B1/B2. 按钮配色（阶段33）══════════════
                R.section("B1/B2. 搜索框里没有「搜索」按钮，靠回车搜")
                # 阶段33：那个按钮删掉了 —— 按回车一样能搜，
                # 而且它怎么配色都「陷」在输入框里（底色只差 7 个色阶）。
                R.check_true("搜索框里没有「搜索」按钮了",
                             page.query_selector("#btn-search") is None, "")
                ph = page.get_attribute("#search-input", "placeholder") or ""
                # ⚠️ 阶段46：占位文字改了 ——
                #    「输入关键词搜索文件名、目录或格式 (按回车搜索)...」
                #    → 「输入关键词搜索文件名回车」
                R.check_true("提示语是「输入关键词搜索文件名回车」",
                             ph == "输入关键词搜索文件名回车", ph)
                # 「开始转写」还是蓝色 —— 那是这一行唯一的按钮
                asr = page.evaluate(
                    """() => {
                        const e = document.querySelector('#btn-asr');
                        if (!e) return null;
                        const s = getComputedStyle(e);
                        return {bg: s.backgroundColor, color: s.color};
                    }""")
                R.check_true("「开始转写」有背景色", asr is not None, str(asr))
                ar, ag, ab = parse_rgb(asr["bg"])
                R.check_true("「开始转写」是蓝色（蓝-红差 > 100）",
                             ab - ar > 100, asr["bg"])

                # ══════════════ A3. 点进输入框 → 弹下拉 ══════════════
                R.section("A3. 点进输入框 / 打字 → 弹出下拉")
                R.check_true("一开始下拉是藏着的",
                             not page.is_visible("#search-history"), "")
                page.click("#search-input")
                page.wait_for_timeout(700)
                R.check_true("点一下就弹出来了",
                             page.is_visible("#search-history"), "")
                R.check_true("空的时下拉说「还没有搜索记录」",
                             "还没有搜索记录" in page.inner_text("#search-history-list"),
                             page.inner_text("#search-history-list"))

                # ══════════════ A1. 搜一次 → 记录留下 ══════════════
                R.section("A1. 搜一次之后记录就留下了")
                page.fill("#search-input", "下雨")
                page.press("#search-input", "Enter")
                page.wait_for_timeout(1500)
                R.check_true("发了记录历史的请求",
                             len(history_posts) >= 1, str(history_posts))
                # 重新聚焦 → 下拉里应该有「下雨」
                page.fill("#search-input", "")
                reopen_history(page)
                R.check_true("下拉里有「下雨」这条",
                             "下雨" in page.inner_text("#search-history-list"),
                             page.inner_text("#search-history-list"))
                R.check_true("有「最近搜过」这一组",
                             "最近搜过" in page.inner_text("#search-history-list"),
                             page.inner_text("#search-history-list"))

                # ══════════════ A5. 两组 ══════════════
                R.section("A5. 分「最近搜过」「常用」两组")
                # 搜几个词，造出历史
                for w in ["片段", "片场", "等一下"]:
                    page.fill("#search-input", w)
                    page.press("#search-input", "Enter")
                    page.wait_for_timeout(900)
                # 「下雨」再搜两次 → 次数上去（但它会被后面的词挤出「最近」）
                for _ in range(2):
                    page.fill("#search-input", "下雨")
                    page.press("#search-input", "Enter")
                    page.wait_for_timeout(900)
                page.fill("#search-input", "")
                reopen_history(page)
                text = page.inner_text("#search-history-list")
                R.check_true("有「最近搜过」这一组", "最近搜过" in text, text)

                # 塞够多的记录 → 「最近 10 条」会把「下雨」挤出去，
                # 它就该跑到「常用」那组里去了。
                for i in range(20):
                    page.evaluate(
                        """(w) => fetch('/api/search-history?q='
                            + encodeURIComponent(w), {method: 'POST'})""",
                        f"滚轮测试词{i}")
                page.wait_for_timeout(1500)
                page.fill("#search-input", "")
                reopen_history(page)
                text = page.inner_text("#search-history-list")
                R.check_true("有「常用」这一组", "常用" in text, text)
                R.check_true("常用那组显示「搜过 N 次」",
                             "搜过 " in text, text)
                groups = page.evaluate(
                    """() => {
                        const t = document.getElementById('search-history-list')
                            .innerText;
                        const iRecent = t.indexOf('最近搜过');
                        const iFreq = t.indexOf('常用');
                        return {iRecent, iFreq,
                                hasHits: /搜过 \\d+ 次/.test(t),
                                recent: document.querySelectorAll(
                                    '[data-history-group="recent"]').length,
                                frequent: document.querySelectorAll(
                                    '[data-history-group="frequent"]').length};
                    }""")
                R.check_true("「最近搜过」在「常用」前面",
                             0 <= groups["iRecent"] < groups["iFreq"],
                             str(groups))
                R.check_true("有「搜过 N 次」的字样", groups["hasHits"],
                             str(groups))
                R.check("「最近搜过」最多 10 条", groups["recent"], 10)
                R.check_true("「常用」组里有东西", groups["frequent"] >= 1,
                             str(groups))

                # ══════════════ A4. 下拉能滚 ══════════════
                R.section("A4. 下拉能**用鼠标滚轮往下翻**")
                scroll = page.evaluate(
                    """() => {
                        const el = document.getElementById('search-history-list');
                        const cs = getComputedStyle(el);
                        return {sh: el.scrollHeight, ch: el.clientHeight,
                                overflow: cs.overflowY,
                                rows: el.querySelectorAll('[data-history-query]')
                                        .length};
                    }""")
                R.check_true("列表可以滚（overflow-y = auto）",
                             scroll["overflow"] == "auto", str(scroll))
                R.check_true("内容比可视区域高（能往下翻）",
                             scroll["sh"] > scroll["ch"],
                             f'scrollHeight={scroll["sh"]} clientHeight={scroll["ch"]}')
                # 真的滚一下
                before = page.evaluate(
                    "() => document.getElementById('search-history-list').scrollTop")
                page.hover("#search-history-list")
                page.mouse.wheel(0, 200)
                page.wait_for_timeout(400)
                after = page.evaluate(
                    "() => document.getElementById('search-history-list').scrollTop")
                R.check_true("滚轮往下滚了",
                             after > before, f"{before} → {after}")

                # ══════════════ A6. 底部「查看所有搜索历史」 ══════════════
                R.section("A6. 底部有**居中**的「查看所有搜索历史」")
                allbtn = page.evaluate(
                    """() => {
                        const b = document.getElementById('search-history-all');
                        const cs = getComputedStyle(b);
                        const r = b.getBoundingClientRect();
                        // 文字是不是真的居中
                        const span = b.querySelector('span');
                        const sr = span.getBoundingClientRect();
                        return {
                            text: b.innerText.trim(),
                            align: cs.textAlign,
                            justify: cs.justifyContent,
                            color: cs.color,
                            centered: Math.abs((sr.left + sr.right) / 2
                                                - (r.left + r.right) / 2) < 2,
                        };
                    }""")
                R.check("按钮上的字是「查看所有搜索历史」",
                        allbtn["text"].replace("查看所有搜索历史", "").strip(), "")
                R.check("text-align = center", allbtn["align"], "center")
                R.check_true("文字在按钮里居中", allbtn["centered"], str(allbtn))
                # 颜色比上面的记录淡
                row_color = page.evaluate(
                    """() => {
                        // 阶段32：词的文字现在在一个 button 里（整行是 div，
                        // 因为 button 里不能套 button）。
                        const row = document.querySelector(
                            '#search-history-list [data-history-query]');
                        return row ? getComputedStyle(row).color : null;
                    }""")
                R.check_true("记录行有颜色", row_color is not None, str(row_color))
                R.check_true("「查看所有」比记录淡",
                             luminance(allbtn["color"]) > luminance(row_color),
                             f'{allbtn["color"]} vs {row_color}')

                # ══════════════ A7. 点它 → 全部历史 ══════════════
                R.section("A7. 点它 → 弹出全部历史，滚轮能一直往下翻")
                page.click("#search-history-all")
                page.wait_for_timeout(1000)
                R.check_true("弹窗开了",
                             page.is_visible("#project-modal"), "")
                R.check_true("标题是「搜索历史」",
                             "搜索历史" in page.inner_text("#pm-title"),
                             page.inner_text("#pm-title"))
                modal_scroll = page.evaluate(
                    """() => {
                        const el = document.getElementById('search-history-all-list');
                        if (!el) return null;
                        const cs = getComputedStyle(el);
                        return {sh: el.scrollHeight, ch: el.clientHeight,
                                overflow: cs.overflowY,
                                rows: el.querySelectorAll('[data-history-query]')
                                        .length};
                    }""")
                R.check_true("全部历史的列表在", modal_scroll is not None, "")
                R.check_true("能滚（overflow-y = auto）",
                             modal_scroll["overflow"] == "auto", str(modal_scroll))
                R.check_true("内容比可视区域高（滚轮能一直往下翻）",
                             modal_scroll["sh"] > modal_scroll["ch"],
                             f'{modal_scroll["sh"]} vs {modal_scroll["ch"]}')
                R.check_true("里面不止下拉里的那 10 条（是全部）",
                             modal_scroll["rows"] > 10, str(modal_scroll))
                # 真的滚一下
                m_before = page.evaluate(
                    """() => document.getElementById('search-history-all-list')
                        .scrollTop""")
                page.hover("#search-history-all-list")
                page.mouse.wheel(0, 300)
                page.wait_for_timeout(400)
                m_after = page.evaluate(
                    """() => document.getElementById('search-history-all-list')
                        .scrollTop""")
                R.check_true("弹窗里滚轮能往下翻",
                             m_after > m_before, f"{m_before} → {m_after}")
                # 关掉
                page.click("#pm-actions button:has-text('关闭')")
                page.wait_for_timeout(500)
                R.check_true("弹窗关了",
                             not page.is_visible("#project-modal"), "")

                # ══════════════ A8. 空搜索不记 ══════════════
                R.section("A8. 空搜索不记；连续搜同一个词不重复计数")
                n_before = len(history_posts)
                page.fill("#search-input", "")
                page.press("#search-input", "Enter")
                page.wait_for_timeout(1200)
                R.check("空搜索没发记录请求",
                        len(history_posts) - n_before, 0)
                # 连续搜同一个词
                page.fill("#search-input", "重复词")
                page.press("#search-input", "Enter")
                page.wait_for_timeout(1200)
                page.fill("#search-input", "重复词")
                page.press("#search-input", "Enter")
                page.wait_for_timeout(1200)
                # 查后端：次数应该是 1
                hist = page.evaluate(
                    """async () => {
                        const r = await fetch('/api/search-history?limit=0');
                        const j = await r.json();
                        return j.items.find(it => it.query === '重复词') || null;
                    }""")
                R.check_true("「重复词」在历史里", hist is not None, str(hist))
                if hist:
                    R.check("连续搜两次 → 次数还是 1（没重复计数）",
                            hist["hits"], 1)

                # ══════════════ A8b. 换了别的词再搜 → 次数会 +1 ══════════════
                page.fill("#search-input", "别的词")
                page.press("#search-input", "Enter")
                page.wait_for_timeout(1200)
                page.fill("#search-input", "重复词")
                page.press("#search-input", "Enter")
                page.wait_for_timeout(1200)
                hist2 = page.evaluate(
                    """async () => {
                        const r = await fetch('/api/search-history?limit=0');
                        const j = await r.json();
                        return j.items.find(it => it.query === '重复词') || null;
                    }""")
                R.check("中间换了别的词再搜回来 → 次数 = 2",
                        hist2["hits"] if hist2 else None, 2)

                # ══════════════ 点历史里的一行 → 填进去并搜 ══════════════
                R.section("下拉里点一行 → 填进输入框并搜索")
                page.fill("#search-input", "")
                reopen_history(page)
                page.locator("#search-history-list [data-history-query]").first.click()
                page.wait_for_timeout(1500)
                R.check_true("输入框被填上了",
                             page.input_value("#search-input") != "",
                             page.input_value("#search-input"))
                R.check_true("下拉关掉了",
                             not page.is_visible("#search-history"), "")

                # ══════════════ 阶段32. 两个模式各记各的 ══════════════
                R.section("阶段32. 「搜文件名」和「搜说过的内容」各记各的")
                # 在「搜文件名」模式下搜一个专属的词
                page.fill("#search-input", "只搜文件名的词")
                page.press("#search-input", "Enter")
                page.wait_for_timeout(1200)
                # 切到「搜说过的内容」
                page.click("#mode-content")
                page.wait_for_timeout(1000)
                R.check("切模式后输入框被清空了（阶段32）",
                        page.input_value("#search-input"), "")
                # 在内容模式下搜另一个词
                page.fill("#search-input", "只搜内容的词")
                page.press("#search-input", "Enter")
                page.wait_for_timeout(1200)

                # 现在切回「搜文件名」看下拉 —— 应该有「只搜文件名的词」，
                # 但**不该**有「只搜内容的词」。
                page.click("#mode-name")
                page.wait_for_timeout(1000)
                reopen_history(page)
                name_text = page.inner_text("#search-history-list")
                R.check_true("文件名那一份里有「只搜文件名的词」",
                             "只搜文件名的词" in name_text, name_text)
                R.check_true("文件名那一份里**没有**「只搜内容的词」",
                             "只搜内容的词" not in name_text, name_text)
                R.check_true("下拉顶上写清楚了是「搜文件名」的那一份",
                             "搜文件名" in name_text, name_text)

                # 切到内容模式 —— 应该反过来
                page.click("#mode-content")
                page.wait_for_timeout(1000)
                reopen_history(page)
                content_text = page.inner_text("#search-history-list")
                R.check_true("内容那一份里有「只搜内容的词」",
                             "只搜内容的词" in content_text, content_text)
                R.check_true("内容那一份里**没有**「只搜文件名的词」",
                             "只搜文件名的词" not in content_text, content_text)
                R.check_true("下拉顶上写清楚了是「搜说过的内容」的那一份",
                             "搜说过的内容" in content_text, content_text)

                # 后端确认：两个模式各存各的
                both = page.evaluate(
                    """async () => {
                        const n = await (await fetch('/api/search-history?limit=0&mode=name')).json();
                        const c = await (await fetch('/api/search-history?limit=0&mode=content')).json();
                        return {
                            name: n.items.map(i => i.query),
                            content: c.items.map(i => i.query),
                        };
                    }""")
                R.check_true("后端 name 那份里有「只搜文件名的词」",
                             "只搜文件名的词" in both["name"], str(both))
                R.check_true("后端 name 那份里没有「只搜内容的词」",
                             "只搜内容的词" not in both["name"], str(both))
                R.check_true("后端 content 那份里有「只搜内容的词」",
                             "只搜内容的词" in both["content"], str(both))
                R.check_true("后端 content 那份里没有「只搜文件名的词」",
                             "只搜文件名的词" not in both["content"], str(both))

                # 「查看所有」弹窗也只显示当前模式的那一份
                page.click("#search-history-all")
                page.wait_for_timeout(1000)
                modal_text = page.inner_text("#pm-body")
                R.check_true("「查看所有」弹窗里只有内容模式的那一份",
                             "只搜内容的词" in modal_text
                             and "只搜文件名的词" not in modal_text,
                             modal_text)
                R.check_true("弹窗标题写清楚了是哪种模式",
                             "搜说过的内容" in page.inner_text("#pm-title"),
                             page.inner_text("#pm-title"))
                page.click("#pm-actions button:has-text('关闭')")
                page.wait_for_timeout(400)

                # ══════════════ 阶段32. 每行能删 ══════════════
                R.section("阶段32. 每行右边有「×」，能删掉不想要的记录")
                # 先造一条专属的记录
                page.fill("#search-input", "要删掉的词")
                page.press("#search-input", "Enter")
                page.wait_for_timeout(1200)
                reopen_history(page)
                R.check_true("下拉里有「要删掉的词」",
                             "要删掉的词" in page.inner_text("#search-history-list"),
                             page.inner_text("#search-history-list"))
                # 「×」在「搜过 N 次」的右边
                geom = page.evaluate(
                    """() => {
                        const del = document.querySelector(
                            '#search-history-list [data-history-delete]');
                        if (!del) return null;
                        const r = del.getBoundingClientRect();
                        // 找同一行里的「搜过 N 次」
                        const row = del.parentElement;
                        const spans = row ? row.querySelectorAll('span') : [];
                        let hits = null;
                        for (const s of spans) {
                            if (s.textContent.includes('搜过')) {
                                hits = s.getBoundingClientRect();
                            }
                        }
                        return {right: r.right, left: r.left,
                                hitsRight: hits ? hits.right : null};
                    }""")
                R.check_true("每行都有「×」", geom is not None, str(geom))
                if geom:
                    R.check_true("「×」在「搜过 N 次」的右边",
                                 geom["hitsRight"] is None
                                 or geom["left"] >= geom["hitsRight"] - 1,
                                 str(geom))
                # 点「×」→ 这一行消失
                page.click("#search-history-list "
                           '[data-history-delete="要删掉的词"]')
                page.wait_for_timeout(1200)
                R.check_true("点完「×」这行不见了",
                             "要删掉的词" not in page.inner_text("#search-history-list"),
                             page.inner_text("#search-history-list"))
                # 后端真的删了
                gone = page.evaluate(
                    """async () => {
                        const r = await fetch('/api/search-history?limit=0&mode=name');
                        const j = await r.json();
                        return !j.items.some(it => it.query === '要删掉的词');
                    }""")
                R.check_true("后端也删掉了", gone, "")
                # 点「×」不该触发搜索（不能把词填进输入框）。
                # ⚠️ 先把输入框清空再点 —— 不然框里本来就有那个词
                #    （上一步 fill 的残留），测的就不是「× 有没有乱填」了。
                page.fill("#search-input", "")
                reopen_history(page)
                R.check_true("下拉还在",
                             page.is_visible("#search-history"), "")
                # 找一个还在的、并且带「搜过 N 次」的记录来删
                del_target = page.evaluate(
                    """() => {
                        const dels = Array.from(document.querySelectorAll(
                            '#search-history-list [data-history-delete]'));
                        for (const d of dels) {
                            const row = d.parentElement;
                            const hasHits = Array.from(row.querySelectorAll('span'))
                                .some(s => s.textContent.includes('搜过'));
                            if (hasHits) return d.getAttribute('data-history-delete');
                        }
                        return dels.length ? dels[0].getAttribute('data-history-delete')
                                            : null;
                    }""")
                R.check_true("有一个可删的记录", del_target is not None, "")
                if del_target:
                    page.click("#search-history-list "
                               + f'[data-history-delete="{del_target}"]')
                    page.wait_for_timeout(1000)
                    R.check("点「×」没有把词填进输入框",
                            page.input_value("#search-input"), "")
                    R.check_true("这一行真的不见了",
                                 del_target not in page.inner_text(
                                     "#search-history-list"),
                                 page.inner_text("#search-history-list"))

                # ══════════════ Chrome 自动填充不挡着 ══════════════
                R.section("阶段32. Chrome 的自动填充下拉不挡着我们的下拉")
                R.check("搜索框关了自动填充",
                        page.get_attribute("#search-input", "autocomplete"), "off")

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


def parse_rgb(css: str) -> tuple[int, int, int]:
    """'rgb(51, 65, 85)' → (51, 65, 85)。"""
    nums = [int(x) for x in css.replace("rgba(", "rgb(")
            .replace("rgb(", "").replace(")", "").split(",")[:3]]
    return nums[0], nums[1], nums[2]


def luminance(css: str) -> float:
    """粗略的亮度（0-255）。用来比「谁更淡」。"""
    r, g, b = parse_rgb(css)
    return 0.299 * r + 0.587 * g + 0.114 * b


if __name__ == "__main__":
    sys.exit(inner_main() if os.environ.get("MM_UI_INNER") == "1" else main())
