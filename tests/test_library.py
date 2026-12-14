#!/usr/bin/env python3
"""阶段7：数据目录的单元测试。

跑法：
    python3 -I stage0/tests/test_library.py

覆盖：
  [1] 路径存取（同卷存相对、跨卷存绝对）
  [2] 边界防御（数据目录 == 素材目录 / 互相包含 → 拒绝）
  [3] 迁移（数据库搬走、缩略图搬走、缩略图跳过）
  [4] library.json 读写
  [5] 占用统计
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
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

import library  # noqa: E402

R = Report("阶段7 数据目录")


def make_db(path: Path, n: int = 5) -> None:
    """造一个有数据的库。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path))
    con.execute("CREATE TABLE IF NOT EXISTS assets(asset_id INTEGER PRIMARY KEY, path TEXT)")
    for i in range(n):
        con.execute("INSERT INTO assets(path) VALUES(?)", (f"文件{i}.jpg",))
    con.commit()
    con.close()


def make_thumbs(d: Path, n: int = 3) -> None:
    d.mkdir(parents=True, exist_ok=True)
    for i in range(n):
        sub = d / f"{i:02d}"
        sub.mkdir(exist_ok=True)
        (sub / f"hash{i}.v1.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"x" * 100)


def _find_other_volume(base: Path) -> Path | None:
    """找一个跟 base 不同卷的已挂载目录。找不到返回 None。

    用来测「跨卷存绝对路径」这条 —— 必须真的有两个卷才能测，
    只有一个卷时这条断言没有意义（跳过比硬造好）。
    """
    try:
        base_dev = os.stat(base).st_dev
    except OSError:
        return None
    # ⚠️ **/Volumes 是 macOS 独有的** —— Linux 上压根没这个目录，
    #    iterdir() 会抛 FileNotFoundError，把**整个套件**带崩。
    #    这种盘上「只有一个卷」，返回 None 让调用方跳过就行。
    volumes = Path("/Volumes")
    if not volumes.is_dir():
        return None
    for p in sorted(volumes.iterdir()):
        try:
            if os.stat(p).st_dev != base_dev:
                return p
        except OSError:
            continue
    return None


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="mmlib_"))
    try:
        # ── [1] 路径存取 ──
        R.section("1. 路径存取")
        data_dir = tmp / "data"
        data_dir.mkdir()
        # 同卷 → 相对路径
        stored = library.store_path(tmp / "素材", data_dir)
        R.check_true("同卷存相对路径",
                     not Path(stored).is_absolute(), stored)
        back = library.load_path(stored, data_dir)
        R.check("相对路径能还原成同一个绝对路径",
                back, (tmp / "素材").resolve())

        # ⚠️ 目标路径**还不存在**时也要能判断同卷 ——
        #    用户选一个还没建的新文件夹是很常见的。
        stored_new = library.store_path(tmp / "还不存在的目录", data_dir)
        R.check_true("目标不存在时也存相对路径",
                     not Path(stored_new).is_absolute(), stored_new)

        # 跨卷 → 绝对路径。
        # 需要真的挂了两个卷才能测；只有一个卷时跳过（不硬造）。
        other_vol = _find_other_volume(tmp)
        if other_vol is None:
            R.skip("跨卷存绝对路径", "这台机器只挂了一个卷")
        else:
            stored_abs = library.store_path(other_vol, data_dir)
            R.check_true("跨卷存绝对路径",
                         Path(stored_abs).is_absolute(), stored_abs)
            R.check("绝对路径能还原",
                    library.load_path(stored_abs, data_dir),
                    other_vol.resolve())

        # ── [2] 边界防御 ──
        R.section("2. 边界防御")
        root = tmp / "素材"
        root.mkdir()

        def expect_error(name: str, data_dir_p: Path, root_p: Path) -> None:
            try:
                library.check_data_dir(data_dir_p, root_p)
                R.check_true(name, False, "没有拒绝")
            except library.DataDirError as e:
                R.check_true(name, True)
                R.check_true(f"{name}（原因可读）", len(str(e)) > 10, str(e))

        expect_error("数据目录 == 素材目录 → 拒绝", root, root)
        expect_error("数据目录在素材目录里面 → 拒绝", root / "内部", root)
        expect_error("素材目录在数据目录里面 → 拒绝", tmp, tmp / "素材")

        # 不重叠 → 放行
        try:
            library.check_data_dir(tmp / "别的地方", root)
            R.check_true("不重叠时放行", True)
        except library.DataDirError as e:
            R.check_true("不重叠时放行", False, str(e))

        # 不可写 → 拒绝
        try:
            library.check_writable(tmp / "根本不存在" / "更深" / "再深")
            R.check_true("上级目录不存在 → 拒绝", False, "没拒绝")
        except library.DataDirError as e:
            R.check_true("上级目录不存在 → 拒绝", True)

        # ── [3] 迁移 ──
        R.section("3. 迁移")
        old_db = tmp / "old" / "mini_media.db"
        old_cache = tmp / "old" / "thumbs"
        make_db(old_db, 5)
        make_thumbs(old_cache, 3)

        new_dir = tmp / "new_data"
        rep = library.migrate_to_data_dir(old_db, old_cache, new_dir)
        R.check_true("数据库搬走了", rep["db_moved"], str(rep))
        R.check_true("缩略图搬走了", rep["thumbs_moved"], str(rep))
        R.check("搬了 3 个缩略图文件", rep["thumb_files"], 3)
        R.check_true("旧数据库文件没了", not old_db.exists())
        R.check_true("新数据库文件在",
                     library.db_path(new_dir).exists(),
                     str(library.db_path(new_dir)))
        R.check_true("新缩略图目录在",
                     library.thumbs_dir(new_dir).is_dir())
        R.check("新库里数据没丢",
                sqlite3.connect(str(library.db_path(new_dir)))
                .execute("SELECT COUNT(*) FROM assets").fetchone()[0], 5)
        R.check("缩略图文件数对",
                len(list(library.thumbs_dir(new_dir).rglob("*.jpg"))), 3)

        # 跳过缩略图
        old_db2 = tmp / "old2" / "mini_media.db"
        old_cache2 = tmp / "old2" / "thumbs"
        make_db(old_db2, 2)
        make_thumbs(old_cache2, 4)
        new_dir2 = tmp / "new_data2"
        rep2 = library.migrate_to_data_dir(old_db2, old_cache2, new_dir2,
                                          move_thumbs=False)
        R.check_true("数据库还是搬了", rep2["db_moved"], str(rep2))
        R.check_true("缩略图标记为跳过", rep2["thumbs_skipped"], str(rep2))
        R.check_true("旧缩略图还在原地", old_cache2.is_dir())
        R.check_true("新目录里没有缩略图",
                     not library.thumbs_dir(new_dir2).is_dir()
                     or not list(library.thumbs_dir(new_dir2).rglob("*.jpg")))

        # ── [4] library.json ──
        R.section("4. library.json")
        lib = library.write_library(new_dir, tmp / "素材", name="我的库")
        R.check("名字写进去了", lib["name"], "我的库")
        R.check_true("root 存的是相对路径",
                     not Path(lib["root"]).is_absolute(), lib["root"])
        on_disk = json.loads(library.library_path(new_dir).read_text("utf-8"))
        R.check("格式版本", on_disk["format_version"],
                library.LIBRARY_FORMAT_VERSION)
        read_back = library.read_library(new_dir)
        R.check("能读回来", read_back["name"], "我的库")
        # 用存的 root 反推绝对路径
        resolved_root = library.load_path(on_disk["root"], new_dir)
        R.check("反推的素材目录正确", resolved_root, (tmp / "素材").resolve())

        # 坏文件 → None，不崩
        library.library_path(new_dir).write_text("这不是 JSON", encoding="utf-8")
        R.check("坏文件返回 None（不抛异常）",
                library.read_library(new_dir), None)

        # 空 data_dir → 什么都不做。
        # ⚠️ Path("") 是 "."，不拦的话 library.json 会落到**当前工作目录** ——
        #    谁也想不到的地方，还会被 git 当成源码。
        cwd_marker = Path.cwd() / "library.json"
        R.check("空 data_dir 返回空字典",
                library.write_library("", tmp), {})
        R.check_true("空 data_dir 没在当前目录建文件",
                     not cwd_marker.exists(),
                     f"在 {cwd_marker} 建了文件")

        # ── [5] 占用统计 ──
        R.section("5. 占用统计")
        u = library.usage(new_dir)
        R.check_true("统计到缩略图文件", u["thumb_files"] >= 3, str(u))
        R.check_true("统计到数据库大小", u["db_bytes"] > 0, str(u))
        R.check_true("库元信息存在", u["library_exists"], str(u))

    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    return R.finish()


if __name__ == "__main__":
    sys.exit(main())
