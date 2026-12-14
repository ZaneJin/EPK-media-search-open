#!/usr/bin/env python3
"""阶段11：语音转写结果的存储与检索。

这个模块负责三件事：
  1. 建表（transcript_segments + content_fts）
  2. 把一段转写结果写进库
  3. 搜一句话，列出命中的素材和「在第几秒」

**只依赖标准库** —— 和 mini_media_db.py 一样的纪律。
模型推理在另一个 venv 里跑（asr_worker.py），这个模块只管数据。

和阶段4a（文件名搜索）的关键区别：
    assets_fts      一个素材一条（rowid = asset_id）
    content_fts     一个**句子**一条（rowid = segment_id）
所以转写文本**不能**塞进 assets_fts —— 那会把「一素材一命中」的语义搞坏。
"""
from __future__ import annotations

import json
import re
import sqlite3
from typing import Any, Iterable

# 阶段52：「哪些文件算视频」的 SQL 片段收拢到一处（videomatch 纯标准库，
# 不违反本模块「纯标准库、不依赖派生数据层」的纪律 —— 见 videomatch 的说明）。
from videomatch import video_ext_sql

# 转写用的算法版本。改了解码参数（比如幻觉阈值）就 +1，
# 旧记录会自动失效重跑 —— 靠 transcript_segments.algo_ver 比对。
ALGO_VER = 1

# 默认的模型标识。写进每一行记录，换模型了能看出来该重跑。
DEFAULT_MODEL = "whisper-large-v3-turbo"

# 阶段24：搜索结果里，命中句前后各带几句完整的话。
CONTEXT_SENTENCES = 3
# 阶段30：上下文给多少**字**。
#
# 为什么要按字数而不是按句数：
#   句子的长短差别很大 —— 真库实测 p50=6 字、p99=47 字、最长 300 字。
#   「前后各 3 句」在长句的素材里占满 3 行，在短句的素材里只有 1 行 ——
#   用户看到的就是「有些行信息很少、有些行满满当当」。
#
# 所以改成按**字数**给：先给够 CONTEXT_SENTENCES 句（阶段24 的保证），
# 再一直给到 CONTEXT_CHARS 字为止（每侧最多 CONTEXT_MAX 句）。
# 前端那个框只有 3 行（约 230 字），装不下的由前端**整句**去掉。
CONTEXT_CHARS = 320
CONTEXT_MAX = 20

# 阶段53：点缩略图时，往回退**一句**的最大间隔（毫秒）。
#
# 为什么往回退一句：命中的是词（可能是句子的后半截），
# 直接跳到那个词的位置，只听得见半句话 —— 用户要判断
# 「模型这句转写对不对」，得听见**整句**才有意义。
#
# 为什么还有个上限：上一句离得太远（中间是一大段没人说话）→
# 退回去只是让人干等，不如停在这句自己的开头。
#
# 实测（2026-12-12，新项目 8409 个句间间隔）：
#   中位数 1.7 秒、90% 分位 4.3 秒、95% 分位 6.2 秒；
#   5 秒以内占 92.4% —— 「5 秒」刚好把「连续说话」
#   和「中间歇了一口气」分开。
PREV_SENTENCE_MAX_GAP_MS = 5000

# 中文区间（跟 mini_media_db 保持一致）。
# ⚠️ 方括号不能漏：写成 r"一-鿿" 会被当成**字面字符**「一」「-」「鿿」，
#    不是字符类 —— 切词会整个失效（实测：切出来还是整句）。
_CJK = r"[㐀-鿿]"
_CJK_RUN_RE = re.compile(_CJK + r"+")
# 其它那段不能用 [\w]+ —— Python 的 \w 同样匹配汉字，
# 于是「2024年风景」会被整块吞掉，中文部分拿不到 2-gram。
_TOKEN_RE = re.compile(_CJK + r"+|[^\W㐀-鿿]+")

SCHEMA_SQL = """
-- 阶段11：转写句子。一句话一行，带它在视频里的起止位置。
CREATE TABLE IF NOT EXISTS transcript_segments (
  segment_id  INTEGER PRIMARY KEY AUTOINCREMENT,
  asset_id    INTEGER NOT NULL REFERENCES assets(asset_id) ON DELETE CASCADE,
  start_ms    INTEGER NOT NULL,      -- 这句话的开始位置（毫秒）
  end_ms      INTEGER NOT NULL,      -- 结束位置（毫秒）
  text        TEXT    NOT NULL,      -- 这句话的内容（已转简体）
  words_json  TEXT,                  -- 词级时间戳（JSON 数组），用来定位到词
  model       TEXT    NOT NULL,      -- 用哪个模型转的
  algo_ver    INTEGER NOT NULL,      -- 转写算法版本；改规则就 +1
  created_at  TEXT    NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_ts_asset ON transcript_segments(asset_id);

-- 阶段11：转写内容的全文索引。
-- 单列 text（不像 assets_fts 要 path/path_rev/tags 三列）——
-- 说话是顺着说的，没有「反着说」这回事。
-- rowid 对齐 segment_id：FTS5 的 WHERE 也会被分词，删只能靠 rowid 定位。
CREATE VIRTUAL TABLE IF NOT EXISTS content_fts USING fts5(text);

-- 阶段11：「这个素材我们看过，结果是没有声音」。
--
-- **为什么必须有这张表**：光看 transcript_segments 分不清两种状态 ——
--   「还没转过」 和 「转过，但里面没人说话」
-- 两者都是 0 行。不记下来的话，每次重跑都会把**所有**无人声的素材
-- 重新抽一遍音轨、跑一遍 VAD（实测：8 个素材重跑仍要处理 3 个）。
-- 一批航拍素材上千个，每次重跑白烧几十分钟。
--
-- 记的是「用哪个模型、哪个算法版本看的」，所以换模型/改参数时
-- 这些记录自动失效，会被重新看一遍 —— 和 transcript_segments 同一套失效逻辑。
CREATE TABLE IF NOT EXISTS transcript_runs (
  asset_id   INTEGER PRIMARY KEY REFERENCES assets(asset_id) ON DELETE CASCADE,
  sha256     TEXT    NOT NULL,   -- 看的时候文件是什么内容
  model      TEXT    NOT NULL,
  algo_ver   INTEGER NOT NULL,
  has_speech INTEGER NOT NULL,   -- 0 = 看过，没人说话
  seg_count  INTEGER NOT NULL,   -- 切出几句话（0 就是没说话）
  created_at TEXT    NOT NULL DEFAULT (datetime('now'))
);
"""


