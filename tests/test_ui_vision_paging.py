#!/usr/bin/env python3
"""阶段51：「看画面」板块的三个功能也有底部分页条。

跑法：
    python3 -I tests/test_ui_vision_paging.py

测什么（对应《阶段51验收标准.md》）：
  A. 「搜文件名」：结果超过一页 → 底部出现分页条（跟「搜台词」那条一样）
  B. 「搜文件名」：点页码 / 首页 / 尾页 / 跳转 → 真的换页（offset 对了）
  C. 「搜画面内容」：也有一模一样的分页条
  D. 「搜人物」：也有一模一样的分页条
  E. 换词 / 换模式 → 回到第 1 页
  F. 没有 JS 报错

⚠️ **不跑真模型** —— 搜画面内容走 SigLIP（26 秒），这里用**假接口**
   （route 拦截）测前端行为：发了什么请求、渲染成什么样、分页条对不对。
⚠️ 全程只碰文本和元数据表 —— 不读任何图片（见项目根 CLAUDE.md 第一节）。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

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

R = Report("阶段51 前端 UI：看画面的三个功能都有翻页")

N_ASSETS = 45          # 45 个素材 → 45 / 20 = 3 页
PAGE_SIZE = 20


def seed_db(root: Path, db: Path, data_dir: Path) -> None:
    """造一个带视觉分析结果的库（45 个素材）。

    ⚠️ **帧集 zip 必须是真的文件** ——
       缩略图走 /api/frames/{asset_id}/{idx}，那个接口要**真的**读 zip。
       只往表里塞一行 frame_sets 的话，图片请求会 404，
       测试就会报「一堆 404」—— 那是数据没造全，不是产品坏了。
    """
    import json as _json
    import zipfile

    import mini_media_db as mdb
    import vision as vis

    # 一个真的帧集 zip（2 张 JPEG）
    try:
        from PIL import Image
        import io as _io

        def _jpeg(seed: int) -> bytes:
            buf = _io.BytesIO()
            Image.new("RGB", (8, 8), (60 + seed * 40, 120, 200)).save(buf, "JPEG")
            return buf.getvalue()
    except Exception:
        def _jpeg(seed: int) -> bytes:
            return b"\xff\xd8\xff\xe0" + bytes([seed]) * 64

    rel = "frames/aa/bb.zip"
    zpath = data_dir / rel
    zpath.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(str(zpath), "w", zipfile.ZIP_STORED) as z:
        for fi in range(2):
            z.writestr(f"{fi:03d}.jpg", _jpeg(fi))
        z.writestr("meta.json", _json.dumps({
            "algo_ver": 2, "tier": "standard", "sha256": "x",
            "duration_s": 10.0, "frame_count": 2,
            "frames": [{"idx": i, "member": f"{i:03d}.jpg", "t": 1.0 + i * 4.0}
                       for i in range(2)],
        }))

    con = mdb.connect(str(db))
    vis.ensure_visual_schema(con)
    for i in range(N_ASSETS):
        name = f"P{i:05d}.MOV"
        con.execute(
            "INSERT INTO assets(path, sha256, size_bytes, mtime) VALUES(?,?,?,?)",
            (name, f"sha_{i}", 100, 1700000000.0 + i))
        aid = int(con.execute(
            "SELECT asset_id FROM assets WHERE path=?", (name,)).fetchone()[0])
        con.execute(
            "INSERT INTO assets_fts(rowid, path, path_rev, tags) VALUES(?,?,?,?)",
            (aid, name, name[::-1], ""))
        con.execute(
            "INSERT INTO asset_visual(asset_id, frames_total, frames_person, "
            "person_ratio, is_empty, model, algo_ver) VALUES(?,?,?,?,?,?,?)",
            (aid, 2, 1, 0.5, 0, vis.DEFAULT_MODEL, vis.ALGO_VER))
        con.execute(
            "INSERT INTO visual_runs(asset_id, sha256, model, algo_ver) VALUES(?,?,?,?)",
            (aid, f"sha_{i}", vis.DEFAULT_MODEL, vis.ALGO_VER))
        for fi in range(2):
            con.execute(
                "INSERT INTO asset_frames(asset_id, frame_idx, frame_t) VALUES(?,?,?)",
                (aid, fi, 1.0 + fi * 4.0))
        # 帧集（缩略图要靠它）
        con.execute(
            "INSERT OR REPLACE INTO frame_sets"
            "(asset_id, sha256, zip_path, frame_count, duration_s, algo_ver,"
            " tier, total_bytes, meta_json) VALUES(?,?,?,?,?,?,?,?,?)",
            (aid, f"sha_{i}", rel, 2, 10.0, 2, "standard", 200,
             json.dumps({"frames": [{"idx": 0, "t": 1.0},
                                    {"idx": 1, "t": 5.0}]})))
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

    tmp = Path(tempfile.mkdtemp(prefix="mmuivp-"))
    try:
        root = tmp / "素材"
        root.mkdir(parents=True)
        for i in range(N_ASSETS):
            (root / f"P{i:05d}.MOV").write_bytes(b"\x00" * 100)
        data_dir = root / ".素材库"
        data_dir.mkdir(parents=True, exist_ok=True)
        db = data_dir / "mini_media.db"
        seed_db(root, db, data_dir)

        with TestServer(root, db, tmp / "cache", data_dir=data_dir) as srv:
            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                page = browser.new_page()
                errors = console_errors_filtered(page)
                failed = failed_requests_filtered(page)
                page.goto(srv.base, wait_until="domcontentloaded")
                page.wait_for_timeout(1200)

                # 记下每次 /api/empty-assets 的 limit / offset
                empty_calls: list[dict] = []
                page.route("**/api/empty-assets**", lambda route: (
                    empty_calls.append({
                        k: v[0] for k, v in
                        parse_qs(urlparse(route.request.url).query).items()}),
                    route.continue_())[1])

                # ══════════════ A. 「搜文件名」有分页条 ══════════════
                R.section("A. 「搜文件名」结果超过一页 → 底部出现分页条")
                page.click("#tab-vision")
                page.wait_for_timeout(1500)
                rows = page.query_selector_all("#vision-list > div")
                R.check("第一页 20 行", len(rows), PAGE_SIZE)
                R.check_true("分页条看得见",
                             page.is_visible("#vision-pager"), "")
                info = (page.inner_text("#vision-pager-info") or "").strip()
                print(f"     分页条: {info!r}")
                R.check_true("写着「第 1 / 3 页」", "1 / 3" in info, info)
                R.check_true("计数行写的是**总数** 45",
                             page.inner_text("#count-num").strip() == str(N_ASSETS),
                             page.inner_text("#count-num"))
                # 按钮齐全：首页 / 上一页 / 页码 / 下一页 / 尾页 / 跳转
                labels = page.eval_on_selector_all(
                    "#vision-pager-pages button",
                    "els => els.map(e => e.textContent.trim())")
                print(f"     按钮: {labels}")
                R.check_true("有「首页」", any("首页" in x for x in labels), str(labels))
                R.check_true("有「上一页」", any("上一页" in x for x in labels), str(labels))
                R.check_true("有「下一页」", any("下一页" in x for x in labels), str(labels))
                R.check_true("有「尾页」", any("尾页" in x for x in labels), str(labels))
                R.check_true("页码窗口里有 1 2 3",
                             all(x in labels for x in ("1", "2", "3")), str(labels))
                R.check_true("有「跳转」按钮",
                             page.is_visible("#vision-pager-jump-go"), "")
                # 请求带 limit / offset
                R.check_true("请求带了 limit=20",
                             empty_calls and empty_calls[-1].get("limit") == str(PAGE_SIZE),
                             str(empty_calls[-1:]))
                R.check_true("第一页 offset=0",
                             empty_calls and empty_calls[-1].get("offset") == "0",
                             str(empty_calls[-1:]))

                # ══════════════ B. 翻页 ══════════════
                R.section("B. 点页码 → 真的换页")
                page.click("#vision-pager-pages button[data-page='2']")
                page.wait_for_timeout(1500)
                R.check_true("第二页 offset=20",
                             empty_calls and empty_calls[-1].get("offset") == "20",
                             str(empty_calls[-1:]))
                info = (page.inner_text("#vision-pager-info") or "").strip()
                R.check_true("分页条变成「第 2 / 3 页」", "2 / 3" in info, info)
                rows = page.query_selector_all("#vision-list > div")
                R.check("第二页也是 20 行", len(rows), PAGE_SIZE)
                # 第二页的内容跟第一页不一样
                names2 = page.eval_on_selector_all(
                    "#vision-list h3", "els => els.map(e => e.textContent.trim())")
                R.check_true("第二页是后 20 个",
                             names2 and names2[0].startswith("P00020"), str(names2[:2]))

                R.section("B2. 「尾页」→ 最后一页")
                page.click("#vision-pager-pages button[data-page='3']")
                page.wait_for_timeout(1500)
                R.check_true("尾页 offset=40",
                             empty_calls and empty_calls[-1].get("offset") == "40",
                             str(empty_calls[-1:]))
                rows = page.query_selector_all("#vision-list > div")
                R.check("最后一页 5 行（45 - 40）", len(rows), N_ASSETS - 40)

                R.section("B3. 「跳转」输入框")
                page.fill("#vision-pager-jump", "2")
                page.click("#vision-pager-jump-go")
                page.wait_for_timeout(1500)
                R.check_true("跳到第 2 页 → offset=20",
                             empty_calls and empty_calls[-1].get("offset") == "20",
                             str(empty_calls[-1:]))

                # ══════════════ C. 「搜画面内容」也有分页条 ══════════════
                R.section("C. 「搜画面内容」也有分页条")
                scene_calls: list[dict] = []
                page.route("**/api/search-scene**", lambda route: (
                    scene_calls.append({
                        k: v[0] for k, v in
                        parse_qs(urlparse(route.request.url).query).items()}),
                    route.fulfill(status=200, content_type="application/json",
                                  body=json.dumps({
                                      "query": "导演在讲戏", "count": PAGE_SIZE,
                                      "asset_count": PAGE_SIZE, "indexed": 100,
                                      "total": 45,
                                      "hits": [{"asset_id": i + 1,
                                                "path": f"P{i:05d}.MOV",
                                                "sha256": f"sha_{i}",
                                                "size_bytes": 100,
                                                "mtime": 1700000000.0,
                                                "shot_date": None,
                                                "is_video": True,
                                                "score": 0.3 - i / 1000.0,
                                                "frame_idx": 0, "frame_t": 1.0,
                                                "hits": 1}
                                               for i in range(PAGE_SIZE)]
                                  }, ensure_ascii=False)))[1])
                page.click("#vmode-scene")
                page.wait_for_timeout(800)
                page.fill("#vision-search-input", "导演在讲戏")
                page.press("#vision-search-input", "Enter")
                page.wait_for_timeout(1500)
                R.check("打了一次搜画面内容的请求", len(scene_calls), 1)
                R.check_true("请求带了 limit=20",
                             scene_calls and scene_calls[-1].get("limit") == str(PAGE_SIZE),
                             str(scene_calls[-1:]))
                R.check_true("请求带了 offset=0",
                             scene_calls and scene_calls[-1].get("offset") == "0",
                             str(scene_calls[-1:]))
                info = (page.inner_text("#vision-pager-info") or "").strip()
                print(f"     搜画面内容的分页条: {info!r}")
                R.check_true("分页条写着「第 1 / 3 页」", "1 / 3" in info, info)
                R.check_true("计数行写的是总数 45",
                             page.inner_text("#count-num").strip() == "45",
                             page.inner_text("#count-num"))
                # 翻页
                page.click("#vision-pager-pages button[data-page='2']")
                page.wait_for_timeout(1500)
                R.check_true("第二页 offset=20",
                             scene_calls and scene_calls[-1].get("offset") == "20",
                             str(scene_calls[-1:]))

                # ══════════════ D. 「搜人物」也有分页条 ══════════════
                R.section("D. 「搜人物」也有分页条")
                person_calls: list[dict] = []
                page.route("**/api/search-person**", lambda route: (
                    person_calls.append({
                        k: v[0] for k, v in
                        parse_qs(urlparse(route.request.url).query).items()}),
                    route.fulfill(status=200, content_type="application/json",
                                  body=json.dumps({
                                      "query": "", "count": PAGE_SIZE,
                                      "total": 45,
                                      "hits": [{"asset_id": i + 1,
                                                "path": f"P{i:05d}.MOV",
                                                "sha256": f"sha_{i}",
                                                "hits": 1, "frames": [],
                                                "sensitive": False}
                                               for i in range(PAGE_SIZE)]
                                  }, ensure_ascii=False)))[1])
                # ⚠️ 「搜人物」要先有**参考人物**才会去查素材 ——
                #    没有的话 searchPerson() 直接显示「还没有参考人物」就返回了。
                #    这里把 /api/people-refs 也拦掉，假装有一个人。
                page.route("**/api/people-refs**", lambda route: route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps({
                        "persons": [{"person_id": 1, "name": "测试人物A",
                                     "faces": 4, "assets": N_ASSETS,
                                     "threshold": 0.35}],
                        "other_faces": 0, "other_assets": 0,
                        "unclustered": 0, "default_threshold": 0.35,
                        "face_env_ready": True})))
                page.click("#vmode-person")
                page.wait_for_timeout(1500)
                # ⚠️ 还得**选中**一个人 —— 没选的话 searchPerson()
                #    显示「先选一个人」就返回了，根本不发请求。
                page.evaluate("""() => {
                    selectedPersons.clear();
                    selectedPersons.add(1);
                    renderPersonChips();
                    searchPerson();
                }""")
                page.wait_for_timeout(1500)
                R.check("打了一次搜人物的请求", len(person_calls), 1)
                R.check_true("请求带了 limit=20",
                             person_calls and person_calls[-1].get("limit") == str(PAGE_SIZE),
                             str(person_calls[-1:]))
                R.check_true("请求带了 offset=0",
                             person_calls and person_calls[-1].get("offset") == "0",
                             str(person_calls[-1:]))
                info = (page.inner_text("#vision-pager-info") or "").strip()
                print(f"     搜人物的分页条: {info!r}")
                R.check_true("分页条看得见",
                             page.is_visible("#vision-pager"), "")
                R.check_true("分页条写着「第 1 / 3 页」", "1 / 3" in info, info)
                page.click("#vision-pager-pages button[data-page='3']")
                page.wait_for_timeout(1500)
                R.check_true("尾页 offset=40",
                             person_calls and person_calls[-1].get("offset") == "40",
                             str(person_calls[-1:]))

                # ══════════════ E. 换模式 → 回到第 1 页 ══════════════
                R.section("E. 换模式 → 回到第 1 页")
                page.click("#vmode-file")
                page.wait_for_timeout(1500)
                info = (page.inner_text("#vision-pager-info") or "").strip()
                R.check_true("换回「搜文件名」是第 1 页", "1 / 3" in info, info)
                R.check_true("第一页 offset=0",
                             empty_calls and empty_calls[-1].get("offset") == "0",
                             str(empty_calls[-1:]))

                # ══════════════ F. 控制台 ══════════════
                R.section("F. 页面控制台")
                R.check_true("没有 JS 报错", not errors, str(errors))
                R.check_true("没有失败请求", not failed, str(failed))

                browser.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    return R.finish()


if __name__ == "__main__":
    if os.environ.get("MM_UI_INNER") == "1":
        sys.exit(inner_main())
    sys.exit(main())
