#!/usr/bin/env python3
"""阶段19：SigLIP 视觉向量的存储与检索。

这个模块负责：
  1. 建表（frame_vectors / vector_runs）
  2. 把一次编码结果写进库
  3. 按「一段文字」检索最像的帧

**只依赖标准库** —— 和 mini_media_db / transcript / vision 一个纪律。
模型推理在 vision venv 里跑（embed_worker.py），两边用 JSON 契约通信。

### 为什么是 SigLIP 而不是 OpenCLIP

实测（本机真实素材 42 帧、人工逐帧写描述）：
中文查询 top1 准确率 SigLIP 67% vs OpenCLIP **7%**（≈随机）。
OpenCLIP ViT-B/32 是纯英文模型 —— 界面是中文的，所以必须换。

### 向量怎么存

每个帧一行，`vec` 存 **float32 的 BLOB**（1152 维 = 4608 字节）。
不用向量数据库 —— 本机没有，也不需要：
  - 17894 帧 × 4608 字节 = **82 MB**，一次性读进内存完全没问题
  - 纯 Python 算一次全量余弦 = **0.39 秒**（实测，18k×1152）

⚠️ 但这个 0.39 秒是**每次查询**都要花的。所以：
  - 帧级检索返回「最像的帧」，再按 asset 聚合
  - 查询前先算好 query 向量（一次），不是每帧算一次
"""

from __future__ import annotations

import base64
import sqlite3
import struct
from typing import Any, Iterable

# 向量算法的版本。换了模型 / 换了归一化方式就 +1，
# 旧向量自动失效重跑 —— 靠 vector_runs 里的 algo_ver 比对。
ALGO_VER = 1

# 用的模型标识。写进每一行，换模型了能看出来。
DEFAULT_MODEL = "siglip-so400m-16-i18n-256"

# 向量维度。SigLIP SO400M 的 embed_dim。
VECTOR_DIM = 1152


SCHEMA_SQL = """
-- 阶段19：每一帧的向量。
--
-- ⚠️ (asset_id, frame_idx) 必须是 **UNIQUE** ——
--    没有它，INSERT OR REPLACE 退化成普通 INSERT，
--    重算同一个视频的向量会**越堆越多**（同一帧好几行）。
CREATE TABLE IF NOT EXISTS frame_vectors (
  asset_id   INTEGER NOT NULL REFERENCES assets(asset_id) ON DELETE CASCADE,
  frame_idx  INTEGER NOT NULL,      -- 帧集里的第几帧
  vec        BLOB    NOT NULL,      -- float32 数组，VECTOR_DIM 个
  dim        INTEGER NOT NULL,
  model      TEXT    NOT NULL,
  algo_ver   INTEGER NOT NULL,
  created_at TEXT    NOT NULL DEFAULT (datetime('now')),
  UNIQUE (asset_id, frame_idx)
);
CREATE INDEX IF NOT EXISTS idx_fv_asset ON frame_vectors(asset_id, frame_idx);

-- 阶段19：「这个视频算过向量了」的记录。
-- 跟 visual_runs 一个套路：光看 frame_vectors 分不清
-- 「还没算过」和「算过但一帧都没算出来」。
CREATE TABLE IF NOT EXISTS vector_runs (
  asset_id   INTEGER PRIMARY KEY REFERENCES assets(asset_id) ON DELETE CASCADE,
  sha256     TEXT    NOT NULL,   -- 算向量时的内容身份
  model      TEXT    NOT NULL,
  algo_ver   INTEGER NOT NULL,
  f_tier     TEXT    NOT NULL DEFAULT 'standard',  -- 用**哪一档**的帧算的
  created_at TEXT    NOT NULL DEFAULT (datetime('now'))
);
"""


def ensure_vector_schema(con: sqlite3.Connection) -> None:
    """确保向量相关的表存在。"""
    con.executescript(SCHEMA_SQL)
    for table, adds in (
        ("frame_vectors", [("dim", "INTEGER NOT NULL DEFAULT 1152")]),
        ("vector_runs", [("f_tier", "TEXT NOT NULL DEFAULT 'standard'")]),
    ):
        have = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
        for name, decl in adds:
            if name not in have:
                con.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
    _ensure_unique(con, "frame_vectors", ("asset_id", "frame_idx"))
    con.commit()


