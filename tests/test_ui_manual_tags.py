#!/usr/bin/env python3
"""阶段20：「审核敏感」徽标的前端 UI 测试。

跑法：
    python3 -I tests/test_ui_manual_tags.py

测什么：
  B1. 打了「审核敏感」的卡片**画出了徽标**
  B2. 没打的卡片**没有**徽标
  B3. 徽标带着说明（title），告诉人这是给 AI 用的闸门
  B4. **产品侧不排除**：打了标签的素材照常出现在结果里，计数不变
  B5. 控制台没有 JS 报错

⚠️ 为什么要有这个测试：
「审核敏感」徽标曾经**一处都没画**（`grep 'sensitive' web/index.html` → 0 处），
但后端字段已经加好了 —— 看起来「做了一半」，实际是 0/3。
纯后端的字段断言测不出这种漏（字段在、函数没调用），
所以这里必须**用真浏览器看 DOM 里有没有那个字**。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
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

R = Report("阶段20 前端 UI：审核敏感徽标")

BADGE = "审核敏感"


def make_video(path: Path, seconds: int = 3) -> bool:
    """造一个短视频。没有 ffmpeg 就返回 False。"""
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


def mark_one(db: Path) -> int:
    """给第一个素材打上「审核敏感」，返回它的 asset_id。"""
    import mini_media_db as mdb
    con = mdb.connect(str(db))
    try:
        row = con.execute(
            "SELECT asset_id FROM assets WHERE path LIKE '花絮_01%'").fetchone()
        if row is None:
            raise RuntimeError("扫描之后还是没找到 花絮_01.mp4")
        aid = int(row[0])
        mdb.set_manual_tag(con, aid, mdb.SENSITIVE_TAG, note="UI 测试")
        con.commit()
        return aid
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
    # playwright 装在**另一个** venv 里（~/.cache/mini-media-pwvenv），
    # 所以重跑一遍自己 —— 外面的解释器只是入口。
    return subprocess.run([py, "-I", __file__],
                          env={**os.environ, "MM_UI_INNER": "1"}).returncode


def inner_main() -> int:

    from playwright.sync_api import sync_playwright

    tmp = Path(tempfile.mkdtemp(prefix="mmuibadge_"))
    try:
        root = tmp / "素材"
        root.mkdir(parents=True)
        if not make_video(root / "花絮_01.mp4", 3):
            R.skip("整个套件", "没有 ffmpeg，造不出视频")
            return R.finish()
        make_video(root / "花絮_02.mp4", 3)

        data_dir = root / ".素材库"
        data_dir.mkdir(parents=True, exist_ok=True)
        db = data_dir / "mini_media.db"
        cache = tmp / "cache"

        with TestServer(root, db, cache, data_dir=data_dir) as srv:
            # 真扫描（素材 + 缩略图）。
            scan_req = urllib.request.Request(
                srv.base + "/api/scan",
                data=json.dumps({"wait": True}).encode(),
                headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(scan_req, timeout=120) as resp:
                body = json.loads(resp.read())
            print(f"     扫描：新增 {body.get('added')} 个")

            # 补抽帧（wait=true 那条路不抽帧，缩略图靠的就是帧集）。
            import frames as fm
            import mini_media_db as mdb
            con = mdb.connect(str(db))
            try:
                fm.ensure_frame_sets(con, str(root), str(data_dir))
                con.commit()
            finally:
                con.close()

            marked_id = mark_one(db)

            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                page = browser.new_page(viewport={"width": 1400, "height": 1000})
                errors = console_errors_filtered(page)
                failed = failed_requests_filtered(page)

                page.goto(srv.base, wait_until="domcontentloaded")
                page.wait_for_timeout(900)

                R.section("B1-B4 徽标")
                page.fill("#search-input", "花絮")
                page.press("#search-input", "Enter")
                page.wait_for_timeout(1800)

                cards = page.query_selector_all("#cards-grid > div")
                R.check("搜「花絮」出 2 个卡片（产品侧没排掉谁）", len(cards), 2)
                R.check("计数也是 2", page.inner_text("#count-num").strip(), "2")

                # 哪张卡片带徽标？
                with_badge = []
                for idx, card in enumerate(cards):
                    text = card.inner_text()
                    if BADGE in text:
                        with_badge.append((idx, text))
                R.check("只有一张卡片带徽标", len(with_badge), 1)

                if with_badge:
                    idx, text = with_badge[0]
                    R.check_true("带徽标的那张就是 花絮_01",
                                 "花絮_01" in text, text[:120])
                    badge = page.query_selector_all(f"#cards-grid span[title*='{BADGE}']")
                    R.check("徽标元素带说明（title）", len(badge), 1)
                else:
                    R.check_true("徽标元素带说明（title）", False,
                                 "DOM 里没找到徽标")

                # 不带徽标的那张，确实没有。
                others = [c.inner_text() for i, c in enumerate(cards)
                          if i not in {i for i, _ in with_badge}]
                R.check_true("另一张卡片没有徽标",
                             all(BADGE not in t for t in others),
                             str(others)[:200])

                R.section("B5 控制台")
                R.check("没有 JS 报错", errors, [])
                R.check("没有失败的请求", failed, [])

                browser.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return R.finish()


if __name__ == "__main__":
    if os.environ.get("MM_UI_INNER") == "1":
        sys.exit(inner_main())
    sys.exit(main())
