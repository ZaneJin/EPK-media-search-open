#!/usr/bin/env python3
"""阶段5.1：抽帧失败时的前端表现（Playwright）。

跑法：
    python3 -I tests/test_ui_broken.py

场景：视频文件存在但内容不是视频（ffmpeg 解不了）→ 没有缩略图。
此时卡片应该：
  - 仍然显示「▶ 视频」角标（is_video 靠扩展名判断，跟有没有缩略图无关）
  - 显示「无预览帧」（而不是「无缩略图」）
  - 不显示破损的图片图标
  - 点开仍然是原视频

⚠️ 这个测试曾经抓到一个真 bug：
   onerror 里写的是 `this.parentElement.innerHTML = ...`，
   而「▶ 视频」角标是 img 的**兄弟节点** ——
   整个父容器被清空重建，角标跟着没了。
   结果是「抽帧失败的视频看起来不像视频」，恰恰是最需要角标的场景。
   修法：只删 img 自己（this.remove()），占位符用 insertAdjacentHTML 追加。
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import Report, make_broken_video, make_test_videos  # noqa: E402
from _ui_common import (  # noqa: E402
    TestServer, console_errors_filtered, find_playwright_python, http_status,
    playwright_available,
)

R = Report("阶段5.1 抽帧失败的表现")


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

    tmp = Path(tempfile.mkdtemp(prefix="mmuibrk_"))
    try:
        # ── 准备素材：一个好视频 + 一个坏视频 ──
        R.section("准备：造一个好视频 + 一个坏视频")
        root = tmp / "corpus"
        root.mkdir(parents=True, exist_ok=True)
        made = make_test_videos(root, only=["h264"])
        if not made:
            R.skip("整个套件", "ffmpeg 造不出测试视频")
            return R.finish()
        make_broken_video(root, "broken.mp4")
        print(f"    好视频 {len(made)} 个，坏视频 1 个")

        db = tmp / "t.db"
        cache = tmp / "cache"

        import mini_media_db as m
        import thumbs as T
        con = m.connect(str(db))
        m.scan(str(root), con)
        stats = T.ensure_thumbs(con, str(root), cache)
        print(f"    缩略图统计: {stats}")
        R.check("好视频生成了缩略图", stats["generated"], 1)
        R.check("坏视频没生成缩略图", stats["failed"], 1)
        con.close()

        with TestServer(root, db, cache) as srv:
            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                page = browser.new_page(viewport={"width": 1400, "height": 900})
                # ⚠️ 用带过滤的监听 —— 字体 CDN 是可选资源，
                #    它间歇性失败不该让测试随机红（详见 _ui_common.py）。
                errors = console_errors_filtered(page)

                R.section("1. 页面加载")
                page.goto(srv.base, wait_until="networkidle")
                R.check_true("没有 JS 报错", not errors, str(errors[:3]))

                R.section("2. 渲染两张卡片")
                # 直接调 API 拿数据，再用前端自己的 renderCards 渲染 ——
                # 这样走的是真实渲染代码。
                # ⚠️ 路径当参数传进去，别拼进 JS 字符串 ——
                #    路径里有斜杠，拼进去就成了正则表达式的 flag。
                # ⚠️ 必须调 setUIState('results') 把网格显示出来 ——
                #    cards-grid 默认是 hidden 的，隐藏容器里的
                #    loading="lazy" 图片浏览器压根不会去加载（连请求都不发）。
                page.evaluate("""
                    async (dbPath) => {
                        const r = await fetch('/api/search?q=&limit=10&db=' +
                            encodeURIComponent(dbPath));
                        const d = await r.json();
                        window.__hits = d.hits;
                        renderCards(d.hits);
                        setUIState('results');
                    }
                """, str(db))
                page.wait_for_timeout(500)
                page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                page.wait_for_timeout(2500)

                cards = page.query_selector_all("#cards-grid > div")
                R.check(f"渲染出了 {len(cards)} 张卡片", len(cards), 2)

                R.section("3. 坏视频的卡片")
                n_nofrm = page.query_selector_all(
                    "#cards-grid span:text-is('无预览帧')")
                n_nothumb = page.query_selector_all(
                    "#cards-grid span:text-is('无缩略图')")
                R.check("坏视频显示「无预览帧」", len(n_nofrm), 1)
                R.check("没有误显示「无缩略图」", len(n_nothumb), 0)

                # ★ 关键断言：角标不能因为缩略图失败而消失。
                #   这是这个测试当初抓到的真 bug。
                badges = page.query_selector_all("#cards-grid span:text-is('视频')")
                R.check("两个卡片都有「▶ 视频」角标（跟有没有缩略图无关）",
                        len(badges), 2)

                imgs = page.evaluate("""
                    Array.from(document.querySelectorAll('#cards-grid img')).map(im => ({
                        ok: im.complete && im.naturalWidth > 0,
                        w: im.naturalWidth,
                    }))
                """)
                print(f"    img 状态: {imgs}")
                R.check("好视频的缩略图正常显示",
                        sum(1 for i in imgs if i["ok"]), 1)

                # 坏视频那张 img 应该已被 onerror 换掉，所以只剩 1 个 img
                n_img_after = page.evaluate(
                    "document.querySelectorAll('#cards-grid img').length")
                R.check("坏视频的 img 被占位符替换掉了", n_img_after, 1)

                R.section("4. 坏视频点开仍然是原视频")
                # 点卡片 = POST /api/open-asset（后端用系统默认程序开原文件）。
                # 拦下来，别真调 open。
                opened_reqs = []

                def route_open(route):
                    try:
                        opened_reqs.append(route.request.post_data_json)
                    except Exception:
                        opened_reqs.append({})
                    route.fulfill(status=200,
                                  content_type="application/json",
                                  body='{"opened":"x","app":"default"}')

                page.route("**/api/open-asset", route_open)
                page.evaluate("""
                    const cards = Array.from(
                        document.querySelectorAll('#cards-grid > div'));
                    const bad = cards.find(c => c.innerText.includes('broken'));
                    if (bad) bad.click();
                """)
                page.wait_for_timeout(600)
                R.check_true(f"触发了 {len(opened_reqs)} 次打开",
                             len(opened_reqs) == 1, str(opened_reqs))
                if opened_reqs:
                    p = (opened_reqs[0] or {}).get("path", "")
                    R.check_true("打开的是坏视频的原文件", "broken.mp4" in p, p)
                page.unroute("**/api/open-asset", route_open)

                R.section("5. 坏视频的缩略图接口返回 404（不退回原视频）")
                code, ctype = http_status(
                    f"{srv.base}/api/preview?path=broken.mp4&size=thumb")
                print(f"    HTTP {code} {ctype}")
                R.check("坏视频缩略图返回 404", code, 404)
                R.check_true("不是 image/jpeg（说明没退回原视频）",
                             "image/jpeg" not in (ctype or ""), ctype)

                browser.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    return R.finish()


if __name__ == "__main__":
    if os.environ.get("MM_UI_INNER"):
        sys.exit(inner_main())
    sys.exit(main())
