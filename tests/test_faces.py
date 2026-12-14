#!/usr/bin/env python3
"""阶段21：人脸（存储 + 聚类 + 按人查）的测试。

跑法：
    python3 -I tests/test_faces.py

测什么：
  A. 编解码 / 归一化：单位向量、点积 = 余弦
  B. 存储：写、读、幂等（重算不堆行）、先删后插（脸数变少不留幽灵）、级联删除
  C. 聚类：三组人分得开、重聚类幂等、簇号从 1 开始
  D. 按人查：素材级、命中帧数排序、多簇是 AND
  E. people.json：名字是唯一真相源、重新聚类后名字搬过去
  F. 健康状况
  G. 核心模块纯标准库

⚠️ **不跑真模型** —— 脸用「合成向量」造（同一人的向量 = 同一个基向量 + 小噪声）。
   真模型那条路在 test_face_job.py / 试点里验证。
"""
from __future__ import annotations

import json
import random
import sqlite3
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

from _common import Report  # noqa: E402

R = Report("阶段21 人脸（存储 / 聚类 / 按人查）")

DIM = 512


def fresh_db(tmp: Path, name: str = "test.db"):
    import faces as fc
    import mini_media_db as mdb
    db = tmp / name
    con = mdb.connect(str(db))
    fc.ensure_face_schema(con)
    con.commit()
    return con, db


def add_asset(con, path: str, sha: str = "s1") -> int:
    cur = con.execute(
        "INSERT INTO assets(path, sha256, size_bytes, mtime) VALUES(?,?,?,?)",
        (path, sha, 100, 1.0))
    con.commit()
    return int(cur.lastrowid)


def base_vec(person: int) -> list[float]:
    """第 person 个人的基向量：只在 person 这个维度上有值（互相正交）。"""
    v = [0.0] * DIM
    v[person] = 1.0
    return v


def face_of(person: int, rng: random.Random, noise: float = 0.05) -> list[float]:
    """某个人的一张脸 = 基向量 + 小噪声（不归一化，交给 write_faces 归一化）。"""
    v = base_vec(person)
    for i in range(DIM):
        v[i] += rng.uniform(-noise, noise)
    return v


def face_rows(person: int, n_frames: int, rng: random.Random, *, faces_per_frame: int = 1):
    return [{"frame_idx": i,
             "faces": [{"box": [1.0, 2.0, 3.0, 4.0], "conf": 0.9,
                        "gender": "F", "age": 30.0,
                        "embedding": face_of(person, rng)}
                       for _ in range(faces_per_frame)]}
            for i in range(n_frames)]


