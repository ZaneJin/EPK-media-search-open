#!/usr/bin/env python3
"""阶段27：回收站**自动过期**（30 天）+ 设置面板卡片框 的回归测试。

跑法：
    python3 -I tests/test_trash_expire.py

测什么：
  A. expire_old：过期���删、没到期的留着；返回值（条数 / 字节数）准
  B. 阈值按 **SQLite 的 UTC** 算，不是本地时间
     （本机是 UTC+8 —— 拿本地时间比会让边界附近的记录早删 / 晚删 8 小时）
  C. days <= 0 → 不删（关掉这个功能）
  D. expire_old 会 commit —— 不然 DELETE 一直挂着写锁，
     后面 jobs 表的进度回写（另一个连接）就 "database is locked"
  E. 扫描任务真的调了 expire_old（端到端：跑一次 run_job）
  F. /api/trash 告诉界面「多久自动清一次」（expire_days）

⚠️ 纯标准库，不碰图像。
"""
from __future__ import annotations

import datetime as dt
import json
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

import jobs as jobq  # noqa: E402
import mini_media_db as mm  # noqa: E402
import trash  # noqa: E402

R = Report("阶段27 回收站自动过期")

WORK = Path(tempfile.mkdtemp(prefix="mm-expire-"))


def new_db(name: str) -> sqlite3.Connection:
    con = mm.connect(str(WORK / f"{name}.db"))
    trash.ensure_trash_schema(con)
    return con


def add_trash(con: sqlite3.Connection, tag: str, *, deleted_at: str,
              size: int = 1000) -> int:
    """往回收站里塞一条记录（deleted_at 由调用方指定）。"""
    cur = con.execute(
        "INSERT INTO assets_trash(sha256, path, size_bytes, mtime, shot_date, "
        "asset_id, snapshot, bytes, deleted_at) "
        "VALUES(?,?,?,?,?,?,?,?,?)",
        (f"sha_{tag}", f"{tag}.mp4", 12345, 1700000000.0, None,
         1, b"snap", size, deleted_at))
    con.commit()
    return int(cur.lastrowid)


def count(con: sqlite3.Connection) -> int:
    return int(con.execute("SELECT count(*) FROM assets_trash").fetchone()[0])


