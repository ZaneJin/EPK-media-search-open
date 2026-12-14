#!/usr/bin/env python3
"""阶段25：转写前空间预估的 **HTTP 层**测试（起真的 uvicorn，不开浏览器）。

跑法：
    python3 -I tests/test_asr_estimate_api.py

测什么：
  A. GET /api/asr/estimate 的字段齐全；没有要转写的时全是 0
  B. 有一个要转写的 → 数字跟库里一致（时长、临时峰值、默认增长 / 速度）
  C. force=true → 所有视频都算上
  D. 剩余空间是数据目录所在磁盘的真实可用空间；路径是数据目录
  E. **没有「够不够」字段**（只给数，不判断 —— 用户要求自己判断）
  F. 预估接口不会提交任务（jobs 表里不会多出转写任务）
  G. 指定一个不是素材库的 db → 500（前端按「预估没算出来」处理，不拦转写）
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import sys
import tempfile
import urllib.error
import urllib.parse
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

import asr_estimate as ae  # noqa: E402
import mini_media_db as mm  # noqa: E402
import transcript as tx  # noqa: E402

R = Report("阶段25 转写前空间预估 HTTP 层")

WORK = Path(tempfile.mkdtemp(prefix="mm-asrest-api-"))
ROOT = WORK / "素材"
DATA = ROOT / ".素材库"
ROOT.mkdir(parents=True)
(ROOT / "a.mp4").write_bytes(b"AAA" * 100)
(ROOT / "b.mp4").write_bytes(b"BBB" * 100)
(ROOT / "c.jpg").write_bytes(b"CCC" * 100)


def call(base: str, path: str):
    with urllib.request.urlopen(f"{base}{path}", timeout=60) as r:
        return json.loads(r.read().decode("utf-8"))


def seed_transcribed(db: Path, rel: str, *, duration_s: float) -> int:
    """把一个素材标成已经转写过，并给它一个时长。"""
    con = mm.connect(str(db))
    try:
        tx.ensure_transcript_schema(con)
        asset_id = int(con.execute("SELECT asset_id FROM assets WHERE path=?",
                                   (rel,)).fetchone()[0])
        sha = con.execute("SELECT sha256 FROM assets WHERE asset_id=?",
                          (asset_id,)).fetchone()[0]
        tx.write_transcript(con, asset_id,
                            [{"start_ms": 0, "end_ms": 1000, "text": "今天下雨了"}],
                            sha256=sha)
        con.execute(
            "INSERT OR REPLACE INTO frame_sets(asset_id, sha256, zip_path, frame_count,"
            " duration_s, algo_ver, tier, total_bytes) VALUES(?,?,?,?,?,?,?,?)",
            (asset_id, sha, f"frames/{sha}.zip", 3, float(duration_s), 1,
             "standard", 100))
        con.commit()
        return asset_id
    finally:
        con.close()


def asr_job_count(db: Path) -> int:
    con = sqlite3.connect(str(db))
    try:
        return int(con.execute("SELECT count(*) FROM jobs WHERE kind='asr'").fetchone()[0])
    except sqlite3.Error:
        return 0


def main() -> int:
    db = DATA / "mini_media.db"
    try:
        with TestServer(ROOT, db, DATA / "thumbs", data_dir=DATA) as srv:
            base = srv.base
            # 先建库
            req = urllib.request.Request(f"{base}/api/scan", method="POST",
                                         data=b'{"wait": true}',
                                         headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=120) as r:
                r.read()

            # ══════════════ A. 字段齐全 ══════════════
            R.section("A. 字段齐全")
            e = call(base, "/api/asr/estimate")
            for key in ("total", "duration_s", "duration_known", "duration_assumed",
                        "avg_duration_s", "longest_s", "db_growth_bytes",
                        "bytes_per_hour", "db_source", "transcribed_assets",
                        "transcribed_duration_s", "temp_peak_bytes", "free_bytes",
                        "disk_path", "run_seconds", "seconds_per_media_second",
                        "speed_source", "speed_jobs"):
                R.check_true(f"带 {key}", key in e, str(sorted(e)))

            # ══════════════ B. 数字跟库里一致 ══════════════
            R.section("B. 数字跟库里一致")
            R.check("要转写 2 个视频（图片不算）", e["total"], 2)
            R.check("都没有时长信息", e["duration_known"], 0)
            R.check("都按平均估", e["duration_assumed"], 2)
            R.check("平均时长 60 秒", e["avg_duration_s"], 60.0)
            R.check("总时长 120 秒", e["duration_s"], 120.0)
            R.check("临时峰值 = 32 KB × 60 秒",
                    e["temp_peak_bytes"], int(60 * ae.TEMP_BYTES_PER_SECOND))
            R.check("没有转写数据 → 默认增长", e["db_source"], "default")
            R.check("没有跑过的任务 → 默认速度", e["speed_source"], "default")
            R.check("预计耗时 = 120 × 默认比值",
                    e["run_seconds"], round(120.0 * ae.DEFAULT_SECONDS_PER_MEDIA_SECOND, 1))

            seed_transcribed(db, "a.mp4", duration_s=120.0)
            e = call(base, "/api/asr/estimate")
            R.check("转过一个之后剩 1 个", e["total"], 1)
            R.check("已转写 1 个", e["transcribed_assets"], 1)
            R.check("已转写时长 120 秒", e["transcribed_duration_s"], 120.0)
            R.check("样本太小 → 还是默认增长", e["db_source"], "default")
            R.check("剩下那个按已转写的平均时长估（120 秒）", e["avg_duration_s"], 120.0)

            # ══════════════ C. force ══════════════
            R.section("C. force=true")
            R.check("force → 所有视频都算上", call(base, "/api/asr/estimate?force=true")["total"], 2)

            # ══════════════ D. 剩余空间 ══════════════
            R.section("D. 剩余空间")
            free, disk_path = ae.free_space(str(db))
            R.check_true("路径是数据目录",
                         Path(e["disk_path"]).resolve() == DATA.resolve(),
                         f"{e['disk_path']} vs {DATA}")
            R.check_true("可用空间是正数",
                         e["free_bytes"] is not None and e["free_bytes"] > 0,
                         repr(e["free_bytes"]))
            R.check_true("跟直接查磁盘是同一个量级（1 GB 以内）",
                         abs(e["free_bytes"] - free) < 1024 ** 3,
                         f"{e['free_bytes']} vs {free}")
            R.check("本地查到的路径一致", disk_path, str(DATA))

            # ══════════════ E. 不判断够不够 ══════════════
            R.section("E. 不判断够不够")
            blob = json.dumps(e, ensure_ascii=False)
            for bad in ("够用", "不够", "sufficient", "enough", "warning"):
                R.check_true(f"响应里没有「{bad}」", bad not in blob, blob[:200])

            # ══════════════ F. 不提交任务 ══════════════
            R.section("F. 预估不会提交任务")
            R.check("没有多出转写任务", asr_job_count(db), 0)

            # ══════════════ G. 库文件不对 ══════════════
            R.section("G. 库文件不对")
            # 空的库文件：connect() 会把表建出来 → 0 个要转写，不炸
            empty_db = WORK / "empty.db"
            empty_db.write_bytes(b"")
            e = call(base, f"/api/asr/estimate?db={urllib.parse.quote(str(empty_db))}")
            R.check("空库 → 0 个要转写", e["total"], 0)
            # 压根不是 SQLite 文件 → 500。前端按「预估没算出来」处理，不拦转写。
            bogus = WORK / "bogus.db"
            bogus.write_text("这不是数据库", encoding="utf-8")
            try:
                call(base, f"/api/asr/estimate?db={urllib.parse.quote(str(bogus))}")
                R.check_true("应该报错但没报", False, "")
            except urllib.error.HTTPError as err:
                R.check("不是数据库文件 → 500", err.code, 500)
    finally:
        shutil.rmtree(WORK, ignore_errors=True)
    return R.finish()


if __name__ == "__main__":
    sys.exit(main())
