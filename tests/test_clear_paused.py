#!/usr/bin/env python3
"""阶段9 补：「一键清掉断电遗留的任务」的测试。

跑法：
    python3 -I tests/test_clear_paused.py

测什么：
  A. 断电留下**多个**暂停任务时，「全部清掉」一次全清
  B. 只清当前项目的，别人的不动
  C. 只清 PAUSED 的 —— RUNNING / DONE 的不能碰
  D. 已入库的数据保留（清任务 ≠ 删素材记录）
  E. 「继续扫描」时：恢复最新的，更旧的自动作废
  F. keep 参数：保留指定的那个，其余清掉

⚠️ 为什么单独一个文件：
   「断电几次留几个暂停任务」这个场景很难在别的测试里自然造出来
   （要真的杀进程好几次）。这里直接往 jobs 表插记录 ——
   前端和后端要做的只是「拿到这些任务 → 正确处理」，
   跟任务是怎么来的无关。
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

R = Report("阶段9 补：一键清掉断电遗留的任务")


def _free_port() -> int:
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class Server:
    def __init__(self, config_path: Path) -> None:
        self.config_path = config_path
        self.port = _free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.proc: subprocess.Popen | None = None

    def __enter__(self) -> "Server":
        env = dict(os.environ, MM_CONFIG=str(self.config_path))
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "api:app",
             "--host", "127.0.0.1", "--port", str(self.port)],
            cwd=str(STAGE0_DIR), env=env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        deadline = time.time() + 30
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError("服务器启动失败：\n" + (self.proc.stdout.read() or ""))
            try:
                with urllib.request.urlopen(f"{self.base}/api/health", timeout=1) as r:
                    if r.status == 200:
                        return self
            except (urllib.error.URLError, OSError):
                time.sleep(0.3)
        raise RuntimeError("服务器启动超时")

    def __exit__(self, *exc) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()

    def req(self, path: str, method: str = "GET", body=None):
        data = json.dumps(body).encode() if body is not None else None
        r = urllib.request.Request(
            f"{self.base}{path}", data=data, method=method,
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(r, timeout=60) as resp:
                raw = resp.read().decode()
                code = resp.status
        except urllib.error.HTTPError as e:
            raw = e.read().decode()
            code = e.code
        try:
            return code, json.loads(raw or "{}")
        except ValueError:
            return code, {"_raw": raw[:600]}


def insert_paused(db: Path, root: Path, n: int = 3) -> list[int]:
    """往 jobs 表插 n 个 PAUSED 记录。返回 job_id 列表（从旧到新）。

    ⚠️ 根目录要存**绝对路径**（跟真实任务一样），
    否则后端按相对路径解析会找不到对应的目录。
    """
    con = sqlite3.connect(str(db), timeout=30)
    try:
        ids = []
        for i in range(n):
            cur = con.execute(
                "INSERT INTO jobs(kind, status, root, scan_db, phase, "
                "total, done, scan_total, scan_done, thumb_total, thumb_done, "
                "added, skipped, hashed, started_at, finished_at) "
                "VALUES('scan','PAUSED',?,?,'scan',100,50,100,50,100,0,50,0,0,?,?)",
                (str(root), str(db), time.strftime("%Y-%m-%d %H:%M:%S"),
                 time.strftime("%Y-%m-%d %H:%M:%S")))
            ids.append(cur.lastrowid)
        con.commit()
        return ids
    finally:
        con.close()


def statuses(db: Path, ids: list[int]) -> dict[int, str]:
    con = sqlite3.connect(str(db), timeout=30)
    try:
        out = {}
        for jid in ids:
            row = con.execute("SELECT status FROM jobs WHERE job_id=?",
                              (jid,)).fetchone()
            out[jid] = row[0] if row else "GONE"
        return out
    finally:
        con.close()


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="mmclear_"))
    try:
        root = tmp / "电影特辑"
        root.mkdir(parents=True)
        # 造几个文件，让库里有东西（验证「清任务」不动素材记录）
        for i in range(5):
            (root / f"素材_{i}.jpg").write_bytes(
                b"\xff\xd8\xff\xe0" + bytes([i]) * 200)
        data_dir = tmp / "库"
        data_dir.mkdir()
        cfg_path = tmp / "config.json"
        cfg_path.write_text(json.dumps({
            "root": str(root), "data_dir": str(data_dir)},
            ensure_ascii=False), encoding="utf-8")
        db = data_dir / "mini_media.db"

        with Server(cfg_path) as srv:
            # 先跑一次扫描，让库和 jobs 表都建起来
            st, res = srv.req("/api/scan", "POST", {})
            job_id = res.get("job_id")
            for _ in range(200):
                _, job = srv.req(f"/api/jobs/{job_id}")
                if job.get("status") in ("DONE", "FAILED"):
                    break
                time.sleep(0.2)
            _, job = srv.req(f"/api/jobs/{job_id}")
            R.check("第一次扫描跑完了", job.get("status"), "DONE")

            con = sqlite3.connect(str(db), timeout=30)
            n_assets = con.execute("SELECT COUNT(*) FROM assets").fetchone()[0]
            con.close()
            R.check("库里有 5 个素材", n_assets, 5)

            # ── A. 多个暂停任务 ──
            R.section("A. 断电留下多个暂停任务")
            ids = insert_paused(db, root, 3)
            st, res = srv.req("/api/jobs/paused")
            R.check("查暂停任务 → 200", st, 200)
            R.check("列出了 3 个", res.get("count"), 3)
            R.check_true("返回的 id 跟插进去的一致",
                         {j["job_id"] for j in res.get("jobs", [])} == set(ids),
                         str(res))

            st, res = srv.req("/api/jobs/paused/cancel-all", "POST")
            R.check("全部清掉 → 200", st, 200)
            R.check("清了 3 个", res.get("canceled"), 3)
            st = statuses(db, ids)
            R.check_true("三个都变成 CANCELED",
                         all(v == "CANCELED" for v in st.values()), str(st))

            st, res = srv.req("/api/jobs/paused")
            R.check("清完就没有暂停任务了", res.get("count"), 0)

            # ── D. 数据保留 ──
            R.section("B. 清任务不动素材记录")
            con = sqlite3.connect(str(db), timeout=30)
            n_after = con.execute("SELECT COUNT(*) FROM assets").fetchone()[0]
            con.close()
            R.check("素材记录还是 5 个（没被删）", n_after, 5)

            # ── B. 只清当前项目的 ──
            R.section("C. 只清当前项目的")
            mine = insert_paused(db, root, 2)
            other_root = tmp / "别的项目"
            other_root.mkdir()
            theirs = insert_paused(db, other_root, 2)
            st, res = srv.req("/api/jobs/paused/cancel-all", "POST")
            R.check("只清了当前项目的 2 个", res.get("canceled"), 2)
            st_mine = statuses(db, mine)
            st_theirs = statuses(db, theirs)
            R.check_true("当前项目的都清了",
                         all(v == "CANCELED" for v in st_mine.values()), str(st_mine))
            R.check_true("别的项目的没被动",
                         all(v == "PAUSED" for v in st_theirs.values()), str(st_theirs))

            # ── C. 只清 PAUSED 的 ──
            R.section("D. 只清暂停的，其它状态不动")
            ids2 = insert_paused(db, root, 1)
            con = sqlite3.connect(str(db), timeout=30)
            # 造一个 DONE 的、一个 RUNNING 的
            con.execute(
                "INSERT INTO jobs(kind, status, root, scan_db, phase, total, done, "
                "started_at, finished_at) VALUES('scan','DONE',?,?,'scan',1,1,?,?)",
                (str(root), str(db), time.strftime("%Y-%m-%d %H:%M:%S"),
                 time.strftime("%Y-%m-%d %H:%M:%S")))
            done_id = con.execute("SELECT last_insert_rowid()").fetchone()[0]
            con.execute(
                "INSERT INTO jobs(kind, status, root, scan_db, phase, total, done, "
                "started_at) VALUES('scan','RUNNING',?,?,'scan',1,0,?)",
                (str(root), str(db), time.strftime("%Y-%m-%d %H:%M:%S")))
            running_id = con.execute("SELECT last_insert_rowid()").fetchone()[0]
            con.commit()
            con.close()

            st, res = srv.req("/api/jobs/paused/cancel-all", "POST")
            R.check("只清了 1 个（那个 PAUSED 的）", res.get("canceled"), 1)
            con = sqlite3.connect(str(db), timeout=30)
            R.check("PAUSED 的被清了",
                    con.execute("SELECT status FROM jobs WHERE job_id=?",
                                (ids2[0],)).fetchone()[0], "CANCELED")
            R.check("DONE 的没被动",
                    con.execute("SELECT status FROM jobs WHERE job_id=?",
                                (done_id,)).fetchone()[0], "DONE")
            R.check("RUNNING 的没被动",
                    con.execute("SELECT status FROM jobs WHERE job_id=?",
                                (running_id,)).fetchone()[0], "RUNNING")
            con.close()
            # 把 RUNNING 那个收拾掉，别影响后面的用例
            con = sqlite3.connect(str(db), timeout=30)
            con.execute("UPDATE jobs SET status='CANCELED' WHERE job_id=?",
                        (running_id,))
            con.commit()
            con.close()

            # ── F. keep 参数 ──
            R.section("E. keep 参数：保留指定的那个")
            ids3 = insert_paused(db, root, 3)
            keep = ids3[-1]          # 最新的那个
            st, res = srv.req(f"/api/jobs/paused/cancel-all?keep={keep}", "POST")
            R.check("清了 2 个", res.get("canceled"), 2)
            st3 = statuses(db, ids3)
            R.check_true("保留的那个还是 PAUSED",
                         st3[keep] == "PAUSED", str(st3))
            R.check_true("其余两个被清了",
                         all(st3[i] == "CANCELED" for i in ids3[:-1]), str(st3))

            # ── E. 继续扫描时清掉更旧的 ──
            R.section("F. 继续扫描：恢复最新的，更旧的自动作废")
            ids4 = insert_paused(db, root, 3)
            newest = ids4[-1]
            st, res = srv.req("/api/scan", "POST", {"resume": True})
            R.check("提交续跑 → 200", st, 200)
            R.check_true("恢复的是最新的那个", res.get("job_id") == newest,
                         f"得到 {res.get('job_id')}，期望 {newest}")
            st4 = statuses(db, ids4)
            R.check_true("最新的变成 PENDING/RUNNING",
                         st4[newest] in ("PENDING", "RUNNING", "DONE"),
                         str(st4))
            R.check_true("更旧的都作废了",
                         all(st4[i] == "CANCELED" for i in ids4[:-1]), str(st4))

            # 等它跑完，别留个 RUNNING 的任务影响后面
            for _ in range(300):
                _, job = srv.req(f"/api/jobs/{newest}")
                if job.get("status") in ("DONE", "FAILED", "CANCELED"):
                    break
                time.sleep(0.2)

    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    return R.finish()


if __name__ == "__main__":
    sys.exit(main())
