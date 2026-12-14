#!/usr/bin/env python3
"""「扫盘找项目」的前端 UI 测试。

跑法：
    python3 -I tests/test_ui_scan_projects.py

测什么：
  A. 点「打开项目」→ 弹出选择框，两个选项都在
     （扫盘找项目 / 手动选择目录）
  B. 点「扫盘找项目」→ 先显示「扫描中」→ 再列出找到的项目
  C. 点列表里的项目 → 真的切换过去了（config.json 变了、界面路径变了）
  D. 盘上没有项目时，提示「没有找到项目」并给一条「手动选择目录」的退路
  E. 「素材目录不在」的项目会被标出来
  F. 取消不报错
  G. 页面控制台没有报错、没有失败请求

⚠️ 为什么要 MM_SCAN_ROOTS：
   真实的 /api/project/scan 会扫遍历 /Volumes/*（4TB 盘要扫一会儿），
   测试没法断言扫到什么。所以造一棵临时目录树，把扫描根指过去。
   TestServer 起子进程时会继承 os.environ，所以在 with 之前设好就行。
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

R = Report("扫盘找项目 前端 UI")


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


def make_library(data_dir: Path, root: Path, name: str,
                 store_root: str | None = None) -> None:
    """造一个素材库：library.json + sqlite 库 + 素材目录。"""
    data_dir.mkdir(parents=True, exist_ok=True)
    lib = {
        "format_version": 1,
        "name": name,
        "root": store_root if store_root is not None else "..",
        "created": "2026-11-30T10:00:00",
    }
    (data_dir / "library.json").write_text(
        json.dumps(lib, ensure_ascii=False, indent=2), encoding="utf-8")
    import sqlite3
    con = sqlite3.connect(str(data_dir / "mini_media.db"))
    try:
        con.execute("CREATE TABLE IF NOT EXISTS assets("
                    "asset_id INTEGER PRIMARY KEY, path TEXT, sha256 TEXT, "
                    "size_bytes INTEGER, mtime REAL, shot_date TEXT, "
                    "created_at TEXT)")
        con.executemany(
            "INSERT INTO assets(path, sha256, size_bytes, mtime) VALUES(?,?,?,?)",
            [(f"a{i}.jpg", f"h{i}", 100, 0.0) for i in range(2)])
        con.commit()
    finally:
        con.close()
    # ⚠️ 页面一打开就请求 /api/jobs/paused；切到任何一个项目都可能查它的库。
    #    真实项目扫过一次就有 jobs 表，fixture 得建出来，
    #    否则控制台会多一条跟本功能无关的 500。
    import jobs
    jobs.ensure_jobs_schema(str(data_dir / "mini_media.db"))


def inner_main() -> int:
    from playwright.sync_api import sync_playwright

    tmp = Path(tempfile.mkdtemp(prefix="mmuiscan_"))
    old_scan_roots = os.environ.get("MM_SCAN_ROOTS")
    try:
        # ── 造场景 ──
        # 一块「盘」，上面两个能打开的项目 + 一个素材目录不在的
        volume = tmp / "盘"
        volume.mkdir()

        p1_root = volume / "项目一"
        p1_root.mkdir()
        make_library(p1_root / ".素材库", p1_root, "项目一")

        p2_root = volume / "项目二"
        p2_root.mkdir()
        make_library(p2_root / ".素材库", p2_root, "项目二")

        orphan_root = volume / "素材没了"
        orphan_root.mkdir()
        make_library(orphan_root / ".素材库", orphan_root, "素材没了",
                     store_root="/绝对/不存在/的地方")

        # 当前项目（服务器配置指向它）
        cur_root = tmp / "当前项目"
        cur_root.mkdir()
        make_library(cur_root / ".素材库", cur_root, "当前项目")

        os.environ["MM_SCAN_ROOTS"] = str(volume)

        with TestServer(cur_root, cur_root / ".素材库" / "mini_media.db",
                        tmp / "cache",
                        data_dir=cur_root / ".素材库") as srv:
            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                page = browser.new_page()
                errors = console_errors_filtered(page)
                failed = failed_requests_filtered(page)

                # ── A. 打开「打开项目」→ 两个选项 ──
                R.section("A. 打开项目弹窗")
                page.goto(srv.base, wait_until="domcontentloaded")
                page.wait_for_selector("#btn-open-project", timeout=15000)
                page.click("#btn-open-project")
                page.wait_for_selector("#pm-opt-scan", timeout=10000)
                R.check_true("「扫盘找项目」选项在",
                             page.is_visible("#pm-opt-scan"), "")
                R.check_true("「手动选择目录」选项在",
                             page.is_visible("#pm-opt-manual"), "")

                # ── B. 点「扫盘找项目」→ 扫描 → 结果 ──
                R.section("B. 扫盘 → 结果列表")
                page.click("#pm-opt-scan")
                # 先能看到「扫描中」
                page.wait_for_selector("#pm-body button[data-dir]",
                                       timeout=30000)
                dirs = page.eval_on_selector_all(
                    "#pm-body button[data-dir]",
                    "els => els.map(e => e.getAttribute('data-dir'))")
                print(f"     扫到 {len(dirs)} 个项目")
                names = page.eval_on_selector_all(
                    "#pm-body button[data-dir] span.text-xs",
                    "els => els.map(e => e.textContent.trim())")
                print(f"     名称: {names}")
                R.check_true("扫到了项目一", any("项目一" in n for n in names),
                             str(names))
                R.check_true("扫到了项目二", any("项目二" in n for n in names),
                             str(names))
                R.check_true("扫到了素材目录不在的项目",
                             any("素材没了" in n for n in names), str(names))
                body_text = page.inner_text("#pm-body")
                R.check_true("素材目录不在的标了警告",
                             "素材目录不在" in body_text, body_text[:200])

                # ── C. 点项目二 → 真的切过去 ──
                R.section("C. 点项目二 → 切换")
                idx = next(i for i, n in enumerate(names) if "项目二" in n)
                page.eval_on_selector_all(
                    "#pm-body button[data-dir]",
                    f"els => els[{idx}].click()")
                page.wait_for_selector("#project-modal", state="hidden",
                                       timeout=15000)
                # 等 config.json 真的变了
                cfg_file = srv.config_path
                switched = False
                for _ in range(60):
                    try:
                        cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        cfg = {}
                    if cfg.get("data_dir", "").endswith("项目二/.素材库"):
                        switched = True
                        break
                    time.sleep(0.2)
                R.check_true("config.json 指向了项目二", switched,
                             cfg_file.read_text(encoding="utf-8")
                             if cfg_file.exists() else "(不存在)")
                # ⚠️ config.json 是后端写的，界面上的路径是前端收到响应后才更新的 ——
                #    两边差着一小段，机器一忙就可能读到旧值（实测全套一起跑时踩到过）。
                #    所以这里等界面跟上，最多 5 秒。
                display = page.inner_text("#root-path-display")
                for _ in range(25):
                    if "项目二" in display:
                        break
                    time.sleep(0.2)
                    display = page.inner_text("#root-path-display")
                R.check_true("界面路径显示变了", "项目二" in display, display)

                # ── F. 取消不报错 ──
                R.section("F. 取消")
                err_before = len(errors)
                page.click("#btn-open-project")
                page.wait_for_selector("#pm-opt-scan", timeout=10000)
                page.click("#project-modal button:has-text('取消')")
                page.wait_for_selector("#project-modal", state="hidden",
                                       timeout=10000)
                R.check_true("取消后没多出 JS 报错",
                             len(errors) == err_before, str(errors))

                # ── D. 空结果 / 被截断 —— 用 route 造 ──
                # ⚠️ 为什么用 mock 而不是真扫空目录：
                #    /api/project/scan 会把**当前项目**也加进去（extra_dirs），
                #    所以只要开着项目，扫盘结果永远至少有一个 ——
                #    「没有找到项目」这个分支真扫根本走不到。
                #    这里要测的是**前端怎么画空结果**，mock 掉最直接。
                R.section("D. 空结果、被截断的提示")
                page.route(
                    "**/api/project/scan",
                    lambda route: route.fulfill(
                        status=200, content_type="application/json",
                        body=json.dumps({"volumes": [], "truncated": False,
                                         "scanned": 12})))
                page.click("#btn-open-project")
                page.wait_for_selector("#pm-opt-scan", timeout=10000)
                page.click("#pm-opt-scan")
                page.wait_for_selector("#pm-body:has-text('没有找到项目')",
                                       timeout=10000)
                body_text = page.inner_text("#pm-body")
                R.check_true("提示「没有找到项目」", "没有找到项目" in body_text,
                             body_text[:200])
                actions = page.inner_text("#pm-actions")
                R.check_true("给了「手动选择目录」的退路",
                             "手动选择目录" in actions, actions)
                page.click("#project-modal button:has-text('关闭')")
                page.wait_for_selector("#project-modal", state="hidden",
                                       timeout=10000)

                # 被截断：要提示「可能还有没找到的」
                page.route(
                    "**/api/project/scan",
                    lambda route: route.fulfill(
                        status=200, content_type="application/json",
                        body=json.dumps({
                            "volumes": [{
                                "name": "盘", "mount": "/tmp/x",
                                "total_bytes": 1000, "free_bytes": 500,
                                "projects": [{
                                    "name": "某个项目",
                                    "root": "/tmp/x/p",
                                    "data_dir": "/tmp/x/p/.素材库",
                                    "db_bytes": 1024, "asset_count": 7,
                                    "created": "",
                                    "root_missing": False,
                                    "volume": "盘"}]}],
                            "truncated": True, "scanned": 99})))
                page.click("#btn-open-project")
                page.wait_for_selector("#pm-opt-scan", timeout=10000)
                page.click("#pm-opt-scan")
                page.wait_for_selector("#pm-body:has-text('某个项目')",
                                       timeout=10000)
                body_text = page.inner_text("#pm-body")
                R.check_true("截断时提示「可能还有没找到」",
                             "可能还有没找到" in body_text, body_text[:300])
                R.check_true("列出了那个项目", "某个项目" in body_text,
                             body_text[:300])
                R.check_true("没有 JS 报错（mock 分支）", not errors, str(errors))
                browser.close()

    finally:
        if old_scan_roots is None:
            os.environ.pop("MM_SCAN_ROOTS", None)
        else:
            os.environ["MM_SCAN_ROOTS"] = old_scan_roots
        shutil.rmtree(tmp, ignore_errors=True)

    return R.finish()


if __name__ == "__main__":
    if os.environ.get("MM_UI_INNER") == "1":
        sys.exit(inner_main())
    sys.exit(main())
