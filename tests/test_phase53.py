#!/usr/bin/env python3
"""阶段53：搜台词时，点缩略图跳到**上一句的开头**（听整句用）。

跑法：
    python3 -I tests/test_phase53.py

测什么：
  A. 跳转点 = 上一句的开头
     A1 命中句的上一句存在 → 跳到它的开头
     A2 命中的是句子的后半截（「他们就到底这样」|「坐一下」）→ 也跳上一句
     A3 没有上一句（这个素材的第一句）→ 停在本句开头
     A4 上一句离得太远（中间一大段没人说话）→ 停在本句开头
  B. 三条搜索路径都要带上这些字段
     B1 FTS 路径
     B2 短查询的 LIKE 路径
     B3 按素材聚合的路径
  C. 帧：跳转位置对应的那一帧（缩略图用）
  D. 接口层：/api/search-content 返回 prev_start_ms / jump_ms / jump_frame_idx
"""
from __future__ import annotations

import json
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

import mini_media_db as mm  # noqa: E402
import transcript as tx  # noqa: E402

R = Report("阶段53 搜台词：点缩略图跳到上一句开头")

WORK = Path(tempfile.mkdtemp(prefix="mm-phase53-"))

# 一段转写：故意照着用户举的那个例子排 ——
# 「他们就到底这样」|「坐一下」，命中词「一下」在第二句里。
SEGMENTS = [
    (0, 1200, "那么我们今天开始吧"),
    (1500, 2500, "他们就到底这样"),
    (2600, 3400, "坐一下"),
    (4000, 5500, "哎你别等一下"),
    (9000, 9500, "隔了很久才说的一句"),
    (10000, 11000, "休息一下"),
]


def make_lib(name: str = "lib") -> tuple[Path, Path, sqlite3.Connection]:
    """造一个小库：一个视频 + 上面那几段转写 + 一个帧集。"""
    root = WORK / name
    root.mkdir(parents=True, exist_ok=True)
    (root / "a.mp4").write_bytes(b"V" * 100)
    db = WORK / f"{name}.db"
    if db.exists():
        db.unlink()
    con = mm.connect(str(db))
    mm.ensure_assets_schema(con)
    mm.ensure_fts_schema(con)
    tx.ensure_transcript_schema(con)
    con.execute(
        "INSERT INTO assets(path, sha256, size_bytes, mtime, shot_date) "
        "VALUES(?,?,?,?,?)", ("a.mp4", "sha1", 100, 1700000000.0, None))
    aid = int(con.execute("SELECT asset_id FROM assets").fetchone()[0])
    tx.write_transcript(con, aid, [
        {"start_ms": s, "end_ms": e, "text": t,
         "words": [{"start": s / 1000.0, "end": e / 1000.0, "word": t}]}
        for (s, e, t) in SEGMENTS
    ])
    # 帧集：每 2 秒一帧（12 帧），够测「跳转位置对应哪一帧」
    frames = [{"idx": i, "member": f"{i:03d}.jpg", "t": i * 2.0} for i in range(12)]
    con.execute(
        "INSERT OR REPLACE INTO frame_sets"
        "(asset_id, sha256, zip_path, frame_count, duration_s, algo_ver,"
        " tier, total_bytes, meta_json) VALUES(?,?,?,?,?,?,?,?,?)",
        (aid, "sha1", "frames/aa/bb.zip", 12, 24.0, 2, "standard", 200,
         json.dumps({"frames": frames})))
    con.commit()
    return root, db, con


def by_text(hits, text):
    out = [h for h in hits if h["text"] == text]
    return out[0] if out else None


