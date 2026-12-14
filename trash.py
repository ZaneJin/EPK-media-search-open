#!/usr/bin/env python3
"""阶段23：回收站 —— 删素材前把「删不起的东西」打包存起来，文件回来时一键还原。

纯标准库。不读素材内容、不碰图像。

为什么要有这个模块
------------------
删素材是连根删（外键 ``ON DELETE CASCADE``）：人工标签（「审核敏感」）、
人物归类、转写、向量、人脸全部跟着消失，文件拷回来也不会恢复。
这里在删除**之前**把这些数据打包存进 ``assets_trash``；
文件回来时靠内容指纹（sha256）认出来，把数据写回去。

存什么 / 不存什么
------------------
存：人工标签、转写句子 + 转写记录、向量、人脸（含人物归类）、检测结果。
不存：缩略图、帧集 zip、路径推导出来的标签（``asset_tags``）——
      前两个在硬盘上会被清理掉，恢复时由同步流程自动重新生成；
      最后一个由**新路径**重新推导（文件可能被改名或换了文件夹）。

帧相关的数据（向量 / 人脸 / 检测）恢复时有个前提：
新生成的帧集跟删除时**一模一样**（帧数、档位、算法版本都对得上）。
对不上就只恢复转写和人工标签 —— 那些按「第几帧」存的数据不能硬塞进另一套帧里。
"""
from __future__ import annotations

import base64
import json
import sqlite3
import zlib
from typing import Any

SNAPSHOT_VERSION = 1

# 回收站记录保留多少天。
#
# ⚠️ 为什么要有上限（2026-12-07 用户定的）：
#    回收站是**累加**的 —— 删一个素材就多一条快照（实测 75~100 KB，
#    其中视觉向量占 52%），而且**不会自动过期**。
#    删 100 个视频 ≈ 8 MB，删光 1224 个 ≈ 100 MB。
#
#    回收站解决的是「文件刚拷回来，能一键恢复」——
#    一个月了还没拷回来，这个备份基本没用了。
#    所以到期自动清，回收站的占用天然封顶。
#
#    30 天是用户拍板的（阶段27）。
EXPIRE_DAYS = 30

# 恢复时无条件写回的表（不依赖帧）。
ALWAYS_TABLES = ("transcript_segments", "transcript_runs")

# 恢复时要先确认「帧集跟删除时一样」的表（按 frame_idx 存的都在这）。
FRAME_TABLES = (
    "frame_vectors", "vector_runs",
    "face_detections", "face_runs",
    "frame_detections", "asset_frames", "asset_visual", "visual_runs",
)

SNAPSHOT_TABLES = ALWAYS_TABLES + FRAME_TABLES

# 跟 assets 有外键、但**故意不存**的表（测试会核对这个名单是完整的）。
#   thumbs / frame_sets —— 硬盘上的文件会被清掉，恢复时重新生成
#   asset_tags         —— 由新路径重新推导
#   manual_tags        —— 单独按「标签名」存（见 _snapshot_manual_tags）
NOT_SNAPSHOTTED = ("thumbs", "frame_sets", "asset_tags", "manual_tags")

# 各表的自增主键：恢复时不带（让 SQLite 重新分配）。
_AUTO_PK = {"transcript_segments": "segment_id", "frame_detections": "detection_id"}

SCHEMA_SQL = """
-- 阶段23：回收站。一个被删掉的素材一行。
CREATE TABLE IF NOT EXISTS assets_trash (
  trash_id   INTEGER PRIMARY KEY AUTOINCREMENT,
  sha256     TEXT    NOT NULL,   -- 内容指纹：靠它认回文件
  path       TEXT    NOT NULL,   -- 删除时的相对路径（只是给用户看的）
  size_bytes INTEGER NOT NULL,
  mtime      REAL    NOT NULL,
  shot_date  TEXT,
  asset_id   INTEGER NOT NULL,   -- 删除时的 asset_id（只是记录）
  snapshot   BLOB    NOT NULL,   -- zlib 压缩的 JSON
  bytes      INTEGER NOT NULL,   -- 快照压缩后的大小
  declined   INTEGER NOT NULL DEFAULT 0,  -- 1 = 用户点了「不用了」
  deleted_at TEXT    NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_trash_sha ON assets_trash(sha256);
"""


class TrashError(Exception):
    """回收站操作失败（没这条记录、指纹对不上……）。"""


# ---------- 基础工具 ----------

def ensure_trash_schema(con: sqlite3.Connection) -> None:
    """建表（幂等）。"""
    con.executescript(SCHEMA_SQL)
    con.commit()