# ---------- 切词 ----------

def fts_tokens_2gram(text: str) -> str:
    """把中文切成 2-gram，空格分隔，给 FTS5 吃。

    **为什么不能直接用阶段4a 的 fts_tokens()**：
    那个函数会存**单字**（`chunks += list(token)`）。
    文件名短，单字噪音可控；但转写文本动辄几百字，
    存单字会让「笋」这种查询命中一切，bm25 分数几乎失去区分度。

    所以这里只出 2-gram，不出单字、不出原文。

    为什么必须切：FTS5 默认分词器（unicode61）把整句中文当成**一个** token。
        存「笋干已经被彻底风干水分」→ 切出来就一个 token
        → MATCH "笋干" 命中 0 条
    切成 2-gram 之后：
        存「笋干 干已 已被 经被 被彻 彻底 底风 风干 干水 水分」
        → MATCH "笋干" 命中 1 条 ✅
    """
    chunks: list[str] = []
    for token in _TOKEN_RE.findall(text):
        if _CJK_RUN_RE.fullmatch(token):
            chunks += [token[i:i + 2] for i in range(len(token) - 1)]
        else:
            # 非中文（英文/数字）原样保留 —— 英文词不需要切 2-gram。
            chunks.append(token)
    return " ".join(chunks)


def fts_query(text: str) -> str:
    """把用户查询转成 FTS5 的 MATCH 表达式。

    ⚠️ **多词之间必须是 AND，不能用空格**：
    FTS5 里空格是分词符，`"笋干 做法"` 会被当成「短语匹配」
    （笋干紧挨着做法）而不是「两个词都出现」。

    直接复用阶段4a 的写法（mini_media_db.fts_query），
    避免两套查询语义不一致。

    **查询也转简体**（验收标准 B7）：
    库里存的是简体，但用户可能打繁体（「筍干」）。
    转一下就能搜到 —— 不转就搜不到。
    """
    text = to_simplified(text)
    terms: list[str] = []
    for token in _TOKEN_RE.findall(text):
        if len(token) > 2 and _CJK_RUN_RE.fullmatch(token):
            token = " ".join(token[i:i + 2] for i in range(len(token) - 1))
        terms.append('"' + token.replace('"', '""') + '"')
    if not terms:
        raise ValueError("empty_search_query")
    return " AND ".join(terms)


def is_too_short_for_fts(text: str) -> bool:
    """这个查询短到 FTS 索引里根本没有对应的 token 吗。

    ⚠️ **为什么需要它**：索引里只存 2-gram，没有单字。
    所以搜单个汉字（「好」）在 FTS 里命中 0 条 —— 不是「没有」，
    是**索引里压根没有那个 token**。

    加单字进索引会毁了 bm25 的区分度（见 fts_tokens_2gram 的说明），
    所以不那样做，而是让调用方对短查询退回 `LIKE` 全文扫描。
    LIKE 精确、无歧义，而且短查询本来就少见。
    """
    tokens = [t for t in _TOKEN_RE.findall(text) if t.strip()]
    if not tokens:
        return True
    # 全部都是单个汉字 → FTS 索引里没有
    return all(len(t) == 1 and _CJK_RUN_RE.fullmatch(t) for t in tokens)


# 繁简转换器。懒加载 + 可选：
#   - 核心模块要保持**纯标准库**（验收标准 C3），所以不能硬依赖 opencc；
#   - 但没有它就搜不到繁体查询（B7）。
# 没装就退化成原样 —— 简体查询照常工作，只是繁体查询搜不到。
_SIMPLIFIER = None


def to_simplified(text: str) -> str:
    """繁体 → 简体。

    为什么需要：库里存的是简体（asr_worker 转过了），
    但用户可能打繁体。用户搜「筍干」而库里是「笋干」就搜不到。

    为什么用「查询端转」而不是「库里存两列」：
    opencc 的 s2t 有歧义 ——「干」会转成「幹」（干活）而不是「乾」（干燥）。
    存两列繁体 token 的话，「筍乾」和「笋干」对不上，繁体查询照样搜不到。
    而 t2s（繁体→简体）是**单值**的，转完再搜不会有歧义。
    """
    global _SIMPLIFIER
    if _SIMPLIFIER is None:
        try:
            from opencc import OpenCC
            _SIMPLIFIER = OpenCC("t2s").convert
        except Exception:
            _SIMPLIFIER = lambda s: s
    return _SIMPLIFIER(text)


# ---------- 建表 / 迁移 ----------

def ensure_transcript_schema(con: sqlite3.Connection) -> None:
    """确保转写相关的表存在。

    和 mini_media_db 的 ensure_*_schema 一个套路：
    CREATE TABLE IF NOT EXISTS 对老库不起作用时，用 ALTER 补列。
    """
    con.executescript(SCHEMA_SQL)
    have = {r[1] for r in con.execute("PRAGMA table_info(transcript_segments)")}
    for name in ("words_json", "model", "algo_ver"):
        if name in have:
            continue
        if name == "words_json":
            con.execute("ALTER TABLE transcript_segments ADD COLUMN words_json TEXT")
        elif name == "model":
            con.execute("ALTER TABLE transcript_segments ADD COLUMN model TEXT NOT NULL DEFAULT ''")
        else:
            con.execute("ALTER TABLE transcript_segments ADD COLUMN algo_ver INTEGER NOT NULL DEFAULT 1")


# ---------- 写入 ----------

