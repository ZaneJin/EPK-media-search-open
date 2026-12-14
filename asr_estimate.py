"""阶段25：转写前的空间 / 时间预估。

点「开始转写」之前先算一下：这次转写大概会让数据库涨多少、临时音频峰值多大、
数据盘还剩多少空间、大概要跑多久。**只查元数据表和磁盘剩余空间，不读任何素材文件**
（见项目根 CLAUDE.md 第一节）。

设计上的几条硬规矩：

  * 「要转写哪些」必须跟真正转写用**同一个** `asr_pipeline.plan()` ——
    预估里说 12 个，提交后跑 50 个的话，这个弹窗就是在骗人。
  * 只给数，**不判断够不够**（用户原话：「不需要这个用户回自己判断」）。
    这里不返回「够 / 不够」，前端也不画红字。
  * 优先用本项目自己的实测（转写表实际占了多少字节、以前的转写任务有多快），
    没数据或样本太小才退回默认值 —— 默认值写在下面，实测来源也写在下面。

实测来源（2026-12-06，真实素材库（名称已脱敏），只读元数据）：
  * 已转写 1212 个视频 / 21.6 小时，转写相关表约 16 MB → 每小时约 0.75 MB
  * 转写任务 #10：5127 秒转写 / 30623 秒素材 → 约 6 倍实时
"""
from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path
from typing import Any, Iterable

# ── 默认值（没有本项目实测数据时用） ──────────────────────────────
# 数据库增长：每小时视频约 0.8 MB（真实库实测 0.75 MB，取整留一点）。
DEFAULT_BYTES_PER_HOUR = 0.8 * 1024 * 1024

# 临时音频：ffmpeg 抽成 16 kHz 单声道 16 bit = 32000 字节/秒。
# 同一时间只有**一个** wav，转完立刻删 —— 所以峰值取决于最长的那个视频，
# 不是所有视频加起来。
TEMP_BYTES_PER_SECOND = 32 * 1024

# 估算值乘 1.5 的余量（句子里有长有短，实际字节数会波动）。
SAFETY_MARGIN = 1.5

# 一个视频都没有时长信息时，按 60 秒估。
DEFAULT_AVG_DURATION_S = 60.0

# 转写速度默认值：约 5.5 倍实时（真实库实测 6 倍，留一点余量）。
DEFAULT_SECONDS_PER_MEDIA_SECOND = 1.0 / 5.5

# 样本太小的时候不用实测值 —— 一个 4 KB 的数据页就能把
# 「每小时多少 MB」拉歪，「转写比实时还慢」也能被冷启动拉出来。
MIN_MEASURED_SECONDS = 600.0

# 转写相关的表：句子表 + 转写记录 + 全文索引（含 FTS5 的影子表）。
_TRANSCRIPT_TABLES = ("transcript_segments", "transcript_runs")


def _table_exists(con: sqlite3.Connection, name: str) -> bool:
    row = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name=?",
        (name,)).fetchone()
    return row is not None


def transcript_bytes(con: sqlite3.Connection) -> int | None:
    """转写相关表 + 全文索引一共占了多少字节。

    用 SQLite 自带的 `dbstat` 虚表。编译时没开 DBSTAT 的话返回 None ——
    调用方退回默认值（不能因为查不到字节数就报错，那会让弹窗整个出不来）。
    """
    try:
        row = con.execute(
            "SELECT sum(pgsize) FROM dbstat "
            "WHERE name IN (?, ?) OR name LIKE 'content_fts%'",
            _TRANSCRIPT_TABLES).fetchone()
    except sqlite3.Error:
        return None
    return int(row[0]) if row and row[0] else 0