def _table_exists(con: sqlite3.Connection, name: str) -> bool:
    return con.execute(
        "SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name=?",
        (name,)).fetchone() is not None


def _columns(con: sqlite3.Connection, table: str) -> list[str]:
    return [r[1] for r in con.execute(f"PRAGMA table_info({table})")]


def _encode(value: Any) -> Any:
    """BLOB → ``{"__b64__": "..."}``（JSON 存不了 bytes）。"""
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {"__b64__": base64.b64encode(bytes(value)).decode("ascii")}
    return value


def _decode(value: Any) -> Any:
    if isinstance(value, dict) and "__b64__" in value:
        return base64.b64decode(value["__b64__"])
    return value


# ---------- 打包（删除之前） ----------

def _snapshot_manual_tags(con: sqlite3.Connection, asset_id: int) -> list[dict[str, str]]:
    """人工标签按**名字**存 —— tag_id 可能在删除之后被别的素材重新用上。"""
    if not _table_exists(con, "manual_tags"):
        return []
    rows = con.execute(
        "SELECT t.name, m.note FROM manual_tags m JOIN tags t ON t.tag_id=m.tag_id "
        "WHERE m.asset_id=?", (asset_id,)).fetchall()
    return [{"name": r[0], "note": r[1] or ""} for r in rows]


def _snapshot_frames(con: sqlite3.Connection, asset_id: int) -> dict[str, Any] | None:
    """帧集的身份：恢复时拿它跟新生成的帧集比。"""
    if not _table_exists(con, "frame_sets"):
        return None
    row = con.execute(
        "SELECT frame_count, tier, algo_ver FROM frame_sets WHERE asset_id=?",
        (asset_id,)).fetchone()
    if row is None:
        return None
    return {"count": int(row[0]), "tier": row[1], "algo_ver": int(row[2])}


def snapshot_asset(con: sqlite3.Connection, asset_id: int) -> int | None:
    """把一个素材的派生数据打包进回收站。返回 trash_id（素材不存在 → None）。

    ⚠️ **不删任何东西** —— 调用方接着删 assets 行（级联会清掉派生表）。
    同一个 sha256 已有回收站记录 → 新的覆盖旧的（删了又删）。
    """
    ensure_trash_schema(con)
    asset = con.execute(
        "SELECT asset_id, path, sha256, size_bytes, mtime, shot_date "
        "FROM assets WHERE asset_id=?", (asset_id,)).fetchone()
    if asset is None:
        return None

    data: dict[str, Any] = {
        "v": SNAPSHOT_VERSION,
        "manual_tags": _snapshot_manual_tags(con, asset_id),
        "frames": _snapshot_frames(con, asset_id),
        "tables": {},
    }
    for table in SNAPSHOT_TABLES:
        if not _table_exists(con, table):
            continue          # 老库可能还没建这张表
        cols = _columns(con, table)
        rows = con.execute(
            f"SELECT * FROM {table} WHERE asset_id=?", (asset_id,)).fetchall()
        data["tables"][table] = {
            "cols": cols,
            "rows": [[_encode(r[c]) for c in cols] for r in rows],
        }

    blob = zlib.compress(
        json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), 6)

    con.execute("DELETE FROM assets_trash WHERE sha256=?", (asset["sha256"],))
    cur = con.execute(
        "INSERT INTO assets_trash"
        "(sha256, path, size_bytes, mtime, shot_date, asset_id, snapshot, bytes) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (asset["sha256"], asset["path"], asset["size_bytes"], asset["mtime"],
         asset["shot_date"], asset_id, blob, len(blob)))
    return int(cur.lastrowid)


def _delete_content_fts(con: sqlite3.Connection, asset_id: int) -> int:
    """删转写搜索索引里属于这个素材的行。

    ⚠️ FTS5 影子表**不会**跟着外键级联走 —— 不手动删就会留下永远查不到的残留行
    （搜索会关联 transcript_segments，所以不影响结果，但会让「已索引句数」偏大）。
    """
    if not _table_exists(con, "transcript_segments"):
        return 0
    ids = [r[0] for r in con.execute(
        "SELECT segment_id FROM transcript_segments WHERE asset_id=?", (asset_id,))]
    if not ids or not _table_exists(con, "content_fts"):
        return 0
    n = 0
    for sid in ids:
        cur = con.execute("DELETE FROM content_fts WHERE rowid=?", (sid,))
        n += cur.rowcount or 0
    return n


