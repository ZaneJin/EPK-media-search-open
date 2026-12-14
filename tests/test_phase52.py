#!/usr/bin/env python3
"""阶段52：把上一轮审计查出来的问题逐条钉住（纯标准库，不碰图像）。

跑法：
    python3 -I tests/test_phase52.py

测什么（每一条都是真出过事的地方）：

  A. 相机元数据边车文件（.xml）不算素材
     A1 扫描不进库
     A2 已经进过库的 .xml → 重新扫描时**从索引里删掉**，但**不进回收站**
        （文件还在磁盘上，只是我们不再索引它）
     A3 check_changes 不把它们算成「新增」或「删除」
        （老库里有它们的记录 —— 不然界面会弹「248 个文件被删了」的假警报）
     A4 library.material_files_in 跟扫描器一个规矩
  B. 拍摄日期
     B1 月/日允许一位数（`2025-4-19（演员丙示例场次）`）
     B2 目录名日期优先于文件名日期
     B3 目录和文件对不上时能**报出**不一致（facets.shot.conflicts）
     B4 旧规则（只认文件名）没被破坏
  C. 数据目录（library）
     C1 `._` 伴生文件不算「我们自己的目录里的杂音」→ 能重新选自己的 .素材库
     C2 people.json / people_refs/ 也算「我们自己的」
     C3 半成品（*.tmp）也算
     C4 缩略图计数跳过 `._*.jpg`（248 张真缩略图不该数成 496）
  D. 视频扩展名（.webm）
     D1 substr(path,-4) 对四个字母的扩展名不成立 → SQL 片段用 LIKE
     D2 四处调用（api / transcript / vision / vision_pipeline）用的是同一份
  E. 空镜判定的可靠性
     E1 有效帧 < 6 的素材 → health 里报出来
     E2 每一行带 low_confidence 标记
  F. write_library 保留已有的抽帧档位
"""
from __future__ import annotations

import shutil
import sqlite3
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

import library  # noqa: E402
import mini_media_db as mm  # noqa: E402
import transcript as tx  # noqa: E402
import videomatch as vm  # noqa: E402
import vision as vis  # noqa: E402

R = Report("阶段52 审计问题的修复")

WORK = Path(tempfile.mkdtemp(prefix="mm-phase52-"))


def fresh_db(name: str) -> sqlite3.Connection:
    db = WORK / f"{name}.db"
    if db.exists():
        db.unlink()
    con = mm.connect(str(db))
    mm.ensure_assets_schema(con)
    mm.ensure_fts_schema(con)
    return con


# ══════════════════════════════════════════════════════════════
# A. 相机元数据边车文件（.xml）不算素材
# ══════════════════════════════════════════════════════════════

