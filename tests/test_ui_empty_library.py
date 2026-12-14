#!/usr/bin/env python3
"""阶段44：库里一个素材都没有时，别再弹「所有视频都 X 过了」。

复现用户 2026-12-10 遇到的场景：

    点「清空目录」→ 索引库空了（素材文件都还在原地）
      → 点「开始转写」「检测空镜」「识别人脸」「算向量」
      → 以前四个都弹「所有视频都 X 过了」
      → 用户以为东西还在、只是搜不出来（其实连文件名的索引都没了）

测什么：
  A. 真实场景：清空目录 → 点四个按钮 → 都弹「库里还没有素材」
  B. 老服务没给 assets 字段 → 退回查 /api/config 的 total_assets
  C. 库里**有**素材但都做完了 → 照旧弹「所有视频都 X 过了」
  D. 库里有素材但**还没抽帧** → 弹「这些视频还没抽帧」
  E. 弹窗里的「现在扫描」→ 真的把素材扫回库里
  F. 控制台干净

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
    TestServer, console_errors_filtered, find_playwright_python, playwright_available,
)

R = Report("阶段44 前端 UI：空库时别弹「所有视频都 X 过了」")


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


def _api(base: str, path: str, *, method: str = "GET", body: dict | None = None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        f"{base}{path}", data=data, method=method,
        headers={"Content-Type": "application/json"} if data else {})
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.loads(r.read().decode("utf-8"))


def inner_main() -> int:
    from playwright.sync_api import sync_playwright

    tmp = Path(tempfile.mkdtemp(prefix="mmuitempty-"))
    try:
        root = tmp / "电影特辑"
        root.mkdir(parents=True)
        (root / "a.mp4").write_bytes(b"AAA" * 200)
        (root / "b.mp4").write_bytes(b"BBB" * 200)
        data_dir = root / ".素材库"
        db = data_dir / "mini_media.db"
        cache = tmp / "cache"

        with TestServer(root, db, cache, data_dir=data_dir) as srv:
            # 先扫一遍 → 库里有 2 个素材
            _api(srv.base, "/api/scan", method="POST", body={"wait": True})
            R.check("扫完之后库里有 2 个素材",
                    _api(srv.base, "/api/config")["total_assets"], 2)

            # ══════════════ 清空目录（用户的真实操作） ══════════════
            _api(srv.base, "/api/data-dir/clear", method="POST")
            R.check("清空之后库里有 0 个素材",
                    _api(srv.base, "/api/config")["total_assets"], 0)
            R.check_true("素材原文件还在", (root / "a.mp4").exists(), "")

            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                page = browser.new_page()
                errors = console_errors_filtered(page)
                page.goto(srv.base, wait_until="domcontentloaded")
                page.wait_for_timeout(1200)

                # 4 个提交接口都 mock 成「没有东西可做」。
                # assets 字段是新的后端才给的（阶段44）。
                mock: dict[str, dict] = {}

                def _mk(path: str, body: dict):
                    def _route(route):
                        route.fulfill(status=200, content_type="application/json",
                                      body=json.dumps(body, ensure_ascii=False))
                    page.route(path, _route)

                empty_body = {"job_id": 0, "status": "PENDING", "reused": False,
                              "total": 0, "assets": 0}
                for ep in ("/api/vision", "/api/vector", "/api/face", "/api/asr"):
                    _mk(f"**{ep}", dict(empty_body))
                # 转写之前还有一次预估
                _mk("**/api/asr/estimate", {"total": 0, "duration_s": 0})

                # ══════════════ A. 四个按钮 ══════════════
                R.section("A. 库里是空的 → 弹「库里还没有素材」")

                def _check_button(board: str, btn: str, label: str):
                    """点一个按钮 → 应该弹「库里还没有素材」的框。"""
                    page.click(f"#tab-{board}")
                    page.wait_for_timeout(500)
                    page.click(btn)
                    page.wait_for_selector("#project-modal:not(.hidden)", timeout=15000)
                    title = page.inner_text("#pm-title")
                    R.check_true(f"点「{label}」弹的是「库里还没有素材」",
                                 "库里还没有素材" in title, title)
                    body = page.inner_text("#pm-body")
                    R.check_true(f"「{label}」的框里说了「索引库是空的」",
                                 "索引库是空的" in body, body[:200])
                    R.check_true(f"「{label}」的框里说素材文件都还在",
                                 "都还在" in body, body[:200])
                    # 关掉
                    page.click("#pm-actions button:has-text('取消')")
                    page.wait_for_selector("#project-modal", state="hidden", timeout=8000)

                _check_button("dialogue", "#btn-asr", "开始转写")
                _check_button("vision", "#btn-vision-scan", "检测空镜")
                _check_button("vision", "#btn-vector-scan", "算向量")
                _check_button("vision", "#btn-face-scan", "识别人脸")

                # ══════════════ B. 老服务没有 assets 字段 ══════════════
                R.section("B. 后端没给 assets 字段 → 现查 /api/config")
                # 模拟老服务：返回里**没有** assets。
                no_assets = {"job_id": 0, "status": "PENDING", "reused": False,
                             "total": 0}
                _mk("**/api/vision", dict(no_assets))
                page.click("#tab-vision")
                page.wait_for_timeout(400)
                page.click("#btn-vision-scan")
                page.wait_for_selector("#project-modal:not(.hidden)", timeout=15000)
                R.check_true("照样弹「库里还没有素材」",
                             "库里还没有素材" in page.inner_text("#pm-title"),
                             page.inner_text("#pm-title"))
                page.click("#pm-actions button:has-text('取消')")
                page.wait_for_selector("#project-modal", state="hidden", timeout=8000)

                # ══════════════ C. 库里有素材、都做完了 ══════════════
                R.section("C. 库里**有**素材但都做完了 → 照旧那句话")
                done_body = {"job_id": 0, "status": "PENDING", "reused": False,
                             "total": 0, "assets": 2}
                _mk("**/api/vision", dict(done_body))
                page.click("#btn-vision-scan")
                page.wait_for_timeout(1200)
                R.check_true("没有弹「库里还没有素材」的框",
                             page.is_hidden("#project-modal"), "")
                toast = page.inner_text("#toast-message")
                R.check_true("还是那句「所有视频都检测过了」",
                             "所有视频都检测过了" in toast, toast)

                # ══════════════ D. 库里有素材，但还没抽帧 ══════════════
                R.section("D. 有素材但没帧集 → 说「还没抽帧」")
                no_frames = {"job_id": 0, "status": "PENDING", "reused": False,
                             "total": 0, "assets": 2, "frames": 0}
                _mk("**/api/vision", dict(no_frames))
                page.click("#btn-vision-scan")
                page.wait_for_timeout(1200)
                R.check_true("没有弹「库里还没有素材」的框",
                             page.is_hidden("#project-modal"), "")
                toast = page.inner_text("#toast-message")
                R.check_true("说的是「还没抽帧」", "还没抽帧" in toast, toast)

                # ══════════════ E. 「现在扫描」 ══════════════
                R.section("E. 弹窗里的「现在扫描」→ 真的扫回去")
                _mk("**/api/vision", dict(empty_body))
                page.click("#btn-vision-scan")
                page.wait_for_selector("#project-modal:not(.hidden)", timeout=15000)
                R.check_true("框里有「现在扫描」按钮",
                             page.is_visible("#pm-actions button:has-text('现在扫描')"),
                             "")
                page.click("#pm-actions button:has-text('现在扫描')")
                page.wait_for_selector("#project-modal", state="hidden", timeout=8000)
                # 真的扫了 → 库里又有素材了
                page.wait_for_timeout(2500)
                R.check("扫完之后库里有 2 个素材",
                        _api(srv.base, "/api/config")["total_assets"], 2)

                # ══════════════ F. 控制台 ══════════════
                R.section("F. 控制台")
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
