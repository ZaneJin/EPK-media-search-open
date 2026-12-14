#!/usr/bin/env python3
"""阶段15b：「看画面」板块的前端 UI 测试。

跑法：
    python3 -I tests/test_ui_vision.py

测什么（对应《阶段15b验收标准.md》）：
  T. 两个标签页：默认在「搜台词」、切换互斥、切换不重搜
  S. 「看画面」板块：开始检测按钮、进度、空镜列表、筛选、检测详情
  H. 不打架：「搜台词」板块功能没变、没有 JS 报错

⚠️ **不跑真模型** —— 跑一次 YOLOE 要几秒，UI 测试不该那么慢。
   「开始检测」那个按钮用**假接口**测（route 拦截 /api/vision 和 /api/jobs/*），
   验证的是「点了会发请求、进度条会动、完成后列表会刷新」这些前端行为。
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

R = Report("阶段15b 前端 UI：看画面板块")


def seed_db(root: Path, db: Path, data_dir: Path) -> None:
    """造一个带视觉分析结果的库。

    用**真的**库结构（mini_media_db.connect + vision.ensure_visual_schema），
    手工塞几行 asset_visual / frame_detections / asset_frames。
    """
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
        # FTS 索引（真库里 scan() 会写）——
        # ⚠️ 必须有，否则按文件名搜不到东西（「看画面」的搜索框走 FTS5）。
        con.execute(
            "INSERT INTO assets_fts(rowid, path, path_rev, tags) VALUES(?,?,?,?)",
            (aid, name, name[::-1], ""))
        # 第 1 个是空镜，后两个有人
        person = 0 if i == 0 else 1
        total = 2
        con.execute(
            "INSERT INTO asset_visual(asset_id, frames_total, frames_person, "
            "person_ratio, is_empty, model, algo_ver) VALUES(?,?,?,?,?,?,?)",
            (aid, total, person, person / total, 0 if person else 1,
             vis.DEFAULT_MODEL, vis.ALGO_VER))
        con.execute(
            "INSERT INTO visual_runs(asset_id, sha256, model, algo_ver) VALUES(?,?,?,?)",
            (aid, f"sha_{i}", vis.DEFAULT_MODEL, vis.ALGO_VER))
        for fi in range(total):
            t = 1.0 + fi * 4.0
            con.execute(
                "INSERT INTO asset_frames(asset_id, frame_idx, frame_t) VALUES(?,?,?)",
                (aid, fi, t))
            if fi == 0 and person:
                con.execute(
                    "INSERT INTO frame_detections(asset_id, frame_idx, frame_t, "
                    "label, conf, x1, y1, x2, y2, model, algo_ver) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (aid, fi, t, "person", 0.87, 1.0, 2.0, 3.0, 4.0,
                     vis.DEFAULT_MODEL, vis.ALGO_VER))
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

    tmp = Path(tempfile.mkdtemp(prefix="mmuivis-"))
    try:
        root = tmp / "素材"
        root.mkdir(parents=True)
        for name in ("CAM0001.MOV", "CAM0002.MOV", "CAM0003.MOV"):
            (root / name).write_bytes(b"\x00" * 100)
        data_dir = root / ".素材库"
        data_dir.mkdir(parents=True, exist_ok=True)
        db = data_dir / "mini_media.db"
        seed_db(root, db, data_dir)

        with TestServer(root, db, tmp / "cache", data_dir=data_dir) as srv:
            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                page = browser.new_page(viewport={"width": 1440, "height": 1000})
                errors = console_errors_filtered(page)
                failed = failed_requests_filtered(page)
                api_calls: list[str] = []
                page.on("request", lambda r: api_calls.append(
                    r.url.split("/api/")[-1].split("?")[0]) if "/api/" in r.url else None)

                page.goto(srv.base, wait_until="domcontentloaded")
                page.wait_for_timeout(900)

                # ── T1/T2. 标签页存在，默认在「搜台词」──
                R.section("T1/T2. 两个标签页 + 默认在「搜台词」")
                R.check_true("有「搜台词」标签",
                             page.query_selector("#tab-dialogue") is not None, "")
                R.check_true("有「看画面」标签",
                             page.query_selector("#tab-vision") is not None, "")
                R.check_true("默认选中「搜台词」",
                             "bg-white" in (page.get_attribute("#tab-dialogue", "class") or ""),
                             page.get_attribute("#tab-dialogue", "class"))
                R.check_true("默认「看画面」是未选中状态",
                             "bg-white" not in (page.get_attribute("#tab-vision", "class") or ""),
                             page.get_attribute("#tab-vision", "class"))
                R.check_true("默认「看画面」板块是隐藏的",
                             "hidden" in (page.get_attribute("#vision-view", "class") or ""), "")

                # ── T3/T4. 切换互斥 ──
                R.section("T3/T4. 切换后两个板块互斥")
                api_calls.clear()
                page.click("#tab-vision")
                page.wait_for_timeout(2000)
                R.check_true("「看画面」板块显示出来了",
                             "hidden" not in (page.get_attribute("#vision-view", "class") or ""), "")
                # 阶段28：原来还有 "dups-view"（重复文件视图），删掉了。
                for vid in ("content-view", "cards-grid",
                            "search-mode-switch"):
                    # ⚠️ 选择器要带 `#` —— 不带的话 Playwright 当成标签名，
                    #    找不到就一直等（实测卡了 30 秒超时）。
                    R.check_true(f"「搜台词」的 {vid} 藏起来了",
                                 "hidden" in (page.get_attribute(f"#{vid}", "class") or ""),
                                 vid)
                # ⚠️ 阶段16：「dialogue-count-bar」**不再藏** ——
                #    计数行搬进了共用区，两个板块都要看得见（用户要求）。
                R.check_true("计数行在「看画面」板块仍然显示（共用区）",
                             "hidden" not in (page.get_attribute("#dialogue-count-bar", "class") or ""),
                             page.get_attribute("#dialogue-count-bar", "class") or "")
                R.check_true("T5 切板块没有重新搜（没调 /api/search）",
                             not any(c.startswith("search?") for c in api_calls),
                             str(api_calls[:5]))
                R.check_true("切过去加载了视觉结果",
                             any(c.startswith("empty-assets") for c in api_calls),
                             str(api_calls[:5]))

                # 切回来
                page.click("#tab-dialogue")
                page.wait_for_timeout(1200)
                R.check_true("切回来后「看画面」藏起来了",
                             "hidden" in (page.get_attribute("#vision-view", "class") or ""), "")
                R.check_true("切回来后「搜台词」的计数条回来了",
                             "hidden" not in (page.get_attribute("#dialogue-count-bar", "class") or ""),
                             "")

                # ── S7/S8. 列表和筛选 ──
                R.section("S7/S8. 空镜列表 + 筛选")
                page.click("#tab-vision")
                page.wait_for_timeout(2000)
                rows = page.query_selector_all("#vision-list > div")
                R.check("S7 列表有 3 行（全部）", len(rows), 3)
                txt0 = " ".join(rows[0].inner_text().split()) if rows else ""
                print(f"     第 1 行: {txt0}")
                R.check_true("S7 每行有文件名", ".MOV" in txt0, txt0)
                R.check_true("S7 每行有「有人帧 N/M」", "有人帧" in txt0, txt0)
                R.check_true("S7 每行有空镜/有人标记",
                             ("空镜" in txt0) or ("有人" in txt0), txt0)
                # ⚠️ 测试数据**没有帧集**（帧集要 ffmpeg 抽帧才有），
                #    所以显示「无缩略图」是**正确**行为。
                #    这里断言的是「有缩略图容器」而不是「有 img」——
                #    真有帧集时 img 会在，测那个要另外造帧集。
                R.check_true("S7 每行都有缩略图位置",
                             page.query_selector("#vision-list > div > div") is not None, "")
                R.check_true("S7 没帧集时显示「无缩略图」占位（不显示破图）",
                             "无缩略图" in page.inner_text("#vision-list"), "")

                page.select_option("#vision-filter", "empty")
                page.wait_for_timeout(1500)
                R.check("S8 只有空镜 → 1 行",
                        len(page.query_selector_all("#vision-list > div")), 1)
                page.select_option("#vision-filter", "people")
                page.wait_for_timeout(1500)
                R.check("S8 只有人 → 2 行",
                        len(page.query_selector_all("#vision-list > div")), 2)
                page.select_option("#vision-filter", "all")
                page.wait_for_timeout(1500)
                R.check("S8 全部 → 3 行",
                        len(page.query_selector_all("#vision-list > div")), 3)

                # ── 阶段16 补 4：搜索按钮 / 点缩略图开 QuickTime / 在访达中显示 ──
                #
                # ⚠️ /api/open-asset 和 /api/reveal-asset **必须 mock** ——
                #    真跑的话会在测试机上真的打开 QuickTime / 访达。
                opened: list[str] = []
                revealed: list[str] = []

                def fake_open(route):
                    opened.append(route.request.post_data or "")
                    route.fulfill(status=200, content_type="application/json",
                                  body=json.dumps({"opened": "/x/CAM0001.MOV",
                                                   "app": "quicktime"}))

                def fake_reveal(route):
                    revealed.append(route.request.post_data or "")
                    route.fulfill(status=200, content_type="application/json",
                                  body=json.dumps({"revealed": "/x/CAM0001.MOV",
                                                   "folder": "/x"}))

                page.route("**/api/open-asset", fake_open)
                page.route("**/api/reveal-asset", fake_reveal)

                R.section("阶段34. 搜索框里没有「搜索」按钮 / 按回车搜 / 点缩略图打开 / 在访达中显示")
                # 1. ⚠️ 阶段34：搜索框里的「搜索」按钮**删掉了**（跟主搜索框一样）
                R.check_true("搜索框里没有「搜索」按钮了",
                             page.query_selector(
                                 "#vision-search-form #btn-vision-search") is None, "")
                ph_v = page.get_attribute("#vision-search-input", "placeholder") or ""
                # ⚠️ 阶段39：占位文字改成「输入文件名回车」（用户要求）。
                R.check_true("提示语写着「输入文件名回车」",
                             "输入文件名回车" in ph_v, ph_v)
                api_calls.clear()
                page.fill("#vision-search-input", "CAM0002")
                page.press("#vision-search-input", "Enter")
                page.wait_for_timeout(1600)
                R.check_true("按回车真的发了请求",
                             any(c.startswith("empty-assets") for c in api_calls),
                             str(api_calls[:5]))
                R.check("按回车按文件名筛出 1 行",
                        len(page.query_selector_all("#vision-list > div")), 1)
                page.fill("#vision-search-input", "")
                page.press("#vision-search-input", "Enter")
                page.wait_for_timeout(1600)
                R.check("清空再搜 → 回到 3 行",
                        len(page.query_selector_all("#vision-list > div")), 3)

                # 2. 点缩略图 → 用 QuickTime 打开这个文件
                R.check_true("每行都有缩略图（可点）",
                             page.query_selector(
                                 "#vision-list > div:first-child .btn-thumb") is not None, "")
                opened.clear()
                row_title = page.inner_text(
                    "#vision-list > div:first-child h3").strip()
                page.click("#vision-list > div:first-child .btn-thumb")
                page.wait_for_timeout(900)
                R.check_true("点缩略图调了 /api/open-asset",
                             len(opened) == 1, str(opened))
                if opened:
                    obody = json.loads(opened[0])
                    R.check("open-asset 带的是这一行的文件名",
                            obody.get("path"), row_title)
                    R.check("open-asset 带 t=0（从头开始，后端据此用 QuickTime 打开）",
                            obody.get("t"), 0)
                R.check_true("点缩略图**不会**展开检测详情",
                             len(page.query_selector_all("[data-detail-for]")) == 0,
                             str(page.query_selector_all("[data-detail-for]")))

                # 3. 每行最右边的「在访达中显示」
                R.check_true("每行都有「在访达中显示」按钮",
                             page.query_selector(
                                 "#vision-list > div:first-child .btn-reveal") is not None, "")
                revealed.clear()
                page.click("#vision-list > div:first-child .btn-reveal")
                page.wait_for_timeout(900)
                R.check_true("点「在访达中显示」调了 /api/reveal-asset",
                             len(revealed) == 1, str(revealed))
                if revealed:
                    rbody = json.loads(revealed[0])
                    R.check("reveal-asset 带的是这一行的文件名",
                            rbody.get("path"), row_title)
                R.check_true("点「在访达中显示」**不会**展开检测详情",
                             len(page.query_selector_all("[data-detail-for]")) == 0,
                             str(page.query_selector_all("[data-detail-for]")))

                # ── S9/S10. 检测详情 ──
                R.section("S9/S10. 点行展开检测详情")
                page.query_selector_all("#vision-list > div")[1].click()
                page.wait_for_timeout(1800)
                details = page.query_selector_all("[data-detail-for]")
                R.check("S9 展开出详情块", len(details), 1)
                dtext = " ".join(details[0].inner_text().split()) if details else ""
                print(f"     详情: {dtext}")
                R.check_true("S10 详情里有「第 N 帧」", "第 0 帧" in dtext, dtext)
                R.check_true("S10 详情里有时刻（秒）", "秒" in dtext, dtext)
                R.check_true("S10 详情里有检出个数或「无人」",
                             ("个" in dtext) or ("无人" in dtext), dtext)
                # 再点一次收起
                page.query_selector_all("#vision-list > div")[1].click()
                page.wait_for_timeout(800)
                R.check("S9 再点一次收起", len(page.query_selector_all("[data-detail-for]")), 0)

                # ── S1/S2/S3. 开始检测 + 进度 ──
                R.section("S1/S2/S3. 开始检测 + 进度条")
                R.check_true("S1 有「开始检测」按钮",
                             page.query_selector("#btn-vision-scan") is not None, "")
                # ⚠️ 用 query_selector 而不是 eval_on_selector ——
                #    后者在元素不存在时**抛错**（不是返回 null），
                #    而「元素不存在」正是这里要断言的东西。
                #
                # ⚠️ 阶段16：「开始检测」从板块内部搬到了**工具行**
                #    （#toolbar-vision，在 header 里）——
                #    用户的原话是「最上面一行需要有搜索框，旁边是开始检测」。
                R.check_true("S1 按钮在「看画面」的工具行里",
                             page.query_selector(
                                 "#toolbar-vision #btn-vision-scan") is not None, "")
                R.check_true("「开始检测」跟搜索框在同一行",
                             page.query_selector(
                                 "#vision-search-form ~ #btn-vision-scan") is not None
                             or page.query_selector(
                                 "#toolbar-vision #btn-vision-scan") is not None, "")
                # ⚠️ 阶段36：进度行从**一条**改成**三条**（检测 / 向量 / 人脸各一条）。
                #    所以「进度条在哪儿」现在按 kind 找：
                #      #vt-block-<kind> 那一整块
                #      #vt-bar-<kind>   进度条
                #      #vt-summary-<kind> 统计文字
                #      #vt-pause/-resume/-cancel-<kind> 按钮
                #    整块的显隐用原生 hidden 属性（不是 Tailwind 的 hidden class）。
                R.check_true("S1 进度条默认隐藏",
                             page.is_hidden("#vt-block-vision"), "")
                # ⚠️ 阶段16 补 2：没任务的时候**整个进度行都不出现** ——
                #    「已检测 N / M 个视频…」那一行不再一直挂在搜索框底下。
                R.check_true("S1b 没任务时进度行整个是藏着的",
                             page.is_hidden("#vt-block-vision"), "")
                R.check_true("S1b2 另外两行（向量 / 人脸）也是藏着的",
                             page.is_hidden("#vt-block-vector")
                             and page.is_hidden("#vt-block-face"), "")
                # 阶段16（按用户要求改）：暂停/取消/继续 都在进度那一行里，
                # 但**默认隐藏** —— 用户说「点了开始检测之后才出现」。
                R.check_true("「暂停」按钮在进度行里",
                             page.query_selector("#vt-block-vision #vt-pause-vision")
                             is not None, "")
                R.check_true("「取消」按钮在进度行里",
                             page.query_selector("#vt-block-vision #vt-cancel-vision")
                             is not None, "")
                R.check_true("「继续」按钮在进度行里",
                             page.query_selector("#vt-block-vision #vt-resume-vision")
                             is not None, "")
                # ⚠️ 阶段36：三个任务**各有各的一行**，各有一组按钮 ——
                #    「暂停」不再是一套共用按钮（不然点检测的暂停会停掉向量）。
                R.check_true("向量那一行有自己的一套按钮",
                             page.query_selector("#vt-block-vector #vt-pause-vector")
                             is not None
                             and page.query_selector("#vt-block-vector #vt-cancel-vector")
                             is not None
                             and page.query_selector("#vt-block-vector #vt-resume-vector")
                             is not None, "")
                R.check_true("人脸那一行有自己的一套按钮",
                             page.query_selector("#vt-block-face #vt-pause-face")
                             is not None
                             and page.query_selector("#vt-block-face #vt-cancel-face")
                             is not None
                             and page.query_selector("#vt-block-face #vt-resume-face")
                             is not None, "")

                # 用假接口测「点了会发请求 + 进度条会动」
                api_calls.clear()
                page.route("**/api/vision", lambda route: route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps({"root": str(root), "job_id": 88,
                                     "status": "PENDING", "total": 10,
                                     "vision_env_ready": True})))
                states = [
                    {"job_id": 88, "kind": "vision", "status": "RUNNING",
                     "phase": "vision", "done": 3, "total": 10, "progress": 0.3,
                     "vision_analyzed": 3, "vision_total": 10,
                     "vision_empty": 1, "vision_people": 2, "vision_failed": 0},
                    {"job_id": 88, "kind": "vision", "status": "RUNNING",
                     "phase": "vision", "done": 5, "total": 10, "progress": 0.5,
                     "vision_analyzed": 5, "vision_total": 10,
                     "vision_empty": 2, "vision_people": 3, "vision_failed": 0},
                    {"job_id": 88, "kind": "vision", "status": "DONE",
                     "phase": "vision", "done": 10, "total": 10, "progress": 1.0,
                     "vision_analyzed": 10, "vision_total": 10,
                     "vision_empty": 4, "vision_people": 6, "vision_failed": 0},
                ]
                idx = {"i": 0}

                def fake_job(route):
                    i = min(idx["i"], len(states) - 1)
                    idx["i"] += 1
                    route.fulfill(status=200, content_type="application/json",
                                  body=json.dumps(states[i]))

                page.route("**/api/jobs/88", fake_job)
                page.click("#btn-vision-scan")
                page.wait_for_timeout(1000)
                # ⚠️ 阶段16：点了「开始检测」之后，「暂停」「取消」才出现。
                R.check_true("S2a 点了「开始检测」后「暂停」出现了",
                             page.is_visible("#vt-pause-vision"), "")
                R.check_true("S2a 点了「开始检测」后「取消」出现了",
                             page.is_visible("#vt-cancel-vision"), "")
                R.check_true("S2a 跑着的时候「继续」在「暂停」和「取消」中间"
                             "（阶段19 补：按用户要求一直显示，灰的）",
                             page.is_visible("#vt-resume-vision"), "")
                R.check_true("S2a 跑着的时候「继续」是灰的（没得继续）",
                             page.is_disabled("#vt-resume-vision"), "")
                R.check_true("S2a 点了「开始检测」后进度行出现了",
                             page.is_visible("#vt-block-vision"), "")
                # ⚠️ 阶段16 补 2：进度行里的统计（**趁任务还跑着的时候**看 ——
                #    跑完之后进度行整个收起来，统计会变成「查库」的那份）。
                ptext = " ".join((page.inner_text("#vt-summary-vision") or "").split())
                print(f"     进度文字: {ptext}")
                #    格式：「已检测 N / M 个视频 · 空镜 X 个 · 含人物 Y 个 · 还剩 Z 个没检测」
                R.check_true("S3 进度文字有「已检测 N / M 个视频」",
                             "已检测" in ptext and "个视频" in ptext, ptext)
                R.check_true("S3 进度文字有「空镜」「含人物」",
                             ("空镜" in ptext) and ("含人物" in ptext), ptext)
                R.check_true("S3 进度文字有「还剩 N 个没检测」",
                             "没检测" in ptext, ptext)
                page.wait_for_timeout(2500)
                R.check_true("S2 点了「开始检测」发出 POST /api/vision",
                             "vision" in api_calls, str(api_calls))
                # ⚠️ 只数**点击之后**的刷新 ——
                #    切板块时的那次 loadVisualAssets 在 api_calls.clear() 之前，
                #    不该算进来。
                R.check_true("S4 完成后列表刷新了",
                             api_calls.count("empty-assets") >= 1, str(api_calls))
                R.check_true("S4b 任务结束后「暂停」「取消」又藏起来了",
                             page.is_hidden("#vt-block-vision"), "")

                # ── S5/S6/S7. 暂停 → 继续 ──
                #
                # ⚠️ 这段专门测用户最后提的需求：
                #    点「暂停」→ 任务停在断点 → 出现「继续」→
                #    点「继续」→ 从断点接着跑（同一个任务，不新建）。
                R.section("S5/S6/S7. 暂停 → 继续（断点处接着跑）")
                api_calls.clear()
                # 新的假任务：先跑着，然后被暂停。
                page.route("**/api/vision", lambda route: route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps({"root": str(root), "job_id": 99,
                                     "status": "PENDING", "total": 10,
                                     "vision_env_ready": True})))
                # 状态机：用标志位驱动，不用「第几次轮询」——
                # 用次数的话，「点暂停」之前轮询了几次全看运气
                # （实测：第二次轮询就返回 PAUSED，
                #   点「暂停」时按钮已经换成「继续」了，点不到）。
                # 标志位模拟真实行为：点了暂停 → worker 下一轮才真的停。
                pstate = {"v": "run", "done": 4}

                def fake_pjob(route):
                    if pstate["v"] == "paused":
                        body = {"job_id": 99, "kind": "vision", "status": "PAUSED",
                                "phase": "vision", "done": 6, "total": 10,
                                "progress": 0.6, "vision_analyzed": 222,
                                "vision_total": 501, "vision_empty": 48,
                                "vision_people": 41, "vision_failed": 0}
                    else:
                        pstate["done"] += 1
                        body = {"job_id": 99, "kind": "vision", "status": "RUNNING",
                                "phase": "vision", "done": pstate["done"],
                                "total": 10, "progress": pstate["done"] / 10,
                                "vision_analyzed": pstate["done"],
                                "vision_total": 10, "vision_empty": 2,
                                "vision_people": 2, "vision_failed": 0}
                    route.fulfill(status=200, content_type="application/json",
                                  body=json.dumps(body))

                page.route("**/api/jobs/99", fake_pjob)

                def fake_pause(route):
                    pstate["v"] = "paused"
                    route.fulfill(status=200, content_type="application/json",
                                  body=json.dumps({"job_id": 99, "status": "RUNNING",
                                                   "requested": True}))

                page.route("**/api/jobs/99/pause", fake_pause)

                def fake_resume(route):
                    pstate["v"] = "run"
                    route.fulfill(status=200, content_type="application/json",
                                  body=json.dumps({"job_id": 99, "status": "PENDING"}))

                page.route("**/api/jobs/99/resume", fake_resume)
                page.click("#btn-vision-scan")
                page.wait_for_timeout(1200)
                R.check_true("S5 「暂停」可见",
                             page.is_visible("#vt-pause-vision"), "")
                page.click("#vt-pause-vision")
                page.wait_for_timeout(1800)
                R.check_true("S5 点暂停发出 POST /api/jobs/99/pause",
                             "jobs/99/pause" in api_calls, str(api_calls))
                R.check_true("S6 暂停后「继续」出现了",
                             page.is_visible("#vt-resume-vision"), "")
                R.check_true("S6 暂停后「暂停」变灰（阶段19 补：位置不变，"
                             "写在「已暂停」）",
                             page.is_disabled("#vt-pause-vision"), "")
                R.check_true("S6 暂停后「继续」可点",
                             not page.is_disabled("#vt-resume-vision"), "")
                R.check_true("S6 暂停后「取消」还在（可以放弃这次）",
                             page.is_visible("#vt-cancel-vision"), "")

                # ── 阶段16 补 2：暂停提示行 ──
                #
                # ⚠️ 用户要的格式：
                #   「上次检测没跑完。整个项目已检测 222/501 个视频（44%），
                #     其中 空镜 48 个 · 含人物 41 个。
                #     点「继续」可以接着跑 —— 做过的那部分不会重做。」
                R.section("S5b. 暂停后下面出现提示行（阶段16 补 2）")
                note = " ".join((page.inner_text("#vt-note-vision") or "").split())
                print(f"     提示行: {note}")
                R.check_true("S5b 提示行出现了",
                             page.is_visible("#vt-note-vision"), "")
                R.check_true("S5b 提示行说「上次检测没跑完」",
                             "上次检测没跑完" in note, note)
                R.check_true("S5b 提示行有项目级进度「已检测 222/501 个视频（44%）」",
                             "222/501" in note and "44%" in note, note)
                R.check_true("S5b 提示行有「空镜 48 个 · 含人物 41 个」",
                             "空镜 48" in note and "含人物 41" in note, note)
                R.check_true("S5b 提示行说「点「继续」可以接着跑」",
                             "点「继续」可以接着跑" in note, note)
                # 提示行在进度行**下面**
                # ⚠️ 阶段36：提示行现在在 .vt-block 里面（进度行 .vt-row 下面），
                #    所以比的是 .vt-row 的位置，不是整个 block。
                row_box = page.query_selector("#vt-block-vision .vt-row").bounding_box()
                note_box = page.query_selector("#vt-note-vision").bounding_box()
                R.check_true("S5b 提示行在进度行下面",
                             row_box is not None and note_box is not None
                             and note_box["y"] > row_box["y"],
                             f"row={row_box} note={note_box}")

                # 点「继续」→ 应该 POST /resume，且**不新建任务**。
                api_calls.clear()
                page.click("#vt-resume-vision")
                page.wait_for_timeout(1200)
                R.check_true("S7 点「继续」发出 POST /api/jobs/99/resume",
                             "jobs/99/resume" in api_calls, str(api_calls))
                R.check_true("S7 「继续」没有新建任务（没再发 /api/vision）",
                             "vision" not in api_calls, str(api_calls))
                R.check_true("S7 「继续」之后「暂停」又回来了",
                             page.is_visible("#vt-pause-vision"), "")
                R.check_true("S7b 「继续」之后提示行收起来了（过时了）",
                             page.is_hidden("#vt-note-vision"), "")

                # ── H1/H2. 不打架 ──
                R.section("H1/H2. 没有 JS 报错 / 失败请求")
                errors = [e for e in errors if "/api/vision" not in e]
                failed = [f for f in failed if "/api/vision" not in f]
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
