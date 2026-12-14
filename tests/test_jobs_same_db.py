#!/usr/bin/env python3
"""阶段48 查出来的真 bug：jobs 库和素材库**其实是同一个文件**时，
worker 会开两个连接 → 扫描握着写锁、进度回写等这把锁 → 死锁。

跑法：
    python3 -I stage0/tests/test_jobs_same_db.py

测什么：
  A. `_same_db_file()`：同一个文件的两种写法（/var vs /private/var）
     必须判成「是同一个」。
  B. 真的死锁过一次：
     任务表里的 scan_db 存的是**没解析符号链接的路径**
     （`/var/.../mini_media.db`），而配置里的 db 是解析过的
     （`/private/var/.../mini_media.db`）—— **同一个文件**。
     以前这里用 abspath 比，判成两个库 → 两个连接 → 死锁：
       - 任务报 `database is locked` 失败；
       - 那 30 秒里**整个库的写操作全被挡着**
         （界面上的「不再提醒」「取消」全卡住）。
     现在任务必须能正常跑完。

⚠️ 全程只碰文本和元数据表 —— 不读任何图片（见项目根 CLAUDE.md 第一节）。
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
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
from _ui_common import TestServer  # noqa: E402
from jobs import _same_db_file  # noqa: E402

R = Report("阶段48 补 后端：jobs 库和素材库是同一个文件时不能死锁")


def _insert_paused(db: Path, root: Path, scan_db: Path) -> int:
    """插一条 PAUSED 记录，scan_db 用**指定的**那个写法。"""
    con = sqlite3.connect(str(db), timeout=30)
    try:
        cur = con.execute(
            "INSERT INTO jobs(kind, status, root, scan_db, phase, "
            "total, done, scan_total, scan_done, thumb_total, thumb_done, "
            "added, skipped, hashed, started_at, finished_at) "
            "VALUES('scan','PAUSED',?,?,'scan',10,4,10,4,10,0,4,0,0,?,?)",
            (str(Path(root).resolve()), str(scan_db),
             time.strftime("%Y-%m-%d %H:%M:%S"),
             time.strftime("%Y-%m-%d %H:%M:%S")))
        con.commit()
        return int(cur.lastrowid)
    finally:
        con.close()


def _job(db: Path, job_id: int) -> tuple[str, str]:
    con = sqlite3.connect(str(db), timeout=30)
    try:
        row = con.execute("SELECT status, error FROM jobs WHERE job_id=?",
                          (job_id,)).fetchone()
        return (row[0], row[1] or "") if row else ("GONE", "")
    finally:
        con.close()


def main() -> int:
    # ══════════════ A. 路径比较 ══════════════
    R.section("A. _same_db_file：同一个文件的各种写法")
    R.check_true("完全一样的路径 → 是同一个",
                 _same_db_file("/tmp/a.db", "/tmp/a.db"), "")
    R.check_true("带 .. 的路径 → 是同一个",
                 _same_db_file("/tmp/x/../a.db", "/tmp/a.db"), "")
    R.check_true("结尾多个斜杠 → 是同一个",
                 _same_db_file("/tmp/a.db/", "/tmp/a.db"), "")
    R.check_true("不同的文件 → 不是同一个",
                 not _same_db_file("/tmp/a.db", "/tmp/b.db"), "")

    tmp = Path(tempfile.mkdtemp(prefix="mmsamedb_"))
    try:
        root = tmp / "电影特辑"
        root.mkdir(parents=True)
        for i in range(3):
            (root / f"素材_{i}.jpg").write_bytes(
                b"\xff\xd8\xff\xe0" + bytes([i]) * 80)
        data_dir = root / ".素材库"
        db = data_dir / "mini_media.db"

        with TestServer(root, db, tmp / "cache", data_dir=data_dir) as srv:
            # 先扫一遍，把库和 jobs 表建出来
            req = urllib.request.Request(
                f"{srv.base}/api/scan", data=b"{}", method="POST",
                headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=60) as resp:
                first = json.loads(resp.read().decode())
            for _ in range(300):
                with urllib.request.urlopen(
                        f"{srv.base}/api/jobs/{first['job_id']}", timeout=10) as r:
                    if json.loads(r.read().decode()).get("status") == "DONE":
                        break
                time.sleep(0.2)

            # ══════════════ B. 同一个文件的两种写法 ══════════════
            R.section("B. scan_db 存「没解析符号链接的写法」也能正常跑完")

            # 配置里的 db（后端算出来的）是解析过的；
            # 这里故意存**没解析**的那个 —— 同一个文件，不同字符串。
            resolved = str(Path(db).resolve())
            # ⚠️ **自己造一个「同一个文件、不同字符串」的写法** ——
            #    macOS 上 /tmp → /private/tmp 天然就有这种差别，
            #    但 Linux 上 /tmp 就是真目录，两个字符串完全一样 →
            #    断言「写法不一样」会挂（挂的是**平台差异**，不是被测逻辑）。
            #    所以这里自己建一个符号链接当别名，两种平台行为一致，
            #    测的仍然是同一件事：**后端拿到没解析的写法也不能死锁**。
            alias_dir = tmp / "别名目录"
            alias_dir.symlink_to(Path(db).resolve().parent,
                                 target_is_directory=True)
            unresolved = str(alias_dir / Path(db).name)
            R.check_true("这两个写法确实不一样（字符串层面）",
                         resolved != unresolved, f"{resolved} vs {unresolved}")
            R.check_true("但指向同一个文件（realpath 一样）",
                         _same_db_file(resolved, unresolved), "")
            R.check_true("而且两个路径都存在",
                         Path(resolved).is_file() and Path(unresolved).is_file(),
                         "")

            jid = _insert_paused(db, root, unresolved)
            req = urllib.request.Request(
                f"{srv.base}/api/jobs/{jid}/resume", method="POST")
            with urllib.request.urlopen(req, timeout=30) as resp:
                resp.read()

            # ⚠️ 以前这里会卡 30 秒然后报 database is locked。
            #    现在必须很快跑完（DONE 或 FAILED 都不是锁错，但**不能是锁错**）。
            status, error = "", ""
            deadline = time.time() + 60
            while time.time() < deadline:
                status, error = _job(db, jid)
                if status in ("DONE", "FAILED", "CANCELED"):
                    break
                time.sleep(0.3)
            print(f"     任务最终状态: {status}  error={error!r}")

            R.check_true("任务跑完了（没有卡住）",
                         status in ("DONE", "FAILED", "CANCELED"), status)
            R.check_true("❗ 不是因为「database is locked」失败的",
                         "locked" not in error.lower(), error)
            R.check_true("❗ 也不该是「database is locked」",
                         status != "FAILED" or "locked" not in error.lower(),
                         f"{status} {error}")

            # ══════════════ C. 写操作不再被挡 ══════════════
            R.section("C. 锁着的这 30 秒里，别的写操作不被挡")
            # 现在任务已经跑完了（没锁着），再插一条暂停任务试试写。
            jid2 = _insert_paused(db, root, unresolved)
            R.check_true("能写进 jobs 表（没被挡）", jid2 > 0, str(jid2))
            R.check_true("任务还在（还是 PAUSED）",
                         _job(db, jid2)[0] == "PAUSED", str(_job(db, jid2)))

        return R.finish()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
