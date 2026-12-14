#!/usr/bin/env python3
"""阶段21b：参考人物（上传肖像照片）—— 存储层测试。

跑法：
    python3 -I tests/test_people_refs.py

测什么：
  A. 建表 + 迁移：老库的 face_detections 也会有 person_id / person_score 两列
  B. 人物：新建 / 重名 / 改名 / 阈值 / 列表
  C. 照片入库：0 张脸拒收、1 张脸入库、多张脸「待选脸」、重复上传、格式不对
  D. 点选哪张脸：选太小的不行、选完不能重选、越界不行
  E. 原型 / 离群照片（只看数值）
  F. 删除：删照片、删人物（脸退回「其他」、照片文件删掉）
  G. 管线：ingest_photo / pick_photo_face 用**假 worker**（不跑真模型）
  H. 纯标准库断言

⚠️ 不跑真模型 —— 真模型那一段（worker 单图模式）在真库上单独做数值核对，
   不进自动测试（要 face venv + 权重）。
"""
from __future__ import annotations

import shutil
import sys
import tempfile
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
STAGE0_DIR = TESTS_DIR.parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
if str(STAGE0_DIR) not in sys.path:
    sys.path.insert(0, str(STAGE0_DIR))

import faces as fc  # noqa: E402
import mini_media_db as mdb  # noqa: E402
import people_refs as pr  # noqa: E402
from _common import Report  # noqa: E402

R = Report("阶段21b 参考人物（存储层）")


def vec(axis: int, dim: int = 512, noise: float = 0.02) -> list[float]:
    """第 axis 维是 1、其余带一点噪声的向量（跟 test_faces 一个套路）。"""
    import random
    rng = random.Random(axis * 7 + 1)
    v = [rng.uniform(-noise, noise) for _ in range(dim)]
    v[axis] = 1.0
    return v


def face(axis: int, *, width: float = 400.0, index: int = 0) -> dict:
    return {"index": index,
            "box": [10.0 + index * 500, 10.0, 10.0 + index * 500 + width, 10.0 + width],
            "conf": 0.93, "width": width, "height": width,
            "embedding_b64": fc.encode_vec_b64(vec(axis))}


