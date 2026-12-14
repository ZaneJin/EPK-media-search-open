#!/usr/bin/env python3
"""阶段21b：参考人物（用户上传的肖像照片）—— 存储层。

**只依赖标准库**（跟 faces.py / vectors.py 一个纪律）。
模型推理在 face venv 里跑，编排（调 worker）在 face_pipeline.py。

### 这一层管什么

  1. 两张表：`people_refs`（人物）+ `people_ref_photos`（照片和它的特征）
  2. 照片文件存在数据目录里（`<数据目录>/people_refs/<人物号>/<照片号>.<ext>`）
  3. 照片入库的三种结局：成功 / 待选脸（多张脸，等用户点选）/ 拒收
  4. 人物原型（照片特征的平均方向）和离群照片检查

### 归类（把脸分给人物）在哪

`assign()` / `unassign_person()` 在同一个文件里 —— 它们也只是「读特征、算点积、
写回 person_id」，全是标准库能做的事。真正要模型的是**给照片提特征**，
那一步在 face_pipeline.py 里调 worker。

### ⚠️ 照片是敏感个人信息

- 只存本地数据目录，不上传任何服务
- 删人物时照片文件一起删
- 日志 / 异常信息里不写照片内容（只写文件名和尺寸）
"""
from __future__ import annotations

import hashlib
import itertools
import os
import sqlite3
from pathlib import Path
from typing import Any, Iterable

import faces as fc

# 默认阈值：一张脸跟人物原型的余弦 ≥ 它才算这个人。
# 起步值 0.35，之后按相似度分布校准（见 calibrate 的说明）。
DEFAULT_REF_THRESHOLD = 0.35

# 阈值档位 —— 界面上的「粗略 / 标准 / 精细」。
#
# 真实库实测（2026-12-06，43860 张脸、两个人物，各 3–5 张参考照片）：
#   同一个人：分数中位 0.59–0.60，p5 0.38–0.40
#   不像的人：p99 0.22–0.25，p99.9 0.33–0.34
# 分布是连续的、没有明显的谷底，所以三档只是「宁可多 / 平衡 / 宁可少」：
#   粗略 0.30  多收约 6–8% 的脸，代价是可能混进长得像的人（p99 附近）
#   标准 0.35  默认。漏掉的和混进的都少
#   精细 0.42  只收很像的。会漏掉约 10–14% 换妆造 / 侧脸 / 遮挡的镜头
# 用户也可以直接填任意数值（不在这三档里的就是「自定义」）。
THRESHOLD_PRESETS: dict[str, float] = {
    "rough": 0.30,
    "standard": DEFAULT_REF_THRESHOLD,
    "fine": 0.42,
}
PRESET_LABELS: dict[str, str] = {"rough": "粗略", "standard": "标准", "fine": "精细"}


def preset_threshold(name: str) -> float:
    """档位名 → 阈值。未知档位抛 PeopleRefError。"""
    key = (name or "").strip()
    if key not in THRESHOLD_PRESETS:
        raise PeopleRefError(
            f"没有这个档位：{name}（可选 {' / '.join(THRESHOLD_PRESETS)}）")
    return THRESHOLD_PRESETS[key]


def preset_of(threshold: float | None) -> str | None:
    """这个阈值属于哪一档；不是任何一档（用户自己填的）返回 None。"""
    if threshold is None:
        return None
    for key, v in THRESHOLD_PRESETS.items():
        if abs(float(threshold) - v) < 1e-9:
            return key
    return None

# 选中的参考脸宽度下限（像素）。太小的脸算出来的特征是噪声。
MIN_REF_FACE = 64

# 离群照片：一张照片跟「这个人其他几张的平均」低于它，就提醒用户确认。
OUTLIER_SIM = 0.20

REFS_DIRNAME = "people_refs"
ALLOWED_EXTS = {".jpg", ".jpeg", ".png", ".webp"}


class PeopleRefError(Exception):
    """参考人物相关的操作错误（重名、没这个人、脸太小……）。"""


SCHEMA_SQL = """
-- 阶段21b：一个参考人物 = 用户给的一个名字 + 几张照片 + 一个阈值。
CREATE TABLE IF NOT EXISTS people_refs (
  person_id  INTEGER PRIMARY KEY AUTOINCREMENT,
  name       TEXT    NOT NULL UNIQUE,
  threshold  REAL,                      -- NULL = 用默认阈值
  created_at TEXT    NOT NULL DEFAULT (datetime('now')),
  updated_at TEXT    NOT NULL DEFAULT (datetime('now'))
);

-- 阶段21b：一张参考照片。embedding 为 NULL = 「待选脸」（图里有多张脸，
-- 用户还没点选哪张是他）。face_index 记下选的是第几张。
CREATE TABLE IF NOT EXISTS people_ref_photos (
  photo_id   INTEGER PRIMARY KEY AUTOINCREMENT,
  person_id  INTEGER NOT NULL REFERENCES people_refs(person_id) ON DELETE CASCADE,
  path       TEXT    NOT NULL,          -- 相对数据目录
  sha256     TEXT    NOT NULL,
  embedding  BLOB,
  dim        INTEGER,
  model      TEXT    NOT NULL DEFAULT '',
  algo_ver   INTEGER NOT NULL DEFAULT 0,
  face_index INTEGER,
  x1 REAL, y1 REAL, x2 REAL, y2 REAL,
  conf       REAL,
  n_faces    INTEGER NOT NULL DEFAULT 0,
  created_at TEXT    NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_prp_person ON people_ref_photos(person_id);
"""


def ensure_schema(con: sqlite3.Connection) -> None:
    """建表（幂等）。另外确保 `face_detections` 有 `person_id` / `person_score` /
    `person_manual` 三列。"""
    con.executescript(SCHEMA_SQL)
    # faces.ensure_face_schema 里已经加了这两列；这里再调一次是因为
    # 有人可能只 import 了本模块（单独跑测试 / 单独跑命令）。
    fc.ensure_face_schema(con)
    con.commit()


