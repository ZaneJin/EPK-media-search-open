#!/usr/bin/env python3
"""阶段18：黑帧过滤的测试。

跑法：
    python3 -I tests/test_dark_frame.py

测什么：
  A. 判据：YHIGH < 阈值 判黑帧；YAVG 低但 YHIGH 高的**不算**黑帧
     （这就是「暗场景不能被误杀」那条）
  B. 判定：黑帧从「有人帧占比」的分母里剔掉
     （15 黑 + 1 人 → 判含人物，不是空镜）
  C. 兼容：老帧集没有 yhigh → 当作正常帧，不当黑帧
  D. 端到端：真视频 + 真 ffmpeg 抽帧 → yhigh 真的被记进 meta

⚠️ 为什么单独一个文件：
   黑帧过滤的 bug 是**静默**的 —— 判错不会报错，
   只会让空镜率悄悄变了。所以这些断言必须单独盯死。
"""
from __future__ import annotations

import json
import shutil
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

from _common import Report  # noqa: E402

R = Report("阶段18 黑帧过滤")

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")


def make_video(path: Path, seconds: int = 3, hue: int = 0, brightness: str = "") -> bool:
    """造一个测试视频。

    ⚠️ hue 必须给不同值 —— 内容一样 → sha 一样 →
    被「按内容去重」合并成一个任务。
    brightness: 传给 eq 滤镜的 brightness 值（-1 = 全黑，0 = 正常）
    """
    if not FFMPEG:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    vf = "testsrc2=size=640x360:rate=25"
    if hue:
        vf += f",hue=h={hue}"
    if brightness:
        vf += f",eq=brightness={brightness}"
    subprocess.run(
        [FFMPEG, "-hide_banner", "-loglevel", "error",
         "-f", "lavfi", "-i", vf,
         "-t", str(seconds), "-c:v", "libx264", "-g", "25",
         "-pix_fmt", "yuv420p", "-y", str(path)],
        check=True, capture_output=True)
    return path.exists()


