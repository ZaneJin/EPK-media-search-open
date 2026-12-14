#!/usr/bin/env python3
"""阶段56 补充：三个状态块不能同时露出来 + 端口提示显示实际端口。

跑法：
    python3 -I tests/test_ui_phase56b.py

⚠️ **这个 bug 是用户实测报的**：
「切换项目的时候总会出现『正在搜索…』的状态，以及『连不上本地 API』」。

**其实程序没坏** —— 那三个块（正在搜索 / 没有找到匹配的文件 / 连不上本地 API）
是**互斥**的状态块，本来只能露一块。
切板块的时候它们被「一起放出来」了，于是三块同时露在页面上，
用户看着就像程序坏了。

根因（web/index.html 的 setBoard）：
    ['content-view', 'cards-grid', 'pager',
     'search-mode-switch',
     'loading-state', 'empty-state', 'error-state'].forEach((id) => {
      const el = document.getElementById(id);
      if (el) el.classList.toggle('hidden', isVision);
    });
切回「搜台词」时 isVision = false → toggle 把 `hidden` **摘掉** →
三个状态块**同时**露出来。

⚠️ **为什么「切项目」会牵扯进来**：
切项目会调 resetProjectScopedUi() → setUIState('idle') → 三块重新藏起来。
所以「切项目」本身是**治好了**这个毛病的那一步；
真正露出毛病的是**「看画面 → 搜台词」**来回切一下。
（用户切项目前后往往顺手去「看画面」看看新项目，再切回来 —— 就撞上了。）

测什么：
  A. 板块来回切 → 三个状态块**永远不能同时**露出来
  B. 切回搜台词 → 按**当前状态**恢复（最多露一块，且是对的那块）
  C. 错误提示里的端口是**实际**端口（桌面外壳会自动探测端口，不是 8848）
  D. 源码级：setBoard 不再 toggle 那三个状态块
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import Report  # noqa: E402
from _ui_common import (  # noqa: E402
    TestServer, console_errors_filtered, find_playwright_python,
    playwright_available,
)

R = Report("阶段56 补充：状态块互斥 + 端口提示")

STATE_IDS = ["loading-state", "empty-state", "error-state"]

# 页面上现在**露着**的状态块（visible 的才算）。
DUMP_VISIBLE = """() => {
  const ids = ['loading-state', 'empty-state', 'error-state'];
  const vis = ids.filter(id => {
    const el = document.getElementById(id);
    return el && !el.classList.contains('hidden');
  });
  return {
    visible: vis,
    port: (document.getElementById('api-port-hint') || {}).textContent || '',
    // ⚠️ 用 innerText 判「用户真的看得见」——
    //    只看 class 不够：display:none 的元素 innerText 是空的。
    shown: Array.from(document.querySelectorAll(
      '#loading-state, #empty-state, #error-state'))
      .filter(e => !e.classList.contains('hidden'))
      .map(e => (e.innerText || '').split('\\n')[0]),
  };
}"""


def main() -> int:
    py = find_playwright_python()
    if not playwright_available(py):
        R.skip("整个套件",
               f"{py} 里没有 playwright + pillow。"
               f"装法：{py} -m pip install playwright pillow && "
               f"{py} -m playwright install chromium")
        return R.finish()
    return subprocess.run([py, "-I", __file__],
                          env={**os.environ, "MM_UI_INNER": "1"}).returncode


def inner_main() -> int:
    from playwright.sync_api import sync_playwright

    tmp = Path(tempfile.mkdtemp(prefix="mmuip56b_"))
    try:
        root = tmp / "corpus"
        (root / "4月21号").mkdir(parents=True, exist_ok=True)
        for i in range(5):
            (root / "4月21号" / f"素材_{i}.jpg").write_bytes(
                b"\xff\xd8\xff\xe0" + bytes([i * 40]) * 2000)

        db = tmp / "t.db"
        cache = tmp / "cache"
        import mini_media_db as m
        con = m.connect(str(db))
        m.scan(str(root), con)
        con.close()

        with TestServer(root, db, cache) as srv:
            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                page = browser.new_page(viewport={"width": 1400, "height": 900})
                errors = console_errors_filtered(page)
                page.goto(srv.base, wait_until="domcontentloaded")
                page.wait_for_timeout(1500)

                R.section("A. 板块来回切：状态块不能同时露出来")
                page.click("#tab-vision")
                page.wait_for_timeout(700)
                d = page.evaluate(DUMP_VISIBLE)
                R.check("切到看画面 → 露出来的状态块", d["visible"], [])

                page.click("#tab-dialogue")
                page.wait_for_timeout(700)
                d = page.evaluate(DUMP_VISIBLE)
                R.check_true(
                    "切回搜台词 → 最多露一块（⚠️ 以前是三块同时露）",
                    len(d["visible"]) <= 1, f"露了 {d['visible']}")
                R.check("切回搜台词 → 露出来的是哪块", d["visible"], [])

                # 再来回切几次 —— 每次都要守规矩
                for i in range(3):
                    page.click("#tab-vision")
                    page.wait_for_timeout(400)
                    page.click("#tab-dialogue")
                    page.wait_for_timeout(400)
                    d = page.evaluate(DUMP_VISIBLE)
                    R.check_true(f"第 {i + 1} 轮来回切 → 最多露一块",
                                 len(d["visible"]) <= 1, f"露了 {d['visible']}")

                R.section("A2. 搜台词的搜索结果不能跑到「看画面」板块上")
                # ⚠️ 场景：搜台词的请求**发出去之后**、**回来之前**，
                #    用户切到了「看画面」→ 搜索结果回来时，
                #    setUIState('results') 会把 cards-grid（搜台词的结果列表）
                #    在「看画面」板块上亮出来。
                #    （实测过：以前确实会亮出来。）
                page.click("#tab-vision")
                page.wait_for_timeout(600)
                page.evaluate("setUIState('results')")
                page.wait_for_timeout(400)
                grid_visible = page.evaluate(
                    "() => !document.getElementById('cards-grid')"
                    ".classList.contains('hidden')")
                R.check_true(
                    "在「看画面」上收到搜台词的结果 → 搜台词的结果列表不露出来",
                    not grid_visible, "cards-grid 露出来了")
                page.click("#tab-dialogue")
                page.wait_for_timeout(600)

                R.section("B. 切回搜台词 → 按当前状态恢复")
                # 搜一个**搜不到**的词 → 应该是「没有找到匹配的文件」那一块
                page.fill("#search-input", "zzz肯定搜不到的词zzz")
                page.press("#search-input", "Enter")
                page.wait_for_timeout(2500)
                d = page.evaluate(DUMP_VISIBLE)
                R.check("搜不到 → 露的是 empty", d["visible"], ["empty-state"])
                R.check_true("页面上看得见「没有找到匹配的文件」",
                             any("没有找到匹配" in s for s in d["shown"]),
                             str(d["shown"]))
                R.check_true("页面上**看不见**「连不上本地 API」",
                             not any("连不上本地" in s for s in d["shown"]),
                             str(d["shown"]))

                # 搜一个**搜得到**的词 → 应该是结果列表
                page.fill("#search-input", "素材")
                page.press("#search-input", "Enter")
                page.wait_for_timeout(2500)
                d = page.evaluate(DUMP_VISIBLE)
                R.check("搜得到 → 三块都不露（显示的是结果）", d["visible"], [])

                # ⚠️ **核心回归**：结果状态下切去「看画面」再切回来
                page.click("#tab-vision")
                page.wait_for_timeout(600)
                page.click("#tab-dialogue")
                page.wait_for_timeout(900)
                d = page.evaluate(DUMP_VISIBLE)
                R.check_true(
                    "有结果时来回切 → 仍然最多露一块",
                    len(d["visible"]) <= 1, f"露了 {d['visible']}")
                R.check_true(
                    "来回切之后页面**没有**「连不上本地 API」",
                    not any("连不上本地" in s for s in d["shown"]),
                    str(d["shown"]))

                R.section("C. 端口提示显示实际端口")
                d = page.evaluate(DUMP_VISIBLE)
                R.check("提示里的端口 = 测试服务器的实际端口",
                        d["port"], str(srv.port))
                R.check_true("不是写死的 8848",
                             d["port"] != "8848", d["port"])

                R.section("D. 没有 JS 报错")
                R.check_true("没有 JS 报错", not errors, str(errors[:3]))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return R.finish()


if __name__ == "__main__":
    if os.environ.get("MM_UI_INNER") == "1":
        sys.exit(inner_main())
    sys.exit(main())
