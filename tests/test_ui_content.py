#!/usr/bin/env python3
"""阶段12：内容搜索（搜「说过的内容」）的前端 UI 测试。

跑法：
    python3 -I tests/test_ui_content.py

测什么（对应《阶段12验收标准.md》的 E/F/G 组）：
  E. 搜索模式开关
    E1 搜索框旁边有「搜文件名 / 搜说过的内容」
    E2 搜文件名时走 /api/search（行为没变）
    E3 搜内容时走 /api/search-content
    E4 切开关后**不用重新输关键词**，自动重搜
    E5 切模式时清掉上一模式的残留结果
  F. 结果列表（用户要求的四件套）
    F1 一行一个文件（竖排列表，不是卡片网格）
    F2 有缩略图
    F3 缩略图来自已有帧集（不额外抽帧）
    F4 文件名
    F5 「第 00:04」
    F6 带前后文的文字 + 命中词高亮
    F7 「在访达中显示」按钮
    F8 点这一行 → QuickTime 带 t 跳转
  G. 开始转写
    G1 按钮存在
    G2 点了进度条动起来
    G3 进度里显示四个计数
  H. 不打架
    H1 控制台没有 JS 报错

⚠️ **不跑真模型**：转写数据直接写进库（transcript.write_transcript 是纯标准库的）。
   跑一次真 whisper 要十几秒，UI 测试不该依赖那么重的东西 ——
   端到端那部分在 test_asr_pipeline.py 里测过了。
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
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

from _common import Report, ffmpeg_bin  # noqa: E402
from _ui_common import (  # noqa: E402
    TestServer, click_asr, console_errors_filtered, failed_requests_filtered,
    find_playwright_python, playwright_available,
)

R = Report("阶段12 前端 UI：内容搜索")


def make_video(path: Path, seconds: int = 4) -> bool:
    """造一个短视频。没有 ffmpeg 就返回 False。"""
    ffmpeg = ffmpeg_bin()
    if not ffmpeg:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [ffmpeg, "-hide_banner", "-loglevel", "error",
         "-f", "lavfi", "-i", f"testsrc2=size=320x240:rate=10",
         "-t", str(seconds), "-c:v", "libx264", "-g", "10",
         "-pix_fmt", "yuv420p", "-y", str(path)],
        check=True, capture_output=True)
    return path.exists()


def seed_transcripts(db: Path) -> int:
    """只灌转写数据，返回那个素材的 asset_id。

    **素材、缩略图、帧集都靠真扫描产生**（见 inner_main 里的 /api/scan）——
    手写那些表容易写出「表里有行、磁盘上没文件」的假状态，
    然后接口 404、前端把图删掉，测试却以为数据没问题。**实测踩过两次**：
      1. 只写 frame_sets 不写 zip → /api/frames 404
      2. 写了个假 JPEG（魔数 + 垃圾字节）→ 浏览器解不出来，onerror 把 <img> 删了
    真扫描一次全解决，而且更接近真实。

    这里只补**扫描不会产生**的东西：转写句子。
    """
    import mini_media_db as mdb
    import transcript as tx

    con = mdb.connect(str(db))
    try:
        row = con.execute(
            "SELECT asset_id FROM assets WHERE path LIKE '采访%'").fetchone()
        if row is None:
            raise RuntimeError("扫描之后还是没找到 采访_01.mp4")
        aid = int(row[0] if not isinstance(row, sqlite3.Row) else row["asset_id"])

        # 七句，其中两句含「你」，用来验多行 + 前后文。
        # 阶段24：命中句「哎你别等一下」前面要有 3 句、后面要有 3 句。
        tx.write_transcript(con, aid, [
            {"start_ms": 0, "end_ms": 1200, "text": "然后几个弟子",
             "words": [{"start": 0.0, "end": 0.4, "word": "然后"},
                       {"start": 0.4, "end": 1.0, "word": "几个"}]},
            {"start_ms": 1500, "end_ms": 2500, "text": "前面第一句"},
            {"start_ms": 2800, "end_ms": 3800, "text": "前面第二句"},
            {"start_ms": 4000, "end_ms": 5500, "text": "哎你别等一下",
             "words": [{"start": 4.0, "end": 4.4, "word": "哎"},
                       {"start": 4.4, "end": 4.6, "word": "你"},
                       {"start": 4.6, "end": 4.8, "word": "别"},
                       {"start": 4.8, "end": 5.5, "word": "等一下"}]},
            {"start_ms": 6000, "end_ms": 7500, "text": "你先别往那边",
             "words": [{"start": 6.0, "end": 6.4, "word": "你"},
                       {"start": 6.4, "end": 7.0, "word": "先"}]},
            {"start_ms": 8000, "end_ms": 9000, "text": "后面第一句"},
            {"start_ms": 9500, "end_ms": 10500, "text": "后面第二句"},
        ])
        con.commit()
        return aid
    finally:
        con.close()


def ensure_frames(root: Path, db: Path, data_dir: Path) -> int:
    """抽帧集，返回抽了多少个。

    ⚠️ **为什么不能靠 /api/scan 的 wait=true**：
    那条路径只做「扫文件 + 缩略图」，**不抽帧** ——
    抽帧只在异步任务路径里跑（run_job 的第三阶段）。
    所以同步扫描之后 frame_sets 是空的，缩略图自然也取不到帧。
    """
    import frames as fm
    import mini_media_db as mdb

    con = mdb.connect(str(db))
    try:
        stats = fm.ensure_frame_sets(con, str(root), str(data_dir))
        con.commit()
        return int(stats.get("generated") or 0)
    finally:
        con.close()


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

    tmp = Path(tempfile.mkdtemp(prefix="mmuicontent_"))
    try:
        root = tmp / "素材"
        root.mkdir(parents=True)
        if not make_video(root / "采访_01.mp4", 4):
            R.skip("整个套件", "没有 ffmpeg，造不出视频")
            return R.finish()
        make_video(root / "空镜_02.mp4", 3)
        data_dir = root / ".素材库"
        data_dir.mkdir(parents=True, exist_ok=True)
        db = data_dir / "mini_media.db"
        cache = tmp / "cache"

        with TestServer(root, db, cache, data_dir=data_dir) as srv:
            # ── 先用真扫描把素材 + 缩略图 + 帧集做出来 ──
            # ⚠️ 不能用假文件凑数：手写 frame_sets 表而不写 zip、
            #    或者写魔数 + 垃圾字节的假 JPEG，浏览器都会失败，
            #    前端把 <img> 删掉换成「无缩略图」。**实测踩过两次。**
            import urllib.request as _ur
            scan_req = _ur.Request(
                srv.base + "/api/scan",
                data=json.dumps({"wait": True}).encode(),
                headers={"Content-Type": "application/json"}, method="POST")
            with _ur.urlopen(scan_req, timeout=120) as resp:
                scan_body = json.loads(resp.read())
            print(f"     扫描: 新增 {scan_body.get('added')} 个，"
                  f"帧集 {scan_body.get('frames_generated')}，"
                  f"缩略图 {scan_body.get('thumbs_generated')}")
            # ⚠️ wait=true 的扫描**不抽帧**（抽帧只在异步任务路径里跑），
            #    这里补上 —— 缩略图靠的就是帧集。
            n_frames = ensure_frames(root, db, data_dir)
            print(f"     补抽帧: {n_frames} 个")
            # 再补上转写句子（扫描不会产生转写）。
            seed_transcripts(db)

            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                page = browser.new_page(viewport={"width": 1400, "height": 1000})
                errors = console_errors_filtered(page)
                failed = failed_requests_filtered(page)
                seen_api: list[str] = []
                page.on("request", lambda r: seen_api.append(
                    r.url.split("/api/")[-1].split("?")[0])
                    if "/api/" in r.url else None)

                page.goto(srv.base, wait_until="domcontentloaded")
                page.wait_for_timeout(900)

                # ── E1. 开关存在 ──
                R.section("E1. 搜索模式开关")
                R.check_true("有「搜文件名」按钮",
                             page.query_selector("#mode-name") is not None, "")
                R.check_true("有「搜说过的内容」按钮",
                             page.query_selector("#mode-content") is not None, "")
                R.check("按钮文案 1", page.inner_text("#mode-name").strip(), "搜文件名")
                R.check("按钮文案 2", page.inner_text("#mode-content").strip(),
                        "搜说过的内容")

                # ── E2. 搜文件名走老接口 ──
                R.section("E2. 搜文件名（默认模式）走 /api/search")
                page.fill("#search-input", "采访")
                page.press("#search-input", "Enter")
                page.wait_for_timeout(1500)
                R.check_true("/api/search 被调用",
                             "search" in seen_api, str(seen_api[-3:]))
                R.check_true("没有调用 search-content",
                             "search-content" not in seen_api, str(seen_api[-3:]))
                R.check("文件名模式搜「采访」→ 1 个文件",
                        page.inner_text("#count-num").strip(), "1")

                # ── E4. 切开关 → 清空输入框（阶段32）──
                #
                # ⚠️ 阶段32 改了这里的行为 ——
                #    原来切开关会**拿同一个词自动重搜**一遍。
                #    现在改成：切开关 → **清空输入框**，不自动重搜。
                #
                #    为什么（用户的原话）：
                #    「防止在跳转完在其他界面搜索框留下上一个界面的搜索内容」。
                #    两个模式是**两个功能** ——
                #    在「搜文件名」搜的词，留在「搜说过的内容」的框里，
                #    用户会以为内容模式也在搜那个词；
                #    但那个词在台词里可能根本不存在 → 搜出来是空的，像坏了。
                R.section("E4. 切开关 → 清空输入框（不拿旧词重搜）")
                page.fill("#search-input", "别等")
                page.press("#search-input", "Enter")
                page.wait_for_timeout(1500)
                R.check("文件名模式搜「别等」→ 0（文件名里没有）",
                        page.inner_text("#count-num").strip(), "0")

                seen_api.clear()
                page.click("#mode-content")
                page.wait_for_timeout(1800)
                R.check("切开关后输入框里的词被清空了",
                        page.input_value("#search-input"), "")
                R.check_true("没有拿旧词去搜（没发 search-content 请求）",
                             "search-content" not in seen_api, str(seen_api))
                R.check("计数归零", page.inner_text("#count-num").strip(), "0")
                R.check("内容列表是空的",
                        len(page.query_selector_all("#content-list > div")), 0)

                # ── E5. 切回来也是干净的 ──
                R.section("E5. 切回文件名模式也是干净的")
                page.click("#mode-name")
                page.wait_for_timeout(1500)
                R.check("输入框还是空的",
                        page.input_value("#search-input"), "")
                R.check("内容列表清空了",
                        len(page.query_selector_all("#content-list > div")), 0)
                R.check("文件名模式计数归零",
                        page.inner_text("#count-num").strip(), "0")
                R.check("文件名网格也是空的",
                        len(page.query_selector_all("#cards-grid > div")), 0)

                # ── F. 结果列表 ──
                # 换成「你」（三句里有两句含「你」），验多行 + 前后文。
                R.section("F1/F4/F5. 一行一个文件 + 文件名 + 第几秒")
                page.click("#mode-content")
                page.wait_for_timeout(1500)
                page.fill("#search-input", "你")
                page.press("#search-input", "Enter")
                page.wait_for_timeout(1800)
                rows = page.query_selector_all("#content-list > div")
                R.check("F1 命中 2 行（同视频两句含「你」）", len(rows), 2)
                R.check_true("F1 用的是竖排列表（卡片网格是隐藏的）",
                             not page.is_visible("#cards-grid"), "")
                txt0 = " ".join(rows[0].inner_text().split())
                print(f"     第 1 行: {txt0}")
                R.check_true("F4 有文件名", "采访_01.mp4" in txt0, txt0)
                R.check_true("F5 有「第 00:0x」", "第 00:0" in txt0, txt0)

                R.section("F2/F3. 缩略图（复用已有帧）")
                # ⚠️ **不能先 clear() 再等** ——
                #    图片在上一轮渲染时就加载完了，浏览器有缓存，
                #    不会再发第二次请求。清空记录就永远抓不到。
                # 所以看**整个会话**的请求记录。
                R.check_true("F2 有 <img>",
                             page.query_selector("#content-list img") is not None, "")
                frame_reqs = [u for u in seen_api if u.startswith("frames/")]
                print(f"     帧请求: {frame_reqs[:3]}")
                R.check_true("F3 缩略图走 /api/frames/（复用帧集，不是新抽的）",
                             len(frame_reqs) > 0, str(seen_api[:5]))
                # ⚠️ 不能出现 /api/preview —— 那是**文件名**搜索的缩略图。
                #    内容搜索的缩略图必须来自帧集。
                R.check_true("F3 没有退回用 /api/preview（文件名搜索那套）",
                             not any(u.startswith("preview") for u in seen_api),
                             str([u for u in seen_api if u.startswith("preview")][:3]))

                R.section("F6. 前后文 + 命中词高亮")
                # 第一行是「哎你别等一下」（4000ms，最早），它带下一句。
                txt1 = " ".join(rows[0].inner_text().split())
                print(f"     第 1 行: {txt1}")
                R.check_true("F6 有 <mark> 高亮",
                             page.query_selector("#content-list mark") is not None, "")
                marks = page.eval_on_selector_all(
                    "#content-list mark", "els => els.map(e => e.textContent)")
                print(f"     高亮的词: {marks}")
                R.check_true("F6 命中的是「你」",
                             all("你" in m for m in marks) if marks else False,
                             str(marks))
                R.check_true("F6 带上了下一句（前后文）",
                             "你先别往那边" in txt1, txt1)
                # 阶段24：命中句前后各 3 句完整的话，而且不截断。
                R.check_true("F6 带上了前 3 句",
                             all(t in txt1 for t in
                                 ("然后几个弟子", "前面第一句", "前面第二句")), txt1)
                R.check_true("F6 带上了后 3 句",
                             all(t in txt1 for t in
                                 ("你先别往那边", "后面第一句", "后面第二句")), txt1)
                # 阶段30：上下文是**一整段**（前一句 + 命中句 + 后一句，自己转行），
                # 框在固定高度里 → 整行 122px，跟「搜文件名」那一列一样高。
                # （阶段24 是「段落高度随文字长度变」；阶段30 把行高钉死了。）
                ctx = page.eval_on_selector(
                    "#content-list > div p.text-xs",
                    """e => ({
                        h: e.getBoundingClientRect().height,
                        lh: parseFloat(getComputedStyle(e).lineHeight),
                        clipped: e.scrollHeight > e.clientHeight + 1,
                    })""")
                row_h = page.eval_on_selector(
                    "#content-list > div",
                    "e => e.getBoundingClientRect().height")
                R.check_true("F6 上下文框够放 3 行（16px 一行）",
                             ctx["h"] >= 2.5 * 16, f'{ctx["h"]:.0f}px')
                R.check("F6 行高 122px（跟「搜文件名」那一列一样）",
                        round(row_h), 122)
                # 这个种子里的句子都短 → 不该被切
                R.check_true("F6 上下文没被切（种子里的句子短）",
                             not ctx["clipped"], str(ctx))

                R.section("F7. 在访达中显示按钮")
                R.check("每行都有按钮",
                        len(page.query_selector_all("#content-list .btn-reveal")), 2)
                # 阶段24：按钮加大，并且在这一行里上下居中。
                fs = page.eval_on_selector(
                    "#content-list .btn-reveal",
                    "e => parseFloat(getComputedStyle(e).fontSize)")
                R.check_true("按钮字 ≥ 12px", fs >= 12, str(fs))
                cy = page.eval_on_selector(
                    "#content-list > div",
                    "e => { const r = e.getBoundingClientRect();"
                    " const b = e.querySelector('.btn-reveal').getBoundingClientRect();"
                    " return {row: r.top + r.height / 2,"
                    "         btn: b.top + b.height / 2}; }")
                R.check_true("按钮在这一行里上下居中",
                             abs(cy["row"] - cy["btn"]) <= 2, str(cy))

                # ── F8. 点行 → open-asset 带 t ──

                # ── F11. 阶段14：没有帧集时退回普通缩略图 ──
                #
                # ⚠️ 实测踩到：用户的项目只跑过转写、没抽过帧
                #    （frame_sets = 0），整列缩略图全是「无缩略图」。
                #    退回用 /api/preview（普通缩略图）至少还有画面，
                #    而且点它照样能跳到那一秒。
                R.section("F11. 没有帧集时退回普通缩略图")
                # 直接把 API 返回的 frame_idx 改成 null（模拟没抽帧）
                page.route("**/api/search-content**", lambda route: route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps({
                        "query": "你", "count": 2, "total": 2, "asset_count": 1,
                        "hits": [{
                            "asset_id": 1, "path": "采访_01.mp4",
                            "sha256": "x", "size_bytes": 100, "mtime": 0,
                            "shot_date": None,
                            "start_ms": 4000, "end_ms": 5500,
                            "text": "哎你别等一下", "hit_word": "等一下",
                            "hit_word_start_ms": 4800, "hit_count": 1,
                            "prev_text": "", "next_text": "",
                            "frame_idx": None,   # ← 关键：没有帧集
                        }],
                    })))
                page.fill("#search-input", "你")
                page.press("#search-input", "Enter")
                page.wait_for_timeout(2200)
                src2 = page.eval_on_selector(
                    "#content-list img", "e => e.getAttribute('src')")
                print(f"     无帧集时的缩略图 src: {src2}")
                R.check_true("F11 退回用 /api/preview",
                             "/api/preview" in (src2 or ""), str(src2))
                R.check_true("F11 仍然有缩略图（不是占位文字）",
                             page.query_selector("#content-list img") is not None, "")
                # 恢复真实接口
                page.unroute("**/api/search-content**")


                R.section("F8. 点这一行 → open-asset 带时间点")
                # ⚠️ 阶段53：跳转点改成**上一句的开头**。
                #    「哎你别等一下」那句从 4.0 秒开始，命中词「等一下」在 4.8 秒；
                #    上一句（「前面第二句」）从 2.8 秒开始，间隔 1.2 秒（< 5 秒）→
                #    所以跳到 **2.8 秒** —— 这样能听见整句，
                #    而不是只听见「等一下」那半截。
                #    （词级位置还在，只是显示在时间标签上。）
                page.fill("#search-input", "等一")
                page.press("#search-input", "Enter")
                page.wait_for_timeout(1800)
                rows = page.query_selector_all("#content-list > div")
                R.check("搜「等一」命中 1 行", len(rows), 1)

                calls: list[tuple[str, str | None]] = []
                page.route("**/api/open-asset", lambda route: (
                    calls.append((route.request.method, route.request.post_data)),
                    route.fulfill(status=200, content_type="application/json",
                                  body=json.dumps(
                                      {"opened": "/x.mp4", "app": "quicktime",
                                       "seeked_to": 2.8,
                                       "note": "已跳到 2.8 秒"}))))
                page.route("**/api/reveal-asset", lambda route: (
                    calls.append(("REVEAL", route.request.post_data)),
                    route.fulfill(status=200, content_type="application/json",
                                  body=json.dumps({"revealed": "/x.mp4"}))))

                # ⚠️ 点**缩略图**（用户的要求：单击缩略图直接定位到时间点）。
                # ⚠️ **别用 rows[0] 这个元素句柄**（2026-12-12）：
                #   前端 refitOnFontsReady() 在字体加载完时会把整个结果列表
                #   **重画一遍**（web/index.html:3533），
                #   句柄里的元素那一刻被摘下 DOM → 点它报
                #   「Element is not attached to the DOM」。字体什么时候加载完
                #   看网络和机器负载 → 随机红。改成**选择器**点（每次重新找）。
                calls.clear()
                page.click("#content-list .btn-thumb")
                page.wait_for_timeout(1200)
                thumb_calls = [c for c in calls if c[0] == "POST"]
                R.check("点缩略图触发了 open-asset", len(thumb_calls), 1)
                if thumb_calls:
                    tbody = json.loads(thumb_calls[0][1] or "{}")
                    print(f"     缩略图点的 body: {tbody}")
                    R.check_true("带了 t（跳转时间点）", "t" in tbody, str(tbody))
                    R.check_true("t 指向上一句的开头（≈2.8 秒），不是命中词（4.8）",
                                 2.5 <= float(tbody.get("t", 0)) <= 3.2,
                                 str(tbody.get("t")))

                # 点整行（缩略图以外的地方）也跳转到同一位置。
                calls.clear()
                page.click("#content-list > div:first-child",
                           position={"x": 400, "y": 30})
                page.wait_for_timeout(1200)
                row_calls = [c for c in calls if c[0] == "POST"]
                R.check("点整行也触发 open-asset", len(row_calls), 1)
                page.wait_for_timeout(1200)
                open_calls = [c for c in calls if c[0] == "POST"]
                R.check("点行触发了一次 open-asset", len(open_calls), 1)
                if open_calls:
                    body = json.loads(open_calls[0][1] or "{}")
                    print(f"     open-asset body: {body}")
                    R.check_true("带了 t（跳转时间点）", "t" in body, str(body))
                    R.check_true("t 指向上一句的开头（≈2.8 秒），不是命中词（4.8）",
                                 2.5 <= float(body.get("t", 0)) <= 3.2,
                                 str(body.get("t")))

                R.section("F7b. 点「在访达中显示」走 reveal（不触发打开）")
                calls.clear()
                page.query_selector("#content-list .btn-reveal").click()
                page.wait_for_timeout(900)
                R.check("触发了 reveal-asset",
                        len([c for c in calls if c[0] == "REVEAL"]), 1)
                R.check("没有同时触发 open-asset",
                        len([c for c in calls if c[0] == "POST"]), 0)

                # ── G. 开始转写 ──
                R.section("G1. 开始转写按钮")
                R.check("按钮文案", page.inner_text("#btn-asr").strip(), "开始转写")

                R.section("G2/G3. 进度条 + 四个计数")
                # 拦 /api/asr 让它返回一个假任务，再拦 jobs 返回「转写中」，
                # 这样不用真跑模型就能验前端怎么显示。
                page.route("**/api/asr", lambda route: route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps({"root": str(root), "job_id": 77,
                                     "status": "PENDING", "total": 10,
                                     "ai_env_ready": True})))
                running = {
                    "job_id": 77, "kind": "asr", "status": "RUNNING",
                    "phase": "asr", "done": 4, "total": 10, "progress": 0.4,
                    "root": str(root), "asr_total": 10, "asr_done": 4,
                    "asr_transcribed": 3, "asr_no_speech": 1,
                    "asr_skipped": 0, "asr_failed": 0,
                    "asr_media_seconds": 120.0, "asr_transcribe_seconds": 20.0,
                }
                page.route("**/api/jobs/77", lambda route: route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps(running)))
                click_asr(page)          # 阶段25：会先弹预估框，顺手确认
                page.wait_for_timeout(2500)
                # ⚠️ 阶段37：转写有**自己的**进度条（#asr-progress），
                #    不再跟扫描共用 #scan-progress。
                R.check_true("G2 进度条显示出来了",
                             page.is_visible("#vt-block-asr"), "")
                ptext = page.inner_text("#vt-summary-asr")
                print(f"     进度文字: {ptext}")
                R.check_true("G3 显示「语音转写」", "语音转写" in ptext, ptext)
                R.check_true("G3 显示进度 4/10", "4/10" in ptext, ptext)
                R.check_true("G3 显示「有语音 3」", "有语音 3" in ptext, ptext)
                R.check_true("G3 显示「无人声 1」", "无人声 1" in ptext, ptext)
                R.check_true("G2 有暂停按钮（转写能暂停）",
                             page.is_visible("#vt-pause-asr"), "")

                # ── G4. 暂停的**转写**任务，点「继续」要走 /api/asr ──
                #
                # ⚠️ 这条测的是一个**真实踩过的 bug**：
                #    hideResumeBanner() 会把 pausedJob 置成 null，
                #    而分派逻辑写在它**之后**读 pausedJob.kind ——
                #    读到的永远是 null，于是转写任务点「继续」跑去 /api/scan，
                #    转写永远续不上。
                R.section("G4. 暂停的转写任务 → 点「继续」走 /api/asr")
                # 往库里塞一条 PAUSED 的转写任务。
                import sqlite3 as _sq
                jobs_con = _sq.connect(str(db))
                jobs_con.execute(
                    "INSERT INTO jobs(kind, status, root, scan_db, total, done, phase, "
                    "asr, asr_total, asr_done, asr_transcribed, asr_no_speech, "
                    "asr_skipped, asr_failed, idem_key) "
                    "VALUES('asr','PAUSED','','',5,2,'asr',1,5,2,1,1,0,0,'pause-test-1')")
                jobs_con.commit()
                jobs_con.close()

                page.reload(wait_until="domcontentloaded")
                page.wait_for_timeout(2200)
                R.check_true("出现了「上次转写停在…」的提示条",
                             page.is_visible("#resume-banner"), "")
                banner_text = page.inner_text("#resume-banner-rows")
                print(f"     提示条: {banner_text}")
                R.check_true("提示条说的是「转写」不是「扫描」",
                             "转写没跑完" in banner_text, banner_text)
                R.check_true("提示条上没有「继续」按钮了（阶段48）",
                             page.query_selector(".btn-resume-paused") is None, "")

                seen_api.clear()
                page.route("**/api/asr", lambda route: route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps({"root": str(root), "job_id": 78,
                                     "status": "PENDING", "total": 5,
                                     "ai_env_ready": True})))
                page.route("**/api/jobs/78", lambda route: route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps(dict(running, job_id=78))))
                # 阶段48：提示条上**没有**「继续」按钮了 ——
                #   「接着跑」走进度行上的「继续」，或者再点一次「开始转写」。
                R.check_true("提示条上没有「继续」按钮了（阶段48）",
                             page.query_selector(".btn-resume-paused") is None, "")
                click_asr(page)          # 阶段25：会先弹预估框，顺手确认
                page.wait_for_timeout(2500)
                R.check_true("点「开始转写」调用了 /api/asr",
                             "asr" in seen_api, str(seen_api))
                R.check_true("点「开始转写」**没有**调用 /api/scan",
                             "scan" not in seen_api, str(seen_api))
                R.check_true("进度条显示的是转写",
                             "语音转写" in page.inner_text("#vt-summary-asr"),
                             page.inner_text("#vt-summary-asr"))
                # 阶段23：点「开始转写」之后提示条会重新渲染。
                # 这里 /api/asr 是 mock 的，库里那个暂停任务还在，所以提示条还在 ——
                # 真的提交成功的话它会从「没跑完」里消失。
                R.check_true("点「开始转写」之后提示条重新渲染了（没报错）",
                             page.is_visible("#resume-banner"), "")

                # ── G7. 转写中能暂停 / 取消 ──
                #
                # ⚠️ **这条测的是一个真实踩过的 bug**：
                #    handleAsr() 从来不设 currentJobId（只有 handleScan 设），
                #    于是 handlePauseScan / handleCancelScan 第一行
                #    `if (!currentJobId) return;` 就静默返回 ——
                #    按钮点了**完全没反应，连报错都没有**。
                #    用户报的现象就是「暂停和取消不灵敏甚至没响应」。
                #
                # ⚠️ **必须在 G6 之前测** ——
                #    G6 会让任务跑完，那时暂停按钮已经收起来了，点不到。
                R.section("G7. 转写中点「暂停」「取消」→ 真的发请求")
                # ⚠️ 用**自己的**任务 id（79）——
                #    前面 G4 的任务还在轮询，isScanning 没释放，
                #    「开始转写」按钮是 disabled 的，点不动。
                page.route("**/api/jobs/79", lambda route: route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps(dict(running, job_id=79))))
                page.route("**/api/asr", lambda route: route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps({"root": str(root), "job_id": 79,
                                     "status": "PENDING", "total": 10,
                                     "ai_env_ready": True})))
                # 等 G4 的任务结束，按钮恢复。
                page.route("**/api/jobs/78", lambda route: route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps(dict(running, job_id=78, status="DONE",
                                         progress=1.0, asr_done=10))))
                page.wait_for_timeout(2500)
                R.check_true("前一个任务结束后「开始转写」按钮恢复了",
                             not page.is_disabled("#btn-asr"), "")

                click_asr(page)          # 阶段25：会先弹预估框，顺手确认
                page.wait_for_timeout(2200)
                R.check_true("转写中：暂停按钮可见",
                             page.is_visible("#vt-pause-asr"), "")
                R.check_true("转写中：取消按钮可见",
                             page.is_visible("#vt-cancel-asr"), "")
                # ⚠️ 阶段45：转写那一行跟「看画面」那三个任务**同一套**了 ——
                #    「继续」按钮一直在（跑着的时候是**灰的**，点不动），
                #    不再藏起来（跟「看画面」的「开始检测 / 算向量 / 识别人脸」一致）。
                R.check_true("转写中：「继续」按钮在，但是灰的",
                             page.is_visible("#vt-resume-asr")
                             and page.is_disabled("#vt-resume-asr"), "")

                seen_api.clear()
                page.click("#vt-pause-asr")
                page.wait_for_timeout(1200)
                R.check_true("点「暂停」发出了 POST /api/jobs/{id}/pause",
                             any(u.startswith("jobs/") and u.endswith("/pause")
                                 for u in seen_api), str(seen_api))

                # ⚠️ 阶段47：取消接口必须 mock 成「请求成功、worker 还没停」
                #    （requested=true）。
                #    以前这个接口没 mock → 打真的后端 → 那个任务根本不存在
                #    → 400「job 79 not found」。现在前端会把它当成
                #    「这个任务已经不在了」→ 安静收尾（任务 id 被清掉）
                #    → 后面就点不了「继续」了。
                #    这里要测的是「暂停 → 继续」，所以得让取消**不生效**。
                page.route("**/api/jobs/79/cancel", lambda route: route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps({"job_id": 79, "status": "CANCELED",
                                     "requested": True})))
                seen_api.clear()
                page.click("#vt-cancel-asr")
                page.wait_for_timeout(1200)
                R.check_true("点「取消」发出了 POST /api/jobs/{id}/cancel",
                             any(u.startswith("jobs/") and u.endswith("/cancel")
                                 for u in seen_api), str(seen_api))

                # ── G8. 阶段13：暂停 → 继续 → 断点续跑 ──
                R.section("G8. 暂停 → 出现「继续」→ 点它从断点接着跑")
                # 「继续」按钮长在进度条上（暂停 / 继续 / 取消 三个连在一起）。
                R.check_true("页面里有「继续」按钮",
                             page.query_selector("#vt-resume-asr") is not None, "")
                # ⚠️ 阶段45：转写那一行跟「看画面」那三个任务**同一套**了 ——
                #    「继续」按钮一直在（跑着的时候是**灰的**，点不动），
                #    不再藏起来（跟「看画面」的「开始检测 / 算向量 / 识别人脸」一致）。
                #    ⚠️ 这里任务还在跑（取消请求刚发出去，worker 还没真的停），
                #    所以进度行还在 —— 跟以前一样。
                R.check_true("「继续」按钮**还在**（不再藏起来 —— "
                             "跟「看画面」那三个任务一致）",
                             page.is_visible("#vt-resume-asr"), "")

                # 模拟暂停：后端返回 PAUSED。
                page.route("**/api/jobs/79", lambda route: route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps(dict(running, job_id=79, status="PAUSED",
                                         progress=0.4, done=4, asr_done=4))))
                page.wait_for_timeout(2500)
                R.check_true("暂停后「继续」按钮出现了",
                             page.is_visible("#vt-resume-asr"), "")
                # ⚠️ 阶段45：跟「看画面」那三个任务一样 ——
                #    暂停了「暂停」按钮**还在**（灰的，写着「已暂停」），
                #    「继续」点亮。
                R.check_true("暂停后「暂停」按钮变成灰的「已暂停」",
                             page.is_visible("#vt-pause-asr")
                             and page.is_disabled("#vt-pause-asr"), "")
                R.check_true("暂停后进度条还在（看得到停在第几个）",
                             page.is_visible("#vt-block-asr"), "")
                ptext2 = page.inner_text("#vt-summary-asr")
                print(f"     暂停后文字: {ptext2}")
                R.check_true("文字说明了已暂停 + 怎么继续",
                             "已暂停" in ptext2 and "继续" in ptext2, ptext2)

                # 点「继续」→ 应该调 /api/jobs/{id}/resume
                seen_api.clear()
                page.route("**/api/jobs/79/resume", lambda route: route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps({"job_id": 79, "status": "PENDING"})))
                # ⚠️ 恢复之后 /api/jobs/79 必须返回 **RUNNING** ——
                #    不然 pollJob 又读到 PAUSED，进度条还是「已暂停」，
                #    「暂停」按钮也不会回来（实测卡在这）。
                page.route("**/api/jobs/79", lambda route: route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps(dict(running, job_id=79))))
                page.click("#vt-resume-asr")
                page.wait_for_timeout(2500)
                R.check_true("点「继续」调了 /api/jobs/{id}/resume",
                             any(u.startswith("jobs/") and u.endswith("/resume")
                                 for u in seen_api), str(seen_api))
                R.check_true("恢复后「暂停」按钮又回来了（能再暂停）",
                             page.is_visible("#vt-pause-asr"), "")
                R.check_true("恢复后「继续」按钮又变灰了（正在跑，没什么可继续的）",
                             page.is_visible("#vt-resume-asr")
                             and page.is_disabled("#vt-resume-asr"), "")

                # ── G9. 阶段13：显示当前正在转哪个文件 ──
                R.section("G9. 进度里显示「正在转哪个文件」")
                page.route("**/api/jobs/79", lambda route: route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps(dict(running, job_id=79,
                                         asr_current="6.1/CAM0001.MOV"))))
                page.wait_for_timeout(2200)
                ctext = page.inner_text("#vt-summary-asr")
                print(f"     进度文字: {ctext}")
                R.check_true("显示了当前文件名",
                             "CAM0001.MOV" in ctext, ctext)

                # ── G10. 阶段13：设置面板里能看到临时文件位置 ──
                # ── G11. 阶段13：提示条显示**整个项目**的转写进度 ──
                #
                # ⚠️ 为什么不能用 job.progress：
                #   那个数字是「这一轮处理了几个」。
                #   库里 501 个视频、这一轮才转了 1 个 → job.progress = 0.2%。
                #   用户看到「上次转写停在 1%」会以为「才转了 1%」，
                #   实际上整个项目只转了 1 个。差两个数量级。
                R.section("G11. 提示条显示整个项目的转写进度")
                # 造一个「暂停的转写任务」。
                page.route("**/api/jobs/79", lambda route: route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps(dict(running, job_id=79, status="PAUSED",
                                         progress=0.02, done=1, asr_done=1,
                                         asr_total=50))))
                page.wait_for_timeout(2500)
                btext = page.inner_text("#resume-banner-rows")
                print(f"     提示条: {btext}")
                R.check_true("提到了「整个项目」",
                             "整个项目" in btext, btext)
                R.check_true("给了已转写/总数（不是只有百分比）",
                             "/" in btext, btext)
                R.check_true("说了有人说话的有几个",
                             "有人说话" in btext, btext)
                # ⚠️ 不能是 job.progress 那个「这一轮」的百分比
                #    （50 个里的 1 个 = 2%）。
                R.check_true("不是「这一轮」的进度（job.progress）",
                             "2%" not in btext or "整个项目" in btext, btext)

                # ── G12. 阶段48：提示条上只剩「不再提醒」一个按钮 ──
                #
                # ⚠️ 阶段13 曾经把转写那行的「放弃这次」改成「不再提醒」，
                #   因为「放弃这次」听起来像「丢掉已完成的工作」。
                #   阶段48 用户进一步要求：
                #     - 「继续」按钮**删掉**（进度行里本来就有）；
                #     - 扫描那行的「放弃本次」也**删掉**
                #       （用户可以在进度条后面的「取消」按钮上操作）；
                #     - 每一行都只剩「不再提醒」，而且它**只藏提示**，
                #       **不取消正在进行的进度条**。
                R.section("G12. 阶段48：提示条上只剩「不再提醒」一个按钮")
                dtext = page.inner_text(".btn-dismiss-paused").strip()
                dtitle = page.get_attribute(".btn-dismiss-paused", "title") or ""
                print(f"     按钮: {dtext!r}  title={dtitle!r}")
                R.check("按钮叫「不再提醒」", dtext, "不再提醒")
                R.check_true("说明了点它不会丢数据",
                             "不会丢" in dtitle, dtitle)
                R.check_true("「继续」按钮没了（阶段48）",
                             page.query_selector(".btn-resume-paused") is None, "")
                R.check_true("没有「放弃这次」按钮了（阶段48）",
                             page.query_selector(".btn-discard-paused") is None, "")

                R.section("G10. 设置面板里显示转写临时文件的位置")
                page.click("#btn-settings")
                page.wait_for_timeout(1200)
                R.check_true("有临时文件的显示位",
                             page.query_selector("#asr-temp-usage") is not None, "")
                # 造一个残留文件，看会不会显示出来
                tmpdir = root / ".素材库" / "tmp" / "minimedia-asr"
                tmpdir.mkdir(parents=True, exist_ok=True)
                (tmpdir / "99.wav").write_bytes(b"\x00" * 2048)
                page.reload(wait_until="domcontentloaded")
                page.wait_for_timeout(1500)
                page.click("#btn-settings")
                page.wait_for_timeout(1500)
                ttext2 = page.inner_text("#asr-temp-usage")
                print(f"     临时文件提示: {ttext2}")
                R.check_true("显示出了临时文件的位置",
                             "minimedia-asr" in ttext2, ttext2)
                R.check_true("说明了怎么处理（会自动清掉 / 可直接删）",
                             "清掉" in ttext2 or "删" in ttext2, ttext2)
                (tmpdir / "99.wav").unlink()

                # ── G6. 没装 AI 环境时不能静默失败 ──
                R.section("G6. 没装 AI 环境 → 明确告诉用户缺什么")
                # ⚠️ 必须等前面的转写任务**跑完**再点 ——
                #    handleAsr 里有 isScanning 标志，任务没结束时
                #    按钮是 disabled 的，点不动（实测卡了 30 秒超时）。
                #    办法：让 /api/jobs/79 直接返回 DONE。
                page.route("**/api/jobs/79", lambda route: route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps(dict(running, job_id=79, status="DONE",
                                         progress=1.0, asr_done=10))))
                page.wait_for_timeout(2500)
                R.check_true("前一个转写任务结束后按钮恢复了",
                             not page.is_disabled("#btn-asr"), "")

                page.route("**/api/asr", lambda route: route.fulfill(
                    status=503, content_type="application/json",
                    body=json.dumps({"detail": "找不到 AI 环境（MLX venv），"
                                                 "转写跑不了。装法见 README"})))
                click_asr(page)          # 阶段25：会先弹预估框，顺手确认
                page.wait_for_timeout(2200)
                toast = page.query_selector("#toast")
                ttext = (toast.text_content() or "").strip() if toast else ""
                print(f"     toast: {ttext}")
                R.check_true("弹了错误提示", bool(ttext), ttext)
                R.check_true("提示里说清了缺什么（AI 环境）",
                             "AI 环境" in ttext, ttext)
                R.check_true("没有把原因盖成「连不上 API」",
                             "连不上" not in ttext, ttext)
                R.check_true("失败后进度条收起来了",
                             not page.is_visible("#vt-block-asr"), "")
                R.check_true("失败后按钮恢复了（还能再点）",
                             not page.is_disabled("#btn-asr"), "")

                R.section("H1. 没有 JS 报错 / 失败请求")
                # ⚠️ **G6 的 503 和 G7 的 400 都是故意造出来的**，不能算失败。
                #    浏览器对任何 >=400 的响应都会往 console 写一条
                #    "Failed to load resource" —— 那是浏览器的行为，不是应用的 bug。
                #    所以这里只查**除了 /api/asr 和 /api/jobs/*/pause|cancel 以外**的失败。
                noise = ("/api/asr", "/pause", "/cancel")
                errors = [e for e in errors if not any(n in e for n in noise)]
                failed = [f for f in failed if not any(n in f for n in noise)]
                R.check_true("控制台没有 JS 报错（排除 G6/G7 故意造的 4xx/5xx）",
                             not errors, str(errors))
                R.check_true("没有失败请求（排除 G6/G7 故意造的 4xx/5xx）",
                             not failed, str(failed))
                browser.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    return R.finish()


if __name__ == "__main__":
    if os.environ.get("MM_UI_INNER") == "1":
        sys.exit(inner_main())
    sys.exit(main())
