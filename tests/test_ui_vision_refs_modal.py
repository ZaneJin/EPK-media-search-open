#!/usr/bin/env python3
"""阶段39–41：「看画面」板块的工具行 + 「新增人物 / 参考人物」合并弹窗。

跑法：
    python3 -I tests/test_ui_vision_refs_modal.py

测什么：
  A. 「抽帧档位 · 适中」这个提示词**每一页都没有**
  B. 「范围」下拉在**搜索框下方的最左侧**；上下留白相等
  C. 搜索框的长度跟「搜台词」一样；三个任务按钮的位置 / 样式跟「开始转写」一致
  D. 「搜人物」的结果提示在工具行右端；切模式就没有了
  E. 两个搜索框的占位文字
  F. 「当前关键词」标签**跟着当前板块走**（不串味）
  G. 「+新增人物」弹窗（= 合并后的「新增人物 / 参考人物」）的结构
  H. 参考人物每一行的排版（档位在名字下面、按钮竖排、左右一样高）
  I. 底部按钮的顺序和样式
  J. 没有「管理…」/「清空选择」/「⬅️返回」/「关闭」了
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

R = Report("阶段39–41 前端 UI：看画面工具行 + 合并后的参考人物弹窗")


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

    tmp = Path(tempfile.mkdtemp(prefix="mmvisionrefs_"))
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

                # 假数据：范围下拉里要有数字
                def fake_assets(route):
                    route.fulfill(status=200, content_type="application/json",
                                  body=json.dumps({
                                      "items": [], "total": 0,
                                      "health": {"analyzed": 12, "empty": 3,
                                                 "with_people": 9,
                                                 "total_videos": 12,
                                                 "detections": 40,
                                                 "remaining": 0, "percent": 1.0}}))
                page.route("**/api/empty-assets*", fake_assets)

                # 假的人物列表（两个「参考人物」）
                persons = [
                    {"person_id": 11, "name": "演员甲", "threshold": 0.35,
                     "effective_threshold": 0.35, "preset": "standard",
                     "faces": 3100, "assets": 165, "manual": 51,
                     "photos": [], "outliers": [1], "pending": 0},
                    {"person_id": 12, "name": "导演乙", "threshold": 0.35,
                     "effective_threshold": 0.35, "preset": "standard",
                     "faces": 3100, "assets": 327, "manual": 0,
                     "photos": [], "outliers": [], "pending": 0},
                ]
                page.route("**/api/people-refs", lambda route: route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps({
                        "persons": persons, "other_faces": 38578,
                        "other_assets": 12, "default_threshold": 0.35,
                        "threshold_presets": {"rough": 0.30, "standard": 0.35,
                                              "fine": 0.42},
                        "threshold_preset_labels": {"rough": "粗略",
                                                    "standard": "标准",
                                                    "fine": "精细"},
                        "face_env_ready": True})))
                # 照片缩略图拦掉（避免真去取图）
                page.route("**/api/people-refs/*/photos/*/image",
                           lambda route: route.fulfill(
                               status=200, content_type="image/png",
                               body=b"\x89PNG\r\n\x1a\n" + bytes(40)))

                page.goto(srv.base, wait_until="domcontentloaded")
                page.wait_for_timeout(900)
                page.click("#tab-vision")
                page.wait_for_timeout(1200)

                # ══════════════ A. 档位提示词 ══════════════
                R.section("A. 「抽帧档位 · 适中」每一页都没有了")
                R.check_true("工具行里没有档位标签",
                             page.query_selector("#vision-tier-label-wrap") is None
                             and page.query_selector("#frame-tier-label") is None, "")
                R.check_true("工具行正文里没有「抽帧档位」",
                             "抽帧档位" not in (page.inner_text("#toolbar-vision") or ""),
                             page.inner_text("#toolbar-vision") or "")
                R.check_true("页面里没有「抽帧档位 · 适中」这个字样",
                             "抽帧档位 · 适中" not in (page.inner_text("body") or ""),
                             "")

                # ══════════════ B. 范围下拉的位置 + 留白 ══════════════
                R.section("B. 「范围」在搜索框下方的最左侧；上下留白相等")
                geo = page.evaluate("""() => {
                  const r = s => { const e = document.querySelector(s);
                                  if (!e) return null;
                                  const b = e.getBoundingClientRect();
                                  return {x: Math.round(b.x), y: Math.round(b.y),
                                          top: Math.round(b.top),
                                          bottom: Math.round(b.bottom),
                                          w: Math.round(b.width),
                                          h: Math.round(b.height)}; };
                  return {search: r('#vision-search-row'),
                          range: r('#vision-range-wrap'),
                          extra: r('#vision-extra-row'),
                          filt: r('#vision-filter'),
                          toolbar: r('#toolbar-vision'),
                          hint: r('#vision-range-wrap span:last-child')};
                }""")
                print(f"     {geo}")
                R.check_true("范围在搜索框**下面**",
                             geo["range"]["top"] > geo["search"]["bottom"], "")
                R.check_true("范围在那一行的**最左侧**",
                             geo["range"]["x"] == geo["extra"]["x"], "")
                R.check_true("下拉框右边写着「（可选 全部/空镜/人物）」",
                             "可选" in (page.inner_text("#vision-range-wrap") or "")
                             and "空镜" in (page.inner_text("#vision-range-wrap") or "")
                             and "人物" in (page.inner_text("#vision-range-wrap") or ""),
                             page.inner_text("#vision-range-wrap") or "")
                above = geo["range"]["top"] - geo["search"]["bottom"]
                below = geo["toolbar"]["bottom"] - geo["range"]["bottom"]
                print(f"     上留白 {above} / 下留白 {below}")
                R.check_true("上下留白差不多（相等或差 1–2 像素）",
                             abs(above - below) <= 2, f"{above} / {below}")
                R.check_true("上下留白都够（不是挤在一起）", above >= 12, str(above))

                # ══════════════ B2. 分界线不跳 ══════════════
                R.section("B2. 三个模式下面那条分界线在同一个位置")
                bottoms = {}
                for mode in ("file", "person", "scene"):
                    page.click(f"#vmode-{mode}")
                    page.wait_for_timeout(900)
                    bottoms[mode] = page.evaluate("""() => {
                      const t = document.getElementById('toolbar-vision')
                        .getBoundingClientRect();
                      const d = document.querySelector(
                        '#shared-tools > div').getBoundingClientRect();
                      const c = document.getElementById('result-count-line')
                        .getBoundingClientRect();
                      const f = document.getElementById('btn-filter-toggle')
                        .getBoundingClientRect();
                      return {toolbarBottom: Math.round(t.bottom),
                              divider: Math.round(d.bottom),
                              countY: Math.round(c.y),
                              filterY: Math.round(f.y)};
                    }""")
                print(f"     {bottoms}")
                R.check("三个模式的工具行下边缘一样",
                        bottoms["file"]["toolbarBottom"],
                        bottoms["person"]["toolbarBottom"])
                R.check("搜画面内容也一样",
                        bottoms["file"]["toolbarBottom"],
                        bottoms["scene"]["toolbarBottom"])
                R.check("三个模式的分界线一样高",
                        bottoms["file"]["divider"],
                        bottoms["person"]["divider"])
                R.check("搜画面内容的分界线也一样高",
                        bottoms["file"]["divider"],
                        bottoms["scene"]["divider"])
                R.check("三个模式的计数行「列出 N 个视频」位置一样",
                        bottoms["file"]["countY"],
                        bottoms["person"]["countY"])
                R.check("搜画面内容的计数行位置也一样",
                        bottoms["file"]["countY"],
                        bottoms["scene"]["countY"])
                R.check("三个模式的「筛选」按钮位置一样",
                        bottoms["file"]["filterY"],
                        bottoms["person"]["filterY"])
                R.check("搜画面内容的「筛选」按钮位置也一样",
                        bottoms["file"]["filterY"],
                        bottoms["scene"]["filterY"])

                # 左边的东西（模式按钮 / 搜索框 / 第三行）也要一样
                lefts = {}
                for mode in ("file", "person", "scene"):
                    page.click(f"#vmode-{mode}")
                    page.wait_for_timeout(700)
                    lefts[mode] = page.evaluate("""() => {
                      const r = s => { const e = document.querySelector(s);
                                      if (!e) return null;
                                      const b = e.getBoundingClientRect();
                                      return {x: Math.round(b.x), y: Math.round(b.y),
                                              w: Math.round(b.width),
                                              h: Math.round(b.height)}; };
                      const vis = s => { const e = document.querySelector(s);
                                        return e && e.offsetParent !== null; };
                      // 三个模式里，搜索框用的元素不一样（素材框 / 人名框）
                      const inp = vis('#vision-search-input')
                        ? r('#vision-search-input') : r('#person-search-input');
                      // 第三行左边那个东西（范围下拉 / 「+新增人物」按钮）
                      const l3 = vis('#vision-range-wrap')
                        ? r('#vision-range-wrap') : r('#btn-person-new');
                      return {fileBtn: r('#vmode-file'),
                              personBtn: r('#vmode-person'),
                              sceneBtn: r('#vmode-scene'),
                              inp, l3};
                    }""")
                print(f"     左边: {lefts}")
                for key, label in (("fileBtn", "「搜文件名」按钮"),
                                   ("personBtn", "「搜人物」按钮"),
                                   ("sceneBtn", "「搜画面内容」按钮")):
                    R.check(f"{label}三个模式位置都一样",
                            lefts["file"][key]["y"], lefts["person"][key]["y"])
                    R.check(f"{label}x 也一样",
                            lefts["file"][key]["x"], lefts["person"][key]["x"])
                R.check("搜索框三个模式位置都一样",
                        lefts["file"]["inp"]["y"], lefts["person"]["inp"]["y"])
                R.check("搜索框三个模式 x 也一样",
                        lefts["file"]["inp"]["x"], lefts["person"]["inp"]["x"])
                R.check("搜索框三个模式一样宽",
                        lefts["file"]["inp"]["w"], lefts["person"]["inp"]["w"])
                R.check("第三行左边的东西三个模式位置都一样",
                        lefts["file"]["l3"]["y"], lefts["person"]["l3"]["y"])
                R.check("第三行左边的东西 x 也一样",
                        lefts["file"]["l3"]["x"], lefts["person"]["l3"]["x"])
                R.check("第三行左边的东西一样高",
                        lefts["file"]["l3"]["h"], lefts["person"]["l3"]["h"])
                # 「搜画面内容」那一行是空的 → 比**行本身**的位置
                row3y = page.evaluate("""() => Math.round(
                  document.getElementById('vision-extra-row')
                    .getBoundingClientRect().y)""")
                R.check("搜画面内容那一行也在同一个位置",
                        row3y, lefts["file"]["l3"]["y"])

                # ══════════════ C. 搜索框长度 + 按钮位置 ══════════════
                R.section("C. 搜索框长度 + 三个按钮的位置 / 样式")
                page.click("#tab-dialogue")
                page.wait_for_timeout(700)
                dlg = page.evaluate("""() => {
                  const r = s => { const e = document.querySelector(s);
                                  const b = e.getBoundingClientRect();
                                  return {x: Math.round(b.x), y: Math.round(b.y),
                                          w: Math.round(b.width),
                                          h: Math.round(b.height)}; };
                  const cs = getComputedStyle(document.querySelector('#btn-asr'));
                  return {input: r('#search-input'), asr: r('#btn-asr'),
                          asrStyle: {h: r('#btn-asr').h, pad: cs.paddingLeft + '/' + cs.paddingTop,
                                     fs: cs.fontSize, fw: cs.fontWeight,
                                     bg: cs.backgroundColor, color: cs.color,
                                     radius: cs.borderRadius}};
                }""")
                page.click("#tab-vision")
                page.wait_for_timeout(900)
                vis = page.evaluate("""() => {
                  const r = s => { const e = document.querySelector(s);
                                  const b = e.getBoundingClientRect();
                                  return {x: Math.round(b.x), y: Math.round(b.y),
                                          w: Math.round(b.width),
                                          h: Math.round(b.height)}; };
                  return {input: r('#vision-search-input'),
                          scan: r('#btn-vision-scan'),
                          face: r('#btn-face-scan'),
                          vector: r('#btn-vector-scan')};
                }""")
                print(f"     搜台词 {dlg} / 看画面 {vis}")
                R.check("两个板块的搜索框一样宽",
                        vis["input"]["w"], dlg["input"]["w"])
                R.check("两个板块的搜索框一样高",
                        vis["input"]["h"], dlg["input"]["h"])
                # 「检测空镜」的位置 ≈ 「开始转写」的位置
                R.check_true("「检测空镜」落在「开始转写」同一个位置（x 差 ≤ 2）",
                             abs(vis["scan"]["x"] - dlg["asr"]["x"]) <= 2,
                             f"{vis['scan']['x']} vs {dlg['asr']['x']}")
                R.check("两个按钮一样高",
                        vis["scan"]["h"], dlg["asr"]["h"])
                # 三个按钮跟「开始转写」长宽、字体、颜色一致
                style = page.evaluate("""() => {
                  const g = s => { const e = document.querySelector(s);
                                  const cs = getComputedStyle(e);
                                  return {h: Math.round(e.getBoundingClientRect().height),
                                          pad: cs.paddingLeft + '/' + cs.paddingTop,
                                          fs: cs.fontSize, fw: cs.fontWeight,
                                          bg: cs.backgroundColor, color: cs.color,
                                          radius: cs.borderRadius}; };
                  return {scan: g('#btn-vision-scan'),
                          face: g('#btn-face-scan'), vector: g('#btn-vector-scan')};
                }""")
                for key, label in (("scan", "检测空镜"), ("face", "识别人脸"),
                                   ("vector", "算向量")):
                    R.check(f"「{label}」跟「开始转写」一样高",
                            style[key]["h"], dlg["asrStyle"]["h"])
                    R.check(f"「{label}」的字号跟「开始转写」一样",
                            style[key]["fs"], dlg["asrStyle"]["fs"])
                    R.check(f"「{label}」的字重跟「开始转写」一样",
                            style[key]["fw"], dlg["asrStyle"]["fw"])
                    R.check(f"「{label}」的底色跟「开始转写」一样",
                            style[key]["bg"], dlg["asrStyle"]["bg"])
                    R.check(f"「{label}」的字色跟「开始转写」一样",
                            style[key]["color"], dlg["asrStyle"]["color"])
                    R.check(f"「{label}」的内边距跟「开始转写」一样",
                            style[key]["pad"], dlg["asrStyle"]["pad"])
                    R.check(f"「{label}」的圆角跟「开始转写」一样",
                            style[key]["radius"], dlg["asrStyle"]["radius"])

                # ══════════════ D. 搜人物 ══════════════
                R.section("D. 「搜人物」：不再有结果摘要；分类可点选 / 再点取消")
                page.click("#vmode-person")
                page.wait_for_timeout(1200)
                R.check_true("人物那行（+新增人物 + 人物分类）露出来了",
                             page.is_visible("#person-picker"), "")
                R.check_true("「搜人物」的结果摘要不显示了",
                             (page.inner_text("#vision-person-summary") or "").strip() == "",
                             page.inner_text("#vision-person-summary") or "")
                # 分类 chip：点一下选中，再点一下取消
                page.click("#person-chips button:has-text('演员甲')")
                page.wait_for_timeout(900)
                R.check("点一下 → 选中了",
                        page.evaluate("() => selectedPersons.size"), 1)
                R.check_true("chip 是选中状态",
                             "bg-blue-600" in (page.get_attribute(
                                 "#person-chips button:has-text('演员甲')",
                                 "class") or ""), "")
                page.click("#person-chips button:has-text('演员甲')")
                page.wait_for_timeout(900)
                R.check("再点一下 → 取消了",
                        page.evaluate("() => selectedPersons.size"), 0)
                # 「其他」也一样
                page.click("#btn-person-other")
                page.wait_for_timeout(900)
                R.check_true("点「其他」→ 进到「其他」视图",
                             page.evaluate("() => personView") == "other",
                             page.evaluate("() => personView"))
                page.click("#btn-person-other")
                page.wait_for_timeout(900)
                R.check("再点「其他」→ 取消了",
                        page.evaluate("() => personView"), "none")

                # ══════════════ E. 占位文字 ══════════════
                R.section("E. 两个搜索框的占位文字")
                page.click("#vmode-file")
                page.wait_for_timeout(700)
                R.check("搜文件名的占位文字", page.get_attribute(
                    "#vision-search-input", "placeholder"), "输入文件名回车")
                page.click("#vmode-person")
                page.wait_for_timeout(800)
                R.check("搜人物的占位文字", page.get_attribute(
                    "#person-search-input", "placeholder"),
                    "输入人名回车，或点下面的名字，可多选")

                # ══════════════ F. 「当前关键词」跟着板块走 ══════════════
                R.section("F. 「当前关键词」跟着当前板块走")
                page.click("#vmode-file")
                page.wait_for_timeout(700)
                # 先在「搜台词」里搜一个词
                page.click("#tab-dialogue")
                page.wait_for_timeout(700)
                page.fill("#search-input", "你好")
                page.press("#search-input", "Enter")
                page.wait_for_timeout(1200)
                tag = (page.inner_text("#search-tag-indicator") or "").strip()
                print(f"     搜台词: {tag}")
                R.check_true("搜台词板块显示「当前关键词: 你好」",
                             "你好" in tag and page.is_visible(
                                 "#search-tag-indicator"), tag)
                # 切到「看画面」→ 不能还挂着「你好」
                page.click("#tab-vision")
                page.wait_for_timeout(1200)
                tag = (page.inner_text("#search-tag-indicator") or "").strip()
                print(f"     看画面: {tag!r}")
                R.check_true("切到看画面 → 「当前关键词」不显示了",
                             not page.is_visible("#search-tag-indicator"), tag)
                # 搜文件名 → 关键词 = 文件名
                page.fill("#vision-search-input", "镜头")
                page.press("#vision-search-input", "Enter")
                page.wait_for_timeout(1000)
                tag = (page.inner_text("#search-tag-indicator") or "").strip()
                R.check_true("搜文件名 → 当前关键词是文件名关键词",
                             "镜头" in tag and page.is_visible(
                                 "#search-tag-indicator"), tag)
                # 切到「搜画面内容」→ 不能还挂着文件名的词
                page.click("#vmode-scene")
                page.wait_for_timeout(1000)
                tag = (page.inner_text("#search-tag-indicator") or "").strip()
                # ⚠️ inner_text 对**藏起来**的元素返回的是 textContent，
                #    所以判断「有没有显示」要看 is_visible。
                R.check_true("切到「搜画面内容」→ 不再显示文件名的词",
                             not page.is_visible("#search-tag-indicator"), tag)
                R.check_true("切到「搜画面内容」→ 搜索框也清空了",
                             page.input_value("#vision-search-input") == "",
                             page.input_value("#vision-search-input"))
                # 搜画面内容 → 关键词 = 画面描述
                page.fill("#vision-search-input", "导演讲戏")
                page.press("#vision-search-input", "Enter")
                page.wait_for_timeout(1500)
                tag = (page.inner_text("#search-tag-indicator") or "").strip()
                R.check_true("搜画面内容 → 当前关键词是画面描述",
                             "导演讲戏" in tag, tag)
                # 搜人物 → 关键词 = 人名
                page.click("#vmode-person")
                page.wait_for_timeout(1200)
                page.evaluate("""() => {
                  selectedPersons.clear();
                  selectedPersons.add(11);
                  selectedPersons.add(12);
                  renderPersonChips();
                  searchPerson();
                }""")
                page.wait_for_timeout(1200)
                tag = (page.inner_text("#search-tag-indicator") or "").strip()
                print(f"     搜人物: {tag}")
                R.check_true("搜人物 → 当前关键词是人名",
                             "演员甲" in tag, tag)

                # ══════════════ G. 合并弹窗的结构 ══════════════
                R.section("G. 「+新增人物」弹窗 = 新增人物 + 参考人物")
                R.check_true("没有「管理…」按钮了",
                             page.query_selector("#btn-person-manage") is None, "")
                R.check_true("没有「清空选择」按钮了",
                             page.query_selector("#btn-person-clear") is None, "")
                page.click("#btn-person-new")
                page.wait_for_selector("#new-person-modal:not(.hidden)")
                page.wait_for_selector("#refs-modal-body > div")
                page.wait_for_timeout(700)
                mtext = page.inner_text("#new-person-modal") or ""
                R.check_true("弹窗里有「新增人物」",
                             "新增人物" in mtext, "")
                R.check_true("弹窗里有「参考人物」",
                             "参考人物" in mtext, "")
                R.check_true("没有右上角的「关闭」按钮",
                             page.query_selector("#btn-np-close") is None, "")
                R.check_true("没有「⬅️返回」按钮",
                             page.query_selector("#btn-refs-back") is None, "")
                R.check_true("没有「全部重算」按钮",
                             page.query_selector("#btn-refs-full") is None, "")
                # 「新增人物」和「参考人物」两个标题对齐
                align = page.evaluate("""() => {
                  const hs = [...document.querySelectorAll('#new-person-modal h3')]
                    .map(h => ({text: h.innerText.trim(),
                                x: Math.round(h.getBoundingClientRect().x)}));
                  return hs;
                }""")
                print(f"     标题: {align}")
                names = [h["text"] for h in align]
                R.check_true("有两个标题（新增人物 / 参考人物）",
                             "新增人物" in names and "参考人物" in names, str(names))
                if "新增人物" in names and "参考人物" in names:
                    x1 = align[names.index("新增人物")]["x"]
                    x2 = align[names.index("参考人物")]["x"]
                    R.check("「新增人物」和「参考人物」左边缘对齐", x2, x1)
                # 「新增人物」那块没有档位；档位只在「参考人物」里
                R.check_true("「新增人物」那块没有档位按钮",
                             page.evaluate(
                                 "() => [...document.querySelectorAll("
                                 "'#new-person-modal button[data-preset]')]"
                                 ".every(b => b.closest('#refs-modal-body'))"), "")
                R.check("「参考人物」里每行三个档位",
                        len(page.query_selector_all(
                            "#refs-modal-body button[data-preset]")), 6)

                # ══════════════ H. 参考人物每一行的排版 ══════════════
                R.section("H. 参考人物每一行的排版")
                lay = page.evaluate("""() => {
                  const row = document.querySelector('#refs-modal-body > div');
                  const box = e => { const b = e.getBoundingClientRect();
                    return {x: Math.round(b.x), y: Math.round(b.y),
                            w: Math.round(b.width), h: Math.round(b.height)}; };
                  const name = row.children[2];
                  const btnCol = row.lastElementChild;
                  return {lines: [...name.children].map(box),
                          btns: [...btnCol.children].map(box),
                          leftH: box(name).h, rightH: box(btnCol).h,
                          presetsInName: !!name.querySelector('button[data-preset]')};
                }""")
                print(f"     {lay}")
                R.check_true("档位按钮在名字那一栏里",
                             lay["presetsInName"], "")
                R.check_true("左边四行", len(lay["lines"]), 4)
                R.check_true("右边三行", len(lay["btns"]), 3)
                R.check_true("右边竖着排（x 一样）",
                             len({b["x"] for b in lay["btns"]}) == 1, "")
                R.check("左边四行总高 = 右边三行总高",
                        lay["leftH"], lay["rightH"])
                # 「人工放入」单独一行
                R.check_true("「51 张人工放入」单独一行",
                             "人工放入" in (page.inner_text("#refs-modal-body") or ""),
                             "")
                # 列表能滚
                scroll = page.evaluate("""() => {
                  const e = document.getElementById('refs-modal-body');
                  return {oy: getComputedStyle(e).overflowY,
                          maxH: getComputedStyle(e).maxHeight};
                }""")
                R.check_true("参考人物列表可以滚（overflow-y: auto）",
                             scroll["oy"] == "auto", str(scroll))

                # ══════════════ I. 底部按钮 ══════════════
                R.section("I. 底部按钮：创建并归类 / 重算 / 返回")
                foot = page.evaluate("""() => [...document.querySelectorAll(
                    '#new-person-modal .bg-slate-50 button')]
                  .map(b => ({text: b.innerText.trim(),
                              x: Math.round(b.getBoundingClientRect().x),
                              cls: b.className}))""")
                print(f"     {foot}")
                texts = [f["text"] for f in foot]
                R.check_true("有「创建并归类」「重算」「返回」",
                             "创建并归类" in texts and "重算" in texts
                             and "返回" in texts, str(texts))
                R.check_true("「创建并归类」在最左边",
                             texts[0] == "创建并归类", str(texts))
                R.check_true("「重算」在「创建并归类」右边",
                             texts[1] == "重算", str(texts))
                R.check_true("「返回」在最右边",
                             texts[-1] == "返回", str(texts))
                R.check_true("「返回」没有「看画面」字样",
                             "看画面" not in texts[-1], texts[-1])
                R.check_true("「返回」和「重算」按钮框一样",
                             foot[1]["cls"] == foot[-1]["cls"],
                             f"{foot[1]['cls']} != {foot[-1]['cls']}")

                # ══════════════ J. 控制台 ══════════════
                R.section("J. 控制台")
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
