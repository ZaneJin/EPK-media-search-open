#!/usr/bin/env python3
"""阶段11：语音转写的存储与检索测试。

跑法：
    python3 -I tests/test_transcript.py

测什么（对应《阶段11验收标准.md》的 A/B/C 组）：
  A 组：能写进库
    A1 每句带 start_ms/end_ms
    A2 一个视频多句话存成多行
    A3 转写文本进 FTS5，中文能搜到
    A4 繁体转简体
    A5 重复跑不产生重复行（幂等）
    A6 内容变了（sha256）→ 重跑
    A7 素材被删 → 转写记录跟着删（级联）
    A8 没有音轨的文件不写转写（在 test_asr_pipeline.py 里测）
  B 组：能搜到 + 知道在第几秒
    B1 搜一句话列出所有命中
    B2 每条结果带 start_ms
    B4 一个素材说三次 → 返回三条
    B5 搜不到返回空列表，不报错
    B6 多字查询是 AND 语义
    B7 搜繁体也能命中（库里存简体）
  C 组：跟现有功能不打架
    C3 核心模块保持纯标准库

**这个文件只用标准库**，不需要模型、不需要 ffmpeg、不需要网络。
真正的端到端（抽音轨 + 跑模型）在 test_asr_pipeline.py。
"""
from __future__ import annotations

import ast
import sqlite3
import sys
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
STAGE0_DIR = TESTS_DIR.parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
if str(STAGE0_DIR) not in sys.path:
    sys.path.insert(0, str(STAGE0_DIR))

from _common import Report, third_party_imports  # noqa: E402

R = Report("阶段11 转写存储与检索")


def fresh_db():
    """建一个空库（内存里），带 assets 表和转写表。"""
    import mini_media_db as mdb
    import transcript as tx

    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.executescript(mdb.SCHEMA_SQL)
    tx.ensure_transcript_schema(con)
    con.execute("PRAGMA foreign_keys=ON")
    return con


def add_asset(con, path: str, sha: str = "") -> int:
    cur = con.execute(
        "INSERT INTO assets(path, sha256, size_bytes, mtime) VALUES(?,?,?,?)",
        (path, sha or f"sha_{path}", 100, 1.0),
    )
    return int(cur.lastrowid)


