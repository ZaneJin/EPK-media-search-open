#!/usr/bin/env python3
"""阶段25：转写前空间 / 时间预估 的回归测试（纯标准库，不碰图像、不读素材）。

跑法：
    python3 -I tests/test_asr_estimate.py

测什么：
  A. 空库 / 没有要转写的 → 全部是 0，不报错
  B. 「要转写几个」跟真正转写用的 plan() 一致（force 也是）
  C. 时长：有时长信息的用真值，没有的按平均值估，一个都没有按 60 秒
  D. 数据库增长：有实测（样本够大）用实测并标 measured；样本太小 / 没数据用默认值
  E. 临时音频峰值 = 32 KB/秒 × 最长的视频
  F. 剩余空间 = 数据目录所在磁盘的真实可用空间
  G. 预计要跑多久：有跑完的任务用实测；样本太小 / 没有任务用默认值
  H. 只读连接也能算（证明这个预估不改库、不读素材）
  I. 缺表（没有 jobs / frame_sets）不炸，退回默认值
"""
from __future__ import annotations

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

import asr_estimate as ae  # noqa: E402
import asr_pipeline as asrp  # noqa: E402
import jobs as jobq  # noqa: E402
import mini_media_db as mm  # noqa: E402
import transcript as tx  # noqa: E402

R = Report("阶段25 转写前空间 / 时间预估")

WORK = Path(tempfile.mkdtemp(prefix="mm-asrest-"))