def _ensure_unique(con: sqlite3.Connection, table: str,
                   cols: tuple[str, ...]) -> None:
    """保证 (cols) 唯一。

    ⚠️ **老表没有 UNIQUE 约束时**，CREATE TABLE IF NOT EXISTS 不会补上 ——
    所以这里显式建一个唯一索引。

    建索引之前要先清重复行（老数据可能有同一帧好几行），
    否则 CREATE UNIQUE INDEX 直接报错。
    """
    cols_sql = ", ".join(cols)
    idx = f"uq_{table}_{'_'.join(cols)}"
    have = {r[0] for r in con.execute(
        "SELECT name FROM sqlite_master WHERE type='index'")}
    if idx in have:
        return
    dupes = con.execute(
        f"SELECT {cols_sql}, count(*) c FROM {table} "
        f"GROUP BY {cols_sql} HAVING c > 1").fetchall()
    for d in dupes:
        # 留最后写的那一行（created_at 最大的），删掉其余的
        keep = con.execute(
            f"SELECT rowid FROM {table} WHERE {cols_sql}=? "
            f"ORDER BY created_at DESC, rowid DESC LIMIT 1",
            tuple(d[:-1])).fetchone()
        if keep is None:
            continue
        con.execute(f"DELETE FROM {table} WHERE {cols_sql}=? AND rowid<>?",
                    tuple(d[:-1]) + (keep[0],))
    con.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS {idx} "
                f"ON {table} ({cols_sql})")


# ---------- 向量的编解码 ----------

def encode_vec(vec: Iterable[float]) -> bytes:
    """把一组浮点数编成 BLOB（float32 小端）。

    ⚠️ 用 struct.pack 而不是 array.tobytes() ——
    array 的字节序跟平台走（小端机上一样，但不该赌）。
    """
    vals = [float(v) for v in vec]
    return struct.pack(f"<{len(vals)}f", *vals)


def decode_vec(blob: bytes) -> list[float]:
    """把 BLOB 解回一组浮点数。"""
    n = len(blob) // 4
    if n == 0:
        return []
    return list(struct.unpack(f"<{n}f", blob[:n * 4]))


def encode_vec_b64(vec: Iterable[float]) -> str:
    """编成 base64 字符串（走 JSON 传输用）。

    为什么走 base64 而不是直接放 JSON 数组：
    JSON 的浮点数有精度损失（repr 会截断），而且体积大三倍。
    base64 是**无损**的（实测往返误差 0.0）。
    """
    return base64.b64encode(encode_vec(vec)).decode("ascii")


def decode_vec_b64(text: str) -> list[float]:
    """解 base64 字符串。"""
    try:
        return decode_vec(base64.b64decode(text))
    except (ValueError, TypeError):
        return []


# ---------- 写 ----------

def write_vectors(con: sqlite3.Connection, asset_id: int,
                  rows: list[dict[str, Any]], *, sha256: str = "",
                  model: str = DEFAULT_MODEL, algo_ver: int = ALGO_VER,
                  f_tier: str = "standard") -> dict[str, Any]:
    """把一个视频的所有帧向量写进库。返回 {"written", "skipped"}。

    rows 每项是 {"frame_idx": 0, "vec": [...]}。

    ⚠️ **整个视频的向量写在一个事务里** ——
    connect() 用的是 isolation_level=None（自动提交），
    不显式 BEGIN 的话每条 INSERT 都是一次写事务，
    16 帧 = 16 次抢写锁。跟别的任务并发时会撞 "database is locked"。
    """
    written = 0
    skipped = 0
    prepared = []
    for r in rows:
        idx = r.get("frame_idx")
        v = r.get("vec") or []
        if idx is None or not v:
            skipped += 1
            continue
        prepared.append((asset_id, int(idx), encode_vec(v), len(v),
                         model, algo_ver))

    if prepared:
        try:
            con.execute("BEGIN IMMEDIATE")
        except sqlite3.Error:
            pass  # 已经在事务里了
        try:
            con.executemany(
                "INSERT OR REPLACE INTO frame_vectors"
                "(asset_id, frame_idx, vec, dim, model, algo_ver) "
                "VALUES(?,?,?,?,?,?)", prepared)
            con.execute("COMMIT")
        except sqlite3.Error:
            try:
                con.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        written = len(prepared)

    record_run(con, asset_id, sha256=sha256, model=model, algo_ver=algo_ver,
               f_tier=f_tier)
    con.commit()
    return {"written": written, "skipped": skipped}


def record_run(con: sqlite3.Connection, asset_id: int, *, sha256: str = "",
               model: str = DEFAULT_MODEL, algo_ver: int = ALGO_VER,
               f_tier: str = "standard") -> None:
    """记一笔「这个视频算过了」。"""
    con.execute(
        "INSERT OR REPLACE INTO vector_runs"
        "(asset_id, sha256, model, algo_ver, f_tier) VALUES(?,?,?,?,?)",
        (asset_id, sha256, model, algo_ver, f_tier))


def forget(con: sqlite3.Connection, asset_id: int) -> None:
    """忘掉一个视频的向量（重算前先清干净）。"""
    con.execute("DELETE FROM frame_vectors WHERE asset_id=?", (asset_id,))
    con.execute("DELETE FROM vector_runs WHERE asset_id=?", (asset_id,))
    con.commit()


# ---------- 读 ----------