# ---------- 路径 ----------

def refs_dir(data_dir: Path | str) -> Path:
    return Path(data_dir) / REFS_DIRNAME


def photo_abs_path(data_dir: Path | str, rel: str) -> Path:
    """库里存的是相对数据目录的路径（换盘 / 换机器不用改库）。"""
    return Path(data_dir) / rel


def _safe_ext(filename: str) -> str:
    ext = os.path.splitext(filename or "")[1].lower()
    if ext not in ALLOWED_EXTS:
        raise PeopleRefError(
            f"不支持的图片格式 {ext or '（没有扩展名）'}，"
            f"请用 {' / '.join(sorted(ALLOWED_EXTS))}")
    return ext


# ---------- 人物：增删改查 ----------

def create_person(con: sqlite3.Connection, name: str, *,
                  threshold: float | None = None) -> int:
    """新建一个参考人物。名字不能空、不能重复。返回 person_id。"""
    name = (name or "").strip()
    if not name:
        raise PeopleRefError("名字不能为空")
    if threshold is not None and not (0.0 < float(threshold) < 1.0):
        raise PeopleRefError("阈值要在 0 到 1 之间")
    if find_person(con, name) is not None:
        raise PeopleRefError(
            f"已经有一个人叫「{name}」了 —— 想加照片的话用「补照片」")
    cur = con.execute(
        "INSERT INTO people_refs(name, threshold) VALUES(?,?)",
        (name, threshold))
    con.commit()
    return int(cur.lastrowid)


def find_person(con: sqlite3.Connection, name: str) -> int | None:
    r = con.execute("SELECT person_id FROM people_refs WHERE name=?",
                    ((name or "").strip(),)).fetchone()
    return int(r[0]) if r else None


def get_person(con: sqlite3.Connection, person_id: int) -> dict[str, Any] | None:
    r = con.execute(
        "SELECT person_id, name, threshold, created_at, updated_at "
        "FROM people_refs WHERE person_id=?", (int(person_id),)).fetchone()
    if r is None:
        return None
    return {"person_id": int(r[0]), "name": r[1],
            "threshold": (float(r[2]) if r[2] is not None else None),
            "created_at": r[3], "updated_at": r[4]}


def require_person(con: sqlite3.Connection, person_id: int) -> dict[str, Any]:
    p = get_person(con, person_id)
    if p is None:
        raise PeopleRefError(f"没有这个人（person_id={person_id}）")
    return p


def list_persons(con: sqlite3.Connection) -> list[dict[str, Any]]:
    """所有参考人物，带照片数（已入库 / 待选脸）。"""
    rows = con.execute(
        "SELECT p.person_id, p.name, p.threshold, "
        "       count(ph.photo_id) AS n, "
        "       sum(CASE WHEN ph.embedding IS NOT NULL THEN 1 ELSE 0 END) AS ready "
        "FROM people_refs p LEFT JOIN people_ref_photos ph "
        "     ON ph.person_id = p.person_id "
        "GROUP BY p.person_id ORDER BY p.person_id").fetchall()
    out = []
    for r in rows:
        n = int(r[3] or 0)
        ready = int(r[4] or 0)
        out.append({"person_id": int(r[0]), "name": r[1],
                    "threshold": (float(r[2]) if r[2] is not None else None),
                    "photos": n, "ready": ready, "pending": n - ready})
    return out


def rename_person(con: sqlite3.Connection, person_id: int, name: str) -> None:
    name = (name or "").strip()
    if not name:
        raise PeopleRefError("名字不能为空")
    other = find_person(con, name)
    if other is not None and other != int(person_id):
        raise PeopleRefError(f"已经有一个人叫「{name}」了")
    require_person(con, person_id)
    con.execute("UPDATE people_refs SET name=?, updated_at=datetime('now') "
                "WHERE person_id=?", (name, int(person_id)))
    con.commit()


def set_threshold(con: sqlite3.Connection, person_id: int,
                  threshold: float | None) -> None:
    if threshold is not None and not (0.0 < float(threshold) < 1.0):
        raise PeopleRefError("阈值要在 0 到 1 之间")
    require_person(con, person_id)
    con.execute("UPDATE people_refs SET threshold=?, updated_at=datetime('now') "
                "WHERE person_id=?", (threshold, int(person_id)))
    con.commit()


def effective_threshold(person: dict[str, Any]) -> float:
    th = person.get("threshold")
    return float(th) if th is not None else DEFAULT_REF_THRESHOLD


# ---------- 照片 ----------

def person_photos(con: sqlite3.Connection, person_id: int, *,
                  ready_only: bool = False) -> list[dict[str, Any]]:
    sql = ("SELECT photo_id, person_id, path, sha256, embedding, dim, model, "
           "algo_ver, face_index, x1, y1, x2, y2, conf, n_faces, created_at "
           "FROM people_ref_photos WHERE person_id=?")
    if ready_only:
        sql += " AND embedding IS NOT NULL"
    sql += " ORDER BY photo_id"
    rows = con.execute(sql, (int(person_id),)).fetchall()
    out = []
    for r in rows:
        out.append({
            "photo_id": int(r[0]), "person_id": int(r[1]), "path": r[2],
            "sha256": r[3], "embedding": r[4], "dim": r[5], "model": r[6],
            "algo_ver": int(r[7]), "face_index": r[8],
            "box": ([float(r[9]), float(r[10]), float(r[11]), float(r[12])]
                    if r[9] is not None else None),
            "conf": (float(r[13]) if r[13] is not None else None),
            "n_faces": int(r[14] or 0), "created_at": r[15],
        })
    return out


