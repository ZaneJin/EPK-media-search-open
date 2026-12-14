#!/usr/bin/env python3
"""阶段0：扫文件夹 → 写 SQLite → FTS5 中文搜 → 命令行打印结果。

目标：一个 200 行以内、能跑通全流程的小程序。
当前进度：① 表结构设计完成；② 中文切词；③ 扫描写入；④ 搜索打印。
"""
from __future__ import annotations

import argparse
import errno
import hashlib
import os
import re
import sqlite3
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

DB_PATH = "mini_media.db"

# 阶段20：「审核敏感」标签的名字。
# ⚠️ 这是**约定**不是配置 —— AI 侧靠这个名字跳过素材，
#    用户在界面上靠它看徽标，两边必须认同一个字符串。
#    改名要同时改 CLAUDE.md 里的规则，否则 AI 侧会静默失效。
SENSITIVE_TAG = "审核敏感"

# 全文索引的列结构。path_rev 是阶段4a 加的「反向 2-gram」列。
FTS_COLUMNS = ("path", "path_rev", "tags")
# bm25 的列权重：正向命中排前面，反向命中排后面。
FTS_WEIGHTS = (1.0, 0.3, 1.0)

# 本进程已经检查过索引表结构的**数据库文件**集合。
# 索引重建只该做一次，用它挡住每次 connect() 都去查 schema。
# ⚠️ 必须按**文件**记，不能用单个布尔：
# /api/search?db=... 可以指向另一个库文件，
# 用全局布尔的话第二个库会永远跳过迁移。
_checked_dbs: set[str] = set()

# 本进程已经完成 assets 表迁移（阶段5.4 加 shot_date 列）的数据库文件集合。
_checked_assets_dbs: set[str] = set()