def transcribed_duration(con: sqlite3.Connection) -> tuple[int, float]:
    """已经转写过的素材：个数 + 总时长（秒）。

    「转写过」以 `transcript_runs` 为准（无人声的素材在句子表里是 0 行，
    但它确实转过了）。时长取自帧集记录 `frame_sets.duration_s`。
    """
    if not (_table_exists(con, "transcript_runs")
            and _table_exists(con, "frame_sets")):
        return 0, 0.0
    row = con.execute(
        "SELECT count(*), coalesce(sum(f.duration_s), 0) "
        "FROM transcript_runs r JOIN frame_sets f ON f.asset_id = r.asset_id "
        "WHERE f.duration_s > 0").fetchone()
    return int(row[0] or 0), float(row[1] or 0.0)


def durations_for(con: sqlite3.Connection, asset_ids: Iterable[int]) -> dict[int, float]:
    """这些素材里，哪些有时长信息（秒）。没有帧集记录的素材不在结果里。"""
    ids = [int(a) for a in asset_ids]
    if not ids or not _table_exists(con, "frame_sets"):
        return {}
    out: dict[int, float] = {}
    # SQLite 的变量数有上限（默认 999 / 32766），分批查，别一次塞几万个。
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        marks = ",".join("?" * len(chunk))
        for aid, dur in con.execute(
                f"SELECT asset_id, duration_s FROM frame_sets "
                f"WHERE asset_id IN ({marks}) AND duration_s > 0", chunk):
            out[int(aid)] = float(dur)
    return out


def library_avg_duration(con: sqlite3.Connection) -> float | None:
    """库里**所有**有时长信息的视频的平均时长（秒）。一个都没有返回 None。

    「没有时长信息的视频按平均值估」用这个全库平均，不用「这次要转写的那些里
    有时长的」—— 后者经常一个都没有（新增的一批素材往往都还没抽帧），
    那就只能退回 60 秒，白白丢掉库里已有的信息。

    frame_sets 里只有视频（抽帧只对视频做，见 frames.ensure_frame_sets）。
    """
    if not _table_exists(con, "frame_sets"):
        return None
    row = con.execute(
        "SELECT avg(duration_s) FROM frame_sets WHERE duration_s > 0").fetchone()
    return float(row[0]) if row and row[0] else None


def speed_ratio(con: sqlite3.Connection) -> tuple[float, str, int]:
    """转写速度：每 1 秒素材要花多少秒转写。

    返回 (比值, 'measured' | 'default', 样本任务数)。

    数据源是 `jobs` 表里**跑完的**转写任务：`asr_transcribe_seconds`（worker
    自己报的转写耗时，不含模型冷启动）÷ `asr_media_seconds`（有语音的素材时长）。

    ⚠️ 分子比分母多算了「无人声」素材的转写时间（那种素材不计入分母），
    所以这个比值偏保守 —— 估出来的时间只会偏长，不会偏短。
    """
    if not _table_exists(con, "jobs"):
        return DEFAULT_SECONDS_PER_MEDIA_SECOND, "default", 0
    try:
        row = con.execute(
            "SELECT count(*), coalesce(sum(asr_transcribe_seconds), 0), "
            "       coalesce(sum(asr_media_seconds), 0) "
            "FROM jobs WHERE kind='asr' AND status='DONE' "
            "  AND asr_media_seconds > 0 AND asr_transcribe_seconds > 0").fetchone()
    except sqlite3.Error:
        # 老库的 jobs 表可能没有这两列。
        return DEFAULT_SECONDS_PER_MEDIA_SECOND, "default", 0
    jobs, spent, media = int(row[0] or 0), float(row[1] or 0.0), float(row[2] or 0.0)
    if not jobs or media < MIN_MEASURED_SECONDS:
        return DEFAULT_SECONDS_PER_MEDIA_SECOND, "default", 0
    return spent / media, "measured", jobs


def free_space(db_path: str) -> tuple[int | None, str]:
    """数据目录所在磁盘的可用字节数 + 这个目录的路径。

    数据目录 = 数据库文件所在的那个文件夹（帧 zip、临时音频都在它下面）。
    查不到（目录不存在 / 权限问题）就返回 (None, 路径)，前端显示「—」。
    """
    data_dir = Path(db_path).expanduser().parent
    # 数据库文件在但父目录被移走的情况极少；往上找一个存在的目录再查。
    probe = data_dir
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    try:
        return int(shutil.disk_usage(str(probe)).free), str(data_dir)
    except OSError:
        return None, str(data_dir)


