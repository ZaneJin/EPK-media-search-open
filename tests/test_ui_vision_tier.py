#!/usr/bin/env python3
"""阶段35：「看画面」界面优化（第二批）—— 前端 UI 测试。

跑法：
    python3 -I tests/test_ui_vision_tier.py

测什么：
  A. 「看画面」点「同步素材」→ 弹出抽帧档位选择框（稀疏 / 适中 / 密集）
  B. 选一个档位 → 真的存进 library.json → 同步请求带着新档位发出去
  B2. 阶段36：换了档位、同步完 → **自动**重跑「开始检测 / 算向量 / 识别人脸」
  C. 弹窗里点「取消」→ 不同步（不发 /api/scan）
  D. 「搜台词」点「同步素材」→ **不**弹档位框，直接同步
  E. 三个搜索模式的提示语（「搜文件名」「搜人物」「搜画面内容」）
  F. 档位标签的 tooltip（阶段36：按钮删了，说明跟着只读标签走）
  G. 控制台没有 JS 报错 / 失败请求

⚠️ 为什么要单独一个套件（而不是塞进 test_ui_frames.py）：
   test_ui_frames.py 测的是「抽帧档位按钮本身」（换档位、存 library.json）。
   这一阶段测的是「同步素材时会先问档位」——
   流程不一样（要拦住 /api/scan 看它有没有被调用）。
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

R = Report("阶段35 前端 UI：看画面 · 同步素材选档位")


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

    tmp = Path(tempfile.mkdtemp(prefix="mmuivisiontier_"))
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

                # 记录 /api/scan 有没有被调用 ——
                # ⚠️ 这是本套件的核心断言：「取消」时它必须**没**被调用。
                scan_calls: list[str] = []

                def fake_scan(route):
                    scan_calls.append(route.request.url)
                    return route.fulfill(
                        status=200, content_type="application/json",
                        body=json.dumps({"job_id": 777, "status": "PENDING",
                                         "reused": False}))

                page.route("**/api/scan", fake_scan)
                # ⚠️ job 状态可以切换 —— 因为同步一次之后 isScanning 会一直
                #    是 true（「同步素材」按钮被禁用），下一次就点不动了。
                #    所以每测完一轮就把 job 改成 DONE，等前端把按钮解禁。
                job_state = {"status": "RUNNING"}
                page.route("**/api/jobs/777", lambda route: route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps({"job_id": 777, "kind": "scan",
                                     "status": job_state["status"],
                                     "phase": "scan",
                                     "progress": 0.5, "total": 3, "done": 1,
                                     "scan_total": 3, "scan_done": 1,
                                     "thumb_total": 3, "thumb_done": 3,
                                     "frame_total": 3, "frame_done": 3})))
                page.route("**/api/sync/pending*", lambda route: route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps({"job_id": 777, "new_assets": 0,
                                     "invalidated": 0, "need_transcript": 0,
                                     "need_vision": 0, "need_vector": 0,
                                     "need_face": 0})))
                page.route("**/api/trash*", lambda route: route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps({"count": 0, "bytes": 0, "restorable": 0,
                                     "items": []})))

                # ⚠️ 阶段36：换了档位、同步完 → 前端会**自动**重跑
                #    「开始检测 / 算向量 / 识别人脸」三个任务。
                #    这里把三个任务都 mock 成「没活干」（total=0）——
                #    它们会立刻返回，不会真的去跑（测试环境没有 AI 环境）。
                #    计数用来断言「三个都自动重跑了」。
                task_calls = {"vision": 0, "vector": 0, "face": 0}

                def _mock_task(key):
                    def _f(route):
                        task_calls[key] += 1
                        route.fulfill(
                            status=200, content_type="application/json",
                            body=json.dumps({"total": 0, "reused": False,
                                             "job_id": 0}))
                    return _f

                page.route("**/api/vision", _mock_task("vision"))
                page.route("**/api/vector", _mock_task("vector"))
                page.route("**/api/face", _mock_task("face"))

                page.goto(srv.base, wait_until="domcontentloaded")
                page.wait_for_timeout(900)

                # ══════════════ A. 「看画面」点同步 → 弹档位框 ══════════════
                R.section("A. 「看画面」点「同步素材」→ 弹抽帧档位选择框")
                page.click("#tab-vision")
                page.wait_for_timeout(1000)

                scan_calls.clear()
                page.click("#btn-rescan")
                page.wait_for_timeout(900)

                R.check_true("弹窗打开了", page.is_visible("#project-modal"), "")
                title = (page.inner_text("#pm-title") or "").strip()
                R.check_true("标题写着「同步素材 · 抽帧档位」",
                             "抽帧档位" in title and "同步素材" in title, title)

                labels = page.eval_on_selector_all(
                    "#pm-body button[data-tier]",
                    "els => els.map(e => e.querySelector('span').textContent.trim())")
                R.check("三个选项依次是「稀疏」「适中」「密集」",
                        labels, ["稀疏", "适中", "密集"])

                # ⚠️ 关键：弹窗阶段**不能**已经发同步请求 ——
                #    档位还没选就同步 = 用的旧档位，白抽一遍。
                R.check("还没选档位 → 同步请求还没发出去",
                        len(scan_calls), 0)

                # ══════════════ B. 选档位 → 存进 library.json → 同步 ══════════════
                R.section("B. 选「适中」→ 存档位 → 同步才发出去")
                page.click("#pm-body button[data-tier='fine']")
                page.wait_for_timeout(500)
                R.check("点档位后**还没**发同步请求（要先点「同步素材」）",
                        len(scan_calls), 0)
                R.check("点档位也**还没**存进 library.json（要等确认）",
                        read_tier(data_dir), "")

                page.click("#pm-actions button:has-text('同步素材')")
                page.wait_for_timeout(1200)
                R.check("点了「同步素材」→ 发出同步请求",
                        len(scan_calls), 1)
                R.check("档位真的存进 library.json 了",
                        read_tier(data_dir), "fine")
                # ⚠️ 阶段39：工具行上的「抽帧档位 · 适中」标签**删掉了** ——
                #    换档位的入口在「同步素材」弹窗里，那边能看到当前档位。
                R.check_true("工具行上没有档位标签了",
                             page.query_selector("#frame-tier-label") is None, "")
                R.check_true("工具行里也没有「抽帧档位」这几个字",
                             "抽帧档位" not in
                             (page.inner_text("#toolbar-vision") or ""),
                             page.inner_text("#toolbar-vision") or "")
                # 让这一轮同步「结束」—— 否则 isScanning 一直是 true，
                # 下一轮点「同步素材」会被禁用。
                job_state["status"] = "DONE"
                page.wait_for_timeout(2500)

                # ══════════════ B2. 阶段36：换完档位自动重跑三个任务 ══════════════
                R.section("B2. 换了档位 → 同步完自动重跑三个任务")
                R.check("「开始检测」自动重跑了", task_calls["vision"], 1)
                R.check("「算向量」自动重跑了", task_calls["vector"], 1)
                R.check("「识别人脸」自动重跑了", task_calls["face"], 1)

                # ══════════════ C. 取消 → 不同步 ══════════════
                R.section("C. 弹窗里点「取消」→ 不同步")
                scan_calls.clear()
                page.click("#btn-rescan")
                page.wait_for_timeout(800)
                R.check_true("档位框又弹出来了", page.is_visible("#project-modal"), "")
                page.click("#pm-actions button:has-text('取消')")
                page.wait_for_timeout(900)
                R.check_true("弹窗关掉了", not page.is_visible("#project-modal"), "")
                R.check("取消了 → 没发同步请求", len(scan_calls), 0)

                # ══════════════ D. 「搜台词」点同步 → 不弹档位框 ══════════════
                R.section("D. 「搜台词」点「同步素材」→ 不弹档位框，直接同步")
                page.click("#tab-dialogue")
                page.wait_for_timeout(800)
                scan_calls.clear()
                page.click("#btn-rescan")
                page.wait_for_timeout(1200)
                R.check_true("没有弹档位框（搜台词跟档位没关系）",
                             not page.is_visible("#project-modal"), "")
                R.check("同步请求发出去了", len(scan_calls), 1)
                job_state["status"] = "DONE"
                page.wait_for_timeout(2500)

                # ══════════════ E. 三个搜索模式的提示语 ══════════════
                R.section("E. 三个搜索模式的提示语")
                page.click("#tab-vision")
                page.wait_for_timeout(1000)

                hint = (page.inner_text("#vision-mode-hint") or "").strip()
                R.check_true("「搜文件名」说「只搜已检测过的素材」",
                             "只搜已检测过的素材" in hint, hint)
                # ⚠️ 阶段38：按钮改名「检测空镜」，提示里跟着改。
                R.check_true("「搜文件名」提示里点了「检测空镜」",
                             "检测空镜" in hint, hint)

                page.click("#vmode-scene")
                page.wait_for_timeout(700)
                hint2 = (page.inner_text("#vision-mode-hint") or "").strip()
                R.check_true("「搜画面内容」说「先点『算向量』」",
                             "算向量" in hint2, hint2)
                R.check_true("「搜画面内容」还说了加载模型要 26 秒",
                             "26" in hint2, hint2)

                page.click("#vmode-person")
                page.wait_for_timeout(900)
                hint3 = (page.inner_text("#vision-mode-hint") or "").strip()
                R.check_true("「搜人物」说「先点『识别人脸』」",
                             "识别人脸" in hint3, hint3)

                # ══════════════ F. 档位说明（阶段39：工具行标签删了，说明留在弹窗里） ══════════════
                R.section("F. 档位说明（工具行上没标签了，说明在「同步素材」弹窗里）")
                # ⚠️ 阶段36：「抽帧档位」**按钮**删掉了 ——
                #    换档位的入口统一在「同步素材」弹窗里。
                # ⚠️ 阶段39：工具行上那个**只读标签**也删掉了
                #    （用户：「抽帧档位 · 适中 这个提示词在每一页都不需要了」）。
                #    说明文字跟着搬进「同步素材」弹窗里。
                R.check_true("「抽帧档位」按钮已经删掉了",
                             page.query_selector("#btn-frame-tier") is None, "")
                R.check_true("工具行上的档位标签也删掉了",
                             page.query_selector("#vision-tier-label-wrap") is None
                             and page.query_selector("#frame-tier-label") is None, "")
                page.click("#btn-rescan")
                page.wait_for_timeout(800)
                mbody = (page.inner_text("#pm-body") or "")
                R.check_true("「同步素材」弹窗里说了要重跑三个任务",
                             "重跑" in mbody and "检测空镜" in mbody
                             and "算向量" in mbody and "识别人脸" in mbody, mbody)
                page.click("#pm-actions button:has-text('取消')")
                page.wait_for_timeout(600)

                # ══════════════ G. 控制台 ══════════════
                R.section("G. 控制台")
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