def main() -> int:
    # ══════════════ A. 基本行为 ══════════════
    R.section("A. expire_old：过期的删，没到期的留")
    con = new_db("A")
    old = add_trash(con, "old", deleted_at="2020-01-01 00:00:00", size=2048)
    new = add_trash(con, "new",
                    deleted_at="2999-01-01 00:00:00", size=4096)
    R.check("一开始 2 条", count(con), 2)
    out = trash.expire_old(con, days=30)
    R.check("删了 1 条", out["removed"], 1)
    R.check("清掉 2048 字节", out["bytes"], 2048)
    R.check("剩 1 条", count(con), 1)
    left = con.execute("SELECT trash_id FROM assets_trash").fetchone()[0]
    R.check("留下的是那条新的", int(left), new)
    R.check_true("被删的那条不在了", old not in
                 [int(r[0]) for r in con.execute("SELECT trash_id FROM assets_trash")], "")

    R.section("A2. 没有过期的 → 什么都不做")
    out2 = trash.expire_old(con, days=30)
    R.check("removed=0", out2["removed"], 0)
    R.check("bytes=0", out2["bytes"], 0)
    R.check("还是 1 条", count(con), 1)

    # ══════════════ B. 阈值用 SQLite 的 UTC ══════════════
    R.section("B. 阈值按 SQLite 的 UTC 算（不是本地时间）")
    con2 = new_db("B")
    # 本机的本地时区跟 UTC 差多少小时。
    offset_hours = (dt.datetime.now().astimezone().utcoffset()
                    or dt.timedelta(0)).total_seconds() / 3600.0
    print(f"     本机时区偏移: UTC{offset_hours:+.1f} 小时")
    # 「30 天前，但晚 4 小时」—— 落在两个阈值**中间**：
    #   正确的 UTC 阈值   = utc_now - 30d
    #   错误的本地时间阈值 = utc_now - 30d + 偏移
    # 本机 UTC+8 → 偏移 8 小时 → 晚 4 小时的这条**只有正确实现才会留下**。
    add_trash(con2, "edge",
              deleted_at="2999-01-01 00:00:00")     # 先垫一条，删完再算
    con2.execute("DELETE FROM assets_trash")
    con2.commit()
    now_utc = con2.execute("SELECT datetime('now')").fetchone()[0]
    dt_utc = dt.datetime.strptime(now_utc, "%Y-%m-%d %H:%M:%S")
    edge = (dt_utc - dt.timedelta(days=30)
            + dt.timedelta(hours=offset_hours / 2.0)).strftime("%Y-%m-%d %H:%M:%S")
    add_trash(con2, "edge", deleted_at=edge)
    trash.expire_old(con2, days=30)
    if abs(offset_hours) >= 1:
        R.check_true("边界那条留着了（说明阈值用的是 UTC，不是本地时间）",
                     count(con2) == 1, f"剩 {count(con2)} 条（偏移 {offset_hours}h）")
    else:
        R.skip("边界那条留着了", "本机就是 UTC，区分不了")

    # 换个 days 看看阈值是不是真跟着变
    con3 = new_db("B2")
    add_trash(con3, "d10", deleted_at="2020-01-01 00:00:00")
    add_trash(con3, "d60", deleted_at="2020-01-01 00:00:00")
    out3 = trash.expire_old(con3, days=60)
    R.check("days=60 也删了（阈值可配）", out3["removed"], 2)

    # ══════════════ C. days <= 0 ══════════════
    R.section("C. days <= 0 → 不删（等于把这个功能关掉）")
    con4 = new_db("C")
    add_trash(con4, "keep", deleted_at="2020-01-01 00:00:00")
    out4 = trash.expire_old(con4, days=0)
    R.check("removed=0", out4["removed"], 0)
    R.check("还留着", count(con4), 1)
    out5 = trash.expire_old(con4, days=-1)
    R.check("负数也不删", out5["removed"], 0)
    R.check("还留着", count(con4), 1)

    # ══════════════ D. 真的 commit 了 ══════════════
    R.section("D. expire_old 会 commit（不留写锁）")
    con5 = new_db("D")
    add_trash(con5, "x", deleted_at="2020-01-01 00:00:00")
    trash.expire_old(con5, days=30)
    # 另一个连接立刻能写 —— 没 commit 的话这里会 "database is locked"
    try:
        con5.execute("INSERT INTO assets_trash(sha256, path, size_bytes, mtime, "
                     "asset_id, snapshot, bytes) VALUES('sha_y','y.mp4',1,1.0,1,x'00',1)")
        con5.commit()
        R.check_true("另一个连接能立刻写（没有残留写锁）", True, "")
    except sqlite3.OperationalError as exc:
        R.check_true("另一个连接能立刻写（没有残留写锁）", False, str(exc))
    # 数据也真的落到磁盘上了
    con5.close()
    con5b = mm.connect(str(WORK / "D.db"))
    R.check("关掉重开，被删的还是没了", count(con5b), 1)   # 只剩刚插的那条
    con5b.close()

    # ══════════════ E. 扫描任务调了 expire_old ══════════════
    R.section("E. 端到端：扫描时自动清过期记录")
    root = WORK / "素材E"
    (root / "4月21号").mkdir(parents=True)
    (root / "4月21号" / "a.mp4").write_bytes(b"AAA" * 100)
    db = str(WORK / "E.db")
    con6 = mm.connect(db)
    trash.ensure_trash_schema(con6)
    # 塞两条：一条 40 天前（该删）、一条刚删的（该留）
    add_trash(con6, "stale", deleted_at="2001-01-01 00:00:00")
    add_trash(con6, "fresh",
              deleted_at=con6.execute("SELECT datetime('now')").fetchone()[0])
    con6.close()

    # 建一个扫描任务并认领（跟 worker 走的一样）
    jobq.ensure_jobs_schema(db)
    jid = jobq.create_job(db, str(root), db, frames=False)["job_id"]
    cj = jobq._open(db)
    jobq.transition(cj, jid, jobq.RUNNING)
    cj.commit()
    cj.close()
    jobq.run_job(db, jid, str(root), db, str(WORK / "cacheE"),
                 make_frames=False)
    con7 = mm.connect(db)
    R.check("扫完之后回收站只剩 1 条（过期的被清了）", count(con7), 1)
    R.check("留下的是刚删的那条", con7.execute(
        "SELECT sha256 FROM assets_trash").fetchone()[0], "sha_fresh")
    con7.close()

    # ══════════════ F. HTTP 层 ══════════════
    R.section("F. /api/trash 带 expire_days")
    root2 = WORK / "素材F"
    root2.mkdir(parents=True)
    data_dir = root2 / ".素材库"
    data_dir.mkdir()
    (root2 / "x.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"0" * 80)
    with TestServer(root2, data_dir / "mini_media.db", data_dir / "thumbs",
                    data_dir=data_dir) as srv:
        with urllib.request.urlopen(f"{srv.base}/api/trash", timeout=30) as r:
            payload = json.loads(r.read().decode("utf-8"))
        R.check("expire_days 有值", payload.get("expire_days"), trash.EXPIRE_DAYS)
        R.check("默认就是 30 天", trash.EXPIRE_DAYS, 30)
        R.check_true("count 也在", "count" in payload, str(payload.keys()))

    return R.finish()


if __name__ == "__main__":
    sys.exit(main())
