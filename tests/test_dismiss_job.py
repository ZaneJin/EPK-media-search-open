#!/usr/bin/env python3
"""阶段48：后端「不再提醒」—— 只打标记，**不动任务**。

跑法：
    python3 -I tests/test_dismiss_job.py

测什么：
  A. POST /api/jobs/{id}/dismiss → 任务**还是 PAUSED**（没被取消）
  B. 标记打上了（jobs.dismissed = 1）
  C. /api/jobs/paused **不再列它**（提示条里看不见了）
  D. 「不再提醒」过的任务**还能继续**（status 允许 PAUSED→PENDING）
  E. 继续之后标记被清掉（下次再暂停会再提醒一次）
  F. 一个不存在的任务 → 404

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
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
STAGE0_DIR = TESTS_DIR.parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
if str(STAGE0_DIR) not in sys.path:
    sys.path.insert(0, str(STAGE0_DIR))

from _common import Report  # noqa: E402
from _ui_common import TestServer  # noqa: E402

R = Report("阶段48 后端：「不再提醒」只打标记，不取消任务")


def _insert_paused(db: Path, root: Path) -> int:
    con = sqlite3.connect(str(db), timeout=30)
    try:
        cur = con.execute(
            "INSERT INTO jobs(kind, status, root, scan_db, phase, "
            "total, done, scan_total, scan_done, thumb_total, thumb_done, "
            "added, skipped, hashed, started_at, finished_at) "
            "VALUES('scan','PAUSED',?,?,'scan',10,4,10,4,10,0,4,0,0,?,?)",
            (str(Path(root).resolve()), str(db),
             time.strftime("%Y-%m-%d %H:%M:%S"),
             time.strftime("%Y-%m-%d %H:%M:%S")))
        con.commit()
        return int(cur.lastrowid)
    finally:
        con.close()


def _state(db: Path, job_id: int) -> tuple[str, int]:
    con = sqlite3.connect(str(db), timeout=30)
    try:
        row = con.execute("SELECT status, dismissed FROM jobs WHERE job_id=?",
                          (job_id,)).fetchone()
        return (row[0], int(row[1] or 0)) if row else ("GONE", -1)
    finally:
        con.close()


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="mmdismiss-"))
    try:
        root = tmp / "花絮素材"
        root.mkdir(parents=True)
        for i in range(2):
            (root / f"镜头_{i}.jpg").write_bytes(
                b"\xff\xd8\xff\xe0" + bytes([i]) * 80)
        data_dir = root / ".素材库"
        db = data_dir / "mini_media.db"
        cache = tmp / "cache"

        with TestServer(root, db, cache, data_dir=data_dir) as srv:
            # 先扫一遍，把库和 jobs 表建出来
            import urllib.request
            req = urllib.request.Request(
                f"{srv.base}/api/scan", data=b"{}", method="POST",
                headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=60) as resp:
                first = json.loads(resp.read().decode())
            for _ in range(200):
                with urllib.request.urlopen(
                        f"{srv.base}/api/jobs/{first['job_id']}", timeout=10) as r:
                    if json.loads(r.read().decode()).get("status") == "DONE":
                        break
                time.sleep(0.2)

            # ══════════════ A/B/C ══════════════
            R.section("A/B/C. dismiss：只打标记，任务不动，也不再列出来")
            jid = _insert_paused(db, root)
            st, body = srv.req("/api/jobs/paused")
            R.check("暂停列表里有它", jid in [j["job_id"] for j in body["jobs"]],
                    True)

            st, body = srv.req(f"/api/jobs/{jid}/dismiss", "POST")
            R.check("dismiss 接口返回 200", st, 200)
            R.check_true("返回里说 dismissed",
                         bool(body.get("dismissed")), json.dumps(body))
            # ⚠️ **关键**：status 没变
            status, dismissed = _state(db, jid)
            R.check("任务还是 PAUSED（没被取消）", status, "PAUSED")
            R.check("标记打上了", dismissed, 1)

            st, body = srv.req("/api/jobs/paused")
            R.check("暂停列表里不再有它",
                    jid in [j["job_id"] for j in body["jobs"]], False)
            R.check("列表空了", body.get("count"), 0)

            # ══════════════ D. 还能继续 ══════════════
            R.section("D. 「不再提醒」过的任务还能继续跑")
            st, body = srv.req(f"/api/jobs/{jid}/resume", "POST")
            R.check("resume 返回 200", st, 200)
            status, dismissed = _state(db, jid)
            R.check("状态变成 PENDING 了", status, "PENDING")
            # ⚠️ 标记被清掉了 —— 下次再暂停会**再提醒一次**
            R.check("「不再提醒」的标记清掉了", dismissed, 0)

            # ══════════════ E. 不存在的任务 ══════════════
            R.section("E. 不存在的任务 → 404")
            st, body = srv.req("/api/jobs/999999/dismiss", "POST")
            R.check("返回 404", st, 404)

        return R.finish()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
