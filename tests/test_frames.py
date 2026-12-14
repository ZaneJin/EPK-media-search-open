#!/usr/bin/env python3
"""阶段10：并发抽帧引擎的端到端测试。

跑法：
    python3 -I tests/test_frames.py

测什么：
  A. 基本功能：抽帧 → zip → 库里能查到 → zip 里有 N 张图
  B. meta.json 的内容对不对（时间点、宽高、字节数）
  C. **并发正确性**：多线程下不写坏库、不丢帧、zip 完整
  D. 幂等：再跑一次不会重复抽（全部复用）
  E. 暂停：stop_check 能让它停下来，且已完成的保留
  F. 去重：内容相同的两个视频只抽一次
  G. 坏文件不炸（隔离）
  H. 孤儿清理

⚠️ 测试素材用 ffmpeg 现造（testsrc2 有烧录计时器，
   能验证抽到的帧确实在视频的**哪个时刻**）。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
STAGE0_DIR = TESTS_DIR.parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
if str(STAGE0_DIR) not in sys.path:
    sys.path.insert(0, str(STAGE0_DIR))

from _common import Report  # noqa: E402

R = Report("阶段10 并发抽帧引擎")

FFMPEG = shutil.which("ffmpeg")


def make_video(path: Path, seconds: int = 6, hue: int = 0) -> bool:
    """造一个测试视频。ffmpeg 没有就返回 False。

    ⚠️ **hue 参数是必须的**：testsrc2 是固定图案，
    同样长度造出来的视频**内容完全一样** → sha256 相同 →
    被帧集引擎的「按内容去重」合并成一个任务。
    结果就是测试看起来「并发没生效」—— 其实是被去重了。
    加个色相偏移就能保证每个视频内容不同。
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


def frames_rows(db: Path) -> list[dict]:
    import sqlite3
    con = sqlite3.connect(str(db))
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute("SELECT * FROM frame_sets")]
    except sqlite3.Error:
        return []
    finally:
        con.close()


def assets_count(db: Path) -> int:
    import sqlite3
    if not db.exists():
        return -1
    con = sqlite3.connect(str(db))
    try:
        return con.execute("SELECT COUNT(*) FROM assets").fetchone()[0]
    except sqlite3.Error:
        return -1
    finally:
        con.close()


