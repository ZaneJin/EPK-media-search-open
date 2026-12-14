#!/usr/bin/env python3
"""阶段16：界面重排的前端 UI 测试。

跑法：
    python3 -I tests/test_ui_layout.py

测什么（界面重排的那一套）：
  L. 顶栏（两个板块共用）：logo / 标签页 / 五个共用按钮 / 重建索引+重新扫描
  S. 「搜台词」板块：搜索框在上、模式开关在搜索框上面、旁边只有「开始转写」
  V. 「看画面」板块：搜索框 + 开始检测 + 下一行进度（统计 + 暂停/取消）
  D. 重复文件：两个板块都能进，退出时回到原来那个板块
  H. 不打架：没有 JS 报错、没有失败请求

⚠️ **不跑真模型** —— 检测用假接口测。
   验证的是「界面长对了吗、点了会发请求吗」这些前端行为。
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

R = Report("阶段16 前端 UI：界面重排")


def seed_db(root: Path, db: Path) -> None:
    """造一个带素材 + 视觉分析结果的库。"""
    import mini_media_db as mdb
    import vision as vis

    con = mdb.connect(str(db))
    vis.ensure_visual_schema(con)
    files = ["CAM0001.MOV", "CAM0002.MOV", "CAM0003.MOV"]
    for i, name in enumerate(files):
        con.execute(
            "INSERT INTO assets(path, sha256, size_bytes, mtime) VALUES(?,?,?,?)",
            (name, f"sha_{i}", 100, 1700000000.0 + i))
        aid = int(con.execute(
            "SELECT asset_id FROM assets WHERE path=?", (name,)).fetchone()[0])
        # FTS 索引（真实库里 scan() 会写）—— 「看画面」的搜索框靠它。
        con.execute(
            "INSERT INTO assets_fts(rowid, path, path_rev, tags) VALUES(?,?,?,?)",
            (aid, name, name[::-1], ""))
        person = 0 if i == 0 else 1
        con.execute(
            "INSERT INTO asset_visual(asset_id, frames_total, frames_person, "
            "person_ratio, is_empty, model, algo_ver) VALUES(?,?,?,?,?,?,?)",
            (aid, 2, person, person / 2, 0 if person else 1,
             vis.DEFAULT_MODEL, vis.ALGO_VER))
        con.execute(
            "INSERT INTO visual_runs(asset_id, sha256, model, algo_ver) VALUES(?,?,?,?)",
            (aid, f"sha_{i}", vis.DEFAULT_MODEL, vis.ALGO_VER))
    con.commit()
    con.close()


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

    tmp = Path(tempfile.mkdtemp(prefix="mmlayout-"))
    try:
        root = tmp / "素材"
        root.mkdir(parents=True)
        for name in ("CAM0001.MOV", "CAM0002.MOV", "CAM0003.MOV"):
            (root / name).write_bytes(b"\x00" * 100)
        data_dir = root / ".素材库"
        data_dir.mkdir(parents=True, exist_ok=True)
        db = data_dir / "mini_media.db"
        seed_db(root, db)

        with TestServer(root, db, tmp / "cache", data_dir=data_dir) as srv:
            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                page = browser.new_page(viewport={"width": 1440, "height": 1000})
                errors = console_errors_filtered(page)
                failed = failed_requests_filtered(page)
                page.goto(srv.base, wait_until="domcontentloaded")
                page.wait_for_timeout(900)

                # ══════════════ L 组：顶栏 ══════════════
                R.section("L. 顶栏：两个板块共用")
                R.check_true("L1 主标题「EPK数据库」在",
                             page.query_selector("header") is not None
                             and "EPK数据库" in page.inner_text("header")
                             and "素材库" not in page.inner_text("header"), "")
                R.check_true("L2 有两个标签页",
                             page.query_selector("#tab-dialogue") is not None
                             and page.query_selector("#tab-vision") is not None, "")
                # 五个共用按钮 + 同步素材
                for bid, name in (("btn-new-project", "新建项目"),
                                  ("btn-open-project", "打开项目"),
                                  ("btn-settings", "设置"),
                                  ("btn-filter-toggle", "筛选"),
                                  ("btn-rescan", "同步素材")):
                    el = page.query_selector(f"#{bid}")
                    R.check_true(f"L3/L4 有「{name}」", el is not None, bid)
                    if el is not None:
                        R.check_true(f"L3/L4 「{name}」看得见", el.is_visible(), bid)
                # 阶段28：「重复文件」按钮删掉了。
                R.check_true("L3/L4 没有「重复文件」按钮",
                             page.query_selector("#btn-dups-toggle") is None, "")
                # ⚠️ 阶段16（按用户要求改）：「设置 / 筛选 / 重复文件」
                #    **不在顶栏**，在**共用区**（位置跟以前一样，没动）——
                #    用户说这三个功能在三个界面都一样，保留原位即可。
                for bid, name in (("btn-settings", "设置"),
                                  ("btn-filter-toggle", "筛选")):
                    R.check_true(f"L3/L4 「{name}」在共用区里（不在顶栏）",
                                 page.query_selector(f"#shared-tools #{bid}") is not None,
                                 bid)
                # 顶栏里的项目/索引类按钮
                for bid, name in (("btn-new-project", "新建项目"),
                                  ("btn-open-project", "打开项目"),
                                  ("btn-rescan", "同步素材")):
                    R.check_true(f"L3/L4 「{name}」在 header 里",
                                 page.query_selector(f"header #{bid}") is not None, bid)
                # 阶段23：「重建索引」挪进了设置面板，改名「修复搜索索引」
                R.check_true("顶栏里没有「重建索引」了",
                             page.query_selector("header #btn-rebuild") is None, "")
                R.check_true("设置面板里有「修复搜索索引」",
                             page.query_selector("#settings-panel #btn-fix-index") is not None, "")
                # ⚠️ 阶段42：「清空回收站」换成「清空目录」，
                #    挪到「数据目录」卡片里、「在访达中打开」右边。
                R.check_true("设置面板里有「清空目录」",
                             page.query_selector("#settings-panel #btn-clear-data-dir") is not None, "")
                R.check_true("设置面板里没有「清空回收站」了",
                             page.query_selector("#settings-panel #btn-empty-trash") is None, "")
                # 阶段22：标签页（连药丸）和右边的按钮一样高
                tabs_h = page.eval_on_selector(
                    "#board-tabs", "e => e.getBoundingClientRect().height")
                btn_h = page.eval_on_selector(
                    "#btn-rescan", "e => e.getBoundingClientRect().height")
                R.check("标签页和「同步素材」一样高", round(tabs_h), round(btn_h))
                R.check("按钮高度是 40px", round(btn_h), 40)
                # 阶段24：搜索框那一行的排版
                fs = page.eval_on_selector(
                    "#mode-name", "e => parseFloat(getComputedStyle(e).fontSize)")
                R.check_true("「搜文件名」字 ≥ 14px", fs >= 14, str(fs))
                h_in = page.eval_on_selector(
                    "#search-input", "e => e.getBoundingClientRect().height")
                h_asr = page.eval_on_selector(
                    "#btn-asr", "e => e.getBoundingClientRect().height")
                R.check("「开始转写」和搜索框一样高", round(h_asr), round(h_in))
                R.check("搜索框高度 40px", round(h_in), 40)
                # 不只是等高 —— 上下边也要对齐（按钮原来被「模式切换那一行」带高了 19px）。
                pos = page.evaluate("""() => {
                    const a = document.getElementById('search-input').getBoundingClientRect();
                    const b = document.getElementById('btn-asr').getBoundingClientRect();
                    return {inTop: a.top, inBottom: a.bottom,
                            asrTop: b.top, asrBottom: b.bottom};
                }""")
                R.check_true("「开始转写」和搜索框上下边对齐",
                             abs(pos["inTop"] - pos["asrTop"]) <= 1
                             and abs(pos["inBottom"] - pos["asrBottom"]) <= 1,
                             str(pos))
                R.check_true("没有「（只搜转写过的视频）」提示了",
                             page.query_selector("#mode-hint") is None, "")
                # 阶段23：三条新提示条的容器都在（藏不藏取决于库里数据，
                # 「没变动就不出提示」由 test_ui_sync.py 测）。
                for bid in ("sync-banner", "restore-banner", "pending-banner"):
                    R.check_true(f"{bid} 容器在", page.query_selector(f"#{bid}") is not None, bid)
                # 顶栏第一行里**不该有**板块专属的动作按钮
                # （它们在工具行里 —— 工具行也在 header 内，
                #   所以这里查的是「在不在工具行外」）
                R.check_true("L7 「开始转写」在搜台词的工具行里（不在顶栏第一行）",
                             page.query_selector("#toolbar-dialogue #btn-asr")
                             is not None
                             and page.query_selector(
                                 "#board-tabs ~ div #btn-asr") is None, "")
                # ⚠️ 阶段38：按钮改名「检测空镜」，位置也挪到了**搜索框右边**。
                R.check_true("L7 「检测空镜」在看画面的工具行里（不在顶栏第一行）",
                             page.query_selector("#toolbar-vision #btn-vision-scan")
                             is not None, "")

                # ══════════════ S 组：搜台词板块 ══════════════
                R.section("S. 「搜台词」板块：搜索框 + 开始转写")
                R.check_true("S1 有搜台词的工具行",
                             page.query_selector("#toolbar-dialogue") is not None, "")
                R.check_true("S1 工具行默认显示",
                             "hidden" not in (
                                 page.get_attribute("#toolbar-dialogue", "class") or ""), "")
                R.check_true("S1 搜索框在工具行里",
                             page.query_selector("#toolbar-dialogue #search-input")
                             is not None, "")
                # 模式开关在搜索框**上面**
                mode_box = page.query_selector("#toolbar-dialogue #search-mode-switch")
                input_box = page.query_selector("#toolbar-dialogue #search-input")
                R.check_true("S2 有「搜文件名」「搜说过的内容」两个选项",
                             page.query_selector("#mode-name") is not None
                             and page.query_selector("#mode-content") is not None, "")
                if mode_box and input_box:
                    mb = mode_box.bounding_box()
                    ib = input_box.bounding_box()
                    R.check_true("S2 模式开关在搜索框上面（不是旁边）",
                                 mb is not None and ib is not None and mb["y"] < ib["y"],
                                 f"mode.y={mb} input.y={ib}")
                # 「开始转写」在搜索框**旁边**
                asr_box = page.query_selector("#toolbar-dialogue #btn-asr")
                R.check_true("S3 搜索框旁边有「开始转写」", asr_box is not None, "")
                if asr_box and input_box:
                    ab = asr_box.bounding_box()
                    ib = input_box.bounding_box()
                    R.check_true("S3 「开始转写」跟搜索框同一行",
                                 ab is not None and ib is not None
                                 and abs(ab["y"] - ib["y"]) < 40,
                                 f"asr.y={ab} input.y={ib}")
                # 工具行里除了「开始转写」没有别的动作按钮
                #
                # ⚠️ 阶段31：搜索框里多了一个「查看所有搜索历史」按钮
                #    （它在搜索历史下拉面板里面）——
                #    那个不算「工具行的动作按钮」，要排除掉。
                # ⚠️ 阶段33：搜索框里那个「搜索」按钮**删掉了** ——
                #    现在按回车搜，所以工具行里只剩 3 个按钮。
                # ⚠️ 阶段45：转写进度行里的三个按钮（暂停 / 继续 / 取消）
                #    也在 #toolbar-dialogue 里（搜索框下方），
                #    但它们是**任务控制**，不是「工具行的动作按钮」——
                #    要排除掉（跟搜索历史里那个按钮一样）。
                row_buttons = page.evaluate(
                    """() => Array.from(
                        document.querySelectorAll('#toolbar-dialogue button')
                    ).filter(b => !b.closest('#search-history')
                                 && !b.closest('.vt-block')).length""")
                R.check_true("S3 工具行里只有 3 个按钮（2 个模式 + 转写）",
                             row_buttons == 3, str(row_buttons))
                # 阶段31：下拉面板里的那个按钮要**藏起来**时不算数
                R.check_true("S3 下拉面板默认是藏着的",
                             not page.is_visible("#search-history"), "")

                # ══════════════ L5. 切到看画面，共用按钮还在 ══════════════
                R.section("L5/L6. 切到「看画面」：共用按钮还在")
                page.click("#tab-vision")
                page.wait_for_timeout(1800)
                for bid, name in (("btn-new-project", "新建项目"),
                                  ("btn-open-project", "打开项目"),
                                  ("btn-settings", "设置"),
                                  ("btn-filter-toggle", "筛选")):
                    el = page.query_selector(f"#{bid}")
                    visible = el is not None and el.is_visible()
                    R.check_true(f"L5 切到看画面后「{name}」还在", visible, bid)
                # 设置 / 筛选面板在两个板块都能展开
                page.click("#btn-filter-toggle")
                page.wait_for_timeout(400)
                R.check_true("L6 看画面板块能展开筛选面板",
                             page.query_selector("#filter-panel") is not None
                             and page.query_selector("#filter-panel").is_visible(), "")
                page.click("#btn-filter-toggle")
                page.wait_for_timeout(300)
                # 计数行在两个板块都看得见
                R.check_true("L5 计数行在「看画面」也看得见",
                             page.query_selector("#dialogue-count-bar") is not None
                             and page.query_selector("#dialogue-count-bar").is_visible(), "")
                ctext = " ".join(page.inner_text("#dialogue-count-bar").split())
                R.check_true("计数行内容随板块变（看画面时是「列出 N 个视频」）",
                             "列出" in ctext, ctext)

                # ══════════════ V 组：看画面板块 ══════════════
                R.section("V. 「看画面」板块：搜索框 + 开始检测 + 进度行")
                R.check_true("V1 有看画面的工具行",
                             page.query_selector("#toolbar-vision") is not None, "")
                R.check_true("V1 工具行显示出来了",
                             "hidden" not in (
                                 page.get_attribute("#toolbar-vision", "class") or ""), "")
                R.check_true("V1 搜索框在工具行里",
                             page.query_selector("#toolbar-vision #vision-search-input")
                             is not None, "")
                R.check_true("V2 搜索框旁边有「检测空镜」",
                             page.query_selector("#toolbar-vision #btn-vision-scan")
                             is not None, "")
                # ⚠️ 阶段38：三个任务按钮**三个模式都在**，
                #    而且都在**搜索框右边**、**同一行**。
                R.check_true("V2b 三个任务按钮都在搜索框那一行里",
                             page.query_selector("#vision-search-row #btn-vision-scan")
                             is not None
                             and page.query_selector("#vision-search-row #btn-face-scan")
                             is not None
                             and page.query_selector("#vision-search-row #btn-vector-scan")
                             is not None, "")
                # 进度行在搜索框**下面**
                # ⚠️ 阶段36：进度行从**一条**变成**三条**（检测 / 向量 / 人脸），
                #    装在 #vision-progress-rows 这个容器里。
                prog_row = page.query_selector("#vision-progress-rows")
                vin = page.query_selector("#vision-search-input")
                R.check_true("V3 有进度行", prog_row is not None, "")
                # ⚠️ 阶段16 补 2：没任务的时候进度行**整个藏着** ——
                #    所以不能拿 bounding_box 比位置（藏着的元素没有盒子）。
                #    改成比 DOM 里的先后顺序。
                if prog_row and vin:
                    order = page.evaluate(
                        """() => {
                            const row = document.querySelector('#vision-progress-rows');
                            const input = document.querySelector('#vision-search-input');
                            if (!row || !input) return -1;
                            // input 在前、row 在后 → row 在搜索框下面
                            return (input.compareDocumentPosition(row)
                                    & Node.DOCUMENT_POSITION_FOLLOWING) ? 1 : 0;
                        }""")
                    R.check_true("V3 进度行在搜索框下面（DOM 顺序）",
                                 order == 1, f"order={order}")
                # ⚠️ 阶段36：三行各自独立，各有各的按钮。
                R.check("V3b 进度行有三条（检测 / 向量 / 人脸）",
                        len(page.query_selector_all(
                            "#vision-progress-rows .vt-block")), 3)
                # ⚠️ 阶段38：统计数字**搬进「范围」下拉框**了 ——
                #    「全部（N）」「空镜（X）」「人物（Y）」，
                #    不再单独占一行写 #vision-summary。
                opts = page.eval_on_selector_all(
                    "#vision-filter option",
                    "els => els.map(e => e.textContent.trim())")
                print(f"     范围选项: {opts}")
                R.check("V4 范围下拉有三个选项（全部 / 空镜 / 人物）",
                        len(opts), 3)
                R.check_true("V4 全部选项带数量",
                             opts and opts[0].startswith("全部（")
                             and opts[0].endswith("）"), str(opts))
                R.check_true("V4 空镜选项带数量",
                             len(opts) > 1 and opts[1].startswith("空镜（")
                             and opts[1].endswith("）"), str(opts))
                R.check_true("V4 人物选项带数量",
                             len(opts) > 2 and opts[2].startswith("人物（")
                             and opts[2].endswith("）"), str(opts))
                # 暂停/取消/继续在同一行。
                # ⚠️ 阶段16（按用户要求改）：这三个按钮**默认隐藏** ——
                #    用户说「点了开始检测之后才出现在进度条那一栏」。
                #    所以这里只断言「它们在进度行里」，
                #    「点了开始检测之后才出现」由 test_ui_vision.py 测。
                R.check_true("V5 「暂停」在进度行里",
                             page.query_selector("#vt-block-vision #vt-pause-vision")
                             is not None, "")
                R.check_true("V5 「取消」在进度行里",
                             page.query_selector("#vt-block-vision #vt-cancel-vision")
                             is not None, "")
                R.check_true("V5 「继续」在进度行里",
                             page.query_selector("#vt-block-vision #vt-resume-vision")
                             is not None, "")
                # ⚠️ 阶段36：没任务时**整行**是藏着的（原生 hidden 属性），
                #    不再是「按钮上带 hidden class」。
                for kind in ("vision", "vector", "face"):
                    R.check_true(f"V5 「{kind}」那一行默认隐藏（没任务时不摆出来）",
                                 page.is_hidden(f"#vt-block-{kind}"), kind)

                # ══════════════ V8. 看画面的搜索框能用 ══════════════
                R.section("V8. 「看画面」板块的搜索框")
                page.fill("#vision-search-input", "CAM0002")
                page.press("#vision-search-input", "Enter")
                page.wait_for_timeout(1800)
                rows = page.query_selector_all("#vision-list > div")
                R.check("V8 搜 CAM0002 → 只剩 1 行", len(rows), 1)
                if rows:
                    R.check_true("V8 命中的是对的素材",
                                 "CAM0002" in rows[0].inner_text(),
                                 rows[0].inner_text())
                page.fill("#vision-search-input", "")
                page.press("#vision-search-input", "Enter")
                page.wait_for_timeout(1500)

                # ══════════════ D 组：重复文件（阶段28 已删）══════════════
                R.section("D. 重复文件：已删掉")
                R.check_true("D1 没有「重复文件」按钮",
                             page.query_selector("#btn-dups-toggle") is None, "")
                R.check_true("D2 没有重复文件视图",
                             page.query_selector("#dups-view") is None, "")
                R.check_true("D3 「看画面」板块照常能用",
                             "hidden" not in (
                                 page.get_attribute("#vision-view", "class") or ""), "")

                # ══════════════ H 组：不打架 ══════════════
                R.section("H. 没有 JS 报错 / 失败请求")
                R.check_true("控制台没有 JS 报错", not errors, str(errors))
                R.check_true("没有失败请求", not failed, str(failed))
                browser.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    return R.finish()


if __name__ == "__main__":
    if os.environ.get("MM_UI_INNER") == "1":
        sys.exit(inner_main())
    sys.exit(main())
