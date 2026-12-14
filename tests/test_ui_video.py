#!/usr/bin/env python3
"""阶段5.1：前端 UI 测试（Playwright）。

跑法：
    python3 -I tests/test_ui_video.py
    # 或者指定带 playwright 的解释器：
    MM_PW_PYTHON=/tmp/pwvenv/bin/python python3 -I tests/test_ui_video.py

测试会自己起一个临时服务器（独立 config.json，不碰你的配置），
跑完自动关掉。

测什么：
  [1] 页面加载无 JS 报错
  [2] 视频卡片显示「▶ 视频」角标
  [3] 缩略图真的渲染出来了（不是「无预览帧」占位）
  [4] 缩略图请求返回的是 JPEG，不是原视频
  [5] 拍摄日期显示（阶段5.4）
  [6] 点击卡片触发打开原文件（POST /api/open-asset）
  [7] 页面控制台干净
"""
from __future__ import annotations

import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import (  # noqa: E402
    Report, make_real_videos, make_test_videos,
)
from _ui_common import (  # noqa: E402
    TestServer, console_errors_filtered, failed_requests_filtered,
    find_playwright_python, http_status, playwright_available,
)

R = Report("阶段5.1 前端 UI")


def main() -> int:
    py = find_playwright_python()
    if not playwright_available(py):
        R.skip("整个套件",
               f"{py} 里没有 playwright + pillow。"
               f"装法：{py} -m pip install playwright pillow && "
               f"{py} -m playwright install chromium")
        return R.finish()

    # playwright 必须用装了它的那个解释器跑 —— 当前进程可能是系统 python。
    import subprocess
    return subprocess.run([py, "-I", __file__], env={
        **__import__("os").environ, "MM_UI_INNER": "1"}).returncode


