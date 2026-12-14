#!/usr/bin/env python3
"""阶段15：视觉识别（空镜识别）的测试。

跑法：
    python3 -I tests/test_vision.py

测什么：
  V. 离线：worker 在 socket 全拦死的情况下能不能跑（**这是最要紧的一条**）
  E. 判定：占比、空镜标记、幂等、级联删除
  P. 增量：已检测的不再检测
  H. 核心模块纯标准库

⚠️ **不跑真模型**做大部分断言 —— 跑一次 YOLOE 要几秒，
   测试套件会变成几十秒。真正的端到端（带模型）单独跑，
   这里用「假 worker」验证管线逻辑：
   把 vision_pipeline.detect_batch 换成一个返回固定结果的函数，
   管线其余部分（读帧、写库、增量、级联）都是真的。

真的带模型跑一次的方法：
    python3 -I tests/test_vision.py --with-model
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import sqlite3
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

from _common import Report, third_party_imports, model_available, model_dir  # noqa: E402

R = Report("阶段15 视觉识别（空镜）")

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
            "algo_ver": 1, "tier": "standard", "sha256": "x",
            "duration_s": max(times) if times else 0,
            "frame_count": len(frames), "frames": frames,
        }, ensure_ascii=False))
    return rel


def fresh_db(tmp: Path, name: str = "test.db"):
    """开一个**干净的**库。

    ⚠️ name 必须每次不同 —— 原来固定叫 "test.db"，
    同一个 tmp 下开好几个连接，其实**指的是同一个文件**，
    前面的测试留下的数据全在里面（实测：FTS rowid 错位，
    搜 travel 命中了别的素材）。
    """
    import mini_media_db as mdb
    import vision as vis

    db = tmp / name
    con = mdb.connect(str(db))
    vis.ensure_visual_schema(con)
    con.commit()
    return con, db


def add_video(con, path: str, sha: str = "s1") -> int:
    cur = con.execute(
        "INSERT INTO assets(path, sha256, size_bytes, mtime) VALUES(?,?,?,?)",
        (path, sha, 100, 1.0))
    con.commit()
    return int(cur.lastrowid)


def fake_detect(person_frames: set[int]):
    """造一个假的 detect_batch，返回指定的帧有人。"""
    def _fake(items, **kwargs):
        out = []
        for it in items:
            idx = int(it.get("idx") or 0)
            dets = ([{"label": "person", "conf": 0.9,
                      "box": [1.0, 2.0, 3.0, 4.0]}] if idx in person_frames else [])
            out.append({"idx": idx, "t": it.get("t"), "detections": dets})
        return out, ""
    return _fake


def main() -> int:
    with_model = "--with-model" in sys.argv

    # ══════════════ V. 离线 ══════════════
    R.section("V. 离线：socket 全拦死能不能跑")
    tmp = Path(tempfile.mkdtemp(prefix="mmvis-"))
    try:
        # 拦死 socket 的子进程脚本
        probe = tmp / "offline_probe.py"
        probe_src = """
import os, socket, sys, json
BLOCKED = []
class G(socket.socket):
    def connect(self, a):
        h = a[0] if isinstance(a, tuple) else str(a)
        if h not in ('127.0.0.1', '::1', 'localhost'):
            BLOCKED.append(str(a))
            raise OSError('BLOCKED')
        return super().connect(a)
