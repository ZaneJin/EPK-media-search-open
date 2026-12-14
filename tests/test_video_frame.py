#!/usr/bin/env python3
"""阶段5.1：视频抽帧的核心测试。

跑法：
    python3 -I tests/test_video_frame.py
    （或者从任何目录跑都行 —— 路径是从 __file__ 推导的）

覆盖：
  [1] videoframe 的机械层（认扩展名、探测时长、选抽帧点）
  [2] 批量抽帧（10 个真视频）
  [3] thumbs 层：视频走抽帧路径，假视频失败不影响别人
  [4] 复用逻辑：再跑一次不该重新抽
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import (  # noqa: E402
    Report, make_real_videos, make_broken_video, venv_python,
)

import mini_media_db as m  # noqa: E402
import thumbs as T  # noqa: E402
import videoframe as V  # noqa: E402

R = Report("阶段5.1 视频抽帧")


def main() -> int:
    R.section("1. videoframe 的机械层")
    R.check_true("ffmpeg 找得到", V.ffmpeg_available(), V.ffmpeg_bin())
    R.check("mov 认得出是视频", V.is_video("a.mov"), True)
    R.check("MOV 大写也认", V.is_video("a.MOV"), True)
    R.check("jpg 不是视频", V.is_video("a.jpg"), False)
    R.check("mxf 是视频", V.is_video("a.mxf"), True)
    R.check("r3d 不算视频（已放弃支持）", V.is_video("a.r3d"), False)

    tmp = Path(tempfile.mkdtemp(prefix="mm51_"))
    try:
        # ── 真素材部分 ──
        real_dir = tmp / "real"
        real_vids = make_real_videos(real_dir, limit=10)
        if not real_vids:
            R.skip("真视频抽帧", "找不到真素材目录")
        else:
            R.check_true(f"找到 {len(real_vids)} 个真视频", len(real_vids) > 0)

            v0 = str(real_dir / real_vids[0])
            dur = V.probe_duration(v0)
            R.check_true(f"时长探测成功: {dur}", dur is not None and dur > 0)
            R.check_true("抽帧点落在视频内", 0 <= V.pick_seek_time(dur) <= dur)
            R.check("候选点多个", len(V.seek_candidates(dur)) > 1, True)
            R.check("候选点递增",
                    V.seek_candidates(dur) == sorted(V.seek_candidates(dur)), True)

            out = str(tmp / "f.jpg")
            ok, reason = V.extract_frame(v0, out, size=800)
            R.check(f"抽帧成功 ({reason})", ok, True)
            R.check_true("输出文件存在", os.path.isfile(out))
            R.check("不是黑帧", V.is_dark_frame(out), False)

            R.section("2. 批量抽帧（10 个真视频）")
            t0 = time.time()
            ok_n = 0
            for name in real_vids[:10]:
                p = str(real_dir / name)
                ok, why = V.extract_frame(p, str(tmp / "x.jpg"), size=800)
                if ok:
                    ok_n += 1
                else:
                    print(f"    失败: {name} → {why}")
            elapsed = time.time() - t0
            R.check("10 个都抽成功", ok_n, 10)
            print(f"    耗时 {elapsed:.1f}s，平均 {elapsed/max(ok_n,1):.2f}s/个")

        # ── thumbs 层 ──
        R.section("3. thumbs 层：视频走抽帧路径")
        root = tmp / "corpus"
        root.mkdir(parents=True, exist_ok=True)
        db = tmp / "t.db"
        cache = tmp / "cache"

        corpus_vids = make_real_videos(root, limit=5)
        if not corpus_vids:
            R.skip("thumbs 层的视频路径", "找不到真素材目录")
        else:
            make_broken_video(root, "fake.mp4")

            con = m.connect(str(db))
            r = m.scan(str(root), con)
            R.check("扫到 6 个文件", r["added"], 6)

            t0 = time.time()
            stats = T.ensure_thumbs(con, str(root), cache)
            elapsed = time.time() - t0
            print(f"    缩略图统计: {stats}  耗时 {elapsed:.1f}s")
            R.check("生成了 5 个（假视频失败）", stats["generated"], 5)
            R.check("失败了 1 个（假视频）", stats["failed"], 1)

            rows = con.execute(
                "SELECT a.path, t.thumb_path, t.width, t.height, t.bytes "
                "FROM assets a JOIN thumbs t ON t.asset_id = a.asset_id"
            ).fetchall()
            R.check("thumbs 表里有 5 行", len(rows), 5)
            R.check_true("每行都有宽高",
                         all(x["width"] > 0 and x["height"] > 0 for x in rows),
                         str([(x["path"], x["width"], x["height"]) for x in rows]))
            R.check_true("缩略图文件都在磁盘上",
                         all((cache / x["thumb_path"]).is_file() for x in rows))
            R.check_true("最长边 ≤ 400",
                         all(max(x["width"], x["height"]) <= 400 for x in rows),
                         str([(x["width"], x["height"]) for x in rows]))

            R.section("4. 复用逻辑：再跑一次不该重新抽")
            stats2 = T.ensure_thumbs(con, str(root), cache)
            R.check("全部复用", stats2["reused"], 5)
            R.check("没有重新生成", stats2["generated"], 0)

            R.section("5. 假视频失败不影响其他文件")
            errs: list[tuple] = []
            T.ensure_thumbs(con, str(root), cache,
                            on_error=lambda p, s, why: errs.append((p, why)))
            R.check_true("记了 1 条错误", len(errs) == 1, str(errs))
            if errs:
                R.check_true("错误原因是 ffmpeg 报错", "ffmpeg" in errs[0][1],
                             str(errs))
            con.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    return R.finish()


if __name__ == "__main__":
    sys.exit(main())
