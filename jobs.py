#!/usr/bin/env python3
"""阶段3b：异步扫描任务队列。

设计原则（照着路线图里的「幂等性 / 状态机 / 断点续跑 / 任务队列」来）：

1. **任务状态在 SQLite 里，不在内存里。**
   进程重启后任务状态还在 —— 这是「断点续跑」的前提。
   如果状态只放在 FastAPI 的 BackgroundTasks 里，进程一重启任务就没了。

2. **状态机是显式的。**
   PENDING → RUNNING → DONE / FAILED
   每次状态转移都是一条 UPDATE，带上前置状态条件（CAS），
   保证不会出现「两个 worker 同时认领同一个任务」。

3. **幂等键。**
   同一个 idem_key 重复提交，返回同一个 job，不会重复扫。
   参考仓库的 v2_runtime.py 用的是「幂等键 + 事务性 outbox」，
   这里只需要前者 —— 本地扫描没有外部副作用，不需要 outbox。

4. **失败可见。**
   每个文件的失败都记进 job_errors 表，不静默吞掉。
   整体失败记进 jobs.error。

5. **一个库一个写者。**
   SQLite 同一时刻只能有一个写者，所以扫描任务串行执行。
   实测 5 个并发扫描：0.08s → 0.56s，全都成功但排队。
   而且扫描每 50 个文件提交一次，读操作不会被长时间阻塞。

**表放在哪**：jobs / job_errors 住在「配置里的那个库」（cfg["db"]），
跟素材表在一起 —— 一个库就是一个完整的素材库。
任务要扫的目标库记在 scan_db 字段里。
"""
from __future__ import annotations

import os
import sqlite3
import threading
import time
import traceback
from pathlib import Path
from typing import Any, Optional

from mini_media_db import connect, rebuild_index, scan
from thumbs import ensure_thumbs, prune_orphan_files, resolve_cache_dir
# 阶段10：帧集。跟 thumbs 分开放 —— 用途、数量、生命周期都不同。
import frames as framesmod

# ---------- 状态机 ----------

PENDING = "PENDING"
RUNNING = "RUNNING"
DONE = "DONE"
FAILED = "FAILED"
# 阶段9：暂停。
# PAUSED = 用户主动点了「暂停」，或者进程被杀（关电脑）后
#          启动时识别出来的「上次没跑完」。进度保留，可以继续。
PAUSED = "PAUSED"
# CANCELED = 用户点了「取消」，这次索引作废。
#          已经入库的那部分**保留**（下次扫描会按增量跳过），
#          但任务本身结束了，不会再自动继续。
CANCELED = "CANCELED"

VALID_STATUS = (PENDING, RUNNING, DONE, FAILED, PAUSED, CANCELED)

# 合法的状态转移。非法转移直接抛错 —— 状态机不是摆设。
ALLOWED_TRANSITIONS = {
    # ⚠️ 阶段19 补：PENDING → PAUSED。
    #    排队中的任务点「暂停」应该**立刻**停 ——
    #    它还没开始跑，停下来没有任何副作用。
    #    以前只能写标记文件，等 worker 轮到它的时候才生效：
    #    实测视觉检测跑了 21 分钟，排在后面的向量任务
    #    在队列里等了 15 分钟，期间点暂停「像没反应」。
    PENDING: (RUNNING, FAILED, CANCELED, PAUSED),
    RUNNING: (DONE, FAILED, PAUSED, CANCELED),
    PAUSED: (PENDING, RUNNING, FAILED, CANCELED),
    DONE: (),
    FAILED: (),
    CANCELED: (),
}

# ---------- 暂停/取消信号 ----------
#
# ⚠️ 为什么不用数据库存这个标志：
# 扫描期间 scan() 持有 jobs 库的**写事务**（BEGIN IMMEDIATE，
# 每 50 个文件提交一次）。SQLite 同时只允许一个写者 ——
# 实测另一个连接写同一个库会等 30 秒然后报 "database is locked"。
#
# 所以「暂停请求」这个写操作会被扫描本身挡住。
# 用**文件标记**绕开：写文件不需要锁，worker 在提交点 stat 一下就行。
#
# 标记文件放在 jobs 库旁边（同卷 → 便宜），内容是动作名。
PAUSE_ACTION = "pause"
CANCEL_ACTION = "cancel"


def control_file(jobs_db: str) -> Path:
    """暂停/取消标记文件的位置。"""
    return Path(str(jobs_db) + ".stop")


def request_stop(jobs_db: str, job_id: int, action: str) -> Path:
    """请求暂停或取消。

    **只写文件，不碰数据库** —— 扫描期间数据库被锁着，写不进去。
    返回标记文件的路径。
    """
    if action not in (PAUSE_ACTION, CANCEL_ACTION):
        raise ValueError(f"unknown action: {action}")
    p = control_file(jobs_db)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(f"{job_id}:{action}\n", encoding="utf-8")
    return p


def read_stop_request(jobs_db: str) -> tuple[int, str] | None:
    """读一下有没有暂停/取消请求。没有就返回 None。

    读不到 / 内容不认识 → 当作没有（宁可不停，也不能因为一个坏标记卡死扫描）。
    """
    p = control_file(jobs_db)
    try:
        raw = p.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None
    if not raw:
        return None
    parts = raw.split(":", 1)
    if len(parts) != 2:
        return None
    try:
        job_id = int(parts[0])
    except ValueError:
        return None
    action = parts[1].strip()
    if action not in (PAUSE_ACTION, CANCEL_ACTION):
        return None
    return job_id, action


def clear_stop_request(jobs_db: str) -> None:
    """清掉标记文件（任务已经响应过了）。"""
    try:
        control_file(jobs_db).unlink(missing_ok=True)
    except OSError:
        pass


class JobError(Exception):
    """任务失败。带失败原因。"""


# ---------- 建表 ----------

JOBS_SQL = """
CREATE TABLE IF NOT EXISTS jobs (
  job_id     INTEGER PRIMARY KEY AUTOINCREMENT,
  kind       TEXT    NOT NULL DEFAULT 'scan',
  status     TEXT    NOT NULL DEFAULT 'PENDING',
  root       TEXT    NOT NULL,       -- 扫哪个文件夹
  scan_db    TEXT    NOT NULL,       -- 扫进哪个库
  total      INTEGER NOT NULL DEFAULT 0,   -- 一共要处理多少个文件
  done       INTEGER NOT NULL DEFAULT 0,   -- 已处理多少个
  phase      TEXT    NOT NULL DEFAULT '',    -- 当前阶段：scan / thumb
  added      INTEGER NOT NULL DEFAULT 0,
  updated    INTEGER NOT NULL DEFAULT 0,
  skipped    INTEGER NOT NULL DEFAULT 0,
  removed    INTEGER NOT NULL DEFAULT 0,
  -- 阶段4b：实际算了 sha256 的文件数。
  -- skipped + added + updated 里的大部分文件根本没读内容，
  -- 这个数字才是「真正读了多少字节」的体现。
  hashed     INTEGER NOT NULL DEFAULT 0,
  -- 阶段23：内容变了的素材数（它们的转写 / 向量 / 人脸 / 检测被清掉了，要重算）。
  invalidated INTEGER NOT NULL DEFAULT 0,
  -- 阶段23：这次扫描**开始时**库里最大的 asset_id。
  -- 「这次新增了哪些素材」= asset_id 比它大的那些（按时间戳算不可靠：秒级精度）。
  asset_id_from INTEGER NOT NULL DEFAULT 0,
  -- 阶段4c：强制重扫。1 = 无视 mtime/size，每个文件都重算哈希。
  -- 跟 rebuild（只重建索引，不读文件）是两回事：
  -- force 是「文件内容可能变了但 mtime 骗了我」，rebuild 是「索引该重切了」。
  force      INTEGER NOT NULL DEFAULT 0,
  -- 阶段4c：重建索引时是否连标签一起重算。
  -- 只对 kind='rebuild' 的任务有意义。
  retag      INTEGER NOT NULL DEFAULT 0,
  thumbs_generated INTEGER NOT NULL DEFAULT 0,
  thumbs_reused    INTEGER NOT NULL DEFAULT 0,
  thumbs_failed    INTEGER NOT NULL DEFAULT 0,
  -- 阶段10：帧集（按视频长度抽 N 帧）。frames=1 表示这个任务要抽帧。
  frames           INTEGER NOT NULL DEFAULT 1,
  frame_tier       TEXT    NOT NULL DEFAULT 'standard',  -- 抽帧档位 standard/fine
  frames_generated INTEGER NOT NULL DEFAULT 0,
  frames_reused    INTEGER NOT NULL DEFAULT 0,
  frames_failed    INTEGER NOT NULL DEFAULT 0,
  -- 阶段11：语音转写。
  -- 单独一组计数器，因为转写是**第四个阶段**，
  -- 而且它的「有语音 / 无人声 / 无音轨」三个口径必须分开记
  -- （混在一起的话总结会报出假的数字）。
  asr             INTEGER NOT NULL DEFAULT 0,   -- kind='asr' 的任务标志
  asr_total       INTEGER NOT NULL DEFAULT 0,
  asr_done        INTEGER NOT NULL DEFAULT 0,
  asr_transcribed INTEGER NOT NULL DEFAULT 0,  -- 真的有语音
  asr_no_speech   INTEGER NOT NULL DEFAULT 0,  -- 转写跑完但没人说话
  asr_skipped     INTEGER NOT NULL DEFAULT 0,  -- 压根没有音轨
  asr_failed      INTEGER NOT NULL DEFAULT 0,
  asr_media_seconds    REAL NOT NULL DEFAULT 0,
  asr_transcribe_seconds REAL NOT NULL DEFAULT 0,
  -- 阶段13 补：当前正在转哪个文件。
  -- 用户点「暂停」时要等当前文件转完（几秒到几十秒），
  -- 界面上显示文件名就知道还要等多久 —— 不然会以为卡死了。
  asr_current      TEXT    NOT NULL DEFAULT '',
  -- 阶段15：视觉检测（空镜识别）。
  vision          INTEGER NOT NULL DEFAULT 0,   -- kind='vision' 的任务标志
  vision_total    INTEGER NOT NULL DEFAULT 0,
  vision_done     INTEGER NOT NULL DEFAULT 0,
  vision_analyzed INTEGER NOT NULL DEFAULT 0,  -- 检测成功的
  vision_empty    INTEGER NOT NULL DEFAULT 0,   -- 判定为空镜的
  vision_people   INTEGER NOT NULL DEFAULT 0,   -- 有人物的
  vision_failed   INTEGER NOT NULL DEFAULT 0,
  vision_current  TEXT    NOT NULL DEFAULT '',  -- 正在处理哪个视频
  -- 阶段19：视觉向量（SigLIP）。
  vector          INTEGER NOT NULL DEFAULT 0,   -- kind='vector' 的任务标志
  vector_total    INTEGER NOT NULL DEFAULT 0,
  vector_done     INTEGER NOT NULL DEFAULT 0,
  vector_encoded  INTEGER NOT NULL DEFAULT 0,  -- 编码成功的
  vector_failed   INTEGER NOT NULL DEFAULT 0,
  vector_current  TEXT    NOT NULL DEFAULT '',  -- 正在处理哪个视频
  -- 阶段21：人脸识别（SCRFD 检测 + ArcFace 嵌入）。
  face           INTEGER NOT NULL DEFAULT 0,   -- kind='face' 的任务标志
  face_total     INTEGER NOT NULL DEFAULT 0,
  face_done      INTEGER NOT NULL DEFAULT 0,
  face_faces     INTEGER NOT NULL DEFAULT 0,   -- 一共认出多少张脸
  face_failed    INTEGER NOT NULL DEFAULT 0,
  error      TEXT,                          -- 整体失败原因
  idem_key   TEXT,                          -- 幂等键：重复提交不重复干活
  cursor     TEXT,                          -- 断点续跑用：上次处理到哪
  -- 阶段48：用户点了「不再提醒」。
  -- ⚠️ **只影响提示条**，跟任务本身的状态**完全无关**：
  --    任务还是 PAUSED（还能在进度行上点「继续」），
  --    数据一分不少。「不再提醒」= 别再提醒我，不是「把任务作废」。
  dismissed  INTEGER NOT NULL DEFAULT 0,
  -- 阶段计数器。分开记是为了算「整体进度」：
  -- 扫文件和生成缩略图是两件事，共用一个 done/total 的话，
  -- 换阶段时进度条会从 53% 跳回 0%（看起来像坏了）。
  -- 整体进度 = (scan_done + thumb_done) / (scan_total + thumb_total)
  scan_total  INTEGER NOT NULL DEFAULT 0,
  scan_done   INTEGER NOT NULL DEFAULT 0,
  thumb_total INTEGER NOT NULL DEFAULT 0,
  thumb_done  INTEGER NOT NULL DEFAULT 0,
  -- 阶段10：帧集（按视频长度抽 N 帧，给模型看）。
  -- 单独计数是因为它是**第三个阶段** ——
  -- 共用一个 done/total 的话，换阶段时进度条会从 53% 跳回 0%。
  frame_total INTEGER NOT NULL DEFAULT 0,
  frame_done  INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL DEFAULT (datetime('now')),
  started_at TEXT,
  finished_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);
-- 部分唯一索引：只有 idem_key 非空时才唯一，NULL 可以重复。
CREATE UNIQUE INDEX IF NOT EXISTS idx_jobs_idem ON jobs(idem_key) WHERE idem_key IS NOT NULL;

-- 逐文件失败记录。单独一张表而不是塞进 jobs 的 JSON：
-- 「谁失败了」是要被查询和展示的数据，不是一次性返回值。
CREATE TABLE IF NOT EXISTS job_errors (
  error_id   INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id     INTEGER NOT NULL REFERENCES jobs(job_id) ON DELETE CASCADE,
  path       TEXT    NOT NULL,
  stage      TEXT    NOT NULL,   -- 哪一步失败：scan / thumb
  reason     TEXT    NOT NULL,
  created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_job_errors_job ON job_errors(job_id);
"""


