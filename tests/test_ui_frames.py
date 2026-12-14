#!/usr/bin/env python3
"""阶段10：抽帧档位的前端 UI 测试。

跑法：
    python3 -I tests/test_ui_frames.py

测什么：
  A. 「抽帧档位」按钮已经删掉了（阶段36：换档位的入口统一在「同步素材」弹窗）
  B. 「看画面」的工具行里有**只读**的档位标签，显示当前是几档
  C. 点「同步素材」弹出的档位框：三个选项（稀疏 / 适中 / 密集），当前档位有标记
  D. 取消 → 什么都不发生（档位没变）
  E. 设置面板里已经没有抽帧档位了
  F. 页面上**没有**「AI 帧」这种说法（这个功能不调 AI）
  G. 扫描时进度条显示「抽帧」
  H. 扫完的提示里有帧集数量

⚠️ 2026-12-07（阶段26）改了位置：
   原来它在两个板块共用的「设置」面板里，是一个下拉框；
   现在搬到「看画面」的工具行里，变成一个**按钮 + 弹窗**，
   档位名字也从「标准 / 精细 / 密集」改成「稀疏 / 适中 / 密集」
   （跟「新增人物」的粗略 / 标准 / 精细区分开 —— 那是认人相似度阈值，另一回事）。

⚠️ 阶段36 又改了一次：
   那个「抽帧档位」**按钮**删掉了 —— 档位只在同步时才生效，
   单独改它没有任何用处（改了也要等下次同步才重抽帧）。
   现在：点「同步素材」→ 在弹窗里选档位 → 同步 → 自动重跑三个任务。
   工具行里只留一个**只读**的小标签（当前是几档）。
   「选一个 → 存进 library.json → 同步」那一段挪到 test_ui_vision_tier.py。

⚠️ 为什么不复用 test_ui_pause.py 的模式：
   那个测的是「扫描中」的状态。这里主要测设置面板的读写，
   扫描只是为了验证进度文字。素材里放一个真视频（30 秒），
   这样抽帧阶段真的会跑（有东西可抽）。
"""
from __future__ import annotations

import json
import os
import shutil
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

from _common import Report, ffmpeg_bin  # noqa: E402
from _ui_common import (  # noqa: E402
    TestServer, console_errors_filtered, failed_requests_filtered,
    find_playwright_python, playwright_available,
)

R = Report("阶段10 前端 UI：抽帧档位")


def make_video(path: Path, seconds: int = 30) -> bool:
    """造一个测试视频。ffmpeg 没有就返回 False。"""
    ffmpeg = ffmpeg_bin()
    if not ffmpeg:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [ffmpeg, "-hide_banner", "-loglevel", "error",
         "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=25",
         "-t", str(seconds), "-c:v", "libx264", "-g", "25",
         "-pix_fmt", "yuv420p", "-y", str(path)],
        check=True, capture_output=True)
    return path.exists()


def read_tier(data_dir: Path) -> str:
    """从 library.json 里读当前档位（直接读文件，不走后端）。"""
    try:
        lib = json.loads((data_dir / "library.json").read_text(encoding="utf-8"))
        return lib.get("frame_tier") or ""
    except (OSError, ValueError):
        return ""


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


