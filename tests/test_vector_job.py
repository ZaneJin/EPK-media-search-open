#!/usr/bin/env python3
"""阶段19 补：向量任务的**控制**（进度不是 0/0、暂停立刻生效、能继续）。

跑法：
    python3 -I tests/test_vector_job.py

测什么：
  J. 进度：任务刚建好，jobs 行里就写好了「一共要算多少个」
     （不是 0/0 —— worker 串行，排队中的任务计数器是空的，
      前端会一直显示「已算 0 / 0」，用户看着像坏了）
  K. 暂停：排队中的任务点暂停 → **立刻** PAUSED（不用等 worker 轮到它）
  L. 继续：PAUSED → PENDING
  M. 取消：排队中的任务点取消 → CANCELED

⚠️ 为什么单独一个文件：
   这三条改的是 jobs.py 的**状态机**（PENDING → PAUSED），
   跟阶段9 那套「跑起来之后暂停」是两条路 ——
   排队中的任务根本没跑过，走的是另一个分支。
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
STAGE0_DIR = TESTS_DIR.parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
if str(STAGE0_DIR) not in sys.path:
    sys.path.insert(0, str(STAGE0_DIR))

import jobs as jobq  # noqa: E402
from _common import Report  # noqa: E402

R = Report("阶段19 补 向量任务控制")


def make_job(db: str, root: str = "/tmp/mm-root") -> int:
    created = jobq.create_job(db, root, db, kind="vector", vector=True)
    return int(created["job_id"])


def row_of(db: str, job_id: int) -> dict:
    return jobq.get_job(db, job_id) or {}


# ---------- 管线层：暂停/取消会不会被吞掉 ----------

class FakeWorker:
    """假的编码 worker（不跑真模型）。

    delay=0 → 立刻返回；delay>0 → 模拟「模型加载中」卡住。

    ⚠️ sleep 用 Event 而不是 time.sleep ——
    被叫停之后要**立刻醒**。真 worker 被 kill 后 readline 立刻返回，
    线程随即放开 worker 的锁；假 worker 要是真的睡满 30 秒，
    后面那批就得干等它（实测：整套测试从 3 秒拖成 30 秒）。
    """

    def __init__(self, delay: float = 0.0) -> None:
        self.delay = delay
        self.calls = 0
        self.killed = False
        self._wake = threading.Event()

    def encode_images(self, items: list[dict]) -> list[dict]:
        self.calls += 1
        if self.delay:
            self._wake.wait(self.delay)
        import vectors as vec
        return [{"frame": it.get("frame"),
                 "vec_b64": vec.encode_vec_b64([0.01] * 8)}
                for it in items]

    def kill(self) -> None:
        self.killed = True
        self.wake()

    def wake(self) -> None:
        """让卡在 sleep 里的线程立刻返回。"""
        self._wake.set()


def _one_video_project(tmp: Path, n_videos: int = 1) -> tuple[Path, Path]:
    """造一个有 n 个视频（带帧集 zip）的库。返回 (data_dir, db)。"""
    import json as _json
    import zipfile

    import mini_media_db as mdb
    import vectors as vec

    root = tmp / "素材"
    root.mkdir(parents=True, exist_ok=True)
    data_dir = root / ".素材库"
    data_dir.mkdir(parents=True, exist_ok=True)
    db = data_dir / "mini_media.db"

    rel = "frames/aa/bb.zip"
    zpath = data_dir / rel
    zpath.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(str(zpath), "w", zipfile.ZIP_STORED) as z:
        for i in range(2):
            z.writestr(f"{i:03d}.jpg", b"\xff\xd8\xff\xe0" + bytes([i]) * 50)
        z.writestr("meta.json", _json.dumps({
            "algo_ver": 2, "tier": "standard", "sha256": "x",
            "duration_s": 10.0, "frame_count": 2,
            "frames": [{"idx": i, "member": f"{i:03d}.jpg", "t": 1.0 + i}
                       for i in range(2)],
        }))

    con = mdb.connect(str(db))
    vec.ensure_vector_schema(con)
    for i in range(n_videos):
        path = f"vid_{i}.mov"
        con.execute(
            "INSERT INTO assets(path, sha256, size_bytes, mtime) VALUES(?,?,?,?)",
            (path, f"sha_{i}", 100, 1700000000.0 + i))
        aid = int(con.execute(
            "SELECT asset_id FROM assets WHERE path=?", (path,)).fetchone()[0])
        con.execute(
            "INSERT OR REPLACE INTO frame_sets"
            "(asset_id, sha256, zip_path, frame_count, duration_s, algo_ver,"
            " tier, total_bytes, meta_json) VALUES(?,?,?,?,?,?,?,?,?)",
            (aid, f"sha_{i}", rel, 2, 10.0, 2, "standard", 100,
             _json.dumps({"frames": [{"idx": 0, "t": 1.0},
                                     {"idx": 1, "t": 5.0}]})))
    con.commit()
    con.close()
    return data_dir, db


def pipeline_tests(tmp: Path) -> None:
    """管线层的暂停/取消语义（不跑真模型）。"""
    import vector_pipeline as vpipe

    # ── Q1. 取消落在**最后一个视频**的处理过程中 → 不能被吞掉 ──
    R.section("Q1. 取消落在最后一个视频的处理过程中（老代码会吞掉）")
    data_dir, db = _one_video_project(tmp / "q1", n_videos=1)
    import mini_media_db as mdb
    con = mdb.connect(str(db))
    worker = FakeWorker()
    orig_shared = vpipe.shared_worker
    vpipe.shared_worker = lambda env_var="": worker
    try:
        calls = {"n": 0}

        def stop_check() -> bool:
            # 第一次（视频开头）说「继续」，之后一律说「停」
            calls["n"] += 1
            return calls["n"] > 1

        stats = vpipe.run_pipeline(con, str(data_dir), force=True,
                                   stop_check=stop_check)
    finally:
        vpipe.shared_worker = orig_shared
        con.close()
    R.check("任务被标成 stopped（不是 DONE）", stats.get("stopped"), 1)
    # ⚠️ 那个视频**已经算完了**（取消不回滚已入库的向量）——
    #    关键是任务**不能**被当成「正常跑完」。
    R.check("处理中的那个视频算完了", stats.get("done"), 1)
    R.check("算出来的向量留着", stats.get("vectors"), 2)

    # ── Q2. 取消落在**编码一批帧的中间** → 要能打断 ──
    R.section("Q2. 编码一批帧的过程中能叫停（不用等整批跑完）")
    data_dir, db = _one_video_project(tmp / "q2", n_videos=1)
    con = mdb.connect(str(db))
    worker = FakeWorker(delay=30.0)   # 假装模型加载卡住 30 秒
    orig_shared = vpipe.shared_worker
    vpipe.shared_worker = lambda env_var="": worker
    try:
        calls = {"n": 0}

        def stop_check() -> bool:
            # 视频开头说「继续」（让它进批），进批之后说「停」
            calls["n"] += 1
            return calls["n"] > 1

        t0 = time.time()
        stats = vpipe.run_pipeline(con, str(data_dir), force=True,
                                   stop_check=stop_check)
        dt = time.time() - t0
    finally:
        vpipe.shared_worker = orig_shared
        worker.wake()      # 别让卡住的假 worker 拖着后面那批
        con.close()
    R.check_true(f"没等那 30 秒（实测 {dt:.1f} 秒）", dt < 15, f"{dt:.1f}s")
    R.check_true("worker 被叫停（kill 掉了）", worker.killed, True)
    R.check("任务被标成 stopped", stats.get("stopped"), 1)

    # ── Q3. 没叫停就正常跑完 ──
    R.section("Q3. 不叫停 → 正常跑完")
    data_dir, db = _one_video_project(tmp / "q3", n_videos=2)
    con = mdb.connect(str(db))
    worker = FakeWorker()
    orig_shared = vpipe.shared_worker
    vpipe.shared_worker = lambda env_var="": worker
    try:
        stats = vpipe.run_pipeline(con, str(data_dir), force=True,
                                   stop_check=lambda: False)
    finally:
        vpipe.shared_worker = orig_shared
        con.close()
    R.check("两个视频都算了", stats.get("encoded"), 2)
    R.check("没有 stopped", stats.get("stopped"), 0)
    R.check("写了向量", stats.get("vectors"), 4)


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="mmvecjob-"))
    try:
        db = str(tmp / "jobs.db")
        jobq.ensure_jobs_schema(db)

        # ── J. 进度：一建好就有总数 ──
        R.section("J. 任务刚建好，jobs 行里就有总数（不是 0/0）")
        jid = make_job(db)
        jobq.seed_vector_progress(db, jid, total=1212, done=1209)
        row = row_of(db, jid)
        R.check("vector_total 是 1212", row.get("vector_total"), 1212)
        R.check("vector_done 是 1209", row.get("vector_done"), 1209)
        R.check("total 是 1212", row.get("total"), 1212)
        R.check("done 是 1209", row.get("done"), 1209)
        R.check("phase 是 vector", row.get("phase"), "vector")
        R.check_true("状态还是 PENDING（seed 不改状态）",
                     row.get("status") == jobq.PENDING, row.get("status"))

        # ── K. 排队中的任务点暂停 → 立刻停 ──
        R.section("K. 排队中点暂停 → 立刻 PAUSED")
        jid2 = make_job(db)
        jobq.seed_vector_progress(db, jid2, total=1212, done=1209)
        R.check("刚建好是 PENDING", row_of(db, jid2).get("status"), jobq.PENDING)
        res = jobq.pause_job(db, jid2)
        R.check("pause_job 说已经停了", res.get("status"), jobq.PAUSED)
        R.check("状态真的变成 PAUSED", row_of(db, jid2).get("status"), jobq.PAUSED)
        R.check_true("**没有**写标记文件（不用等 worker）",
                     not (tmp / "jobs.db.stop").exists(),
                     "标记文件不该存在")
        # 暂停之后 worker 不该再认领它（只有 PENDING 才认领）
        active = jobq.find_active_job(db, "/tmp/mm-root")
        R.check_true("PAUSED 的任务不会被 worker 领走",
                     active is None or active.get("job_id") != jid2,
                     f"还在队列里：{active}")

        # ── L. 继续 ──
        R.section("L. 继续：PAUSED → PENDING")
        res = jobq.resume_job(db, jid2)
        R.check("resume_job 说回到 PENDING", res.get("status"), jobq.PENDING)
        R.check("状态真的变回 PENDING", row_of(db, jid2).get("status"), jobq.PENDING)
        # 进度没丢（继续的时候要显示停在哪儿）
        R.check("继续后 vector_total 还在", row_of(db, jid2).get("vector_total"), 1212)
        R.check("继续后 vector_done 还在", row_of(db, jid2).get("vector_done"), 1209)

        # ── M. 取消排队中的任务 ──
        R.section("M. 取消排队中的任务")
        jid3 = make_job(db)
        res = jobq.cancel_job(db, jid3)
        R.check("cancel_job 说取消了", res.get("status"), jobq.CANCELED)
        R.check("状态真的变成 CANCELED", row_of(db, jid3).get("status"), jobq.CANCELED)

        # ── 边界：不能暂停已经结束的任务 ──
        R.section("N. 边界：结束的任务不能再暂停")
        try:
            jobq.pause_job(db, jid3)
            R.check_true("暂停已结束的任务应该报错", False, "没抛错")
        except jobq.JobError:
            R.check_true("暂停已结束的任务报错", True, "")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    # ── Q. 管线层：暂停/取消会不会被吞掉 ──
    tmp2 = Path(tempfile.mkdtemp(prefix="mmvecjobq-"))
    try:
        pipeline_tests(tmp2)
    finally:
        shutil.rmtree(tmp2, ignore_errors=True)

    return R.finish()


if __name__ == "__main__":
    sys.exit(main())
