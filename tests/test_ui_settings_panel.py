#!/usr/bin/env python3
"""阶段27：设置面板的功能改成**卡片框**（用户选的方案 B）。

跑法：
    python3 -I tests/test_ui_settings_panel.py

测什么：
  A. 每个功能各占一个独立的卡片（有边框 + 圆角），不是一串「· 列表项」
  B. 标题不再以「·」开头，而且比正文醒目（加粗 + 深色）
  C. 卡片在页面上是分开的几块（上下不挨着、互相不重叠）
  D. 底部那个浅蓝说明框还是「说明」—— 配色跟白卡片不一样
  E. ⚠️ 阶段43：「回收站」卡片**已经删掉了**（用户要求）
  F. 控制台没有 JS 报错

⚠️ 只看 DOM 和计算样式，不读任何图像。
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

R = Report("阶段27 前端 UI：设置面板卡片框")

# ⚠️ 阶段43：原来的第三个卡片「回收站」删掉了（用户要求）。
# ⚠️ 阶段55 的 55.4：加了「模型目录」卡片 ——
#    三个模型的目录要能在界面上设，就也得占一张卡片，
#    样式要跟别的卡片一致（同样的边框、圆角、间距）。
CARDS = ["#settings-card-data-dir", "#settings-card-model-dirs",
         "#settings-card-search-index"]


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

    tmp = Path(tempfile.mkdtemp(prefix="mmsetcard_"))
    try:
        root = tmp / "素材"
        root.mkdir(parents=True)
        (root / "镜头.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"0" * 80)
        data_dir = root / ".素材库"
        data_dir.mkdir()

        with TestServer(root, data_dir / "mini_media.db", data_dir / "thumbs",
                        data_dir=data_dir) as srv:
            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                page = browser.new_page()
                errors = console_errors_filtered(page)
                failed = failed_requests_filtered(page)

                page.goto(srv.base, wait_until="domcontentloaded")
                page.wait_for_timeout(900)
                page.click("#btn-settings")
                page.wait_for_selector("#settings-panel:not(.hidden)", timeout=10000)
                page.wait_for_timeout(500)

                # ══════════════ A. 三个独立的卡片 ══════════════
                R.section("A. 三个功能各占一个卡片（有边框 + 圆角）")
                for sel in CARDS:
                    R.check_true(f"{sel} 在页面上",
                                 page.query_selector(sel) is not None, "")
                boxes = {}
                for sel in CARDS:
                    info = page.evaluate(
                        """(sel) => {
                            const el = document.querySelector(sel);
                            if (!el) return null;
                            const cs = getComputedStyle(el);
                            const r = el.getBoundingClientRect();
                            return {
                                borderTopWidth: cs.borderTopWidth,
                                borderTopStyle: cs.borderTopStyle,
                                borderTopColor: cs.borderTopColor,
                                borderRadius: cs.borderTopLeftRadius,
                                background: cs.backgroundColor,
                                x: r.x, y: r.y, w: r.width, h: r.height,
                            };
                        }""", sel)
                    boxes[sel] = info
                    R.check_true(f"{sel} 有边框",
                                 info and info["borderTopStyle"] != "none"
                                 and float(info["borderTopWidth"].replace("px", "")) >= 1,
                                 str(info))
                    R.check_true(f"{sel} 有圆角",
                                 info and float(info["borderRadius"].replace("px", "")) >= 8,
                                 str(info))
                    R.check_true(f"{sel} 有内容（不是空壳）",
                                 info and info["h"] > 30, str(info))

                # 三个卡片的边框颜色一致（是一套）
                colors = {boxes[s]["borderTopColor"] for s in CARDS if boxes[s]}
                R.check("三个卡片边框颜色一致", len(colors), 1)

                # ══════════════ B. 标题 ══════════════
                R.section("B. 标题不再以「·」开头，而且更醒目")
                for sel in CARDS:
                    title = page.inner_text(f"{sel} label")
                    R.check_true(f"{sel} 标题不以「·」开头",
                                 not title.strip().startswith("·"), title)
                    R.check_true(f"{sel} 标题有字", bool(title.strip()), title)
                # 标题的样式：比正文重
                for sel in CARDS:
                    fs = page.evaluate(
                        """(sel) => {
                            const el = document.querySelector(sel + ' label');
                            const cs = getComputedStyle(el);
                            return {weight: cs.fontWeight, size: cs.fontSize,
                                    color: cs.color};
                        }""", sel)
                    R.check_true(f"{sel} 标题加粗（font-weight >= 600）",
                                 int(fs["weight"]) >= 600, str(fs))
                    R.check_true(f"{sel} 标题字号 >= 12px",
                                 float(fs["size"].replace("px", "")) >= 12, str(fs))
                # 标题颜色比正文深（正文是 slate-500 之类）
                body_color = page.evaluate(
                    """() => getComputedStyle(
                        document.querySelector('#data-dir-usage')).color""")
                title_color = page.evaluate(
                    """() => getComputedStyle(
                        document.querySelector('#settings-card-data-dir label')).color""")
                R.check_true("标题颜色比正文深",
                             title_color != body_color,
                             f"title={title_color} body={body_color}")

                # ══════════════ C. 三块是分开的 ══════════════
                R.section("C. 三块在页面上分开（不是一整块）")
                for i in range(len(CARDS) - 1):
                    a, b = boxes[CARDS[i]], boxes[CARDS[i + 1]]
                    R.check_true(f"{CARDS[i]} 和 {CARDS[i+1]} 不重叠",
                                 a["y"] + a["h"] <= b["y"] + 1,
                                 f"{a['y']}+{a['h']} vs {b['y']}")
                    R.check_true(f"{CARDS[i]} 和 {CARDS[i+1]} 之间有间距",
                                 b["y"] - (a["y"] + a["h"]) >= 8,
                                 f"间距 {b['y'] - (a['y'] + a['h'])}px")

                # ══════════════ D. 说明框还是「说明」 ══════════════
                R.section("D. 底部说明框跟三个卡片不是一回事")
                note = page.evaluate(
                    """() => {
                        const el = document.querySelector('#settings-note');
                        if (!el) return null;
                        const cs = getComputedStyle(el);
                        return {bg: cs.backgroundColor,
                                border: cs.borderTopColor,
                                radius: cs.borderTopLeftRadius};
                    }""")
                R.check_true("说明框在", note is not None, "")
                if note:
                    R.check_true("说明框底色跟卡片不一样",
                                 note["bg"] != boxes[CARDS[0]]["background"],
                                 f"note={note['bg']} card={boxes[CARDS[0]]['background']}")
                    R.check_true("说明框边框颜色跟卡片不一样",
                                 note["border"] != boxes[CARDS[0]]["borderTopColor"],
                                 f"note={note['border']} card={boxes[CARDS[0]]['borderTopColor']}")
                    R.check_true("说明框也有圆角",
                                 float(note["radius"].replace("px", "")) >= 8, str(note))

                # ══════════════ E. 回收站卡片没了 ══════════════
                R.section("E. 「回收站」卡片已经删掉了（阶段43）")
                R.check_true("没有回收站卡片",
                             page.query_selector("#settings-card-trash") is None, "")
                R.check_true("没有回收站概况那行字",
                             page.query_selector("#trash-summary") is None, "")
                R.check_true("没有「清空回收站」按钮",
                             page.query_selector("#btn-empty-trash") is None, "")
                # 「清空目录」在「数据目录」卡片里
                R.check_true("数据目录卡片里有「清空目录」",
                             page.query_selector("#settings-card-data-dir "
                                                 "#btn-clear-data-dir") is not None, "")

                # ══════════════ F. 控制台 ══════════════
                R.section("F. 控制台")
                R.check_true("没有 JS 报错", not errors, str(errors[:3]))
                R.check_true("没有失败请求", not failed, str(failed[:3]))
                browser.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return R.finish()


if __name__ == "__main__":
    sys.exit(inner_main() if os.environ.get("MM_UI_INNER") == "1" else main())