def test_sidecars() -> None:
    R.section("A. .xml 边车文件不算素材")
    root = WORK / "sidecar"
    (root / "2025-4-19（演员丙示例场次）").mkdir(parents=True, exist_ok=True)
    (root / "2025-4-19（演员丙示例场次）" / "20250420_CAM_0272.MP4").write_bytes(b"V" * 100)
    (root / "2025-4-19（演员丙示例场次）" / "20250420_CAM_0272M01.XML").write_bytes(b"<x/>" * 10)
    (root / "2025-4-19（演员丙示例场次）" / "20250420_CAM_0273.MP4").write_bytes(b"W" * 100)
    (root / "2025-4-19（演员丙示例场次）" / "20250420_CAM_0273M01.XML").write_bytes(b"<x/>" * 10)

    con = fresh_db("sidecar")
    counts = mm.scan(str(root), con)
    paths = [r[0] for r in con.execute("SELECT path FROM assets ORDER BY path")]
    R.check("A1 只有 2 个视频进库（XML 不算）", len(paths), 2)
    R.check_true("A1 库里没有 .xml",
                 not any(p.lower().endswith(".xml") for p in paths))
    R.check("A1 跳过的边车文件被记了个数", counts.get("sidecars"), 2)
    R.check("A1 进度分母不含边车文件（2 个视频）",
            counts.get("added"), 2)

    # ---- A1b：进度条的分母和分子必须一致（边车文件两边都不算）----
    con3 = fresh_db("sidecar_progress")
    seen_progress: list[tuple[int, int]] = []
    mm.scan(str(root), con3, progress=lambda d, t: seen_progress.append((d, t)))
    R.check_true("A1b 进度从没超过分母",
                 all(d <= t for d, t in seen_progress), str(seen_progress))
    R.check("A1b 最后的进度是 2/2", seen_progress[-1], (2, 2))

    # ---- A2：以前进过库的 .xml → 重新扫描时从索引删掉，但**不进回收站** ----
    # 模拟「阶段52 之前扫过的库」：把 XML 手动塞进 assets 表。
    import trash  # noqa: E402
    trash.ensure_trash_schema(con)
    con.execute(
        "INSERT INTO assets(path, sha256, size_bytes, mtime, shot_date) "
        "VALUES(?,?,?,?,?)",
        (f"2025-4-19（演员丙示例场次）/20250420_CAM_0272M01.XML", "deadbeef", 50, 1.0, None))
    con.commit()
    mm.scan(str(root), con)
    left = [r[0] for r in con.execute("SELECT path FROM assets")]
    R.check("A2 .xml 从索引里删掉了", len(left), 2)
    R.check_true("A2 .xml 确实不在索引里",
                 not any(p.lower().endswith(".xml") for p in left))
    n = int(con.execute("SELECT count(*) FROM assets_trash").fetchone()[0])
    R.check("A2 .xml 没进回收站（文件还在磁盘上）", n, 0)

    # ---- A3：check_changes 不把它们算成新增/删除 ----
    # 老库里有 XML 的记录 → 老逻辑会报「removed」（假警报）。
    con2 = fresh_db("sidecar_changes")
    con2.execute(
        "INSERT INTO assets(path, sha256, size_bytes, mtime, shot_date) "
        "VALUES(?,?,?,?,?)",
        ("2025-4-19（演员丙示例场次）/20250420_CAM_0272M01.XML", "deadbeef", 50, 1.0, None))
    con2.commit()
    ch = mm.check_changes(str(root), con2)
    # 这个库里只有 XML 的记录（模拟阶段52 之前扫过的库）——
    # 两个 MP4 是「新增」，但 XML **不能**算成「删除」。
    R.check("A3 两个 MP4 算「新增」", ch["added"], 2)
    R.check("A3 不算「删除」（老库里的 XML 记录不算少文件）", ch["removed"], 0)
    R.check("A3 只数真素材", ch["total"], 2)

    # ---- A4：material_files_in 跟扫描器一个规矩 ----
    got = library.material_files_in(root)
    R.check_true("A4 material_files_in 不把 .xml 当素材",
                 not any(str(g).lower().endswith(".xml") for g in got))
    R.check_true("A4 material_files_in 认得出 .mp4",
                 any(str(g).lower().endswith(".mp4") for g in got))


# ══════════════════════════════════════════════════════════════
# B. 拍摄日期
# ══════════════════════════════════════════════════════════════

