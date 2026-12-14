#!/usr/bin/env python3
"""阶段9：暂停 / 断点续跑 的前端 UI 测试。

跑法：
    python3 -I tests/test_ui_pause.py

测什么：
  A. 扫描中：进度条旁边出现「暂停」「取消」两个按钮
  B. 扫描结束后：这两个按钮收起来
  C. 有暂停任务时：页面顶部出现「上次扫描停在 XX%，可以接着跑」的提示条
  D. 点「继续扫描」：真的发出带 resume=true 的请求
  E. 点「放弃这次扫描」：任务变成 CANCELED，提示条消失

⚠️ 怎么让「扫描中」这个状态抓得住：
   素材只有两个文件，扫完只要几毫秒，按钮一露面就收起来了。
   所以用 Playwright 的 route() 把 /api/scan 的响应**延迟 1.5 秒** ——
   按钮在这段时间里一直可见，不用跟秒表赛跑。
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

R = Report("阶段9 前端 UI：暂停 / 断点续跑")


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


def _insert_paused_job(db: Path, root: Path, scan_db: Path) -> int:
    """直接往 jobs 表插一条 PAUSED 记录。

    为什么不用真的「跑一半再暂停」：
    素材太少，任务几毫秒就跑完了，抓不住中间态。
    直接插一条确定的 PAUSED 记录，前端要做的只是
    「拿到暂停任务 → 显示提示条」，跟任务是怎么来的无关。

    ⚠️ root 必须存**解析过符号链接的绝对路径**（跟真实任务一样）：
    真实任务存的是 resolve_dir() 之后的路径，
    后端比较根目录时用的也是 realpath。
    存未解析的路径（/var/... 而不是 /private/var/...）的话，
    列表能列出来、但「继续扫描」找不到 —— 测的就不是真实场景了。
    """
    con = sqlite3.connect(str(db), timeout=30)
    try:
        cur = con.execute(
            "INSERT INTO jobs(kind, status, root, scan_db, phase, "
            "total, done, scan_total, scan_done, thumb_total, thumb_done, "
            "added, skipped, hashed, started_at, finished_at) "
            "VALUES('scan','PAUSED',?,?,'scan',10,4,10,4,10,0,4,0,0,?,?)",
            (str(Path(root).resolve()), str(scan_db),
             time.strftime("%Y-%m-%d %H:%M:%S"),
             time.strftime("%Y-%m-%d %H:%M:%S")))
        con.commit()
        return cur.lastrowid
    finally:
        con.close()


def _job_status(db: Path, job_id: int) -> str:
    con = sqlite3.connect(str(db), timeout=30)
    try:
        row = con.execute("SELECT status FROM jobs WHERE job_id=?",
                          (job_id,)).fetchone()
        return row[0] if row else ""
    except sqlite3.Error:
        return ""
    finally:
        con.close()


def _job_dismissed(db: Path, job_id: int) -> int:
    """「不再提醒」的标记是不是打上了（阶段48）。"""
    con = sqlite3.connect(str(db), timeout=30)
    try:
        row = con.execute("SELECT dismissed FROM jobs WHERE job_id=?",
                          (job_id,)).fetchone()
        return int(row[0] or 0) if row else -1
    except sqlite3.Error:
        return -1
    finally:
        con.close()


def inner_main() -> int:
    from playwright.sync_api import sync_playwright

    tmp = Path(tempfile.mkdtemp(prefix="mmuipause_"))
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
            # 先扫一遍，把库和缩略图准备好（顺便让 jobs 表建出来）
            import urllib.request
            req = urllib.request.Request(
                f"{srv.base}/api/scan", data=b"{}", method="POST",
                headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=60) as resp:
                first = json.loads(resp.read().decode())
            job_id = first.get("job_id")
            # 等它跑完
            for _ in range(200):
                with urllib.request.urlopen(
                        f"{srv.base}/api/jobs/{job_id}", timeout=10) as resp:
                    if json.loads(resp.read().decode()).get("status") == "DONE":
                        break
                time.sleep(0.2)

            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                page = browser.new_page()
                errors = console_errors_filtered(page)
                failed = failed_requests_filtered(page)

                # 把 /api/scan 的响应延迟 1.5 秒 ——
                # 这样「扫描中」这个状态有 1.5 秒的窗口抓得住。
                state = {"delay": 1.5, "bodies": []}

                def route_scan(route):
                    try:
                        state["bodies"].append(route.request.post_data)
                    except Exception:
                        state["bodies"].append(None)
                    time.sleep(state["delay"])
                    route.continue_()

                page.route("**/api/scan", route_scan)

                page.goto(srv.base, wait_until="domcontentloaded")
                page.wait_for_timeout(600)

                # ── A. 扫描中显示暂停/取消 ──
                R.section("A. 扫描中显示「暂停」「取消」")
                R.check_true("一开始两个按钮都是藏着的",
                             page.is_hidden("#btn-pause-scan")
                             and page.is_hidden("#btn-cancel-scan"),
                             "按钮不该一开始就露出来")

                page.click("#btn-rescan")
                page.wait_for_selector("#btn-pause-scan:not(.hidden)",
                                       timeout=10000)
                R.check_true("扫描中「暂停」按钮露出来了", True)
                R.check_true("扫描中「取消」按钮露出来了",
                             not page.is_hidden("#btn-cancel-scan"), "")

                # ── B. 扫完收起来 ──
                R.section("B. 扫描结束后按钮收起来")
                page.wait_for_selector("#btn-pause-scan", state="hidden", timeout=60000)
                R.check_true("扫完后「暂停」按钮收起来了", True)
                R.check_true("扫完后「取消」按钮收起来了",
                             page.is_hidden("#btn-cancel-scan"), "")

                # ── C. 暂停任务提示条 ──
                R.section("C. 有暂停任务时的提示条")
                R.check_true("没有暂停任务时不显示提示条",
                             page.is_hidden("#resume-banner"), "")

                paused_id = _insert_paused_job(db, root, db)
                page.reload(wait_until="domcontentloaded")
                page.wait_for_selector("#resume-banner:not(.hidden)",
                                       timeout=15000)
                banner_text = page.inner_text("#resume-banner-rows")
                print(f"     提示条: {banner_text}")
                R.check_true("提示条说了停在百分之几", "%" in banner_text,
                             banner_text)
                R.check_true("提示条说了做过的不重做", "不会重做" in banner_text,
                             banner_text)

                # ── D. 提示条上的按钮（阶段48）──
                #
                # 用户要求删的：进度行里本来就有「继续」，
                # 而且真要接着跑，**再点一次那个任务按钮就行**
                # （转写 / 扫描都是增量的，做过的那部分不会重做）。
                R.section("D. 提示条上只有「不再提醒」（阶段48）")
                R.check_true("提示条上没有「继续」按钮",
                             page.query_selector(".btn-resume-paused") is None, "")
                R.check_true("提示条上没有「放弃这次」按钮了",
                             page.query_selector(".btn-discard-paused") is None, "")
                R.check_true("提示条上有「不再提醒」按钮",
                             page.query_selector(".btn-dismiss-paused") is not None, "")
                R.check("按钮文案是「不再提醒」",
                        page.inner_text(".btn-dismiss-paused").strip(), "不再提醒")

                # ⚠️ **回归**：后端的「继续」接口本身必须**找得到那个任务**
                #    （不能静默新建一个从头扫）。
                #    以前这里有个 bug：列表用的是 resolve_dir（解析符号链接），
                #    而 jobs.py 里的查找用的是 abspath（不解析）——
                #    macOS 上 /var → /private/var，两边对不上。
                #    结果就是：提示条显示「上次停在 20%」，
                #    点「重新扫描」却找不到那个任务，静默新建一个从头扫 ——
                #    用户以为在续跑，其实前面的活全白干了。
                #    ⚠️ 界面上没有「继续」按钮了，这个接口只剩
                #    「进度行上的继续」在用 —— 后端这条路径照样要对。
                import urllib.request
                req = urllib.request.Request(
                    f"{srv.base}/api/jobs/{paused_id}/resume", method="POST")
                try:
                    with urllib.request.urlopen(req, timeout=30) as r:
                        r.read()
                except Exception as exc:                      # noqa: BLE001
                    R.check_true("后端的「继续」接口能用", False, str(exc))
                R.check_true("那个暂停的任务真的被恢复了（不是新建一个）",
                             _job_status(db, paused_id) != "PAUSED",
                             _job_status(db, paused_id))

                # ── E. 点「不再提醒」：只藏提示，**不取消任务** ──
                R.section("E. 点「不再提醒」→ 只藏提示，任务不动（阶段48）")
                # ⚠️ 要**新插一个**暂停任务：
                #    上面 D 已经把 paused_id 恢复走了（它不再是 PAUSED）。
                #    以前这里能过，是因为「继续扫描」根本没恢复成 ——
                #    测试等于在测 bug 的行为，不是在测功能。
                paused_id = _insert_paused_job(db, root, db)
                page.reload(wait_until="domcontentloaded")
                page.wait_for_selector("#resume-banner:not(.hidden)",
                                       timeout=15000)
                page.click(".btn-dismiss-paused")
                page.wait_for_selector("#resume-banner", state="hidden", timeout=15000)
                # ⚠️ **任务还是 PAUSED** —— 点「不再提醒」不是取消它。
                #    以前这个按钮叫「放弃这次」，干的事是 POST /cancel，
                #    结果把用户**正在进行的那条进度条**也一起干掉了
                #    （用户 2026-12-10 明确要求不能这样）。
                R.check("任务还是 PAUSED（没被取消）",
                        _job_status(db, paused_id), "PAUSED")
                R.check("「不再提醒」的标记打上了",
                        _job_dismissed(db, paused_id), 1)
                R.check_true("提示条消失了", page.is_hidden("#resume-banner"), "")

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
