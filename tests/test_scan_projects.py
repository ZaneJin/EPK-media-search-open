#!/usr/bin/env python3
"""「扫盘找项目」的测试。

跑法：
    python3 -I tests/test_scan_projects.py

测什么：
  A. 能找到盘上的项目（多个）
  B. 只认有 library.json 的目录（残留的 .素材库 不算）
  C. root 存的是相对路径时，解析出来还是对的
  D. 素材目录不在了 → root_missing=True（并排在最后）
  E. 跳过 exFAT 的 ._ 影子文件
  F. 跳过系统垃圾目录
  G. 深度限制生效
  H. 扫的是外置盘，不扫内置盘根目录
  I. API 端点返回的形状对
  J. 只读 —— 扫完不新增/不修改任何文件

⚠️ 为什么用 MM_SCAN_ROOTS 限定扫描范围：
   真实扫描会走遍 /Volumes/*（4TB 的盘要扫一会儿），
   而且扫到什么算什么 —— 测试没法断言。
   所以测试自己造一棵目录树，把根目录指过去。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
STAGE0_DIR = TESTS_DIR.parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
if str(STAGE0_DIR) not in sys.path:
    sys.path.insert(0, str(STAGE0_DIR))

from _common import Report  # noqa: E402

R = Report("扫盘找项目")


def make_library(data_dir: Path, root: Path, name: str,
                 store_root: str | None = None) -> Path:
    """造一个素材库目录：library.json + mini_media.db。"""
    data_dir.mkdir(parents=True, exist_ok=True)
    lib = {
        "format_version": 1,
        "name": name,
        "root": store_root if store_root is not None else "..",
        "created": "2026-11-30T10:00:00",
    }
    (data_dir / "library.json").write_text(
        json.dumps(lib, ensure_ascii=False, indent=2), encoding="utf-8")
    # 造一个真的 sqlite 库，好让 asset_count 能数出东西
    import sqlite3
    con = sqlite3.connect(str(data_dir / "mini_media.db"))
    try:
        con.execute("CREATE TABLE IF NOT EXISTS assets("
                    "asset_id INTEGER PRIMARY KEY, path TEXT, sha256 TEXT, "
                    "size_bytes INTEGER, mtime REAL, shot_date TEXT, "
                    "created_at TEXT)")
        con.executemany(
            "INSERT INTO assets(path, sha256, size_bytes, mtime) "
            "VALUES(?,?,?,?)",
            [(f"a{i}.jpg", f"h{i}", 100, 0.0) for i in range(3)])
        con.commit()
    finally:
        con.close()
    return data_dir


def scan(volume_root: Path, extra_dirs: list[Path] | None = None) -> dict:
    """在指定根目录下扫一次。

    直接调 volumes.scan_projects（不另起进程）——
    MM_SCAN_ROOTS 是**调用时**读的，所以在同一个进程里改环境变量就行。
    另起进程反而麻烦：-I 隔离模式会把 cwd 从 sys.path 里踢掉。
    """
    import volumes
    old = os.environ.get("MM_SCAN_ROOTS")
    os.environ["MM_SCAN_ROOTS"] = str(volume_root)
    try:
        return volumes.scan_projects(extra_dirs=extra_dirs or [])
    finally:
        if old is None:
            os.environ.pop("MM_SCAN_ROOTS", None)
        else:
            os.environ["MM_SCAN_ROOTS"] = old


def all_projects(result: dict) -> list[dict]:
    out = []
    for v in result.get("volumes", []):
        out.extend(v.get("projects", []))
    return out


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="mmscan_"))
    try:
        vol = tmp / "MyPassport"
        vol.mkdir()

        # ── 造场景 ──
        # 1) 正常项目 A
        proj_a = vol / "AI" / "books"
        proj_a.mkdir(parents=True)
        make_library(proj_a / ".素材库", proj_a, "books")
        # 2) 正常项目 B（深一点：5 层）
        proj_b = vol / "AI" / "示例项目" / "示例素材" / "6.1"
        proj_b.mkdir(parents=True)
        make_library(proj_b / ".素材库", proj_b, "6.1")
        # 3) 残留：有 mini_media.db 但**没有 library.json** → 不算项目
        stale = vol / "AI" / "示例项目" / "示例素材" / ".素材库"
        stale.mkdir(parents=True)
        (stale / "mini_media.db").write_bytes(b"x" * 100)
        # 4) exFAT 影子文件（不该被当成 library.json）
        shadow = vol / "AI" / "影子"
        shadow.mkdir(parents=True)
        (shadow / "._library.json").write_text("{}", encoding="utf-8")
        # 5) 系统垃圾目录里的项目（不该被找到）
        junk = vol / ".Trashes" / "X"
        junk.mkdir(parents=True)
        make_library(junk / ".素材库", junk, "垃圾项目")
        # 6) 素材目录被挪走了的项目 → root_missing
        # ⚠️ 注意：.素材库 是**在** root 里面的，删掉 root 就把 .素材库 也删了。
        #    真正会出现 root_missing 的情况是：library.json 里存的 root
        #    指向别处（数据目录在项目外面，或者库是跨卷建的）。
        #    这里模拟后者：root 存一个不存在的绝对路径。
        orphan = vol / "AI" / "孤儿项目"
        orphan.mkdir(parents=True)
        make_library(orphan / ".素材库", orphan, "孤儿项目",
                     store_root="/绝对路径/不存在的地方")

        # ── A. 能找到项目 ──
        R.section("A. 找到盘上的项目")
        result = scan(vol)
        names = sorted(p["name"] for p in all_projects(result))
        R.check_true("找到了 books 和 6.1",
                     "books" in names and "6.1" in names, str(names))

        # ── B. 只认有 library.json 的 ──
        R.section("B. 残留目录不算项目")
        R.check_true("没有 library.json 的 .素材库 不算项目",
                     ".素材库" not in names and "素材库" not in names,
                     str(names))

        # ── C. root 相对路径解析 ──
        R.section("C. root 存相对路径时解析正确")
        books = next(p for p in all_projects(result) if p["name"] == "books")
        # ⚠️ load_path 会 resolve（macOS 上 /var → /private/var），
        #    所以两边都要 resolve 再比。
        R.check("books 的 root 解析成素材目录",
                books["root"], str(proj_a.resolve()))
        R.check_true("books 的 root_missing 是 False",
                     books["root_missing"] is False, str(books))

        # ── D. 素材目录不在了 ──
        R.section("D. 素材目录不在了 → root_missing")
        orphan = next((p for p in all_projects(result)
                       if p["name"] == "孤儿项目"), None)
        R.check_true("孤儿项目被找到了", orphan is not None, str(names))
        if orphan:
            R.check_true("root_missing 是 True",
                         orphan["root_missing"] is True, str(orphan))

        # ── E. exFAT 影子文件 ──
        R.section("E. 跳过 exFAT 的 ._ 影子文件")
        R.check_true("._library.json 不算项目",
                     "影子" not in names, str(names))

        # ── F. 系统垃圾目录 ──
        R.section("F. 跳过系统垃圾目录")
        R.check_true(".Trashes 里的项目没被找到",
                     "垃圾项目" not in names, str(names))

        # ── G. 深度限制 ──
        R.section("G. 深度限制")
        deep = vol / "很" / "深" / "很" / "深" / "很" / "深" / "很" / "深" / "项目"
        deep.mkdir(parents=True)
        make_library(deep / ".素材库", deep, "太深了")
        result2 = scan(vol)
        names2 = sorted(p["name"] for p in all_projects(result2))
        R.check_true("超过深度限制的项目没被找到",
                     "太深了" not in names2, str(names2))
        R.check_true("深度内的项目还是能找到",
                     "6.1" in names2, str(names2))

        # ── H. 不扫内置盘根目录 ──
        R.section("H. 只扫外置盘，不扫内置盘")
        # 把扫描根指到内置盘的一个子目录，看它只在这个范围里找
        local = tmp / "本机"
        local.mkdir()
        make_library(local / ".素材库", local, "本机项目")
        result3 = scan(local)
        lnames = [p["name"] for p in all_projects(result3)]
        R.check_true("指定范围内能找到", "本机项目" in lnames, str(lnames))
        R.check_true("不会跑到范围外面去找",
                     "books" not in lnames, str(lnames))

        # ── I. 只读 ──
        R.section("I. 扫描是只读的")
        before = {}
        for p in sorted(vol.rglob("*")):
            if p.is_file():
                st = p.stat()
                before[str(p)] = (st.st_size, st.st_mtime)
        scan(vol)
        after = {}
        for p in sorted(vol.rglob("*")):
            if p.is_file():
                st = p.stat()
                after[str(p)] = (st.st_size, st.st_mtime)
        R.check_true("文件集合没变", sorted(after) == sorted(before),
                     f"before={len(before)} after={len(after)}")
        R.check_true("文件内容和时间戳都没变", after == before,
                     str([k for k in after if after[k] != before.get(k)][:3]))

        # ── J. API 端点 ──
        R.section("J. API 端点 /api/project/scan")
        import socket
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        cfg_path = tmp / "config.json"
        cfg_path.write_text(json.dumps({
            "root": str(proj_a), "data_dir": str(proj_a / ".素材库")}),
            encoding="utf-8")
        env = dict(os.environ,
                   MM_CONFIG=str(cfg_path),
                   MM_SCAN_ROOTS=str(vol))
        proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "api:app",
             "--host", "127.0.0.1", "--port", str(port)],
            cwd=str(STAGE0_DIR), env=env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        try:
            deadline = time.time() + 30
            ready = False
            while time.time() < deadline:
                if proc.poll() is not None:
                    raise RuntimeError("服务器启动失败：\n"
                                       + (proc.stdout.read() or ""))
                try:
                    with urllib.request.urlopen(
                            f"http://127.0.0.1:{port}/api/health",
                            timeout=1) as r:
                        if r.status == 200:
                            ready = True
                            break
                except (urllib.error.URLError, OSError):
                    time.sleep(0.3)
            if not ready:
                raise RuntimeError("服务器启动超时")

            with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/api/project/scan",
                    timeout=30) as r:
                body = json.loads(r.read().decode())
            R.check_true("返回 200 且有 volumes",
                         isinstance(body.get("volumes"), list), str(body)[:200])
            api_names = sorted(p["name"] for p in all_projects(body))
            R.check_true("API 找到了 books 和 6.1",
                         "books" in api_names and "6.1" in api_names,
                         str(api_names))
            R.check_true("返回里带 truncated 字段",
                         "truncated" in body, str(body.keys()))
            R.check_true("项目里有 asset_count",
                         all("asset_count" in p
                             for p in all_projects(body)), str(body)[:200])
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()

    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    return R.finish()


if __name__ == "__main__":
    sys.exit(main())
