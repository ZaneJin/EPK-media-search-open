#!/usr/bin/env python3
"""阶段29：「搜说过的内容」也带筛选条件。

跑法：
    python3 -I tests/test_content_filter.py

测什么（对应《阶段29验收标准.md》）：
  A. /api/search-content 接受筛选参数（目录 / 扩展名 / 排序…）
  B. 选目录 → 只返回那个目录（含子目录）里的命中
  C. total 和 asset_count **也跟着筛**（跟列表对得上）
  D. 扩展名筛选生效
  E. 排序生效
  F. 素材级（by_asset=true）的筛选 + 排序都生效
  G. **代表句子还是最相关的那句**（不能因为改了排序就挑错）
  H. 单个汉字（LIKE 路径）的筛选也生效
  I. 非法日期报 400（不是静悄悄地返回空）

⚠️ 纯标准库，不碰图像、不跑真模型（转写是手工写进库的）。
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
STAGE0_DIR = TESTS_DIR.parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
if str(STAGE0_DIR) not in sys.path:
    sys.path.insert(0, str(STAGE0_DIR))

from _common import Report  # noqa: E402
from _ui_common import TestServer  # noqa: E402

import mini_media_db as mm  # noqa: E402
import transcript as tx  # noqa: E402

R = Report("阶段29 「搜说过的内容」带筛选")

WORK = Path(tempfile.mkdtemp(prefix="mm-cfilter-"))


def seed(root: Path, db: Path, data_dir: Path) -> None:
    """造一个带多层目录 + 转写内容的库。

    ⚠️ 每句台词写在**不同素材**里 —— 同一个素材写第二句会把第一句冲掉
       （write_transcript 是「先删后插」）。
    """
    for rel in ("4月份/a.mp4", "4月份/4月21号/b.mp4", "01/c.mp4", "01/人物甲/d.mp4"):
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"X" * 50)

    con = mm.connect(str(db))
    tx.ensure_transcript_schema(con)
    mm.scan(str(root), con, skip_dirs=[str(data_dir)])
    for path, text in (("4月份/a.mp4", "今天下雨了"),
                       ("4月份/4月21号/b.mp4", "今天下雨了"),
                       ("01/c.mp4", "今天下雨了"),
                       ("01/人物甲/d.mp4", "今天下雨了")):
        aid = int(con.execute("SELECT asset_id FROM assets WHERE path=?",
                               (path,)).fetchone()[0])
        tx.write_transcript(con, aid,
                            [{"start_ms": 0, "end_ms": 1000, "text": text}],
                            sha256="x")
    con.commit()
    con.close()


def api(base: str, path: str) -> dict:
    with urllib.request.urlopen(base + path, timeout=60) as r:
        return json.loads(r.read().decode("utf-8"))


def q(value: str) -> str:
    return urllib.parse.quote(value)


def main() -> int:
    root = WORK / "素材"
    root.mkdir(parents=True)
    data_dir = root / ".素材库"
    data_dir.mkdir()
    db = data_dir / "mini_media.db"
    seed(root, db, data_dir)

    with TestServer(root, db, data_dir / "thumbs", data_dir=data_dir) as srv:
        base = srv.base

        # ══════════════ A/B/C. 目录筛选 ══════════════
        R.section("A. 不带筛选 → 全部 4 个")
        d = api(base, "/api/search-content?q=" + q("下雨"))
        R.check("count=4", d["count"], 4)
        R.check("total=4", d["total"], 4)
        R.check("asset_count=4", d["asset_count"], 4)

        R.section("B. 选目录 → 只返回那个目录（含子目录）")
        d = api(base, "/api/search-content?q=" + q("下雨") + "&dir=" + q("4月份"))
        R.check("count=2", d["count"], 2)
        paths = sorted(h["path"] for h in d["hits"])
        R.check("命中的是 4月份 下的两个", paths,
                ["4月份/4月21号/b.mp4", "4月份/a.mp4"])

        R.section("C. total / asset_count 也跟着筛（跟列表对得上）")
        R.check("total=2（不是 4）", d["total"], 2)
        R.check("asset_count=2（不是 4）", d["asset_count"], 2)
        # ⚠️ 这是最容易漏的一处：只筛 hits 不筛这两个数的话，
        #    界面上「找到 N 个文件」会跟实际列出来的对不上。
        R.check("列表条数 == total", d["count"], d["total"])

        R.section("B2. 选子目录 → 更少")
        d2 = api(base, "/api/search-content?q=" + q("下雨") +
                 "&dir=" + q("4月份/4月21号"))
        R.check("count=1", d2["count"], 1)
        R.check("total=1", d2["total"], 1)
        R.check("命中的是那个子目录", [h["path"] for h in d2["hits"]],
                ["4月份/4月21号/b.mp4"])

        R.section("B3. 选一个不存在的目录 → 空")
        d3 = api(base, "/api/search-content?q=" + q("下雨") +
                 "&dir=" + q("没有这个目录"))
        R.check("count=0", d3["count"], 0)
        R.check("total=0", d3["total"], 0)

        # ══════════════ B4. 多个目录（阶段49）══════════════
        R.section("B4. 多个目录（逗号分隔）→ 两个目录的并集")
        # ⚠️ 阶段49：目录筛选改成**多选**了 —— 前端一次能选好几个目录，
        #    一次发给后端（?dir=a,b）。
        #    这个约定是接口**早就有的**（dir 参数一直是「逗号分隔多个」），
        #    但以前前端只发一个，所以没人测过它。
        #    这里把它钉住 —— 前端改成多选之后，它就是关键路径了。
        d_multi = api(base, "/api/search-content?q=" + q("下雨") +
                      "&dir=" + q("4月份,01"))
        R.check("两个目录 → 4 个（并集）", d_multi["count"], 4)
        R.check("total 也是 4", d_multi["total"], 4)
        R.check("asset_count 也是 4", d_multi["asset_count"], 4)
        paths_multi = sorted(h["path"] for h in d_multi["hits"])
        R.check("四个都在", paths_multi,
                ["01/c.mp4", "01/人物甲/d.mp4", "4月份/4月21号/b.mp4", "4月份/a.mp4"])
        # 父目录 + 它的子目录：父目录本来就连带命中子目录，
        # 所以子目录那个是**重复**的 —— 并集里不能算两遍。
        # 「01」下有 2 个（c.mp4 + 人物甲/d.mp4），
        # 「01/人物甲」下有 1 个（d.mp4）—— 并集 = 2，不是 3。
        d_mix = api(base, "/api/search-content?q=" + q("下雨") +
                    "&dir=" + q("01,01/人物甲"))
        R.check("父目录 + 它的子目录 → 2 个（不重复计数）", d_mix["count"], 2)
        # 只有一个存在、一个不存在 → 只算存在的那个
        d_one = api(base, "/api/search-content?q=" + q("下雨") +
                    "&dir=" + q("4月份,没有这个目录"))
        R.check("一个存在一个不存在 → 2 个", d_one["count"], 2)
        # /api/search（搜文件名）也一样
        d_name = api(base, "/api/search?limit=100&dir=" + q("4月份,01"))
        R.check("/api/search 多目录 → 4 个", d_name["total"], 4)

        # ══════════════ D. 扩展名 ══════════════
        R.section("D. 扩展名筛选")
        d4 = api(base, "/api/search-content?q=" + q("下雨") + "&ext=mp4")
        R.check("ext=mp4 → 4 个", d4["count"], 4)
        d5 = api(base, "/api/search-content?q=" + q("下雨") + "&ext=jpg")
        R.check("ext=jpg（库里没有）→ 0 个", d5["count"], 0)

        # ══════════════ E. 排序 ══════════════
        R.section("E. 排序生效")
        d6 = api(base, "/api/search-content?q=" + q("下雨") + "&sort=mtime_asc")
        mtimes = [h["mtime"] for h in d6["hits"]]
        R.check_true("mtime_asc → 时间升序", mtimes == sorted(mtimes), str(mtimes))
        d7 = api(base, "/api/search-content?q=" + q("下雨") + "&sort=mtime_desc")
        mtimes7 = [h["mtime"] for h in d7["hits"]]
        R.check_true("mtime_desc → 时间倒序",
                     mtimes7 == sorted(mtimes7, reverse=True), str(mtimes7))
        # 排序 + 筛选一起用
        d8 = api(base, "/api/search-content?q=" + q("下雨") + "&dir=" + q("4月份") +
                 "&sort=mtime_asc")
        R.check("筛选 + 排序一起用 → 还是 2 条", d8["count"], 2)

        # ══════════════ F. 素材级 ══════════════
        R.section("F. 素材级（by_asset=true）")
        d9 = api(base, "/api/search-content?q=" + q("下雨") + "&by_asset=true")
        R.check("不筛 → 4 个素材", d9["asset_count"], 4)
        d10 = api(base, "/api/search-content?q=" + q("下雨") +
                  "&by_asset=true&dir=" + q("4月份"))
        R.check("筛 4月份 → 2 个素材", d10["asset_count"], 2)
        R.check_true("命中路径都在 4月份 下",
                     all(h["path"].startswith("4月份") for h in d10["hits"]),
                     str([h["path"] for h in d10["hits"]]))
        d11 = api(base, "/api/search-content?q=" + q("下雨") +
                  "&by_asset=true&sort=mtime_asc")
        mt = [h["mtime"] for h in d11["hits"]]
        R.check_true("素材级排序也生效", mt == sorted(mt), str(mt))

        # ══════════════ H. LIKE 路径 ══════════════
        R.section("H. 单个汉字（LIKE 路径）也筛")
        d12 = api(base, "/api/search-content?q=" + q("雨"))
        R.check("不筛 → 有命中", d12["count"] > 0, True)
        d13 = api(base, "/api/search-content?q=" + q("雨") + "&dir=" + q("4月份"))
        R.check("筛 4月份 → 2 个", d13["count"], 2)
        R.check("total 也跟着筛", d13["total"], 2)
        d14 = api(base, "/api/search-content?q=" + q("雨") + "&ext=jpg")
        R.check("ext=jpg → 0 个", d14["count"], 0)

        # ══════════════ G. 代表句子 ══════════════
        R.section("G. 代表句子还是最相关的那句（不能因为改了排序就挑错）")
        # 同一个素材说好几遍同样的话 —— 改排序不能改变「挑哪句当代表」。
        # ⚠️ 这一段会**改库**（给 4月份/a.mp4 加第二句），
        #    所以必须排在 H 段后面 —— H 段数 LIKE 路径的命中数，
        #    多一句「今天下雨了」会让它的期望值变。
        con = mm.connect(str(db))
        aid = int(con.execute("SELECT asset_id FROM assets WHERE path=?",
                               ("4月份/a.mp4",)).fetchone()[0])
        # write_transcript 是「先删后插」，所以这里直接写两句
        tx.write_transcript(con, aid, [
            {"start_ms": 0, "end_ms": 1000, "text": "今天下雨了"},
            {"start_ms": 2000, "end_ms": 3000, "text": "今天下雨了"},
        ], sha256="x")
        con.commit()
        con.close()
        # 无论怎么排序，代表句子的 start_ms 应该是**最早命中相关度**的那句
        for s in ("relevance", "mtime_desc", "mtime_asc", "size_desc", "size_asc"):
            dd = api(base, "/api/search-content?q=" + q("下雨") +
                     "&by_asset=true&dir=" + q("4月份") + "&sort=" + s)
            hits = [h for h in dd["hits"] if h["path"] == "4月份/a.mp4"]
            R.check_true(f"sort={s} → 代表句子还是最早那句",
                         bool(hits) and hits[0]["start_ms"] == 0,
                         str([(h["path"], h["start_ms"]) for h in dd["hits"]]))

        # ══════════════ I. 非法参数 ══════════════
        R.section("I. 非法日期报 400（不是静悄悄地返回空）")
        try:
            api(base, "/api/search-content?q=" + q("下雨") + "&date_from=2026-13-45")
            R.check_true("非法日期 → 400", False, "没报错")
        except urllib.error.HTTPError as e:
            R.check("非法日期 → 400", e.code, 400)

    shutil.rmtree(WORK, ignore_errors=True)
    return R.finish()


if __name__ == "__main__":
    sys.exit(main())