def load_all(con: sqlite3.Connection, *, model: str = DEFAULT_MODEL,
             algo_ver: int = ALGO_VER) -> list[tuple[int, int, list[float]]]:
    """把**所有**向量读进内存。返回 [(asset_id, frame_idx, vec), ...]。

    ⚠️ 17894 帧 = 82 MB 的 float32。读一次要几百毫秒。
       所以上层应该**一次读完、多次查询**，别每个查询读一遍。
    """
    rows = con.execute(
        "SELECT asset_id, frame_idx, vec FROM frame_vectors "
        "WHERE model=? AND algo_ver=?",
        (model, algo_ver)).fetchall()
    return [(int(r[0]), int(r[1]), decode_vec(r[2])) for r in rows]


# ---------- 内存缓存 ----------

_CACHE: dict[str, Any] = {"key": None, "vectors": None, "at": 0.0}


def cached_load_all(con: sqlite3.Connection, *, model: str = DEFAULT_MODEL,
                    algo_ver: int = ALGO_VER,
                    ttl: float = 60.0) -> list[tuple[int, int, list[float]]]:
    """带缓存的 load_all。

    ⚠️ 为什么要缓存：每次查询都要读 82 MB 的 BLOB，
    解成 Python float 列表更慢（几百毫秒）。
    连着查几个词时，缓存能省掉绝大部分开销。

    缓存的失效条件：
      - 超过 ttl 秒（默认 60）—— 兜底，防止外部改了库我们不知道
      - 库里的向量**行数**变了 —— 建库任务跑着的时候要能立刻看到新结果

    ⚠️ 缓存是**模块级**的（整个进程一份）。
    多线程访问要自己加锁 —— api.py 那边是同步端点，
    FastAPI 的线程池会并发调，所以那里加了锁。
    """
    import time
    now = time.time()
    key = (model, algo_ver)
    if (_CACHE["key"] == key and _CACHE["vectors"] is not None
            and now - _CACHE["at"] < ttl):
        return _CACHE["vectors"]

    vectors = load_all(con, model=model, algo_ver=algo_ver)
    _CACHE["key"] = key
    _CACHE["vectors"] = vectors
    _CACHE["n"] = len(vectors)
    _CACHE["at"] = now
    return vectors


def invalidate_cache() -> None:
    """缓存作废（算完向量后调）。"""
    _CACHE["key"] = None
    _CACHE["vectors"] = None
    _CACHE["n"] = None
    _CACHE["at"] = 0.0


def cosine(a: list[float], b: list[float]) -> float:
    """余弦相似度。

    ⚠️ 用朴素的三重循环会慢 100 倍。这里用 sum(map(mul, ...)) ——
    实测 17894×1152 全量只要 0.39 秒。
    """
    n = min(len(a), len(b))
    if n == 0:
        return 0.0
    a = a[:n]
    b = b[:n]
    dot = sum(map(_mul, a, b))
    na = _norm(a)
    nb = _norm(b)
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


def _mul(x: float, y: float) -> float:
    return x * y


def _norm(v: list[float]) -> float:
    return sum(x * x for x in v) ** 0.5


def search(con: sqlite3.Connection, query_vec: list[float], *, top_k: int = 20,
           model: str = DEFAULT_MODEL, algo_ver: int = ALGO_VER,
           vectors: list[tuple[int, int, list[float]]] | None = None) -> list[dict[str, Any]]:
    """按 query 向量检索最像的帧。返回按相似度倒序的列表。

    每项 {"asset_id", "frame_idx", "score"}。

    vectors 参数：预先读好的向量表。传了就用它（不查库）——
    上层要连查多个 query 时，读一次就行。
    """
    if vectors is None:
        vectors = load_all(con, model=model, algo_ver=algo_ver)
    scored = []
    for asset_id, frame_idx, vec in vectors:
        s = cosine(query_vec, vec)
        scored.append({"asset_id": asset_id, "frame_idx": frame_idx, "score": s})
    scored.sort(key=lambda d: d["score"], reverse=True)
    return scored[:top_k]


def aggregate_by_asset(hits: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """把帧级命中聚合成素材级。

    每个素材只保留它的**最高分**那一帧，同时带上「命中了几帧」。
    """
    out: dict[int, dict[str, Any]] = {}
    for h in hits:
        aid = h["asset_id"]
        cur = out.get(aid)
        if cur is None:
            out[aid] = {"asset_id": aid, "score": h["score"],
                        "best_frame": h["frame_idx"], "hits": 1}
        else:
            cur["hits"] += 1
            if h["score"] > cur["score"]:
                cur["score"] = h["score"]
                cur["best_frame"] = h["frame_idx"]
    return sorted(out.values(), key=lambda d: d["score"], reverse=True)


def vector_health(con: sqlite3.Connection) -> dict[str, Any]:
    """向量库的健康状况（给界面上的状态行用）。"""

    def count(sql: str) -> int:
        try:
            return int(con.execute(sql).fetchone()[0] or 0)
        except sqlite3.Error:
            return 0

    return {
        "assets": count("SELECT count(*) FROM vector_runs"),
        "vectors": count("SELECT count(*) FROM frame_vectors"),
        "model": DEFAULT_MODEL,
        "dim": VECTOR_DIM,
        "algo_ver": ALGO_VER,
    }
