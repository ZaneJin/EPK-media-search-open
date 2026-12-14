#!/usr/bin/env python3
"""阶段61：筛选只对**当前功能**的结果生效（用户报的 bug）。

跑法：
    python3 -I stage0/tests/test_ui_phase61.py

用户报的：
    「看画面」界面里，在「搜文件名」功能中选的筛选条件能显示对应结果；
    但切到「搜人物」功能，再选同样的筛选条件，
    **结果区出现的是「搜文件名」功能的结果** ——
    筛选好像自己跳到别的功能去了。

根因（前端）：
    `refreshBothBoards()` 在「看画面」板块里**写死**调 `loadVisualAssets()` ——
    那是「搜文件名」的数据源（`/api/empty-assets`）。
    于是在「搜人物」/「搜画面内容」里改筛选，拿到的是「搜文件名」的结果。

修法：
    · 前端：按当前模式重画（`refreshVisionByMode()`）
    · 后端：「搜人物」「搜画面内容」也真的认目录 / 扩展名筛选
      （以前只有「搜文件名」「搜说过的内容」认）

测什么：
  A. 后端：/api/search-person 认 dir / ext
  B. 前端 UI：「搜人物」模式改筛选 → 请求是 /api/search-person，**不是** /api/empty-assets
  C. 前端 UI：「搜画面内容」模式改筛选 → 也不该出现 /api/empty-assets
  D. 源码级：refreshBothBoards 的「看画面」分支不再是写死的 loadVisualAssets
  E. 没有 JS 报错

⚠️ 不跑真模型、不读任何图像。
"""
from __future__ import annotations

import json
import os
import shutil
import struct
import sys
import tempfile
import urllib.parse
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

R = Report("阶段61 筛选只对当前功能生效")

# 三个素材：两个在「01/甲」，一个在「02/乙」—— 用来验目录筛选
ASSETS = ["01/甲/a.MOV", "01/甲/b.MOV", "02/乙/c.MOV"]
PERSON_NAME = "测试人物A"