def main() -> int:
    import faces as fc
    rng = random.Random(20261205)
    with tempfile.TemporaryDirectory(prefix="mm-faces-") as td:
        tmp = Path(td)
        data_dir = tmp / "data"
        data_dir.mkdir()

        # ══════════════ A. 编解码 / 归一化 ══════════════
        R.section("A 归一化与点积")
        v = fc.normalize([3.0, 4.0] + [0.0] * (DIM - 2))
        R.check("归一化后模长是 1", round(sum(x * x for x in v) ** 0.5, 6), 1.0)
        R.check("点积 = 余弦（同一向量）", round(fc.dot(v, v), 6), 1.0)
        w = fc.normalize([0.0, 0.0] + [1.0] + [0.0] * (DIM - 3))
        R.check("正交向量点积 = 0", round(fc.dot(v, w), 6), 0.0)
        R.check("零向量原样返回（不除零）", fc.normalize([0.0, 0.0]), [0.0, 0.0])
        R.check("维度不同的向量不炸", fc.dot([1.0], [1.0, 2.0]), 1.0)
        R.check("空向量点积 = 0", fc.dot([], [1.0]), 0.0)

        # ══════════════ B. 存储 ══════════════
        R.section("B 存储：写 / 幂等 / 先删后插 / 级联删除")
        con, db = fresh_db(tmp)
        a = add_asset(con, "4月17号/a.mp4", "sa")
        b = add_asset(con, "4月19号/b.mp4", "sb")
        c = add_asset(con, "4月22号/c.mp4", "sc")

        got = fc.write_faces(con, a, face_rows(0, 4, rng), sha256="sa")
        R.check("写了 4 张脸", got["written"], 4)
        R.check("skipped = 0", got["skipped"], 0)
        R.check("库里 4 行", con.execute(
            "SELECT count(*) FROM face_detections").fetchone()[0], 4)
        R.check("存的是 512 维", con.execute(
            "SELECT dim FROM face_detections LIMIT 1").fetchone()[0], DIM)
        R.check("存的是归一化向量", round(sum(
            x * x for x in fc.decode_vec(con.execute(
                "SELECT embedding FROM face_detections LIMIT 1").fetchone()[0])
        ) ** 0.5, 5), 1.0)
        R.check("face_runs 记了一行", con.execute(
            "SELECT count(*) FROM face_runs").fetchone()[0], 1)

        # 重算一遍：不能越堆越多
        fc.write_faces(con, a, face_rows(0, 4, rng), sha256="sa")
        R.check("重算一遍还是 4 行（不堆行）", con.execute(
            "SELECT count(*) FROM face_detections").fetchone()[0], 4)

        # 脸数变少：旧行不能留下（幽灵脸）
        fc.write_faces(con, a, face_rows(0, 2, rng), sha256="sa")
        R.check("脸数变少 → 只剩 2 行（不留幽灵）", con.execute(
            "SELECT count(*) FROM face_detections").fetchone()[0], 2)
        R.check("脸数变少 → face_runs 仍是一行", con.execute(
            "SELECT count(*) FROM face_runs").fetchone()[0], 1)

        # 没识别出脸的视频也要记 run（不然每次重跑都白烧）
        fc.write_faces(con, c, [{"frame_idx": 0, "faces": []}], sha256="sc")
        R.check("没脸的视频也记了 run", con.execute(
            "SELECT count(*) FROM face_runs WHERE asset_id=?", (c,)).fetchone()[0], 1)
        R.check("没脸的视频没有脸行", con.execute(
            "SELECT count(*) FROM face_detections WHERE asset_id=?", (c,)).fetchone()[0], 0)

        # 坏数据被跳过
        got = fc.write_faces(con, b, [
            {"frame_idx": 0, "faces": [{"box": [1, 2, 3, 4], "embedding": []}]},
            {"faces": [{"box": [1, 2, 3, 4], "embedding": [1.0]}]},
            {"frame_idx": 1, "faces": [{"box": [1, 2], "embedding": [1.0]}]},
        ], sha256="sb")
        R.check("三条坏数据都被跳过", got["skipped"], 3)
        R.check("坏数据不写行", con.execute(
            "SELECT count(*) FROM face_detections WHERE asset_id=?", (b,)).fetchone()[0], 0)

        # 级联删除
        fc.write_faces(con, b, face_rows(1, 3, rng), sha256="sb")
        R.check("b 有 3 张脸", con.execute(
            "SELECT count(*) FROM face_detections WHERE asset_id=?", (b,)).fetchone()[0], 3)
        con.execute("DELETE FROM assets WHERE asset_id=?", (b,))
        con.commit()
        R.check("删素材 → 脸被级联清掉", con.execute(
            "SELECT count(*) FROM face_detections WHERE asset_id=?", (b,)).fetchone()[0], 0)
        R.check("删素材 → run 也被清掉", con.execute(
            "SELECT count(*) FROM face_runs WHERE asset_id=?", (b,)).fetchone()[0], 0)

        # ══════════════ C. 聚类 ══════════════
        R.section("C 聚类：三组人分得开")
        con2, _ = fresh_db(tmp, "cluster.db")
        ids = [add_asset(con2, f"d{i}/v{i}.mp4", f"s{i}") for i in range(9)]
        # 0/1/2 号素材是 0 号人，3/4/5 是 1 号人，6/7/8 是 2 号人
        for i, aid in enumerate(ids):
            fc.write_faces(con2, aid, face_rows(i // 3, 3, rng), sha256=f"s{i}")
        R.check("新库里有 27 张脸", con2.execute(
            "SELECT count(*) FROM face_detections").fetchone()[0], 27)

        res = fc.cluster_faces(con2, threshold=0.30)
        R.check("聚成 3 个簇", res["clusters"], 3)
        R.check("阈值记在返回值里", res["threshold"], 0.30)
        R.check("cluster_meta 记了一行", con2.execute(
            "SELECT count(*) FROM face_cluster_meta").fetchone()[0], 1)
        R.check("每张脸都有簇号", con2.execute(
            "SELECT count(*) FROM face_detections WHERE cluster_id IS NULL"
        ).fetchone()[0], 0)
        # 同一个人必须全在一个簇里
        groups = {}
        for aid, cid in con2.execute(
                "SELECT asset_id, cluster_id FROM face_detections"):
            groups.setdefault(aid, set()).add(int(cid))
        R.check_true("每个素材的 3 张脸都在同一个簇",
                     all(len(v) == 1 for v in groups.values()),
                     str({k: sorted(v) for k, v in groups.items()}))
        people = {frozenset(v) for v in groups.values()}
        R.check("9 个素材分成 3 组人", len(people), 3)
        R.check("簇号从 1 开始且连续", sorted(
            {int(r[0]) for r in con2.execute(
                "SELECT DISTINCT cluster_id FROM face_detections")}), [1, 2, 3])

        # 重聚类：幂等（簇数不变）
        res2 = fc.cluster_faces(con2, threshold=0.30)
        R.check("重聚类还是 3 个簇", res2["clusters"], 3)
        R.check("重聚类不新增行", con2.execute(
            "SELECT count(*) FROM face_detections").fetchone()[0], 27)

        # 三个门槛全调到 1.1（比任何两张脸都远）→ 每张脸一个簇。
        # ⚠️ 三个都要调：threshold 只管 leader 初始化，
        #    合并那一步用的是 merge_mean / merge_floor。
        res3 = fc.cluster_faces(con2, threshold=1.1, merge_mean=1.1,
                                merge_floor=1.1)
        R.check("门槛全 1.1 → 27 个簇（每张脸一个）", res3["clusters"], 27)
        R.check("单张脸簇数记对了", res3["singletons"], 27)
        # 只把合并的门槛调高：leader 还是按 0.30 分成 3 组，但一组都合不动
        res3b = fc.cluster_faces(con2, threshold=0.30, merge_mean=1.1)
        R.check("只调高 merge_mean → 还是 3 个簇", res3b["clusters"], 3)

        # 识别参数签名：改了 min_face 之类 → 要重识别
        sig = fc.params_signature(1280, 0.5, 32)
        R.check("参数签名能读", sig, "det1280/conf0.50/min32")
        R.check("换了 min_face 签名就变", fc.params_signature(1280, 0.5, 24) != sig, True)
        # 调回来
        R.check("调回默认 → 又是 3 个簇",
                fc.cluster_faces(con2, threshold=0.30)["clusters"], 3)

        # 空库聚类不炸
        con3, _ = fresh_db(tmp, "empty.db")
        res4 = fc.cluster_faces(con3)
        R.check("空库聚类 → 0 个簇", res4["clusters"], 0)
        R.check("空库聚类不抛", res4["faces"], 0)
        R.check("空库没有 cluster_meta", fc.cluster_info(con3), None)

        # ══════════════ D. 按人查 ══════════════
        R.section("D 按人查素材（素材级）")
        hits = fc.cluster_assets(con2, [1])
        R.check("簇 1 命中 3 个素材", len(hits), 3)
        R.check("每个素材命中 3 帧", sorted(h["hits"] for h in hits), [3, 3, 3])
        R.check("带路径", all(h["path"] for h in hits), True)
        R.check("frames 里有 (帧号, 第几张脸, 置信度)",
                all(len(f) == 3 and f[2] == 0.9 for h in hits for f in h["frames"]), True)

        # 多簇 = AND（两个人都出镜才算）
        # 造一个素材：0 号人和 1 号人同框。
        #
        # ⚠️ 一帧里的两张脸必须是 (frame_idx, face_idx) 两个**不同的键** ——
        #    写成两个 frame_idx=0 / face_idx=0 的行，后写的会把先写的替换掉
        #    （UNIQUE + INSERT OR REPLACE），同框就变成只有一个人了。
        d = add_asset(con2, "d9/both.mp4", "s9")
        rows = [{"frame_idx": i,
                 "faces": [{"box": [1.0, 2.0, 3.0, 4.0], "conf": 0.9,
                            "gender": "F", "age": 30.0, "embedding": face_of(0, rng)},
                           {"box": [5.0, 6.0, 7.0, 8.0], "conf": 0.8,
                            "gender": "M", "age": 40.0, "embedding": face_of(1, rng)}]}
                for i in range(2)]
        fc.write_faces(con2, d, rows, sha256="s9")
        R.check("同框素材有 4 张脸（2 帧 × 2 人）", con2.execute(
            "SELECT count(*) FROM face_detections WHERE asset_id=?", (d,)).fetchone()[0], 4)
        fc.cluster_faces(con2, threshold=0.30)
        # 0 号人和 1 号人各 11 张脸（9 + 同框的 2），2 号人 9 张 —— 按大小排，1/2 号簇是他们俩
        both = fc.cluster_assets(con2, [1, 2])
        R.check("两个人都出镜 → 只命中同框那个素材", [h["path"] for h in both], ["d9/both.mp4"])
        R.check("同框素材命中 2 帧", both[0]["hits"] if both else 0, 2)
        one = fc.cluster_assets(con2, [1])
        R.check("只查一个人 → 命中 4 个素材", len(one), 4)
        R.check("命中多的排前面", one[0]["hits"] >= one[-1]["hits"], True)
        R.check("不存在的簇 → 空", fc.cluster_assets(con2, [99]), [])
        R.check("空簇列表 → 空", fc.cluster_assets(con2, []), [])

        # ══════════════ J. 聚类的两种错：链式 + 同帧冲突 ══════════════
        R.section("J 聚类：链式合并 / 同帧冲突 都被拦下")

        def unit(v):
            return fc.normalize(v)

        def vec_at(pairs):
            v = [0.0] * DIM
            for idx, val in pairs:
                v[idx] = val
            return unit(v)

        # 链式：A 像 B（0.40）、B 像 C（0.92）、A 跟 C 完全不像（0）
        A = vec_at([(0, 1.0)])
        B = vec_at([(0, 0.40), (1, 0.92)])
        C = vec_at([(1, 1.0)])
        R.check("造出来的余弦 A·B", round(fc.dot(A, B), 2), 0.40)
        R.check("造出来的余弦 B·C", round(fc.dot(B, C), 2), 0.92)
        R.check("造出来的余弦 A·C", round(fc.dot(A, C), 2), 0.0)
        con5, _ = fresh_db(tmp, "chain.db")
        aid = add_asset(con5, "x/chain.mp4", "sc")
        con5.execute(
            "INSERT OR REPLACE INTO frame_sets"
            "(asset_id, sha256, zip_path, frame_count, duration_s, algo_ver, tier, total_bytes)"
            " VALUES(?,?,?,?,?,?,?,?)", (aid, "sc", "frames/x.zip", 3, 3.0, 2, "dense", 1))
        con5.commit()
        fc.write_faces(con5, aid, [
            {"frame_idx": 0, "faces": [{"box": [0, 0, 50, 50], "conf": 0.9, "embedding": A}]},
            {"frame_idx": 1, "faces": [{"box": [0, 0, 50, 50], "conf": 0.9, "embedding": B}]},
            {"frame_idx": 2, "faces": [{"box": [0, 0, 50, 50], "conf": 0.9, "embedding": C}]},
        ], sha256="sc")
        r = fc.cluster_faces(con5, threshold=0.30)
        cids = {f["frame_idx"]: f["cluster_id"] for f in fc.load_all_faces(con5)}
        R.check("链式：A 跟 C 不在同一个簇（这是关键）", cids[0] != cids[2], True)
        R.check("链式：B 只跟其中一个人在一起", len({cids[0], cids[1], cids[2]}), 2)
        R.check("链式：2 个簇", r["clusters"], 2)
        # ⚠️ 具体是 {A,B}+{C} 还是 {B,C}+{A} 取决于扫描顺序（leader 是第一张脸）——
        #    两种都是「完全链接」允许的结果；要保证的只是 A 和 C 绝不在一起。

        # 同帧冲突：同一帧里的两张脸不可能是同一个人
        #   P1、P2 很像（0.9）；Q 跟 P1 只有 0.35 —— 三张脸在同一帧
        P1 = vec_at([(0, 1.0)])
        P2 = unit([P1[i] + (0.1 if i == 2 else 0.0) for i in range(DIM)])
        Q = vec_at([(0, 0.35), (3, 0.94)])
        con6, _ = fresh_db(tmp, "conflict.db")
        aid6 = add_asset(con6, "y/conflict.mp4", "sf")
        fc.write_faces(con6, aid6, [
            {"frame_idx": 0, "faces": [
                {"box": [0, 0, 50, 50], "conf": 0.9, "embedding": P1},
                {"box": [60, 0, 110, 50], "conf": 0.9, "embedding": P2},
                {"box": [120, 0, 170, 50], "conf": 0.9, "embedding": Q},
            ]},
        ], sha256="sf")
        fc.cluster_faces(con6, threshold=0.30)
        got = {f["face_idx"]: f["cluster_id"] for f in fc.load_all_faces(con6)}
        R.check("同帧：P1 跟 P2 在一个簇", got[0] == got[1], True)
        R.check("同帧：Q 被拦在外面", got[2] != got[0], True)

        # 重复检测（同一张脸被检两次，余弦 > 0.8）不算冲突
        con7, _ = fresh_db(tmp, "dup.db")
        aid7 = add_asset(con7, "z/dup.mp4", "sd")
        fc.write_faces(con7, aid7, [
            {"frame_idx": 0, "faces": [
                {"box": [0, 0, 50, 50], "conf": 0.9, "embedding": P1},
                {"box": [2, 2, 52, 52], "conf": 0.8, "embedding": P2},
            ]},
        ], sha256="sd")
        fc.cluster_faces(con7, threshold=0.30)
        got7 = {f["face_idx"]: f["cluster_id"] for f in fc.load_all_faces(con7)}
        R.check("重复检测（>0.8）留在同一个簇", got7[0] == got7[1], True)
        con5.close(); con6.close(); con7.close()

        # limit
        R.check("limit 生效", len(fc.cluster_assets(con2, [1], limit=2)), 2)

        # ══════════════ E. people.json ══════════════
        R.section("E people.json：名字是唯一真相源")
        R.check("一开始没有 people.json", fc.load_people(data_dir)["clusters"], [])
        people = fc.build_people(con2, threshold=0.30)
        R.check("build_people 出 3 个簇", len(people["clusters"]), 3)
        R.check("阈值记进 json", people["thresholds"]["face"], 0.30)
        R.check("新簇的名字是空的", all(c["label"] == "" for c in people["clusters"]), True)
        R.check("每个簇有代表帧", all(c["samples"] for c in people["clusters"]), True)
        fc.save_people(data_dir, people)
        R.check("文件写出来了", fc.people_path(data_dir).is_file(), True)
        R.check("读回来一样", fc.load_people(data_dir)["clusters"], people["clusters"])

        # 改名
        cid_of_first = people["clusters"][0]["id"]
        fc.set_labels(data_dir, {cid_of_first: " 测试人物A "})
        back = fc.load_people(data_dir)
        R.check("改名写进去了（并去掉首尾空格）",
                [c for c in back["clusters"] if c["id"] == cid_of_first][0]["label"], "测试人物A")
        R.check("别的簇名字没动",
                [c for c in back["clusters"] if c["id"] != cid_of_first][0]["label"], "")

        # build_people 带 old → 名字保住
        again = fc.build_people(con2, threshold=0.30, old=back)
        R.check("重新生成时名字没丢",
                [c for c in again["clusters"] if c["id"] == cid_of_first][0]["label"], "测试人物A")

        # 重新聚类 + 名字搬家
        before = fc.cluster_members(con2)
        fc.cluster_faces(con2, threshold=0.30)   # 簇号可能被重排
        after = fc.cluster_members(con2)
        moved = fc.remap_labels(before, after, back)
        names = [c["label"] for c in moved["clusters"] if c["label"]]
        R.check("搬家后「测试人物A」还在（且只有一个）", names, ["测试人物A"])

        # 坏文件不抛
        fc.people_path(data_dir).write_text("{ 不是 json", encoding="utf-8")
        R.check("坏 json → 返回空骨架", fc.load_people(data_dir)["clusters"], [])
        fc.people_path(data_dir).write_text("[]", encoding="utf-8")
        R.check("json 是数组 → 返回空骨架", fc.load_people(data_dir)["clusters"], [])

        # ══════════════ F. 健康状况 ══════════════
        R.section("F 健康状况")
        h = fc.face_health(con2)
        R.check("faces 数对", h["faces"], con2.execute(
            "SELECT count(*) FROM face_detections").fetchone()[0])
        R.check("clusters 数对", h["clusters"], 3)
        R.check("记了阈值", h["threshold"], 0.30)
        R.check("维度 512", h["dim"], 512)
        R.check("model 写对了", h["model"], fc.DEFAULT_MODEL)
        R.check("归类完之后没有「还没归类的脸」", h["unclustered"], 0)
        # 归类跑到一半 / 还没跑：这个数 = 全部脸数。
        # 界面靠它把「归类还没跑完」和「这个人没出镜」分开说。
        saved = con2.execute(
            "SELECT asset_id, frame_idx, face_idx, cluster_id FROM face_detections "
            "WHERE asset_id=(SELECT min(asset_id) FROM face_detections)").fetchall()
        con2.execute("UPDATE face_detections SET cluster_id=NULL "
                     "WHERE asset_id=(SELECT min(asset_id) FROM face_detections)")
        con2.commit()
        h2 = fc.face_health(con2)
        R.check("把一个素材的脸清掉簇号 → unclustered 等于这些脸的张数",
                h2["unclustered"], len(saved))
        R.check("faces 总数不变", h2["faces"], h["faces"])
        # 原样恢复，别影响后面的用例
        con2.executemany(
            "UPDATE face_detections SET cluster_id=? "
            "WHERE asset_id=? AND frame_idx=? AND face_idx=?",
            [(c, a, f, i) for a, f, i, c in saved])
        con2.commit()
        R.check("恢复后 unclustered 回到 0", fc.face_health(con2)["unclustered"], 0)

        # ══════════════ H. 管线：plan ══════════════
        R.section("H 管线 plan：算过的不重算")
        import face_pipeline as fp
        con4, _ = fresh_db(tmp, "pipe.db")
        zs = {}
        for name, sha in (("p1", "s1"), ("p2", "s2")):
            aid = add_asset(con4, f"{name}/v.mp4", sha)
            rel = f"frames/{name}.zip"
            zp = tmp / rel
            zp.parent.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(str(zp), "w") as z:
                z.writestr("000.jpg", b"\xff\xd8\xff\xe0" + b"\x00" * 50)
                z.writestr("001.jpg", b"\xff\xd8\xff\xe0" + b"\x01" * 50)
                z.writestr("meta.json", json.dumps({
                    "frames": [{"idx": 0, "member": "000.jpg", "t": 1.0},
                               {"idx": 1, "member": "001.jpg", "t": 2.0}]}))
            con4.execute(
                "INSERT OR REPLACE INTO frame_sets"
                "(asset_id, sha256, zip_path, frame_count, duration_s, algo_ver,"
                " tier, total_bytes) VALUES(?,?,?,?,?,?,?,?)",
                (aid, sha, rel, 2, 3.0, 2, "dense", 120))
            con4.commit()
            zs[name] = aid

        R.check("两个视频都要识别", len(fp.plan(con4)), 2)
        R.check("only 只挑一个", [i["asset_id"] for i in fp.plan(con4, only=[zs["p1"]])],
                [zs["p1"]])
        R.check("only 传空列表 → 一个都不做", fp.plan(con4, only=[]), [])

        # 没有帧集的素材不进计划（没法识别，也不该反复尝试）
        nozip = add_asset(con4, "p3/nozip.mp4", "s3")
        R.check("没有帧集的素材不在计划里",
                nozip not in [i["asset_id"] for i in fp.plan(con4)], True)

        # ══════════════ I. 管线：run_pipeline（假 worker） ══════════════
        R.section("I 管线 run_pipeline：假 worker")
        real_batch = fp.face_batch

        def fake_batch(zip_path, frames, **kw):
            """p1 每帧 1 张脸，p2 一张脸都没有。"""
            if str(zip_path).endswith("p1.zip"):
                return [{"idx": fr["idx"],
                         "faces": [{"box": [1, 2, 30, 40], "conf": 0.9,
                                    "embedding_b64": fc.encode_vec_b64(face_of(0, rng))}]}
                        for fr in frames]
            return [{"idx": fr["idx"], "faces": []} for fr in frames]

        fp.face_batch = fake_batch
        try:
            st = fp.run_pipeline(con4, tmp)
            R.check("total = 2", st["total"], 2)
            R.check("两个都成功（没认出脸也算成功）", st["encoded"], 2)
            R.check("认出 2 张脸", st["faces"], 2)
            R.check("一张脸都没有的视频记在 skipped", st["skipped"], 1)
            R.check("没有失败", st["failed"], 0)
            R.check("没被叫停", st["stopped"], 0)
            R.check("库里 2 张脸", con4.execute(
                "SELECT count(*) FROM face_detections").fetchone()[0], 2)
            R.check("两个视频都记了 run", con4.execute(
                "SELECT count(*) FROM face_runs").fetchone()[0], 2)

            # 幂等：再跑一次什么都不做
            R.check("再跑一次 → 计划为空", fp.plan(con4), [])
            st2 = fp.run_pipeline(con4, tmp)
            R.check("再跑一次 total = 0", st2["total"], 0)
            R.check("再跑一次不新增脸", con4.execute(
                "SELECT count(*) FROM face_detections").fetchone()[0], 2)

            # 帧档位变了 → 要重识别
            con4.execute("UPDATE frame_sets SET tier='standard'")
            con4.commit()
            R.check("帧档位变了 → 2 个待识别", len(fp.plan(con4)), 2)
            con4.execute("UPDATE frame_sets SET tier='dense'")
            con4.commit()

            # 内容变了 → 要重识别
            con4.execute("UPDATE assets SET sha256='new' WHERE asset_id=?", (zs["p1"],))
            con4.commit()
            R.check("内容变了 → 1 个待识别", len(fp.plan(con4)), 1)
            con4.execute("UPDATE assets SET sha256='s1' WHERE asset_id=?", (zs["p1"],))
            con4.commit()

            # 识别参数变了 → 要重识别（min_face 32 → 24）
            R.check("参数没变 → 0 个", len(fp.plan(con4, params="det1280/conf0.50/min32")), 0)
            R.check("min_face 变了 → 2 个",
                    len(fp.plan(con4, params="det1280/conf0.50/min24")), 2)

            # 模型变了 / 算法版本变了 / force
            R.check("模型变了 → 2 个", len(fp.plan(con4, model="other")), 2)
            R.check("算法版本变了 → 2 个", len(fp.plan(con4, algo_ver=99)), 2)
            R.check("force → 2 个", len(fp.plan(con4, force=True)), 2)
            R.check("都没变 → 0 个", len(fp.plan(con4)), 0)

            # worker 报错：一个挂不能带倒整条管线
            def boom(zip_path, frames, **kw):
                if str(zip_path).endswith("p1.zip"):
                    raise RuntimeError("worker 炸了")
                return [{"idx": fr["idx"], "faces": []} for fr in frames]
            fp.face_batch = boom
            errs = []
            st3 = fp.run_pipeline(con4, tmp, force=True,
                                  on_error=lambda p, m: errs.append((p, m)))
            R.check("一个失败", st3["failed"], 1)
            R.check("另一个照样成功", st3["encoded"], 1)
            R.check("失败有报错信息", errs and "worker 炸了" in errs[0][1], True)

            # 暂停：一开始就返回 True → 一个都不做
            st4 = fp.run_pipeline(con4, tmp, force=True, stop_check=lambda: True)
            R.check("一开始就叫停 → stopped", st4["stopped"], 1)
            R.check("一开始就叫停 → 一个都没做", st4["done"], 0)

            # 帧集 zip 不在 → 算失败，不是崩
            (tmp / "frames" / "p1.zip").unlink()
            st5 = fp.run_pipeline(con4, tmp, force=True, only=[zs["p1"]])
            R.check("zip 不在 → 记失败", st5["failed"], 1)
            R.check("zip 不在 → 不崩", st5["encoded"], 0)
        finally:
            fp.face_batch = real_batch

        # ══════════════ G. 纯标准库 ══════════════
        R.section("G 核心模块纯标准库")
        for name in ("faces.py", "face_pipeline.py"):
            src = (STAGE0_DIR / name).read_text(encoding="utf-8")
            bad = [m for m in ("import numpy", "import torch", "import onnxruntime",
                               "import cv2", "from PIL", "import PIL",
                               "import fastapi", "import insightface")
                   if m in src]
            R.check_true(f"{name} 没引第三方库", not bad, str(bad))
        src = (STAGE0_DIR / "faces.py").read_text(encoding="utf-8")
        R.check_true("faces.py 没自己再写一份编解码（复用 vectors）",
                     "from vectors import" in src)

        con.close()
        con2.close()
        con3.close()
    return R.finish()


if __name__ == "__main__":
    sys.exit(main())
