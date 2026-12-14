#!/usr/bin/env python3
"""阶段21：人脸的存储、聚类与查询。

这个模块负责：
  1. 建表（face_detections / face_runs）
  2. 把一次识别结果写进库
  3. 把「看起来是同一个人」的脸聚成簇
  4. 按簇（= 按人）查素材
  5. 读写 `people.json`（**簇的名字的唯一真相源**）

**只依赖标准库** —— 和 mini_media_db / transcript / vision / vectors 一个纪律。
模型推理在 face venv 里跑（face_worker.py），两边用 JSON 契约通信。

### 向量怎么存

每张脸一行，`embedding` 存 **float32 的 BLOB**（512 维 = 2048 字节），
而且存的是**归一化之后**的向量 —— 这样余弦相似度就是一次点积，
不用每次再算两个模长（聚类要算上百万次点积，这一步省一半）。

预计规模：19,000 张脸 × 2048 字节 ≈ **39 MB**。一次性读进内存没问题。

### ⚠️ 簇的名字存在哪：只在 `people.json` 里

`manual_tags` 那个教训（`asset_tags` 是派生数据、retag 会静默抹掉人工标签）
在这里同样适用：**簇号是算出来的，名字是人给的**。
算出来的东西随时可以重算，人给的东西丢了就找不回来 ——
所以名字只写 `people.json`（放在数据目录，跟着项目走），
库里**只存** `cluster_id`，不存 label。

两个地方都存 label 的话，迟早出现「库里叫测试人物A、json 里叫演员甲」，
而且不会有任何报错。
"""
from __future__ import annotations

import json
import math
import os
import sqlite3
from pathlib import Path
from typing import Any, Iterable

# 复用阶段19 的编解码 —— 不自己再写一份（重复的代码改一处漏一处）。
from vectors import decode_vec, decode_vec_b64, encode_vec, encode_vec_b64  # noqa: F401

# 识别算法的版本。换了模型 / 换了检测阈值 / 换了归一化方式就 +1，
# 旧结果自动失效重跑 —— 靠 face_runs 里的 algo_ver 比对。
ALGO_VER = 1

# 用的模型标识。写进每一行，换模型了能看出来。
DEFAULT_MODEL = "insightface-buffalo_l"

# ArcFace（w600k_r50）的嵌入维度。
FACE_DIM = 512

# 簇的算法版本。改了聚类策略就 +1 ——
# 重新聚类会**重排簇号**，簇号一变 `people.json` 里的名字就对不上了，
# 所以这个版本号是「要不要重新聚类」的判据（见 cluster_faces）。
CLUSTER_ALGO_VER = 1

# 判定「同一个人」的余弦**相似度**下限（不是距离）。
#
# ⚠️ 是相似度：两张脸的余弦 ≥ τ 才算同一个人。
#    0.30 是 ArcFace w600k_r50 上常用的同一身份门槛附近的值，
#    **试点要按实测调** —— 调松了不同人混成一簇，调严了同一人被拆成几簇。
DEFAULT_FACE_THRESHOLD = 0.30

# 合并两个簇时，交叉抽样成员的**平均**余弦要 ≥ 它。
#
# ⚠️ 为什么不能要求「每一对都 ≥ 0.30」（完全链接）：
#    试点实测，质心余弦 0.91 的两个簇没合上，因为交叉里有一对只有 0.20 ——
#    主体是同一个人，但某个簇里混进了一张模糊 / 侧脸 / 半张脸。
#    真人脸的数据就是有噪声的，簇里有一两张离群的太正常了。
DEFAULT_MERGE_MEAN = 0.45

# 合并时交叉抽样成员里**最小**的那个不能低于它。
# 这条是拦链式的：A 像 B、B 像 C、A 跟 C 完全不像，三个人平均下来有 0.46，
# 只看平均照样会被串成一簇。
DEFAULT_MERGE_FLOOR = 0.15