def forget_asset(con: sqlite3.Connection, asset_id: int) -> dict[str, Any]:
    """删除前的准备：打包进回收站 + 清掉转写索引残留。

    调用方接着执行 ``DELETE FROM assets``（级联清掉其余派生表）。
    """
    trash_id = snapshot_asset(con, asset_id)
    fts = _delete_content_fts(con, asset_id)
    return {"trash_id": trash_id, "fts_removed": fts}


def invalidate_derived(con: sqlite3.Connection, asset_id: int) -> dict[str, int]:
    """清掉一个素材的派生数据（转写 / 向量 / 人脸 / 检测），让它回到「没处理过」。

    用在「文件内容变了」的时候：老内容的转写和向量留着，搜出来的台词就是错的。
    缩略图和帧集不用管 —— 它们按 sha256 存，``ensure_thumbs`` / ``ensure_frame_sets``
    自己会发现内容变了重新生成。
    """
    out: dict[str, int] = {}
    if _table_exists(con, "transcript_segments"):
        out["content_fts"] = _delete_content_fts(con, asset_id)
    for table in SNAPSHOT_TABLES:
        if not _table_exists(con, table):
            continue
        cur = con.execute(f"DELETE FROM {table} WHERE asset_id=?", (asset_id,))
        out[table] = cur.rowcount or 0
    return out


# ---------- 查询 ----------

def summary(con: sqlite3.Connection) -> dict[str, Any]:
    """回收站概况：几条、占多大、有几条现在能恢复。"""
    ensure_trash_schema(con)
    row = con.execute(
        "SELECT count(*), coalesce(sum(bytes), 0), min(deleted_at) FROM assets_trash"
    ).fetchone()
    return {
        "count": int(row[0]),
        "bytes": int(row[1]),
        "oldest": row[2],
        "restorable": len(find_restorable(con)),
    }


def find_restorable(con: sqlite3.Connection) -> list[dict[str, Any]]:
    """回收站里、现在又有同内容文件在库里的记录。

    同内容有多份（重复素材）时，认第一份（asset_id 最小的）。
    """
    ensure_trash_schema(con)
    rows = con.execute(
        "SELECT t.trash_id, t.sha256, t.path, t.deleted_at, t.bytes, "
        "       (SELECT min(a.asset_id) FROM assets a WHERE a.sha256=t.sha256) "
        "FROM assets_trash t WHERE t.declined=0 ORDER BY t.trash_id").fetchall()
    out: list[dict[str, Any]] = []
    for trash_id, sha, old_path, deleted_at, size, asset_id in rows:
        if asset_id is None:
            continue
        cur = con.execute("SELECT path FROM assets WHERE asset_id=?",
                          (asset_id,)).fetchone()
        out.append({
            "trash_id": int(trash_id), "asset_id": int(asset_id),
            "sha256": sha, "path": cur[0] if cur else "",
            "old_path": old_path, "deleted_at": deleted_at, "bytes": int(size),
        })
    return out


# ---------- 恢复 ----------

def _insert_rows(con: sqlite3.Connection, table: str, cols: list[str],
                 rows: list[list[Any]], asset_id: int,
                 *, skip: tuple[str, ...] = ()) -> int:
    """把快照里的行插回去（asset_id 换成新的，自增主键不带）。"""
    if not rows:
        return 0
    have = set(_columns(con, table))
    keep = [i for i, c in enumerate(cols)
            if c in have and c != "asset_id" and c not in skip]
    names = ["asset_id"] + [cols[i] for i in keep]
    sql = (f"INSERT OR REPLACE INTO {table}({', '.join(names)}) "
           f"VALUES({', '.join('?' * len(names))})")
    n = 0
    for raw in rows:
        values = [asset_id] + [_decode(raw[i]) for i in keep]
        con.execute(sql, values)
        n += 1
    return n


def _frames_match(con: sqlite3.Connection, asset_id: int,
                  snap: dict[str, Any] | None) -> bool:
    if not snap or not _table_exists(con, "frame_sets"):
        return False
    row = con.execute(
        "SELECT frame_count, tier, algo_ver FROM frame_sets WHERE asset_id=?",
        (asset_id,)).fetchone()
    if row is None:
        return False
    return (int(row[0]) == int(snap["count"]) and row[1] == snap["tier"]
            and int(row[2]) == int(snap["algo_ver"]))


def _reclustered_since(con: sqlite3.Connection, deleted_at: str) -> bool:
    """删除之后有没有重新聚过类 —— 有的话旧簇号已经作废。"""
    if not _table_exists(con, "face_cluster_meta"):
        return False
    row = con.execute("SELECT created_at FROM face_cluster_meta WHERE id=1").fetchone()
    return row is not None and str(row[0]) > str(deleted_at)


