#!/usr/bin/env python3
"""阶段47：点「清空目录」时，正在跑的任务要先问清楚、然后自动取消。

用户 2026-12-10 报的坑：
    点「清空目录」→ 索引库连 jobs 表一起重建了 →
    但 worker 还在跑、前端还记着旧任务 id →
    再点那四个进度条的「取消」，后端报「job N not found」。

要的行为：
  A. 「清空目录」的确认框里用**红字**说明
     「现在有 N 个任务正在进行中（……）」+「结果不再保留」
  B. 用户点确定 → 那些任务**自动被取消**（真的调了 /api/jobs/{id}/cancel）
  C. 那些任务的进度条**消失**
  D. 任务已经不在库里的时候点「取消」→ 不再甩红色报错，安静收尾

⚠️ 全程只碰文本和元数据表 —— 不读任何图片（见项目根 CLAUDE.md 第一节）。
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
    TestServer, confirm_asr_dialog, console_errors_filtered, find_playwright_python,
    playwright_available,
)

R = Report("阶段47 前端 UI：清空目录 · 正在跑的任务")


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

    tmp = Path(tempfile.mkdtemp(prefix="mmuiclear-"))
    try:
        root = tmp / "花絮素材"
        root.mkdir(parents=True)
        (root / "a.mp4").write_bytes(b"AAA" * 200)
        data_dir = root / ".素材库"
        db = data_dir / "mini_media.db"
        cache = tmp / "cache"

        with TestServer(root, db, cache, data_dir=data_dir) as srv:
            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                page = browser.new_page()
                errors = console_errors_filtered(page)

                JOB = 55
                JOB2 = 56
                cancels: list[str] = []
                # 每个任务的状态：RUNNING →（取消之后）CANCELED
                job_state = {JOB: "RUNNING", JOB2: "RUNNING"}
                # 第二次点「开始转写」用 JOB2
                asr_calls = {"n": 0}

                page.route("**/api/asr/estimate", lambda route: route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps({"total": 3, "duration_s": 30})))

                def _asr(route):
                    asr_calls["n"] += 1
                    jid = JOB if asr_calls["n"] == 1 else JOB2
                    route.fulfill(
                        status=200, content_type="application/json",
                        body=json.dumps({"root": str(root), "job_id": jid,
                                         "status": "PENDING", "total": 3,
                                         "assets": 1, "ai_env_ready": True}))

                page.route("**/api/asr", _asr)

                def _job(jid):
                    def _f(route):
                        # ⚠️ 阶段47：任务不在了 → 后端返回 404
                        #    （清空目录之后就是这样）。
                        if job_state[jid] == "GONE":
                            route.fulfill(status=404,
                                          content_type="application/json",
                                          body=json.dumps(
                                              {"detail": f"job {jid} not found"}))
                            return
                        route.fulfill(
                            status=200, content_type="application/json",
                            body=json.dumps({"job_id": jid, "kind": "asr",
                                             "status": job_state[jid],
                                             "phase": "asr",
                                             "progress": 0.5, "done": 1,
                                             "total": 3, "asr_done": 1,
                                             "asr_total": 3,
                                             "asr_transcribed": 1}))
                    return _f

                page.route(f"**/api/jobs/{JOB}", _job(JOB))
                page.route(f"**/api/jobs/{JOB2}", _job(JOB2))

                def _cancel(route):
                    cancels.append(route.request.url)
                    jid = JOB if f"/jobs/{JOB}/" in route.request.url else JOB2
                    job_state[jid] = "CANCELED"
                    route.fulfill(status=200, content_type="application/json",
                                  body=json.dumps({"job_id": jid,
                                                   "status": "CANCELED",
                                                   "requested": False}))

                page.route(f"**/api/jobs/{JOB}/cancel", _cancel)
                page.route(f"**/api/jobs/{JOB2}/cancel", _cancel)

                page.goto(srv.base, wait_until="domcontentloaded")
                page.wait_for_timeout(1000)

                # ══════════════ 先让一个转写任务跑起来 ══════════════
                R.section("A. 先让「开始转写」跑起来")
                page.click("#btn-asr")
                page.wait_for_timeout(600)
                confirm_asr_dialog(page)
                page.wait_for_selector("#vt-block-asr:not([hidden])", timeout=15000)
                R.check_true("转写进度行出来了",
                             page.is_visible("#vt-block-asr"), "")

                # ══════════════ B. 清空目录：红字提醒 ══════════════
                R.section("B. 「清空目录」的确认框里有红字提醒")
                page.click("#btn-settings")
                page.wait_for_timeout(600)
                page.click("#btn-clear-data-dir")
                page.wait_for_selector("#project-modal:not(.hidden)", timeout=10000)
                body_txt = page.inner_text("#pm-body")
                R.check_true("说了有几个任务在进行",
                             "1 个任务正在进行中" in body_txt, body_txt)
                R.check_true("列出了是哪个任务",
                             "语音转写" in body_txt, body_txt)
                R.check_true("说了结果不再保留",
                             "不再保留" in body_txt, body_txt)
                R.check_true("红字（text-red-600）",
                             "text-red-600" in (
                                 page.get_attribute("#pm-body", "class") or "")
                             or page.query_selector("#pm-body .text-red-600")
                             is not None, "")
                # 没点确定之前，什么都还没发生
                R.check("还没发取消请求", len(cancels), 0)

                # ══════════════ C. 点确定 → 自动取消 + 进度条消失 ══════════════
                R.section("C. 点确定 → 任务自动取消、进度条消失")
                page.click("#pm-actions button:has-text('清空目录')")
                page.wait_for_timeout(2500)
                R.check("给运行中的任务发了取消请求", len(cancels), 1)
                R.check_true("取消的是那个转写任务",
                             cancels and f"/jobs/{JOB}/cancel" in cancels[0],
                             str(cancels))
                R.check_true("转写进度行不见了", page.is_hidden("#vt-block-asr"), "")
                R.check_true("转写那一行的容器也藏了",
                             page.is_hidden("#dialogue-progress-rows"), "")

                # ══════════════ D. 任务不在了 → 不甩红色报错 ══════════════
                R.section("D. 任务已经不在库里 → 点「取消」安静收尾")
                # 再跑一个任务，把它的取消接口改成 400「job 没了」
                # （模拟刚「清空目录」之后点取消）
                page.route(f"**/api/jobs/{JOB2}/cancel", lambda route: (
                    job_state.__setitem__("GONE" if False else JOB2, "GONE"),
                    route.fulfill(
                        status=400, content_type="application/json",
                        body=json.dumps({"detail": f"job {JOB2} not found"})),
                )[1])
                page.wait_for_timeout(1500)
                page.click("#btn-asr")
                page.wait_for_timeout(600)
                confirm_asr_dialog(page)
                page.wait_for_selector("#vt-block-asr:not([hidden])", timeout=15000)
                page.click("#vt-cancel-asr")
                page.wait_for_timeout(1500)
                R.check_true("没有红色报错（控制台干净）",
                             not [e for e in errors
                                  if "Failed to load resource" not in e],
                             str(errors[:3]))
                R.check_true("进度行收掉了（安静收尾）",
                             page.is_hidden("#vt-block-asr"), "")
                toast = page.inner_text("#toast-message") or ""
                R.check_true("提示里没有「失败」（不是报错）",
                             "失败" not in toast, toast)
                R.check_true("提示是中性的一句（不是报错）",
                             ("已经不在了" in toast or "已经结束了" in toast),
                             toast)

                # ══════════════ E. 控制台 ══════════════
                R.section("E. 控制台")
                real_errors = [e for e in errors if "Failed to load resource" not in e]
                R.check_true("没有 JS 报错", not real_errors, str(real_errors[:3]))
                browser.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return R.finish()


if __name__ == "__main__":
    if os.environ.get("MM_UI_INNER") == "1":
        sys.exit(inner_main())
    sys.exit(main())