def add_photo(con: sqlite3.Connection, data_dir: Path | str, person_id: int,
              filename: str, raw: bytes, faces: list[dict[str, Any]], *,
              model: str = fc.DEFAULT_MODEL,
              algo_ver: int = fc.ALGO_VER) -> dict[str, Any]:
    """把一张参考照片存下来。

    `faces` 是 worker 对这张图检出的脸（每项 `box` / `conf` / `width` /
    `height`，可能带 `embedding_b64`）。

    三种结局：
      - 0 张脸           → 抛 PeopleRefError（不存文件、不存行）
      - 1 张脸且带特征   → 入库，`status="ok"`
      - ≥ 2 张脸 / 没带特征 → 先存行，`embedding` 留空，`status="pick"`（待选脸）

    返回 `{"photo_id", "status", "faces": [公开信息（不含特征）]}`。
    """
    require_person(con, person_id)
    ext = _safe_ext(filename)
    sha = hashlib.sha256(raw).hexdigest()
    dup = con.execute(
        "SELECT photo_id FROM people_ref_photos "
        "WHERE person_id=? AND sha256=?", (int(person_id), sha)).fetchone()
    if dup is not None:
        raise PeopleRefError("这张照片已经传过了")
    if not faces:
        raise PeopleRefError("这张图里没找到人脸")

    # 先插行拿到 photo_id（文件名要用它），再写文件，最后回填 path。
    cur = con.execute(
        "INSERT INTO people_ref_photos(person_id, path, sha256, model, algo_ver, "
        "n_faces) VALUES(?,?,?,?,?,?)",
        (int(person_id), "", sha, model, int(algo_ver), len(faces)))
    photo_id = int(cur.lastrowid)
    rel = f"{REFS_DIRNAME}/{int(person_id)}/{photo_id}{ext}"
    target = photo_abs_path(data_dir, rel)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_bytes(raw)
    tmp.replace(target)

    status = "pick"
    one = faces[0] if len(faces) == 1 else None
    if one is not None and one.get("embedding_b64"):
        _store_face(con, photo_id, 0, one)
        status = "ok"
    con.execute("UPDATE people_ref_photos SET path=? WHERE photo_id=?",
                (rel, photo_id))
    con.commit()
    return {"photo_id": photo_id, "status": status,
            "faces": [public_face(f) for f in faces]}


def public_face(f: dict[str, Any]) -> dict[str, Any]:
    """给界面用的脸信息 —— **不带特征向量**。"""
    return {"index": int(f.get("index") or 0),
            "box": [float(v) for v in (f.get("box") or [])],
            "conf": float(f.get("conf") or 0.0),
            "width": float(f.get("width") or 0.0),
            "height": float(f.get("height") or 0.0)}


def _store_face(con: sqlite3.Connection, photo_id: int, index: int,
                face: dict[str, Any]) -> None:
    """把选中的那张脸的特征（归一化后）写进照片行。"""
    emb = fc.decode_vec_b64(str(face.get("embedding_b64") or ""))
    if not emb:
        raise PeopleRefError("这张脸没有特征（worker 没算出来）")
    unit = fc.normalize(emb)
    box = [float(v) for v in (face.get("box") or [0, 0, 0, 0])]
    con.execute(
        "UPDATE people_ref_photos SET embedding=?, dim=?, face_index=?, "
        "x1=?, y1=?, x2=?, y2=?, conf=? WHERE photo_id=?",
        (fc.encode_vec(unit), len(unit), int(index),
         box[0], box[1], box[2], box[3], float(face.get("conf") or 0.0),
         int(photo_id)))


def pick_face(con: sqlite3.Connection, photo_id: int, index: int,
              face: dict[str, Any]) -> dict[str, Any]:
    """多张脸的照片：用户点选了第 `index` 张 → 把它的特征存进去。

    `face` 是 worker 重新对这张图算出来的第 index 张脸（带 `embedding_b64`）。
    """
    row = con.execute(
        "SELECT person_id, embedding, n_faces FROM people_ref_photos "
        "WHERE photo_id=?", (int(photo_id),)).fetchone()
    if row is None:
        raise PeopleRefError(f"没有这张照片（photo_id={photo_id}）")
    if row[1] is not None:
        raise PeopleRefError("这张照片已经选好脸了")
    if int(index) < 0 or int(index) >= int(row[2] or 0):
        raise PeopleRefError(f"这张图里没有第 {index} 张脸（共 {row[2]} 张）")
    if float(face.get("width") or 0.0) < MIN_REF_FACE:
        raise PeopleRefError(
            f"这张脸太小（宽 {face.get('width')} 像素，至少要 {MIN_REF_FACE}）—— "
            "换一张，或者换一帧脸更大的")
    _store_face(con, photo_id, int(index), face)
    con.commit()
    return {"photo_id": int(photo_id), "status": "ok", "face_index": int(index)}


def delete_photo(con: sqlite3.Connection, data_dir: Path | str,
                 photo_id: int) -> None:
    row = con.execute("SELECT path FROM people_ref_photos WHERE photo_id=?",
                      (int(photo_id),)).fetchone()
    if row is None:
        raise PeopleRefError(f"没有这张照片（photo_id={photo_id}）")
    con.execute("DELETE FROM people_ref_photos WHERE photo_id=?", (int(photo_id),))
    con.commit()
    try:
        photo_abs_path(data_dir, row[0]).unlink()
    except OSError:
        pass          # 文件没了不算错（库里已经删了）


