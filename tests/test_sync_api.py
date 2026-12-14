#!/usr/bin/env python3
"""阶段23：同步 + 回收站的 **HTTP 层**测试（起真的 uvicorn，不开浏览器）。

跑法：
    python3 -I tests/test_sync_api.py

测什么：
  A. /api/sync/check：没变动 / 有新增 / 有删除 / 素材目录不在
  B. 同步（wait=true）之后变动归零；任务结果带 invalidated
  C. 删除 → 进回收站 → /api/trash 看得到
  D. 文件回来 → 同步 → /api/trash 的 restorable=1 → 一键恢复（人工标签回来）
  E. 「不用了」/ 清空回收站（带孤儿清理）
  F. 异步同步任务 + /api/sync/pending：新素材还没转写 / 检测 / 向量 / 人脸的数字
  G. 任务进度里带 invalidated（内容变了的素材）
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
STAGE0_DIR = TESTS_DIR.parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
if str(STAGE0_DIR) not in sys.path:
    sys.path.insert(0, str(STAGE0_DIR))

from _common import Report  # noqa: E402
from _ui_common import TestServer  # noqa: E402

import mini_media_db as mm  # noqa: E402

R = Report("阶段23 同步 + 回收站 HTTP 层")

WORK = Path(tempfile.mkdtemp(prefix="mm-sync-api-"))
ROOT = WORK / "素材"
DATA = ROOT / ".素材库"
ROOT.mkdir(parents=True)
(ROOT / "4月21号").mkdir()
(ROOT / "4月21号" / "a.mp4").write_bytes(b"AAA" * 100)
(ROOT / "4月21号" / "b.mp4").write_bytes(b"BBB" * 100)
(ROOT / "c.jpg").write_bytes(b"CCC" * 100)


def call(base: str, path: str, *, method: str = "GET", body: dict | None = None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        f"{base}{path}", data=data, method=method,
        headers={"Content-Type": "application/json"} if data else {})
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.loads(r.read().decode("utf-8"))


def wait_job(base: str, job_id: int, timeout: float = 120.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        j = call(base, f"/api/jobs/{job_id}")
        if j["status"] in ("DONE", "FAILED", "CANCELED", "PAUSED"):
            return j
        time.sleep(0.3)
    raise TimeoutError("任务没跑完")


with TestServer(ROOT, DATA / "mini_media.db", DATA / "thumbs", data_dir=DATA) as srv:
    base = srv.base

    # ══════════════ A. sync/check ══════════════
    R.section("A. /api/sync/check")
    call(base, "/api/scan", method="POST", body={"wait": True})      # 先建库
    ch = call(base, "/api/sync/check")
    R.check("没变动 → changed", ch["changed"], False)
    R.check("没变动 → added", ch["added"], 0)
    R.check("没变动 → unchanged", ch["unchanged"], 3)
    R.check("没变动 → available", ch["available"], True)
    R.check("没变动 → scanning", ch["scanning"], False)

    (ROOT / "新来的.mp4").write_bytes(b"NEW" * 10)
    ch = call(base, "/api/sync/check")
    R.check("新增 1 个 → changed", ch["changed"], True)
    R.check("新增 1 个 → added", ch["added"], 1)

    # ══════════════ B. 同步之后归零 ══════════════
    R.section("B. 同步（wait=true）")
    res = call(base, "/api/scan", method="POST", body={"wait": True})
    R.check("同步报告 added", res["added"], 1)
    R.check("同步报告带 invalidated", res.get("invalidated"), 0)
    ch = call(base, "/api/sync/check")
    R.check("同步后 changed", ch["changed"], False)
    R.check("同步后 total", ch["total"], 4)

    # ══════════════ C. 删除 → 进回收站 ══════════════
    R.section("C. 删除 → 进回收站")
    con = mm.connect(str(DATA / "mini_media.db"))
    a_id = int(con.execute("SELECT asset_id FROM assets WHERE path='4月21号/a.mp4'")
               .fetchone()[0])
    mm.set_manual_tag(con, a_id, "审核敏感")
    con.close()
    (ROOT / "4月21号" / "a.mp4").unlink()
    ch = call(base, "/api/sync/check")
    R.check("删除 1 个 → removed", ch["removed"], 1)
    R.check("删除 1 个 → changed", ch["changed"], True)
    t = call(base, "/api/trash")
    R.check("还没同步 → 回收站是空的", t["count"], 0)
    res = call(base, "/api/scan", method="POST", body={"wait": True})
    R.check("同步报告 removed", res["removed"], 1)
    t = call(base, "/api/trash")
    R.check("回收站 1 条", t["count"], 1)
    R.check("还没回来 → 可恢复 0 条", t["restorable"], 0)
    R.check_true("有占用字节数", t["bytes"] > 0)

    # ══════════════ D. 文件回来 → 一键恢复 ══════════════
    R.section("D. 文件回来 → 一键恢复")
    (ROOT / "4月21号" / "a.mp4").write_bytes(b"AAA" * 100)
    call(base, "/api/scan", method="POST", body={"wait": True})
    t = call(base, "/api/trash")
    R.check("可恢复 1 条", t["restorable"], 1)
    R.check("items 里 1 条", len(t["items"]), 1)
    R.check("items 记着原来的路径", t["items"][0]["old_path"], "4月21号/a.mp4")
    res = call(base, "/api/trash/restore", method="POST")
    R.check("恢复了 1 条", res["restored"], 1)
    con = mm.connect(str(DATA / "mini_media.db"))
    new_id = int(con.execute("SELECT asset_id FROM assets WHERE path='4月21号/a.mp4'")
                 .fetchone()[0])
    R.check("人工标签回来了", new_id in mm.manual_tagged_ids(con), True)
    con.close()
    t = call(base, "/api/trash")
    R.check("恢复后回收站空了", t["count"], 0)

    # ══════════════ E. 「不用了」/ 清空 ══════════════
    R.section("E. 不用了 / 清空回收站")
    (ROOT / "4月21号" / "a.mp4").unlink()
    call(base, "/api/scan", method="POST", body={"wait": True})
    (ROOT / "4月21号" / "a.mp4").write_bytes(b"AAA" * 100)
    call(base, "/api/scan", method="POST", body={"wait": True})
    R.check("又能恢复 1 条", call(base, "/api/trash")["restorable"], 1)
    res = call(base, "/api/trash/decline", method="POST")
    R.check("点了「不用了」→ 1 条", res["declined"], 1)
    R.check("以后不再问", call(base, "/api/trash")["restorable"], 0)
    res = call(base, "/api/trash/empty", method="POST")
    R.check("清空 → 删了 1 条", res["removed"], 1)
    R.check_true("清空时跑了孤儿缩略图清理", "orphan_thumbs" in res)
    R.check_true("清空时跑了孤儿帧集清理", "orphan_zips" in res)
    R.check("清空后 0 条", call(base, "/api/trash")["count"], 0)

    # ══════════════ F. 异步同步 + pending ══════════════
    R.section("F. 异步同步 + /api/sync/pending")
    (ROOT / "新来的2.mp4").write_bytes(b"NEW" * 20)
    created = call(base, "/api/scan", method="POST", body={"frames": False})
    job = wait_job(base, created["job_id"])
    R.check("异步任务跑完", job["status"], "DONE")
    R.check("任务结果 added", job["added"], 1)
    p = call(base, f"/api/sync/pending?job_id={created['job_id']}")
    R.check("这次新增 1 个", p["new_assets"], 1)
    R.check("还没转写 1 个", p["need_transcript"], 1)
    R.check("还没检测 1 个", p["need_vision"], 1)
    R.check("还没算向量 1 个", p["need_vector"], 1)
    R.check("还没认人脸 1 个", p["need_face"], 1)
    R.check("没有内容变了的", p["invalidated"], 0)

    # 记录表存在、且这个新素材已经处理过 → 数字要跟着降下来。
    import faces as fc
    import transcript as tx
    import vectors as vec
    import vision as vis
    con = mm.connect(str(DATA / "mini_media.db"))
    for ensure in (tx.ensure_transcript_schema, vec.ensure_vector_schema,
                   fc.ensure_face_schema, vis.ensure_visual_schema):
        ensure(con)
    new_id = int(con.execute("SELECT asset_id FROM assets WHERE path='新来的2.mp4'")
                 .fetchone()[0])
    con.execute("INSERT INTO transcript_runs(asset_id, sha256, model, algo_ver,"
                " has_speech, seg_count) VALUES(?, 'x', 'm', 1, 0, 0)", (new_id,))
    con.execute("INSERT INTO visual_runs(asset_id, sha256, model, algo_ver, f_tier)"
                " VALUES(?, 'x', 'm', 1, 'standard')", (new_id,))
    con.commit()
    con.close()
    p2 = call(base, f"/api/sync/pending?job_id={created['job_id']}")
    R.check("转写过了 → 还没转写 0 个", p2["need_transcript"], 0)
    R.check("检测过了 → 还没检测 0 个", p2["need_vision"], 0)
    R.check("向量没跑过 → 还是 1 个", p2["need_vector"], 1)
    R.check("人脸没跑过 → 还是 1 个", p2["need_face"], 1)

    # ══════════════ G. 内容变了 ══════════════
    R.section("G. 内容变了的素材")
    con = mm.connect(str(DATA / "mini_media.db"))
    b_id = int(con.execute("SELECT asset_id FROM assets WHERE path='4月21号/b.mp4'")
               .fetchone()[0])
    con.execute("INSERT INTO transcript_runs(asset_id, sha256, model, algo_ver,"
                " has_speech, seg_count) VALUES(?, 'x', 'm', 1, 0, 0)", (b_id,))
    con.commit()
    con.close()
    (ROOT / "4月21号" / "b.mp4").write_bytes(b"ZZZ" * 300)
    created = call(base, "/api/scan", method="POST", body={"frames": False})
    job = wait_job(base, created["job_id"])
    R.check("任务结果 invalidated", job["invalidated"], 1)
    p = call(base, f"/api/sync/pending?job_id={created['job_id']}")
    R.check("pending 里 invalidated", p["invalidated"], 1)
    con = mm.connect(str(DATA / "mini_media.db"))
    R.check("旧转写记录被清掉",
            int(con.execute("SELECT count(*) FROM transcript_runs WHERE asset_id=?",
                            (b_id,)).fetchone()[0]), 0)
    con.close()

    # ══════════════ A2. 素材目录不在 ══════════════
    R.section("A2. 素材目录不在（盘没插）")
    moved = WORK / "素材_挪走"
    ROOT.rename(moved)
    ch = call(base, "/api/sync/check")
    R.check("available", ch["available"], False)
    R.check("不报变动", ch["changed"], False)
    moved.rename(ROOT)

# ---------------------------------------------------------------- 收尾
shutil.rmtree(WORK, ignore_errors=True)
sys.exit(R.finish())
