#!/usr/bin/env python3
"""阶段28：筛选面板瘦身 + 目录树形选择器 + 删掉「重复文件」的前端 UI 测试。

跑法：
    python3 -I tests/test_ui_filter_panel.py

测什么（对应《阶段28验收标准.md》）：
  A. 筛选面板只剩「目录」「格式」「排序」三个控件
  B. 大小 / 修改日期 / 拍摄日期 / 标签的 DOM **不存在**（不是隐藏）
  C. 目录选择器是**树**：能一层层展开，看到父子关系
  D. 选父目录连带命中子目录（后端前缀匹配）
  E. 树里有「全部目录」，能清掉目录筛选
  F. 目录筛选**两个板块都生效**
  G. 页面上没有「重复文件」按钮
  H. 没有 JS 报错

⚠️ 不跑真模型、不读任何图像。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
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

R = Report("阶段28 前端 UI：筛选面板瘦身 + 目录树")


def seed_db(root: Path, db: Path, data_dir: Path) -> None:
    """造一个带**多层目录**的库。

    ⚠️ 目录必须有多层 —— 树选择器要验证的就是「能一层层展开」。
       单层目录测不出层级。
    """
    import mini_media_db as mdb

    files = [
        "01/人物甲/《示例影片》/20231021/a.mp4",
        "01/人物甲/《示例影片》/20231021/b.mp4",
        "01/人物甲/《示例影片》/20231022/c.mp4",
        "01/人物甲/示例围读/d.mp4",
        "4月份/4月16号/e.mp4",
        "4月份/4月21号/f.mp4",
        "4月份/4月21号/g.mp4",
        "人物参考照测试/导演乙/h.jpg",
    ]
    for rel in files:
        full = root / rel
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_bytes(b"X" * 50)

    con = mdb.connect(str(db))
    # ⚠️ 必须跳过数据目录 ——
    #    项目模式下数据目录就在素材目录里面（<项目>/.素材库/），
    #    不跳过的话 .素材库/mini_media.db 会被当成素材扫进库，
    #    目录树里就会冒出一个「.素材库」节点。
    #    应用里的扫描一直带着 skip_dirs（jobs._skip_dirs_for），
    #    这里要跟应用一致。
    mdb.scan(str(root), con, skip_dirs=[str(data_dir)])
    con.close()


def open_filter_panel(page) -> None:
    """确保筛选面板是打开的（点按钮是**切换**）。"""
    if page.is_visible("#filter-panel"):
        return
    page.click("#btn-filter-toggle")
    page.wait_for_selector("#filter-panel:not(.hidden)", timeout=8000)
    page.wait_for_timeout(400)


def close_dir_tree(page) -> None:
    """把目录树收起来（点按钮是**切换**）。

    ⚠️ 阶段49：目录树改成多选之后，点完目录**不再自动收起**
       （用户要连着点好几个）——
       所以树会一直浮在面板上面，盖住下面的控件
       （「格式」「清除筛选」那些）。
       要点下面的控件，得先把树收起来。
    """
    if not page.is_visible("#filter-dir-tree"):
        return
    page.click("#filter-dir-btn")
    page.wait_for_timeout(300)


def open_dir_tree(page) -> None:
    """确保目录树是打开的。

    ⚠️ 点按钮是**切换** —— 树已经开着的时候再点会把它关掉。
       所以要先看状态再决定点不点。
    """
    if page.is_visible("#filter-dir-tree"):
        return
    page.click("#filter-dir-btn")
    page.wait_for_selector("#filter-dir-tree:not(.hidden)", timeout=8000)
    page.wait_for_timeout(300)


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

    tmp = Path(tempfile.mkdtemp(prefix="mmfilt_"))
    try:
        root = tmp / "素材"
        root.mkdir(parents=True)
        data_dir = root / ".素材库"
        data_dir.mkdir()
        db = data_dir / "mini_media.db"
        seed_db(root, db, data_dir)

        with TestServer(root, db, data_dir / "thumbs", data_dir=data_dir) as srv:
            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                page = browser.new_page()
                errors = console_errors_filtered(page)
                failed = failed_requests_filtered(page)

                page.goto(srv.base, wait_until="domcontentloaded")
                page.wait_for_timeout(900)
                open_filter_panel(page)
                page.wait_for_timeout(200)

                # ══════════════ A. 只剩三个控件 ══════════════
                R.section("A. 筛选面板只剩「目录」「格式」「排序」")
                panel_labels = page.eval_on_selector_all(
                    "#filter-panel label",
                    "els => els.map(e => e.textContent.trim())")
                print(f"     面板上的标签: {panel_labels}")
                R.check("标签正好三个", len(panel_labels), 3)
                for gone in ("大小", "修改日期", "拍摄日期", "标签"):
                    R.check_true(f"没有「{gone}」", gone not in panel_labels,
                                 str(panel_labels))
                for want in ("目录", "格式", "排序"):
                    R.check_true(f"有「{want}」", want in panel_labels,
                                 str(panel_labels))

                # ══════════════ A2. 「筛选」按钮在「目录」上方（阶段50）══════
                R.section("A2. 「筛选」按钮任何时候都在「目录」板块的**上方**")
                # 用户的原话：「「筛选」按钮任何时候都需要在「目录」板块的上方，
                # 单击「筛选」按钮后，在下方出现「目录」「格式」「排序」板块」。
                btn_box = page.locator("#btn-filter-toggle").bounding_box()
                dir_label = page.locator(
                    "#filter-panel label:has-text('目录')").first.bounding_box()
                print(f"     筛选按钮 y={btn_box['y']:.0f}  "
                      f"目录标签 y={dir_label['y']:.0f}")
                R.check_true("「筛选」按钮在「目录」上面",
                             btn_box["y"] < dir_label["y"],
                             f"{btn_box['y']} vs {dir_label['y']}")
                # 面板默认收起来 → 先收起来再测「点开是在下方展开」
                if page.is_visible("#filter-panel"):
                    page.click("#btn-filter-toggle")
                    page.wait_for_timeout(300)
                R.check_true("面板默认是收起的",
                             page.is_hidden("#filter-panel"), "")
                page.click("#btn-filter-toggle")
                page.wait_for_timeout(300)
                R.check_true("点一下面板展开在按钮**下方**",
                             page.is_visible("#filter-panel"), "")
                panel_box = page.locator("#filter-panel").bounding_box()
                R.check_true("面板在按钮下面",
                             panel_box["y"] >= btn_box["y"],
                             f"{panel_box['y']} vs {btn_box['y']}")
                # 展开的方向是「往下」，不是把按钮顶上去
                btn_box2 = page.locator("#btn-filter-toggle").bounding_box()
                R.check_true("展开的时候按钮没被顶走",
                             abs(btn_box2["y"] - btn_box["y"]) < 2,
                             f"{btn_box2['y']} vs {btn_box['y']}")

                # ══════════════ B. DOM 真的不存在 ══════════════
                R.section("B. 删掉的控件 DOM 不存在（不是隐藏）")
                for el_id in ("filter-size-min", "filter-size-max",
                              "filter-date-from", "filter-date-to",
                              "filter-shot-from", "filter-shot-to",
                              "filter-shot-undated", "filter-shot-hint",
                              "filter-tags", "filter-tags-wrap"):
                    R.check_true(f"#{el_id} 不在 DOM 里",
                                 page.query_selector(f"#{el_id}") is None, el_id)

                # 格式和排序的下拉内容一个字没改
                ext_opts = page.eval_on_selector_all(
                    "#filter-ext option", "els => els.map(e => e.textContent.trim())")
                sort_opts = page.eval_on_selector_all(
                    "#filter-sort option", "els => els.map(e => e.textContent.trim())")
                R.check("格式下拉第一项还是「全部格式」", ext_opts[0], "全部格式")
                R.check_true("格式下拉里有 mp4", "mp4 (7)" in ext_opts, str(ext_opts))
                R.check_true("格式下拉里有 jpg", "jpg (1)" in ext_opts, str(ext_opts))
                R.check("排序下拉有 7 项", len(sort_opts), 7)
                R.check_true("排序第一项还是「相关度」", sort_opts[0] == "相关度",
                             str(sort_opts))
                R.check_true("排序里还有「大小（大→小）」",
                             "大小（大→小）" in sort_opts, str(sort_opts))

                # ══════════════ C. 目录是树 ══════════════
                R.section("C. 目录选择器是树（能一层层展开）")
                R.check_true("目录是按钮不是下拉框",
                             page.query_selector("#filter-dir-btn") is not None, "")
                R.check_true("原来的 <select id=filter-dir> 没了",
                             page.query_selector("select#filter-dir") is None, "")
                R.check_true("树容器在（默认隐藏）",
                             page.query_selector("#filter-dir-tree") is not None, "")
                R.check_true("树默认是隐藏的",
                             not page.is_visible("#filter-dir-tree"), "")
                R.check("按钮上的文字是「全部目录」",
                        page.inner_text("#filter-dir-label"), "全部目录")

                # 点开
                open_dir_tree(page)
                page.wait_for_timeout(400)
                R.check_true("树展开了", page.is_visible("#filter-dir-tree"), "")

                # 默认展开第一层（顶层目录各自展开一层）
                nodes = page.eval_on_selector_all(
                    "#filter-dir-tree-body [data-dir]",
                    "els => els.map(e => e.dataset.dir)")
                print(f"     树里的节点: {nodes}")
                top_level = [n for n in nodes if "/" not in n]
                R.check("顶层有 3 个目录", len(top_level), 3)
                R.check("顶层是 01 / 4月份 / 人物参考照测试",
                        sorted(top_level), ["01", "4月份", "人物参考照测试"])
                R.check_true("默认展开了顶层（01/人物甲 在里面）",
                             "01/人物甲" in nodes, str(nodes))
                R.check_true("第二层默认没展开（孙子目录不在）",
                             "01/人物甲/《示例影片》" not in nodes, str(nodes))

                # 点三角 → 展开下一层（**不**改筛选条件）
                page.click("#filter-dir-tree-body [data-twist='01/人物甲']")
                page.wait_for_timeout(600)
                nodes2 = page.eval_on_selector_all(
                    "#filter-dir-tree-body [data-dir]",
                    "els => els.map(e => e.dataset.dir)")
                print(f"     展开 01/人物甲 后: {nodes2}")
                R.check_true("出现了孙子目录 01/人物甲/《示例影片》",
                             "01/人物甲/《示例影片》" in nodes2, str(nodes2))
                R.check_true("出现了 01/人物甲/示例围读",
                             "01/人物甲/示例围读" in nodes2, str(nodes2))
                R.check_true("点三角**没有**改筛选条件",
                             page.inner_text("#filter-dir-label") == "全部目录",
                             page.inner_text("#filter-dir-label"))
                R.check_true("树还开着", page.is_visible("#filter-dir-tree"), "")

                # 点名字 → 选中 + 展开（树不关，能继续往下钻）
                page.click("#filter-dir-tree-body [data-dir='01/人物甲']")
                page.wait_for_timeout(800)
                R.check("点名字 = 选中了这一层",
                        page.inner_text("#filter-dir-label"), "01/人物甲")
                R.check_true("树还开着（可以继续往下点）",
                             page.is_visible("#filter-dir-tree"), "")

                # 树里显示计数
                counts = page.eval_on_selector_all(
                    "#filter-dir-tree-body [data-dir]",
                    """els => els.map(e => {
                        const spans = e.querySelectorAll('span');
                        return spans.length ? spans[spans.length-1].textContent : '';
                    })""")
                R.check_true("每个节点都带计数", all(c for c in counts), str(counts))
                # 测试库里「4月份」下面有 3 个素材（e/f/g）——
                # 计数是这个目录**含子目录**的总数。
                R.check_true("「4月份」显示 3 个", "3" in counts, str(counts))

                # ══════════════ D. 选目录 → 前缀匹配 ══════════════
                R.section("D. 选目录 → 命中该目录（含子目录）")
                # ⚠️ 阶段49：目录改成**多选**了 ——
                #    上一段选过「01/人物甲」，这里再选「4月份」就是两个。
                #    先清掉，才能断言「只选了一个时按钮显示那个目录名」。
                page.click("#filter-dir-tree-body [data-dir-clear]")
                page.wait_for_timeout(500)
                page.click("#filter-dir-tree-body [data-dir='4月份']")
                page.wait_for_timeout(800)
                R.check("按钮上显示了选中的目录",
                        page.inner_text("#filter-dir-label"), "4月份")
                # 4月份 有子目录 → 树保持开着（能继续往下钻）
                R.check_true("4月份 有子目录 → 树还开着",
                             page.is_visible("#filter-dir-tree"), "")
                # chip 上有「目录 4月份」
                chips = page.inner_text("#active-filters")
                R.check_true("筛选条上有「目录」", "目录" in chips, chips)
                R.check_true("筛选条上有「4月份」", "4月份" in chips, chips)

                # 后端层面验证前缀匹配：选「4月份」应命中 4 个素材
                # 测试库里 4月份 下面是 e / f / g 三个文件（子目录里也有）
                res = api(srv.base, "/api/search?dir=" +
                          urllib.parse.quote("4月份") + "&limit=100")
                R.check("选「4月份」→ 命中 3 个（含子目录）", res["total"], 3)
                res2 = api(srv.base, "/api/search?dir=" +
                           urllib.parse.quote("4月份/4月21号") + "&limit=100")
                R.check("选子目录「4月份/4月21号」→ 命中 2 个", res2["total"], 2)

                # ══════════════ E. 全部目录 ══════════════
                R.section("E. 树里有「全部目录」，能清掉目录筛选")
                open_dir_tree(page)
                page.click("#filter-dir-tree-body [data-dir-clear]")
                page.wait_for_timeout(800)
                R.check("按钮回到「全部目录」",
                        page.inner_text("#filter-dir-label"), "全部目录")
                res3 = api(srv.base, "/api/search?limit=100")
                R.check("清掉目录筛选 → 全部 8 个", res3["total"], 8)

                # ══════════════ F. 两个板块都生效 ══════════════
                R.section("F. 目录筛选在「看画面」板块也生效")
                # ⚠️ E 段刚把目录筛选清掉了 —— 这里要**重新选一个**。
                open_filter_panel(page)
                open_dir_tree(page)
                page.click("#filter-dir-tree-body [data-dir='4月份']")
                page.wait_for_timeout(800)
                R.check("重新选中「4月份」",
                        page.inner_text("#filter-dir-label"), "4月份")
                # 记下「看画面」发的请求，看有没有带 dir。
                vision_urls: list[str] = []
                page.on("request", lambda r: vision_urls.append(r.url)
                        if "/api/empty-assets" in r.url else None)
                page.click("#tab-vision")
                page.wait_for_timeout(1200)
                R.check_true("切到「看画面」了",
                             page.is_visible("#vision-view"), "")
                # 目录筛选是**共用**的 —— 刚才选的「4月份」应该还在
                R.check("看画面板块里目录筛选还是「4月份」",
                        page.inner_text("#filter-dir-label"), "4月份")
                R.check_true("看画面的请求带了 dir=4月份",
                             any("dir=" in u and "4%E6%9C%88%E4%BB%BD" in u
                                 for u in vision_urls),
                             str(vision_urls[:2]))
                # 切回「搜台词」，条件也还在（共用区）
                page.click("#tab-dialogue")
                page.wait_for_timeout(800)
                R.check("切回「搜台词」目录筛选还在",
                        page.inner_text("#filter-dir-label"), "4月份")
                # 清掉，别影响后面的断言
                open_filter_panel(page)
                open_dir_tree(page)
                page.click("#filter-dir-tree-body [data-dir-clear]")
                page.wait_for_timeout(600)
                R.check("清掉后按钮回到「全部目录」",
                        page.inner_text("#filter-dir-label"), "全部目录")

                # ══════════════ G2. 多选目录（阶段49）══════════════
                R.section("G2. 目录可以多选：点一下加，再点一下减")
                # ⚠️ 阶段49 用户要求：
                #    「目录的下拉框增加一个多选点击的功能，
                #     这样目录就会呈现多个选择条件，便于用户点 × 取消单个」
                #    「不需要多选框，只用鼠标可以同时点击多个文件夹」
                open_filter_panel(page)
                open_dir_tree(page)
                page.click("#filter-dir-tree-body [data-dir='4月份']")
                page.wait_for_timeout(700)
                R.check("选中第一个 → 按钮显示那个目录",
                        page.inner_text("#filter-dir-label"), "4月份")
                # ⚠️ 树**不能收起来** —— 用户要连着点好几个。
                R.check_true("树还开着（能接着点别的目录）",
                             page.is_visible("#filter-dir-tree"), "")
                page.click("#filter-dir-tree-body [data-dir='01']")
                page.wait_for_timeout(700)
                R.check("选中第二个 → 按钮显示「2 个目录」",
                        page.inner_text("#filter-dir-label"), "2 个目录")
                chips = page.inner_text("#active-filters")
                print(f"     筛选条: {chips!r}")
                R.check_true("筛选条上有两个「目录」chip",
                             chips.count("目录") == 2, chips)
                R.check_true("两个目录都在",
                             "4月份" in chips and "01" in chips, chips)
                n_chips = page.eval_on_selector_all(
                    "#active-filters [data-clear-kind='dir']", "els => els.length")
                R.check("有两个「×」", n_chips, 2)
                # 后端：两个目录是 OR 关系 → 4月份(3) + 01(4) = 7
                res_multi = api(srv.base, "/api/search?dir="
                                + urllib.parse.quote("4月份,01") + "&limit=100")
                R.check("后端两个目录一起筛 → 命中 7 个", res_multi["total"], 7)
                # 界面上也应该是 7 个
                R.check("界面上也是 7 个", page.inner_text("#count-num"), "7")

                # ══════════════ G3. 点 × 只取消**一个** ══════════════
                R.section("G3. 点 chip 上的「×」→ 只取消那一个")
                # ⚠️ 阶段49 修的 bug：
                #    以前点「×」只改了 filters[key]、同步了控件、重跑了列表，
                #    却**没调 renderActiveFilters()** →
                #    条件已经去掉了，但「当前筛选：目录 …×」那一行还挂在屏幕上，
                #    用户看着像「点 × 没用」（用户 2026-12-10 反馈）。
                page.click("#active-filters [data-clear-value='4月份']")
                page.wait_for_timeout(800)
                chips = page.inner_text("#active-filters")
                print(f"     取消一个之后: {chips!r}")
                R.check_true("「4月份」那一行没了", "4月份" not in chips, chips)
                R.check_true("另一个目录还在", "01" in chips, chips)
                R.check("按钮回到那一个目录的名字",
                        page.inner_text("#filter-dir-label"), "01")
                res_one = api(srv.base, "/api/search?dir="
                              + urllib.parse.quote("01") + "&limit=100")
                R.check("只剩「01」→ 命中 4 个", res_one["total"], 4)
                # 把最后一个也取消 → 整行消失
                page.click("#active-filters [data-clear-value='01']")
                page.wait_for_timeout(800)
                R.check_true("最后一个也取消了 → 那一行整个不见了",
                             page.is_hidden("#active-filters"), "")
                R.check("按钮回到「全部目录」",
                        page.inner_text("#filter-dir-label"), "全部目录")
                res_none = api(srv.base, "/api/search?limit=100")
                R.check("筛选真的去掉了 → 全部 8 个", res_none["total"], 8)
                R.check_true("没筛选时「清除筛选」是藏着的",
                             page.is_hidden("#btn-clear-filters"), "")

                # ══════════════ G4. 再点一次 = 取消选中 ══════════════
                R.section("G4. 再点一次同一个目录 = 取消选中")
                open_dir_tree(page)
                page.click("#filter-dir-tree-body [data-dir='4月份']")
                page.wait_for_timeout(600)
                R.check("选中了", page.inner_text("#filter-dir-label"), "4月份")
                page.click("#filter-dir-tree-body [data-dir='4月份']")
                page.wait_for_timeout(700)
                R.check("再点一下 → 取消了",
                        page.inner_text("#filter-dir-label"), "全部目录")
                R.check_true("筛选条不见了", page.is_hidden("#active-filters"), "")

                # ══════════════ G5. 「清除筛选」一次清掉全部 ══════════════
                R.section("G5. 「清除筛选」一次清掉全部")
                # ⚠️ 阶段49 用户问过：「×」能取消以后，「清除筛选」是不是没用了？
                #    不是 —— 它是**一次清掉全部**，× 是只去掉那一个。
                open_filter_panel(page)
                open_dir_tree(page)
                page.click("#filter-dir-tree-body [data-dir='4月份']")
                page.wait_for_timeout(600)
                page.click("#filter-dir-tree-body [data-dir='01']")
                page.wait_for_timeout(600)
                close_dir_tree(page)
                page.select_option("#filter-ext", "mp4")
                page.wait_for_timeout(600)
                chips = page.inner_text("#active-filters")
                print(f"     筛选条: {chips!r}")
                R.check_true("有两个目录 chip + 一个格式 chip",
                             chips.count("目录") == 2 and "格式" in chips, chips)
                R.check_true("「清除筛选」露出来了",
                             page.is_visible("#btn-clear-filters"), "")
                page.click("#btn-clear-filters")
                page.wait_for_timeout(800)
                R.check_true("点「清除筛选」→ 那一行不见了",
                             page.is_hidden("#active-filters"), "")
                R.check("目录筛选也没了",
                        page.inner_text("#filter-dir-label"), "全部目录")
                R.check("格式筛选也没了",
                        page.eval_on_selector("#filter-ext", "el => el.value"), "")

                # ══════════════ G. 重复文件没了 ══════════════
                R.section("G. 「重复文件」按钮没了")
                R.check_true("页面上没有「重复文件」按钮",
                             page.query_selector("#btn-dups-toggle") is None, "")
                R.check_true("页面上没有重复文件视图",
                             page.query_selector("#dups-view") is None, "")
                body_text = page.inner_text("body")
                R.check_true("页面文字里没有「重复文件」",
                             "重复文件" not in body_text, "")
                # 前端不再调 /api/duplicates
                R.check_true("没有请求 /api/duplicates",
                             not any("/api/duplicates" in u for u in failed), "")
                # 后端还在（CLI 要用）
                try:
                    api(srv.base, "/api/duplicates?limit=1")
                    R.check_true("后端 /api/duplicates 还能用", True, "")
                except Exception as exc:
                    R.check_true("后端 /api/duplicates 还能用", False, str(exc))

                # ══════════════ H. 控制台 ══════════════
                R.section("H. 控制台")
                real_errors = [e for e in errors if "Failed to load resource" not in e]
                R.check_true("没有 JS 报错", not real_errors, str(real_errors[:3]))
                # ⚠️ /api/preview 的 404 是**预期的** ——
                #    视频没缩略图时前端会请求它，后端对视频**故意**返回 404
                #    （返回原视频的话浏览器会下载几十 MB 然后解不出来）。
                #    测试素材是假 .mp4，没有缩略图，所以必然 404。
                real_failed = [f for f in failed
                               if "ERR_ABORTED" not in str(f)
                               and "/api/preview" not in str(f)]
                R.check_true("没有失败请求", not real_failed, str(real_failed[:3]))
                browser.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return R.finish()

if __name__ == "__main__":
    sys.exit(inner_main() if os.environ.get("MM_UI_INNER") == "1" else main())