def inner_main() -> int:
    from playwright.sync_api import sync_playwright

    tmp = Path(tempfile.mkdtemp(prefix="mmuiframes_"))
    try:
        root = tmp / "电影特辑"
        root.mkdir(parents=True)
        # 一个真视频（让抽帧阶段有活干）+ 几张图片
        has_video = make_video(root / "视频_01.mp4", 30)
        for i in range(3):
            (root / f"素材_{i}.jpg").write_bytes(
                b"\xff\xd8\xff\xe0" + bytes([i]) * 80)
        data_dir = root / ".素材库"
        db = data_dir / "mini_media.db"
        cache = tmp / "cache"

        with TestServer(root, db, cache, data_dir=data_dir) as srv:
            # ── A/B/C/D. 设置面板 ──
            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                page = browser.new_page()
                errors = console_errors_filtered(page)
                failed = failed_requests_filtered(page)

                page.goto(srv.base, wait_until="domcontentloaded")
                page.wait_for_timeout(800)

                R.section("A. 「抽帧档位」按钮已经删掉了（阶段36）")
                page.goto(srv.base, wait_until="domcontentloaded")
                page.wait_for_timeout(800)
                # ⚠️ 阶段36：档位只在「同步素材」的时候才生效 ——
                #    单独一个「抽帧档位」按钮没用（改了也要等下次同步才重抽），
                #    所以按钮删了，换档位的入口统一在「同步素材」弹窗里。
                R.check_true("页面上没有「抽帧档位」按钮了",
                             page.query_selector("#btn-frame-tier") is None, "")
                R.check_true("旧的设置面板下拉框已经删掉了",
                             page.query_selector("#frame-tier") is None, "")
                R.check_true("档位标签在「搜台词」板块是看不见的",
                             not page.is_visible("#frame-tier-label"), "")

                R.section("B. 「抽帧档位 · 适中」这个提示词**每一页都没有**（阶段39）")
                # ⚠️ 阶段39：用户要求「抽帧档位 · 适中 这个提示词在每一页都不需要了」。
                #    换档位的入口在「同步素材」弹窗里，那边能看到当前档位，
                #    工具行上就不必再挂一个只读标签。
                page.click("#tab-vision")
                page.wait_for_timeout(800)
                R.check_true("工具行里没有档位标签了",
                             page.query_selector(
                                 "#toolbar-vision #frame-tier-label") is None, "")
                R.check_true("整个页面都找不到档位标签",
                             page.query_selector("#frame-tier-label") is None, "")
                R.check_true("工具行里没有「抽帧档位」这几个字",
                             "抽帧档位" not in
                             (page.inner_text("#toolbar-vision") or ""),
                             page.inner_text("#toolbar-vision") or "")

                R.section("C. 换档位的入口 = 点「同步素材」弹窗")
                # ⚠️ 这里只到「弹窗打开、有三个选项」为止 ——
                #    「选一个 → 存进 library.json → 同步」那一段在
                #    test_ui_vision_tier.py 里测（那边要拦住同步请求）。
                page.click("#btn-rescan")
                page.wait_for_timeout(800)
                R.check_true("弹窗打开了", page.is_visible("#project-modal"), "")
                labels = page.eval_on_selector_all(
                    "#pm-body button[data-tier]",
                    "els => els.map(e => e.querySelector('span').textContent.trim())")
                print(f"     选项: {labels}")
                R.check_true("有「稀疏」「适中」「密集」三个选项",
                             labels == ["稀疏", "适中", "密集"], str(labels))
                descs = page.eval_on_selector_all(
                    "#pm-body button[data-tier]",
                    # 每个按钮里有两个 div：第一个是「档位名 + 当前」，
                    # 第二个才是说明文字。
                    "els => els.map(e => (e.querySelectorAll('div')[1] || {}).textContent?.trim() || '')")
                R.check_true("每个选项都写了实际抽帧规则",
                             all("帧" in d for d in descs), str(descs))
                cur = page.eval_on_selector_all(
                    "#pm-body button[data-tier]",
                    "els => els.filter(e => e.textContent.includes('已选')).length")
                # ⚠️ 阶段35：同步弹窗里的标记是「已选」（还没生效），
                #    不是「当前」（已生效）—— 一个是「准备选」，
                #    一个是「已经生效」，两回事。
                R.check("默认档位上标着「已选」", cur, 1)
                # 说明文字里写了「换了档位这三个任务要重跑」
                ptext = " ".join((page.inner_text("#pm-body") or "").split())
                # ⚠️ 阶段38：「开始检测」改名「检测空镜」，这里跟着改。
                R.check_true("弹窗里写了要重跑哪三个任务",
                             "检测空镜" in ptext and "算向量" in ptext
                             and "识别人脸" in ptext, ptext[:300])
                R.check_true("弹窗里写了同步完会**自动**重跑",
                             "自动" in ptext, ptext[:300])
                page.click("#pm-actions button:has-text('取消')")
                page.wait_for_timeout(500)
                R.check_true("弹窗关掉了", not page.is_visible("#project-modal"), "")
                R.check("取消了 → 档位没变", read_tier(data_dir), "")

                R.section("E. 设置面板里已经没有抽帧档位了")
                page.click("#tab-dialogue")
                page.wait_for_timeout(400)
                page.click("#btn-settings")
                page.wait_for_timeout(600)
                panel_text = page.inner_text("#settings-panel")
                R.check_true("设置面板里没有「抽帧档位」",
                             "抽帧档位" not in panel_text, panel_text[:200])
                R.check_true("旧的说明元素也没了",
                             page.query_selector("#frame-tier-desc") is None, "")

                R.section("F. 页面上没有「AI 帧」的说法")
                body = page.inner_text("body")
                R.check_true("页面正文里没有「AI 帧」",
                             "AI 帧" not in body, "")
                R.check_true("页面正文里没有「AI帧」",
                             "AI帧" not in body, "")

                R.section("G. 控制台")
                R.check_true("没有 JS 报错", not errors, str(errors))
                R.check_true("没有失败请求", not failed, str(failed))
                browser.close()

            # ── F/G. 扫描时显示「抽帧」──
            if has_video:
                R.section("F. 扫描时进度显示「抽帧」")
                with sync_playwright() as pw:
                    browser = pw.chromium.launch()
                    page = browser.new_page()
                    errors2 = console_errors_filtered(page)
                    failed2 = failed_requests_filtered(page)
                    page.goto(srv.base, wait_until="domcontentloaded")
                    page.wait_for_timeout(600)

                    # ⚠️ 为什么用 route 造假数据，不用真扫描：
                    #    抽帧阶段太快了（1 个视频 = 零点几秒），
                    #    轮询根本抓不住「抽帧」那一帧 —— 上一轮跑就漏了。
                    #    造假数据能**确定性地**验证前端这一段逻辑：
                    #    后端给 phase=frames，进度条就该显示「抽帧 3/10」。
                    fake_job = {
                        "job_id": 999, "kind": "scan", "status": "RUNNING",
                        "phase": "frames", "progress": 0.7,
                        "total": 10, "done": 10,
                        "scan_total": 10, "scan_done": 10,
                        "thumb_total": 10, "thumb_done": 10,
                        "frame_total": 10, "frame_done": 3,
                        "frames_generated": 3, "frames_reused": 0,
                        "frames_failed": 0,
                    }
                    page.route("**/api/scan", lambda route: route.fulfill(
                        status=200, content_type="application/json",
                        body=json.dumps({"job_id": 999, "status": "PENDING",
                                         "reused": False})))
                    page.route("**/api/jobs/999", lambda route: route.fulfill(
                        status=200, content_type="application/json",
                        body=json.dumps(fake_job)))
                    # 阶段23：同步完成后前端会查「还有多少没处理」和回收站。
                    # 这里的 job_id=999 是 mock 出来的，库里没有 → 不 mock 会 404。
                    page.route("**/api/sync/pending*", lambda route: route.fulfill(
                        status=200, content_type="application/json",
                        body=json.dumps({"job_id": 999, "new_assets": 0,
                                         "invalidated": 0, "need_transcript": 0,
                                         "need_vision": 0, "need_vector": 0,
                                         "need_face": 0})))
                    page.route("**/api/trash", lambda route: route.fulfill(
                        status=200, content_type="application/json",
                        body=json.dumps({"count": 0, "bytes": 0, "restorable": 0,
                                         "items": []})))

                    page.click("#btn-rescan")
                    page.wait_for_timeout(1500)
                    text = (page.inner_text("#scan-progress-text") or "").strip()
                    print(f"     进度文字: {text}")
                    R.check("进度条显示「抽帧 3/10」", text, "抽帧 3/10")
                    width = page.eval_on_selector(
                        "#scan-progress-bar", "e => e.style.width")
                    R.check("进度条宽度是 70%", width, "70%")

                    # ── G. 扫完的提示里有帧集数量 ──
                    R.section("G. 扫完的提示里有帧集数量")
                    done_job = dict(fake_job, status="DONE", progress=1.0,
                                    frame_done=10, frames_generated=1,
                                    frames_reused=9, added=4, updated=0,
                                    skipped=0, thumbs_generated=1)
                    page.route("**/api/jobs/999", lambda route: route.fulfill(
                        status=200, content_type="application/json",
                        body=json.dumps(done_job)))
                    page.wait_for_timeout(2500)
                    toast = page.query_selector("#toast")
                    txt = (toast.text_content() or "").strip() if toast else ""
                    print(f"     toast: {txt}")
                    R.check_true("提示里有新抽的帧集数", "抽帧 1" in txt, txt)
                    R.check_true("提示里有复用的帧集数", "帧集复用 9" in txt, txt)
                    R.check_true("控制台没有 JS 报错", not errors2, str(errors2))
                    R.check_true("没有失败请求", not failed2, str(failed2))
                    browser.close()
            else:
                R.skip("抽帧进度 UI", "没有 ffmpeg，造不出视频")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    return R.finish()


if __name__ == "__main__":
    if os.environ.get("MM_UI_INNER") == "1":
        sys.exit(inner_main())
    sys.exit(main())
