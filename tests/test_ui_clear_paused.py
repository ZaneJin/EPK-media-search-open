#!/usr/bin/env python3
"""阶段48 补：提示条上的「不再提醒」—— 只藏提示，**不取消任务**。

跑法：
    python3 -I tests/test_ui_clear_paused.py

测什么：
  A. 有多个暂停任务时，提示条说清楚「有 N 个」
  B. 每一行只有**一个**按钮：「不再提醒」（没有「继续」，没有「放弃这次」）
  C. 点「不再提醒」：
     - 任务**还是 PAUSED**（没被取消！以前这个按钮是 POST /cancel）
     - 「不再提醒」的标记（jobs.dismissed）打上了
     - 提示条少了一行 / 整条消失
  D. 刷新后不再冒出来（后端不再列它）
  E. 控制台没有报错

⚠️ **为什么单独一个文件**：
   阶段9 的 test_ui_pause.py 只插**一个**暂停任务。
   多个暂停任务（断电几次）的场景要单独测。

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

R = Report("阶段48 补 前端 UI：「不再提醒」只藏提示，不取消任务")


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


def _insert_paused(db: Path, root: Path, n: int) -> list[int]:
    """往 jobs 表插 n 个 PAUSED 记录。

    ⚠️ root 必须存**解析过符号链接的绝对路径**：
    后端比较根目录时用的是 realpath，
    存 /var/... 而配置里是 /private/var/... 就对不上了。
    """
    con = sqlite3.connect(str(db), timeout=30)
    try:
        ids = []
        for _ in range(n):
            cur = con.execute(
                "INSERT INTO jobs(kind, status, root, scan_db, phase, "
                "total, done, scan_total, scan_done, thumb_total, thumb_done, "
                "added, skipped, hashed, started_at, finished_at) "
                "VALUES('scan','PAUSED',?,?,'scan',100,50,100,50,100,0,50,0,0,?,?)",
                (str(Path(root).resolve()), str(db),
                 time.strftime("%Y-%m-%d %H:%M:%S"),
                 time.strftime("%Y-%m-%d %H:%M:%S")))
            ids.append(cur.lastrowid)
        con.commit()
        return ids
    finally:
        con.close()


def _state(db: Path, ids: list[int]) -> dict[int, tuple[str, int]]:
    """每个任务的 (status, dismissed)。"""
    con = sqlite3.connect(str(db), timeout=30)
    try:
        out = {}
        for jid in ids:
            row = con.execute(
                "SELECT status, dismissed FROM jobs WHERE job_id=?", (jid,)
            ).fetchone()
            out[jid] = (row[0], int(row[1] or 0)) if row else ("GONE", -1)
        return out
    finally:
        con.close()


def inner_main() -> int:
    from playwright.sync_api import sync_playwright

    tmp = Path(tempfile.mkdtemp(prefix="mmuiclear_"))
    try:
        root = tmp / "电影特辑"
        root.mkdir(parents=True)
        for i in range(3):
            (root / f"素材_{i}.jpg").write_bytes(
                b"\xff\xd8\xff\xe0" + bytes([i]) * 80)
        data_dir = root / ".素材库"
        db = data_dir / "mini_media.db"
        cache = tmp / "cache"

        with TestServer(root, db, cache, data_dir=data_dir) as srv:
            # 先扫一遍，把库和 jobs 表建出来
            import urllib.request
            req = urllib.request.Request(
                f"{srv.base}/api/scan", data=b"{}", method="POST",
                headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=60) as resp:
                first = json.loads(resp.read().decode())
            for _ in range(200):
                with urllib.request.urlopen(
                        f"{srv.base}/api/jobs/{first['job_id']}", timeout=10) as r:
                    if json.loads(r.read().decode()).get("status") == "DONE":
                        break
                time.sleep(0.2)

            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                page = browser.new_page()
                errors = console_errors_filtered(page)
                failed = failed_requests_filtered(page)

                # ── A/B. 多个暂停任务 ──
                R.section("A/B. 有多个暂停任务时的提示条")
                ids = _insert_paused(db, root, 3)
                page.goto(srv.base, wait_until="domcontentloaded")
                page.wait_for_selector("#resume-banner:not(.hidden)",
                                       timeout=15000)
                text = page.inner_text("#resume-banner-text")
                print(f"     提示条: {text}")
                R.check_true("提示条说了有几个（3 个）", "3 个" in text, text)
                rows_text = page.inner_text("#resume-banner-rows")
                R.check_true("每一行都说了停在百分之几", rows_text.count("%") == 3, rows_text)
                R.check_true("每一行都说了做过的不重做",
                             rows_text.count("不会重做") == 3, rows_text)

                n_btn = page.query_selector_all(".btn-dismiss-paused")
                print(f"     按钮: {[b.inner_text() for b in n_btn]}")
                R.check("三个任务三行、三个「不再提醒」", len(n_btn), 3)
                # ⚠️ 阶段48：只有「不再提醒」一个按钮了
                R.check("没有「继续」按钮了",
                        len(page.query_selector_all(".btn-resume-paused")), 0)
                R.check("没有「放弃这次」按钮了",
                        len(page.query_selector_all(".btn-discard-paused")), 0)

                # ── C. 点「不再提醒」：只藏提示，任务不动 ──
                R.section("C. 点「不再提醒」→ 只藏提示，任务不动")
                for _ in range(3):
                    page.click(".btn-dismiss-paused")
                    page.wait_for_timeout(700)
                page.wait_for_selector("#resume-banner", state="hidden",
                                       timeout=15000)
                st = _state(db, ids)
                print(f"     任务状态: {st}")
                # ⚠️ **关键**：任务**还是 PAUSED** —— 点「不再提醒」不是取消它。
                #    以前这个按钮调的是 POST /api/jobs/{id}/cancel，
                #    结果把用户**正在进行的那条进度条**也一起干掉了
                #    （用户 2026-12-10 明确要求不能这样）。
                R.check_true("三个任务都还是 PAUSED（一个都没被取消）",
                             all(v[0] == "PAUSED" for v in st.values()), str(st))
                R.check_true("三个都打上了「不再提醒」的标记",
                             all(v[1] == 1 for v in st.values()), str(st))
                R.check_true("提示条消失了", page.is_hidden("#resume-banner"), "")

                # ── D. 刷新后不再冒出来 ──
                R.section("D. 刷新后不再提示（后端不再列它）")
                page.reload(wait_until="domcontentloaded")
                page.wait_for_timeout(2500)
                R.check_true("刷新后提示条还是没出现",
                             page.is_hidden("#resume-banner"), "")
                import urllib.request
                with urllib.request.urlopen(
                        f"{srv.base}/api/jobs/paused", timeout=10) as r:
                    body = json.loads(r.read().decode())
                R.check("后端也不列它们了（dismissed 的过滤生效了）",
                        body.get("count"), 0)
                # ⚠️ 但任务**还在库里** —— 随时能接着跑。
                st2 = _state(db, ids)
                R.check_true("任务还在（没被删掉）",
                             all(v[0] == "PAUSED" for v in st2.values()), str(st2))

                # ── E. 只剩一个时 ──
                R.section("E. 只剩一个暂停任务时")
                ids2 = _insert_paused(db, root, 1)
                page.reload(wait_until="domcontentloaded")
                page.wait_for_selector("#resume-banner:not(.hidden)",
                                       timeout=15000)
                text = page.inner_text("#resume-banner-text")
                btn_text = page.inner_text(".btn-dismiss-paused")
                print(f"     提示条: {text}")
                print(f"     按钮: {btn_text}")
                R.check_true("提示条说的是 1 个任务", "1 个任务" in text, text)
                R.check("按钮文案是「不再提醒」", btn_text.strip(), "不再提醒")

                page.click(".btn-dismiss-paused")
                page.wait_for_selector("#resume-banner", state="hidden", timeout=15000)
                st3 = _state(db, ids2)
                R.check_true("那个任务还是 PAUSED（没被取消）",
                             all(v[0] == "PAUSED" for v in st3.values()), str(st3))

                # ── F. 控制台 ──
                R.section("F. 页面控制台")
                R.check_true("没有 JS 报错", not errors, str(errors))
                R.check_true("没有失败请求", not failed, str(failed))

                browser.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    return R.finish()


if __name__ == "__main__":
    if os.environ.get("MM_UI_INNER") == "1":
        sys.exit(inner_main())
    sys.exit(main())
