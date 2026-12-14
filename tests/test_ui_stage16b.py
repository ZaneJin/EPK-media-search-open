#!/usr/bin/env python3
"""阶段16 补：用户实测报的两个问题的回归测试。

跑法：
    python3 -I tests/test_ui_stage16b.py

测什么（对应《阶段16验收标准.md》的「阶段16 补」一节）：

  C. 取消按钮要真的收尾
     C1 暂停后点「取消」→ 进度条消失（状态栏不消失的 bug）
     C2 三个按钮（暂停 / 继续 / 取消）都消失
     C3 不弹「取消失败：任务已经结束了（CANCELED），不用取消」
     C4 弹的是中性的「已取消」
     C5 后端回 400「任务已经结束了」→ 也不当失败处理，界面照样收干净
     C6 收尾后「取消」按钮点不到（不会撞上第二次取消的报错）
  B. 板块隔离
     B1 搜台词板块看得见「语音转写」的进度条
     B2 切到看画面 → 搜台词的进度条**消失**（引起误解的那个 bug）
     B3 看画面自己的进度行不受影响
     B4 切回搜台词 → 进度条回来
     B5 「重新扫描」是**共用区**的动作 → 它的进度条两个板块都看得见
  H. 没有 JS 报错

⚠️ **不跑真模型** —— 转写/扫描都用假接口测。
   验证的是「界面收没收干净、显隐对不对」这些前端行为。
   假接口**照抄真后端的语义**（暂停中的任务点取消 → requested=false，
   任务已经是终态 → 400「任务已经结束了」）。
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
    TestServer, click_asr, console_errors_filtered, failed_requests_filtered,
    find_playwright_python, playwright_available,
)

R = Report("阶段16 补 前端 UI：取消收尾 + 板块隔离")

ASR_JOB = 77
SCAN_JOB = 88


def job_body(job_id: int, kind: str, status: str, root: Path) -> str:
    """假任务。字段照抄后端 JobProgress（前端只认这些）。"""
    if kind == "asr":
        return json.dumps({
            "job_id": job_id, "kind": "asr", "status": status, "phase": "asr",
            "done": 4, "total": 10, "progress": 0.4, "root": str(root),
            "asr_total": 10, "asr_done": 4, "asr_transcribed": 3,
            "asr_no_speech": 1, "asr_skipped": 0, "asr_failed": 0,
        })
    return json.dumps({
        "job_id": job_id, "kind": "scan", "status": status, "phase": "scan",
        "done": 5, "total": 10, "progress": 0.5, "root": str(root),
        "scan_total": 10, "scan_done": 5,
    })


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

    tmp = Path(tempfile.mkdtemp(prefix="mmstage16b-"))
    try:
        root = tmp / "素材"
        root.mkdir(parents=True)
        for name in ("CAM0001.MOV", "CAM0002.MOV"):
            (root / name).write_bytes(b"\x00" * 100)
        data_dir = root / ".素材库"
        data_dir.mkdir(parents=True, exist_ok=True)
        db = data_dir / "mini_media.db"

        with TestServer(root, db, tmp / "cache", data_dir=data_dir) as srv:
            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                page = browser.new_page(viewport={"width": 1440, "height": 1000})
                errors = console_errors_filtered(page)
                page.goto(srv.base, wait_until="domcontentloaded")
                page.wait_for_timeout(900)

                # ---------- 假接口 ----------
                # asr_state：转写任务的状态；cancel_mode 决定取消接口怎么回。
                asr_state = {"status": "PAUSED", "cancel_mode": "ok"}
                page.route("**/api/asr", lambda route: route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps({"root": str(root), "job_id": ASR_JOB,
                                     "status": "PENDING", "total": 10,
                                     "ai_env_ready": True})))
                page.route(f"**/api/jobs/{ASR_JOB}", lambda route: route.fulfill(
                    status=200, content_type="application/json",
                    body=job_body(ASR_JOB, "asr", asr_state["status"], root)))

                def cancel_route(route):
                    # ⚠️ 照抄真后端的语义：
                    #   暂停中的任务点取消 → 当场置 CANCELED，requested=false
                    #   已经是终态了      → 400「任务已经结束了（X），不用取消」
                    if asr_state["cancel_mode"] == "already":
                        route.fulfill(status=400, content_type="application/json",
                                      body=json.dumps(
                                          {"detail": "任务已经结束了（CANCELED），不用取消"}))
                        return
                    asr_state["status"] = "CANCELED"
                    route.fulfill(status=200, content_type="application/json",
                                  body=json.dumps({"job_id": ASR_JOB,
                                                   "status": "CANCELED",
                                                   "requested": False}))

                page.route(f"**/api/jobs/{ASR_JOB}/cancel", cancel_route)

                # 继续接口：偶尔模拟「这个任务已经不是暂停状态了」。
                resume_state = {"mode": "ok"}

                def resume_route(route):
                    if resume_state["mode"] == "already":
                        route.fulfill(status=400, content_type="application/json",
                                      body=json.dumps(
                                          {"detail": "只有暂停的任务能继续（当前状态：CANCELED）"}))
                        return
                    route.fulfill(status=200, content_type="application/json",
                                  body=json.dumps({"job_id": ASR_JOB,
                                                   "status": "PENDING",
                                                   "requested": True}))

                page.route(f"**/api/jobs/{ASR_JOB}/resume", resume_route)

                scan_state = {"status": "RUNNING"}
                page.route("**/api/scan", lambda route: route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps({"root": str(root), "job_id": SCAN_JOB,
                                     "status": "PENDING", "resumed": False})))
                page.route(f"**/api/jobs/{SCAN_JOB}", lambda route: route.fulfill(
                    status=200, content_type="application/json",
                    body=job_body(SCAN_JOB, "scan", scan_state["status"], root)))

                def toast_text() -> str:
                    return " ".join((page.inner_text("#toast") or "").split())

                def visible(sel: str) -> bool:
                    el = page.query_selector(sel)
                    return el is not None and el.is_visible()

                # ══════════════ C 组：取消要真的收尾 ══════════════
                R.section("C. 取消按钮：状态栏要消失，不能报「已经结束了」")
                click_asr(page)          # 阶段25：会先弹预估框，顺手确认
                page.wait_for_timeout(2200)
                # ⚠️ 阶段37：转写有**自己的**进度条和按钮
                #    （#asr-progress / #btn-*-asr），不再跟扫描共用一条。
                R.check_true("C0 暂停中的任务：进度条可见",
                             visible("#vt-block-asr"), "")
                R.check_true("C0 暂停中的任务：「取消」可见",
                             visible("#vt-cancel-asr"), "")
                R.check_true("C0 暂停中的任务：「继续」可见",
                             visible("#vt-resume-asr"), "")

                page.click("#vt-cancel-asr")
                page.wait_for_timeout(1500)
                R.check_true("C1 点「取消」后进度条消失（状态栏不消失的 bug）",
                             not visible("#vt-block-asr"), "")
                R.check_true("C2 「暂停」按钮消失", not visible("#vt-pause-asr"), "")
                R.check_true("C2 「继续」按钮消失", not visible("#vt-resume-asr"), "")
                R.check_true("C2 「取消」按钮消失", not visible("#vt-cancel-asr"), "")
                R.check_true("C3 不弹「取消失败：任务已经结束了…」",
                             "取消失败" not in toast_text(), toast_text())
                R.check_true("C4 弹的是中性的「已取消」",
                             "已取消" in toast_text(), toast_text())
                R.check_true("C6 收尾后「取消」按钮点不到（不会再撞第二次取消）",
                             not visible("#vt-cancel-asr"), "")

                # ---- 后端说「已经结束了」（400）也不能当失败 ----
                R.section("C5. 后端回 400「任务已经结束了」")
                asr_state["status"] = "PAUSED"
                asr_state["cancel_mode"] = "already"
                click_asr(page)          # 阶段25：会先弹预估框，顺手确认
                page.wait_for_timeout(2200)
                page.click("#vt-cancel-asr")
                page.wait_for_timeout(1500)
                R.check_true("C5 界面照样收干净（进度条消失）",
                             not visible("#vt-block-asr"), "")
                R.check_true("C5 「继续」按钮也消失",
                             not visible("#vt-resume-asr"), "")
                R.check_true("C5 不甩「取消失败」",
                             "取消失败" not in toast_text(), toast_text())

                # ---- 「继续」按钮：任务已经没了也不能甩红色报错 ----
                R.section("C7. 「继续」：任务已经不是暂停状态了")
                asr_state["status"] = "PAUSED"
                asr_state["cancel_mode"] = "ok"
                resume_state["mode"] = "already"
                click_asr(page)          # 阶段25：会先弹预估框，顺手确认
                page.wait_for_timeout(2200)
                R.check_true("C7 「继续」按钮看得见", visible("#vt-resume-asr"), "")
                page.click("#vt-resume-asr")
                page.wait_for_timeout(1500)
                R.check_true("C7 不甩「继续失败」",
                             "继续失败" not in toast_text(), toast_text())
                R.check_true("C7 界面收干净（进度条消失）",
                             not visible("#vt-block-asr"), "")
                R.check_true("C7 「继续」按钮也消失",
                             not visible("#vt-resume-asr"), "")
                resume_state["mode"] = "ok"

                # ══════════════ B 组：板块隔离 ══════════════
                R.section("B. 「语音转写」的进度条不能跑到「看画面」去")
                asr_state["cancel_mode"] = "ok"
                asr_state["status"] = "RUNNING"
                click_asr(page)          # 阶段25：会先弹预估框，顺手确认
                page.wait_for_timeout(2200)
                R.check_true("B1 搜台词板块：进度条看得见",
                             visible("#vt-block-asr"), "")
                page.click("#tab-vision")
                page.wait_for_timeout(1800)
                R.check_true("B2 看画面板块：搜台词的进度条消失",
                             not visible("#vt-block-asr"),
                             page.inner_text("#vt-summary-asr")
                             if page.query_selector("#vt-block-asr") else "")
                R.check_true("B3 看画面自己的进度行还在（没任务时不显示，但元素在）",
                             page.query_selector("#toolbar-vision #vision-progress-rows")
                             is not None, "")
                page.click("#tab-dialogue")
                page.wait_for_timeout(1800)
                R.check_true("B4 切回搜台词：进度条回来",
                             visible("#vt-block-asr"), "")

                # ---- 共用区的动作不受影响 ----
                R.section("B5. 「重新扫描」是共用区动作，两个板块都看得见进度条")
                # 先让转写任务结束，别让两个进度条抢同一根条。
                asr_state["status"] = "CANCELED"
                page.wait_for_timeout(1800)
                page.click("#btn-rescan")
                page.wait_for_timeout(2000)
                R.check_true("B5 搜台词板块：扫描进度条看得见",
                             visible("#scan-progress"), "")
                page.click("#tab-vision")
                page.wait_for_timeout(1800)
                R.check_true("B5 看画面板块：扫描进度条**照样**看得见（共用区动作）",
                             visible("#scan-progress"), "")
                page.click("#tab-dialogue")
                page.wait_for_timeout(1200)

                # ══════════════ R 组：暂停任务的提示条 ══════════════
                R.section("R. 提示条：两个板块都看得见 + 每个任务一行带「继续」")
                # 造一个暂停的转写任务 → 提示条会出来
                page.route("**/api/jobs/paused", lambda route: route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps({"jobs": [{
                        "job_id": ASR_JOB, "kind": "asr", "status": "PAUSED",
                        "phase": "asr", "progress": 0.4, "done": 4, "total": 10,
                    }]})))
                page.reload(wait_until="domcontentloaded")
                page.wait_for_timeout(2200)
                R.check_true("R1 搜台词板块看得见提示条",
                             visible("#resume-banner"), "")
                # ⚠️ 阶段48：提示条上的「继续」按钮删掉了（用户要求）
                R.check_true("R2 提示条上没有「继续」按钮了",
                             page.query_selector(".btn-resume-paused") is None, "")
                R.check_true("R3 「不再提醒」按钮在",
                             visible(".btn-dismiss-paused")
                             and page.inner_text(".btn-dismiss-paused").strip() == "不再提醒", "")
                R.check_true("R3 没有「放弃这次」按钮了（阶段48）",
                             page.query_selector(".btn-discard-paused") is None, "")
                btext = " ".join((page.inner_text("#resume-banner-rows") or "").split())
                R.check_true("R3 行里写着「转写没跑完」「不会重做」",
                             "转写没跑完" in btext and "不会重做" in btext, btext)
                page.click("#tab-vision")
                page.wait_for_timeout(1800)
                # ⚠️ 阶段50：提示条改成**两个板块都显示**（用户要求）——
                #    以前这里是「看画面板块：提示条消失」。
                R.check_true("R4 看画面板块：提示条**也**看得见（阶段50）",
                             visible("#resume-banner"), "")
                R.check_true("R4b 两个板块看到的是同一条",
                             "转写没跑完" in " ".join(
                                 (page.inner_text("#resume-banner-rows") or "").split()),
                             page.inner_text("#resume-banner-rows"))
                page.click("#tab-dialogue")
                page.wait_for_timeout(1800)
                R.check_true("R5 切回搜台词：提示条回来",
                             visible("#resume-banner"), "")

                R.section("H. 没有 JS 报错")
                # ⚠️ C5 那段故意让后端回了 400，浏览器会记一条
                #    「Failed to load resource」—— 那是**故意**造出来的，
                #    不算前端的 bug。这里只看有没有真正的 JS 异常。
                real_errors = [e for e in errors if "Failed to load resource" not in e]
                R.check_true("控制台没有 JS 报错", not real_errors, str(real_errors))
                browser.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    return R.finish()


if __name__ == "__main__":
    if os.environ.get("MM_UI_INNER") == "1":
        sys.exit(inner_main())
    sys.exit(main())
