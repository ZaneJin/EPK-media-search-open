#!/usr/bin/env python3
"""阶段19：SigLIP 视觉向量（存储 + 检索）的测试。

跑法：
    python3 -I tests/test_vectors.py

测什么：
  V. 编解码：float32 BLOB / base64 往返零误差
  S. 存储：写、读、幂等、级联删除
  P. 增量：算过的不重算
  Q. 检索：余弦排序、按素材聚合
  H. 核心模块纯标准库
  O. 离线：worker 在 socket 全拦死的情况下能不能跑

⚠️ **大部分断言不跑真模型** —— SigLIP 加载一次 26.4 秒，
   测试套件不该变成几十秒。管线逻辑用「假 worker」验证
   （跟 test_vision.py 一个套路）。

真的带模型跑一次的方法：
    python3 -I tests/test_vectors.py --with-model
"""
from __future__ import annotations

import json
import math
import os
import shutil
import sqlite3
import struct
import subprocess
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

from _common import Report, model_available, model_dir  # noqa: E402

R = Report("阶段19 视觉向量（SigLIP）")

MEMBER_FMT = "{idx:03d}.jpg"


def make_frame_zip(dest: Path, times: list[float]) -> str:
    """造一个帧集 zip（跟阶段10 的格式一样）。返回相对路径。"""
    rel = "frames/aa/bb.zip"
    zpath = dest / rel
    zpath.parent.mkdir(parents=True, exist_ok=True)
    frames = []
    with zipfile.ZipFile(str(zpath), "w", zipfile.ZIP_STORED) as z:
        for i, t in enumerate(times):
            member = MEMBER_FMT.format(idx=i)
            z.writestr(member, b"\xff\xd8\xff\xe0" + bytes([i]) * 100)
            frames.append({"idx": i, "member": member, "t": t,
                           "w": 1, "h": 1, "bytes": 100})
        z.writestr("meta.json", json.dumps({
            "algo_ver": 2, "tier": "standard", "sha256": "x",
            "duration_s": max(times) if times else 0,
            "frame_count": len(frames), "frames": frames,
        }, ensure_ascii=False))
    return rel


def fresh_db(tmp: Path, name: str = "test.db"):
    """开一个干净的库。"""
    import mini_media_db as mdb
    import vectors as vec
    db = tmp / name
    con = mdb.connect(str(db))
    vec.ensure_vector_schema(con)
    con.commit()
    return con, db


def add_video(con, path: str, sha: str = "s1", zip_rel: str = "") -> int:
    cur = con.execute(
        "INSERT INTO assets(path, sha256, size_bytes, mtime) VALUES(?,?,?,?)",
        (path, sha, 100, 1.0))
    con.commit()
    aid = int(cur.lastrowid)
    if zip_rel:
        con.execute(
            "INSERT OR REPLACE INTO frame_sets"
            "(asset_id, sha256, zip_path, frame_count, duration_s, algo_ver,"
            " tier, total_bytes) VALUES(?,?,?,?,?,?,?,?)",
            (aid, sha, zip_rel, 3, 3.0, 2, "standard", 300))
        con.commit()
    return aid


def unit_vec(seed: int, dim: int = 8) -> list[float]:
    """造一个确定性的单位向量（便于断言）。"""
    vals = [math.sin(seed * (i + 1)) for i in range(dim)]
    n = math.sqrt(sum(v * v for v in vals)) or 1.0
    return [v / n for v in vals]