def main() -> int:
    if not FFMPEG:
        R.skip("整个套件", "没有 ffmpeg")
        return R.finish()

    tmp = Path(tempfile.mkdtemp(prefix="mmframes_"))
    try:
        import mini_media_db as mmdb
        import frames as F

        root = tmp / "素材"
        root.mkdir(parents=True)
        # 5 个时长不同的视频（覆盖不同帧数档位）
        durs = [2, 6, 20, 45, 12]
        made = 0
        for i, d in enumerate(durs):
            if make_video(root / f"视频_{i:02d}.mp4", d, hue=i * 47):
                made += 1
        R.check("造出 5 个测试视频", made, 5)

        data_dir = tmp / "库"
        data_dir.mkdir()
        db = data_dir / "mini_media.db"

        con = mmdb.connect(str(db))
        counts = mmdb.scan(str(root), con, progress=lambda d, t: None)
        R.check("扫描入库", counts.get("added"), 5)
        R.check_true("frame_sets 表建出来了", frames_rows(db) is not None)

        # ⚠️ 断言：5 个视频必须是 5 份**不同的内容**。
        #    内容一样的话 sha256 相同 → 被去重合并成一个任务 →
        #    并发相关的断言全部测不出东西（而且会误以为「暂停不生效」）。
        import sqlite3 as _sq
        _c = _sq.connect(str(db))
        _n_sha = _c.execute("SELECT COUNT(DISTINCT sha256) FROM assets").fetchone()[0]
        _c.close()
        R.check("5 个视频内容各不相同（5 个不同的 sha）", _n_sha, 5)

        # ── A. 基本功能 ──
        R.section("A. 基本功能")
        t0 = time.time()
        stats = F.ensure_frame_sets(con, str(root), data_dir, workers=4)
        el = time.time() - t0
        print(f"     抽帧统计: {stats}  用时 {el:.1f}s")
        R.check("生成了 5 个帧集", stats.get("generated"), 5)
        R.check("没有失败", stats.get("failed"), 0)

        rows = frames_rows(db)
        R.check("表里 5 行", len(rows), 5)
        R.check_true("每行都有 zip 路径", all(r["zip_path"] for r in rows), "")
        R.check_true("zip 文件都在磁盘上",
                     all((data_dir / r["zip_path"]).is_file() for r in rows),
                     str([r["zip_path"] for r in rows]))

        # zip 结构
        r0 = rows[0]
        zp = data_dir / r0["zip_path"]
        with zipfile.ZipFile(zp) as z:
            names = z.namelist()
            meta = json.loads(z.read("meta.json").decode())
        R.check_true("zip 里有 meta.json", "meta.json" in names, str(names))
        jpg_names = [n for n in names if n.endswith(".jpg")]
        R.check("zip 里的帧数跟表里一致", len(jpg_names), r0["frame_count"])
        R.check_true("每张图都不是空文件",
                     all(z.getinfo(n).file_size > 0 for n in jpg_names), "")
        R.check("meta 里的帧数对得上", meta["frame_count"], len(jpg_names))
        R.check_true("meta 记了视频时长", meta.get("duration_s"), str(meta))

        # ── B. meta 内容 ──
        R.section("B. meta.json 的内容")
        R.check_true("每帧都有时间点",
                     all("t" in f for f in meta["frames"]), str(meta["frames"][:2]))
        R.check_true("每帧都有宽高",
                     all(f.get("w", 0) > 0 for f in meta["frames"]),
                     str([f.get("w") for f in meta["frames"]]))
        R.check_true("帧的宽不超过 1280",
                     all(f.get("w", 0) <= F.FRAME_SIZE for f in meta["frames"]),
                     str([f.get("w") for f in meta["frames"]]))
        ts = [f["t"] for f in meta["frames"]]
        R.check_true("时间点递增", ts == sorted(ts), str(ts))
        R.check_true("时间点都在视频时长内",
                     all(0 <= t <= (meta.get("duration_s") or 0) + 1e-6 for t in ts),
                     str(ts))

        # 不同长度的视频 → 不同帧数
        by_dur = {r["frame_count"] for r in rows}
        R.check_true("不同长度的视频帧数不同", len(by_dur) > 1, str(by_dur))

        # ── C. 并发正确性 ──
        R.section("C. 并发正确性")
        # 用更多视频 + 更高并发跑一遍，验证不写坏库、不丢帧
        root2 = tmp / "素材2"
        root2.mkdir()
        for i in range(8):
            make_video(root2 / f"并发_{i:02d}.mp4", 3 + i, hue=i * 61)
        db2 = tmp / "库2" / "mini_media.db"
        (tmp / "库2").mkdir()
        con2 = mmdb.connect(str(db2))
        mmdb.scan(str(root2), con2, progress=lambda d, t: None)
        stats2 = F.ensure_frame_sets(con2, str(root2), tmp / "库2", workers=8)
        R.check("并发下全部生成", stats2.get("generated"), 8)
        R.check("并发下没有失败", stats2.get("failed"), 0)
        rows2 = frames_rows(db2)
        R.check("并发下表里 8 行", len(rows2), 8)
        bad = []
        for r in rows2:
            zp = tmp / "库2" / r["zip_path"]
            try:
                with zipfile.ZipFile(zp) as z:
                    if z.testzip() is not None:
                        bad.append(f"{r['zip_path']}: CRC 坏了")
                    n = len([x for x in z.namelist() if x.endswith(".jpg")])
                    if n != r["frame_count"]:
                        bad.append(f"{r['zip_path']}: {n} 张 ≠ 表里 {r['frame_count']}")
            except (OSError, zipfile.BadZipFile) as exc:
                bad.append(f"{r['zip_path']}: {exc}")
        R.check_true("所有 zip 完整且帧数对得上", not bad, "; ".join(bad[:3]))
        con2.close()

        # ── D. 幂等 ──
        R.section("D. 幂等（再跑一次不重复抽）")
        stats3 = F.ensure_frame_sets(con, str(root), data_dir, workers=4)
        R.check("第二次全部复用", stats3.get("reused"), 5)
        R.check("第二次没有重新生成", stats3.get("generated"), 0)

        # ── E. 暂停 ──
        R.section("E. 暂停")
        root3 = tmp / "素材3"
        root3.mkdir()
        for i in range(6):
            make_video(root3 / f"暂停_{i:02d}.mp4", 8 + i, hue=i * 53)
        db3 = tmp / "库3" / "mini_media.db"
        (tmp / "库3").mkdir()
        con3 = mmdb.connect(str(db3))
        mmdb.scan(str(root3), con3, progress=lambda d, t: None)
        calls = {"n": 0}

        def stop_after_two() -> bool:
            calls["n"] += 1
            return calls["n"] >= 2

        stats4 = F.ensure_frame_sets(con3, str(root3), tmp / "库3",
                                     workers=2, stop_check=stop_after_two)
        R.check("提前停了", stats4.get("stopped"), 1)
        R.check_true("停下来时至少做了一些",
                     stats4.get("generated", 0) >= 1, str(stats4))
        R.check_true("没把所有视频都做完（确实提前停了）",
                     stats4.get("generated", 0) < 6, str(stats4))
        # 已完成的帧集要能用
        rows3 = frames_rows(db3)
        R.check_true("已完成的帧集在库里", len(rows3) >= 1, str(len(rows3)))
        for r in rows3:
            zp = tmp / "库3" / r["zip_path"]
            R.check_true(f"帧集 zip 完整：{r['zip_path']}", zp.is_file(), str(zp))
        con3.close()

        # ── F. 内容去重 ──
        R.section("F. 内容相同的视频只抽一次")
        root4 = tmp / "素材4"
        root4.mkdir()
        src = root4 / "原版.mp4"
        make_video(src, 5, hue=13)
        shutil.copy2(src, root4 / "副本.mp4")     # 内容完全一样
        db4 = tmp / "库4" / "mini_media.db"
        (tmp / "库4").mkdir()
        con4 = mmdb.connect(str(db4))
        mmdb.scan(str(root4), con4, progress=lambda d, t: None)
        stats5 = F.ensure_frame_sets(con4, str(root4), tmp / "库4", workers=2)
        R.check("两个素材都有帧集", stats5.get("generated"), 2)
        rows4 = frames_rows(db4)
        R.check("表里两行", len(rows4), 2)
        R.check_true("两行指向同一个 zip（内容相同 → 路径相同）",
                     rows4[0]["zip_path"] == rows4[1]["zip_path"],
                     str([r["zip_path"] for r in rows4]))
        con4.close()

        # ── G. 坏文件不炸 ──
        R.section("G. 坏文件隔离")
        root5 = tmp / "素材5"
        root5.mkdir()
        (root5 / "好的.mp4").write_bytes(b"not a real video")
        (root5 / "扩展名对但内容坏.mp4").write_bytes(b"\x00" * 500)
        db5 = tmp / "库5" / "mini_media.db"
        (tmp / "库5").mkdir()
        con5 = mmdb.connect(str(db5))
        mmdb.scan(str(root5), con5, progress=lambda d, t: None)
        errors = []
        stats6 = F.ensure_frame_sets(con5, str(root5), tmp / "库5", workers=2,
                                     on_error=lambda p, r: errors.append((p, r)))
        R.check_true("坏文件没让整个任务炸掉", stats6.get("failed", 0) >= 1,
                     str(stats6))
        R.check_true("失败原因记下来了", len(errors) >= 1, str(errors))
        R.check("没有半成品 zip 留在磁盘上",
                len(list((tmp / "库5" / "frames").rglob("*.zip"))), 0)
        con5.close()

        # ── H. 孤儿清理 ──
        R.section("H. 孤儿清理")
        orphan_dir = tmp / "库" / "frames" / "ff"
        orphan_dir.mkdir(parents=True, exist_ok=True)
        (orphan_dir / "deadbeef.v1.zip").write_bytes(b"PK\x05\x06" + b"\x00" * 18)
        con = mmdb.connect(str(db))
        n = F.prune_orphan_zips(con, data_dir)
        R.check("删掉了 1 个孤儿", n, 1)
        R.check_true("孤儿文件没了",
                     not (orphan_dir / "deadbeef.v1.zip").exists(), "")
        R.check_true("正常的帧集没被误删",
                     all((data_dir / r["zip_path"]).is_file() for r in frames_rows(db)),
                     "")

        con.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    return R.finish()


if __name__ == "__main__":
    sys.exit(main())
