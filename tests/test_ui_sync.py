#!/usr/bin/env python3
"""阶段23：素材变动同步 + 回收站 的前端 UI 测试。

跑法：
    python3 -I tests/test_ui_sync.py

测什么：
  A. 没变动 → 不出任何提示条
  B. 拷了新文件进去 → 打开项目自动提示「新增 1 个」；点「稍后」收起，重新打开又提醒
  C. 点「同步」→ 提示条收起 + 「本次新增 N 个素材：还没转写 / 检测…」提醒
  D. 删了文件 → 提示「删除 1 个」；点「同步」先弹确认框；
     「取消」什么都不做，「同步并移除」才真的移除（进回收站）
  E. 文件拷回来 → 同步 → 「有 1 个素材是之前删掉的」→ 一键恢复（人工标签回来）
  F. 设置面板：**没有回收站卡片了**（阶段43）、有「清空目录」（带确认）、
     有「修复搜索索引」
  H. 没有 JS 报错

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
    TestServer, confirm_asr_dialog, console_errors_filtered, find_playwright_python,
    playwright_available,
)

R = Report("阶段23 前端 UI：素材变动同步 + 回收站")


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


def _api(base: str, path: str, *, method: str = "GET", body: dict | None = None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        f"{base}{path}", data=data, method=method,
        headers={"Content-Type": "application/json"} if data else {})
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.loads(r.read().decode("utf-8"))


def inner_main() -> int:
    from playwright.sync_api import sync_playwright

    import mini_media_db as mm

    tmp = Path(tempfile.mkdtemp(prefix="mmuisync_"))
    try:
        root = tmp / "电影特辑"
        (root / "4月21号").mkdir(parents=True)
        (root / "4月21号" / "a.mp4").write_bytes(b"AAA" * 200)
        (root / "4月21号" / "b.mp4").write_bytes(b"BBB" * 200)
        (root / "c.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"C" * 200)
        data_dir = root / ".素材库"
        db = data_dir / "mini_media.db"
        cache = tmp / "cache"

        def asset_count(rel: str) -> int:
            con = mm.connect(str(db))
            try:
                return int(con.execute("SELECT count(*) FROM assets WHERE path=?",
                                       (rel,)).fetchone()[0])
            finally:
                con.close()

        def tagged_ids() -> set[int]:
            con = mm.connect(str(db))
            try:
                return mm.manual_tagged_ids(con)
            finally:
                con.close()

        with TestServer(root, db, cache, data_dir=data_dir) as srv:
            _api(srv.base, "/api/scan", method="POST", body={"wait": True})

            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                page = browser.new_page()
                errors = console_errors_filtered(page)
                page.goto(srv.base, wait_until="domcontentloaded")
                page.wait_for_timeout(1500)

                # ══════════════ A. 没变动 ══════════════
                R.section("A. 没变动 → 不出提示条")
                for bid in ("sync-banner", "restore-banner", "pending-banner"):
                    R.check_true(f"{bid} 不出现", page.is_hidden(f"#{bid}"), bid)

                # ══════════════ B. 新增 ══════════════
                R.section("B. 拷了新文件进去 → 自动提示")
                (root / "新来的.mp4").write_bytes(b"NEW" * 200)
                page.reload(wait_until="domcontentloaded")
                page.wait_for_selector("#sync-banner:not(.hidden)", timeout=15000)
                text = page.inner_text("#sync-banner-text")
                R.check_true("提示「新增 1 个」", "新增 1 个" in text, text)
                R.check_true("有「同步」和「稍后」两个按钮",
                             page.is_visible("#btn-sync-now")
                             and page.is_visible("#btn-sync-later"), "")
                page.click("#btn-sync-later")
                page.wait_for_timeout(400)
                R.check_true("点「稍后」→ 提示条收起", page.is_hidden("#sync-banner"), "")
                page.reload(wait_until="domcontentloaded")
                page.wait_for_selector("#sync-banner:not(.hidden)", timeout=15000)
                R.check_true("重新打开项目 → 又提醒了", True)

                # ══════════════ C. 同步 + 同步后提醒 ══════════════
                R.section("C. 点「同步」→ 同步后提醒")
                # 转写 / 检测接口用 mock（测试环境没装 AI 环境），
                # 「还有多少没处理」也用 mock —— 它要跟着 mock 的完成情况变。
                state = {"asr_done": False, "vision_done": False,
                         "vector_done": False, "face_done": False}
                requested: list[str] = []
                page.on("request", lambda r: requested.append(r.url))

                def route_pending(route):
                    route.fulfill(
                        status=200, content_type="application/json",
                        body=json.dumps({
                            "job_id": 1, "new_assets": 1, "invalidated": 0,
                            "need_transcript": 0 if state["asr_done"] else 1,
                            "need_vision": 0 if state["vision_done"] else 1,
                            "need_vector": 0 if state["vector_done"] else 1,
                            "need_face": 0 if state["face_done"] else 1}))

                def route_asr(route):
                    state["asr_done"] = True
                    route.fulfill(
                        status=200, content_type="application/json",
                        body=json.dumps({"root": str(root), "job_id": 901,
                                         "status": "PENDING", "total": 1,
                                         "ai_env_ready": True}))

                def route_vision(route):
                    state["vision_done"] = True
                    route.fulfill(
                        status=200, content_type="application/json",
                        body=json.dumps({"root": str(root), "job_id": 902,
                                         "status": "PENDING", "total": 1}))

                def route_vector(route):
                    state["vector_done"] = True
                    route.fulfill(
                        status=200, content_type="application/json",
                        body=json.dumps({"root": str(root), "job_id": 903,
                                         "status": "PENDING", "total": 1}))

                def route_face(route):
                    state["face_done"] = True
                    route.fulfill(
                        status=200, content_type="application/json",
                        body=json.dumps({"root": str(root), "job_id": 904,
                                         "status": "PENDING", "total": 1}))

                page.route("**/api/sync/pending*", route_pending)
                page.route("**/api/vector", route_vector)
                page.route("**/api/face", route_face)
                page.route("**/api/jobs/903", lambda route: route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps({"job_id": 903, "kind": "vector", "status": "DONE",
                                     "phase": "vector", "progress": 1.0, "done": 1, "total": 1,
                                     "vector_total": 1, "vector_done": 1,
                                     "vector_encoded": 1, "vector_failed": 0})))
                page.route("**/api/jobs/904", lambda route: route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps({"job_id": 904, "kind": "face", "status": "DONE",
                                     "phase": "face", "progress": 1.0, "done": 1, "total": 1,
                                     "face_total": 1, "face_done": 1, "face_faces": 0,
                                     "face_failed": 0})))
                page.route("**/api/asr", route_asr)
                page.route("**/api/vision", route_vision)
                page.route("**/api/jobs/901", lambda route: route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps({"job_id": 901, "kind": "asr", "status": "DONE",
                                     "phase": "asr", "progress": 1.0, "done": 1, "total": 1,
                                     "asr_total": 1, "asr_done": 1, "asr_transcribed": 0,
                                     "asr_no_speech": 1, "asr_skipped": 0, "asr_failed": 0})))
                page.route("**/api/jobs/902", lambda route: route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps({"job_id": 902, "kind": "vision", "status": "DONE",
                                     "phase": "vision", "progress": 1.0, "done": 1, "total": 1,
                                     "vision_total": 1, "vision_analyzed": 1,
                                     "vision_empty": 0, "vision_people": 1})))

                page.click("#btn-sync-now")
                page.wait_for_selector("#pending-banner:not(.hidden)", timeout=60000)
                R.check_true("变动提示条收起来了", page.is_hidden("#sync-banner"), "")
                ptext = page.inner_text("#pending-banner-text")
                print(f"     提醒（搜台词）: {ptext}")
                R.check_true("说了本次新增 1 个", "本次新增 1 个素材" in ptext, ptext)
                # ⚠️ 阶段42：这条提示**按板块分开**——
                #    「搜台词」只说「还没转写」，「还没检测」那些是「看画面」的事。
                R.check_true("说了还没转写 1 个", "还没转写 1 个" in ptext, ptext)
                R.check_true("没有说「还没检测」（那是看画面的事）",
                             "还没检测" not in ptext, ptext)
                R.check_true("「搜台词」只露「开始转写」那个按钮",
                             page.is_visible("#btn-pending-asr")
                             and not page.is_visible("#btn-pending-vision")
                             and not page.is_visible("#btn-pending-vector")
                             and not page.is_visible("#btn-pending-face"), "")
                R.check("新素材真的进库了", asset_count("新来的.mp4"), 1)

                # ⚠️ 阶段42：切到「看画面」→ 这条提示才完整显示
                page.click("#tab-vision")
                page.wait_for_timeout(900)
                R.check_true("切到「看画面」→ 提示条还在",
                             page.is_visible("#pending-banner"), "")
                ptext = page.inner_text("#pending-banner-text")
                print(f"     提醒（看画面）: {ptext}")
                R.check_true("说了还没检测 1 个", "还没检测 1 个" in ptext, ptext)
                R.check_true("四个数字各配一个按钮",
                             page.is_visible("#btn-pending-asr")
                             and page.is_visible("#btn-pending-vision")
                             and page.is_visible("#btn-pending-vector")
                             and page.is_visible("#btn-pending-face"), "")
                # ⚠️ 阶段42：切到「搜台词」→ 那条「看画面」的提示要收起来
                page.click("#tab-dialogue")
                page.wait_for_timeout(900)
                ptext = (page.inner_text("#pending-banner-text") or "").strip()
                print(f"     切回搜台词: {ptext}")
                R.check_true("切到「搜台词」→ 不再说「还没检测」",
                             "还没检测" not in ptext, ptext)
                R.check_true("切到「搜台词」→ 只说「还没转写」",
                             "还没转写" in ptext, ptext)
                R.check_true("切到「搜台词」→ 看画面的三个按钮收起来了",
                             not page.is_visible("#btn-pending-vision")
                             and not page.is_visible("#btn-pending-vector")
                             and not page.is_visible("#btn-pending-face"), "")
                page.click("#tab-vision")
                page.wait_for_timeout(900)
                R.check_true("切回「看画面」→ 提示条又出来了",
                             page.is_visible("#pending-banner"), "")

                # ⚠️ 用户要求：一个按钮只做一件事；做完了提示条**留着**，方便接着点别的。
                page.click("#btn-pending-asr")
                confirm_asr_dialog(page)   # 阶段25：会先弹预估框，顺手确认
                page.wait_for_selector("#btn-pending-asr", state="hidden", timeout=15000)
                R.check_true("点「开始转写」→ 提示条还在", page.is_visible("#pending-banner"), "")
                ptext = page.inner_text("#pending-banner-text")
                print(f"     转写后: {ptext}")
                R.check_true("转写那项没了", "还没转写" not in ptext, ptext)
                R.check_true("检测那项还在（可以接着点）", "还没检测 1 个" in ptext, ptext)
                R.check_true("「开始检测」按钮还在", page.is_visible("#btn-pending-vision"), "")
                R.check("点「开始转写」只调了转写接口（没碰检测）",
                        sum(1 for u in requested if u.endswith("/api/vision")), 0)

                page.click("#btn-pending-vision")
                page.wait_for_selector("#btn-pending-vision", state="hidden", timeout=15000)
                R.check_true("点「开始检测」→ 提示条还在", page.is_visible("#pending-banner"), "")
                ptext = page.inner_text("#pending-banner-text")
                print(f"     检测后: {ptext}")
                R.check_true("检测那项没了", "还没检测" not in ptext, ptext)
                R.check_true("「算向量」「识别人脸」按钮还在",
                             page.is_visible("#btn-pending-vector")
                             and page.is_visible("#btn-pending-face"), "")
                R.check("点「开始检测」只调了检测接口（转写接口只调过 1 次）",
                        sum(1 for u in requested if u.endswith("/api/asr")), 1)

                page.click("#btn-pending-vector")
                page.wait_for_selector("#btn-pending-vector", state="hidden", timeout=15000)
                R.check("点「算向量」只调了向量接口",
                        sum(1 for u in requested if u.endswith("/api/vector")), 1)
                page.click("#btn-pending-face")
                page.wait_for_selector("#btn-pending-face", state="hidden", timeout=15000)
                R.check("点「识别人脸」只调了人脸接口",
                        sum(1 for u in requested if u.endswith("/api/face")), 1)
                R.check_true("四步都做完了 → 提示条还在",
                             page.is_visible("#pending-banner"), "")
                ptext = page.inner_text("#pending-banner-text")
                print(f"     全做完: {ptext}")
                R.check_true("文字改成「都处理完了」", "都处理完了" in ptext, ptext)
                # 人脸跑完会弹「新增人物」窗口（人脸功能本来的流程）——
                # 它盖在提示条上面，先关掉它再点「知道了」。
                if page.is_visible("#new-person-modal"):
                    R.check_true("人脸跑完弹了「新增人物」窗口（它本来的流程）", True)
                    # ⚠️ 阶段39：右上角的「关闭」按钮**删掉了** ——
                    #    现在只能用底部的「返回「看画面」」关它。
                    page.click("#btn-np-cancel")
                    page.wait_for_selector("#new-person-modal", state="hidden", timeout=5000)
                page.click("#btn-pending-ok")
                page.wait_for_timeout(300)
                R.check_true("点「知道了」→ 提醒收起", page.is_hidden("#pending-banner"), "")

                # ══════════════ D. 删除 → 确认 ══════════════
                R.section("D. 删了文件 → 同步前先确认")
                con = mm.connect(str(db))
                a_id = int(con.execute(
                    "SELECT asset_id FROM assets WHERE path='4月21号/a.mp4'").fetchone()[0])
                mm.set_manual_tag(con, a_id, "审核敏感")
                con.close()
                (root / "4月21号" / "a.mp4").unlink()
                page.reload(wait_until="domcontentloaded")
                page.wait_for_selector("#sync-banner:not(.hidden)", timeout=15000)
                text = page.inner_text("#sync-banner-text")
                R.check_true("提示「删除 1 个」", "删除 1 个" in text, text)

                page.click("#btn-sync-now")
                page.wait_for_selector("#project-modal:not(.hidden)", timeout=10000)
                mtitle = page.inner_text("#pm-title")
                R.check_true("弹了「要移除 1 个素材吗？」", "要移除 1 个素材吗" in mtitle, mtitle)
                R.check_true("说明了会进回收站",
                             "回收站" in page.inner_text("#pm-body"), "")
                page.click("#pm-actions button:has-text('取消')")
                page.wait_for_timeout(500)
                R.check_true("点「取消」→ 弹窗关了", page.is_hidden("#project-modal"), "")
                R.check_true("点「取消」→ 提示条还在", page.is_visible("#sync-banner"), "")
                R.check("点「取消」→ 素材还在库里", asset_count("4月21号/a.mp4"), 1)

                page.click("#btn-sync-now")
                page.wait_for_selector("#project-modal:not(.hidden)", timeout=10000)
                page.click("#pm-actions button:has-text('同步并移除')")
                # ⚠️ 阶段49：提示条现在**点了「同步」就收**（不再等同步跑完），
                #    所以不能拿它当「同步跑完了」的信号 ——
                #    改等素材**真的**从库里消失（那才是同步做完的标志）。
                deadline = time.time() + 60
                while time.time() < deadline and asset_count("4月21号/a.mp4") != 0:
                    time.sleep(0.3)
                page.wait_for_selector("#sync-banner", state="hidden", timeout=10000)
                R.check("素材从库里移除了", asset_count("4月21号/a.mp4"), 0)
                # ⚠️ 回收站那条快照跟移除是同一笔写进去的，
                #    但保险起见再等一下（别拿时间差当失败）。
                deadline = time.time() + 30
                while time.time() < deadline and _api(srv.base, "/api/trash")["count"] != 1:
                    time.sleep(0.3)
                R.check("回收站里有 1 条", _api(srv.base, "/api/trash")["count"], 1)

                # ⚠️ 阶段43：设置面板里的「回收站」卡片**整个删掉了**
                #    （用户要求：「搜台词」和「看画面」两边都不需要这个板块）。
                #    所以以前这条回归（面板一直开着时回收站数字要自动刷新）也不存在了 ——
                #    「一键恢复」挪到顶栏那个「有 N 个素材是之前删掉的」提示条上。
                page.click("#btn-settings")
                page.wait_for_timeout(600)
                R.check_true("设置面板里没有「回收站」卡片了",
                             page.query_selector("#settings-card-trash") is None, "")
                R.check_true("设置面板里没有回收站概况那行字",
                             page.query_selector("#trash-summary") is None, "")
                R.check_true("设置面板里没有「清空回收站」按钮",
                             page.query_selector("#btn-empty-trash") is None, "")

                # ══════════════ E. 拷回来 → 一键恢复 ══════════════
                R.section("E. 文件拷回来 → 一键恢复")
                (root / "4月21号" / "a.mp4").write_bytes(b"AAA" * 200)
                # 设置面板保持开着（不关、不刷新），直接点顶栏的「同步素材」。
                page.click("#btn-rescan")
                page.wait_for_selector("#restore-banner:not(.hidden)", timeout=60000)
                rtext = page.inner_text("#restore-banner-text")
                R.check_true("提示「有 1 个素材是之前删掉的」",
                             "有 1 个素材是之前删掉的" in rtext, rtext)
                page.click("#btn-restore-all")
                page.wait_for_selector("#restore-banner", state="hidden", timeout=30000)
                page.wait_for_timeout(800)
                con = mm.connect(str(db))
                new_id = int(con.execute(
                    "SELECT asset_id FROM assets WHERE path='4月21号/a.mp4'").fetchone()[0])
                con.close()
                R.check_true("人工标签「审核敏感」回来了", new_id in tagged_ids(), "")
                R.check("回收站空了", _api(srv.base, "/api/trash")["count"], 0)
                page.click("#btn-settings")          # 收起来，后面的用例自己展开
                page.wait_for_timeout(300)

                # ══════════════ F. 设置面板 ══════════════
                R.section("F. 设置面板：数据目录 + 修复搜索索引")
                page.click("#btn-settings")
                page.wait_for_timeout(800)
                R.check_true("设置面板展开了", page.is_visible("#settings-panel"), "")
                R.check_true("有「修复搜索索引」按钮", page.is_visible("#btn-fix-index"), "")
                # ⚠️ 阶段43：「回收站」卡片没了 —— 设置面板里只剩
                #    「数据目录」「搜索索引」两张卡片 + 一张说明框。
                # ⚠️ 阶段55 的 55.4：加了第三张「模型目录」卡片
                #    （三个模型目录要能在界面上设）。
                R.check_true("没有「回收站」卡片",
                             page.query_selector("#settings-card-trash") is None, "")
                R.check_true("没有回收站概况那行字",
                             page.query_selector("#trash-summary") is None, "")
                cards = page.eval_on_selector_all(
                    "#settings-panel div[id^='settings-card-']",
                    "els => els.map(e => e.id)")
                R.check("设置面板里三张卡片", cards,
                        ["settings-card-data-dir", "settings-card-model-dirs",
                         "settings-card-search-index"])
                # ⚠️ 阶段42：回收站卡片里没有「清空回收站」了 ——
                #    彻底清空改成「数据目录」卡片里的「清空目录」。
                R.check_true("回收站卡片里没有「清空回收站」按钮了",
                             page.query_selector("#btn-empty-trash") is None, "")
                R.check_true("数据目录卡片里有「清空目录」",
                             page.is_visible("#btn-clear-data-dir"), "")

                # 再删一个 → 同步 → 回收站里有 1 条 → 「清空目录」把它一起抹掉
                (root / "4月21号" / "b.mp4").unlink()
                _api(srv.base, "/api/scan", method="POST", body={"wait": True})
                page.reload(wait_until="domcontentloaded")
                page.wait_for_timeout(1200)
                page.click("#btn-settings")
                page.wait_for_timeout(800)
                R.check("回收站里有 1 条", _api(srv.base, "/api/trash")["count"], 1)
                page.click("#btn-clear-data-dir")
                page.wait_for_selector("#project-modal:not(.hidden)", timeout=10000)
                R.check_true("清空前弹确认", "清空数据目录" in page.inner_text("#pm-title"),
                             page.inner_text("#pm-title"))
                body_txt = page.inner_text("#pm-body")
                R.check_true("确认框里说清了会删什么",
                             "索引库" in body_txt and "缩略图" in body_txt, body_txt)
                R.check_true("确认框里说「素材原文件不会动」",
                             "原文件" in body_txt and "不会" in body_txt, body_txt)
                page.click("#pm-actions button:has-text('清空目录')")
                page.wait_for_timeout(2500)
                R.check("清空后回收站 0 条", _api(srv.base, "/api/trash")["count"], 0)
                R.check("清空后索引库里 0 个素材",
                        _api(srv.base, "/api/empty-assets")["health"]["analyzed"], 0)
                # ⚠️ 素材原文件必须还在！
                R.check_true("素材原文件没被动（b.mp4 已删，a.mp4 还在）",
                             (root / "4月21号" / "a.mp4").exists(), "")

                # 修复搜索索引
                page.click("#btn-fix-index")
                page.wait_for_selector("#scan-progress", state="hidden", timeout=60000)
                page.wait_for_timeout(800)
                R.check_true("点「修复搜索索引」→ 按钮恢复可点",
                             not page.is_disabled("#btn-fix-index"), "")

                # ══════════════ H. 控制台 ══════════════
                R.section("H. 页面控制台")
                real_errors = [e for e in errors if "Failed to load resource" not in e]
                R.check_true("没有 JS 报错", not real_errors, str(real_errors[:3]))
                browser.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return R.finish()


if __name__ == "__main__":
    sys.exit(inner_main() if os.environ.get("MM_UI_INNER") == "1" else main())
