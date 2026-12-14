#!/usr/bin/env python3
"""阶段10：抽帧**档位**的测试。

跑法：
    python3 -I tests/test_frame_tier.py

测什么：
  A. 档位参数：standard / fine 两档的帧数不同，fine 更多
  B. 档位写进路径：换档位 → 路径不同 → 缓存不串味
  C. 档位写进库：frame_sets.tier 存的就是当前档位
  D. 换档位 → 重新抽（不复用旧档位的帧集）
  E. 旧档位的 zip 变成孤儿 → 被清理
  F. library.json 里的档位：读 / 写 / 非法值兜底
  G. update_library 不动别的字段（项目名不会被冲掉）

⚠️ 为什么单独一个文件：
   档位是「用户可见的开关」，一旦写错了后果很隐蔽
   （比如两个档位的帧集互相复用，帧数对不上）。
   所以这些断言必须单独盯死。
"""
from __future__ import annotations

import json
import shutil
import subprocess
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

R = Report("阶段10 抽帧档位")

FFMPEG = shutil.which("ffmpeg")


def make_video(path: Path, seconds: int = 30, hue: int = 0) -> bool:
    """造一个测试视频。ffmpeg 没有就返回 False。

    ⚠️ hue 必须给不同值 —— 内容一样 → sha 一样 →
    被「按内容去重」合并成一个任务，帧数断言就测不出东西了。
    """
    if not FFMPEG:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    vf = "testsrc2=size=640x360:rate=25"
    if hue:
        vf += f",hue=h={hue}"
    subprocess.run(
        [FFMPEG, "-hide_banner", "-loglevel", "error",
         "-f", "lavfi", "-i", vf,
         "-t", str(seconds), "-c:v", "libx264", "-g", "25",
         "-pix_fmt", "yuv420p", "-y", str(path)],
        check=True, capture_output=True)
    return path.exists()


def frame_rows(db: Path) -> list[dict]:
    import sqlite3
    con = sqlite3.connect(str(db))
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute("SELECT * FROM frame_sets")]
    except sqlite3.Error:
        return []
    finally:
        con.close()