def fresh(tmp: Path, name: str = "refs.db") -> tuple:
    """一个干净的库 + 数据目录。返回 (con, data_dir)。"""
    d = tmp / name.replace(".db", "")
    d.mkdir(parents=True, exist_ok=True)
    con = mdb.connect(str(d / name))
    pr.ensure_schema(con)
    return con, d


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="mmrefs-"))
    try:
        # ══════════════ A. 建表 + 迁移 ══════════════
        R.section("A 建表 + 老库迁移")
        con, data_dir = fresh(tmp, "a.db")
        tables = {r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        R.check_true("people_refs 表建好了", "people_refs" in tables, str(sorted(tables)))
        R.check_true("people_ref_photos 表建好了", "people_ref_photos" in tables, "")
        cols = {r[1] for r in con.execute("PRAGMA table_info(face_detections)")}
        R.check_true("face_detections 有 person_id", "person_id" in cols, str(sorted(cols)))
        R.check_true("face_detections 有 person_score", "person_score" in cols, "")
        idx = {r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='index'")}
        R.check_true("按人物查的索引建好了", "idx_fd_person" in idx, str(sorted(idx)))

        # 迁移：一个**没有** person_id 的老库，ensure_schema 之后要有
        old = tmp / "old"
        old.mkdir(parents=True, exist_ok=True)
        con_old = mdb.connect(str(old / "old.db"))
        fc.ensure_face_schema(con_old)
        con_old.execute("INSERT INTO assets(path, sha256, size_bytes, mtime) "
                        "VALUES('a.mp4','s1',1,1.0)")
        aid = int(con_old.execute("SELECT asset_id FROM assets").fetchone()[0])
        fc.write_faces(con_old, aid, [{"frame_idx": 0, "faces": [
            {"box": [1, 1, 50, 50], "conf": 0.9, "embedding": vec(0)}]}])
        # 模拟「阶段21b 之前」的老库：把新加的两列和索引去掉
        con_old.execute("DROP INDEX IF EXISTS idx_fd_person")
        con_old.execute("ALTER TABLE face_detections DROP COLUMN person_score")
        con_old.execute("ALTER TABLE face_detections DROP COLUMN person_id")
        con_old.commit()
        before = {r[1] for r in con_old.execute("PRAGMA table_info(face_detections)")}
        R.check_true("老库里没有 person_id", "person_id" not in before, str(sorted(before)))
        pr.ensure_schema(con_old)
        after = {r[1] for r in con_old.execute("PRAGMA table_info(face_detections)")}
        R.check_true("迁移后有了", "person_id" in after, str(sorted(after)))
        n = con_old.execute("SELECT count(*) FROM face_detections "
                            "WHERE person_id IS NULL").fetchone()[0]
        R.check("已有的脸还在，而且都是「其他」", n, 1)
        con_old.close()

        # ══════════════ B. 人物 ══════════════
        R.section("B 人物：新建 / 重名 / 改名 / 阈值 / 列表")
        pid = pr.create_person(con, "测试人物A")
        R.check_true("新建返回 person_id", pid > 0, str(pid))
        R.check("find_person 找得到", pr.find_person(con, "测试人物A"), pid)
        R.check("名字带空格也能找到", pr.find_person(con, "  测试人物A "), pid)
        R.check_true("找不到的人返回 None", pr.find_person(con, "没有这个人") is None, "")
        try:
            pr.create_person(con, "测试人物A")
            R.check_true("重名应该报错", False, "没抛错")
        except pr.PeopleRefError as exc:
            R.check_true("重名报错", "测试人物A" in str(exc), str(exc))
        try:
            pr.create_person(con, "  ")
            R.check_true("空名字应该报错", False, "没抛错")
        except pr.PeopleRefError:
            R.check_true("空名字报错", True, "")
        try:
            pr.create_person(con, "编剧", threshold=1.5)
            R.check_true("阈值 1.5 应该报错", False, "没抛错")
        except pr.PeopleRefError:
            R.check_true("阈值越界报错", True, "")
        pid2 = pr.create_person(con, "编剧", threshold=0.38)
        R.check("默认阈值是 0.35",
                pr.effective_threshold(pr.require_person(con, pid)), 0.35)
        R.check("个人的阈值",
                pr.effective_threshold(pr.require_person(con, pid2)), 0.38)
        pr.set_threshold(con, pid, 0.42)
        R.check("改阈值", pr.require_person(con, pid)["threshold"], 0.42)
        pr.rename_person(con, pid, "测试人物A（导演）")
        R.check("改名", pr.require_person(con, pid)["name"], "测试人物A（导演）")
        try:
            pr.rename_person(con, pid, "编剧")
            R.check_true("改成别人的名字应该报错", False, "没抛错")
        except pr.PeopleRefError:
            R.check_true("改成别人的名字报错", True, "")
        R.check("列表里有两个人", len(pr.list_persons(con)), 2)

        # ══════════════ C. 照片入库 ══════════════
        R.section("C 照片入库：三种结局")
        raw = b"\xff\xd8\xff\xe0" + b"x" * 200
        r = pr.add_photo(con, data_dir, pid, "正面.jpg", raw, [face(0)])
        R.check("1 张脸 → 直接入库", r["status"], "ok")
        R.check_true("返回的 faces 不带特征向量",
                     "embedding_b64" not in r["faces"][0], str(r["faces"][0].keys()))
        photo_id = r["photo_id"]
        stored = pr.photo_abs_path(data_dir, pr.person_photos(con, pid)[0]["path"])
        R.check_true("照片文件真的写进去了", stored.is_file(), str(stored))
        R.check("文件内容一致", stored.read_bytes(), raw)
        ph = pr.person_photos(con, pid)[0]
        R.check("维度 512", ph["dim"], 512)
        R.check("记了是哪张脸", ph["face_index"], 0)
        R.check("记了图里有几张脸", ph["n_faces"], 1)
        v = fc.decode_vec(ph["embedding"])
        R.check_true("特征存的是归一化后的",
                     abs(sum(x * x for x in v) - 1.0) < 1e-5, str(sum(x * x for x in v)))

        try:
            pr.add_photo(con, data_dir, pid, "正面.jpg", raw, [face(0)])
            R.check_true("同一张图重复传应该报错", False, "没抛错")
        except pr.PeopleRefError as exc:
            R.check_true("重复上传报错", "传过" in str(exc), str(exc))
        try:
            pr.add_photo(con, data_dir, pid, "空的.jpg", b"x", [])
            R.check_true("0 张脸应该拒收", False, "没抛错")
        except pr.PeopleRefError as exc:
            R.check_true("0 张脸拒收", "没找到人脸" in str(exc), str(exc))
        R.check("拒收之后库里没多出行", len(pr.person_photos(con, pid)), 1)
        try:
            pr.add_photo(con, data_dir, pid, "笔记.txt", raw, [face(0)])
            R.check_true("不是图片应该拒收", False, "没抛错")
        except pr.PeopleRefError as exc:
            R.check_true("格式不对拒收", "格式" in str(exc), str(exc))

        r2 = pr.add_photo(con, data_dir, pid, "合影.jpg", b"\xff\xd8" + b"y" * 300,
                          [face(1, index=0), face(2, index=1), face(3, width=40.0, index=2)])
        R.check("多张脸 → 待选", r2["status"], "pick")
        R.check("列出了 3 张脸", len(r2["faces"]), 3)
        R.check("脸按序号排", [f["index"] for f in r2["faces"]], [0, 1, 2])
        ph2 = [p for p in pr.person_photos(con, pid) if p["photo_id"] == r2["photo_id"]][0]
        R.check_true("待选的照片没有特征", ph2["embedding"] is None, "")
        R.check("待选的照片文件存下来了",
                pr.photo_abs_path(data_dir, ph2["path"]).is_file(), True)
        R.check("列表里 pending 是 1",
                [p for p in pr.list_persons(con) if p["person_id"] == pid][0]["pending"], 1)

        # ══════════════ D. 点选哪张脸 ══════════════
        R.section("D 点选哪张脸")
        try:
            pr.pick_face(con, r2["photo_id"], 2, face(3, width=40.0, index=2))
            R.check_true("选太小的那张应该拒收", False, "没抛错")
        except pr.PeopleRefError as exc:
            R.check_true("脸太小拒收", "太小" in str(exc), str(exc))
        try:
            pr.pick_face(con, r2["photo_id"], 5, face(3, index=5))
            R.check_true("选不存在的序号应该报错", False, "没抛错")
        except pr.PeopleRefError as exc:
            R.check_true("越界报错", "没有第 5 张脸" in str(exc), str(exc))
        R.check_true("失败的点选不改变状态",
                     [p for p in pr.person_photos(con, pid)
                      if p["photo_id"] == r2["photo_id"]][0]["embedding"] is None, "")
        pick = pr.pick_face(con, r2["photo_id"], 1, face(2, index=1))
        R.check("点选成功", pick["status"], "ok")
        ph2 = [p for p in pr.person_photos(con, pid) if p["photo_id"] == r2["photo_id"]][0]
        R.check("记下选的是第 1 张", ph2["face_index"], 1)
        R.check_true("特征写进去了", ph2["embedding"] is not None, "")
        try:
            pr.pick_face(con, r2["photo_id"], 0, face(1, index=0))
            R.check_true("已经选过的不能再选", False, "没抛错")
        except pr.PeopleRefError as exc:
            R.check_true("重复点选报错", "已经选好" in str(exc), str(exc))

        # ══════════════ E. 原型 / 离群 ══════════════
        R.section("E 原型 / 离群照片")
        embs = pr.ready_embeddings(con, pid)
        R.check("两张可用照片", len(embs), 2)
        proto = pr.prototype(embs)
        R.check("原型是 512 维", len(proto), 512)
        R.check_true("原型是单位向量", abs(fc.dot(proto, proto) - 1.0) < 1e-6,
                     str(fc.dot(proto, proto)))
        R.check("两个人差得远（正交）→ 互相都不像",
                len(pr.outlier_photos(con, pid)), 0)
        # 再加两张同一个人的 → 现在 4 张里有 1 张离群
        pr.add_photo(con, data_dir, pid, "侧脸.jpg", b"\xff\xd8" + b"a" * 50,
                     [face(0)])
        pr.add_photo(con, data_dir, pid, "片场.jpg", b"\xff\xd8" + b"b" * 50,
                     [face(0)])
        out = pr.outlier_photos(con, pid)
        R.check("离群的是那张合影里选的「别人」", len(out), 1)
        R.check_true("离群相似度很低", out and out[0]["sim"] < 0.2, str(out))
        R.check("不到 3 张不做判断",
                pr.outlier_photos(con, pid2), [])

        # ══════════════ B2. 阈值档位 ══════════════
        R.section("B2 阈值档位：粗略 / 标准 / 精细")
        R.check("标准档就是默认阈值",
                pr.THRESHOLD_PRESETS["standard"], pr.DEFAULT_REF_THRESHOLD)
        R.check_true("粗略比标准低、精细比标准高",
                     pr.THRESHOLD_PRESETS["rough"] < pr.DEFAULT_REF_THRESHOLD
                     < pr.THRESHOLD_PRESETS["fine"],
                     str(pr.THRESHOLD_PRESETS))
        R.check("档位名 → 阈值", pr.preset_threshold("fine"),
                pr.THRESHOLD_PRESETS["fine"])
        R.check("标准档 → 默认阈值", pr.preset_threshold("standard"), 0.35)
        try:
            pr.preset_threshold("随便")
            R.check_true("未知档位应该报错", False, "没抛")
        except pr.PeopleRefError:
            R.check_true("未知档位报错", True, "")
        R.check("阈值 → 档位（标准）", pr.preset_of(0.35), "standard")
        R.check("阈值 → 档位（粗略）", pr.preset_of(0.30), "rough")
        R.check_true("自己填的数不属于任何档位",
                     pr.preset_of(0.37) is None, str(pr.preset_of(0.37)))

        # ══════════════ F. 删除 ══════════════
        R.section("F 删除照片 / 删除人物")
        con.execute("INSERT INTO assets(path, sha256, size_bytes, mtime) "
                    "VALUES('v.mp4','s',1,1.0)")
        aid = int(con.execute("SELECT asset_id FROM assets").fetchone()[0])
        fc.write_faces(con, aid, [{"frame_idx": 0, "faces": [
            {"box": [1, 1, 50, 50], "conf": 0.9, "embedding": vec(0)}]}])
        con.execute("UPDATE face_detections SET person_id=?, person_score=0.7",
                    (pid,))
        con.commit()
        paths = [pr.photo_abs_path(data_dir, p["path"])
                 for p in pr.person_photos(con, pid)]
        res = pr.delete_person(con, data_dir, pid)
        R.check("删人物：照片数", res["photos"], 4)
        R.check("删人物：脸退回「其他」", res["faces_back_to_other"], 1)
        R.check_true("删人物：库里没有了", pr.get_person(con, pid) is None, "")
        R.check_true("删人物：照片文件删掉了",
                     not any(p.exists() for p in paths), str(paths))
        n = con.execute("SELECT count(*) FROM face_detections "
                        "WHERE person_id IS NOT NULL").fetchone()[0]
        R.check("脸还在，只是不属于任何人了", n, 0)
        R.check("脸没被删掉",
                con.execute("SELECT count(*) FROM face_detections").fetchone()[0], 1)
        try:
            pr.delete_person(con, data_dir, pid)
            R.check_true("删不存在的人应该报错", False, "没抛错")
        except pr.PeopleRefError:
            R.check_true("删不存在的人报错", True, "")

        # 删单张照片
        r3 = pr.add_photo(con, data_dir, pid2, "a.jpg", b"\xff\xd8" + b"c" * 50,
                          [face(5)])
        p3 = pr.photo_abs_path(data_dir, pr.person_photos(con, pid2)[0]["path"])
        pr.delete_photo(con, data_dir, r3["photo_id"])
        R.check("删照片：库里没有了", len(pr.person_photos(con, pid2)), 0)
        R.check_true("删照片：文件删掉了", not p3.exists(), str(p3))
        con.close()

        # ══════════════ G. 管线（假 worker） ══════════════
        R.section("G 管线 ingest_photo / pick_photo_face（假 worker）")
        import face_pipeline as fp
        con, data_dir = fresh(tmp, "g.db")
        pid = pr.create_person(con, "测试人物A")
        calls: list = []

        def fake_detect(raw, *, det_size=1280, conf=0.5, min_face=16,
                        embed=-1, env_var="", timeout=300):
            calls.append(embed)
            faces = [face(0, index=0), face(1, index=1)]
            for f in faces:
                if embed == -1 or embed == f["index"]:
                    f["embedding_b64"] = fc.encode_vec_b64(vec(f["index"]))
                else:
                    f.pop("embedding_b64", None)
            return {"w": 1280, "h": 720, "faces": faces}

        orig = fp.detect_image
        fp.detect_image = fake_detect
        try:
            # 多张脸：先只检测（embed=None），再点选
            r = fp.ingest_photo(con, data_dir, pid, "合影.jpg", b"\xff\xd8abc")
            R.check("多张脸 → 待选", r["status"], "pick")
            R.check("第一次只检测不算特征", calls[0], None)
            pick = fp.pick_photo_face(con, data_dir, r["photo_id"], 1)
            R.check("点选后只算被选的那张", calls[1], 1)
            R.check("点选成功", pick["face_index"], 1)

            # 一张脸：检测一次 + 单独算一次特征
            calls.clear()

            def one_face(raw, *, det_size=1280, conf=0.5, min_face=16,
                         embed=-1, env_var="", timeout=300):
                calls.append(embed)
                f = face(0, index=0)
                if embed != 0:
                    f.pop("embedding_b64", None)
                return {"w": 800, "h": 800, "faces": [f]}

            fp.detect_image = one_face
            r = fp.ingest_photo(con, data_dir, pid, "单人.jpg", b"\xff\xd8def")
            R.check("一张脸 → 直接入库", r["status"], "ok")
            R.check("先检测再算特征", calls, [None, 0])

            fp.detect_image = lambda *a, **k: {"w": 10, "h": 10, "faces": []}
            try:
                fp.ingest_photo(con, data_dir, pid, "风景.jpg", b"\xff\xd8ghi")
                R.check_true("没有脸应该拒收", False, "没抛错")
            except pr.PeopleRefError as exc:
                R.check_true("没有脸拒收", "没找到人脸" in str(exc), str(exc))
        finally:
            fp.detect_image = orig
        con.close()

        # ══════════════ I. 归类 ══════════════
        R.section("I 归类：把脸分给参考人物")
        import math

        def unit(v):
            n = math.sqrt(sum(x * x for x in v))
            return [x / n for x in v]

        def e(axis):
            v = [0.0] * 512
            v[axis] = 1.0
            return v

        def like(axis, noise=0.03, seed=0):
            import random
            rng = random.Random(seed * 131 + axis)
            v = [rng.uniform(-noise, noise) for _ in range(512)]
            v[axis] = 1.0
            return unit(v)

        def mix(a, b, w):
            return unit([w * x + (1 - w) * y for x, y in zip(e(a), e(b))])

        def add_asset(con, name):
            con.execute("INSERT INTO assets(path, sha256, size_bytes, mtime) "
                        "VALUES(?,?,?,?)", (name, name, 1, 1.0))
            return int(con.execute("SELECT asset_id FROM assets WHERE path=?",
                                   (name,)).fetchone()[0])

        def put(con, aid, frames):
            """⚠️ 一个素材要**一次**写完 —— write_faces 是「先删后插」，
            分两次写的话第二帧会把第一帧删掉（阶段21 的测试踩过同样的坑）。"""
            fc.write_faces(con, aid, [
                {"frame_idx": frame, "faces": [
                    {"box": [1, 1, 80, 80], "conf": 0.9, "embedding": v}
                    for v in vecs]}
                for frame, vecs in sorted(frames.items())])

        def who(con):
            """{(asset_id, frame_idx, face_idx): (person_id, score)}"""
            return {(r[0], r[1], r[2]): (r[3], r[4]) for r in con.execute(
                "SELECT asset_id, frame_idx, face_idx, person_id, person_score "
                "FROM face_detections")}

        con, data_dir = fresh(tmp, "i.db")
        pa = pr.create_person(con, "测试人物A")          # 原型 ≈ e(0)
        pb = pr.create_person(con, "编剧")          # 原型 ≈ e(1)
        pr.add_photo(con, data_dir, pa, "a1.jpg", b"\xff\xd8a", [
            {**face(0, index=0), "embedding_b64": fc.encode_vec_b64(like(0, seed=1))}])
        pr.add_photo(con, data_dir, pa, "a2.jpg", b"\xff\xd8b", [
            {**face(0, index=0), "embedding_b64": fc.encode_vec_b64(like(0, seed=2))}])
        pr.add_photo(con, data_dir, pb, "b1.jpg", b"\xff\xd8c", [
            {**face(1, index=0), "embedding_b64": fc.encode_vec_b64(like(1, seed=3))}])

        a1 = add_asset(con, "v1.mp4")      # 一帧里两个人：一个像测试人物A、一个像编剧
        put(con, a1, {0: [like(0, seed=10), like(1, seed=11)]})
        a2 = add_asset(con, "v2.mp4")      # 一帧里两张脸都像测试人物A（但不是同一张脸）
        # 第二张脸跟测试人物A 0.83、跟别人都 ~0 —— 归不了测试人物A就只能进「其他」
        put(con, a2, {0: [like(0, seed=20), mix(0, 9, 0.6)],
                      1: [like(1, seed=21)]})
        a3 = add_asset(con, "v3.mp4")      # 一帧里同一张脸被检了两次 + 未知的人 + 边界脸
        put(con, a3, {0: [like(0, seed=30), like(0, seed=30)],
                      1: [like(7, seed=31)],
                      2: [mix(0, 9, 0.26)]})   # 跟测试人物A ≈ 0.33，边界脸

        st = pr.assign(con, only_other=False)
        R.check("归类：可用人物 2 个", st["persons"], 2)
        R.check("归类：看了 9 张脸", st["candidates"], 9)
        R.check("归类：归给人物 6 张", st["assigned"], 6)
        R.check("归类：留在「其他」3 张", st["other"], 3)
        R.check("归类：素材数", st["assets"], 3)
        w = who(con)
        R.check("一帧两个人 → 各自归各自的人",
                [w[(a1, 0, 0)][0], w[(a1, 0, 1)][0]], [pa, pb])
        R.check("一帧里两张脸都像测试人物A → 只有分数高的那张归他",
                [w[(a2, 0, 0)][0], w[(a2, 0, 1)][0]], [pa, None])
        R.check("同一张脸被检两次 → 两张都归他",
                [w[(a3, 0, 0)][0], w[(a3, 0, 1)][0]], [pa, pa])
        R.check("不认识的人 → 「其他」", w[(a3, 1, 0)][0], None)
        R.check("相似度 0.33 < 阈值 0.35 → 「其他」", w[(a3, 2, 0)][0], None)
        R.check_true("记下了相似度", w[(a1, 0, 0)][1] > 0.9, str(w[(a1, 0, 0)]))
        R.check("人物统计：测试人物A 4 张脸 / 3 个素材",
                pr.person_stats(con, pa), {"faces": 4, "assets": 3})
        R.check("人物统计：编剧 2 张脸 / 2 个素材",
                pr.person_stats(con, pb), {"faces": 2, "assets": 2})

        # 重复跑一遍，结果一样（确定性）
        before = who(con)
        pr.assign(con, only_other=False)
        R.check_true("再跑一遍结果完全一样", who(con) == before, "")

        # 增量：加一个新人物（原型 ≈ e(7)），只动「其他」
        pc = pr.create_person(con, "导演")
        pr.add_photo(con, data_dir, pc, "c1.jpg", b"\xff\xd8d", [
            {**face(7, index=0), "embedding_b64": fc.encode_vec_b64(like(7, seed=40))}])
        a4 = add_asset(con, "v4.mp4")
        put(con, a4, {0: [like(7, seed=41)]})
        st2 = pr.assign(con, person_ids=[pc], only_other=True)
        R.check("增量：只看了「其他」里的 4 张脸", st2["candidates"], 4)
        R.check("增量：认出 2 张", st2["assigned"], 2)
        after = who(con)
        R.check("增量：之前分给人的脸都没动",
                [after[k] for k in before if before[k][0] is not None],
                [before[k] for k in before if before[k][0] is not None])
        R.check("增量：新人物从「其他」里捞出来了", after[(a3, 1, 0)][0], pc)
        R.check("增量：新素材里的脸也归他了", after[(a4, 0, 0)][0], pc)

        # 删人物 → 他的脸退回「其他」
        n = pr.unassign_person(con, pc)
        R.check("退回「其他」的脸数", n, 2)
        R.check("退回之后 person_id 是空", who(con)[(a4, 0, 0)][0], None)
        R.check_true("退回之后分数也清掉", who(con)[(a4, 0, 0)][1] is None, "")

        # 改阈值 + 全部重算
        pr.set_threshold(con, pa, 0.25)
        pr.assign(con, only_other=False)
        R.check("阈值降到 0.25 后，边界脸归测试人物A了", who(con)[(a3, 2, 0)][0], pa)
        pr.set_threshold(con, pa, 0.35)
        pr.assign(con, only_other=False)
        R.check("阈值调回 0.35，全部重算后边界脸又回到「其他」",
                who(con)[(a3, 2, 0)][0], None)

        # 没有可用照片的人物 → 跳过
        pd_ = pr.create_person(con, "空的")
        st3 = pr.assign(con, only_other=False)
        R.check("没有照片的人物被跳过", st3["skipped"], ["空的"])
        R.check("跳过的人不算进可用人物", st3["persons"], 3)

        # 清空
        # 「导演」只是被退回「其他」，人还在 —— 全部重算时他又会被认回去
        R.check("清空：退回 8 张脸", pr.clear_assignments(con), 8)
        R.check("清空后全是「其他」",
                con.execute("SELECT count(*) FROM face_detections "
                            "WHERE person_id IS NOT NULL").fetchone()[0], 0)

        # 校准：直方图的计数加起来等于总脸数
        c = pr.calibrate(con, pa)
        R.check("校准：脸数", c["n"], 10)
        R.check("校准：直方图计数加起来对", sum(x[2] for x in c["hist"]), 10)
        R.check("校准：阈值", c["threshold"], 0.35)
        R.check_true("校准：最高分在 0.85 以上", c["max"] > 0.85, str(c["max"]))
        R.check("校准：≥ 阈值的有 5 张（测试人物A 4 张 + 被同帧规则挤掉的那张）",
                c["above"], 5)
        try:
            pr.calibrate(con, pd_)
            R.check_true("没有照片的人不能校准", False, "没抛错")
        except pr.PeopleRefError:
            R.check_true("没有照片的人不能校准", True, "")

        # 没有人物时 assign 什么都不做
        con2, _ = fresh(tmp, "i2.db")
        st4 = pr.assign(con2)
        R.check("没有人物：直接返回", st4["persons"], 0)
        con2.close()
        con.close()

        # ══════════════ K. 人工归类（选择人物组） ══════════════
        R.section("K 人工归类：把「其他」里的一个簇整堆放进某个人")
        con, data_dir = fresh(tmp, "k.db")
        cols_k = {r[1] for r in con.execute("PRAGMA table_info(face_detections)")}
        R.check_true("face_detections 有 person_manual 列",
                     "person_manual" in cols_k, str(sorted(cols_k)))
        pa = pr.create_person(con, "测试人物A")
        pr.add_photo(con, data_dir, pa, "a1.jpg", b"\xff\xd8a", [
            {**face(0, index=0), "embedding_b64": fc.encode_vec_b64(vec(0))}])
        ka = add_asset(con, "k1.mp4")      # 一张半像他的脸（模型会认，0.5 分）
        put(con, ka, {0: [mix(0, 9, 0.5)]})
        kb = add_asset(con, "k2.mp4")      # 一个完全不认识的人
        put(con, kb, {0: [like(3, seed=70)]})
        kc = add_asset(con, "k3.mp4")      # 跟 ka 同一帧里的另一张脸
        put(con, kc, {0: [mix(0, 9, 0.5), like(3, seed=71)]})
        con.execute("UPDATE face_detections SET cluster_id=7 WHERE asset_id=?",
                    (kb,))
        con.execute("UPDATE face_detections SET cluster_id=8 WHERE asset_id=?",
                    (kc,))
        con.commit()
        pr.assign(con, only_other=False)
        w_k = who(con)
        R.check("模型：半像他的那张归了测试人物A", w_k[(ka, 0, 0)][0], pa)
        R.check("模型：不认识的那张留在「其他」", w_k[(kb, 0, 0)][0], None)

        r = pr.assign_cluster(con, pa, 7)
        R.check("人工归类：1 张脸放进去了", r["faces"], 1)
        R.check("人工归类：1 个素材", r["assets"], 1)
        row = con.execute("SELECT person_id, person_manual FROM face_detections "
                           "WHERE asset_id=? AND frame_idx=0", (kb,)).fetchone()
        R.check("人工归类：脸归了测试人物A", row[0], pa)
        R.check("人工归类：打了人工标记", row[1], 1)
        R.check("人工归类：摘要里有人工数", pr.person_summary(con, pa)["manual"], 1)

        try:
            pr.assign_cluster(con, pa, None)
            R.check_true("「未归簇」应该拒绝", False, "没抛")
        except pr.PeopleRefError as exc:
            R.check_true("「未归簇」整堆归人被拒", "未归簇" in str(exc), str(exc))

        # 同一帧里已经有他的另一张脸 → 跳过
        r2 = pr.assign_cluster(con, pa, 8)
        R.check("同一帧已有他 → 跳过", r2["skipped_same_frame"], 1)
        R.check("同一帧已有他 → 一张也没放进去", r2["faces"], 0)

        # 人工归类不会被换阈值 / 全部重算推翻
        pr.set_threshold(con, pa, 0.99)
        rs = pr.reassign_person(con, pa)
        R.check("换阈值：模型认的两张被退回", rs["released"], 2)
        w_k2 = who(con)
        R.check("换阈值：人工放的那张还在他名下", w_k2[(kb, 0, 0)][0], pa)
        R.check_true("换阈值：人工标记还在",
                     con.execute("SELECT person_manual FROM face_detections "
                                 "WHERE asset_id=? AND frame_idx=0",
                                 (kb,)).fetchone()[0] == 1, "")
        st_k = pr.assign(con, only_other=False)
        R.check("全部重算：人工的那张被保住", st_k["manual"], 1)
        R.check("全部重算：人工的那张还在他名下",
                who(con)[(kb, 0, 0)][0], pa)

        # 多选：一次归好几个簇
        kb2 = add_asset(con, "k4.mp4")
        put(con, kb2, {0: [like(4, seed=72)]})
        kc2 = add_asset(con, "k5.mp4")
        put(con, kc2, {0: [like(5, seed=73)]})
        con.execute("UPDATE face_detections SET cluster_id=9 WHERE asset_id=?",
                    (kb2,))
        con.execute("UPDATE face_detections SET cluster_id=10 WHERE asset_id=?",
                    (kc2,))
        con.commit()
        rk = pr.assign_clusters(con, pa, [9, 10, 9])      # 重复的簇号只算一次
        R.check("多选：两个簇", len(rk["cluster_ids"]), 2)
        R.check("多选：一共 2 张脸", rk["faces"], 2)
        R.check("多选：2 个素材", rk["assets"], 2)
        R.check("多选：每个簇都有结果", len(rk["clusters"]), 2)
        R.check("多选：人工标记数（加上之前那张一共 3）",
                pr.person_summary(con, pa)["manual"], 3)
        try:
            pr.assign_clusters(con, pa, [])
            R.check_true("空列表应该报错", False, "没抛")
        except pr.PeopleRefError:
            R.check_true("空列表报错", True, "")
        try:
            pr.assign_clusters(con, pa, [9, None])
            R.check_true("列表里混进「未归簇」应该报错", False, "没抛")
        except pr.PeopleRefError as exc:
            R.check_true("列表里混进「未归簇」报错", "未归簇" in str(exc), str(exc))

        # 撤销人工
        n_back = pr.unassign_manual(con, pa)
        R.check("撤销人工：3 张退回「其他」（含之前那张）", n_back, 3)
        R.check("撤销人工：person_id 空了", who(con)[(kb2, 0, 0)][0], None)
        R.check_true("撤销人工：标记也清了",
                     con.execute("SELECT person_manual FROM face_detections "
                                 "WHERE asset_id=? AND frame_idx=0",
                                 (kb,)).fetchone()[0] == 0, "")

        # 删人物 → 人工标记也要清掉
        pr.assign_cluster(con, pa, 7)
        R.check("又人工放进去一张（现在 1 张人工）",
                pr.person_summary(con, pa)["manual"], 1)
        pr.delete_person(con, data_dir, pa)
        R.check_true("删人物：人工标记清干净了",
                     con.execute("SELECT count(*) FROM face_detections "
                                 "WHERE person_manual=1").fetchone()[0] == 0, "")
        con.close()

        # ══════════════ L. 素材级归类（进簇后的多选） ══════════════
        R.section("L 人工归类：进到簇里之后，按**素材**多选归人")
        # 场景：
        #   ma  —— 属于簇 11 的脸（要归测试人物A）
        #   mb  —— 属于簇 11 的脸（**不**归）
        #   mc  —— 属于簇 12 的脸，但**同一个素材** ma2 里的另一个簇
        con_l, data_dir_l = fresh(tmp, "l.db")
        pb = pr.create_person(con_l, "编剧")
        pr.add_photo(con_l, data_dir_l, pb, "b1.jpg", b"\xff\xd8a", [
            {**face(1, index=0), "embedding_b64": fc.encode_vec_b64(vec(1))}])
        ma = add_asset(con_l, "l1.mp4")
        put(con_l, ma, {0: [like(6, seed=81)]})
        mb = add_asset(con_l, "l2.mp4")
        put(con_l, mb, {0: [like(7, seed=82)]})
        # 同一个素材里有**两个簇**的脸
        mc = add_asset(con_l, "l3.mp4")
        put(con_l, mc, {0: [like(8, seed=83)], 1: [like(9, seed=84)]})
        con_l.execute("UPDATE face_detections SET cluster_id=11 WHERE asset_id IN (?,?)",
                    (ma, mb))
        con_l.execute("UPDATE face_detections SET cluster_id=12 "
                    "WHERE asset_id=? AND frame_idx=1", (mc,))
        con_l.commit()

        # 只归 ma（素材级）—— 别的素材不动
        rl = pr.assign_assets(con_l, pb, [ma])
        R.check("素材级：1 张脸放进去了", rl["faces"], 1)
        R.check("素材级：1 个素材", rl["assets"], 1)
        R.check("素材级：脸归了编剧", who(con_l)[(ma, 0, 0)][0], pb)
        R.check("素材级：没勾的素材不动", who(con_l)[(mb, 0, 0)][0], None)
        R.check_true("素材级：打了人工标记",
                     con_l.execute("SELECT person_manual FROM face_detections "
                                 "WHERE asset_id=? AND frame_idx=0",
                                 (ma,)).fetchone()[0] == 1, "")

        # 限定簇：mc 里有簇 11 的脸和簇 12 的脸 ——
        # 只归簇 11 的那张脸，簇 12 的不动
        con_l.execute("UPDATE face_detections SET cluster_id=11 "
                    "WHERE asset_id=? AND frame_idx=0", (mc,))
        con_l.commit()
        rl2 = pr.assign_assets(con_l, pb, [mc], cluster_id=11)
        R.check("素材级 + 限定簇：只归了簇 11 那张脸", rl2["faces"], 1)
        R.check("素材级 + 限定簇：簇 12 那张没动", who(con_l)[(mc, 1, 0)][0], None)
        R.check("素材级 + 限定簇：簇 11 那张归了编剧", who(con_l)[(mc, 0, 0)][0], pb)

        # 不限定簇 → 这个素材里**所有**属于「其他」的脸都归
        md = add_asset(con_l, "l4.mp4")
        put(con_l, md, {0: [like(10, seed=85)], 1: [like(11, seed=86)]})
        con_l.commit()
        rl3 = pr.assign_assets(con_l, pb, [md])
        R.check("素材级 + 不限定簇：两张脸都归了", rl3["faces"], 2)

        # 重复的 asset_id 只算一次
        rl4 = pr.assign_assets(con_l, pb, [mb, mb])
        R.check("素材级：重复的素材号只算一次", len(rl4["asset_ids"]), 1)

        # 空的素材列表 → 报错
        try:
            pr.assign_assets(con_l, pb, [])
            R.check_true("空素材列表应该报错", False, "没抛")
        except pr.PeopleRefError:
            R.check_true("空素材列表报错", True, "")

        # 已经归给别人的脸不动（只动「其他」里的）
        R.check("素材级：已经归别人的脸没被抢走",
                who(con_l)[(ma, 0, 0)][0], pb)

        # API 层（⚠️ 必须显式传 db —— 默认值是 FastAPI 的 Query 对象，
        # 直接当 Python 函数调会炸）
        import api as _api
        me = add_asset(con_l, "l5.mp4")
        put(con_l, me, {0: [like(12, seed=87)]})
        con_l.execute("UPDATE face_detections SET cluster_id=11 "
                       "WHERE asset_id=?", (me,))
        con_l.commit()
        stats = _api.api_people_ref_assign_assets(
            pb, _api.AssignAssetsRequest(asset_ids=[me], cluster_id=11),
            db=str(data_dir_l / "l.db"))
        R.check("API：assign-assets 端点能用", stats["stats"]["faces"], 1)
        con_l.close()
        R.check("API：返回了人物摘要", stats["person"]["name"], "编剧")


        # ══════════════ J. 接口 ══════════════
        R.section("J 接口（直接调函数，不起服务器）")
        import asyncio

        import api
        import face_pipeline as fp

        con, data_dir = fresh(tmp, "j.db")
        db = str(data_dir / "j.db")

        # 路由都注册上了，方法和路径对
        routes = {(r.path, m) for r in api.app.routes
                  for m in getattr(r, "methods", set())}
        for path, method in (
                ("/api/people-refs", "GET"), ("/api/people-refs", "POST"),
                ("/api/people-refs/{person_id}/photos", "POST"),
                ("/api/people-refs/{person_id}/photos/{photo_id}/pick", "POST"),
                ("/api/people-refs/{person_id}/photos/{photo_id}/image", "GET"),
                ("/api/people-refs/{person_id}/photos/{photo_id}/faces", "GET"),
                ("/api/people-refs/{person_id}/assign", "POST"),
                ("/api/people-refs/{person_id}/reassign", "POST"),
                ("/api/people-refs/{person_id}/assign-cluster", "POST"),
                ("/api/people-refs/{person_id}/assign-clusters", "POST"),
                ("/api/people-refs/{person_id}/assign-assets", "POST"),
                ("/api/people-refs/{person_id}/unmanual", "POST"),
                ("/api/people-refs/{person_id}", "PATCH"),
                ("/api/people-refs/{person_id}", "DELETE"),
                ("/api/people-refs/{person_id}/photos/{photo_id}", "DELETE"),
                ("/api/people-refs/assign", "POST"),
                ("/api/people-other", "GET")):
            R.check_true(f"{method} {path}", (path, method) in routes, "")

        class FakeRequest:
            def __init__(self, raw):
                self._raw = raw

            async def body(self):
                return self._raw

        def upload(pid, name, raw):
            return asyncio.run(api.api_people_ref_photo(
                pid, FakeRequest(raw), filename=name, db=db))

        # 素材和脸（复用 I 里的工具）
        a1 = add_asset(con, "v1.mp4")
        put(con, a1, {0: [like(0, seed=50), like(1, seed=51)],
                      1: [like(7, seed=52)]})
        a2 = add_asset(con, "v2.mp4")
        put(con, a2, {0: [like(0, seed=53), like(0, seed=53)]})
        con.close()

        # 假 worker：按文件名决定检出几张脸
        def fake_detect(raw, *, det_size=1280, conf=0.5, min_face=16,
                        embed=-1, env_var="", timeout=300):
            n = 3 if b"MULTI" in raw else 1
            faces = []
            for i in range(n):
                f = face(i, index=i, width=(40.0 if i == 2 else 400.0))
                if embed == -1 or embed == i:
                    # 合影里的三张脸：第 0 张像测试人物A，第 1 张（待选的那张）像别人
                    axis = (0, 2, 3)[i]
                    f["embedding_b64"] = fc.encode_vec_b64(like(axis, seed=60))
                else:
                    f.pop("embedding_b64", None)
                faces.append(f)
            return {"w": 1600, "h": 900, "faces": faces}

        orig_detect, orig_ready = fp.detect_image, fp.face_env_ready
        fp.detect_image = fake_detect
        fp.face_env_ready = lambda *a, **k: True
        try:
            r = api.api_people_refs_create(api.PeopleRefCreate(name="测试人物A"), db=db)
            pid = r["person_id"]
            R.check("新建人物", r["person"]["name"], "测试人物A")
            try:
                api.api_people_refs_create(api.PeopleRefCreate(name="测试人物A"), db=db)
                R.check_true("重名应该 400", False, "没抛")
            except api.HTTPException as exc:
                R.check("重名 → 400", exc.status_code, 400)

            up = upload(pid, "正面.jpg", b"\xff\xd8SINGLE")
            R.check("一张脸 → ok", up["status"], "ok")
            R.check("带回了图片尺寸", up["image"], {"w": 1600, "h": 900})
            R.check_true("脸信息里没有特征向量",
                         "embedding_b64" not in up["faces"][0], "")
            up2 = upload(pid, "合影.jpg", b"\xff\xd8MULTI")
            R.check("多张脸 → pick", up2["status"], "pick")
            R.check("列出了 3 张脸", len(up2["faces"]), 3)
            R.check("脸带框（界面要画）", len(up2["faces"][0]["box"]), 4)
            try:
                upload(pid, "空的.jpg", b"")
                R.check_true("空请求体应该 400", False, "没抛")
            except api.HTTPException as exc:
                R.check("空请求体 → 400", exc.status_code, 400)

            # 点选：第 2 张脸太小 → 400；第 1 张 → ok
            try:
                api.api_people_ref_pick(pid, up2["photo_id"],
                                        api.PickFaceRequest(face_index=2), db=db)
                R.check_true("选太小的脸应该 400", False, "没抛")
            except api.HTTPException as exc:
                R.check("选太小的脸 → 400", exc.status_code, 400)
            pk = api.api_people_ref_pick(pid, up2["photo_id"],
                                         api.PickFaceRequest(face_index=1), db=db)
            R.check("点选成功", pk["status"], "ok")
            try:
                api.api_people_ref_pick(pid, up2["photo_id"] + 999,
                                        api.PickFaceRequest(face_index=0), db=db)
                R.check_true("不存在的照片应该 404", False, "没抛")
            except api.HTTPException as exc:
                R.check("不存在的照片 → 404", exc.status_code, 404)

            # 照片原图接口
            resp = api.api_people_ref_photo_image(pid, up["photo_id"], db=db)
            R.check_true("照片文件拿得到",
                         Path(resp.path).is_file(), str(resp.path))
            try:
                api.api_people_ref_photo_image(pid + 99, up["photo_id"], db=db)
                R.check_true("别人的照片应该 404", False, "没抛")
            except api.HTTPException as exc:
                R.check("别人的照片 → 404", exc.status_code, 404)

            # 「待选脸」的照片：重新检测拿脸框（不算特征）
            up3 = upload(pid, "合影2.jpg", b"\xff\xd8MULTI2")
            R.check("第二张合影 → 待选", up3["status"], "pick")
            fc3 = api.api_people_ref_photo_faces(pid, up3["photo_id"], db=db)
            R.check("脸框接口：3 张脸", len(fc3["faces"]), 3)
            R.check("脸框接口：带回图片尺寸", fc3["image"], {"w": 1600, "h": 900})
            R.check_true("脸框接口：不带特征向量",
                         "embedding_b64" not in fc3["faces"][0], "")
            try:
                api.api_people_ref_photo_faces(pid + 99, up3["photo_id"], db=db)
                R.check_true("别人的照片应该 404", False, "没抛")
            except api.HTTPException as exc:
                R.check("脸框接口：别人的照片 → 404", exc.status_code, 404)
            api.api_people_ref_delete_photo(pid, up3["photo_id"], db=db)

            # 归类
            asg = api.api_people_ref_assign(pid, db=db)
            R.check("归类：认领 3 张脸", asg["stats"]["assigned"], 3)
            R.check("归类：人物摘要里的脸数", asg["person"]["faces"], 3)
            R.check("归类：人物摘要里的素材数", asg["person"]["assets"], 2)
            R.check_true("人物摘要带代表帧", len(asg["person"]["samples"]) == 3, "")
            R.check_true("人物摘要带目录", bool(asg["person"]["dirs"]), "")

            # 只重算这一个人：阈值调到 0.99 → 他的脸全退回「其他」；调回来 → 又认领
            api.api_people_ref_patch(pid, api.PeopleRefPatch(threshold=0.99), db=db)
            ra = api.api_people_ref_reassign(pid, db=db)
            R.check("重算：之前认领的 3 张先退回", ra["stats"]["released"], 3)
            R.check("重算：0.99 的阈值下认领 0 张", ra["stats"]["assigned"], 0)
            R.check("重算：人物摘要里 0 张脸", ra["person"]["faces"], 0)
            lst0 = api.api_people_refs(db=db)
            R.check("重算：「其他」变成 5 张", lst0["other_faces"], 5)
            api.api_people_ref_patch(pid, api.PeopleRefPatch(preset="standard"), db=db)
            ra2 = api.api_people_ref_reassign(pid, db=db)
            R.check("调回标准再重算：又认领 3 张", ra2["stats"]["assigned"], 3)
            R.check("调回标准再重算：之前认领的 0 张（上次已清空）",
                    ra2["stats"]["released"], 0)
            lst1 = api.api_people_refs(db=db)
            R.check("重算之后「其他」回到 2 张", lst1["other_faces"], 2)
            try:
                api.api_people_ref_reassign(pid + 99, db=db)
                R.check_true("重算不存在的人应该 404", False, "没抛")
            except api.HTTPException as exc:
                R.check("重算不存在的人 → 404", exc.status_code, 404)

            # 搜人：按人物号 / 按名字 / 「其他」
            sr = api.api_search_person(q="", cluster=[], person=[pid],
                                       other=False, other_cluster=None,
                                       limit=50, db=db)
            R.check("按人物号搜：2 个素材", sr.count, 2)
            R.check("按人物号搜：带 person_ids", sr.person_ids, [pid])
            sr2 = api.api_search_person(q="测试人物A", cluster=[], person=[],
                                        other=False, other_cluster=None,
                                        limit=50, db=db)
            R.check("按名字搜：找到参考人物", sr2.person_ids, [pid])
            R.check("按名字搜：2 个素材", sr2.count, 2)
            so = api.api_search_person(q="", cluster=[], person=[], other=True,
                                       other_cluster=None, limit=50, db=db)
            R.check("「其他」：剩下 1 个素材", so.count, 1)
            R.check("「其他」：other 标记", so.other, True)
            R.check_true("命中项带 sensitive 字段",
                         all(hasattr(h, "sensitive") for h in so.hits), "")

            # 「其他」子簇清单
            oth = api.api_people_other(limit=50, db=db)
            R.check("「其他」里 1 个子簇", len(oth["clusters"]), 1)
            R.check_true("没聚过类的脸也算一个子簇（标成「未归簇」）",
                         oth["clusters"][0]["cluster_id"] is None
                         and oth["clusters"][0]["label"] == "未归簇",
                         str(oth["clusters"][0]))
            R.check_true("子簇带「最像谁」",
                         oth["clusters"][0]["best_person"] == "测试人物A",
                         str(oth["clusters"][0]))
            R.check_true("子簇带相似度（这两个人都不像测试人物A，分数很低）",
                         0.0 <= oth["clusters"][0]["best_score"] < 0.2,
                         str(oth["clusters"][0]["best_score"]))

            # 列表
            lst = api.api_people_refs(db=db)
            R.check("列表：1 个人", len(lst["persons"]), 1)
            R.check("列表：2 张照片", len(lst["persons"][0]["photos"]), 2)
            R.check("列表：其他组的张数", lst["other_faces"], 2)
            R.check("列表：默认阈值", lst["default_threshold"], 0.35)
            R.check("列表：带三档阈值", lst["threshold_presets"],
                    pr.THRESHOLD_PRESETS)
            R.check("列表：带档位中文名", lst["threshold_preset_labels"]["fine"],
                    "精细")
            R.check("摘要里标出是哪一档（现在是标准）",
                    lst["persons"][0]["preset"], "standard")

            # 改名 / 改阈值
            pt = api.api_people_ref_patch(pid, api.PeopleRefPatch(name="测试人物A（导演）"),
                                          db=db)
            R.check("改名", pt["person"]["name"], "测试人物A（导演）")
            pt2 = api.api_people_ref_patch(pid, api.PeopleRefPatch(threshold=0.4),
                                           db=db)
            R.check("改阈值", pt2["person"]["threshold"], 0.4)
            R.check("没传的字段不动（名字还在）", pt2["person"]["name"], "测试人物A（导演）")
            R.check_true("自己填的数 → 不属于任何档位",
                         pt2["person"]["preset"] is None, "")
            pt3 = api.api_people_ref_patch(pid, api.PeopleRefPatch(preset="fine"),
                                           db=db)
            R.check("传档位 → 阈值变成那一档", pt3["person"]["threshold"],
                    pr.THRESHOLD_PRESETS["fine"])
            R.check("摘要里标出是精细", pt3["person"]["preset"], "fine")
            pt4 = api.api_people_ref_patch(
                pid, api.PeopleRefPatch(threshold=0.5, preset="rough"), db=db)
            R.check("threshold 和 preset 同时传 → 以 threshold 为准",
                    pt4["person"]["threshold"], 0.5)
            try:
                api.api_people_ref_patch(pid, api.PeopleRefPatch(preset="随便"),
                                         db=db)
                R.check_true("未知档位应该 400", False, "没抛")
            except api.HTTPException as exc:
                R.check("未知档位 → 400", exc.status_code, 400)

            # 人工归类（选择人物组）
            con_j = mdb.connect(db)
            # a1 的第 1 帧那张（不认识的人）—— 跟测试人物A不同帧，不会被同帧规则挡
            con_j.execute("UPDATE face_detections SET cluster_id=5 "
                          "WHERE asset_id=? AND frame_idx=1", (a1,))
            con_j.commit()
            con_j.close()
            ac = api.api_people_ref_assign_cluster(
                pid, api.AssignClusterRequest(cluster_id=5), db=db)
            R.check("人工归类：把「其他」里的一堆放进这个人", ac["stats"]["faces"], 1)
            R.check("人工归类：摘要里有人工数", ac["person"]["manual"], 1)
            try:
                api.api_people_ref_assign_cluster(
                    pid, api.AssignClusterRequest(cluster_id=None), db=db)
                R.check_true("「未归簇」应该 400", False, "没抛")
            except api.HTTPException as exc:
                R.check("「未归簇」整堆归人 → 400", exc.status_code, 400)
            # 多选版：再加一个素材、一个新簇，两个簇一起归
            con_j = mdb.connect(db)
            con_j.execute("INSERT INTO assets(path, sha256, size_bytes, mtime) "
                          "VALUES('v3.mp4','v3',1,1.0)")
            a3 = int(con_j.execute("SELECT asset_id FROM assets WHERE path='v3.mp4'"
                                   ).fetchone()[0])
            fc.write_faces(con_j, a3, [{"frame_idx": 0, "faces": [
                {"box": [1, 1, 80, 80], "conf": 0.9,
                 "embedding": like(8, seed=90)}]}])
            con_j.execute("UPDATE face_detections SET cluster_id=6 "
                          "WHERE asset_id=?", (a3,))
            con_j.execute("INSERT INTO assets(path, sha256, size_bytes, mtime) "
                          "VALUES('v4.mp4','v4',1,1.0)")
            a4 = int(con_j.execute("SELECT asset_id FROM assets WHERE path='v4.mp4'"
                                   ).fetchone()[0])
            fc.write_faces(con_j, a4, [{"frame_idx": 0, "faces": [
                {"box": [1, 1, 80, 80], "conf": 0.9,
                 "embedding": like(9, seed=91)}]}])
            con_j.execute("UPDATE face_detections SET cluster_id=7 "
                          "WHERE asset_id=?", (a4,))
            con_j.commit()
            con_j.close()
            # 簇 5 之前已经人工归过了（里面没有「其他」的脸）→ 只算新的 6、7
            acs = api.api_people_ref_assign_clusters(
                pid, api.AssignClustersRequest(cluster_ids=[5, 6, 7, 6]), db=db)
            R.check("多选：三个簇（重复的簇 6 只算一次）",
                    len(acs["stats"]["cluster_ids"]), 3)
            R.check("多选：2 张脸（簇 5 已经归过了，不重复归）",
                    acs["stats"]["faces"], 2)
            R.check("多选：摘要里人工数（加上之前那张一共 3）",
                    acs["person"]["manual"], 3)
            try:
                api.api_people_ref_assign_clusters(
                    pid, api.AssignClustersRequest(cluster_ids=[]), db=db)
                R.check_true("空列表应该 400", False, "没抛")
            except api.HTTPException as exc:
                R.check("多选：空列表 → 400", exc.status_code, 400)
            um = api.api_people_ref_unmanual(pid, db=db)
            R.check("撤销人工：3 张退回「其他」", um["unassigned"], 3)
            R.check("撤销人工：人工数归零", um["person"]["manual"], 0)

            # 删照片 / 删人物
            dl = api.api_people_ref_delete_photo(pid, up2["photo_id"], db=db)
            R.check("删照片之后剩 1 张", len(dl["person"]["photos"]), 1)
            dp = api.api_people_ref_delete(pid, db=db)
            R.check("删人物：照片数", dp["photos"], 1)
            R.check("删人物：脸退回「其他」", dp["faces_back_to_other"], 3)
            R.check("删人物之后列表为空", len(api.api_people_refs(db=db)["persons"]), 0)

            # 全部重算：不能限定人物
            try:
                api.api_people_refs_assign(
                    api.RefAssignRequest(mode="full", person_ids=[pid]), db=db)
                R.check_true("全部重算 + 限定人物应该 400", False, "没抛")
            except api.HTTPException as exc:
                R.check("全部重算 + 限定人物 → 400", exc.status_code, 400)
        finally:
            fp.detect_image, fp.face_env_ready = orig_detect, orig_ready

        # ══════════════ L. 命令行 ══════════════
        R.section("L 命令行 people-refs（真起进程）")
        import subprocess

        def cli(*args):
            return subprocess.run(
                [sys.executable, "-I", str(STAGE0_DIR / "mini_media_db.py"),
                 "people-refs", *args, "--db", str(tmp / "cli.db")],
                capture_output=True, text=True)

        r = cli("list")
        R.check("list 退出码 0", r.returncode, 0)
        R.check_true("list 说还没有参考人物",
                     "还没有参考人物" in r.stdout, (r.stdout + r.stderr)[-200:])
        r = cli("assign")
        R.check("assign 退出码 0（不是 AttributeError）", r.returncode, 0)
        r = cli("assign", "--full")
        R.check("assign --full 退出码 0", r.returncode, 0)
        r = cli("calibrate")
        R.check("calibrate 退出码 0", r.returncode, 0)
        r = cli("foo")
        R.check("不认识的子命令：提示，不是崩", r.returncode, 0)
        R.check_true("提示里列了有哪些子命令",
                     "不认识的子命令" in r.stdout, (r.stdout + r.stderr)[-200:])

        # ══════════════ H. 纯标准库 ══════════════
        R.section("H 核心模块纯标准库")
        import ast
        for name in ("people_refs.py", "faces.py", "face_pipeline.py"):
            tree = ast.parse((STAGE0_DIR / name).read_text(encoding="utf-8"))
            third = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    third |= {a.name.split(".")[0] for a in node.names}
                elif isinstance(node, ast.ImportFrom) and node.module:
                    third.add(node.module.split(".")[0])
            bad = third - {"__future__", "base64", "hashlib", "json", "math",
                           "itertools", "os", "pathlib", "sqlite3", "struct",
                           "subprocess",
                           "threading", "time", "typing", "zipfile", "faces",
                           "vectors", "people_refs", "face_pipeline"}
            R.check_true(f"{name} 没引第三方库", not bad, str(sorted(bad)))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return R.finish()


if __name__ == "__main__":
    sys.exit(main())