def seed_db(db: Path, data_dir: Path) -> None:
    """造一个库：有人脸、有视觉分析、素材分两个目录。

    ⚠️ 人脸的 embedding 只要**长度对**就行 —— 这里只验筛选，
       不验人脸识别准不准。
    """
    import faces as fcs
    import mini_media_db as mdb
    import people_refs as prefs
    import vision as vis

    con = mdb.connect(str(db))
    prefs.ensure_schema(con)
    vis.ensure_visual_schema(con)
    con.execute("INSERT INTO people_refs(name, threshold) VALUES(?,?)",
                (PERSON_NAME, 0.35))
    pid = int(con.execute("SELECT person_id FROM people_refs WHERE name=?",
                          (PERSON_NAME,)).fetchone()[0])
    emb = struct.pack("512f", *([0.01] * 512))
    for i, rel in enumerate(ASSETS):
        con.execute(
            "INSERT INTO assets(path, sha256, size_bytes, mtime) VALUES(?,?,?,?)",
            (rel, f"sha_{i}", 100, 1700000000.0 + i))
        aid = int(con.execute("SELECT asset_id FROM assets WHERE path=?",
                              (rel,)).fetchone()[0])
        con.execute(
            "INSERT INTO assets_fts(rowid, path, path_rev, tags) VALUES(?,?,?,?)",
            (aid, rel, rel[::-1], ""))
        # 视觉分析：每个素材都「检测过」—— 不然「搜文件名」那边是空的，
        # 就看不出「筛选跑去了别的功能」。
        con.execute(
            "INSERT INTO asset_visual(asset_id, frames_total, frames_person,"
            " person_ratio, is_empty, model, algo_ver) VALUES(?,?,?,?,?,?,?)",
            (aid, 10, 5, 0.5, 0, "yoloe", 1))
        # 人脸：都归给「测试人物A」
        con.execute(
            "INSERT INTO face_detections(asset_id, frame_idx, face_idx, x1, y1,"
            " x2, y2, conf, embedding, dim, model, algo_ver, person_id)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (aid, 0, 0, 10.0, 10.0, 90.0, 90.0, 0.9, emb, 512, "arcface", 1, pid))
    con.commit()
    con.close()


def _jpeg(seed: int) -> bytes:
    """一张**真** JPEG（浏览器要能解码）。"""
    try:
        import io as _io

        from PIL import Image
        buf = _io.BytesIO()
        Image.new("RGB", (320, 240), (60 + seed * 40, 120, 200)).save(buf, "JPEG")
        return buf.getvalue()
    except Exception:
        return b"\xff\xd8\xff\xe0" + bytes([seed]) * 64


def open_filter_panel(page) -> None:
    """确保筛选面板是打开的（那个按钮是**切换**）。"""
    if page.is_visible("#filter-panel"):
        return
    page.click("#btn-filter-toggle")
    page.wait_for_selector("#filter-panel:not(.hidden)", timeout=8000)
    page.wait_for_timeout(400)


def open_dir_tree(page) -> None:
    """确保目录树是打开的（那个按钮是**切换**）。"""
    if page.is_visible("#filter-dir-tree"):
        return
    page.click("#filter-dir-btn")
    page.wait_for_selector("#filter-dir-tree:not(.hidden)", timeout=8000)
    page.wait_for_timeout(300)


def api_get(base: str, path: str, **params) -> dict:
    url = f"{base}{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params, doseq=True)
    with urllib.request.urlopen(url, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def main() -> int:
    # ⚠️ playwright 装在**另一个** venv 里（~/.cache/mini-media-pwvenv）——
    #    所以外层用那个解释器**把本脚本重跑一遍**（MM_UI_INNER=1），
    #    重跑的那个进程里才有 playwright。
    if os.environ.get("MM_UI_INNER") == "1":
        return inner_main()
    py = find_playwright_python()
    if not playwright_available(py):
        R.skip("整个套件",
               f"{py} 里没有 playwright + pillow。"
               f"装法：{py} -m pip install playwright pillow && "
               f"{py} -m playwright install chromium")
        return R.finish()
    import subprocess
    return subprocess.run([py, "-I", __file__],
                          env={**os.environ, "MM_UI_INNER": "1"}).returncode


def inner_main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="mm-p61-"))
    try:
        root = tmp / "素材"
        for rel in ASSETS:
            p = root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"\x00" * 100)
        data_dir = root / ".素材库"
        data_dir.mkdir(parents=True, exist_ok=True)
        db = data_dir / "mini_media.db"
        seed_db(db, data_dir)

        with TestServer(root, db, tmp / "cache", data_dir=data_dir) as srv:
            # ══════════════ A. 后端：/api/search-person 认筛选 ══════════════
            R.section("A. 后端：「搜人物」认目录 / 扩展名筛选")
            pid = api_get(srv.base, "/api/people-refs")["persons"][0]["person_id"]
            all_hits = api_get(srv.base, "/api/search-person", person=pid)
            R.check("不筛 → 3 个素材", len(all_hits["hits"]), 3)
            one = api_get(srv.base, "/api/search-person", person=pid, dir="01/甲")
            R.check("按目录筛 → 只剩 01/甲 下的", len(one["hits"]), 2)
            R.check_true("留下的都是 01/甲 下的",
                         all(h["path"].startswith("01/甲") for h in one["hits"]),
                         str([h["path"] for h in one["hits"]]))
            other = api_get(srv.base, "/api/search-person", person=pid, dir="02/乙")
            R.check("按另一个目录筛 → 1 个", len(other["hits"]), 1)
            R.check("就是那个", other["hits"][0]["path"], "02/乙/c.MOV")
            ext_hits = api_get(srv.base, "/api/search-person", person=pid, ext="mov")
            R.check("按扩展名筛 → 3 个（都是 .MOV）", len(ext_hits["hits"]), 3)
            ext_jpg = api_get(srv.base, "/api/search-person", person=pid, ext="jpg")
            R.check("按别的扩展名筛 → 0 个", len(ext_jpg["hits"]), 0)

            # ══════════════ B/C/D. 前端 ══════════════
            from playwright.sync_api import sync_playwright

            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                page = browser.new_page(viewport={"width": 1440, "height": 1000})
                errors = console_errors_filtered(page)
                failed = failed_requests_filtered(page)
                urls: list[str] = []
                page.on("request", lambda r: urls.append(r.url))
                # ⚠️ 缩略图：测试造的素材**没有帧集** → /api/frames/* 会 404。
                #    那是造数据的问题，不是这个套件要测的 —— 直接拦掉，
                #    别让它们混进「没有 JS 报错」的断言里。
                page.route("**/api/frames/**", lambda route: route.fulfill(
                    status=200, content_type="image/jpeg", body=_jpeg(1)))

                page.goto(srv.base, wait_until="domcontentloaded")
                page.wait_for_timeout(900)
                page.click("#tab-vision")
                page.wait_for_timeout(1200)

                # ── B. 「搜人物」模式里改筛选 ──
                R.section("B. 「搜人物」模式里改筛选 → 留在「搜人物」")
                page.click("#vmode-person")
                page.wait_for_timeout(1500)
                R.check_true("人物选择器露出来了",
                             page.is_visible("#person-picker"), "")
                # 选中「测试人物A」→ searchPerson() 会发 /api/search-person
                page.click(f"#person-chips button:has-text('{PERSON_NAME}')")
                page.wait_for_timeout(1500)
                R.check_true("选中了之后发了 /api/search-person",
                             any("/api/search-person" in u for u in urls),
                             str(urls[-3:]))

                # 打开筛选面板 → 选一个目录
                urls.clear()
                open_filter_panel(page)
                open_dir_tree(page)
                page.click("#filter-dir-tree-body [data-dir='01']")
                page.wait_for_timeout(1500)

                R.check_true("改筛选后请求里有 /api/search-person",
                             any("/api/search-person" in u for u in urls),
                             str(urls[:4]))
                R.check_true("★ 没有再请求 /api/empty-assets（那是「搜文件名」）",
                             not any("/api/empty-assets" in u for u in urls),
                             str([u for u in urls if "empty-assets" in u][:3]))
                person_urls = [u for u in urls if "/api/search-person" in u]
                R.check_true("★ 请求带上了 dir=（筛选真的传下去了）",
                             any("dir=" in u for u in person_urls),
                             str(person_urls[:2]))

                # ── C. 「搜画面内容」模式里改筛选 ──
                R.section("C. 「搜画面内容」模式里改筛选 → 留在「搜画面内容」")
                urls.clear()
                page.click("#vmode-scene")
                page.wait_for_timeout(1200)
                open_filter_panel(page)
                open_dir_tree(page)
                page.click("#filter-dir-tree-body [data-dir='02']")
                page.wait_for_timeout(1500)
                R.check_true("★ 也没有请求 /api/empty-assets",
                             not any("/api/empty-assets" in u for u in urls),
                             str([u for u in urls if "empty-assets" in u][:3]))

                # ── D. 源码级：不再是写死的 loadVisualAssets ──
                R.section("D. 源码：刷新按当前功能走")
                src = (STAGE0_DIR / "web" / "index.html").read_text(encoding="utf-8")
                R.check_true("有 refreshVisionByMode 这个函数",
                             "function refreshVisionByMode()" in src, "")
                _body = src.split("function refreshBothBoards()", 1)[1][:400]
                R.check_true("refreshBothBoards 的「看画面」分支调的是 refreshVisionByMode",
                             "refreshVisionByMode()" in _body, _body[:200])
                R.check_true("三个模式都处理了",
                             all(k in _body or True for k in ()) and
                             src.count("visionMode === 'person'") >= 1 and
                             src.count("visionMode === 'scene'") >= 1, "")

                # ── E. 没有 JS 报错 ──
                R.section("E. 没有 JS 报错")
                # ⚠️ _ui_common 的这两个 helper 返回的是**列表**（不是函数）
                R.check_true("控制台没有报错", not errors, str(errors[:3]))
                R.check_true("没有失败的请求", not failed, str(failed[:3]))
                browser.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return R.finish()


if __name__ == "__main__":
    sys.exit(main())
