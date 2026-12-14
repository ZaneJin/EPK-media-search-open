#!/usr/bin/env python3
"""阶段48：提示条上的「不再提醒」—— 只藏提示，**不取消正在进行的进度条**。

用户 2026-12-10 报的坑（两条一起改）：
    1. 提示条上的「继续」按钮**删掉** ——
       进度行里本来就有「继续」，而且再点一次那个任务按钮也行
       （转写 / 扫描都是增量的，做过的那部分不会重做）。
    2. 「不再提醒」点下去**不能取消正在进行的进度条** ——
       以前它叫「放弃这次」，干的事是 POST /api/jobs/{id}/cancel
       + finishSharedJob()，把用户正在跑的进度条一起干掉了。

要的行为：
  A. 提示条上没有「继续」，也没有「放弃这次」——
     每一行**只有**一个「不再提醒」
  B. 点「不再提醒」：
     - **不调** /cancel（任务还是 PAUSED）
     - **不动** 正在进行的进度条（进度行还在、按钮还在）
     - 只是把那一行提示藏掉
  C. 「不再提醒」的标记持久化 —— 刷新后不再冒出来
  D. 任务本身**一点没动**（还是 PAUSED，还能接着跑）
  E. 控制台干净

⚠️ 全程只碰文本和元数据表 —— 不读任何图片（见项目根 CLAUDE.md 第一节）。
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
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

R = Report("阶段48 前端 UI：「不再提醒」只藏提示，不取消进度条")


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


def _insert_paused(db: Path, root: Path, kind: str = "scan") -> int:
    """插一条 PAUSED 记录（返回 job_id）。

    ⚠️ root 必须存**解析过符号链接的绝对路径**（后端比较用 realpath）。
    """
    con = sqlite3.connect(str(db), timeout=30)
    try:
        cur = con.execute(
            "INSERT INTO jobs(kind, status, root, scan_db, phase, "
            "total, done, scan_total, scan_done, thumb_total, thumb_done, "
            "added, skipped, hashed, started_at, finished_at) "
            "VALUES(?,'PAUSED',?,?,'scan',10,4,10,4,10,0,4,0,0,?,?)",
            (kind, str(Path(root).resolve()), str(db),
             time.strftime("%Y-%m-%d %H:%M:%S"),
             time.strftime("%Y-%m-%d %H:%M:%S")))
        con.commit()
        return int(cur.lastrowid)
    finally:
        con.close()


def _state(db: Path, job_id: int) -> tuple[str, int]:
    con = sqlite3.connect(str(db), timeout=30)
    try:
        row = con.execute("SELECT status, dismissed FROM jobs WHERE job_id=?",
                          (job_id,)).fetchone()
        return (row[0], int(row[1] or 0)) if row else ("GONE", -1)
    finally:
        con.close()


def inner_main() -> int:
    from playwright.sync_api import sync_playwright

    tmp = Path(tempfile.mkdtemp(prefix="mmuidismiss-"))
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

                # ══════════════ A. 提示条上只有一个「不再提醒」═══
                R.section("A. 提示条上只有「不再提醒」一个按钮")
                paused_id = _insert_paused(db, root)
                page.goto(srv.base, wait_until="domcontentloaded")
                page.wait_for_selector("#resume-banner:not(.hidden)",
                                       timeout=15000)
                R.check_true("提示条出来了", page.is_visible("#resume-banner"), "")
                R.check("没有「继续」按钮了",
                        len(page.query_selector_all(".btn-resume-paused")), 0)
                R.check("没有「放弃这次」按钮了",
                        len(page.query_selector_all(".btn-discard-paused")), 0)
                n = len(page.query_selector_all(".btn-dismiss-paused"))
                R.check("有一个「不再提醒」按钮", n, 1)
                R.check("按钮文案是「不再提醒」",
                        page.inner_text(".btn-dismiss-paused").strip(), "不再提醒")

                # ══════════════ B. 点「不再提醒」：不动任务 ══════════════
                R.section("B. 点「不再提醒」→ 任务不动")
                cancels: list[str] = []
                page.route("**/api/jobs/*/cancel", lambda route: (
                    cancels.append(route.request.url),
                    route.fulfill(status=200, content_type="application/json",
                                  body=json.dumps({"job_id": paused_id,
                                                   "status": "CANCELED",
                                                   "requested": False})))[1])
                page.click(".btn-dismiss-paused")
                page.wait_for_selector("#resume-banner", state="hidden",
                                       timeout=15000)
                R.check("**没有**发取消请求", len(cancels), 0)
                status, dismissed = _state(db, paused_id)
                R.check("任务还是 PAUSED（没被取消）", status, "PAUSED")
                R.check("「不再提醒」的标记打上了", dismissed, 1)
                R.check_true("提示条消失了", page.is_hidden("#resume-banner"), "")

                # ══════════════ C. 刷新后不再冒出来 ══════════════
                R.section("C. 刷新后不再提示")
                page.reload(wait_until="domcontentloaded")
                page.wait_for_timeout(2500)
                R.check_true("刷新后提示条没出现",
                             page.is_hidden("#resume-banner"), "")
                import urllib.request
                with urllib.request.urlopen(
                        f"{srv.base}/api/jobs/paused", timeout=10) as r:
                    body = json.loads(r.read().decode())
                R.check("后端也不列它了", body.get("count"), 0)
                # ⚠️ 任务**还在** —— 随时能接着跑
                status2, _ = _state(db, paused_id)
                R.check("任务还在（没被删掉）", status2, "PAUSED")

                # ══════════════ D. 正在进行的进度条不受影响 ══════════════
                # 关键场景：**同时**有一个转写任务在跑 + 一条暂停提示。
                # 点提示条上的「不再提醒」→ 进度条一根汗毛都不能动。
                R.section("D. 正在进行的进度条不受影响")

                ASR_JOB = 4242
                page.route("**/api/asr", lambda route: route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps({"root": str(root), "job_id": ASR_JOB,
                                     "status": "PENDING", "total": 3,
                                     "assets": 1, "ai_env_ready": True})))
                page.route("**/api/asr/estimate", lambda route: route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps({"total": 3, "duration_s": 30})))
                page.route(f"**/api/jobs/{ASR_JOB}", lambda route: route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps({"job_id": ASR_JOB, "kind": "asr",
                                     "status": "RUNNING", "phase": "asr",
                                     "progress": 0.5, "done": 1, "total": 3,
                                     "asr_done": 1, "asr_total": 3,
                                     "asr_transcribed": 1})))
                page.route(f"**/api/jobs/{ASR_JOB}/cancel", lambda route: (
                    cancels.append(route.request.url),
                    route.fulfill(status=200, content_type="application/json",
                                  body=json.dumps({"job_id": ASR_JOB,
                                                   "status": "CANCELED",
                                                   "requested": False})))[1])

                # 再插一条暂停的转写任务 → 提示条出来
                paused_asr = _insert_paused(db, root, kind="asr")
                page.reload(wait_until="domcontentloaded")
                page.wait_for_timeout(1500)

                # 点「开始转写」→ 进度行出来（正在跑）
                page.click("#btn-asr")
                page.wait_for_timeout(700)
                # 阶段25：先弹预估框 → 确认
                for sel in ("#pm-actions button:has-text('开始')",
                            "#pm-actions button:has-text('转写')",
                            "#pm-actions button:has-text('确定')"):
                    try:
                        page.click(sel, timeout=1500)
                        break
                    except Exception:                      # noqa: BLE001
                        continue
                page.wait_for_selector("#vt-block-asr:not([hidden])", timeout=15000)
                R.check_true("转写进度行出来了", page.is_visible("#vt-block-asr"), "")

                # 提示条上也有一条（刚才插的暂停转写任务）
                R.check_true("提示条也出来了", page.is_visible("#resume-banner"), "")

                # 点提示条上的「不再提醒」
                n_btn = len(page.query_selector_all(".btn-dismiss-paused"))
                R.check("提示条上有一个「不再提醒」", n_btn, 1)
                page.click(".btn-dismiss-paused")
                page.wait_for_timeout(1500)

                # ⚠️ **进度条必须还在**！
                R.check_true("**正在进行的进度条还在**",
                             page.is_visible("#vt-block-asr"), "")
                R.check_true("进度条上的「取消」按钮还在",
                             page.is_visible("#vt-cancel-asr"), "")
                R.check("**没有**发取消请求（连转写的都没有）",
                        len(cancels), 0)
                # 暂停的那条任务还是 PAUSED
                st, dm = _state(db, paused_asr)
                R.check("暂停的转写任务还是 PAUSED", st, "PAUSED")
                R.check("「不再提醒」的标记打上了", dm, 1)

                # ══════════════ E. 控制台 ══════════════
                R.section("E. 控制台")
                real_errors = [e for e in errors
                               if "Failed to load resource" not in e]
                R.check_true("没有 JS 报错", not real_errors, str(real_errors[:3]))
                R.check_true("没有失败请求", not failed, str(failed[:3]))
                browser.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return R.finish()


if __name__ == "__main__":
    if os.environ.get("MM_UI_INNER") == "1":
        sys.exit(inner_main())
    sys.exit(main())
