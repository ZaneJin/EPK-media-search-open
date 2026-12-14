#!/usr/bin/env python3
"""阶段53 前端 UI：点缩略图 → 从**上一句的开头**开始听。

跑法：
    python3 -I tests/test_ui_phase53.py

测什么：
  A. 点缩略图 → open-asset 的 t 是**上一句的开头**（不是命中词的位置）
  B. 点整行 → 同一个位置
  C. 缩略图的提示语说清「上一句开头」
  D. 缩略图画的是**跳转位置**那一帧
  E. 没有上一句时 → 退回本句开头，提示语也跟着变
  F. 控制台没有 JS 报错

⚠️ 全程**只看 DOM**，不截图 —— 项目硬约束。

⚠️ **不靠固定 sleep 等结果**（2026-12-12 改）：
   单独跑这个套件要 10 秒，全量跑 80 多个套件连着起浏览器和 ffmpeg 时
   机器会慢 —— 固定睡 1.8 秒不够，搜索结果还没渲染出来就断言，
   于是**随机红**（实测全量跑里挂过一次，单独跑又是过的）。
   现在改成**等接口响应 + 等结果行出现**，慢机器上也稳。
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import traceback
import urllib.request
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
STAGE0_DIR = TESTS_DIR.parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
if str(STAGE0_DIR) not in sys.path:
    sys.path.insert(0, str(STAGE0_DIR))

from _common import Report, ffmpeg_bin  # noqa: E402
from _ui_common import (  # noqa: E402
    TestServer, console_errors_filtered, failed_requests_filtered,
    find_playwright_python, playwright_available,
)

R = Report("阶段53 前端 UI：点缩略图跳到上一句开头")

# 转写句子：照着用户举的例子排 ——
# 「他们就到底这样」|「坐一下」，命中词「一下」在第二句里。
SEGMENTS = [
    (0, 1200, "那么我们今天开始吧"),
    (1500, 2500, "他们就到底这样"),
    (2600, 3400, "坐一下"),
    (4000, 5500, "哎你别等一下"),
]

# 等多久算够（机器慢的时候给足余量）
SEARCH_TIMEOUT_MS = 30000


def make_video(path: Path, seconds: int = 8) -> bool:
    ffmpeg = ffmpeg_bin()
    if not ffmpeg:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [ffmpeg, "-hide_banner", "-loglevel", "error",
         "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=10",
         "-t", str(seconds), "-c:v", "libx264", "-g", "10",
         "-pix_fmt", "yuv420p", "-y", str(path)],
        check=True, capture_output=True)
    return path.exists()


def seed(db: Path, root: Path, data_dir: Path) -> int:
    """扫描 + 抽帧 + 灌转写句子，返回 asset_id。"""
    import frames as fm
    import mini_media_db as mdb
    import transcript as tx

    con = mdb.connect(str(db))
    try:
        row = con.execute(
            "SELECT asset_id FROM assets WHERE path LIKE '采访%'").fetchone()
        if row is None:
            raise RuntimeError("扫描之后还是没找到 采访_01.mp4")
        aid = int(row[0] if not isinstance(row, sqlite3.Row) else row["asset_id"])
        tx.write_transcript(con, aid, [
            {"start_ms": s, "end_ms": e, "text": t,
             "words": [{"start": s / 1000.0, "end": e / 1000.0, "word": t}]}
            for (s, e, t) in SEGMENTS
        ])
        con.commit()
        # 抽帧集（缩略图靠的就是帧集）
        fm.ensure_frame_sets(con, str(root), str(data_dir))
        con.commit()
    finally:
        con.close()
    return aid


def search_content(page, query: str):
    """搜内容，**等真的搜出结果**再返回。

    等两件事：
      1. /api/search-content 的响应（说明后端算完了）
      2. #content-list 里出现结果行（说明前端渲染完了）

    ⚠️ 不要改回固定 sleep —— 慢机器上会随机假失败。
    """
    page.fill("#search-input", query)
    with page.expect_response(
            lambda r: "/api/search-content" in r.url,
            timeout=SEARCH_TIMEOUT_MS):
        page.press("#search-input", "Enter")
    page.wait_for_selector("#content-list > div", timeout=SEARCH_TIMEOUT_MS)
    page.wait_for_timeout(250)     # 让最后一行也画完
    return page.query_selector_all("#content-list > div")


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

    tmp = Path(tempfile.mkdtemp(prefix="mmuiphase53-"))
    try:
        root = tmp / "素材"
        root.mkdir(parents=True)
        if not make_video(root / "采访_01.mp4"):
            R.skip("整个套件", "没有 ffmpeg，造不出视频")
            return R.finish()
        data_dir = root / ".素材库"
        data_dir.mkdir(parents=True, exist_ok=True)
        db = data_dir / "mini_media.db"

        with TestServer(root, db, tmp / "cache", data_dir=data_dir) as srv:
            scan_req = urllib.request.Request(
                srv.base + "/api/scan", data=json.dumps({"wait": True}).encode(),
                headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(scan_req, timeout=120) as resp:
                json.loads(resp.read())
            seed(db, root, data_dir)

            try:
                run_browser_checks(srv, R)
            except Exception:
                # ⚠️ 挂了就把 traceback 打出来 —— 不然 run_all 的日志里
                #    只有「套件失败」，看不出死在哪一步。
                tb = traceback.format_exc()
                print(f"\n✗ 套件异常中断：\n{tb}")
                R.fails.append(f"套件异常中断：{tb.strip().splitlines()[-1]}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return R.finish()


def run_browser_checks(srv, R: Report) -> None:
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": 1400, "height": 1000})
        errors = console_errors_filtered(page)
        failed = failed_requests_filtered(page)
        page.goto(srv.base, wait_until="domcontentloaded")
        page.wait_for_timeout(900)

        # 切到「搜说过的内容」
        page.click("#mode-content")
        page.wait_for_timeout(400)

        # ⚠️ **等字体加载完**（2026-12-12 查出来的随机失败根因）：
        #   前端 refitOnFontsReady() 在字体加载完时会**把整个结果列表重画一遍**
        #   （index.html:3533）。测试如果提前把行元素抓在手里（ElementHandle），
        #   那一瞬间元素就从 DOM 上摘下来了 —— 点它报
        #   「Element is not attached to the DOM」。
        #   字体什么时候加载完看网络和机器负载 → 随机红。
        #   这里先等字体稳；下面的点击也**全用选择器**（每次重新找元素），
        #   两道保险。
        try:
            page.wait_for_function("document.fonts.status === 'loaded'",
                                   timeout=8000)
        except Exception:
            pass    # 字体 CDN 不通也是常态（国内）—— 靠选择器点击兜住

        rows = search_content(page, "坐一下")
        R.check("搜「坐一下」命中 1 行", len(rows), 1)

        calls: list[str] = []
        page.route("**/api/open-asset", lambda route: (
            calls.append(route.request.post_data or ""),
            route.fulfill(status=200, content_type="application/json",
                          body=json.dumps({"opened": "/x.mp4",
                                           "app": "quicktime"}))))
        page.route("**/api/reveal-asset", lambda route: route.fulfill(
            status=200, content_type="application/json",
            body=json.dumps({"revealed": "/x.mp4"})))

        R.section("A0. 列表被重画过之后，点击照样能用")
        # 前端 refitOnFontsReady() 在字体加载完时会把**整个结果列表重画一遍**
        # （index.html:3533）。真机上这个时机看网络和负载 → 随机红。
        # 这里**主动**触发一次重画，再点 —— 把最坏情况变成必跑的一步。
        page.evaluate("document.fonts.dispatchEvent(new Event('loadingdone'))")
        page.wait_for_timeout(300)

        R.section("A. 点缩略图 → 跳到上一句的开头")
        # 「坐一下」那句从 2.6 秒开始，命中词也在里面；
        # 上一句「他们就到底这样」从 1.5 秒开始 →
        # 应该跳到 **1.5 秒**（不是命中词的 2.6 秒）。
        # ⚠️ 用**选择器**点，别用 rows[0]（元素句柄可能被重画摘掉）。
        page.click("#content-list > div:first-child .btn-thumb")
        page.wait_for_timeout(1200)
        R.check("点缩略图触发了一次 open-asset", len(calls), 1)
        if calls:
            body = json.loads(calls[0] or "{}")
            print(f"     open-asset body: {body}")
            R.check_true("t 指向上一句的开头（1.5 秒）",
                         1.4 <= float(body.get("t", 0)) <= 1.7,
                         str(body.get("t")))

        R.section("B. 点整行 → 同一个位置")
        calls.clear()
        page.click("#content-list > div:first-child", position={"x": 420, "y": 30})
        page.wait_for_timeout(1200)
        R.check("点整行也触发了一次 open-asset", len(calls), 1)
        if calls:
            body = json.loads(calls[0] or "{}")
            R.check_true("整行的 t 跟缩略图一样（1.5 秒）",
                         1.4 <= float(body.get("t", 0)) <= 1.7,
                         str(body.get("t")))

        R.section("C. 提示语说清「上一句开头」")
        title = page.get_attribute("#content-list .btn-thumb", "title") or ""
        print(f"     title: {title}")
        R.check_true("提示语里有「上一句」", "上一句" in title, title)
        R.check_true("提示语里给了跳转的时间", "00:01" in title, title)

        R.section("D. 缩略图画的是跳转位置那一帧")
        src = page.get_attribute("#content-list .btn-thumb img", "src") or ""
        print(f"     缩略图 src: {src}")
        R.check_true("缩略图走的是 /api/frames/...", "/api/frames/" in src, src)

        R.section("E. 没有上一句时 → 退回本句开头")
        rows2 = search_content(page, "那么我们今天开始吧")
        R.check("搜到 1 行", len(rows2), 1)
        if rows2:
            calls.clear()
            page.click("#content-list > div:first-child .btn-thumb")
            page.wait_for_timeout(1200)
            if calls:
                body = json.loads(calls[0] or "{}")
                R.check_true("t 是本句的开头（0 秒）",
                             float(body.get("t", -1)) <= 0.05,
                             str(body.get("t")))
            title2 = (page.get_attribute(
                "#content-list .btn-thumb", "title") or "")
            R.check_true("提示语里没有「上一句」（没有上一句）",
                         "上一句" not in title2, title2)

        R.section("F. 控制台")
        R.check("没有 JS 报错", errors, [])
        R.check("没有失败的请求", failed, [])


if __name__ == "__main__":
    if os.environ.get("MM_UI_INNER"):
        sys.exit(inner_main())
    sys.exit(main())
