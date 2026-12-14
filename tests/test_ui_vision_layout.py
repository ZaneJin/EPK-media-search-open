#!/usr/bin/env python3
"""阶段38：「看画面」工具行重排 —— 三个任务按钮挪到搜索框右边。

跑法：
    python3 -I tests/test_ui_vision_layout.py

测什么：
  A. 四行排版：模式切换 / 搜索框+三个按钮 / 人物那行 / 档位行
  B. 三个任务按钮在**搜索框右边**、**同一行**、行高跟搜索框一样、
     顺序是「检测空镜 / 识别人脸 / 算向量」
  C. 三个模式（搜文件名 / 搜人物 / 搜画面内容）切换时按钮**都在**
  D. 「范围」下拉**只在搜文件名**有；「抽帧档位」三个模式都有
  E. 三处提示语
  F. 范围下拉里带数量（全部（N）/ 空镜（N）/ 人物（N））
  G. 「搜人物」那行没有「人物」两个字了（原来搜索框左边那个标签）
  H. 控制台没有 JS 报错 / 失败请求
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

R = Report("阶段38 前端 UI：看画面工具行重排")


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

    tmp = Path(tempfile.mkdtemp(prefix="mmuivisionlayout_"))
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
                page = browser.new_page(viewport={"width": 1440, "height": 900})
                errors = console_errors_filtered(page)
                failed = failed_requests_filtered(page)

                # 假数据：让范围下拉里有数字（不然全是 0 看不出效果）
                def fake_assets(route):
                    route.fulfill(status=200, content_type="application/json",
                                  body=json.dumps({
                                      "items": [],
                                      "total": 0,
                                      "health": {"analyzed": 12, "empty": 3,
                                                 "with_people": 9,
                                                 "total_videos": 12,
                                                 "detections": 40,
                                                 "remaining": 0, "percent": 1.0}}))
                page.route("**/api/empty-assets*", fake_assets)

                page.goto(srv.base, wait_until="domcontentloaded")
                page.wait_for_timeout(900)
                page.click("#tab-vision")
                page.wait_for_timeout(1200)

                # ══════════════ A. 四行排版 ══════════════
                R.section("A. 排版：模式切换 / 搜索框+三个按钮 / 人物那行")
                ys = page.evaluate("""() => {
                  const g = s => { const e = document.querySelector(s);
                                  if (!e) return null;
                                  const r = e.getBoundingClientRect();
                                  return {y: Math.round(r.y), h: Math.round(r.height),
                                          visible: e.offsetParent !== null}; };
                  return {mode: g('#vision-mode-switch'),
                          search: g('#vision-search-row'),
                          person: g('#person-picker'),
                          prow: g('#vision-person-row')};
                }""")
                print(f"     行位置: {ys}")
                R.check_true("第一行是模式切换", ys["mode"]["y"] < ys["search"]["y"], "")
                R.check_true("第二行是搜索框+按钮", ys["search"]["y"] > ys["mode"]["y"], "")
                R.check_true("搜文件名模式下人物那行是藏着的",
                             not ys["person"]["visible"], "")
                # ⚠️ 阶段39：档位行（#vision-tier-row）**删掉了** ——
                #    「抽帧档位 · 适中」这个提示词每一页都不需要了。
                R.check_true("档位行已经删掉了",
                             page.query_selector("#vision-tier-row") is None, "")
                R.check_true("工具行里没有「抽帧档位」这几个字",
                             "抽帧档位" not in
                             (page.inner_text("#toolbar-vision") or ""),
                             page.inner_text("#toolbar-vision") or "")

                # ══════════════ B. 三个按钮在搜索框右边、同一行 ══════════════
                R.section("B. 三个任务按钮：搜索框右边、同一行、同样行高")
                boxes = page.evaluate("""() => {
                  const g = s => { const e = document.querySelector(s);
                                  const r = e.getBoundingClientRect();
                                  return {x: r.x, y: Math.round(r.y),
                                          h: Math.round(r.height),
                                          text: (e.innerText || '').trim()}; };
                  return {input: g('#vision-search-input'),
                          scan: g('#btn-vision-scan'),
                          face: g('#btn-face-scan'),
                          vector: g('#btn-vector-scan')};
                }""")
                print(f"     {boxes}")
                R.check_true("三个按钮都在搜索框**右边**",
                             boxes["scan"]["x"] > boxes["input"]["x"], "")
                R.check_true("三个按钮**同一行**（y 一样）",
                             boxes["scan"]["y"] == boxes["face"]["y"]
                             == boxes["vector"]["y"], "")
                R.check_true("三个按钮行高跟搜索框一样",
                             boxes["scan"]["h"] == boxes["input"]["h"]
                             and boxes["face"]["h"] == boxes["input"]["h"]
                             and boxes["vector"]["h"] == boxes["input"]["h"], "")
                R.check_true("按钮顺序是「检测空镜 / 识别人脸 / 算向量」",
                             boxes["scan"]["x"] < boxes["face"]["x"]
                             < boxes["vector"]["x"], "")
                R.check("第一个按钮叫「检测空镜」",
                        boxes["scan"]["text"], "检测空镜")
                R.check("第二个按钮叫「识别人脸」",
                        boxes["face"]["text"], "识别人脸")
                R.check("第三个按钮叫「算向量」",
                        boxes["vector"]["text"], "算向量")
                # ⚠️ 不能换行（用户要求「保持美观」）
                R.check_true("三个按钮**没有**换行（都在搜索框那一行里）",
                             page.query_selector("#btn-vector-scan") is not None
                             and page.eval_on_selector(
                                 "#vision-search-row",
                                 "e => e.getBoundingClientRect().height < 60"), "")

                # ══════════════ C. 三个模式按钮都在 ══════════════
                R.section("C. 三个模式切换时按钮都在")
                for mode, label in (("file", "搜文件名"), ("person", "搜人物"),
                                    ("scene", "搜画面内容")):
                    page.click(f"#vmode-{mode}")
                    page.wait_for_timeout(900)
                    vis = page.evaluate("""() => ['scan','face','vector'].map(k => {
                        const e = document.getElementById('btn-' +
                            (k === 'scan' ? 'vision' : k) + '-scan');
                        return e.offsetParent !== null;
                    })""")
                    R.check(f"{label}：三个任务按钮都在", vis, [True, True, True])

                # ══════════════ D. 范围只在搜文件名 ══════════════
                R.section("D. 「范围」只在「搜文件名」；档位标签三个模式都没了")
                page.click("#vmode-file")
                page.wait_for_timeout(800)
                R.check_true("搜文件名：范围下拉看得见",
                             page.is_visible("#vision-range-wrap"), "")
                # ⚠️ 阶段39：「抽帧档位 · 适中」在**每一页**都不需要了。
                R.check_true("搜文件名：没有档位标签了",
                             page.query_selector("#vision-tier-label-wrap") is None
                             and page.query_selector("#frame-tier-label") is None, "")
                page.click("#vmode-person")
                page.wait_for_timeout(800)
                R.check_true("搜人物：范围下拉藏起来了",
                             not page.is_visible("#vision-range-wrap"), "")
                R.check_true("搜人物：也没有档位标签",
                             page.query_selector("#vision-tier-label-wrap") is None, "")
                page.click("#vmode-scene")
                page.wait_for_timeout(800)
                R.check_true("搜画面内容：范围下拉藏起来了",
                             not page.is_visible("#vision-range-wrap"), "")
                R.check_true("搜画面内容：也没有档位标签",
                             page.query_selector("#vision-tier-label-wrap") is None, "")

                # ══════════════ E. 提示语 ══════════════
                R.section("E. 三处提示语")
                page.click("#vmode-file")
                page.wait_for_timeout(800)
                hint = (page.inner_text("#vision-mode-hint") or "").strip()
                print(f"     搜文件名: {hint}")
                R.check_true("搜文件名说「只搜已检测过的素材」",
                             "只搜已检测过的素材" in hint, hint)
                R.check_true("搜文件名点了「检测空镜」",
                             "检测空镜" in hint, hint)
                page.click("#vmode-scene")
                page.wait_for_timeout(800)
                hint2 = (page.inner_text("#vision-mode-hint") or "").strip()
                print(f"     搜画面内容: {hint2}")
                R.check_true("搜画面内容说「可用自然语言输入搜索素材」",
                             "可用自然语言输入搜索素材" in hint2, hint2)
                R.check_true("搜画面内容还说了「先点『算向量』」+「26 秒」",
                             "算向量" in hint2 and "26" in hint2, hint2)

                # ══════════════ F. 范围下拉带数量 ══════════════
                R.section("F. 范围下拉里带数量")
                page.click("#vmode-file")
                page.wait_for_timeout(1200)
                opts = page.eval_on_selector_all(
                    "#vision-filter option",
                    "els => els.map(e => e.textContent.trim())")
                print(f"     选项: {opts}")
                R.check("三个选项依次是 全部 / 空镜 / 人物",
                        [o.split("（")[0] for o in opts],
                        ["全部", "空镜", "人物"])
                R.check_true("全部（12）—— 用的是已检测的视频数",
                             opts[0] == "全部（12）", opts[0])
                R.check_true("空镜（3）", opts[1] == "空镜（3）", opts[1])
                R.check_true("人物（9）", opts[2] == "人物（9）", opts[2])

                # ══════════════ G. 「人物」两个字删了 ══════════════
                R.section("G. 搜人物那行没有「人物」标签了")
                page.click("#vmode-person")
                page.wait_for_timeout(900)
                row_text = " ".join((page.inner_text("#person-picker") or "").split())
                print(f"     人物那行: {row_text}")
                R.check_true("有「+ 新增人物」", "+ 新增人物" in row_text, row_text)
                # ⚠️ 阶段39：「管理…」按钮**删掉了** ——
                #    管理（补照片 / 改档位 / 删除 / 重算）合并进
                #    「+ 新增人物」弹窗里的「参考人物」板块。
                R.check_true("没有「管理…」了", "管理" not in row_text, row_text)
                R.check_true("没有「输入人名回车，或点下面的名字」（挪进搜索框了）",
                             "输入人名回车" not in row_text, row_text)
                # 原来搜索框左边有个「人物」标签（<span>人物</span>）—— 现在没了
                has_label = page.evaluate(
                    """() => [...document.querySelectorAll('#person-picker span')]
                        .some(e => e.textContent.trim() === '人物')""")
                R.check_true("没有单独的「人物」标签了", not has_label, "")
                # 人名搜索框跟同一行的按钮一样高
                # ⚠️ 不能拿 #vision-search-input 比 —— 搜人物模式下它是藏着的，
                #    高度是 0。跟**同一行**的按钮比才说明问题。
                hb = page.evaluate("""() => {
                  const p = document.querySelector('#person-search-input');
                  const b = document.querySelector('#btn-vision-scan');
                  return [Math.round(p.getBoundingClientRect().height),
                          Math.round(b.getBoundingClientRect().height)];
                }""")
                R.check("人名搜索框跟同一行的按钮一样高", hb[0], hb[1])
                R.check("人名搜索框行高是 40（跟素材搜索框一样）", hb[0], 40)

                # ══════════════ H. 控制台 ══════════════
                R.section("H. 控制台")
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