def restore(con: sqlite3.Connection, trash_id: int, asset_id: int) -> dict[str, Any]:
    """把回收站里的一条记录写回指定的素材。

    返回 ``{"asset_id", "path", "manual_tags", "transcript_segments",
           "frame_data": bool, "skipped_frame_data": bool, "faces_lost_person": n}``。

    ``skipped_frame_data=True`` = 新帧集跟删除时不一样，向量 / 人脸 / 检测没恢复。
    """
    ensure_trash_schema(con)
    t = con.execute(
        "SELECT trash_id, sha256, snapshot, deleted_at FROM assets_trash WHERE trash_id=?",
        (trash_id,)).fetchone()
    if t is None:
        raise TrashError(f"回收站里没有这条记录（trash_id={trash_id}）")
    a = con.execute("SELECT asset_id, sha256, path FROM assets WHERE asset_id=?",
                    (asset_id,)).fetchone()
    if a is None:
        raise TrashError(f"素材不存在（asset_id={asset_id}）")
    if a["sha256"] != t["sha256"]:
        raise TrashError("内容指纹对不上：这个素材不是当初被删掉的那一份")

    data = json.loads(zlib.decompress(t["snapshot"]).decode("utf-8"))
    if int(data.get("v") or 0) != SNAPSHOT_VERSION:
        raise TrashError(f"快照版本不认识：{data.get('v')}")

    # 延迟导入：mini_media_db / transcript 都要 import 回来，这里现用现取。
    from mini_media_db import set_manual_tag
    from transcript import fts_tokens_2gram

    own = not con.in_transaction
    if own:
        con.execute("BEGIN IMMEDIATE")
    try:
        stats: dict[str, Any] = {
            "asset_id": int(asset_id), "path": a["path"],
            "manual_tags": 0, "transcript_segments": 0,
            "frame_data": False, "skipped_frame_data": False,
            "faces_lost_person": 0,
        }

        # 1) 人工标签（按名字重建，tag 不在了就新建）。
        for tag in data.get("manual_tags") or []:
            set_manual_tag(con, asset_id, tag["name"], tag.get("note") or "")
            stats["manual_tags"] += 1

        # 2) 转写：先删后插（跟 write_transcript 一个套路）。
        if _table_exists(con, "transcript_segments"):
            _delete_content_fts(con, asset_id)
            con.execute("DELETE FROM transcript_segments WHERE asset_id=?", (asset_id,))
            con.execute("DELETE FROM transcript_runs WHERE asset_id=?", (asset_id,))
            snap = (data.get("tables") or {}).get("transcript_segments")
            if snap:
                cols = snap["cols"]
                text_i = cols.index("text")
                seg_col = cols.index("segment_id")
                for raw in snap["rows"]:
                    values = [asset_id if c == "asset_id" else _decode(raw[i])
                              for i, c in enumerate(cols) if i != seg_col]
                    names = [c for c in cols if c != "segment_id"]
                    cur = con.execute(
                        f"INSERT INTO transcript_segments({', '.join(names)}) "
                        f"VALUES({', '.join('?' * len(names))})", values)
                    con.execute("INSERT INTO content_fts(rowid, text) VALUES(?,?)",
                                (int(cur.lastrowid),
                                 fts_tokens_2gram(_decode(raw[text_i]))))
                    stats["transcript_segments"] += 1
            snap_runs = (data.get("tables") or {}).get("transcript_runs")
            if snap_runs:
                _insert_rows(con, "transcript_runs", snap_runs["cols"],
                             snap_runs["rows"], asset_id)

        # 3) 帧相关的数据：帧集得跟删除时一模一样才写回。
        if _frames_match(con, asset_id, data.get("frames")):
            stale_cluster = _reclustered_since(con, t["deleted_at"])
            persons = ({r[0] for r in con.execute("SELECT person_id FROM people_refs")}
                       if _table_exists(con, "people_refs") else set())
            for table in FRAME_TABLES:
                if not _table_exists(con, table):
                    continue
                con.execute(f"DELETE FROM {table} WHERE asset_id=?", (asset_id,))
                snap = (data.get("tables") or {}).get(table)
                if not snap:
                    continue
                cols, rows = snap["cols"], snap["rows"]
                if table == "face_detections":
                    for raw in rows:
                        row = {c: _decode(raw[i]) for i, c in enumerate(cols)}
                        pid = row.get("person_id")
                        if pid is not None and int(pid) not in persons:
                            # 这个人已经被删了 → 脸回到「其他」，不丢脸。
                            row["person_id"] = None
                            row["person_score"] = None
                            row["person_manual"] = 0
                            stats["faces_lost_person"] += 1
                        if stale_cluster:
                            row["cluster_id"] = None
                        _insert_rows(con, table, cols, [[row[c] for c in cols]],
                                     asset_id, skip=_AUTO_PK.get(table, ()))
                else:
                    _insert_rows(con, table, cols, rows, asset_id,
                                 skip=_AUTO_PK.get(table, ()))
            stats["frame_data"] = True
        else:
            stats["skipped_frame_data"] = True

        # 4) 恢复完就把回收站记录删掉（数据已经回到库里了）。
        con.execute("DELETE FROM assets_trash WHERE trash_id=?", (trash_id,))
        if own:
            con.execute("COMMIT")
    except Exception:
        if own and con.in_transaction:
            con.execute("ROLLBACK")
        raise
    return stats


