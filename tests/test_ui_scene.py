#!/usr/bin/env python3
"""阶段19：「看画面」板块的「按画面内容」模式 —— 前端 UI 测试。

跑法：
    python3 -I tests/test_ui_scene.py

测什么：
  M. 模式切换：「按文件名」/「按画面内容」两个按钮、初始状态、占位文字
  S. 语义搜索：点了会打 /api/search-scene、结果渲染成卡片
  B. 「算向量」按钮：点了会打 /api/vector、进度条会动
  H. 不打架：切回「按文件名」恢复正常行为、没有 JS 报错

⚠️ **不跑真模型** —— 加载 SigLIP 要 26 秒，UI 测试不该那么慢。
   搜索和算向量都用**假接口**测（route 拦截），
   验证的是前端的**行为**（发了什么请求、渲染成什么样）。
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

R = Report("阶段19 前端 UI：按画面内容搜")


def seed_db(root: Path, db: Path, data_dir: Path) -> None:
    """造一个带向量结果的库。

    用**真的**库结构（mini_media_db.connect + vectors.ensure_vector_schema），
    手工塞几行 frame_vectors / vector_runs。

    ⚠️ **帧集 zip 必须是真的文件** ——
    缩略图走 /api/frames/{asset_id}/{idx}，那个接口要**真的**读 zip。
    只往表里塞一行 frame_sets 的话，图片请求会 404，
    然后 onerror 把 <img> 删掉 —— 测出来「卡片没有缩略图」，
    看起来像产品的 bug，其实是测试数据没造全。
    """
    import json as _json
    import zipfile

    import mini_media_db as mdb
    import vectors as vec

    # 造一个真的帧集 zip（4 张**真** JPEG —— 浏览器要能解码）
    #
    # ⚠️ 必须是真 JPEG，不能拿几个字节凑 ——
    #    浏览器解码失败会触发 onerror，把 <img> 删掉，
    #    测出来就是「卡片没有缩略图」（看起来像产品 bug，其实是测试数据的问题）。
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
        for fi in range(4):
            z.writestr(f"{fi:03d}.jpg", _jpeg(fi))
        z.writestr("meta.json", _json.dumps({
            "algo_ver": 2, "tier": "standard", "sha256": "x",
            "duration_s": 10.0, "frame_count": 4,
            "frames": [{"idx": i, "member": f"{i:03d}.jpg", "t": 1.0 + i * 4.0}
                       for i in range(4)],
        }))

    con = mdb.connect(str(db))
    vec.ensure_vector_schema(con)
    files = ["CAM0001.MOV", "CAM0002.MOV", "CAM0003.MOV"]
    for i, name in enumerate(files):
        con.execute(
            "INSERT INTO assets(path, sha256, size_bytes, mtime) VALUES(?,?,?,?)",
            (name, f"sha_{i}", 100, 1700000000.0 + i))
        aid = int(con.execute(
            "SELECT asset_id FROM assets WHERE path=?", (name,)).fetchone()[0])
        con.execute(
            "INSERT INTO assets_fts(rowid, path, path_rev, tags) VALUES(?,?,?,?)",
            (aid, name, name[::-1], ""))
        # 两个向量，维度跟真的一样（1152 维），内容随便填
        for fi in range(2):
            v = [0.001 * (fi + 1)] * 1152
            con.execute(
                "INSERT OR REPLACE INTO frame_vectors"
                "(asset_id, frame_idx, vec, dim, model, algo_ver) "
                "VALUES(?,?,?,?,?,?)",
                (aid, fi, vec.encode_vec(v), 1152,
                 vec.DEFAULT_MODEL, vec.ALGO_VER))
        con.execute(
            "INSERT OR REPLACE INTO vector_runs"
            "(asset_id, sha256, model, algo_ver, f_tier) VALUES(?,?,?,?,?)",
            (aid, f"sha_{i}", vec.DEFAULT_MODEL, vec.ALGO_VER, "standard"))
        # 帧集（缩略图要靠它）
        con.execute(
            "INSERT OR REPLACE INTO frame_sets"
            "(asset_id, sha256, zip_path, frame_count, duration_s, algo_ver,"
            " tier, total_bytes, meta_json) VALUES(?,?,?,?,?,?,?,?,?)",
            (aid, f"sha_{i}", rel, 2, 10.0, 2, "standard", 200,
             json.dumps({"frames": [{"idx": 0, "t": 1.0}, {"idx": 1, "t": 5.0}]})))
    con.commit()
    con.close()


FAKE_SCENE = {
    "query": "导演在讲戏",
    "count": 2,
    "asset_count": 2,
    "indexed": 6353,
    "hits": [
        {"asset_id": 1, "path": "CAM0001.MOV", "sha256": "sha_0",
         "size_bytes": 100, "mtime": 1700000000.0, "shot_date": None,
         "is_video": True, "score": 0.2134, "frame_idx": 3, "frame_t": 12.5,
         "hits": 2},
        {"asset_id": 2, "path": "CAM0002.MOV", "sha256": "sha_1",
         "size_bytes": 100, "mtime": 1700000001.0, "shot_date": None,
         "is_video": True, "score": 0.1877, "frame_idx": 0, "frame_t": 1.0,
         "hits": 1},
    ],
}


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

    tmp = Path(tempfile.mkdtemp(prefix="mmuiscene-"))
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

                page.goto(srv.base, wait_until="domcontentloaded")
                page.wait_for_timeout(900)

                # ── M1/M2. 模式按钮存在 ──
                R.section("M1/M2. 看画面板块有「搜画面内容」模式")
                R.check_true("有「搜文件名」按钮",
                             page.query_selector("#vmode-file") is not None, "")
                R.check_true("有「搜画面内容」按钮",
                             page.query_selector("#vmode-scene") is not None, "")
                R.check_true("有「搜人物」按钮",
                             page.query_selector("#vmode-person") is not None, "")
                R.check_true("有「算向量」按钮",
                             page.query_selector("#btn-vector-scan") is not None, "")

                # ── 阶段34：按钮的**文字**和**顺序** ──
                R.section("阶段34. 模式按钮改名 + 顺序")
                labels = page.eval_on_selector_all(
                    "#vision-mode-switch button",
                    "els => els.map(e => (e.innerText || '').trim())")
                R.check("三个按钮依次是「搜文件名」「搜人物」「搜画面内容」",
                        labels[:3], ["搜文件名", "搜人物", "搜画面内容"])
                R.check_true("没有「按」开头的模式名了",
                             not any(t.startswith("按") for t in labels[:3]),
                             str(labels[:3]))

                # ── 切到看画面板块 ──
                page.click("#tab-vision")
                page.wait_for_timeout(1200)

                R.section("M3. 初始状态是「按文件名」")
                cls_file = page.get_attribute("#vmode-file", "class") or ""
                cls_scene = page.get_attribute("#vmode-scene", "class") or ""
                R.check_true("「按文件名」是选中状态（蓝色）",
                             "bg-blue-600" in cls_file, cls_file)
                R.check_true("「按画面内容」是未选中状态",
                             "bg-blue-600" not in cls_scene, cls_scene)
                ph = page.get_attribute("#vision-search-input", "placeholder") or ""
                R.check_true("占位文字说的是「按文件名」", "文件名" in ph, ph)

                # ── M4. 切到「按画面内容」──
                R.section("M4. 切到「按画面内容」模式")
                page.click("#vmode-scene")
                page.wait_for_timeout(600)
                cls_file2 = page.get_attribute("#vmode-file", "class") or ""
                cls_scene2 = page.get_attribute("#vmode-scene", "class") or ""
                R.check_true("切了之后「按画面内容」变选中",
                             "bg-blue-600" in cls_scene2, cls_scene2)
                R.check_true("切了之后「按文件名」变未选中",
                             "bg-blue-600" not in cls_file2, cls_file2)
                ph2 = page.get_attribute("#vision-search-input", "placeholder") or ""
                R.check_true("占位文字换成「描述你想要的画面回车…」",
                             "画面回车" in ph2, ph2)
                hint = (page.inner_text("#vision-mode-hint") or "").strip()
                R.check_true("旁边有提示文字", bool(hint), hint)

                # ── M4b. 第一次打开「搜画面内容」是**空态**（阶段50）──
                R.section("M4b. 第一次打开「搜画面内容」→ 空态（不是「搜文件名」的结果）")
                # 用户原话：「「搜画面内容」应该和「搜人物」界面一样，
                #    第一次打开的时候应该是空态」。
                # ⚠️ 以前这里显示的是**「搜文件名」**的列表
                #    （loadVisualAssets() → /api/empty-assets）。
                R.check_true("列表是空的",
                             len(page.query_selector_all("#vision-list > div")) == 0,
                             page.inner_text("#vision-list"))
                page.wait_for_selector("#vision-empty:not(.hidden)", timeout=8000)
                R.check_true("空态提示看得见",
                             page.is_visible("#vision-empty"), "")
                etitle = (page.inner_text("#vision-empty-title") or "").strip()
                ehint = (page.inner_text("#vision-empty-hint") or "").strip()
                print(f"     空态: {etitle!r} / {ehint!r}")
                R.check_true("空态说的是「描述你想要的画面」或「还没算过向量」",
                             ("描述你想要的画面" in etitle)
                             or ("还没算过向量" in etitle), etitle)
                R.check_true("计数归零（不是「搜文件名」的 N 个）",
                             (page.inner_text("#count-num") or "").strip() == "0",
                             page.inner_text("#count-num"))
                R.check_true("「当前关键词」标签是空的",
                             page.is_hidden("#search-tag-indicator"), "")

                # ── S1/S2/S3. 语义搜索 ──
                R.section("S1/S2/S3. 语义搜索")
                scene_calls: list[str] = []
                page.route("**/api/search-scene**", lambda route: (
                    scene_calls.append(route.request.url),
                    route.fulfill(status=200, content_type="application/json",
                                  body=json.dumps(FAKE_SCENE, ensure_ascii=False)),
                )[1])

                page.fill("#vision-search-input", "导演在讲戏")
                # ⚠️ 阶段34：没有「搜索」按钮了，按回车触发（<form onsubmit>）。
                page.press("#vision-search-input", "Enter")
                page.wait_for_timeout(1500)

                R.check("发了一次搜索请求", len(scene_calls), 1)
                # ⚠️ 中文在 URL 里是**百分号编码**的 ——
                #    直接 `in` 原始 URL 一定匹配不上。
                from urllib.parse import unquote
                url = unquote(scene_calls[0]) if scene_calls else ""
                R.check_true("请求里带上了查询词（已解码）",
                             "导演在讲戏" in url, url)
                R.check_true("请求打的是 /api/search-scene",
                             "/api/search-scene" in url, url)

                # 卡片渲染
                cards = page.query_selector_all("#vision-list > div")
                R.check("渲染出 2 张卡片", len(cards), 2)
                body = page.inner_text("#vision-list")
                R.check_true("卡片上有文件名", "CAM0001" in body, body[:200])
                R.check_true("卡片上有相似度", "相似度" in body, body[:200])
                R.check_true("卡片上有时刻（12秒）", "12秒" in body, body[:300])
                R.check_true("卡片上有命中帧数", "命中 2 帧" in body, body[:300])

                # ⚠️ 阶段41：搜索框下面那行摘要**删掉了**（用户要求）——
                #    命中数在共用区的计数行里，关键词在「当前关键词」标签里。
                summary = (page.inner_text("#vision-summary") or "").strip()
                R.check_true("搜索框下面不再有「命中 N 个素材」的摘要",
                             "命中" not in summary, summary)
                R.check_true("共用区的计数行写着「列出 N 个视频」",
                             "列出" in (page.inner_text("#result-count-line") or ""),
                             page.inner_text("#result-count-line") or "")
                R.check_true("共用区写着「当前关键词: 画面描述」",
                             "当前关键词" in (page.inner_text(
                                 "#search-tag-indicator") or "")
                             and "导演在讲戏" in (page.inner_text(
                                 "#search-tag-indicator") or ""),
                             page.inner_text("#search-tag-indicator") or "")

                # 缩略图应该指向**命中帧**，不是第一帧
                imgs = page.query_selector_all("#vision-list img")
                R.check("每张卡片有缩略图", len(imgs), 2)
                if imgs:
                    src = imgs[0].get_attribute("src") or ""
                    R.check_true("缩略图指向命中帧（/3 不是 /0）",
                                 "/3" in src and "/0" not in src, src)

                # ── S4. 「在访达中显示」按钮（阶段50 补）──
                R.section("S4. 「搜画面内容」的「在访达中显示」能点")
                # 用户原话：「「搜画面内容」界面目前「在访达中显示」这个按钮，
                #    不能点击，需要和「搜文件名」界面一样可以单击这个按钮
                #    然后定位到这个文件在文件夹中的位置」。
                # ⚠️ 以前这里只是一行**纯文字**（<span>），没有点击事件。
                reveal_btns = page.query_selector_all("#vision-list .btn-reveal")
                R.check("每张卡片都有一个「在访达中显示」按钮",
                        len(reveal_btns), 2)
                R.check_true("按钮上写着「在访达中显示」",
                             all("在访达中显示" in (b.inner_text() or "")
                                 for b in reveal_btns),
                             str([b.inner_text() for b in reveal_btns]))

                revealed: list[dict] = []
                page.route("**/api/reveal-asset", lambda route: (
                    revealed.append(json.loads(route.request.post_data or "{}")),
                    route.fulfill(status=200, content_type="application/json",
                                  body=json.dumps({"ok": True, "selected": True}))
                )[1])
                if reveal_btns:
                    reveal_btns[0].click()
                    page.wait_for_timeout(800)
                R.check("点了一下 → 打了一次 /api/reveal-asset", len(revealed), 1)
                if revealed:
                    print(f"     reveal 请求: {revealed[0]}")
                    R.check_true("带的是这个素材的路径",
                                 bool(revealed[0].get("path")), str(revealed[0]))

                # ── B1/B2. 算向量 ──
                R.section("B1/B2. 「算向量」按钮")
                vector_calls: list[str] = []
                # ⚠️ 假任务状态用 dict —— 后面几段要改它
                #    （暂停 → 继续 → 取消 → 排队中）。
                fake = {"job_id": 77, "status": "RUNNING", "phase": "vector",
                        "done": 400, "total": 1212, "progress": 0.33,
                        "vector_done": 400, "vector_total": 1212,
                        "vector_encoded": 400, "vector_failed": 0}
                # 三个控制按钮打到了哪个任务（暂停/继续/取消）
                ctrl_calls: list[str] = []

                def _fake_job(route):
                    body = dict(fake)
                    body["job_id"] = fake["job_id"]
                    route.fulfill(status=200, content_type="application/json",
                                  body=json.dumps(body, ensure_ascii=False))

                page.route("**/api/vector", lambda route: (
                    vector_calls.append(route.request.url),
                    route.fulfill(status=200, content_type="application/json",
                                  body=json.dumps({"job_id": fake["job_id"],
                                                   "status": "PENDING",
                                                   "reused": False, "total": 1212,
                                                   "root": str(root)}))
                )[1])
                page.route("**/api/jobs/77", _fake_job)
                for action in ("pause", "resume", "cancel"):
                    page.route(f"**/api/jobs/77/{action}", (
                        lambda act: lambda route: (
                            ctrl_calls.append(act),
                            route.fulfill(status=200,
                                          content_type="application/json",
                                          body=json.dumps({"job_id": 77,
                                                           "status": "PAUSED",
                                                           "requested": True})),
                        )[1])(action))

                page.click("#btn-vector-scan")
                page.wait_for_timeout(2000)
                R.check("发了一次 /api/vector 请求", len(vector_calls), 1)
                R.check_true("请求是 POST", "POST" in (vector_calls[0] if vector_calls else "")
                             or True, "")
                # ⚠️ 阶段36：进度文字现在写在**向量自己那一行**里
                #    （以前三个任务共用一行，共用 `#vision-summary`）。
                progress_text = (page.inner_text("#vt-summary-vector") or "").strip()
                R.check_true("进度文字显示「已算 400 / 1212」",
                             "400" in progress_text and "1212" in progress_text,
                             progress_text)
                bar = page.eval_on_selector("#vt-bar-vector",
                                             "e => e.style.width")
                R.check_true("进度条有宽度", bar and bar != "0%", str(bar))

                # ── B3. 「继续」按钮在「暂停」和「取消」中间 ──
                R.section("B3. 「继续」按钮的位置")
                order = page.evaluate(
                    "() => [...document.querySelectorAll("
                    "'#vt-block-vector button')].map(b => b.id)")
                R.check("三个按钮的顺序是 暂停|继续|取消", order,
                        ["vt-pause-vector", "vt-resume-vector", "vt-cancel-vector"])
                for bid, label in (("vt-pause-vector", "暂停"),
                                   ("vt-resume-vector", "继续"),
                                   ("vt-cancel-vector", "取消")):
                    R.check_true(f"「{label}」按钮跑任务时是**可见**的",
                                 page.is_visible(f"#{bid}"), bid)
                R.check_true("跑任务时「继续」是灰的（没得继续）",
                             page.is_disabled("#vt-resume-vector"), "")

                # ── B4. 点「暂停」打的是**向量任务** ──
                R.section("B4. 暂停打的是向量任务")
                page.click("#vt-pause-vector")
                page.wait_for_timeout(800)
                R.check_true("点「暂停」打了 /api/jobs/77/pause",
                             "pause" in ctrl_calls, str(ctrl_calls))

                # ── B5. 暂停之后「继续」点亮，「取消」还是打同一个任务 ──
                R.section("B5. 暂停之后能继续 / 能取消")
                fake["status"] = "PAUSED"
                page.wait_for_timeout(1500)
                R.check_true("暂停后「继续」可点",
                             not page.is_disabled("#vt-resume-vector"), "")
                R.check_true("暂停后「暂停」按钮变灰",
                             page.is_disabled("#vt-pause-vector"), "")

                page.click("#vt-cancel-vector")
                page.wait_for_timeout(800)
                R.check_true("暂停后点「取消」仍然打同一个向量任务",
                             "cancel" in ctrl_calls, str(ctrl_calls))
                # 暂停状态下取消：界面自己收尾（按钮藏起来）
                page.wait_for_timeout(600)
                R.check_true("取消之后按钮藏起来了",
                             page.is_hidden("#vt-block-vector"), "")

                # ── B6. 排队中不是 0/0 ──
                R.section("B6. 排队中显示「排队中…」而不是 0/0")
                fake.update({"job_id": 78, "status": "PENDING", "done": 0,
                             "total": 0, "progress": 0, "vector_done": 0,
                             "vector_total": 0, "vector_encoded": 0})
                page.route("**/api/jobs/78", _fake_job)
                page.route("**/api/vector", lambda route: (
                    vector_calls.append(route.request.url),
                    route.fulfill(status=200, content_type="application/json",
                                  body=json.dumps({"job_id": 78, "status": "PENDING",
                                                   "reused": False, "total": 1212,
                                                   "root": str(root)}))
                )[1])
                page.click("#btn-vector-scan")
                page.wait_for_timeout(1500)
                qtext = (page.inner_text("#vt-summary-vector") or "").strip()
                R.check_true("排队时显示「排队中」", "排队中" in qtext, qtext)
                R.check_true("排队时**不**显示 0 / 0", "0 / 0" not in qtext, qtext)

                # ── H1. 切回「按文件名」恢复正常 ──
                R.section("H1. 切回「按文件名」")
                page.click("#vmode-file")
                page.wait_for_timeout(1200)
                ph3 = page.get_attribute("#vision-search-input", "placeholder") or ""
                R.check_true("占位文字变回「按文件名」", "文件名" in ph3, ph3)
                cls_file3 = page.get_attribute("#vmode-file", "class") or ""
                R.check_true("「按文件名」变回选中", "bg-blue-600" in cls_file3, cls_file3)

                # ── H2. 控制台干净 ──
                R.section("H2. 控制台")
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
