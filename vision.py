#!/usr/bin/env python3
"""阶段15：视觉检测结果的存储与查询（空镜识别）。

这个模块负责三件事：
  1. 建表（frame_detections / asset_visual / visual_runs）
  2. 把一次检测结果写进库
  3. 查「哪些是空镜」

**只依赖标准库** —— 和 mini_media_db / transcript 一个纪律。
模型推理在另一个 venv 里跑（detect_worker.py），两边用 JSON 契约通信。

### 三张表的分工

    frame_detections   每一帧检出了什么（框 + 类别 + 置信度）
    asset_visual       每个视频的汇总（有人物的帧占比 → 是不是空镜）
    visual_runs        「这个视频看过了」（防重复干活的幂等记录）

为什么要有 visual_runs：
跟 transcript_runs 一个道理 —— 光看 frame_detections 分不清
「还没检测过」和「检测过但一帧都没检出人」。
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Iterable

# 阶段52：「哪些文件算视频」的判定收拢到一处（videomatch 纯标准库，
# 不违反本模块「只依赖标准库」的纪律 —— 见 videomatch 的说明）。
from videomatch import video_ext_sql

# 检测算法的版本。改了参数（比如置信度阈值、类别列表）就 +1，
# 旧结果自动失效重跑 —— 靠 visual_runs 里的 algo_ver 比对。
#
# 阶段18：2 —— 「有人帧占比」的分母剔掉黑帧了（见 write_detection）。
# 判定结果跟旧版不一样，旧结果必须作废重跑。
ALGO_VER = 2

# 用的模型标识。写进每一行，换模型了能看出来。
DEFAULT_MODEL = "yoloe26-l-seg"

# 判定「空镜」的阈值：有人物的帧占比低于它就算空镜。
#
# 为什么不要求 0%：一个 3 分钟视频抽 5 帧，如果第 1 帧刚好有个路人
# 走过去，整段素材就不算空镜了 —— 那显然不对。
# 20% 意味着「最多 1/5 的帧里有人」。
EMPTY_RATIO_THRESHOLD = 0.20

# 「占比 < 20%」这个阈值**要多少帧才成立**。
#
# 占比最小只能取 1/N（N = 有效帧数）。要让「1/N < 20%」成立，N 至少 6 ——
# 这正是密集档 count_min = 6 的由来（见 videoframe.FRAME_TIERS 里 dense 的注释）。
#
# ⚠️ 稀疏档（standard）对 15 秒以下的片子**只给 2 帧** →
#    占比只能取 0 / 0.5 / 1，阈值退化成
#    「只要有 1 帧里有人就不算空镜」，空镜会被**严重漏判**。
#    实测 2026-12-11（新项目，稀疏档）：248 个视频里 149 个只有 ≤5 帧，
#    空镜只认出 5 个（2.0%）；旧项目（密集档）是 54/1212 = 4.5%。
#
# 所以：**有效帧 < 6 的那些判定都算「不可靠」**，得在界面上说清楚 ——
# 别让用户以为「这个库里只有 5 个空镜」。
MIN_FRAMES_FOR_EMPTY = 6

# 检测类别。13a 只需要判「有没有人」——
# 类别越多，YOLOE 的文字编码和检测头越重，检测框也越杂。
DETECT_CLASSES = ("person",)

# 黑帧的亮度阈值（YHIGH = 亮度的 90 分位，0~255）。
#
# 为什么要单独一个阈值，而不是复用 videoframe.is_dark_frame：
# 这里的用途不一样 —— 那边是「抽到黑帧就换个时间点重抽」，
# 这边是「这一帧不算数，别拖低有人占比」。
#
# 判据用 **YHIGH** 而不是 YAVG（实测，见 videoframe.is_dark_frame 的注释）：
# YAVG 会被黑边拉低，把真实的暗场景误杀成黑帧。
# YHIGH < 8 = 「画面里 90% 的像素都是黑的」= 真的没内容。
DARK_FRAME_YHIGH = 8.0

SCHEMA_SQL = """
-- 阶段15：每一帧的检测结果。
CREATE TABLE IF NOT EXISTS frame_detections (
  detection_id INTEGER PRIMARY KEY AUTOINCREMENT,
  asset_id    INTEGER NOT NULL REFERENCES assets(asset_id) ON DELETE CASCADE,
  frame_idx   INTEGER NOT NULL,      -- 帧集里的第几帧
  frame_t     REAL,                  -- 这一帧在视频里的时刻（秒）
  label       TEXT    NOT NULL,      -- 'person'
  conf        REAL    NOT NULL,      -- 置信度
  x1 REAL, y1 REAL, x2 REAL, y2 REAL,   -- 框（像素坐标）
  model       TEXT    NOT NULL,
  algo_ver    INTEGER NOT NULL,
  created_at  TEXT    NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_fd_asset ON frame_detections(asset_id, frame_idx);

-- 阶段15：每个视频的视觉汇总（空镜标记在这）。
CREATE TABLE IF NOT EXISTS asset_visual (
  asset_id      INTEGER PRIMARY KEY REFERENCES assets(asset_id) ON DELETE CASCADE,
  frames_total  INTEGER NOT NULL,     -- 分析了几帧
  frames_person INTEGER NOT NULL,     -- 有人物的帧数
  person_ratio  REAL    NOT NULL,     -- 有人物的帧占比
  is_empty      INTEGER NOT NULL,     -- 1 = 空镜（按 EMPTY_RATIO_THRESHOLD 判定）
  model         TEXT    NOT NULL,
  algo_ver      INTEGER NOT NULL,
  created_at    TEXT    NOT NULL DEFAULT (datetime('now'))
);

-- 阶段15：每一帧的时刻（**包括没检出东西的帧**）。
--
-- 为什么单独一张表：frame_detections 只记「检出了什么」，
-- 没检出的帧就没有行 —— 于是「第 2 帧在 3.2 秒，什么也没检出」这个信息丢了。
-- 而「哪几秒是空的」恰恰是空镜判断的证据。
CREATE TABLE IF NOT EXISTS asset_frames (
  asset_id  INTEGER NOT NULL REFERENCES assets(asset_id) ON DELETE CASCADE,
  frame_idx INTEGER NOT NULL,     -- 第几帧
  frame_t   REAL,                 -- 在视频里的时刻（秒）
  PRIMARY KEY (asset_id, frame_idx)
);

-- 阶段15：「这个视频看过了」的记录。
-- 光看 frame_detections 分不清「还没检测」和「检测过但没人」——
-- 两者都是 0 行。不记的话每次重跑都要把所有视频重新检测一遍。
CREATE TABLE IF NOT EXISTS visual_runs (
  asset_id   INTEGER PRIMARY KEY REFERENCES assets(asset_id) ON DELETE CASCADE,
  sha256     TEXT    NOT NULL,   -- 检测时的内容身份
  model      TEXT    NOT NULL,
  algo_ver   INTEGER NOT NULL,
  f_tier     TEXT    NOT NULL DEFAULT 'standard',  -- 检测时用的**帧档位**
  created_at TEXT    NOT NULL DEFAULT (datetime('now'))
);
"""


def ensure_visual_schema(con: sqlite3.Connection) -> None:
    """确保视觉相关的表存在（跟 ensure_transcript_schema 一个套路）。"""
    con.executescript(SCHEMA_SQL)
    for table, adds in (
        ("frame_detections", [("frame_t", "REAL"), ("frame_idx", "INTEGER NOT NULL DEFAULT 0")]),
        ("asset_visual", [("frames_total", "INTEGER NOT NULL DEFAULT 0"),
                          ("frames_person", "INTEGER NOT NULL DEFAULT 0"),
                          ("person_ratio", "REAL NOT NULL DEFAULT 0"),
                          ("is_empty", "INTEGER NOT NULL DEFAULT 0")]),
        ("visual_runs", [("sha256", "TEXT NOT NULL DEFAULT ''"),
                         ("f_tier", "TEXT NOT NULL DEFAULT 'standard'")]),
    ):
        have = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
        for name, decl in adds:
            if name not in have:
                con.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
                # ⚠️ 阶段17：新加的 f_tier 要**回填**，
                #    不能全留 'standard' ——
                #    否则「用精细档的帧检测过」会被当成「用标准档检测过」，
                #    换档位后就不会重检（或者反过来，白重检一遍）。
                #    正确的值是**当时用的那一档** = 帧集现在的档位。
                if table == "visual_runs" and name == "f_tier":
                    # ⚠️ frame_sets 表可能还没建（那是阶段10 的 schema）——
                    #    没有就跳过回填，等它有了再说。
                    has_fs = con.execute(
                        "SELECT count(*) FROM sqlite_master WHERE type='table'"
                        " AND name='frame_sets'").fetchone()[0]
                    if has_fs:
                        con.execute(
                            "UPDATE visual_runs SET f_tier = COALESCE("
                            "  (SELECT tier FROM frame_sets"
                            "    WHERE frame_sets.asset_id = visual_runs.asset_id),"
                            "  'standard')")
    con.commit()


def write_detection(con: sqlite3.Connection, asset_id: int,
                    frames: Iterable[dict[str, Any]],
                    *, sha256: str = "", model: str = DEFAULT_MODEL,
                    algo_ver: int = ALGO_VER,
                    f_tier: str = "standard",
                    empty_threshold: float = EMPTY_RATIO_THRESHOLD,
                    dark_threshold: float = DARK_FRAME_YHIGH) -> dict[str, Any]:
    """把一个视频的检测结果写进库。返回统计。

    frames 每项：
        {"idx": 帧序号, "t": 时刻秒, "detections": [{"label","conf","box":[x1,y1,x2,y2]}],
         "yhigh": 该帧的亮度（可省）}

    **先删后插**（幂等）：重跑同一个视频不会产生重复行。

    判定空镜：有人物的帧占比 < empty_threshold。

    ### 阶段18：黑帧不算进分母

    **黑帧不是「没人」，是「没信息」。**
    一个视频 16 帧里 15 帧是黑场、1 帧里有人 ——
    现在算出来是 1/16 = 6% → 判成空镜，
    但实际上「唯一有内容的那个镜头里有人」，它**不该**是空镜。

    所以黑帧（yhigh < dark_threshold）**从分母里剔掉**：
    15 黑 + 1 人 → 1/1 = 100% → 含人物。

    ⚠️ **判黑帧用 YHIGH 不是 YAVG**（理由见 DARK_FRAME_YHIGH 的注释）。
    ⚠️ **yhigh 缺失（None）= 没测过，当作正常帧算** ——
       老版本的帧集没有这个字段，不能因为「没数据」就当成黑帧。
    """
    frames = list(frames)
    # 先删这个视频的旧结果（正文 + 汇总 + run 记录）
    con.execute("DELETE FROM frame_detections WHERE asset_id=?", (asset_id,))
    con.execute("DELETE FROM asset_visual WHERE asset_id=?", (asset_id,))

    total = len(frames)
    person_frames = 0
    dark_frames = 0
    con.execute("DELETE FROM asset_frames WHERE asset_id=?", (asset_id,))
    for fr in frames:
        # 每一帧的时刻都记（包括没检出的）——
        # 「这一帧是空的」是空镜判断的证据，不能丢。
        con.execute(
            "INSERT INTO asset_frames(asset_id, frame_idx, frame_t) VALUES(?,?,?)",
            (asset_id, int(fr.get("idx") or 0), fr.get("t")))
        dets = fr.get("detections") or []
        has_person = any(d.get("label") == "person" for d in dets)
        # 阶段18：黑帧不算进「有人占比」的分母。
        yhigh = fr.get("yhigh")
        is_dark = (yhigh is not None and float(yhigh) < dark_threshold)
        if is_dark:
            dark_frames += 1
        else:
            if has_person:
                person_frames += 1
        for d in dets:
            box = d.get("box") or [None, None, None, None]
            con.execute(
                "INSERT INTO frame_detections"
                "(asset_id, frame_idx, frame_t, label, conf, x1, y1, x2, y2, model, algo_ver) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (asset_id, int(fr.get("idx") or 0), fr.get("t"),
                 str(d.get("label") or ""), float(d.get("conf") or 0.0),
                 box[0], box[1], box[2], box[3], model, algo_ver))

    # 分母 = 总帧数 - 黑帧数（「有效帧」）
    effective = total - dark_frames
    ratio = (person_frames / effective) if effective > 0 else 0.0
    is_empty = 1 if (effective > 0 and ratio < empty_threshold) else 0
    con.execute(
        "INSERT INTO asset_visual"
        "(asset_id, frames_total, frames_person, person_ratio, is_empty, model, algo_ver) "
        "VALUES(?,?,?,?,?,?,?)",
        (asset_id, effective, person_frames, ratio, is_empty, model, algo_ver))
    con.execute(
        "INSERT INTO visual_runs(asset_id, sha256, model, algo_ver, f_tier) "
        "VALUES(?,?,?,?,?) "
        "ON CONFLICT(asset_id) DO UPDATE SET sha256=excluded.sha256, "
        "model=excluded.model, algo_ver=excluded.algo_ver, f_tier=excluded.f_tier, "
        "created_at=datetime('now')",
        (asset_id, sha256, model, algo_ver, f_tier))
    return {
        "frames_total": effective,
        "frames_raw": total,
        "frames_dark": dark_frames,
        "frames_person": person_frames,
        "person_ratio": round(ratio, 4),
        "is_empty": is_empty,
    }


def visual_health(con: sqlite3.Connection) -> dict[str, Any]:
    """视觉索引的健康状况 + 项目级进度。"""
    def count(sql: str) -> int:
        try:
            return int(con.execute(sql).fetchone()[0])
        except sqlite3.Error:
            return 0

    analyzed = count("SELECT count(*) FROM visual_runs")
    empty = count("SELECT count(*) FROM asset_visual WHERE is_empty=1")
    with_people = count("SELECT count(*) FROM asset_visual WHERE is_empty=0")
    detections = count("SELECT count(*) FROM frame_detections")
    # 阶段52：抽的帧太少的那些 —— 判定不可靠（见 MIN_FRAMES_FOR_EMPTY）。
    #
    # thin      = 有效帧 < 6 的（判定不可靠的）
    # thin_empty = 其中被判成空镜的（这几个是「弱证据的空镜」）
    # thin_people = 其中被判成有人物的（这几个可能其实是空镜，漏判了）
    thin = count(f"SELECT count(*) FROM asset_visual WHERE frames_total < {MIN_FRAMES_FOR_EMPTY}")
    thin_empty = count(
        f"SELECT count(*) FROM asset_visual WHERE frames_total < {MIN_FRAMES_FOR_EMPTY} "
        "AND is_empty=1")
    thin_people = count(
        f"SELECT count(*) FROM asset_visual WHERE frames_total < {MIN_FRAMES_FOR_EMPTY} "
        "AND is_empty=0")
    # 一共有多少个视频（要检测的对象）
    #
    # ⚠️ 阶段52：这里原来写的是 `lower(substr(path, -4)) IN ('.mov', ...)`，
    #    而那个写法只对三个字母的扩展名成立 ——
    #    `.webm` 的 substr(-4) 是 'webm'（没有点），永远匹配不上，
    #    于是 .webm 的视频**永远不算视频**（检测不到）。
    #    现在统一走 videomatch.video_ext_sql()（四处同一份，别再各写一遍）。
    total_videos = count(
        "SELECT count(*) FROM assets WHERE " + video_ext_sql("path"))
    return {
        "analyzed": analyzed,
        "empty": empty,
        "with_people": with_people,
        "detections": detections,
        "total_videos": total_videos,
        "remaining": max(0, total_videos - analyzed),
        "percent": round(analyzed / total_videos, 4) if total_videos else 0.0,
        # 阶段52：判定不可靠的那些（界面据此提示用户换密集档）。
        "thin": thin,
        "thin_empty": thin_empty,
        "thin_people": thin_people,
        "min_frames": MIN_FRAMES_FOR_EMPTY,
    }


def filter_by_visual(con: sqlite3.Connection, mode: str) -> tuple[str, list[Any]]:
    """按空镜状态筛素材。

    mode: 'all' | 'empty' | 'people'
    返回 (SQL 片段, 参数列表)，给 search() 用。

    ⚠️ 用 LEFT JOIN 而不是 INNER JOIN：
    没检测过的素材（analysis 结果不存在）在 'all' 模式下要能显示出来，
    在 'empty' 模式下要**排除**（没检测过 ≠ 空镜）。
    """
    if mode == "empty":
        return ("AND v.is_empty = 1", [])
    if mode == "people":
        return ("AND v.is_empty = 0", [])
    return ("", [])


def list_visual_assets(con: sqlite3.Connection, mode: str = "all",
                       limit: int = 200, offset: int = 0, *,
                       match: str = "", where_extra: str = "",
                       params_extra: Iterable[Any] = ()) -> list[dict[str, Any]]:
    """列出带视觉分析结果的素材（按视频）。

    mode:
        'all'     全部检测过的
        'empty'   只有空镜（有人物的帧占比 < 阈值）
        'people'  只有含人物的

    ⚠️ **只列检测过的** —— 没检测的素材不在结果里。
    「还没检测」和「检测了是空镜」是两件事，混在一起用户会以为
    没检测过的就是空镜。

    match:
        FTS5 的 MATCH 表达式（**已经转义好的**，不是用户原文）。
        非空时用 FTS 索引筛 —— 跟「搜台词」板块的「搜文件名」用同一套逻辑，
        用户不用学两种搜法。空串 = 不按关键词筛。

    where_extra / params_extra:
        额外的筛选条件（SQL 片段 + 参数）。
        ⚠️ 片段里的表别名固定是 a（assets），跟本函数的 FROM 子句对得上。
        阶段16：顶栏的「筛选」现在是两个板块共用的，
        所以这边要能套用跟 /api/search 一模一样的筛选条件。
    """
    conds: list[str] = []
    params: list[Any] = []
    if mode == "empty":
        conds.append("v.is_empty = 1")
    elif mode == "people":
        conds.append("v.is_empty = 0")
    if where_extra:
        conds.append(f"({where_extra})")
        params.extend(params_extra)

    # 有关键词时 JOIN FTS 索引。
    # ⚠️ 用 INNER JOIN（不是 LEFT）—— 没进索引的素材**搜不到**，
    # 这跟「搜台词」板块的行为一致（那边也是走 FTS5）。
    fts_join = ""
    if match:
        fts_join = "JOIN assets_fts af ON af.rowid = a.asset_id"
        conds.append("assets_fts MATCH ?")
        # ⚠️ 参数顺序必须跟 SQL 里 ? 的出现顺序一致 ——
        #    也就是**追加到最后**，不能插到最前面。
        #    插到前面的话，where_extra 的参数会被当成 MATCH 表达式送进去，
        #    报「fts5: syntax error」（实测踩过：目录筛选的值 "travel/%" 被当查询串）。
        params.append(match)

    where = ("WHERE " + " AND ".join(conds)) if conds else ""
    rows = con.execute(
        "SELECT a.asset_id, a.path, a.size_bytes, a.mtime, a.shot_date, "
        "       v.frames_total, v.frames_person, v.person_ratio, v.is_empty, "
        "       f.zip_path, f.frame_count "
        "FROM asset_visual v "
        "JOIN assets a ON a.asset_id = v.asset_id "
        f"{fts_join} "
        "LEFT JOIN frame_sets f ON f.asset_id = v.asset_id "
        f"{where} "
        "ORDER BY v.is_empty, v.person_ratio, a.asset_id LIMIT ? OFFSET ?",
        tuple(params) + (limit, offset)).fetchall()
    return [dict(r) for r in rows]


def count_visual_assets(con: sqlite3.Connection, mode: str = "all", *,
                        match: str = "", where_extra: str = "",
                        params_extra: Iterable[Any] = ()) -> int:
    """符合条件的素材**总数**（不受分页影响）。

    前端要显示「共 N 条」，靠「取 limit+1 条」猜不准 —— 单独查一次。
    """
    conds: list[str] = []
    params: list[Any] = []
    if mode == "empty":
        conds.append("v.is_empty = 1")
    elif mode == "people":
        conds.append("v.is_empty = 0")
    if where_extra:
        conds.append(f"({where_extra})")
        params.extend(params_extra)
    fts_join = ""
    if match:
        fts_join = "JOIN assets_fts af ON af.rowid = a.asset_id"
        conds.append("assets_fts MATCH ?")
        # ⚠️ 顺序跟 list_visual_assets 一致：追加到最后。
        params.append(match)
    where = ("WHERE " + " AND ".join(conds)) if conds else ""
    row = con.execute(
        "SELECT count(*) FROM asset_visual v "
        "JOIN assets a ON a.asset_id = v.asset_id "
        f"{fts_join} {where}", tuple(params)).fetchone()
    return int(row[0])


def asset_detections(con: sqlite3.Connection, asset_id: int) -> list[dict[str, Any]]:
    """某个素材的逐帧检测详情。

    每帧给：第几帧、在第几秒、检出几个、置信度。

    ⚠️ **按时间排序** —— 用户问「在第几秒」，时间顺序最直观。
    """
    rows = con.execute(
        "SELECT frame_idx, frame_t, label, conf, x1, y1, x2, y2 "
        "FROM frame_detections WHERE asset_id=? "
        "ORDER BY frame_idx, conf DESC", (asset_id,)).fetchall()
    return [dict(r) for r in rows]


def asset_frame_summary(con: sqlite3.Connection, asset_id: int) -> list[dict[str, Any]]:
    """某个素材的**每一帧**的汇总（检出了几个、在第几秒）。

    ⚠️ 要包含**没检出任何东西的帧** ——
    「这一帧没人」本身是信息（空镜的证据）。
    只列有检出的帧，就看不出「哪几帧是空的」。
    """
    vrow = con.execute(
        "SELECT frames_total FROM asset_visual WHERE asset_id=?",
        (asset_id,)).fetchone()
    total = int(vrow["frames_total"]) if vrow else 0

    # 每帧的检出数（只含有检出的帧）
    per_frame: dict[int, dict[str, Any]] = {}
    for r in con.execute(
        "SELECT frame_idx, COUNT(*) n, MAX(conf) mx "
        "FROM frame_detections WHERE asset_id=? GROUP BY frame_idx",
        (asset_id,)):
        per_frame[int(r["frame_idx"])] = {
            "count": int(r["n"]),
            "max_conf": round(float(r["mx"]), 3),
        }

    # 时刻从 asset_frames 来（**包含没检出的帧**）。
    # 数据是旧版本（没有 asset_frames）时退回 frame_detections 里的。
    times: dict[int, Any] = {}
    for r in con.execute(
        "SELECT frame_idx, frame_t FROM asset_frames WHERE asset_id=?",
        (asset_id,)):
        times[int(r["frame_idx"])] = r["frame_t"]
    if not times:
        for r in con.execute(
            "SELECT frame_idx, frame_t FROM frame_detections WHERE asset_id=?",
            (asset_id,)):
            times.setdefault(int(r["frame_idx"]), r["frame_t"])

    out = []
    for idx in range(total):
        d = per_frame.get(idx, {"count": 0, "max_conf": 0.0})
        out.append({
            "frame_idx": idx,
            "t": times.get(idx),
            "count": d["count"],
            "max_conf": d["max_conf"],
        })
    # 有检出但帧数对不上的（数据来自旧版本）也补上
    for idx, d in per_frame.items():
        if idx >= total:
            out.append({"frame_idx": idx, "t": times.get(idx),
                        "count": d["count"], "max_conf": d["max_conf"]})
    out.sort(key=lambda d: (d["t"] is None, d["t"] if d["t"] is not None else 0))
    return out
