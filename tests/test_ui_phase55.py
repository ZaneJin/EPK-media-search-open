#!/usr/bin/env python3
"""阶段55 的 55.4 + 补充小修改：设置面板里的「模型目录」卡片（前端 UI）。

跑法：
    python3 -I tests/test_ui_phase55.py

测什么：
  A. 卡片存在，展开设置面板时自动加载
  B. **按板块显示**（补充小修改）：
     看画面 → YOLOE / InsightFace / SigLIP
     搜台词 → Whisper / Silero-VAD
     切板块时内容**立刻刷新**（设置面板不用收起重开）
  C. 每行有「选择…」和「清除」两个按钮
  D. 没设置时显示「默认」，且「清除」是禁用的
  E. 目录不存在时标出「目录不存在」
  F. 目录在但缺权重文件时标出「缺少权重文件」
  G. 设置过之后显示路径，「清除」变成可用
  H. 清除之后回到「默认」
  I. 控制台没有 JS 报错

⚠️ 只看 DOM，不读任何图像。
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
    TestServer, console_errors_filtered, failed_requests_filtered,
    find_playwright_python, playwright_available,
)

R = Report("阶段55 前端 UI：设置面板的模型目录卡片")

# 各板块该显示哪几个模型（顺序也对 —— 用户指定的顺序）
VISION_MODELS = ("YOLOE", "InsightFace", "SigLIP")
DIALOGUE_MODELS = ("Whisper", "Silero-VAD")


def api(base: str, path: str, method: str = "GET", body: dict | None = None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        f"{base}{path}", data=data, method=method,
        headers={"Content-Type": "application/json"} if data else {})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read().decode("utf-8"))


def main() -> int:
    py = find_playwright_python()
    if not playwright_available(py):
        R.skip("整个套件", f"{py} 里没有 playwright + pillow")
        return R.finish()
    return subprocess.run([py, "-I", __file__],
                          env={**os.environ, "MM_UI_INNER": "1"}).returncode


def inner_main() -> int:
    from playwright.sync_api import sync_playwright

    tmp = Path(tempfile.mkdtemp(prefix="mm-p55ui-"))
    try:
        root = tmp / "素材"
        root.mkdir(parents=True)
        (root / "镜头.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"0" * 80)
        data_dir = root / ".素材库"
        data_dir.mkdir()

        # ⚠️ 造一个「模型目录」—— 里面要有该有的关键文件，
        #    否则界面会标「缺少权重文件」（那也是要测的状态）。
        model_dir = tmp / "模型"
        model_dir.mkdir()
        (model_dir / "open_clip_config.json").write_text("{}", encoding="utf-8")

        with TestServer(root, data_dir / "mini_media.db", data_dir / "thumbs",
                        data_dir=data_dir,
                        # ⚠️ 三个模型目录的环境变量**必须清掉** ——
                        #    否则测试结果取决于开发者本机 export 了什么。
                        env_overrides={"MINIMEDIA_SIGLIP_DIR": None,
                                       "MINIMEDIA_YOLOE_DIR": None,
                                       "MINIMEDIA_FACE_DIR": None,
                                       "MINIMEDIA_ASR_MODEL": None,
                                       "MINIMEDIA_VAD_PATH": None}) as srv:
            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                page = browser.new_page()
                errors = console_errors_filtered(page)
                failed = failed_requests_filtered(page)

                page.goto(srv.base, wait_until="domcontentloaded")
                page.wait_for_timeout(900)
                page.click("#btn-settings")
                page.wait_for_selector("#settings-panel:not(.hidden)", timeout=10000)
                # 等模型目录那几行渲染出来
                page.wait_for_selector("#model-dirs-list > div", timeout=10000)
                page.wait_for_timeout(400)

                # ══════════════ A. 卡片 ══════════════
                R.section("A. 卡片存在，展开设置面板时自动加载")
                R.check_true("#settings-card-model-dirs 在页面上",
                             page.query_selector("#settings-card-model-dirs") is not None)

                # ══════════════ B. 按板块显示 ══════════════
                R.section("B. 模型目录按板块分开显示")
                # ⚠️ 页面**默认**在「搜台词」板块（currentBoard 初始值）。
                #    设置面板是共用区，但模型是分板块的：
                #      看画面：YOLOE / InsightFace / SigLIP
                #      搜台词：Whisper / Silero-VAD
                text = page.inner_text("#model-dirs-list")
                rows = page.query_selector_all("#model-dirs-list > div")
                R.check("搜台词板块显示 2 行（Whisper + Silero-VAD）", len(rows), 2)
                for name in DIALOGUE_MODELS:
                    R.check_true(f"搜台词里有 {name}", name in text, text[:200])
                for name in VISION_MODELS:
                    R.check_true(f"搜台词里**不该**有 {name}",
                                 name not in text, text[:200])
                R.check_true("标题标了是哪个板块的",
                             "搜台词" in page.inner_text("#model-dirs-scope"),
                             page.inner_text("#model-dirs-scope"))

                # 切到「看画面」→ 应该立刻换成那三个
                page.click("#tab-vision")
                page.wait_for_timeout(700)
                text = page.inner_text("#model-dirs-list")
                rows = page.query_selector_all("#model-dirs-list > div")
                R.check("切到看画面后显示 3 行", len(rows), 3)
                for name in VISION_MODELS:
                    R.check_true(f"看画面里有 {name}", name in text, text[:200])
                for name in DIALOGUE_MODELS:
                    R.check_true(f"看画面里**不该**有 {name}",
                                 name not in text, text[:200])
                R.check_true("标题标了是哪个板块的",
                             "看画面" in page.inner_text("#model-dirs-scope"),
                             page.inner_text("#model-dirs-scope"))

                # ⚠️ **顺序**也对（用户指定的：空镜 → 人脸 → 向量）
                order = [text.index(n) for n in VISION_MODELS]
                R.check("看画面的顺序是 空镜 → 人脸 → 向量",
                        order, sorted(order))

                # 切回「搜台词」→ 也要立刻换回来
                page.click("#tab-dialogue")
                page.wait_for_timeout(700)
                text = page.inner_text("#model-dirs-list")
                R.check_true("切回搜台词又变回 Whisper + Silero-VAD",
                             "Whisper" in text and "Silero-VAD" in text, text[:200])
                R.check_true("切回后 YOLOE 不见了",
                             "YOLOE" not in text, text[:200])

                # 回到看画面继续测下面的
                page.click("#tab-vision")
                page.wait_for_timeout(700)
                text = page.inner_text("#model-dirs-list")

                # ══════════════ C. 两个按钮 ══════════════
                R.section("C. 每行有「选择…」和「清除」")
                btns = page.query_selector_all("#model-dirs-list button")
                R.check("一共 6 个按钮（3 行 × 2）", len(btns), 6)
                btn_texts = [b.inner_text().strip() for b in btns]
                R.check("三个「选择…」", btn_texts.count("选择…"), 3)
                R.check("三个「清除」", btn_texts.count("清除"), 3)

                # ══════════════ D. 没设置时的样子 ══════════════
                R.section("D. 没设置时显示「默认」，「清除」是禁用的")
                R.check_true("显示「默认」", "默认" in text, text[:150])
                disabled = page.eval_on_selector_all(
                    "#model-dirs-list button",
                    "els => els.filter(e => e.textContent.includes('清除'))"
                    ".every(e => e.disabled)")
                R.check_true("「清除」都是禁用的", disabled)

                # ══════════════ E/F. 状态徽标 ══════════════
                R.section("E/F. 目录状态徽标")
                # ⚠️ 接口**拒绝**存一个不存在的目录（400）——
                #    防止用户存个错路径，以后到处找。
                #    所以「目录不存在」这个状态要这样造：
                #    先存一个**有效**的目录，再把它删掉
                #    （外接盘拔了、文件夹被改名 —— 都是真实场景）。
                gone_dir = tmp / "待会儿会被删掉"
                gone_dir.mkdir()
                api(srv.base, "/api/model-dirs", "POST",
                    {"model_siglip": str(gone_dir)})
                gone_dir.rmdir()
                page.wait_for_timeout(300)
                page.click("#btn-settings")      # 收起
                page.wait_for_timeout(200)
                page.click("#btn-settings")      # 再展开 → 重新拉
                page.wait_for_selector("#model-dirs-list > div", timeout=10000)
                page.wait_for_timeout(400)
                text = page.inner_text("#model-dirs-list")
                R.check_true("标出「目录不存在」", "目录不存在" in text, text[:200])

                # 顺带测一下：接口确实拒绝不存在的目录
                try:
                    api(srv.base, "/api/model-dirs", "POST",
                        {"model_yoloe": str(tmp / "从一开始就不存在")})
                    R.check_true("接口拒绝存不存在的目录", False, "居然成功了")
                except Exception as exc:
                    R.check_true("接口拒绝存不存在的目录",
                                 "400" in str(exc), str(exc)[:120])

                # 设一个存在但缺权重文件的目录 → 「缺少权重文件」
                empty_dir = tmp / "空模型目录"
                empty_dir.mkdir()
                api(srv.base, "/api/model-dirs", "POST",
                    {"model_siglip": str(empty_dir)})
                page.wait_for_timeout(300)
                page.click("#btn-settings")
                page.wait_for_timeout(200)
                page.click("#btn-settings")
                page.wait_for_selector("#model-dirs-list > div", timeout=10000)
                page.wait_for_timeout(400)
                text = page.inner_text("#model-dirs-list")
                R.check_true("标出「缺少权重文件」", "缺少权重文件" in text, text[:200])

                # ══════════════ G. 设置对了 ══════════════
                R.section("G. 设置对了 → 显示路径，「清除」变可用")
                api(srv.base, "/api/model-dirs", "POST",
                    {"model_siglip": str(model_dir)})
                page.wait_for_timeout(300)
                page.click("#btn-settings")
                page.wait_for_timeout(200)
                page.click("#btn-settings")
                page.wait_for_selector("#model-dirs-list > div", timeout=10000)
                page.wait_for_timeout(400)
                text = page.inner_text("#model-dirs-list")
                R.check_true("标出「就绪」", "就绪" in text, text[:200])
                R.check_true("显示路径", "模型" in text, text[:200])
                enabled = page.eval_on_selector_all(
                    "#model-dirs-list button",
                    "els => els.filter(e => e.textContent.includes('清除'))"
                    ".map(e => e.disabled)")
                R.check("三个「清除」里有一个可用（SigLIP 那个）",
                        sorted(enabled), [False, True, True])

                # ══════════════ H. 清除 ══════════════
                R.section("H. 清除 → 回到「默认」")
                api(srv.base, "/api/model-dirs", "POST", {"model_siglip": ""})
                page.wait_for_timeout(300)
                page.click("#btn-settings")
                page.wait_for_timeout(200)
                page.click("#btn-settings")
                page.wait_for_selector("#model-dirs-list > div", timeout=10000)
                page.wait_for_timeout(400)
                text = page.inner_text("#model-dirs-list")
                R.check_true("回到「默认」", "默认" in text, text[:200])

                # ══════════════ I. 没有 JS 报错 ══════════════
                R.section("I. 控制台没有 JS 报错")
                R.check("控制台没有报错", list(errors), [])
                R.check("没有失败的请求", list(failed), [])

                browser.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return R.finish()


if __name__ == "__main__":
    if os.environ.get("MM_UI_INNER"):
        sys.exit(inner_main())
    sys.exit(main())
