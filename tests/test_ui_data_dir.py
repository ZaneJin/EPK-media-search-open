#!/usr/bin/env python3
"""阶段26：换数据目录之前先弹「要搬多少数据」的确认框。

跑法：
    python3 -I tests/test_ui_data_dir.py

测什么：
  A. 点「恢复默认」→ 弹确认框：目标位置、要搬的每一项、合计、目标盘剩余
  B. 框里写清了「帧集也跟着搬」（不搬的话看画面就没帧了）
  C. 点「取消」→ 什么都不搬（配置没变）
  D. 点「继续搬」→ 数据目录真的搬过去了
  E. 搬完之后占用那一行里能看到帧集的数量
  F. 控制台没有 JS 报错

⚠️ 这个测试会真的搬文件（都是临时目录里的）。
"""
from __future__ import annotations

import json
import os
import shutil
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

R = Report("阶段26 前端 UI：换数据目录的确认框")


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
    return subprocess_run(py)


def subprocess_run(py: str) -> int:
    return subprocess.run([py, "-I", __file__],
                          env={**os.environ, "MM_UI_INNER": "1"}).returncode


def inner_main() -> int:
    from playwright.sync_api import sync_playwright

    tmp = Path(tempfile.mkdtemp(prefix="mmuidir_"))
    try:
        root = tmp / "素材"
        root.mkdir(parents=True)
        (root / "镜头.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"0" * 80)
        data_dir = root / ".素材库"
        data_dir.mkdir()
        # 造一点数据：库 + 缩略图 + 帧集（让确认框里有东西可显示）
        (data_dir / "thumbs" / "ab").mkdir(parents=True)
        (data_dir / "thumbs" / "ab" / "cd.v1.jpg").write_bytes(b"\xff\xd8" + b"0" * 40)
        (data_dir / "frames" / "ef").mkdir(parents=True)
        (data_dir / "frames" / "ef" / "gh.zip").write_bytes(b"PK\x03\x04" + b"0" * 40)

        with TestServer(root, data_dir / "mini_media.db", data_dir / "thumbs",
                        data_dir=data_dir) as srv:
            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                page = browser.new_page()
                errors = console_errors_filtered(page)
                failed = failed_requests_filtered(page)

                page.goto(srv.base, wait_until="domcontentloaded")
                page.wait_for_timeout(900)

                # ⚠️⚠️ 千万别让测试碰用户**真实的**默认目录
                #    （~/Library/Application Support/mini-media）——
                #    「恢复默认」搬过去的就是那儿！
                #    （实测踩过：测试把自己的数据搬进了用户的默认目录，
                #     还把用户那个 159 KB 的库顶掉了 —— 多亏新加的「先备份」规则，
                #     用户的库被改名成了 .bak-20261207-182444 才没丢。）
                #    所以这里把「默认目录」这个接口的返回**换成临时目录**。
                default_dir = tmp / "默认目录"
                default_dir.mkdir()
                page.route("**/api/data-dir/default", lambda route: route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps({"data_dir": str(default_dir)},
                                    ensure_ascii=False)))

                page.click("#btn-settings")
                page.wait_for_timeout(600)

                R.section("A. 点「恢复默认」弹确认框")
                page.click("#btn-reset-data-dir")
                page.wait_for_selector("#project-modal:not(.hidden)", timeout=15000)
                title = page.inner_text("#pm-title")
                print(f"     标题: {title}")
                R.check_true("标题说清了是问要搬多少", "搬" in title, title)
                body_text = page.inner_text("#pm-body")
                print(f"     内容: {body_text[:200]}")
                R.check_true("框里写了目标位置", "数据目录" in body_text, body_text[:120])
                R.check_true("框里列了索引库", "索引库" in body_text, body_text[:120])
                R.check_true("框里列了缩略图", "缩略图" in body_text, body_text[:120])
                R.check_true("框里列了帧集", "帧集" in body_text, body_text[:120])
                R.check_true("框里写了合计", "合计" in body_text, body_text[:120])
                R.check_true("框里写了目标盘剩余空间", "剩余" in body_text, body_text[:120])
                R.check_true("框里说清了帧集也跟着搬",
                             "看画面" in body_text, body_text[:200])

                R.section("B. 点「取消」→ 什么都不搬")
                before = api(srv.base, "/api/config")["data_dir"]
                page.click("#pm-actions button:has-text('取消')")
                page.wait_for_timeout(600)
                R.check_true("弹窗关掉了", not page.is_visible("#project-modal"), "")
                after = api(srv.base, "/api/config")["data_dir"]
                R.check("配置没变（没搬）", after, before)

                R.section("C. 再点一次，选「继续搬」")
                page.click("#btn-reset-data-dir")
                page.wait_for_selector("#project-modal:not(.hidden)", timeout=15000)
                page.click("#pm-actions button:has-text('继续搬')")
                page.wait_for_timeout(2500)
                moved = api(srv.base, "/api/config")["data_dir"]
                R.check("数据目录搬到了默认位置", moved, str(default_dir.resolve()))
                R.check_true("默认位置上有库了",
                             (Path(moved) / "mini_media.db").exists(), moved)
                R.check_true("帧集也搬过去了",
                             (Path(moved) / "frames" / "ef" / "gh.zip").exists(),
                             str(list(Path(moved).iterdir())))

                R.section("D. 占用那一行里能看到帧集")
                page.click("#btn-settings")
                page.wait_for_timeout(1200)
                usage = page.inner_text("#data-dir-usage")
                print(f"     占用: {usage}")
                R.check_true("占用行里有帧集", "帧集" in usage, usage)

                R.section("E. 控制台")
                R.check_true("没有 JS 报错", not errors, str(errors))
                R.check_true("没有失败请求", not failed, str(failed))
                browser.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return R.finish()


import subprocess  # noqa: E402  （放在后面只是为了让上面的注释挨着用途）

if __name__ == "__main__":
    if os.environ.get("MM_UI_INNER") == "1":
        sys.exit(inner_main())
    sys.exit(main())
