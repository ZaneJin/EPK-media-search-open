#!/usr/bin/env python3
"""阶段37：转写进度条只留在「搜台词」板块 + 转写跟别的任务互不干扰。

跑法：
    python3 -I tests/test_ui_asr_board.py

测什么：
  A. 「开始转写」的进度条**只**出现在「搜台词」板块
     （切到「看画面」消失，切回来还在，进度还在原处）
  B. 切换板块**不停**转写（轮询照旧，后台继续跑）
  C. 转写跑着的时候，看画面的「同步素材」照样能点
     （两条进度条各占各的位置，互不覆盖）
  D. 转写有自己的「暂停 / 继续 / 取消」按钮（只管转写）
  E. 扫描的进度条是共用区的（两个板块都看得见）
  F. 控制台没有 JS 报错 / 失败请求

⚠️ 为什么单独一个套件：
   阶段16 补测过「转写的进度条不能跑到看画面去」，
   但那时候转写和扫描**共用**一条进度条、一个 currentJobId ——
   所以「同时点下」是不可能的（谁先点谁占着，另一个点击被静默挡掉）。
   阶段37 把它们拆成两条泳道，这一阶段测的就是**同时跑**时的行为。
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

R = Report("阶段37 前端 UI：转写进度条只留在搜台词板块")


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

    tmp = Path(tempfile.mkdtemp(prefix="mmuiasrboard_"))
    try:
        root = tmp / "花絮素材"
        root.mkdir(parents=True)
        for i in range(3):
            (root / f"镜头_{i}.jpg").write_bytes(
                b"\xff\xd8\xff\xe0" + bytes([i]) * 80)
        data_dir = root / ".素材库"
        db = data_dir / "mini_media.db"
        cache = tmp / "cache"

        with TestServer(root, db, cache, data_dir=data_dir) as srv:
            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                page = browser.new_page()
                errors = console_errors_filtered(page)
                failed = failed_requests_filtered(page)

                ASR_JOB, SCAN_JOB = 901, 902
                polls = {"asr": 0, "scan": 0}

                def _asr_job(route):
                    polls["asr"] += 1
                    route.fulfill(status=200, content_type="application/json",
                                  body=json.dumps({
                                      "job_id": ASR_JOB, "kind": "asr",
                                      "status": "RUNNING", "phase": "asr",
                                      "progress": 0.4, "done": 4, "total": 10,
                                      "asr_total": 10, "asr_done": 4,
                                      "asr_transcribed": 3, "asr_no_speech": 1,
                                      "asr_skipped": 0, "asr_failed": 0,
                                      "asr_current": str(root / "a.mp4")},
                                                 ensure_ascii=False))

                def _scan_job(route):
                    polls["scan"] += 1
                    route.fulfill(status=200, content_type="application/json",
                                  body=json.dumps({
                                      "job_id": SCAN_JOB, "kind": "scan",
                                      "status": "RUNNING", "phase": "scan",
                                      "progress": 0.6, "done": 6, "total": 10,
                                      "scan_total": 10, "scan_done": 6,
                                      "thumb_total": 10, "thumb_done": 10,
                                      "frame_total": 10, "frame_done": 6}))

                page.route(f"**/api/jobs/{ASR_JOB}", _asr_job)
                page.route(f"**/api/jobs/{SCAN_JOB}", _scan_job)
                # 转写的空间预估：返回 0 → 不弹确认框（省一步）
                page.route("**/api/asr/estimate", lambda route: route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps({"total": 0})))
                page.route("**/api/asr", lambda route: route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps({"job_id": ASR_JOB, "total": 10,
                                     "status": "PENDING"})))
                page.route("**/api/scan", lambda route: route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps({"job_id": SCAN_JOB, "status": "PENDING"})))
                page.route("**/api/sync/check", lambda route: route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps({"available": True, "removed": 0})))
                page.route("**/api/sync/pending*", lambda route: route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps({"job_id": SCAN_JOB, "new_assets": 0,
                                     "invalidated": 0, "need_transcript": 0,
                                     "need_vision": 0, "need_vector": 0,
                                     "need_face": 0})))
                page.route("**/api/trash*", lambda route: route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps({"count": 0, "bytes": 0, "restorable": 0,
                                     "items": []})))

                page.goto(srv.base, wait_until="domcontentloaded")
                page.wait_for_timeout(900)

                # ══════════════ A. 转写进度条只在搜台词 ══════════════
                R.section("A. 「开始转写」的进度条只留在「搜台词」板块")
                page.click("#btn-asr")
                page.wait_for_timeout(2000)
                R.check_true("转写进度条出来了", page.is_visible("#vt-block-asr"), "")
                R.check_true("转写有**自己**的进度条（不跟扫描共用一条）",
                             page.query_selector("#vt-block-asr") is not None
                             and page.query_selector("#scan-progress") is not None, "")
                # ⚠️ 阶段45：转写进度行搬到「搜台词」工具行里了 ——
                #    在**搜索框下方**，而且跟「看画面」那三个任务同一套 .vt-* 样式。
                R.check_true("转写进度行在「搜台词」工具行里（搜索框下方）",
                             page.query_selector("#toolbar-dialogue #vt-block-asr")
                             is not None, "")
                R.check_true("转写进度行不在共用区（设置按钮那一块）里",
                             page.query_selector("#shared-tools #vt-block-asr") is None, "")
                vt_row = page.query_selector("#vt-block-asr .vt-row")
                R.check_true("转写那一行跟「看画面」那三个任务同一套 .vt-* 结构",
                             vt_row is not None
                             and vt_row.query_selector(".vt-bar-fill") is not None
                             and vt_row.query_selector(".vt-summary") is not None, "")
                R.check_true("扫描那条这时是藏着的（转写不占它）",
                             not page.is_visible("#scan-progress"), "")
                atext = " ".join((page.inner_text("#vt-summary-asr") or "").split())
                print(f"     转写进度: {atext}")
                R.check_true("转写进度文字写的是「语音转写」",
                             "语音转写" in atext, atext)

                page.click("#tab-vision")
                page.wait_for_timeout(1600)
                R.check_true("切到「看画面」：转写进度条不见了",
                             not page.is_visible("#vt-block-asr"), "")
                R.check_true("切到「看画面」：看画面自己的进度行还在（元素在）",
                             page.query_selector("#toolbar-vision #vision-progress-rows")
                             is not None, "")

                page.click("#tab-dialogue")
                page.wait_for_timeout(1600)
                R.check_true("切回「搜台词」：转写进度条回来了",
                             page.is_visible("#vt-block-asr"), "")
                atext2 = " ".join((page.inner_text("#vt-summary-asr") or "").split())
                R.check("切回来进度还在原处（没被重置）", atext2, atext)

                # ══════════════ B. 切界面不停转写 ══════════════
                R.section("B. 切换板块**不停**转写")
                n_before = polls["asr"]
                page.click("#tab-vision")
                page.wait_for_timeout(2000)
                page.click("#tab-dialogue")
                page.wait_for_timeout(2000)
                R.check_true("转写任务还在轮询（没被切板块打断）",
                             polls["asr"] > n_before,
                             f"{n_before} -> {polls['asr']}")

                # ══════════════ C. 同时跑：转写 + 看画面的同步 ══════════════
                R.section("C. 转写跑着的时候，看画面的「同步素材」照样能点")
                page.click("#tab-vision")
                page.wait_for_timeout(1000)
                page.click("#btn-rescan")
                page.wait_for_timeout(1200)
                R.check_true("弹出了「同步素材 · 抽帧档位」（没被转写挡住）",
                             page.is_visible("#project-modal"), "")
                page.click("#pm-body button[data-tier='dense']")
                page.wait_for_timeout(400)
                page.click("#pm-actions button:has-text('同步素材')")
                page.wait_for_timeout(2500)
                R.check_true("同步真的跑起来了（扫描进度条出来了）",
                             page.is_visible("#scan-progress"), "")
                stext = " ".join((page.inner_text("#scan-progress-text") or "").split())
                print(f"     扫描进度: {stext}")
                R.check_true("扫描进度写的是扫描自己的内容",
                             "扫描" in stext, stext)
                # 两条进度条各写各的，互不覆盖
                R.check_true("转写那条进度没被扫描覆盖",
                             "语音转写" in (page.inner_text("#vt-summary-asr") or ""),
                             page.inner_text("#vt-summary-asr") or "")

                page.click("#tab-dialogue")
                page.wait_for_timeout(1600)
                R.check_true("切回搜台词：两条进度条都在",
                             page.is_visible("#vt-block-asr")
                             and page.is_visible("#scan-progress"), "")

                # ══════════════ D. 转写有自己的控制按钮 ══════════════
                R.section("D. 转写有自己的「暂停 / 继续 / 取消」")
                R.check_true("转写那行有「暂停」", page.is_visible("#vt-pause-asr"), "")
                R.check_true("转写那行有「取消」", page.is_visible("#vt-cancel-asr"), "")
                R.check_true("扫描那行有「暂停」", page.is_visible("#btn-pause-scan"), "")
                R.check_true("扫描那行有「取消」", page.is_visible("#btn-cancel-scan"), "")

                # ══════════════ E. 扫描的进度条是共用区的 ══════════════
                R.section("E. 扫描的进度条两个板块都看得见")
                page.click("#tab-vision")
                page.wait_for_timeout(1600)
                R.check_true("看画面板块：扫描进度条照样看得见",
                             page.is_visible("#scan-progress"), "")
                R.check_true("看画面板块：转写进度条看不见",
                             not page.is_visible("#vt-block-asr"), "")

                # ══════════════ F. 控制台 ══════════════
                R.section("F. 控制台")
                R.check_true("没有 JS 报错", not errors, str(errors))
                R.check_true("没有失败请求", not failed, str(failed))
                browser.close()

        return R.finish()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    if os.environ.get("MM_UI_INNER"):
        sys.exit(inner_main())
    sys.exit(main())
