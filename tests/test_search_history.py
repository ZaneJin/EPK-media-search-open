#!/usr/bin/env python3
"""阶段31：搜索历史 —— HTTP 层。

跑法：
    python3 -I tests/test_search_history.py

测什么（对应《阶段31验收标准.md》§三）：
  A. POST /api/search-history 记一次搜索
  B. 同一个词重复搜 → 次数 +1、时间更新
  C. 空搜索不记
  D. GET /api/search-history?limit=10 → 最近搜过的（倒序）
  E. GET 返回的「常用」组不跟「最近」组重复
  F. limit=0 → 全部（「查看所有搜索历史」）
  G. total = 一共搜过多少个不同的词
  H. 历史存在**当前项目的库**里（换 db 就是另一份）

⚠️ 纯标准库，不碰图像、不跑真模型。
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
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

R = Report("阶段31 搜索历史（HTTP 层）")

WORK = Path(tempfile.mkdtemp(prefix="mm-history-"))


def seed(root: Path, db: Path, data_dir: Path) -> None:
    """造 3 个素材。搜索历史跟素材没关系，但库得有 assets 表。"""
    con = mm.connect(str(db))
    for i in range(3):
        rel = f"片场/片段{i:02d}.mp4"
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"X" * 50)
    mm.scan(str(root), con, skip_dirs=[str(data_dir)])
    con.commit()
    con.close()


def api(base: str, path: str) -> dict:
    with urllib.request.urlopen(base + path, timeout=60) as r:
        return json.loads(r.read().decode("utf-8"))


def post(base: str, path: str) -> dict:
    req = urllib.request.Request(base + path, method="POST")
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read().decode("utf-8"))


def api_delete(base: str, path: str) -> dict:
    """发一个 DELETE 请求。"""
    req = urllib.request.Request(base + path, method="DELETE")
    with urllib.request.urlopen(req, timeout=60) as r:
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

        # ══════════════ A. 记一次 ══════════════
        R.section("A. 记一次搜索")
        R.check("POST 成功", post(base, "/api/search-history?q=" + q("等一下"))["ok"],
                True)
        h = api(base, "/api/search-history?limit=10")
        R.check("历史里有 1 条", len(h["items"]), 1)
        R.check("就是刚才搜的词", h["items"][0]["query"], "等一下")
        R.check("次数 = 1", h["items"][0]["hits"], 1)
        R.check("total = 1", h["total"], 1)

        # ══════════════ B. 重复搜 → 次数 +1 ══════════════
        R.section("B. 同一个词重复搜 → 次数 +1")
        post(base, "/api/search-history?q=" + q("等一下"))
        post(base, "/api/search-history?q=" + q("等一下"))
        h = api(base, "/api/search-history?limit=10")
        R.check("还是 1 条（不新增行）", len(h["items"]), 1)
        R.check("次数 = 3", h["items"][0]["hits"], 3)
        R.check("total 还是 1", h["total"], 1)

        # ══════════════ C. 空搜索不记 ══════════════
        R.section("C. 空搜索不记")
        post(base, "/api/search-history?q=")
        post(base, "/api/search-history?q=" + q("   "))
        h = api(base, "/api/search-history?limit=10")
        R.check("空词没进历史", len(h["items"]), 1)
        R.check("total 没变", h["total"], 1)

        # ══════════════ D. 最近搜的排在前面 ══════════════
        R.section("D. 最近搜过的排前面")
        for w in ["某场戏", "后街", "片场"]:
            post(base, "/api/search-history?q=" + q(w))
        h = api(base, "/api/search-history?limit=10")
        queries = [it["query"] for it in h["items"]]
        R.check("一共 4 个词", len(queries), 4)
        R.check("最近的是「片场」", queries[0], "片场")
        R.check("最老的是「等一下」", queries[-1], "等一下")
        R.check("total = 4", h["total"], 4)

        # ══════════════ E. 常用组不跟最近组重复 ══════════════
        R.section("E. 「常用」组不跟「最近」组重复")
        item_queries = {it["query"] for it in h["items"]}
        freq_queries = {it["query"] for it in h["frequent"]}
        R.check("两组没有交集", len(item_queries & freq_queries), 0)
        # 等一下搜了 3 次 → 常用组第一名应该是它（但它已经在最近组里 → 被去掉）
        R.check_true("常用组按次数倒序",
                     all(h["frequent"][i]["hits"] >= h["frequent"][i + 1]["hits"]
                         for i in range(len(h["frequent"]) - 1)),
                     str([f["hits"] for f in h["frequent"]]))

        # ══════════════ F. 常用组确实有内容 ══════════════
        R.section("F. 再多搜几次，看看常用组")
        for _ in range(5):
            post(base, "/api/search-history?q=" + q("花絮"))
        h = api(base, "/api/search-history?limit=2")
        R.check("limit=2 → 最近只给 2 条", len(h["items"]), 2)
        R.check("「花絮」在最近组里", h["items"][0]["query"], "花絮")
        freq = {f["query"]: f["hits"] for f in h["frequent"]}
        R.check("「花絮」不在常用组里（它已经在最近组）", "花絮" in freq, False)
        R.check("「等一下」在常用组里", "等一下" in freq, True)
        R.check("「等一下」次数 = 3", freq.get("等一下"), 3)
        R.check("「花絮」次数 = 5（total 只数词，不数次数）", h["total"], 5)

        # ══════════════ G. limit=0 → 全部 ══════════════
        R.section("G. limit=0 → 全部（「查看所有搜索历史」）")
        h0 = api(base, "/api/search-history?limit=0")
        R.check("给了全部 5 条", len(h0["items"]), 5)
        R.check("total 还是 5", h0["total"], 5)
        R.check("全部的顺序还是最近在前", h0["items"][0]["query"], "花絮")

        # ══════════════ H. 换项目 = 另一份历史 ══════════════
        R.section("H. 历史存在当前项目的库里（换 db 就是另一份）")
        other_db = WORK / "别的项目.db"
        con = mm.connect(str(other_db))
        con.close()
        h2 = api(base, "/api/search-history?limit=10&db=" +
                 q(str(other_db)))
        R.check("另一个库里没有历史", len(h2["items"]), 0)
        R.check("另一个库里 total = 0", h2["total"], 0)
        # 往另一个库记一条 → 原库的还在
        post(base, "/api/search-history?q=" + q("另一个项目") +
             "&db=" + q(str(other_db)))
        h3 = api(base, "/api/search-history?limit=10&db=" + q(str(other_db)))
        R.check("另一个库记上了", len(h3["items"]), 1)
        h4 = api(base, "/api/search-history?limit=10")
        R.check("原库还是 5 条（没被串味）", len(h4["items"]), 5)
        R.check_true("原库里没有「另一个项目」",
                     "另一个项目" not in {it["query"] for it in h4["items"]}, "")

        # ══════════════ I. 非法 limit → 4xx ══════════════
        R.section("I. limit=-1 → 4xx（不报 500）")
        try:
            api(base, "/api/search-history?limit=-1")
            R.check_true("limit=-1 → 4xx", False, "没报错")
        except urllib.error.HTTPError as e:
            R.check_true("limit=-1 → 4xx（不是 500）",
                         400 <= e.code < 500, e.code)

        # ══════════════ J. 两个模式各记各的（阶段32）══════════════
        R.section("J. 「搜文件名」和「搜说过的内容」各记各的")
        # 同一个词在两个模式下各记一次
        post(base, "/api/search-history?q=" + q("某场戏") + "&mode=name")
        post(base, "/api/search-history?q=" + q("某场戏") + "&mode=content")
        hn = api(base, "/api/search-history?limit=10&mode=name")
        hc = api(base, "/api/search-history?limit=10&mode=content")
        name_q = {it["query"] for it in hn["items"]}
        content_q = {it["query"] for it in hc["items"]}
        R.check_true("「某场戏」在「搜文件名」那一份里",
                     "某场戏" in name_q, str(name_q))
        R.check_true("「某场戏」也在「搜说过的内容」那一份里",
                     "某场戏" in content_q, str(content_q))
        # 次数各算各的：
        # name 那份的「某场戏」D 段搜过 1 次，这里又 +1 → 2；
        # content 那份是第一次搜 → 1。
        nh = {it["query"]: it["hits"] for it in hn["items"]}
        ch = {it["query"]: it["hits"] for it in hc["items"]}
        R.check("name 那份「某场戏」次数 = 2（+1）",
                nh.get("某场戏"), 2)
        R.check("content 那份「某场戏」次数 = 1（独立计数）",
                ch.get("某场戏"), 1)

        R.section("J2. 两份历史互不干扰")
        # 只在 content 里搜一个只属于 content 的词
        post(base, "/api/search-history?q=" + q("只搜内容") + "&mode=content")
        hn2 = api(base, "/api/search-history?limit=10&mode=name")
        hc2 = api(base, "/api/search-history?limit=10&mode=content")
        R.check_true("「只搜内容」不在 name 那份里",
                     "只搜内容" not in {it["query"] for it in hn2["items"]},
                     str([it["query"] for it in hn2["items"]]))
        R.check_true("「只搜内容」在 content 那份里",
                     "只搜内容" in {it["query"] for it in hc2["items"]},
                     str([it["query"] for it in hc2["items"]]))
        R.check("name 的 total 没被 content 影响",
                hn2["total"], hn["total"])
        R.check("content 那份只有 2 个词（某场戏 + 只搜内容）",
                hc2["total"], 2)

        R.section("J3. 换项目 = 另一份历史（模式也各自独立）")
        other_db2 = WORK / "第三个项目.db"
        con = mm.connect(str(other_db2))
        con.close()
        h3n = api(base, "/api/search-history?limit=10&mode=name&db=" +
                  q(str(other_db2)))
        h3c = api(base, "/api/search-history?limit=10&mode=content&db=" +
                  q(str(other_db2)))
        R.check("新项目的 name 那份是空的", len(h3n["items"]), 0)
        R.check("新项目的 content 那份也是空的", len(h3c["items"]), 0)

        # ══════════════ K. 删掉一条（阶段32）══════════════
        R.section("K. 删掉一条搜索记录")
        before = api(base, "/api/search-history?limit=10&mode=name")
        R.check_true("删之前「某场戏」在 name 那份里",
                     "某场戏" in {it["query"] for it in before["items"]},
                     str([it["query"] for it in before["items"]]))
        r = api_delete(base, "/api/search-history?q=" + q("某场戏") + "&mode=name")
        R.check("删除接口返回 ok", r["ok"], True)
        R.check("确实删掉了", r["deleted"], True)
        after = api(base, "/api/search-history?limit=10&mode=name")
        R.check_true("「某场戏」不在 name 那份里了",
                     "某场戏" not in {it["query"] for it in after["items"]},
                     str([it["query"] for it in after["items"]]))
        R.check("total 减了 1", after["total"], before["total"] - 1)
        # content 那份不受影响
        cafter = api(base, "/api/search-history?limit=10&mode=content")
        R.check_true("content 那份的「某场戏」还在",
                     "某场戏" in {it["query"] for it in cafter["items"]},
                     str([it["query"] for it in cafter["items"]]))

        R.section("K2. 删一条不存在的 → 不报错")
        r2 = api_delete(base, "/api/search-history?q=" + q("压根没有这个词")
                        + "&mode=name")
        R.check("接口仍然返回 ok", r2["ok"], True)
        R.check("但 deleted = false（本来就没有）", r2["deleted"], False)

        R.section("K3. 删空词 → 不报错")
        r3 = api_delete(base, "/api/search-history?q=&mode=name")
        R.check("接口仍然返回 ok", r3["ok"], True)
        R.check("但 deleted = false", r3["deleted"], False)

    shutil.rmtree(WORK, ignore_errors=True)
    return R.finish()


if __name__ == "__main__":
    import urllib.error  # noqa: E402  (I 段用)
    sys.exit(main())
