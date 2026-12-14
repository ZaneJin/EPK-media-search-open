#!/usr/bin/env python3
"""阶段45：同步失败之后的那个提示框 —— 每条错误行右边有「×」可以删。

跑法：
    python3 -I tests/test_ui_scan_errors.py

测什么：
  A. 面板头上**只有**下拉箭头（没有「×」—— 用户明确要求的）
  B. 每一条错误记录的**最右边**有一个「×」
  C. 点「×」→ 真的调了 DELETE /api/jobs/{id}/errors/{error_id}
     → 那一行从界面上消失 → 计数跟着减
  D. 最后一条删完 → 整个提示框收起来
  E. 控制台干净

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
    TestServer, console_errors_filtered, find_playwright_python, playwright_available,
)

R = Report("阶段45 前端 UI：失败文件提示框 · 逐条删除")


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

    tmp = Path(tempfile.mkdtemp(prefix="mmuiscanerr-"))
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
                deleted: list[str] = []

                JOB = 99
                page.route("**/api/scan", lambda route: route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps({"job_id": JOB, "status": "PENDING"})))
                # 任务直接失败 → 前端会去拉失败明细（提示框就是这么冒出来的）
                page.route(f"**/api/jobs/{JOB}", lambda route: route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps({"job_id": JOB, "kind": "scan",
                                     "status": "FAILED", "phase": "scan",
                                     "error": "读不了文件", "done": 1,
                                     "total": 3})))
                page.route(f"**/api/jobs/{JOB}/errors?*", lambda route: route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps({"job_id": JOB, "count": 2, "errors": [
                        {"error_id": 11, "path": "4月21号/a.mp4", "stage": "scan",
                         "reason": "权限不足", "created_at": "2026-12-10 10:00:00"},
                        {"error_id": 12, "path": "4月21号/b.mp4", "stage": "thumb",
                         "reason": "ffmpeg 失败", "created_at": "2026-12-10 10:00:01"},
                    ]})))

                def _delete(route):
                    deleted.append(route.request.url)
                    route.fulfill(status=200, content_type="application/json",
                                  body=json.dumps({"deleted": 11,
                                                   "job_id": JOB}))

                page.route(f"**/api/jobs/{JOB}/errors/*", _delete)

                page.goto(srv.base, wait_until="domcontentloaded")
                page.wait_for_timeout(900)

                # ══════════════ 触发一次失败的同步 ══════════════
                R.section("A. 同步失败 → 失败文件提示框冒出来")
                # 「搜台词」板块点「同步素材」**不弹框**（没有要移除的素材）
                # → 直接开扫 → 任务失败 → 失败文件提示框冒出来。
                page.click("#btn-rescan")
                page.wait_for_selector("#scan-errors:not(.hidden)", timeout=20000)
                R.check_true("提示框出来了", page.is_visible("#scan-errors"), "")

                # ══════════════ B. 头上只有下拉箭头 ══════════════
                R.section("B. 面板头上只有下拉箭头（没有「×」）")
                R.check_true("头上没有「×」按钮（用户要求的）",
                             page.query_selector("#scan-errors-close") is None, "")
                head_buttons = page.eval_on_selector_all(
                    "#scan-errors > div > button",
                    "els => els.map(e => e.id)")
                R.check("头上只有一个按钮（下拉箭头那个）", head_buttons,
                        ["scan-errors-toggle"])

                # ══════════════ C. 每行右边有「×」 ══════════════
                R.section("C. 每一条错误行最右边有「×」")
                # 列表默认是收着的（只有下拉箭头）→ 先展开
                R.check_true("列表默认收着",
                             page.is_hidden("#scan-errors-list"), "")
                page.click("#scan-errors-toggle")
                page.wait_for_timeout(500)
                R.check_true("点下拉箭头 → 列表展开了",
                             page.is_visible("#scan-errors-list"), "")
                rows = page.query_selector_all("#scan-errors-list li")
                R.check("有 2 条错误", len(rows), 2)
                for i, row in enumerate(rows):
                    btns = row.query_selector_all("button")
                    R.check(f"第 {i + 1} 条只有一个按钮（「×」）", len(btns), 1)
                    # 「最右边」= 它的 x 坐标是这一行里最大的
                    rightmost = page.evaluate(
                        """(row) => {
                            const kids = [...row.children].map(c => {
                                const r = c.getBoundingClientRect();
                                return {x: r.x, right: r.right,
                                        tag: c.tagName};
                            });
                            const btn = row.querySelector('button').getBoundingClientRect();
                            const maxRight = Math.max(...kids.map(k => k.right));
                            return {btnRight: btn.right, maxRight: maxRight};
                        }""", row)
                    R.check_true(f"第 {i + 1} 条的「×」在最右边",
                                 abs(rightmost["btnRight"]
                                     - rightmost["maxRight"]) <= 1,
                                 str(rightmost))
                    R.check_true(f"第 {i + 1} 条的「×」是删除按钮",
                                 btns and "dismissScanError" in (
                                     btns[0].get_attribute("onclick") or ""),
                                 btns[0].get_attribute("onclick") if btns else "")

                # ══════════════ D. 点「×」删掉那一条 ══════════════
                R.section("D. 点「×」→ 删掉这一条")
                first_btn = rows[0].query_selector("button")
                first_btn.click()
                page.wait_for_timeout(1200)
                R.check("发了一次 DELETE", len(deleted), 1)
                R.check_true("URL 里带的是这一条的 error_id 和 job_id",
                             deleted and "/errors/11" in deleted[0]
                             and f"/jobs/{JOB}/" in deleted[0],
                             str(deleted))
                R.check("界面上只剩 1 条",
                        len(page.query_selector_all("#scan-errors-list li")), 1)
                R.check_true("计数跟着减了",
                             "1 个文件处理失败" in (
                                 page.inner_text("#scan-errors-summary") or ""),
                             page.inner_text("#scan-errors-summary") or "")

                # ══════════════ E. 最后一条删完 → 框收起来 ══════════════
                R.section("E. 最后一条删完 → 提示框收起来")
                left = page.query_selector_all("#scan-errors-list li")
                R.check("还剩 1 条", len(left), 1)
                left[0].query_selector("button").click()
                page.wait_for_timeout(1200)
                R.check("一共删了两次", len(deleted), 2)
                R.check_true("提示框收起来了", page.is_hidden("#scan-errors"), "")

                # ══════════════ F. 控制台 ══════════════
                R.section("F. 控制台")
                R.check_true("没有 JS 报错", not errors, str(errors[:3]))
                browser.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return R.finish()


if __name__ == "__main__":
    if os.environ.get("MM_UI_INNER") == "1":
        sys.exit(inner_main())
    sys.exit(main())