# 簇的元信息（阈值、算法版本）。只有一个 id=1 的行。
SCHEMA_SQL = """
-- 阶段21：每一帧里的每一张脸。
--
-- ⚠️ (asset_id, frame_idx, face_idx) 必须是 **UNIQUE** ——
--    没有它，INSERT OR REPLACE 退化成普通 INSERT，
--    重算同一个视频的脸会**越堆越多**（阶段19b 踩过这个坑）。
CREATE TABLE IF NOT EXISTS face_detections (
  asset_id   INTEGER NOT NULL REFERENCES assets(asset_id) ON DELETE CASCADE,
  frame_idx  INTEGER NOT NULL,      -- 帧集里的第几帧
  face_idx   INTEGER NOT NULL,      -- 这一帧里的第几张脸（按置信度从高到低）
  x1         REAL    NOT NULL,
  y1         REAL    NOT NULL,
  x2         REAL    NOT NULL,
  y2         REAL    NOT NULL,
  conf       REAL    NOT NULL DEFAULT 0,
  gender     TEXT    NOT NULL DEFAULT '',   -- 辅助显示，不参与聚类
  age        REAL,                           -- 辅助显示，不参与聚类
  embedding  BLOB    NOT NULL,      -- float32 数组，FACE_DIM 个，**已归一化**
  dim        INTEGER NOT NULL,
  model      TEXT    NOT NULL,
  algo_ver   INTEGER NOT NULL,
  cluster_id INTEGER,               -- 聚类后才有；NULL = 还没聚过
  created_at TEXT    NOT NULL DEFAULT (datetime('now')),
  UNIQUE (asset_id, frame_idx, face_idx)
);
CREATE INDEX IF NOT EXISTS idx_fd_asset   ON face_detections(asset_id, frame_idx);
CREATE INDEX IF NOT EXISTS idx_fd_cluster ON face_detections(cluster_id);

-- 阶段21：「这个视频识别过人脸了」的记录。
-- 跟 visual_runs / vector_runs 一个套路：光看 face_detections 分不清
-- 「还没识别过」和「识别过但一张脸都没有」。
CREATE TABLE IF NOT EXISTS face_runs (
  asset_id   INTEGER PRIMARY KEY REFERENCES assets(asset_id) ON DELETE CASCADE,
  sha256     TEXT    NOT NULL,   -- 识别时的内容身份
  model      TEXT    NOT NULL,
  algo_ver   INTEGER NOT NULL,
  f_tier     TEXT    NOT NULL DEFAULT 'standard',  -- 用**哪一档**的帧认的
  params     TEXT    NOT NULL DEFAULT '',          -- 识别参数签名（见 params_signature）
  created_at TEXT    NOT NULL DEFAULT (datetime('now'))
);

-- 阶段21：聚类是哪一版算法、用的什么阈值算出来的。
-- 只有一个 id=1 的行。簇号变了的话 `people.json` 的名字要跟着搬，
-- 所以这里记着「当前库里的簇号是哪个版本算的」。
CREATE TABLE IF NOT EXISTS face_cluster_meta (
  id         INTEGER PRIMARY KEY CHECK (id = 1),
  algo_ver   INTEGER NOT NULL,
  threshold  REAL    NOT NULL,
  n_clusters INTEGER NOT NULL,
  created_at TEXT    NOT NULL DEFAULT (datetime('now'))
);
"""


def ensure_face_schema(con: sqlite3.Connection) -> None:
    """确保人脸相关的表存在。"""
    con.executescript(SCHEMA_SQL)
    # 老表补列（跟 vectors.ensure_vector_schema 一个套路）
    have = {r[1] for r in con.execute("PRAGMA table_info(face_detections)")}
    for name, decl in (("gender", "TEXT NOT NULL DEFAULT ''"),
                       ("age", "REAL"),
                       ("cluster_id", "INTEGER"),
                       # 阶段21b：按参考照片归类。NULL = 「其他」组。
                       ("person_id", "INTEGER"),
                       ("person_score", "REAL"),
                       # 阶段21b：1 = 用户人工放进某个人的（「选择人物组」）——
                       # 换阈值 / 全部重算都不动它。
                       ("person_manual", "INTEGER NOT NULL DEFAULT 0")):
        if name not in have:
            con.execute(f"ALTER TABLE face_detections ADD COLUMN {name} {decl}")
    # 阶段21b：按人物查素材要靠这个索引（4 万行全表扫会很慢）。
    con.execute("CREATE INDEX IF NOT EXISTS idx_fd_person "
                "ON face_detections(person_id)")
    # ⚠️ face_runs 的 f_tier 是后补的列（阶段17 在检测上踩过「换档位没重算」的坑）。
    #    老库（阶段21 早期试点建的）没有这一列的话，plan() 会把它当成 'standard'。
    have_runs = {r[1] for r in con.execute("PRAGMA table_info(face_runs)")}
    for name, decl in (("f_tier", "TEXT NOT NULL DEFAULT 'standard'"),
                       ("params", "TEXT NOT NULL DEFAULT ''")):
        if name not in have_runs:
            con.execute(f"ALTER TABLE face_runs ADD COLUMN {name} {decl}")
    _ensure_unique(con, "face_detections", ("asset_id", "frame_idx", "face_idx"))
    con.commit()


