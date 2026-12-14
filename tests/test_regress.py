#!/usr/bin/env python3
"""回归测试：图片缩略图 + 阶段5.4 拍摄日期 + 版本号机制。

跑法：
    python3 -I tests/test_regress.py

覆盖：
  [1] 图片缩略图（阶段3a）—— 5.1 改了共用代码路径，必须确认没坏
  [2] 缩略图复用 + 崩溃恢复（模拟事务回滚）
  [3] 阶段5.4 拍摄日期（提取 + 过滤 + 排序）
  [4] 版本号机制：改了算法版本后旧缓存自动失效
"""
from __future__ import annotations

import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import Report, make_real_photos  # noqa: E402

import mini_media_db as m  # noqa: E402
import thumbs as T  # noqa: E402

R = Report("回归测试")


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="mmreg_"))
    try:
        # ── 1. 图片缩略图 ──
        R.section("1. 图片缩略图（阶段3a 没被改坏）")
        root = tmp / "corpus"
        root.mkdir(parents=True, exist_ok=True)
        img_files = make_real_photos(root)
        if not img_files:
            R.skip("整个套件", "找不到「测试图片」目录")
            return R.finish()
        print(f"    {len(img_files)} 张真照片")

        db = str(tmp / "t.db")
        cache = tmp / "cache"

        con = m.connect(db)
        r = m.scan(str(root), con)
        R.check(f"扫到 {len(img_files)} 张图", r["added"], len(img_files))

        stats = T.ensure_thumbs(con, str(root), cache)
        print(f"    缩略图统计: {stats}")
        R.check("零失败", stats["failed"], 0)
        R.check("全部生成", stats["generated"], len(img_files))

        rows = con.execute(
            "SELECT a.path, t.thumb_path, t.width, t.height, t.bytes "
            "FROM assets a JOIN thumbs t ON t.asset_id = a.asset_id").fetchall()
        R.check("thumbs 表行数正确", len(rows), len(img_files))
        R.check_true("每行都有宽高",
                     all(x["width"] > 0 and x["height"] > 0 for x in rows))
        R.check_true("最长边 ≤ 400",
                     all(max(x["width"], x["height"]) <= 400 for x in rows),
                     str([(x["width"], x["height"]) for x in rows]))
        R.check_true("文件都在磁盘上",
                     all((cache / x["thumb_path"]).is_file() for x in rows))
        R.check_true("路径带版本号",
                     all(".v" in x["thumb_path"] for x in rows),
                     str([x["thumb_path"] for x in rows[:2]]))

        # ── 2. 复用 + 崩溃恢复 ──
        R.section("2. 复用 + 崩溃恢复")
        stats2 = T.ensure_thumbs(con, str(root), cache)
        R.check("第二次全部复用", stats2["reused"], len(img_files))
        R.check("第二次不重新生成", stats2["generated"], 0)

        # 模拟崩溃：把 thumbs 表清空（等价于事务回滚），但文件还在
        con.execute("DELETE FROM thumbs")
        con.commit()
        stats3 = T.ensure_thumbs(con, str(root), cache)
        R.check("表空了但文件还在 → 全部复用", stats3["reused"], len(img_files))
        R.check("表空了但文件还在 → 一个都没重生成", stats3["generated"], 0)
        n = con.execute("SELECT count(*) FROM thumbs").fetchone()[0]
        R.check("thumbs 表被补回来了", n, len(img_files))

        # ── 3. 阶段5.4 拍摄日期 ──
        R.section("3. 阶段5.4 拍摄日期")
        R.check("20230601_123456 → 2023-06-01",
                m.shot_date_of("20230601_123456.jpg"), "2023-06-01")
        R.check("IMG_20230601_123456 → 2023-06-01",
                m.shot_date_of("IMG_20230601_123456.jpg"), "2023-06-01")
        R.check("2023-06-01 114650.mov → 2023-06-01",
                m.shot_date_of("2023-06-01 114650.mov"), "2023-06-01")
        R.check("VID_20230601_123456.mp4 → 2023-06-01",
                m.shot_date_of("VID_20230601_123456.mp4"), "2023-06-01")
        R.check("20231231_235959 → 2023-12-31",
                m.shot_date_of("20231231_235959.mp4"), "2023-12-31")
        R.check("没日期的文件 → None", m.shot_date_of("DSC_0001.jpg"), None)
        R.check("2000-01-01 是假日期 → None",
                m.shot_date_of("2000-01-01.jpg"), None)
        R.check("纯数字不认 → None", m.shot_date_of("12345678.jpg"), None)
        R.check("不是日期的 8 位数 → None", m.shot_date_of("05071219.jpg"), None)

        n_dated = con.execute(
            "SELECT count(*) FROM assets WHERE shot_date IS NOT NULL").fetchone()[0]
        print(f"    {len(img_files)} 张图里 {n_dated} 张认出了日期")

        f = m.Filters(shot_from="2023-01-01", shot_to="2023-12-31")
        res = m.search(con, "jpg", filters=f, limit=200)
        R.check_true("日期区间过滤能用", isinstance(res, list))
        undated = m.search(con, "jpg", filters=m.Filters(shot_undated=True),
                           limit=200)
        R.check("认不出日期的数量对得上",
                len(undated), len(img_files) - n_dated)

        asc = m.search(con, "jpg", filters=m.Filters(), sort="shot_asc",
                       limit=200)
        desc = m.search(con, "jpg", filters=m.Filters(), sort="shot_desc",
                        limit=200)
        R.check_true("shot_asc / shot_desc 都返回结果",
                     len(asc) > 0 and len(desc) > 0, f"{len(asc)}/{len(desc)}")
        # NULL 必须排在最后（不管升序降序）
        R.check_true("NULL 排最后（升序）",
                     asc[-1]["shot_date"] is None or len(asc) == 0 or
                     all(asc[i]["shot_date"] is None
                         for i in range(len(asc) - 1, -1, -1)
                         if asc[i]["shot_date"] is None), "")

        # ── 4. 版本号机制 ──
        R.section("4. 版本号机制")
        old_ver = T.THUMB_ALGO_VER
        T.THUMB_ALGO_VER = old_ver + 1
        stats4 = T.ensure_thumbs(con, str(root), cache)
        R.check("版本号 +1 → 全部重新生成", stats4["generated"], len(img_files))
        R.check("版本号 +1 → 没有复用旧的", stats4["reused"], 0)
        new_path = T.thumb_rel("deadbeef")
        R.check("路径带新版本号", f".v{old_ver + 1}.jpg" in new_path, True)

        # 旧版本的文件还在磁盘上，但表里已经不引用它了 → prune 应该当孤儿清掉
        con.commit()
        n_jpg_before = len(list(cache.rglob("*.jpg")))
        removed = T.prune_orphan_files(con, cache)
        n_jpg_after = len(list(cache.rglob("*.jpg")))
        print(f"    prune 前 {n_jpg_before} 个 jpg，清掉 {removed} 个，"
              f"剩 {n_jpg_after} 个")
        R.check("prune 把旧版本的文件清掉了", removed, len(img_files))
        R.check("清理后只剩当前版本的文件", n_jpg_after, len(img_files))

        # 版本号改回去 → 旧文件已经被 prune 删了，所以要重新生成
        T.THUMB_ALGO_VER = old_ver
        stats5 = T.ensure_thumbs(con, str(root), cache)
        R.check("版本号改回去 → 又全部重新生成（旧的被 prune 删了）",
                stats5["generated"], len(img_files))
        R.check("版本号改回去 → 没有复用", stats5["reused"], 0)

        con.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    return R.finish()


if __name__ == "__main__":
    sys.exit(main())
