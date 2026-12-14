#!/usr/bin/env python3
"""阶段5.1：多编码兼容性测试。

跑法：
    python3 -I tests/test_codecs.py

测试素材是 ffmpeg 自己造的（现造，不用预先准备），
覆盖 H.264 / HEVC / ProRes / 10-bit / VFR / 4K / MPEG-4 / 无音轨 / 120fps / 灰度。

这个测试回答的问题是：「用户手机里的视频，什么格式都能抽帧吗？」
"""
from __future__ import annotations

import shutil
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import Report, make_test_videos  # noqa: E402

import mini_media_db as m  # noqa: E402
import thumbs as T  # noqa: E402
import videoframe as V  # noqa: E402

R = Report("阶段5.1 多编码兼容性")


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="mmcodec_"))
    try:
        codecs = tmp / "codecs"
        R.section("准备：造多编码测试素材")
        made = make_test_videos(codecs)
        print(f"    造出 {len(made)} 个：{', '.join(made)}")
        if not made:
            R.skip("整个套件", "ffmpeg 不可用或造不出任何测试视频")
            return R.finish()

        # ── 1. 逐个编码抽帧 ──
        R.section("1. 逐个编码抽帧")
        results = {}
        for name in sorted(made):
            src = str(codecs / name)
            out = tmp / f"{name}.jpg"
            t0 = time.time()
            ok, reason = V.extract_frame(src, str(out), size=800)
            elapsed = time.time() - t0
            results[name] = (ok, reason, elapsed)
            if ok:
                from PIL import Image
                with Image.open(out) as im:
                    w, h = im.size
                    mode = im.mode
                print(f"  ✓ {name:14} {elapsed:.2f}s  {w}x{h} {mode}  "
                      f"{out.stat().st_size} 字节")
                R.check_true(f"    {name} 尺寸合理", max(w, h) == 800, f"{w}x{h}")
                R.check_true(f"    {name} 不是黑帧", not V.is_dark_frame(out), "")
                R.passes.append(f"抽帧 {name}")
            else:
                print(f"  ✗ {name:14} {elapsed:.2f}s  失败: {reason}")
                R.fails.append(f"抽帧 {name}: {reason}")

        R.check_true("全部编码都抽帧成功",
                     all(ok for ok, _, _ in results.values()),
                     str({k: v[1] for k, v in results.items() if not v[0]}))

        # ── 2. 4K 耗时 ──
        R.section("2. 4K 的耗时（性能上限）")
        if "fourk.mp4" in results:
            ok, reason, elapsed = results["fourk.mp4"]
            print(f"    4K 抽帧 {elapsed:.2f}s")
            R.check_true("4K 在超时内完成", elapsed < V.EXTRACT_TIMEOUT,
                         f"{elapsed:.1f}s")
        else:
            R.skip("4K 耗时", "没造出 fourk.mp4")

        # ── 3. 走完整 thumbs 链路 ──
        R.section("3. 走完整 thumbs 链路（所有编码一起）")
        root = tmp / "corpus"
        root.mkdir(parents=True, exist_ok=True)
        db = tmp / "t.db"
        cache = tmp / "cache"

        for name in made:
            shutil.copy2(codecs / name, root / name)
        n_vids = len(made)

        con = m.connect(str(db))
        r = m.scan(str(root), con)
        R.check(f"扫到 {n_vids} 个视频", r["added"], n_vids)

        stats = T.ensure_thumbs(con, str(root), cache)
        print(f"    统计: {stats}")
        R.check("零失败", stats["failed"], 0)
        # ⚠️ 这里 generated + reused 可能小于素材数！
        # h264.mp4 和 silent.mp4 的 sha256 完全相同（testsrc2 本来就没音轨，
        # 加不加 -an 生成的字节一模一样）→ 内容寻址去重，第二个复用第一个的帧。
        # 这正是「同一份内容只存一张图」的设计，不是 bug。
        R.check("生成数 + 复用数 = 素材数",
                stats["generated"] + stats["reused"], n_vids)
        R.check_true("去重生效了（内容相同的只抽一次）",
                     stats["reused"] >= 1, f"reused={stats['reused']}")

        rows = con.execute(
            "SELECT a.path, t.width, t.height, t.bytes FROM assets a "
            "JOIN thumbs t ON t.asset_id = a.asset_id").fetchall()
        R.check(f"thumbs 表 {n_vids} 行", len(rows), n_vids)
        R.check_true("每行都有宽高",
                     all(x["width"] > 0 and x["height"] > 0 for x in rows))
        R.check_true("最长边都 ≤ 400",
                     all(max(x["width"], x["height"]) <= 400 for x in rows),
                     str([(x["width"], x["height"]) for x in rows]))
        R.check_true("缩略图文件都在磁盘上",
                     all((cache / con.execute(
                         "SELECT thumb_path FROM thumbs t "
                         "JOIN assets a ON a.asset_id=t.asset_id "
                         "WHERE a.path=?", (x["path"],)).fetchone()[0]).is_file()
                         for x in rows))

        # ── 4. 复用逻辑 ──
        R.section("4. 复用逻辑")
        stats2 = T.ensure_thumbs(con, str(root), cache)
        R.check("第二次全部复用", stats2["reused"], n_vids)
        R.check("第二次不重新生成", stats2["generated"], 0)

        # ── 5. 缓存实际占用 ──
        R.section("5. 缓存实际占用")
        jpg_files = list(cache.rglob("*.jpg"))
        total_bytes = sum(f.stat().st_size for f in jpg_files)
        n_files = len(jpg_files)
        print(f"    {n_files} 个文件，实际占 {total_bytes/1024:.0f} KB "
              f"(平均 {total_bytes/max(n_files,1)/1024:.1f} KB)")
        R.check_true("文件数 = 素材数 - 去重数",
                     n_files == n_vids - stats["reused"], f"{n_files}")
        R.check_true("没有 .frame.tmp 残留",
                     not list(cache.rglob("*.frame.*")), "")
        R.check_true("没有 .tmp 残留", not list(cache.rglob("*.tmp")), "")

        con.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    return R.finish()


if __name__ == "__main__":
    sys.exit(main())