def _same_db_file(a: str, b: str) -> bool:
    """jobs 库和素材库是不是**同一个文件**。

    ⚠️ **必须用 realpath，不能只用 abspath**（阶段26 实测踩过的坑，
    这里又踩了一次 —— 阶段48 查出来）：

    macOS 上 `/var` 是 `/private/var` 的符号链接。
    配置里的 db 是 resolve 过的（`/private/var/...`），
    而任务表里存的 scan_db 可能没解析（`/var/...`）——
    两个字符串看着不一样，**其实是一个文件**。

    以前这里用 abspath 比，判成「两个库」→ **开了两个连接**：

        con      = connect(scan_db)   # 扫描用
        con_jobs = _open(jobs_db)     # 进度回写用

    扫描里 `con.execute("BEGIN IMMEDIATE")` **握着写锁**，
    进度回写却走另一个连接去 UPDATE 同一个文件 →
    **死锁**：等 30 秒的 busy_timeout，然后报
    `sqlite3.OperationalError: database is locked`。

    后果不只是这个任务失败 —— 那 30 秒里**整个库的写操作全被挡着**
    （界面上的「不再提醒」「取消」「清空目录」全卡住不动）。

    所以这里统一用 realpath 比。
    """
    try:
        return os.path.realpath(a) == os.path.realpath(b)
    except OSError:
        return os.path.abspath(a) == os.path.abspath(b)