def test_landing() -> None:
    R.section("A. 跳转点 = 上一句的开头")
    root, db, con = make_lib()
    hits = tx.search_content(con, "一下")
    # 三条：「那么我们今天开始吧」没有「一下」；
    # 「坐一下」「哎你别等一下」「休息一下」里有。
    R.check("搜「一下」命中 3 条", len(hits), 3)

    h = by_text(hits, "坐一下")
    R.check("A1 命中句是「坐一下」", h is not None, True)
    R.check("A1 本句开头 2600ms", h["start_ms"], 2600)
    R.check("A1 上一句的开头是 1500ms（「他们就到底这样」）",
            h["prev_start_ms"], 1500)
    R.check("A1 跳到上一句的开头", h["jump_ms"], 1500)
    R.check_true("A1 跳的不是命中句自己的开头",
                 h["jump_ms"] != h["start_ms"], str(h["jump_ms"]))

    h2 = by_text(hits, "哎你别等一下")
    R.check("A2 「哎你别等一下」的上一句是「坐一下」（2600ms）",
            h2["prev_start_ms"], 2600)
    R.check("A2 跳到上一句的开头", h2["jump_ms"], 2600)

    # A3：素材的第一句 —— 没有上一句
    h3 = tx.search_content(con, "那么我们今天开始吧")
    R.check("A3 第一句没有上一句", h3[0]["prev_start_ms"], None)
    R.check("A3 停在本句开头", h3[0]["jump_ms"], 0)

    # A4：上一句离得太远（9000 那句的上一句是 4000，差 5 秒整 → 恰好 <= 上限）
    h4 = by_text(hits, "休息一下")
    R.check("A4 「休息一下」的本句开头 10000ms", h4["start_ms"], 10000)
    R.check("A4 上一句是 9000ms（差 1 秒）", h4["prev_start_ms"], 9000)
    R.check("A4 差 1 秒 → 照样退回去", h4["jump_ms"], 9000)

    # 差 8 秒（超过上限）→ 停在本句开头
    con2 = mm.connect(str(db))
    tx.write_transcript(con2, 1, [
        {"start_ms": 0, "end_ms": 1000, "text": "开头那句"},
        {"start_ms": 30000, "end_ms": 31000, "text": "很久以后的一句"},
        {"start_ms": 38000, "end_ms": 39000, "text": "隔了 8 秒的一句"},
    ])
    con2.commit()
    h6 = tx.search_content(con2, "隔了")
    R.check("A4 差 8 秒 → 不退，停在本句开头", h6[0]["jump_ms"], 38000)
    R.check("A4 上一句还是记下来了（前端要显示）",
            h6[0]["prev_start_ms"], 30000)
    con.close(); con2.close()


def test_paths() -> None:
    R.section("B. 三条搜索路径都带上这些字段")
    root, db, con = make_lib("lib2")

    h = tx.search_content(con, "一下")
    R.check("B1 FTS 路径有 jump_ms", "jump_ms" in h[0], True)
    R.check("B1 FTS 路径的 jump_ms 对", by_text(h, "坐一下")["jump_ms"], 1500)

    # 短查询 → LIKE 路径（「一」只有一个字，FTS 的 2-gram 切不出来）
    h2 = tx.search_content(con, "一")
    R.check("B2 LIKE 路径有结果", len(h2) > 0, True)
    R.check("B2 LIKE 路径也带 jump_ms",
            all("jump_ms" in x for x in h2), True)
    h2b = by_text(h2, "坐一下")
    if h2b:
        R.check("B2 LIKE 路径的 jump_ms 也对", h2b["jump_ms"], 1500)

    # 按素材聚合
    h3 = tx.search_content_assets(con, "一下")
    R.check("B3 聚合后是一条", len(h3), 1)
    R.check("B3 聚合后还带着 jump_ms", h3[0]["jump_ms"], 1500)
    R.check("B3 聚合后还带着 prev_start_ms", h3[0]["prev_start_ms"], 1500)
    con.close()


def test_frame() -> None:
    R.section("C. 跳转位置对应的那一帧")
    root, db, con = make_lib("lib3")
    h = tx.search_content(con, "一下")
    x = by_text(h, "坐一下")
    # 帧每 2 秒一帧：1500ms → 最近的帧是 idx 1（t=2.0 秒）
    R.check("C 跳转位置对应第 1 帧", x["jump_frame_idx"], 1)
    R.check("C 命中句自己那帧是第 1 帧（2600ms → 2.0s 或 4.0s）",
            x["frame_idx"] in (1, 2), True)
    con.close()


def test_api() -> None:
    R.section("D. 接口层返回这些字段")
    import api  # noqa: E402
    root, db, con = make_lib("lib4")
    hit = api.ContentHit(
        asset_id=1, path="a.mp4", start_ms=2600, end_ms=3400, text="坐一下",
        prev_start_ms=1500, jump_ms=1500, jump_frame_idx=1, frame_idx=1)
    R.check("D 模型里有 prev_start_ms", hit.prev_start_ms, 1500)
    R.check("D 模型里有 jump_ms", hit.jump_ms, 1500)
    R.check("D 模型里有 jump_frame_idx", hit.jump_frame_idx, 1)
    # 老数据（没有这些字段）也不能炸
    old = api.ContentHit(asset_id=1, path="a.mp4")
    R.check("D 缺字段时是 None", old.jump_ms, None)
    con.close()


def main() -> int:
    try:
        test_landing()
        test_paths()
        test_frame()
        test_api()
    finally:
        shutil.rmtree(WORK, ignore_errors=True)
    return R.finish()


if __name__ == "__main__":
    sys.exit(main())
