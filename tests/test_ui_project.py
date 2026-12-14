#!/usr/bin/env python3
"""阶段8：新建项目 / 打开项目 的前端 UI 测试。

跑法：
    python3 -I tests/test_ui_project.py

测什么：
  A. 新建项目：弹窗流程（选根目录 → 选数据目录 → 填名字 → 建库）
  B. 新建项目：按 Esc 取消不卡死（Promise 必须能 resolve）
  C. 打开项目：选对目录 → 直接用已有索引，**不扫描**
  D. 打开项目：选错目录 → 出现「你是不是想选 X」的可点按钮 → 一点就开
  E. 页面控制台没有 JS 报错

⚠️ 原生文件夹选择器（osascript）在测试里点不了，
   所以用 Playwright 的 route() 把 /api/pick-folder 拦下来，
   直接返回我们指定的路径。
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

R = Report("阶段8 前端 UI：新建/打开项目")


def main() -> int:
    # playwright 装在独立的解释器里（通常是 ~/.cache/mini-media-pwvenv），
    # 项目的 venv 里没有。所以外层负责找到它并转发过去 ——
    # 直接在当前解释器里 import playwright 会 ModuleNotFoundError。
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
    """真正跑测试（在装了 playwright 的解释器里执行）。"""
    from playwright.sync_api import sync_playwright

    tmp = Path(tempfile.mkdtemp(prefix="mmuiproj_"))
    try:
        # 项目文件夹
        root = tmp / "电影特辑_2026"
        (root / "幕前准备").mkdir(parents=True)
        (root / "拍摄时花絮").mkdir(parents=True)
        (root / "幕前准备" / "示例场次.jpg").write_bytes(
            b"\xff\xd8\xff\xe0" + b"0" * 80)
        (root / "拍摄时花絮" / "花絮.mp4").write_bytes(b"\x00" * 100)
        data_dir = root / ".素材库"
        # 另一个目录 —— 用来测「选错目录」
        wrong_dir = tmp / "随便一个文件夹"
        wrong_dir.mkdir()

        db = tmp / "db" / "mini_media.db"
        cache = tmp / "cache"
        db.parent.mkdir(parents=True, exist_ok=True)

        with TestServer(root, db, cache, data_dir=data_dir) as srv:
            # 选文件夹时弹出来的路径（route 拦下来直接给）
            picker_result = {"canceled": False, "path": str(root)}
            picker_status = {"code": 200}

            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                page = browser.new_page()
                errors = console_errors_filtered(page)
                failed = failed_requests_filtered(page)

                def route_picker(route):
                    code = picker_status["code"]
                    body = (json.dumps({"detail": "找不到 osascript"})
                            if code != 200 else json.dumps(dict(picker_result)))
                    route.fulfill(status=code, content_type="application/json",
                                  body=body)

                page.route("**/api/pick-folder", route_picker)

                def click_open_project():
                    """点「打开项目」→ 在新选择框里走「手动选择目录」。

                    阶段8 补之后，「打开项目」先弹一个二选一对话框
                    （扫盘找项目 / 手动选择目录），手动那条才是老的
                    原生选择器流程。这个测试测的是手动流程，所以要点两下。
                    """
                    page.click("#btn-open-project")
                    page.wait_for_selector("#pm-opt-manual", timeout=10000)
                    page.click("#pm-opt-manual")

                page.goto(srv.base, wait_until="domcontentloaded")
                page.wait_for_timeout(400)

                # ── A. 新建项目 ──
                R.section("A. 新建项目")
                page.click("#btn-new-project")

                # 第一步：选完根目录后弹出「数据目录放哪」
                page.wait_for_selector("#project-modal:not(.hidden)",
                                       timeout=15000)
                R.check_true("弹出了「数据和缩略图放哪」",
                             "数据和缩略图放哪" in page.inner_text("#pm-title"),
                             page.inner_text("#pm-title"))
                R.check_true("给出了建议位置",
                             str(data_dir) in page.inner_text("#pm-body"),
                             page.inner_text("#pm-body")[:200])

                page.click("text=用建议位置")

                # 第二步：项目名
                page.wait_for_selector("#pm-name", timeout=10000)
                R.check_true("弹出了「项目叫什么名字」",
                             "项目叫什么名字" in page.inner_text("#pm-title"),
                             page.inner_text("#pm-title"))
                # 默认值是文件夹名
                default_name = page.input_value("#pm-name")
                R.check("默认项目名是文件夹名", default_name, "电影特辑_2026")

                page.fill("#pm-name", "电影特辑 2026")
                page.click("text=创建")

                # 建库后弹窗应该关掉
                page.wait_for_selector("#project-modal", state="hidden", timeout=15000)
                R.check_true("建完后弹窗关掉了", True)

                # library.json 真的写出来了
                #
                # ⚠️ **要等一下** —— 弹窗关掉**不等于**文件写好了：
                #    「填项目名」那个弹窗是**先关**、然后才发 POST 的
                #    （handleNewProject：askProjectName 返回名字 → 才建库）。
                #    所以弹窗一关就查文件，会偶发地查了个空
                #    （实测 3 次里挂 1 次）。
                deadline = time.time() + 15
                while time.time() < deadline and not (data_dir / "library.json").exists():
                    time.sleep(0.2)
                R.check_true("library.json 写好了",
                             (data_dir / "library.json").exists(),
                             str(list(data_dir.iterdir()) if data_dir.exists()
                                 else "数据目录不存在"))
                if (data_dir / "library.json").exists():
                    lib = json.loads((data_dir / "library.json").read_text("utf-8"))
                    R.check("项目名写对了", lib.get("name"), "电影特辑 2026")

                # 顶栏的路径显示换成了新项目
                page.wait_for_timeout(1500)
                R.check_true("顶栏显示了新项目",
                             "电影特辑_2026" in page.inner_text("#root-path-display"),
                             page.inner_text("#root-path-display"))

                # ── B. Esc 取消不卡死 ──
                R.section("B. 按 Esc 取消不卡死")
                page.click("#btn-new-project")
                page.wait_for_selector("#project-modal:not(.hidden)",
                                       timeout=15000)
                page.keyboard.press("Escape")
                page.wait_for_selector("#project-modal", state="hidden", timeout=5000)
                R.check_true("Esc 关掉了弹窗", True)
                # ⚠️ 关键：Esc 之后 Promise 必须 resolve，
                #    否则 handleNewProject 永远挂在那里，
                #    后面的「打开项目」按钮点了也没反应。
                page.wait_for_timeout(500)
                R.check_true("Esc 之后按钮恢复可点",
                             page.is_enabled("#btn-new-project"),
                             "按钮还是灰的 —— Promise 没 resolve")

                # ── C. 打开项目（选对目录）──
                R.section("C. 打开项目")
                picker_result["path"] = str(data_dir)   # 先设好，再点
                # 先看新选择框：扫盘找项目 / 手动选择目录都在
                page.click("#btn-open-project")
                page.wait_for_selector("#pm-opt-scan", timeout=10000)
                R.check_true("选择框有「扫盘找项目」",
                             page.is_visible("#pm-opt-scan"), "")
                R.check_true("选择框有「手动选择目录」",
                             page.is_visible("#pm-opt-manual"), "")
                page.click("#pm-opt-manual")   # 走手动那条路
                page.wait_for_timeout(2500)
                R.check_true("打开后弹窗没有报错",
                             page.is_hidden("#project-modal"),
                             page.inner_text("#project-modal"))

                # 打开项目**不扫描** —— 数据库里的记录数不变
                import sqlite3
                con = sqlite3.connect(str(data_dir / "mini_media.db"))
                try:
                    n = con.execute("SELECT COUNT(*) FROM assets").fetchone()[0]
                except sqlite3.Error:
                    n = -1
                finally:
                    con.close()
                R.check_true("打开项目没有触发扫描（记录数没变）",
                             n == 2, f"assets={n}，期望 2（扫描一次的结果）")

                # ── D. 选错目录 ──
                R.section("D. 选错目录时的可点建议按钮")
                picker_result["path"] = str(root)      # 选了项目根目录
                click_open_project()
                page.wait_for_selector("#project-modal:not(.hidden)",
                                       timeout=15000)
                R.check_true("弹出了「这不是素材库的数据目录」",
                             "不是素材库" in page.inner_text("#pm-title"),
                             page.inner_text("#pm-title"))
                R.check_true("有可点的建议按钮",
                             page.is_visible("#pm-suggestion"),
                             "没找到 #pm-suggestion")
                if page.is_visible("#pm-suggestion"):
                    R.check_true("建议路径是对的",
                                 str(data_dir.resolve()) in
                                 page.inner_text("#pm-suggestion"),
                                 page.inner_text("#pm-suggestion"))

                    # 点一下 → 应该直接打开这个项目
                    page.click("#pm-suggestion")
                    page.wait_for_timeout(2500)
                    R.check_true("点建议按钮后弹窗关掉了",
                                 page.is_hidden("#project-modal"),
                                 page.inner_text("#project-modal"))
                    R.check_true("项目打开了（顶栏显示项目名）",
                                 "电影特辑" in page.inner_text("#root-path-display"),
                                 page.inner_text("#root-path-display"))

                # ── E. 无关目录不给瞎猜 ──
                R.section("E. 无关目录")
                picker_result["path"] = str(wrong_dir)
                click_open_project()
                page.wait_for_selector("#project-modal:not(.hidden)",
                                       timeout=15000)
                R.check_true("无关目录不显示建议按钮",
                             page.is_hidden("#pm-suggestion"),
                             "不该给建议")
                # 阶段23：同步后提醒条上也有个「知道了」，所以要点弹窗里的那个。
                page.click("#pm-actions button:has-text('知道了')")
                page.wait_for_selector("#project-modal", state="hidden", timeout=5000)

                # ── F. 用户在原生对话框点「取消」──
                #    （原 test_ui_picker.py 删掉后，覆盖挪到这里）
                R.section("F. 用户取消")
                picker_result["canceled"] = True
                before = page.inner_text("#root-path-display")
                click_open_project()
                page.wait_for_timeout(1500)
                R.check("取消后项目没变",
                        page.inner_text("#root-path-display"), before)
                R.check_true("取消后按钮恢复可点",
                             page.is_enabled("#btn-open-project"),
                             "按钮还是灰的")
                R.check_true("取消不弹错误提示",
                             "失败" not in page.inner_text("#toast-message"),
                             page.inner_text("#toast-message"))
                R.check_true("取消不弹对话框",
                             page.is_hidden("#project-modal"),
                             "取消不该弹窗")
                picker_result["canceled"] = False

                # ── G. 后端报错 ──
                R.section("G. 后端报错")
                picker_status["code"] = 500
                click_open_project()
                page.wait_for_timeout(1500)
                toast = page.inner_text("#toast-message")
                print(f"    toast: {toast}")
                R.check_true("报错时有提示", "失败" in toast, toast)
                R.check_true("报错后按钮恢复可点",
                             page.is_enabled("#btn-open-project"),
                             "按钮还是灰的")
                picker_status["code"] = 200

                # ── H. 控制台 ──
                R.section("H. 页面控制台")
                # ⚠️ 这两个是**故意**触发的：
                #    /api/project/open 的 400（D 段选错目录、E 段无关目录），
                #    /api/pick-folder 的 500（G 段后端报错）。
                #    那是功能的一部分，不能算失败。
                EXPECTED_400 = ("/api/project/open", "/api/pick-folder")

                def _unexpected(items):
                    return [i for i in items
                            if not any(e in i for e in EXPECTED_400)]

                real_errors = _unexpected(errors)
                R.check_true("没有 JS 报错", not real_errors,
                             "; ".join(real_errors[:3]))
                real_failed = _unexpected(failed)
                R.check_true("没有失败请求", not real_failed,
                             "; ".join(real_failed[:3]))

                browser.close()

    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    return R.finish()


if __name__ == "__main__":
    sys.exit(inner_main() if os.environ.get("MM_UI_INNER") else main())
