#!/usr/bin/env python3
"""阶段25：转写前空间 / 时间预估 的前端 UI 测试。

跑法：
    python3 -I tests/test_ui_asr_estimate.py

测什么：
  A. 点「开始转写」先弹预估框（要转写几个 / 数据库增长 / 临时音频 / 预计要跑多久 /
     剩余空间），**此时还没提交任务**
  B. 点「取消」→ 弹窗关了，没提交任务，按钮恢复可点
  C. 按 Esc 关掉 → 同样没提交
  D. 点「开始转写」→ 提交转写任务（只调一次 /api/asr）
  E. **没有「够不够」的判断**：不出现「够用 / 可能不够」，没有红字，不拦开始
  F. 预估接口报错 → 不拦转写（提示一声，照常提交）
  G. 没有要转写的 → 不弹框，照常提交（后端提示「所有视频都转写过了」）
  H. 同步后提醒条里的「开始转写」走同一个弹窗
  I. 页面没有 JS 报错

⚠️ 全程只碰文本和元数据表 —— 不读任何图片（见项目根 CLAUDE.md 第一节）。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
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
    TestServer, console_errors_filtered, find_playwright_python,
    playwright_available,
)

R = Report("阶段25 前端 UI：转写前的空间 / 时间预估")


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

    import mini_media_db as mm
    import transcript as tx

    tmp = Path(tempfile.mkdtemp(prefix="mmuiasrest_"))
    try:
        root = tmp / "电影特辑"
        root.mkdir(parents=True)
        (root / "a.mp4").write_bytes(b"AAA" * 200)
        (root / "b.mp4").write_bytes(b"BBB" * 200)
        (root / "c.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"C" * 200)
        data_dir = root / ".素材库"
        db = data_dir / "mini_media.db"
        cache = tmp / "cache"

        def mark_transcribed(rel: str) -> None:
            con = mm.connect(str(db))
            try:
                tx.ensure_transcript_schema(con)
                aid = int(con.execute("SELECT asset_id FROM assets WHERE path=?",
                                      (rel,)).fetchone()[0])
                sha = con.execute("SELECT sha256 FROM assets WHERE asset_id=?",
                                  (aid,)).fetchone()[0]
                tx.write_transcript(con, aid,
                                    [{"start_ms": 0, "end_ms": 1000, "text": "今天下雨了"}],
                                    sha256=sha)
                con.commit()
            finally:
                con.close()

        with TestServer(root, db, cache, data_dir=data_dir) as srv:
            _api(srv.base, "/api/scan", method="POST", body={"wait": True})

            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                page = browser.new_page()
                errors = console_errors_filtered(page)
                page.goto(srv.base, wait_until="domcontentloaded")
                page.wait_for_timeout(1500)

                # /api/asr 用 mock（测试环境没装 AI 环境），
                # /api/asr/estimate 走真的后端 —— 测的就是它。
                posted: list[str] = []

                def route_asr(route):
                    posted.append(route.request.url)
                    route.fulfill(
                        status=200, content_type="application/json",
                        body=json.dumps({"root": str(root), "job_id": 901,
                                         "status": "PENDING", "total": 2,
                                         "ai_env_ready": True}))

                page.route("**/api/asr", route_asr)
                page.route("**/api/jobs/901", lambda route: route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps({"job_id": 901, "kind": "asr", "status": "DONE",
                                     "phase": "asr", "progress": 1.0, "done": 2, "total": 2,
                                     "asr_total": 2, "asr_done": 2, "asr_transcribed": 2,
                                     "asr_no_speech": 0, "asr_skipped": 0, "asr_failed": 0,
                                     "asr_media_seconds": 120.0})))

                def open_dialog() -> None:
                    page.click("#btn-asr")
                    page.wait_for_selector("#project-modal:not(.hidden)", timeout=15000)

                # ══════════════ A. 先弹预估框 ══════════════
                R.section("A. 点「开始转写」→ 先弹预估框")
                open_dialog()
                R.check_true("标题是「开始转写前，先看一下空间」",
                             "开始转写前，先看一下空间" in page.inner_text("#pm-title"),
                             page.inner_text("#pm-title"))
                body = page.inner_text("#pm-body")
                for word in ("要转写", "2 个视频", "预计数据库增长", "转写时的临时音频",
                             "预计要跑", "数据目录所在磁盘剩余"):
                    R.check_true(f"弹窗里有「{word}」", word in body, body)
                R.check_true("说明了「只供参考，不会拦你」",
                             "不会拦你" in page.inner_text("#pm-desc"),
                             page.inner_text("#pm-desc"))
                R.check_true("有「取消」和「开始转写」两个按钮",
                             page.is_visible("#pm-actions button:has-text('取消')")
                             and page.is_visible("#pm-actions button:has-text('开始转写')"), "")
                R.check("此时还没提交转写任务", len(posted), 0)

                # ══════════════ E. 不判断够不够 ══════════════
                R.section("E. 不判断够不够、不红字、不拦")
                for bad in ("够用", "不够", "建议先清理"):
                    R.check_true(f"弹窗里没有「{bad}」", bad not in body, body)
                red = page.eval_on_selector_all(
                    "#pm-body *",
                    "els => els.filter(e => /(^|\\s)text-red-[0-9]+(\\s|$)/.test(e.className || '')).length")
                R.check("弹窗里没有红字元素", red, 0)

                # ══════════════ B. 取消 ══════════════
                R.section("B. 点「取消」→ 不提交")
                page.click("#pm-actions button:has-text('取消')")
                page.wait_for_selector("#project-modal", state="hidden", timeout=5000)
                page.wait_for_timeout(400)
                R.check("取消后没提交转写任务", len(posted), 0)
                R.check_true("「开始转写」按钮恢复可点", not page.is_disabled("#btn-asr"), "")
                R.check_true("按钮文字还是「开始转写」",
                             page.inner_text("#btn-asr").strip() == "开始转写",
                             page.inner_text("#btn-asr"))

                # ══════════════ C. Esc ══════════════
                R.section("C. 按 Esc 关掉 → 不提交")
                open_dialog()
                page.keyboard.press("Escape")
                page.wait_for_selector("#project-modal", state="hidden", timeout=5000)
                page.wait_for_timeout(400)
                R.check("Esc 之后没提交转写任务", len(posted), 0)

                # ══════════════ H. 提醒条里的按钮走同一个弹窗 ══════════════
                R.section("H. 同步后提醒条里的「开始转写」走同一个弹窗")
                # ⚠️ 不能 `page.evaluate("handlePendingAsr()")` —— 同步版 Playwright
                #    会等返回的 Promise 完成，而它要等用户点弹窗才完成 → 死等。
                #    包一层不返回 Promise 的箭头函数，让它在页面里自己跑。
                page.evaluate("() => { handlePendingAsr(); }")
                page.wait_for_selector("#project-modal:not(.hidden)", timeout=15000)
                R.check_true("也弹了同一个预估框",
                             "开始转写前，先看一下空间" in page.inner_text("#pm-title"),
                             page.inner_text("#pm-title"))
                page.click("#pm-actions button:has-text('取消')")
                page.wait_for_selector("#project-modal", state="hidden", timeout=5000)
                page.wait_for_timeout(400)
                R.check("取消后没提交转写任务", len(posted), 0)

                # ══════════════ D. 确认 → 提交 ══════════════
                R.section("D. 点「开始转写」→ 提交任务")
                open_dialog()
                page.click("#pm-actions button:has-text('开始转写')")
                page.wait_for_selector("#project-modal", state="hidden", timeout=5000)
                page.wait_for_function(
                    "() => !document.getElementById('btn-asr').disabled", timeout=20000)
                R.check("提交了 1 次转写任务", len(posted), 1)
                R.check_true("调的是 /api/asr", posted[0].endswith("/api/asr"), posted[0])
                page.wait_for_timeout(500)
                R.check_true("跑完后按钮恢复可点", not page.is_disabled("#btn-asr"), "")

                # ══════════════ F. 预估报错不拦转写 ══════════════
                R.section("F. 预估接口报错 → 不拦转写")
                page.route("**/api/asr/estimate", lambda route: route.fulfill(
                    status=500, content_type="application/json",
                    body=json.dumps({"detail": "炸了"})))
                page.click("#btn-asr")
                page.wait_for_function(
                    "() => !document.getElementById('btn-asr').disabled", timeout=20000)
                page.wait_for_timeout(500)
                R.check_true("没弹预估框", page.is_hidden("#project-modal"), "")
                R.check("照常提交了转写任务", len(posted), 2)
                page.unroute("**/api/asr/estimate")

                # ══════════════ G. 没有要转写的 → 不弹框 ══════════════
                R.section("G. 没有要转写的 → 不弹框")
                mark_transcribed("a.mp4")
                mark_transcribed("b.mp4")
                page.click("#btn-asr")
                page.wait_for_timeout(1500)
                R.check_true("不弹预估框", page.is_hidden("#project-modal"), "")
                R.check("照常提交（后端会说「都转写过了」）", len(posted), 3)

                # ══════════════ I. 控制台 ══════════════
                R.section("I. 页面控制台")
                real_errors = [e for e in errors if "Failed to load resource" not in e]
                R.check_true("没有 JS 报错", not real_errors, str(real_errors[:3]))
                browser.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return R.finish()


if __name__ == "__main__":
    sys.exit(inner_main() if os.environ.get("MM_UI_INNER") == "1" else main())