def write_transcript(con: sqlite3.Connection, asset_id: int,
                     segments: Iterable[dict[str, Any]],
                     *, sha256: str = "",
                     model: str = DEFAULT_MODEL,
                     algo_ver: int = ALGO_VER) -> int:
    """把一个素材的转写结果写进库。返回写入的句子数。

    **先删后插**（幂等）：
    重跑同一个素材不会产生重复行 —— 这对应验收标准 A5。

    ⚠️ **繁简转换不在这里做**：转换在 asr_worker.py 里做完了
    （那边是模型边界，唯一能装第三方库的地方）。
    本模块要保持纯标准库（验收标准 C3）。

    segments 每项的字段：
        {"start_ms": int, "end_ms": int, "text": str,
         "words": [{"start": 秒, "end": 秒, "word": str}, ...]}
    words 是词级时间戳（秒），会转成毫秒存进 words_json。
    """
    segments = list(segments)
    if not segments:
        # 没有句子 → 把这个素材的旧记录清掉（内容变了导致转写结果为空）。
        delete_transcript(con, asset_id)
        record_run(con, asset_id, has_speech=False, seg_count=0,
                   sha256=sha256, model=model, algo_ver=algo_ver)
        return 0

    # ⚠️ **顺序很重要**：必须先删 FTS 行、再删正文行。
    # 反过来的话，删正文时子查询已经查不到 segment_id 了，
    # FTS 里的旧行会留下来 —— 重跑一次索引就多一份（实测：写两遍索引从 2 变 4）。
    delete_transcript(con, asset_id)

    written = 0
    for seg in segments:
        text = str(seg.get("text") or "").strip()
        if not text:
            continue
        start_ms = int(round(float(seg.get("start_ms") or 0)))
        end_ms = int(round(float(seg.get("end_ms") or 0)))
        words = _normalize_words(seg.get("words") or [])

        cur = con.execute(
            "INSERT INTO transcript_segments"
            "(asset_id, start_ms, end_ms, text, words_json, model, algo_ver) "
            "VALUES(?,?,?,?,?,?,?)",
            (asset_id, start_ms, end_ms, text,
             json.dumps(words, ensure_ascii=False) if words else None,
             model, algo_ver),
        )
        segment_id = int(cur.lastrowid)
        con.execute(
            "INSERT INTO content_fts(rowid, text) VALUES(?,?)",
            (segment_id, fts_tokens_2gram(text)),
        )
        written += 1

    record_run(con, asset_id, has_speech=written > 0, seg_count=written,
               sha256=sha256, model=model, algo_ver=algo_ver)
    return written


def record_run(con: sqlite3.Connection, asset_id: int, *, has_speech: bool,
               seg_count: int, sha256: str = "",
               model: str = DEFAULT_MODEL,
               algo_ver: int = ALGO_VER) -> None:
    """记一笔「这个素材看过了」。

    ⚠️ **这是幂等性的关键**：
    光靠 transcript_segments 分不清「还没转过」和「转过但没人说话」——
    两者都是 0 行。不记的话，每次重跑都会把所有无人声素材重新处理一遍。
    """
    con.execute(
        "INSERT INTO transcript_runs(asset_id, sha256, model, algo_ver, "
        "                           has_speech, seg_count) VALUES(?,?,?,?,?,?) "
        "ON CONFLICT(asset_id) DO UPDATE SET "
        "  sha256=excluded.sha256, model=excluded.model, "
        "  algo_ver=excluded.algo_ver, has_speech=excluded.has_speech, "
        "  seg_count=excluded.seg_count, created_at=datetime('now')",
        (asset_id, sha256, model, algo_ver, 1 if has_speech else 0, seg_count),
    )


def processed_asset_ids(con: sqlite3.Connection, *, model: str = DEFAULT_MODEL,
                        algo_ver: int = ALGO_VER) -> set[int]:
    """已经处理过（不管有没有声音）的素材 id。

    给 asr_pipeline.plan 用：这些不该再跑一遍。
    """
    rows = con.execute(
        "SELECT asset_id FROM transcript_runs WHERE model=? AND algo_ver=?",
        (model, algo_ver),
    ).fetchall()
    return {int(r[0]) for r in rows}


def forget(con: sqlite3.Connection, asset_id: int) -> None:
    """抹掉一个素材的「看过了」标记（内容变了要重跑时用）。"""
    con.execute("DELETE FROM transcript_runs WHERE asset_id=?", (asset_id,))


