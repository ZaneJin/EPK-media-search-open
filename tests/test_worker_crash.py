#!/usr/bin/env python3
"""修复：后台 worker 中途崩掉，任务永远停在「运行中」。

跑法：
    python3 -I tests/test_worker_crash.py

背景（2026-12-07 实测）：
任务崩了之后 jobs 行还停在 RUNNING —— 前端一直转圈；同一个目录再点
「同步素材」会被当成「已经在跑了」直接复用这个僵尸任务；只能等重启服务
（启动时把僵尸任务收成「已暂停」）。

两条原因，这里都测：
  A. 崩在写事务里 → 「失败」标记写在同一个事务里，连接一关被一起回滚
  B. 崩在 try 块外面（比如连库就失败）→ 根本没走到「标记失败」那一步
  C. 已经收过尾的任务（失败 / 完成 / 暂停）不许被兜底逻辑覆盖
  D. 真实复现：assets 表缺列 → 真实的 run_job 崩 → 必须是 FAILED
  E. 库写不进去时：重试 + 打醒目日志，不悄悄卡住
  F. SystemExit 这类异常也要收尾

⚠️ 这个文件 import api（需要 fastapi），只能用项目 venv 里的 python 跑。
"""
from __future__ import annotations

import contextlib
import io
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

R = Report("修复 worker 崩溃后任务卡在「运行中」")

WORK = Path(tempfile.mkdtemp(prefix="mm-worker-crash-"))
# ⚠️ 必须在 import api 之前设好 —— api 读配置文件的路径在 import 时就定死了。
os.environ["MM_CONFIG"] = str(WORK / "config.json")
(WORK / "config.json").write_text(json.dumps(
    {"root": str(WORK / "素材"), "data_dir": str(WORK / "数据")},
    ensure_ascii=False), encoding="utf-8")
(WORK / "素材").mkdir()

import jobs as jobq  # noqa: E402
import api  # noqa: E402
import library  # noqa: E402
import mini_media_db as mm  # noqa: E402

ROOT = str(WORK / "素材")
DB = str(WORK / "数据" / "mini_media.db")   # worker 从配置里读到的那个库


def new_job(db: str = DB, root: str = ROOT) -> int:
    """建一个 PENDING 任务，返回 job_id。"""
    jobq.ensure_jobs_schema(db)
    return jobq.create_job(db, root, db)["job_id"]


def tick() -> None:
    """让 worker 干一轮活。

    - `_reaped = True`：跳过「收僵尸任务」（它每个进程只跑一次，
      留着的话会把我们手工造的 RUNNING 任务收成 PAUSED）。
    - traceback 是故意打的（留给终端排查），不让它刷测试输出。
    """
    jobq.worker._reaped = True
    with contextlib.redirect_stderr(io.StringIO()):
        jobq.worker._tick()


def run_with(fake) -> None:
    """把 worker 真正执行的 run_job 换成假的，跑一轮再换回来。"""
    original = jobq.run_job
    jobq.run_job = fake
    try:
        tick()
    finally:
        jobq.run_job = original


def status_of(db: str, job_id: int) -> str:
    row = jobq.get_job(db, job_id)
    return row["status"] if row else "(没有这条任务)"


