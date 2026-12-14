#!/usr/bin/env python3
"""阶段37：任务复用要**分种类**（后端单元测试）。

跑法：
    python3 -I tests/test_job_kind_guard.py

测什么：
  A. find_active_job(kind=...) 只返回**同一种**任务
  B. 不给 kind 时还是返回「任意一种」（老行为，别弄坏）
  C. 只认 RUNNING / PENDING；DONE / FAILED / PAUSED 不算
  D. 根目录不同���算

⚠️ 为什么要有这个测试：
   以前 find_active_job **不区分任务种类** ——
   「看画面」那三个任务在排队的时候点「开始转写」，
   后端会把**检测那个任务**当成转写返回，前端接着去轮询它：
   进度条显示的是检测的进度，转写根本没开始。
   阶段37 改成「同种才复用」。
"""
from __future__ import annotations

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

import jobs as jobq  # noqa: E402

R = Report("阶段37 后端：任务复用分种类")


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="mmjobkind_"))
    db = str(tmp / "jobs.db")
    root = str(tmp / "素材")
    other = str(tmp / "别的素材")
    try:
        jobq.ensure_jobs_schema(db)

        R.section("A/B. find_active_job 按 kind 过滤")
        # 一个检测任务（排队中）
        v = jobq.create_job(db, root, db, kind="vision", vision=True)
        got = jobq.find_active_job(db, root, kind="vision")
        R.check("同种类能找到", got["job_id"] if got else None, v["job_id"])
        got2 = jobq.find_active_job(db, root, kind="asr")
        R.check("**不同**种类找不到（这就是修好的那个 bug）", got2, None)
        got3 = jobq.find_active_job(db, root, kind="scan")
        R.check("扫描也找不到", got3, None)
        got4 = jobq.find_active_job(db, root)
        R.check("不给 kind 时还是返回任意一种（老行为没坏）",
                got4["job_id"] if got4 else None, v["job_id"])

        R.section("C. 只认 RUNNING / PENDING")
        con = jobq._open(db)
        try:
            con.execute("UPDATE jobs SET status='DONE' WHERE job_id=?",
                        (v["job_id"],))
        finally:
            con.close()
        R.check("任务 DONE 之后就不算「在跑」了",
                jobq.find_active_job(db, root), None)

        # 再建一个，这次是 asr
        a = jobq.create_job(db, root, db, kind="asr", asr=True)
        R.check("asr 任务在跑时，asr 找得到",
                (jobq.find_active_job(db, root, kind="asr") or {}).get("job_id"),
                a["job_id"])
        R.check("asr 任务在跑时，vision 找不到",
                jobq.find_active_job(db, root, kind="vision"), None)

        R.section("D. 根目录不同不算")
        jobq.create_job(db, other, db, kind="scan")
        R.check("别的目录的任务不会被认领",
                jobq.find_active_job(db, other, kind="scan") is not None, True)
        R.check("本目录找的是本目录的任务",
                (jobq.find_active_job(db, root, kind="asr") or {}).get("job_id"),
                a["job_id"])

        return R.finish()
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
