#!/usr/bin/env python3
"""修复：新建 / 打开项目之后任务表缺失，点「同步素材」直接 500。

跑法：
    python3 -I tests/test_jobs_missing_table.py

背景（2026-12-07 实测）：
任务表 jobs / job_errors 只在**服务启动那一刻**给当时打开的项目建一次。
服务启动之后才「新建项目 / 打开项目」的话，新库里没有这两张表 ——
点「同步素材」时 find_active_job 抛 `no such table: jobs`，没人接，
整条接口 500；500 的响应体是纯文本，前端只能显示「同步失败：HTTP 500」。

修法三层，这里都测：
  A. 查任务的函数：没有表 → 当成「没有任何任务」，不许崩
  B. 改任务状态的函数：没有表 → JobError（接口翻成 400），不是 500
  C. 后台 worker：认领任务 / 收僵尸任务都不崩（否则每 0.5 秒刷一条 traceback）
  D. 建任务照常把表建出来，之后一切正常
  E. 不是「表不存在」的数据库错误**不许**被吞掉
  F. api._prepare_db：切换项目时就把表建好 + 切 WAL
  G. 没接住的异常 → 500，但 JSON 里带真实原因

⚠️ 这个文件 import api（需要 fastapi），所以只能用项目 venv 里的 python 跑。
"""
from __future__ import annotations

import asyncio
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

R = Report("修复 新建/打开项目后任务表缺失")

WORK = Path(tempfile.mkdtemp(prefix="mm-jobs-missing-"))
# ⚠️ 必须在 import api 之前设好 —— api 读配置文件的路径在 import 时就定死了。
#    用临时配置，绝不碰用户的 stage0/config.json。
os.environ["MM_CONFIG"] = str(WORK / "config.json")
(WORK / "config.json").write_text(json.dumps(
    {"root": str(WORK / "素材"), "data_dir": str(WORK / "数据")},
    ensure_ascii=False), encoding="utf-8")
(WORK / "素材").mkdir()

import jobs as jobq  # noqa: E402
import api  # noqa: E402

ROOT = str(WORK / "素材")


def tables(db: str) -> set[str]:
    con = sqlite3.connect(db)
    try:
        return {r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        con.close()


def new_db_without_jobs(name: str) -> str:
    """造一个「有素材表、没有任务表」的库 —— 就是新建项目刚建出来的样子。"""
    db = str(WORK / f"{name}.db")
    con = sqlite3.connect(db)
    try:
        con.execute("CREATE TABLE assets(asset_id INTEGER PRIMARY KEY, path TEXT)")
        con.commit()
    finally:
        con.close()
    return db


def raises(exc_type, fn, *args, **kwargs) -> BaseException | None:
    try:
        fn(*args, **kwargs)
    except exc_type as exc:
        return exc
    except BaseException as exc:  # 抛了别的类型 —— 也算失败，交给调用方判断
        return exc
    return None


def asgi_request(app, path: str, method: str = "GET") -> tuple[int, bytes]:
    """不经过网络，直接驱动 ASGI 应用，拿回状态码和响应体。

    为什么不用 TestClient：项目 venv 里没装 httpx（TestClient 依赖它）。
    """
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "root_path": "",
        "headers": [(b"host", b"testserver"), (b"accept", b"*/*")],
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
        "state": {},
    }
    sent: list[dict] = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict) -> None:
        sent.append(message)

    try:
        asyncio.run(app(scope, receive, send))
    except Exception:
        # Starlette 的 ServerErrorMiddleware 发出 500 之后会把异常**再抛一次**
        # （好让服务器把 traceback 打到终端）。这里只关心响应。
        pass
    status = next((m["status"] for m in sent
                   if m["type"] == "http.response.start"), 0)
    body = b"".join(m.get("body", b"") for m in sent
                    if m["type"] == "http.response.body")
    return status, body


