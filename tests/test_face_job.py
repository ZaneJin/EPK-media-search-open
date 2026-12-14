#!/usr/bin/env python3
"""阶段21 补：人脸任务的**控制**（进度不是 0/0、暂停 / 继续 / 取消打对人）。

跑法：
    python3 -I tests/test_face_job.py

测什么：
  J. 进度：任务刚建好，jobs 行里就写好了「一共要认多少个」
     （排队中的任务计数器是空的，前端会一直显示「已识别 0 / 0」）
  K/L/M. 排队中点暂停 → 立刻 PAUSED；继续 → PENDING；取消 → CANCELED
  P. run_face_job：正常跑完 → DONE + 计数器写对；
     中途叫停 → PAUSED / CANCELED（不吞掉停止信号）
  Q. 任务表里的 kind 是 'face'，worker 认领得到

⚠️ **不跑真模型** —— `face_pipeline.run_pipeline` 换成假的，
   测的是 jobs.py 的状态机和计数，不是 onnxruntime。
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
STAGE0_DIR = TESTS_DIR.parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
if str(STAGE0_DIR) not in sys.path:
    sys.path.insert(0, str(STAGE0_DIR))

import jobs as jobq  # noqa: E402
from _common import Report  # noqa: E402

R = Report("阶段21 补 人脸任务控制")


def make_job(db: str, root: str = "/tmp/mm-root") -> int:
    created = jobq.create_job(db, root, db, kind="face", face=True)
    return int(created["job_id"])


def row_of(db: str, job_id: int) -> dict:
    return jobq.get_job(db, job_id) or {}


def mark_running(jobs_db: str, job_id: int) -> None:
    """把任务标成 RUNNING —— 真 worker 认领任务时（_claim）就是这么做的。

    不做这一步的话 run_face_job 结尾的 PENDING → DONE 会被状态机拒绝
    （"illegal transition PENDING -> DONE"）。
    """
    con = jobq.connect(jobs_db)
    try:
        jobq.transition(con, job_id, jobq.RUNNING)
    finally:
        con.close()


def _project(tmp: Path, n_videos: int = 2) -> tuple[Path, Path]:
    """造一个有 n 个视频（带帧集 zip）的库。返回 (data_dir, db)。"""
    import faces as fcs
    import mini_media_db as mdb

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
        z.writestr("meta.json", json.dumps({
            "algo_ver": 2, "tier": "standard", "sha256": "x",
            "duration_s": 10.0, "frame_count": 2,
            "frames": [{"idx": i, "member": f"{i:03d}.jpg", "t": 1.0 + i}
                       for i in range(2)],
        }))

    con = mdb.connect(str(db))
    fcs.ensure_face_schema(con)
    for i in range(n_videos):
        con.execute(
            "INSERT INTO assets(path, sha256, size_bytes, mtime) VALUES(?,?,?,?)",
            (f"vid_{i}.mov", f"sha_{i}", 100, 1700000000.0 + i))
        aid = int(con.execute(
            "SELECT asset_id FROM assets WHERE path=?",
            (f"vid_{i}.mov",)).fetchone()[0])
        con.execute(
            "INSERT OR REPLACE INTO frame_sets"
            "(asset_id, sha256, zip_path, frame_count, duration_s, algo_ver,"
            " tier, total_bytes, meta_json) VALUES(?,?,?,?,?,?,?,?,?)",
            (aid, f"sha_{i}", rel, 2, 10.0, 2, "standard", 100,
             json.dumps({"frames": [{"idx": 0, "t": 1.0},
                                    {"idx": 1, "t": 5.0}]})))
    con.commit()
    con.close()
    return data_dir, db


def run_job_tests(tmp: Path) -> None:
    import face_pipeline as fpipe

    orig = fpipe.run_pipeline

    def fake(stats: dict):
        """假管线：跟真管线一样会问一次 stop_check()。

        ⚠️ 必须真的调 stop_check —— jobs.py 靠它才知道用户点的是
        「暂停」还是「取消」。假管线不调的话，停止信号就被吞了，
        测出来的永远是 PAUSED。
        """
        def _run(con, data_dir, *, force=False, progress=None, on_error=None,
                 stop_check=None, **kw):
            total = len(fpipe.plan(con, force=force))
            out = dict(stats)
            if stop_check and stop_check():
                out["stopped"] = 1
            if progress:
                progress(out.get("done", 0), total, out)
            return out
        return _run

    # ── P1. 正常跑完 ──
    R.section("P1. 正常跑完 → DONE，计数器写对")
    data_dir, db = _project(tmp / "p1", n_videos=2)
    jobs_db = str(tmp / "p1" / "jobs.db")
    jobq.ensure_jobs_schema(jobs_db)
    jid = make_job(jobs_db)
    mark_running(jobs_db, jid)
    fpipe.run_pipeline = fake({"done": 2, "faces": 7, "failed": 0, "stopped": 0})
    try:
        jobq.run_face_job(jobs_db, jid, str(data_dir.parent), str(db),
                          str(data_dir))
    finally:
        fpipe.run_pipeline = orig
    row = row_of(jobs_db, jid)
    R.check("状态是 DONE", row.get("status"), jobq.DONE)
    R.check("phase 是 face", row.get("phase"), "face")
    R.check("face_total 是 2（全集）", row.get("face_total"), 2)
    R.check("face_done 是 2", row.get("face_done"), 2)
    R.check("face_faces 是 7", row.get("face_faces"), 7)
    R.check("face_failed 是 0", row.get("face_failed"), 0)

    # ── P2. 跑到一半叫停（暂停）→ PAUSED，已认的脸留着 ──
    R.section("P2. 中途暂停 → PAUSED（不是 DONE）")
    data_dir2, db2 = _project(tmp / "p2", n_videos=2)
    jobs_db2 = str(tmp / "p2" / "jobs.db")
    jobq.ensure_jobs_schema(jobs_db2)
    jid2 = make_job(jobs_db2)
    mark_running(jobs_db2, jid2)
    fpipe.run_pipeline = fake({"done": 1, "faces": 3, "failed": 0, "stopped": 1})
    # 写一个「暂停」请求（job_id 要对得上，不然 stop_check 不认）
    jobq.request_stop(jobs_db2, jid2, jobq.PAUSE_ACTION)
    try:
        jobq.run_face_job(jobs_db2, jid2, str(data_dir2.parent), str(db2),
                          str(data_dir2))
    finally:
        fpipe.run_pipeline = orig
    row2 = row_of(jobs_db2, jid2)
    R.check("状态是 PAUSED（不是 DONE）", row2.get("status"), jobq.PAUSED)
    R.check("已认的脸数留着", row2.get("face_faces"), 3)
    R.check("face_done 是 1", row2.get("face_done"), 1)

    # ── P3. 中途取消 → CANCELED ──
    R.section("P3. 中途取消 → CANCELED")
    data_dir3, db3 = _project(tmp / "p3", n_videos=2)
    jobs_db3 = str(tmp / "p3" / "jobs.db")
    jobq.ensure_jobs_schema(jobs_db3)
    jid3 = make_job(jobs_db3)
    mark_running(jobs_db3, jid3)
    fpipe.run_pipeline = fake({"done": 1, "faces": 2, "failed": 1, "stopped": 1})
    jobq.request_stop(jobs_db3, jid3, jobq.CANCEL_ACTION)
    try:
        jobq.run_face_job(jobs_db3, jid3, str(data_dir3.parent), str(db3),
                          str(data_dir3))
    finally:
        fpipe.run_pipeline = orig
    row3 = row_of(jobs_db3, jid3)
    R.check("状态是 CANCELED", row3.get("status"), jobq.CANCELED)
    R.check("失败数记下来了", row3.get("face_failed"), 1)


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="mmfacejob-"))
    try:
        db = str(tmp / "jobs.db")
        jobq.ensure_jobs_schema(db)

        # ── J. 进度：一建好就有总数 ──
        R.section("J. 任务刚建好，jobs 行里就有总数（不是 0/0）")
        jid = make_job(db)
        jobq.seed_face_progress(db, jid, total=1212, done=1209, faces=42)
        row = row_of(db, jid)
        R.check("kind 是 face", row.get("kind"), "face")
        R.check("face 标志是 1", row.get("face"), 1)
        R.check("face_total 是 1212", row.get("face_total"), 1212)
        R.check("face_done 是 1209", row.get("face_done"), 1209)
        R.check("face_faces 是 42", row.get("face_faces"), 42)
        R.check("total 是 1212", row.get("total"), 1212)
        R.check("done 是 1209", row.get("done"), 1209)
        R.check("phase 是 face", row.get("phase"), "face")
        R.check_true("状态还是 PENDING（seed 不改状态）",
                     row.get("status") == jobq.PENDING, row.get("status"))

        # ── K. 排队中点暂停 → 立刻停 ──
        R.section("K. 排队中点暂停 → 立刻 PAUSED")
        jid2 = make_job(db)
        jobq.seed_face_progress(db, jid2, total=1212, done=0)
        res = jobq.pause_job(db, jid2)
        R.check("pause_job 说已经停了", res.get("status"), jobq.PAUSED)
        R.check("状态真的变成 PAUSED", row_of(db, jid2).get("status"), jobq.PAUSED)
        active = jobq.find_active_job(db, "/tmp/mm-root")
        R.check_true("PAUSED 的任务不会被 worker 领走",
                     active is None or active.get("job_id") != jid2,
                     f"还在队列里：{active}")

        # ── L. 继续 ──
        R.section("L. 继续：PAUSED → PENDING，进度不丢")
        res = jobq.resume_job(db, jid2)
        R.check("resume_job 说回到 PENDING", res.get("status"), jobq.PENDING)
        R.check("状态真的变回 PENDING",
                row_of(db, jid2).get("status"), jobq.PENDING)
        R.check("继续后 face_total 还在", row_of(db, jid2).get("face_total"), 1212)

        # ── M. 取消排队中的任务 ──
        R.section("M. 取消排队中的任务")
        jid3 = make_job(db)
        res = jobq.cancel_job(db, jid3)
        R.check("cancel_job 说取消了", res.get("status"), jobq.CANCELED)
        R.check("状态真的变成 CANCELED",
                row_of(db, jid3).get("status"), jobq.CANCELED)

        R.section("N. 边界：结束的任务不能再暂停")
        try:
            jobq.pause_job(db, jid3)
            R.check_true("暂停已结束的任务应该报错", False, "没抛错")
        except jobq.JobError:
            R.check_true("暂停已结束的任务报错", True, "")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    tmp2 = Path(tempfile.mkdtemp(prefix="mmfacejobq-"))
    try:
        run_job_tests(tmp2)
    finally:
        shutil.rmtree(tmp2, ignore_errors=True)

    return R.finish()


if __name__ == "__main__":
    sys.exit(main())