# ---------- ① 表结构 ----------
SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS assets (
  asset_id    INTEGER PRIMARY KEY AUTOINCREMENT,
  path        TEXT    NOT NULL UNIQUE,
  sha256      TEXT    NOT NULL,
  size_bytes  INTEGER NOT NULL,
  mtime       REAL    NOT NULL,
  -- 阶段5.4：拍摄日期 YYYY-MM-DD。从**文件名**推出来的，认不出就是 NULL。
  -- 为什么单独一列：mtime 是「文件被拷到这台机器上」的时间，
  -- 相机素材的 mtime 全是拷贝那天，按它筛不出「去年在云南拍的那批」。
  shot_date   TEXT,
  created_at  TEXT    NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_assets_sha ON assets(sha256);
-- ⚠️ idx_assets_shot **不能**写在这里：
-- 老库里 assets 表还没有 shot_date 列，
-- executescript 里建索引会直接报 "no such column: shot_date"。
-- 索引在 ensure_assets_schema() 里建（加完列之后）。

CREATE TABLE IF NOT EXISTS tags (
  tag_id INTEGER PRIMARY KEY AUTOINCREMENT,
  name   TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS asset_tags (
  asset_id INTEGER NOT NULL REFERENCES assets(asset_id) ON DELETE CASCADE,
  tag_id  INTEGER NOT NULL REFERENCES tags(tag_id)  ON DELETE CASCADE,
  PRIMARY KEY (asset_id, tag_id)
);

-- 阶段20：人工打的标签（不参与「从路径推导」那套）。
--
-- ⚠️ 为什么要有这张表，而不是直接往 asset_tags 里插一行：
--    asset_tags 是**派生数据** —— rebuild --retag 会
--    `DELETE FROM asset_tags` 全表重算，人工插的行会被**静默抹掉**。
--    实测：retag 之后「审核敏感」标签消失，
--    而这个标签恰恰是 AI 侧唯一的安全闸门 —— 抹掉等于把闸门拆了，
--    还不会有任何报错（只会看到标签数从 15 变回 14）。
--
-- 所以人工标签**单独存一张表**（真相在哪儿就存哪儿），
-- 写进 asset_tags 只是为了让「按标签筛 / 标签面板」这些现成功能直接能用，
-- retag 之后由 retag 自己把人工标签**补回** asset_tags。
CREATE TABLE IF NOT EXISTS manual_tags (
  asset_id   INTEGER NOT NULL REFERENCES assets(asset_id) ON DELETE CASCADE,
  tag_id     INTEGER NOT NULL REFERENCES tags(tag_id)     ON DELETE CASCADE,
  note       TEXT    NOT NULL DEFAULT '',
  created_at TEXT    NOT NULL DEFAULT (datetime('now')),
  PRIMARY KEY (asset_id, tag_id)
);

-- 阶段4a：path_rev 是「反向 2-gram」列。
-- 为什么要它：正向 2-gram 只认正序子串，搜「日落」找不到「落日海岸」。
-- 把中文片段倒过来再切一遍 2-gram，两个方向就都能搜到了。
-- 单独一列（而不是混进 path）是为了能用 bm25 权重把反向命中排在后面，
-- 正向精确命中始终排前面。
CREATE VIRTUAL TABLE IF NOT EXISTS assets_fts USING fts5(path, path_rev, tags);

-- 阶段3a：缩略图缓存。这是「派生数据」，不是原始数据。
-- 丢了可以随时重建，所以它和 assets 的生命周期分开管。
CREATE TABLE IF NOT EXISTS thumbs (
  asset_id   INTEGER PRIMARY KEY REFERENCES assets(asset_id) ON DELETE CASCADE,
  sha256     TEXT    NOT NULL,   -- 内容身份：内容变了缩略图就换新路径
  thumb_path TEXT    NOT NULL,   -- 相对缓存目录的路径
  width      INTEGER NOT NULL,
  height     INTEGER NOT NULL,
  bytes      INTEGER NOT NULL,
  src_mtime  REAL    NOT NULL,   -- 源文件 mtime，用来判断缓存是否过期
  created_at TEXT    NOT NULL DEFAULT (datetime('now'))
);

-- 阶段10：帧集。跟缩略图是两码事 ——
--   thumbs  = 给人看的一张预览图（挑最好看的那个）
--   帧集    = 给模型看的一组帧（按视频长度均匀铺满整段内容）
--
-- 一个视频 = 一个 zip（里面 000.jpg / 001.jpg / ... + meta.json）。
-- 为什么不摊成散文件：外置 exFAT 盘的分配单位是 1MB，
-- 一张 127KB 的帧散着放实际占 1MB —— 8 帧就是 8MB；
-- 打包成一个文件只占 1MB（实测放大 0.2%）。
--
-- 为什么 per-frame 的信息不进表、只存在 zip 里的 meta.json：
-- zip 本身是自描述的，AI 脚本直接读 zip 就能知道每帧对应视频的第几秒。
-- 表里再存一份 meta_json 是为了**查询快**（导出 manifest 时不用挨个开 zip）。
CREATE TABLE IF NOT EXISTS frame_sets (
  asset_id    INTEGER PRIMARY KEY REFERENCES assets(asset_id) ON DELETE CASCADE,
  sha256      TEXT    NOT NULL,   -- 内容身份：内容变了帧集就换新路径
  zip_path    TEXT    NOT NULL,   -- 相对数据目录的路径
  frame_count INTEGER NOT NULL,
  duration_s  REAL,               -- 视频时长（秒）
  algo_ver    INTEGER NOT NULL,   -- 抽帧算法版本；改规则就 +1，旧帧集自动失效
  tier        TEXT    NOT NULL DEFAULT 'standard',  -- 抽帧档位 standard/fine
  total_bytes INTEGER NOT NULL,
  meta_json   TEXT,               -- zip 里 meta.json 的一份拷贝（查询用）
  created_at  TEXT    NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_frame_sets_sha ON frame_sets(sha256);

-- 阶段31：搜索历史。
--
-- 为什么放在**项目库**里、而不是 localStorage：
--   localStorage 是按浏览器分的 —— 换个项目（换数据目录），
--   看到的还是上一个项目的搜索记录，跟用户说的「当前项目」对不上。
--   项目库在 data_dir 里 → 天然按项目隔离，换个盘就是另一份历史。
--
-- hits = 这个词被搜过几次（用来排「常用」）。
-- last_used_at = 最后一次搜的时间（用来排「最近搜过」）。
--
-- 阶段32：加 mode —— 「搜文件名」和「搜说过的内容」是**两个功能**，
-- 搜索记录不能共用一份。所以主键是 (mode, query)：
-- 同一个词在两个模式下各记各的，次数也各算各的。
--
-- mode 只有两个值：'name'（搜文件名）、'content'（搜说过的内容）。
CREATE TABLE IF NOT EXISTS search_history (
  mode         TEXT NOT NULL DEFAULT 'name',
  query        TEXT NOT NULL,
  hits         INTEGER NOT NULL DEFAULT 1,
  last_used_at REAL NOT NULL DEFAULT 0,
  PRIMARY KEY (mode, query)
);
CREATE INDEX IF NOT EXISTS idx_search_history_used
  ON search_history(mode, last_used_at DESC);
"""


def init_db(con: sqlite3.Connection) -> None:
    """建表。用 IF NOT EXISTS，重复执行不会清空已有数据。"""
    con.executescript(SCHEMA_SQL)
    ensure_assets_schema(con)
    ensure_fts_schema(con)
    ensure_frame_sets_schema(con)
    ensure_search_history_schema(con)
    # 阶段11：转写表。
    # ⚠️ 延迟 import + 容错：
    #    transcript 是本目录的兄弟模块，而 `python3 -I` 会把脚本目录
    #    从 sys.path 里踢掉（实测 -I 下 import thumbs 直接 ModuleNotFoundError）。
    #    所以这里 import 失败要能降级 —— 核心命令（scan / search / health）
    #    在 -I 下仍必须跑得起来，只是没有转写功能。
    #    本文件顶层的 import 列表仍然全是标准库，这条纪律没破。
    try:
        import transcript as _tx
    except ImportError:
        pass
    else:
        _tx.ensure_transcript_schema(con)


def ensure_frame_sets_schema(con: sqlite3.Connection) -> None:
    """给 frame_sets 表补上后加的列。

    CREATE TABLE IF NOT EXISTS 对老表不起作用 ——
    中途改过表的列（比如阶段10 加的 tier），老库里不会自动出现。
    """
    cols = [r[1] for r in con.execute("PRAGMA table_info(frame_sets)")]
    if not cols:
        return          # 表都还没建（executescript 刚建的话列是全的）
    if "tier" not in cols:
        con.execute(
            "ALTER TABLE frame_sets ADD COLUMN tier TEXT NOT NULL DEFAULT 'standard'")
        con.commit()


def ensure_search_history_schema(con: sqlite3.Connection) -> None:
    """阶段32：search_history 拆成「搜文件名」和「搜说过的内容」两份。

    老库的表长这样（阶段31 建的）：

        query        TEXT PRIMARY KEY,
        hits         INTEGER NOT NULL DEFAULT 1,
        last_used_at REAL NOT NULL DEFAULT 0

    新表的主键是 **(mode, query)** —— 同一个词在两个模式下各记各的。

    ⚠️ **不能直接 ALTER TABLE**：
    #    主键从 (query) 变成 (mode, query) 是**改主键**，
    #    SQLite 的 ALTER TABLE 只支持 ADD COLUMN / RENAME，
    #    改主键必须**重建表**。
    #
    # ⚠️ 老行怎么办：那时候没记 mode。全部归到 'name'（搜文件名）——
    #    阶段31 刚上线，真库里只有几条测试数据，
    #    归错一边的影响可以忽略（用户重新搜一次就回来了）。
    """
    cols = [r[1] for r in con.execute("PRAGMA table_info(search_history)")]
    if not cols:
        return              # 表都还没建（executescript 刚建的话列是全的）
    if "mode" in cols:
        return              # 已经是新结构了

    # 老结构 → 新结构：建新表 → 搬数据 → 删老表 → 改名。
    con.executescript("""
        CREATE TABLE search_history_new (
          mode         TEXT NOT NULL DEFAULT 'name',
          query        TEXT NOT NULL,
          hits         INTEGER NOT NULL DEFAULT 1,
          last_used_at REAL NOT NULL DEFAULT 0,
          PRIMARY KEY (mode, query)
        );
        INSERT OR IGNORE INTO search_history_new(mode, query, hits, last_used_at)
          SELECT 'name', query, hits, last_used_at FROM search_history;
        DROP TABLE search_history;
        ALTER TABLE search_history_new RENAME TO search_history;
        CREATE INDEX IF NOT EXISTS idx_search_history_used
          ON search_history(mode, last_used_at DESC);
    """)
    con.commit()


# ---------- 阶段5.4：拍摄日期（shot_date） ----------

# 相机/剪辑软件的文件名里通常带日期。实测这批素材里有好几种写法：
#   20260712_A1M2-5503_1141.MP4_04784254.jpg   → 2026-07-12（DJI）
#   DJI_20260708014228_0104_D.MP4_00107941.jpg  → 2026-07-08（14 位，带时分秒）
#   A004C0012_260713_GX5L04.MOV_00177249.jpg    → 2026-07-13（6 位 YY MM DD）
#   C456C026_2607136B.mxf_04706936.jpg          → 2026-07-13（6 位 + 卷号后缀）
#   2026-07-12_153000.jpg                       → 2026-07-12（带分隔符）
#
# ⚠️ 真正难的不是「认得出格式」，是「别把不是日期的东西当日期」：
#   04784254 / 09286999 / 00177249  这些是**帧号**，长得跟 YYYYMMDD 一模一样
#   19700101                         相机「没校时钟」的默认值（Unix 纪元）
#   1141 / 0104 / 0017               是时间或序号，不是日期
#   05071219                         前 8 位看着像日期（0507 年），后 6 位又像（2070-12-19）
#
# 所以规则是：**按分隔符切段，只看每段开头的连续数字**，
# 再用「必须是真实存在的日历日 + 年份可信」把假的筛掉。
# 整条规则只依赖文件名，**不读文件内容** —— 所以给老库补数据不用碰文件系统。

# 年份可信区间。下限 1990：更早的（1970）基本都是「相机没校时钟」的默认值。
# 上限「今年 + 2」：相机时钟偶尔快一点还行，快好几年就不可信了。
_SHOT_MIN_YEAR = 1990
_SHOT_YEAR_SLACK = 2
# 「没校时钟」的另一个常见默认值。它落在年份区间内，只能单独排掉。
_SHOT_FAKE_DATES = frozenset({"2000-01-01"})

# 一段开头的连续数字，按长度**定死**一种解释（从长到短，取第一个长度够的）：
# 14 = YYYYMMDDHHMMSS，8 = YYYYMMDD，6 = YYMMDD（后面可以再跟 1 位杂码）。
#
# ⚠️ 关键：**长度够就只试这一种，不再往下试**。
# 否则 05071219 这种帧计数器会先按 8 位试（0507 年，不可信）、
# 再退到 6 位试（2005-07-12，合法！）→ 凭空造出一个日期。
# 「先按 8 位认，认不出就算了」才是对的：认不出的就是不是日期。
# 比 6 位短的（1141、0104、0017）是时间或序号，不当日期。
_SHOT_LENGTHS = (14, 8, 6)

# 2026-07-12 / 2026_07_12 / 2026.07.12 —— 分隔符前后要一致，
# 且前后不能紧挨着别的数字（不然 04784254 里的 4754 也会被当成 4754-..）。
#
# ⚠️ 阶段52：月/日允许**一位或两位**（`\d{1,2}`）。
#    以前必须两位，于是「2025-4-19（演员丙示例场次）」这种**文件夹名**认不出日期 ——
#    而这正是影视项目里最常见的写法（实测 2026-12-11：
#    新项目 496 个素材的目录名全是 `2025-4-19` 这种一位数的月日）。
#    放宽后旧项目也多了 92 个能认出日期的素材（它们的日期**只能**来自目录名）。
_SHOT_SEP_DATE = re.compile(r"(?<!\d)(\d{4})([-_.])(\d{1,2})\2(\d{1,2})(?!\d)")


def _shot_date_valid(y: int, mo: int, d: int) -> str | None:
    """年月日合法、且年份可信 → 返回 'YYYY-MM-DD'，否则 None。"""
    try:
        dt = datetime(y, mo, d)
    except ValueError:
        return None
    if not (_SHOT_MIN_YEAR <= y <= datetime.now().year + _SHOT_YEAR_SLACK):
        return None
    iso = dt.strftime("%Y-%m-%d")
    return None if iso in _SHOT_FAKE_DATES else iso


def _shot_from_segment(seg: str) -> str | None:
    """从一段（文件名的一部分）里认出拍摄日期，认不出返回 None。

    「一段」指用 _ 和 . 切出来的片段。**只看段开头的连续数字** ——
    段中间的数字多半是型号或序号，不是日期。
    """
    m = re.match(r"\d+", seg)
    if not m:
        return None
    digits = m.group(0)
    # 只取长度够的第一种解释，认不出就整段作废（不往下试别的解释）。
    length = next((n for n in _SHOT_LENGTHS if len(digits) >= n), 0)
    if length == 0:
        return None
    if length == 6:
        # YYMMDD：两位年份按 POSIX 的 %y 规矩折算（69 以下算 20xx）
        yy, mo, d = int(digits[0:2]), int(digits[2:4]), int(digits[4:6])
        return _shot_date_valid(1900 + yy if yy >= 69 else 2000 + yy, mo, d)
    # 8 位和 14 位开头都是 YYYYMMDD
    iso = _shot_date_valid(int(digits[0:4]), int(digits[4:6]), int(digits[6:8]))
    if iso and length == 14:
        # 14 位还带时分秒。时分秒不合法就整段作废，
        # 免得把 999999 的「时间」当成可信日期。
        hh, mi, ss = (int(digits[8:10]), int(digits[10:12]), int(digits[12:14]))
        if hh > 23 or mi > 59 or ss > 59:
            return None
    return iso


def _shot_from_name(name: str) -> str | None:
    """从文件名（不含目录）里认拍摄日期。"""
    # 先认「带分隔符」的写法：2026-07-12 这种整段就是日期。
    # 它比紧凑写法更明确，先试。
    m = _SHOT_SEP_DATE.search(name)
    if m:
        iso = _shot_date_valid(int(m.group(1)), int(m.group(3)), int(m.group(4)))
        if iso:
            return iso
    # 再按分隔符切段，逐段看开头的数字。
    for seg in re.split(r"[_.]", name):
        iso = _shot_from_segment(seg)
        if iso:
            return iso
    return None


def _shot_dates(path: str) -> tuple[str | None, str | None]:
    """从**相对路径**里认出两个日期：(目录名日期, 文件名日期)。

    目录名日期 = 从最深的一层目录往外找，第一个认得出的日期。
    文件名日期 = 只看文件名（不含目录）认出的日期。
    """
    norm = str(path).replace("/", os.sep)
    parts = [p for p in norm.split(os.sep) if p and p != "."]
    if not parts:
        return None, None
    # 目录：从最深的一层往外找（越深的越具体）
    folder_date = None
    for folder in reversed(parts[:-1]):
        iso = _shot_from_name(folder)
        if iso:
            folder_date = iso
            break
    # 文件名
    return folder_date, _shot_from_name(parts[-1])


def shot_date_of(path: str) -> str | None:
    """从**相对路径**里推算拍摄日期，返回 'YYYY-MM-DD'；认不出返回 None。

    **目录名优先，文件名兜底**（阶段52 改的规矩）。

    ⚠️ 为什么目录优先：
    #   目录名是**人写的**（「2025-4-19（演员丙示例场次）」），
    #   文件名里的日期是**相机时钟**写的。
    #   实测 2026-12-11（新项目）：三个目录里两边的日期完全一致，
    #   但「2025-4-19」和「2025-4-22」两个目录，相机时钟**整整早了一天**
    #   （跨夜的戏，相机日期进了第二天，文件夹还停在前一天）。
    #   用户是按自己起的文件夹名找素材的 —— 搜「4-19」却搜不到那个文件夹，
    #   比反过来更让人困惑。
    #   另外旧项目 463 个有日期的素材**全部**来自目录名（文件名里一个都没有），
    #   统一成「目录说了算」，两个项目的行为才一致。

    纯靠字符串，**不读文件内容** —— 所以老库回填不用碰文件系统。
    """
    folder_date, file_date = _shot_dates(path)
    return folder_date or file_date


def shot_date_conflict_of(path: str) -> str | None:
    """目录名日期和文件名日期**不一致**时，返回文件名那个日期；一致/认不出返回 None。

    ⚠️ 这个不是「错」—— 相机时钟跨夜会差一天（见 shot_date_of 的说明）。
       它的用处是**让这个分歧被看见**（facets 里报不一致的个数），
       而不是默默按目录名定下来、用户一点也看不出来。
    """
    folder_date, file_date = _shot_dates(path)
    if folder_date and file_date and folder_date != file_date:
        return file_date
    return None


def ensure_assets_schema(con: sqlite3.Connection) -> None:
    """确保 assets 表有 shot_date 列（阶段5.4 加的）。

    assets 是**普通表**，所以 ALTER TABLE ADD COLUMN 直接就能用 ——
    不像 assets_fts 那样必须删表重建（FTS5 虚拟表不支持 ALTER）。

    加完列之后要把**已有的行**补上拍摄日期。
    补的方式是「从 path 反推」——
    拍摄日期是从**文件名**算出来的，而文件名就在 path 里，
    所以一个字节的文件内容都不用读（跟阶段4c 的 rebuild 同一个思路）。
    """
    db_key = _db_key(con)
    if db_key in _checked_assets_dbs:
        return
    # 用下标而不是 r["name"]：这个函数会被没有 row_factory 的连接调用。
    cols = [r[1] for r in con.execute("PRAGMA table_info(assets)")]
    if "shot_date" not in cols:
        # 加列 + 建索引 + 回填，放一个事务里：
        # 中途崩了不会留下「有列但没索引」或者「有列但没回填」的半吊子状态。
        if con.in_transaction:
            con.commit()
        con.execute("BEGIN IMMEDIATE")
        try:
            con.execute("ALTER TABLE assets ADD COLUMN shot_date TEXT")
            con.execute("CREATE INDEX IF NOT EXISTS idx_assets_shot ON assets(shot_date)")
            backfill_shot_dates(con)
            con.execute("COMMIT")
        except Exception:
            con.execute("ROLLBACK")
            raise
    else:
        # 全新建的库：列是 SCHEMA_SQL 建好的，但索引没建（SCHEMA_SQL 里不能建，
        # 老库那时还没这列）。CREATE INDEX IF NOT EXISTS 是幂等的，无脑建一次。
        con.execute("CREATE INDEX IF NOT EXISTS idx_assets_shot ON assets(shot_date)")
    _checked_assets_dbs.add(db_key)


def backfill_shot_dates(con: sqlite3.Connection) -> int:
    """按 path 重新推算所有素材的拍摄日期，写回 shot_date 列。

    返回更新了多少行。

    **不需要碰文件系统** —— 拍摄日期只从文件名算，
    而文件名已经在 assets.path 里了。

    什么时候需要跑：
      - 老库加列之后（ensure_assets_schema 里自动调）
      - 改了日期识别规则之后（规则变了，库里的旧值就过时了）
    """
    rows = con.execute("SELECT asset_id, path FROM assets").fetchall()
    updates: list[tuple[str | None, int]] = []
    for r in rows:
        updates.append((shot_date_of(r["path"]), r["asset_id"]))
    if updates:
        con.executemany("UPDATE assets SET shot_date=? WHERE asset_id=?", updates)
    return len(updates)


def ensure_fts_schema(con: sqlite3.Connection) -> None:
    """确保全文索引的列结构是最新的。

    为什么需要：FTS5 是虚拟表，**不支持 ALTER TABLE ADD COLUMN**
    （实测报 "virtual tables may not be altered"）。
    加列只能删了重建 —— 但索引是派生数据，
    从 assets / tags 表重灌一遍就行，不用重新扫文件夹。

    用一个按**数据库文件**记的集合记住「本进程已经检查过」，
    免得每次 connect() 都去查一次 schema。
    按文件记而不是用一个布尔值：/api/search?db=... 能指向别的库，
    布尔值会让第二个库永远跳过迁移。
    """
    db_key = _db_key(con)
    if db_key in _checked_dbs:
        return
    # 用下标而不是 r["name"]：这个函数会被没有 row_factory 的连接调用。
    cols = [r[1] for r in con.execute("PRAGMA table_info(assets_fts)")]
    if cols != list(FTS_COLUMNS):
        _rebuild_fts_table(con)
    _checked_dbs.add(db_key)


def _db_key(con: sqlite3.Connection) -> str:
    """这个连接连的是哪个库文件。

    内存库的 file 是空串 —— 用空串当 key 也没问题：
    同一个进程里的内存库结构总是一样。
    """
    for row in con.execute("PRAGMA database_list"):
        # (seq, name, file)，name == 'main' 才是主库
        if row[1] == "main":
            return row[2] or ":memory:"
    return ":unknown:"


def _rebuild_fts_table(con: sqlite3.Connection) -> None:
    """删掉旧的 FTS 表并按新结构重建 + 重灌数据。

    灌的内容必须和 scan() 写的一模一样（同样的切词），
    否则迁移前后的搜索结果会不一致。

    整个过程放在**一个事务**里：重建到一半崩了也不会留下半张表
    （FTS 表要是只剩列没有行，搜索会静默返回空结果，最难查）。

    事务自己管，不依赖连接的 isolation_level：
    这个函数会被两种连接调用 —— mini_media_db.connect 用 isolation_level=None
    （自己管事务），api.connect 用默认值（Python 自动管事务）。
    两种都能跑（实测过：Python 只在「当前不在事务里」时才隐式开事务，
    我们显式 BEGIN 之后它就不会再插一手）。
    """
    # 万一调用方开着事务，先收掉 —— 我们要自己开一个。
    if con.in_transaction:
        con.commit()
    con.execute("BEGIN IMMEDIATE")
    try:
        _rebuild_fts_in_tx(con)
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise


def _rebuild_fts_in_tx(con: sqlite3.Connection) -> int:
    """在**当前事务内**重建 FTS 表并重灌数据。返回灌进去的行数。

    拆出来是因为 rebuild_index() 要把「重建标签 + 重建索引」
    放在同一个事务里 —— 中间不能有别的进程看到半新半旧的状态。

    灌的内容必须和 scan() 写的一模一样（同样的切词），
    否则「重建出来的索引」和「扫出来的索引」内容不同，
    用户会以为是 bug（实测逐行比对过：完全一致）。
    """
    con.execute("DROP TABLE IF EXISTS assets_fts")
    con.execute("CREATE VIRTUAL TABLE assets_fts USING fts5(path, path_rev, tags)")

    # 标签名按 asset_id 分组（顺序和 scan() 里一样：按标签名排序）
    tag_map: dict[int, list[str]] = {}
    for asset_id, name in con.execute(
        "SELECT at.asset_id, t.name FROM asset_tags at "
        "JOIN tags t ON t.tag_id = at.tag_id ORDER BY at.asset_id, t.name"
    ):
        tag_map.setdefault(asset_id, []).append(name)

    count = 0
    for asset_id, path in con.execute("SELECT asset_id, path FROM assets").fetchall():
        tag_names = " ".join(tag_map.get(asset_id, []))
        con.execute(
            "INSERT INTO assets_fts(rowid, path, path_rev, tags) VALUES(?,?,?,?)",
            (asset_id, fts_tokens(path), fts_tokens_rev(path), fts_tokens(tag_names)),
        )
        count += 1
    return count


# ---------- 阶段4c：只重建索引，不重扫文件夹 ----------

def rebuild_index(con: sqlite3.Connection, *,
                  retag: bool = False, root: str | None = None) -> dict:
    """重建派生数据（全文索引 / 标签），**完全不碰文件系统**。

    阶段4b 的增量扫描让「重扫」变便宜了，但**换切词逻辑**的时候还是麻烦：
    改了 fts_tokens() 之后，库里存着的索引是老逻辑切的，
    必须重新切一遍。而 scan(force=True) 要**重读每个文件的全部内容**算哈希 ——
    2000 个 4K 文件 = 20GB 读盘，就为了改一下索引，代价太大。

    这个函数从 assets / asset_tags 表直接重建索引，
    **一个字节的文件内容都不用读**。

    retag=True 时连标签一起重算（标签也是从路径推导的，同样不用读文件）。
    ⚠️ retag 需要 root：根目录下的文件，目录标签是 **root 自己的名字**
    （scan() 就是这么做的），光有相对路径推不出来。

    返回：{"assets": 素材数, "indexed": 索引行数, "tags": 标签关联数, ...}
    """
    if retag and not root:
        raise ValueError("retag requires root")
    if con.in_transaction:
        con.commit()
    started = time.perf_counter()
    con.execute("BEGIN IMMEDIATE")
    try:
        if retag:
            _retag_in_tx(con, root or "")
        indexed = _rebuild_fts_in_tx(con)
        # 阶段5.4：拍摄日期也是「从路径推导出来的派生数据」，
        # 所以改了识别规则之后，rebuild 顺手把它重算一遍。
        # 同样不用读文件 —— 路径本来就在库里。
        shots = backfill_shot_dates(con)
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise

    assets = con.execute("SELECT count(*) FROM assets").fetchone()[0]
    tag_links = con.execute("SELECT count(*) FROM asset_tags").fetchone()[0]
    return {
        "assets": assets,
        "indexed": indexed,
        "tags": tag_links,
        "shots": shots,
        "retagged": bool(retag),
        "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
    }


def _retag_in_tx(con: sqlite3.Connection, root: str) -> int:
    """按 assets.path 重新推导标签，重写 asset_tags。

    标签完全由路径推导，所以不用读文件：
      - 扩展名：文件名的小写后缀（去掉点）
      - 目录名：文件所在目录的名字

    ⚠️ 根目录下的文件，目录标签是 **root 自己的名字** —— 和 scan() 一致。
    所以这里必须知道 root，光有相对路径推不出来。

    写出来的结果和 scan() **完全一致**（实测逐条比对过）。
    """
    root_name = os.path.basename(os.path.normpath(root))
    rows = con.execute("SELECT asset_id, path FROM assets").fetchall()

    con.execute("DELETE FROM asset_tags")
    for asset_id, rel in rows:
        name = os.path.basename(rel)
        ext = os.path.splitext(name)[1].lstrip(".").lower()
        parent = os.path.dirname(rel)
        # 有父目录就用父目录名；顶层的文件用 root 的名字（跟 scan() 对齐）
        dir_name = os.path.basename(parent) if parent else root_name
        for tag in filter(None, [ext, dir_name]):
            con.execute("INSERT INTO tags(name) VALUES(?) ON CONFLICT(name) DO NOTHING", (tag,))
            tag_id = con.execute("SELECT tag_id FROM tags WHERE name=?", (tag,)).fetchone()[0]
            con.execute("INSERT OR IGNORE INTO asset_tags(asset_id, tag_id) VALUES(?,?)",
                        (asset_id, tag_id))

    # 阶段20：把人工标签补回 asset_tags。
    #
    # ⚠️ 上面那句 DELETE 是**全表清空** —— 人工标签也会被一起抹掉。
    #    manual_tags 才是人工标签的真相源，所以这里从它补回来。
    #    用 INSERT OR IGNORE：路径推导已经挂上同一个 (asset_id, tag_id)
    #    的话（比如人工打的标签名恰好等于目录名）就保留推导那一份，不重复。
    _restore_manual_tags(con)
    return len(rows)


def _restore_manual_tags(con: sqlite3.Connection) -> int:
    """把 manual_tags 里的人工标签补写回 asset_tags。返回补回的行数。

    ⚠️ 单独拆出来是因为**不只 retag 会清 asset_tags**：
    `rebuild_index(retag=False)` 走 `_rebuild_fts_in_tx`（它只重建 FTS，
    不碰 asset_tags），但 `scan()` 里删除素材时也会 DELETE asset_tags 的行。
    所以凡是「会重建标签」的地方都应该调它。

    兼容性：老库里没有 manual_tags 表（阶段20 之前建的）——
    那个库压根不可能有人工标签，直接当空表处理。
    """
    try:
        rows = con.execute(
            "SELECT asset_id, tag_id FROM manual_tags").fetchall()
    except sqlite3.OperationalError:
        return 0
    n = 0
    for asset_id, tag_id in rows:
        cur = con.execute(
            "INSERT OR IGNORE INTO asset_tags(asset_id, tag_id) VALUES(?,?)",
            (asset_id, tag_id))
        n += cur.rowcount or 0
    return n


def index_health(con: sqlite3.Connection) -> dict:
    """查索引跟素材表对不对得上。

    「要不要重建」的判断依据 —— 有 missing（素材在、索引没有）
    或 orphan（索引有、素材没了）就说明索引脏了。

    只数个数 + 采样几条，不把整张表拉出来（素材多了会卡）。
    """
    assets = con.execute("SELECT count(*) FROM assets").fetchone()[0]
    indexed = con.execute("SELECT count(*) FROM assets_fts").fetchone()[0]
    missing = con.execute(
        "SELECT count(*) FROM assets a LEFT JOIN assets_fts f ON f.rowid = a.asset_id "
        "WHERE f.rowid IS NULL").fetchone()[0]
    orphan = con.execute(
        "SELECT count(*) FROM assets_fts f LEFT JOIN assets a ON a.asset_id = f.rowid "
        "WHERE a.asset_id IS NULL").fetchone()[0]
    samples = [r[0] for r in con.execute(
        "SELECT a.path FROM assets a LEFT JOIN assets_fts f ON f.rowid = a.asset_id "
        "WHERE f.rowid IS NULL LIMIT 10")]
    return {
        "assets": assets,
        "indexed": indexed,
        "missing": missing,
        "orphan": orphan,
        "healthy": missing == 0 and orphan == 0,
        "missing_samples": samples,
    }



def connect(db_path: str) -> sqlite3.Connection:
    """打开数据库并确保表结构存在。

    isolation_level=None = 自己管事务。
    原因：扫描时进度回写必须和扫描写操作用**同一个连接**，
    否则同一个库上两个连接一写一锁 → "database is locked"。
    自己管事务才能精确控制 BEGIN/COMMIT 的边界。

    timeout 要给足：多个任务并发时，第二个会等第一个释放写锁。
    默认 5 秒在 2000 文件的扫描上会直接抛 "database is locked"。

    ⚠️ 父目录必须先建好。
    sqlite3.connect() 在目录不存在时直接报
    "unable to open database file"，而且是在 connect() 这一步就炸，
    后面连 CREATE TABLE 都轮不到 —— 整个接口 500。
    数据目录会被删掉（用户清理、或换电脑时盘没插），
    这时程序应该「重新建一个空的」而不是整页报错。
    """
    parent = os.path.dirname(os.path.abspath(db_path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    con = sqlite3.connect(db_path, timeout=30, isolation_level=None)
    con.row_factory = sqlite3.Row
    # ⚠️ **必须开外键约束** —— SQLite 默认是关的。
    # 关着的话 `ON DELETE CASCADE` 就是一句空话：
    # 删掉一个素材，它的缩略图/帧集/转写/检测记录**全都留在库里**，
    # 变成指向不存在素材的孤儿行。
    #
    # 实测踩到：阶段11/15 的测试里级联删除一直是通过的，
    # 因为**测试自己**开了 PRAGMA（fresh_db() 里那句），
    # 生产的 connect() 没开 —— 测出来是好的，实际用是坏的。
    # 这种「测试比生产更严」的情况最容易蒙混过关。
    #
    # ⚠️ PRAGMA foreign_keys 是**每连接**生效的，不是全局设置 ——
    #    所以必须在 connect() 里设，不能在别处设一次了事。
    con.execute("PRAGMA foreign_keys=ON")
    init_db(con)
    return con


# ---------- 阶段20：人工标签（审核敏感等） ----------

def set_manual_tag(con: sqlite3.Connection, asset_id: int, tag: str,
                   note: str = "") -> bool:
    """给素材打一个人工标签。返回是不是新打的（已有则 False）。

    人工标签存 `manual_tags`（真相源）+ 同步写 `asset_tags`（让现成的
    「按标签筛 / 标签面板」直接能用）。两边不一致时以 manual_tags 为准 ——
    `retag` / `rebuild` 之后会从 manual_tags 补回 asset_tags。

    ⚠️ 用 tag **名字**而不是 tag_id：调用方（CLI / API / AI 脚本）
    只需要知道「审核敏感」这四个字，不该去猜库里的自增 id。
    """
    con.execute("INSERT INTO tags(name) VALUES(?) ON CONFLICT(name) DO NOTHING",
                (tag,))
    row = con.execute("SELECT tag_id FROM tags WHERE name=?", (tag,)).fetchone()
    if row is None:
        raise ValueError(f"标签建不出来：{tag!r}")
    tag_id = row[0]
    # ⚠️ 「是不是新打的」必须**先查**，不能靠 rowcount：
    #    `INSERT … ON CONFLICT DO UPDATE` 无论插入还是更新，rowcount 都是 1
    #    （实测：重复打同一个标签返回 True，CLI 于是误报「已打标签」，
    #     而它的承诺是「已有则 False」→ 打印「标签已存在（更新备注）」）。
    #    备注照旧会被更新（下面那句 DO UPDATE），只是返回值诚实了。
    already = con.execute(
        "SELECT 1 FROM manual_tags WHERE asset_id=? AND tag_id=?",
        (asset_id, tag_id)).fetchone() is not None
    con.execute(
        "INSERT INTO manual_tags(asset_id, tag_id, note) VALUES(?,?,?) "
        "ON CONFLICT(asset_id, tag_id) DO UPDATE SET note=excluded.note",
        (asset_id, tag_id, note or ""))
    con.execute("INSERT OR IGNORE INTO asset_tags(asset_id, tag_id) VALUES(?,?)",
                (asset_id, tag_id))
    return not already


def clear_manual_tag(con: sqlite3.Connection, asset_id: int, tag: str) -> bool:
    """摘掉一个人工标签。返回是不是真摘掉了。"""
    row = con.execute("SELECT tag_id FROM tags WHERE name=?", (tag,)).fetchone()
    if row is None:
        return False
    tag_id = row[0]
    cur = con.execute("DELETE FROM manual_tags WHERE asset_id=? AND tag_id=?",
                      (asset_id, tag_id))
    removed = (cur.rowcount or 0) > 0
    # asset_tags 里那一行也要摘 —— 但**只在它不是路径推导出来的时候**。
    # ⚠️ 人工标签名恰好等于扩展名/目录名的情况（虽然「审核敏感」不可能），
    #    直接删会把推导出来的标签也删掉，下次 retag 才补回来。
    if removed:
        con.execute(
            "DELETE FROM asset_tags WHERE asset_id=? AND tag_id=? "
            "AND NOT EXISTS (SELECT 1 FROM manual_tags m "
            "                WHERE m.asset_id=? AND m.tag_id=?)",
            (asset_id, tag_id, asset_id, tag_id))
    return removed


def manual_tagged_ids(con: sqlite3.Connection, tag: str = SENSITIVE_TAG) -> set[int]:
    """打了指定人工标签的 asset_id 集合。

    ⚠️ 走 manual_tags 而不是 asset_tags：asset_tags 是派生数据，
    可能被 retag 清空后还没补回来（极短的窗口），而 manual_tags 是真相源。
    """
    try:
        rows = con.execute(
            "SELECT m.asset_id FROM manual_tags m JOIN tags t ON t.tag_id=m.tag_id "
            "WHERE t.name=?", (tag,)).fetchall()
    except sqlite3.OperationalError:
        return set()          # 老库没有 manual_tags 表 = 没有任何人工标签
    return {int(r[0]) for r in rows}


def list_manual_tags(con: sqlite3.Connection) -> list[dict[str, Any]]:
    """列出所有人工标签（界面 / 报告用）。按素材 id 排序。"""
    try:
        rows = con.execute(
            "SELECT m.asset_id, a.path, t.name AS tag, m.note, m.created_at "
            "FROM manual_tags m "
            "JOIN tags t   ON t.tag_id   = m.tag_id "
            "JOIN assets a ON a.asset_id = m.asset_id "
            "ORDER BY m.asset_id, t.name").fetchall()
    except sqlite3.OperationalError:
        return []
    return [{"asset_id": int(r["asset_id"]), "path": r["path"],
             "tag": r["tag"], "note": r["note"] or "",
             "created_at": r["created_at"]} for r in rows]


# ---------- ② 中文切词（2-gram） ----------

# 中文的统一表意文字区间（含扩展 A）：[㐀-鿿]
_CJK = r"[㐀-鿿]"
# 切词：中文串一段、其它单词字符一段。
# ⚠️ 其它那段不能用 [\w]+ —— Python 的 \w 同样匹配汉字，
# 于是「2024年风景」会被整块吞掉，中文部分拿不到 2-gram，
# 搜「风景」就搜不到「2024年风景.jpg」。
# [^\W㐀-鿿] = 是单词字符、但不在中文区间内（字母 / 数字 / 下划线）。
_TOKEN_RE = re.compile(_CJK + r"+|[^\W㐀-鿿]+")
_CJK_RUN_RE = re.compile(_CJK + r"+")


def fts_tokens(text: str) -> str:
    """把文本拆成 FTS5 能吃的空格分隔 token：原文 + 中文 2-gram + 中文单字。"""
    chunks: list[str] = []
    for token in _TOKEN_RE.findall(text):
        chunks.append(token)
        if _CJK_RUN_RE.fullmatch(token):
            chunks += [token[i:i + 2] for i in range(len(token) - 1)]
            chunks += list(token)
    return " ".join(chunks)


def fts_tokens_rev(text: str) -> str:
    """反向 2-gram：把中文片段**整段倒过来**再切 2-gram。

    「落日海岸」→ 正向 落日 日海 海岸
                → 反向 岸海 海日 日落
    多出来的「日落」正是用户会搜的词，于是搜「日落」也能命中「落日海岸」。

    必须是整段倒过来（而不是每个词各自倒过来）才有这个效果：
    这样 path_rev 里的内容 = reverse(整段)，于是
        「反向命中」⟺「文件名里含有查询词的倒序」。
    只取 2-gram（不要单字、不要原文）：单字和原文对反向匹配没有额外帮助，
    只会让索引变大、让非中文词在两列里重复计分。
    """
    chunks: list[str] = []
    for run in _CJK_RUN_RE.findall(text):
        rev = run[::-1]
        chunks += [rev[i:i + 2] for i in range(len(rev) - 1)]
    return " ".join(chunks)


def fts_query(text: str) -> str:
    """把用户查询转成 FTS5 的 MATCH 表达式，多个词之间是 AND。

    查询**不限定列**，所以 path / path_rev / tags 三列都会被搜到：
      path     命中「文件名正着含这个词」
      path_rev 命中「文件名倒着含这个词」
      tags     命中标签
    反向命中靠 bm25 的列权重（见 search()）排在后面，不影响查询语句本身。
    """
    terms: list[str] = []
    for token in _TOKEN_RE.findall(text):
        if len(token) > 2 and _CJK_RUN_RE.fullmatch(token):
            token = " ".join(token[i:i + 2] for i in range(len(token) - 1))
        terms.append('"' + token.replace('"', '""') + '"')
    if not terms:
        raise ValueError("empty_search_query")
    return " AND ".join(terms)


# ---------- ③ 扫描写入 ----------

# 相机元数据「边车文件」（sidecar）—— **不算素材**，扫描时跳过。
#
# ⚠️ 为什么必须排除（实测 2026-12-11，新项目「示例素材库二」）：
#    摄影机给每个 .MP4 都配一个 .XML（拍摄参数、时码、镜头信息）。
#    248 个视频 = 248 个 XML。它们进库以后：
#      - 一半的「素材数」是 XML（496 个素材里只有 248 个是片子）；
#      - 搜索结果一半是 XML（用户搜「演员丙」出来 126 条里有 63 条 XML）；
#      - 缩略图 248 个**全部失败**（XML 不是图）→ 任务报错数显示 248；
#      - 点「打开 / 在访达中显示」报 400（不支持的类型）。
#
# ⚠️ 排除的是**格式**，不是「某个项目里的某几个文件」——
#    哪个项目的素材夹里有 XML 就排哪个项目的，没有的项目一点不受影响
#    （旧项目 1224 个素材一个都没少）。
#
# .xmp / .aae 同理（Lightroom / Apple 的边车文件）。
#
# ⚠️ 为什么不反过来用「白名单」（只收 mp4/jpg/…）：
#    白名单会**静悄悄地**把没列进去的格式（.braw 原片、.exr、.prproj…）
#    从库里踢掉 —— 用户明明看得见那个文件，库里却搜不到。
#    白名单能覆盖的格式永远列不全，排除「确定不是素材」的更稳。
SIDECAR_EXTS = frozenset({".xml", ".xmp", ".aae"})


def is_sidecar_name(name: str) -> bool:
    """这个文件名是不是「相机元数据边车文件」（.xml 之类）—— 不算素材。"""
    return os.path.splitext(name)[1].lower() in SIDECAR_EXTS


def sha256_of(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def scan(root: str, con: sqlite3.Connection, *,
         progress: Any = None, on_error: Any = None,
         force: bool = False,
         skip_dirs: Iterable[str] = (),
         stop_check: Any = None) -> dict:
    """扫描 root 下所有文件，写入 assets / tags / asset_tags / assets_fts。

    progress: 可选回调 progress(done, total)，每处理 50 个文件调一次。
              total 需要先走一遍目录才知道，所以开头会先数一遍。
    on_error: 可选回调 on_error(path, reason)。单个文件读不了时，
              调它记一笔然后继续 —— 不让一个坏文件拖垮整次扫描。
              不传的话行为跟以前一样（抛异常，整批回滚）。
    force: True = 无视 mtime/size，每个文件都重新算哈希。
           改了切词逻辑、或者怀疑索引脏了的时候用。
    stop_check: 可选回调 stop_check() -> bool。每 50 个文件（提交点）问一次，
                返回 True 就**停下来**（提交已处理的部分然后返回）。
                用于「暂停」—— 用户点暂停后不想等它跑完。
                ⚠️ 提前停下时**不能**做结尾的「源文件已删除」清理 ——
                见下面 stopped 的说明。

    **增量（阶段4b）**：绝大多数文件没变，没必要每个都读一遍算 sha256。
    先比对 size + mtime（stat 一下就行，不读文件内容），
    都没变就跳过哈希计算，直接复用库里存着的 sha256。

    为什么 mtime + size 够用：
    exFAT 的 mtime 精度实测是 **10ms**（小数部分都落在 .xx0 上），
    远细于 FAT32 的 2 秒 —— 所以「同一秒内改了内容」也能被发现。
    再加上 size 一起比，漏判概率极低。

    ⚠️ mtime 存的是**浮点秒**，比较时必须精确相等（==），
    不能用「差值小于某阈值」—— 那会把真的改动也吃掉。

    skip_dirs: 要跳过的目录（绝对路径）。项目模式下数据目录
    （<项目>/.素材库/）就在素材目录里面，不跳过的话
    几万个缩略图 + 数据库文件会被当成素材扫进库里。

    **断点续跑**：这个函数本来就是增量的 ——
    已入库且 (size, mtime) 没变的文件会被直接跳过（不读内容）。
    所以「暂停 → 下次再跑」天然就是断点续跑：已提交的那部分秒过，
    最多重做 49 个（最后一次提交之后的那批）。
    """
    # invalidated = 内容变了的素材被清掉的派生数据（转写 / 向量 / 人脸 / 检测）
    counts = {"added": 0, "updated": 0, "skipped": 0, "removed": 0, "hashed": 0,
              "invalidated": 0, "sidecars": 0, "unindexed": 0}
    # ⚠️ 延迟导入：trash 自己要 import mini_media_db / transcript。
    from trash import forget_asset, invalidate_derived
    seen: set[str] = set()
    # 阶段52：相机元数据边车文件（.xml 之类）—— 跳过了，但**文件还在磁盘上**。
    # 结尾清理时要靠它区分「用户删了文件」和「这个文件不再算素材」。
    sidecars: set[str] = set()
    stopped = False

    # 要跳过的目录，预先算成绝对路径（os.walk 给的是相对形式）。
    #
    # ⚠️ **必须用 realpath，不能只用 abspath**（阶段26 实测踩过）：
    #    配置里的 data_dir 是 resolve 过的（macOS 上 /var → /private/var），
    #    而 os.walk 给的是从 root 拼出来的路径 —— 两边字符串对不上，
    #    结果数据目录**没被跳过**，缩略图和数据库被当成素材扫进库。
    #    （数据目录在素材目录里面时才踩到：规则一就是把它放在里面的。）
    root_real = os.path.realpath(root)
    skip_set = {os.path.realpath(d) for d in skip_dirs if d}

    def _prune(dirnames: list[str], dirpath: str) -> None:
        """把要跳过的子目录从 dirnames 里剔掉（os.walk 就不会再往下走）。"""
        if not skip_set:
            return
        # dirpath 是从 root 拼出来的 → 换成 root_real 拼的，两边才同一套写法。
        # ⚠️ relpath(dirpath, root) 在 dirpath == root 时是 "."，
        #    直接 join 会得到 ".../素材/./内部" —— 跟 skip_set 里的字符串对不上，
        #    跳过就失效了（缩略图和数据库被当成素材扫进库）。
        rel = os.path.relpath(dirpath, root)
        real_dir = root_real if rel == "." else os.path.join(root_real, rel)
        dirnames[:] = [
            d for d in dirnames
            if os.path.join(real_dir, d) not in skip_set
        ]

    # 先数一遍总数，进度条才有分母。os.walk 一遍很便宜。
    total = 0
    for dirpath, dirnames, filenames in os.walk(root):
        _prune(dirnames, dirpath)
        for name in filenames:
            if name.startswith("."):
                continue
            # 阶段52：边车文件（.xml）不算素材，也不占进度条的分母。
            if is_sidecar_name(name):
                continue
            total += 1
    if progress:
        progress(0, total)

    done = 0
    con.execute("BEGIN IMMEDIATE")
    try:
        for dirpath, dirnames, filenames in os.walk(root):
            _prune(dirnames, dirpath)
            for name in sorted(filenames):
                if name.startswith("."):
                    continue
                full = os.path.join(dirpath, name)
                if not os.path.isfile(full):
                    continue
                rel = os.path.relpath(full, root)
                # 阶段52：相机元数据边车文件（.xml / .xmp / .aae）不算素材。
                #
                # ⚠️ 记进 sidecars（而不是 seen）——
                #    「没进 seen」在结尾的清理里意味着「源文件被删了」（要进回收站），
                #    但这个文件**还在磁盘上**，只是不再算素材了 → 不能进回收站。
                if is_sidecar_name(name):
                    sidecars.add(rel)
                    counts["sidecars"] += 1
                    # ⚠️ **不计入 done** —— 进度条的分母（total）也不含边车文件，
                    #    两边必须一致，否则进度会走到 249/248（实测会多走一格）。
                    continue
                try:
                    st = os.stat(full)
                except OSError as exc:
                    if on_error is None:
                        raise
                    on_error(rel, f"{type(exc).__name__}: {exc}")
                    # ⚠️ stat 失败要分两种情况：
                    #   「文件真没了」（ENOENT）→ 不进 seen，结尾的清理逻辑会把它删掉，对的。
                    #   「文件还在但进不去」（权限 / iCloud 没下载完）→ **要进 seen**，
                    #     否则结尾会把它当成「源文件已删除」抹掉 ——
                    #     文件明明还在磁盘上，素材库却查不到它了 = 静默数据丢失。
                    if exc.errno != errno.ENOENT:
                        seen.add(rel)
                    done += 1
                    continue

                # 库里的旧记录 + 索引行还在不在。
                # **先查库再决定要不要算哈希** —— 顺序反过来的话每个文件都会白读一遍。
                #
                # LEFT JOIN assets_fts 是为了自愈：
                # 老代码每次扫描都会重写一遍 FTS 行，所以索引行万一丢了，
                # 下次扫描就补上了。增量之后未变文件不再重写 → 索引行丢了就永远补不回来。
                # fts_rowid 为 None 就说明索引行没了，得重写。
                row = con.execute(
                    "SELECT a.asset_id, a.sha256, a.size_bytes, a.mtime, f.rowid AS fts_rowid "
                    "FROM assets a LEFT JOIN assets_fts f ON f.rowid = a.asset_id "
                    "WHERE a.path=?", (rel,)).fetchone()

                # ---- 增量判断：size + mtime 都没变 → 文件没动过，跳过哈希 ----
                #
                # 两个问题要分开看：
                #   1. 文件变了没？   → 决定要不要读内容算哈希
                #   2. 索引行还在没？ → 决定要不要重写索引
                # 之前把两者混在一起（索引行缺失就当成「要重算哈希」），
                # 结果索引行一丢就得把整个文件重读一遍 —— 明明哈希值库里就有。
                file_same = (row is not None and not force
                             and row["size_bytes"] == st.st_size
                             and row["mtime"] == st.st_mtime)

                if file_same:
                    # 内容没变 → 哈希值库里就存着，直接用，不用重新读文件。
                    # （万一索引行丢了要重建，用的还是这个旧哈希值 —— 它依然是对的。）
                    asset_id = row["asset_id"]
                    counts["skipped"] += 1
                    seen.add(rel)
                else:
                    try:
                        digest = sha256_of(full)
                    except OSError as exc:
                        if on_error is None:
                            raise
                        on_error(rel, f"{type(exc).__name__}: {exc}")
                        # ⚠️ 这里一定要 seen.add(rel)：
                        # 文件还在磁盘上，只是**读不了**（权限 / 正被别的程序写 / iCloud 没下完）。
                        # 不进 seen 的话，结尾的清理逻辑会把它当成「源文件已删除」给删了 ——
                        # 文件明明还在，素材库却查不到 = 静默数据丢失。
                        #
                        # 对已入库的文件：保留旧记录（内容可能过时，但总比凭空消失强）。
                        # 对没入库的文件：seen.add 只是防止误删，它本来就不在库里，无影响。
                        seen.add(rel)
                        done += 1
                        continue
                    counts["hashed"] += 1
                    seen.add(rel)

                    if row is None:
                        cur = con.execute(
                            "INSERT INTO assets(path, sha256, size_bytes, mtime, shot_date) "
                            "VALUES(?,?,?,?,?)",
                            (rel, digest, st.st_size, st.st_mtime, shot_date_of(rel)),
                        )
                        asset_id = cur.lastrowid
                        counts["added"] += 1
                    elif row["sha256"] != digest:
                        asset_id = row["asset_id"]
                        # ⚠️ 不改 shot_date：它只取决于**路径**，而路径没变。
                        # 内容变了文件名不会变，拍摄日期自然也不变。
                        con.execute(
                            "UPDATE assets SET sha256=?, size_bytes=?, mtime=? WHERE asset_id=?",
                            (digest, st.st_size, st.st_mtime, asset_id),
                        )
                        counts["updated"] += 1
                        # 阶段23：内容变了，旧的转写 / 向量 / 人脸 / 检测都是**旧内容**的
                        # —— 留着的话搜出来的台词是错的。清掉让它回到「没处理过」。
                        # 缩略图和帧集不用管：它们按 sha256 存，会自己发现内容变了。
                        invalidate_derived(con, asset_id)
                        counts["invalidated"] += 1
                    else:
                        asset_id = row["asset_id"]
                        counts["skipped"] += 1
                        # 内容没变，但 mtime/size 变了（文件被 touch 过，
                        # 或者从别处重新拷了一份内容相同的）。
                        # 把新的 mtime 记下来 —— 不记的话每次扫描都要重算这个文件的哈希，
                        # 增量就白做了。
                        con.execute(
                            "UPDATE assets SET size_bytes=?, mtime=? WHERE asset_id=?",
                            (st.st_size, st.st_mtime, asset_id),
                        )
                        # 缩略图按内容寻址，内容没变 → 缩略图仍然有效。
                        # 顺手把 src_mtime 同步过去，免得白白重生成一次。
                        con.execute(
                            "UPDATE thumbs SET src_mtime=? WHERE asset_id=?",
                            (st.st_mtime, asset_id),
                        )

                # 索引要不要重写？
                # 索引内容只取决于 **路径和标签名**（跟文件内容无关），
                # 而路径没变时标签名也不会变。所以只有三种情况要重写：
                #   1. 新文件（第一次入库）
                #   2. 索引行丢了（自愈 —— 老代码每次都重写，所以索引行一丢下次就能补上；
                #      增量之后不重写了，这个自愈能力得自己保住）
                #   3. force=True（强制重建）
                # 内容变了但路径没变 → 索引不用动（索引的是文件名，不是文件内容）。
                need_index = (row is None) or (row["fts_rowid"] is None) or force

                if need_index:
                    # 标签：扩展名 + 所在目录名
                    for tag in filter(None, [os.path.splitext(name)[1].lstrip(".").lower(),
                                             os.path.basename(dirpath)]):
                        con.execute("INSERT INTO tags(name) VALUES(?) ON CONFLICT(name) DO NOTHING", (tag,))
                        tag_id = con.execute("SELECT tag_id FROM tags WHERE name=?", (tag,)).fetchone()[0]
                        con.execute("INSERT OR IGNORE INTO asset_tags(asset_id, tag_id) VALUES(?,?)",
                                    (asset_id, tag_id))

                    # 全文索引：path / path_rev / tags。
                    # rowid 直接对齐 asset_id：FTS5 的 WHERE 也会被分词，
                    # 用原始 path 去删是删不掉的，只能靠 rowid 定位。
                    tag_names = " ".join(r["name"] for r in con.execute(
                        "SELECT t.name FROM tags t JOIN asset_tags at ON at.tag_id=t.tag_id "
                        "WHERE at.asset_id=? ORDER BY t.name", (asset_id,)))
                    con.execute("DELETE FROM assets_fts WHERE rowid=?", (asset_id,))
                    con.execute("INSERT INTO assets_fts(rowid, path, path_rev, tags) VALUES(?,?,?,?)",
                                (asset_id, fts_tokens(rel), fts_tokens_rev(rel),
                                 fts_tokens(tag_names)))

                done += 1
                # ⚠️ 阶段46：进度**每完成一个文件**就报一次，而且**立刻提交**。
                #
                #    以前是「每 50 个报一次 + 每 50 个提交一次」：
                #    进度是写进**当前事务**的，而前端是**另一个连接**在轮询
                #    —— 不提交它就看不见 → 界面上是 50、100、150 这样跳的
                #    （用户 2026-12-10 反馈：「完成一个显示一个」）。
                #
                #    提交提到「每完成一个」的成本：一次 fsync（几毫秒），
                #    比读一个几百 MB 的文件小得多 —— 划算。
                #    顺带两个好处：
                #      - 暂停更灵敏（以前要等 50 个文件才停）；
                #      - 写锁不长时间握着（别的请求读得更顺）。
                if progress:
                    progress(done, total)
                con.commit()
                con.execute("BEGIN IMMEDIATE")
                # 提交点 = 安全点。这里问一次要不要停。
                # ⚠️ 必须在提交**之后**才停 —— 停下时手上的事务
                #    已经落库了，下次继续不会白干。
                if stop_check is not None and stop_check():
                    stopped = True
                    break

        # 收尾再报一次。文件数不是 50 的整数倍时
        # （比如 34 个），上面那个每 50 一次的回调一次都不会触发，
        # 进度会停在最后一次整批的数上，永远差一截。
        if progress:
            progress(done, total)

        # 源文件被删掉了 → 库里的记录也要跟着删，否则预览会一直 404。
        # 这里用 seen 集合做差集。FTS 影子表不会自动级联，得按 rowid 手动清。
        #
        # ⚠️⚠️ **提前停下时绝对不能做这个清理**。
        # seen 只装了「已经处理过的那部分文件」——
        # 后面还没处理到的那些素材，它们的记录会被这个差集当成
        # 「源文件已删除」给抹掉，连缩略图记录一起删。
        # 结果：暂停一次 = 几万条素材记录凭空消失（虽然下次扫会回来，
        # 但缩略图要重新生成，几十秒到几十分钟白花）。
        if not stopped:
            for row in con.execute("SELECT asset_id, path FROM assets").fetchall():
                if row["path"] in seen:
                    continue
                if row["path"] in sidecars:
                    # 阶段52：这个文件**还在磁盘上**，只是不再算素材
                    # （相机元数据 .xml 之类）。
                    #
                    # ⚠️ **不进回收站** —— 回收站是给「用户把文件删了」用的，
                    #    这里的文件好好地躺在硬盘上，只是我们不再索引它。
                    #    进回收站的话，回收站里会多出 248 条「被删了」的假记录，
                    #    用户看着莫名其妙。
                    invalidate_derived(con, row["asset_id"])
                    con.execute("DELETE FROM assets_fts WHERE rowid=?", (row["asset_id"],))
                    con.execute("DELETE FROM asset_tags WHERE asset_id=?", (row["asset_id"],))
                    con.execute("DELETE FROM thumbs WHERE asset_id=?", (row["asset_id"],))
                    con.execute("DELETE FROM assets WHERE asset_id=?", (row["asset_id"],))
                    counts["unindexed"] += 1
                    continue
                # 阶段23：删之前先打包进回收站（文件拷回来可以一键恢复），
                # 顺手清掉转写索引里不会跟着外键级联走的残留行。
                forget_asset(con, row["asset_id"])
                con.execute("DELETE FROM assets_fts WHERE rowid=?", (row["asset_id"],))
                con.execute("DELETE FROM asset_tags WHERE asset_id=?", (row["asset_id"],))
                con.execute("DELETE FROM thumbs WHERE asset_id=?", (row["asset_id"],))
                con.execute("DELETE FROM assets WHERE asset_id=?", (row["asset_id"],))
                counts["removed"] += 1

        con.commit()
    except Exception:
        con.rollback()
        raise
    counts["stopped"] = stopped
    return counts


def check_changes(root: str, con: sqlite3.Connection, *,
                  skip_dirs: Iterable[str] = ()) -> dict[str, Any]:
    """只看素材文件夹有没有变动 —— **不读文件内容**（每个文件只 stat 一下）。

    阶段23：打开项目时自动查一遍，变了就提示用户点「同步」。

    返回 ``{"added", "removed", "modified", "unchanged", "total"}``：
      added      磁盘上有、库里没有
      removed    库里有、磁盘上没有
      modified   大小或修改时间跟库里不一样（**可能**内容变了，也可能只是被
                 touch 过；同步时 scan() 会重算哈希确认）
      unchanged  一模一样
      total      磁盘上的文件数

    走目录的规则跟 scan() 完全一样（跳过隐藏文件、跳过 skip_dirs），
    不然两边数出来的东西对不上。
    """
    skip_set = {os.path.abspath(d) for d in skip_dirs if d}
    known = {r[0]: (r[1], r[2]) for r in con.execute(
        "SELECT path, size_bytes, mtime FROM assets")}
    seen: set[str] = set()
    counts = {"added": 0, "removed": 0, "modified": 0, "unchanged": 0, "total": 0}

    for dirpath, dirnames, filenames in os.walk(root):
        if skip_set:
            dirnames[:] = [
                d for d in dirnames
                if os.path.abspath(os.path.join(dirpath, d)) not in skip_set]
        for name in filenames:
            if name.startswith("."):
                continue
            # 阶段52：边车文件（.xml）不算素材 —— 不算「新增」，也不算「删除」。
            #
            # ⚠️ 特别要注意「删除」那一头：
            #    老库（阶段52 之前扫的）里**有**这些 XML 的记录，
            #    它们不在 seen 里 → 按老逻辑会算成「248 个文件被删了」，
            #    界面上弹「有文件被删除」的提示 —— 吓人的假警报。
            #    文件好好地在那儿，只是我们不再索引它。
            if is_sidecar_name(name):
                continue
            full = os.path.join(dirpath, name)
            if not os.path.isfile(full):
                continue
            rel = os.path.relpath(full, root)
            counts["total"] += 1
            try:
                st = os.stat(full)
            except OSError:
                # 读不到属性：不当成「删除」，也不当成「新增」——
                # 同步时 scan() 会自己再判一次（权限 / iCloud 没下完）。
                seen.add(rel)
                continue
            seen.add(rel)
            old = known.get(rel)
            if old is None:
                counts["added"] += 1
            elif old[0] != st.st_size or old[1] != st.st_mtime:
                counts["modified"] += 1
            else:
                counts["unchanged"] += 1

    counts["removed"] = sum(
        1 for path in known
        if path not in seen and not is_sidecar_name(os.path.basename(path)))
    return counts


# ---------- ④ 搜索打印 ----------

@dataclass(frozen=True)
class Filters:
    """阶段5.3：搜索结果的筛选条件。

    语义跟主流搜索/网盘一致：
      - **同一个维度内多个值 = OR**（jpg 或 png 都算命中）
      - **不同维度之间 = AND**（既是 jpg 又在「旅行」目录下）

    全部可选，一个都不给就等于「不过滤」。
    """
    dirs: tuple[str, ...] = ()      # 目录（相对 root 的路径前缀），命中子目录
    exts: tuple[str, ...] = ()      # 扩展名（不含点），jpg / png / mp4
    tags: tuple[str, ...] = ()      # 标签名（tags 表里的名字）
    size_min: int | None = None     # 字节
    size_max: int | None = None
    date_from: float | None = None  # epoch 秒，mtime >= 它
    date_to: float | None = None    # epoch 秒，mtime <= 它
    # 阶段5.4：按**拍摄日期**筛（不是文件修改时间）。
    # shot_date 存的是 'YYYY-MM-DD' 文本，字符串比较天然就是日期比较
    # （'2026-07-13' < '2026-07-14'），不用转 epoch。
    shot_from: str | None = None    # 'YYYY-MM-DD'，shot_date >= 它
    shot_to: str | None = None      # 'YYYY-MM-DD'，shot_date <= 它
    # 「只看没认出拍摄日期的」—— 认不出的那些 shot_date 是 NULL。
    shot_undated: bool = False

    def is_empty(self) -> bool:
        return not (self.dirs or self.exts or self.tags
                    or self.size_min is not None or self.size_max is not None
                    or self.date_from is not None or self.date_to is not None
                    or self.shot_from is not None or self.shot_to is not None
                    or self.shot_undated)

    def as_dict(self) -> dict[str, Any]:
        """回显给前端，让它知道自己到底发了什么筛选条件。"""
        return {
            "dirs": list(self.dirs), "exts": list(self.exts), "tags": list(self.tags),
            "size_min": self.size_min, "size_max": self.size_max,
            "date_from": self.date_from, "date_to": self.date_to,
            "shot_from": self.shot_from, "shot_to": self.shot_to,
            "shot_undated": self.shot_undated,
        }


def parse_shot_date(value: str) -> str | None:
    """校验 'YYYY-MM-DD' 格式的拍摄日期，返回原字符串；空串返回 None。

    ⚠️ shot_date 存的是**文本**，筛选时是字符串比较。
    所以这里必须严格校验格式 —— 传个 "2026-13-45" 或者 "abc" 进去，
    字符串比较不会报错，只会静悄悄地返回一堆错的结果。
    """
    v = (value or "").strip()
    if not v:
        return None
    try:
        datetime.strptime(v, "%Y-%m-%d")
    except ValueError:
        raise ValueError(f"bad_shot_date: {value}")
    return v


def parse_date(value: str, end_of_day: bool = False) -> float | None:
    """把 'YYYY-MM-DD'（或 'YYYY-MM-DD HH:MM'）转成 epoch 秒。

    date_from 取当天 00:00:00，date_to 取当天 23:59:59.999 ——
    否则「2024-05-01 到 2024-05-01」会把当天所有文件都漏掉。
    """
    v = (value or "").strip()
    if not v:
        return None
    for fmt in ("%Y-%m-%d", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            dt = datetime.strptime(v, fmt)
        except ValueError:
            continue
        if fmt == "%Y-%m-%d" and end_of_day:
            dt = dt.replace(hour=23, minute=59, second=59, microsecond=999000)
        return dt.timestamp()
    raise ValueError(f"bad_date: {value}")


def _like_escape(text: str) -> str:
    """转义 LIKE 里的通配符。

    ⚠️ 不转义的话，目录名里有个 % 或 _ 就会变成通配符，匹配范围完全跑偏
    （用户搜「100%」会匹配到「100X」）。配合 ESCAPE '\\' 使用。
    """
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _filter_sql(f: Filters) -> tuple[str, list[Any]]:
    """把筛选条件翻译成 SQL 片段 + 参数。

    片段里的表别名固定是 a（assets）和 t（tags），
    跟 search() / search_count() 里的 FROM 子句对得上。
    """
    parts: list[str] = []
    params: list[Any] = []

    if f.dirs:
        ors = []
        for d in f.dirs:
            dd = d.replace("/", os.sep).strip(os.sep)
            if not dd:
                continue
            # 用 path 前缀匹配而不是精确匹配目录名 ——
            # 这样选「旅行」能连带命中「旅行/2024」下面的文件。
            ors.append("a.path LIKE ? ESCAPE '\\'")
            params.append(_like_escape(dd + os.sep) + "%")
        if ors:
            parts.append("(" + " OR ".join(ors) + ")")

    if f.exts:
        ors = []
        for e in f.exts:
            ext = e.lower().lstrip(".")
            if not ext:
                continue
            # '%.jpg' 匹配的是「路径以 .jpg 结尾」，也就是扩展名 ——
            # 文件名中间的 .jpg 不算（那不是扩展名）。
            # ⚠️ 只转义 ext 部分，前面的 % 是**通配符**不能转义，
            # 否则会变成匹配字面的「%.jpg」。
            ors.append("lower(a.path) LIKE ? ESCAPE '\\'")
            params.append("%" + _like_escape("." + ext))
        if ors:
            parts.append("(" + " OR ".join(ors) + ")")

    if f.tags:
        ors = []
        for t in f.tags:
            ors.append(
                "EXISTS (SELECT 1 FROM asset_tags at JOIN tags tg ON tg.tag_id = at.tag_id "
                "WHERE at.asset_id = a.asset_id AND lower(tg.name) = ?)")
            params.append(t.lower())
        if ors:
            parts.append("(" + " OR ".join(ors) + ")")

    if f.size_min is not None:
        parts.append("a.size_bytes >= ?")
        params.append(f.size_min)
    if f.size_max is not None:
        parts.append("a.size_bytes <= ?")
        params.append(f.size_max)
    if f.date_from is not None:
        parts.append("a.mtime >= ?")
        params.append(f.date_from)
    if f.date_to is not None:
        parts.append("a.mtime <= ?")
        params.append(f.date_to)

    # 阶段5.4：拍摄日期。shot_date 是 'YYYY-MM-DD' 文本，
    # 直接用字符串比较（ISO 格式的字典序 == 时间序）。
    if f.shot_from is not None:
        parts.append("a.shot_date >= ?")
        params.append(f.shot_from)
    if f.shot_to is not None:
        parts.append("a.shot_date <= ?")
        params.append(f.shot_to)
    if f.shot_undated:
        # 认不出拍摄日期的（shot_date 是 NULL）。
        # ⚠️ SQL 里 NULL 跟任何值比较都是 NULL（不是 true），
        # 所以上面两个范围条件天然**不会**命中 NULL 行 —— 不用额外处理。
        parts.append("a.shot_date IS NULL")

    return (" AND ".join(parts), params)


def filter_sql(f: Filters) -> tuple[str, list[Any]]:
    """**公开版**的 _filter_sql —— 给别的模块复用同一套筛选逻辑。

    阶段16：「看画面」板块的筛选条件要跟「搜台词」一样，
    所以两边必须用**同一份** SQL 片段生成器 ——
    不然改了一边的筛选规则，另一边就悄悄不一样了。

    返回的片段里表别名固定是 a（assets），调用方的 FROM 子句要保证这一点。
    """
    return _filter_sql(f)


SORTS = ("relevance", "mtime_desc", "mtime_asc", "size_desc", "size_asc",
         "shot_desc", "shot_asc")


def _order_by(sort: str, has_query: bool) -> str:
    """把排序关键字翻成 ORDER BY 片段。

    relevance（相关度）只有有关键词时才有意义 —— 浏览模式（没关键词）
    下 bm25 是 0，按它排等于没排，所以退化成按修改时间倒序。
    """
    if sort == "relevance" and has_query:
        return "ORDER BY score"
    if sort == "mtime_desc":
        return "ORDER BY a.mtime DESC"
    if sort == "mtime_asc":
        return "ORDER BY a.mtime ASC"
    if sort == "size_desc":
        return "ORDER BY a.size_bytes DESC"
    if sort == "size_asc":
        return "ORDER BY a.size_bytes ASC"
    if sort == "shot_desc":
        # 拍摄日期新的在前。NULL（认不出日期的）排最后 ——
        # SQLite 里 NULL 在 DESC 时本来就排最后，但写明确一点更保险。
        return "ORDER BY a.shot_date IS NULL, a.shot_date DESC"
    if sort == "shot_asc":
        return "ORDER BY a.shot_date IS NULL, a.shot_date ASC"
    return "ORDER BY a.mtime DESC"


def search(con: sqlite3.Connection, query: str, *,
           filters: Filters | None = None,
           sort: str = "relevance",
           limit: int | None = None,
           offset: int = 0) -> list[sqlite3.Row]:
    """搜索素材。

    阶段5.3 之后支持两种模式：
      - **关键词模式**（query 非空）：走 FTS5 全文索引，排序默认按相关度。
      - **浏览模式**（query 为空）：不碰 FTS 表，直接按筛选条件列素材。
        没关键词也能用筛选器 —— 「这个月拍的 jpg，超过 5MB」就是纯筛选。

    limit / offset 用于分页。都不给的话返回全部（命令行版的旧行为）。
    """
    f = filters or Filters()
    q = (query or "").strip()
    where_f, params_f = _filter_sql(f)

    if q:
        sql = """
        SELECT a.asset_id, a.path, a.sha256, a.size_bytes, a.mtime, a.shot_date,
               bm25(assets_fts, %s) AS score,
               t.thumb_path AS thumb_path
        FROM assets_fts f
        JOIN assets a ON a.asset_id = f.rowid
        LEFT JOIN thumbs t ON t.asset_id = a.asset_id
        WHERE assets_fts MATCH ?%s
        %s
        """ % (", ".join(str(w) for w in FTS_WEIGHTS),
               (" AND " + where_f) if where_f else "",
               _order_by(sort, True))
        params = [fts_query(q)] + params_f
    else:
        sql = """
        SELECT a.asset_id, a.path, a.sha256, a.size_bytes, a.mtime, a.shot_date,
               0.0 AS score,
               t.thumb_path AS thumb_path
        FROM assets a
        LEFT JOIN thumbs t ON t.asset_id = a.asset_id
        WHERE 1=1%s
        %s
        """ % ((" AND " + where_f) if where_f else "",
               _order_by(sort, False))
        params = list(params_f)

    if limit is not None:
        sql += " LIMIT ? OFFSET ?"
        params += [limit, offset]
    return con.execute(sql, params).fetchall()


def search_count(con: sqlite3.Connection, query: str, *,
                 filters: Filters | None = None) -> int:
    """命中总数（不受分页影响）。

    单独查一次，而不是靠「取 limit+1 条」猜 ——
    前端要显示「共 137 条」，靠猜拿不到真实总数。
    """
    f = filters or Filters()
    q = (query or "").strip()
    where_f, params_f = _filter_sql(f)

    if q:
        sql = """
        SELECT count(*)
        FROM assets_fts f
        JOIN assets a ON a.asset_id = f.rowid
        WHERE assets_fts MATCH ?%s
        """ % ((" AND " + where_f) if where_f else "")
        params = [fts_query(q)] + params_f
    else:
        sql = "SELECT count(*) FROM assets a WHERE 1=1%s" % (
            (" AND " + where_f) if where_f else "")
        params = list(params_f)
    return int(con.execute(sql, params).fetchone()[0])


# ---------- 阶段31/32：搜索历史 ----------

# 搜索历史分两种模式（阶段32）。
#
# 「搜文件名」和「搜说过的内容」是**两个功能** ——
# 用户要的是「我刚才搜过什么」，但这两个功能的「搜过」不是一回事：
# 搜文件名找的是「哪个文件」，搜内容找的是「哪句话」。
# 混在一份列表里 → 搜「等一下」在内容模式出现的记录，
# 会挤掉搜文件名模式真正想找的东西。
#
# ⚠️ 这不只是显示上的分开 —— 后端也分开存，
#    不然同一个词在两个模式下会**共用一个 hits 计数**，
#    「常用」那个排名就串了。
#
# ⚠️ 阶段49：看画面板块的三个功能也**各有一份**。
#    用户的要求：「和「搜台词」那两个功能一样的，
#    每个功能一个独立浏览记录」。
#    所以一共五份：
#      name          搜台词 · 搜文件名
#      content       搜台词 · 搜说过的内容
#      vision_file   看画面 · 搜文件名
#      vision_person 看画面 · 搜人物
#      vision_scene  看画面 · 搜画面内容
#
#    ⚠️ 两个板块的「搜文件名」是**两份** ——
#    跟「当前关键词」一个道理（阶段41）：
#    共用区共用的是**控件**，不是**内容**。
SEARCH_MODES = ("name", "content",
                "vision_file", "vision_person", "vision_scene")


def record_search(con: sqlite3.Connection, query: str,
                  mode: str = "name") -> None:
    """记一次搜索（阶段31/32）。

    同一个词重复搜（**同一个模式下**）→ 次数 +1、时间更新；
    没搜过 → 新增一条。

    ⚠️ 只记**搜的词**，不记筛选条件 ——
       用户想找的是「我刚才搜过什么」，不是「我刚才用什么条件搜的」。

    ⚠️ mode 认不出来的一律当 'name' ——
       宁可记错一边，也不要因为一个脏参数整个丢掉这条记录。
    """
    q = (query or "").strip()
    if not q:
        return
    m = mode if mode in SEARCH_MODES else "name"
    now = time.time()
    row = con.execute(
        "SELECT hits FROM search_history WHERE mode=? AND query=?",
        (m, q)).fetchone()
    if row is None:
        con.execute(
            "INSERT INTO search_history(mode, query, hits, last_used_at)"
            " VALUES(?,?,?,?)",
            (m, q, 1, now))
    else:
        con.execute(
            "UPDATE search_history SET hits=hits+1, last_used_at=?"
            " WHERE mode=? AND query=?",
            (now, m, q))


def delete_search(con: sqlite3.Connection, query: str,
                  mode: str = "name") -> bool:
    """删掉一条搜索记录（阶段32）。

    返回 True = 确实删掉了；False = 本来就没有这条。

    ⚠️ 只删**这一个模式**下的那一条 ——
       「搜文件名」和「搜说过的内容」各有各的记录，
       删一边不影响另一边（阶段32）。
    """
    q = (query or "").strip()
    if not q:
        return False
    m = mode if mode in SEARCH_MODES else "name"
    cur = con.execute(
        "DELETE FROM search_history WHERE mode=? AND query=?", (m, q))
    return cur.rowcount > 0


def search_history(con: sqlite3.Connection, *,
                   limit: int = 10,
                   frequent: int = 5,
                   mode: str = "name") -> dict[str, Any]:
    """取搜索历史（阶段31/32）。

    返回：
        items    最近搜过的（按最后搜索时间倒序，最多 limit 条；
                  limit=0 → 全部，「查看所有搜索历史」那个面板要用）
        frequent 搜得最多的（按次数倒序），
                  ⚠️ **去掉已经在 items 里的** —— 同一个词不重复显示两遍
        total    这个模式下，一共搜过多少个不同的词

    ⚠️ **只返回这个 mode 的**（阶段32）——
       两个模式的历史是分开的，不混。
    """
    m = mode if mode in SEARCH_MODES else "name"
    total = int(con.execute(
        "SELECT count(*) FROM search_history WHERE mode=?",
        (m,)).fetchone()[0])

    if limit > 0:
        rows = con.execute(
            "SELECT query, hits, last_used_at FROM search_history "
            "WHERE mode=? ORDER BY last_used_at DESC LIMIT ?",
            (m, limit)).fetchall()
    else:
        rows = con.execute(
            "SELECT query, hits, last_used_at FROM search_history "
            "WHERE mode=? ORDER BY last_used_at DESC",
            (m,)).fetchall()
    items = [{"query": r[0], "hits": int(r[1]), "last_used_at": float(r[2])}
             for r in rows]

    # 「常用」= 搜过**至少两次**的词。
    # ⚠️ 只搜过一次的词不算「常用」—— 放进去会让这个组变得没意义。
    #    那些词在「最近搜过」那组里已经能看见。
    seen = {it["query"] for it in items}
    frows = con.execute(
        "SELECT query, hits, last_used_at FROM search_history "
        "WHERE mode=? AND hits >= 2 "
        "ORDER BY hits DESC, last_used_at DESC", (m,)).fetchall()
    freq: list[dict[str, Any]] = []
    for r in frows:
        if r[0] in seen:
            continue
        seen.add(r[0])
        freq.append({"query": r[0], "hits": int(r[1]),
                     "last_used_at": float(r[2])})
        if len(freq) >= frequent:
            break
    return {"items": items, "frequent": freq, "total": total}


def facets(con: sqlite3.Connection) -> dict[str, Any]:
    """列出库里有哪些可筛的维度（目录 / 扩展名 / 标签 / 大小范围 / 时间范围）。

    前端要靠它把筛选下拉框填上 —— 不然用户不知道能筛什么。
    """
    rows = con.execute("SELECT path FROM assets").fetchall()

    dir_counts: dict[str, int] = {}
    ext_counts: dict[str, int] = {}
    shot_conflicts = 0
    for r in rows:
        p = r["path"]
        # 目录：算「路径里所有层级的目录名」的祖先链，
        # 这样「旅行」和「旅行/2024」都会出现在列表里，各自带自己的计数。
        d = os.path.dirname(p)
        if d:
            parts = d.split(os.sep)
            for i in range(1, len(parts) + 1):
                anc = os.sep.join(parts[:i])
                dir_counts[anc] = dir_counts.get(anc, 0) + 1
        # 扩展名
        base = os.path.basename(p)
        if "." in base[1:]:
            ext = base.rsplit(".", 1)[1].lower()
            if ext:
                ext_counts[ext] = ext_counts.get(ext, 0) + 1
        # 阶段52：目录名日期和文件名日期不一致的个数（相机时钟跨夜会差一天）。
        # 报出来是为了让用户知道「为什么这个素材的日期是 4-19 而不是 4-20」。
        if shot_date_conflict_of(p):
            shot_conflicts += 1

    tag_rows = con.execute(
        "SELECT t.name, count(*) AS n FROM tags t JOIN asset_tags at ON at.tag_id = t.tag_id "
        "GROUP BY t.name ORDER BY n DESC, t.name").fetchall()

    stats = con.execute(
        "SELECT min(size_bytes) AS smin, max(size_bytes) AS smax, "
        "min(mtime) AS mmin, max(mtime) AS mmax FROM assets"
    ).fetchone()
    size_min, size_max, mtime_min, mtime_max = (
        stats["smin"], stats["smax"], stats["mmin"], stats["mmax"])

    # 阶段5.4：拍摄日期的范围，以及「有多少素材认不出拍摄日期」。
    # 后者要告诉前端 —— 否则用户筛了个日期范围，
    # 少了 20 个文件却不知道为什么，会以为程序有 bug。
    shot_stats = con.execute(
        "SELECT min(shot_date) AS smin, max(shot_date) AS smax, "
        "count(shot_date) AS dated, count(*) AS total FROM assets"
    ).fetchone()

    def iso(ts: float | None) -> str | None:
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d") if ts else None

    return {
        "dirs": [{"path": k.replace(os.sep, "/"), "count": v}
                 for k, v in sorted(dir_counts.items(), key=lambda kv: (-kv[1], kv[0]))],
        "exts": [{"ext": k, "count": v}
                 for k, v in sorted(ext_counts.items(), key=lambda kv: (-kv[1], kv[0]))],
        "tags": [{"name": r["name"], "count": r["n"]} for r in tag_rows],
        "size": {"min": size_min or 0, "max": size_max or 0},
        "date": {"min": iso(mtime_min), "max": iso(mtime_max)},
        "shot": {
            "min": shot_stats["smin"],
            "max": shot_stats["smax"],
            "dated": int(shot_stats["dated"] or 0),
            "undated": int(shot_stats["total"] or 0) - int(shot_stats["dated"] or 0),
            # 阶段52：目录名日期和文件名日期对不上的个数。
            "conflicts": shot_conflicts,
        },
        "total_assets": len(rows),
    }


# ---------- 阶段5.2：重复文件视图 ----------

def duplicates(con: sqlite3.Connection, *,
               filters: Filters | None = None,
               sort: str = "wasted",
               limit: int = 50,
               offset: int = 0) -> dict[str, Any]:
    """找出内容重复的素材（同一份内容存了好几遍）。

    **按 sha256 分组**，不按路径 —— 路径只是「这份内容放在哪」，
    sha256 才是「内容是不是一样」。改了名字的副本照样能查出来。

    返回每一组重复：
      - sha256：内容指纹（同一组的都一样）
      - copies：这一组有几份
      - size_bytes：单份大小
      - wasted_bytes：冗余占用的空间 = (copies - 1) × size
        （留一份就够，多的都是浪费）
      - paths：每一份的路径

    **筛选条件的语义**：先筛出符合条件的素材，再在**这些素材内部**找重复。
    不是「先找全库重复，再看哪几份符合条件」——
    后者会出现「只显示 3 份里的 1 份」这种看不懂的结果。
    """
    f = filters or Filters()
    where_f, params_f = _filter_sql(f)

    # HAVING count(*) > 1 —— 只保留出现多次的 sha256。
    # ⚠️ 冗余空间用 (count-1) 而不是 count：留一份是必要的，
    # 多出来的那些才是浪费。
    sql = """
    SELECT sha256,
           count(*) AS copies,
           max(size_bytes) AS size_bytes,
           (count(*) - 1) * max(size_bytes) AS wasted_bytes,
           min(mtime) AS oldest_mtime
    FROM assets a
    WHERE 1=1%s
    GROUP BY sha256
    HAVING count(*) > 1
    %s
    """ % ((" AND " + where_f) if where_f else "", _dup_order_by(sort))
    params = list(params_f)

    # 先数总共有多少组（分页要用，不能靠 limit+1 猜）
    count_sql = """
    SELECT count(*) FROM (
      SELECT sha256 FROM assets a
      WHERE 1=1%s
      GROUP BY sha256
      HAVING count(*) > 1
    )
    """ % ((" AND " + where_f) if where_f else "")
    total_groups = int(con.execute(count_sql, params).fetchone()[0])

    # 分页
    sql += " LIMIT ? OFFSET ?"
    rows = con.execute(sql, params + [limit, offset]).fetchall()

    # 总统计（不受分页影响）。
    # ⚠️ 必须在提前 return 之前算 —— 否则「翻到最后一页之后」
    # total 会变成 0，前端就显示「共 0 组」，跟实际对不上。
    stat_sql = """
    SELECT count(*) AS groups_n,
           sum(copies) AS files_n,
           sum(wasted) AS wasted_n
    FROM (
      SELECT count(*) AS copies, (count(*) - 1) * max(size_bytes) AS wasted
      FROM assets a
      WHERE 1=1%s
      GROUP BY sha256
      HAVING count(*) > 1
    )
    """ % ((" AND " + where_f) if where_f else "")
    st = con.execute(stat_sql, params).fetchone()

    if not rows:
        return {"groups": [], "total_groups": total_groups,
                "total_files": int(st["files_n"] or 0),
                "total_wasted": int(st["wasted_n"] or 0),
                "sort": sort}

    # 把每一组的明细路径拉出来。
    # 用 IN 而不是 JOIN：JOIN 会把分组结果打散（一个 sha256 出现 N 次），
    # 再 GROUP BY 就得重新算一遍，绕远路。
    #
    # ⚠️ 明细也必须带筛选条件 —— 分组时按筛选算的，
    # 明细却不筛的话会出现「组里说 2 份，却列了 3 条路径」的不一致。
    shas = [r["sha256"] for r in rows]
    placeholders = ",".join("?" * len(shas))
    detail_sql = f"""
    SELECT a.asset_id, a.path, a.sha256, a.size_bytes, a.mtime,
           t.thumb_path AS thumb_path
    FROM assets a
    LEFT JOIN thumbs t ON t.asset_id = a.asset_id
    WHERE a.sha256 IN ({placeholders})%s
    ORDER BY a.path
    """ % ((" AND " + where_f) if where_f else "")
    detail: dict[str, list[sqlite3.Row]] = {s: [] for s in shas}
    for row in con.execute(detail_sql, shas + list(params_f)).fetchall():
        detail[row["sha256"]].append(row)

    groups = []
    for r in rows:
        members = detail.get(r["sha256"], [])
        groups.append({
            "sha256": r["sha256"],
            "copies": r["copies"],
            "size_bytes": r["size_bytes"],
            "wasted_bytes": r["wasted_bytes"],
            "oldest_mtime": r["oldest_mtime"],
            "paths": [m["path"] for m in members],
            "asset_ids": [m["asset_id"] for m in members],
            "thumb_path": members[0]["thumb_path"] if members else None,
        })

    # 总统计（不受分页影响）—— 已在上面提前算好
    return {
        "groups": groups,
        "total_groups": total_groups,
        "total_files": int(st["files_n"] or 0),
        "total_wasted": int(st["wasted_n"] or 0),
        "sort": sort,
    }


def _dup_order_by(sort: str) -> str:
    """重复组的排序。

    wasted（浪费空间最多）排第一 —— 这是用户最关心的：
    先清掉最占地方的重复。
    """
    if sort == "wasted":
        return "ORDER BY wasted_bytes DESC, copies DESC"
    if sort == "copies":
        return "ORDER BY copies DESC, wasted_bytes DESC"
    if sort == "size":
        return "ORDER BY size_bytes DESC, copies DESC"
    if sort == "oldest":
        return "ORDER BY oldest_mtime ASC"
    return "ORDER BY wasted_bytes DESC, copies DESC"


def duplicates_summary(con: sqlite3.Connection) -> dict[str, Any]:
    """重复文件的总览（不受筛选影响）。

    给页面顶部显示「你的库里有 12 组重复，白占了 340MB」。
    """
    row = con.execute(
        "SELECT count(*) AS groups_n, sum(copies) AS files_n, sum(wasted) AS wasted_n "
        "FROM (SELECT count(*) AS copies, (count(*) - 1) * max(size_bytes) AS wasted "
        "      FROM assets GROUP BY sha256 HAVING count(*) > 1)"
    ).fetchone()
    total_assets = con.execute("SELECT count(*) FROM assets").fetchone()[0]
    return {
        "duplicate_groups": int(row["groups_n"] or 0),
        "duplicate_files": int(row["files_n"] or 0),
        "wasted_bytes": int(row["wasted_n"] or 0),
        "total_assets": int(total_assets),
    }


def main() -> None:
    # ⚠️ `python3 -I` 会**不把脚本所在目录放进 sys.path**（3.11 起 -I 隐含 -P）。
    # 于是 `import transcript` / `import thumbs` / `import videoframe` 全部
    # ModuleNotFoundError（实测）。
    #
    # 但 README 里到处写着「核心模块 -I 必须能跑」，测试也是 `-I` 起的。
    # 所以这里**在运行时**把本目录补回 sys.path ——
    # 模块顶层的 import 列表仍然全是标准库，纪律没破。
    # （tests/_common.py 用的是同一招。）
    _here = str(Path(__file__).resolve().parent)
    if _here not in sys.path:
        sys.path.insert(0, _here)

    ap = argparse.ArgumentParser(description="阶段0 EPK数据库")
    ap.add_argument("cmd", choices=["init", "scan", "search", "thumbs", "rebuild",
                                    "health", "facets", "dups",
                                    "asr", "search-content",
                                    "transcript-health",
                                    # 阶段20：人工标签
                                    "mark", "unmark", "marked",
                                    # 阶段21：人脸
                                    "face-run", "face-cluster", "people",
                                    "face-health",
                                    # 阶段21b：参考人物（上传肖像照片）
                                    "people-refs"])
    ap.add_argument("--root", default="./sample")
    ap.add_argument("--q", default="")
    # 阶段20：哪个库。默认还是当前目录的 mini_media.db，
    # 但花絮库在别的盘上（示例素材库/.素材库/mini_media.db），
    # 不给这个参数就只能 cd 过去跑。
    ap.add_argument("--db", default=DB_PATH,
                    help=f"库文件路径（默认 {DB_PATH}）")
    # 阶段20：人工标签用。
    ap.add_argument("--asset-id", type=int, default=None,
                    help="mark/unmark：给哪个素材打标签（asset_id）")
    ap.add_argument("--tag-name", default=SENSITIVE_TAG,
                    help=f"mark/unmark：标签名（默认 {SENSITIVE_TAG}）")
    ap.add_argument("--note", default="", help="mark：为什么打这个标签")
    # 阶段11：asr / search-content 用。留给「直接点名几个文件」的用法。
    ap.add_argument("paths", nargs="*",
                    help="asr：要转写的文件或目录（不给就转整库）")
    ap.add_argument("--force", action="store_true",
                    help="asr：无视已有记录，全部重跑")
    ap.add_argument("--retag", action="store_true",
                    help="重建索引时连标签一起重算（需要 --root）")
    # ---- 阶段5.3：筛选 ----
    ap.add_argument("--dir", default="", help="按目录筛（可重复：--dir 旅行 --dir 海边）")
    ap.add_argument("--ext", default="", help="按扩展名筛（逗号分隔：jpg,png）")
    ap.add_argument("--tag", default="", help="按标签筛（逗号分隔）")
    ap.add_argument("--size-min", type=int, default=None, help="大小下限（字节）")
    ap.add_argument("--size-max", type=int, default=None, help="大小上限（字节）")
    ap.add_argument("--date-from", default="", help="修改时间下限 YYYY-MM-DD")
    ap.add_argument("--date-to", default="", help="修改时间上限 YYYY-MM-DD")
    # ---- 阶段5.4：按拍摄日期筛 ----
    ap.add_argument("--shot-from", default="", help="拍摄日期下限 YYYY-MM-DD")
    ap.add_argument("--shot-to", default="", help="拍摄日期上限 YYYY-MM-DD")
    ap.add_argument("--shot-undated", action="store_true",
                    help="只看认不出拍摄日期的素材")
    ap.add_argument("--sort", default="relevance",
                    choices=list(SORTS), help="排序方式")
    ap.add_argument("--dup-sort", default="wasted",
                    choices=["wasted", "copies", "size", "oldest"],
                    help="重复组的排序方式")
    ap.add_argument("--limit", type=int, default=0, help="最多显示几条（0=全部）")
    # ---- 阶段21：人脸 ----
    ap.add_argument("--threshold", type=float, default=None,
                    help="face-cluster：判定「同一个人」的余弦相似度下限（默认 0.30）")
    ap.add_argument("--cluster", type=int, action="append", default=None,
                    help="people：按簇号查（可重复：--cluster 1 --cluster 2 = 两人都出镜）")
    # 阶段21b：参考人物
    ap.add_argument("--name", default="",
                    help="people-refs：人物名字（add / pick / remove 用）")
    ap.add_argument("--photo", action="append", default=None,
                    help="people-refs add：参考照片路径（可重复，建议 3–4 张）")
    ap.add_argument("--photo-id", type=int, default=None,
                    help="people-refs pick：哪张照片（people-refs list 里能看到）")
    ap.add_argument("--face", type=int, default=None,
                    help="people-refs pick：选第几张脸（从 0 数）")
    ap.add_argument("--full", action="store_true",
                    help="people-refs assign：全部重算（清掉再重挑，不能和 --name 一起用）")
    args = ap.parse_args()

    con = sqlite3.connect(args.db)
    con.row_factory = sqlite3.Row
    # ⚠️ 阶段20：外键要开 —— 否则 manual_tags 里的行在素材被删时不会级联清掉，
    #    留下指向不存在素材的孤儿人工标签（那正好是 AI 侧要跳过的东西，
    #    留个孤儿 id 没意义，还会让「跳过名单」看起来比实际大）。
    con.execute("PRAGMA foreign_keys=ON")
    init_db(con)
    try:
        if args.cmd == "init":
            tables = [r[0] for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
            print("已建表：", ", ".join(tables))
        elif args.cmd == "scan":
            print(scan(args.root, con))
        elif args.cmd == "rebuild":
            # 只重建索引，不重扫文件夹 —— 一个字节的文件内容都不用读。
            print(rebuild_index(con, retag=args.retag, root=args.root))
        elif args.cmd == "health":
            h = index_health(con)
            print(f"素材 {h['assets']} 条，索引 {h['indexed']} 行，"
                  f"缺 {h['missing']} 行，多 {h['orphan']} 行 → "
                  f"{'健康' if h['healthy'] else '需要重建'}")
            if h["missing_samples"]:
                print("  缺索引的样例：", h["missing_samples"])
        elif args.cmd == "facets":
            # 列出库里能按什么筛 —— 前端筛选面板靠它填下拉框。
            data = facets(con)
            print(f"素材 {data['total_assets']} 条")
            print("\n目录：")
            for d in data["dirs"][:40]:
                print(f"  {d['path']:<40} {d['count']}")
            print("\n扩展名：")
            for e in data["exts"]:
                print(f"  {e['ext']:<10} {e['count']}")
            print("\n标签：")
            for t in data["tags"][:40]:
                print(f"  {t['name']:<40} {t['count']}")
            print("\n大小范围：", data["size"])
            print("时间范围：", data["date"])
            # 阶段5.4：拍摄日期范围 + 有多少素材认不出日期。
            print("拍摄日期范围：", data["shot"]["min"], "~", data["shot"]["max"],
                  f"（有日期 {data['shot']['dated']}，"
                  f"认不出 {data['shot']['undated']}）")
        elif args.cmd == "thumbs":
            # 派生数据可以随时重建，单独跑也行。
            from thumbs import ensure_thumbs, prune_orphan_files, resolve_cache_dir
            cdir = resolve_cache_dir()
            print(ensure_thumbs(con, args.root, cdir))
            print("清理孤儿缩略图：", prune_orphan_files(con, cdir))
        elif args.cmd == "search":
            f = build_filters(args)
            hits = search(con, args.q, filters=f, sort=args.sort,
                          limit=args.limit or None)
            total = search_count(con, args.q, filters=f)
            if not hits:
                print("无结果")
            for h in hits:
                date = datetime.fromtimestamp(h["mtime"]).strftime("%Y-%m-%d")
                # 阶段5.4：拍摄日期。有就显示，没有就显示「—」（别假装没有这回事）。
                shot = h["shot_date"] or "—"
                print(f"{h['path']}\t{h['sha256'][:12]}\t{h['size_bytes']}\t"
                      f"{date}\t{shot}\tscore={h['score']:.3f}")
            if len(hits) < total:
                print(f"（共 {total} 条，显示 {len(hits)} 条）")
        elif args.cmd == "asr":
            # 阶段11：语音转写。模型在另一个 venv 里跑，这里只编排 + 写库。
            print(asr_command(con, args))
        elif args.cmd == "search-content":
            # 阶段11：搜「视频里说的某句话」。
            print_content_search(con, args)
        elif args.cmd == "transcript-health":
            import transcript as _tx
            print(_tx.transcript_health(con))
        elif args.cmd == "dups":
            # 阶段5.2：重复文件视图。
            f = build_filters(args)
            result = duplicates(con, filters=f, sort=args.dup_sort,
                                limit=args.limit or 50)
            if not result["groups"]:
                print("没有重复文件")
            for g in result["groups"]:
                print(f"\n[{g['copies']} 份 · 每份 {g['size_bytes']} 字节 · "
                      f"冗余 {g['wasted_bytes']} 字节]  sha256={g['sha256'][:12]}")
                for p in g["paths"]:
                    print(f"    {p}")
            print(f"\n共 {result['total_groups']} 组重复，"
                  f"{result['total_files']} 个文件，"
                  f"冗余 {result['total_wasted']} 字节")
        elif args.cmd == "mark":
            # 阶段20：给素材打人工标签（默认「审核敏感」）。
            if args.asset_id is None:
                print("用法：mini_media_db.py mark --asset-id 770 [--note '为什么']")
            else:
                row = con.execute("SELECT path FROM assets WHERE asset_id=?",
                                  (args.asset_id,)).fetchone()
                if row is None:
                    print(f"库里没有 asset_id={args.asset_id}")
                else:
                    new = set_manual_tag(con, args.asset_id, args.tag_name,
                                         note=args.note)
                    con.commit()
                    print(f"{'已打标签' if new else '标签已存在（更新备注）'}："
                          f"{args.tag_name} → asset_id={args.asset_id}  {row['path']}")
        elif args.cmd == "unmark":
            if args.asset_id is None:
                print("用法：mini_media_db.py unmark --asset-id 770")
            else:
                ok = clear_manual_tag(con, args.asset_id, args.tag_name)
                con.commit()
                print(f"{'已摘掉' if ok else '本来就没有'}："
                      f"{args.tag_name} asset_id={args.asset_id}")
        elif args.cmd == "marked":
            # 阶段20：列出所有人工标签。AI 侧拿它当「跳过名单」。
            rows = list_manual_tags(con)
            if not rows:
                print("没有任何人工标签")
            for r in rows:
                print(f"  asset_id={r['asset_id']:<6} {r['tag']}  {r['path']}"
                      + (f"   # {r['note']}" if r["note"] else ""))
            print(f"\n共 {len(rows)} 条人工标签")
        elif args.cmd in ("face-run", "face-cluster", "people", "face-health"):
            # 阶段21：人脸。延迟 import —— 核心层必须保持 `python3 -I` 能跑。
            print(face_command(con, args))
        elif args.cmd == "people-refs":
            # 阶段21b：参考人物。同样延迟 import。
            print(people_refs_command(con, args))
    finally:
        con.close()


# 阶段21b：people-refs 的子命令。
#   people-refs add    --name 测试人物A --photo a.jpg --photo b.jpg
#   people-refs list
#   people-refs pick   --name 测试人物A --photo-id 3 --face 1
#   people-refs remove --name 测试人物A
#   people-refs assign [--name 测试人物A] [--full]
#   people-refs calibrate [--name 测试人物A]
PEOPLE_REFS_SUBS = ["add", "list", "pick", "remove", "assign", "calibrate"]


def people_refs_command(con: sqlite3.Connection, args: Any) -> str:
    """阶段21b：参考人物（用户上传肖像照片）的命令行。

    用法：
        people-refs add    --name 测试人物A --photo a.jpg --photo b.jpg [--threshold 0.35]
        people-refs list
        people-refs pick   --name 测试人物A --photo-id 3 --face 1
        people-refs remove --name 测试人物A

    ⚠️ **延迟 import**（跟 face_command 一个道理）：核心层只引标准库。
    """
    import people_refs as _pr
    import face_pipeline as _fp

    _pr.ensure_schema(con)
    data_dir = Path(args.db).resolve().parent      # 数据目录 = 库文件所在目录
    sub = (args.paths[0] if args.paths else "list").lower()
    if sub not in PEOPLE_REFS_SUBS:
        return (f"不认识的子命令「{sub}」。可选：{' / '.join(PEOPLE_REFS_SUBS)}"
                "（例：people-refs add --name 测试人物A --photo a.jpg）")
    name = (args.name or "").strip()
    out: list[str] = []

    if sub == "add":
        if not name:
            return "要加 --name 名字"
        photos = args.photo or []
        if not photos:
            return "要加 --photo 照片路径（可重复，建议 3–4 张，最多 8 张）"
        pid = _pr.find_person(con, name)
        if pid is None:
            pid = _pr.create_person(con, name, threshold=args.threshold)
            out.append(f"新建人物「{name}」（person_id={pid}）")
        elif args.threshold is not None:
            _pr.set_threshold(con, pid, args.threshold)
        for path in photos:
            fp = Path(path).expanduser()
            if not fp.is_file():
                out.append(f"  ✗ {fp.name}：文件不存在")
                continue
            try:
                r = _fp.ingest_photo(con, data_dir, pid, fp.name, fp.read_bytes())
            except _pr.PeopleRefError as exc:
                out.append(f"  ✗ {fp.name}：{exc}")
                continue
            if r["status"] == "ok":
                f = r["faces"][0]
                out.append(f"  ✓ {fp.name}：1 张脸（宽 {f['width']:.0f} 像素）")
            else:
                widths = "、".join(f"{f['width']:.0f}" for f in r["faces"])
                out.append(
                    f"  ? {fp.name}：有 {len(r['faces'])} 张脸（宽 {widths} 像素），"
                    f"待选 —— people-refs pick --name {name} "
                    f"--photo-id {r['photo_id']} --face N（从 0 数）")
        ready = _pr.person_photos(con, pid, ready_only=True)
        out.append(f"「{name}」现有 {len(ready)} 张可用照片")
        for o in _pr.outlier_photos(con, pid):
            out.append(f"  ⚠ 照片 {o['photo_id']} 跟其他几张不太像"
                       f"（相似度 {o['sim']}），确认是同一个人吗？")

    elif sub == "list":
        persons = _pr.list_persons(con)
        if not persons:
            return ("还没有参考人物。例：people-refs add --name 测试人物A "
                    "--photo a.jpg --photo b.jpg")
        for p in persons:
            th = p["threshold"] if p["threshold"] is not None else _pr.DEFAULT_REF_THRESHOLD
            out.append(f"  {p['person_id']:<3} {p['name']}  "
                       f"{p['ready']} 张照片"
                       + (f"（另有 {p['pending']} 张待选脸）" if p["pending"] else "")
                       + f"  阈值 {th}")
            for ph in _pr.person_photos(con, p["person_id"]):
                state = ("已入库" if ph["embedding"] is not None
                         else f"待选脸（共 {ph['n_faces']} 张）")
                out.append(f"       照片 {ph['photo_id']}  {state}")
            for o in _pr.outlier_photos(con, p["person_id"]):
                out.append(f"       ⚠ 照片 {o['photo_id']} 跟其他几张不太像"
                           f"（相似度 {o['sim']}）")

    elif sub == "pick":
        pid = _pr.find_person(con, name)
        if pid is None:
            return f"没有叫「{name}」的参考人物"
        if args.photo_id is None or args.face is None:
            return "要加 --photo-id 照片号 和 --face 第几张脸（从 0 数）"
        try:
            r = _fp.pick_photo_face(con, data_dir, args.photo_id, args.face)
        except _pr.PeopleRefError as exc:
            return f"选不了：{exc}"
        out.append(f"「{name}」的照片 {r['photo_id']} 已选定第 {r['face_index']} 张脸")

    elif sub == "remove":
        pid = _pr.find_person(con, name)
        if pid is None:
            return f"没有叫「{name}」的参考人物"
        r = _pr.delete_person(con, data_dir, pid)
        out.append(f"已删除「{name}」：{r['photos']} 张照片、"
                   f"{r['faces_back_to_other']} 张脸退回「其他」")

    elif sub == "assign":
        if args.full and name:
            return "--full 是全部重算，不能再限定 --name（会把别人清掉）"
        pids = None
        if name:
            pid = _pr.find_person(con, name)
            if pid is None:
                return f"没有叫「{name}」的参考人物"
            pids = [pid]
        if not _pr.list_persons(con):
            return ("还没有参考人物。例：people-refs add --name 测试人物A "
                    "--photo a.jpg --photo b.jpg")
        st = _pr.assign(con, person_ids=pids, only_other=not args.full)
        if not st["persons"]:
            return "没有可用的人物（一张入库的照片都没有）"
        mode = "全部重算" if args.full else ("增量" if pids else "增量（所有人）")
        out.append(f"归类完成（{mode}）：看了 {st['candidates']} 张脸，"
                   f"归给人物 {st['assigned']} 张，留在「其他」{st['other']} 张")
        for p in _pr.list_persons(con):
            s = _pr.person_stats(con, p["person_id"])
            out.append(f"  {p['name']}：{s['faces']} 张脸 · {s['assets']} 个素材")
        if st["skipped"]:
            out.append("  ⚠ 没有可用照片、跳过了：" + "、".join(st["skipped"]))

    elif sub == "calibrate":
        persons = _pr.list_persons(con)
        if not persons:
            return "还没有参考人物"
        if name:
            pid = _pr.find_person(con, name)
            if pid is None:
                return f"没有叫「{name}」的参考人物"
            pids = [pid]
        else:
            pids = [p["person_id"] for p in persons]
        out.append("相似度分布（只看数值）：真同一个人会聚在高分段，"
                   "两个峰之间的谷底就是阈值候选")
        for pid in pids:
            try:
                c = _pr.calibrate(con, pid)
            except _pr.PeopleRefError as exc:
                out.append(f"  ✗ {exc}")
                continue
            out.append(f"  {c['name']}（阈值 {c['threshold']}）：全库 {c['n']} 张脸，"
                       f"最高 {c['max']}")
            for lo, hi, cnt in c["hist"]:
                if cnt:
                    bar = "█" * max(1, min(40, cnt * 40 // max(1, c["n"] // 50 or 1)))
                    out.append(f"    {lo:.2f}–{hi:.2f}  {cnt:>6}  {bar}")
            out.append(f"    ≥ 阈值的有 {c['above']} 张；"
                       f"阈值下方 0.10 以内（边界情况）{c['near']} 张")
    return "\n".join(out)


def face_command(con: sqlite3.Connection, args: Any) -> str:
    """阶段21：人脸相关的命令行。

    ⚠️ **延迟 import**（跟 asr_command 一个道理）：核心层（本文件）只引标准库，
    faces / face_pipeline 是「派生数据层」。

    用法：
        face-run                      # 识别还没认过的视频（可断点续跑）
        face-cluster [--threshold .3] # 聚类 + 导出 people.json（保留已有的名字）
        people --q 测试人物A                # 按人名查素材（素材级）
        people --cluster 12            # 按簇号查
        people --cluster 1 --cluster 2 # 两人都出镜的素材（AND）
        face-health                   # 人脸库状况
    """
    import faces as _fc
    import face_pipeline as _fp

    _fc.ensure_face_schema(con)
    con.commit()
    data_dir = Path(args.db).resolve().parent      # 数据目录 = 库文件所在目录
    out: list[str] = []

    if args.cmd == "face-run":
        sig = _fc.params_signature(_fp.DEFAULT_DET_SIZE, _fp.DEFAULT_CONF,
                                   _fp.DEFAULT_MIN_FACE)
        st = _fp.run_pipeline(con, data_dir,
                              on_error=lambda p, m: print(f"  ✗ {p[-40:]} {m}"))
        out.append(f"识别完成（参数 {sig}）：{st}")

    elif args.cmd == "face-cluster":
        th = args.threshold if args.threshold is not None else _fc.DEFAULT_FACE_THRESHOLD
        before = _fc.cluster_members(con)
        res = _fc.cluster_faces(con, threshold=th)
        people = _fc.load_people(data_dir)
        after = _fc.cluster_members(con)
        people = _fc.remap_labels(before, after, people) if before else people
        people = _fc.build_people(con, threshold=th, old=people)
        _fc.save_people(data_dir, people)
        named = sum(1 for c in people["clusters"] if c.get("label"))
        out.append(f"聚类完成：{res['faces']} 张脸 → {res['clusters']} 个簇"
                   f"（阈值 {th}，单张脸的簇 {res['singletons']} 个）")
        limit = args.limit or 30
        for c in people["clusters"][:limit]:
            out.append(f"  簇 {c['id']:<4} {c['faces']:>4} 张脸  "
                       f"{c['assets']:>3} 个素材  "
                       f"{c.get('label') or '（未命名）'}")
        if len(people["clusters"]) > limit:
            out.append(f"  …… 还有 {len(people['clusters']) - limit} 个簇")
        out.append(f"已写 {_fc.people_path(data_dir)}（已命名 {named} 个）")

    elif args.cmd == "people":
        people = _fc.load_people(data_dir)
        ids = [int(c) for c in (args.cluster or [])]
        q = (args.q or "").strip()
        if q:
            ids += [int(c["id"]) for c in people["clusters"]
                    if q in (c.get("label") or "")]
        ids = sorted(set(ids))
        if not ids:
            out.append("没指定人：--q 名字，或 --cluster 簇号"
                       "（用 face-cluster 看有哪些簇）")
        else:
            names = {int(c["id"]): (c.get("label") or f"簇{c['id']}")
                     for c in people["clusters"]}
            hits = _fc.cluster_assets(con, ids, limit=args.limit or 50)
            times = _fc.frame_times(con, {h["asset_id"] for h in hits})
            who = " + ".join(names.get(i, f"簇{i}") for i in ids)
            out.append(f"{who}：{len(hits)} 个素材"
                       f"{'（都出镜）' if len(ids) > 1 else ''}")
            for h in hits:
                ts = sorted({times.get((h["asset_id"], f[0]))
                             for f in h["frames"]} - {None})
                shown = " · ".join(f"第 {t:.1f}s" for t in ts[:3])
                more = f" +{len(ts) - 3}" if len(ts) > 3 else ""
                out.append(f"  {h['path']}\n      命中 {h['hits']} 帧  {shown}{more}")

    elif args.cmd == "face-health":
        h = _fc.face_health(con)
        info = _fc.cluster_info(con)
        people = _fc.load_people(data_dir)
        named = sum(1 for c in people["clusters"] if c.get("label"))
        out.append(f"已识别 {h['assets']} 个视频 · {h['faces']} 张脸 · "
                   f"其中 {h['with_face_assets']} 个视频有脸")
        out.append(f"簇 {h['clusters']} 个 · 已命名 {named} 个"
                   + (f" · 阈值 {info['threshold']}" if info else " · 还没聚类"))
        out.append(f"模型 {h['model']} · {h['dim']} 维 · 识别版本 {h['algo_ver']} · "
                   f"聚类版本 {h['cluster_algo_ver']}")
    return "\n".join(out)


def asr_command(con: sqlite3.Connection, args: Any) -> str:
    """阶段11：命令行跑语音转写。

    ⚠️ **这里刻意用延迟 import**：
    asr_pipeline 要调 ffmpeg / 起子进程，是「派生数据层」的活。
    核心层（本文件）必须保持 `python3 -I` 能跑，所以不能顶层 import 它。

    用法：
        python3 mini_media_db.py asr                    # 转写库里所有还没转的视频
        python3 mini_media_db.py asr 某个视频.MOV        # 只转指定的
        python3 mini_media_db.py asr --force            # 全部重跑

    模型跑在另一个 venv 里（Python 3.12 + MLX）——
    MLX 没有 Python 3.15 的轮子，硬塞进主程序会把整个程序绑死在一个版本上。
    AI venv 的位置可以用环境变量 MINIMEDIA_AI_ENV 改。
    """
    import asr_pipeline as pipeline

    if not pipeline.ai_env_available():
        return ("找不到 AI 环境。需要：\n"
                "  1. brew install python@3.12\n"
                "  2. python3.12 -m venv "
                "~/Library/Application Support/MiniMedia/ai_env\n"
                "  3. 那个 venv 里 pip install mlx mlx-whisper opencc-python-reimplemented\n"
                "  4. 把 whisper 模型放到 "
                "~/Library/Application Support/MiniMedia/models/whisper-large-v3-turbo\n"
                "（路径可以用 MINIMEDIA_AI_ENV 环境变量覆盖）")

    root = args.root if args.root != "./sample" else str(Path(DB_PATH).resolve().parent)

    def on_progress(done: int, total: int, stats: dict[str, Any]) -> None:
        # 每 10 个报一次，别刷屏。
        if done % 10 == 0 or done == total:
            print(f"  转写 {done}/{total}"
                  f"（有语音 {stats.get('transcribed', 0)}，"
                  f"无人声 {stats.get('no_speech', 0)}，"
                  f"无音轨 {stats.get('skipped', 0)}，"
                  f"失败 {stats.get('failed', 0)}）", flush=True)

    def on_error(path: str, reason: str) -> None:
        print(f"  ✗ {path}: {reason}", flush=True)

    stats = pipeline.run_pipeline(
        con, root, force=bool(args.force),
        progress=on_progress, on_error=on_error,
    )
    tail = "，被中途停下（可重跑继续）" if stats.get("stopped") else ""
    return (f"转写完成：处理 {stats['done']}/{stats['total']} 个，"
            f"有语音 {stats['transcribed']}，无人声 {stats['no_speech']}，"
            f"无音轨 {stats['skipped']}，失败 {stats['failed']}{tail}")


def print_content_search(con: sqlite3.Connection, args: Any) -> None:
    """阶段11：搜「视频里说的某句话」。

    和 `search`（搜文件名）是两套独立的东西：
        search          → 搜文件名
        search-content  → 搜**说出来的话**

    输出的每一行都带「在第几秒」，这是这一阶段的核心价值。
    """
    import transcript as tx

    q = args.q or (args.paths[0] if args.paths else "")
    if not q:
        print("用法：mini_media_db.py search-content --q \"笋干\"")
        return

    hits = tx.search_content(con, q, limit=args.limit or None)
    total = tx.search_content_count(con, q)
    if not hits:
        print(f"没有人在视频里说过「{q}」")
        return

    for h in hits:
        # 优先用词级时间戳 —— 能定位到具体哪个词，比整句开头准。
        ms = h["hit_word"]["start_ms"] if h.get("hit_word") else h["start_ms"]
        mm, rest = divmod(ms, 60000)
        ss, msec = divmod(rest, 1000)
        print(f"[{mm:02d}:{ss:02d}.{msec // 100:01d}] {h['path']}")
        # 把命中词附近的内容截出来，太长的话两边各留一点。
        print(f"          「{_snippet(h['text'], q)}」")
    if len(hits) < total:
        print(f"（共 {total} 条，显示 {len(hits)} 条）")


def _snippet(text: str, query: str, width: int = 40) -> str:
    """把命中词周围的一段截出来，太长的句子两边省略。"""
    pos = text.find(query.split()[0] if query else "")
    if pos < 0 or len(text) <= width * 2:
        return text
    start = max(0, pos - width)
    end = min(len(text), pos + len(query) + width)
    return ("…" if start > 0 else "") + text[start:end] + ("…" if end < len(text) else "")


def build_filters(args: Any) -> Filters:
    """从命令行参数构造筛选条件。

    抽出来是因为 search 和 dups 两个子命令的筛选参数一模一样，
    写两遍的话以后加参数得记得改两个地方。
    """
    return Filters(
        dirs=tuple(x.strip() for x in args.dir.split(",") if x.strip()),
        exts=tuple(x.strip() for x in args.ext.split(",") if x.strip()),
        tags=tuple(x.strip() for x in args.tag.split(",") if x.strip()),
        size_min=args.size_min,
        size_max=args.size_max,
        date_from=parse_date(args.date_from) if args.date_from else None,
        date_to=parse_date(args.date_to, end_of_day=True) if args.date_to else None,
        shot_from=args.shot_from or None,
        shot_to=args.shot_to or None,
        shot_undated=bool(args.shot_undated),
    )


if __name__ == "__main__":
    main()
