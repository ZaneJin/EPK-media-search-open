#!/usr/bin/env python3
"""阶段23：回收站 + 变动检测 的回归测试（纯标准库，不碰图像）。

跑法：
    python3 -I tests/test_trash.py

测什么：
  A. 建表；「哪些表要存」的名单是完整的（新增派生表忘了登记会被这里抓住）
  B. 扫描时删素材 → 进回收站；主表清干净；转写索引不留残留行
  C. 一键恢复：原路径 / 改名 / 换目录都能认回来；人工标签、人物归类、
     转写（能搜到）、向量、检测都回来
  D. 帧集跟删除时不一样 → 只恢复转写和人工标签
  E. 「不用了」/ 清空回收站
  F. 内容变了的素材 → 旧的转写 / 向量 / 人脸被清掉，计数对得上
  G. check_changes：只 stat 不读内容，新增 / 删除 / 改动数对得上
  H. 人物被删掉之后恢复 → 脸不丢，回到「其他」
  I. 同内容多份 → 认第一份；删了又删 → 新的覆盖旧的
  J. 恢复之后再删 → 又进回收站（能反复来回）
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

import faces as fc  # noqa: E402
import mini_media_db as mm  # noqa: E402
import people_refs as pr  # noqa: E402
import transcript as tx  # noqa: E402
import trash  # noqa: E402
import vectors as vec  # noqa: E402
import vision as vis  # noqa: E402

R = Report("阶段23 回收站 + 变动检测")

WORK = Path(tempfile.mkdtemp(prefix="mm-trash-"))
FRAME_COUNT = 3


def make_lib(name: str) -> tuple[Path, Path, sqlite3.Connection]:
    """造一个小素材库：root 里 3 个文件，库里已经扫过。"""
    root = WORK / name
    (root / "4月21号").mkdir(parents=True, exist_ok=True)
    (root / "4月21号" / "a.mp4").write_bytes(b"AAA" * 100)
    (root / "4月21号" / "b.mp4").write_bytes(b"BBB" * 100)
    (root / "c.jpg").write_bytes(b"CCC" * 100)
    db = WORK / f"{name}.db"      # 放在 root 外面：放里面会被当成素材扫进去
    con = mm.connect(str(db))
    for ensure in (tx.ensure_transcript_schema, vec.ensure_vector_schema,
                   fc.ensure_face_schema, vis.ensure_visual_schema, pr.ensure_schema):
        ensure(con)
    trash.ensure_trash_schema(con)
    mm.scan(str(root), con)
    return root, db, con


def aid_of(con: sqlite3.Connection, rel: str) -> int:
    return int(con.execute("SELECT asset_id FROM assets WHERE path=?", (rel,)).fetchone()[0])


def seed_derived(con: sqlite3.Connection, asset_id: int, *, person_id: int | None = None,
                 frames: int = FRAME_COUNT, texts: tuple[str, str] = ("今天下雨了", "我们去医院吧")) -> None:
    """给一个素材造全套派生数据：转写 / 帧集 / 向量 / 人脸 / 检测 / 人工标签。"""
    a = con.execute("SELECT sha256 FROM assets WHERE asset_id=?", (asset_id,)).fetchone()
    sha = a[0]
    tx.write_transcript(con, asset_id, [
        {"start_ms": 0, "end_ms": 1000, "text": texts[0]},
        {"start_ms": 1000, "end_ms": 2000, "text": texts[1]},
    ], sha256=sha)
    con.execute(
        "INSERT OR REPLACE INTO frame_sets(asset_id, sha256, zip_path, frame_count,"
        " duration_s, algo_ver, tier, total_bytes) VALUES(?,?,?,?,?,?,?,?)",
        (asset_id, sha, f"frames/{sha}.zip", frames, 10.0, 1, "standard", 100))
    for i in range(frames):
        con.execute("INSERT INTO asset_frames(asset_id, frame_idx, frame_t) VALUES(?,?,?)",
                    (asset_id, i, float(i)))
        con.execute(
            "INSERT INTO frame_vectors(asset_id, frame_idx, vec, dim, model, algo_ver)"
            " VALUES(?,?,?,?,?,?)", (asset_id, i, vec.encode_vec([0.1 * (i + 1), 0.2, 0.3, 0.4]),
                                     4, "m", 1))
        con.execute(
            "INSERT INTO frame_detections(asset_id, frame_idx, frame_t, label, conf,"
            " model, algo_ver) VALUES(?,?,?,?,?,?,?)",
            (asset_id, i, float(i), "person", 0.9, "m", 1))
    con.execute(
        "INSERT INTO asset_visual(asset_id, frames_total, frames_person, person_ratio,"
        " is_empty, model, algo_ver) VALUES(?,?,?,?,?,?,?)",
        (asset_id, frames, frames, 1.0, 0, "m", 1))
    con.execute(
        "INSERT INTO visual_runs(asset_id, sha256, model, algo_ver, f_tier)"
        " VALUES(?,?,?,?,?)", (asset_id, sha, "m", 1, "standard"))
    con.execute(
        "INSERT INTO vector_runs(asset_id, sha256, model, algo_ver, f_tier)"
        " VALUES(?,?,?,?,?)", (asset_id, sha, "m", 1, "standard"))
    con.execute(
        "INSERT INTO face_detections(asset_id, frame_idx, face_idx, x1, y1, x2, y2,"
        " conf, embedding, dim, model, algo_ver, cluster_id, person_id, person_score,"
        " person_manual) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (asset_id, 0, 0, 0.0, 0.0, 1.0, 1.0, 0.95,
         fc.encode_vec([1.0, 0.0, 0.0, 0.0]), 4, "m", 1, 7, person_id,
         0.61 if person_id else None, 1 if person_id else 0))
    con.execute(
        "INSERT INTO face_runs(asset_id, sha256, model, algo_ver, f_tier, params)"
        " VALUES(?,?,?,?,?,?)", (asset_id, sha, "m", 1, "standard", ""))
    mm.set_manual_tag(con, asset_id, "审核敏感", note="测试备注")
    con.commit()


def count(con: sqlite3.Connection, table: str, asset_id: int | None = None) -> int:
    if asset_id is None:
        return int(con.execute(f"SELECT count(*) FROM {table}").fetchone()[0])
    return int(con.execute(f"SELECT count(*) FROM {table} WHERE asset_id=?",
                           (asset_id,)).fetchone()[0])


# ══════════════ A. 建表 + 名单完整 ══════════════
R.section("A. 建表 + 名单完整")
root, db, con = make_lib("A")
tables = {r[0] for r in con.execute(
    "SELECT name FROM sqlite_master WHERE type='table'")}
R.check_true("assets_trash 建出来了", "assets_trash" in tables)

# 凡是外键指向 assets 的表，都必须在「要存」或「故意不存」的名单里。
fk_tables = set()
for name in tables:
    if name.startswith("sqlite_") or name.startswith("assets_trash"):
        continue
    for row in con.execute(f"PRAGMA foreign_key_list({name})"):
        if row[2] == "assets":
            fk_tables.add(name)
covered = set(trash.SNAPSHOT_TABLES) | set(trash.NOT_SNAPSHOTTED)
R.check_true("派生表名单完整（没登记的会被这里抓住）",
             fk_tables <= covered, f"没登记：{sorted(fk_tables - covered)}")
R.check_true("名单里的表都真实存在",
             covered <= tables, f"名单里有库里没有的表：{sorted(covered - tables)}")
con.close()

# ══════════════ B. 扫描时删素材 → 进回收站 ══════════════
R.section("B. 删素材 → 进回收站")
root, db, con = make_lib("B")
pid = pr.create_person(con, "导演乙")
a_id = aid_of(con, "4月21号/a.mp4")
seed_derived(con, a_id, person_id=pid)
R.check("删之前 转写句子", count(con, "transcript_segments", a_id), 2)
R.check("删之前 转写索引行", count(con, "content_fts"), 2)
R.check("删之前 人脸", count(con, "face_detections", a_id), 1)
R.check("删之前 人工标签", count(con, "manual_tags", a_id), 1)

(root / "4月21号" / "a.mp4").unlink()
counts = mm.scan(str(root), con)
R.check("扫描报告 removed", counts["removed"], 1)
R.check("回收站里 1 条", count(con, "assets_trash"), 1)
R.check("素材记录没了", count(con, "assets", a_id), 0)
for t in ("transcript_segments", "transcript_runs", "frame_vectors", "vector_runs",
          "face_detections", "face_runs", "frame_detections", "asset_frames",
          "asset_visual", "visual_runs", "manual_tags", "thumbs", "frame_sets"):
    R.check(f"级联清掉 {t}", count(con, t, a_id) if t != "content_fts" else 0, 0)
R.check("转写索引不留残留行", count(con, "content_fts"), 0)
R.check("搜不到已删素材的台词", len(tx.search_content(con, "下雨")), 0)
row = con.execute("SELECT sha256, path, bytes, declined FROM assets_trash").fetchone()
R.check("回收站记的是原路径", row["path"], "4月21号/a.mp4")
R.check_true("快照不是空的", row["bytes"] > 0)
R.check("还没恢复 → 可恢复 0 条", len(trash.find_restorable(con)), 0)

# ══════════════ C. 一键恢复 ══════════════
R.section("C. 一键恢复（原路径）")
(root / "4月21号" / "a.mp4").write_bytes(b"AAA" * 100)     # 原样拷回来
mm.scan(str(root), con)
new_id = aid_of(con, "4月21号/a.mp4")
# 同步流程会重新生成帧集 —— 这里手动补一行（跟删除时一模一样）。
sha = con.execute("SELECT sha256 FROM assets WHERE asset_id=?", (new_id,)).fetchone()[0]
con.execute(
    "INSERT INTO frame_sets(asset_id, sha256, zip_path, frame_count, duration_s,"
    " algo_ver, tier, total_bytes) VALUES(?,?,?,?,?,?,?,?)",
    (new_id, sha, f"frames/{sha}.zip", FRAME_COUNT, 10.0, 1, "standard", 100))
con.commit()
restorable = trash.find_restorable(con)
R.check("能恢复 1 条", len(restorable), 1)
R.check("认到的是新素材", restorable[0]["asset_id"], new_id)

res = trash.restore_all(con)
R.check("恢复了 1 条", res["restored"], 1)
R.check("帧数据也恢复了", res["skipped_frame_data"], 0)
R.check("回收站空了", count(con, "assets_trash"), 0)
R.check("人工标签回来了", count(con, "manual_tags", new_id), 1)
R.check_true("标签名字没变",
             con.execute("SELECT t.name FROM manual_tags m JOIN tags t ON t.tag_id=m.tag_id"
                         " WHERE m.asset_id=?", (new_id,)).fetchone()[0] == "审核敏感")
R.check("标签备注也回来了",
         con.execute("SELECT note FROM manual_tags WHERE asset_id=?", (new_id,)).fetchone()[0],
         "测试备注")
R.check_true("人工标签同步进 asset_tags（筛选能用）", count(con, "asset_tags", new_id) >= 1)
R.check("转写句子回来了", count(con, "transcript_segments", new_id), 2)
R.check("转写索引行回来了", count(con, "content_fts"), 2)
R.check("能搜到台词", len(tx.search_content(con, "下雨")), 1)
R.check("向量回来了", count(con, "frame_vectors", new_id), FRAME_COUNT)
R.check("检测回来了", count(con, "frame_detections", new_id), FRAME_COUNT)
R.check("帧时刻回来了", count(con, "asset_frames", new_id), FRAME_COUNT)
R.check("视觉汇总回来了", count(con, "asset_visual", new_id), 1)
R.check("人脸回来了", count(con, "face_detections", new_id), 1)
face = con.execute("SELECT person_id, person_manual, person_score, embedding"
                   " FROM face_detections WHERE asset_id=?", (new_id,)).fetchone()
R.check("人物归类还在", face["person_id"], pid)
R.check("人工归类标记还在", face["person_manual"], 1)
R.check_true("人脸向量没坏", fc.decode_vec(face["embedding"]) == [1.0, 0.0, 0.0, 0.0])
R.check("人物的脸数对得上", pr.person_stats(con, pid)["faces"], 1)
R.check("AI 侧跳过名单里又有它了", new_id in mm.manual_tagged_ids(con), True)
con.close()

R.section("C2. 改名 + 换目录也能认回来")
root, db, con = make_lib("C2")
a_id = aid_of(con, "4月21号/a.mp4")
seed_derived(con, a_id)
(root / "4月21号" / "a.mp4").unlink()
mm.scan(str(root), con)
(root / "备份").mkdir(parents=True, exist_ok=True)
(root / "备份" / "改过名的.mp4").write_bytes(b"AAA" * 100)   # 同一个内容，换了地方
mm.scan(str(root), con)
new_id = aid_of(con, "备份/改过名的.mp4")
R.check("靠内容指纹认出来", len(trash.find_restorable(con)), 1)
R.check("认到的是改名后的那份", trash.find_restorable(con)[0]["asset_id"], new_id)
res = trash.restore_all(con)
R.check("恢复了", res["restored"], 1)
R.check("转写回来了", count(con, "transcript_segments", new_id), 2)
R.check("人工标签回来了", count(con, "manual_tags", new_id), 1)
con.close()

# ══════════════ D. 帧集对不上 ══════════════
R.section("D. 帧集跟删除时不一样")
root, db, con = make_lib("D")
a_id = aid_of(con, "4月21号/a.mp4")
seed_derived(con, a_id)
(root / "4月21号" / "a.mp4").unlink()
mm.scan(str(root), con)
(root / "4月21号" / "a.mp4").write_bytes(b"AAA" * 100)
mm.scan(str(root), con)
new_id = aid_of(con, "4月21号/a.mp4")
sha = con.execute("SELECT sha256 FROM assets WHERE asset_id=?", (new_id,)).fetchone()[0]
# 换了抽帧档位：帧数不一样了
con.execute(
    "INSERT INTO frame_sets(asset_id, sha256, zip_path, frame_count, duration_s,"
    " algo_ver, tier, total_bytes) VALUES(?,?,?,?,?,?,?,?)",
    (new_id, sha, f"frames/{sha}.zip", FRAME_COUNT + 5, 10.0, 1, "dense", 100))
con.commit()
res = trash.restore_all(con)
R.check("恢复了 1 条", res["restored"], 1)
R.check("帧数据被跳过", res["skipped_frame_data"], 1)
R.check("转写照样回来", count(con, "transcript_segments", new_id), 2)
R.check("人工标签照样回来", count(con, "manual_tags", new_id), 1)
R.check("人脸没硬塞进新帧", count(con, "face_detections", new_id), 0)
R.check("向量没硬塞进新帧", count(con, "frame_vectors", new_id), 0)
con.close()

# ══════════════ E. 「不用了」/ 清空 ══════════════
R.section("E. 不用了 / 清空回收站")
root, db, con = make_lib("E")
a_id = aid_of(con, "4月21号/a.mp4")
seed_derived(con, a_id)
(root / "4月21号" / "a.mp4").unlink()
mm.scan(str(root), con)
(root / "4月21号" / "a.mp4").write_bytes(b"AAA" * 100)
mm.scan(str(root), con)
R.check("现在能恢复 1 条", len(trash.find_restorable(con)), 1)
R.check("点了「不用了」→ 改了 1 条", trash.decline(con), 1)
R.check("以后不再问", len(trash.find_restorable(con)), 0)
R.check("记录还在（只是不再提示）", count(con, "assets_trash"), 1)
R.check("一键恢复不会碰它", trash.restore_all(con)["restored"], 0)
s = trash.summary(con)
R.check("概况：1 条", s["count"], 1)
R.check("概况：可恢复 0 条", s["restorable"], 0)
R.check_true("概况：有占用字节数", s["bytes"] > 0)
out = trash.empty(con)
R.check("清空：删了 1 条", out["removed"], 1)
R.check("清空后回收站空了", count(con, "assets_trash"), 0)
con.close()

# ══════════════ F. 内容变了 → 派生数据失效 ══════════════
R.section("F. 内容变了的素材")
root, db, con = make_lib("F")
a_id = aid_of(con, "4月21号/a.mp4")
b_id = aid_of(con, "4月21号/b.mp4")
seed_derived(con, a_id)
seed_derived(con, b_id, texts=("明天天晴", "去公园走走"))
R.check("改之前 能搜到 a 的台词", len(tx.search_content(con, "下雨")), 1)
(root / "4月21号" / "a.mp4").write_bytes(b"ZZZ" * 200)      # 内容真的变了（大小也变）
counts = mm.scan(str(root), con)
R.check("扫描报告 updated", counts["updated"], 1)
R.check("扫描报告 invalidated", counts["invalidated"], 1)
R.check("a 的转写被清掉", count(con, "transcript_segments", a_id), 0)
R.check("a 的转写索引行被清掉", count(con, "content_fts"), 2)   # 只剩 b 的两句
R.check("搜不到 a 的旧台词了", len(tx.search_content(con, "下雨")), 0)
R.check("b 的台词还在", len(tx.search_content(con, "公园")), 1)
R.check("a 的向量被清掉", count(con, "frame_vectors", a_id), 0)
R.check("a 的人脸被清掉", count(con, "face_detections", a_id), 0)
R.check("a 的检测被清掉", count(con, "frame_detections", a_id), 0)
R.check("a 的帧时刻被清掉", count(con, "asset_frames", a_id), 0)
R.check("a 的人工标签**不动**（跟内容无关）", count(con, "manual_tags", a_id), 1)
R.check("b 的一点没动", count(con, "transcript_segments", b_id), 2)
R.check("内容变了不进回收站", count(con, "assets_trash"), 0)
# 只是 touch 了一下（内容没变）→ 不该清
import os as _os  # noqa: E402
st = _os.stat(root / "4月21号" / "b.mp4")
_os.utime(root / "4月21号" / "b.mp4", (st.st_atime + 50, st.st_mtime + 50))
counts = mm.scan(str(root), con)
R.check("只 touch → updated 0", counts["updated"], 0)
R.check("只 touch → invalidated 0", counts["invalidated"], 0)
R.check("只 touch → b 的转写还在", count(con, "transcript_segments", b_id), 2)
con.close()

# ══════════════ G. check_changes ══════════════
R.section("G. check_changes（只 stat，不读内容）")
root, db, con = make_lib("G")
ch = mm.check_changes(str(root), con)
R.check("没变动 → added", ch["added"], 0)
R.check("没变动 → removed", ch["removed"], 0)
R.check("没变动 → modified", ch["modified"], 0)
R.check("没变动 → unchanged", ch["unchanged"], 3)
R.check("没变动 → total", ch["total"], 3)
(root / "新来的.mp4").write_bytes(b"NEW" * 10)
(root / "c.jpg").unlink()
st = _os.stat(root / "4月21号" / "b.mp4")
_os.utime(root / "4月21号" / "b.mp4", (st.st_atime, st.st_mtime + 99))
ch = mm.check_changes(str(root), con)
R.check("有变动 → added", ch["added"], 1)
R.check("有变动 → removed", ch["removed"], 1)
R.check("有变动 → modified", ch["modified"], 1)
R.check("有变动 → unchanged", ch["unchanged"], 1)
# 隐藏文件不算素材（跟 scan 一致）
(root / ".DS_Store").write_bytes(b"x")
R.check("隐藏文件不算", mm.check_changes(str(root), con)["added"], 1)
# 同步之后应该归零
mm.scan(str(root), con)
ch = mm.check_changes(str(root), con)
R.check("同步后 added 0", ch["added"], 0)
R.check("同步后 removed 0", ch["removed"], 0)
R.check("同步后 modified 0", ch["modified"], 0)
con.close()

# ══════════════ H. 人物被删了之后恢复 ══════════════
R.section("H. 人物被删了之后恢复")
root, db, con = make_lib("H")
pid = pr.create_person(con, "编剧")
a_id = aid_of(con, "4月21号/a.mp4")
seed_derived(con, a_id, person_id=pid)
(root / "4月21号" / "a.mp4").unlink()
mm.scan(str(root), con)
pr.delete_person(con, str(root), pid)        # 删素材之后、人回来之前，把人删了
(root / "4月21号" / "a.mp4").write_bytes(b"AAA" * 100)
mm.scan(str(root), con)
new_id = aid_of(con, "4月21号/a.mp4")
sha = con.execute("SELECT sha256 FROM assets WHERE asset_id=?", (new_id,)).fetchone()[0]
con.execute(
    "INSERT INTO frame_sets(asset_id, sha256, zip_path, frame_count, duration_s,"
    " algo_ver, tier, total_bytes) VALUES(?,?,?,?,?,?,?,?)",
    (new_id, sha, f"frames/{sha}.zip", FRAME_COUNT, 10.0, 1, "standard", 100))
con.commit()
res = trash.restore_all(con)
R.check("恢复了", res["restored"], 1)
R.check("脸没丢", count(con, "face_detections", new_id), 1)
face = con.execute("SELECT person_id, person_manual FROM face_detections"
                   " WHERE asset_id=?", (new_id,)).fetchone()
R.check("人没了 → 脸回到「其他」", face["person_id"], None)
R.check("人工标记也清掉", face["person_manual"], 0)
R.check("报了 1 张脸失去归属", res["assets"][0]["faces_lost_person"], 1)
con.close()

# ══════════════ I. 同内容多份 / 删了又删 ══════════════
R.section("I. 同内容多份 / 删了又删")
root, db, con = make_lib("I")
a_id = aid_of(con, "4月21号/a.mp4")
seed_derived(con, a_id)
(root / "4月21号" / "a.mp4").unlink()
mm.scan(str(root), con)
(root / "副本1.mp4").write_bytes(b"AAA" * 100)
(root / "副本2.mp4").write_bytes(b"AAA" * 100)
mm.scan(str(root), con)
items = trash.find_restorable(con)
R.check("只认一条回收站记录", len(items), 1)
R.check("认第一份（asset_id 最小的）", items[0]["asset_id"], aid_of(con, "副本1.mp4"))
# 删了又删：新的覆盖旧的
trash.restore_all(con)
con.execute("DELETE FROM frame_sets")          # 简化：恢复时帧数据被跳过没关系
con.commit()
for name in ("副本1.mp4", "副本2.mp4"):
    (root / name).unlink()
mm.scan(str(root), con)
R.check("两份都删 → 回收站只有 1 条（同 sha256 覆盖）", count(con, "assets_trash"), 1)
con.close()

# ══════════════ J. 恢复之后再删 ══════════════
R.section("J. 恢复之后再删")
root, db, con = make_lib("J")
a_id = aid_of(con, "4月21号/a.mp4")
seed_derived(con, a_id)
(root / "4月21号" / "a.mp4").unlink()
mm.scan(str(root), con)
(root / "4月21号" / "a.mp4").write_bytes(b"AAA" * 100)
mm.scan(str(root), con)
new_id = aid_of(con, "4月21号/a.mp4")
sha = con.execute("SELECT sha256 FROM assets WHERE asset_id=?", (new_id,)).fetchone()[0]
con.execute(
    "INSERT INTO frame_sets(asset_id, sha256, zip_path, frame_count, duration_s,"
    " algo_ver, tier, total_bytes) VALUES(?,?,?,?,?,?,?,?)",
    (new_id, sha, f"frames/{sha}.zip", FRAME_COUNT, 10.0, 1, "standard", 100))
con.commit()
trash.restore_all(con)
R.check("第一轮恢复成功", count(con, "transcript_segments", new_id), 2)
(root / "4月21号" / "a.mp4").unlink()
mm.scan(str(root), con)
R.check("再删 → 又进回收站", count(con, "assets_trash"), 1)
(root / "4月21号" / "a.mp4").write_bytes(b"AAA" * 100)
mm.scan(str(root), con)
new_id2 = aid_of(con, "4月21号/a.mp4")
R.check("第二轮还能恢复", len(trash.find_restorable(con)), 1)
res = trash.restore_all(con)
R.check("第二轮恢复成功", res["restored"], 1)
R.check("转写又回来了", count(con, "transcript_segments", new_id2), 2)
con.close()

# ---------------------------------------------------------------- 收尾
shutil.rmtree(WORK, ignore_errors=True)
sys.exit(R.finish())
