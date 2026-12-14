#!/usr/bin/env python3
"""阶段36：「看画面」三个任务各一条进度行 + 换档位自动重跑。

跑法：
    python3 -I tests/test_ui_vision_tasks.py

测什么：
  A. 三条进度行（检测 / 向量 / 人脸）都在，默认都藏着
  B. **同时**提交三个任务 → 三行同时显示，各自的进度条 / 统计文字独立
  C. 每一行的「暂停 / 继续 / 取消」只打**自己那个**任务
  D. 手动跑完人脸 → 照旧弹出「新增人物」（别被自动重跑的抑制逻辑误伤）
  E. 换档位 → 同步完**自动**重跑三个任务
  F. 自动重跑跑完人脸 → **不弹**「新增人物」，改成重新归类
  G. 控制台没有 JS 报错 / 失败请求

⚠️ 为什么单独一个套件：
   阶段35 测的是「同步时会先问档位」，
   阶段10/15b/19 测的是「单个任务的行为」。
   这一阶段测的是**三个任务同时在跑**时界面还正不正常 ——
   以前三个任务共用一条进度行和一个 panelJob 变量，
   同时跑的时候进度会互相覆盖、「暂停」也不知道该停谁。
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

R = Report("阶段36 前端 UI：看画面 · 三条进度行 + 换档位自动重跑")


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

    tmp = Path(tempfile.mkdtemp(prefix="mmuivisiontasks_"))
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

                # ---- 三个任务各自的状态 ----
                JOB = {"vision": 501, "vector": 502, "face": 503}
                st = {
                    "vision": {"status": "RUNNING", "progress": 0.3,
                               "vision_analyzed": 3, "vision_total": 10,
                               "vision_empty": 1, "vision_people": 2,
                               "done": 3, "total": 10},
                    "vector": {"status": "RUNNING", "progress": 0.4,
                               "vector_done": 4, "vector_total": 10,
                               "vector_encoded": 4, "done": 4, "total": 10},
                    "face": {"status": "RUNNING", "progress": 0.5,
                             "face_done": 5, "face_total": 10,
                             "face_faces": 7, "done": 5, "total": 10},
                }
                # 控制按钮打到了哪个任务：("vision", "pause") 这种
                ctrl_calls: list[tuple[str, str]] = []
                # 三个任务被提交的次数（自动重跑会再提交一轮）
                submits = {"vision": 0, "vector": 0, "face": 0}
                # 重新归类被调用了几次
                assign_calls: list[str] = []

                def _submit(kind):
                    def _f(route):
                        submits[kind] += 1
                        route.fulfill(
                            status=200, content_type="application/json",
                            body=json.dumps({"job_id": JOB[kind],
                                             "status": "PENDING", "total": 10,
                                             "reused": False, "root": str(root)}))
                    return _f

                for kind in ("vision", "vector", "face"):
                    page.route(f"**/api/{kind}", _submit(kind))

                def _job(kind):
                    def _f(route):
                        body = dict(st[kind])
                        body["job_id"] = JOB[kind]
                        body["kind"] = kind
                        route.fulfill(status=200,
                                      content_type="application/json",
                                      body=json.dumps(body, ensure_ascii=False))
                    return _f

                for kind in ("vision", "vector", "face"):
                    page.route(f"**/api/jobs/{JOB[kind]}", _job(kind))

                for kind in ("vision", "vector", "face"):
                    for act in ("pause", "resume", "cancel"):
                        page.route(
                            f"**/api/jobs/{JOB[kind]}/{act}",
                            (lambda k, a: lambda route: (
                                ctrl_calls.append((k, a)),
                                route.fulfill(
                                    status=200,
                                    content_type="application/json",
                                    body=json.dumps({"job_id": JOB[k],
                                                     "status": "PAUSED",
                                                     "requested": True})),
                            )[1])(kind, act))

                page.route("**/api/people-refs/assign", lambda route: (
                    assign_calls.append(route.request.url),
                    route.fulfill(status=200,
                                  content_type="application/json",
                                  body=json.dumps({"assigned": 3,
                                                   "stats": {"assigned": 3}})),
                )[1])

                page.goto(srv.base, wait_until="domcontentloaded")
                page.wait_for_timeout(900)
                page.click("#tab-vision")
                page.wait_for_timeout(1000)

                # ══════════════ A. 三条进度行 ══════════════
                R.section("A. 三条进度行（检测 / 向量 / 人脸）")
                blocks = page.eval_on_selector_all(
                    "#vision-progress-rows .vt-block",
                    "els => els.map(e => e.dataset.kind)")
                R.check("有三条进度行", blocks, ["vision", "vector", "face"])
                for kind in ("vision", "vector", "face"):
                    R.check_true(f"{kind} 那一行默认是藏着的",
                                 page.is_hidden(f"#vt-block-{kind}"), kind)
                    for cls in ("vt-btn-pause", "vt-btn-resume", "vt-btn-cancel"):
                        R.check_true(f"{kind} 那一行里有「{cls}」按钮",
                                     page.query_selector(
                                         f"#vt-block-{kind} .{cls}") is not None,
                                     f"{kind}/{cls}")

                # ══════════════ B. 同时提交三个任务 ══════════════
                R.section("B. 同时提交三个任务 → 三行同时显示")
                page.click("#btn-vision-scan")
                page.wait_for_timeout(400)
                page.click("#btn-vector-scan")
                page.wait_for_timeout(400)
                page.click("#btn-face-scan")
                page.wait_for_timeout(1800)

                R.check("三个任务都提交了", submits,
                        {"vision": 1, "vector": 1, "face": 1})
                for kind in ("vision", "vector", "face"):
                    R.check_true(f"{kind} 那一行显示出来了",
                                 page.is_visible(f"#vt-block-{kind}"), kind)

                # ⚠️ 核心断言：三行的**进度互不干扰**。
                #    （以前三个任务共用一条进度行 —— 进度会被最后一个覆盖。）
                vtext = " ".join((page.inner_text("#vt-summary-vision") or "").split())
                xtext = " ".join((page.inner_text("#vt-summary-vector") or "").split())
                ftext = " ".join((page.inner_text("#vt-summary-face") or "").split())
                print(f"     检测: {vtext}")
                print(f"     向量: {xtext}")
                print(f"     人脸: {ftext}")
                R.check_true("检测那行显示自己的进度（3 / 10）",
                             "3" in vtext and "10" in vtext, vtext)
                R.check_true("向量那行显示自己的进度（4 / 10）",
                             "4" in xtext and "10" in xtext, xtext)
                R.check_true("人脸那行显示自己的进度（5 / 10）",
                             "5" in ftext and "10" in ftext, ftext)
                R.check_true("检测那行没被向量的数字覆盖",
                             "已算" not in vtext, vtext)
                R.check_true("向量那行没被人脸的数字覆盖",
                             "已识别" not in xtext, xtext)

                # 三条进度条各自有宽度（不是同一根）
                widths = page.evaluate(
                    """() => ['vision','vector','face'].map(
                          k => document.getElementById('vt-bar-'+k).style.width)""")
                print(f"     进度条宽度: {widths}")
                R.check("三条进度条各有各的宽度",
                        len(set(widths)), 3)

                # ══════════════ C. 按钮各管各的 ══════════════
                R.section("C. 每一行的「暂停」只打自己那个任务")
                ctrl_calls.clear()
                page.click("#vt-pause-vector")
                page.wait_for_timeout(900)
                R.check("点向量那行的「暂停」只打了向量任务",
                        ctrl_calls, [("vector", "pause")])
                ctrl_calls.clear()
                page.click("#vt-cancel-face")
                page.wait_for_timeout(900)
                R.check("点人脸那行的「取消」只打了人脸任务",
                        ctrl_calls, [("face", "cancel")])

                # ══════════════ D. 手动跑完人脸 → 弹「新增人物」 ══════════════
                R.section("D. 手动跑完人脸 → 照旧弹「新增人物」")
                st["face"]["status"] = "DONE"
                st["face"]["progress"] = 1.0
                st["face"]["face_done"] = 10
                page.wait_for_selector("#new-person-modal:not(.hidden)",
                                       timeout=8000)
                R.check_true("「新增人物」窗口弹出来了",
                             page.is_visible("#new-person-modal"), "")
                res = (page.inner_text("#np-result") or "").strip()
                R.check_true("弹窗里写着「人脸识别完成」",
                             "人脸识别完成" in res, res)
                page.click("#btn-np-cancel")
                page.wait_for_timeout(500)

                # 把检测 / 向量这两个任务也收掉 ——
                # ⚠️ 不收掉的话它们还在轮询，
                #    下一段「自动重跑」时 handleVisionScan() 会因为
                #    「已经有一个在跑了」直接返回（不会提交新任务）。
                st["vision"]["status"] = "DONE"
                st["vision"]["progress"] = 1.0
                st["vector"]["status"] = "DONE"
                st["vector"]["progress"] = 1.0
                page.wait_for_timeout(2000)
                R.check_true("检测那行跑完后收起来了",
                             page.is_hidden("#vt-block-vision"), "")
                R.check_true("向量那行跑完后收起来了",
                             page.is_hidden("#vt-block-vector"), "")

                # ══════════════ E. 换档位 → 自动重跑三个任务 ══════════════
                R.section("E. 换档位 → 同步完自动重跑三个任务")
                # 同步任务：跑完就是 DONE
                page.route("**/api/sync/check", lambda route: route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps({"available": True, "removed": 0,
                                     "added": 0, "changed": 0})))
                page.route("**/api/scan", lambda route: route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps({"job_id": 601, "status": "PENDING",
                                     "reused": False})))
                page.route("**/api/jobs/601", lambda route: route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps({"job_id": 601, "kind": "scan",
                                     "status": "DONE", "phase": "scan",
                                     "progress": 1.0, "done": 3, "total": 3,
                                     "scan_total": 3, "scan_done": 3,
                                     "thumb_total": 3, "thumb_done": 3,
                                     "frame_total": 3, "frame_done": 3,
                                     "frames_generated": 3, "frames_reused": 0,
                                     "added": 0, "updated": 0, "skipped": 3})))
                page.route("**/api/sync/pending*", lambda route: route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps({"job_id": 601, "new_assets": 0,
                                     "invalidated": 0, "need_transcript": 0,
                                     "need_vision": 0, "need_vector": 0,
                                     "need_face": 0})))
                page.route("**/api/trash*", lambda route: route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps({"count": 0, "bytes": 0, "restorable": 0,
                                     "items": []})))

                submits.update({"vision": 0, "vector": 0, "face": 0})
                assign_calls.clear()
                # 三个任务重新跑起来：状态改成 RUNNING
                for kind in ("vision", "vector", "face"):
                    st[kind]["status"] = "RUNNING"

                page.click("#btn-rescan")
                page.wait_for_timeout(900)
                R.check_true("弹出了「同步素材 · 抽帧档位」",
                             page.is_visible("#project-modal"), "")
                page.click("#pm-body button[data-tier='dense']")
                page.wait_for_timeout(400)
                page.click("#pm-actions button:has-text('同步素材')")
                # 等同步跑完 + 三个任务提交完
                page.wait_for_timeout(4000)

                R.check("同步完自动重跑了「开始检测」", submits["vision"], 1)
                R.check("同步完自动重跑了「算向量」", submits["vector"], 1)
                R.check("同步完自动重跑了「识别人脸」", submits["face"], 1)

                # ══════════════ F. 自动重跑不弹「新增人物」 ══════════════
                R.section("F. 自动重跑跑完人脸 → 不弹「新增人物」，改重新归类")
                st["face"]["status"] = "DONE"
                st["face"]["progress"] = 1.0
                st["face"]["face_done"] = 10
                page.wait_for_timeout(3000)
                R.check_true("「新增人物」窗口**没有**弹出来",
                             not page.is_visible("#new-person-modal"), "")
                R.check("自动重跑完重新归类了一次",
                        len(assign_calls), 1)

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