def _normalize_words(words: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """把词级时间戳整理成统一的形状。

    输入的时间单位是**秒**（whisper 的原始输出），这里转成毫秒存 ——
    毫秒精度能保住 whisper 的 10ms 级定位能力。

    ⚠️ 这里**不做**繁简转换：转换在 asr_worker.py 里做完了
    （那边能装第三方库，本模块要保持纯标准库）。
    """
    out: list[dict[str, Any]] = []
    for w in words:
        text = str(w.get("word") or "").strip()
        if not text:
            continue
        out.append({
            "start_ms": int(round(float(w.get("start") or 0) * 1000)),
            "end_ms": int(round(float(w.get("end") or 0) * 1000)),
            "word": text,
        })
    return out


def delete_transcript(con: sqlite3.Connection, asset_id: int) -> int:
    """删掉一个素材的转写记录。返回删掉的句子数。"""
    rows = con.execute(
        "SELECT segment_id FROM transcript_segments WHERE asset_id=?", (asset_id,)
    ).fetchall()
    for (segment_id,) in rows:
        con.execute("DELETE FROM content_fts WHERE rowid=?", (segment_id,))
    cur = con.execute("DELETE FROM transcript_segments WHERE asset_id=?", (asset_id,))
    return cur.rowcount


# ---------- 检索 ----------

def _content_order_by(sort: str, default: str) -> str:
    """内容搜索的 ORDER BY 片段。

    跟 mini_media_db 的 _order_by 用**同一套关键字**，
    但表别名不一样 —— 这里的内容搜索里 assets 的别名也是 `a`，
    所以片段长得一样。

    default:
        「相关度」的排法。FTS 路径是 bm25 分数（score）；
        LIKE 路径没有 bm25，只能按修改时间倒序（见 _search_content_like）。

    ⚠️ **shot_date 可能是 NULL**（认不出拍摄日期）——
       NULL 永远排最后（跟 /api/search 的 `a.shot_date IS NULL, ...` 一致）。
    """
    if sort == "mtime_desc":
        return "ORDER BY a.mtime DESC, ts.asset_id, ts.start_ms"
    if sort == "mtime_asc":
        return "ORDER BY a.mtime ASC, ts.asset_id, ts.start_ms"
    if sort == "shot_desc":
        return ("ORDER BY a.shot_date IS NULL, a.shot_date DESC, "
                "ts.asset_id, ts.start_ms")
    if sort == "shot_asc":
        return ("ORDER BY a.shot_date IS NULL, a.shot_date ASC, "
                "ts.asset_id, ts.start_ms")
    if sort == "size_desc":
        return "ORDER BY a.size_bytes DESC, ts.asset_id, ts.start_ms"
    if sort == "size_asc":
        return "ORDER BY a.size_bytes ASC, ts.asset_id, ts.start_ms"
    return f"ORDER BY {default}"


def search_content(con: sqlite3.Connection, query: str, *,
                   limit: int | None = 50,
                   offset: int = 0,
                   where_extra: str = "",
                   params_extra: Iterable[Any] = (),
                   sort: str = "relevance") -> list[dict[str, Any]]:
    """搜一句话，返回命中的句子（含在第几秒）。

    返回的每一项：
        {"asset_id", "path", "start_ms", "end_ms", "text", "score",
         "words": [...], "hit_word": {"start_ms","end_ms","word"} | None}

    **命中类型**：命中的是「说的内容」，不是文件名 —— 所以这里查的是
    content_fts，不是 assets_fts。

    ⚠️ **bm25() 只能在最外层直接查**：
    放进 GROUP BY 聚合或子查询里 FTS5 会直接报错
    「unable to use function bm25 in the requested context」。

    **排序**：bm25 返回负数，越负 = 越相关。所以 ORDER BY score（升序）。

    where_extra / params_extra:
        额外的筛选条件（SQL 片段 + 参数）—— 阶段29。
        ⚠️ 片段里的表别名固定是 **a**（assets），
           跟本函数的 FROM 子句（`JOIN assets a`）对得上，
           所以能直接用 mini_media_db.filter_sql() 的输出。
        ⚠️ **参数顺序**：MATCH 的参数必须在筛选参数**前面**
           （跟 SQL 里 ? 的出现顺序一致）。插到前面的话，
           筛选的值会被当成 MATCH 表达式送进去，报「fts5: syntax error」
           （vision.py 里踩过同一个坑）。

    sort:
        relevance（默认）/ mtime_desc / mtime_asc / shot_desc / shot_asc /
        size_desc / size_asc。跟 /api/search 用同一套关键字。

    limit=None = 不限条数。**注意不能用 `LIMIT ?` 传 None** ——
    SQLite 会报「datatype mismatch」（实测），所以这里拼 SQL。
    """
    q = (query or "").strip()
    if not q:
        return []

    # ⚠️ 单个汉字的查询在 FTS 索引里**注定是 0 条**（索引只存 2-gram）。
    # 退回 LIKE 全文扫描 —— 精确、无歧义，而且短查询本来就少见。
    # 见 is_too_short_for_fts 的说明。
    if is_too_short_for_fts(q):
        return _search_content_like(con, q, limit=limit, offset=offset,
                                    where_extra=where_extra,
                                    params_extra=params_extra, sort=sort)

    try:
        match = fts_query(q)
    except ValueError:
        return []

    extra_where = f" AND ({where_extra})" if where_extra else ""
    order_by = _content_order_by(sort, "score, ts.asset_id, ts.start_ms")
    sql = """
    SELECT ts.asset_id, ts.start_ms, ts.end_ms, ts.text, ts.words_json,
           a.path, a.sha256, a.size_bytes, a.mtime, a.shot_date,
           bm25(content_fts) AS score,
           -- 前后文：用**相关子查询**，不能用 LAG() 窗口函数。
           --
           -- ⚠️ LAG() 是在**命中结果集**上开的，不是在全量句子上开的。
           -- 同一个视频命中了第 1 句和第 5 句时，LAG 会把它们当成相邻两行 ——
           -- 第 5 句的「上一句」会拿到第 1 句，而不是真正挨着的第 4 句。
           -- 实测：命中第 3 句时 LAG 给的是 NULL（它在结果集里排第一）。
           (SELECT p.text FROM transcript_segments p
             WHERE p.asset_id = ts.asset_id AND p.start_ms < ts.start_ms
             ORDER BY p.start_ms DESC LIMIT 1) AS prev_text,
           (SELECT n.text FROM transcript_segments n
             WHERE n.asset_id = ts.asset_id AND n.start_ms > ts.start_ms
             ORDER BY n.start_ms ASC LIMIT 1) AS next_text
    FROM content_fts f
    JOIN transcript_segments ts ON ts.segment_id = f.rowid
    JOIN assets a ON a.asset_id = ts.asset_id
    WHERE content_fts MATCH ?""" + extra_where + """
    """ + order_by + """
    """
    params: list[Any] = [match]
    # ⚠️ 筛选参数**追加在 MATCH 后面** —— 顺序必须跟 SQL 里 ? 出现的顺序一致。
    params.extend(params_extra)
    if limit is not None:
        sql += " LIMIT ? OFFSET ?"
        params += [int(limit), int(offset)]
    rows = con.execute(sql, params).fetchall()

    out: list[dict[str, Any]] = []
    for r in rows:
        words = _load_words(r["words_json"])
        out.append({
            "asset_id": r["asset_id"],
            "path": r["path"],
            "sha256": r["sha256"],
            "size_bytes": r["size_bytes"],
            "mtime": r["mtime"],
            "shot_date": r["shot_date"],
            "start_ms": r["start_ms"],
            "end_ms": r["end_ms"],
            "text": r["text"],
            "score": float(r["score"]),
            "words": words,
            "hit_word": _locate_hit_word(words, q),
            "prev_text": r["prev_text"] or "",
            "next_text": r["next_text"] or "",
            # ⚠️ 帧序号**只在这里算一次**（下面那个辅助函数），
            # 不在 SQL 里再写一份 json_extract 的版本 ——
            # 同一件事两处实现，改一处漏一处（这个坑踩过）。
            "frame_idx": nearest_frame_idx(con, r["asset_id"], r["start_ms"]),
        })
    return add_context_texts(con, out)


def _search_content_like(con: sqlite3.Connection, query: str, *,
                         limit: int | None = 50,
                         offset: int = 0,
                         where_extra: str = "",
                         params_extra: Iterable[Any] = (),
                         sort: str = "relevance") -> list[dict[str, Any]]:
    """短查询的退路：LIKE 全文扫描。

    **什么时候用**：查询里全是单个汉字（比如搜「好」）。
    FTS 索引里只有 2-gram，`MATCH "好"` 命中 0 条 ——
    不是「没说过」，是「索引里没这个 token」。这两件事对用户完全不同。

    为什么不用 FTS5 的 prefix 查询（`"好"*`）：
    prefix 只能匹配**以该字开头**的 2-gram，「非常好」里的「好」匹配不到。
    转写文本量不大（一个视频几十句），LIKE 扫描完全够用，而且结果精确。

    代价：没有 bm25 相关度排序，也没有 TITLE 列可给权重。
    短查询的用户预期本来就模糊（就一个字），按时间倒序返回即可。

    where_extra / params_extra / sort:
        跟 search_content 一样（阶段29）。
        ⚠️ 这里**没有 bm25 分数**，所以「相关度」退化成按修改时间倒序
           —— 这是既有行为，不是阶段29 改的。
    """
    like = f"%{query}%"
    extra_where = f" AND ({where_extra})" if where_extra else ""
    order_by = _content_order_by(sort, "a.mtime DESC, ts.asset_id, ts.start_ms")
    sql = """
    SELECT ts.asset_id, ts.start_ms, ts.end_ms, ts.text, ts.words_json,
           a.path, a.sha256, a.size_bytes, a.mtime, a.shot_date,
           0.0 AS score,
           (SELECT p.text FROM transcript_segments p
             WHERE p.asset_id = ts.asset_id AND p.start_ms < ts.start_ms
             ORDER BY p.start_ms DESC LIMIT 1) AS prev_text,
           (SELECT n.text FROM transcript_segments n
             WHERE n.asset_id = ts.asset_id AND n.start_ms > ts.start_ms
             ORDER BY n.start_ms ASC LIMIT 1) AS next_text
    FROM transcript_segments ts
    JOIN assets a ON a.asset_id = ts.asset_id
    WHERE ts.text LIKE ?""" + extra_where + """
    """ + order_by + """
    """
    params: list[Any] = [like]
    params.extend(params_extra)
    if limit is not None:
        sql += " LIMIT ? OFFSET ?"
        params += [int(limit), int(offset)]
    rows = con.execute(sql, params).fetchall()

    out: list[dict[str, Any]] = []
    for r in rows:
        words = _load_words(r["words_json"])
        out.append({
            "asset_id": r["asset_id"],
            "path": r["path"],
            "sha256": r["sha256"],
            "size_bytes": r["size_bytes"],
            "mtime": r["mtime"],
            "shot_date": r["shot_date"],
            "start_ms": r["start_ms"],
            "end_ms": r["end_ms"],
            "text": r["text"],
            "score": 0.0,
            "words": words,
            "hit_word": _locate_hit_word(words, query),
            "prev_text": r["prev_text"] or "",
            "next_text": r["next_text"] or "",
            "frame_idx": nearest_frame_idx(con, r["asset_id"], r["start_ms"]),
        })
    return add_context_texts(con, out)


def search_content_count(con: sqlite3.Connection, query: str, *,
                        where_extra: str = "",
                        params_extra: Iterable[Any] = ()) -> int:
    """命中的**句子**总数（不受分页影响）。

    注意这是句子数不是素材数 —— 一个素材里说了三次就是 3。

    where_extra / params_extra:
        额外的筛选条件（阶段29）。
        ⚠️ **总数必须跟着筛** —— 不筛的话，界面上「找到 N 个文件」
           会跟实际列出来的对不上（列表筛了、总数没筛）。
    """
    q = (query or "").strip()
    if not q:
        return 0
    extra_where = f" AND ({where_extra})" if where_extra else ""
    # 和 search_content 走**同一套**判定 —— 不一致的话
    # 会出现「列表有结果但总数显示 0」这种自相矛盾的界面。
    if is_too_short_for_fts(q):
        return int(con.execute(
            "SELECT count(*) FROM transcript_segments ts "
            "JOIN assets a ON a.asset_id = ts.asset_id "
            "WHERE ts.text LIKE ?" + extra_where,
            [f"%{q}%", *params_extra]).fetchone()[0])
    try:
        match = fts_query(q)
    except ValueError:
        return 0
    # ⚠️ 要 JOIN assets 才能按目录筛（原来只查 content_fts 一张表）。
    #    content_fts 的 rowid 对齐 segment_id。
    return int(con.execute(
        "SELECT count(*) FROM content_fts f "
        "JOIN transcript_segments ts ON ts.segment_id = f.rowid "
        "JOIN assets a ON a.asset_id = ts.asset_id "
        "WHERE content_fts MATCH ?" + extra_where,
        [match, *params_extra]).fetchone()[0])


def search_content_assets(con: sqlite3.Connection, query: str,
                          *, limit: int = 50,
                          offset: int = 0,
                          where_extra: str = "",
                          params_extra: Iterable[Any] = (),
                          sort: str = "relevance") -> list[dict[str, Any]]:
    """按**素材**聚合的搜索结果（每个素材一行，附带它命中的句子数）。

    素材层面的排序用「该素材最好那条句子的 bm25」——
    一个素材里说了五次「笋干」，它就该排得跟说一次的一样靠前，
    而不是因为命中次数多就被顶到最前面。

    ⚠️ **实现上的坑**：
    `bm25()` 是 FTS5 的特殊函数，**只能在最外层的 SELECT 里直接算**——
    放进 GROUP BY、放进子查询、甚至放进窗口函数的 ORDER BY 里，
    FTS5 都会报「unable to use function bm25 in the requested context」。

    所以这里改成两步：
      1. SQL 查出所有命中的句子（带 bm25 分数）
      2. 在 Python 里按 asset_id 聚合，取分数最好的那条当代表
    句子数量级不大（一个视频几十句），内存聚合完全够。

    where_extra / params_extra / sort:
        跟 search_content 一样（阶段29）。

    offset:
        阶段30 补上 —— 之前 /api/search-content 的 by_asset 分支
        **把 offset 丢了**（接口签名里有，实际不生效）。
        聚合完之后切片，跟句子级一个规矩。

    ⚠️ **SQL 的 ORDER BY 永远保持 score** —— 不能跟着 sort 改：
       聚合时「代表句子」取的是这个素材**第一条**命中
       （_aggregate_by_asset 里 `if aid not in best`），
       所以 SQL 必须按相关度排，否则代表句子会挑错
       （比如按 mtime 排 → 代表句子变成「时间上最后碰到的那句」）。
       要的排序在**聚合完之后**用 Python 重排（见 _sort_aggregated）。
    """
    q = (query or "").strip()
    if not q:
        return []
    # 短查询走 LIKE（跟 search_content 保持同一套判定）。
    if is_too_short_for_fts(q):
        out = _aggregate_by_asset(_search_content_like(
            con, q, limit=None, where_extra=where_extra,
            params_extra=params_extra, sort=sort))
        return _sort_aggregated(out, sort)[offset:offset + limit]

    try:
        match = fts_query(q)
    except ValueError:
        return []

    extra_where = f" AND ({where_extra})" if where_extra else ""
    sql = """
    SELECT ts.asset_id, a.path, a.sha256, a.size_bytes, a.mtime, a.shot_date,
           ts.start_ms, ts.end_ms, ts.text, ts.words_json,
           bm25(content_fts) AS score,
           (SELECT p.text FROM transcript_segments p
             WHERE p.asset_id = ts.asset_id AND p.start_ms < ts.start_ms
             ORDER BY p.start_ms DESC LIMIT 1) AS prev_text,
           (SELECT n.text FROM transcript_segments n
             WHERE n.asset_id = ts.asset_id AND n.start_ms > ts.start_ms
             ORDER BY n.start_ms ASC LIMIT 1) AS next_text
    FROM content_fts f
    JOIN transcript_segments ts ON ts.segment_id = f.rowid
    JOIN assets a ON a.asset_id = ts.asset_id
    WHERE content_fts MATCH ?""" + extra_where + """
    ORDER BY score, ts.asset_id, ts.start_ms
    """
    rows = con.execute(sql, [match, *params_extra]).fetchall()
    out = _aggregate_by_asset(_finish_hits(con, rows, q))
    return _sort_aggregated(out, sort)[offset:offset + limit]


def _sort_aggregated(items: list[dict[str, Any]], sort: str) -> list[dict[str, Any]]:
    """聚合完之后按要的排序关键字重排（阶段29）。

    ⚠️ 为什么在 Python 里排、而不是在 SQL 里排：
       SQL 的 ORDER BY 决定「哪个句子当这个素材的代表」——
       必须保持按相关度排（见 search_content_assets 的说明）。
       要的排序只能在这之后做。

    ⚠️ **shot_date 认不出来的（None）永远排最后** ——
       跟 /api/search 的 `ORDER BY a.shot_date IS NULL, ...` 一个规矩。
    """
    if sort == "mtime_desc":
        return sorted(items, key=lambda x: -float(x.get("mtime") or 0))
    if sort == "mtime_asc":
        return sorted(items, key=lambda x: float(x.get("mtime") or 0))
    if sort == "size_desc":
        return sorted(items, key=lambda x: -int(x.get("size_bytes") or 0))
    if sort == "size_asc":
        return sorted(items, key=lambda x: int(x.get("size_bytes") or 0))
    if sort == "shot_desc":
        # None 排最后（第一项 1 > 0）；日期倒序用负的序号。
        return sorted(items, key=lambda x: (
            1, 0) if not x.get("shot_date") else (
            0, -int(str(x["shot_date"]).replace("-", ""))))
    if sort == "shot_asc":
        return sorted(items, key=lambda x: (
            1, 0) if not x.get("shot_date") else (
            0, int(str(x["shot_date"]).replace("-", ""))))
    # 相关度：score 是 bm25，越负越相关 → 升序。
    return sorted(items, key=lambda x: x["score"])


def _finish_hits(con: sqlite3.Connection, rows, query: str) -> list[dict[str, Any]]:
    """把 SQL 出来的行补齐成完整的命中结构。

    补三样东西：命中的词、前后文、最靠近的那一帧。
    这三样都要查库，所以在 Python 里补，不塞进 SQL（SQL 会变得没法读）。
    """
    out: list[dict[str, Any]] = []
    for r in rows:
        words = _load_words(r["words_json"])
        out.append({
            "asset_id": r["asset_id"],
            "path": r["path"],
            "sha256": r["sha256"],
            "size_bytes": r["size_bytes"],
            "mtime": r["mtime"],
            "shot_date": r["shot_date"],
            "start_ms": r["start_ms"],
            "end_ms": r["end_ms"],
            "text": r["text"],
            "score": float(r["score"]),
            "words": words,
            "hit_word": _locate_hit_word(words, query),
            "prev_text": r["prev_text"] or "",
            "next_text": r["next_text"] or "",
            "frame_idx": nearest_frame_idx(con, r["asset_id"], r["start_ms"]),
        })
    return add_context_texts(con, out)


def add_context_texts(con: sqlite3.Connection, hits: list[dict[str, Any]],
                      n: int = CONTEXT_SENTENCES,
                      chars: int = CONTEXT_CHARS,
                      max_side: int = CONTEXT_MAX) -> list[dict[str, Any]]:
    """给每条命中补上**前后的对话**（阶段24 / 阶段30）。

    `prev_texts`：时间正序，离命中最近的是**最后一个**。
    `next_texts`：时间正序，离命中最近的是**第一个**。
    原来的 `prev_text` / `next_text`（各一句）保留不动 —— 老调用方还在用。

    ⚠️ 为什么不在 SQL 里用 group_concat 取几句：
       group_concat 的拼接顺序在 SQLite 里**不保证**跟着子查询的 ORDER BY 走，
       前后文顺序错了比少几句更糟。这里整段读出来在 Python 里按位置切，顺序是确定的。

    ⚠️ **阶段30：给多少句按「字数」算，不是固定句数** ——
       句子长短差别太大（真库 p50=6 字、p99=47 字），
       固定 3 句的话短句素材只有 1 行、长句素材占满 3 行，
       每一行显示的信息量差很多。
       现在：至少 n 句（阶段24 的保证），然后一直给到 chars 字（每侧最多 max_side 句）。
       前端那个框只有 3 行，装不下的由前端**整句**去掉（不切半句）。

    同一个素材的命中只读一次它的全部句子（一个视频几十到几千句，够用）。
    """
    if not hits:
        return hits
    by_asset: dict[int, list[dict[str, Any]]] = {}
    for h in hits:
        by_asset.setdefault(int(h["asset_id"]), []).append(h)

    # 帧集 meta 的缓存（同一个素材只解析一次）。
    frames_cache: dict[int, list[dict[str, Any]]] = {}

    for aid, group in by_asset.items():
        rows = con.execute(
            "SELECT start_ms, text FROM transcript_segments WHERE asset_id=? "
            "ORDER BY start_ms", (aid,)).fetchall()
        starts = [int(r[0]) for r in rows]
        texts = [r[1] or "" for r in rows]
        index = {s: i for i, s in enumerate(starts)}
        for h in group:
            i = index.get(int(h["start_ms"]))
            if i is None:
                # 命中句不在句子表里（理论上不会发生）→ 退回 SQL 给的那一句。
                h["prev_texts"] = [h["prev_text"]] if h.get("prev_text") else []
                h["next_texts"] = [h["next_text"]] if h.get("next_text") else []
                _set_landing(con, h, None, aid, frames_cache)
                continue
            # 前半边给 chars/2 字，后半边给 chars/2 字。
            half = max(0, chars // 2)
            prev = _collect_context(texts, range(i - 1, -1, -1), n, half, max_side)
            nxt = _collect_context(texts, range(i + 1, len(texts)), n, half, max_side)
            # prev 要**时间正序**（离命中最近的是最后一个）→ 反过来。
            h["prev_texts"] = list(reversed(prev))
            h["next_texts"] = nxt
            h["prev_text"] = h["prev_texts"][-1] if h["prev_texts"] else ""
            h["next_text"] = h["next_texts"][0] if h["next_texts"] else ""
            # 阶段53：点缩略图 → 跳到**上一句的开头**（听整句用）。
            _set_landing(con, h, starts[i - 1] if i > 0 else None, aid, frames_cache)
    return hits


def _set_landing(con: sqlite3.Connection, h: dict[str, Any],
                 prev_ms: int | None, asset_id: int,
                 frames_cache: dict[int, list[dict[str, Any]]]) -> None:
    """算好「点缩略图跳到哪」这一组字段（阶段53）。

    写进 hit 里：
      prev_start_ms   上一句的开头（没有上一句 = None）
      jump_ms         **实际跳转的位置** —— 上一句的开头；
                     上一句离得太远（> PREV_SENTENCE_MAX_GAP_MS）
                     或压根没有上一句 → 这句自己的开头
      jump_frame_idx  跳转位置对应的那一帧（缩略图用）

    ⚠️ 为什么不用「命中词」的位置当跳转点：
       命中词可能在句子的后半截（「他们就到底这样」|「坐一下」里的「一下」），
       跳到那儿只听得见半句话。
       用户要判断模型转写对不对，得**听见整句**。
    """
    hit_ms = int(h.get("start_ms") or 0)
    jump_ms = hit_ms
    if prev_ms is not None and (hit_ms - int(prev_ms)) <= PREV_SENTENCE_MAX_GAP_MS:
        jump_ms = int(prev_ms)
    h["prev_start_ms"] = int(prev_ms) if prev_ms is not None else None
    h["jump_ms"] = jump_ms
    if jump_ms == hit_ms:
        # 停在这句自己的开头 → 帧就是原来那个（_finish_hits 已经算好了）。
        h["jump_frame_idx"] = h.get("frame_idx")
    else:
        h["jump_frame_idx"] = _frame_idx_at(
            _frames_of(con, asset_id, frames_cache), jump_ms)


def _collect_context(texts: list[str], indices, min_n: int,
                     budget: int, max_side: int) -> list[str]:
    """按「离命中句近的优先」取句子。

    - 至少给 min_n 句（阶段24 的保证：前后各 3 句）
    - 给到字数够 budget 为止
    - 每侧最多 max_side 句
    """
    out: list[str] = []
    total = 0
    for idx in indices:
        if len(out) >= max_side:
            break
        t = texts[idx]
        if len(out) >= min_n and total >= budget:
            break
        out.append(t)
        total += len(t)
    return out


def _aggregate_by_asset(hits: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """把句子级的结果按素材聚合：一个素材一行。

    排序用「该素材最好那条句子的分数」——
    一个素材里说了五次「笋干」，它就该排得跟说一次的一样靠前，
    而不是因为命中次数多被顶到最前面。

    入参是**已经补齐好的命中结构**（`_finish_hits` 的输出）——
    FTS 路径和 LIKE 路径都先走那一步，这里只做聚合。
    写两遍聚合逻辑的话，以后改必然漏一处。
    """
    best: dict[int, dict[str, Any]] = {}
    counts: dict[int, int] = {}
    for h in hits:
        aid = h["asset_id"]
        counts[aid] = counts.get(aid, 0) + 1
        if aid not in best:
            best[aid] = h

    out: list[dict[str, Any]] = []
    for aid, h in best.items():
        item = dict(h)
        item["hit_count"] = counts[aid]
        out.append(item)
    return out


def _context_for(con: sqlite3.Connection, asset_id: int,
                 start_ms: int) -> dict[str, str]:
    """取同一个视频里挨着这句的上一句 / 下一句。

    ⚠️ 用**按时间排序的相关子查询**，不能用 `LAG()` 窗口函数。
    `LAG()` 是在**命中结果集**上开的 —— 同一个视频命中了第 1 句和第 5 句时，
    它会把这两句当成相邻两行，第 5 句的「上一句」会拿到第 1 句而不是第 4 句。
    （实测：命中第 3 句时 LAG 直接给 NULL。）
    """
    prev_row = con.execute(
        "SELECT text FROM transcript_segments WHERE asset_id=? AND start_ms<? "
        "ORDER BY start_ms DESC LIMIT 1", (asset_id, start_ms)).fetchone()
    next_row = con.execute(
        "SELECT text FROM transcript_segments WHERE asset_id=? AND start_ms>? "
        "ORDER BY start_ms ASC LIMIT 1", (asset_id, start_ms)).fetchone()
    return {
        "prev_text": (prev_row[0] if prev_row else "") or "",
        "next_text": (next_row[0] if next_row else "") or "",
    }


def nearest_frame_idx(con: sqlite3.Connection, asset_id: int,
                      start_ms: int) -> int | None:
    """这个素材已有的帧里，**时间最靠近 start_ms** 的那一帧的序号。

    复用扫描时抽好的帧集（阶段10）—— **不为这个功能额外抽帧**。
    没有帧集就返回 None（前端显示占位图）。

    为什么可以复用得这么粗暴：
    阶段10 的抽帧是按视频长度**均匀铺满**的（1 分钟 5 帧、10 分钟 12 帧），
    所以相邻帧最多差十几秒 —— 一句话的画面和最近一帧基本是同一个场景。
    """
    return _frame_idx_at(_frames_of(con, asset_id, {}), start_ms)


def _frames_of(con: sqlite3.Connection, asset_id: int,
               cache: dict[int, list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """这个素材的帧表（帧集 meta.json 里的 frames）。

    cache 让同一个素材的 meta **只解析一次** ——
    一次搜索的几十条命中多半在同一个素材里（按素材聚合时更是全部都是）。
    """
    if asset_id not in cache:
        frames: list[dict[str, Any]] = []
        row = con.execute(
            "SELECT meta_json FROM frame_sets WHERE asset_id=?", (asset_id,)).fetchone()
        if row and row[0]:
            try:
                meta = json.loads(row[0])
            except (ValueError, TypeError):
                meta = {}
            frames = meta.get("frames") or []
        cache[asset_id] = frames
    return cache[asset_id]


def _frame_idx_at(frames: list[dict[str, Any]], start_ms: int) -> int | None:
    """frames 里时间最靠近 start_ms 的那一帧的序号。"""
    if not frames:
        return None
    best = min(frames, key=lambda f: abs(float(f.get("t") or 0) * 1000 - start_ms))
    try:
        return int(best["idx"])
    except (KeyError, TypeError, ValueError):
        return None


def _load_words(words_json: str | None) -> list[dict[str, Any]]:
    if not words_json:
        return []
    try:
        data = json.loads(words_json)
    except (ValueError, TypeError):
        return []
    return data if isinstance(data, list) else []


def _locate_hit_word(words: list[dict[str, Any]], query: str) -> dict[str, Any] | None:
    """在词级时间戳里找出**具体哪个词**命中了查询。

    这是「在第几秒」能精确到 0.5 秒内的原因（验收标准 B3 / F5）。

    做法分两步：
      1. 先找一个**单个词**就包含查询的（「等一下」搜「等一」）
      2. 找不到就把**相邻的词拼起来**再找 ——
         实测 whisper 会把「手机」切成「手」「机」两个词，
         单看哪个词都不含「手机」，拼起来才匹配。
         对应的时间戳就是第一个词的开始 → 最后一个词的结束。

    返回 {"start_ms", "end_ms", "word"}，找不到返回 None
    （调用方退回整句的开头时间）。
    """
    if not words:
        return None
    q = (query or "").strip()
    if not q:
        return None
    # ⚠️ 单字查询要特殊处理：`fts_tokens_2gram("好")` 是**空串**
    #    （一个字切不出 2-gram），直接用它当匹配标准会永远找不到。
    #    单字就直接按字匹配。
    if len(q) == 1:
        for w in words:
            if q in str(w.get("word") or ""):
                return {"start_ms": w["start_ms"], "end_ms": w["end_ms"],
                        "word": q}
        return None
    grams = [g for g in fts_tokens_2gram(q).split(" ") if g]
    if not grams:
        return None

    # 1. 单个词就命中。
    for w in words:
        token = fts_tokens_2gram(w["word"])
        if all(g in token for g in grams):
            return {"start_ms": w["start_ms"], "end_ms": w["end_ms"], "word": w["word"]}

    # 2. 相邻词拼起来命中。
    #
    # ⚠️ 要挑**最短的跨度**，不能碰到第一个能拼上的就返回。
    # 实测踩到过：搜「手机」时，
    #   i=0 拼到 j=2 得到「你手机」—— 能拼上，但把无关的「你」也圈进去了，
    #   时间戳会往前偏 0.2 秒、高亮的词也多一个字。
    #   i=1 拼到 j=2 得到「手机」—— 这才是对的。
    # 所以要遍历所有组合、取跨度最小的那个。
    #
    # ⚠️ 上限 6 个词：再长就不是「一个词被切开」，
    #    而是整句匹配了 —— 那种情况退回整句开头更准。
    best: tuple[int, int] | None = None
    for i in range(len(words)):
        for j in range(i, min(i + 6, len(words))):
            acc = "".join(str(w.get("word") or "") for w in words[i:j + 1])
            if q in acc:
                # 跨度最小（用词数衡量；同样大取靠前的）。
                if best is None or (j - i) < (best[1] - best[0]):
                    best = (i, j)
                break   # 从同一个 i 出发，再往后拼只会更长

    if best is None:
        return None
    i, j = best
    acc = "".join(str(w.get("word") or "") for w in words[i:j + 1])
    # 在拼接串里定位查询词，再映射回它落在哪几个词上 ——
    # 这样「你手机」里搜「手机」只会圈住「手」「机」。
    at = acc.find(q)
    start_word = end_word = i
    cursor = 0
    for k in range(i, j + 1):
        wlen = len(str(words[k].get("word") or ""))
        if cursor <= at < cursor + wlen:
            start_word = k
        if cursor < at + len(q) <= cursor + wlen:
            end_word = k
            break
        cursor += wlen
    return {
        "start_ms": words[start_word]["start_ms"],
        "end_ms": words[end_word]["end_ms"],
        "word": acc[at:at + len(q)],
    }


# ---------- 健康检查 ----------

def transcript_health(con: sqlite3.Connection) -> dict[str, Any]:
    """转写索引的健康状况（给 /api/health 用）。"""
    try:
        segments = int(con.execute(
            "SELECT count(*) FROM transcript_segments").fetchone()[0])
    except sqlite3.Error:
        segments = 0
    try:
        indexed = int(con.execute("SELECT count(*) FROM content_fts").fetchone()[0])
    except sqlite3.Error:
        indexed = 0
    try:
        assets = int(con.execute(
            "SELECT count(DISTINCT asset_id) FROM transcript_segments").fetchone()[0])
    except sqlite3.Error:
        assets = 0
    return {
        "segments": segments,
        "indexed": indexed,
        "assets": assets,
        # 索引和正文对不上 = 有句子漏进索引（会搜不到）。
        # 反过来（索引多）说明有孤儿行。
        "consistent": segments == indexed,
    }


# 视频扩展名（跟 videoframe.VIDEO_EXTS 一致，但这里不能 import 它 ——
# transcript 要保持纯标准库、不依赖派生数据层）。
#
# ⚠️ 阶段52：这份列表现在**只用来做 Python 侧的判断**，
#    SQL 那边统一走 videomatch.video_ext_sql() ——
#    以前这里写的是 `lower(substr(path, -4)) IN (...)`，
#    那个写法对 .webm（四个字母）不成立，转写进度永远算不到 .webm 的视频。
_VIDEO_EXTS = ("mp4", "mov", "mxf", "m4v", "avi", "mkv", "webm")


def project_progress(con: sqlite3.Connection) -> dict[str, Any]:
    """**整个项目**的转写进度。

    用户看到「上次转写停在 1%」会困惑 ——
    那个 1% 是「这次任务」的进度（这一轮处理了 1 个），
    不是「这个项目」的进度（库里 501 个视频才转了 1 个）。
    差着两个数量级。

    所以这个函数给的是**项目级**的：
      total  库里一共有多少个视频（要转写的对象）
      done   已经处理过多少个（不管有没有说话 ——
             「看过了」就算处理完，无人声也是结果）
      percent  done / total

    为什么分母只算视频：
    图片不需要转写（没有音轨），算进去会让进度永远到不了 100%。
    """
    try:
        total = int(con.execute(
            "SELECT count(*) FROM assets WHERE " + video_ext_sql("path")
        ).fetchone()[0])
    except sqlite3.Error:
        total = 0
    try:
        done = int(con.execute(
            "SELECT count(*) FROM transcript_runs").fetchone()[0])
    except sqlite3.Error:
        done = 0
    try:
        with_speech = int(con.execute(
            "SELECT count(DISTINCT asset_id) FROM transcript_segments").fetchone()[0])
    except sqlite3.Error:
        with_speech = 0

    percent = round(done / total, 4) if total else 0.0
    return {
        "total": total,
        "done": done,
        "with_speech": with_speech,
        "remaining": max(0, total - done),
        "percent": percent,
        "percent_display": round(percent * 100),
    }

