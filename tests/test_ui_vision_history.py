#!/usr/bin/env python3
"""阶段49：看画面板块的三个功能，**各有一份独立的搜索记录**。

跑法：
    python3 -I tests/test_ui_vision_history.py

测什么：
  A. 五个功能各记各的：
       搜台词 · 搜文件名        → name
       搜台词 · 搜说过的内容    → content
       看画面 · 搜文件名        → vision_file
       看画面 · 搜人物          → vision_person
       看画面 · 搜画面内容      → vision_scene
  B. 打开某个功能的搜索框 → 下拉里**只有它自己那份**记录
  C. 点历史里的词 → 填进**这个功能自己的输入框**并触发它自己的搜索
  D. 后端也是分开的（search_history 表里的 mode 各自独立）
  E. 点「×」删掉的也是**这一份**里的那一条（不影响别的功能）

⚠️ 全程只碰文本和元数据表 —— 不读任何图片（见项目根 CLAUDE.md 第一节）。
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.request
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

R = Report("阶段49 前端 UI：看画面三个功能各有一份独立的搜索记录")


def main() -> int:
    py = find_playwright_python()
    if not playwright_available(py):
        R.skip("整个套件",
               f"{py} 里没有 playwright + pillow。"
               f"装法：{py} -m pip install playwright pillow && "
               f"{py} -m playwright install chromium")
        return R.finish()

    return subprocess.run([py, "-I", __file__], env={
        **os.environ, "MM_UI_INNER": "1"}).returncode


def _api(base: str, path: str, *, method: str = "GET", body: dict | None = None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        f"{base}{path}", data=data, method=method,
        headers={"Content-Type": "application/json"} if data else {})
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.loads(r.read().decode("utf-8"))


def _history_rows(db: Path) -> list[tuple[str, str]]:
    """后端 search_history 表里的 (mode, query)。"""
    con = sqlite3.connect(str(db), timeout=30)
    try:
        return [(r[0], r[1]) for r in con.execute(
            "SELECT mode, query FROM search_history ORDER BY mode, query")]
    finally:
        con.close()


def inner_main() -> int:
    from playwright.sync_api import sync_playwright

    tmp = Path(tempfile.mkdtemp(prefix="mmuivhist_"))
    try:
        root = tmp / "电影特辑"
        (root / "4月21号").mkdir(parents=True)
        (root / "4月21号" / "a.mp4").write_bytes(b"AAA" * 200)
        (root / "c.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"C" * 200)
        data_dir = root / ".素材库"
        db = data_dir / "mini_media.db"
        cache = tmp / "cache"

        with TestServer(root, db, cache, data_dir=data_dir) as srv:
            _api(srv.base, "/api/scan", method="POST", body={"wait": True})

            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                page = browser.new_page()
                errors = console_errors_filtered(page)
                failed = failed_requests_filtered(page)
                page.goto(srv.base, wait_until="domcontentloaded")
                page.wait_for_timeout(1200)

                def search_in(input_id: str, word: str) -> None:
                    """在某个输入框里搜一个词（按回车）。"""
                    page.fill(f"#{input_id}", word)
                    page.press(f"#{input_id}", "Enter")
                    page.wait_for_timeout(500)

                # ══════════════ A. 五个功能各记各的 ══════════════
                R.section("A. 每个功能搜一次 → 各记各的")

                # 搜台词 · 搜文件名
                search_in("search-input", "台词的词")
                # 看画面 · 搜文件名
                page.click("#tab-vision")
                page.wait_for_timeout(400)
                search_in("vision-search-input", "画面的文件名词")
                # 看画面 · 搜画面内容
                page.click("#vmode-scene")
                page.wait_for_timeout(400)
                search_in("vision-search-input", "画面内容词")
                # 看画面 · 搜人物
                page.click("#vmode-person")
                page.wait_for_timeout(400)
                search_in("person-search-input", "测试人物A")
                # 搜台词 · 搜说过的内容
                page.click("#tab-dialogue")
                page.wait_for_timeout(300)
                page.click("#mode-content")
                page.wait_for_timeout(400)
                search_in("search-input", "说过的词")

                rows = _history_rows(db)
                print(f"     后端记录: {rows}")
                by_mode: dict[str, list[str]] = {}
                for m, q in rows:
                    by_mode.setdefault(m, []).append(q)
                R.check("搜台词·搜文件名 记在 name 里",
                        by_mode.get("name"), ["台词的词"])
                R.check("搜台词·搜说过的内容 记在 content 里",
                        by_mode.get("content"), ["说过的词"])
                R.check("看画面·搜文件名 记在 vision_file 里",
                        by_mode.get("vision_file"), ["画面的文件名词"])
                R.check("看画面·搜画面内容 记在 vision_scene 里",
                        by_mode.get("vision_scene"), ["画面内容词"])
                R.check("看画面·搜人物 记在 vision_person 里",
                        by_mode.get("vision_person"), ["测试人物A"])

                # ══════════════ B. 下拉里只有自己那份 ══════════════
                R.section("B. 打开某个功能的搜索框 → 只有它自己那份记录")

                def dropdown_text(box: str, list_id: str) -> str:
                    page.wait_for_selector(f"#{box}:not(.hidden)", timeout=10000)
                    page.wait_for_timeout(300)
                    return page.inner_text(f"#{list_id}")

                # 看画面 · 搜文件名
                page.click("#tab-vision")
                page.wait_for_timeout(300)
                page.click("#vmode-file")
                page.wait_for_timeout(400)
                page.click("#vision-search-input")
                t = dropdown_text("vision-search-history", "vision-search-history-list")
                print(f"     看画面·搜文件名 的下拉: {t!r}")
                R.check_true("只有它自己那个词", "画面的文件名词" in t, t)
                R.check_true("没有别的功能的词",
                             "台词的词" not in t and "画面内容词" not in t
                             and "测试人物A" not in t and "说过的词" not in t, t)
                R.check_true("顶上写清楚了是哪一份",
                             "搜文件名" in t, t)

                # 看画面 · 搜画面内容
                page.click("#vmode-scene")
                page.wait_for_timeout(400)
                page.click("#vision-search-input")
                t = dropdown_text("vision-search-history", "vision-search-history-list")
                print(f"     看画面·搜画面内容 的下拉: {t!r}")
                R.check_true("只有它自己那个词", "画面内容词" in t, t)
                R.check_true("没有搜文件名的那个词", "画面的文件名词" not in t, t)
                R.check_true("顶上写清楚了是哪一份", "搜画面内容" in t, t)

                # 看画面 · 搜人物
                page.click("#vmode-person")
                page.wait_for_timeout(400)
                page.click("#person-search-input")
                t = dropdown_text("person-search-history", "person-search-history-list")
                print(f"     看画面·搜人物 的下拉: {t!r}")
                R.check_true("只有它自己那个词", "测试人物A" in t, t)
                R.check_true("没有别的功能的词",
                             "画面内容词" not in t and "画面的文件名词" not in t, t)

                # 搜台词 · 搜说过的内容
                page.click("#tab-dialogue")
                page.wait_for_timeout(300)
                page.click("#mode-content")
                page.wait_for_timeout(400)
                page.click("#search-input")
                t = dropdown_text("search-history", "search-history-list")
                print(f"     搜台词·搜说过的内容 的下拉: {t!r}")
                R.check_true("只有它自己那个词", "说过的词" in t, t)
                R.check_true("没有搜文件名的那个词", "台词的词" not in t, t)

                # ══════════════ C. 点历史里的词 ══════════════
                R.section("C. 点历史里的词 → 填进这个功能自己的输入框")
                # 搜台词 · 搜说过的内容 → 点「台词的词」？不行 ——
                # 那是 name 那一份。这里点**自己**那份里的词。
                page.click("#search-history-list [data-history-query]")
                page.wait_for_timeout(600)
                R.check("填进了搜台词的输入框",
                        page.input_value("#search-input"), "说过的词")

                # 看画面 · 搜人物：点历史里的「测试人物A」
                page.click("#tab-vision")
                page.wait_for_timeout(300)
                page.click("#vmode-person")
                page.wait_for_timeout(400)
                page.click("#person-search-input")
                page.wait_for_selector("#person-search-history:not(.hidden)",
                                        timeout=10000)
                page.wait_for_timeout(300)
                page.click("#person-search-history-list [data-history-query]")
                page.wait_for_timeout(600)
                R.check("填进了搜人物的输入框",
                        page.input_value("#person-search-input"), "测试人物A")

                # 看画面 · 搜文件名：点历史里的那个词
                page.click("#vmode-file")
                page.wait_for_timeout(400)
                page.click("#vision-search-input")
                page.wait_for_selector("#vision-search-history:not(.hidden)",
                                        timeout=10000)
                page.wait_for_timeout(300)
                page.click("#vision-search-history-list [data-history-query]")
                page.wait_for_timeout(600)
                R.check("填进了看画面的搜索框",
                        page.input_value("#vision-search-input"), "画面的文件名词")

                # ══════════════ D. 点「×」删的是这一份 ══════════════
                R.section("D. 点「×」只删这一份里的那一条")
                page.click("#vision-search-input")
                page.wait_for_selector("#vision-search-history:not(.hidden)",
                                        timeout=10000)
                page.wait_for_timeout(300)
                page.click("#vision-search-history-list [data-history-delete]")
                page.wait_for_timeout(800)
                rows2 = _history_rows(db)
                by_mode2: dict[str, list[str]] = {}
                for m, q in rows2:
                    by_mode2.setdefault(m, []).append(q)
                print(f"     删完: {by_mode2}")
                R.check("vision_file 那条没了",
                        by_mode2.get("vision_file", []), [])
                R.check_true("别的功能那条还在",
                             "测试人物A" in by_mode2.get("vision_person", [])
                             and "说过的词" in by_mode2.get("content", []), str(by_mode2))

                # ══════════════ E. 控制台 ══════════════
                R.section("E. 页面控制台")
                R.check_true("没有 JS 报错", not errors, str(errors))
                R.check_true("没有失败请求", not failed, str(failed))

                browser.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    return R.finish()


if __name__ == "__main__":
    if os.environ.get("MM_UI_INNER") == "1":
        sys.exit(inner_main())
    sys.exit(main())