def make_lib(name: str, videos: int = 3) -> tuple[Path, Path, sqlite3.Connection]:
    """造一个小素材库：root 里 N 个假视频 + 1 张假图片，库里已经扫过。"""
    root = WORK / name
    root.mkdir(parents=True, exist_ok=True)
    for i in range(videos):
        (root / f"v{i}.mp4").write_bytes(bytes([65 + i]) * 200)
    (root / "p.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"P" * 200)
    data_dir = WORK / f"{name}-data"
    data_dir.mkdir(parents=True, exist_ok=True)
    db = data_dir / "mini_media.db"
    con = mm.connect(str(db))
    tx.ensure_transcript_schema(con)
    jobq.ensure_jobs_schema(str(db))
    mm.scan(str(root), con)
    return root, db, con


def aid_of(con: sqlite3.Connection, rel: str) -> int:
    return int(con.execute("SELECT asset_id FROM assets WHERE path=?", (rel,)).fetchone()[0])


def set_duration(con: sqlite3.Connection, asset_id: int, seconds: float) -> None:
    sha = con.execute("SELECT sha256 FROM assets WHERE asset_id=?",
                      (asset_id,)).fetchone()[0]
    con.execute(
        "INSERT OR REPLACE INTO frame_sets(asset_id, sha256, zip_path, frame_count,"
        " duration_s, algo_ver, tier, total_bytes) VALUES(?,?,?,?,?,?,?,?)",
        (asset_id, sha, f"frames/{sha}.zip", 3, float(seconds), 1, "standard", 100))
    con.commit()


def mark_transcribed(con: sqlite3.Connection, asset_id: int, *, text: str = "今天下雨了") -> None:
    """把这个素材标成「已经转写过」（句子表 + 转写记录都有）。"""
    sha = con.execute("SELECT sha256 FROM assets WHERE asset_id=?",
                      (asset_id,)).fetchone()[0]
    tx.write_transcript(con, asset_id,
                        [{"start_ms": 0, "end_ms": 1000, "text": text}],
                        sha256=sha)
    con.commit()


def add_done_asr_job(db: Path, *, spent: float, media: float, status: str = "DONE") -> None:
    con = sqlite3.connect(str(db))
    try:
        con.execute(
            "INSERT INTO jobs(kind, status, root, scan_db, asr, asr_total, asr_done,"
            " asr_media_seconds, asr_transcribe_seconds) VALUES('asr',?,?,?,1,?,?,?,?)",
            (status, str(WORK), str(db), 10, 10, float(media), float(spent)))
        con.commit()
    finally:
        con.close()


def approx(a: float, b: float, tol: float = 1e-6) -> bool:
    return abs(float(a) - float(b)) <= tol


def _raises(con: sqlite3.Connection) -> bool:
    try:
        ae.estimate(con, ":memory:")
    except sqlite3.OperationalError:
        return True
    return False


def main() -> int:
    try:
        # ══════════════ A. 空库 ══════════════
        R.section("A. 没有要转写的 → 全部是 0")
        root, db, con = make_lib("empty", videos=0)
        try:
            e = ae.estimate(con, str(db))
            R.check("要转写 0 个", e["total"], 0)
            R.check("总时长 0", e["duration_s"], 0.0)
            R.check("数据库增长 0", e["db_growth_bytes"], 0)
            R.check("临时峰值 0", e["temp_peak_bytes"], 0)
            R.check("预计跑 0 秒", e["run_seconds"], 0.0)
            R.check("数据库增长用默认值", e["db_source"], "default")
            R.check("速度用默认值", e["speed_source"], "default")
        finally:
            con.close()

        # ══════════════ B/C/E. 要转写几个 + 时长 + 临时峰值 ══════════════
        R.section("B. 要转写几个 = plan()；C. 时长；E. 临时峰值")
        root, db, con = make_lib("basic", videos=3)
        try:
            v0, v1, v2 = (aid_of(con, f"v{i}.mp4") for i in range(3))
            # v0 转写过了（并且有时长）→ 不在要转写的名单里
            set_duration(con, v0, 100.0)
            mark_transcribed(con, v0)
            # v1 有时长；v2 没有帧集记录 → 按**全库**视频的平均时长估
            # （v0 100 秒 + v1 200 秒 → 150 秒）
            set_duration(con, v1, 200.0)
            # v1 的内容变了（sha 跟记录不一样）→ 要重转
            con.execute("UPDATE transcript_runs SET sha256='deadbeef' WHERE asset_id=?", (v1,))
            con.commit()

            e = ae.estimate(con, str(db))
            R.check("要转写 2 个（v1 内容变了 + v2 没转过）", e["total"], 2)
            R.check("跟 plan() 算出来的一致", e["total"], len(asrp.plan(con)))
            R.check("force 时 = 所有视频", ae.estimate(con, str(db), force=True)["total"], 3)
            R.check("其中 1 个有时长信息", e["duration_known"], 1)
            R.check("其中 1 个按平均估", e["duration_assumed"], 1)
            R.check("平均时长 = 全库平均 150 秒", e["avg_duration_s"], 150.0)
            R.check("总时长 = 200 + 150", e["duration_s"], 350.0)
            R.check("最长的 = 200 秒", e["longest_s"], 200.0)
            R.check("临时峰值 = 32 KB/秒 × 200 秒",
                    e["temp_peak_bytes"], int(200 * ae.TEMP_BYTES_PER_SECOND))

            # 一个有时长信息的都没有 → 按 60 秒估
            root2, db2, con2 = make_lib("nodur", videos=2)
            try:
                e2 = ae.estimate(con2, str(db2))
                R.check("没有任何时长信息 → 2 个都按平均估", e2["duration_assumed"], 2)
                R.check("平均时长退回 60 秒", e2["avg_duration_s"], 60.0)
                R.check("总时长 = 120 秒", e2["duration_s"], 120.0)
                R.check("临时峰值按 60 秒算",
                        e2["temp_peak_bytes"], int(60 * ae.TEMP_BYTES_PER_SECOND))
            finally:
                con2.close()

            # ══════════════ F. 剩余空间 ══════════════
            R.section("F. 剩余空间 = 数据目录所在磁盘的真实可用空间")
            free, disk_path = ae.free_space(str(db))
            R.check_true("可用空间是个正数", isinstance(free, int) and free > 0, repr(free))
            R.check("路径是数据目录", disk_path, str(db.parent))
            # 两次查询之间系统自己也在写盘，所以只要求「同一个量级」（1 GB 以内）
            R.check_true("预估里带的是同一个量级的数",
                         e["free_bytes"] is not None
                         and abs(e["free_bytes"] - free) < 1024 ** 3,
                         f"{e['free_bytes']} vs {free}")
        finally:
            con.close()

        # ══════════════ D. 数据库增长 ══════════════
        R.section("D. 数据库增长：实测 vs 默认值")
        root, db, con = make_lib("growth", videos=2)
        try:
            v0, v1 = aid_of(con, "v0.mp4"), aid_of(con, "v1.mp4")
            set_duration(con, v0, 300.0)          # 只有 5 分钟 → 样本太小
            mark_transcribed(con, v0)
            e = ae.estimate(con, str(db))
            R.check("样本太小（< 10 分钟）→ 用默认值", e["db_source"], "default")
            R.check("默认每小时字节数", e["bytes_per_hour"], ae.DEFAULT_BYTES_PER_HOUR)
            R.check("已转写个数 1", e["transcribed_assets"], 1)

            # 再加一个 20 分钟的 → 样本够大了，用实测
            set_duration(con, v1, 1200.0)
            mark_transcribed(con, v1, text="我们去医院吧")
            n_done, done_dur = ae.transcribed_duration(con)
            measured = ae.transcript_bytes(con)
            R.check("已转写 2 个", n_done, 2)
            R.check("已转写总时长 1500 秒", done_dur, 1500.0)
            # ⚠️ **measured 可能是 None** ——
            #    transcript_bytes() 用 SQLite 的 `dbstat` 虚表，
            #    编译时没开 SQLITE_ENABLE_DBSTAT_VTAB 就没有它
            #    （CI runner 的 python 就是这种 —— 实测踩过：
            #     measured=None → 后面 measured / (1500/3600) 直接 TypeError 崩掉）。
            #    这是**环境限制，不是代码问题** → 跳过，不要失败。
            if measured is None:
                R.skip("实测字节数（样本够大 → 用实测）",
                       "这个 Python 的 SQLite 没编译 dbstat 虚表")
            else:
                R.check_true("转写相关表的字节数 > 0", measured > 0, repr(measured))

                e = ae.estimate(con, str(db))
                R.check("样本够大 → 用实测", e["db_source"], "measured")
                R.check_true("实测每小时字节数 = 字节 ÷ 时长",
                             approx(e["bytes_per_hour"], measured / (1500.0 / 3600.0), 0.2),
                             f"{e['bytes_per_hour']} vs {measured / (1500.0 / 3600.0)}")
                want = int(e["duration_s"] / 3600.0 * measured / (1500.0 / 3600.0)
                           * ae.SAFETY_MARGIN)
                R.check_true("增长 = 时长 × 每小时字节 × 1.5",
                             abs(e["db_growth_bytes"] - want) <= 1,
                             f"{e['db_growth_bytes']} vs {want}")
        finally:
            con.close()

        # ══════════════ G. 预计要跑多久 ══════════════
        R.section("G. 预计要跑多久：实测 vs 默认值")
        root, db, con = make_lib("speed", videos=2)
        try:
            v0, v1 = aid_of(con, "v0.mp4"), aid_of(con, "v1.mp4")
            set_duration(con, v0, 600.0)
            set_duration(con, v1, 600.0)
            e = ae.estimate(con, str(db))
            R.check("没有跑完的任务 → 默认速度", e["speed_source"], "default")
            R.check("默认比值", e["seconds_per_media_second"],
                    round(ae.DEFAULT_SECONDS_PER_MEDIA_SECOND, 4))
            R.check("预计耗时 = 1200 秒 × 比值", e["run_seconds"],
                    round(1200.0 * ae.DEFAULT_SECONDS_PER_MEDIA_SECOND, 1))

            # 样本太小：只跑过 60 秒素材
            add_done_asr_job(db, spent=30.0, media=60.0)
            R.check("样本太小 → 还是默认速度",
                    ae.estimate(con, str(db))["speed_source"], "default")

            # 够大的样本：转 1200 秒素材花了 200 秒（6 倍实时）
            add_done_asr_job(db, spent=200.0, media=1200.0)
            e = ae.estimate(con, str(db))
            R.check("样本够大 → 用实测", e["speed_source"], "measured")
            R.check("用了 2 个任务做样本", e["speed_jobs"], 2)
            R.check_true("比值 = (30+200) / (60+1200)",
                         approx(e["seconds_per_media_second"], 230.0 / 1260.0, 1e-4),
                         repr(e["seconds_per_media_second"]))
            R.check("预计耗时 = 1200 × 比值", e["run_seconds"],
                    round(1200.0 * 230.0 / 1260.0, 1))

            # 没跑完的任务不算样本
            add_done_asr_job(db, spent=99999.0, media=99999.0, status="PAUSED")
            R.check("没跑完的任务不算数",
                    ae.estimate(con, str(db))["speed_jobs"], 2)
        finally:
            con.close()

        # ══════════════ H. 只读连接 ══════════════
        R.section("H. 只读连接也能算（证明不改库、不读素材）")
        ro = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        ro.row_factory = sqlite3.Row
        try:
            e = ae.estimate(ro, str(db))
            R.check("只读连接算出来要转写 2 个", e["total"], 2)
            R.check("只读连接也是实测速度", e["speed_source"], "measured")
        finally:
            ro.close()

        # ══════════════ I. 缺表 ══════════════
        R.section("I. 缺表不炸，退回默认值")
        # 刚 connect 出来的新库：assets / frame_sets 有，jobs 还没有。
        fresh = WORK / "fresh.db"
        con = mm.connect(str(fresh))
        try:
            R.check_true("这个库里确实没有 jobs 表", not ae._table_exists(con, "jobs"), "")
            e = ae.estimate(con, str(fresh))
            R.check("没有素材 → 0 个要转写", e["total"], 0)
            R.check("没有 jobs 表 → 默认速度", e["speed_source"], "default")
            R.check("没有转写数据 → 默认增长", e["db_source"], "default")
            R.check("没有转写记录 → 已转写 0 个", e["transcribed_assets"], 0)
        finally:
            con.close()

        # 压根不是素材库（连 assets 表都没有）→ 抛 OperationalError。
        # 这是**预期行为**：接口会 500，前端按「预估没算出来」处理，照常提交转写。
        bare = WORK / "bare.db"
        con = sqlite3.connect(str(bare))
        try:
            R.check_true("连 assets 表都没有 → 明确报错（前端不拦转写）",
                         _raises(con), "")
        finally:
            con.close()
    finally:
        shutil.rmtree(WORK, ignore_errors=True)
    return R.finish()


if __name__ == "__main__":
    sys.exit(main())
