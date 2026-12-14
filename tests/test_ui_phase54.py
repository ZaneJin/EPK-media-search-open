#!/usr/bin/env python3
"""阶段54：所有结果列表的缩略图**尺寸统一**。

跑法：
    python3 -I tests/test_ui_phase54.py

测什么：
  A. 端到端：「搜台词 · 搜文件名」的卡片缩略图 = 160×100（基准）
  B. 端到端：「搜台词 · 搜说过的内容」的缩略图 = 160×100（**用户提的那条**）
  C. 五个渲染器逐个量一遍：
     搜文件名 / 搜说过的内容 / 看画面·搜文件名 / 看人物 / 搜画面内容
     —— 全都 160×100，而且彼此**完全一样**
  D. 源码级：五处缩略图用的是**同一个常量**，以后不会再漂开

⚠️ 全程**只看 DOM**，不截图 —— 项目硬约束。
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

R = Report("阶段54 前端 UI：缩略图尺寸统一")

# 基准：「搜文件名」的 160×100（tailwind: w-40 h-[100px]）
WANT_W = 160.0
WANT_H = 100.0

SEGMENTS = [
    (0, 1200, "那么我们今天开始吧"),
    (1500, 2500, "他们就到底这样"),
    (2600, 3400, "坐一下"),
]

# 五个渲染器各需要的数据形状（只给渲染用，不走接口）
FAKE_HIT = {
    "asset_id": 1, "path": "采访_01.mp4", "sha256": "sha_0",
    "size_bytes": 100, "mtime": 1700000000.0, "is_video": True,
    "shot_date": None, "score": 0.21, "frame_idx": 0, "frame_t": 1.0,
    "hits": 2, "zip_path": "frames/aa/bb.zip", "frame_count": 4,
    "start_ms": 2600, "end_ms": 3400, "text": "坐一下",
    "hit_word_start_ms": 2700, "jump_ms": 1500, "prev_start_ms": 1500,
    "jump_frame_idx": 0, "frame_idx": 0,
    "frames": [{"frame_idx": 0, "t": 1.0}, {"frame_idx": 1, "t": 4.0}],
}

# 每个渲染器 → 调它 + 量它的哪一块 + 量之前要把哪块板子亮出来
#
# ⚠️ 两件事必须做，否则量出来是 0×0：
#   1. 板块要切出来（看画面那三个在 #vision-view 里，搜台词的在主区）
#   2. setUIState 要对上 —— 界面靠它决定显示哪块：
#      'results' → #cards-grid；'content' → #content-view（#content-list 在里面）
RENDERERS = [
    ("搜台词 · 搜文件名", "renderCards", "#cards-grid .btn-thumb", "name", "results"),
    ("搜台词 · 搜说过的内容", "renderContentHits", "#content-list .btn-thumb", "content", "content"),
    ("看画面 · 搜文件名", "renderVisualAssets", "#vision-list .btn-thumb", "vision", ""),
    ("看画面 · 搜人物", "renderPersonHits", "#vision-list .btn-thumb", "vision", ""),
    ("看画面 · 搜画面内容", "renderSceneHits", "#vision-list .btn-thumb", "vision", ""),
]

# 渲染 + 量，**在同一次 evaluate 里做完** ——
# 中间插一个 await，界面上任何异步刷新都可能把列表清掉，量到的就不是刚渲染的那批了。
RENDER_AND_MEASURE_JS = """([fn, hit, sel, state]) => {
    if (state) window.setUIState(state);
    if (fn === 'renderContentHits') {
        window.renderContentHits([hit], '坐一下');
    } else if (fn === 'renderCards') {
        window.renderCards([hit]);
    } else {
        window[fn]([hit]);
    }
    const el = document.querySelector(sel);
    if (!el) return null;
    const r = el.getBoundingClientRect();
    return [Math.round(r.width), Math.round(r.height)];
}"""


MEASURE_JS = """el => {
    if (!el) return null;
    const r = el.getBoundingClientRect();
    return [Math.round(r.width), Math.round(r.height)];
}"""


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
        fm.ensure_frame_sets(con, str(root), str(data_dir))
        con.commit()
    finally:
        con.close()
    return aid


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
    tmp = Path(tempfile.mkdtemp(prefix="mmuiphase54-"))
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
                run_checks(srv, R)
            except Exception:
                tb = traceback.format_exc()
                print(f"\n✗ 套件异常中断：\n{tb}")
                R.fails.append(f"套件异常中断：{tb.strip().splitlines()[-1]}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return R.finish()


def run_checks(srv, R: Report) -> None:
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": 1600, "height": 1000})
        errors = console_errors_filtered(page)
        failed = failed_requests_filtered(page)
        page.goto(srv.base, wait_until="domcontentloaded")
        page.wait_for_timeout(900)

        # ── A. 端到端：搜台词 · 搜文件名 ──
        R.section("A. 「搜台词 · 搜文件名」的卡片缩略图")
        page.fill("#search-input", "采访")
        page.press("#search-input", "Enter")
        page.wait_for_selector("#cards-grid > div", timeout=20000)
        page.wait_for_timeout(400)
        box = page.eval_on_selector("#cards-grid .btn-thumb", MEASURE_JS)
        print(f"     搜文件名：{box}")
        R.check("搜文件名的缩略图是 160×100", box, [int(WANT_W), int(WANT_H)])

        # ── B. 端到端：搜说过的内容 ──
        R.section("B. 「搜台词 · 搜说过的内容」的缩略图")
        page.click("#mode-content")
        page.wait_for_timeout(400)
        page.fill("#search-input", "坐一下")
        page.press("#search-input", "Enter")
        page.wait_for_selector("#content-list > div", timeout=20000)
        page.wait_for_timeout(400)
        box = page.eval_on_selector("#content-list .btn-thumb", MEASURE_JS)
        print(f"     搜说过的内容：{box}")
        R.check("搜说过的内容的缩略图是 160×100", box, [int(WANT_W), int(WANT_H)])

        # ── C. 五个渲染器逐个量 ──
        R.section("C. 五个渲染器的缩略图全都一样")
        sizes: dict[str, list[int] | None] = {}
        for label, fn, sel, where, state in RENDERERS:
            # 先把对应的板块/模式切出来（看不见 → 量出来是 0×0）
            if where == "vision":
                page.click("#tab-vision")
            else:
                page.click("#tab-dialogue")
                page.click("#mode-name" if where == "name" else "#mode-content")
            page.wait_for_timeout(350)

            size = page.evaluate(RENDER_AND_MEASURE_JS,
                                 [fn, dict(FAKE_HIT), sel, state])
            sizes[label] = size
            print(f"     {label:16} → {size}")
            R.check(f"{label} 的缩略图是 160×100", size, [int(WANT_W), int(WANT_H)])

        uniq = {tuple(v) for v in sizes.values() if v}
        R.check("五个列表的缩略图**完全一样**", len(uniq), 1)

        # ── D. 源码级：五处用同一个常量 ──
        R.section("D. 源码里五处缩略图用的是同一个常量")
        html = (STAGE0_DIR / "web" / "index.html").read_text(encoding="utf-8")
        R.check("五处 btn-thumb 都写 ${THUMB_SIZE_CLS}",
                html.count("btn-thumb ${THUMB_SIZE_CLS}"), 5)
        R.check("没有别的大小写死",
                html.count("btn-thumb w-"), 0)
        R.check("常量定义还在",
                "const THUMB_SIZE_CLS = 'w-40 h-[100px]'" in html, True)

        R.section("E. 控制台")
        R.check("没有 JS 报错", errors, [])
        R.check("没有失败的请求", failed, [])


if __name__ == "__main__":
    if os.environ.get("MM_UI_INNER"):
        sys.exit(inner_main())
    sys.exit(main())