def main() -> int:
    try:
        R.section("A. 崩在写事务里：失败标记不能跟着事务一起回滚")
        a_db = str(WORK / "A.db")
        con = mm.connect(a_db)
        con.close()
        a_id = new_job(a_db)
        con = jobq._open(a_db)
        con.execute("UPDATE jobs SET status=? WHERE job_id=?",
                    (jobq.RUNNING, a_id))
        con.execute("BEGIN IMMEDIATE")
        con.execute("UPDATE jobs SET done=7 WHERE job_id=?", (a_id,))
        jobq._fail(con, a_id, "测试原因")
        R.check("事务里标记失败 → 已经是 FAILED", status_of(a_db, a_id),
                jobq.FAILED)
        con.close()  # 没提交的事务在关闭时回滚 —— 跟 run_job 的 finally 一样
        row = jobq.get_job(a_db, a_id)
        R.check("连接关掉之后还是 FAILED（没被回滚）", row["status"], jobq.FAILED)
        R.check("失败原因留着", row["error"], "测试原因")
        R.check("没提交的进度被回滚了（下次重做）", row["done"], 0)

        R.section("B. 崩在 try 块外面：worker 兜底标成 FAILED")
        b_id = new_job()

        def boom(*args, **kwargs):
            raise RuntimeError("模拟：连库就失败")

        run_with(boom)
        row = jobq.get_job(DB, b_id)
        R.check("崩了之后是 FAILED（不是 RUNNING）", row["status"], jobq.FAILED)
        R.check_true("失败原因带上了异常类型和消息",
                     "RuntimeError" in (row["error"] or "")
                     and "连库就失败" in (row["error"] or ""),
                     str(row["error"]))
        R.check_true("finished_at 记了时间", bool(row["finished_at"]),
                     str(row["finished_at"]))
        R.check("worker 没卡在那个任务上", jobq.worker.current_job, None)

        b2_id = new_job()

        def fake_done(jobs_db, job_id, root, scan_db, *args, **kwargs):
            c = jobq._open(jobs_db)
            jobq.transition(c, job_id, jobq.DONE, finished_at=jobq._now())
            c.close()

        run_with(fake_done)
        R.check("下一个任务照常跑完（worker 没死）", status_of(DB, b2_id),
                jobq.DONE)

        R.section("C. 已经收过尾的任务不许被覆盖")
        c1 = new_job()

        def fail_then_raise(jobs_db, job_id, root, scan_db, *args, **kwargs):
            c = jobq._open(jobs_db)
            jobq._fail(c, job_id, "原始原因")
            c.close()
            raise jobq.JobError("原始原因")

        run_with(fail_then_raise)
        row = jobq.get_job(DB, c1)
        R.check("状态还是 FAILED", row["status"], jobq.FAILED)
        R.check("原因还是原来那个（没被兜底文案盖掉）", row["error"], "原始原因")

        c2 = new_job()

        def done_then_raise(jobs_db, job_id, root, scan_db, *args, **kwargs):
            c = jobq._open(jobs_db)
            jobq.transition(c, job_id, jobq.DONE, finished_at=jobq._now())
            c.close()
            raise RuntimeError("收尾之后才崩")

        run_with(done_then_raise)
        R.check("已经完成的任务保持 DONE", status_of(DB, c2), jobq.DONE)

        c3 = new_job()

        def pause_then_raise(jobs_db, job_id, root, scan_db, *args, **kwargs):
            c = jobq._open(jobs_db)
            jobq.transition(c, job_id, jobq.PAUSED, finished_at=jobq._now())
            c.close()
            raise RuntimeError("暂停收尾之后才崩")

        run_with(pause_then_raise)
        R.check("已经暂停的任务保持 PAUSED", status_of(DB, c3), jobq.PAUSED)

        R.section("D. 真实复现：assets 表缺列 → 真实的 run_job 崩")
        d_root = WORK / "缺列项目"
        (d_root / "素材").mkdir(parents=True)
        (d_root / "素材" / "镜头.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"0" * 80)
        d_data = d_root / ".素材库"
        library.write_library(d_data, d_root, name="缺列")
        d_db = str(library.db_path(d_data))
        con = sqlite3.connect(d_db)
        try:
            con.execute("CREATE TABLE assets(asset_id INTEGER PRIMARY KEY, path TEXT)")
            con.commit()
        finally:
            con.close()
        jobq.ensure_jobs_schema(d_db)
        api.save_config(str(d_root), str(d_data))
        d_id = jobq.create_job(d_db, str(d_root), d_db)["job_id"]
        tick()   # 这次跑的是**真的** run_job
        row = jobq.get_job(d_db, d_id)
        R.check("真实崩溃之后是 FAILED（不是 RUNNING）", row["status"], jobq.FAILED)
        R.check_true("失败原因说清了是什么错",
                     "no such column" in (row["error"] or ""), str(row["error"]))

        R.section("E. 库写不进去：重试 + 打醒目日志，不悄悄卡住")
        R.check_true("worker 有兜底收尾方法 _abandon",
                     hasattr(jobq.worker, "_abandon"))
        if not hasattr(jobq.worker, "_abandon"):
            # 旧代码没有这个方法 —— 前面几段已经红得够多了，
            # 再往下跑只会得到一个 AttributeError，没意义。
            print("     （旧代码没有 _abandon，E / F 两段跑不了）")
            return R.finish()
        e_id = new_job()
        con = jobq._open(DB)
        con.execute("UPDATE jobs SET status=? WHERE job_id=?",
                    (jobq.RUNNING, e_id))
        con.close()
        original_open = jobq._open

        def locked_open(*args, **kwargs):
            raise sqlite3.OperationalError("database is locked")

        jobq._open = locked_open
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out):
                jobq.worker._abandon(DB, e_id, RuntimeError("崩了"))
        finally:
            jobq._open = original_open
        R.check_true("重试 3 次都失败 → 终端里有醒目的提示",
                     "没能把状态改成「失败」" in out.getvalue(), out.getvalue())
        R.check("这时任务还停在 RUNNING（库写不进去，没别的办法）",
                status_of(DB, e_id), jobq.RUNNING)
        jobq.worker._abandon(DB, e_id, RuntimeError("崩了"))
        R.check("库恢复可写之后再收尾 → FAILED", status_of(DB, e_id),
                jobq.FAILED)

        R.section("F. SystemExit 这类异常也要收尾")
        api.save_config(ROOT, str(WORK / "数据"))   # D 段把配置切走了，切回来
        f_id = new_job()

        def system_exit(*args, **kwargs):
            raise SystemExit("模拟进程要退")

        original = jobq.run_job
        jobq.run_job = system_exit
        try:
            try:
                tick()
                R.check_true("SystemExit 往上抛了（线程会结束）", False, "没抛")
            except SystemExit:
                R.check_true("SystemExit 照常往上抛（线程会结束）", True)
        finally:
            jobq.run_job = original
        R.check("但任务已经标成 FAILED", status_of(DB, f_id), jobq.FAILED)

    finally:
        shutil.rmtree(WORK, ignore_errors=True)

    return R.finish()


if __name__ == "__main__":
    sys.exit(main())