socket.socket = G
socket.getaddrinfo = lambda *a, **k: (_ for _ in ()).throw(OSError('blocked'))
os.environ['YOLO_OFFLINE'] = '1'
sys.path.insert(0, sys.argv[1])
import detect_worker as W
res = W.detect([{'frame': sys.argv[2], 'idx': 0, 't': 1.0}], ['person'], 0.25, 'cpu')
print(json.dumps({'n': len(res), 'blocked': W._blocked}))
"""
        probe.write_text(probe_src, encoding="utf-8")
        # ⚠️ 必须用 **vision venv** 的 python —— 主 venv 没装 ultralytics，
        # 跑起来只会报 ModuleNotFoundError，测不到「离线能不能跑」。
        import vision_pipeline as _vp
        vpy = _vp.vision_env_python()
        # ⚠️ **没装 vision venv 要「跳过」，不能「失败」** ——
        #    CI 上不装那三套 ML 环境（2.8GB + 要 Python 3.12）。
        #    缺环境不是代码的问题，写成断言会让 CI 一上来就红。
        if vpy is None:
            R.skip("worker 离线跑完", "没装 vision venv（./setup.sh --ml）")
            return R.finish()
        # ⚠️ **没装模型就跳过** —— 模型 2.8GB，不会跟着仓库走，
        #    CI 上必然没有。缺模型不是代码的问题。
        if not model_available("yoloe"):
            R.skip("worker 离线跑完", "没找到 YOLOE 模型目录（跑 ./setup.sh --models 装）")
            return R.finish()
        # ⚠️ **模型目录要用环境变量传给子进程** ——
        #    应用里就是这么干的（api.py 的 apply_model_dirs 把配置写进环境变量，
        #    worker 子进程直接继承）。不传的话，worker 只会去找它自己的默认目录。
        env = dict(os.environ, MM_CONFIG=str(tmp / "none.json"),
                   MINIMEDIA_YOLOE_DIR=str(model_dir("yoloe")))
        proc = subprocess.run(
            [str(vpy), "-I", str(probe), str(STAGE0_DIR),
             str(tmp / "no_such_frame.jpg")],
            capture_output=True, text=True, timeout=300, env=env)
        out = proc.stdout.strip().splitlines()[-1] if proc.stdout.strip() else "{}"
        try:
            data = json.loads(out)
        except ValueError:
            data = {}
        R.check_true("worker 在断网下能跑完（不抛异常）",
                     proc.returncode == 0, (proc.stderr or "")[-400:])
        R.check("worker 自己记录的出网尝试数", len(data.get("blocked") or []), 0)

        # 遥测开关
        R.section("V2. 遥测关掉")
        code = (
            "import os,sys\n"
            "os.environ['YOLO_OFFLINE']='1'\n"
            "sys.path.insert(0,sys.argv[1])\n"
            "from ultralytics.utils import SETTINGS\n"
            "SETTINGS.update({'sync': False})\n"
            "print(SETTINGS['sync'])\n")
        p2 = subprocess.run([str(vpy), "-I", "-c", code, str(STAGE0_DIR)],
                            capture_output=True, text=True, timeout=300)
        val = p2.stdout.strip().splitlines()[-1] if p2.stdout.strip() else "?"
        R.check("SETTINGS['sync'] 是 False", val, "False")

        # ══════════════ E. 判定 ══════════════
        R.section("E. 空镜判定")
        import vision as vis
        import vision_pipeline as vp

        con, db = fresh_db(tmp)
        data_dir = tmp / "data"
        data_dir.mkdir(exist_ok=True)
        rel = make_frame_zip(data_dir, [1.0, 3.0, 5.0, 7.0])
        aid = add_video(con, "v.mov")
        con.execute(
            "INSERT INTO frame_sets(asset_id, sha256, zip_path, frame_count, "
            "duration_s, algo_ver, tier, total_bytes, meta_json) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (aid, "s1", rel, 4, 8.0, 1, "standard", 1, "{}"))
        con.commit()

        # 全空 → 空镜
        orig = vp.detect_batch
        vp.detect_batch = fake_detect(set())
        st = vp.run_pipeline(con, data_dir)
        vp.detect_batch = orig
        R.check("全空帧 → 判定为空镜", st["empty"], 1)
        R.check("分析了几帧", st["analyzed"], 1)
        row = con.execute(
            "SELECT frames_total, frames_person, person_ratio, is_empty "
            "FROM asset_visual WHERE asset_id=?", (aid,)).fetchone()
        R.check("帧总数", row["frames_total"], 4)
        R.check("有人帧数", row["frames_person"], 0)
        R.check("占比", round(row["person_ratio"], 3), 0.0)
        R.check("空镜标记", row["is_empty"], 1)
        R.check("检出框数（空 → 0）",
                con.execute("SELECT count(*) FROM frame_detections").fetchone()[0], 0)

        # 1/4 帧有人 = 25% ≥ 20% → 不算空镜
        vp.detect_batch = fake_detect({0})
        st2 = vp.run_pipeline(con, data_dir, force=True)
        vp.detect_batch = orig
        R.check("1/4 帧有人（25%）→ 不算空镜", st2["empty"], 0)
        row2 = con.execute(
            "SELECT frames_person, person_ratio, is_empty FROM asset_visual "
            "WHERE asset_id=?", (aid,)).fetchone()
        R.check("有人帧数", row2["frames_person"], 1)
        R.check("占比", round(row2["person_ratio"], 3), 0.25)
        R.check("空镜标记", row2["is_empty"], 0)

        # 幂等：重复跑不产生重复行
        n_before = con.execute(
            "SELECT count(*) FROM frame_detections").fetchone()[0]
        vp.detect_batch = fake_detect({0})
        vp.run_pipeline(con, data_dir, force=True)
        vp.detect_batch = orig
        n_after = con.execute(
            "SELECT count(*) FROM frame_detections").fetchone()[0]
        R.check("重复跑不产生重复行", n_after, n_before)

        # 检测框内容对不对
        d = con.execute(
            "SELECT frame_idx, frame_t, label, conf FROM frame_detections "
            "ORDER BY frame_idx LIMIT 1").fetchone()
        R.check("检出的类别", d["label"], "person")
        R.check("框的时刻", d["frame_t"], 1.0)

        # ══════════════ P. 增量 ══════════════
        R.section("P. 增量：已检测的不再检测")
        todo = vp.plan(con)
        R.check("已检测的不再出现在待办里", len(todo), 0)
        con.execute("UPDATE assets SET sha256='changed' WHERE asset_id=?", (aid,))
        con.commit()
        R.check("内容变了 → 重新出现在待办里", len(vp.plan(con)), 1)
        R.check("force=True → 强制重跑", len(vp.plan(con, force=True)), 1)

        # ══════════════ 阶段17. 帧档位进「检测身份」 ══════════════
        R.section("阶段17. 换帧档位 → 旧检测结果作废重跑")
        con.execute("UPDATE assets SET sha256='s1' WHERE asset_id=?", (aid,))
        con.commit()
        R.check("（前提）改回原内容后不用重跑", len(vp.plan(con)), 0)
        # ⚠️ 检测结果是用**某一档的帧**算出来的 ——
        #    档位一换，帧数变了，判定也就变了，旧结果必须作废。
        R.check("visual_runs 记着检测时用的档位",
                con.execute("SELECT f_tier FROM visual_runs").fetchone()[0],
                "standard")
        con.execute("UPDATE frame_sets SET tier='dense' WHERE asset_id=?", (aid,))
        con.commit()
        R.check("档位从 standard 改成 dense → 重新出现在待办里",
                len(vp.plan(con)), 1)
        todo = vp.plan(con)
        R.check_true("待办里带着新档位",
                     todo and todo[0].get("tier") == "dense", str(todo[:1]))
        # 检测完会记上新档位 → 不用再重跑
        vis.write_detection(con, aid, [{"idx": 0, "t": 1.0, "detections": []}],
                            sha256="s1", f_tier="dense")
        con.commit()
        R.check("用 dense 档重检后 → 不用再跑了", len(vp.plan(con)), 0)
        R.check("visual_runs 记的是 dense",
                con.execute("SELECT f_tier FROM visual_runs").fetchone()[0],
                "dense")

        # ══════════════ E7. 级联删除 ══════════════
        R.section("E7. 素材删了 → 检测记录跟着删")
        con.execute("DELETE FROM assets WHERE asset_id=?", (aid,))
        con.commit()
        R.check("检测框被级联删掉",
                con.execute("SELECT count(*) FROM frame_detections").fetchone()[0], 0)
        R.check("汇总被级联删掉",
                con.execute("SELECT count(*) FROM asset_visual").fetchone()[0], 0)
        R.check("run 记录被级联删掉",
                con.execute("SELECT count(*) FROM visual_runs").fetchone()[0], 0)

        # ══════════════ 帧集读不出来 ══════════════
        R.section("边界：帧集读不出来")
        con2, _ = fresh_db(tmp, 'test2.db')
        aid2 = add_video(con2, "bad.mov")
        con2.execute(
            "INSERT INTO frame_sets(asset_id, sha256, zip_path, frame_count, "
            "duration_s, algo_ver, tier, total_bytes, meta_json) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (aid2, "s1", "frames/does/not/exist.zip", 0, 0.0, 1, "standard", 0, "{}"))
        con2.commit()
        vp.detect_batch = fake_detect(set())
        st3 = vp.run_pipeline(con2, data_dir)
        vp.detect_batch = orig
        R.check("帧集缺失 → 算失败，不崩", st3["failed"], 1)
        R.check("失败的不会被算成已分析", st3["analyzed"], 0)

        # ══════════════ 阶段16：看画面板块的搜索 + 筛选 ══════════════
        R.section("阶段16：看画面板块能按文件名搜、能套用筛选条件")
        con4, _ = fresh_db(tmp, 'test4.db')
        # 三个素材，其中两个在同一个目录。
        for p, sha in (("travel/a.mov", "sa"), ("travel/b.mov", "sb"),
                       ("other/c.mov", "sc")):
            aid = add_video(con4, p, sha)
            # 手动写视觉汇总（不跑模型）—— 只要「已检测过」这个状态。
            con4.execute(
                "INSERT INTO asset_visual(asset_id, frames_total, frames_person, "
                "person_ratio, is_empty, model, algo_ver) VALUES(?,?,?,?,?,?,?)",
                (aid, 2, 0, 0.0, 1, vis.DEFAULT_MODEL, vis.ALGO_VER))
        # FTS 索引：模拟扫描后建好的状态（真实库里 scan() 会写）。
        for aid, p in ((1, "travel/a.mov"), (2, "travel/b.mov"), (3, "other/c.mov")):
            con4.execute(
                "INSERT INTO assets_fts(rowid, path, path_rev, tags) VALUES(?,?,?,?)",
                (aid, p, p[::-1], ""))
        con4.commit()

        items = vis.list_visual_assets(con4, mode="all")
        R.check("没搜索时列出全部 3 个", len(items), 3)

        # 按文件名搜（走 FTS5，跟「搜文件名」同一套）
        hits = vis.list_visual_assets(con4, mode="all", match='"travel"')
        R.check("搜 travel → 命中 2 个", len(hits), 2)
        R.check("搜 travel → 命中的都是 travel/ 下的",
                all(h["path"].startswith("travel/") for h in hits), True)
        hits2 = vis.list_visual_assets(con4, mode="all", match='"c.mov"')
        R.check("搜 c.mov → 命中 1 个", len(hits2), 1)
        R.check("搜 c.mov → 命中的是 other/c.mov",
                hits2[0]["path"] if hits2 else "", "other/c.mov")

        # 套用筛选条件（跟 /api/search 同一套 SQL 生成器）
        import mini_media_db as mdb
        where, params = mdb.filter_sql(mdb.Filters(dirs=("travel",)))
        fitems = vis.list_visual_assets(con4, mode="all",
                                        where_extra=where, params_extra=params)
        R.check("筛选「目录=travel」→ 2 个", len(fitems), 2)
        where2, params2 = mdb.filter_sql(mdb.Filters(dirs=("travel",)))
        fitems2 = vis.list_visual_assets(con4, mode="all", match='"travel"',
                                         where_extra=where2, params_extra=params2)
        R.check("搜索 + 筛选同时生效 → 还是 2 个", len(fitems2), 2)
        where3, params3 = mdb.filter_sql(mdb.Filters(dirs=("other",)))
        fitems3 = vis.list_visual_assets(con4, mode="all", match='"travel"',
                                         where_extra=where3, params_extra=params3)
        R.check("搜索 + 筛选互相打架 → 0 个（不能各算各的）", len(fitems3), 0)

        # 总数（前端要显示「共 N 条」）
        total = vis.count_visual_assets(con4, mode="all")
        R.check("总数 = 3", total, 3)
        total2 = vis.count_visual_assets(con4, mode="all", match='"travel"')
        R.check("带搜索的总数 = 2", total2, 2)

        # ══════════════ 阶段16：看画面的暂停 / 断点续跑 ══════════════
        #
        # 用户要求：「还需要加一个「继续」按钮，功能是断点处继续」。
        # 这里测的是**数据层**的「继续」到底续不续得上：
        #   - 暂停后已检测的结果保留
        #   - 继续时**已检测过的不重做**（只跑剩下的）
        #   - 进度数字**连续**（不跳回 0）
        R.section("阶段16：看画面的暂停 → 断点续跑")
        import jobs as jobq
        import vision_pipeline as vpipe

        con5, db5 = fresh_db(tmp, 'test5.db')
        jobs_db = tmp / 'test5_jobs.db'
        data_dir5 = tmp / "data5"
        data_dir5.mkdir(exist_ok=True)
        # 三个视频，都有帧集（检测的前提）。
        for i in range(3):
            aid = add_video(con5, f"v{i}.mov", f"sha{i}")
            rel5 = make_frame_zip(data_dir5, [1.0, 3.0])
            con5.execute(
                "INSERT INTO frame_sets(asset_id, sha256, zip_path, frame_count, "
                "duration_s, algo_ver, tier, total_bytes, meta_json) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (aid, f"sha{i}", rel5, 2, 4.0, 1, "standard", 1, "{}"))
        con5.commit()

        # 建一个视觉任务。
        created = jobq.create_job(str(jobs_db), str(tmp), str(db5),
                                  kind="vision", vision=True)
        jid = created["job_id"]
        cj = jobq._open(str(jobs_db))
        jobq.transition(cj, jid, jobq.RUNNING)
        cj.close()

        # 假检测：记下被检测了哪些视频。
        # ⚠️ 第一次调用之后写「暂停」标记 ——
        #    这样管线跑完第一个视频就停（stop_check 在每个视频开头查一次）。
        seen_calls: list[int] = []

        def fake_detect_pause(items, **kwargs):
            seen_calls.append(1)
            out = [{"idx": int(it.get("idx") or 0), "t": it.get("t"),
                    "detections": []} for it in items]
            if len(seen_calls) == 1:
                jobq.request_stop(str(jobs_db), jid, jobq.PAUSE_ACTION)
            return out, ""

        orig_detect = vpipe.detect_batch
        vpipe.detect_batch = fake_detect_pause
        try:
            jobq.run_vision_job(str(jobs_db), jid, str(tmp), str(db5),
                                str(data_dir5))
        finally:
            vpipe.detect_batch = orig_detect

        row = jobq.get_job(str(jobs_db), jid)
        R.check("暂停后任务状态 = PAUSED", row["status"], "PAUSED")
        R.check("暂停时检测了 1 个视频", row["vision_analyzed"], 1)
        R.check("暂停时进度 done = 1", row["vision_done"], 1)
        R.check("进度 total = 3（全集，不是剩下 2 个）", row["vision_total"], 3)
        n_analyzed = con5.execute(
            "SELECT count(*) FROM visual_runs").fetchone()[0]
        R.check("已检测的结果留在库里（暂停不丢数据）", n_analyzed, 1)

        # ── 断点续跑 ──
        resumed = jobq.resume_job(str(jobs_db), jid)
        R.check("「继续」把任务改回 PENDING", resumed["status"], "PENDING")
        R.check("「继续」的是**同一个任务**（没新建）", resumed["job_id"], jid)

        seen_calls.clear()
        orig_detect = vpipe.detect_batch
        vpipe.detect_batch = lambda items, **kw: (
            seen_calls.append(1),
            ([{"idx": int(it.get("idx") or 0), "t": it.get("t"),
               "detections": []} for it in items], ""))[1]
        try:
            cj = jobq._open(str(jobs_db))
            jobq.transition(cj, jid, jobq.RUNNING)
            cj.close()
            jobq.run_vision_job(str(jobs_db), jid, str(tmp), str(db5),
                                str(data_dir5))
        finally:
            vpipe.detect_batch = orig_detect

        row2 = jobq.get_job(str(jobs_db), jid)
        R.check("续跑完状态 = DONE", row2["status"], "DONE")
        # ⚠️ 关键断言：续跑**只跑了剩下 2 个**，已检测过的不重做。
        #    第二个视频有帧集但已经检测过 → plan() 会跳过它。
        R.check("续跑只处理了剩下的 2 个（已检测的不重做）",
                len(seen_calls), 2)
        R.check("三个视频都检测过了",
                con5.execute("SELECT count(*) FROM visual_runs").fetchone()[0], 3)
        # ⚠️ 进度数字**连续**：done 应该是 3，不是 2。
        #    （不连续的话进度条会跳回 0，用户以为白干了。）
        R.check("续跑后进度 done = 3（连续，不跳回 0）", row2["vision_done"], 3)
        R.check("续跑后进度 total 还是 3", row2["vision_total"], 3)
        R.check("续跑后累计分析数 = 3", row2["vision_analyzed"], 3)

        # ══════════════ H. 纯标准库 ══════════════
        R.section("H. 核心模块纯标准库")
        # ⚠️ 阶段52：现在**递归**查 —— 本地模块只要自己也是纯标准库就不算违规
        #（详见 _common.third_party_imports 的说明）。
        for fname in ("vision.py",):
            R.check(f"{fname} 顶层没有第三方依赖",
                    sorted(third_party_imports(fname)), [])

        # ══════════════ 真的带模型跑一次 ══════════════
        if with_model:
            R.section("带真模型跑一次（--with-model）")
            if not vp.vision_env_ready():
                R.skip("真模型检测", "没装 vision venv")
            else:
                R.check("clip 兼容层装上了", vp.ensure_clip_shim(), True)
                con3, _ = fresh_db(tmp, 'test3.db')
                data_dir3 = tmp / "data3"
                data_dir3.mkdir(exist_ok=True)
                rel3 = make_frame_zip(data_dir3, [1.0, 3.0])
                aid3 = add_video(con3, "real.mov")
                con3.execute(
                    "INSERT INTO frame_sets(asset_id, sha256, zip_path, frame_count, "
                    "duration_s, algo_ver, tier, total_bytes, meta_json) "
                    "VALUES(?,?,?,?,?,?,?,?,?)",
                    (aid3, "s1", rel3, 2, 4.0, 1, "standard", 1, "{}"))
                con3.commit()
                st4 = vp.run_pipeline(con3, data_dir3)
                R.check("真模型跑完没失败", st4["failed"], 0)
                R.check("分析成功", st4["analyzed"], 1)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    return R.finish()


if __name__ == "__main__":
    sys.exit(main())
