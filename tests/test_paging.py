#!/usr/bin/env python3
"""阶段30：结果分页 —— HTTP 层。

跑法：
    python3 -I tests/test_paging.py

测什么（对应《阶段30验收标准.md》§四）：
  A. /api/search 分页：limit / offset 真的切段，不重复、不漏
  B. /api/search-content 分页（句子级）
  C. by_asset=true 时 offset **也生效**（阶段30 补上的坑）
  D. 分页 + 筛选一起用
  E. offset 越界 → 空列表 + 400，不报 500
  F. total 不受 offset 影响（还是全部命中数）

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

R = Report("阶段30 结果分页（HTTP 层）")

WORK = Path(tempfile.mkdtemp(prefix="mm-paging-"))

N_ASSETS = 25          # 25 条 → 每页 20 条 → 正好 2 页


def seed(root: Path, db: Path, data_dir: Path) -> None:
    """造 25 个素材，每个一句「今天下雨了」。

    ⚠️ 每个素材写**不同的一句**（带序号）——
       write_transcript 是「先删后插」，同一个素材写第二句会冲掉第一句。
    """
    con = mm.connect(str(db))
    tx.ensure_transcript_schema(con)
    # ⚠️ 先造文件再扫 —— 扫的是磁盘上的东西。
    for i in range(N_ASSETS):
        rel = f"片场/片段{i:02d}.mp4"
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"X" * 50)
    mm.scan(str(root), con, skip_dirs=[str(data_dir)])
    con.commit()
    for i in range(N_ASSETS):
        rel = f"片场/片段{i:02d}.mp4"
        aid = int(con.execute("SELECT asset_id FROM assets WHERE path=?",
                               (rel,)).fetchone()[0])
        tx.write_transcript(con, aid, [
            {"start_ms": 0, "end_ms": 1000, "text": f"今天下雨了第{i}段"},
        ], sha256="x")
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

        # ══════════════ A. /api/search 分页 ══════════════
        R.section("A. /api/search：limit / offset 真的切段")
        p1 = api(base, "/api/search?q=" + q("片段") + "&limit=20&offset=0")
        p2 = api(base, "/api/search?q=" + q("片段") + "&limit=20&offset=20")
        R.check("第 1 页 20 条", p1["count"], 20)
        R.check("第 2 页 5 条", p2["count"], 5)
        R.check("total 是全部命中数（25）", p1["total"], N_ASSETS)
        R.check("total 不受 offset 影响", p2["total"], N_ASSETS)
        paths1 = [h["path"] for h in p1["hits"]]
        paths2 = [h["path"] for h in p2["hits"]]
        R.check("两页没有重复", len(set(paths1) & set(paths2)), 0)
        R.check("两页合起来就是全部 25 条", len(set(paths1) | set(paths2)), N_ASSETS)
        # 两页拼起来的顺序 = 不分页时的顺序（排序没被分页打乱）
        allp = api(base, "/api/search?q=" + q("片段") + "&limit=100")
        R.check("分页后的顺序跟不分页一致",
                paths1 + paths2, [h["path"] for h in allp["hits"]])

        R.section("A2. offset 越界 → 空列表，不报错")
        p3 = api(base, "/api/search?q=" + q("片段") + "&limit=20&offset=999")
        R.check("越界 → count=0", p3["count"], 0)
        R.check("越界 → total 还是 25", p3["total"], N_ASSETS)

        R.section("A3. 非法 offset → 4xx（不报 500）")
        try:
            api(base, "/api/search?q=" + q("片段") + "&offset=-1")
            R.check_true("offset=-1 → 4xx", False, "没报错")
        except urllib.error.HTTPError as e:
            # FastAPI 的 Query(ge=0) 校验失败是 422
            R.check_true("offset=-1 → 4xx（不是 500）",
                         400 <= e.code < 500, e.code)

        # ══════════════ B. /api/search-content 分页 ══════════════
        R.section("B. /api/search-content：句子级分页")
        c1 = api(base, "/api/search-content?q=" + q("下雨") + "&limit=20&offset=0")
        c2 = api(base, "/api/search-content?q=" + q("下雨") + "&limit=20&offset=20")
        R.check("第 1 页 20 条", c1["count"], 20)
        R.check("第 2 页 5 条", c2["count"], 5)
        R.check("total = 命中的句子数（25）", c1["total"], N_ASSETS)
        R.check("asset_count = 命中的素材数（25）", c1["asset_count"], N_ASSETS)
        t1 = [(h["path"], h["start_ms"]) for h in c1["hits"]]
        t2 = [(h["path"], h["start_ms"]) for h in c2["hits"]]
        R.check("两页没有重复", len(set(t1) & set(t2)), 0)
        R.check("两页合起来 25 条", len(set(t1) | set(t2)), N_ASSETS)

        # ══════════════ C. by_asset=true 时 offset 生效 ══════════════
        R.section("C. by_asset=true：offset 也生效（阶段30 补的坑）")
        a1 = api(base, "/api/search-content?q=" + q("下雨") +
                 "&by_asset=true&limit=20&offset=0")
        a2 = api(base, "/api/search-content?q=" + q("下雨") +
                 "&by_asset=true&limit=20&offset=20")
        R.check("第 1 页 20 个素材", a1["count"], 20)
        R.check("第 2 页 5 个素材", a2["count"], 5)
        ap1 = [h["path"] for h in a1["hits"]]
        ap2 = [h["path"] for h in a2["hits"]]
        R.check("两页没有重复", len(set(ap1) & set(ap2)), 0)
        R.check("两页合起来 25 个素材", len(set(ap1) | set(ap2)), N_ASSETS)
        alla = api(base, "/api/search-content?q=" + q("下雨") +
                   "&by_asset=true&limit=100")
        R.check("分页后的顺序跟不分页一致", ap1 + ap2,
                [h["path"] for h in alla["hits"]])

        # ══════════════ D. 分页 + 筛选 ══════════════
        R.section("D. 分页 + 筛选一起用")
        d1 = api(base, "/api/search?q=" + q("片段") +
                 "&dir=" + q("片场") + "&limit=20&offset=0")
        R.check("带目录筛选 → 还是 25 条", d1["total"], N_ASSETS)
        d2 = api(base, "/api/search?q=" + q("片段") +
                 "&dir=" + q("片场") + "&limit=20&offset=20")
        R.check("第 2 页 5 条", d2["count"], 5)
        R.check("两页不重复",
                len(set(h["path"] for h in d1["hits"]) &
                    set(h["path"] for h in d2["hits"])), 0)

        # ══════════════ E. 单字（LIKE 路径）也能分页 ══════════════
        R.section("E. 单个汉字（LIKE 路径）也能分页")
        l1 = api(base, "/api/search-content?q=" + q("雨") + "&limit=20&offset=0")
        l2 = api(base, "/api/search-content?q=" + q("雨") + "&limit=20&offset=20")
        R.check("第 1 页 20 条", l1["count"], 20)
        R.check("第 2 页 5 条", l2["count"], 5)
        R.check("total = 25", l1["total"], N_ASSETS)
        R.check("两页不重复",
                len({(h["path"], h["start_ms"]) for h in l1["hits"]} &
                    {(h["path"], h["start_ms"]) for h in l2["hits"]}), 0)

    shutil.rmtree(WORK, ignore_errors=True)
    return R.finish()


if __name__ == "__main__":
    sys.exit(main())