def delete_person(con: sqlite3.Connection, data_dir: Path | str,
                  person_id: int) -> dict[str, Any]:
    """删掉一个参考人物：照片文件、照片行、人物行；他的脸退回「其他」。"""
    require_person(con, person_id)
    photos = person_photos(con, person_id)
    n_faces = con.execute(
        "SELECT count(*) FROM face_detections WHERE person_id=?",
        (int(person_id),)).fetchone()[0]
    con.execute("UPDATE face_detections SET person_id=NULL, person_score=NULL, "
                "person_manual=0 WHERE person_id=?", (int(person_id),))
    con.execute("DELETE FROM people_ref_photos WHERE person_id=?",
                (int(person_id),))
    con.execute("DELETE FROM people_refs WHERE person_id=?", (int(person_id),))
    con.commit()
    for ph in photos:
        try:
            photo_abs_path(data_dir, ph["path"]).unlink()
        except OSError:
            pass
    # 目录空了就顺手删掉（不删也不碍事）
    d = refs_dir(data_dir) / str(int(person_id))
    try:
        if d.is_dir() and not any(d.iterdir()):
            d.rmdir()
    except OSError:
        pass
    return {"person_id": int(person_id), "photos": len(photos),
            "faces_back_to_other": int(n_faces or 0)}


# ---------- 原型 / 离群 ----------

def prototype(embeddings: Iterable[Iterable[float]]) -> list[float]:
    """人物原型 = 所有照片特征的平均方向（再归一化）。空 → 空列表。"""
    return fc._centroid([list(v) for v in embeddings])


def ready_embeddings(con: sqlite3.Connection,
                     person_id: int) -> list[list[float]]:
    """这个人已经入库的照片特征（已归一化）。"""
    return [fc.decode_vec(ph["embedding"])
            for ph in person_photos(con, person_id, ready_only=True)
            if ph["embedding"]]


def outlier_photos(con: sqlite3.Connection, person_id: int) -> list[dict[str, Any]]:
    """找出「跟这个人的其他照片不太像」的照片（只用数值，不看图）。

    每张照片跟**其余**照片的平均方向算余弦，低于 OUTLIER_SIM 的报出来。
    不到 3 张照片时不做判断（两张照片互相就是对方的全部，
    「跟平均差得远」说明不了什么）。
    """
    photos = [ph for ph in person_photos(con, person_id, ready_only=True)
              if ph["embedding"]]
    if len(photos) < 3:
        return []
    vecs = [fc.decode_vec(ph["embedding"]) for ph in photos]
    out = []
    for i, ph in enumerate(photos):
        others = [v for j, v in enumerate(vecs) if j != i]
        proto = prototype(others)
        sim = fc.dot(vecs[i], proto) if proto else 1.0
        if sim < OUTLIER_SIM:
            out.append({"photo_id": ph["photo_id"], "sim": round(sim, 3)})
    return out


# ---------- 归类：把脸分给参考人物 ----------

