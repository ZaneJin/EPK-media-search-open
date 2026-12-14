#!/usr/bin/env python3
"""「点卡片打开原文件」的前端 UI 测试。

跑法：
    python3 -I tests/test_ui_open_asset.py

测什么：
  A. 点卡片 → 真的 POST /api/open-asset，body 里带正确的 path
  B. 点卡片**不再** window.open（不再在新标签页 preview）
  C. 后端报错（404）→ 弹 toast 提示，不静默
  D. 页面控制台没有 JS 报错

⚠️ 为什么要拦请求：
   真实的 /api/open-asset 会让后端调系统的 open（弹 QuickTime/预览）。
   前端测试只验证「点了会发什么请求、报错会不会提示」，
   真打开文件的逻辑在 test_open_asset.py 里用假的 open 验证。
"""
from __future__ import annotations

import json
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

R = Report("点卡片打开原文件 UI")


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


def _make_jpgs(root: Path, n: int) -> None:
    """造 n 张能被 PIL 解码的 jpg（缩略图链路要能跑通）。"""
    import thumbs  # noqa: F401  确保 PIL 可用
    try:
        from PIL import Image
    except ImportError:
        raise RuntimeError("PIL 不可用，UI 测试环境缺 pillow")
    for i in range(n):
        Image.new("RGB", (64, 64), (40 + i * 30, 80, 120)).save(
            root / f"pic_{i}.jpg", "JPEG")


def inner_main() -> int:
    from playwright.sync_api import sync_playwright

    tmp = Path(tempfile.mkdtemp(prefix="mmuiopen_"))
    try:
        root = tmp / "corpus"
        root.mkdir(parents=True, exist_ok=True)
        _make_jpgs(root, 2)

        db = tmp / "t.db"
        cache = tmp / "cache"

        import mini_media_db as m
        import thumbs as T
        con = m.connect(str(db))
        m.scan(str(root), con)
        T.ensure_thumbs(con, str(root), cache)
        con.close()

        with TestServer(root, db, cache) as srv:
            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                page = browser.new_page(viewport={"width": 1400, "height": 900})
                errors = console_errors_filtered(page)
                failed = failed_requests_filtered(page)

                page.goto(srv.base, wait_until="domcontentloaded")
                page.wait_for_timeout(300)

                # 渲染卡片（走真实 renderCards）
                page.evaluate("""
                    async (dbPath) => {
                        const r = await fetch('/api/search?q=&limit=10&db=' +
                            encodeURIComponent(dbPath));
                        const d = await r.json();
                        renderCards(d.hits);
                        setUIState('results');
                    }
                """, str(db))
                page.wait_for_timeout(400)
                R.section("准备")
                R.check("渲染出了 2 张卡片",
                        len(page.query_selector_all("#cards-grid > div")), 2)

                # ── A/B. 点卡片 → POST open-asset，不再 window.open ──
                R.section("A. 点卡片触发打开原文件")
                reqs = []

                def route_open(route):
                    try:
                        reqs.append(route.request.post_data_json)
                    except Exception:
                        reqs.append({})
                    route.fulfill(status=200,
                                  content_type="application/json",
                                  body='{"opened":"x","app":"default"}')

                # 同时拦 window.open，确认它**没**被调用（覆盖 B）
                page.evaluate("""
                    window.__opened = [];
                    window.open = function(u) {
                        if (typeof u === 'string') window.__opened.push(u);
                        return null;
                    };
                """)
                page.route("**/api/open-asset", route_open)
                page.click("#cards-grid > div")
                page.wait_for_timeout(500)

                R.check_true(f"POST 了 {len(reqs)} 次 open-asset",
                             len(reqs) == 1, str(reqs))
                if reqs:
                    path = (reqs[0] or {}).get("path", "")
                    print(f"    打开: {path}")
                    R.check_true("body 里有 path", bool(path), str(reqs[0]))
                    R.check_true("path 是图片",
                                 path.lower().endswith(".jpg"), path)
                opened = page.evaluate("window.__opened")
                R.check_true("没有调用 window.open（不再浏览器预览）",
                             len(opened) == 0, str(opened))

                # ── B2. 阶段24：结果是一行一个文件 ──
                R.section("B2. 结果是一行一个文件")
                box = page.eval_on_selector(
                    "#cards-grid > div .btn-thumb",
                    "e => { const r = e.getBoundingClientRect();"
                    " return {w: r.width, h: r.height}; }")
                R.check("缩略图 160×100", (round(box["w"]), round(box["h"])),
                        (160, 100))
                R.check("每行都有「在访达中显示」",
                        len(page.query_selector_all("#cards-grid .btn-reveal")), 2)
                folder = page.eval_on_selector(
                    "#cards-grid > div p.break-all",
                    "e => ({cls: e.className,"
                    " full: e.scrollWidth <= e.clientWidth + 1,"
                    " text: e.textContent.trim()})")
                R.check_true("目录那一行没有截断样式",
                             "truncate" not in folder["cls"], folder["cls"])
                R.check_true("目录完整显示（没有被截断）",
                             folder["full"], str(folder))
                cy = page.eval_on_selector(
                    "#cards-grid > div",
                    "e => { const r = e.getBoundingClientRect();"
                    " const b = e.querySelector('.btn-reveal').getBoundingClientRect();"
                    " return {row: r.top + r.height / 2,"
                    "         btn: b.top + b.height / 2}; }")
                R.check_true("「在访达中显示」上下居中",
                             abs(cy["row"] - cy["btn"]) <= 2, str(cy))
                R.check("结果里没有拍摄日期",
                        len(page.query_selector_all(
                            "#cards-grid div[title='拍摄日期']")), 0)

                # ── C. 后端报错 → toast ──
                R.section("C. 后端报错弹提示")
                page.unroute("**/api/open-asset", route_open)
                page.route(
                    "**/api/open-asset",
                    lambda route: route.fulfill(
                        status=404, content_type="application/json",
                        body=json.dumps(
                            {"detail": "原文件不在了：/x/y.jpg"})))
                page.click("#cards-grid > div")
                page.wait_for_timeout(600)
                toast = page.inner_text("#toast-message")
                print(f"    toast: {toast}")
                R.check_true("toast 里说明了打不开", "打不开" in toast, toast)
                R.check_true("toast 里带上了后端原因",
                             "原文件不在了" in toast, toast)

                # ── D. 控制台 ──
                R.section("D. 页面控制台")
                # /api/open-asset 的 404 是**故意**触发的（C 段），
                # 浏览器会把它记进 console，不算失败。
                real_errors = [e for e in errors if "/api/open-asset" not in e]
                real_failed = [f for f in failed
                               if "/api/open-asset" not in f]
                R.check_true("没有 JS 报错", not real_errors, str(real_errors[:3]))
                R.check_true("没有（非预期的）失败请求",
                             not real_failed, str(real_failed[:3]))

                browser.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    return R.finish()


if __name__ == "__main__":
    if os.environ.get("MM_UI_INNER") == "1":
        sys.exit(inner_main())
    sys.exit(main())