def _open(db_path: str) -> sqlite3.Connection:
    """开一个带超时的连接。

    timeout=30：扫描期间 worker 持有写锁，
    别的地方要读/写同一个库，得等得起。

    ⚠️ 父目录必须先建好。
    sqlite3.connect() 在目录不存在时直接报
    "unable to open database file"，而且是在 connect() 这一步就炸，
    后面连 CREATE TABLE 都轮不到 —— 整个接口 500。
    数据目录会被删掉（用户清理、或换电脑时盘没插），
    这时程序应该「重新建一个空的」而不是整页报错。
    （api.py 和 mini_media_db.py 里各有一份 connect()，同一个坑。）
    """
    parent = os.path.dirname(os.path.abspath(db_path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    con = sqlite3.connect(db_path, timeout=30, isolation_level=None)
    con.row_factory = sqlite3.Row
    # ⚠️ 必须开外键 —— SQLite 默认是关的，
    # 关着的话 ON DELETE CASCADE 是空话（删素材不清派生数据）。
    # 见 mini_media_db.connect() 里同样的注释。
    con.execute("PRAGMA foreign_keys=ON")
    return con


def _missing_table(exc: BaseException) -> bool:
    """这个异常是不是「表还没建」？

    ⚠️ 实测踩过（2026-12-07）：任务表只在**服务启动那一刻**给当时打开的
    项目建一次。服务启动之后才「新建项目 / 打开项目」的话，新库里没有
    jobs / job_errors 这两张表 —— 点「同步素材」时 find_active_job 直接抛
    `no such table: jobs`，没人接，整条接口 500，前端只能显示
    「同步失败：HTTP 500」（500 的响应体是纯文本，前端读不到原因）。

    所以查任务的函数遇到它一律当成「这个项目还没有任何任务」，不许崩。
    （根上的修法在 api.py：切换项目时就把表建好，见 _prepare_db。）
    """
    return isinstance(exc, sqlite3.OperationalError) and "no such table" in str(exc)


def ensure_jobs_schema(db_path: str) -> None:
    con = _open(db_path)
    try:
        con.executescript(JOBS_SQL)
        _add_missing_columns(con)
    finally:
        con.close()


def _add_missing_columns(con: sqlite3.Connection) -> None:
    """给已经存在的旧库补上后加的列。

    CREATE TABLE IF NOT EXISTS 对老表不起作用 ——
    老库里没有的列不会自动出现。直接 ALTER TABLE 补上。
    """
    have = {r["name"] for r in con.execute("PRAGMA table_info(jobs)")}
    for name in ("scan_total", "scan_done", "thumb_total", "thumb_done", "hashed",
                 "invalidated", "asset_id_from",
                 "force", "retag", "frame_total", "frame_done",
                 "frames", "frames_generated", "frames_reused", "frames_failed",
                 "asr", "asr_total", "asr_done", "asr_transcribed",
                 "asr_no_speech", "asr_skipped", "asr_failed",
                 # 阶段48：「不再提醒」的标记。老库要补上这一列。
                 "dismissed"):
        if name not in have:
            if name == "frames":
                con.execute(f"ALTER TABLE jobs ADD COLUMN {name} INTEGER NOT NULL DEFAULT 1")
            else:
                con.execute(f"ALTER TABLE jobs ADD COLUMN {name} INTEGER NOT NULL DEFAULT 0")
    # frame_tier 是 TEXT，默认值是字符串，不能用上面那套 INTEGER 的写法。
    if "frame_tier" not in have:
        con.execute(
            "ALTER TABLE jobs ADD COLUMN frame_tier TEXT NOT NULL DEFAULT 'standard'")
    # 阶段11：两个 REAL 列（秒数）。
    if "asr_media_seconds" not in have:
        con.execute("ALTER TABLE jobs ADD COLUMN asr_media_seconds REAL NOT NULL DEFAULT 0")
    if "asr_transcribe_seconds" not in have:
        con.execute(
            "ALTER TABLE jobs ADD COLUMN asr_transcribe_seconds REAL NOT NULL DEFAULT 0")
    # 阶段13 补：当前正在转的文件名。
    if "asr_current" not in have:
        con.execute("ALTER TABLE jobs ADD COLUMN asr_current TEXT NOT NULL DEFAULT ''")
    # 阶段15：视觉检测的计数器。
    for name in ("vision", "vision_total", "vision_done", "vision_analyzed",
                 "vision_empty", "vision_people", "vision_failed"):
        if name not in have:
            con.execute(f"ALTER TABLE jobs ADD COLUMN {name} INTEGER NOT NULL DEFAULT 0")
    if "vision_current" not in have:
        con.execute("ALTER TABLE jobs ADD COLUMN vision_current TEXT NOT NULL DEFAULT ''")
    # 阶段19：向量编码的计数器。
    for name in ("vector", "vector_total", "vector_done", "vector_encoded",
                 "vector_failed"):
        if name not in have:
            con.execute(f"ALTER TABLE jobs ADD COLUMN {name} INTEGER NOT NULL DEFAULT 0")
    if "vector_current" not in have:
        con.execute("ALTER TABLE jobs ADD COLUMN vector_current TEXT NOT NULL DEFAULT ''")
    # 阶段21：人脸识别的计数器。
    for name in ("face", "face_total", "face_done", "face_faces", "face_failed"):
        if name not in have:
            con.execute(f"ALTER TABLE jobs ADD COLUMN {name} INTEGER NOT NULL DEFAULT 0")


# ---------- 任务操作 ----------

def create_job(db_path: str, root: str, scan_db: str,
               idem_key: str | None = None,
               force: bool = False,
               retag: bool = False,
               frames: bool = True,
               frame_tier: str = "standard",
               kind: str = "scan",
               asr: bool = False,
               vision: bool = False,
               vector: bool = False,
               face: bool = False) -> dict[str, Any]:
    """建一个任务。带 idem_key 且该键已存在 → 返回已有任务（不重复扫）。

    force=True = 无视 mtime/size，每个文件都重算哈希（阶段4c）。
    kind='rebuild' = 重建索引任务（不扫文件，见 run_rebuild_job）。
    retag=True = 重建索引时连标签一起重算。
    frames=False = 不抽帧集（阶段10）。
    frame_tier = 抽帧档位（standard / fine）。
    kind='asr' = 语音转写任务（阶段11，见 run_asr_job）。
    kind='vision' = 视觉检测任务（阶段15，见 run_vision_job）。
    kind='vector' = 视觉向量任务（阶段19，见 run_vector_job）。
    kind='face' = 人脸识别任务（阶段21，见 run_face_job）。
    """
    ensure_jobs_schema(db_path)
    con = _open(db_path)
    try:
        if idem_key:
            row = con.execute(
                "SELECT job_id, status FROM jobs WHERE idem_key=?", (idem_key,)
            ).fetchone()
            if row is not None:
                return {"job_id": row["job_id"], "status": row["status"], "reused": True}
        cur = con.execute(
            "INSERT INTO jobs(kind, status, root, scan_db, idem_key, force, retag, "
            "frames, frame_tier, asr, vision, vector, face) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (kind, PENDING, root, scan_db, idem_key,
             1 if force else 0, 1 if retag else 0, 1 if frames else 0,
             frame_tier or "standard", 1 if asr else 0, 1 if vision else 0,
             1 if vector else 0, 1 if face else 0),
        )
        con.commit()
        return {"job_id": cur.lastrowid, "status": PENDING, "reused": False}
    finally:
        con.close()


def _norm_root(root: str) -> str:
    """把根目录归一化成可比较的形式。

    ⚠️ **必须用 realpath，不能用 abspath**：
    abspath 只做字符串拼接和「..」归一化，**不解析符号链接**。
    macOS 上 /var 是 /private/var 的符号链接 ——
    同一个目录会算出两个不一样的字符串。

    而 api.py 的「列出暂停任务」用的是 resolve_dir（会解析符号链接）。
    两边算法不一致的话，就会出现这种鬼事：
        提示条上明明显示「上次扫描停在 40%」，
        点「继续扫描」却找不到那个任务，
        只能新建一个 —— 用户以为在续跑，其实从头开始了。

    realpath = abspath + 解析符号链接，跟 resolve_dir 对齐。

    ⚠️ 空字符串返回空串（不返回当前目录）：
    没有 root 的老任务不该匹配上任何一个目录。
    """
    if not root:
        return ""
    return os.path.realpath(os.path.expanduser(root))


def find_active_job(db_path: str, root: str,
                    kind: str | None = None) -> dict[str, Any] | None:
    """找当前这个素材目录下**正在跑或排队中**的任务（最新的那个）。

    ⚠️ 为什么需要这个：
    扫描期间 worker 持有写事务（BEGIN IMMEDIATE，每 50 个文件提交一次）。
    这时候再来一个「建任务」的 INSERT，会等 30 秒然后
    "database is locked"（实测）。前端只防了同一页面重复点击，
    但换标签页、或者程序重启后重扫，都会撞上。

    所以这里改成：**已经有任务在跑就直接返回它**，不新建。
    反正用户想要的就是「把这个目录扫一遍」——
    已经在扫了，再建一个纯属浪费，还会把库写锁住。

    ⚠️ 阶段37：加了 `kind` —— 只复用**同一种**任务。
    以前不区分种类，于是「转写」的请求会把**正在跑的检测任务**当成自己
    （返回那个任务的 id，前端接着去轮询它 —— 进度条显示的是检测的进度，
    转写根本没开始）。
    同一种任务才该复用：扫描复用扫描，转写复用转写。
    别的种类（检测 / 向量 / 人脸）本来就各自建任务、排队跑
    （见 api_vision / api_vector / api_face），不归这里管。
    """
    con = _open(db_path)
    try:
        rows = con.execute(
            "SELECT * FROM jobs WHERE status IN (?, ?) ORDER BY job_id DESC",
            (RUNNING, PENDING),
        ).fetchall()
        want = _norm_root(root)
        for r in rows:
            got = _norm_root(r["root"])
            if got != want:
                continue
            if kind is not None and (r["kind"] or "") != kind:
                continue
            return dict(r)
        return None
    except sqlite3.OperationalError as exc:
        if not _missing_table(exc):
            raise
        return None  # 表还没建 = 这个项目还没有任何任务
    finally:
        con.close()


def find_paused_job(db_path: str, root: str) -> dict[str, Any] | None:
    """找当前这个素材目录下的暂停任务（最新的那个）。

    用来实现「点『重新扫描』= 继续上次暂停的」——
    前端不需要记住 job_id，后端自己找。
    """
    con = _open(db_path)
    try:
        rows = con.execute(
            "SELECT * FROM jobs WHERE status=? ORDER BY job_id DESC", (PAUSED,)
        ).fetchall()
        want = _norm_root(root)
        for r in rows:
            got = _norm_root(r["root"])
            if got == want:
                return dict(r)
        return None
    except sqlite3.OperationalError as exc:
        if not _missing_table(exc):
            raise
        return None  # 表还没建 = 这个项目还没有任何任务
    finally:
        con.close()


def resume_job(db_path: str, job_id: int) -> dict[str, Any]:
    """继续一个暂停的任务。

    PAUSED → PENDING，worker 下一轮 tick 就会捡起来跑。

    ⚠️ **不需要**写「从哪个文件继续」—— 扫描本来就是增量的：
    已入库且 (size, mtime) 没变的文件会被直接跳过（不读内容），
    最多重做 49 个（最后一次提交之后的那批）。
    所以「继续」就是「再扫一遍」，自动接着上次的位置走。
    """
    con = _open(db_path)
    try:
        row = con.execute(
            "SELECT status, root, scan_db FROM jobs WHERE job_id=?", (job_id,)
        ).fetchone()
        if row is None:
            raise JobError(f"job {job_id} not found")
        if row["status"] != PAUSED:
            raise JobError(
                f"只有暂停的任务能继续（当前状态：{row['status']}）")
        # ⚠️ **清掉「不再提醒」的标记**（阶段48）：
        #   用户点过「不再提醒」= 那一次别烦我。
        #   现在他主动把这个任务**接着跑**了 —— 跑完又暂停的话，
        #   是**新的一次**没跑完，应该再提醒一次。
        transition(con, job_id, PENDING, error=None, dismissed=0)
        con.commit()
        return {"job_id": job_id, "status": PENDING,
                "root": row["root"], "scan_db": row["scan_db"]}
    except sqlite3.OperationalError as exc:
        if not _missing_table(exc):
            raise
        raise JobError(f"job {job_id} not found") from None
    finally:
        con.close()


def pause_job(db_path: str, job_id: int) -> dict[str, Any]:
    """请求暂停一个任务。

    RUNNING → 写标记文件，worker 在下一个提交点（每 50 个文件）停下来，
    把状态改成 PAUSED。**立即返回**，不等它真的停下 ——
    前端可以显示「正在暂停…」然后轮询状态。

    PENDING → 也允许。用户点「暂停」的时候任务可能还排在队列里
    （worker 每 0.5 秒才认领一次）—— 这时写标记，worker 领走它之后
    在第一个提交点就停下来。用户体验上「点了暂停就该停」。

    ⚠️ 阶段19 补：PENDING 的任务**直接**置 PAUSED，不用等标记文件。
    它还没开始跑，此刻停下零副作用，而且**立刻**生效 ——
    以前排队中的任务点暂停要等前面的任务跑完才停
    （实测前面那个视觉检测跑了 21 分钟，用户看着像按钮坏了）。

    ⚠️ 为什么不是直接改数据库状态：
    扫描期间 jobs 库被写事务占着（BEGIN IMMEDIATE），
    这里改会等 30 秒然后 "database is locked"（实测）。
    """
    con = _open(db_path)
    try:
        row = con.execute(
            "SELECT status FROM jobs WHERE job_id=?", (job_id,)
        ).fetchone()
        if row is None:
            raise JobError(f"job {job_id} not found")
        status = row["status"]
        if status not in (RUNNING, PENDING):
            raise JobError(f"只有正在跑或排队中的任务能暂停（当前状态：{status}）")
        if status == PENDING:
            try:
                # 排队中 → 直接 PAUSED（transition 内部会再读一次状态，
                # 万一 worker 刚好把它领走了，这里会抛 Illegal transition）
                transition(con, job_id, PAUSED)
                con.commit()
                return {"job_id": job_id, "status": PAUSED, "requested": False}
            except JobError:
                # worker 刚好领走了（变 RUNNING）→ 退回写标记文件
                request_stop(db_path, job_id, PAUSE_ACTION)
                return {"job_id": job_id, "status": RUNNING, "requested": True}
        request_stop(db_path, job_id, PAUSE_ACTION)
        return {"job_id": job_id, "status": status, "requested": True}
    except sqlite3.OperationalError as exc:
        if not _missing_table(exc):
            raise
        raise JobError(f"job {job_id} not found") from None
    finally:
        con.close()


def cancel_job(db_path: str, job_id: int) -> dict[str, Any]:
    """取消一个任务。

    PENDING → CANCELED：任务还没开始，直接作废。
    RUNNING → CANCELED：正在跑 —— 走**标记文件**让 worker 自己停下来
    （扫描期间数据库被写事务占着，这里写不进去）。
    """
    con = _open(db_path)
    try:
        row = con.execute(
            "SELECT status FROM jobs WHERE job_id=?", (job_id,)
        ).fetchone()
        if row is None:
            raise JobError(f"job {job_id} not found")
        status = row["status"]
        if status in (DONE, FAILED, CANCELED):
            raise JobError(f"任务已经结束了（{status}），不用取消")
        if status == PAUSED:
            transition(con, job_id, CANCELED, finished_at=_now())
            con.commit()
            return {"job_id": job_id, "status": CANCELED, "requested": False}
        if status == PENDING:
            transition(con, job_id, CANCELED, finished_at=_now())
            con.commit()
            return {"job_id": job_id, "status": CANCELED, "requested": False}
        # RUNNING：写标记，让 worker 在下一个提交点停下来。
        request_stop(db_path, job_id, CANCEL_ACTION)
        return {"job_id": job_id, "status": status, "requested": True}
    except sqlite3.OperationalError as exc:
        if not _missing_table(exc):
            raise
        raise JobError(f"job {job_id} not found") from None
    finally:
        con.close()


def cancel_paused_jobs(db_path: str, job_ids: list[int]) -> list[int]:
    """把一批任务一次性作废。返回真正取消了的 id 列表。

    为什么要有「批量」这个动作：
    断电 / 进程被杀会留下**不止一个**暂停任务 ——
    每次断电留一个，断三次就是三个。
    一个一个点着取消太麻烦，而且漏掉的那个会一直躺在那儿，
    每次打开项目都冒出来提醒你「上次没跑完」。

    ⚠️ 只作废**当前是 PAUSED** 的：
    列表是几毫秒前拿到的，中间那个任务可能已经跑完了。
    对已结束的任务动手会撞状态机的红线（transition 会抛）。

    ⚠️ 已入库的数据**保留** —— 已经扫过的文件是真的扫过了。
    「清掉」的语义是「这些任务不再继续」，不是「把已扫的删掉」。
    """
    if not job_ids:
        return []
    con = _open(db_path)
    try:
        canceled: list[int] = []
        # 一个事务搞定 —— 一次拿锁、一次提交。
        # 逐个来的话每个都要开一次事务，扫描期间容易撞写锁。
        con.execute("BEGIN IMMEDIATE")
        try:
            for jid in job_ids:
                try:
                    # 走状态机（transition），别自己写 UPDATE ——
                    # 合法转移的判断只有一处。
                    transition(con, jid, CANCELED, finished_at=_now())
                    canceled.append(jid)
                except JobError:
                    # 不是 PAUSED 的（已经跑完 / 已经被清掉）—— 跳过。
                    continue
            con.commit()
        except sqlite3.OperationalError as exc:
            con.rollback()
            if not _missing_table(exc):
                raise
            return []  # 表还没建 = 没有任务可作废
        except Exception:
            con.rollback()
            raise
        return canceled
    finally:
        con.close()


def transition(con: sqlite3.Connection, job_id: int, new_status: str, **fields: Any) -> None:
    """状态转移。用 CAS 保证不会误改：先读当前状态，校验合法再改。

    非法转移抛错 —— 这是状态机的意义所在。

    ⚠️ 传连接进来，不要自己开新的：
    扫描期间 worker 持有写锁，同库新连接去写会 "database is locked"。
    """
    if new_status not in VALID_STATUS:
        raise ValueError(f"invalid status: {new_status}")
    row = con.execute("SELECT status FROM jobs WHERE job_id=?", (job_id,)).fetchone()
    if row is None:
        raise JobError(f"job {job_id} not found")
    cur_status = row["status"]
    if new_status not in ALLOWED_TRANSITIONS.get(cur_status, ()):
        raise JobError(f"illegal transition {cur_status} -> {new_status}")

    sets = ["status=?"]
    params: list[Any] = [new_status]
    for key, value in fields.items():
        sets.append(f"{key}=?")
        params.append(value)
    params.append(job_id)
    con.execute(f"UPDATE jobs SET {', '.join(sets)} WHERE job_id=?", params)


def update_progress(con: sqlite3.Connection, job_id: int, *, total: int, done: int,
                    phase: str, **counters: Any) -> None:
    """更新进度。不改状态，只是往表里写当前数字。

    ⚠️ 必须传入「正在干活的那个连接」，不能自己开新连接。
    原因：扫描期间扫描连接持有写事务（BEGIN IMMEDIATE），
    同一个库再开连接去写 → database is locked。
    共用连接就等于把进度写进当前事务里，一起提交。
    """
    sets = ["total=?", "done=?", "phase=?"]
    params: list[Any] = [total, done, phase]
    # 阶段计数器分开写。这样前端能算出「整体进度」，
    # 换阶段时进度条不会从 53% 跳回 0%。
    if phase == "scan":
        sets += ["scan_total=?", "scan_done=?"]
        params += [total, done]
    elif phase == "thumb":
        sets += ["thumb_total=?", "thumb_done=?"]
        params += [total, done]
    elif phase == "frames":
        # 阶段10：帧集是第三个阶段。
        sets += ["frame_total=?", "frame_done=?"]
        params += [total, done]
    elif phase == "asr":
        # 阶段11：转写是第四个阶段。
        sets += ["asr_total=?", "asr_done=?"]
        params += [total, done]
    for key, value in counters.items():
        sets.append(f"{key}=?")
        params.append(value)
    params.append(job_id)
    con.execute(f"UPDATE jobs SET {', '.join(sets)} WHERE job_id=?", params)


def record_error(con: sqlite3.Connection, job_id: int, path: str, stage: str,
                 reason: str) -> None:
    """记一条逐文件失败。不静默吞掉 —— 用户要能查出来。

    ⚠️ 同样必须共用连接（见 update_progress 的说明）。
    """
    con.execute(
        "INSERT INTO job_errors(job_id, path, stage, reason) VALUES(?,?,?,?)",
        (job_id, path, stage, reason),
    )


def get_job(db_path: str, job_id: int) -> Optional[dict[str, Any]]:
    con = _open(db_path)
    try:
        row = con.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        return dict(row) if row else None
    except sqlite3.OperationalError as exc:
        if not _missing_table(exc):
            raise
        return None  # 表还没建 = 没有这个任务
    finally:
        con.close()


def dismiss_job(db_path: str, job_id: int) -> dict[str, Any]:
    """标记一个任务「不再提醒」（阶段48）。

    ⚠️ **只打标记，什么都不改**：
    - status 一点不动（还是 PAUSED，还能「继续」，还能「取消」）；
    - 已入库的数据一分不少；
    - 正在跑的进度条**不受任何影响**。

    跟 cancel_job 的区别就是这里：
    「不再提醒」= 别再烦我了（提示条别再冒出来），
    「取消」= 这个任务别做了。
    以前前端把这两个混成一个按钮，用户点「不再提醒」
    结果把**正在进行的任务也取消了** —— 用户明确要求不能这样。

    标记之后这个任务就从「上次有 N 个任务没跑完」里消失了，
    但它在库里还是 PAUSED —— 用户想接着跑随时可以。
    """
    con = _open(db_path)
    try:
        row = con.execute(
            "SELECT status FROM jobs WHERE job_id=?", (job_id,)
        ).fetchone()
        if row is None:
            raise JobError(f"job {job_id} not found")
        con.execute("UPDATE jobs SET dismissed=1 WHERE job_id=?", (job_id,))
        con.commit()
        return {"job_id": job_id, "status": row["status"], "dismissed": True}
    except sqlite3.OperationalError as exc:
        if not _missing_table(exc):
            raise
        raise JobError(f"job {job_id} not found") from None
    finally:
        con.close()


def seed_vector_progress(db_path: str, job_id: int, *, total: int,
                          done: int) -> None:
    """任务刚建好时，先把「一共要算多少个」写进 jobs 行。

    ⚠️ **为什么必须有这一步**（实测踩过）：
    worker 是**串行**的 —— 一个任务在跑的时候，后面的任务在队列里
    排着（PENDING）。这时候 jobs 行里的计数器全是 0，
    前端轮询就会显示「已算 0 / 0 个视频的向量」——
    用户看着像坏了（实测：视觉检测跑了 21 分钟，
    排在后面的向量任务在队列里等了 15 分钟，一直 0/0）。

    先把总数写进去，前端一提交就能显示
    「已算 1209 / 1212 个视频（排队中…）」，
    不用等 worker 轮到它。

    ⚠️ 口径跟 run_vector_job 一致：
    total = 整个项目里**有帧集**的视频数（universe），
    done = 已经算过向量的那些（universe - 本次要算的）。
    """
    con = _open(db_path)
    try:
        update_progress(con, job_id, total=total, done=done, phase="vector",
                        vector_total=total, vector_done=done,
                        vector_encoded=0, vector_failed=0)
        con.commit()
    finally:
        con.close()


def seed_face_progress(db_path: str, job_id: int, *, total: int,
                       done: int, faces: int = 0) -> None:
    """阶段21：任务刚建好就把「一共要认多少个」写进 jobs 行。

    跟 seed_vector_progress 一个道理 —— worker 是串行的，排队中的任务
    在 jobs 表里计数器全是 0，前端会显示「已识别 0 / 0 个视频」。
    """
    con = _open(db_path)
    try:
        update_progress(con, job_id, total=total, done=done, phase="face",
                        face_total=total, face_done=done,
                        face_faces=faces, face_failed=0)
        con.commit()
    finally:
        con.close()


def list_jobs(db_path: str, limit: int = 20, status: str | None = None) -> list[dict[str, Any]]:
    con = _open(db_path)
    try:
        if status:
            rows = con.execute(
                "SELECT * FROM jobs WHERE status=? ORDER BY job_id DESC LIMIT ?",
                (status, limit),
            ).fetchall()
        else:
            rows = con.execute(
                "SELECT * FROM jobs ORDER BY job_id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]
    except sqlite3.OperationalError as exc:
        if not _missing_table(exc):
            raise
        return []  # 表还没建 = 没有任何任务
    finally:
        con.close()


def list_active_jobs(db_path: str, root: str) -> list[dict[str, Any]]:
    """某个目录下的**正在进行**的任务（排队中 / 正在跑）。

    ⚠️ 阶段50：切换项目之后要靠它把进度条**接回去** ——
       任务本身在库里活着（worker 一直在跑），只是前端的轮询断了。
       换项目时前端把上一个项目的进度条全收了，
       切回来的时候靠这个接口重新挂上。

    ⚠️ 只看**当前项目**的任务（按 root 比）——
       别的项目的任务跟现在这个没关系。

    ⚠️ 按 job_id 从新到旧 —— 前端接进度条时同一种任务只接最新的那个
       （worker 是串行的，同一时刻只有一条在真跑）。
    """
    want = _norm_root(root)
    out: list[dict[str, Any]] = []
    for status in (RUNNING, PENDING):
        for row in list_jobs(db_path, 200, status):
            got = _norm_root(row.get("root") or "")
            if got != want:
                continue
            out.append(row)
    out.sort(key=lambda r: int(r.get("job_id") or 0), reverse=True)
    return out


def get_errors(db_path: str, job_id: int, limit: int = 100) -> list[dict[str, Any]]:
    con = _open(db_path)
    try:
        rows = con.execute(
            "SELECT * FROM job_errors WHERE job_id=? ORDER BY error_id LIMIT ?",
            (job_id, limit),
        ).fetchall()
        return [dict(r) for r in rows]
    except sqlite3.OperationalError as exc:
        if not _missing_table(exc):
            raise
        return []  # 表还没建 = 没有失败记录
    finally:
        con.close()


def delete_error(db_path: str, job_id: int, error_id: int) -> bool:
    """删掉一条失败记录（阶段45）。

    用户在失败文件面板里点某一行右边的「×」→ 删掉这一条。
    ⚠️ **必须带 job_id** —— error_id 是全局自增的，
    只按 error_id 删的话，万一点错了任务就删到别的任务上去了。
    """
    con = _open(db_path)
    try:
        cur = con.execute(
            "DELETE FROM job_errors WHERE job_id=? AND error_id=?",
            (job_id, error_id))
        con.commit()
        return cur.rowcount > 0
    except sqlite3.OperationalError as exc:
        if not _missing_table(exc):
            raise
        return False          # 表还没建 = 没有失败记录
    finally:
        con.close()


def count_errors(db_path: str, job_id: int) -> int:
    con = _open(db_path)
    try:
        return con.execute(
            "SELECT count(*) FROM job_errors WHERE job_id=?", (job_id,)
        ).fetchone()[0]
    except sqlite3.OperationalError as exc:
        if not _missing_table(exc):
            raise
        return 0  # 表还没建 = 0 个失败
    finally:
        con.close()


# ---------- 执行器 ----------

def _skip_dirs_for(cfg: dict[str, Any]) -> list[str]:
    """从配置算出「扫描时要跳过的目录」。

    项目模式（阶段8）下数据目录就在素材目录里面
    （<项目>/.素材库/），不跳过的话几万个缩略图会被当成素材扫进库。

    ⚠️ 老格式没有 data_dir（缩略图在系统缓存目录，不在素材目录里），
    所以老格式下不需要跳过任何东西。
    """
    data_dir = (cfg.get("data_dir") or "").strip()
    return [data_dir] if data_dir else []


def _finish_stopped(con_jobs: sqlite3.Connection, job_id: int,
                    action: str, counts: dict[str, Any],
                    thumbs: dict[str, Any], jobs_db: str,
                    frames_stats: dict[str, Any] | None = None) -> dict[str, Any]:
    """任务被暂停/取消时的收尾。

    action == "pause" → 状态 PAUSED，进度保留，下次可以继续。
    action == "cancel" → 状态 CANCELED，这次索引作废。

    ⚠️ 两种情况**都保留已经入库的数据** ——
    已经扫完的那部分文件是真的扫过了，白扔掉才亏。
    「取消」的语义是「这次任务不再继续」，不是「把已扫的删掉」。
    下次点「重新扫描」时，scan() 会按 (size, mtime) 增量跳过它们，
    相当于从断点接着走。
    """
    frames_stats = frames_stats or {}
    new_status = CANCELED if action == CANCEL_ACTION else PAUSED
    transition(con_jobs, job_id, new_status,
               finished_at=_now(),
               added=counts.get("added", 0), updated=counts.get("updated", 0),
               skipped=counts.get("skipped", 0), removed=counts.get("removed", 0),
               hashed=counts.get("hashed", 0),
               invalidated=counts.get("invalidated", 0),
               thumbs_generated=thumbs.get("generated", 0),
               thumbs_reused=thumbs.get("reused", 0),
               thumbs_failed=thumbs.get("failed", 0),
               frames_generated=frames_stats.get("generated", 0),
               frames_reused=frames_stats.get("reused", 0),
               frames_failed=frames_stats.get("failed", 0))
    # 标记文件已经响应过了，清掉。
    # ⚠️ 必须在状态落库**之后**清 —— 万一这时进程被杀，
    #    下次启动时标记还在，会误以为又要停一次。
    clear_stop_request(jobs_db)
    return {"counts": counts, "thumbs": thumbs, "frames": frames_stats,
            "stopped": new_status}


def run_asr_job(jobs_db: str, job_id: int, root: str, scan_db: str,
                *, force: bool = False) -> dict[str, Any]:
    """执行一个**语音转写**任务（阶段11）。

    和扫描任务的关键区别：
      - **不扫文件**。素材已经在库里了（assets 表），转写只处理视频。
      - **不重算哈希**。sha256 是判断「内容变没变」的依据，
        但那是扫描的活，转写只读。
      - 慢得多（8 小时量级），所以**必须**能暂停/续跑。

    连接策略和 run_job 一样：同一个库就用一个连接。
    转写期间会持有写事务（每转完一个文件提交一次），
    所以搜索还是能读（WAL），只是写会等。

    暂停机制：跟阶段9 一样走**文件**（request_stop / read_stop_request），
    不能走数据库 —— 转写期间 jobs 库被写事务占着，
    另一个连接去写会被挡。
    """
    same_db = _same_db_file(jobs_db, scan_db)
    con = connect(scan_db)
    con_jobs = con if same_db else _open(jobs_db)

    stop_action: dict[str, str] = {}

    def stop_check() -> bool:
        req = read_stop_request(jobs_db)
        if req is None:
            return False
        req_job_id, action = req
        if req_job_id != job_id:
            return False
        stop_action["action"] = action
        return True

    try:
        # 延迟 import：asr_pipeline 要调 ffmpeg / 起模型子进程，
        # 是派生数据层的东西，不能漏进核心。
        import asr_pipeline as pipeline

        def on_progress(done: int, total: int, stats: dict[str, Any]) -> None:
            # ⚠️ 把三个计数**实时**写进 jobs 表。
            # 只写 done/total 的话，前端在任务跑完之前
            # 看到的永远是「有语音 0」—— 用户以为一个都没转出来。
            update_progress(con_jobs, job_id, total=total, done=done, phase="asr",
                            asr_transcribed=stats.get("transcribed", 0),
                            asr_no_speech=stats.get("no_speech", 0),
                            asr_skipped=stats.get("skipped", 0),
                            asr_failed=stats.get("failed", 0),
                            asr_media_seconds=stats.get("media_seconds", 0.0),
                            asr_transcribe_seconds=stats.get("transcribe_seconds", 0.0),
                            asr_current=stats.get("current_path", ""))

        def on_error(path: str, reason: str) -> None:
            record_error(con_jobs, job_id, path, "asr", reason)

        try:
            stats = pipeline.run_pipeline(
                con, root, force=force,
                db_path=scan_db,
                progress=on_progress, on_error=on_error,
                stop_check=stop_check,
            )
        except Exception as exc:
            raise JobError(f"{type(exc).__name__}: {exc}") from exc

        # 被暂停/取消了 → 保留已入库的转写，状态改掉。
        if stats.get("stopped"):
            new_status = (CANCELED if stop_action.get("action") == CANCEL_ACTION
                          else PAUSED)
            transition(con_jobs, job_id, new_status, finished_at=_now(),
                       asr_transcribed=stats["transcribed"],
                       asr_no_speech=stats["no_speech"],
                       asr_skipped=stats["skipped"],
                       asr_failed=stats["failed"])
            clear_stop_request(jobs_db)
            return stats

        transition(con_jobs, job_id, DONE, finished_at=_now(),
                   asr_transcribed=stats["transcribed"],
                   asr_no_speech=stats["no_speech"],
                   asr_skipped=stats["skipped"],
                   asr_failed=stats["failed"],
                   asr_media_seconds=stats["media_seconds"],
                   asr_transcribe_seconds=stats["transcribe_seconds"])
        return stats
    except JobError as exc:
        _fail(con_jobs, job_id, str(exc))
        raise
    except Exception as exc:
        _fail(con_jobs, job_id, f"{type(exc).__name__}: {exc}")
        raise
    finally:
        con.close()
        if con_jobs is not con:
            con_jobs.close()


def run_vision_job(jobs_db: str, job_id: int, root: str, scan_db: str,
                   data_dir: str = "", *, force: bool = False) -> dict[str, Any]:
    """执行一个**视觉检测**任务（阶段15：空镜识别）。

    和 run_asr_job 一个套路：
      - 不重扫文件（素材已经在库里了）
      - 慢（348 个视频约 12 分钟），所以必须能暂停/续跑
      - 暂停信号走**文件**（跟阶段9 一样），不能走数据库 ——
        检测期间 jobs 库被写事务占着，另一个连接写会 "database is locked"

    data_dir: 数据目录（帧集在 <数据目录>/frames/ 下）。
              没给就用 scan_db 的父目录。
    """
    same_db = _same_db_file(jobs_db, scan_db)
    con = connect(scan_db)
    con_jobs = con if same_db else _open(jobs_db)

    stop_action: dict[str, str] = {}

    def stop_check() -> bool:
        req = read_stop_request(jobs_db)
        if req is None:
            return False
        req_job_id, action = req
        if req_job_id != job_id:
            return False
        stop_action["action"] = action
        return True

    try:
        # 延迟 import：vision_pipeline 会 import vision，是派生数据层的东西。
        import vision as vis
        import vision_pipeline as vpipe

        vis.ensure_visual_schema(con)

        if not data_dir:
            data_dir = str(Path(scan_db).resolve().parent)

        # ⚠️ **断点续跑**要算清楚两个数：
        #    universe = 一共有多少个视频要检测（都有帧集的）
        #    done_base = 这次开始之前已经检测过多少个
        #
        #    为什么不能直接用「这一轮要跑几个」当 total：
        #    暂停后 plan() 只返回**还没检测**的那些，
        #    续跑时 done 会从 0 重来 —— 进度条跳回 0，
        #    用户以为白干了（而实际只重做了没做的那部分）。
        #
        #    plan(force=True) = 不跳过任何已检测的 = 全集；
        #    plan(force=False) = 跳过已检测的 = 这次要做的。
        #    两者一减就是「之前做过多少」。
        todo_now = len(vpipe.plan(con, force=force))
        universe = len(vpipe.plan(con, force=True))
        done_base = max(0, universe - todo_now)

        def on_progress(done: int, total: int, stats: dict[str, Any]) -> None:
            # 进度是**连续的**：之前做过的算进来。
            #
            # ⚠️ 「空镜 N 个 / 含人物 N 个」要用**数据库里的累计值**，
            #    不能用这一轮的 stats —— 断点续跑时这一轮只跑了剩下的那些，
            #    用 stats 会显示「空镜 0 个」，跟上面那行汇总对不上。
            h = vis.visual_health(con)
            update_progress(con_jobs, job_id, total=universe,
                            done=done_base + done, phase="vision",
                            vision_done=done_base + done, vision_total=universe,
                            vision_analyzed=h.get("analyzed", 0),
                            vision_empty=h.get("empty", 0),
                            vision_people=h.get("with_people", 0),
                            vision_failed=stats.get("failed", 0))

        def on_error(path: str, reason: str) -> None:
            record_error(con_jobs, job_id, path, "vision", reason)

        try:
            stats = vpipe.run_pipeline(
                con, data_dir, force=force,
                progress=on_progress, on_error=on_error,
                stop_check=stop_check)
        except Exception as exc:
            raise JobError(f"{type(exc).__name__}: {exc}") from exc

        if stats.get("stopped"):
            new_status = (CANCELED if stop_action.get("action") == CANCEL_ACTION
                          else PAUSED)
            h = vis.visual_health(con)
            transition(con_jobs, job_id, new_status, finished_at=_now(),
                       done=done_base + stats.get("done", 0),
                       total=universe,
                       vision_done=done_base + stats.get("done", 0),
                       vision_total=universe,
                       vision_analyzed=h.get("analyzed", 0),
                       vision_empty=h.get("empty", 0),
                       vision_people=h.get("with_people", 0),
                       vision_failed=stats.get("failed", 0))
            clear_stop_request(jobs_db)
            return stats

        h = vis.visual_health(con)
        transition(con_jobs, job_id, DONE, finished_at=_now(),
                   done=done_base + stats.get("done", 0),
                   total=universe,
                   vision_done=done_base + stats.get("done", 0),
                   vision_total=universe,
                   vision_analyzed=h.get("analyzed", 0),
                   vision_empty=h.get("empty", 0),
                   vision_people=h.get("with_people", 0),
                   vision_failed=stats.get("failed", 0))
        return stats
    except JobError as exc:
        _fail(con_jobs, job_id, str(exc))
        raise
    except Exception as exc:
        _fail(con_jobs, job_id, f"{type(exc).__name__}: {exc}")
        raise
    finally:
        con.close()
        if con_jobs is not con:
            con_jobs.close()


def run_vector_job(jobs_db: str, job_id: int, root: str, scan_db: str,
                   data_dir: str = "", *, force: bool = False) -> dict[str, Any]:
    """执行一个**视觉向量**任务（阶段19：SigLIP 向量）。

    和 run_vision_job 一个套路：
      - 不重扫文件（素材和帧集已经在库里了）
      - 慢（17894 帧约 27 分钟），所以必须能暂停/续跑
      - 暂停信号走**文件**（跟阶段9 一样）

    data_dir: 数据目录（帧集在 <数据目录>/frames/ 下）。
              没给就用 scan_db 的父目录。
    """
    same_db = _same_db_file(jobs_db, scan_db)
    con = connect(scan_db)
    con_jobs = con if same_db else _open(jobs_db)

    stop_action: dict[str, str] = {}

    def stop_check() -> bool:
        req = read_stop_request(jobs_db)
        if req is None:
            return False
        req_job_id, action = req
        if req_job_id != job_id:
            return False
        stop_action["action"] = action
        return True

    try:
        # 延迟 import：vector_pipeline 会 import vectors。
        import vectors as vec
        import vector_pipeline as vpipe

        vec.ensure_vector_schema(con)

        if not data_dir:
            data_dir = str(Path(scan_db).resolve().parent)

        # ⚠️ 断点续跑的算法跟 vision 一个套路：
        #    plan(force=True) = 全集，plan(force=False) = 这次要做的，
        #    两者一减就是「之前做过多少」。
        todo_now = len(vpipe.plan(con, force=force))
        universe = len(vpipe.plan(con, force=True))
        done_base = max(0, universe - todo_now)

        # on_note 要用「当前跑到第几个」，但它自己拿不到 —— 记一份。
        _last_done = {"n": 0}

        def on_progress(done: int, total: int, stats: dict[str, Any]) -> None:
            _last_done["n"] = done
            h = vec.vector_health(con)
            update_progress(con_jobs, job_id, total=universe,
                            done=done_base + done, phase="vector",
                            vector_done=done_base + done, vector_total=universe,
                            vector_encoded=h.get("assets", 0),
                            vector_failed=stats.get("failed", 0))

        def on_note(note: str) -> None:
            """告诉界面「现在在干什么」（比如正在加载模型）。

            ⚠️ 第一次编码要等 26.4 秒加载 SigLIP ——
            不说人话的话用户看着进度条不动，以为按钮坏了（实测）。
            """
            update_progress(con_jobs, job_id, total=universe,
                            done=done_base + _last_done["n"], phase="vector",
                            vector_total=universe,
                            vector_done=done_base + _last_done["n"],
                            vector_current=note)

        def on_error(path: str, reason: str) -> None:
            record_error(con_jobs, job_id, path, "vector", reason)

        try:
            stats = vpipe.run_pipeline(
                con, data_dir, force=force,
                progress=on_progress, on_error=on_error, on_note=on_note,
                stop_check=stop_check)
        except Exception as exc:
            raise JobError(f"{type(exc).__name__}: {exc}") from exc

        if stats.get("stopped"):
            new_status = (CANCELED if stop_action.get("action") == CANCEL_ACTION
                          else PAUSED)
            h = vec.vector_health(con)
            vec.invalidate_cache()
            transition(con_jobs, job_id, new_status, finished_at=_now(),
                       done=done_base + stats.get("done", 0),
                       total=universe,
                       vector_done=done_base + stats.get("done", 0),
                       vector_total=universe,
                       vector_encoded=h.get("assets", 0),
                       vector_failed=stats.get("failed", 0),
                       vector_current="")
            clear_stop_request(jobs_db)
            return stats

        h = vec.vector_health(con)
        # 算完向量 → 内存里的向量缓存作废（下次查询要重新读库）。
        vec.invalidate_cache()
        transition(con_jobs, job_id, DONE, finished_at=_now(),
                   done=done_base + stats.get("done", 0),
                   total=universe,
                   vector_done=done_base + stats.get("done", 0),
                   vector_total=universe,
                   vector_encoded=h.get("assets", 0),
                   vector_failed=stats.get("failed", 0),
                   vector_current="")
        return stats
    except JobError as exc:
        _fail(con_jobs, job_id, str(exc))
        raise
    except Exception as exc:
        _fail(con_jobs, job_id, f"{type(exc).__name__}: {exc}")
        raise
    finally:
        con.close()
        if con_jobs is not con:
            con_jobs.close()


def run_face_job(jobs_db: str, job_id: int, root: str, scan_db: str,
                 data_dir: str = "", *, force: bool = False) -> dict[str, Any]:
    """执行一个**人脸识别**任务（阶段21：SCRFD 检测 + ArcFace 嵌入）。

    和 run_vector_job 一个套路：
      - 不重扫文件（素材和帧集已经在库里了）
      - 慢（全库 17894 帧约 70 分钟），所以必须能暂停/续跑
      - 暂停信号走**文件**（跟阶段9 一样）

    ⚠️ 这一版**只做识别，不做聚类**。聚类是「点一下就跑完」的活
    （几百毫秒到几秒），放进任务系统里反而要用户等轮询；
    它由界面上的「重新聚类」按钮 / `face-cluster` 命令直接调。
    """
    same_db = _same_db_file(jobs_db, scan_db)
    con = connect(scan_db)
    con_jobs = con if same_db else _open(jobs_db)

    stop_action: dict[str, str] = {}

    def stop_check() -> bool:
        req = read_stop_request(jobs_db)
        if req is None:
            return False
        req_job_id, action = req
        if req_job_id != job_id:
            return False
        stop_action["action"] = action
        return True

    try:
        # 延迟 import：face_pipeline 会 import faces。
        import faces as fc
        import face_pipeline as fpipe

        fc.ensure_face_schema(con)

        if not data_dir:
            data_dir = str(Path(scan_db).resolve().parent)

        sig = fc.params_signature(fpipe.DEFAULT_DET_SIZE, fpipe.DEFAULT_CONF,
                                  fpipe.DEFAULT_MIN_FACE)
        # ⚠️ 断点续跑的算法跟 vector 一个套路：
        #    plan(force=True) = 全集，plan(force=False) = 这次要做的，
        #    两者一减就是「之前做过多少」。
        todo_now = len(fpipe.plan(con, force=force, params=sig))
        universe = len(fpipe.plan(con, force=True))
        done_base = max(0, universe - todo_now)

        def on_progress(done: int, total: int, stats: dict[str, Any]) -> None:
            update_progress(con_jobs, job_id, total=universe,
                            done=done_base + done, phase="face",
                            face_done=done_base + done, face_total=universe,
                            face_faces=stats.get("faces", 0),
                            face_failed=stats.get("failed", 0))

        def on_error(path: str, reason: str) -> None:
            record_error(con_jobs, job_id, path, "face", reason)

        try:
            stats = fpipe.run_pipeline(
                con, data_dir, force=force,
                progress=on_progress, on_error=on_error,
                stop_check=stop_check)
        except Exception as exc:
            raise JobError(f"{type(exc).__name__}: {exc}") from exc

        if stats.get("stopped"):
            new_status = (CANCELED if stop_action.get("action") == CANCEL_ACTION
                          else PAUSED)
            transition(con_jobs, job_id, new_status, finished_at=_now(),
                       done=done_base + stats.get("done", 0),
                       total=universe,
                       face_done=done_base + stats.get("done", 0),
                       face_total=universe,
                       face_faces=stats.get("faces", 0),
                       face_failed=stats.get("failed", 0))
            clear_stop_request(jobs_db)
            return stats

        transition(con_jobs, job_id, DONE, finished_at=_now(),
                   done=done_base + stats.get("done", 0),
                   total=universe,
                   face_done=done_base + stats.get("done", 0),
                   face_total=universe,
                   face_faces=stats.get("faces", 0),
                   face_failed=stats.get("failed", 0))
        return stats
    except JobError as exc:
        _fail(con_jobs, job_id, str(exc))
        raise
    except Exception as exc:
        _fail(con_jobs, job_id, f"{type(exc).__name__}: {exc}")
        raise
    finally:
        con.close()
        if con_jobs is not con:
            con_jobs.close()


def run_job(jobs_db: str, job_id: int, root: str, scan_db: str,
            cache_dir: str, force: bool = False,
            skip_dirs: list[str] | None = None,
            data_dir: str = "", make_frames: bool = True,
            frame_tier: str = "standard") -> dict[str, Any]:
    """执行一个扫描任务。

    调用前任务必须已经是 RUNNING（由 worker 的 CAS 认领完成）。
    进度写回 jobs 表，前端轮询 /api/jobs/{id} 就能看到。

    force=True = 无视 mtime/size，每个文件都重算哈希（阶段4c）。

    **连接策略**：正常情况 jobs 表和素材表在同一个库里，
    那就只用**一个连接** —— 扫描期间它持有写锁，
    别的连接写同一个库必然 "database is locked"。
    只有当 jobs 库和扫描库真的不同时，才开第二个连接
    （不同库之间没有锁冲突）。

    skip_dirs: 扫描时跳过的目录（项目模式下是数据目录本身 ——
    它就在素材目录里面，不跳过的话几万个缩略图会被当成素材）。

    data_dir: 数据目录。帧集存在 <数据目录>/frames/ 下。
    make_frames: False = 不抽帧（只要缩略图）。
    frame_tier: 抽帧档位（standard / fine）。
    """
    skip_dirs = skip_dirs or []
    same_db = _same_db_file(jobs_db, scan_db)
    con = connect(scan_db)
    con_jobs = con if same_db else _open(jobs_db)
    counts = {"added": 0, "updated": 0, "skipped": 0, "removed": 0}
    thumbs = {"generated": 0, "reused": 0, "failed": 0}
    frames_stats = {"generated": 0, "reused": 0, "failed": 0, "stopped": 0}

    # 暂停/取消的检查点。
    # ⚠️ 这里**不能**用数据库：扫描期间 jobs 库被写事务占着，
    #    另一个连接读是可以的（WAL），但写会被挡。
    #    所以标记走文件（见 request_stop）。
    stop_action: dict[str, str] = {}

    def stop_check() -> bool:
        """在提交点问一次要不要停。返回 True = 停下来。"""
        req = read_stop_request(jobs_db)
        if req is None:
            return False
        req_job_id, action = req
        # 只认当前这个任务的请求 —— 别的任务的标记不该影响我们。
        if req_job_id != job_id:
            return False
        stop_action["action"] = action
        return True

    try:
        # ⚠️ 关键：进度回写和错误记录都用**正在干活的那个连接**。
        # 扫描期间 con 持有写事务，同一个库上再开连接去写就会
        # "database is locked"（实测踩过）。共用连接就等于把进度
        # 写进当前事务里，一起提交。
        #
        # 第一阶段：扫文件、算 hash、写库。
        # scan() 内部每 50 个文件提交一次并回调 progress，
        # 所以长扫描不会一直占着写锁，搜索还能正常响应。
        def on_progress(done: int, total: int) -> None:
            update_progress(con_jobs, job_id, total=total, done=done, phase="scan")

        def on_error(path: str, reason: str) -> None:
            record_error(con_jobs, job_id, path, "scan", reason)

        # 阶段23：记下扫描开始时库里最大的 asset_id（只记第一次，续跑不覆盖）。
        try:
            from_id = int(con.execute(
                "SELECT coalesce(max(asset_id), 0) FROM assets").fetchone()[0])
            con_jobs.execute(
                "UPDATE jobs SET asset_id_from=? WHERE job_id=? AND asset_id_from=0",
                (from_id, job_id))
        except sqlite3.Error:
            pass

        try:
            counts = scan(root, con, progress=on_progress, on_error=on_error,
                          force=bool(force), skip_dirs=skip_dirs,
                          stop_check=stop_check)
        except Exception as exc:
            raise JobError(f"{type(exc).__name__}: {exc}") from exc

        # 扫描阶段被暂停/取消了 → 不进缩略图阶段，直接落状态返回。
        if counts.get("stopped"):
            return _finish_stopped(con_jobs, job_id, stop_action.get("action"),
                                   counts, thumbs, jobs_db)

        # 阶段27：顺手清掉过期太久的回收站记录（默认 30 天）。
        #
        # ⚠️ 为什么放在这儿：
        #    回收站是**累加**的（删一个素材多一条快照，实测 75~100 KB），
        #    不设上限的话一直涨（删光 1224 个 ≈ 100 MB）。
        #    放在扫描里顺带清 —— 扫描本来就在跑，不用另起定时器。
        #
        # ⚠️ 失败不许影响扫描：清回收站是「顺手做的事」，
        #    失败了就下次再说，扫描结果照样有效。
        try:
            from trash import expire_old
            expired = expire_old(con)
            if expired["removed"]:
                print(f"[worker] 回收站清掉 {expired['removed']} 条过期记录"
                      f"（{expired['bytes'] // 1024} KB）")
        except Exception as exc:
            print(f"[worker] 清过期回收站失败（不影响扫描）：{exc}")

        # 第二阶段：生成缩略图（派生数据，失败不影响扫描结果）
        def on_thumb_progress(done: int, total: int) -> None:
            update_progress(con_jobs, job_id, total=total, done=done, phase="thumb")

        try:
            cdir = resolve_cache_dir(cache_dir)
            thumbs = ensure_thumbs(
                con, root, cdir,
                progress=on_thumb_progress,
                on_error=lambda p, s, r: record_error(con_jobs, job_id, p, s, r),
                stop_check=stop_check,
            )
            prune_orphan_files(con, cdir)
        except Exception as exc:
            # 缩略图是派生数据，失败只记一笔，不让整个任务挂掉。
            record_error(con_jobs, job_id, "*", "thumb", f"{type(exc).__name__}: {exc}")

        # 缩略图阶段被暂停/取消了。
        if thumbs.get("stopped"):
            return _finish_stopped(con_jobs, job_id, stop_action.get("action"),
                                   counts, thumbs, jobs_db, frames_stats)

        # ── 第三阶段：帧集（阶段10）──
        #
        # 给模型看的：一组按视频长度均匀铺满整段时间的帧。
        # 派生数据 —— 失败只记一笔，不影响前面已经扫好的东西。
        #
        # ⚠️ 这一步是**并发**的（线程池 + 多个 ffmpeg 进程），
        #    所以比前两步快得多：实测 22.7 个视频/秒。
        if make_frames and data_dir:
            def on_frame_progress(done: int, total: int) -> None:
                update_progress(con_jobs, job_id, total=total, done=done,
                                phase="frames")

            try:
                frames_stats = framesmod.ensure_frame_sets(
                    con, root, data_dir, tier=frame_tier,
                    progress=on_frame_progress,
                    on_error=lambda p, r: record_error(
                        con_jobs, job_id, p, "frames", r),
                    stop_check=stop_check,
                )
                framesmod.prune_orphan_zips(con, data_dir)
            except Exception as exc:
                record_error(con_jobs, job_id, "*", "frames",
                             f"{type(exc).__name__}: {exc}")

            if frames_stats.get("stopped"):
                return _finish_stopped(con_jobs, job_id,
                                       stop_action.get("action"),
                                       counts, thumbs, jobs_db, frames_stats)

        transition(con_jobs, job_id, DONE, finished_at=_now(),
                   added=counts["added"], updated=counts["updated"],
                   skipped=counts["skipped"], removed=counts["removed"],
                   hashed=counts.get("hashed", 0),
                   invalidated=counts.get("invalidated", 0),
                   thumbs_generated=thumbs["generated"],
                   thumbs_reused=thumbs["reused"],
                   thumbs_failed=thumbs["failed"],
                   frames_generated=frames_stats.get("generated", 0),
                   frames_reused=frames_stats.get("reused", 0),
                   frames_failed=frames_stats.get("failed", 0))
        return {"counts": counts, "thumbs": thumbs, "frames": frames_stats}
    except JobError as exc:
        _fail(con_jobs, job_id, str(exc))
        raise
    except Exception as exc:
        _fail(con_jobs, job_id, f"{type(exc).__name__}: {exc}")
        raise
    finally:
        con.close()
        if con_jobs is not con:
            con_jobs.close()


def run_rebuild_job(jobs_db: str, job_id: int, root: str, scan_db: str,
                    retag: bool = False) -> dict[str, Any]:
    """执行一个**重建索引**任务（阶段4c）。

    和扫描任务的关键区别：**一个字节的文件内容都不读**。
    索引和标签都是从 assets.path 推导出来的，
    而 assets.path 已经在库里了 —— 所以重建只是纯数据库操作。

    所以它比扫描快得多（50000 条素材：451ms vs 几十秒），
    也不受素材盘是否插着的影响。

    retag=True 时连标签一起重算（标签同样只依赖路径）。
    """
    same_db = _same_db_file(jobs_db, scan_db)
    con = connect(scan_db)
    con_jobs = con if same_db else _open(jobs_db)
    try:
        # 进度：素材总数就是「要重建多少条索引」。
        total = con.execute("SELECT count(*) FROM assets").fetchone()[0]
        update_progress(con_jobs, job_id, total=total, done=0, phase="rebuild")
        try:
            result = rebuild_index(con, retag=retag, root=root)
        except Exception as exc:
            raise JobError(f"{type(exc).__name__}: {exc}") from exc
        update_progress(con_jobs, job_id, total=total, done=total, phase="rebuild")
        transition(con_jobs, job_id, DONE, finished_at=_now(),
                   added=result["indexed"], skipped=0, updated=0, removed=0,
                   hashed=0,
                   thumbs_generated=0, thumbs_reused=0, thumbs_failed=0)
        return result
    except JobError as exc:
        _fail(con_jobs, job_id, str(exc))
        raise
    except Exception as exc:
        _fail(con_jobs, job_id, f"{type(exc).__name__}: {exc}")
        raise
    finally:
        con.close()
        if con_jobs is not con:
            con_jobs.close()


def _fail(con: sqlite3.Connection, job_id: int, reason: str) -> None:
    """标记失败。已经是 FAILED 就别再改（避免覆盖原始原因）。

    ⚠️ **先把连接上没提交的事务回滚掉**（2026-12-07 实测踩过）：
    任务常常是崩在某个写事务里的（scan 每 50 个文件提交一次，崩的时候
    很可能正开着事务）。这时 _fail 的 UPDATE 也落在同一个事务里，
    异常往上抛、连接一关，事务回滚 —— **连「失败」这个标记也一起被回滚了**，
    任务就永远停在「运行中」，前端一直转圈。

    回滚掉的那部分（最多 50 个文件）下次扫描会重做 —— 扫描是增量的，
    已提交的那部分不受影响。
    """
    try:
        if con.in_transaction:
            con.rollback()
    except sqlite3.Error:
        pass
    try:
        transition(con, job_id, FAILED, finished_at=_now(), error=reason)
    except JobError:
        pass


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


# ---------- 后台 worker ----------

class ScanWorker:
    """后台扫描线程。

    为什么不用 FastAPI 的 BackgroundTasks：
    BackgroundTasks 跟请求生命周期绑定，进程重启就没了，也没法报进度。
    自己开线程 + 状态存 SQLite，才能做到「进程重启后任务还在」。

    为什么只跑一个？
    SQLite 同一时刻只能有一个写者。多个扫描并发写会互相等。
    而且用户要的是「不卡住页面」，不是「更快」—— 串行完全够。
    """

    def __init__(self) -> None:
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._current: Optional[int] = None
        self._reaped = False

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="scan-worker", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    @property
    def alive(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    @property
    def current_job(self) -> Optional[int]:
        return self._current

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self._tick()
            except Exception:
                # worker 线程绝不能因为一次异常就死掉。
                traceback.print_exc()
            self._stop.wait(0.5)

    def _tick(self) -> None:
        """认领一个待处理任务并执行。"""
        from api import load_config

        cfg = load_config()
        jobs_db = cfg["db"]

        # 进程重启后，之前卡在 RUNNING 的任务永远不会再动了 —— 标记为失败，
        # 让用户知道「上次那个中断了」，而不是永远转圈。
        self._reap_stale(jobs_db)

        row = self._claim(jobs_db)
        if row is None:
            return

        job_id = row["job_id"]
        self._current = job_id
        try:
            # kind 决定干什么活。三种任务共用同一个 worker（串行执行），
            # 因为它们写的是同一个库 —— SQLite 只能一个写者。
            if row.get("kind") == "rebuild":
                run_rebuild_job(jobs_db, job_id, row["root"], row["scan_db"],
                                retag=bool(row.get("retag")))
            elif row.get("kind") == "asr":
                run_asr_job(jobs_db, job_id, row["root"], row["scan_db"],
                            force=bool(row.get("force")))
            elif row.get("kind") == "vision":
                run_vision_job(jobs_db, job_id, row["root"], row["scan_db"],
                               cfg.get("data_dir") or "",
                               force=bool(row.get("force")))
            elif row.get("kind") == "vector":
                run_vector_job(jobs_db, job_id, row["root"], row["scan_db"],
                               cfg.get("data_dir") or "",
                               force=bool(row.get("force")))
            elif row.get("kind") == "face":
                run_face_job(jobs_db, job_id, row["root"], row["scan_db"],
                             cfg.get("data_dir") or "",
                             force=bool(row.get("force")))
            else:
                run_job(jobs_db, job_id, row["root"], row["scan_db"],
                        cfg.get("cache_dir") or "", force=bool(row.get("force")),
                        skip_dirs=_skip_dirs_for(cfg),
                        data_dir=cfg.get("data_dir") or "",
                        make_frames=bool(row.get("frames", 1)),
                        frame_tier=row.get("frame_tier") or "standard")
        except BaseException as exc:
            traceback.print_exc()
            self._abandon(jobs_db, job_id, exc)
            if not isinstance(exc, Exception):
                # SystemExit / KeyboardInterrupt 之类：任务已经收尾，
                # 让它照常往上走（线程会结束，但库里不会留一个「运行中」）。
                raise
        finally:
            self._current = None

    def _abandon(self, jobs_db: str, job_id: int, exc: BaseException) -> None:
        """任务崩了之后的收尾：**别让它永远停在「运行中」**。

        ⚠️ 实测踩过（2026-12-07）：任务崩了之后 jobs 行还停在 RUNNING ——
        前端一直转圈；同一个目录再点「同步素材」会被当成「已经在跑了」
        直接复用这个僵尸任务；只能等重启服务（启动时把僵尸任务收成「已暂停」）。

        为什么会这样：
        - 崩在 try 块外面（比如连库就失败）→ 根本没走到「标记失败」那一步；
        - 崩在写事务里 → 「失败」标记写在同一个事务里，连接一关被一起回滚
          （这一条已在 _fail 里修掉，这里是第二道保险）。

        所以这里用**新连接**再确认一次：还是 RUNNING 就标成 FAILED，带上原因。
        run_*_job 的 finally 已经把它的连接关了，不会跟自己抢写锁。

        写不进去（别的进程占着写锁 / 库坏了）就重试几次；再不行打一行醒目的日志 ——
        那种情况下所有接口都会报错，用户看得到，不算「悄悄卡住」。
        """
        reason = f"任务异常退出：{type(exc).__name__}: {exc}"
        for attempt in range(3):
            con = None
            try:
                con = _open(jobs_db)
                row = con.execute(
                    "SELECT status FROM jobs WHERE job_id=?", (job_id,)
                ).fetchone()
                if row is None or row["status"] != RUNNING:
                    return  # 已经收过尾了（失败 / 暂停 / 取消 / 完成）—— 别覆盖
                transition(con, job_id, FAILED, finished_at=_now(), error=reason)
                return
            except (sqlite3.Error, JobError, OSError) as err:
                if attempt == 2:
                    print(f"[worker] 任务 {job_id} 崩了，"
                          f"但没能把状态改成「失败」：{err}", flush=True)
            finally:
                if con is not None:
                    con.close()
            time.sleep(0.5)

    def _claim(self, jobs_db: str) -> Optional[dict[str, Any]]:
        """认领一个 PENDING 任务。

        用 UPDATE ... WHERE status='PENDING' 做 CAS，
        这样即使以后加到多个 worker，也不会两个线程领到同一个任务。
        """
        con = _open(jobs_db)
        try:
            row = con.execute(
                "SELECT * FROM jobs WHERE status=? ORDER BY job_id LIMIT 1", (PENDING,)
            ).fetchone()
            if row is None:
                return None
            cur = con.execute(
                "UPDATE jobs SET status=?, started_at=? WHERE job_id=? AND status=?",
                (RUNNING, _now(), row["job_id"], PENDING),
            )
            con.commit()
            if cur.rowcount != 1:
                return None  # 被别人抢走了
            return dict(row)
        except sqlite3.OperationalError as exc:
            if not _missing_table(exc):
                raise
            # 表还没建（服务启动后才新建的项目）→ 没有待处理的任务。
            # 不接住的话 worker 每 0.5 秒往终端刷一条 traceback。
            return None
        finally:
            con.close()

    def _reap_stale(self, jobs_db: str) -> None:
        """把上次进程留下的僵尸 RUNNING 任务标记为 PAUSED。

        只在这个进程第一次 tick 时做一次，
        不然会把正在跑的任务误杀。

        ⚠️ 以前这里标的是 FAILED（「进程重启导致任务中断」）。
        现在改成 **PAUSED** —— 因为扫描是增量的、每 50 个文件提交一次，
        上次跑过的部分**还在库里**，可以直接接着跑。
        标成 FAILED 的话，用户看到的是「失败」，只能从头再来，
        几小时的活白干。
        """
        if self._reaped:
            return
        self._reaped = True
        con = _open(jobs_db)
        try:
            con.execute(
                "UPDATE jobs SET status=?, error=?, finished_at=? WHERE status=?",
                (PAUSED, "上次运行被中断（关电脑 / 进程结束），可以继续",
                 _now(), RUNNING),
            )
            con.commit()
        except sqlite3.OperationalError as exc:
            if not _missing_table(exc):
                raise
            # 表还没建 → 没有僵尸任务可收。什么都不做。
        finally:
            con.close()


worker = ScanWorker()