def restore_all(con: sqlite3.Connection) -> dict[str, Any]:
    """把所有「现在能恢复」的记录一次恢复掉。"""
    items = find_restorable(con)
    restored: list[dict[str, Any]] = []
    errors: list[str] = []
    for it in items:
        try:
            restored.append(restore(con, it["trash_id"], it["asset_id"]))
        except (TrashError, sqlite3.Error) as exc:
            errors.append(f"{it['old_path']}: {exc}")
    return {
        "restored": len(restored), "assets": restored, "errors": errors,
        "skipped_frame_data": sum(1 for r in restored if r["skipped_frame_data"]),
    }


def decline(con: sqlite3.Connection, trash_ids: list[int] | None = None) -> int:
    """用户点了「不用了」：以后不再为这些记录提问。返回改了几条。"""
    ensure_trash_schema(con)
    if trash_ids is None:
        trash_ids = [it["trash_id"] for it in find_restorable(con)]
    n = 0
    for tid in trash_ids:
        cur = con.execute("UPDATE assets_trash SET declined=1 WHERE trash_id=?", (tid,))
        n += cur.rowcount or 0
    con.commit()
    return n


def empty(con: sqlite3.Connection) -> dict[str, int]:
    """清空回收站（不可恢复）。"""
    ensure_trash_schema(con)
    row = con.execute(
        "SELECT count(*), coalesce(sum(bytes), 0) FROM assets_trash").fetchone()
    con.execute("DELETE FROM assets_trash")
    con.commit()
    return {"removed": int(row[0]), "bytes": int(row[1])}


def expire_old(con: sqlite3.Connection, days: int = EXPIRE_DAYS) -> dict[str, int]:
    """删掉过期太久的回收站记录（默认 30 天）。

    为什么需要它（2026-12-07，用户定的）：
    回收站是**累加**的 —— 删一个素材多一条快照（实测 75~100 KB），
    以前**不会自动过期**，只有用户手动点「清空回收站」。
    删 100 个视频 ≈ 8 MB，删光一个 1224 素材的库 ≈ 100 MB。

    回收站解决的是「文件刚拷回来能一键恢复」——
    一个月了还没拷回来，这个备份基本没用了。

    ⚠️ **会 commit** —— 和 empty() / decline() 一致。
    调用点在扫描任务里（扫完、生成缩略图之前），
    那会儿刚好没有写事务；不提交的话 DELETE 会一直挂着写锁，
    后面 jobs 表的进度回写（可能是另一个连接）就「database is locked」。
    """
    ensure_trash_schema(con)
    if days <= 0:
        return {"removed": 0, "bytes": 0}
    # ⚠️ deleted_at 存的是 SQLite 的 datetime('now') —— **UTC**，
    #    格式 "YYYY-MM-DD HH:MM:SS"。
    #    所以阈值也得用 SQLite 自己算，不能拿本地时间比
    #    （本机时区是 UTC+8，差 8 小时会让边界附近的记录早删/晚删）。
    row = con.execute(
        "SELECT count(*), coalesce(sum(bytes), 0) FROM assets_trash "
        "WHERE deleted_at < datetime('now', ?)",
        (f"-{int(days)} days",)).fetchone()
    removed = int(row[0])
    if not removed:
        return {"removed": 0, "bytes": 0}
    con.execute(
        "DELETE FROM assets_trash WHERE deleted_at < datetime('now', ?)",
        (f"-{int(days)} days",))
    con.commit()
    return {"removed": removed, "bytes": int(row[1])}

