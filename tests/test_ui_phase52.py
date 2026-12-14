#!/usr/bin/env python3
"""阶段52 前端 UI：帧太少 → 「空镜 / 有人」的判定不可靠（要提示用户）。

跑法：
    python3 -I tests/test_ui_phase52.py

测什么：
  A. 有效帧 < 6 的素材 → 看画面板块顶部出现黄色提示条
  B. 提示条里说了「几个素材不可靠」和「换密集档」这个动作
  C. 每一条结果上标出「⚠ 帧太少」
  D. 全部素材都够帧 → **不出现**提示条（不能变成噪声）
  E. 控制台没有 JS 报错

⚠️ 全程**只看 DOM**，不截图 —— 项目硬约束（帧图/截图进上下文会被拦）。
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
import zipfile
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

R = Report("阶段52 前端 UI：帧太少 → 空镜判定不可靠的提示")

N_THIN = 2      # 帧太少的素材
N_OK = 3        # 帧够的素材


def seed_db(db: Path, data_dir: Path, thin: int, ok: int) -> None:
    """造一份「有人做过检测」的库。

    thin 个素材只抽了 2 帧（稀疏档的短片）→ 判定不可靠；
    ok 个素材抽了 8 帧 → 判定可靠。
    """
    import mini_media_db as mdb
    import vision as vis

    rel = "frames/aa/bb.zip"
    zpath = data_dir / rel
    zpath.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(str(zpath), "w", zipfile.ZIP_STORED) as z:
        for fi in range(8):
            z.writestr(f"{fi:03d}.jpg", b"\xff\xd8\xff\xe0" + bytes([fi]) * 64)
        z.writestr("meta.json", json.dumps({
            "algo_ver": 2, "tier": "standard", "sha256": "x",
            "duration_s": 40.0, "frame_count": 8,
            "frames": [{"idx": i, "member": f"{i:03d}.jpg", "t": 1.0 + i * 5.0}
                       for i in range(8)],
        }))

    con = mdb.connect(str(db))
    vis.ensure_visual_schema(con)
    total = thin + ok
    for i in range(total):
        name = f"P{i:05d}.MOV"
        con.execute(
            "INSERT INTO assets(path, sha256, size_bytes, mtime) VALUES(?,?,?,?)",
            (name, f"sha_{i}", 100, 1700000000.0 + i))
        aid = int(con.execute(
            "SELECT asset_id FROM assets WHERE path=?", (name,)).fetchone()[0])
        con.execute(
            "INSERT INTO assets_fts(rowid, path, path_rev, tags) VALUES(?,?,?,?)",
            (aid, name, name[::-1], ""))
        frames_total = 2 if i < thin else 8
        con.execute(
            "INSERT INTO asset_visual(asset_id, frames_total, frames_person, "
            "person_ratio, is_empty, model, algo_ver) VALUES(?,?,?,?,?,?,?)",
            (aid, frames_total, 0, 0.0, 1, vis.DEFAULT_MODEL, vis.ALGO_VER))
        con.execute(
            "INSERT INTO visual_runs(asset_id, sha256, model, algo_ver) VALUES(?,?,?,?)",
            (aid, f"sha_{i}", vis.DEFAULT_MODEL, vis.ALGO_VER))
        con.execute(
            "INSERT OR REPLACE INTO frame_sets"
            "(asset_id, sha256, zip_path, frame_count, duration_s, algo_ver,"
            " tier, total_bytes, meta_json) VALUES(?,?,?,?,?,?,?,?,?)",
            (aid, f"sha_{i}", rel, frames_total, 40.0, 2, "standard", 200,
             json.dumps({"frames": [{"idx": 0, "t": 1.0}]})))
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

    tmp = Path(tempfile.mkdtemp(prefix="mmuiphase52-"))
    try:
        # ══════════════ A/B/C：有帧太少的素材 ══════════════
        root = tmp / "素材"
        root.mkdir(parents=True)
        for i in range(N_THIN + N_OK):
            (root / f"P{i:05d}.MOV").write_bytes(b"\x00" * 100)
        data_dir = root / ".素材库"
        data_dir.mkdir(parents=True, exist_ok=True)
        db = data_dir / "mini_media.db"
        seed_db(db, data_dir, N_THIN, N_OK)

        with TestServer(root, db, tmp / "cache", data_dir=data_dir) as srv:
            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                page = browser.new_page()
                errors = console_errors_filtered(page)
                failed = failed_requests_filtered(page)
                page.goto(srv.base, wait_until="domcontentloaded")
                page.wait_for_timeout(1200)
                page.click("#tab-vision")
                page.wait_for_timeout(1500)

                R.section("A. 有帧太少的素材 → 顶部出现提示条")
                R.check_true("提示条看得见",
                             page.is_visible("#vision-thin-warning"), "")
                text = (page.inner_text("#vision-thin-warning-text") or "").strip()
                R.check_true(f"提示里说了「{N_THIN} 个视频」（实际：{text}）",
                             f"{N_THIN} 个视频" in text, text)
                R.check_true("提示里说了「密集」档这个动作",
                             "密集" in text, text)
                R.check_true("提示里说了 6 帧这个门槛", "6" in text, text)

                R.section("C. 每条结果上标出「帧太少」")
                rows = page.query_selector_all("#vision-list > div")
                R.check("结果行数", len(rows), N_THIN + N_OK)
                marks = page.query_selector_all("#vision-list span")
                texts = [m.inner_text().strip() for m in marks]
                n_mark = sum(1 for t in texts if "帧太少" in t)
                R.check("标了「帧太少」的行数", n_mark, N_THIN)

                R.section("C2. 切到别的模式 → 提示条收起来")
                # ⚠️ 「空镜 / 有人」这个判定只出现在「搜文件名」模式，
                #    别的模式说「判定不可靠」是误导。
                page.click("#vmode-scene")
                page.wait_for_timeout(800)
                R.check_true("切到「搜画面内容」后提示条不显示",
                             not page.is_visible("#vision-thin-warning"), "")
                page.click("#vmode-file")
                page.wait_for_timeout(1200)
                R.check_true("切回「搜文件名」提示条又回来了",
                             page.is_visible("#vision-thin-warning"), "")

                R.section("E. 控制台没有 JS 报错")
                R.check("没有 JS 报错", errors, [])
                R.check("没有失败的请求", failed, [])

        # ══════════════ D. 都够帧 → 不出现提示条 ══════════════
        R.section("D. 全部素材都够帧 → 不出现提示条")
        root2 = tmp / "素材2"
        root2.mkdir(parents=True)
        for i in range(N_OK):
            (root2 / f"Q{i:05d}.MOV").write_bytes(b"\x00" * 100)
        data_dir2 = root2 / ".素材库"
        data_dir2.mkdir(parents=True, exist_ok=True)
        db2 = data_dir2 / "mini_media.db"
        seed_db(db2, data_dir2, 0, N_OK)

        with TestServer(root2, db2, tmp / "cache2", data_dir=data_dir2) as srv2:
            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                page = browser.new_page()
                page.goto(srv2.base, wait_until="domcontentloaded")
                page.wait_for_timeout(1200)
                page.click("#tab-vision")
                page.wait_for_timeout(1500)
                R.check_true("提示条不出现",
                             not page.is_visible("#vision-thin-warning"), "")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return R.finish()


if __name__ == "__main__":
    if os.environ.get("MM_UI_INNER"):
        sys.exit(inner_main())
    sys.exit(main())