def _ensure_unique(con: sqlite3.Connection, table: str,
                   cols: tuple[str, ...]) -> None:
    """保证 (cols) 唯一。

    ⚠️ **老表没有 UNIQUE 约束时**，CREATE TABLE IF NOT EXISTS 不会补上 ——
    所以这里显式建一个唯一索引。建之前先清重复行，否则 CREATE UNIQUE INDEX 直接报错。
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
        keep = con.execute(
            f"SELECT rowid FROM {table} WHERE {cols_sql}=? "
            f"ORDER BY created_at DESC, rowid DESC LIMIT 1",
            tuple(d[:-1])).fetchone()
        if keep is None:
            continue
        con.execute(f"DELETE FROM {table} WHERE {cols_sql}=? AND rowid<>?",
                    tuple(d[:-1]) + (keep[0],))
    con.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS {idx} ON {table} ({cols_sql})")


# ---------- 向量 ----------

def normalize(vec: Iterable[float]) -> list[float]:
    """归一化成单位向量。零向量原样返回（全 0）。

    存归一化后的向量 → 余弦相似度 = 一次点积。
    """
    vals = [float(v) for v in vec]
    n = math.sqrt(sum(v * v for v in vals))
    if n == 0.0:
        return vals
    return [v / n for v in vals]


def dot(a: list[float], b: list[float]) -> float:
    """点积。**要求两个向量都已归一化** —— 这时它就是余弦相似度。

    ⚠️ 用 sum(map(mul, ...)) 而不是循环 —— 聚类要算上百万次，
    实测这一种写法比朴素循环快一个数量级。
    """
    n = min(len(a), len(b))
    if n == 0:
        return 0.0
    return sum(map(_mul, a[:n], b[:n]))


def _mul(x: float, y: float) -> float:
    return x * y


# ---------- 写 ----------

def write_faces(con: sqlite3.Connection, asset_id: int,
                rows: list[dict[str, Any]], *, sha256: str = "",
                model: str = DEFAULT_MODEL, algo_ver: int = ALGO_VER,
                f_tier: str = "standard", params: str = "") -> dict[str, Any]:
    """把一个视频的所有脸写进库。返回 {"written", "skipped"}。

    rows 每项是 {"frame_idx": 0, "faces": [{"box":[x1,y1,x2,y2], "conf":0.9,
                                          "gender":"F", "age":30.0,
                                          "embedding":[...]}, ...]}。

    ⚠️ **先删后插**：这个视频旧的脸全删掉再写。
    靠 UNIQUE + INSERT OR REPLACE 只能覆盖「同一帧同一张脸」，
    换成另一套检测结果（脸数变少）时旧行会留下 —— 变成幽灵脸。

    ⚠️ **整个视频写在一个事务里** —— connect() 用 isolation_level=None（自动提交），
    不显式 BEGIN 的话每条 INSERT 都是一次写事务，跟别的任务并发会撞
    "database is locked"。
    """
    prepared: list[tuple] = []
    skipped = 0
    for r in rows:
        fidx = r.get("frame_idx")
        if fidx is None:
            skipped += 1
            continue
        faces = r.get("faces") or []
        for i, f in enumerate(faces):
            emb = f.get("embedding") or []
            box = f.get("box") or []
            if not emb or len(box) != 4:
                skipped += 1
                continue
            unit = normalize(emb)
            prepared.append((
                asset_id, int(fidx), i,
                float(box[0]), float(box[1]), float(box[2]), float(box[3]),
                float(f.get("conf") or 0.0),
                str(f.get("gender") or ""),
                (float(f["age"]) if f.get("age") is not None else None),
                encode_vec(unit), len(unit), model, algo_ver))

    try:
        con.execute("BEGIN IMMEDIATE")
    except sqlite3.Error:
        pass  # 已经在事务里了
    try:
        con.execute("DELETE FROM face_detections WHERE asset_id=?", (asset_id,))
        if prepared:
            con.executemany(
                "INSERT OR REPLACE INTO face_detections"
                "(asset_id, frame_idx, face_idx, x1, y1, x2, y2, conf, gender, age,"
                " embedding, dim, model, algo_ver) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", prepared)
        con.execute("COMMIT")
    except sqlite3.Error:
        try:
            con.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise

    record_run(con, asset_id, sha256=sha256, model=model, algo_ver=algo_ver,
               f_tier=f_tier, params=params)
    con.commit()
    return {"written": len(prepared), "skipped": skipped}


def record_run(con: sqlite3.Connection, asset_id: int, *, sha256: str = "",
               model: str = DEFAULT_MODEL, algo_ver: int = ALGO_VER,
               f_tier: str = "standard", params: str = "") -> None:
    """记一笔「这个视频识别过了」（**没识别出脸也要记**，不然每次重跑都白烧）。"""
    con.execute(
        "INSERT OR REPLACE INTO face_runs"
        "(asset_id, sha256, model, algo_ver, f_tier, params) VALUES(?,?,?,?,?,?)",
        (asset_id, sha256, model, algo_ver, f_tier, params))


def params_signature(det_size: int, conf: float, min_face: int) -> str:
    """识别参数的签名。

    ⚠️ 为什么要签名：改了 `min_face`（比如 32 → 24）之后，
    那些「已经识别过」的视频会被 plan() 跳过 —— 拿到的还是旧参数的结果，
    而且不会有任何报错。把参数写进 face_runs，plan() 就能发现「参数变了 → 重算」。

    格式故意写成能读的字符串：出问题时 `SELECT * FROM face_runs` 一眼能看出
    当初是用什么参数认的。
    """
    return f"det{det_size}/conf{conf:.2f}/min{min_face}"


def forget(con: sqlite3.Connection, asset_id: int) -> None:
    """忘掉一个视频的脸（重识别前先清干净）。"""
    con.execute("DELETE FROM face_detections WHERE asset_id=?", (asset_id,))
    con.execute("DELETE FROM face_runs WHERE asset_id=?", (asset_id,))
    con.commit()


# ---------- 读 ----------

def load_all_faces(con: sqlite3.Connection, *, model: str = DEFAULT_MODEL,
                   algo_ver: int = ALGO_VER) -> list[dict[str, Any]]:
    """把**所有**脸读进内存。返回 [{asset_id, frame_idx, face_idx, vec, cluster_id}, ...]。

    ⚠️ 1.9 万张脸 × 512 维 = 39 MB。读一次几百毫秒，
       聚类要反复用，所以一次读完。
    """
    rows = con.execute(
        "SELECT asset_id, frame_idx, face_idx, embedding, cluster_id "
        "FROM face_detections WHERE model=? AND algo_ver=? "
        "ORDER BY asset_id, frame_idx, face_idx",
        (model, algo_ver)).fetchall()
    return [{"asset_id": int(r[0]), "frame_idx": int(r[1]), "face_idx": int(r[2]),
             "vec": decode_vec(r[3]), "cluster_id": r[4]} for r in rows]


# ---------- 聚类 ----------

def cluster_faces(con: sqlite3.Connection, *,
                  threshold: float = DEFAULT_FACE_THRESHOLD,
                  merge_mean: float = DEFAULT_MERGE_MEAN,
                  merge_floor: float = DEFAULT_MERGE_FLOOR,
                  max_rounds: int = 4) -> dict[str, Any]:
    """把脸聚成「同一个人」的簇，把 cluster_id 写回库。

    算法（纯 Python，**不迭代分配**，每一步都只会减少冲突 → 必然收敛）：
      1. **leader 初始化**：按顺序扫一遍脸，每张脸跟已有簇的**代表脸**比点积，
         够像就归进去（还要跟簇里抽样成员都够像、且不撞同一帧），否则自己开新簇。
      2. **贪心合并**：质心最像的两个簇先合（并查集），但合并要过三关 ——
         质心 ≥ threshold、跟对方抽样成员**每一张**都 ≥ threshold、
         不撞同一帧。重复到没有可合并的。
      3. **拆同帧冲突**：同一个簇里若还有同一帧的两张脸（且不是重复检测），
         留下离质心最近的那张，其余拆出去当新簇。然后回到第 2 步。

    ### 为什么这么绕：三种错都要防

    - **链式**：A 像 B、B 像 C，但 A 跟 C 完全不像 —— 只看质心/代表脸会串成一簇。
      靠「跟抽样成员每一张都要像」（近似完全链接）拦住。
    - **同帧冲突**：同一帧里的两张脸落进同一个簇 —— 它们不可能是同一个人。
      靠第 3 步拦住（重复检测余弦 > 0.8 的除外）。
    - **震荡**：合并和重新分配用两套规则的话会来回拆合（实测：质心余弦 0.85 的
      两个簇被反复拆合，停在任意状态）。所以**不做「重新分配」**，
      合并和拆分用的是同一套条件。

    ### 已知取舍

    - **宁可拆，不可错合**。被拆开的人靠界面上的「合并所选」补回来；
      错合的人在这一版里拆不开（不做簇的拆分）。
    - 结果**依赖扫描顺序**（leader 是第一张脸）—— 同一批数据两次聚类结果一样
      （顺序固定），但换一批数据顺序会变。

    ⚠️ 为什么不做层次聚类：1.9 万张脸两两比 = 1.8 亿次点积，
    纯 Python 要**两个小时**。这里只比 K×N 次（K = 簇数，几百以内），实测几秒。

    ⚠️ **簇号会被重排**（按大小从 1 开始）。所以重新聚类前，
    `people.json` 里的名字要按「簇的成员重叠」搬过去 —— 见 remap_labels()。
    """
    faces = load_all_faces(con)
    if not faces:
        con.execute("DELETE FROM face_cluster_meta")
        con.commit()
        return {"faces": 0, "clusters": 0, "threshold": threshold,
                "algo_ver": CLUSTER_ALGO_VER}

    # ---- 第一步：leader 初始化（带抽样 + 同帧检查）----
    leaders: list[int] = []            # faces 的下标
    members: list[list[int]] = []      # 每个簇的成员下标
    in_frame: list[dict[tuple[int, int], list[int]]] = []
    for i, f in enumerate(faces):
        v = f["vec"]
        key = (f["asset_id"], f["frame_idx"])
        order = sorted(range(len(leaders)),
                       key=lambda k: -dot(v, faces[leaders[k]]["vec"]))[:3]
        placed = False
        for k in order:
            if dot(v, faces[leaders[k]]["vec"]) < threshold:
                continue
            if any(dot(v, faces[j]["vec"]) < threshold for j in _sample(members[k])):
                continue
            if any(dot(v, faces[j]["vec"]) < DUPLICATE_SIM
                   for j in in_frame[k].get(key, ())):
                continue
            members[k].append(i)
            in_frame[k].setdefault(key, []).append(i)
            placed = True
            break
        if not placed:
            leaders.append(i)
            members.append([i])
            in_frame.append({key: [i]})

    # ---- 第二、三步：合并 ↔ 拆同帧，到不再变化 ----
    for _ in range(max(1, max_rounds)):
        before = members
        members = _merge(faces, members, threshold,
                         merge_mean, merge_floor)
        members = _split_same_frame(faces, members)
        if members == before:
            break

    # ---- 簇号：按大小从大到小排，1 开始 ----
    members.sort(key=len, reverse=True)
    prepared = []
    for cid, m in enumerate(members, start=1):
        for i in m:
            f = faces[i]
            prepared.append((cid, f["asset_id"], f["frame_idx"], f["face_idx"]))

    try:
        con.execute("BEGIN IMMEDIATE")
    except sqlite3.Error:
        pass
    try:
        con.executemany(
            "UPDATE face_detections SET cluster_id=? "
            "WHERE asset_id=? AND frame_idx=? AND face_idx=?", prepared)
        con.execute("INSERT OR REPLACE INTO face_cluster_meta"
                    "(id, algo_ver, threshold, n_clusters) VALUES(1,?,?,?)",
                    (CLUSTER_ALGO_VER, threshold, len(members)))
        con.execute("COMMIT")
    except sqlite3.Error:
        try:
            con.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise

    sizes = [len(m) for m in members]
    return {"faces": len(faces), "clusters": len(members),
            "threshold": threshold, "algo_ver": CLUSTER_ALGO_VER,
            "largest": sizes[:10] if sizes else [],
            "singletons": sum(1 for s in sizes if s == 1)}


def _centroid(vecs: list[list[float]]) -> list[float]:
    """一组向量的平均方向（归一化）。空列表返回空向量。"""
    if not vecs:
        return []
    dim = len(vecs[0])
    acc = [0.0] * dim
    for v in vecs:
        for i in range(min(dim, len(v))):
            acc[i] += v[i]
    return normalize(acc)


# 判「跟簇里抽样的一批成员像不像」时抽几张。
# 8 张够了：真同一个人，8 张里最不像的那张也远高于阈值；
# 链式串进来的人，撞上核心成员的概率很高。
SAMPLE = 8

# 同一帧里的两张脸余弦高于它 → 当成重复检测（同一个人的脸被检了两次），不算冲突。
DUPLICATE_SIM = 0.8


def _sample(members: list[int], n: int = SAMPLE) -> list[int]:
    """从成员里**确定性地**等距抽 n 个（不随机 —— 同一批数据两次聚类结果要一样）。"""
    if len(members) <= n:
        return list(members)
    step = len(members) / n
    return [members[int(i * step)] for i in range(n)]


def _merge(faces: list[dict[str, Any]], members: list[list[int]],
           threshold: float, mean_threshold: float,
           floor: float) -> list[list[int]]:
    """贪心合并：质心最像的两个簇先合，但合并要过三关。

      1. 交叉抽样成员的平均余弦 ≥ mean_threshold（**平均链接**）
      2. 交叉抽样成员里**最小**的那个 ≥ floor（拦链式）
      3. 两个簇之间没有「同一帧的两张脸」（除非是重复检测）

    ### 为什么是「平均 + 下限」而不是「每一对都要像」

    实测（试点 10 个视频）：完全链接（每一对都要 ≥ 0.30）会被**一张 outliers 卡死** ——
    质心余弦 0.91 的两个簇没合上，因为交叉里有一对只有 0.20
    （主体是同一个人，但某个簇里混进了一张模糊 / 侧脸 / 半张脸）。
    真人脸的数据就是有噪声的，簇里有一两张离群的太正常了。

    而只看平均不看下限的话，A 像 B、B 像 C、A 跟 C 完全不像的三个人
    平均下来有 0.46，照样会被串成一簇。所以下限必须有。

    合并后的簇用并查集维护，后面的合并要跟**合并后**的全部成员比。
    """
    if len(members) < 2:
        return members
    cents = [_centroid([faces[i]["vec"] for i in m]) for m in members]
    pairs = []
    for a in range(len(cents)):
        for b in range(a + 1, len(cents)):
            s = dot(cents[a], cents[b])
            if s >= floor:
                pairs.append((s, a, b))
    if not pairs:
        return members
    pairs.sort(reverse=True)          # 最像的先合 —— 顺序固定，结果可复现

    parent = list(range(len(members)))
    group = {k: list(m) for k, m in enumerate(members)}
    # 每个簇里「某一帧已经有哪些脸」—— 用来查同帧冲突
    keys = {k: {(faces[j]["asset_id"], faces[j]["frame_idx"]): j for j in m}
            for k, m in enumerate(members)}

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for _s, a, b in pairs:
        ra, rb = find(a), find(b)
        if ra == rb:
            continue
        sa = [faces[j]["vec"] for j in _sample(group[ra])]
        sb = [faces[j]["vec"] for j in _sample(group[rb])]
        cross = [dot(x, y) for x in sa for y in sb]
        if not cross or min(cross) < floor:
            continue
        if sum(cross) / len(cross) < mean_threshold:
            continue
        # ⚠️ 同帧冲突也得在这儿查 —— 否则 _merge 刚合上，_split_same_frame
        #    下一轮又把它拆开，两个步骤来回震荡。
        clash = False
        for j in group[rb]:
            other = keys[ra].get((faces[j]["asset_id"], faces[j]["frame_idx"]))
            if other is not None and dot(faces[j]["vec"],
                                         faces[other]["vec"]) < DUPLICATE_SIM:
                clash = True
                break
        if clash:
            continue
        parent[rb] = ra
        group[ra].extend(group.pop(rb))
        keys[ra].update(keys.pop(rb))
    return [group[k] for k in sorted(group)]


def _split_same_frame(faces: list[dict[str, Any]],
                      members: list[list[int]]) -> list[list[int]]:
    """同一个簇里若还有同一帧的两张脸（且不是重复检测），拆开。

    同一帧里的两张脸不可能是同一个人 —— 除非是**重复检测**
    （同一张脸被检了两次，余弦 > DUPLICATE_SIM）。

    留下离质心最近的那张，其余拆出去当新簇（单张）。
    拆出去的簇下一轮 _merge 可以再跟别的簇合（但合不回原来那个 ——
    _merge 里有同帧冲突检查）。

    ⚠️ 为什么这个检查要在合并**之后**做：leader 初始化和合并都查了同帧冲突，
    但「合并」把两个簇拼起来之后才可能出现新的同帧组合。
    """
    out: list[list[int]] = []
    for m in members:
        cent = _centroid([faces[i]["vec"] for i in m])
        by_frame: dict[tuple[int, int], list[int]] = {}
        for i in m:
            by_frame.setdefault((faces[i]["asset_id"], faces[i]["frame_idx"]),
                                []).append(i)
        keep: list[int] = []
        extra: list[int] = []
        for _key, idxs in by_frame.items():
            if len(idxs) == 1:
                keep.append(idxs[0])
                continue
            # 这一帧里的脸两两比：> DUPLICATE_SIM 的当重复检测，一起留着
            best = max(idxs, key=lambda i: dot(faces[i]["vec"], cent))
            keep.append(best)
            for i in idxs:
                if i == best:
                    continue
                if all(dot(faces[i]["vec"], faces[j]["vec"]) >= DUPLICATE_SIM
                       for j in idxs if j != i):
                    keep.append(i)
                else:
                    extra.append(i)
        out.append(keep)
        out.extend([i] for i in extra)
    return out


def cluster_info(con: sqlite3.Connection) -> dict[str, Any] | None:
    """当前库里的簇是哪个版本、什么阈值算出来的。没有就返回 None。"""
    try:
        r = con.execute("SELECT algo_ver, threshold, n_clusters, created_at "
                        "FROM face_cluster_meta WHERE id=1").fetchone()
    except sqlite3.Error:
        return None
    if r is None:
        return None
    return {"algo_ver": int(r[0]), "threshold": float(r[1]),
            "n_clusters": int(r[2]), "created_at": r[3]}


# ---------- 按簇查素材 ----------

def frame_times(con: sqlite3.Connection,
                asset_ids: set[int]) -> dict[tuple[int, int], float]:
    """取每个素材每一帧的时刻（秒）。{ (asset_id, frame_idx): 秒 }。

    数据来自帧集表里的 meta_json —— 那是帧的权威来源。

    ⚠️ 以前 api.py 里有一份一样的 `_frame_times`（阶段19 写的）。
    两份一模一样的函数迟早改一处漏一处，所以现在只留这一份，
    api.py 直接调它。
    """
    out: dict[tuple[int, int], float] = {}
    if not asset_ids:
        return out
    marks = ",".join("?" * len(asset_ids))
    rows = con.execute(
        f"SELECT asset_id, meta_json FROM frame_sets WHERE asset_id IN ({marks})",
        tuple(asset_ids)).fetchall()
    for r in rows:
        meta = r[1]
        if not meta:
            continue
        try:
            frames = json.loads(meta).get("frames") or []
        except (ValueError, TypeError):
            continue
        for fr in frames:
            t = fr.get("t")
            if t is not None:
                out[(int(r[0]), int(fr.get("idx") or 0))] = float(t)
    return out


def cluster_assets(con: sqlite3.Connection, cluster_ids: Iterable[int], *,
                   limit: int = 200) -> list[dict[str, Any]]:
    """按簇（= 按人）查素材。**素材级**，返回按命中帧数从多到少排。

    每项 {"asset_id", "path", "sha256", "hits", "frames": [(frame_idx, face_idx, conf)]}。

    ⚠️ 多个簇一起传 = 「这些人**都**出镜的素材」（AND，不是 OR）。
       只传一个簇就是「这个人出镜的素材」。
    """
    ids = [int(c) for c in cluster_ids if c is not None]
    if not ids:
        return []
    marks = ",".join("?" * len(ids))
    rows = con.execute(
        "SELECT asset_id, frame_idx, face_idx, conf, cluster_id "
        "FROM face_detections WHERE cluster_id IN (" + marks + ") "
        "ORDER BY asset_id, frame_idx, face_idx", tuple(ids)).fetchall()

    by_asset: dict[int, list[tuple[int, int, float, int]]] = {}
    for aid, fidx, face_idx, conf, cid in rows:
        by_asset.setdefault(int(aid), []).append(
            (int(fidx), int(face_idx), float(conf or 0.0), int(cid)))

    out: list[dict[str, Any]] = []
    for aid, frames in by_asset.items():
        # AND：传了几个簇，这个素材就得几个簇都命中
        if len({f[3] for f in frames}) < len(ids):
            continue
        info = con.execute(
            "SELECT path, sha256 FROM assets WHERE asset_id=?", (aid,)).fetchone()
        if info is None:
            continue
        out.append({"asset_id": aid, "path": info[0], "sha256": info[1] or "",
                    "hits": len({f[0] for f in frames}),
                    "frames": [(f[0], f[1], f[2]) for f in frames]})
    out.sort(key=lambda d: (-d["hits"], d["asset_id"]))
    return out[:limit]


# ---------- people.json：簇的名字（唯一真相源） ----------

PEOPLE_FILENAME = "people.json"


def people_path(data_dir: Path | str) -> Path:
    return Path(data_dir) / PEOPLE_FILENAME


def load_people(data_dir: Path | str) -> dict[str, Any]:
    """读 people.json。没有 / 坏了都返回空骨架（不抛）。"""
    p = people_path(data_dir)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"thresholds": {}, "clusters": []}
    if not isinstance(data, dict):
        return {"thresholds": {}, "clusters": []}
    data.setdefault("thresholds", {})
    data.setdefault("clusters", [])
    return data


def save_people(data_dir: Path | str, data: dict[str, Any]) -> Path:
    """写 people.json（原子替换：先写临时文件再 rename）。"""
    p = people_path(data_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    tmp.replace(p)
    return p


def build_people(con: sqlite3.Connection, *, threshold: float,
                 samples_per_cluster: int = 3,
                 old: dict[str, Any] | None = None) -> dict[str, Any]:
    """按库里的簇生成 people.json 的内容。

    `old` 传进来是为了**保住已有的名字** —— 簇号没变就沿用，
    变了就按「成员重叠最多」搬（见 remap_labels）。

    每个簇带：
      - `samples`：代表帧（asset_id / frame_idx / t）—— 界面上的缩略图用
      - `dirs`：这个簇出现在哪些目录（按素材数从多到少，最多 8 个）——
        「跨几天」就靠它，一眼看出这个人是不是只出现在某一天
    """
    rows = con.execute(
        "SELECT cluster_id, asset_id, frame_idx, conf FROM face_detections "
        "WHERE cluster_id IS NOT NULL ORDER BY cluster_id, conf DESC").fetchall()
    by_cluster: dict[int, list[tuple[int, int, float]]] = {}
    for cid, aid, fidx, conf in rows:
        by_cluster.setdefault(int(cid), []).append((int(aid), int(fidx), float(conf or 0)))

    old_labels = {int(c["id"]): c.get("label", "")
                  for c in (old or {}).get("clusters", [])
                  if c.get("id") is not None}

    all_assets = {a for items in by_cluster.values() for a, _, _ in items}
    times = frame_times(con, all_assets)
    paths = {}
    if all_assets:
        marks = ",".join("?" * len(all_assets))
        paths = {int(r[0]): r[1] for r in con.execute(
            f"SELECT asset_id, path FROM assets WHERE asset_id IN ({marks})",
            tuple(all_assets))}

    clusters = []
    for cid in sorted(by_cluster):
        items = by_cluster[cid]
        samples = [{"asset_id": a, "frame_idx": f,
                    "t": times.get((a, f))}
                   for a, f, _ in items[:samples_per_cluster]]
        dirs: dict[str, int] = {}
        for a in {a for a, _, _ in items}:
            d = os.path.dirname(paths.get(a, "")) or "（根目录）"
            dirs[d] = dirs.get(d, 0) + 1
        top = sorted(dirs.items(), key=lambda kv: (-kv[1], kv[0]))[:8]
        clusters.append({
            "id": cid,
            "label": old_labels.get(cid, ""),
            "faces": len(items),
            "assets": len({a for a, _, _ in items}),
            "dirs": [{"name": d, "count": n} for d, n in top],
            "samples": samples,
        })
    return {"thresholds": {"face": threshold}, "clusters": clusters}


def merge_clusters(con: sqlite3.Connection, data_dir: Path | str, *,
                   into: int, others: Iterable[int]) -> dict[str, Any]:
    """把 `others` 这几个簇并进 `into`（界面上的「合并所选」）。

    ⚠️ 聚类难免把同一个人拆成两簇（跨天、换装、光照）——
    这个操作是**必须的**，因为这一版**不做簇的拆分**（要 face 级操作）。

    做法：库里把脸挪过去（一个事务），people.json 里删掉被并掉的簇、
    保留 `into` 的名字。`face_cluster_meta.n_clusters` 跟着改。
    """
    into = int(into)
    rest = [int(c) for c in others if int(c) != into]
    if not rest:
        return load_people(data_dir)
    marks = ",".join("?" * len(rest))
    try:
        con.execute("BEGIN IMMEDIATE")
    except sqlite3.Error:
        pass
    try:
        con.execute(f"UPDATE face_detections SET cluster_id=? "
                    f"WHERE cluster_id IN ({marks})", (into, *rest))
        n = con.execute("SELECT count(DISTINCT cluster_id) FROM face_detections "
                        "WHERE cluster_id IS NOT NULL").fetchone()[0]
        con.execute("UPDATE face_cluster_meta SET n_clusters=? WHERE id=1", (n,))
        con.execute("COMMIT")
    except sqlite3.Error:
        try:
            con.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise

    data = load_people(data_dir)
    gone = set(rest)
    data["clusters"] = [c for c in data.get("clusters", [])
                        if int(c.get("id", -1)) not in gone]
    # ⚠️ 刷新统计：合并后 `into` 的脸数 / 素材数 / 目录都变了，
    #    只删被并掉的簇会让 `into` 那一行留着旧数字。
    info = cluster_info(con)
    th = (info or {}).get("threshold") or DEFAULT_FACE_THRESHOLD
    data = build_people(con, threshold=th, old=data)
    save_people(data_dir, data)
    return data


def remap_labels(con_before: dict[int, set[tuple[int, int, int]]],
                 con_after: dict[int, set[tuple[int, int, int]]],
                 people: dict[str, Any]) -> dict[str, Any]:
    """重新聚类后，把名字搬到新的簇号上。

    con_before / con_after：{簇号: {(asset_id, frame_idx, face_idx), ...}}
    （重新聚类**前**和**后**各一份）。

    做法：每个旧簇的名字 → 找「成员重叠最多」的新簇。两个旧簇撞到同一个新簇时，
    保留成员多的那个名字（另一个的名字会丢，所以重新聚类后要人工看一眼）。
    """
    labels = {int(c["id"]): c.get("label", "")
              for c in people.get("clusters", []) if c.get("id") is not None}
    best: dict[int, tuple[int, str]] = {}   # 新簇 → (重叠数, 名字)
    for old_id, old_members in con_before.items():
        name = labels.get(old_id, "")
        if not name:
            continue
        for new_id, new_members in con_after.items():
            ov = len(old_members & new_members)
            if ov and (new_id not in best or ov > best[new_id][0]):
                best[new_id] = (ov, name)
    out = dict(people)
    out["clusters"] = [dict(c, label=(best.get(int(c["id"]), (0, ""))[1]
                                      or c.get("label", "")))
                       for c in people.get("clusters", [])]
    return out


def cluster_members(con: sqlite3.Connection) -> dict[int, set[tuple[int, int, int]]]:
    """{簇号: {(asset_id, frame_idx, face_idx), ...}}。给 remap_labels 用。"""
    out: dict[int, set[tuple[int, int, int]]] = {}
    for cid, aid, fidx, face_idx in con.execute(
            "SELECT cluster_id, asset_id, frame_idx, face_idx FROM face_detections "
            "WHERE cluster_id IS NOT NULL"):
        out.setdefault(int(cid), set()).add((int(aid), int(fidx), int(face_idx)))
    return out


def set_labels(data_dir: Path | str, mapping: dict[int, str]) -> dict[str, Any]:
    """按 {簇号: 名字} 改名，写回 people.json。返回改完的内容。"""
    data = load_people(data_dir)
    for c in data["clusters"]:
        cid = int(c.get("id", -1))
        if cid in mapping:
            c["label"] = str(mapping[cid]).strip()
    save_people(data_dir, data)
    return data


# ---------- 健康状况 ----------

def face_health(con: sqlite3.Connection) -> dict[str, Any]:
    """人脸库的健康状况（给界面上的状态行用）。"""

    def count(sql: str) -> int:
        try:
            return int(con.execute(sql).fetchone()[0] or 0)
        except sqlite3.Error:
            return 0

    info = cluster_info(con)
    return {
        "assets": count("SELECT count(*) FROM face_runs"),
        "faces": count("SELECT count(*) FROM face_detections"),
        "with_face_assets": count(
            "SELECT count(DISTINCT asset_id) FROM face_detections"),
        "clusters": count(
            "SELECT count(DISTINCT cluster_id) FROM face_detections "
            "WHERE cluster_id IS NOT NULL"),
        # ⚠️ 还没归类的脸。归类（聚类）是一整块事务，跑的过程中这个数 = 全部脸数，
        #    跑完才变成 0。界面上靠它把「归类还没跑完」和「这个人没出镜」分开说 ——
        #    否则用户搜不到人，只会看到一句「没有出镜的素材」，以为程序坏了。
        "unclustered": count(
            "SELECT count(*) FROM face_detections WHERE cluster_id IS NULL"),
        "model": DEFAULT_MODEL,
        "dim": FACE_DIM,
        "algo_ver": ALGO_VER,
        "cluster_algo_ver": CLUSTER_ALGO_VER,
        "threshold": (info or {}).get("threshold"),
    }