def main() -> int:
    if not FFMPEG or not FFPROBE:
        R.skip("整个套件", "没有 ffmpeg")
        return R.finish()

    tmp = Path(tempfile.mkdtemp(prefix="mmdark_"))
    try:
        import videoframe as V
        import vision as vis
        import frames as F

        # ── A. 判据 ──
        R.section("A. 判据用 YHIGH 不是 YAVG")

        # 全黑视频
        black = tmp / "black.mp4"
        subprocess.run(
            [FFMPEG, "-hide_banner", "-loglevel", "error",
             "-f", "lavfi", "-i", "color=c=black:s=640x360:d=2",
             "-c:v", "libx264", "-pix_fmt", "yuv420p", "-y", str(black)],
            check=True, capture_output=True)
        # 极暗（但有内容）视频：亮度压到 -0.5
        # ⚠️ 不能压到 -0.95 —— 那样内容直接被压没了，
        #    造出来的就是**纯黑**（YHIGH 也是 0），测不出「暗场景」这回事。
        #    -0.5 实测 YAVG=17.1（老判据 <12 附近，会被误杀）但 YHIGH=76。
        dark = tmp / "dark.mp4"
        subprocess.run(
            [FFMPEG, "-hide_banner", "-loglevel", "error",
             "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=25",
             "-vf", "eq=brightness=-0.5", "-t", "2",
             "-c:v", "libx264", "-pix_fmt", "yuv420p", "-y", str(dark)],
            check=True, capture_output=True)
        # 正常视频
        normal = tmp / "normal.mp4"
        make_video(normal, 2, hue=30)

        def yhigh_of(v: Path) -> float | None:
            return V.frame_yhigh(v)

        # frame_yhigh 需要一张图，不是视频 —— 先抽一帧
        def shot(v: Path, name: str) -> Path:
            jpg = tmp / f"{name}.jpg"
            subprocess.run(
                [FFMPEG, "-hide_banner", "-loglevel", "error",
                 "-ss", "0.5", "-i", str(v), "-frames:v", "1",
                 "-q:v", "3", "-y", str(jpg)], check=True, capture_output=True)
            return jpg

        y_black = yhigh_of(shot(black, "b"))
        y_dark = yhigh_of(shot(dark, "d"))
        y_norm = yhigh_of(shot(normal, "n"))
        print(f"     YHIGH: 全黑={y_black} 极暗={y_dark} 正常={y_norm}")

        R.check_true("全黑帧测得到亮度", y_black is not None, str(y_black))
        R.check_true("全黑帧 YHIGH 很低",
                     (y_black if y_black is not None else 999)
                     < vis.DARK_FRAME_YHIGH, str(y_black))
        R.check_true("极暗帧也测得到亮度", y_dark is not None, str(y_dark))
        R.check_true("正常帧 YHIGH 明显高于阈值",
                     (y_norm or 0) > vis.DARK_FRAME_YHIGH, str(y_norm))

        # is_dark_frame 的行为
        R.check("全黑 → 判成黑帧",
                V.is_dark_frame(shot(black, "b2")), True)
        R.check("正常 → 不判黑帧",
                V.is_dark_frame(shot(normal, "n2")), False)

        # ⚠️ **最关键的一条**：极暗但有内容的帧，
        #    老判据（YAVG < 12）会误杀，新判据（YHIGH）不会。
        #    这就是「电影特辑那批烛光餐厅」的处境。
        yavg_dark = _yavg_of(shot(dark, "d2"))
        print(f"     极暗帧: YAVG={yavg_dark} YHIGH={y_dark}")
        R.check_true("极暗帧的 YAVG 确实低（老判据会误杀）",
                     (yavg_dark or 999) < 30.0, str(yavg_dark))
        R.check_true("极暗帧的 YHIGH 不低（新判据放过）",
                     (y_dark or 0) >= vis.DARK_FRAME_YHIGH, str(y_dark))
        R.check("极暗但有内容 → 新判据不判黑帧",
                V.is_dark_frame(shot(dark, "d3")), False)

        # ── B. 判定：黑帧剔出分母 ──
        R.section("B. 黑帧从「有人帧占比」的分母里剔掉")

        import sqlite3
        import mini_media_db as mdb
        con = mdb.connect(":memory:")
        vis.ensure_visual_schema(con)
        con.execute("INSERT INTO assets(path,sha256,size_bytes,mtime) "
                    "VALUES('v.mov','s1',100,1)")
        aid = con.execute("SELECT asset_id FROM assets").fetchone()[0]
        con.commit()

        def frames_of(n_person: int, n_dark: int, n_normal: int):
            """造 n 个「有人」帧、n 个「黑」帧、n 个「正常无人」帧。"""
            out = []
            idx = 0
            for _ in range(n_person):
                out.append({"idx": idx, "t": idx * 1.0,
                            "detections": [{"label": "person", "conf": 0.9,
                                            "box": [1, 2, 3, 4]}],
                            "yhigh": 100.0})
                idx += 1
            for _ in range(n_dark):
                out.append({"idx": idx, "t": idx * 1.0,
                            "detections": [], "yhigh": 0.0})
                idx += 1
            for _ in range(n_normal):
                out.append({"idx": idx, "t": idx * 1.0,
                            "detections": [], "yhigh": 80.0})
                idx += 1
            return out

        # 4 人 + 12 黑 → 全算的话 ratio = 4/16 = 25% → 含人物
        #                    剔黑帧的话 ratio = 4/4 = 100% → 含人物
        s1 = vis.write_detection(con, aid, frames_of(4, 12, 0))
        R.check("分母剔掉黑帧", s1["frames_total"], 4)
        R.check("原始帧数还在（没丢）", s1["frames_raw"], 16)
        R.check("黑帧数记下来了", s1["frames_dark"], 12)
        R.check("有人帧数", s1["frames_person"], 4)
        R.check("占比按有效帧算", s1["person_ratio"], 1.0)
        R.check("判定含人物", s1["is_empty"], 0)

        # 1 人 + 15 黑 → 全算的话 ratio = 1/16 = 6% → **空镜**（错的！）
        #                    剔黑帧的话 ratio = 1/1 = 100% → 含人物（对的）
        con.execute("UPDATE assets SET sha256='s2' WHERE asset_id=?", (aid,))
        s2 = vis.write_detection(con, aid, frames_of(1, 15, 0))
        R.check("1人+15黑：分母=1", s2["frames_total"], 1)
        R.check("1人+15黑：判含人物（不再误判空镜）", s2["is_empty"], 0)
        R.check("1人+15黑：占比 100%", s2["person_ratio"], 1.0)

        # 对照：真的空镜（8 正常无人帧）→ 判空镜
        con.execute("UPDATE assets SET sha256='s3' WHERE asset_id=?", (aid,))
        s3 = vis.write_detection(con, aid, frames_of(0, 0, 8))
        R.check("8 帧全无人 → 判空镜", s3["is_empty"], 1)
        R.check("8 帧全无人：占比 0", s3["person_ratio"], 0.0)
        R.check("8 帧全无人：分母=8", s3["frames_total"], 8)

        # ── C. 兼容：没有 yhigh 的老帧集 ──
        R.section("C. 老帧集没有 yhigh → 当作正常帧")
        con.execute("UPDATE assets SET sha256='s4' WHERE asset_id=?", (aid,))
        old_style = [{"idx": i, "t": float(i), "detections": []}
                     for i in range(4)]
        s4 = vis.write_detection(con, aid, old_style)
        R.check("没有 yhigh 的帧全算进分母", s4["frames_total"], 4)
        R.check("没有 yhigh 的帧不算黑帧", s4["frames_dark"], 0)
        R.check("没有 yhigh → 判空镜（跟老行为一致）", s4["is_empty"], 1)

        # ── D. 端到端：真视频抽帧 → meta 里有 yhigh ──
        R.section("D. 端到端：抽帧把 yhigh 写进 meta")
        vid = tmp / "素材" / "v1.mp4"
        make_video(vid, 4, hue=90)
        zip_path = tmp / "out.zip"
        ok, reason, meta = F.extract_frame_set(vid, "sha1", zip_path, tier="dense")
        R.check_true("抽帧成功", ok, reason)
        R.check_true("meta 里有帧", len(meta.get("frames") or []) > 0, str(len(meta.get("frames") or [])))
        ys = [fr.get("yhigh") for fr in (meta.get("frames") or [])]
        R.check_true("每帧都记了 yhigh", all(y is not None for y in ys), str(ys))
        R.check_true("yhigh 数值合理（0~255）",
                     all(0 <= y <= 255 for y in ys if y is not None), str(ys))
        print(f"     抽了 {len(ys)} 帧，yhigh={ys}")

        # meta 里的 yhigh 要能进到检测那一层
        with zipfile.ZipFile(zip_path) as z:
            m2 = json.loads(z.read("meta.json").decode())
        ys2 = [fr.get("yhigh") for fr in (m2.get("frames") or [])]
        R.check_true("yhigh 写进了 zip 里的 meta.json",
                     ys2 == ys, f"{ys2} vs {ys}")

        # ── E. 版本号 ──
        R.section("E. 版本号：判定逻辑变了 → 旧结果作废")
        R.check("检测算法版本升到 2", vis.ALGO_VER, 2)
        R.check("抽帧算法版本升到 2", F.FRAME_ALGO_VER, 2)

        con.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    return R.finish()


def _yavg_of(img: Path) -> float | None:
    """取一张图的 YAVG（老判据用的那个）。"""
    if not FFMPEG:
        return None
    # ⚠️ 必须用 file=-（走 stdout）——
    #    metadata 的打印级别是 INFO，不加它的话 -loglevel error
    #    会把输出全压掉（产品代码踩过这个坑）。
    p = subprocess.run(
        [FFMPEG, "-hide_banner", "-loglevel", "error", "-i", str(img),
         "-vf", "signalstats,metadata=print:file=-", "-f", "null", "-"],
        capture_output=True, text=True)
    for line in (p.stdout or "").splitlines():
        if "YAVG=" in line:
            try:
                return float(line.split("YAVG=", 1)[1].strip().split()[0])
            except (IndexError, ValueError):
                continue
    return None


if __name__ == "__main__":
    sys.exit(main())
