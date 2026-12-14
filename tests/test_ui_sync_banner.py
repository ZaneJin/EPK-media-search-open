#!/usr/bin/env python3
"""阶段49：点「同步」「稍后」→ 那行提示条**立刻**在两个板块都隐藏。

跑法：
    python3 -I tests/test_ui_sync_banner.py

测什么：
  A. 提示条在**两个板块**（「搜台词」「看画面」）都能看见
     （它在共用区里，一个元素，两个板块共用）
  B. 点「稍后」→ 立刻收，两个板块都看不见
  C. 点「同步」→ **立刻**收（同步还在跑的时候就收了），两个板块都看不见
     ⚠️ 以前要等同步**跑完**才收 —— 352 个新素材要扫好几分钟，
        那行提示条就一直挂在顶上，用户点了「同步」看着像没反应。
  D. 点「同步」但用户**取消了**（移除确认框点「取消」）→
     提示条**回来**（什么都没发生，不能把「有变动」这件事吞掉）

⚠️ 全程只碰文本和元数据表 —— 不读任何图片（见项目根 CLAUDE.md 第一节）。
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

from _common import Report  # noqa: E402
from _ui_common import (  # noqa: E402
    TestServer, console_errors_filtered, failed_requests_filtered,
    find_playwright_python, playwright_available,
)

R = Report("阶段49 前端 UI：点「同步」「稍后」→ 提示条立刻在两个板块都隐藏")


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


def _api(base: str, path: str, *, method: str = "GET", body: dict | None = None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        f"{base}{path}", data=data, method=method,
        headers={"Content-Type": "application/json"} if data else {})
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.loads(r.read().decode("utf-8"))


def inner_main() -> int:
    from playwright.sync_api import sync_playwright

    tmp = Path(tempfile.mkdtemp(prefix="mmuisyncb_"))
    try:
        root = tmp / "电影特辑"
        (root / "4月21号").mkdir(parents=True)
        (root / "4月21号" / "a.mp4").write_bytes(b"AAA" * 200)
        (root / "c.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"C" * 200)
        data_dir = root / ".素材库"
        db = data_dir / "mini_media.db"
        cache = tmp / "cache"

        with TestServer(root, db, cache, data_dir=data_dir) as srv:
            _api(srv.base, "/api/scan", method="POST", body={"wait": True})

            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                page = browser.new_page()
                errors = console_errors_filtered(page)
                failed = failed_requests_filtered(page)

                # 让 /api/scan 慢一点 ——
                # 这样「同步还没跑完」这个状态抓得住，
                # 才能证明提示条是**点了就收**、不是「等跑完才收」。
                def route_scan(route):
                    time.sleep(3.0)
                    route.continue_()

                page.route("**/api/scan", route_scan)

                def visible_in(board: str) -> bool:
                    """切到某个板块，看提示条在不在。"""
                    page.click(f"#tab-{board}")
                    page.wait_for_timeout(300)
                    return page.is_visible("#sync-banner")

                # ══════════════ A. 两个板块都看得见 ══════════════
                R.section("A. 有变动时，两个板块都能看见这行提示")
                (root / "新来的.mp4").write_bytes(b"NEW" * 200)
                page.goto(srv.base, wait_until="domcontentloaded")
                page.wait_for_selector("#sync-banner:not(.hidden)", timeout=15000)
                R.check_true("搜台词：看得见", visible_in("dialogue"), "")
                R.check_true("看画面：看得见", visible_in("vision"), "")
                text = page.inner_text("#sync-banner-text")
                print(f"     提示条: {text}")
                R.check_true("说的是「新增 1 个」", "新增 1 个" in text, text)

                # ══════════════ B. 点「稍后」 ══════════════
                R.section("B. 点「稍后」→ 立刻收，两个板块都看不见")
                page.click("#tab-dialogue")
                page.wait_for_timeout(200)
                page.click("#btn-sync-later")
                page.wait_for_timeout(300)
                R.check_true("搜台词：收起了", not page.is_visible("#sync-banner"), "")
                page.click("#tab-vision")
                page.wait_for_timeout(300)
                R.check_true("看画面：也收起了", not page.is_visible("#sync-banner"), "")

                # ══════════════ C. 点「同步」→ 立刻收 ══════════════
                R.section("C. 点「同步」→ 立刻收（同步还在跑的时候就收了）")
                (root / "又来一个.mp4").write_bytes(b"NEW2" * 200)
                page.reload(wait_until="domcontentloaded")
                page.wait_for_selector("#sync-banner:not(.hidden)", timeout=15000)
                page.click("#btn-sync-now")
                # ⚠️ /api/scan 被 route 拖慢 3 秒 ——
                #    这 3 秒里同步**还没跑完**，提示条应该已经收起了。
                page.wait_for_timeout(400)
                R.check_true("搜台词：同步还在跑，提示条已经收起了",
                             not page.is_visible("#sync-banner"), "")
                page.click("#tab-vision")
                page.wait_for_timeout(300)
                R.check_true("看画面：也收起了", not page.is_visible("#sync-banner"), "")
                # 同步还在跑吗？（3 秒的延迟 → 肯定还在跑）
                running = page.is_visible("#scan-progress")
                print(f"     同步还在跑: {running}")
                R.check_true("确认同步确实还没跑完（说明不是等跑完才收的）",
                             running, "")

                # ══════════════ D. 取消了 → 提示条回来 ══════════════
                R.section("D. 点「同步」但取消了 → 提示条回来")
                # 等上面那次同步跑完（3 秒延迟 + 扫描）
                for _ in range(120):
                    if not page.is_visible("#scan-progress"):
                        break
                    page.wait_for_timeout(250)
                # 删一个文件 → 同步前会弹「要移除 N 个素材吗？」
                (root / "c.jpg").unlink()
                page.reload(wait_until="domcontentloaded")
                page.wait_for_selector("#sync-banner:not(.hidden)", timeout=15000)
                page.click("#btn-sync-now")
                page.wait_for_selector("#project-modal:not(.hidden)", timeout=10000)
                page.click("#pm-actions button:has-text('取消')")
                page.wait_for_timeout(500)
                R.check_true("弹窗关了", page.is_hidden("#project-modal"), "")
                R.check_true("搜台词：提示条回来了", page.is_visible("#sync-banner"), "")
                page.click("#tab-vision")
                page.wait_for_timeout(300)
                R.check_true("看画面：也回来了", page.is_visible("#sync-banner"), "")

                # ══════════════ E. 控制台 ══════════════
                R.section("E. 页面控制台")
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