def main() -> int:
    with_model = "--with-model" in sys.argv
    tmp = Path(tempfile.mkdtemp(prefix="mmvec-"))
    try:
        # ══════════════ V. 编解码 ══════════════
        R.section("V. 向量编解码")
        import vectors as vec

        v = [0.5, -0.25, 0.125, 0.0]
        blob = vec.encode_vec(v)
        R.check("BLOB 长度 = 4×4 字节", len(blob), 16)
        rt = vec.decode_vec(blob)
        R.check_true("float32 往返误差 < 1e-7",
                     all(abs(a - b) < 1e-7 for a, b in zip(v, rt)), str(rt))

        b64 = vec.encode_vec_b64(v)
        rt2 = vec.decode_vec_b64(b64)
        R.check_true("base64 往返**零误差**",
                     all(a == b for a, b in zip(v, rt2)), str(rt2))
        R.check("base64 长度 = ceil(字节数×4/3)", len(b64), 24)

        R.check_true("空向量解码不炸", vec.decode_vec(b"") == [], "")
        R.check_true("坏 base64 不炸", vec.decode_vec_b64("!!!") == [], "")

        # ══════════════ S. 存储 ══════════════
        R.section("S. 存储")
        con, db = fresh_db(tmp, "vec1.db")
        aid = add_video(con, "/tmp/a.mp4", "sha_a")
        r = vec.write_vectors(con, aid, [
            {"frame_idx": 0, "vec": unit_vec(1)},
            {"frame_idx": 1, "vec": unit_vec(2)},
        ], sha256="sha_a")
        R.check("写了 2 个向量", r["written"], 2)
        R.check("跳过了 0 个", r["skipped"], 0)

        n = con.execute("SELECT count(*) FROM frame_vectors").fetchone()[0]
        R.check("表里有 2 行", n, 2)
        n = con.execute("SELECT count(*) FROM vector_runs").fetchone()[0]
        R.check("vector_runs 有 1 行（幂等记录）", n, 1)

        # 重复写同一个 frame_idx → 应该替换，不是翻倍
        vec.write_vectors(con, aid, [{"frame_idx": 0, "vec": unit_vec(9)}],
                          sha256="sha_a")
        n = con.execute("SELECT count(*) FROM frame_vectors").fetchone()[0]
        R.check("重复写同一个 frame_idx → 还是 2 行（替换）", n, 2)
        # ⚠️ **曾经真出过的 bug**：表里没有 UNIQUE(asset_id, frame_idx)，
        #    INSERT OR REPLACE 退化成普通 INSERT，同一帧越堆越多。
        #    修法是加唯一索引 —— 这里再验一遍「重算不会堆行」。
        idx = {r[1] for r in con.execute("PRAGMA index_list(frame_vectors)")}
        R.check_true("有唯一索引",
                     any("uq_frame_vectors" in i for i in idx), str(idx))
        vec.write_vectors(con, aid, [
            {"frame_idx": 0, "vec": unit_vec(1)},
            {"frame_idx": 1, "vec": unit_vec(2)},
        ], sha256="sha_a")
        n = con.execute("SELECT count(*) FROM frame_vectors").fetchone()[0]
        R.check("重算一遍还是 2 行（不堆行）", n, 2)

        # 空 vec 要跳过
        r = vec.write_vectors(con, aid, [{"frame_idx": 5, "vec": []},
                                          {"frame_idx": None, "vec": unit_vec(1)}],
                              sha256="sha_a")
        R.check("空向量/无 idx 被跳过", r["skipped"], 2)

        # 级联删除
        con.execute("DELETE FROM assets WHERE asset_id=?", (aid,))
        con.commit()
        n = con.execute("SELECT count(*) FROM frame_vectors").fetchone()[0]
        R.check("删素材 → 向量跟着删（级联）", n, 0)

        # ══════════════ Q. 检索 ══════════════
        R.section("Q. 检索")
        con, db = fresh_db(tmp, "vec2.db")
        a1 = add_video(con, "/tmp/v1.mp4", "s1")
        a2 = add_video(con, "/tmp/v2.mp4", "s2")
        # a1 的第 0 帧跟 query 完全一样
        q = unit_vec(42)
        vec.write_vectors(con, a1, [
            {"frame_idx": 0, "vec": q},
            {"frame_idx": 1, "vec": unit_vec(7)},
        ], sha256="s1")
        vec.write_vectors(con, a2, [
            {"frame_idx": 0, "vec": unit_vec(99)},
        ], sha256="s2")

        hits = vec.search(con, q, top_k=5)
        R.check("命中 3 帧", len(hits), 3)
        R.check("排第一的是完全相同那个", hits[0]["asset_id"], a1)
        R.check("排第一的是第 0 帧", hits[0]["frame_idx"], 0)
        R.check_true("相似度递减", hits[0]["score"] >= hits[1]["score"] >= hits[2]["score"],
                     str([round(h["score"], 4) for h in hits]))
        R.check_true("完全相同的相似度 ≈ 1.0",
                     abs(hits[0]["score"] - 1.0) < 1e-5, str(hits[0]["score"]))

        # top_k
        hits = vec.search(con, q, top_k=2)
        R.check("top_k=2 只回 2 条", len(hits), 2)

        # 聚合
        # ⚠️ 用**显式**的命中列表，别拿 top_k 的结果 ——
        #    top_k=2 回来的两条不一定都是 a1，计数会飘。
        agg_in = [
            {"asset_id": a1, "frame_idx": 0, "score": 0.9},
            {"asset_id": a1, "frame_idx": 1, "score": 0.5},
            {"asset_id": a2, "frame_idx": 0, "score": 0.7},
        ]
        agg = vec.aggregate_by_asset(agg_in)
        R.check("聚合后剩 2 个素材", len(agg), 2)
        R.check_true("聚合后按素材去重", len({d["asset_id"] for d in agg}) == len(agg),
                     str(agg))
        a1row = [d for d in agg if d["asset_id"] == a1][0]
        R.check("聚合保留最高分帧", a1row["best_frame"], 0)
        R.check("聚合计数命中帧数", a1row["hits"], 2)
        a2row = [d for d in agg if d["asset_id"] == a2][0]
        R.check("a2 只命中 1 帧", a2row["hits"], 1)
        R.check_true("聚合结果按分数倒序",
                     agg[0]["score"] >= agg[1]["score"], str(agg))

        # ══════════════ P. 增量 ══════════════
        R.section("P. 增量")
        import vector_pipeline as vp
        con, db = fresh_db(tmp, "vec3.db")
        zrel = make_frame_zip(tmp, [0.0, 1.0, 2.0])
        add_video(con, "/tmp/inc.mp4", "sinc", zrel)
        todo = vp.plan(con)
        R.check("没算过 → 1 个待算", len(todo), 1)

        vec.write_vectors(con, todo[0]["asset_id"],
                          [{"frame_idx": 0, "vec": unit_vec(1)}],
                          sha256="sinc", f_tier="standard")
        todo = vp.plan(con)
        R.check("算过了 → 0 个待算", len(todo), 0)

        # 换档位 → 要重算
        con.execute("UPDATE vector_runs SET f_tier='fine'")
        con.commit()
        todo = vp.plan(con)
        R.check("档位变了 → 1 个待算", len(todo), 1)

        # 换模型 → 要重算
        con.execute("UPDATE vector_runs SET f_tier='standard'")
        con.commit()
        todo = vp.plan(con, model="other-model")
        R.check("模型变了 → 1 个待算", len(todo), 1)

        # force
        todo = vp.plan(con, force=True)
        R.check("force=True → 全算", len(todo), 1)

        # ══════════════ H. 纯标准库 ══════════════
        R.section("H. 核心模块纯标准库")
        proj = STAGE0_DIR.parent
        for name in ("vectors.py", "vector_pipeline.py"):
            src = (STAGE0_DIR / name).read_text(encoding="utf-8")
            bad = [m for m in ("import numpy", "import torch", "import open_clip",
                               "from PIL", "import PIL", "import fastapi")
                   if m in src]
            R.check_true(f"{name} 没引第三方库", not bad, str(bad))

        # ══════════════ O. 离线 ══════════════
        R.section("O. 离线：socket 全拦死能不能跑")
        vpy = vp.vision_env_python()
        if vpy is None:
            R.skip("离线测试", "vision venv 不在")
        elif not model_available("siglip"):
            # ⚠️ **没装模型就跳过** —— 模型 2.8GB，不会跟着仓库走，
            #    CI 上必然没有。缺模型不是代码的问题。
            R.skip("离线测试", "没找到 SigLIP 模型目录（跑 ./setup.sh --models 装）")
        else:
            probe = tmp / "offline_probe.py"
            probe.write_text("""
import json, socket, sys
BLOCKED = []
class G(socket.socket):
    def connect(self, a):
        h = a[0] if isinstance(a, tuple) else str(a)
        if h not in ('127.0.0.1', '::1', 'localhost'):
            BLOCKED.append(str(a)); raise OSError('BLOCKED')
        return super().connect(a)
socket.socket = G
socket.getaddrinfo = lambda *a, **k: (_ for _ in ()).throw(OSError('blocked'))
sys.path.insert(0, sys.argv[1])
import embed_worker as W
try:
    W._load_model()
    print(json.dumps({'ok': True, 'blocked': W._blocked}))
except Exception as e:
    print(json.dumps({'ok': False, 'err': str(e), 'blocked': W._blocked}))
""", encoding="utf-8")
            proc = subprocess.run(
                [str(vpy), str(probe), str(STAGE0_DIR)],
                capture_output=True, text=True, timeout=180,
                # ⚠️ **模型目录要用环境变量传给子进程** ——
                #    应用里就是这么干的（api.py 的 apply_model_dirs 把配置写进
                #    环境变量，worker 子进程直接继承）。
                env=dict(os.environ, MINIMEDIA_SIGLIP_DIR=str(model_dir("siglip"))))
            out = proc.stdout.strip().splitlines()[-1] if proc.stdout.strip() else "{}"
            try:
                res = json.loads(out)
            except ValueError:
                res = {}
            R.check_true("模型在离线模式下加载成功", res.get("ok"), str(res)[:200])
            R.check_true("全程没出网（blocked 为空）",
                         not res.get("blocked"), str(res.get("blocked")))

        # ══════════════ M. 带真模型 ══════════════
        if with_model:
            R.section("M. 带真模型端到端")
            if vpy is None:
                R.skip("端到端", "vision venv 不在")
            else:
                try:
                    with vp.EmbedWorker() as w:
                        b64 = w.encode_text("导演在讲戏")
                        v = vec.decode_vec_b64(b64)
                        R.check("真模型出的向量是 1152 维", len(v), 1152)
                        R.check_true("向量是单位长度",
                                     abs(vec._norm(v) - 1.0) < 1e-3,
                                     str(vec._norm(v)))
                        n = vec.cosine(v, v)
                        R.check_true("自己跟自己余弦 = 1.0", abs(n - 1.0) < 1e-4, str(n))
                except Exception as exc:
                    R.check_true("真模型能跑", False, f"{type(exc).__name__}: {exc}")
        else:
            R.skip("带真模型端到端", "加 --with-model 才跑（要 26 秒加载模型）")

    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    return R.finish()


if __name__ == "__main__":
    sys.exit(main())