def test_shot_date() -> None:
    R.section("B. 拍摄日期：一位数月日 + 目录优先")
    # B1：一位数的月/日
    R.check("B1 目录名里的 2025-4-19",
            mm.shot_date_of("2025-4-19（演员丙示例场次）/xxx.mp4"), "2025-04-19")
    R.check("B1 两位数的月日照样认",
            mm.shot_date_of("2025-04-19（演员丙示例场次）/xxx.mp4"), "2025-04-19")
    R.check("B1 文件名里的紧凑写法不受影响",
            mm.shot_date_of("20230601_123456.jpg"), "2023-06-01")
    R.check("B1 没有日期 → None",
            mm.shot_date_of("DSC_0001.jpg"), None)

    # B2：目录优先
    R.check("B2 目录名日期优先于文件名日期（跨夜的戏）",
            mm.shot_date_of("2025-4-19（演员丙示例场次）/20250420_CAM_0272.MP4"), "2025-04-19")
    R.check("B2 文件名里没日期时用目录名的",
            mm.shot_date_of("2023.9.21示例围读/示例花絮/CAM0099.MP4"), "2023-09-21")
    R.check("B2 两边都没有 → None",
            mm.shot_date_of("示例花絮/CAM0099.MP4"), None)

    # B3：冲突能报出来
    R.check("B3 目录和文件对不上 → 报出文件那个日期",
            mm.shot_date_conflict_of("2025-4-19（演员丙示例场次）/20250420_CAM_0272.MP4"),
            "2025-04-20")
    R.check("B3 两边一样 → 不算冲突",
            mm.shot_date_conflict_of("2025-5-6/x/20250506_CAM_0679.MP4"), None)
    R.check("B3 只有一边有日期 → 不算冲突",
            mm.shot_date_conflict_of("2023.9.21示例围读/示例花絮/CAM0099.MP4"), None)

    # facets 里的计数
    con = fresh_db("shot")
    root = WORK / "shotproj"
    (root / "2025-4-19（演员丙示例场次）").mkdir(parents=True, exist_ok=True)
    (root / "2025-4-19（演员丙示例场次）" / "20250420_CAM_0272.MP4").write_bytes(b"V")
    (root / "2025-4-19（演员丙示例场次）" / "20250420_CAM_0273.MP4").write_bytes(b"V")
    mm.scan(str(root), con)
    fac = mm.facets(con)
    R.check("B3 facets 报出不一致的个数", fac["shot"]["conflicts"], 2)
    R.check("B3 有日期的素材数", fac["shot"]["dated"], 2)
    R.check("B3 认不出日期的素材数", fac["shot"]["undated"], 0)


# ══════════════════════════════════════════════════════════════
# C. 数据目录（library）
# ══════════════════════════════════════════════════════════════

def test_library_apple_double() -> None:
    R.section("C. 数据目录：._ 伴生文件 / people.json / people_refs")
    data = WORK / "libdata"
    (data / "thumbs" / "00").mkdir(parents=True, exist_ok=True)
    (data / "frames" / "00").mkdir(parents=True, exist_ok=True)
    (data / "people_refs" / "1").mkdir(parents=True, exist_ok=True)
    (data / "tmp").mkdir(parents=True, exist_ok=True)
    # 真文件
    (data / "thumbs" / "00" / "aa.jpg").write_bytes(b"J" * 10)
    (data / "thumbs" / "00" / "._aa.jpg").write_bytes(b"J" * 10)
    (data / "frames" / "00" / "bb.v2.std.zip").write_bytes(b"Z" * 10)
    (data / "frames" / "00" / "._bb.v2.std.zip").write_bytes(b"Z" * 10)
    (data / "frames" / "cc.v2.std.zip.tmp").write_bytes(b"Z" * 10)   # 半成品
    (data / "people_refs" / "1" / "1.png").write_bytes(b"P" * 10)
    (data / "people_refs" / "1" / "._1.png").write_bytes(b"P" * 10)
    (data / "people.json").write_text("{}", encoding="utf-8")
    (data / "jobs.db").write_bytes(b"")
    (data / "mini_media.db").write_bytes(b"")
    (data / "library.json").write_text("{}", encoding="utf-8")

    R.check("C1 thumbs 是我们自己的目录", library._is_own_data_dir(data / "thumbs"), True)
    R.check("C1 frames 是我们自己的目录", library._is_own_data_dir(data / "frames"), True)
    R.check("C2 people_refs 是我们自己的目录",
            library._is_own_data_dir(data / "people_refs"), True)
    R.check("C3 tmp 是我们自己的目录", library._is_own_data_dir(data / "tmp"), True)

    # 用户自己的同名目录（装的是 .mp4）不能被认成数据目录
    user = WORK / "userframes"
    (user).mkdir(parents=True, exist_ok=True)
    (user / "movie.mp4").write_bytes(b"V")
    R.check("C1 用户自己的 frames/（装 .mp4）不算数据目录",
            library._is_own_data_dir(user), False)

    # 缩略图计数：2 个 jpg（1 个是伴生文件）→ 只算 1 个
    usage = library.usage(data)
    R.check("C4 缩略图计数跳过 ._*.jpg", usage["thumb_files"], 1)
    # 帧集：真 zip 1 个（伴生文件不算，半成品 .tmp 本来就不匹配 *.zip）
    R.check("C4 帧集计数跳过 ._*.zip", usage["frame_files"], 1)

    # material_files_in：数据目录里没有「素材」
    R.check("C2 数据目录里没有素材（people.json / jobs.db 都不算）",
            library.material_files_in(data), [])