def main() -> int:
    try:
        db = new_db_without_jobs("没有任务表")
        R.check_true("前提：库里真的没有 jobs 表", "jobs" not in tables(db),
                     str(sorted(tables(db))))

        R.section("A. 查任务的函数：没有表 = 没有任何任务")
        R.check("find_active_job", jobq.find_active_job(db, ROOT), None)
        R.check("find_paused_job", jobq.find_paused_job(db, ROOT), None)
        R.check("list_jobs", jobq.list_jobs(db), [])
        R.check("list_jobs(PAUSED)", jobq.list_jobs(db, 20, jobq.PAUSED), [])
        R.check("get_job", jobq.get_job(db, 1), None)
        R.check("get_errors", jobq.get_errors(db, 1), [])
        R.check("count_errors", jobq.count_errors(db, 1), 0)
        R.check("cancel_paused_jobs", jobq.cancel_paused_jobs(db, [1, 2, 3]), [])
        R.check_true("查询过程没有偷偷建表（只读）", "jobs" not in tables(db),
                     str(sorted(tables(db))))

        R.section("B. 改状态的函数：JobError（→ 400），不是 OperationalError（→ 500）")
        for name, fn in (("resume_job", jobq.resume_job),
                         ("pause_job", jobq.pause_job),
                         ("cancel_job", jobq.cancel_job)):
            exc = raises(jobq.JobError, fn, db, 1)
            R.check_true(f"{name} 抛 JobError",
                         isinstance(exc, jobq.JobError), repr(exc))
        R.check_true("库还是原样（没被写坏）", "jobs" not in tables(db),
                     str(sorted(tables(db))))

        R.section("C. 后台 worker 不崩")
        R.check("_claim（认领待处理任务）", jobq.worker._claim(db), None)
        jobq.worker._reaped = False
        R.check_true("_reap_stale（收僵尸任务）不抛异常",
                     raises(BaseException, jobq.worker._reap_stale, db) is None,
                     "抛了异常")

        R.section("D. 建任务照常把表建出来，之后一切正常")
        created = jobq.create_job(db, ROOT, db)
        R.check("create_job 拿到 job_id", created.get("job_id"), 1)
        R.check_true("jobs / job_errors 两张表都建出来了",
                     {"jobs", "job_errors"} <= tables(db),
                     str(sorted(tables(db))))
        active = jobq.find_active_job(db, ROOT)
        R.check_true("find_active_job 找得到刚建的任务",
                     active is not None and active["job_id"] == 1, str(active))
        R.check("list_jobs 有 1 条", len(jobq.list_jobs(db)), 1)
        paused = jobq.pause_job(db, 1)
        R.check("PENDING 的任务可以直接暂停",
                paused.get("status"), jobq.PAUSED)
        R.check("暂停后 find_paused_job 找得到",
                (jobq.find_paused_job(db, ROOT) or {}).get("job_id"), 1)
        R.check("暂停后 find_active_job 找不到",
                jobq.find_active_job(db, ROOT), None)
        R.check("批量作废暂停任务", jobq.cancel_paused_jobs(db, [1]), [1])

        R.section("E. 不是「表不存在」的错误不许被吞掉")
        R.check_true("_missing_table 认得 no such table",
                     jobq._missing_table(
                         sqlite3.OperationalError("no such table: jobs")))
        R.check_true("_missing_table 不认 database is locked",
                     not jobq._missing_table(
                         sqlite3.OperationalError("database is locked")))
        R.check_true("_missing_table 不认别的异常类型",
                     not jobq._missing_table(ValueError("no such table: jobs")))
        # 库路径是个目录 → sqlite 报 unable to open database file。
        # 这跟「表还没建」是两回事，必须照常抛出去。
        as_dir = WORK / "假库"
        as_dir.mkdir()
        exc = raises(sqlite3.OperationalError, jobq.find_active_job,
                     str(as_dir), ROOT)
        R.check_true("库打不开 → 照样抛 OperationalError",
                     isinstance(exc, sqlite3.OperationalError), repr(exc))

        R.section("F. api._prepare_db：切换项目时就把表建好 + 切 WAL")
        fresh = str(WORK / "新项目" / "mini_media.db")
        api._prepare_db(fresh)
        R.check_true("新项目的库里有 jobs / job_errors",
                     {"jobs", "job_errors"} <= tables(fresh),
                     str(sorted(tables(fresh))))
        con = sqlite3.connect(fresh)
        try:
            mode = con.execute("PRAGMA journal_mode").fetchone()[0]
        finally:
            con.close()
        R.check("journal_mode", mode.lower(), "wal")
        # 目录不存在（新建项目只有 library.json）也能建出来
        nested = str(WORK / "更深的" / "目录" / "mini_media.db")
        api._prepare_db(nested)
        R.check_true("数据目录还不存在也能建",
                     {"jobs", "job_errors"} <= tables(nested),
                     str(sorted(tables(nested))))

        R.section("G. 没接住的异常 → 500，但 JSON 里带真实原因")
        st, body = asgi_request(api.app, "/api/health")
        R.check("正常的接口还是 200（注册处理器没把应用弄坏）", st, 200)

        st, body = asgi_request(api.app, "/api/project/default-data-dir")
        R.check("HTTPException 还是它自己的状态码", st, 400)
        R.check("HTTPException 的 detail 没被改写",
                json.loads(body).get("detail"), "缺少 root")

        original = jobq.list_jobs

        def boom(*args, **kwargs):
            raise RuntimeError("no such table: jobs")

        jobq.list_jobs = boom
        try:
            st, body = asgi_request(api.app, "/api/jobs")
        finally:
            jobq.list_jobs = original
        R.check("没接住的异常 → 500", st, 500)
        try:
            payload = json.loads(body)
        except ValueError:
            payload = {}
        R.check("响应是 JSON（前端能读 detail）", payload.get("detail"),
                "RuntimeError: no such table: jobs")
        R.check_true("detail 里带着真实原因",
                     "no such table: jobs" in str(payload.get("detail", "")),
                     body[:200].decode("utf-8", "replace"))

        R.section("H. 修完之后：没有任务表的项目也能正常走完整条同步流程")
        db2 = new_db_without_jobs("完整流程")
        # 相当于点「同步素材」：先查有没有任务在跑，再建任务。
        R.check("find_active_job", jobq.find_active_job(db2, ROOT), None)
        created2 = jobq.create_job(db2, ROOT, db2)
        R.check_true("建任务成功", created2.get("job_id") == 1, str(created2))
        R.check("任务状态", created2.get("status"), jobq.PENDING)

    finally:
        shutil.rmtree(WORK, ignore_errors=True)

    return R.finish()


if __name__ == "__main__":
    sys.exit(main())
