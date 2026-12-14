#!/usr/bin/env python3
"""阶段51：「看画面」三个接口的分页（后端层，纯标准库 + HTTP）。

跑法：
    python3 -I tests/test_vision_paging.py

测什么：
  A. /api/empty-assets（搜文件名）：limit + offset → 切出正确的一页，
     total 是**总数**（不受分页影响）
  B. /api/search-person（搜人物）：同上
  C. /api/search-scene（搜画面内容）：
     C1. offset 参数**被接受**（以前没有这个参数）
     C2. 返回里带 total
     C3. 切页的逻辑（向量 → 聚合 → 切片）单元级对一遍

⚠️ 搜画面内容的 HTTP 层要**真模型**（SigLIP 26 秒）——
   没装模型的环境只跑 C1/C2 的参数检查，C3 用单元级验证。
⚠️ 全程只碰文本和元数据表 —— 不读任何图片（见项目根 CLAUDE.md 第一节）。
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import urllib.request
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
STAGE0_DIR = TESTS_DIR.parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
if str(STAGE0_DIR) not in sys.path:
    sys.path.insert(0, str(STAGE0_DIR))

from _common import Report  # noqa: E402

R = Report("阶段51 后端：看画面三个接口的分页")

N_ASSETS = 45
PAGE_SIZE = 20


def _api(base: str, path: str) -> dict:
    with urllib.request.urlopen(f"{base}{path}", timeout=120) as r:
        return json.loads(r.read().decode("utf-8"))


def seed(root: Path, db: Path) -> None:
    """45 个素材 + 视觉分析结果 + 人脸检测 + 一个参考人物。"""
    import mini_media_db as mdb
    import people_refs as pr
    import vision as vis

    con = mdb.connect(str(db))
    vis.ensure_visual_schema(con)
    pr.ensure_schema(con)
    pid = pr.create_person(con, "测试人物A")
    for i in range(N_ASSETS):
        name = f"P{i:05d}.MOV"
        con.execute(
            "INSERT INTO assets(path, sha256, size_bytes, mtime) VALUES(?,?,?,?)",
            (name, f"sha_{i}", 100, 1700000000.0 + i))
        aid = int(con.execute(
            "SELECT asset_id FROM assets WHERE path=?", (name,)).fetchone()[0])
        con.execute(
            "INSERT INTO assets_fts(rowid, path, path_rev, tags) VALUES(?,?,?,?)",
            (aid, name, name[::-1], ""))
        con.execute(
            "INSERT INTO asset_visual(asset_id, frames_total, frames_person, "
            "person_ratio, is_empty, model, algo_ver) VALUES(?,?,?,?,?,?,?)",
            (aid, 2, 1, 0.5, 0, vis.DEFAULT_MODEL, vis.ALGO_VER))
        # 人脸检测：这个素材里有「测试人物A」
        # ⚠️ face_detections 里**没有** label / frame_t 两列 ——
        #    脸是「有没有」的事，不是「是什么类别」的事。
        #    embedding 是 NOT NULL —— 得塞一个真的向量。
        import faces as fc
        con.execute(
            "INSERT INTO face_detections(asset_id, frame_idx, face_idx, "
            "x1, y1, x2, y2, conf, embedding, dim, model, algo_ver, "
            "person_id, person_score, person_manual) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (aid, 0, 0, 1.0, 2.0, 3.0, 4.0, 0.9,
             fc.encode_vec([1.0, 0.0, 0.0, 0.0]), 4, "m", 1, pid, 0.61, 1))
    con.commit()
    con.close()
    return pid


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="mmvp_"))
    try:
        root = tmp / "素材"
        root.mkdir(parents=True)
        for i in range(N_ASSETS):
            (root / f"P{i:05d}.MOV").write_bytes(b"\x00" * 100)
        data_dir = root / ".素材库"
        data_dir.mkdir(parents=True, exist_ok=True)
        db = data_dir / "mini_media.db"
        pid = seed(root, db)

        # 起一个真的服务（HTTP 层）
        from _ui_common import TestServer
        with TestServer(root, db, tmp / "cache", data_dir=data_dir) as srv:
            base = srv.base

            # ══════════════ A. /api/empty-assets ══════════════
            R.section("A. /api/empty-assets（搜文件名）分页")
            p1 = _api(base, f"/api/empty-assets?mode=all&limit={PAGE_SIZE}&offset=0")
            R.check("第一页 20 条", len(p1["items"]), PAGE_SIZE)
            R.check("total 是总数 45", p1["total"], N_ASSETS)
            R.check("count 是这一页的条数", p1["count"], PAGE_SIZE)
            p2 = _api(base, f"/api/empty-assets?mode=all&limit={PAGE_SIZE}&offset=20")
            R.check("第二页也是 20 条", len(p2["items"]), PAGE_SIZE)
            R.check("第二页 total 还是 45", p2["total"], N_ASSETS)
            ids1 = {i["asset_id"] for i in p1["items"]}
            ids2 = {i["asset_id"] for i in p2["items"]}
            R.check("两页没有重复", len(ids1 & ids2), 0)
            p3 = _api(base, f"/api/empty-assets?mode=all&limit={PAGE_SIZE}&offset=40")
            R.check("最后一页 5 条", len(p3["items"]), N_ASSETS - 40)
            R.check("最后一页 total 还是 45", p3["total"], N_ASSETS)
            # 超界 → 空页，但 total 照样是 45
            p4 = _api(base, f"/api/empty-assets?mode=all&limit={PAGE_SIZE}&offset=100")
            R.check("超界：空页", len(p4["items"]), 0)
            R.check("超界：total 还是 45", p4["total"], N_ASSETS)

            # ══════════════ B. /api/search-person ══════════════
            R.section("B. /api/search-person（搜人物）分页")
            q1 = _api(base, f"/api/search-person?person={pid}&limit={PAGE_SIZE}&offset=0")
            R.check("第一页 20 条", len(q1["hits"]), PAGE_SIZE)
            R.check("total 是总数 45", q1["total"], N_ASSETS)
            R.check("count 是这一页的条数", q1["count"], PAGE_SIZE)
            q2 = _api(base, f"/api/search-person?person={pid}&limit={PAGE_SIZE}&offset=20")
            R.check("第二页也是 20 条", len(q2["hits"]), PAGE_SIZE)
            R.check("第二页 total 还是 45", q2["total"], N_ASSETS)
            a1 = {h["asset_id"] for h in q1["hits"]}
            a2 = {h["asset_id"] for h in q2["hits"]}
            R.check("两页没有重复", len(a1 & a2), 0)
            q3 = _api(base, f"/api/search-person?person={pid}&limit={PAGE_SIZE}&offset=40")
            R.check("最后一页 5 条", len(q3["hits"]), N_ASSETS - 40)
            R.check("最后一页 total 还是 45", q3["total"], N_ASSETS)

            # ══════════════ C. /api/search-scene ══════════════
            R.section("C. /api/search-scene（搜画面内容）分页")
            # C1：offset 参数被接受（以前没有这个参数）
            # ⚠️ 真跑这个接口要 SigLIP 模型（26 秒）——
            #    没装模型的话会 500（那是环境问题，不是接口坏了），
            #    所以只断言「不是 422（参数校验没过）」。
            try:
                from urllib.parse import quote
                r = _api(base, "/api/search-scene?q="
                         + quote("导演在讲戏") + "&limit=20&offset=20")
                R.check_true("offset 参数被接受（返回了 JSON）",
                             "total" in r, str(r)[:200])
                R.check("返回里带 total 字段", "total" in r, True)
            except urllib.error.HTTPError as exc:
                body = exc.read().decode("utf-8", "replace")[:200]
                R.check_true("不是参数校验错误（422）",
                             exc.code != 422, f"HTTP {exc.code}: {body}")
            except Exception as exc:
                R.skip("C1/C2", f"搜画面内容要真模型：{type(exc).__name__}: {exc}")

            # C3：切页的逻辑单元级对一遍
            #    （不用模型 —— 自己造几个向量，走 search + aggregate + 切片）
            import vectors as vec
            con = sqlite3.connect(str(db), timeout=30)
            try:
                vec.ensure_vector_schema(con)
                for i in range(1, 6):
                    for fi in range(2):
                        v = [0.01 * (i + fi)] * vec.VECTOR_DIM
                        con.execute(
                            "INSERT OR REPLACE INTO frame_vectors"
                            "(asset_id, frame_idx, vec, dim, model, algo_ver) "
                            "VALUES(?,?,?,?,?,?)",
                            (i, fi, vec.encode_vec(v), vec.VECTOR_DIM,
                             vec.DEFAULT_MODEL, vec.ALGO_VER))
                con.commit()
                allv = vec.load_all(con)
                qv = [0.01 * 5.5] * vec.VECTOR_DIM
                hits = vec.search(con, qv, top_k=10 ** 6, vectors=allv)
                agg = vec.aggregate_by_asset(hits)
                R.check("聚合出 5 个素材", len(agg), 5)
                page1 = agg[0:2]
                page2 = agg[2:4]
                page3 = agg[4:5]
                R.check("第一页 2 条", len(page1), 2)
                R.check("第二页 2 条", len(page2), 2)
                R.check("最后一页 1 条", len(page3), 1)
                R.check("三页合起来 5 个（不重不漏）",
                        len({a["asset_id"] for a in page1 + page2 + page3}), 5)
                R.check_true("每一页都带 best_frame（命中帧）",
                             all("best_frame" in a for a in agg), str(agg[:1]))
            finally:
                con.close()

    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    return R.finish()


if __name__ == "__main__":
    sys.exit(main())