# ══════════════════════════════════════════════════════════════
# D. 视频扩展名（.webm）
# ══════════════════════════════════════════════════════════════

def test_webm() -> None:
    R.section("D. .webm 也算视频")
    # 老写法为什么不行
    con = fresh_db("webm")
    con.execute("INSERT INTO assets(path, sha256, size_bytes, mtime, shot_date) "
                "VALUES(?,?,?,?,?)", ("a/b/clip.webm", "s", 1, 1.0, None))
    con.execute("INSERT INTO assets(path, sha256, size_bytes, mtime, shot_date) "
                "VALUES(?,?,?,?,?)", ("a/b/clip.mp4", "s", 1, 1.0, None))
    con.execute("INSERT INTO assets(path, sha256, size_bytes, mtime, shot_date) "
                "VALUES(?,?,?,?,?)", ("a/b/photo.jpg", "s", 1, 1.0, None))
    con.commit()

    old = int(con.execute(
        "SELECT count(*) FROM assets WHERE lower(substr(path, -4)) IN "
        "('.mov','.mp4','.mxf','.m4v','.avi','.mkv','.webm')").fetchone()[0])
    R.check("D1 老写法只认出 1 个（.webm 漏了）", old, 1)

    new = int(con.execute(
        "SELECT count(*) FROM assets WHERE " + vm.video_ext_sql("path")).fetchone()[0])
    R.check("D1 新写法认出 2 个视频", new, 2)

    # 大写扩展名也要认
    con.execute("INSERT INTO assets(path, sha256, size_bytes, mtime, shot_date) "
                "VALUES(?,?,?,?,?)", ("a/b/CLIP.WEBM", "s", 1, 1.0, None))
    con.commit()
    new2 = int(con.execute(
        "SELECT count(*) FROM assets WHERE " + vm.video_ext_sql("path")).fetchone()[0])
    R.check("D1 大写的 .WEBM 也认", new2, 3)

    # 四处调用用的是同一份
    import io
    import tokenize

    def code_only(path: Path) -> str:
        """只留**代码**，注释去掉。

        ⚠️ 注释里会提到那个坏写法（解释它为什么坏），
           所以检查「文件里还有没有那个写法」必须先把注释剥掉。
        """
        out: list[str] = []
        with path.open("rb") as fh:
            for tok in tokenize.tokenize(fh.readline):
                if tok.type == tokenize.COMMENT:
                    continue
                out.append(tok.string)
        return " ".join(out)

    import vision_pipeline as vpipe  # noqa: E402
    srcs = {
        "vision.py": code_only(STAGE0_DIR / "vision.py"),
        "transcript.py": code_only(STAGE0_DIR / "transcript.py"),
        "vision_pipeline.py": code_only(STAGE0_DIR / "vision_pipeline.py"),
        "api.py": code_only(STAGE0_DIR / "api.py"),
    }
    for name, text in srcs.items():
        R.check_true(f"D2 {name} 不再自己写 substr(path, -4)",
                     "substr(path, -4)" not in text and "substr(a.path, -4)" not in text)
    R.check_true("D2 四处都用了 videomatch",
                 all(("videomatch" in t or "vm.video_ext" in t) for t in srcs.values()))

    # 转写进度里的分母也要算 .webm
    tx.ensure_transcript_schema(con)
    prog = tx.project_progress(con)
    R.check("D1 转写进度的分母算上 .webm", prog["total"], 3)


