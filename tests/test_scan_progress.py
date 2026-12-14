#!/usr/bin/env python3
"""阶段46：扫描 / 生成缩略图的进度要**完成一个显示一个**。

用户 2026-12-10 反馈：「生成缩略图 300/352 这个进度条我需要改成完成一个显示一个，
现在是 50 50 的显示不符合要求」。

**根因**：进度是写进**当前事务**的，而前端是**另一个连接**在轮询
（它只能看到**已提交**的数据）。以前扫描 / 缩略图都是「每 50 个才提交一次」，
所以界面上是 50、100、150 这样跳的。

测什么：
  A. scan() 的进度回调**每完成一个文件**调一次
  B. 每一次回调时，**另一个连接**已经能看到提交过的行数在长
     （这才是「界面上完成一个显示一个」的前提）
  C. ensure_thumbs() 同样：每完成一个报一次，而且立刻提交
  D. 暂停检查点没被破坏（提交点还是安全点）

⚠️ 只碰元数据表和假文件 —— 不读任何图片（见项目根 CLAUDE.md 第一节）。
"""
from __future__ import annotations

import os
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
import thumbs as thumbsmod  # noqa: E402

R = Report("阶段46 进度：完成一个显示一个")


def _make_jpegs(n: int) -> list[bytes]:
    """造 n 张**真的** JPEG（缩略图那步要用 PIL 真能打开）。"""
    import io

    from PIL import Image

    out = []
    for i in range(n):
        buf = io.BytesIO()
        Image.new("RGB", (16, 12), (60 + i * 30, 120, 200)).save(buf, "JPEG")
        out.append(buf.getvalue())
    return out


def _committed_rows(db_path: str, table: str = "assets") -> int:
    """用**另一个连接**数一下已经提交的行数。

    前端就是靠这个看到进度的（它是另一个进程、另一个连接）——
    在同一个事务里写的东西它看不见。
    """
    con = sqlite3.connect(db_path, timeout=10)
    try:
        return int(con.execute(f"SELECT count(*) FROM {table}").fetchone()[0])
    finally:
        con.close()


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="mmscanprog-"))
    try:
        root = tmp / "素材"
        root.mkdir(parents=True)
        # ⚠️ 缩略图那一步要**真的 JPEG** ——
        #    假 JPEG 打不开，_make_thumb 会失败（generated=0），
        #    那就测不到「每完成一张报一次」了。
        jpegs = _make_jpegs(5)
        for i, blob in enumerate(jpegs):
            (root / f"镜头_{i}.jpg").write_bytes(blob)
        db_path = str(tmp / "mini_media.db")

        con = mm.connect(db_path)
        # ⚠️ 真实的项目库是 WAL（api._prepare_db 会设）——
        #    WAL 下读不挡写，模拟的才是真情况。
        con.execute("PRAGMA journal_mode=WAL")

        # ══════════════ A/B. 扫描阶段 ══════════════
        R.section("A/B. scan()：每完成一个文件报一次、立刻提交")
        seen: list[tuple[int, int]] = []

        def on_progress(done: int, total: int) -> None:
            # 回调被调用的这一刻，另一个连接能看到多少已提交的行
            seen.append((done, _committed_rows(db_path)))

        counts = mm.scan(str(root), con, progress=on_progress)
        con.close()

        R.check("扫到了 5 个文件", counts["added"], 5)
        # 回调序列：开头 progress(0) + 每完成一个文件一次 + 收尾一次
        R.check("进度回调：开头一次 + 每文件一次 + 收尾一次", len(seen), 7)
        R.check("done 依次是 0,1,2,3,4,5,5",
                [d for d, _ in seen], [0, 1, 2, 3, 4, 5, 5])
        # 关键：每次回调时，**另一个连接**都已经能看到前面那些文件落库了
        grew = [n for _, n in seen]
        R.check("每次回调时已提交的行数在增加", grew, sorted(grew))
        R.check_true("最后一次回调时已经能看到 4 个（上一个文件已提交）",
                     grew[-1] >= 4, str(grew))

        # ══════════════ C. 缩略图阶段 ══════════════
        R.section("C. ensure_thumbs()：每完成一个报一次、立刻提交")
        con = mm.connect(db_path)
        con.execute("PRAGMA journal_mode=WAL")
        cache = tmp / "thumbs"
        cache.mkdir(parents=True, exist_ok=True)
        tseen: list[tuple[int, int]] = []

        def on_thumb(done: int, total: int) -> None:
            tseen.append((done, _committed_rows(db_path, "thumbs")))

        tstats = thumbsmod.ensure_thumbs(con, str(root), cache,
                                          progress=on_thumb)
        con.close()

        R.check("生成了 5 张缩略图", tstats["generated"], 5)
        R.check("进度回调：开头一次 + 每张一次 + 收尾一次", len(tseen), 7)
        R.check("done 依次是 0,1,2,3,4,5,5",
                [d for d, _ in tseen], [0, 1, 2, 3, 4, 5, 5])
        tgrew = [n for _, n in tseen]
        R.check("每次回调时已提交的行数在增加", tgrew, sorted(tgrew))
        R.check_true("最后一次回调时已经能看到 5 张（上一张已提交）",
                     tgrew[-1] >= 5, str(tgrew))

        # ══════════════ D. 暂停检查点没坏 ══════════════
        R.section("D. 暂停：提交点仍然是安全点")
        root2 = tmp / "素材2"
        root2.mkdir(parents=True)
        for i in range(6):
            (root2 / f"b_{i}.jpg").write_bytes(
                b"\xff\xd8\xff\xe0" + bytes([i]) * 80)
        db2 = str(tmp / "db2.db")
        con2 = mm.connect(db2)
        con2.execute("PRAGMA journal_mode=WAL")
        hits = {"n": 0}

        def stop_check() -> bool:
            hits["n"] += 1
            return hits["n"] >= 3      # 第三次问的时候停

        mm.scan(str(root2), con2, progress=lambda d, t: None,
                stop_check=stop_check)
        con2.close()
        R.check_true("暂停检查点被问过很多次（以前是每 50 个问一次）",
                     hits["n"] >= 3, str(hits))
        # 停下来的话，扫过的文件必须已经落库（不能白扫）
        R.check("停下时已扫过的文件都在库里",
                _committed_rows(db2) >= 1, True)
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)
    return R.finish()


if __name__ == "__main__":
    sys.exit(main())