def inner_main() -> int:
    """真正跑测试（在装了 playwright 的解释器里执行）。"""
    from playwright.sync_api import sync_playwright

    tmp = Path(tempfile.mkdtemp(prefix="mmui_"))
    try:
        # ── 准备素材 ──
        R.section("准备：造测试素材")
        root = tmp / "corpus"
        root.mkdir(parents=True, exist_ok=True)
        made = make_test_videos(root)
        print(f"    ffmpeg 造了 {len(made)} 个视频")
        # 再补几个真视频（有真实拍摄日期，能测 5.4 的显示）
        real = make_real_videos(root, limit=5)
        print(f"    真实视频 {len(real)} 个")

        db = tmp / "t.db"
        cache = tmp / "cache"

        import mini_media_db as m
        import thumbs as T
        con = m.connect(str(db))
        m.scan(str(root), con)
        stats = T.ensure_thumbs(con, str(root), cache)
        print(f"    缩略图统计: {stats}")
        R.check("零失败", stats["failed"], 0)
        con.close()

        n_videos = len(made) + len(real)
        if n_videos == 0:
            R.skip("整个套件", "没造出任何视频素材")
            return R.finish()

        console_errors: list[str] = []
        failed_requests: list[str] = []

        with TestServer(root, db, cache) as srv:
            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                page = browser.new_page(viewport={"width": 1400, "height": 900})
                # ⚠️ 用带过滤的监听 —— 字体 CDN 是可选资源，
                #    它间歇性失败不该让测试随机红（详见 _ui_common.py）。
                console_errors = console_errors_filtered(page)
                failed_requests = failed_requests_filtered(page)
                R.section("1. 页面加载")
                page.goto(srv.base, wait_until="networkidle")
                R.check_true("标题正确",
                             "EPK数据库" in page.title(), page.title())
                R.check_true("没有 JS 报错", not console_errors,
                             str(console_errors[:3]))

                R.section("1b. 样式是本地的，不依赖 CDN")
                # ⚠️ 这条是防回归的。
                # 页面原本用 https://cdn.tailwindcss.com —— 407KB 的运行时 JIT 引擎，
                # 实测要 3.3 秒，而且会间歇断连。断连时页面**完全没有样式**。
                # 现在改成预编译的静态 CSS，必须确保没人改回 CDN。
                style = page.evaluate("""
                    (() => {
                        const g = document.getElementById('cards-grid');
                        const cs = getComputedStyle(g);
                        const h = getComputedStyle(
                            document.querySelector('header'));
                        return {
                            gridDisplay: cs.display,
                            gridCls: g.className,
                            headerHeight: parseFloat(h.height),
                            tailwindLoaded: typeof window.tailwind !== 'undefined',
                        };
                    })()
                """)
                print(f"    {style}")
                R.check("结果区默认是藏着的", style["gridDisplay"], "none")
                # 阶段24：搜文件名的结果从卡片网格改成一行一个文件。
                R.check_true("结果区是竖排（flex），不再是网格",
                             "flex flex-col" in style["gridCls"], style["gridCls"])
                R.check_true("header 高度正常（不是塌成 2938px）",
                             style["headerHeight"] < 200,
                             str(style["headerHeight"]))
                R.check("没有加载 Tailwind 运行时（JIT 引擎）",
                        style["tailwindLoaded"], False)

                # 页面里不应该有任何指向 CDN 的样式/脚本引用
                cdn_refs = page.evaluate("""
                    Array.from(document.querySelectorAll('link[rel=stylesheet], script[src]'))
                        .map(e => e.getAttribute('href') || e.getAttribute('src'))
                        .filter(u => u && u.startsWith('http'))
                """)
                print(f"    外部样式/脚本引用: {cdn_refs}")
                R.check_true("没有从 CDN 加载样式/脚本",
                             not any("tailwindcss" in u for u in cdn_refs),
                             str(cdn_refs))

                # 掐掉所有外部请求，页面必须照样能用
                # （模拟断网 / CDN 被墙）
                page.route("**://fonts.googleapis.com/**",
                           lambda r: r.abort())
                page.route("**://fonts.gstatic.com/**",
                           lambda r: r.abort())
                page.goto(srv.base, wait_until="networkidle")
                page.wait_for_timeout(800)
                offline = page.evaluate("""
                    (() => {
                        const cs = getComputedStyle(
                            document.getElementById('cards-grid'));
                        return {
                            gridCls: document.getElementById('cards-grid').className,
                            headerHeight: parseFloat(getComputedStyle(
                                document.querySelector('header')).height),
                            text: document.querySelector('header')
                                .innerText.replace(/\\n/g, ' '),
                        };
                    })()
                """)
                print(f"    断网后: {offline}")
                R.check_true("断网后结果区还是竖排",
                             "flex flex-col" in offline["gridCls"], offline["gridCls"])
                R.check_true("断网后 header 高度仍然正常",
                             offline["headerHeight"] < 200,
                             str(offline["headerHeight"]))
                R.check_true("断网后页面文字还在",
                             "EPK数据库" in offline["text"], offline["text"])
                page.unroute("**://fonts.googleapis.com/**")
                page.unroute("**://fonts.gstatic.com/**")
                # 上面故意让字体请求失败 —— 但那些错误已经被
                # is_optional() 过滤掉了，不用手动清空。
                page.goto(srv.base, wait_until="networkidle")
                page.wait_for_timeout(500)

                R.section("2. 渲染结果行（阶段24：一行一个文件）")
                # 用搜索框触发前端渲染（走真实交互路径）
                page.fill("#search-input", "mp4")
                page.press("#search-input", "Enter")
                page.wait_for_timeout(2500)

                count_txt = page.inner_text("#count-num")
                print(f"    命中数显示: {count_txt}")
                R.check_true("命中数 > 0",
                             count_txt.strip().isdigit() and int(count_txt) > 0,
                             count_txt)

                cards = page.query_selector_all("#cards-grid > div")
                R.check_true(f"渲染出了结果行 ({len(cards)} 行)", len(cards) > 0,
                             str(len(cards)))

                R.section("3. 视频角标")
                video_badges = page.query_selector_all(
                    "#cards-grid span:text-is('视频')")
                R.check_true(f"有「视频」角标 ({len(video_badges)} 个)",
                             len(video_badges) > 0, str(len(video_badges)))
                R.check("每一行都有角标", len(video_badges), len(cards))
                play_marks = page.query_selector_all("#cards-grid span:text-is('▶')")
                R.check("▶ 符号数量正确", len(play_marks), len(cards))

                R.section("4. 缩略图真的渲染出来了")
                # 懒加载：滚到底才发请求
                for _ in range(3):
                    page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                    page.wait_for_timeout(600)
                page.wait_for_timeout(1200)

                imgs = page.query_selector_all("#cards-grid img")
                R.check_true(f"有 img 元素 ({len(imgs)} 个)", len(imgs) > 0,
                             str(len(imgs)))

                states = page.evaluate("""
                    Array.from(document.querySelectorAll('#cards-grid img')).map(im => ({
                        complete: im.complete,
                        w: im.naturalWidth,
                        h: im.naturalHeight,
                        src: im.getAttribute('src'),
                    }))
                """)
                broken = [s for s in states if not (s["complete"] and s["w"] > 0)]
                R.check("所有缩略图都加载成功", len(broken), 0)
                if broken:
                    print(f"    加载失败的: {broken[:2]}")

                ph = page.query_selector_all("#cards-grid span:text-is('无预览帧')")
                R.check("没有「无预览帧」占位（都抽到帧了）", len(ph), 0)
                old_ph = page.query_selector_all("#cards-grid span:text-is('无缩略图')")
                R.check("也没有「无缩略图」占位", len(old_ph), 0)

                R.section("5. 缩略图请求返回的是 JPEG")
                resp = page.evaluate("""
                    async () => {
                        const im = document.querySelector('#cards-grid img');
                        const r = await fetch(im.getAttribute('src'));
                        const b = await r.blob();
                        return {status: r.status, type: b.type, size: b.size,
                                url: im.getAttribute('src')};
                    }
                """)
                print(f"    {resp}")
                R.check("缩略图请求 200", resp["status"], 200)
                R.check("content-type 是 image/jpeg", resp["type"], "image/jpeg")
                R.check_true("是缩略图不是原视频（< 100KB）",
                             resp["size"] < 100_000, f"{resp['size']} 字节")

                R.section("6. 结果里不显示拍摄日期（阶段24）")
                # ⚠️ 要单独搜一次 —— 上面搜的是 "mp4"，
                # 而带拍摄日期的真视频是 .mov（文件名形如「2023-06-01 114650.mov」）。
                # 搜 "mov" 才搜得到它们（库里照常存着拍摄日期，只是不显示在结果里）。
                page.fill("#search-input", "mov")
                page.press("#search-input", "Enter")
                page.wait_for_timeout(2500)

                rows = page.query_selector_all("#cards-grid > div")
                R.check_true("搜 mov 有结果", len(rows) > 0, str(len(rows)))
                shot_els = page.query_selector_all(
                    "#cards-grid div[title='拍摄日期']")
                R.check("结果里没有拍摄日期那一行", len(shot_els), 0)

                R.section("7. 点这一行 / 点缩略图打开原文件")
                # 点卡片不再在新标签页里 preview，而是 POST /api/open-asset，
                # 让后端用系统默认程序打开原文件。
                # 拦这个请求，记下 body，别让它真去调 open（会弹窗）。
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
                page.click("#cards-grid > div")
                page.wait_for_timeout(500)
                R.check_true(f"点卡片触发了 {len(opened_reqs)} 次打开",
                             len(opened_reqs) == 1, str(opened_reqs))
                if opened_reqs:
                    p = (opened_reqs[0] or {}).get("path", "")
                    print(f"    打开: {p}")
                    R.check_true("打开的是原视频文件",
                                 any(ext in p for ext in (".mp4", ".mov", ".avi")),
                                 p)
                # 阶段24：点缩略图也打开；点「在访达中显示」不打开、只 reveal。
                opened_reqs.clear()
                page.click("#cards-grid > div .btn-thumb")
                page.wait_for_timeout(500)
                R.check_true("点缩略图也触发了 1 次打开",
                             len(opened_reqs) == 1, str(opened_reqs))

                revealed = []

                def route_reveal(route):
                    try:
                        revealed.append(route.request.post_data_json)
                    except Exception:
                        revealed.append({})
                    route.fulfill(status=200, content_type="application/json",
                                  body='{"revealed":"x","selected":true}')

                page.route("**/api/reveal-asset", route_reveal)
                opened_reqs.clear()
                page.click("#cards-grid > div .btn-reveal")
                page.wait_for_timeout(600)
                R.check_true("点「在访达中显示」调了 reveal-asset",
                             len(revealed) == 1, str(revealed))
                R.check_true("点「在访达中显示」没有触发打开",
                             len(opened_reqs) == 0, str(opened_reqs))
                page.unroute("**/api/reveal-asset", route_reveal)
                page.unroute("**/api/open-asset", route_open)

                R.section("8. 页面控制台干净")
                R.check_true("没有 JS 报错", not console_errors,
                             str(console_errors[:3]))
                R.check_true("没有失败请求", not failed_requests,
                             str(failed_requests[:3]))

                browser.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    return R.finish()


if __name__ == "__main__":
    import os
    if os.environ.get("MM_UI_INNER"):
        sys.exit(inner_main())
    sys.exit(main())