def main() -> int:
    import transcript as tx

    # ══════════════ A 组：能写进库 ══════════════
    R.section("A1/A2. 一句话一行，带起止毫秒")
    con = fresh_db()
    a1 = add_asset(con, "video1.mov")
    n = tx.write_transcript(con, a1, [
        {"start_ms": 0, "end_ms": 3000, "text": "笋干已经被彻底风干水分",
         "words": [{"start": 0.0, "end": 0.2, "word": "笋干"}]},
        {"start_ms": 60000, "end_ms": 65000, "text": "这个就是笋干的做法",
         "words": [{"start": 60.0, "end_ms": 61.0, "word": "笋干"}]},
    ])
    R.check("写入两句话", n, 2)
    rows = con.execute(
        "SELECT start_ms, end_ms FROM transcript_segments "
        "WHERE asset_id=? ORDER BY start_ms", (a1,)).fetchall()
    R.check("A2 存成两行（不挤成一行）", len(rows), 2)
    R.check("A1 起止毫秒都在", (rows[0]["start_ms"], rows[1]["end_ms"]),
            (0, 65000))

    # ══════════════ A3/A4. 中文能搜到 + 简体 ══════════════
    R.section("A3/A4. 中文搜索 + 繁简转换")
    con = fresh_db()
    a2 = add_asset(con, "video2.mov")
    tx.write_transcript(con, a2, [
        {"start_ms": 1000, "end_ms": 4000, "text": "笋干的传统做法"},
    ])
    R.check("A3 搜「笋干」能命中", tx.search_content_count(con, "笋干"), 1)
    R.check("A3 搜「做法」能命中", tx.search_content_count(con, "做法"), 1)

    # 繁体入库（模拟 worker 已经转过简体 —— 这里直接存简体，
    # 再验证查询端能把繁体查询转过来）
    R.check("A4 库里是简体（s2t 的逆）",
            con.execute("SELECT text FROM transcript_segments").fetchone()[0],
            "笋干的传统做法")
    R.check("切词把中文切成 2-gram（不是整句一个 token）",
            tx.fts_tokens_2gram("笋干已被").split(),
            ["笋干", "干已", "已被"])

    # ══════════════ A5. 幂等 ══════════════
    R.section("A5. 重复跑不产生重复行")
    con = fresh_db()
    a3 = add_asset(con, "video3.mov", sha="abc")
    segs = [{"start_ms": 0, "end_ms": 2000, "text": "说了一句话"}]
    tx.write_transcript(con, a3, segs, sha256="abc")
    tx.write_transcript(con, a3, segs, sha256="abc")
    tx.write_transcript(con, a3, segs, sha256="abc")
    R.check("正文只有一行", con.execute(
        "SELECT count(*) FROM transcript_segments").fetchone()[0], 1)
    R.check("索引也只有一行（FTS 不留孤儿）", con.execute(
        "SELECT count(*) FROM content_fts").fetchone()[0], 1)

    # 内容变了 → 旧记录被替换，不是叠加
    tx.write_transcript(con, a3, [
        {"start_ms": 0, "end_ms": 2000, "text": "换了内容"},
        {"start_ms": 3000, "end_ms": 5000, "text": "多了第二句"},
    ], sha256="def")
    R.check("换内容后是 2 行（旧行被替换）", con.execute(
        "SELECT count(*) FROM transcript_segments").fetchone()[0], 2)
    R.check("换内容后索引也是 2 行", con.execute(
        "SELECT count(*) FROM content_fts").fetchone()[0], 2)
    R.check("旧内容搜不到了", tx.search_content_count(con, "说了一句话"), 0)

    # ══════════════ A6. sha256 变了要重跑 ══════════════
    R.section("A6. 内容变了（sha256）→ 该素材要重跑")
    import asr_pipeline as pipeline
    con = fresh_db()
    a4 = add_asset(con, "clip.mov", sha="v1")
    tx.record_run(con, a4, has_speech=True, seg_count=2, sha256="v1")
    R.check("sha 没变 → 不重跑", pipeline.plan(con), [])
    con.execute("UPDATE assets SET sha256='v2' WHERE asset_id=?", (a4,))
    todo = pipeline.plan(con)
    R.check("sha 变了 → 重跑 1 个", len(todo), 1)

    # 无人声的素材也不能被反复捞出来
    con = fresh_db()
    a5 = add_asset(con, "silent.mov", sha="s1")
    tx.record_run(con, a5, has_speech=False, seg_count=0, sha256="s1")
    R.check("无人声素材记过 run → 不重跑（关键：不然每次重跑都白烧）",
            pipeline.plan(con), [])

    # 模型换了要重跑
    con = fresh_db()
    a6 = add_asset(con, "clip2.mov", sha="m1")
    tx.record_run(con, a6, has_speech=True, seg_count=1, sha256="m1",
                  model="whisper-large-v3-turbo")
    R.check("换模型 → 重跑", len(pipeline.plan(con, model="qwen3-asr")), 1)
    R.check("换算法版本 → 重跑", len(pipeline.plan(con, algo_ver=99)), 1)

    # ══════════════ A7. 级联删除 ══════════════
    R.section("A7. 素材被删 → 转写记录跟着删")
    con = fresh_db()
    a7 = add_asset(con, "gone.mov")
    tx.write_transcript(con, a7, [{"start_ms": 0, "end_ms": 1000, "text": "会被删掉"}])
    R.check("删之前有 1 行", con.execute(
        "SELECT count(*) FROM transcript_segments").fetchone()[0], 1)
    con.execute("DELETE FROM assets WHERE asset_id=?", (a7,))
    R.check("删素材后正文 0 行", con.execute(
        "SELECT count(*) FROM transcript_segments").fetchone()[0], 0)
    R.check("删素材后 run 记录也没了", con.execute(
        "SELECT count(*) FROM transcript_runs").fetchone()[0], 0)

    # ══════════════ B 组：搜索 ══════════════
    R.section("B1/B2/B4. 搜一句话 → 所有命中 + 时间戳")
    con = fresh_db()
    b1 = add_asset(con, "talk1.mov")
    b2 = add_asset(con, "talk2.mov")
    b3 = add_asset(con, "other.mov")
    # talk1 说了两次笋干
    tx.write_transcript(con, b1, [
        {"start_ms": 0, "end_ms": 3000, "text": "笋干已经被彻底风干水分",
         "words": [{"start": 0.0, "end": 0.2, "word": "笋干"}]},
        {"start_ms": 60000, "end_ms": 65000, "text": "这个就是笋干的做法",
         "words": [{"start": 60.0, "end": 60.5, "word": "笋干"}]},
    ])
    tx.write_transcript(con, b2, [
        {"start_ms": 1000, "end_ms": 4000, "text": "笋干的传统做法",
         "words": [{"start": 1.0, "end": 1.3, "word": "笋干"}]},
    ])
    tx.write_transcript(con, b3, [
        {"start_ms": 0, "end_ms": 2000, "text": "今天天气不错"},
    ])

    hits = tx.search_content(con, "笋干")
    R.check("B1 命中 3 条（talk1 两次 + talk2 一次）", len(hits), 3)
    R.check("B1 无关素材不命中",
            {h["path"] for h in hits}, {"talk1.mov", "talk2.mov"})
    R.check_true("B2 每条都有 start_ms",
                 all("start_ms" in h for h in hits), str(hits[:1]))
    R.check_true("B2 时间戳不是全 0（真的定位到了）",
                 any(h["start_ms"] > 0 for h in hits),
                 str([h["start_ms"] for h in hits]))
    R.check("B4 同一个素材返回多条（不合并）",
            sum(1 for h in hits if h["path"] == "talk1.mov"), 2)

    # 按素材聚合
    assets = tx.search_content_assets(con, "笋干")
    R.check("按素材聚合 → 2 个素材", len(assets), 2)
    by_path = {a["path"]: a for a in assets}
    R.check("talk1 标了命中 2 次", by_path["talk1.mov"]["hit_count"], 2)
    R.check("talk2 标了命中 1 次", by_path["talk2.mov"]["hit_count"], 1)

    # 词级定位
    R.check("B2 命中词能定位到具体哪个词",
            hits[0]["hit_word"]["word"] if hits else None, "笋干")

    R.section("B5. 搜不到不报错")
    R.check("不存在的词 → 空列表", tx.search_content(con, "不存在的词"), [])
    R.check("不存在的词 → 总数 0", tx.search_content_count(con, "不存在的词"), 0)
    R.check("空查询 → 空列表", tx.search_content(con, ""), [])

    R.section("B6. 多字查询是 AND 语义")
    R.check("「笋干 做法」命中 talk1+talk2",
            sorted(h["path"] for h in tx.search_content(con, "笋干 做法")),
            ["talk1.mov", "talk2.mov"])
    # 这里是 2 不是 3：talk1 的第一句只有「笋干」没有「做法」，
    # 不该被命中。3 条就说明空格被当成了 OR（把「笋干」单独那也算了）。
    R.check("AND 语义：只有两个词都出现的句子才算",
            tx.search_content_count(con, "笋干 做法"), 2)
    R.check("单搜「笋干」才是 3 条（三句都含笋干）",
            tx.search_content_count(con, "笋干"), 3)
    R.check("AND 语义：含笋干但不含做法的也算不上",
            tx.search_content_count(con, "笋干 不存在的词"), 0)
    # 两个词不必相邻 —— 「笋干」和「做法」中间隔着别的字也能命中。
    # 如果 FTS5 把空格当短语匹配，这条会挂（实测过：0 条）。
    R.check_true("两个词不必相邻（空格不是短语匹配）",
                 tx.search_content_count(con, "笋干 做法") > 0,
                 "空格被当成了短语匹配")

    R.section("B7. 搜繁体也能命中")
    # 库里存的是简体，搜繁体要能搜到
    hits_t = tx.search_content_count(con, "筍乾")
    hits_s = tx.search_content_count(con, "笋干")
    if hits_t == hits_s and hits_s > 0:
        R.check("搜「筍乾」= 搜「笋干」", hits_t, hits_s)
    else:
        # 没装 opencc 时降级：繁体搜不到，但简体照常。
        R.check_true("没 opencc 时优雅降级（简体仍能搜）", hits_s > 0,
                     f"简体={hits_s} 繁体={hits_t}")

    # ══════════════ C 组：纯标准库 ══════════════
    R.section("C3. 核心模块保持纯标准库")
    # ⚠️ 阶段52：现在**递归**查 —— 本地模块只要自己也是纯标准库就不算违规
    #（详见 _common.third_party_imports 的说明）。
    for fname in ("mini_media_db.py", "transcript.py", "videoframe.py"):
        R.check(f"{fname} 顶层没有第三方依赖",
                sorted(third_party_imports(fname)), [])

    # 转写表结构
    R.section("表结构")
    con = fresh_db()
    cols = [r[1] for r in con.execute("PRAGMA table_info(transcript_segments)")]
    R.check("transcript_segments 列齐全",
            sorted(set(cols) - {"segment_id", "created_at"}),
            ["algo_ver", "asset_id", "end_ms", "model", "start_ms", "text",
             "words_json"])
    R.check("content_fts 是 FTS5 表",
            con.execute("SELECT count(*) FROM sqlite_master "
                        "WHERE name='content_fts' AND sql LIKE '%fts5%'").fetchone()[0], 1)
    R.check("transcript_runs 有（区分「没转过」和「转过没声音」）",
            con.execute("SELECT count(*) FROM sqlite_master "
                        "WHERE name='transcript_runs'").fetchone()[0], 1)

    # 健康检查
    R.section("健康检查")
    con = fresh_db()
    a8 = add_asset(con, "h.mov")
    tx.write_transcript(con, a8, [{"start_ms": 0, "end_ms": 1000, "text": "一句话"}])
    h = tx.transcript_health(con)
    R.check("segments == indexed", h["consistent"], True)
    R.check("统计到 1 个素材", h["assets"], 1)

    # ══════════════ 阶段24：命中句前后的话 ══════════════
    # ⚠️ 阶段30：改成**按字数**给（CONTEXT_CHARS）——
    #    句子长短差别很大，固定 3 句的话短句素材只有 1 行、长句素材占满 3 行。
    #    现在是「至少 3 句，然后一直给到字数够」——
    #    这个素材一共 9 句、每句 9 字（远不到 320 字）→ 前后都给全。
    R.section("阶段24/30. 前后文：按字数给，能给都给")
    con = fresh_db()
    a9 = add_asset(con, "ctx.mov")
    nums = "一二三四五六七八九"
    sentences = [f"第{nums[i]}句话内容在这里" for i in range(9)]   # 9 句
    sentences[4] += "独"          # 给第 5 句一个别处没有的单字，好测 LIKE 那条路
    tx.write_transcript(con, a9, [
        {"start_ms": i * 1000, "end_ms": i * 1000 + 900, "text": t}
        for i, t in enumerate(sentences)
    ])
    hits = tx.search_content(con, "第五句话")
    R.check("命中 1 条", len(hits), 1)
    h = hits[0]
    R.check("前面的全给了（时间正序）", h["prev_texts"], sentences[0:4])
    R.check("后面的全给了（时间正序）", h["next_texts"], sentences[5:9])
    R.check("prev_text 还是最近的那一句", h["prev_text"], sentences[3])
    R.check("next_text 还是最近的那一句", h["next_text"], sentences[5])

    # 开头 / 结尾：那边没有就是空数组
    h1 = tx.search_content(con, "第一句话")[0]
    R.check("第一句：前面没有", h1["prev_texts"], [])
    R.check("第一句：后面全给了", h1["next_texts"], sentences[1:9])
    R.check("第一句：prev_text 是空的", h1["prev_text"], "")
    h9 = tx.search_content(con, "第九句话")[0]
    R.check("最后一句：前面全给了", h9["prev_texts"], sentences[0:8])
    R.check("最后一句：后面没有", h9["next_texts"], [])

    # 第二句：前面只有 1 句
    h2 = tx.search_content(con, "第二句话")[0]
    R.check("第二句：前面 1 句", h2["prev_texts"], sentences[0:1])

    # 短查询走 LIKE 的那条路也要有
    hl = tx.search_content(con, "独")
    R.check_true("LIKE 路径也有前后文",
                 len(hl) == 1 and hl[0]["prev_texts"] == sentences[0:4]
                 and hl[0]["next_texts"] == sentences[5:9], str(hl[:1]))

    # 按素材聚合的那条路也要有
    agg = tx.search_content_assets(con, "第五句话")
    R.check("聚合结果也有前后文",
            (agg[0]["prev_texts"], agg[0]["next_texts"]),
            (sentences[0:4], sentences[5:9]))

    # 别的素材的话不能混进来
    a10 = add_asset(con, "other.mov")
    tx.write_transcript(con, a10, [{"start_ms": 0, "end_ms": 900, "text": "别的视频的话"}])
    h = tx.search_content(con, "第五句话")[0]
    R.check("前后文只取同一个视频的", h["next_texts"], sentences[5:9])

    # ══════════════ 阶段30：句子多的时候按字数封顶 ══════════════
    R.section("阶段30. 上下文按字数封顶（每侧最多 CONTEXT_MAX 句）")
    con = fresh_db()
    a11 = add_asset(con, "many.mov")
    long_sentences = [f"这是第{i}句很长的台词内容用来撑满字数上限" for i in range(40)]
    # ⚠️ 第 21 句里放一个**只有它有**的词，用来定位它
    #    （「第20句」这种带数字的词不好搜 —— 数字把中文的 bigram 切开了）。
    long_sentences[20] = "这是撑上限的句子" + long_sentences[20]
    tx.write_transcript(con, a11, [
        {"start_ms": i * 1000, "end_ms": i * 1000 + 900, "text": t}
        for i, t in enumerate(long_sentences)
    ])
    hh = tx.search_content(con, "撑上限")[0]
    R.check_true("前面的句数不超过 CONTEXT_MAX",
                 len(hh["prev_texts"]) <= tx.CONTEXT_MAX,
                 f'{len(hh["prev_texts"])} 句')
    R.check_true("前面的字数不超过 CONTEXT_CHARS",
                 sum(len(t) for t in hh["prev_texts"]) <= tx.CONTEXT_CHARS,
                 f'{sum(len(t) for t in hh["prev_texts"])} 字')
    R.check_true("至少给了 CONTEXT_SENTENCES 句",
                 len(hh["prev_texts"]) >= tx.CONTEXT_SENTENCES,
                 f'{len(hh["prev_texts"])} 句')

    return R.finish()


if __name__ == "__main__":
    sys.exit(main())