def estimate(con: sqlite3.Connection, db_path: str, *,
             force: bool = False) -> dict[str, Any]:
    """算出这次转写的预估。纯查询，不改库、不读素材。

    返回的字段（前端弹窗直接用）：
      total               要转写几个
      duration_s          素材总时长（秒，含按平均值估的那些）
      duration_known      其中有时长信息的个数
      duration_assumed    其中按平均时长估的个数
      avg_duration_s      估的时候用的平均时长（全库视频的平均；全库都没有时 60 秒）
      longest_s           最长的那个视频（决定临时音频峰值）
      db_growth_bytes     预计数据库增长（已含 1.5 倍余量）
      bytes_per_hour      每小时视频占多少字节
      db_source           'measured' | 'default'
      transcribed_assets  已转写的素材个数（实测的分子）
      transcribed_duration_s  已转写素材的总时长（实测的分母）
      temp_peak_bytes     临时音频峰值
      free_bytes          数据盘可用空间（查不到是 None）
      disk_path           数据目录路径
      run_seconds         预计要跑多久
      seconds_per_media_second  每秒素材要转多少秒
      speed_source        'measured' | 'default'
      speed_jobs          用了几个历史任务做样本
    """
    # 延迟导入：asr_pipeline 依赖 transcript / videoframe，测试里也能单独引这个模块。
    import asr_pipeline as asrp

    todo = asrp.plan(con, force=force)
    total = len(todo)

    durs = durations_for(con, [t["asset_id"] for t in todo])
    known = list(durs.values())
    duration_known = len(known)
    duration_assumed = total - duration_known
    # 没有时长信息的按**全库**视频的平均时长估（这次要转写的里一个有时长的
    # 都没有时，也能用上库里已有的信息）；全库一个都没有才退回 60 秒。
    lib_avg = library_avg_duration(con)
    avg = lib_avg if lib_avg is not None else DEFAULT_AVG_DURATION_S
    duration_s = sum(known) + avg * duration_assumed
    longest_s = max(known) if known else 0.0
    if duration_assumed:
        longest_s = max(longest_s, avg)

    # ── 数据库增长 ──
    n_done, done_duration = transcribed_duration(con)
    measured_bytes = transcript_bytes(con)
    if (measured_bytes is not None and measured_bytes > 0
            and done_duration >= MIN_MEASURED_SECONDS):
        bytes_per_hour = measured_bytes / (done_duration / 3600.0)
        db_source = "measured"
    else:
        bytes_per_hour = DEFAULT_BYTES_PER_HOUR
        db_source = "default"
    db_growth = duration_s / 3600.0 * bytes_per_hour * SAFETY_MARGIN

    # ── 临时音频峰值 ──
    temp_peak = longest_s * TEMP_BYTES_PER_SECOND

    # ── 剩余空间 ──
    free_bytes, disk_path = free_space(db_path)

    # ── 预计要跑多久 ──
    ratio, speed_source, speed_jobs = speed_ratio(con)
    run_seconds = duration_s * ratio

    return {
        "total": total,
        "duration_s": round(duration_s, 1),
        "duration_known": duration_known,
        "duration_assumed": duration_assumed,
        "avg_duration_s": round(avg, 1),
        "longest_s": round(longest_s, 1),
        "db_growth_bytes": int(db_growth),
        "bytes_per_hour": round(bytes_per_hour, 1),
        "db_source": db_source,
        "transcribed_assets": n_done,
        "transcribed_duration_s": round(done_duration, 1),
        "temp_peak_bytes": int(temp_peak),
        "free_bytes": free_bytes,
        "disk_path": disk_path,
        "run_seconds": round(run_seconds, 1),
        "seconds_per_media_second": round(ratio, 4),
        "speed_source": speed_source,
        "speed_jobs": speed_jobs,
    }