def load_prototypes(con: sqlite3.Connection,
                    person_ids: Iterable[int] | None = None
                    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """算出每个人物的原型和阈值。

    返回 `(可用的人物, 跳过的人物)`。一张可用照片都没有的人物会被跳过 ——
    没有特征就没法比（界面会提示「这个人还没有可用的照片」）。
    """
    want = {int(p) for p in person_ids} if person_ids is not None else None
    ready: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for p in list_persons(con):
        if want is not None and p["person_id"] not in want:
            continue
        embs = ready_embeddings(con, p["person_id"])
        if not embs:
            skipped.append(p)
            continue
        ready.append({"person_id": p["person_id"], "name": p["name"],
                      "threshold": effective_threshold(p),
                      "proto": prototype(embs), "photos": len(embs)})
    return ready, skipped


def assign(con: sqlite3.Connection, *, person_ids: Iterable[int] | None = None,
           only_other: bool = True,
           progress: Any = None) -> dict[str, Any]:
    """把脸分给参考人物。

    - `only_other=True`（默认，增量）：**只动「其他」里的脸**，已经分给人的不动。
    - `only_other=False`（全部重算）：所有脸重新比一遍，没归上的退回「其他」。

    规则（每张脸独立判断）：
      1. 算它跟每个人物的分数（余弦），从高到低排
      2. 取第一个「分数 ≥ 那个人阈值」且**这一帧里还没被别人占**的人物
      3. 都没有 → 「其他」
    「这一帧里被别人占」：同一帧里的两张脸不可能是同一个人 ——
    除非这两张脸彼此的余弦 ≥ DUPLICATE_SIM（同一张脸被检了两次）。

    ⚠️ 按素材**流式**读脸（一次只解一帧的向量），不把 4 万张脸全读进内存。

    返回 `{"persons", "skipped", "assets", "candidates", "assigned", "other"}`。
    """
    persons, skipped = load_prototypes(con, person_ids)
    stats = {"persons": len(persons), "skipped": [p["name"] for p in skipped],
             "assets": 0, "candidates": 0, "assigned": 0, "other": 0,
             "manual": 0}
    if not persons:
        return stats
    pid_to_idx = {p["person_id"]: i for i, p in enumerate(persons)}

    total_assets = con.execute(
        "SELECT count(DISTINCT asset_id) FROM face_detections").fetchone()[0]
    cur = con.execute(
        "SELECT asset_id, frame_idx, face_idx, embedding, person_id, "
        "       person_manual "
        "FROM face_detections ORDER BY asset_id, frame_idx, face_idx")
    updates: list[tuple] = []
    cur_asset = None

    for (asset_id, frame_idx), group in itertools.groupby(
            cur, key=lambda r: (r[0], r[1])):
        rows = list(group)
        if cur_asset != asset_id:
            if cur_asset is not None:
                stats["assets"] += 1
                if progress:
                    progress(stats["assets"], total_assets, stats)
            cur_asset = asset_id

        # 这一帧里已经被占的人物（增量模式下包括之前就分给人的脸）。
        taken: dict[int, list[list[float]]] = {}
        cands = []
        for r in rows:
            vec = fc.decode_vec(r[3])
            old = r[4]
            if old is not None:
                # 已经分给人的脸：这一帧里它占着这个人（别人不能再挤进来）
                if int(old) in pid_to_idx:
                    taken.setdefault(pid_to_idx[int(old)], []).append(vec)
                if only_other:
                    continue          # 增量模式：已归类的脸不动
                if r[5]:
                    # 人工放进来的（「选择人物组」）：全部重算也不动它
                    stats["manual"] += 1
                    continue
            scored = [(fc.dot(vec, p["proto"]), i)
                      for i, p in enumerate(persons)]
            scored = sorted((t for t in scored
                             if t[0] >= persons[t[1]]["threshold"]),
                            key=lambda t: (-t[0], t[1]))
            cands.append((scored[0][0] if scored else -1.0, r, vec, scored))
        # 分数高的先挑（分数一样按素材 / 帧 / 脸序 —— 结果可复现）。
        cands.sort(key=lambda c: (-c[0], c[1][0], c[1][1], c[1][2]))

        for _top, r, vec, scored in cands:
            stats["candidates"] += 1
            choice = None
            for score, i in scored:
                others = taken.get(i) or []
                if all(fc.dot(vec, u) >= fc.DUPLICATE_SIM for u in others):
                    choice = (score, i)
                    break
            if choice is not None:
                taken.setdefault(choice[1], []).append(vec)
                stats["assigned"] += 1
                updates.append((persons[choice[1]]["person_id"],
                                round(choice[0], 4),
                                r[0], r[1], r[2]))
            else:
                stats["other"] += 1
                if not only_other:
                    updates.append((None, None, r[0], r[1], r[2]))
    if cur_asset is not None:
        stats["assets"] += 1
        if progress:
            progress(stats["assets"], total_assets, stats)
    cur.close()

    try:
        con.execute("BEGIN IMMEDIATE")
    except sqlite3.Error:
        pass
    try:
        con.executemany(
            "UPDATE face_detections SET person_id=?, person_score=? "
            "WHERE asset_id=? AND frame_idx=? AND face_idx=?", updates)
        con.execute("COMMIT")
    except sqlite3.Error:
        try:
            con.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    return stats


def unassign_person(con: sqlite3.Connection, person_id: int, *,
                    include_manual: bool = True) -> int:
    """把某个人的脸退回「其他」。返回退回了多少张脸。

    `include_manual=False`：只退模型认出来的，**人工放进来的不动**
    （换阈值 / 换档位时用 —— 人工确认过的归类不该被阈值带走）。
    """
    where = "person_id=?" + ("" if include_manual else " AND person_manual=0")
    n = con.execute("SELECT count(*) FROM face_detections WHERE " + where,
                    (int(person_id),)).fetchone()[0]
    con.execute("UPDATE face_detections SET person_id=NULL, person_score=NULL, "
                "person_manual=0 WHERE " + where, (int(person_id),))
    con.commit()
    return int(n or 0)


def _apply_manual_assign(con: sqlite3.Connection, person_id: int,
                          proto: list[float] | None,
                          rows: Iterable[tuple]) -> dict[str, Any]:
    """把一批脸人工归给某个人（**簇级和素材级共用**）。

    规则（跟 `assign_cluster` 一致，抽出来是为了两处不写两遍）：
    - 同一帧里已经有这个人的另一张脸 → **跳过**
      （同一帧不能是同一个人，除非是同一张脸被检了两次；
      人工归类不猜，直接跳过并报数）。
    - 打上 `person_manual=1`：之后换阈值 / 换档位 / 全部重算都**不动**这些脸。
      人工确认是最后一道判断，模型不该推翻它。

    `rows` = (rowid, asset_id, frame_idx, embedding) 的可迭代。
    """
    # 这一帧里这个人**已经有的脸**
    occupied: dict[tuple[int, int], list[list[float]]] = {}
    for aid, fidx, blob in con.execute(
            "SELECT asset_id, frame_idx, embedding FROM face_detections "
            "WHERE person_id=?", (int(person_id),)):
        occupied.setdefault((int(aid), int(fidx)), []).append(fc.decode_vec(blob))
    updates: list[tuple] = []
    assets: set[int] = set()
    skipped = 0
    for rowid, aid, fidx, blob in rows:
        vec = fc.decode_vec(blob)
        others = occupied.get((int(aid), int(fidx))) or []
        if others and not all(fc.dot(vec, u) >= fc.DUPLICATE_SIM for u in others):
            skipped += 1
            continue
        score = round(fc.dot(vec, proto), 4) if proto and vec else None
        updates.append((int(person_id), score, int(rowid)))
        assets.add(int(aid))
        # 这一帧现在有他的脸了 —— 后面同一帧的脸要拿这一帧的规则去比
        occupied.setdefault((int(aid), int(fidx)), []).append(vec)
    con.executemany(
        "UPDATE face_detections SET person_id=?, person_score=?, person_manual=1 "
        "WHERE rowid=?", updates)
    con.commit()
    return {"faces": len(updates), "assets": len(assets),
            "skipped_same_frame": skipped}


def assign_cluster(con: sqlite3.Connection, person_id: int,
                   cluster_id: int | None) -> dict[str, Any]:
    """人工把「其他」里的**一个簇整堆**放进某个人（「选择人物组」）。

    - 只动「其他」里的脸：这个簇里已经分给别人的脸不动。
    - 同一帧里已经有这个人的另一张脸 → 跳过（同一帧不能是同一个人，
      除非是同一张脸被检了两次；人工归类不猜，直接跳过并报数）。
    - 打上 `person_manual=1`：之后换阈值 / 换档位 / 全部重算都**不动**这些脸。
      人工确认是最后一道判断，模型不该推翻它。

    `cluster_id` 为 None（「未归簇」那一大桶）直接拒绝 ——
    几万张脸整堆归人不是「人工辨别」，那是阈值该干的事。
    """
    require_person(con, person_id)
    if cluster_id is None:
        raise PeopleRefError(
            "「未归簇」的脸不能整堆归人 —— 它们还没聚过类，"
            "先用阈值来挑，或者重新聚类之后再人工归")
    persons, _ = load_prototypes(con, [person_id])
    proto = persons[0]["proto"] if persons else None
    rows = con.execute(
        "SELECT rowid, asset_id, frame_idx, embedding FROM face_detections "
        "WHERE cluster_id=? AND person_id IS NULL", (int(cluster_id),)).fetchall()
    r = _apply_manual_assign(con, person_id, proto, rows)
    return {"person_id": int(person_id), "cluster_id": int(cluster_id), **r}


def assign_assets(con: sqlite3.Connection, person_id: int,
                   asset_ids: Iterable[int],
                   cluster_id: int | None = None) -> dict[str, Any]:
    """人工把**若干个素材**里属于某个簇的脸放进某个人（进簇后的多选）。

    比 `assign_cluster` 细一层：
    - **簇**是「一群脸」，**素材**是「一个视频 / 一张图」。
    - 用户进到簇里逐个素材看，只把**认得的那几个**归给某个人 ——
      整簇归人太粗（一个簇里可能有两个人），整素材归人够细
      （同一个素材通常是同一个人）。

    规则跟 `assign_cluster` 一样，另外：
    - `cluster_id` 不为 None 时**只动这个簇里的脸** ——
      同一个素材里可能还有别的簇的脸，不该顺手一起归了。
    - 只动「其他」里的脸（`person_id IS NULL`）——
      已经归给别人的人工结果不动。
    """
    require_person(con, person_id)
    ids: list[int] = []
    for a in asset_ids or []:
        try:
            n = int(a)
        except (TypeError, ValueError):
            continue
        if n > 0 and n not in ids:
            ids.append(n)
    if not ids:
        raise PeopleRefError("没有选中任何素材")
    persons, _ = load_prototypes(con, [person_id])
    proto = persons[0]["proto"] if persons else None
    sql = ("SELECT rowid, asset_id, frame_idx, embedding FROM face_detections "
           "WHERE person_id IS NULL AND asset_id IN (%s)"
           % ",".join("?" * len(ids)))
    params: list[Any] = list(ids)
    if cluster_id is not None:
        sql += " AND cluster_id=?"
        params.append(int(cluster_id))
    rows = con.execute(sql, params).fetchall()
    r = _apply_manual_assign(con, person_id, proto, rows)
    return {"person_id": int(person_id), "cluster_id": cluster_id,
            "asset_ids": ids, **r}


def assign_clusters(con: sqlite3.Connection, person_id: int,
                    cluster_ids: Iterable[int | None]) -> dict[str, Any]:
    """人工归类的**多选版**：一次把好几个簇放进同一个人。

    界面里「其他」视图可以勾多个簇再点「选择人物组…」——
    一次点一个太磨人。逐个簇处理（每个簇的规则跟 `assign_cluster` 一样），
    返回每个簇的结果和总数。
    """
    require_person(con, person_id)
    ids: list[int] = []
    for c in cluster_ids or []:
        if c is None:
            raise PeopleRefError(
                "「未归簇」的脸不能整堆归人 —— 先聚类，或者用阈值来挑")
        if int(c) not in ids:
            ids.append(int(c))
    if not ids:
        raise PeopleRefError("没有选中任何簇")
    total = {"person_id": int(person_id), "cluster_ids": ids,
             "faces": 0, "assets": 0, "skipped_same_frame": 0, "clusters": []}
    for cid in ids:
        r = assign_cluster(con, person_id, cid)
        total["faces"] += r["faces"]
        total["assets"] += r["assets"]
        total["skipped_same_frame"] += r["skipped_same_frame"]
        total["clusters"].append(r)
    return total


def unassign_manual(con: sqlite3.Connection, person_id: int) -> int:
    """撤销：把某个人身上**人工放进来**的脸退回「其他」。返回退回了多少张。"""
    require_person(con, person_id)
    n = con.execute("SELECT count(*) FROM face_detections "
                    "WHERE person_id=? AND person_manual=1",
                    (int(person_id),)).fetchone()[0]
    con.execute("UPDATE face_detections SET person_id=NULL, person_score=NULL, "
                "person_manual=0 WHERE person_id=? AND person_manual=1",
                (int(person_id),))
    con.commit()
    return int(n or 0)


def reassign_person(con: sqlite3.Connection, person_id: int) -> dict[str, Any]:
    """**只重算这一个人**（换阈值 / 换档位之后用）。

    先把他现在认领的脸退回「其他」，再按当前阈值从「其他」里重新挑一遍。
    **别人的脸一张不动**，也不需要「全部重算」。
    **人工放进来的脸（「选择人物组」）不退** —— 人工确认过的归类不被阈值推翻。

    为什么不能只做增量：增量只从「其他」里往里收，
    阈值调高了（比如换到「精细」）对已经归给他的脸不起作用 ——
    用户点了「精细」却看不到任何变化，会以为按钮坏了。

    返回 `{"released", "assigned", "other", ...}`：
      - `released`  之前认领了多少张（重新挑之前先退回的）
      - `assigned`  按新阈值现在认领了多少张
    """
    require_person(con, person_id)
    # 人工放进来的脸不退（`include_manual=False`）
    released = unassign_person(con, person_id, include_manual=False)
    stats = assign(con, person_ids=[person_id], only_other=True)
    stats["released"] = released
    return stats


def clear_assignments(con: sqlite3.Connection) -> int:
    """清空所有归类（全部退回「其他」）。"""
    n = con.execute("SELECT count(*) FROM face_detections "
                    "WHERE person_id IS NOT NULL").fetchone()[0]
    con.execute("UPDATE face_detections SET person_id=NULL, person_score=NULL, "
                "person_manual=0 WHERE person_id IS NOT NULL")
    con.commit()
    return int(n or 0)


def person_stats(con: sqlite3.Connection, person_id: int) -> dict[str, int]:
    r = con.execute(
        "SELECT count(*), count(DISTINCT asset_id) FROM face_detections "
        "WHERE person_id=?", (int(person_id),)).fetchone()
    return {"faces": int(r[0] or 0), "assets": int(r[1] or 0)}


def calibrate(con: sqlite3.Connection, person_id: int, *,
              bins: int = 20, only_other: bool = False) -> dict[str, Any]:
    """阈值校准用：全库（或「其他」里的）脸跟这个人的相似度分布。

    **只看数值，不看图** —— 真同一个人会聚在高分段，
    两个峰之间的谷底就是阈值候选。
    返回 `{"threshold", "n", "max", "hist": [[lo, hi, count], ...],
           "above": n, "near": n}`。
    """
    persons, _ = load_prototypes(con, [person_id])
    if not persons:
        raise PeopleRefError("这个人没有可用的照片，算不了分布")
    p = persons[0]
    sql = "SELECT embedding FROM face_detections"
    if only_other:
        sql += " WHERE person_id IS NULL"
    hist = [[i / bins, (i + 1) / bins, 0] for i in range(bins)]
    n = 0
    top = 0.0
    for (blob,) in con.execute(sql):
        s = fc.dot(fc.decode_vec(blob), p["proto"])
        n += 1
        top = max(top, s)
        idx = min(bins - 1, max(0, int(s * bins)))
        hist[idx][2] += 1
    above = sum(c for lo, _hi, c in hist if lo >= p["threshold"])
    near = sum(c for lo, hi, c in hist
               if hi > p["threshold"] - 0.10 and lo < p["threshold"])
    return {"person_id": p["person_id"], "name": p["name"],
            "threshold": p["threshold"], "n": n, "max": round(top, 4),
            "hist": hist, "above": above, "near": near}


# ---------- 按人物查素材 / 「其他」 ----------

def person_assets(con: sqlite3.Connection, person_ids: Iterable[int], *,
                  limit: int = 200,
                  where_extra: str = "",
                  params_extra: Iterable[Any] = ()) -> list[dict[str, Any]]:
    """按参考人物查素材（素材级，按命中帧数从多到少）。

    多个 person_id 一起传 = 「这些人**都**出镜」的素材（AND）。
    每项 `{"asset_id", "path", "sha256", "hits", "frames": [(frame_idx, face_idx, conf)]}`。

    ⚠️ **where_extra / params_extra**（阶段61）：
    顶栏的「筛选」是三个功能共用的，所以「搜人物」也得能筛。
    片段里的表别名固定是 `a`（assets）—— 跟 `filter_sql()` 对得上。
    """
    ids = sorted({int(p) for p in person_ids if p is not None})
    if not ids:
        return []
    marks = ",".join("?" * len(ids))
    sql = ("SELECT fd.asset_id, fd.frame_idx, fd.face_idx, fd.conf, fd.person_id "
           "FROM face_detections fd JOIN assets a ON a.asset_id = fd.asset_id "
           f"WHERE fd.person_id IN ({marks})")
    params: list[Any] = list(ids)
    if where_extra:
        sql += " AND (" + where_extra + ")"
        params.extend(params_extra)
    sql += " ORDER BY fd.asset_id, fd.frame_idx, fd.face_idx"
    rows = con.execute(sql, tuple(params)).fetchall()
    by_asset: dict[int, list[tuple[int, int, float, int]]] = {}
    for aid, fidx, face_idx, conf, pid in rows:
        by_asset.setdefault(int(aid), []).append(
            (int(fidx), int(face_idx), float(conf or 0.0), int(pid)))
    out: list[dict[str, Any]] = []
    for aid, frames in by_asset.items():
        if len({f[3] for f in frames}) < len(ids):
            continue
        info = con.execute("SELECT path, sha256 FROM assets WHERE asset_id=?",
                           (aid,)).fetchone()
        if info is None:
            continue
        out.append({"asset_id": aid, "path": info[0], "sha256": info[1] or "",
                    "hits": len({f[0] for f in frames}),
                    # ⚠️ 阶段58：**真实的**脸数（hits / frames 那一行是**去重过的帧**，
                    #    同一帧里的两张脸只算一帧 —— 界面写「N 张脸」要用这个）。
                    "faces": len(frames),
                    "frames": [(f[0], f[1], f[2]) for f in frames]})
    out.sort(key=lambda d: (-d["hits"], d["asset_id"]))
    return out[:limit]


def other_assets(con: sqlite3.Connection, *, cluster_id: int | None = None,
                 limit: int = 200,
                 where_extra: str = "",
                 params_extra: Iterable[Any] = ()) -> list[dict[str, Any]]:
    """「其他」组（不属于任何参考人物）的素材。可再限定某个簇。

    ⚠️ **where_extra / params_extra**（阶段61）：跟 `person_assets` 一样，
    「搜人物」的簇内视图也要能套用顶栏的筛选。
    """
    sql = ("SELECT fd.asset_id, fd.frame_idx, fd.face_idx, fd.conf "
           "FROM face_detections fd JOIN assets a ON a.asset_id = fd.asset_id "
           "WHERE fd.person_id IS NULL")
    params: list[Any] = []
    if cluster_id is not None:
        sql += " AND fd.cluster_id=?"
        params.append(int(cluster_id))
    if where_extra:
        sql += " AND (" + where_extra + ")"
        params.extend(params_extra)
    sql += " ORDER BY fd.asset_id, fd.frame_idx, fd.face_idx"
    by_asset: dict[int, list[tuple[int, int, float]]] = {}
    for aid, fidx, face_idx, conf in con.execute(sql, tuple(params)):
        by_asset.setdefault(int(aid), []).append(
            (int(fidx), int(face_idx), float(conf or 0.0)))
    out: list[dict[str, Any]] = []
    for aid, frames in by_asset.items():
        info = con.execute("SELECT path, sha256 FROM assets WHERE asset_id=?",
                           (aid,)).fetchone()
        if info is None:
            continue
        out.append({"asset_id": aid, "path": info[0], "sha256": info[1] or "",
                    "hits": len({f[0] for f in frames}),
                    # ⚠️ 阶段58：**真实的**脸数（hits / frames 那一行是**去重过的帧**，
                    #    同一帧里的两张脸只算一帧 —— 界面写「N 张脸」要用这个）。
                    "faces": len(frames),
                    "frames": [(f[0], f[1], f[2]) for f in frames]})
    out.sort(key=lambda d: (-d["hits"], d["asset_id"]))
    return out[:limit]


def other_clusters(con: sqlite3.Connection, *, limit: int = 200,
                   samples: int = 3) -> list[dict[str, Any]]:
    """「其他」里的子簇（阶段21 的簇号），按「跟已知人物的最高相似度」从高到低。

    每个簇取几张脸算平均方向当它的代表，再跟每个人物的原型比 ——
    相似度高的排在前面：边界情况（像但没过阈值）就浮在最上面。
    """
    persons, _ = load_prototypes(con)
    # ⚠️ 还没归过簇的脸（cluster_id 是 NULL）也要列出来 ——
    #    新识别了视频但没重新聚类时，它们全在这个桶里，标成「未归簇」。
    rows = con.execute(
        "SELECT cluster_id, asset_id, frame_idx, conf FROM face_detections "
        "WHERE person_id IS NULL "
        "ORDER BY cluster_id, conf DESC").fetchall()
    by_cluster: dict[int, list[tuple[int, int, float]]] = {}
    for cid, aid, fidx, conf in rows:
        by_cluster.setdefault(-1 if cid is None else int(cid), []).append(
            (int(aid), int(fidx), float(conf or 0.0)))

    out: list[dict[str, Any]] = []
    for cid, items in by_cluster.items():
        assets = {a for a, _, _ in items}
        picked = items[:samples]
        best_name, best_score = "", 0.0
        if persons:
            sql = ("SELECT embedding FROM face_detections "
                   "WHERE person_id IS NULL AND cluster_id IS ? "
                   "ORDER BY conf DESC LIMIT 6")
            vecs = [fc.decode_vec(r[0]) for r in con.execute(
                sql, (None if cid == -1 else cid,))]
            if vecs:
                proto = prototype(vecs)
                for p in persons:
                    s = fc.dot(proto, p["proto"])
                    if s > best_score:
                        best_name, best_score = p["name"], s
        out.append({
            "cluster_id": (None if cid == -1 else cid),
            "faces": len(items), "assets": len(assets),
            "samples": [{"asset_id": a, "frame_idx": f} for a, f, _ in picked],
            "best_person": best_name, "best_score": round(best_score, 3),
        })
    out.sort(key=lambda d: (-d["best_score"], -d["faces"],
                            -1 if d["cluster_id"] is None else d["cluster_id"]))
    return out[:limit]


def person_summary(con: sqlite3.Connection, person_id: int) -> dict[str, Any]:
    """给界面用的人物摘要：照片、脸数、素材数、代表帧、出现在哪些目录、离群照片。"""
    p = require_person(con, person_id)
    photos = person_photos(con, person_id)
    rows = con.execute(
        "SELECT asset_id, frame_idx, conf FROM face_detections "
        "WHERE person_id=? ORDER BY conf DESC", (int(person_id),)).fetchall()
    assets = {int(r[0]) for r in rows}
    times = fc.frame_times(con, assets)
    paths: dict[int, str] = {}
    if assets:
        marks = ",".join("?" * len(assets))
        paths = {int(r[0]): r[1] for r in con.execute(
            f"SELECT asset_id, path FROM assets WHERE asset_id IN ({marks})",
            tuple(assets))}
    dirs: dict[str, int] = {}
    for a in assets:
        d = os.path.dirname(paths.get(a, "")) or "（根目录）"
        dirs[d] = dirs.get(d, 0) + 1
    top_dirs = sorted(dirs.items(), key=lambda kv: (-kv[1], kv[0]))[:8]
    out_ids = {o["photo_id"] for o in outlier_photos(con, person_id)}
    return {
        "person_id": p["person_id"], "name": p["name"],
        "threshold": p["threshold"],
        "effective_threshold": effective_threshold(p),
        "preset": preset_of(effective_threshold(p)),
        "faces": len(rows), "assets": len(assets),
        "manual": int(con.execute(
            "SELECT count(*) FROM face_detections "
            "WHERE person_id=? AND person_manual=1", (int(person_id),)
        ).fetchone()[0] or 0),
        "samples": [{"asset_id": int(r[0]), "frame_idx": int(r[1]),
                     "t": times.get((int(r[0]), int(r[1])))} for r in rows[:3]],
        "dirs": [{"name": d, "count": n} for d, n in top_dirs],
        "photos": [{"photo_id": ph["photo_id"],
                    "ready": ph["embedding"] is not None,
                    "n_faces": ph["n_faces"], "face_index": ph["face_index"],
                    "box": ph["box"], "conf": ph["conf"],
                    "outlier": ph["photo_id"] in out_ids}
                   for ph in photos],
        "pending": sum(1 for ph in photos if ph["embedding"] is None),
        "outliers": sorted(out_ids),
    }