def main() -> int:
    if not FFMPEG:
        R.skip("整个套件", "没有 ffmpeg")
        return R.finish()

    tmp = Path(tempfile.mkdtemp(prefix="mmtier_"))
    try:
        import mini_media_db as mmdb
        import frames as F
        import library as L
        import videoframe as V
        import vision as VIS

        # ── A. 档位参数 ──
        R.section("A. 三档的帧数不一样")
        # 用 5 分钟的视频 —— 这个长度下三档的差别最明显
        dur = 300.0
        n_std = V.frame_count(dur, "standard")
        n_fine = V.frame_count(dur, "fine")
        n_dense = V.frame_count(dur, "dense")
        print(f"     5 分钟视频：standard={n_std} 帧，fine={n_fine} 帧，dense={n_dense} 帧")
        R.check_true("fine 比 standard 帧多", n_fine > n_std,
                     f"std={n_std} fine={n_fine}")
        R.check_true("standard 帧数在合理范围", 6 <= n_std <= 16, str(n_std))
        R.check_true("fine 帧数在合理范围", 12 <= n_fine <= 32, str(n_fine))
        # ⚠️ dense 的帧数上限是 16，**不比 fine 多**（fine 上限 32）——
        #    dense 不是「最密」，它是「**短片也够密**」。
        R.check_true("dense 帧数在合理范围", 6 <= n_dense <= 16, str(n_dense))

        # ⚠️ 阶段17：密集档是为了**短片**（15 秒以下）也能抽到好几帧。
        #    标准档对短片只给 2 帧 → 「有人的帧占比」只能是 0/0.5/1，
        #    空镜阈值形同虚设（阶段15 文档 3.4）。
        R.section("A2. 密集档：短片也能抽到好几帧")
        for short in (1.0, 4.0, 10.6, 13.0):
            n_s = V.frame_count(short, "standard")
            n_d = V.frame_count(short, "dense")
            print(f"     {short:>5.1f}s：standard={n_s} 帧，dense={n_d} 帧")
            R.check_true(f"{short}s：dense 至少 6 帧", n_d >= 6, str(n_d))
            R.check_true(f"{short}s：dense 比 standard 多", n_d > n_s,
                         f"std={n_s} dense={n_d}")
        # 6 帧里 1 帧有人 = 16.7% < 20% → 阈值才判得成空镜
        R.check_true("dense 最短的 6 帧里 1 帧有人 < 空镜阈值",
                     (1 / 6) < VIS.EMPTY_RATIO_THRESHOLD,
                     f"1/6={1/6:.3f} 阈值={VIS.EMPTY_RATIO_THRESHOLD}")

        # 每一档的帧数都要够用（不是「越多越好」）
        for tier in ("standard", "fine", "dense"):
            pts = V.plan_frames(dur, tier)
            R.check_true(f"{tier}: 帧数跟 frame_count 一致",
                         len(pts) == V.frame_count(dur, tier),
                         f"{len(pts)} vs {V.frame_count(dur, tier)}")
            R.check_true(f"{tier}: 时间点严格递增",
                         all(pts[i] < pts[i + 1] for i in range(len(pts) - 1)),
                         str(pts[:5]))
            R.check_true(f"{tier}: 时间点都在时长内",
                         all(0 <= t <= dur for t in pts), str(pts[:3]))

        # ── F/G. library.json 的档位 ──
        R.section("B. library.json 里的档位")
        data_dir = tmp / "库"
        data_dir.mkdir()
        root = tmp / "素材"
        root.mkdir()
        # 先造一个正常的库（write_library 会写 name / root / created）
        L.write_library(data_dir, root, name="我的项目")
        R.check("默认档位是 standard",
                L.read_frame_tier(data_dir), "standard")
        R.check("写进去能读出来",
                L.write_frame_tier(data_dir, "fine"), "fine")
        R.check("读回来是 fine", L.read_frame_tier(data_dir), "fine")
        R.check("非法值兜底成 standard",
                L.write_frame_tier(data_dir, "off"), "standard")
        R.check("再读还是 standard", L.read_frame_tier(data_dir), "standard")
        # 写档位不能把项目名冲掉（write_library 会重建整个文件）
        L.write_frame_tier(data_dir, "fine")
        lib = L.read_library(data_dir) or {}
        R.check("改档位后项目名还在", lib.get("name"), "我的项目")
        R.check_true("改档位后 created 时间戳还在", bool(lib.get("created")), "")
        R.check_true("改档位后 root 还在", bool(lib.get("root")), "")

        # ── B/C/D/E. 帧集层面的档位 ──
        R.section("C. 档位写进路径和库")
        # 造 3 个 30 秒视频（两档的帧数在这个长度上已经差得开）
        for i in range(3):
            make_video(root / f"视频_{i:02d}.mp4", 30, hue=i * 71)
        db = data_dir / "mini_media.db"
        con = mmdb.connect(str(db))
        mmdb.scan(str(root), con, progress=lambda d, t: None)

        stats_std = F.ensure_frame_sets(con, str(root), data_dir, tier="standard")
        R.check("standard 档生成 3 个帧集", stats_std.get("generated"), 3)
        rows_std = frame_rows(db)
        R.check("表里 3 行", len(rows_std), 3)
        R.check_true("每行的 tier 都是 standard",
                     all(r["tier"] == "standard" for r in rows_std),
                     str([r["tier"] for r in rows_std]))
        R.check_true("路径里带 std 标记",
                     all(".std.zip" in r["zip_path"] for r in rows_std),
                     str([r["zip_path"] for r in rows_std]))
        n_std_real = rows_std[0]["frame_count"]

        # 换档位 → 必须重新抽，不能复用
        R.section("D. 换档位会重新抽")
        stats_fine = F.ensure_frame_sets(con, str(root), data_dir, tier="fine")
        R.check("fine 档重新生成了 3 个", stats_fine.get("generated"), 3)
        R.check("没有复用旧档位的", stats_fine.get("reused"), 0)
        rows_fine = frame_rows(db)
        R.check_true("表里还是 3 行（按 asset_id 覆盖）", len(rows_fine) == 3,
                     str(len(rows_fine)))
        R.check_true("每行的 tier 变成 fine",
                     all(r["tier"] == "fine" for r in rows_fine),
                     str([r["tier"] for r in rows_fine]))
        R.check_true("路径里带 fine 标记",
                     all(".fine.zip" in r["zip_path"] for r in rows_fine),
                     str([r["zip_path"] for r in rows_fine]))
        n_fine_real = rows_fine[0]["frame_count"]
        R.check_true("fine 实际抽出来的帧比 standard 多",
                     n_fine_real > n_std_real,
                     f"std={n_std_real} fine={n_fine_real}")

        # 同一档位再跑 → 复用
        stats_again = F.ensure_frame_sets(con, str(root), data_dir, tier="fine")
        R.check("同档位再跑全部复用", stats_again.get("reused"), 3)
        R.check("同档位再跑不重新生成", stats_again.get("generated"), 0)

        # ── E. 孤儿清理 ──
        R.section("E. 旧档位的 zip 被清理")
        std_zips = list((data_dir / "frames").rglob("*.std.zip"))
        R.check_true("standard 的 zip 还在（还没清理）", len(std_zips) == 3,
                     str([p.name for p in std_zips]))
        n_pruned = F.prune_orphan_zips(con, data_dir)
        R.check("清掉了 3 个孤儿", n_pruned, 3)
        R.check_true("standard 的 zip 没了",
                     not list((data_dir / "frames").rglob("*.std.zip")), "")
        R.check_true("fine 的 zip 还在",
                     len(list((data_dir / "frames").rglob("*.fine.zip"))) == 3, "")
        R.check_true("表里指向的 zip 都存在",
                     all((data_dir / r["zip_path"]).is_file() for r in frame_rows(db)),
                     "")

        # ── 帧集 zip 的 meta 里也记着档位 ──
        R.section("F. meta.json 里记着档位")
        import zipfile
        r0 = frame_rows(db)[0]
        with zipfile.ZipFile(data_dir / r0["zip_path"]) as z:
            meta = json.loads(z.read("meta.json").decode())
        R.check("meta 里的 tier 是 fine", meta.get("tier"), "fine")
        R.check("meta 里的帧数跟表里一致",
                meta.get("frame_count"), r0["frame_count"])
        R.check_true("meta 里的时间点个数对得上",
                     len(meta.get("frames", [])) == r0["frame_count"],
                     str(len(meta.get("frames", []))))

        con.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    return R.finish()


if __name__ == "__main__":
    sys.exit(main())
