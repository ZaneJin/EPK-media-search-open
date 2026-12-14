#!/usr/bin/env python3
"""阶段50：暂停任务提示条两个板块都显示 / 「取消」真的取消 / 换项目清空一切。

跑法：
    python3 -I tests/test_ui_project_switch.py

测什么：
  A. 暂停任务的提示条（「上次有 N 个任务没跑完」）在**两个板块**都显示
     （以前在「看画面」里是藏着的）
  B. 点「取消」→ 任务真的变成 **CANCELED**（不是 PAUSED），
     两个板块里都有效
  C. 换项目 → 上一个项目的痕迹**全部清掉**：
     进度条、提示条、搜索结果、筛选条件、当前关键词
  D. 换项目 → **任务本身不清**（数据库里还活着）；
     切回来的时候进度条自动接回去

⚠️ 全程只碰文本和元数据表 —— 不读任何图片（见项目根 CLAUDE.md 第一节）。
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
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
    TestServer, console_errors_filtered, failed_requests_filtered,
    find_playwright_python, playwright_available,
)

R = Report("阶段50 前端 UI：提示条两个板块 / 取消真的取消 / 换项目清空一切")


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


def _jobs(db: Path) -> list[tuple]:
    con = sqlite3.connect(str(db), timeout=30)
    try:
        return con.execute(
            "SELECT job_id, status, phase, done, total FROM jobs "
            "ORDER BY job_id").fetchall()
    finally:
        con.close()


def _insert_paused(db: Path, root: Path) -> int:
    con = sqlite3.connect(str(db), timeout=30)
    try:
        cur = con.execute(
            "INSERT INTO jobs(kind, status, root, scan_db, phase, "
            "total, done, scan_total, scan_done, thumb_total, thumb_done, "
            "added, skipped, hashed, started_at, finished_at) "
            "VALUES('scan','PAUSED',?,?,'scan',100,8,100,8,100,0,8,0,0,?,?)",
            (str(Path(root).resolve()), str(db),
             time.strftime("%Y-%m-%d %H:%M:%S"),
             time.strftime("%Y-%m-%d %H:%M:%S")))
        con.commit()
        return int(cur.lastrowid)
    finally:
        con.close()


def inner_main() -> int:
    from playwright.sync_api import sync_playwright

    tmp = Path(tempfile.mkdtemp(prefix="mmuiprj_"))
    try:
        # ── 两个项目 ──
        root_a = tmp / "项目A"
        (root_a / "4月21号").mkdir(parents=True)
        # ⚠️ 文件要放在**子目录里** —— 顶层文件的 path 里没有目录，
        #    facets 也就没有「4月21号」这一条，目录树里点不到它。
        #
        # ⚠️ **10000 个**是有原因的：扫 1500 个只要 0.3 秒 ——
        #    扫完那一刻正好点「取消」就撞上「任务已经结束了」（400）。
        #    10000 个 → 扫 2 秒多，点「取消」稳落在任务还在跑的时候。
        for i in range(10000):
            (root_a / "4月21号" / f"素材_{i:04d}.jpg").write_bytes(
                b"\xff\xd8\xff\xe0" + bytes([i % 250]) * 3000)
        root_b = tmp / "项目B"
        (root_b / "9月9号").mkdir(parents=True)
        # ⚠️ B 用**别的目录**和**别的扩展名** ——
        #    换项目之后「筛选」面板的目录树 / 格式选项要跟着换，
        #    两边一模一样就测不出来了。
        for i in range(5):
            (root_b / "9月9号" / f"别的_{i}.jpeg").write_bytes(
                b"\xff\xd8\xff\xe0" + bytes([i]) * 3000)

        data_a = root_a / ".素材库"
        data_b = root_b / ".素材库"
        db_a = data_a / "mini_media.db"
        db_b = data_b / "mini_media.db"
        cache = tmp / "cache"

        # ⚠️ 项目 A 的 library.json ——
        #    TestServer 是直接写 config.json 的，不会生成 library.json，
        #    而 /api/project/open 只认 library.json（它得知道素材目录和项目名）。
        import library as libmod
        libmod.write_library(data_a, root_a, "项目A")

        with TestServer(root_a, db_a, cache, data_dir=data_a) as srv:
            _api(srv.base, "/api/scan", method="POST", body={"wait": True})

            # 建第二个项目。
            # ⚠️ /api/project/new 会**把当前项目切到 B** ——
            #    所以建完立刻切回 A（下面整个测试都在 A 里做）。
            _api(srv.base, "/api/project/new", method="POST",
                 body={"root": str(root_b), "data_dir": str(root_b)})
            # ⚠️ 新建项目**不扫描** —— 得自己扫一下，
            #    不然 B 的 facets 是空的，就测不出「筛选面板跟着项目刷新」。
            _api(srv.base, "/api/scan", method="POST", body={"wait": True})
            _api(srv.base, "/api/project/open", method="POST",
                 body={"data_dir": str(data_a)})

            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                page = browser.new_page()
                errors = console_errors_filtered(page)
                failed = failed_requests_filtered(page)
                page.goto(srv.base, wait_until="domcontentloaded")
                page.wait_for_timeout(1500)

                # ══════════════ A. 提示条两个板块都显示 ══════════════
                R.section("A. 暂停任务的提示条在「搜台词」「看画面」都有")
                _insert_paused(db_a, root_a)
                page.reload(wait_until="domcontentloaded")
                page.wait_for_selector("#resume-banner:not(.hidden)", timeout=15000)
                R.check_true("搜台词：看得见",
                             page.is_visible("#resume-banner"), "")
                page.click("#tab-vision")
                page.wait_for_timeout(600)
                # ⚠️ 阶段50：以前在「看画面」里是藏着的
                R.check_true("看画面：也看得见",
                             page.is_visible("#resume-banner"), "")
                banner_text = page.inner_text("#resume-banner-rows")
                print(f"     提示条: {banner_text!r}")
                R.check_true("说的是「上次有任务没跑完」",
                             "不会重做" in banner_text, banner_text)
                # 两个板块看到的是**同一条**（它在共用区里）
                page.click("#tab-dialogue")
                page.wait_for_timeout(500)
                R.check_true("切回搜台词还是那一条",
                             "不会重做" in page.inner_text("#resume-banner-rows"),
                             page.inner_text("#resume-banner-rows"))

                # ══════════════ B. 「取消」真的取消 ══════════════
                R.section("B. 点「取消」→ 任务真的 CANCELED（不是 PAUSED）")
                # ⚠️ 用户反馈：「点击『取消』按钮不会实行取消的功能，
                #    反而是实行暂停的功能」。
                #    所以这里盯死数据库里的状态。
                page.click("#btn-rescan")
                page.wait_for_selector("#btn-cancel-scan:not(.hidden)",
                                       timeout=30000)
                # 等它真的跑起来
                t0 = time.time()
                while time.time() - t0 < 30:
                    js = _jobs(db_a)
                    if any(r[1] == "RUNNING" for r in js):
                        break
                    time.sleep(0.05)
                before = _jobs(db_a)
                print(f"     取消前: {before}")
                R.check_true("有一个任务在跑",
                             any(r[1] == "RUNNING" for r in before), str(before))
                running_id = [r[0] for r in before if r[1] == "RUNNING"][0]
                # ⚠️ **在「看画面」板块点「取消」** ——
                #    用户的要求：「在任意界面都需要可以实行」。
                #    扫描进度条在共用区，两个板块都看得见。
                page.click("#tab-vision")
                page.wait_for_timeout(500)
                R.check_true("看画面板块也看得见「取消」按钮",
                             page.is_visible("#btn-cancel-scan"), "")
                page.click("#btn-cancel-scan")
                # 等它落地
                deadline = time.time() + 40
                while time.time() < deadline:
                    js = dict((r[0], r[1]) for r in _jobs(db_a))
                    if js.get(running_id) in ("CANCELED", "PAUSED", "DONE", "FAILED"):
                        break
                    time.sleep(0.2)
                after = dict((r[0], r[1]) for r in _jobs(db_a))
                print(f"     取消后: {after}")
                R.check("❗ 那个任务是 CANCELED（不是 PAUSED）",
                        after.get(running_id), "CANCELED")
                # 进度条要收掉
                try:
                    page.wait_for_selector("#scan-progress", state="hidden",
                                           timeout=15000)
                except Exception:
                    pass
                R.check_true("进度条收起来了",
                             page.is_hidden("#scan-progress"), "")

                # ══════════════ C. 换项目 → 全清 ══════════════
                R.section("C. 换项目 → 上一个项目的痕迹全清")
                # 先再造一个**暂停任务**（切项目后它就不该再出现）
                _insert_paused(db_a, root_a)
                page.reload(wait_until="domcontentloaded")
                page.wait_for_selector("#resume-banner:not(.hidden)", timeout=15000)
                # 再在项目 A 里弄出点「痕迹」：
                # 搜一个词、选一个目录筛选
                page.fill("#search-input", "素材_0001")
                page.press("#search-input", "Enter")
                page.wait_for_timeout(1200)
                R.check_true("搜出了东西", page.inner_text("#count-num").strip() != "0",
                             page.inner_text("#count-num"))
                # 选一个目录筛选
                page.click("#btn-filter-toggle")
                page.wait_for_selector("#filter-panel:not(.hidden)", timeout=8000)
                page.click("#filter-dir-btn")
                page.wait_for_selector("#filter-dir-tree:not(.hidden)", timeout=8000)
                # ⚠️ 目录树是**拉 facets 之后才建**的 —— 得等它真的画出来。
                page.wait_for_selector(
                    "#filter-dir-tree-body [data-dir='4月21号']", timeout=15000)
                page.click("#filter-dir-tree-body [data-dir='4月21号']")
                page.wait_for_timeout(800)
                R.check_true("目录筛选选上了",
                             "4月21号" in page.inner_text("#active-filters"),
                             page.inner_text("#active-filters"))
                R.check_true("筛选 chip 行是看得见的（目录树没盖住它）",
                             page.is_visible("#active-filters"), "")

                # 切到项目 B
                page.evaluate(
                    "async (d) => { await openProjectByPath(d); }",
                    str(data_b))
                page.wait_for_timeout(2500)

                R.check_true("① 进度条没了", page.is_hidden("#scan-progress"), "")
                R.check_true("② 暂停任务提示条没了（A 的那个不该跟着过来）",
                             page.is_hidden("#resume-banner"), "")
                R.check_true("③ 搜索结果清了",
                             page.inner_text("#count-num").strip() == "0",
                             page.inner_text("#count-num"))
                R.check_true("④ 当前关键词没了",
                             page.is_hidden("#search-tag-indicator"), "")
                R.check_true("⑤ 目录筛选清了",
                             page.is_hidden("#active-filters"),
                             page.inner_text("#active-filters"))
                R.check("⑥ 筛选按钮回到「全部目录」",
                        page.inner_text("#filter-dir-label"), "全部目录")

                # ⑦⑧ 「筛选」面板的**目录树**和**格式选项**跟着项目刷新
                # ⚠️ 这两个**不是** filters 里的值 —— 是 /api/facets 拉回来
                #    画进 DOM 的。光把 filters 清空不够（用户反馈的那一条）。
                tree_text = page.inner_text("#filter-dir-tree-body")
                print(f"     B 的目录树: {tree_text!r}")
                R.check_true("⑦ 目录树里没有 A 的「4月21号」",
                             "4月21号" not in tree_text, tree_text)
                R.check_true("⑦b 目录树里有 B 的「9月9号」",
                             "9月9号" in tree_text, tree_text)
                ext_opts = page.eval_on_selector_all(
                    "#filter-ext option", "els => els.map(e => e.textContent.trim())")
                print(f"     B 的格式选项: {ext_opts}")
                R.check_true("⑧ 格式下拉里没有 A 的 jpg",
                             not any("jpg" in o for o in ext_opts), str(ext_opts))
                R.check_true("⑧b 格式下拉里有 B 的 jpeg",
                             any("jpeg" in o for o in ext_opts), str(ext_opts))
                R.check_true("⑧c 格式筛选也清了（没有选中项）",
                             page.input_value("#filter-ext") == "",
                             page.input_value("#filter-ext"))
                # ⚠️ 阶段62：排序功能已删 —— 界面上的排序下拉**不该**存在
                R.check_true("⑧d 排序下拉已经不在界面上了",
                             page.query_selector("#filter-sort") is None, "")
                R.check("⑧e 「看画面」的「范围」下拉回到「全部」",
                        page.input_value("#vision-filter"), "all")

                # ══════════════ D. 切回来 → 进度条接回去 ══════════════
                R.section("D. 切回项目 A → 暂停任务的提示条又回来了")
                page.evaluate(
                    "async (d) => { await openProjectByPath(d); }",
                    str(data_a))
                page.wait_for_timeout(2500)
                R.check_true("A 的暂停任务提示条回来了",
                             page.is_visible("#resume-banner"), "")
                R.check_true("还是那一条",
                             "不会重做" in page.inner_text("#resume-banner-rows"),
                             page.inner_text("#resume-banner-rows"))
                # 筛选面板也跟着换回 A 的
                tree_text = page.inner_text("#filter-dir-tree-body")
                print(f"     A 的目录树: {tree_text!r}")
                R.check_true("⑨ 切回来：目录树里又是 A 的「4月21号」",
                             "4月21号" in tree_text, tree_text)
                R.check_true("⑨b 切回来：没有 B 的「9月9号」",
                             "9月9号" not in tree_text, tree_text)
                ext_opts = page.eval_on_selector_all(
                    "#filter-ext option", "els => els.map(e => e.textContent.trim())")
                print(f"     A 的格式选项: {ext_opts}")
                R.check_true("⑩ 切回来：格式下拉里又是 jpg",
                             any("jpg (" in o for o in ext_opts), str(ext_opts))
                R.check_true("⑩b 切回来：没有 jpeg",
                             not any("jpeg" in o for o in ext_opts), str(ext_opts))

                # ══════════════ E. 控制台 ══════════════
                R.section("E. 页面控制台")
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