# ══════════════════════════════════════════════════════════════
# E. 空镜判定的可靠性
# ══════════════════════════════════════════════════════════════

def test_empty_reliability() -> None:
    R.section("E. 帧太少 → 空镜判定不可靠")
    con = fresh_db("thin")
    vis.ensure_visual_schema(con)
    for i in range(3):
        con.execute(
            "INSERT INTO assets(path, sha256, size_bytes, mtime, shot_date) "
            "VALUES(?,?,?,?,?)", (f"v{i}.mp4", f"s{i}", 1, 1.0, None))
    ids = [r[0] for r in con.execute("SELECT asset_id FROM assets ORDER BY asset_id")]
    # 2 帧（稀疏档的短片）→ 判定不可靠
    vis.write_detection(con, ids[0], [
        {"idx": 0, "t": 0.0, "detections": []},
        {"idx": 1, "t": 1.0, "detections": []},
    ], sha256="s0")
    # 8 帧 → 判定可靠
    vis.write_detection(con, ids[1], [
        {"idx": i, "t": float(i), "detections": []} for i in range(8)
    ], sha256="s1")
    # 3 帧里 1 帧有人
    vis.write_detection(con, ids[2], [
        {"idx": 0, "t": 0.0, "detections": [{"label": "person", "conf": 0.9,
                                             "box": [0, 0, 1, 1]}]},
        {"idx": 1, "t": 1.0, "detections": []},
        {"idx": 2, "t": 2.0, "detections": []},
    ], sha256="s2")

    health = vis.visual_health(con)
    R.check("E1 报出判定不可靠的个数（2 帧 + 3 帧）", health["thin"], 2)
    R.check("E1 其中判成空镜的", health["thin_empty"], 1)
    R.check("E1 其中判成有人物的", health["thin_people"], 1)
    R.check("E1 最少要几帧才靠谱", health["min_frames"], 6)

    items = vis.list_visual_assets(con, mode="all", limit=10)
    by_id = {r["asset_id"]: r for r in items}
    R.check("E2 每一行都带有效帧数", by_id[ids[1]]["frames_total"], 8)
    R.check("E2 3 帧那个的占比是 1/3",
            round(by_id[ids[2]]["person_ratio"], 3), 0.333)

    # 阈值本身没变（2 帧里 1 帧有人 = 50% > 20% → 不算空镜）
    R.check("E2 2 帧的判成空镜（0 人）", by_id[ids[0]]["is_empty"], 1)
    R.check("E2 3 帧里 1 帧有人 → 不算空镜（33% > 20%）",
            by_id[ids[2]]["is_empty"], 0)


# ══════════════════════════════════════════════════════════════
# F. write_library 保留抽帧档位
# ══════════════════════════════════════════════════════════════

def test_write_library_keeps_tier() -> None:
    R.section("F. write_library 不能抹掉抽帧档位")
    data = WORK / "tierlib"
    root = WORK / "tierroot"
    root.mkdir(parents=True, exist_ok=True)
    library.write_library(data, root, name="测试项目")
    library.write_frame_tier(data, "dense")
    R.check("F 档位写进去了", library.read_frame_tier(data), "dense")

    # 再走一次 write_library（重新打开项目 / 迁移数据目录都会走到）
    library.write_library(data, root, name="测试项目")
    R.check("F write_library 之后档位还在", library.read_frame_tier(data), "dense")

    lib = library.read_library(data) or {}
    R.check("F library.json 里确实有 frame_tier", lib.get("frame_tier"), "dense")

    # 同步也不该抹
    library.sync_library(data, root)
    R.check("F sync_library 之后档位还在", library.read_frame_tier(data), "dense")


def main() -> int:
    try:
        test_sidecars()
        test_shot_date()
        test_library_apple_double()
        test_webm()
        test_empty_reliability()
        test_write_library_keeps_tier()
    finally:
        shutil.rmtree(WORK, ignore_errors=True)
    return R.finish()


if __name__ == "__main__":
    sys.exit(main())
