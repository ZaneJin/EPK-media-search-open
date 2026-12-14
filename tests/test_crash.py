#!/usr/bin/env python3
"""阶段5.1：崩溃恢复测试。

跑法：
    python3 -I tests/test_crash.py

回答的问题是：**3 万个视频抽到第 15000 个时断电了，会怎样？**
已抽的 15000 个帧会不会被白抽一遍？

机制（为什么能恢复）：
  缩略图是**内容寻址**的 —— 磁盘路径 = f(源文件 sha256, 算法版本)。
  所以「文件在正确的路径上」本身就证明它是有效的，
  不需要 DB 里有记录（崩溃时事务回滚了，DB 里啥都没有）。
  重跑时看到文件在 → 直接复用，只补一条 DB 记录。
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import Report, make_real_videos, venv_python  # noqa: E402

import mini_media_db as m  # noqa: E402
import thumbs as T  # noqa: E402

R = Report("阶段5.1 崩溃恢复")

# 崩溃模拟器是子进程 —— 路径要绝对
WORKER = str(Path(__file__).resolve().parent / "crash_worker.py")


def run_worker(root: str, db: str, cache: str, crash_after: int) -> subprocess.CompletedProcess:
    env = dict(os.environ, MM_CRASH_AFTER=str(crash_after),
               MM_ROOT=root, MM_DB=db, MM_CACHE=cache)
    return subprocess.run([venv_python(), "-I", WORKER],
                          env=env, capture_output=True, text=True)


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="mmcrash_"))
    try:
        # ── 准备素材 ──
        real = tmp / "real"
        vids = make_real_videos(real, limit=20)
        if not vids:
            R.skip("整个套件", "找不到真视频素材目录")
            return R.finish()

        root = tmp / "corpus"
        root.mkdir(parents=True, exist_ok=True)
        db = str(tmp / "t.db")
        cache = tmp / "cache"
        for name in vids:
            shutil.copy2(real / name, root / name)

        con = m.connect(db)
        m.scan(str(root), con)
        con.close()
        print(f"准备了 {len(vids)} 个视频")

        # ── 1. 跑一半崩溃 ──
        R.section("1. 跑一半崩溃（第 8 个视频时 kill -9）")
        proc = run_worker(str(root), db, str(cache), 8)
        print(f"    退出码 {proc.returncode}（非 0 = 被杀了）")
        R.check("进程确实被杀了", proc.returncode != 0, True)
        print(f"    stderr: {proc.stderr.strip()[:200]}")

        # ── 2. 崩溃后的状态 ──
        R.section("2. 崩溃后的状态")
        con = m.connect(db)
        rows_after = con.execute("SELECT count(*) FROM thumbs").fetchone()[0]
        print(f"    thumbs 表里有 {rows_after} 行")
        files_on_disk = len(list(cache.rglob("*.jpg"))) if cache.is_dir() else 0
        print(f"    磁盘上有 {files_on_disk} 个缩略图文件")
        R.check_true("DB 没损坏（能正常打开）", True)
        R.check_true("thumbs 行数 ≤ 素材数", rows_after <= len(vids),
                     f"{rows_after}")
        con.close()

        # ── 3. 重跑 —— 已完成的会不会被白抽一遍？ ──
        R.section("3. 重新跑一次 —— 已完成的会不会被白抽一遍？")
        con = m.connect(db)
        stats = T.ensure_thumbs(con, str(root), cache)
        con.close()
        print(f"    统计: {stats}")

        R.check_true("重跑后零失败", stats["failed"] == 0, str(stats))
        R.check("最终全部生成", stats["generated"] + stats["reused"], len(vids))
        # ★ 核心断言：崩溃前已经抽好的帧不能被白抽一遍。
        # 崩溃时事务回滚了、thumbs 表里没记录，但文件已经写好在磁盘上。
        # 缩略图是内容寻址的（路径 = f(sha256, 算法版本)），
        # 所以「文件在正确的路径上」本身就说明它是有效的 —— 应该直接复用。
        R.check("崩溃前抽好的帧被复用了（没白抽）",
                stats["reused"], files_on_disk)
        print(f"    → 重抽了 {stats['generated']} 个，复用了 {stats['reused']} 个")
        print(f"    → 崩溃前磁盘上有 {files_on_disk} 个，"
              f"重跑时全部复用 = 没有白干")

        # ── 4. 孤儿文件 ──
        R.section("4. 缓存里有没有孤儿文件")
        con = m.connect(db)
        known = {r[0] for r in con.execute("SELECT thumb_path FROM thumbs")}
        on_disk = {str(p.relative_to(cache)) for p in cache.rglob("*.jpg")}
        orphans = on_disk - known
        print(f"    磁盘 {len(on_disk)} 个，表里引用 {len(known)} 个，"
              f"孤儿 {len(orphans)} 个")
        if orphans:
            print(f"    孤儿样例: {list(orphans)[:3]}")

        removed = T.prune_orphan_files(con, cache)
        con.close()
        print(f"    prune 清掉 {removed} 个孤儿")
        R.check("prune 清干净了孤儿", removed, len(orphans))
        after = len(list(cache.rglob("*.jpg")))
        R.check_true("清理后磁盘文件数 = 表里引用数", after == len(known),
                     f"磁盘 {after} vs 表 {len(known)}")

        # ── 5. 清理后再跑一次 ──
        R.section("5. 清理后再跑一次，确认全部复用")
        con = m.connect(db)
        stats = T.ensure_thumbs(con, str(root), cache)
        con.close()
        R.check("全部复用，一个都没重抽", stats["generated"], 0)
        R.check("复用数正确", stats["reused"], len(vids))

        # ── 6. 连崩好几次 ──
        R.section("6. 更狠的场景：连崩好几次，每次都从断点继续")
        print("    （每次都崩在第 4 个新抽帧处，看会不会有视频被抽两遍）")
        tmp2 = Path(tempfile.mkdtemp(prefix="mmcrash2_"))
        root2 = tmp2 / "corpus"
        root2.mkdir(parents=True, exist_ok=True)
        db2 = str(tmp2 / "t.db")
        cache2 = tmp2 / "cache"
        vids2 = make_real_videos(root2, limit=12)
        con = m.connect(db2)
        m.scan(str(root2), con)
        con.close()

        total_extracted = 0
        rounds = 0
        proc = None
        while rounds < 10:
            rounds += 1
            proc = run_worker(str(root2), db2, str(cache2), 4)
            on_disk = len(list(cache2.rglob("*.jpg")))
            extracted = 0
            for line in (proc.stdout or "").splitlines():
                if line.startswith("EXTRACTED="):
                    extracted = int(line.split("=", 1)[1])
            total_extracted += extracted
            print(f"    第 {rounds} 轮：退出码 {proc.returncode}，"
                  f"这轮真抽了 {extracted} 个，磁盘上共 {on_disk} 个")
            if proc.returncode == 0:
                break

        print(f"    → 一共真抽了 {total_extracted} 个帧")
        R.check("★ 没有任何视频被抽两遍（真抽次数 = 视频数）",
                total_extracted, len(vids2))
        R.check("最后一轮跑完了", proc.returncode if proc else -1, 0)
        con = m.connect(db2)
        R.check("thumbs 表行数正确",
                con.execute("SELECT count(*) FROM thumbs").fetchone()[0],
                len(vids2))
        final = T.ensure_thumbs(con, str(root2), cache2)
        con.close()
        R.check("最终状态：全部复用", final["reused"], len(vids2))
        R.check("最终状态：一个都没重抽", final["generated"], 0)
        shutil.rmtree(tmp2, ignore_errors=True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    return R.finish()


if __name__ == "__main__":
    sys.exit(main())
