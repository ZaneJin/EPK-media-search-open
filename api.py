#!/usr/bin/env python3
"""阶段1：把阶段0 的命令行包成 HTTP 接口。

设计原则：API 层只做「翻译」，不碰业务逻辑。
所有真正干活的事（切词、扫描、搜索）都在 mini_media_db.py 里，
命令行和 HTTP 走的是同一套代码，所以两边行为永远一致。

阶段2 补充：root（要扫描哪个文件夹）不再是写死的常量，
而是通过 /api/config 在运行时读写，页面启动时读一次即可。

阶段3a 补充：加了一层缩略图缓存（thumbs.py）。
关键约定：缩略图是「派生数据」，跑在扫描事务之外，
生成失败只记账，不影响素材入库。
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
import zipfile
from pathlib import Path
from typing import Any, Optional

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from mini_media_db import (DB_PATH, SORTS, Filters, backfill_shot_dates, check_changes,
                             duplicates, duplicates_summary, facets, filter_sql, fts_query,
                             init_db, index_health,
                             parse_date, parse_shot_date, rebuild_index, scan,
                             search, search_count,
                             # 阶段31/32：搜索历史。
                             record_search, search_history, delete_search,
                             # 阶段20：人工标签（「审核敏感」）。
                             SENSITIVE_TAG, manual_tagged_ids, list_manual_tags,
                             set_manual_tag, clear_manual_tag)
from thumbs import clear_thumbs, ensure_thumbs, prune_orphan_files, resolve_cache_dir
# 阶段5.1：视频抽帧。这个模块只依赖标准库 + ffmpeg，不影响 API 层的依赖。
import videoframe
# 阶段6：macOS 原生文件夹选择器。纯标准库 + osascript。
import pickdir
# 阶段7：库的数据目录（database + thumbs + library.json）。
import library
import volumes
# 阶段11：语音转写。分词/检索层（纯标准库）+ 管线编排层。
import transcript as tx
# 阶段52：「哪些文件算视频」的判定收拢到一处（videomatch 纯标准库）。
import videomatch as vm
import asr_pipeline as asrp
# 阶段25：转写前的空间 / 时间预估。纯标准库，只查元数据表 + 磁盘剩余空间。
import asr_estimate as asre
# 阶段15：视觉检测（空镜识别）。纯标准库层 + 派生数据层。
import vision as vis
import vision_pipeline as vpipe

import vectors as vec
import vector_pipeline as vpvec

# 阶段21：人脸识别。纯标准库层（faces）+ 管线编排层（face_pipeline）。
import faces as fcs
import face_pipeline as fpipe
# 阶段21b：参考人物（用户上传的肖像照片）
import people_refs as prefs
# 阶段23：回收站（删掉的素材一键恢复）+ 帧集（清孤儿 zip 用）
import trash as trashmod
import frames as framesmod

# 阶段3b：异步扫描任务。import 在模块顶层，但 worker 线程在 startup 时才启动。
import jobs as jobq

app = FastAPI(
    title="EPK数据库 API",
    description="扫文件夹 → 写 SQLite → FTS5 中文搜",
    version="1.1.0",
)

# 阶段2 要用 Stitch 生成的页面来调这个接口，浏览器同源策略会拦，
# 所以开发期放开 CORS。
# 页面本身也由本服务托管（见文件末尾的 StaticFiles），同源访问时其实用不到 CORS，
# 但保留它，这样用别的前端服务器（如 python -m http.server）打开页面也能调通。
#
# ⚠️ **阶段57：收紧** —— 以前是 `allow_origins=["*"]`，
#    意思是**本机任何一个网站**都能从浏览器里调这个接口
#    （服务只监听 127.0.0.1，但「用户开着这个 app、同时开着一个坏网页」
#    那个网页照样能调 —— 能读你的素材库、能改你的配置）。
#    现在只允许**本机**的来源。
#
# ⚠️ **用正则，不用固定列表** —— 端口是变的（桌面外壳自动探测），
#    写死 8848 会让外壳（8849）的前端被 CORS 拦掉。
app.add_middleware(
    CORSMiddleware,
    # 只允许 http/https 的本机来源（IPv4 / IPv6 / 主机名）。
    allow_origin_regex=r"^https?://(127\.0\.0\.1|localhost|\[::1\])(:\d+)?$",
    allow_methods=["*"],
    allow_headers=["*"],
)

# ---------- 运行时配置 ----------

BASE_DIR = Path(__file__).resolve().parent

# 应用自己的支持目录。
# ⚠️ **不是** library.default_data_dir()（那是 ~/Library/Application Support/mini-media，
#    里面放数据库和缩略图，是**数据**，会被用户搬到外接盘）。
#    配置是**设置** —— 它得留在本机，不然「换数据目录」会把设置一起搬走，
#    或者「清空数据目录」把设置一起抹了。
#
#    ⚠️ 注意跟 default_data_dir() 差一个大小写和连字符：
#       MiniMedia  = 本应用的支持目录（配置 + 模型 + 三套 ML venv）
#       mini-media = 默认数据目录（数据库 + 缩略图）
#       macOS 默认大小写不敏感，但这两个名字**差一个连字符**，是两个目录。
APP_SUPPORT_DIR = Path.home() / "Library/Application Support/MiniMedia"

# 配置文件路径。默认在应用支持目录里，
# 但可以用环境变量 MM_CONFIG 指向别处 —— 测试要用。
#
# 为什么需要这个：UI 测试要跑在「测试素材」上，不能碰用户的真实配置。
# 之前的做法是「备份 config.json → 改写 → 测 → 改回来」，
# 中途任何一步崩了（Ctrl-C、进程被杀），用户的配置就留在测试状态了 ——
# 下次启动指向一个不存在的测试目录，很难查。
# 改成「用另一个配置文件」之后，测试根本不碰用户的文件。
CONFIG_PATH = Path(os.environ.get("MM_CONFIG") or (APP_SUPPORT_DIR / "config.json")).expanduser()

# ⚠️ MM_CONFIG 存在 = **测试模式**。
#
# 这个标记很重要：测试会直接改 CONFIG_PATH 这个全局变量来隔离
# （真实的配置不能被测试碰到）。
# 但「改全局变量」是危险动作 —— 一旦漏改回去，
# 下一次写配置就会写到**用户真实的配置**上，把用户的项目设置冲掉。
#
# 实测踩过：一次测试把 CONFIG_PATH 改到 Application Support，
# 接着调 save_config()，结果用户的真实配置被覆盖成了测试路径
# （服务立刻报 "Read-only file system: '/D'"）。
#
# 所以：测试模式下**禁止写用户真实配置的那个文件**。
# 写别处（测试自己的临时目录）是允许的 —— 测试本来就要验证
# 「目录不存在时自动建」这类行为。
# 注意不是「只许写 MM_CONFIG 那个」—— 那太严，测试会没法测。
IS_TEST_MODE = bool(os.environ.get("MM_CONFIG"))
# 测试模式下**禁止写入**的那个文件 = 用户真实配置的位置。
REAL_CONFIG_PATH = APP_SUPPORT_DIR / "config.json"

# 旧版本的配置文件在代码目录里（stage0/config.json）。
# 现在会自动搬到 CONFIG_PATH —— 见 _migrate_legacy_config()。
LEGACY_CONFIG_PATH = BASE_DIR / "config.json"

# ── 模型目录（阶段55 的 55.4） ───────────────────────────────
#
# 每个模型各自一个**精确目录**，一一对应 worker 读的环境变量。
#
# ⚠️ **为什么不用「一个模型根目录 + 猜子目录」**：
# 两边的布局根本不一样 ——
#   内置盘：models/insightface/buffalo_l
#   外接盘：<你放模型的那个目录>/insightface/buffalo_l
# 而且内置盘**没有 YOLOE**（SigLIP 常常也在外接盘）。
# 各个目录里的文件也各不相同，靠「目录里有某个文件」去猜不可靠。
# 精确路径最省心。
#
# 空串 = 「没设」→ worker 用它自己的默认逻辑
# （环境变量 → 内置盘 models/ → 都没有就报错，并告诉你去哪儿设）。
# 留空是为了**向后兼容**：老配置里没这些字段，行为完全不变。
#
# ⚠️ **按板块分组**（阶段55 补充小修改）——
# 「模型目录」卡片在**设置面板**里，而设置面板是**两个板块共用**的。
# 但模型是**分板块**的：
#   看画面：YOLOE（空镜）/ InsightFace（人脸）/ SigLIP（向量）
#   搜台词：whisper（转写）/ silero-vad（语音切段）
# 在「搜台词」里显示 YOLOE 那三个，纯属干扰（用户原话：
# 「切换到『搜台词』界面，不需要有『看画面』界面的模型目录」）。
#
# (config 里的键, 环境变量名, 显示名, 板块)
MODEL_DIR_FIELDS = [
    # ── 看画面（阶段15/19/21）──
    ("model_yoloe", "MINIMEDIA_YOLOE_DIR", "空镜检测（YOLOE）", "vision"),
    ("model_face", "MINIMEDIA_FACE_DIR", "人脸识别（InsightFace）", "vision"),
    ("model_siglip", "MINIMEDIA_SIGLIP_DIR", "视觉向量（SigLIP）", "vision"),
    # ── 搜台词（阶段11 转写）──
    ("model_asr", "MINIMEDIA_ASR_MODEL", "语音转写（Whisper）", "dialogue"),
    ("model_vad", "MINIMEDIA_VAD_PATH", "语音切段（Silero-VAD）", "dialogue"),
]

# 板块 → 该板块的模型字段。
# 前端按板块取对应的那几个来显示。
MODEL_DIRS_BY_BOARD = {
    "vision": [f for f, _e, _l, b in MODEL_DIR_FIELDS if b == "vision"],
    "dialogue": [f for f, _e, _l, b in MODEL_DIR_FIELDS if b == "dialogue"],
}

# 「哪些环境变量是**我们**设的」——
# 只有这些里的能被我们清掉；用户自己 export 的不动。
# （理由见 apply_model_dirs 的 docstring。）
_SELF_SET_ENV: set[str] = set()

# 「环境变量**原本**是多少」—— 在本模块被 import 的时候记一份。
#
# 为什么需要：用户可能在 .zshrc 里 export 了 MINIMEDIA_SIGLIP_DIR。
# 他后来在界面上改了这个路径（我们覆盖了环境变量），
# 再改回「清除」（我们把环境变量 pop 掉）——
# 这时候**原来的 export 值应该回来**，不然就凭空丢了。
#
# ⚠️ 必须在 import 的时候抓 —— 之后再抓就只剩我们覆盖过的值了。
_ORIGINAL_ENV: dict[str, str] = {
    env_var: os.environ[env_var]
    for _f, env_var, _l, _b in MODEL_DIR_FIELDS
    if env_var in os.environ
}

# 搬走之后旧文件改名成这个（不删 —— 万一搬错了能改回去）。
#
# ⚠️ **阶段57：打包成 .app 之后代码目录是只读的** ——
#    往那儿写备份会失败（OSError），而这一步是包在 `except OSError: pass` 里的
#    → **静默失败** → 「迁移的兜底恢复」（新位置没了就从备份恢复）就废了。
#    冻结后（sys.frozen）把备份放到**应用支持目录**里 —— 那里可写。
IS_FROZEN = bool(getattr(sys, "frozen", False))
LEGACY_BACKUP_PATH = (
    APP_SUPPORT_DIR / "config.json.migrated" if IS_FROZEN
    else BASE_DIR / "config.json.migrated"
)

def _migrated_marker_path() -> Path:
    """「迁移已经发生过」的标记 —— 放在**配置文件旁边**。

    ⚠️ 为什么需要它：光看「旧位置有 .migrated 备份」不足以判断
    「用户的新配置被删了，该恢复」——
    那个备份可能是上一台机器留下的，而这个用户在新位置从没配过任何东西。
    无条件恢复 = 把陈旧配置塞给全新用户。

    有这个标记 = 「这里确实曾经有个配置，现在被删了」→ 该恢复。

    ⚠️ **名字故意不叫 config.json.migrated** ——
    那个名字已经被「旧配置的备份」（LEGACY_BACKUP_PATH，在 stage0/ 里）用了。
    两个文件在不同目录、同名不同义，迟早有人搞混。

    ⚠️ **从 CONFIG_PATH 派生，而不是写死成 APP_SUPPORT_DIR** ——
    标记的语义就是「**这个配置文件**曾经迁移过」，
    所以它必须跟着配置文件走。
    写成独立的全局变量的话，测试改了 CONFIG_PATH 却忘了改标记，
    标记就会写到**真实的** Application Support 里 ——
    这正是当初「测试把用户真实配置冲掉」那类事故的同一个形状。
    """
    return CONFIG_PATH.parent / "migration.marker.json"


def _default_config() -> dict[str, str]:
    """默认配置：一律用绝对路径，避免换个工作目录就找不到库和素材。"""
    data_dir = library.default_data_dir()
    return {
        "root": str((BASE_DIR / "sample").resolve()),
        "data_dir": str(data_dir),
        # ↓ 这两个是**派生值**，不是独立配置项。
        #   一切附带文件都在 data_dir 里，这样「换电脑插上盘就能用」。
        "db": str(library.db_path(data_dir)),
        "cache_dir": str(library.thumbs_dir(data_dir)),
        # legacy 非空表示还是老格式（db 和缩略图分开存放）。
        "legacy": "1",
        # ⚠️ 模型目录（阶段55 的 55.4）—— 默认「没设」。
        # 空串 = 走 worker 自己的默认逻辑（内置盘 models/ → 都没有就报错）。
        # 放在这里是因为 load_config() 有好几条早退路径
        # （文件不存在 / 坏了 / 不是 dict），
        # 只在末尾补的话，早退时这三个键会**缺失** ——
        # cfg.get() 返回 None 而不是 ""，前端拿到 null，显示成「null」。
        "model_siglip": "",
        "model_yoloe": "",
        "model_face": "",
        # ⚠️ 搜台词那两个（阶段55 补充小修改）——
        # whisper 走 MINIMEDIA_ASR_MODEL，silero-vad 走 MINIMEDIA_VAD_PATH
        # （asr_worker.py 里读的，跟前面三个是同一套机制）。
        "model_asr": "",
        "model_vad": "",
    }


def _migrate_legacy_config() -> None:
    """把旧的 stage0/config.json 搬到应用支持目录。

    ⚠️ **为什么现在才搬**：
    配置文件原来放在**代码目录**里。打包成 .app 之后代码目录是只读的
    （而且会被新版本覆盖），用户改配置会直接失败。
    配置是「设置」，该待在 Application Support 里。

    ⚠️ **搬的时候必须把相对路径展开成绝对路径** ——
    相对路径的基准是「配置文件所在目录」（见 resolve_dir / load_config）。
    旧配置里的相对路径是相对 stage0/ 解析的；搬到新位置后基准变了，
    同一个相对路径会指向**另一个地方** —— 用户的库会「凭空消失」。
    所以先按**旧目录**展开，再写进新文件。

    ⚠️ **不删旧文件**：改名成 .migrated 留着。
    万一搬错了（或者用户就是不想用新位置），改回去就行。
    """
    # MM_CONFIG 指定了别的位置 → 测试或用户显式指定，不动它。
    if os.environ.get("MM_CONFIG"):
        return
    # 新位置已经有配置了 → 不覆盖（用户可能已经改过）。
    if CONFIG_PATH.exists():
        return
    if not LEGACY_CONFIG_PATH.is_file():
        # ⚠️ 兜底：新位置没有、旧位置也只有备份 → 从备份恢复。
        #
        # 什么时候会走到这儿：迁移之后，用户（或清理工具）把新位置的文件删了。
        # 不恢复的话，用户会看到「素材库空了」—— 其实库还在磁盘上，
        # 只是不知道它在哪。这是最让人抓狂的一种「数据丢了」。
        #
        # ⚠️⚠️ **必须有「迁移标记」才恢复** ——
        # 光看「旧位置有 .migrated 备份」不够：
        # 那个备份可能是**上一台机器**、**上一个小版本**留下的，
        # 而这个用户在新位置**从来没配过任何东西**。
        # 无条件恢复 = 把一份陈旧配置塞给一个全新用户。
        # （实测踩过：测试里每次读配置都会「恢复」一次，
        #   在测试目录里写出一份不该有的配置。）
        if not _migrated_marker_path().exists():
            return
        if LEGACY_BACKUP_PATH.is_file():
            try:
                raw = json.loads(LEGACY_BACKUP_PATH.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return
            if not isinstance(raw, dict):
                return
            try:
                CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
                CONFIG_PATH.write_text(
                    json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
                )
            except OSError:
                pass
        return

    try:
        raw = json.loads(LEGACY_CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(raw, dict):
        return

    # ⚠️ 相对路径按**旧目录**展开 —— 那是它当初被解析时的基准。
    old_base = LEGACY_CONFIG_PATH.parent
    for key in ("root", "data_dir", "db", "cache_dir"):
        value = raw.get(key)
        if isinstance(value, str) and value and not Path(value).expanduser().is_absolute():
            raw[key] = str(library.load_path(value, old_base))

    try:
        CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        CONFIG_PATH.write_text(
            json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    except OSError:
        return

    # 旧文件改名留着（不删）。
    try:
        LEGACY_CONFIG_PATH.replace(LEGACY_BACKUP_PATH)
    except OSError:
        pass

    # ⚠️ 写「迁移已完成」标记 ——
    #    有了它，以后新位置的配置被删了才知道「该从备份恢复」。
    #    没有它，恢复逻辑会把陈旧配置塞给从没配过的新用户（见上面的说明）。
    try:
        marker = _migrated_marker_path()
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(
            json.dumps({"migrated_from": str(LEGACY_CONFIG_PATH)},
                       ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    except OSError:
        pass


def load_config() -> dict[str, str]:
    """读 config.json；文件不存在或坏了就退回默认值。

    返回值里始终有 root / db / cache_dir 三个键 ——
    **db 和 cache_dir 是从 data_dir 派生出来的**（新格式），
    所以 jobs.py、thumbs.py 和所有 API 端点都不用改。

    ⚠️ 这里要把 `~` 展开成绝对路径。
    config.json 是给人手写的，用户很可能写 `~/Library/Caches/mini-media-thumbs`。
    如果不展开，下游拿到的就是字面量的「~/Library/...」路径 ——
    缩略图会写到当前工作目录底下一个叫「~」的文件夹里，
    而 /api/preview 又按同一个字面路径去找，两边「一致」但都指向错的地方，
    表现就是「缩略图接口返回原图」（找不到缓存文件就退回原图了）。

    ⚠️ **这个函数是纯读的** —— 不写任何文件。
    旧配置的迁移在 on_startup 里做（见 _migrate_legacy_config）。
    以前放在这里，导致每次读配置都可能写文件 ——
    测试里尤其糟糕：会把「上一台机器的旧备份」恢复进测试目录。
    """
    cfg = _default_config()
    try:
        saved = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return cfg
    if not isinstance(saved, dict):
        return cfg

    raw_data_dir = saved.get("data_dir")
    if isinstance(raw_data_dir, str) and raw_data_dir:
        # ── 新格式：{root, data_dir} ──
        # db 和 cache_dir 由 data_dir 派生，不从文件里读 ——
        # 读了也没用，写进去反而会出现「两处不一致」。
        data_dir = library.load_path(raw_data_dir, CONFIG_PATH.parent)
        cfg["data_dir"] = str(data_dir)
        cfg["db"] = str(library.db_path(data_dir))
        cfg["cache_dir"] = str(library.thumbs_dir(data_dir))
        cfg["legacy"] = ""
        # ⚠️ root 一定要在这里读出来。
        #    漏了的话，保存配置后素材目录会被重置成默认值 ——
        #    而且症状很隐蔽：扫描照跑，只是扫的不是你以为的那个目录。
        raw_root = saved.get("root")
        if isinstance(raw_root, str) and raw_root:
            cfg["root"] = str(library.load_path(raw_root, CONFIG_PATH.parent))
    else:
        # ── 老格式：{root, db, cache_dir} ──
        # 原样保留，db 和缩略图继续分开存放。
        # 等用户在 UI 里选了新数据目录，再由 migrate_to_data_dir 统一搬迁。
        for key in ("root", "db", "cache_dir"):
            value = saved.get(key)
            if isinstance(value, str) and value:
                # ⚠️ 老格式的语义是「**原样保留**」——
                #    绝对路径不能走 load_path（它会 resolve）：
                #    macOS 上 /var 是 /private/var 的符号链接，
                #    resolve 一下就变成 /private/var/... ——
                #    同一个目录，但**字符串不一样**，老配置会被改写
                #    （实测踩过，test_data_dir 会红）。
                #
                #    但**相对路径**以前只 expanduser，会被当成
                #    相对当前工作目录，而不是相对配置文件 ——
                #    这里补上「按配置目录展开」。
                p = Path(value).expanduser()
                if p.is_absolute():
                    cfg[key] = str(p)
                else:
                    cfg[key] = str(library.load_path(value, CONFIG_PATH.parent))
        # ⚠️⚠️ legacy 模式下 data_dir 必须是**空串**，不能是默认目录！
        #
        # 为什么：默认目录 ~/Library/Application Support/mini-media 是
        # **全机器共享的一个路径**。如果 legacy 模式把它当成「当前数据目录」，
        # 那么任何走 legacy 路径的代码（尤其是自动迁移）都会把文件搬进
        # 这个共享目录 —— 包括用临时配置的测试，那就会污染用户的真实数据。
        #
        # 空串 = 「还没设置数据目录」。要迁移必须用户显式要求
        # （UI 上的「统一到数据目录」按钮传 migrate_legacy=true）。
        cfg["data_dir"] = ""

    # ── 模型目录（阶段55 的 55.4） ──
    # ⚠️ 跟格式**无关** —— 新老格式都能配模型路径。
    # 空串 = 「没设」→ worker 用它自己的默认逻辑（向后兼容）。
    for field, _env, _label, _board in MODEL_DIR_FIELDS:
        value = saved.get(field)
        if isinstance(value, str) and value:
            cfg[field] = str(library.load_path(value, CONFIG_PATH.parent))
        else:
            cfg[field] = ""
    return cfg


def apply_model_dirs(cfg: dict[str, str] | None = None) -> dict[str, str]:
    """把配置里的模型目录写进环境变量，worker 就能找到模型。

    ⚠️ **为什么用环境变量、而不是给 worker 传参数**：
    三个 worker（embed_worker / detect_worker / face_worker）本来就是读
    `MINIMEDIA_SIGLIP_DIR` / `MINIMEDIA_YOLOE_DIR` / `MINIMEDIA_FACE_DIR` 的，
    而且起 worker 时**没有传 `env=`** —— 子进程直接继承父进程的环境。
    所以主进程设好就行，**worker 一个字都不用改**。

    ⚠️ **必须在起 worker 之前调**（见 on_startup）。
    已经跑着的常驻 worker（SigLIP 那个，4.2 GiB 常驻）不会自动感知变化 ——
    改完模型目录要重启服务才生效。界面上会说明这一点。

    ⚠️ **空值不设环境变量** —— 让 worker 走它自己的默认逻辑
    （内置盘 models/ → 硬编码的外接盘路径）。这样老用户没配也能用。

    ⚠️⚠️ **空值时只清「我们自己设过的」环境变量**（见 _SELF_SET_ENV）。
    环境变量本来就是用户自己 export 的老机制 —— 有人会在 .zshrc 里
    `export MINIMEDIA_SIGLIP_DIR=...`。要是这里无脑 pop，
    就会把用户自己 export 的那个**悄悄删掉**，
    逼他改用配置文件 —— 那是**倒退**，不是改进。
    所以只清「上一次 apply_model_dirs 设的」，
    用户自己 export 的原样留着（worker 照样能用）。

    返回实际生效的三个值（给接口回显用）。
    """
    if cfg is None:
        cfg = load_config()
    applied: dict[str, str] = {}
    for field, env_var, _label, _board in MODEL_DIR_FIELDS:
        value = (cfg.get(field) or "").strip()
        if value:
            os.environ[env_var] = value
            _SELF_SET_ENV.add(env_var)
            applied[field] = value
        elif env_var in _SELF_SET_ENV:
            # 没配了 → 把**我们自己设的**那个撤掉，
            # 别让旧路径留在那儿（worker 会拿着它继续跑，
            # 用户以为已经改了）。
            #
            # ⚠️ 只撤自己设过的 —— 用户自己 export 的不动（见 docstring）。
            #
            # ⚠️ 但如果用户**本来就** export 过一个值（_ORIGINAL_ENV 里），
            #    撤掉我们设的之后要把**原来的那个还回去** ——
            #    不然用户 export 的路径就凭空丢了。
            original = _ORIGINAL_ENV.get(env_var)
            if original:
                os.environ[env_var] = original
            else:
                os.environ.pop(env_var, None)
            _SELF_SET_ENV.discard(env_var)
    return applied


def _write_config(cfg: dict[str, str]) -> None:
    """把配置写进 CONFIG_PATH。

    ⚠️ 先建目录 —— 应用支持目录可能还不存在
    （第一次启动、或者用户删了 Application Support 里的东西）。
    不建的话 write_text 直接抛 FileNotFoundError，
    前端看到的是「切换目录失败」，但真实原因是「目录没建」。

    ⚠️ **写之前先备份上一份** ——
    配置只有一份、覆盖式写入，一旦写错（比如指向一个不存在或只读的目录），
    用户正在用的项目设置就没了 —— 而且没有任何提示。
    留一份 `.bak` 就能手动改回来。
    （实测踩过：一次测试把真实配置覆盖成了测试路径。）

    ⚠️ **测试模式下不许写真实配置** ——
    详见 IS_TEST_MODE 的说明。测试改 CONFIG_PATH 全局变量来隔离，
    漏改回去就会写到用户真实配置上 —— 这里直接拒绝，当场暴露。
    """
    if IS_TEST_MODE:
        try:
            same = CONFIG_PATH.resolve() == REAL_CONFIG_PATH.resolve()
        except OSError:
            same = False
        if same:
            raise RuntimeError(
                f"测试模式下不允许写用户的真实配置：{CONFIG_PATH}"
            )
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    # 有旧配置才备份 —— 第一次写没有「上一份」。
    if CONFIG_PATH.is_file():
        try:
            backup = CONFIG_PATH.with_suffix(".json.bak")
            CONFIG_PATH.replace(backup)
        except OSError:
            pass
    CONFIG_PATH.write_text(
        json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def save_config(root: str, data_dir: str,
                model_dirs: Optional[dict[str, str]] = None) -> dict[str, str]:
    """写 config.json（新格式）。

    只存 root 和 data_dir。db / cache_dir 是派生值，存进去只会带来
    「两处不一致」的机会。

    ⚠️ **模型路径要一起存**（阶段55 的 55.4）——
    这个函数是「改 root / 换数据目录」的落盘入口，
    如果只写 root 和 data_dir，配置里的三个模型路径就被**静默抹掉**了：
    用户在设置里配好的模型目录，换个素材目录就没了。

    `model_dirs` 不传 = 保留现有配置里的值（改 root / 换数据目录时用这个）；
    传了 = 用给的值覆盖（设置模型目录时用这个）。
    """
    cfg = {"root": root, "data_dir": data_dir}
    old = load_config()
    for field, _env, _label, _board in MODEL_DIR_FIELDS:
        if model_dirs is not None:
            value = (model_dirs.get(field) or "").strip()
        else:
            value = (old.get(field) or "").strip()
        if value:
            cfg[field] = value
    _write_config(cfg)
    return cfg


def save_config_legacy(root: str, db: str, cache_dir: str,
                       model_dirs: Optional[dict[str, str]] = None) -> dict[str, str]:
    """写 config.json（老格式）。

    ⚠️ 老格式必须原样保留 db 和 cache_dir 这两个键。
    如果写成 {"root": ..., "data_dir": ""}，下次 load_config() 会因为
    data_dir 是空串而走老格式分支 —— 但老格式分支要从文件里读 db/cache_dir，
    而文件里已经没有这两个键了 → 静默回退到默认数据库，
    用户的库「凭空消失」，而且没有任何报错。
    """
    cfg = {"root": root, "db": db, "cache_dir": cache_dir}
    # 模型路径一样要保留（阶段55 的 55.4）—— 理由同 save_config()。
    old = load_config()
    for field, _env, _label, _board in MODEL_DIR_FIELDS:
        if model_dirs is not None:
            value = (model_dirs.get(field) or "").strip()
        else:
            value = (old.get(field) or "").strip()
        if value:
            cfg[field] = value
    _write_config(cfg)
    return cfg


def resolve_dir(raw: str) -> Path:
    """把用户给的目录展开成绝对路径（~ 也要展开）。

    ⚠️ 相对路径按 **config.json 所在目录** 解析，不是按当前工作目录。

    为什么要改：原来的 `Path(raw).expanduser().resolve()` 对相对路径
    是拿 CWD 当基准的。而这个服务可能被从任何地方启动
    （`cd 仓库根 && ./run_api.sh` vs `cd / && python 仓库根/api.py`），
    同一个配置在两种启动方式下会指向**不同的目录**。
    配置文件的语义应该是「相对配置文件自己」，
    这样把 config.json 拷到哪，相对路径就在哪解析。
    """
    p = Path(raw).expanduser()
    if not p.is_absolute():
        p = CONFIG_PATH.parent / p
    return p.resolve()


# ---------- 请求 / 响应模型（这就是前端的数据契约） ----------

class ConfigRequest(BaseModel):
    root: Optional[str] = Field(default=None, description="要扫描的文件夹路径")
    db: Optional[str] = Field(default=None, description="数据库文件路径")
    cache_dir: Optional[str] = Field(default=None, description="缩略图缓存目录")
    # 阶段7：数据目录。db 和 cache_dir 由它派生，不再单独设置。
    data_dir: Optional[str] = Field(default=None,
                                    description="数据目录（索引库 + 缩略图）")
    # 换数据目录时，缩略图要不要一起搬过去？
    # true = 搬（保留现有缩略图）；false = 留在原处，在新目录重新生成。
    move_thumbs: bool = Field(default=True, description="迁移时是否搬运缩略图")
    # 老格式 → 新格式的迁移，必须用户显式要求。
    # ⚠️ 不能自动迁移：自动迁移会把数据搬进「默认数据目录」，
    #    而那是全机器共享的路径 —— 测试用临时配置时就会污染用户真实数据。
    migrate_legacy: bool = Field(default=False,
                                  description="是否把老格式的数据库和缩略图统一搬迁")


class ConfigResponse(BaseModel):
    root: str
    db: str
    cache_dir: str
    total_assets: int
    reset: bool = False
    # 阶段7
    data_dir: str = ""
    legacy: bool = False
    # 换数据目录时的迁移报告
    migrated: Optional[dict[str, Any]] = None
    # 阶段26：数据目录「被放到了哪儿」的说明。
    # 比如用户选了素材目录本身 → 程序改用 <素材目录>/.素材库，
    # 这句话要原样告诉用户（不然他会以为选错了）。
    data_dir_note: str = ""
    # 阶段55 的 55.4：三个模型目录。空串 = 没设（走默认逻辑）。
    model_siglip: str = ""
    model_yoloe: str = ""
    model_face: str = ""
    # ⚠️ 搜台词那两个（阶段55 补充小修改）
    model_asr: str = ""
    model_vad: str = ""


class ScanRequest(BaseModel):
    root: Optional[str] = Field(default=None, description="要扫描的文件夹路径")
    db: Optional[str] = Field(default=None, description="数据库文件路径")
    idem_key: Optional[str] = Field(default=None,
                                    description="幂等键：同一个键重复提交返回同一个任务")
    wait: bool = Field(default=False,
                       description="true=同步跑完再返回（调试用，默认异步）")
    # 阶段4c：强制重扫。无视 mtime/size，每个文件都重算哈希。
    # 只在「文件内容可能变了、但 mtime/size 骗了我」的时候用。
    # 平时用增量扫描就够了（阶段4b）。
    force: bool = Field(default=False,
                        description="强制重算所有文件的哈希（无视 mtime/size）")
    # 阶段9：继续上次暂停的任务。
    # true 且当前素材目录有暂停的任务 → 恢复那个任务（不新建）。
    # 没有暂停任务 → 跟平时一样新建一个。
    resume: bool = Field(default=False,
                         description="继续上次暂停的任务（没有就新建）")
    # 阶段10：要不要抽帧集（按视频长度抽 N 帧，给模型看）。
    frames: bool = Field(default=True,
                         description="抽帧集（阶段10）。false = 只要缩略图")


class RebuildRequest(BaseModel):
    """阶段4c：只重建索引，不扫文件夹。"""
    root: Optional[str] = Field(default=None,
                                description="素材根目录。retag=true 时必须给"
                                            "（顶层文件的目录标签是 root 的名字）")
    db: Optional[str] = Field(default=None, description="数据库文件路径")
    retag: bool = Field(default=False,
                        description="连标签一起重算（标签也是从路径推导的，不用读文件）")
    idem_key: Optional[str] = Field(default=None, description="幂等键")
    wait: bool = Field(default=False, description="true=同步跑完再返回（默认异步）")


class RebuildResponse(BaseModel):
    db: str
    assets: int = 0        # 库里的素材总数
    indexed: int = 0       # 重建出来的索引行数
    tags: int = 0          # 标签关联数
    shots: int = 0         # 阶段5.4：重算过拍摄日期的行数
    retagged: bool = False
    elapsed_ms: float = 0.0
    job_id: Optional[int] = None
    status: str = "DONE"
    reused: bool = False


class HealthResponse(BaseModel):
    """索引跟素材表对不对得上。"""
    assets: int
    indexed: int
    missing: int = 0       # 素材在、索引没有
    orphan: int = 0        # 索引有、素材没了
    healthy: bool = True
    missing_samples: list[str] = Field(default_factory=list)


class ScanResponse(BaseModel):
    root: str
    added: int = 0
    updated: int = 0
    skipped: int = 0
    removed: int = 0
    total_assets: int = 0
    # 阶段4b：实际算了 sha256 的文件数。
    # skipped 里的文件靠 mtime+size 就跳过了，没读内容 —— 增量扫描的收益看这个数。
    hashed: int = 0
    # 阶段23：内容变了的素材数（旧的转写 / 向量 / 人脸 / 检测被清掉了）。
    invalidated: int = 0
    # 阶段3a：缩略图统计。generated 是这次新生成的，reused 是命中缓存的。
    thumbs_generated: int = 0
    thumbs_reused: int = 0
    thumbs_failed: int = 0
    # 阶段3b：异步模式下的任务信息
    job_id: Optional[int] = None
    status: str = "DONE"
    reused: bool = False  # 命中幂等键，返回的是已有任务
    # 阶段4c：这次是不是强制重扫（无视 mtime/size）
    force: bool = False
    # 阶段9：这次是不是恢复了上次暂停的任务（而不是新建）
    resumed: bool = False


class JobProgress(BaseModel):
    """任务进度。前端每秒轮询 /api/jobs/{id} 拿这个。"""
    job_id: int
    kind: str
    status: str           # PENDING / RUNNING / DONE / FAILED / PAUSED / CANCELED
    phase: str            # scan / thumb
    done: int
    total: int
    progress: float       # 整体进度 0.0 ~ 1.0（两个阶段各占一半，前端直接画进度条）
    root: str
    added: int = 0
    updated: int = 0
    skipped: int = 0
    removed: int = 0
    # 阶段4b：实际算了 sha256 的文件数（skipped 的大部分文件根本没读内容）
    hashed: int = 0
    # 阶段23：内容变了的素材数
    invalidated: int = 0
    thumbs_generated: int = 0
    thumbs_reused: int = 0
    thumbs_failed: int = 0
    # 阶段10：帧集（按视频长度抽 N 帧，给模型看）
    frames_generated: int = 0
    frames_reused: int = 0
    frames_failed: int = 0
    # 阶段11：语音转写。
    # ⚠️ 三个口径要分开：真的有人说话 / 转写了但没人说话 / 压根没音轨。
    #    混在一起前端会显示错的数字。
    asr_total: int = 0
    asr_done: int = 0
    asr_transcribed: int = 0
    asr_no_speech: int = 0
    asr_skipped: int = 0
    asr_failed: int = 0
    # 转写覆盖了多少秒素材、花了多少秒（前端据此显示「预计还要多久」）
    asr_media_seconds: float = 0.0
    asr_transcribe_seconds: float = 0.0
    # 阶段13 补：当前正在转哪个文件。
    # 用户点「暂停」要等当前文件转完 —— 显示出来才知道还要等多久。
    asr_current: str = ""
    # 阶段4c：这次是不是强制重扫 / 重建索引时是否重算了标签
    force: bool = False
    retag: bool = False
    error: Optional[str] = None
    error_count: int = 0  # 失败文件数
    # 阶段计数器：换阶段时前端要显示「第几阶段 / 共几个」
    scan_total: int = 0
    scan_done: int = 0
    thumb_total: int = 0
    thumb_done: int = 0
    frame_total: int = 0
    frame_done: int = 0
    # 阶段15：视觉检测（空镜识别）。
    # ⚠️ **必须在这里声明** —— pydantic 会把没声明的字段**丢掉**，
    #    前端读到的就永远是 undefined → 显示 0
    #    （实测踩过：进度文字里「空镜 0，有人 0」，怎么都不变）。
    vision_total: int = 0
    vision_done: int = 0
    vision_analyzed: int = 0
    vision_empty: int = 0
    vision_people: int = 0
    vision_failed: int = 0
    # 阶段19：视觉向量（SigLIP）。跟上面那几组一样，
    # ⚠️ **必须在这里声明** —— pydantic 会把没声明的字段丢掉。
    vector_total: int = 0
    vector_done: int = 0
    vector_encoded: int = 0
    vector_failed: int = 0
    # 阶段19 补：现在在干什么（比如「正在加载 SigLIP 模型…」）。
    # 第一次编码要等 26 秒，不说人话用户会以为按钮坏了。
    vector_current: str = ""
    # 阶段21：人脸识别。跟上面那几组一样，
    # ⚠️ **必须在这里声明** —— pydantic 会把没声明的字段丢掉。
    face_total: int = 0
    face_done: int = 0
    face_faces: int = 0
    face_failed: int = 0
    created_at: Optional[str] = None
    started_at: Optional[str] = None
    finished_at: Optional[str] = None
    elapsed_seconds: Optional[float] = None


class JobListResponse(BaseModel):
    count: int
    jobs: list[JobProgress]


class JobErrorItem(BaseModel):
    # ⚠️ 阶段45：带上 error_id —— 前端每行右边有个「×」，
    #    点它要能**删掉这一条记录**（不只是把那一行藏起来）。
    error_id: int = 0
    path: str
    stage: str
    reason: str
    created_at: Optional[str] = None


class JobErrorsResponse(BaseModel):
    job_id: int
    count: int
    # 阶段52：失败文件的**总数**（不受 limit 限制）。
    #
    # ⚠️ count 是「这次返回了几条」—— 前端 limit=50 的时候它最多是 50，
    #    界面上就显示「50 个文件处理失败」，而实际是 248 个。
    #    数字对不上，用户会以为只有 50 个坏了。
    total: int = 0
    errors: list[JobErrorItem]


class SearchHit(BaseModel):
    path: str
    sha256: str
    size_bytes: int
    score: float
    has_thumb: bool = False  # 阶段3a：前端据此决定用缩略图还是原图
    # 阶段5.3：前端卡片上要显示日期，得把 mtime 一起返回
    mtime: float = 0.0
    # 阶段5.4：拍摄日期 'YYYY-MM-DD'。认不出就是 None（JSON 里是 null）。
    shot_date: Optional[str] = None
    # 阶段5.1：是不是视频。前端据此决定卡片上显示「▶ 视频」而不是当图片处理。
    is_video: bool = False
    # 阶段20：打了「审核敏感」人工标签。前端据此显示徽标。
    # ⚠️ **只是徽标，不排掉** —— 真实戏份必须找得到（这是影视公司的检索工具）。
    sensitive: bool = False


class SearchResponse(BaseModel):
    query: str
    count: int
    hits: list[SearchHit]
    # 阶段5.3：命中总数（不受分页影响）—— 前端显示「共 N 条」
    total: int = 0
    # 阶段5.3：实际生效的筛选条件，回显给前端（它要显示筛选标签）
    filters: dict[str, Any] = Field(default_factory=dict)
    # 阶段5.3：当前排序方式
    sort: str = "relevance"


# ---------- 阶段11：搜「视频里说的某句话」 ----------

class ContentHit(BaseModel):
    """一句命中的话。"""
    asset_id: int
    path: str
    sha256: str = ""
    size_bytes: int = 0
    mtime: float = 0.0
    shot_date: Optional[str] = None
    # 这句话在视频里的位置（毫秒）。前端拿它显示「第几分几秒」。
    start_ms: int = 0
    end_ms: int = 0
    # 这句话的内容
    text: str = ""
    # 命中的是**哪个词**（词级时间戳）。比 start_ms 更准 ——
    # start_ms 是整句开头，hit_word 是具体命中词的位置。
    hit_word: Optional[str] = None
    hit_word_start_ms: Optional[int] = None
    # 这个素材一共说了几次（按素材聚合时用）
    hit_count: int = 1
    # 阶段12：前后文（同一视频里挨着的那两句）。
    # 前端拼成「……上一句 【这一句】 下一句……」，用户能看出上下文。
    prev_text: str = ""
    next_text: str = ""
    # 阶段24：前后各 3 句完整的话（时间正序）。
    # 前端拼成「……前三句 【这一句】 后三句……」，完整显示不截断。
    prev_texts: list[str] = []
    next_texts: list[str] = []
    # 阶段12：**最靠近这句话**的那一帧在帧集里的序号。
    # 复用扫描时已经抽好的帧（阶段10），不额外抽帧。
    # None = 这个素材还没有帧集（前端显示占位图）。
    frame_idx: Optional[int] = None
    # 阶段53：点缩略图 → 跳到**上一句的开头**（听整句用）。
    #
    # ⚠️ 为什么不是命中词的位置：命中词常在句子的后半截
    #    （「他们就到底这样」|「坐一下」里的「一下」），
    #    跳到那儿只听得见半句话 —— 用户要判断模型转写对不对，
    #    得听见整句。
    prev_start_ms: Optional[int] = None   # 上一句的开头（没有 = None）
    jump_ms: Optional[int] = None         # 实际跳转的位置
    jump_frame_idx: Optional[int] = None  # 跳转位置对应的那一帧（缩略图用）
    # 阶段20：打了「审核敏感」人工标签 → 前端显示徽标，照常返回。
    sensitive: bool = False


class RevealAssetRequest(BaseModel):
    """在访达里定位一个素材（选中它，不是打开它）。"""
    path: str = Field(description="素材在库里的相对路径（assets.path）")
    root: Optional[str] = Field(default=None, description="素材根目录，默认用配置里的")


class ContentSearchResponse(BaseModel):
    query: str
    count: int
    hits: list[ContentHit]
    # 命中的**句子**总数（不受分页影响）
    total: int = 0
    # 命中的**素材**数（一个素材说了三次只算一个）
    asset_count: int = 0


class AsrRequest(BaseModel):
    root: Optional[str] = Field(default=None, description="素材根目录，默认用配置里的")
    db: Optional[str] = Field(default=None, description="数据库文件路径")
    idem_key: Optional[str] = Field(default=None,
                                    description="幂等键：同一个键重复提交返回同一个任务")
    force: bool = Field(default=False,
                        description="全部重跑（无视已有的转写记录）")


class AsrResponse(BaseModel):
    root: str
    job_id: Optional[int] = None
    status: str = "PENDING"
    reused: bool = False
    force: bool = False
    # 一开始就知道有多少个要转写（前端可以先显示「共 N 个」）
    total: int = 0
    # AI 环境在不在。没装的话转写跑不了 —— 前端据此提示用户。
    ai_env_ready: bool = True
    # ⚠️ 阶段44：库里一共几个素材。
    #    total=0 有两种完全不同的意思：
    #      - assets>0 → 全都做完了（「所有视频都转写过了」）；
    #      - assets=0 → **库里一个素材都没有**（索引是空的），
    #        该说的是「先同步素材」，不是「都做完了」。
    assets: int = 0


class AsrEstimateResponse(BaseModel):
    """阶段25：转写前的空间 / 时间预估。

    **只给数，不判断够不够** —— 没有「够 / 不够」字段（用户原话：
    「不需要这个用户回自己判断」）。前端不画红字、不拦「开始转写」。
    """
    total: int = 0
    duration_s: float = 0.0
    duration_known: int = 0
    duration_assumed: int = 0
    avg_duration_s: float = 0.0
    longest_s: float = 0.0
    db_growth_bytes: int = 0
    bytes_per_hour: float = 0.0
    db_source: str = "default"          # 'measured' | 'default'
    transcribed_assets: int = 0
    transcribed_duration_s: float = 0.0
    temp_peak_bytes: int = 0
    free_bytes: Optional[int] = None    # 查不到磁盘剩余空间时是 null
    disk_path: str = ""
    run_seconds: float = 0.0
    seconds_per_media_second: float = 0.0
    speed_source: str = "default"       # 'measured' | 'default'
    speed_jobs: int = 0


# ---------- 阶段5.3：筛选维度 ----------

class FacetItem(BaseModel):
    """一个可选的筛选值（目录 / 扩展名 / 标签）。"""
    name: str
    count: int


class FacetDir(BaseModel):
    path: str
    count: int


class FacetsResponse(BaseModel):
    """库里有哪些可筛的东西。前端靠它填筛选面板。"""
    dirs: list[FacetDir] = Field(default_factory=list)
    exts: list[FacetItem] = Field(default_factory=list)
    tags: list[FacetItem] = Field(default_factory=list)
    size: dict[str, int] = Field(default_factory=dict)
    date: dict[str, Optional[str]] = Field(default_factory=dict)
    # 阶段5.4：拍摄日期的范围 + 有多少素材认不出日期。
    # dated/undated 要回传 —— 用户筛了日期范围后发现少了文件，
    # 得让他知道「有 N 个素材压根没认出日期」，而不是静悄悄地少掉。
    shot: dict[str, Any] = Field(default_factory=dict)
    total_assets: int = 0


# ---------- 阶段5.2：重复文件 ----------

class DuplicateGroup(BaseModel):
    """一组内容相同的素材。"""
    sha256: str
    copies: int              # 这一组有几份
    size_bytes: int          # 单份大小
    wasted_bytes: int        # 冗余占用 = (copies-1) × size
    oldest_mtime: float = 0.0
    paths: list[str] = Field(default_factory=list)
    asset_ids: list[int] = Field(default_factory=list)
    has_thumb: bool = False  # 缩略图是内容寻址的，所以一份就够


class DuplicatesResponse(BaseModel):
    groups: list[DuplicateGroup] = Field(default_factory=list)
    total_groups: int = 0    # 总共有几组重复（不受分页影响）
    total_files: int = 0     # 总共有几个文件涉及重复
    total_wasted: int = 0    # 总共冗余占用多少字节
    sort: str = "wasted"
    filters: dict[str, Any] = Field(default_factory=dict)


class DuplicatesSummaryResponse(BaseModel):
    """重复文件总览（不受筛选影响）—— 页面顶部显示用。"""
    duplicate_groups: int = 0
    duplicate_files: int = 0
    wasted_bytes: int = 0
    total_assets: int = 0


# ---------- 数据库连接管理 ----------

def connect(db_path: str) -> sqlite3.Connection:
    """打开数据库。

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
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    # ⚠️ 必须开外键 —— SQLite 默认是关的，
    # 关着的话 ON DELETE CASCADE 是空话（删素材不清派生数据）。
    # 见 mini_media_db.connect() 里同样的注释。
    con.execute("PRAGMA foreign_keys=ON")
    init_db(con)
    return con


def count_assets(con: sqlite3.Connection) -> int:
    return con.execute("SELECT count(*) FROM assets").fetchone()[0]


def reset_assets(con: sqlite3.Connection, cache_dir: str = "") -> None:
    """清空全部素材记录。

    assets.path 存的是「相对于 root 的路径」，所以换了 root 之后
    旧记录就没法定位到文件了，只能整库清掉重新扫。
    """
    con.execute("DELETE FROM asset_tags")
    con.execute("DELETE FROM assets")
    con.execute("DELETE FROM tags")
    con.execute("DELETE FROM assets_fts")
    con.execute("DELETE FROM thumbs")
    con.commit()
    # 磁盘上的缩略图文件也要一起清，否则换 root 后留下一堆孤儿文件。
    if cache_dir:
        clear_thumbs(con, cache_dir)


@app.on_event("startup")
def on_startup() -> None:
    """启动后台扫描 worker。

    顺带把数据库切到 WAL 模式：异步扫描时写操作会持续几秒，
    WAL 让读操作不被写锁住 —— 搜索在扫描期间照样秒回。
    实测 exFAT 卷上 WAL 可用。
    """
    cfg = load_config()
    # ⚠️ 迁移在**这里**做一次，不在 load_config() 里 ——
    #    load_config() 是「读」函数，不该有写副作用。
    #    （以前在读函数里迁移，导致：每次读配置都可能写文件，
    #      测试里更是把「上一台机器的旧备份」恢复进了测试目录。）
    _migrate_legacy_config()
    cfg = load_config()      # 迁移完再读一次，拿的是搬过去的那份
    # ⚠️ 模型目录要在**起 worker 之前**设进环境变量（阶段55 的 55.4）。
    #    worker 是子进程，直接继承父进程的环境 —— 设了它就能找到模型。
    #    顺序不能反：先起 worker 再设环境变量，那个 worker 就拿不到了。
    apply_model_dirs(cfg)
    _prepare_db(cfg["db"])
    jobq.worker.start()


def _prepare_db(db_path: str) -> None:
    """给一个项目的库做准备：切 WAL + **把任务表建好**。

    ⚠️ 实测踩过（2026-12-07）：以前任务表只在服务启动时建，
    而且只给当时打开的那个项目建。服务启动之后才「新建 / 打开」的项目，
    库里没有 jobs 表 —— 点「同步素材」直接 500（`no such table: jobs`）。
    所以**切换项目的时候就要建**，不能只在启动时建。

    失败不往外抛：
    - WAL 不是必须的，失败退回默认模式；
    - 建表失败（比如盘只读）也不能让「打开项目」整个失败 ——
      只读的项目照样能搜、能看。真正跑任务时 create_job 还会再建一次，
      那时真建不出来会带着原因报错（见 _unhandled_exception_handler）。

    ⚠️ 这个库可能还不存在（新建项目，数据目录里只有一个 library.json）——
      sqlite3.connect 会自动建一个空文件，没问题。

    ⚠️ 父目录要先建好：目录不存在时 sqlite3.connect 直接报
      "unable to open database file"，WAL 那一步就被 except 吞掉了 ——
      等后面 ensure_jobs_schema 建目录建库时，库已经是默认的 rollback 模式
      （实测：新建项目之后 journal_mode 还是 delete）。
    """
    try:
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass  # 建不出来就让下面两步自己失败 / 跳过
    try:
        con = sqlite3.connect(db_path)
        con.execute("PRAGMA journal_mode=WAL")
        con.commit()
        con.close()
    except Exception:
        pass  # WAL 不是必须的，失败就退回默认模式
    try:
        jobq.ensure_jobs_schema(db_path)
    except Exception:
        pass


@app.exception_handler(Exception)
async def _unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """没接住的异常 → 500，但**带上真实原因**。

    ⚠️ 为什么：FastAPI 默认的 500 响应体是纯文本 `Internal Server Error`，
    前端 `response.json()` 解析失败，只能显示「同步失败：HTTP 500」——
    用户完全不知道出了什么事（实测：新建项目后点「同步素材」，
    真原因是 `no such table: jobs`，用户只看到 HTTP 500）。

    这里把异常类型和消息放进 JSON 的 detail 字段，前端就能显示出来。
    只监听 127.0.0.1 的本地服务，把内部报错给用户看是应该的；
    traceback 照常打到终端，排查不受影响。
    """
    return JSONResponse(
        status_code=500,
        content={"detail": f"{type(exc).__name__}: {exc}"},
    )


@app.on_event("shutdown")
def on_shutdown() -> None:
    jobq.worker.stop()
    # ⚠️ 常驻的 SigLIP worker（4.2 GiB 内存）得关掉 ——
    #    不关的话进程退出了内存也还在（macOS 会回收，但别指望）。
    try:
        vpvec.close_shared_worker()
    except Exception:
        pass


# ---------- 基础 ----------

@app.get("/api/health")
def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "worker_alive": jobq.worker.alive,
        "running_job": jobq.worker.current_job,
        # 阶段5.1：ffmpeg 在不在。没装的话视频不会有预览帧，
        # 前端据此提示用户「装个 ffmpeg 就有预览了」。
        "ffmpeg": videoframe.ffmpeg_available(),
    }


@app.get("/api/version")
def api_version() -> dict[str, Any]:
    """**版本号** —— 设置面板里显示它。

    ⚠️ 为什么要有这个接口：
    用户报 bug 的时候第一句永远是「我这是哪个版本」。
    界面上写着一个版本号，比在邮件里来回问一遍快得多。

    ⚠️ 版本号**只有一个来源**（`version.py`）——
    打包时写进 .app 的 `Info.plist`、界面上显示的、从这儿返回的，
    全是同一个值。改版本只改 `version.py` 一个地方。
    """
    import version as ver
    return {"name": ver.APP_NAME, "version": ver.VERSION,
            "build": ver.build_date()}


# ---------- 配置（阶段2 前端启动时读一次 root） ----------

@app.get("/api/config", response_model=ConfigResponse)
def api_get_config() -> ConfigResponse:
    cfg = load_config()
    con = connect(cfg["db"])
    try:
        total = count_assets(con)
    finally:
        con.close()
    return ConfigResponse(root=cfg["root"], db=cfg["db"], cache_dir=cfg["cache_dir"],
                          total_assets=total, data_dir=cfg["data_dir"],
                          legacy=bool(cfg.get("legacy")),
                          # 阶段55 的 55.4：模型目录回显。
                          model_siglip=cfg.get("model_siglip", ""),
                          model_yoloe=cfg.get("model_yoloe", ""),
                          model_face=cfg.get("model_face", ""),
                          model_asr=cfg.get("model_asr", ""),
                          model_vad=cfg.get("model_vad", ""))


@app.post("/api/config", response_model=ConfigResponse)
def api_set_config(req: ConfigRequest) -> ConfigResponse:
    """切换要扫描的文件夹，或切换数据目录。

    root 变了 → 旧记录的相对路径全部失效 → 清空后需要重新 scan。
    data_dir 变了 → 数据库和缩略图**搬过去**（不是「换一个空地方」）。

    ⚠️ 老行为有个隐患：以前改 db 路径只会「换一个空库」，
    旧库文件变成孤儿，用户只看到「0 个素材」，没有任何解释。
    现在 data_dir 变了会真的把数据搬过去。
    """
    old = load_config()
    # root 统一成规范形式（resolve）。
    # macOS 上 /var 是 /private/var 的符号链接，两种写法指向同一个目录，
    # 但存进配置文件会让「同卷相对路径」算出一串 ../../var/... —— 统一掉。
    root = str(resolve_dir(req.root or old["root"]))

    legacy = bool(old.get("legacy"))
    migrated: Optional[dict[str, Any]] = None

    # ── 目标数据目录 ──
    # 老格式下 old["data_dir"] 是空串（「还没设置数据目录」），
    # 这时候目标就是默认目录 —— 但**只有用户明确要求迁移时**才会真的搬。
    #
    # ⚠️ 阶段26：用户选的位置先过一遍 library.resolve_data_dir_target()：
    #    选「素材目录本身」→ 改用 <素材目录>/.素材库（项目模式）；
    #    选「素材目录里面的文件夹」→ 里面有素材就拒绝；
    #    选外面的 → 直接用。
    #    以前这里直接报错「不能和素材目录是同一个文件夹」——
    #    结果用户点完「恢复默认」就再也迁不回来了（实测 2026-12-07）。
    note = ""
    if req.data_dir:
        try:
            new_data_dir, note = library.resolve_data_dir_target(
                str(resolve_dir(req.data_dir)), root)
        except library.DataDirError as exc:
            # 阶段26：选到「素材目录里面装着素材的文件夹」→ 400 + 说清原因。
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        new_data_dir = str(new_data_dir)
    elif legacy:
        new_data_dir = str(library.default_data_dir())
    else:
        new_data_dir = old["data_dir"]

    want_migration = bool(req.data_dir) or bool(req.migrate_legacy)
    data_dir_changed = new_data_dir != old["data_dir"]

    if want_migration and data_dir_changed:
        # 边界防御：数据目录不能和素材目录重叠。
        # ⚠️ allow_inside=True —— 数据目录**可以**在素材目录里面
        #    （项目模式就是这样），扫描会跳过它。
        try:
            library.check_data_dir(new_data_dir, root, allow_inside=True)
            library.check_writable(new_data_dir)
        except library.DataDirError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        # 把 db 和缩略图搬过去。
        # ⚠️ 迁移必须在改配置**之前**做 —— 万一搬失败，
        #    配置还指着旧地方，用户的数据一点没少。
        try:
            migrated = library.migrate_to_data_dir(
                old["db"], old["cache_dir"], new_data_dir,
                move_thumbs=req.move_thumbs,
                # ⚠️ 阶段26：把旧数据目录里**其余**的东西也搬过去
                #    （帧集 frames/、tmp/、library.json）。
                #    不搬的话换完数据目录，「看画面」的帧集就全丢了
                #    （帧集 zip 的路径是相对数据目录存的）。
                old_data_dir=old.get("data_dir") or "",
            )
            legacy = False
        except library.DataDirError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        except OSError as exc:
            raise HTTPException(
                status_code=500,
                detail=f"迁移失败：{exc}",
            ) from exc
    elif want_migration and not data_dir_changed and legacy:
        # 已经在目标位置了（比如老格式的 db 恰好就在那儿）——
        # 只需要把配置格式转过去。
        legacy = False

    # root 变了 → 素材记录要清空重扫。
    # ⚠️ 注意：**换了数据目录不需要清**。数据是搬过去的，不是丢的。
    #
    # ⚠️⚠️ 比较时**两边都要 resolve**。
    # old["root"] 是配置文件里的原样（可能是 /var/...），
    # 而 root 是 resolve 过的（/private/var/...）——
    # 同一个目录，两种写法，直接比字符串会误判成「变了」，
    # 于是白白清空素材记录，还把缩略图文件全删了。
    old_root = str(resolve_dir(old["root"]))
    reset = root != old_root
    if reset:
        # 清的是**当前**数据库，不是「新的那个」——
        # 老格式下数据库还在老位置，用 old["db"]。
        con = connect(old["db"] if legacy else library.db_path(new_data_dir))
        try:
            reset_assets(con, old["cache_dir"])
        finally:
            con.close()

    # ── 写配置 ──
    # ⚠️ 格式必须跟着当前状态走：
    #    老格式就写老格式（{root, db, cache_dir}），
    #    写成 {root, data_dir: ""} 的话，下次读的时候 db/cache_dir 就丢了，
    #    会悄悄回退到默认数据库 —— 用户的库「凭空消失」。
    if legacy:
        save_config_legacy(root, old["db"], old["cache_dir"])
    else:
        save_config(root, new_data_dir)
        # 数据目录里写一份 library.json —— 配置跟着盘走，换电脑才认得出。
        #
        # ⚠️ 用 sync_library 而不是 write_library（2026-12-07 修）：
        #    write_library 是「重建整个文件」，name 传空就落成兜底名。
        #    而项目模式下数据目录恒叫「.素材库」——
        #    于是**换一次数据目录，项目名就没了**：
        #    用户新建项目时起的名字是「6.1」，
        #    点一次「恢复默认」再点「选择…」回来，
        #    「打开项目 → 扫盘找项目」里就显示成「.素材库」了。
        #    sync_library 保留原来的 name 和 created，只更新 root。
        try:
            library.sync_library(new_data_dir, root)
        except OSError:
            # 写不了不致命（数据目录可能只读），主流程继续。
            pass

    cfg = load_config()
    return _config_response(root, new_data_dir, cfg, reset=reset,
                            migrated=migrated, note=note)


def _config_response(root: str, data_dir: str, cfg: dict[str, str],
                     reset: bool,
                     migrated: Optional[dict[str, Any]] = None,
                     note: str = "") -> ConfigResponse:
    """组装 /api/config 的响应。"""
    con = connect(cfg["db"])
    try:
        total = count_assets(con)
    finally:
        con.close()
    return ConfigResponse(root=root, db=cfg["db"], cache_dir=cfg["cache_dir"],
                          total_assets=total, reset=reset,
                          data_dir=data_dir, legacy=bool(cfg.get("legacy")),
                          migrated=migrated, data_dir_note=note,
                          # 阶段55 的 55.4：模型目录回显。
                          model_siglip=cfg.get("model_siglip", ""),
                          model_yoloe=cfg.get("model_yoloe", ""),
                          model_face=cfg.get("model_face", ""),
                          model_asr=cfg.get("model_asr", ""),
                          model_vad=cfg.get("model_vad", ""))


# ---------- 阶段55 的 55.4：模型目录 ----------

class ModelDirsRequest(BaseModel):
    """设置模型目录。

    ⚠️ 每个字段都**可选** —— 不传 = 不改那个。
    传空串 = 「清掉这个设置」（回到默认逻辑）。
    """
    model_siglip: Optional[str] = Field(default=None, description="SigLIP 模型目录")
    model_yoloe: Optional[str] = Field(default=None, description="YOLOE 模型目录")
    model_face: Optional[str] = Field(default=None, description="InsightFace 模型目录")
    # ⚠️ 搜台词那两个（阶段55 补充小修改）——
    # 这两个走 asr_worker.py 读的 MINIMEDIA_ASR_MODEL / MINIMEDIA_VAD_PATH。
    model_asr: Optional[str] = Field(default=None, description="Whisper 转写模型目录")
    model_vad: Optional[str] = Field(default=None, description="Silero-VAD 目录")


class ModelDirInfo(BaseModel):
    """一个模型目录的状态。"""
    field: str = Field(description="配置里的字段名")
    label: str = Field(description="显示名")
    # ⚠️ 这个模型属于**哪个板块**（vision / dialogue）——
    #    前端按当前板块只显示对应的那几个
    #    （阶段55 补充小修改：搜台词里不该出现 YOLOE）。
    board: str = Field(default="vision", description="所属板块")
    path: str = Field(description="当前路径（空串 = 没设）")
    exists: bool = Field(description="目录在不在")
    # 目录里该有的关键文件在不在 —— 目录存在但内容不对，
    # 比「目录不存在」更难查（模型加载时报的是些看不懂的错）。
    has_weight: bool = Field(default=False, description="关键权重文件在不在")
    effective: str = Field(default="", description="实际生效的路径（含默认逻辑）")


class ModelDirsResponse(BaseModel):
    dirs: list[ModelDirInfo] = []
    # 改了之后要重启才生效（常驻 worker 不会自动感知）。
    restart_required: bool = False


# 各模型目录里「该有的关键文件」—— 用来判断「目录在但内容不对」。
#
# ⚠️ 这几个文件是**模型加载时真的会用到**的（不是随便挑的），
#    所以「目录在但文件不在」能提前判定，
#    不用等模型加载失败才看出来。
_MODEL_DIR_MARKERS = {
    "model_siglip": "open_clip_config.json",
    "model_yoloe": "mobileclip2_b.ts",
    "model_face": "det_10g.onnx",
    # ⚠️ whisper：asr_worker.py 加载前会检查 config.json 在不在
    #    （不在的话 mlx_whisper 会去联网下载，那是要避免的）。
    "model_asr": "config.json",
    # ⚠️ silero-vad：asr_worker.py 要读 utils_vad.py + data/silero_vad.jit。
    #    这里查 utils_vad.py（浅一层，少一次子目录判断）。
    "model_vad": "utils_vad.py",
}


def _model_dir_status(cfg: dict[str, str]) -> list[ModelDirInfo]:
    """算出各模型目录的状态（给界面回显）。"""
    out: list[ModelDirInfo] = []
    for field, env_var, label, board in MODEL_DIR_FIELDS:
        path = (cfg.get(field) or "").strip()
        info = ModelDirInfo(field=field, label=label, board=board,
                             path=path, exists=False, has_weight=False)
        if path:
            p = Path(path)
            info.exists = p.is_dir()
            marker = _MODEL_DIR_MARKERS.get(field)
            if marker:
                info.has_weight = (p / marker).is_file()
            info.effective = path
        else:
            # 没配 → worker 会用环境变量或它自己的默认逻辑。
            # 环境变量里可能有（用户自己 export 的，或者启动时
            # apply_model_dirs 设的），把它回显出来 ——
            # 「界面上说是默认，实际用的是别的路径」是最难查的一种不一致。
            info.effective = os.environ.get(env_var, "").strip()
        out.append(info)
    return out


@app.get("/api/model-dirs", response_model=ModelDirsResponse)
def api_get_model_dirs() -> ModelDirsResponse:
    """读三个模型目录的状态。"""
    return ModelDirsResponse(dirs=_model_dir_status(load_config()))


@app.post("/api/model-dirs", response_model=ModelDirsResponse)
def api_set_model_dirs(req: ModelDirsRequest) -> ModelDirsResponse:
    """设置模型目录。

    ⚠️ **已经跑着的常驻 worker 不会自动感知路径变化** ——
    SigLIP 那个 worker 4.2 GiB 常驻，不会因为环境变量变了就重载模型。
    所以响应里带 restart_required=True，
    界面要明确告诉用户「重启后生效」，别让人以为改完就能用。

    （环境变量本身是**会**更新的 —— 那样**之后新起的** worker
    立刻能用新路径，不用干等着重启。）
    """
    cfg = load_config()
    changed = False
    model_dirs: dict[str, str] = {}
    for field, _env, _label, _board in MODEL_DIR_FIELDS:
        new_value = getattr(req, field, None)
        if new_value is None:
            # 没传 = 不改这个 → 沿用现有的。
            model_dirs[field] = cfg.get(field) or ""
            continue
        value = str(new_value).strip()
        if value:
            p = Path(value).expanduser()
            if not p.is_absolute():
                p = CONFIG_PATH.parent / p
            # 存的是**归一化之后**的路径（resolve）——
            # 跟 load_config 读回来时用的规则一致，
            # 不然「存进去的」和「读出来的」会长得不一样。
            resolved = library.load_path(str(p), CONFIG_PATH.parent)
            # ⚠️ 目录不存在就拒绝 —— 存一个不存在的路径，
            #    用户只会在「算向量」的时候才看到报错，很难联想到是这里配错了。
            if not resolved.is_dir():
                raise HTTPException(
                    status_code=400,
                    detail=f"目录不存在：{resolved}",
                )
            value = str(resolved)
        model_dirs[field] = value
        if value != (cfg.get(field) or ""):
            changed = True

    if changed:
        # ⚠️ 走 save_config / save_config_legacy 保持格式，
        #    而且把三个模型路径**一起**传进去（不传的话会沿用旧值，
        #    改一个就把另外两个抹了）。
        if cfg.get("legacy"):
            save_config_legacy(cfg["root"], cfg["db"], cfg["cache_dir"],
                               model_dirs=model_dirs)
        else:
            save_config(cfg["root"], cfg["data_dir"], model_dirs=model_dirs)
        # 环境变量也更新一下 —— 这样**新起的** worker 立刻能用新路径，
        # 不用等重启。（已经在跑的那个 worker 还是得重启。）
        apply_model_dirs(load_config())

    return ModelDirsResponse(dirs=_model_dir_status(load_config()),
                             restart_required=changed)


# ---------- 阶段6：原生文件夹选择器 ----------

class PickFolderResponse(BaseModel):
    """选择器的结果。

    canceled=true 表示用户点了「取消」—— 这**不是错误**，
    所以照样返回 200。前端据此安静地不做任何事，
    而不是弹一个红色的报错框打扰用户。
    """
    canceled: bool = Field(description="用户是否取消了选择")
    path: Optional[str] = Field(default=None, description="选中的文件夹绝对路径")


class PickFolderRequest(BaseModel):
    """选择器的用途。

    root      = 选「要扫描的素材文件夹」
    data_dir  = 选「数据目录」（索引库 + 缩略图放哪）
    model_*   = 选模型目录（阶段55 的 55.4）：
                model_siglip / model_yoloe / model_face
    """
    purpose: str = Field(default="root", description="root | data_dir | model_siglip | model_yoloe | model_face")


@app.post("/api/pick-folder", response_model=PickFolderResponse)
def api_pick_folder(req: Optional[PickFolderRequest] = None) -> PickFolderResponse:
    """弹 macOS 原生「选择文件夹」对话框。

    设计要点：
    - **同步阻塞**。对话框要等用户操作，FastAPI 的同步端点跑在线程池里，
      不会堵住整个服务（扫描、搜索照常响应）。
    - **不自动改配置**。只返回路径，改配置是前端的事 ——
      这样用户选完如果反悔，还可以不采纳。
    - 取消不是错误：返回 200 + canceled=true。
    - 对话框开不出来（比如在 Linux 上跑）→ 500 + 明确原因。
    """
    purpose = (req.purpose if req else "root")
    cfg = load_config()
    if purpose == "data_dir":
        # 数据目录的默认定位：当前数据目录（没有就用素材目录）。
        default = cfg.get("data_dir") or cfg["root"]
    elif purpose in (f for f, _e, _l, _b in MODEL_DIR_FIELDS):
        # 模型目录（阶段55 的 55.4）：从当前设置的位置开始，
        # 没设就从素材目录开始 —— 那个对话框会「记住上次的位置」，
        # 所以起点给得越准，用户少点几下。
        default = cfg.get(purpose) or cfg["root"]
    else:
        default = cfg["root"]

    try:
        picked = pickdir.pick_folder(default_dir=default)
    except pickdir.PickerError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    if picked is None:
        return PickFolderResponse(canceled=True, path=None)
    return PickFolderResponse(canceled=False, path=picked)


@app.get("/api/data-dir")
def api_get_data_dir() -> dict[str, Any]:
    """数据目录的现状：路径、占用、是不是老格式。

    给 UI 显示「索引库 1.2 MB · 缩略图 501 张 / 6.9 MB」这类信息。
    """
    cfg = load_config()
    legacy = bool(cfg.get("legacy"))
    if legacy:
        # 老格式：还没有「数据目录」这个概念。
        # 报告老位置上那两个分开的东西在哪儿、有多大 ——
        # 用户据此判断「统一到数据目录」值不值得做。
        info = {
            "data_dir": "",
            # 「统一到数据目录」的目标位置（默认目录）。
            # ⚠️ 只是**建议**，迁移必须用户点那个按钮才发生。
            "default_data_dir": str(library.default_data_dir()),
            "legacy": True,
            "root": cfg["root"],
            "db_path": cfg["db"],
            "thumbs_path": cfg["cache_dir"],
            "library_exists": False,
        }
        db = Path(cfg["db"])
        info["db_bytes"] = db.stat().st_size if db.exists() else 0
        thumb_files = 0
        thumb_bytes = 0
        cache = Path(cfg["cache_dir"])
        if cache.is_dir():
            for f in cache.rglob("*.jpg"):
                # 阶段52：跳过 `._` 伴生文件（老格式的 cache_dir 里也有）。
                if f.name.startswith("._"):
                    continue
                thumb_files += 1
                thumb_bytes += f.stat().st_size
        info["thumb_files"] = thumb_files
        info["thumb_bytes"] = thumb_bytes
        return info

    info = library.usage(cfg["data_dir"])
    info["legacy"] = False
    info["root"] = cfg["root"]
    return info


@app.get("/api/data-dir/default")
def api_get_default_data_dir() -> dict[str, str]:
    """默认数据目录（不改变任何配置，只是告诉前端默认在哪）。

    前端拿到后再 POST /api/config 去改 —— 迁移必须走那条路，
    不能在这里偷偷搬文件。
    """
    return {"data_dir": str(library.default_data_dir())}


class DataDirPlanRequest(BaseModel):
    """换数据目录之前问一句「要搬多少」。"""
    data_dir: str = Field(default="", description="打算迁到的数据目录")


class DataDirPlanResponse(BaseModel):
    """要搬的数据有多大 + 目标盘还剩多少空间。

    ⚠️ 帧集**也在里面**：换目录时帧集跟着搬
    （不搬的话「看画面」就没帧了，得重新抽一遍）。
    真库实测 1212 个帧集 / 2.4 GB —— 搬之前得让用户知道。
    """
    data_dir: str = ""
    db_bytes: int = 0
    thumb_files: int = 0
    thumb_bytes: int = 0
    frame_files: int = 0
    frame_bytes: int = 0
    total_bytes: int = 0
    free_bytes: Optional[int] = None
    # 数据目录被程序改放到了别处（比如选的是素材目录本身 → 改用 .素材库）
    note: str = ""


@app.post("/api/data-dir/plan", response_model=DataDirPlanResponse)
def api_data_dir_plan(req: DataDirPlanRequest) -> DataDirPlanResponse:
    """换数据目录**之前**算一下要搬多少 —— 纯查询，什么都不搬。

    前端拿它弹确认框（「要搬 2.4 GB，目标盘还剩 32 GB，继续吗？」），
    **由用户自己决定**要不要搬。
    """
    cfg = load_config()
    root = str(resolve_dir(cfg["root"]))
    note = ""
    try:
        if req.data_dir.strip():
            target, note = library.resolve_data_dir_target(
                str(resolve_dir(req.data_dir)), root)
        else:
            target = library.default_data_dir()
    except library.DataDirError as exc:
        # 选到「素材目录里面装着素材的文件夹」→ 400 + 说清原因
        # （在弹确认框之前就说，别让用户白点一次）。
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    plan = library.plan_data_dir_move(cfg.get("data_dir") or "", target)
    return DataDirPlanResponse(**plan, note=note)


@app.post("/api/data-dir/clear")
def api_clear_data_dir() -> dict[str, Any]:
    """清空数据目录 —— 把这个项目的**数据**全删掉，再重建一个空库。

    删什么：
      - 索引库 mini_media.db（含 WAL / SHM、任务表、回收站里的备份）
      - 缩略图 thumbs/
      - 帧集 frames/（每帧一个 zip）
      - 转写临时区 tmp/

    ⚠️ **不删**：
      - 用户的素材原文件（一个都不动）
      - library.json —— 那是「这个项目指向哪个素材目录」的绑定，
        删了用户还得重新选一遍素材目录。

    为什么要这个：
      在访达里手动删文件，索引库里的行还在（要等下次「同步素材」才清），
      容易留下「界面上还有、文件已经没了」的残留。
      这里一次抹干净，程序回到「刚建好、还没扫盘」的状态。

    ⚠️ 删完必须**重建一个空库** —— 不重建的话程序下一次查询就
      「no such table: assets」整页报错。
    """
    cfg = load_config()
    db_path = str(Path(cfg["db"]).expanduser())
    data_dir = Path(db_path).resolve().parent

    removed: list[str] = []
    freed = 0

    def _rm(path: Path) -> None:
        nonlocal freed
        try:
            if path.is_dir():
                for p in path.rglob("*"):
                    if p.is_file():
                        try:
                            freed += p.stat().st_size
                        except OSError:
                            pass
                import shutil
                shutil.rmtree(path, ignore_errors=True)
                removed.append(path.name + "/")
            elif path.exists():
                try:
                    freed += path.stat().st_size
                except OSError:
                    pass
                path.unlink()
                removed.append(path.name)
        except OSError as exc:
            raise HTTPException(
                status_code=500, detail=f"删不掉 {path}：{exc}") from exc

    # 索引库本体 + WAL / SHM + 任务表的旁挂文件
    _rm(Path(db_path))
    for suffix in ("-wal", "-shm", ".stop"):
        _rm(Path(db_path + suffix))
    # 派生数据
    _rm(library.thumbs_dir(data_dir))
    _rm(framesmod.frames_dir(data_dir))
    _rm(library.tmp_dir(data_dir))
    # ⚠️ 老格式（阶段7 之前）：缩略图跟索引库**不在一个地方**，
    #    在 cfg["cache_dir"] 里。那边也要一起清 —— 否则又是残留。
    #
    # ⚠️ **必须两边都 resolve 再比**（见 stage0 的老坑：
    #    共享默认目录陷阱 —— 一个符号链接就能让「同一个目录」看成两个，
    #    结果把用户自己的目录删了）。
    #    而且这里**不用** resolve_cache_dir()：它传空串时会退回
    #    **系统全局默认缓存目录**（所有项目共用），
    #    那是「没配」的兜底，不是「这个项目的老缓存目录」。
    try:
        raw_cache = str(cfg.get("cache_dir") or "").strip()
        if raw_cache:
            legacy = Path(raw_cache).expanduser()
            try:
                same = legacy.resolve() == library.thumbs_dir(data_dir).resolve()
            except OSError:
                same = legacy == library.thumbs_dir(data_dir)
            if not same:
                _rm(legacy)
    except Exception:                              # noqa: BLE001
        pass

    # 重建一个空库（schema + 任务表 + WAL）。
    # ⚠️ connect() 会 init_db() 建好全部表 —— 不重建的话界面直接报错。
    try:
        con = connect(db_path)
        con.close()
        _prepare_db(db_path)
    except Exception as exc:                       # noqa: BLE001
        raise HTTPException(
            status_code=500, detail=f"重建空库失败：{exc}") from exc

    return {"data_dir": str(data_dir), "removed": removed,
            "freed": freed}


@app.post("/api/data-dir/open")
def api_open_data_dir() -> dict[str, Any]:
    """在访达里打开数据目录。"""
    cfg = load_config()
    d = Path(cfg["data_dir"])
    if not d.is_dir():
        raise HTTPException(status_code=404, detail=f"数据目录不存在：{d}")
    try:
        subprocess.run(["open", str(d)], capture_output=True, check=False)
    except FileNotFoundError as exc:
        raise HTTPException(
            status_code=500, detail="找不到 open 命令（只能在 macOS 上用）"
        ) from exc
    return {"opened": str(d)}


# ---------- 阶段8：项目（新建 / 打开） ----------

class ProjectNewRequest(BaseModel):
    """新建项目：选项目根目录 + 选数据目录 + 起名字。"""
    root: str = Field(description="项目根目录（素材所在）")
    data_dir: str = Field(description="数据目录（索引库 + 缩略图放哪）")
    name: str = Field(default="", description="项目名称")


class ProjectOpenRequest(BaseModel):
    """打开项目：只给数据目录 —— 项目信息从它的 library.json 里读。"""
    data_dir: str = Field(description="数据目录")


class ProjectResponse(BaseModel):
    """项目信息。"""
    name: str
    root: str
    data_dir: str
    db_path: str = ""
    db_bytes: int = 0
    thumb_files: int = 0
    thumb_bytes: int = 0
    created: str = ""
    # 打开失败时的猜测（前端做成可点的按钮）
    suggestion: str = ""


@app.post("/api/project/new", response_model=ProjectResponse)
def api_project_new(req: ProjectNewRequest) -> ProjectResponse:
    """新建一个项目。

    流程：校验 → 写 library.json → 切到这个项目。
    **不扫描** —— 扫描由前端接着调 /api/scan（异步，有进度条）。

    为什么 library.json 里存的是**相对路径**：
    同一块盘插到另一台电脑、挂到不同的挂载点，路径照样对。
    这是「换电脑直接打开已有索引」能成立的关键。
    """
    root = resolve_dir(req.root)
    if not root.is_dir():
        raise HTTPException(status_code=400, detail=f"素材目录不存在：{root}")

    data_dir = resolve_dir(req.data_dir)
    name = (req.name or "").strip()

    try:
        # 阶段26：跟「设置 → 选择…」用**同一套规则** ——
        # 选素材目录本身 → 改用 <素材目录>/.素材库；选到有素材的文件夹 → 拒绝。
        data_dir, _note = library.resolve_data_dir_target(data_dir, root)
        # 边界防御：数据目录不能和素材目录重叠。
        # ⚠️ allow_inside=True —— 项目模式下数据目录就放在项目内部
        #    （<项目>/.素材库/），这样删项目文件夹 = 删干净。
        #    这个模式安全的前提是**扫描时跳过数据目录**，
        #    由 scan() 的 skip_dirs 参数保证。
        library.check_data_dir(data_dir, root, allow_inside=True)
        library.check_writable(data_dir)
    except library.DataDirError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        library.write_library(data_dir, root, name=name)
    except OSError as exc:
        raise HTTPException(
            status_code=500, detail=f"创建数据目录失败：{exc}") from exc

    save_config(str(root), str(data_dir))
    # 切到新项目了：任务表现在就建好（不能等下次重启服务）。
    _prepare_db(str(library.db_path(data_dir)))
    return ProjectResponse(**library.project_info(data_dir, name=name, root=root))


@app.get("/api/project/default-data-dir")
def api_project_default_data_dir(root: str = Query("")) -> dict[str, Any]:
    """给一个项目根目录，返回推荐的数据目录位置。

    前端用它来显示「建议位置」。路径规则只在这里定义一处
    （library.DEFAULT_SUBDIR），前端不硬编码。
    """
    if not root.strip():
        raise HTTPException(status_code=400, detail="缺少 root")
    p = resolve_dir(root)
    return {"data_dir": str(library.default_data_dir_for(p)),
            "subdir": library.DEFAULT_SUBDIR}


@app.get("/api/project/scan")
def api_project_scan() -> dict[str, Any]:
    """扫盘找项目：列出所有已挂载的外置盘上的素材库。

    换电脑时用：插上盘 → 点「打开项目」→「扫盘找项目」→
    一眼看到盘上有哪几个项目 → 点一个就打开（**不重新扫描**）。

    ⚠️ **只读**：不创建、不修改、不删除任何东西。
    ⚠️ 只扫外置盘（/Volumes/*），不扫内置盘根目录 ——
       内置盘太大了（实测 3 万多个目录），扫一遍要 5 秒以上，
       而且内置盘上的库路径是固定的，直接检查那个路径就行。
    """
    cfg = load_config()
    result = volumes.scan_projects(
        extra_dirs=[Path(cfg["data_dir"])] if cfg.get("data_dir") else None)
    return result


@app.post("/api/project/open", response_model=ProjectResponse)
def api_project_open(req: ProjectOpenRequest) -> ProjectResponse:
    """打开一个已有的项目。

    只给**数据目录** —— 项目名和素材目录从它的 library.json 里读。
    这就是「换电脑直接打开」能成立的原因：
    library.json 跟着数据目录在盘上，插上盘就能找到。

    **不扫描**：直接用已有的索引和缩略图。
    """
    data_dir = resolve_dir(req.data_dir)

    if not data_dir.is_dir():
        raise HTTPException(
            status_code=400, detail=f"数据目录不存在：{data_dir}")

    if not library.is_library_dir(data_dir):
        # 用户大概率选了项目根目录，而不是里面的 .素材库/。
        # 给出猜测，比只说「不是数据目录」有用得多。
        guess = library.guess_data_dir(data_dir)
        hint = f"你是不是想选 {guess} ？" if guess else ""
        # ⚠️ 这里不用 HTTPException —— 它只能带一个字符串 detail，
        #    前端拿不到「建议路径」这个结构化字段，做不成可点的按钮。
        #    直接返回 JSONResponse，多带一个 suggestion 字段。
        return JSONResponse(
            status_code=400,
            content={
                "detail": f"这个目录不是素材库的数据目录。{hint}"
                          f"（素材库的数据目录里应该有 library.json 文件）",
                "suggestion": guess,
            },
        )

    info = library.project_info(data_dir)
    root = info["root"]

    if not root or not Path(root).is_dir():
        # 素材目录不在了（盘没插？文件夹被改名/挪走了？）
        raise HTTPException(
            status_code=400,
            detail=f"素材目录不存在：{root or '(未知)'}。"
                   f"请确认盘已插上，或素材文件夹还在原来的位置。",
        )

    save_config(str(root), str(data_dir))
    # 同上：打开的项目也可能是服务启动之后才碰到的，任务表要现在建。
    _prepare_db(str(library.db_path(data_dir)))
    return ProjectResponse(**info)


# ---------- 扫描（阶段3b：默认异步） ----------

@app.post("/api/scan", response_model=ScanResponse)
def api_scan(req: ScanRequest) -> ScanResponse:
    """提交扫描任务。

    默认异步：立刻返回 job_id，扫描在后台线程跑，
    前端轮询 /api/jobs/{id} 看进度。
    2000 个 4K 文件冷扫描要 10 秒，同步做的话整个 API 会卡住。

    wait=true 时同步跑完再返回（调试用）。
    """
    cfg = load_config()
    root = resolve_dir(req.root) if req.root else Path(cfg["root"])
    db = str(resolve_dir(req.db)) if req.db else cfg["db"]
    if not root.is_dir():
        raise HTTPException(status_code=400, detail=f"目录不存在: {root}")

    if req.wait:
        # 同步模式：老的行��，调试时用。
        con = connect(db)
        try:
            counts = scan(str(root), con, force=req.force,
                          skip_dirs=jobq._skip_dirs_for(cfg))
            cdir = resolve_cache_dir(cfg["cache_dir"])
            thumbs = ensure_thumbs(con, str(root), cdir)
            prune_orphan_files(con, cdir)
            total = count_assets(con)
        finally:
            con.close()
        return ScanResponse(root=str(root), total_assets=total, status="DONE",
                            force=req.force,
                            thumbs_generated=thumbs["generated"],
                            thumbs_reused=thumbs["reused"],
                            thumbs_failed=thumbs["failed"], **counts)

    # 异步模式：建任务就返回。
    #
    # 阶段9：resume=true → 先找找当前目录有没有暂停的任务。
    # 有就恢复它（PAUSED → PENDING，worker 自动捡起来），
    # 没有就建一个新的。
    # 恢复不用记「扫到哪个文件」—— 扫描本来就是增量的，
    # 已入库且没变的文件会被直接跳过，等于自动接着走。
    # ⚠️ **「已在跑的任务」检查必须排在「恢复暂停任务」前面**：
    #    恢复动作要写库（PAUSED → PENDING），
    #    有任务在跑的时候写库会撞上 worker 的写锁。
    #    逻辑上也是「正在跑的优先」——
    #    用户点「重新扫描」时想看到的是这个目录扫完的结果。
    # ⚠️ 阶段37：只复用**同一种**任务（扫描复用扫描）。
    #    以前不区分种类 —— 转写跑着的时候点「同步素材」，
    #    同步请求会拿回**转写那个任务**（前端接着去轮询它，
    #    进度条显示成转写的进度，同步根本没开始）。
    #    现在：别的种类（转写 / 检测 / 向量 / 人脸）各自建任务、排队跑。
    active = jobq.find_active_job(cfg["db"], str(root), kind="scan")
    if active is not None:
        # ⚠️ force=true 不能复用正在跑的任务 ——
        #    它的意思就是「无视 mtime/size，每个文件重算哈希」，
        #    复用等于把 force 悄悄吞掉。
        #    但也不能新建：扫描期间写库会撞 worker 的写锁。
        #    所以明确报冲突，让用户等这个跑完再点。
        if req.force:
            raise HTTPException(
                status_code=409,
                detail="这个目录正在扫描中，等它跑完再强制重扫。")
        return ScanResponse(root=str(root), job_id=active["job_id"],
                            status=active["status"], reused=True,
                            force=req.force, resumed=False)

    if req.resume:
        paused = jobq.find_paused_job(cfg["db"], str(root))
        if paused is not None:
            # ⚠️ 同一个目录可能有**多个**暂停任务（断电几次就留几个）。
            #    只恢复最新的那个，更旧的直接作废 ——
            #    数据库是累积的，后扫的任务包含先扫的结果，
            #    旧的那些继续下去也是白费工夫。
            #    不作废的话它们会一直躺在库里，
            #    每次打开项目都冒出来提醒「上次没跑完」。
            #
            # ⚠️ **必须先作废再恢复**：
            #    恢复把任务改成 PENDING，worker 每 0.5 秒就可能认领它开跑，
            #    一开跑就持有写事务 —— 这时我们再写库就会撞
            #    "database is locked"（等 30 秒然后失败）。
            #    先作废的话任务还是 PAUSED，worker 不会碰。
            others = [r["job_id"] for r in _paused_jobs_of_root(cfg, root)
                      if r["job_id"] != paused["job_id"]]
            jobq.cancel_paused_jobs(cfg["db"], others)
            resumed = jobq.resume_job(cfg["db"], paused["job_id"])
            return ScanResponse(root=str(root), job_id=resumed["job_id"],
                                status=resumed["status"], reused=True,
                                force=req.force, resumed=True)

    # 抽帧档位在**建任务的时候**从项目配置里读 ——
    # 存进任务里，这样「界面显示的档位」和「实际跑的档位」永远一致。
    tier = library.read_frame_tier(cfg.get("data_dir") or "")
    created = jobq.create_job(cfg["db"], str(root), db, req.idem_key,
                              force=req.force, frames=req.frames,
                              frame_tier=tier)
    return ScanResponse(root=str(root), job_id=created["job_id"],
                        status=created["status"], reused=created["reused"],
                        force=req.force)


# ---------- 阶段4c：只重建索引，不扫文件夹 ----------

@app.post("/api/rebuild", response_model=RebuildResponse)
def api_rebuild(req: RebuildRequest) -> RebuildResponse:
    """重建全文索引（可选：连标签一起），**不读任何文件内容**。

    什么时候用：
    - 改了切词逻辑（fts_tokens / fts_tokens_rev）→ 库里存的是老逻辑切的索引
    - 怀疑索引脏了 → 先看 GET /api/index/health，missing/orphan 不为 0 就重建
    - 换了标签规则 → retag=true

    跟 force=true 的区别（容易搞混）：
    - `force=true` **重读每个文件的全部内容**重算哈希 —— 2000 个 4K 文件 = 20GB 读盘
    - `/api/rebuild` **一个字节的文件内容都不读**，纯数据库操作（50000 条素材 = 451ms）

    改切词逻辑要用 rebuild（不 force）——
    因为文件内容没变，哈希不用重算，只有索引要重切。
    """
    cfg = load_config()
    root = str(resolve_dir(req.root)) if req.root else cfg["root"]
    db = str(resolve_dir(req.db)) if req.db else cfg["db"]
    if req.retag and not req.root:
        raise HTTPException(status_code=400,
                            detail="retag=true 需要提供 root（顶层文件的目录标签是 root 的名字）")

    if req.wait:
        con = connect(db)
        try:
            result = rebuild_index(con, retag=req.retag, root=root)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            con.close()
        return RebuildResponse(db=db, **result)

    # 异步模式：跟扫描一样进队列（串行执行，避免跟扫描抢写锁）。
    created = jobq.create_job(cfg["db"], root, db, req.idem_key,
                              retag=req.retag, kind="rebuild")
    return RebuildResponse(db=db, job_id=created["job_id"],
                           status=created["status"], reused=created["reused"],
                           retagged=req.retag)


@app.get("/api/index/health", response_model=HealthResponse)
def api_index_health(db: Optional[str] = Query(None)) -> HealthResponse:
    """查索引跟素材表对不对得上。

    missing > 0 → 有素材没进索引（搜不到）
    orphan  > 0 → 索引里有素材表已经没有的脏行
    任何一个不为 0 → 该 POST /api/rebuild 了。
    """
    db_path = str(resolve_dir(db)) if db else load_config()["db"]
    con = connect(db_path)
    try:
        return HealthResponse(**index_health(con))
    finally:
        con.close()


# ---------- 阶段23：素材变动同步 + 回收站 ----------


class SyncCheckResponse(BaseModel):
    root: str
    available: bool = True       # 素材目录在不在（盘没插 → False）
    scanning: bool = False       # 正在扫描 / 同步中（前端不重复查）
    changed: bool = False
    added: int = 0
    removed: int = 0
    modified: int = 0
    unchanged: int = 0
    total: int = 0


@app.get("/api/sync/check", response_model=SyncCheckResponse)
def api_sync_check(db: Optional[str] = Query(None)) -> SyncCheckResponse:
    """只看素材文件夹有没有变动 —— **不读文件内容**（每个文件只 stat 一下）。

    打开项目时前端调一次，变了就出提示条让用户点「同步」。
    同步是 scan() 的事；这里只是「要不要同步」的判断。
    """
    cfg = load_config()
    root = Path(cfg["root"])
    if not root.is_dir():
        return SyncCheckResponse(root=str(root), available=False)
    # ⚠️ 阶段37：只有**扫描**在跑才算「正在扫描」。
    #    转写 / 检测 / 向量 / 人脸在跑时，素材文件夹照样可能有变动 ——
    #    不该因为它们在跑就把「素材有变动」的提示条藏起来。
    if jobq.find_active_job(cfg["db"], str(root), kind="scan") is not None:
        return SyncCheckResponse(root=str(root), scanning=True)
    db_path = str(resolve_dir(db)) if db else cfg["db"]
    con = connect(db_path)
    try:
        ch = check_changes(str(root), con, skip_dirs=jobq._skip_dirs_for(cfg))
    finally:
        con.close()
    return SyncCheckResponse(
        root=str(root), available=True,
        changed=bool(ch["added"] or ch["removed"] or ch["modified"]),
        **ch)


@app.get("/api/sync/pending")
def api_sync_pending(job_id: int = Query(...)) -> dict[str, Any]:
    """同步之后：这次新增的素材里，还有多少没转写 / 没检测 / 没算向量 / 没认人脸。

    「这次新增」= asset_id 比任务开始时库里最大的 asset_id 还大的素材
    （任务开始时记在 jobs.asset_id_from 里；比按时间戳算可靠 —— 时间戳只有秒级精度）。
    外加任务报告的「内容变了」的数量 —— 那些的派生数据刚被清掉，天然就是「还没处理」。

    某张记录表还不存在（这个项目从没跑过那类任务）→ 全部都算「还没处理」。
    """
    cfg = load_config()
    row = jobq.get_job(cfg["db"], job_id)
    if row is None:
        raise HTTPException(status_code=404, detail="job not found")
    from_id = int(row.get("asset_id_from") or 0)
    con = connect(cfg["db"])
    try:
        have = {r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        # ⚠️ 阶段52：这里原来写的是 `lower(substr(a.path, -4)) IN (...)`，
        #    而那个写法只对**三个字母**的扩展名成立 ——
        #    `.webm` 的 substr(-4) 是 'webm'（没有点），永远匹配不上，
        #    于是 .webm 的视频在「还差多少要做」里**根本不算数**。
        #    现在统一走 videomatch（纯标准库），四处同一份。
        is_video, video_args = vm.video_ext_args("a.path")
        if not video_args:
            is_video = "1=0"

        def count(extra_sql: str, *args: Any) -> int:
            return int(con.execute(
                "SELECT count(*) FROM assets a WHERE a.asset_id > ? "
                + extra_sql, (from_id, *args)).fetchone()[0])

        new_assets = count("")
        need = {"transcript": 0, "vision": 0, "vector": 0, "face": 0}
        if "transcript_runs" in have:
            need["transcript"] = count(
                f"AND {is_video} AND NOT EXISTS (SELECT 1 FROM transcript_runs t "
                "WHERE t.asset_id = a.asset_id)", *video_args)
        else:
            need["transcript"] = count(f"AND {is_video}", *video_args)
        # ⚠️ 阶段52：这三个也**必须**加 is_video 过滤。
        #    画面检测 / 向量 / 人脸都是**从视频的帧**里出来的 ——
        #    帧集只对视频生成，图片和 .XML 这种边车文件永远不会有
        #    visual_runs / vector_runs / face_runs 的行。
        #    以前不过滤的话，一个 248 个 .XML 的项目会永远显示
        #    「还没检测 248 个、还没算向量 248 个、还没识别人脸 248 个」，
        #    而且点「重跑」也不会消 —— 因为它压根不该被算进去。
        for key, table in (("vision", "visual_runs"), ("vector", "vector_runs"),
                           ("face", "face_runs")):
            if table in have:
                need[key] = count(
                    f"AND {is_video} AND NOT EXISTS (SELECT 1 FROM {table} t "
                    "WHERE t.asset_id = a.asset_id)", *video_args)
            else:
                need[key] = count(f"AND {is_video}", *video_args)
    finally:
        con.close()
    return {
        "job_id": job_id, "asset_id_from": from_id, "new_assets": new_assets,
        "invalidated": int(row.get("invalidated") or 0),
        "added": int(row.get("added") or 0), "removed": int(row.get("removed") or 0),
        "updated": int(row.get("updated") or 0),
        "need_transcript": need["transcript"], "need_vision": need["vision"],
        "need_vector": need["vector"], "need_face": need["face"],
    }


def _trash_con(db: Optional[str]):
    db_path = str(resolve_dir(db)) if db else load_config()["db"]
    con = connect(db_path)
    trashmod.ensure_trash_schema(con)
    return con


@app.get("/api/trash")
def api_trash(db: Optional[str] = Query(None)) -> dict[str, Any]:
    """回收站概况 + 现在能恢复的条目。"""
    con = _trash_con(db)
    try:
        s = trashmod.summary(con)
        s["items"] = trashmod.find_restorable(con)
        # 阶段27：告诉界面「多久自动清一次」—— 用户要看得见这条规则。
        s["expire_days"] = trashmod.EXPIRE_DAYS
        return s
    finally:
        con.close()


@app.post("/api/trash/restore")
def api_trash_restore(db: Optional[str] = Query(None)) -> dict[str, Any]:
    """一键恢复：把回收站里「现在文件又回来了」的记录全部写回。"""
    con = _trash_con(db)
    try:
        return trashmod.restore_all(con)
    finally:
        con.close()


@app.post("/api/trash/decline")
def api_trash_decline(db: Optional[str] = Query(None)) -> dict[str, Any]:
    """用户点了「不用了」：以后不再为这些记录提问。"""
    con = _trash_con(db)
    try:
        return {"declined": trashmod.decline(con)}
    finally:
        con.close()


@app.post("/api/trash/empty")
def api_trash_empty(db: Optional[str] = Query(None)) -> dict[str, Any]:
    """清空回收站（不可恢复）。

    素材被移除时，它在硬盘上的缩略图 / 帧集 zip 已经跟着清掉了；
    这里再跑一遍「清孤儿」当保险 —— 万一有漏网的文件也扫掉。
    """
    cfg = load_config()
    con = _trash_con(db)
    try:
        out = trashmod.empty(con)
        try:
            out["orphan_thumbs"] = prune_orphan_files(
                con, resolve_cache_dir(cfg["cache_dir"]))
        except Exception as exc:                      # 派生文件清理失败不影响清空
            out["orphan_thumbs_error"] = str(exc)
        data_dir = (cfg.get("data_dir") or "").strip() or str(Path(cfg["db"]).resolve().parent)
        try:
            out["orphan_zips"] = framesmod.prune_orphan_zips(con, data_dir)
        except Exception as exc:
            out["orphan_zips_error"] = str(exc)
        return out
    finally:
        con.close()


# ---------- 任务进度 ----------

def _to_progress(row: dict[str, Any], jobs_db: str) -> JobProgress:
    """把 jobs 表的一行转成前端要的进度结构。"""
    total = row.get("total") or 0
    done = row.get("done") or 0

    # 整体进度：三个阶段各占三分之一。
    # 为什么分段：各阶段的「文件数」不一样（有些文件没有缩略图、
    # 只有视频才有帧集），直接用 done/total 的话，
    # 换阶段那一刻进度会从 53% 跳回 0%，用户看着像坏了。
    scan_total = row.get("scan_total") or 0
    scan_done = row.get("scan_done") or 0
    thumb_total = row.get("thumb_total") or 0
    thumb_done = row.get("thumb_done") or 0
    frame_total = row.get("frame_total") or 0
    frame_done = row.get("frame_done") or 0
    # 阶段11：转写是第四个阶段。
    asr_total = row.get("asr_total") or 0
    asr_done = row.get("asr_done") or 0
    # 阶段19：向量编码是第五个阶段。
    vector_total = row.get("vector_total") or 0
    vector_done = row.get("vector_done") or 0

    # 只按**有活干的阶段**分配权重 ——
    # 一个项目里可能一个视频都没有（frame_total=0），
    # 那第三段就不该占三分之一，否则进度条永远走不满。
    segs: list[tuple[int, int]] = []
    if scan_total:
        segs.append((scan_done, scan_total))
    if thumb_total:
        segs.append((thumb_done, thumb_total))
    if frame_total:
        segs.append((frame_done, frame_total))
    if asr_total:
        segs.append((asr_done, asr_total))
    if vector_total:
        segs.append((vector_done, vector_total))
    # 阶段21：人脸识别是第六个阶段。
    face_total = row.get("face_total") or 0
    face_done = row.get("face_done") or 0
    if face_total:
        segs.append((face_done, face_total))
    if segs:
        progress = sum(d / t for d, t in segs) / len(segs)
    else:
        progress = round(done / total, 4) if total else 0.0
    progress = round(min(1.0, max(0.0, progress)), 4)

    elapsed = None
    if row.get("started_at"):
        try:
            start = time.mktime(time.strptime(row["started_at"], "%Y-%m-%d %H:%M:%S"))
            end = time.time()
            if row.get("finished_at"):
                end = time.mktime(time.strptime(row["finished_at"], "%Y-%m-%d %H:%M:%S"))
            elapsed = round(end - start, 1)
        except (ValueError, TypeError):
            elapsed = None
    return JobProgress(
        job_id=row["job_id"], kind=row.get("kind", "scan"), status=row["status"],
        phase=row.get("phase") or "", done=done, total=total,
        progress=progress,
        root=row.get("root", ""),
        added=row.get("added", 0), updated=row.get("updated", 0),
        skipped=row.get("skipped", 0), removed=row.get("removed", 0),
        hashed=row.get("hashed", 0),
        invalidated=int(row.get("invalidated") or 0),
        force=bool(row.get("force", 0)), retag=bool(row.get("retag", 0)),
        thumbs_generated=row.get("thumbs_generated", 0),
        thumbs_reused=row.get("thumbs_reused", 0),
        thumbs_failed=row.get("thumbs_failed", 0),
        frames_generated=row.get("frames_generated", 0),
        frames_reused=row.get("frames_reused", 0),
        frames_failed=row.get("frames_failed", 0),
        asr_total=asr_total, asr_done=asr_done,
        asr_transcribed=row.get("asr_transcribed", 0),
        asr_no_speech=row.get("asr_no_speech", 0),
        asr_skipped=row.get("asr_skipped", 0),
        asr_failed=row.get("asr_failed", 0),
        asr_media_seconds=float(row.get("asr_media_seconds") or 0),
        asr_transcribe_seconds=float(row.get("asr_transcribe_seconds") or 0),
        asr_current=row.get("asr_current") or "",
        error=row.get("error"),
        error_count=jobq.count_errors(jobs_db, row["job_id"]),
        scan_total=scan_total, scan_done=scan_done,
        thumb_total=thumb_total, thumb_done=thumb_done,
        frame_total=frame_total, frame_done=frame_done,
        # 阶段15：视觉计数。跟上面那几组一样，直接从 jobs 表读。
        vision_total=int(row.get("vision_total") or 0),
        vision_done=int(row.get("vision_done") or 0),
        vision_analyzed=int(row.get("vision_analyzed") or 0),
        vision_empty=int(row.get("vision_empty") or 0),
        vision_people=int(row.get("vision_people") or 0),
        vision_failed=int(row.get("vision_failed") or 0),
        # 阶段19：向量计数。
        vector_total=int(row.get("vector_total") or 0),
        vector_done=int(row.get("vector_done") or 0),
        vector_encoded=int(row.get("vector_encoded") or 0),
        vector_failed=int(row.get("vector_failed") or 0),
        vector_current=row.get("vector_current") or "",
        # 阶段21：人脸计数。
        face_total=int(row.get("face_total") or 0),
        face_done=int(row.get("face_done") or 0),
        face_faces=int(row.get("face_faces") or 0),
        face_failed=int(row.get("face_failed") or 0),
        created_at=row.get("created_at"), started_at=row.get("started_at"),
        finished_at=row.get("finished_at"), elapsed_seconds=elapsed,
    )


def _paused_jobs_of_root(cfg: dict[str, str],
                         root: Path | str | None = None) -> list[dict[str, Any]]:
    """某个目录下的**所有**暂停任务（按 job_id 从新到旧）。

    只看当前项目的任务 —— 别的项目的暂停任务跟现在这个没关系。

    ⚠️ 根目录比较必须两边都 resolve：
    macOS 上 /var 是 /private/var 的符号链接，
    只 resolve 一边的话同一个目录会被当成两个。
    """
    r = root if root is not None else cfg["root"]
    want = str(resolve_dir(str(r)))
    rows = jobq.list_jobs(cfg["db"], 200, jobq.PAUSED)
    out = []
    for row in rows:
        # ⚠️ root 为空的老任务按当前目录算（跟原来的过滤一致）。
        got = row.get("root") or str(r)
        if str(resolve_dir(got)) == want:
            out.append(row)
    return out


@app.get("/api/jobs/paused", response_model=JobListResponse)
def api_list_paused_jobs() -> JobListResponse:
    """列出暂停的任务。

    前端用它显示「上次扫描停在 XX%，继续扫描 →」的提示条。
    只看**当前项目**的任务（root 和当前配置的 root 一致）——
    别的项目的暂停任务跟现在这个没关系。

    ⚠️ **已经「不再提醒」过的任务不返回**（阶段48）：
    用户点过「不再提醒」= 别再提醒我了。
    但那个任务**在库里还是 PAUSED** —— 想接着跑随时可以
    （再点一次那个任务按钮就行，转写 / 扫描都是增量的）。
    """
    cfg = load_config()
    items = [_to_progress(r, cfg["db"])
             for r in _paused_jobs_of_root(cfg)
             if not int(r.get("dismissed") or 0)]
    return JobListResponse(count=len(items), jobs=items)


@app.post("/api/jobs/{job_id}/dismiss")
def api_dismiss_job(job_id: int) -> dict[str, Any]:
    """「不再提醒」：只把提示条里那一条藏起来，任务本身**一点不动**。

    ⚠️ **这不是取消**（用户 2026-12-10 明确要求）：
    - status 不变（还是 PAUSED，还能接着跑）；
    - **正在进行的进度条不受任何影响**；
    - 已入库的数据一分不少。

    跟 `cancel` 的区别就在这里：
    「不再提醒」= 别再烦我了（提示条别再冒出来）；
    「取消」= 这个任务别做了。

    标记之后这个任务就不再出现在「上次有 N 个任务没跑完」里，
    但它在库里还在 —— 用户想接着跑随时可以。
    """
    cfg = load_config()
    try:
        return jobq.dismiss_job(cfg["db"], job_id)
    except jobq.JobError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.post("/api/jobs/paused/cancel-all")
def api_cancel_paused_jobs(
        keep: Optional[int] = Query(
            None, description="保留这个任务 id（用来「继续扫描」时只清掉更旧的）")
) -> dict[str, Any]:
    """一键清掉当前项目所有**暂停**的任务。

    为什么需要这个：
    断电 / 进程被杀会留下暂停任务（阶段9 的 `_reap_stale` 把它标成 PAUSED）。
    断一次留一个，断三次就留三个 —— 而原来的「放弃这次」一次只能清一个，
    而且前端只显示最新的那个，旧的那些就永远躺在库里了。

    ⚠️ 只清**暂停**的：
       正在跑的任务不能在这儿动（要写标记让 worker 自己停下来，
       否则状态和实际不符）；已经跑完的（DONE/FAILED）也不用清。

    ⚠️ **已入库的数据保留** —— 已经扫过的文件是真的扫过了。
       「清掉」的语义是「这些任务不再继续」，不是「把已扫的删掉」。
       下次扫描是增量的，没变的文件不会重读。

    ⚠️ 只影响**当前项目**的任务（root 和当前配置的 root 一致）。
       别的项目的暂停任务跟现在这个没关系。

    ⚠️ keep 参数：「继续扫描」时用。
       同一个目录的多个暂停任务里，**最新的那个进度最靠前**
       （数据库是累积的，后扫的任务包含先扫的结果）。
       所以继续跑最新的、更旧的那些直接作废是安全的。
    """
    cfg = load_config()
    ids = [r["job_id"] for r in _paused_jobs_of_root(cfg)
           if r["job_id"] != keep]
    canceled = jobq.cancel_paused_jobs(cfg["db"], ids)
    return {"canceled": len(canceled), "job_ids": canceled,
            "kept": keep if keep is not None else 0}


@app.get("/api/jobs/active")
def api_list_active_jobs() -> dict[str, Any]:
    """当前项目**正在进行**的任务（排队中 / 正在跑）。

    ⚠️ 阶段50：切换项目之后靠它把进度条**接回去** ——
       任务本身在库里活着（worker 一直在跑），
       只是前端的轮询断了（换项目时前端把上一个项目的进度条收了）。

    ⚠️ 只返回**当前项目**的任务 —— 别的项目的进度跟现在这个没关系。

    ⚠️ **必须声明在 `/api/jobs/{job_id}` 前面** ——
       FastAPI 按**声明顺序**匹配路由，
       「active」会被 `{job_id}` 抢走（job_id 是 int）→ 422。
    """
    cfg = load_config()
    rows = jobq.list_active_jobs(cfg["db"], cfg["root"])
    return {"count": len(rows),
            "jobs": [{"job_id": r["job_id"], "kind": r["kind"],
                      "status": r["status"], "phase": r["phase"]}
                     for r in rows]}


@app.get("/api/jobs/{job_id}", response_model=JobProgress)
def api_get_job(job_id: int) -> JobProgress:
    """查任务进度。前端每秒轮询这个。"""
    cfg = load_config()
    row = jobq.get_job(cfg["db"], job_id)
    if row is None:
        raise HTTPException(status_code=404, detail="job not found")
    return _to_progress(row, cfg["db"])


@app.get("/api/jobs", response_model=JobListResponse)
def api_list_jobs(
    limit: int = Query(20, ge=1, le=200),
    status: Optional[str] = Query(None, description="按状态过滤"),
) -> JobListResponse:
    """最近的扫描任务列表。"""
    cfg = load_config()
    rows = jobq.list_jobs(cfg["db"], limit, status)
    items = [_to_progress(r, cfg["db"]) for r in rows]
    return JobListResponse(count=len(items), jobs=items)


@app.get("/api/jobs/{job_id}/errors", response_model=JobErrorsResponse)
def api_job_errors(
    job_id: int,
    limit: int = Query(100, ge=1, le=1000),
) -> JobErrorsResponse:
    """列出这个任务里失败的文件。前端「展开失败原因」用这个。

    ⚠️ 阶段52：多返回一个 `total`（失败文件**总数**，不受 limit 限制）——
    `count` 只是「这次返回了几条」。前端以前拿 count 当总数显示，
    248 个失败只显示「50 个文件处理失败」。
    """
    cfg = load_config()
    rows = jobq.get_errors(cfg["db"], job_id, limit)
    errors = [JobErrorItem(error_id=int(r.get("error_id") or 0),
                           path=r["path"], stage=r["stage"], reason=r["reason"],
                           created_at=r.get("created_at")) for r in rows]
    total = jobq.count_errors(cfg["db"], job_id)
    return JobErrorsResponse(job_id=job_id, count=len(errors), total=total,
                             errors=errors)


@app.delete("/api/jobs/{job_id}/errors/{error_id}")
def api_delete_job_error(job_id: int, error_id: int) -> dict[str, Any]:
    """删掉一条失败记录（阶段45）。

    前端失败文件面板里，每一行右边有个「×」——
    点一下把**这一条**从列表里去掉，错误记录也一起删掉
    （不然下次打开页面它又冒出来，用户会以为删不掉）。

    ⚠️ 只删**这一条**，不动别的失败记录。
    """
    cfg = load_config()
    ok = jobq.delete_error(cfg["db"], job_id, error_id)
    if not ok:
        raise HTTPException(status_code=404, detail=f"找不到这条失败记录：{error_id}")
    return {"deleted": error_id, "job_id": job_id}


# ---------- 阶段9：暂停 / 继续 / 取消 ----------

@app.post("/api/jobs/{job_id}/pause")
def api_pause_job(job_id: int) -> dict[str, Any]:
    """请求暂停一个正在跑的任务。

    **立即返回**，不等它真的停下 —— worker 在下一个提交点
    （每 50 个文件）才会停下来。前端可以显示「正在暂停…」然后轮询状态。

    停下后状态是 PAUSED，进度保留。下次点「重新扫描」会接着走。
    """
    cfg = load_config()
    try:
        return jobq.pause_job(cfg["db"], job_id)
    except jobq.JobError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/jobs/{job_id}/cancel")
def api_cancel_job(job_id: int) -> dict[str, Any]:
    """取消一个任务。

    正在跑的 → 写标记，worker 在下一个提交点停下来，状态变 CANCELED。
    还没开始的 → 直接标 CANCELED。

    ⚠️ 已入库的那部分数据**保留** —— 已经扫过的文件是真的扫过了。
    「取消」的语义是「这次任务不再继续」，不是「把已扫的删掉」。
    """
    cfg = load_config()
    try:
        return jobq.cancel_job(cfg["db"], job_id)
    except jobq.JobError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/jobs/{job_id}/resume")
def api_resume_job(job_id: int) -> dict[str, Any]:
    """继续一个暂停的任务。

    扫描本来就是增量的 —— 已入库且没变的文件会被直接跳过，
    所以「继续」不用记「扫到哪个文件」，再扫一遍就自动接着走。
    """
    cfg = load_config()
    try:
        return jobq.resume_job(cfg["db"], job_id)
    except jobq.JobError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# ---------- 搜索 ----------

def _as_text(value: Any, default: str = "") -> str:
    """把参数转成纯文本（拿不到就用默认值）。

    ⚠️ **FastAPI 的 `Query(...)` 默认值不是一个 str** ——
       是个 FieldInfo 对象。走 HTTP 时框架会把它换成真值；
       但**直接调这个函数**（测试里有几处这么干）拿到的就是那个对象，
       拿它 .split() 直接 AttributeError。

       ⚠️ 这个坑跟 `_as_int` 是同一个：
       加了 `dir` / `ext` 两个筛选参数之后，
       `api.api_search_person(...)` 没传 → 炸在 `_split_csv(dir)`。
    """
    if isinstance(value, str):
        return value
    return default


def _as_bool(value: Any, default: bool = False) -> bool:
    """把参数转成 bool。

    ⚠️ 同样的坑，但更阴险：`Query(False)` 是**真值**（FieldInfo 没定义
       `__bool__`）→ 不转的话，「不限拍摄日期」会被当成「含未标注日期」，
       **结果悄悄多了一批**。所以这里必须转。
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    if isinstance(value, int):
        return bool(value)
    return default


def _split_csv(raw: Optional[str]) -> tuple[str, ...]:
    """把逗号分隔的查询参数拆成元组（去空白、丢空串、去重、保持顺序）。"""
    if not raw:
        return ()
    seen: list[str] = []
    for piece in raw.split(","):
        v = piece.strip()
        if v and v not in seen:
            seen.append(v)
    return tuple(seen)


def _parse_filters(*, dir: Optional[str], ext: Optional[str], tag: Optional[str],
                   size_min: Optional[int], size_max: Optional[int],
                   date_from: Optional[str], date_to: Optional[str],
                   shot_from: Optional[str], shot_to: Optional[str],
                   shot_undated: bool) -> Filters:
    """把筛选查询参数转成 Filters 对象。

    ⚠️ **一处实现，多处调用** —— /api/search、/api/duplicates、
    /api/empty-assets 用的是**同一套**筛选语义。
    抽出来之前是抄了三遍：改一边忘了另一边，筛选行为就不一致了。

    日期格式不对要抛 400（不是静悄悄地返回空结果）——
    用户输入 "2026-13-45" 时应该告诉他，而不是显示「没找到」。
    """
    try:
        return Filters(
            dirs=_split_csv(_as_text(dir)),
            exts=_split_csv(_as_text(ext)),
            tags=_split_csv(_as_text(tag)),
            size_min=_as_int(size_min, None),
            size_max=_as_int(size_max, None),
            date_from=parse_date(_as_text(date_from)) if date_from else None,
            date_to=parse_date(_as_text(date_to), end_of_day=True) if date_to else None,
            shot_from=parse_shot_date(_as_text(shot_from)) if shot_from else None,
            shot_to=parse_shot_date(_as_text(shot_to)) if shot_to else None,
            shot_undated=_as_bool(shot_undated),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/search", response_model=SearchResponse)
def api_search(
    q: str = Query("", description="搜索关键词，支持中文。留空 = 只按筛选条件浏览"),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    db: Optional[str] = Query(None),
    # ---- 阶段5.3：筛选维度 ----
    dir: Optional[str] = Query(None, description="按目录筛（相对 root 的路径前缀），逗号分隔多个"),
    ext: Optional[str] = Query(None, description="按扩展名筛（jpg/png/mp4），逗号分隔多个"),
    tag: Optional[str] = Query(None, description="按标签筛，逗号分隔多个"),
    size_min: Optional[int] = Query(None, ge=0, description="文件大小下限（字节）"),
    size_max: Optional[int] = Query(None, ge=0, description="文件大小上限（字节）"),
    date_from: Optional[str] = Query(None, description="修改时间下限，YYYY-MM-DD"),
    date_to: Optional[str] = Query(None, description="修改时间上限，YYYY-MM-DD（含当天）"),
    # ---- 阶段5.4：按拍摄日期筛 ----
    shot_from: Optional[str] = Query(None, description="拍摄日期下限，YYYY-MM-DD"),
    shot_to: Optional[str] = Query(None, description="拍摄日期上限，YYYY-MM-DD（含当天）"),
    shot_undated: bool = Query(False, description="只看认不出拍摄日期的素材"),
    sort: str = Query("relevance",
                      description="排序：relevance/mtime_desc/mtime_asc/size_desc/size_asc/"
                                  "shot_desc/shot_asc"),
) -> SearchResponse:
    """搜索 + 筛选。

    **q 可以留空** —— 留空就变成「浏览模式」：不查全文索引，
    直接按筛选条件列出素材。这样「这个月拍的 jpg，超过 5MB」
    这种条件不需要先想出一个关键词。
    """
    if sort not in SORTS:
        raise HTTPException(status_code=400, detail=f"bad sort: {sort}")

    f = _parse_filters(
        dir=dir, ext=ext, tag=tag, size_min=size_min, size_max=size_max,
        date_from=date_from, date_to=date_to,
        shot_from=shot_from, shot_to=shot_to, shot_undated=shot_undated)

    db_path = str(resolve_dir(db)) if db else load_config()["db"]
    con = connect(db_path)
    try:
        try:
            rows = search(con, q, filters=f, sort=sort, limit=limit, offset=offset)
            total = search_count(con, q, filters=f)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        # 阶段20：哪些命中打了「审核敏感」—— 只取个集合，不改排序、不排掉。
        sensitive = manual_tagged_ids(con)
    finally:
        con.close()
    hits = [
        SearchHit(
            path=r["path"],
            sha256=r["sha256"],
            size_bytes=r["size_bytes"],
            score=float(r["score"]),
            has_thumb=bool(r["thumb_path"]),
            mtime=float(r["mtime"] or 0),
            shot_date=r["shot_date"],
            is_video=videoframe.is_video(r["path"]),
            sensitive=int(r["asset_id"]) in sensitive,
        )
        for r in rows
    ]
    return SearchResponse(query=q, count=len(hits), hits=hits, total=total,
                          filters=f.as_dict(), sort=sort)


# ---------- 阶段11：搜「视频里说的某句话」 ----------

@app.get("/api/search-content", response_model=ContentSearchResponse)
def api_search_content(
    q: str = Query("", description="搜索关键词（一句话里说过的内容），支持中文"),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    db: Optional[str] = Query(None),
    by_asset: bool = Query(False,
                           description="true=按素材聚合（一个素材说三次只出一行，"
                                       "带命中次数）；false=按句子（每句话一行）"),
    # ---- 阶段29：跟 /api/search 一模一样的筛选维度 ----
    dir: Optional[str] = Query(None, description="按目录筛（相对 root 的路径前缀），逗号分隔多个"),
    ext: Optional[str] = Query(None, description="按扩展名筛，逗号分隔多个"),
    tag: Optional[str] = Query(None, description="按标签筛，逗号分隔多个"),
    size_min: Optional[int] = Query(None, ge=0, description="文件大小下限（字节）"),
    size_max: Optional[int] = Query(None, ge=0, description="文件大小上限（字节）"),
    date_from: Optional[str] = Query(None, description="修改时间下限，YYYY-MM-DD"),
    date_to: Optional[str] = Query(None, description="修改时间上限，YYYY-MM-DD（含当天）"),
    shot_from: Optional[str] = Query(None, description="拍摄时间下限，YYYY-MM-DD"),
    shot_to: Optional[str] = Query(None, description="拍摄时间上限，YYYY-MM-DD（含当天）"),
    shot_undated: bool = Query(False, description="只看认不出拍摄日期的素材"),
    sort: str = Query("relevance",
                      description="排序：relevance/mtime_desc/mtime_asc/"
                                  "shot_desc/shot_asc/size_desc/size_asc"),
) -> ContentSearchResponse:
    """搜「视频里说了一句什么」。

    和 /api/search 的区别：
        /api/search         搜**文件名**里有没有这个词
        /api/search-content 搜**说出来的话**里有没有这个词

    返回的每条都带**在第几秒**（start_ms / hit_word_start_ms）。
    前端拿它显示「第几分几秒」，点一下能让播放器跳过去。

    ⚠️ **阶段29 加了筛选维度** —— 顶栏的「筛选」是两个板块共用的，
       「搜说过的内容」也是「搜台词」板块里的一个模式，
       之前它一个筛选都不接（阶段12 写的时候就那样），
       用户设了目录条件会以为坏了。
       筛选片段用 mini_media_db.filter_sql() —— 跟 /api/search、
       /api/empty-assets **同一份** SQL 生成器（阶段16 的规矩：
       三处共用一套筛选语义，改一处漏一处就不一致了）。
    """
    db_path = str(resolve_dir(db)) if db else load_config()["db"]
    f = _parse_filters(
        dir=dir, ext=ext, tag=tag, size_min=size_min, size_max=size_max,
        date_from=date_from, date_to=date_to,
        shot_from=shot_from, shot_to=shot_to, shot_undated=shot_undated)
    where_extra, params_extra = filter_sql(f)
    con = connect(db_path)
    try:
        rows = (tx.search_content_assets(
                    con, q, limit=limit, offset=offset,
                    where_extra=where_extra, params_extra=params_extra, sort=sort)
                if by_asset else
                tx.search_content(con, q, limit=limit, offset=offset,
                                  where_extra=where_extra,
                                  params_extra=params_extra, sort=sort))
        # ⚠️ total 和 asset_count **也要跟着筛** ——
        #    不筛的话界面上「找到 N 个文件」会跟实际列出来的对不上。
        total = tx.search_content_count(con, q, where_extra=where_extra,
                                        params_extra=params_extra)
        asset_count = len({r["asset_id"] for r in tx.search_content(
            con, q, limit=None, where_extra=where_extra,
            params_extra=params_extra, sort=sort)})
        # 阶段20：哪些命中打了「审核敏感」。
        sensitive = manual_tagged_ids(con)
    finally:
        con.close()

    hits = []
    for r in rows:
        hw = r.get("hit_word")
        hits.append(ContentHit(
            asset_id=r["asset_id"],
            path=r["path"],
            sha256=r.get("sha256", ""),
            size_bytes=r.get("size_bytes", 0),
            mtime=float(r.get("mtime") or 0),
            shot_date=r.get("shot_date"),
            start_ms=int(r["start_ms"]),
            end_ms=int(r["end_ms"]),
            text=r["text"],
            hit_word=hw["word"] if hw else None,
            hit_word_start_ms=int(hw["start_ms"]) if hw else None,
            hit_count=int(r.get("hit_count", 1)),
            prev_text=r.get("prev_text") or "",
            next_text=r.get("next_text") or "",
            prev_texts=list(r.get("prev_texts") or []),
            next_texts=list(r.get("next_texts") or []),
            frame_idx=r.get("frame_idx"),
            # 阶段53：跳到上一句开头（听整句用）
            prev_start_ms=r.get("prev_start_ms"),
            jump_ms=r.get("jump_ms"),
            jump_frame_idx=r.get("jump_frame_idx"),
            sensitive=int(r["asset_id"]) in sensitive,
        ))
    return ContentSearchResponse(query=q, count=len(hits), hits=hits,
                                  total=total, asset_count=asset_count)


# ---------- 阶段31：搜索历史 ----------

class SearchHistoryItem(BaseModel):
    query: str
    hits: int = 1                 # 这个词搜过几次
    last_used_at: float = 0.0


class SearchHistoryResponse(BaseModel):
    items: list[SearchHistoryItem]      # 最近搜过的
    frequent: list[SearchHistoryItem]    # 搜得最多的
    total: int = 0                      # 一共搜过多少个不同的词


@app.post("/api/search-history")
def api_record_search(q: str = Query("", description="这次搜的词"),
                      mode: str = Query("name",
                                        description="name/content=搜台词那两个功能；vision_file/vision_person/vision_scene=看画面那三个功能"),
                      db: Optional[str] = Query(None)) -> dict[str, Any]:
    """记一次搜索（阶段31/32）。

    存在**当前项目**的库里 → 换个项目就是另一份历史。
    空搜索不记。

    ⚠️ mode 决定这条记录算在**哪一份**历史里（阶段32）——
       「搜文件名」和「搜说过的内容」各记各的。
    """
    db_path = str(resolve_dir(db)) if db else load_config()["db"]
    con = connect(db_path)
    try:
        record_search(con, q, mode)
        con.commit()
    finally:
        con.close()
    return {"ok": True}


@app.delete("/api/search-history")
def api_delete_search(q: str = Query("", description="要删掉的词"),
                      mode: str = Query("name",
                                        description="name/content=搜台词那两个功能；vision_file/vision_person/vision_scene=看画面那三个功能"),
                      db: Optional[str] = Query(None)) -> dict[str, Any]:
    """删掉一条搜索记录（阶段32）。

    用户不想留某条记录 → 每行右边给个「×」。
    """
    db_path = str(resolve_dir(db)) if db else load_config()["db"]
    con = connect(db_path)
    try:
        ok = delete_search(con, q, mode)
        con.commit()
    finally:
        con.close()
    return {"ok": True, "deleted": ok}


@app.get("/api/search-history", response_model=SearchHistoryResponse)
def api_search_history(limit: int = Query(10, ge=0,
                                          description="最多取几条最近搜过的；0 = 全部"),
                       mode: str = Query("name",
                                         description="name/content=搜台词那两个功能；vision_file/vision_person/vision_scene=看画面那三个功能"),
                       db: Optional[str] = Query(None)) -> SearchHistoryResponse:
    """取搜索历史（阶段31/32）。

    limit=10 → 搜索框下面那个下拉（最近搜过 10 条 + 常用几条）。
    limit=0  → 全部（「查看所有搜索历史」那个面板）。

    ⚠️ **只返回这个 mode 的**（阶段32）——
       两个模式的历史分开，不混着返回。
    """
    db_path = str(resolve_dir(db)) if db else load_config()["db"]
    con = connect(db_path)
    try:
        data = search_history(con, limit=limit, mode=mode)
    finally:
        con.close()
    return SearchHistoryResponse(
        items=[SearchHistoryItem(**it) for it in data["items"]],
        frequent=[SearchHistoryItem(**it) for it in data["frequent"]],
        total=data["total"],
    )


@app.get("/api/asr/estimate", response_model=AsrEstimateResponse)
def api_asr_estimate(db: Optional[str] = Query(None),
                     force: bool = Query(False)) -> AsrEstimateResponse:
    """阶段25：点「开始转写」之前先估一下 —— 要多少空间、大概跑多久。

    纯查询：查元数据表（素材、帧集、转写记录、任务）+ 一次磁盘剩余空间查询，
    **不读任何素材文件**。

    「要转写几个」跟 POST /api/asr 用的是同一个 `asr_pipeline.plan()`，
    所以预估里的数跟真正提交时后端算出来的数是一致的。
    """
    cfg = load_config()
    db_path = str(resolve_dir(db)) if db else cfg["db"]
    con = connect(db_path)
    try:
        return AsrEstimateResponse(**asre.estimate(con, db_path, force=bool(force)))
    finally:
        con.close()


@app.post("/api/asr", response_model=AsrResponse)
def api_asr(req: AsrRequest) -> AsrResponse:
    """提交语音转写任务。

    默认异步：立刻返回 job_id，转写在后台跑，
    前端轮询 /api/jobs/{id} 看进度。

    **转写很慢**（1000 个视频约 8 小时），所以必须异步：
    同步做的话整个 API 会卡住 8 小时。

    没装 AI 环境（MLX venv）的话会直接报错并说明怎么装 ——
    不能建了任务然后在后台失败，那样用户查不到原因。
    """
    cfg = load_config()
    root = resolve_dir(req.root) if req.root else Path(cfg["root"])
    db = str(resolve_dir(req.db)) if req.db else cfg["db"]
    if not root.is_dir():
        raise HTTPException(status_code=400, detail=f"目录不存在: {root}")

    if not asrp.ai_env_available():
        raise HTTPException(
            status_code=503,
            detail=("找不到 AI 环境（MLX venv），转写跑不了。"
                    "装法见 README 的「语音转写」一节，"
                    "或设 MINIMEDIA_AI_ENV 环境变量指向它。"))

    # ⚠️ 阶段37：只复用**同一种**任务（转写复用转写）。
    #    以前不区分种类 —— 「看画面」那三个任务在排队的时候点「开始转写」，
    #    转写请求会拿回**检测那个任务**，前端接着去轮询它：
    #    进度条显示的是检测的进度，转写根本没开始。
    #    现在：别的种类各自建任务、排队跑（worker 本来就是串行的）。
    active = jobq.find_active_job(cfg["db"], str(root), kind="asr")
    if active is not None:
        return AsrResponse(root=str(root), job_id=active["job_id"],
                           status=active["status"], reused=True,
                           force=bool(req.force), total=0)

    con = connect(db)
    try:
        total = len(asrp.plan(con, force=bool(req.force)))
        assets = count_assets(con)
    finally:
        con.close()

    created = jobq.create_job(cfg["db"], str(root), db,
                              idem_key=req.idem_key, force=bool(req.force),
                              kind="asr", asr=True)
    jobq.worker.start()
    return AsrResponse(root=str(root), job_id=created["job_id"],
                       status=created["status"], reused=bool(created.get("reused")),
                       force=bool(req.force), total=total,
                       ai_env_ready=True, assets=assets)


class VisionRequest(BaseModel):
    root: Optional[str] = Field(default=None, description="素材根目录，默认用配置里的")
    db: Optional[str] = Field(default=None, description="数据库文件路径")
    idem_key: Optional[str] = Field(default=None, description="幂等键")
    force: bool = Field(default=False, description="全部重跑（无视已有检测结果）")
    classes: list[str] = Field(default_factory=list,
                               description="要检测的类别，默认只检 person（判空镜用）")
    conf: float = Field(default=0.25, description="置信度阈值")


class VisionResponse(BaseModel):
    root: str
    job_id: Optional[int] = None
    status: str = "PENDING"
    reused: bool = False
    force: bool = False
    total: int = 0
    # 视觉 venv 在不在。没装的话前端该提示用户，而不是让任务在后台失败。
    vision_env_ready: bool = True
    classes: list[str] = []
    # ⚠️ 阶段44：库里一共几个素材（区分「都做完了」和「库里是空的」）。
    assets: int = 0
    # ⚠️ 阶段44：其中**有帧集**的有几个。
    #    检测 / 向量 / 人脸都跑在帧集上 —— 没有帧集就「没东西可做」，
    #    但那不是「都做完了」，该说的是「还没抽帧」。
    frames: int = 0


@app.post("/api/vision", response_model=VisionResponse)
def api_vision(req: VisionRequest) -> VisionResponse:
    """提交视觉检测任务（阶段15：找出空镜）。

    跟 /api/asr 一个套路：异步任务 + 轮询进度。
    检测 348 个视频约 12 分钟（CPU），所以必须异步。

    ��测的是**已有帧集**里的帧（阶段10 抽好的），不重新抽帧。
    """
    cfg = load_config()
    root = resolve_dir(req.root) if req.root else Path(cfg["root"])
    db = str(resolve_dir(req.db)) if req.db else cfg["db"]
    if not root.is_dir():
        raise HTTPException(status_code=400, detail=f"目录不存在: {root}")

    if not vpipe.vision_env_ready():
        raise HTTPException(
            status_code=503,
            detail=("找不到视觉环境（vision venv），跑不了检测。"
                    "装法：python3.12 -m venv "
                    "~/Library/Application\u0020Support/MiniMedia/vision_env "
                    "那个 venv 里 pip install ultralytics open_clip_torch"))

    classes = list(req.classes or vis.DETECT_CLASSES)
    con = connect(db)
    try:
        vis.ensure_visual_schema(con)
        total = len(vpipe.plan(con, force=bool(req.force)))
        assets = count_assets(con)
        # 有帧集的视频数（检测跑在帧上）—— 用来分辨
        # 「都检测完了」和「还没抽帧，所以没东西可检测」。
        frames = len(vpipe.plan(con, force=True))
    finally:
        con.close()

    created = jobq.create_job(cfg["db"], str(root), db,
                              idem_key=req.idem_key, force=bool(req.force),
                              kind="vision", vision=True)
    jobq.worker.start()
    return VisionResponse(root=str(root), job_id=created["job_id"],
                          status=created["status"],
                          reused=bool(created.get("reused")),
                          force=bool(req.force), total=total,
                          vision_env_ready=True, classes=classes, assets=assets,
                          frames=frames)


@app.get("/api/vision-health")
def api_vision_health(db: Optional[str] = Query(None)) -> dict[str, Any]:
    """视觉索引的健康状况 + 项目级进度（跟 /api/transcript-health 一个套路）。"""
    db_path = str(resolve_dir(db)) if db else load_config()["db"]
    con = connect(db_path)
    try:
        vis.ensure_visual_schema(con)
        return vis.visual_health(con)
    finally:
        con.close()


# ---------- 阶段19：视觉向量（SigLIP） ----------

class VectorRequest(BaseModel):
    root: Optional[str] = Field(default=None, description="素材根目录，默认用配置里的")
    db: Optional[str] = Field(default=None, description="数据库文件路径")
    idem_key: Optional[str] = Field(default=None, description="幂等键")
    force: bool = Field(default=False, description="全部重算（无视已有向量）")


class VectorResponse(BaseModel):
    root: str
    job_id: Optional[int] = None
    status: str = "PENDING"
    reused: bool = False
    force: bool = False
    total: int = 0
    vision_env_ready: bool = True
    # ⚠️ 阶段44：库里一共几个素材（区分「都做完了」和「库里是空的」）。
    assets: int = 0
    # ⚠️ 阶段44：其中**有帧集**的有几个。
    #    检测 / 向量 / 人脸都跑在帧集上 —— 没有帧集就「没东西可做」，
    #    但那不是「都做完了」，该说的是「还没抽帧」。
    frames: int = 0


class SceneHit(BaseModel):
    """一条「画面命中」。"""
    asset_id: int
    path: str
    sha256: str = ""
    size_bytes: int = 0
    mtime: float = 0.0
    shot_date: Optional[str] = None
    is_video: bool = False
    # 相似度（余弦，-1 ~ 1）。越大越像。
    score: float = 0.0
    # 命中的帧在视频里的第几帧、几秒。
    frame_idx: int = 0
    frame_t: Optional[float] = None
    # 这个素材一共命中了几帧。
    hits: int = 1
    # 阶段20：打了「审核敏感」人工标签。
    # ⚠️ 照常返回、照常排序 —— 770 是「4月21号某场戏后街」当天的戏份，
    #    藏掉就找不到了。给这个字段是为了让**程序**能跳过
    #    （AI 读 JSON 就能过滤），比 CLAUDE.md 的文字约定可靠。
    sensitive: bool = False


class SceneSearchResponse(BaseModel):
    query: str
    count: int
    hits: list[SceneHit]
    # 命中的素材数（比 count 小 —— 一个素材可能命中多帧）。
    asset_count: int = 0
    # 库里一共算过多少向量（前端显示「已索引 N 个画面」）。
    indexed: int = 0
    # ⚠️ 阶段51：**一共**命中多少个素材（不受分页影响）。
    #    前端要靠它算页数 —— 跟 /api/search 的 total 一个道理。
    total: int = 0


@app.post("/api/vector", response_model=VectorResponse)
def api_vector(req: VectorRequest) -> VectorResponse:
    """提交视觉向量任务（阶段19：给每一帧算 SigLIP 向量）。

    跟 /api/vision 一个套路：异步任务 + 轮询进度。
    17894 帧约 27 分钟（MPS 编码 91ms/帧），所以必须异步。

    算的是**已有帧集**里的帧（阶段10 抽好的），不重新抽帧。
    """
    cfg = load_config()
    root = resolve_dir(req.root) if req.root else Path(cfg["root"])
    db = str(resolve_dir(req.db)) if req.db else cfg["db"]
    if not root.is_dir():
        raise HTTPException(status_code=400, detail=f"目录不存在: {root}")

    if not vpvec.vision_env_ready():
        raise HTTPException(
            status_code=503,
            detail=("找不到视觉环境（vision venv），跑不了向量。"
                    "装法：python3.12 -m venv "
                    "~/Library/Application Support/MiniMedia/vision_env "
                    "那个 venv 里 pip install torch open_clip_torch"))

    con = connect(db)
    try:
        vec.ensure_vector_schema(con)
        todo = len(vpvec.plan(con, force=bool(req.force)))
        # 整个项目里有多少个视频有帧集（= 进度条的分母）。
        universe = len(vpvec.plan(con, force=True))
        assets = count_assets(con)
        frames = universe          # plan(force=True) = 有帧集的视频数
    finally:
        con.close()

    created = jobq.create_job(cfg["db"], str(root), db,
                              idem_key=req.idem_key, force=bool(req.force),
                              kind="vector", vector=True)
    # ⚠️ 立刻把「一共要算多少个」写进 jobs 行 ——
    #    worker 是串行的，排队中的任务在 jobs 表里计数器全是 0，
    #    前端会显示「已算 0 / 0 个视频」（实测踩过：
    #    视觉检测跑了 21 分钟，排在后面的向量任务一直显示 0/0）。
    jobq.seed_vector_progress(cfg["db"], created["job_id"],
                               total=universe, done=max(0, universe - todo))
    jobq.worker.start()
    return VectorResponse(root=str(root), job_id=created["job_id"],
                          status=created["status"],
                          reused=bool(created.get("reused")),
                          force=bool(req.force), total=todo,
                          vision_env_ready=True, assets=assets, frames=frames)


@app.get("/api/vector-health")
def api_vector_health(db: Optional[str] = Query(None)) -> dict[str, Any]:
    """向量索引的健康状况。"""
    db_path = str(resolve_dir(db)) if db else load_config()["db"]
    con = connect(db_path)
    try:
        vec.ensure_vector_schema(con)
        return vec.vector_health(con)
    finally:
        con.close()


# ══════════════ 阶段21：人脸（按人物筛选） ══════════════


class FaceRequest(BaseModel):
    root: Optional[str] = Field(default=None, description="素材根目录，默认用配置里的")
    db: Optional[str] = Field(default=None, description="数据库文件路径")
    idem_key: Optional[str] = Field(default=None, description="幂等键")
    force: bool = Field(default=False, description="全部重认（无视已有记录）")


class FaceResponse(BaseModel):
    root: str
    job_id: Optional[int] = None
    status: str = "PENDING"
    reused: bool = False
    force: bool = False
    total: int = 0
    face_env_ready: bool = True
    # ⚠️ 阶段44：库里一共几个素材（区分「都做完了」和「库里是空的」）。
    assets: int = 0
    # ⚠️ 阶段44：其中**有帧集**的有几个。
    #    检测 / 向量 / 人脸都跑在帧集上 —— 没有帧集就「没东西可做」，
    #    但那不是「都做完了」，该说的是「还没抽帧」。
    frames: int = 0


class PeopleCluster(BaseModel):
    """一个簇（= 一个还没起名 / 起了名的人）。"""
    id: int
    label: str = ""
    faces: int = 0
    assets: int = 0
    dirs: list[dict[str, Any]] = Field(default_factory=list)
    samples: list[dict[str, Any]] = Field(default_factory=list)


class PeopleResponse(BaseModel):
    clusters: list[PeopleCluster] = Field(default_factory=list)
    total: int = 0
    named: int = 0
    threshold: Optional[float] = None
    faces: int = 0
    clustered: bool = False
    # 还没归类的脸（归类跑到一半 / 还没跑）。> 0 时界面会提示「归类还没跑完」。
    unclustered: int = 0


class PeopleUpdateRequest(BaseModel):
    db: Optional[str] = None
    # {簇号: 名字}。只改这些簇，别的簇不动。
    labels: dict[str, str] = Field(default_factory=dict)
    # 把这些簇并进第一个（界面上的「合并所选」）。
    merge: list[int] = Field(default_factory=list)


class FaceClusterRequest(BaseModel):
    db: Optional[str] = None
    threshold: Optional[float] = Field(
        default=None, description="判定「同一个人」的余弦相似度下限（默认 0.30）")


class PersonHit(BaseModel):
    """一条「某人出镜」的素材。"""
    asset_id: int
    path: str
    sha256: str = ""
    size_bytes: int = 0
    mtime: float = 0.0
    shot_date: Optional[str] = None
    is_video: bool = True
    hits: int = 0
    frames: list[dict[str, Any]] = Field(default_factory=list)
    # ⚠️ 阶段58：**真实的**脸数。
    # ⚠️ `frames` 是**去重过的帧**（同一帧里的两张脸只算一帧）——
    #    所以 frames 的长度**不是**脸数。界面上写「N 张脸」要用这个。
    faces: int = 0
    sensitive: bool = False


class PersonSearchResponse(BaseModel):
    query: str = ""
    cluster_ids: list[int] = Field(default_factory=list)
    # 阶段21b：按参考人物查（多个人 = 都出镜）；other=true = 「其他」组
    person_ids: list[int] = Field(default_factory=list)
    other: bool = False
    count: int = 0
    hits: list[PersonHit] = Field(default_factory=list)
    # ⚠️ 阶段51：**一共**命中多少个素材（不受分页影响）。
    #    前端要靠它算页数 —— 跟 /api/search 的 total 一个道理。
    total: int = 0


def _person_hits(con, raw: list[dict[str, Any]]) -> list[PersonHit]:
    """把「素材 + 命中帧列表」拼成界面要的结构（带出镜时刻和 sensitive 徽标）。"""
    times = fcs.frame_times(con, {h["asset_id"] for h in raw})
    sensitive = manual_tagged_ids(con)
    out: list[PersonHit] = []
    for h in raw:
        info = con.execute(
            "SELECT path, sha256, size_bytes, mtime, shot_date FROM assets "
            "WHERE asset_id=?", (h["asset_id"],)).fetchone()
        if info is None:
            continue
        frames = []
        seen = set()
        for fidx, _face_idx, conf in h["frames"]:
            if fidx in seen:
                continue
            seen.add(fidx)
            frames.append({"frame_idx": fidx,
                           "t": times.get((h["asset_id"], fidx)),
                           "conf": round(conf, 3)})
        out.append(PersonHit(
            asset_id=h["asset_id"], path=info["path"],
            sha256=info["sha256"] or "", size_bytes=info["size_bytes"],
            mtime=float(info["mtime"] or 0), shot_date=info["shot_date"],
            is_video=videoframe.is_video(info["path"]),
            hits=h["hits"], frames=frames,
            faces=int(h.get("faces") or len(h["frames"])),
            # 阶段20 的规矩：只标记，不排掉、不改排序。
            sensitive=int(h["asset_id"]) in sensitive))
    return out


def _data_dir_of(db_path: str) -> Path:
    """people.json 放哪儿：跟库文件一个目录（数据目录）。

    ⚠️ 不从配置里读 `data_dir` —— 接口允许用 `db` 参数查别的库，
    那个库的 people.json 得跟那个库走。
    """
    return Path(db_path).resolve().parent


def _people_payload(con, data_dir: Path) -> PeopleResponse:
    """people.json + 库里的统计，拼成前端要的结构。"""
    fcs.ensure_face_schema(con)
    data = fcs.load_people(data_dir)
    clusters = [PeopleCluster(**{k: v for k, v in c.items()
                                if k in PeopleCluster.model_fields})
                for c in data.get("clusters", [])]
    h = fcs.face_health(con)
    info = fcs.cluster_info(con)
    return PeopleResponse(
        clusters=clusters, total=len(clusters),
        named=sum(1 for c in clusters if c.label),
        threshold=(info or {}).get("threshold") or
        (data.get("thresholds") or {}).get("face"),
        faces=h["faces"], clustered=info is not None,
        unclustered=h.get("unclustered", 0))


@app.post("/api/face", response_model=FaceResponse)
def api_face(req: FaceRequest) -> FaceResponse:
    """提交人脸识别任务（阶段21：SCRFD 检测 + ArcFace 嵌入）。

    跟 /api/vector 一个套路：异步任务 + 轮询进度。全库约 70 分钟。
    认的是**已有帧集**里的帧，不重新抽帧。
    """
    cfg = load_config()
    root = resolve_dir(req.root) if req.root else Path(cfg["root"])
    db = str(resolve_dir(req.db)) if req.db else cfg["db"]
    if not root.is_dir():
        raise HTTPException(status_code=400, detail=f"目录不存在: {root}")

    if not fpipe.face_env_ready():
        raise HTTPException(
            status_code=503,
            detail=("找不到人脸环境（face venv），跑不了人脸识别。"
                    "装法：python3.12 -m venv "
                    "~/Library/Application Support/MiniMedia/face_env "
                    "那个 venv 里 pip install onnxruntime numpy opencv-python-headless"))

    con = connect(db)
    try:
        fcs.ensure_face_schema(con)
        sig = fcs.params_signature(fpipe.DEFAULT_DET_SIZE, fpipe.DEFAULT_CONF,
                                  fpipe.DEFAULT_MIN_FACE)
        todo = len(fpipe.plan(con, force=bool(req.force), params=sig))
        universe = len(fpipe.plan(con, force=True))      # 进度条的分母
        faces_now = fcs.face_health(con).get("faces", 0)
        assets = count_assets(con)
        frames = universe          # plan(force=True) = 有帧集的视频数
    finally:
        con.close()

    created = jobq.create_job(cfg["db"], str(root), db,
                              idem_key=req.idem_key, force=bool(req.force),
                              kind="face", face=True)
    # ⚠️ 立刻把「一共要认多少个」写进 jobs 行 —— 排队中的任务在 jobs 表里
    #    计数器全是 0，前端会显示「已识别 0 / 0 个视频」（阶段19b 踩过）。
    jobq.seed_face_progress(cfg["db"], created["job_id"], total=universe,
                            done=max(0, universe - todo), faces=faces_now)
    jobq.worker.start()
    return FaceResponse(root=str(root), job_id=created["job_id"],
                        status=created["status"],
                        reused=bool(created.get("reused")),
                        force=bool(req.force), total=todo, face_env_ready=True,
                        assets=assets, frames=frames)


@app.get("/api/face-health")
def api_face_health(db: Optional[str] = Query(None)) -> dict[str, Any]:
    """人脸库的健康状况。"""
    db_path = str(resolve_dir(db)) if db else load_config()["db"]
    con = connect(db_path)
    try:
        fcs.ensure_face_schema(con)
        h = fcs.face_health(con)
        data = fcs.load_people(_data_dir_of(db_path))
        h["named"] = sum(1 for c in data.get("clusters", []) if c.get("label"))
        h["face_env_ready"] = fpipe.face_env_ready()
        return h
    finally:
        con.close()


@app.post("/api/face-cluster", response_model=PeopleResponse)
def api_face_cluster(req: FaceClusterRequest) -> PeopleResponse:
    """重新聚类（把脸归成「同一个人」的簇），并导出 people.json。

    ⚠️ **已有的名字不会丢**：簇号没变就沿用，变了按成员重叠搬。
    聚类是秒级的，所以不放进任务系统 —— 点一下直接跑完。
    """
    db_path = str(resolve_dir(req.db)) if req.db else load_config()["db"]
    data_dir = _data_dir_of(db_path)
    con = connect(db_path)
    try:
        fcs.ensure_face_schema(con)
        th = (req.threshold if req.threshold is not None
              else fcs.DEFAULT_FACE_THRESHOLD)
        before = fcs.cluster_members(con)
        fcs.cluster_faces(con, threshold=th)
        after = fcs.cluster_members(con)
        people = fcs.load_people(data_dir)
        if before:
            people = fcs.remap_labels(before, after, people)
        people = fcs.build_people(con, threshold=th, old=people)
        fcs.save_people(data_dir, people)
        return _people_payload(con, data_dir)
    finally:
        con.close()


@app.get("/api/people", response_model=PeopleResponse)
def api_people(db: Optional[str] = Query(None)) -> PeopleResponse:
    """簇列表（含名字、代表帧、素材数、出现在哪些目录）。"""
    db_path = str(resolve_dir(db)) if db else load_config()["db"]
    con = connect(db_path)
    try:
        return _people_payload(con, _data_dir_of(db_path))
    finally:
        con.close()


@app.post("/api/people", response_model=PeopleResponse)
def api_people_update(req: PeopleUpdateRequest) -> PeopleResponse:
    """给簇起名 / 合并簇。写回 people.json（名字的唯一真相源）。"""
    db_path = str(resolve_dir(req.db)) if req.db else load_config()["db"]
    data_dir = _data_dir_of(db_path)
    con = connect(db_path)
    try:
        fcs.ensure_face_schema(con)
        if req.merge:
            fcs.merge_clusters(con, data_dir, into=int(req.merge[0]),
                               others=req.merge[1:])
        if req.labels:
            fcs.set_labels(data_dir, {int(k): v for k, v in req.labels.items()})
        return _people_payload(con, data_dir)
    finally:
        con.close()


# ⚠️ 阶段51：分页用的两个小工具。
#
#    `_ALL_ROWS` = 「要**全部**结果」的意思。
#    people_refs.person_assets / faces.cluster_assets / people_refs.other_assets
#    这三个函数都是「先把结果**全量**算出来，最后才切 limit」——
#    所以传一个大 limit 就等于拿到全量，
#    **总数顺手就有了**，不用改那三个共享函数（它们还有别的调用方）。
_ALL_ROWS = 10 ** 6


def _slice_page(rows: list, offset: int, limit: int) -> tuple[list, int]:
    """切一页出来。返回 (这一页, 总数)。

    ⚠️ 阶段51：以前这些接口只给「切好的那一页」，
       前端不知道一共多少 → 没法算页数 → 只能「显示完全」不了。
    """
    total = len(rows)
    return rows[offset:offset + limit], total


def _as_int(value: Any, default: int | None) -> int | None:
    """把参数转成 int（取不到就用默认值）。

    ⚠️ **FastAPI 的 `Query(...)` 默认值不是一个 int** ——
       是个 FieldInfo 对象。走 HTTP 时框架会把它换成真值；
       但**直接调这个函数**（测试里有几处这么干）拿到的就是那个对象，
       拿它做算术直接 TypeError。

       ⚠️ 这个坑踩过：加了 `offset` 参数之后，
       `api.api_search_person(...)` 没传 offset → 炸在 `offset + limit`。
    """
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


@app.get("/api/search-person", response_model=PersonSearchResponse)
def api_search_person(
    q: str = Query("", description="人名（参考人物的名字，或 people.json 里旧簇的名字）"),
    cluster: list[int] = Query(default=[], description="簇号，可重复"),
    person: list[int] = Query(default=[],
                              description="阶段21b：参考人物号，可重复（都出镜）"),
    other: bool = Query(False, description="阶段21b：true = 「其他」组"),
    other_cluster: Optional[int] = Query(
        None, description="阶段21b：「其他」里限定某个子簇"),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0, description="阶段51：跳过前 N 个（分页用）"),
    # ---- 阶段61：顶栏的「筛选」是三个功能共用的，「搜人物」也得能筛 ----
    dir: Optional[str] = Query(None, description="按目录筛（相对 root 的路径前缀），逗号分隔多个"),
    ext: Optional[str] = Query(None, description="按扩展名筛（jpg/png/mp4），逗号分隔多个"),
    db: Optional[str] = Query(None),
) -> PersonSearchResponse:
    """按人筛素材（素材级）。

    优先级：`other=true` > `person` > `q`（先找参考人物，再找旧簇的名字）> `cluster`。
    多个簇 / 多个人一起传 = 「这些人都出镜」的素材（AND）。

    ⚠️ 阶段51：加了**分页**（`limit` + `offset`）。
       以前 limit 上限 500，超出的**看不到** ——
       用户反馈「搜索结果没有显示完全」。现在总数照样给，只是分页取。

    ⚠️ 阶段61：支持**目录 / 扩展名筛选**。
       以前只有「搜文件名」和「搜说过的内容」认筛选，
       「搜人物」和「搜画面内容」不认 ——
       用户在「搜人物」里选了目录，结果却跑去了「搜文件名」。
       （那个是前端的锅：改筛选时写死了调「搜文件名」的加载器。）
    """
    db_path = str(resolve_dir(db)) if db else load_config()["db"]
    # ⚠️ 阶段51：直接调这个函数时 offset / limit 拿到的可能是 Query 对象
    #    （见 _as_int 的说明）—— 先规整成 int。
    limit = max(1, min(500, _as_int(limit, 50)))
    offset = max(0, _as_int(offset, 0))
    data_dir = _data_dir_of(db_path)
    # ⚠️ 阶段61：筛选片段（跟 /api/search 用**同一份** filter_sql，
    #    别处改了一边的规则，另一边就悄悄不一样了）。
    f = _parse_filters(dir=dir, ext=ext, tag=None, size_min=None, size_max=None,
                        date_from=None, date_to=None,
                        shot_from=None, shot_to=None, shot_undated=False)
    where_extra, params_extra = filter_sql(f)
    con = connect(db_path)
    try:
        prefs.ensure_schema(con)
        name = (q or "").strip()
        if other:
            raw = _slice_page(
                prefs.other_assets(con, cluster_id=other_cluster, limit=_ALL_ROWS,
                                   where_extra=where_extra,
                                   params_extra=params_extra),
                offset, limit)
            return PersonSearchResponse(query=name, other=True,
                                        count=len(raw[0]), total=raw[1],
                                        hits=_person_hits(con, raw[0]))

        person_ids = sorted({int(p) for p in person})
        cluster_ids = [int(c) for c in cluster]
        if name and not person_ids:
            pid = prefs.find_person(con, name)
            if pid is not None:
                person_ids = [pid]
            else:
                people = fcs.load_people(data_dir)
                cluster_ids += [int(c["id"]) for c in people.get("clusters", [])
                                if name == (c.get("label") or "")]
        if person_ids:
            raw = _slice_page(
                prefs.person_assets(con, person_ids, limit=_ALL_ROWS,
                                    where_extra=where_extra,
                                    params_extra=params_extra),
                offset, limit)
            return PersonSearchResponse(query=name, person_ids=person_ids,
                                        count=len(raw[0]), total=raw[1],
                                        hits=_person_hits(con, raw[0]))
        cluster_ids = sorted(set(cluster_ids))
        if not cluster_ids:
            return PersonSearchResponse(query=name)
        raw = _slice_page(
            fcs.cluster_assets(con, cluster_ids, limit=_ALL_ROWS),
            offset, limit)
        return PersonSearchResponse(query=name, cluster_ids=cluster_ids,
                                    count=len(raw[0]), total=raw[1],
                                    hits=_person_hits(con, raw[0]))
    finally:
        con.close()


# ══════════════ 阶段21b：参考人物（用户上传肖像照片） ══════════════


class PeopleRefCreate(BaseModel):
    name: str
    threshold: Optional[float] = None


class PeopleRefPatch(BaseModel):
    name: Optional[str] = None
    threshold: Optional[float] = None
    preset: Optional[str] = Field(
        default=None, description="阈值档位：rough / standard / fine。"
                                   "和 threshold 同时传时以 threshold 为准。")


class AssignClusterRequest(BaseModel):
    cluster_id: Optional[int] = Field(
        default=None, description="阶段21 的簇号；None = 「未归簇」（不让整堆归人）")


class AssignClustersRequest(BaseModel):
    cluster_ids: list[Optional[int]] = Field(
        default_factory=list,
        description="要归的簇号（可多选）；空列表 → 400")


class AssignAssetsRequest(BaseModel):
    """阶段58：进到簇里之后，按**素材**多选归类。"""
    asset_ids: list[int] = Field(
        default_factory=list,
        description="要归的素材号（可多选）；空列表 → 400")
    cluster_id: Optional[int] = Field(
        default=None,
        description="限定只归这个簇里的脸（同一个素材里别的簇不动）")


class PickFaceRequest(BaseModel):
    face_index: int = Field(description="选第几张脸（从 0 数）")


class RefAssignRequest(BaseModel):
    mode: str = Field(default="incremental",
                      description="incremental = 只动「其他」；full = 全部重算")
    person_ids: list[int] = Field(default_factory=list)


# 单张参考照片的大小上限。正常 1–8 MB；给 30 MB 是防「传错了一个视频」。
MAX_REF_PHOTO_BYTES = 30 * 1024 * 1024


def _ref_err(exc: Exception) -> HTTPException:
    return HTTPException(status_code=400, detail=str(exc))


@app.get("/api/people-refs")
def api_people_refs(db: Optional[str] = Query(None)) -> dict[str, Any]:
    """参考人物列表：名字、照片、阈值、认领了多少张脸 / 多少个素材、代表帧、目录。"""
    db_path = str(resolve_dir(db)) if db else load_config()["db"]
    con = connect(db_path)
    try:
        prefs.ensure_schema(con)
        persons = [prefs.person_summary(con, p["person_id"])
                   for p in prefs.list_persons(con)]
        other = con.execute("SELECT count(*), count(DISTINCT asset_id) "
                            "FROM face_detections WHERE person_id IS NULL").fetchone()
        return {
            "persons": persons,
            "other_faces": int(other[0] or 0),
            "other_assets": int(other[1] or 0),
            "unclustered": fcs.face_health(con).get("unclustered", 0),
            "default_threshold": prefs.DEFAULT_REF_THRESHOLD,
            "threshold_presets": prefs.THRESHOLD_PRESETS,
            "threshold_preset_labels": prefs.PRESET_LABELS,
            "face_env_ready": fpipe.face_env_ready(),
        }
    finally:
        con.close()


@app.post("/api/people-refs")
def api_people_refs_create(req: PeopleRefCreate,
                           db: Optional[str] = Query(None)) -> dict[str, Any]:
    """新建一个参考人物（只有名字；照片用下面的接口逐张传）。"""
    db_path = str(resolve_dir(db)) if db else load_config()["db"]
    con = connect(db_path)
    try:
        prefs.ensure_schema(con)
        try:
            pid = prefs.create_person(con, req.name, threshold=req.threshold)
        except prefs.PeopleRefError as exc:
            raise _ref_err(exc) from exc
        return {"person_id": pid, "person": prefs.person_summary(con, pid)}
    finally:
        con.close()


@app.post("/api/people-refs/{person_id}/photos")
async def api_people_ref_photo(person_id: int, request: Request,
                               filename: str = Query("photo.jpg"),
                               db: Optional[str] = Query(None)) -> dict[str, Any]:
    """上传**一张**参考照片。请求体就是图片字节（不是表单、不用 base64）。

    返回 `{"status": "ok" | "pick" | "rejected", "photo_id", "faces", "image"}`：
      - `ok`   一张脸，直接入库
      - `pick` 多张脸 —— 界面把照片和脸框显示出来，用户点选哪张是他
    """
    raw = await request.body()
    if not raw:
        raise HTTPException(status_code=400, detail="没有收到照片内容")
    if len(raw) > MAX_REF_PHOTO_BYTES:
        raise HTTPException(status_code=413, detail="照片太大了（上限 30 MB）")
    db_path = str(resolve_dir(db)) if db else load_config()["db"]
    data_dir = _data_dir_of(db_path)
    if not fpipe.face_env_ready():
        raise HTTPException(status_code=503, detail="找不到人脸环境（face venv）")
    con = connect(db_path)
    try:
        prefs.ensure_schema(con)
        try:
            r = fpipe.ingest_photo(con, data_dir, person_id, filename, raw)
        except prefs.PeopleRefError as exc:
            raise _ref_err(exc) from exc
        r["outliers"] = prefs.outlier_photos(con, person_id)
        return r
    finally:
        con.close()


@app.post("/api/people-refs/{person_id}/photos/{photo_id}/pick")
def api_people_ref_pick(person_id: int, photo_id: int, req: PickFaceRequest,
                        db: Optional[str] = Query(None)) -> dict[str, Any]:
    """多张脸的照片：用户点选了第 N 张 → 重新提一次特征、只取那张。"""
    db_path = str(resolve_dir(db)) if db else load_config()["db"]
    data_dir = _data_dir_of(db_path)
    con = connect(db_path)
    try:
        prefs.ensure_schema(con)
        row = con.execute("SELECT person_id FROM people_ref_photos "
                          "WHERE photo_id=?", (int(photo_id),)).fetchone()
        if row is None or int(row[0]) != int(person_id):
            raise HTTPException(status_code=404, detail="没有这张照片")
        try:
            r = fpipe.pick_photo_face(con, data_dir, photo_id, req.face_index)
        except prefs.PeopleRefError as exc:
            raise _ref_err(exc) from exc
        r["outliers"] = prefs.outlier_photos(con, person_id)
        return r
    finally:
        con.close()


@app.get("/api/people-refs/{person_id}/photos/{photo_id}/image")
def api_people_ref_photo_image(person_id: int, photo_id: int,
                               db: Optional[str] = Query(None)) -> FileResponse:
    """把一张参考照片原样给界面（只在「点选哪张脸」时用）。

    ⚠️ 路径必须是 `people_refs/` 里面的 —— 库里的 path 是程序自己拼的，
    这里再核一遍，防止有人改库把路径指到别处去。
    """
    db_path = str(resolve_dir(db)) if db else load_config()["db"]
    data_dir = _data_dir_of(db_path)
    con = connect(db_path)
    try:
        prefs.ensure_schema(con)
        row = con.execute("SELECT person_id, path FROM people_ref_photos "
                          "WHERE photo_id=?", (int(photo_id),)).fetchone()
    finally:
        con.close()
    if row is None or int(row[0]) != int(person_id):
        raise HTTPException(status_code=404, detail="没有这张照片")
    full = prefs.photo_abs_path(data_dir, row[1]).resolve()
    root = prefs.refs_dir(data_dir).resolve()
    if root not in full.parents or not full.is_file():
        raise HTTPException(status_code=404, detail="照片文件不在了")
    return FileResponse(str(full))


@app.get("/api/people-refs/{person_id}/photos/{photo_id}/faces")
def api_people_ref_photo_faces(person_id: int, photo_id: int,
                               db: Optional[str] = Query(None)) -> dict[str, Any]:
    """「待选脸」的照片：重新检测一次，把脸框和图片宽高给界面（不算特征，快）。

    界面只在用户**主动点开**这张照片时才调 —— 不然每次刷列表都要重跑检测。
    """
    db_path = str(resolve_dir(db)) if db else load_config()["db"]
    data_dir = _data_dir_of(db_path)
    if not fpipe.face_env_ready():
        raise HTTPException(status_code=503, detail="找不到人脸环境（face venv）")
    con = connect(db_path)
    try:
        prefs.ensure_schema(con)
        row = con.execute("SELECT person_id, path FROM people_ref_photos "
                          "WHERE photo_id=?", (int(photo_id),)).fetchone()
        if row is None or int(row[0]) != int(person_id):
            raise HTTPException(status_code=404, detail="没有这张照片")
        full = prefs.photo_abs_path(data_dir, row[1]).resolve()
        root = prefs.refs_dir(data_dir).resolve()
        if root not in full.parents or not full.is_file():
            raise HTTPException(status_code=404, detail="照片文件不在了")
        raw = full.read_bytes()
    finally:
        con.close()
    try:
        img = fpipe.detect_image(raw, embed=None)
    except RuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"photo_id": int(photo_id),
            "image": {"w": int(img.get("w") or 0), "h": int(img.get("h") or 0)},
            "faces": [prefs.public_face(f) for f in (img.get("faces") or [])]}


@app.post("/api/people-refs/{person_id}/assign")
def api_people_ref_assign(person_id: int,
                          db: Optional[str] = Query(None)) -> dict[str, Any]:
    """这个人从「其他」里归类（增量：已归类的脸不动）。"""
    db_path = str(resolve_dir(db)) if db else load_config()["db"]
    con = connect(db_path)
    try:
        prefs.ensure_schema(con)
        try:
            prefs.require_person(con, person_id)
        except prefs.PeopleRefError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        stats = prefs.assign(con, person_ids=[person_id], only_other=True)
        return {"stats": stats, "person": prefs.person_summary(con, person_id)}
    finally:
        con.close()


@app.post("/api/people-refs/{person_id}/assign-cluster")
def api_people_ref_assign_cluster(person_id: int, req: AssignClusterRequest,
                                  db: Optional[str] = Query(None)) -> dict[str, Any]:
    """人工把「其他」里的一个簇整堆放进某个人（「选择人物组」）。

    这些脸会打上人工标记 —— 之后换阈值、换档位、全部重算都不动它们。
    """
    db_path = str(resolve_dir(db)) if db else load_config()["db"]
    con = connect(db_path)
    try:
        prefs.ensure_schema(con)
        try:
            stats = prefs.assign_cluster(con, person_id, req.cluster_id)
        except prefs.PeopleRefError as exc:
            raise _ref_err(exc) from exc
        return {"stats": stats, "person": prefs.person_summary(con, person_id)}
    finally:
        con.close()


@app.post("/api/people-refs/{person_id}/assign-clusters")
def api_people_ref_assign_clusters(person_id: int, req: AssignClustersRequest,
                                   db: Optional[str] = Query(None)) -> dict[str, Any]:
    """人工归类的**多选版**：一次把好几个簇放进同一个人。规则同单选版。"""
    db_path = str(resolve_dir(db)) if db else load_config()["db"]
    con = connect(db_path)
    try:
        prefs.ensure_schema(con)
        try:
            stats = prefs.assign_clusters(con, person_id, req.cluster_ids)
        except prefs.PeopleRefError as exc:
            raise _ref_err(exc) from exc
        return {"stats": stats, "person": prefs.person_summary(con, person_id)}
    finally:
        con.close()


@app.post("/api/people-refs/{person_id}/assign-assets")
def api_people_ref_assign_assets(person_id: int, req: AssignAssetsRequest,
                                  db: Optional[str] = Query(None)) -> dict[str, Any]:
    """人工归类的**素材级多选**：进到簇里之后，勾几个素材放进某个人。

    ⚠️ 跟 `assign-clusters` 的区别：
    - clusters 版 = **整簇**归人（一簇里的所有脸）
    - assets 版  = 只归**勾中的那几个素材**里属于该簇的脸
      （同一个素材里别的簇的脸不动）

    规则一样：打 `person_manual=1`，之后换阈值 / 换档位 / 全部重算都不动它们。
    """
    db_path = str(resolve_dir(db)) if db else load_config()["db"]
    con = connect(db_path)
    try:
        prefs.ensure_schema(con)
        try:
            stats = prefs.assign_assets(con, person_id, req.asset_ids,
                                         cluster_id=req.cluster_id)
        except prefs.PeopleRefError as exc:
            raise _ref_err(exc) from exc
        return {"stats": stats, "person": prefs.person_summary(con, person_id)}
    finally:
        con.close()


@app.post("/api/people-refs/{person_id}/unmanual")
def api_people_ref_unmanual(person_id: int,
                            db: Optional[str] = Query(None)) -> dict[str, Any]:
    """撤销人工归类：把这个人身上**人工放进来**的脸退回「其他」。"""
    db_path = str(resolve_dir(db)) if db else load_config()["db"]
    con = connect(db_path)
    try:
        prefs.ensure_schema(con)
        try:
            n = prefs.unassign_manual(con, person_id)
        except prefs.PeopleRefError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"unassigned": n,
                "person": prefs.person_summary(con, person_id)}
    finally:
        con.close()


@app.post("/api/people-refs/{person_id}/reassign")
def api_people_ref_reassign(person_id: int,
                            db: Optional[str] = Query(None)) -> dict[str, Any]:
    """**只重算这一个人**：先退回「其他」，再按当前阈值重新挑。别人的脸不动。

    换了阈值 / 档位之后用 —— 增量归类只会往里收，调高阈值对已认领的脸不起作用。
    """
    db_path = str(resolve_dir(db)) if db else load_config()["db"]
    con = connect(db_path)
    try:
        prefs.ensure_schema(con)
        try:
            prefs.require_person(con, person_id)
        except prefs.PeopleRefError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        stats = prefs.reassign_person(con, person_id)
        return {"stats": stats, "person": prefs.person_summary(con, person_id)}
    finally:
        con.close()


@app.patch("/api/people-refs/{person_id}")
def api_people_ref_patch(person_id: int, req: PeopleRefPatch,
                         db: Optional[str] = Query(None)) -> dict[str, Any]:
    """改名 / 改阈值。没传的字段不动。"""
    db_path = str(resolve_dir(db)) if db else load_config()["db"]
    con = connect(db_path)
    try:
        prefs.ensure_schema(con)
        try:
            prefs.require_person(con, person_id)
            fields = set(getattr(req, "model_fields_set", set()))
            if "name" in fields and req.name is not None:
                prefs.rename_person(con, person_id, req.name)
            if "threshold" in fields:
                prefs.set_threshold(con, person_id, req.threshold)
            elif "preset" in fields and req.preset is not None:
                prefs.set_threshold(con, person_id,
                                    prefs.preset_threshold(req.preset))
        except prefs.PeopleRefError as exc:
            raise _ref_err(exc) from exc
        return {"person": prefs.person_summary(con, person_id)}
    finally:
        con.close()


@app.delete("/api/people-refs/{person_id}/photos/{photo_id}")
def api_people_ref_delete_photo(person_id: int, photo_id: int,
                                db: Optional[str] = Query(None)) -> dict[str, Any]:
    db_path = str(resolve_dir(db)) if db else load_config()["db"]
    data_dir = _data_dir_of(db_path)
    con = connect(db_path)
    try:
        prefs.ensure_schema(con)
        row = con.execute("SELECT person_id FROM people_ref_photos "
                          "WHERE photo_id=?", (int(photo_id),)).fetchone()
        if row is None or int(row[0]) != int(person_id):
            raise HTTPException(status_code=404, detail="没有这张照片")
        try:
            prefs.delete_photo(con, data_dir, photo_id)
        except prefs.PeopleRefError as exc:
            raise _ref_err(exc) from exc
        return {"deleted": photo_id,
                "person": prefs.person_summary(con, person_id)}
    finally:
        con.close()


@app.delete("/api/people-refs/{person_id}")
def api_people_ref_delete(person_id: int,
                          db: Optional[str] = Query(None)) -> dict[str, Any]:
    """删人物：照片文件删掉，他的脸退回「其他」。"""
    db_path = str(resolve_dir(db)) if db else load_config()["db"]
    data_dir = _data_dir_of(db_path)
    con = connect(db_path)
    try:
        prefs.ensure_schema(con)
        try:
            return prefs.delete_person(con, data_dir, person_id)
        except prefs.PeopleRefError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
    finally:
        con.close()


@app.post("/api/people-refs/assign")
def api_people_refs_assign(req: RefAssignRequest,
                           db: Optional[str] = Query(None)) -> dict[str, Any]:
    """归类：`incremental`（默认，只动「其他」）或 `full`（全部重算）。"""
    if req.mode not in ("incremental", "full"):
        raise HTTPException(status_code=400,
                            detail="mode 只能是 incremental 或 full")
    if req.mode == "full" and req.person_ids:
        raise HTTPException(status_code=400,
                            detail="全部重算不能限定人物（会把别人清掉）")
    db_path = str(resolve_dir(db)) if db else load_config()["db"]
    con = connect(db_path)
    try:
        prefs.ensure_schema(con)
        stats = prefs.assign(con, person_ids=req.person_ids or None,
                             only_other=(req.mode != "full"))
        return {"stats": stats,
                "persons": [prefs.person_summary(con, p["person_id"])
                            for p in prefs.list_persons(con)]}
    finally:
        con.close()


@app.get("/api/people-other")
def api_people_other(limit: int = Query(200, ge=1, le=3000),
                     db: Optional[str] = Query(None)) -> dict[str, Any]:
    """「其他」里的子簇，按「跟已知人物的最高相似度」从高到低。

    相似度高的排前面 —— 边界情况（像但没过阈值）和漏掉的人就浮在最上面。
    """
    db_path = str(resolve_dir(db)) if db else load_config()["db"]
    data_dir = _data_dir_of(db_path)
    con = connect(db_path)
    try:
        prefs.ensure_schema(con)
        clusters = prefs.other_clusters(con, limit=limit)
        labels = {int(c["id"]): c.get("label", "")
                  for c in fcs.load_people(data_dir).get("clusters", [])
                  if c.get("id") is not None}
        for c in clusters:
            cid = c["cluster_id"]
            c["label"] = (labels.get(int(cid), "") if cid is not None
                          else "未归簇")
        other = con.execute("SELECT count(*), count(DISTINCT asset_id) "
                            "FROM face_detections WHERE person_id IS NULL").fetchone()
        return {"clusters": clusters, "other_faces": int(other[0] or 0),
                "other_assets": int(other[1] or 0)}
    finally:
        con.close()


@app.get("/api/search-scene", response_model=SceneSearchResponse)
def api_search_scene(
    q: str = Query("", description="用文字描述想要的画面，支持中文"),
    limit: int = Query(30, ge=1, le=200),
    offset: int = Query(0, ge=0, description="阶段51：跳过前 N 个（分页用）"),
    db: Optional[str] = Query(None),
    by_asset: bool = Query(True,
                           description="true=按素材聚合（一段素材只出一行）；"
                                       "false=按帧（每一帧命中出一行）"),
    # ---- 阶段61：顶栏的「筛选」是三个功能共用的，「搜画面内容」也得能筛 ----
    dir: Optional[str] = Query(None, description="按目录筛（相对 root 的路径前缀），逗号分隔多个"),
    ext: Optional[str] = Query(None, description="按扩展名筛（jpg/png/mp4），逗号分隔多个"),
) -> SceneSearchResponse:
    """搜「画面里有什么」。

    和另外两个搜索的区别：
        /api/search         搜**文件名**里有没有这个词（FTS5）
        /api/search-content 搜**说出来的话**里有没有这个词（FTS5）
        /api/search-scene   搜**画面里有没有这个东西**（SigLIP 向量）

    ⚠️ 这个接口要**加载模型**（SigLIP 4.2 GiB，冷启动 26 秒）——
    所以它比前两个慢得多。前端该给个「正在加载模型」的提示。

    返回的每条都带命中帧的位置（frame_idx / frame_t），
    前端拿它显示「第几秒」并让播放器跳过去。

    ⚠️ 阶段51：加了**分页**（`limit` + `offset`）和 `total`（总数）。
       以前只取 top_k = limit*4 条**帧**、聚完就切掉 ——
       结果条数被死死卡住（用户反馈「搜索结果没有显示完全」）。
    """
    db_path = str(resolve_dir(db)) if db else load_config()["db"]
    # ⚠️ 阶段51：直接调这个函数时 limit / offset 拿到的可能是 Query 对象
    #    （见 _as_int 的说明）—— 先规整成 int。
    limit = max(1, min(200, _as_int(limit, 30)))
    offset = max(0, _as_int(offset, 0))
    q = (q or "").strip()
    if not q:
        return SceneSearchResponse(query=q, count=0, hits=[], asset_count=0,
                                   indexed=0, total=0)

    con = connect(db_path)
    try:
        vec.ensure_vector_schema(con)
        indexed = vec.vector_health(con).get("vectors", 0)
        if not indexed:
            return SceneSearchResponse(query=q, count=0, hits=[], asset_count=0,
                                       indexed=0, total=0)

        # 一次读全部向量，query 编码一次。
        # ⚠️ 用**常驻** worker —— SigLIP 加载一次 26.4 秒，
        #    每次查询新起进程的话每次都要等半分钟。
        qvec = vpvec.encode_text_shared(q)
        if not qvec:
            return SceneSearchResponse(query=q, count=0, hits=[], asset_count=0,
                                       indexed=indexed, total=0)

        all_vectors = vec.cached_load_all(con)
        # ⚠️ 阶段51：**所有**帧都算分、全部聚合，再切出一页。
        #
        #    以前是 top_k = limit*4 条帧 → 聚合 → [:limit] ——
        #    结果条数被**死死卡住**了，用户翻不到后面的。
        #
        #    ⚠️ top_k 取这么大**不额外花钱**：
        #    vec.search 本来就把所有向量都算一遍分（top_k 只影响截断），
        #    聚合也就是遍历一遍帧 —— 都是 O(帧数)。
        hits = vec.search(con, qvec, top_k=_ALL_ROWS, vectors=all_vectors)
        # ⚠️ 阶段61：按目录 / 扩展名筛。
        #    筛选**在分页之前**做 —— 不然 total 和翻页都对不上。
        #    用跟 /api/search 同一份 filter_sql()（别处改规则，这边就悄悄不一样了）。
        f = _parse_filters(dir=dir, ext=ext, tag=None, size_min=None,
                            size_max=None, date_from=None, date_to=None,
                            shot_from=None, shot_to=None, shot_undated=False)
        where_extra, params_extra = filter_sql(f)
        if where_extra:
            _ok_ids = {int(r[0]) for r in con.execute(
                "SELECT a.asset_id FROM assets a WHERE " + where_extra,
                tuple(params_extra))}
            hits = [h for h in hits if int(h["asset_id"]) in _ok_ids]
        total = len(hits)
        if by_asset:
            # 聚合到**素材**级（一个素材只出一行，取它最高分那一帧）。
            hits = vec.aggregate_by_asset(hits)
            total = len(hits)
        # 切出这一页。
        page_hits = hits[offset:offset + limit]

        # 帧的时刻（几秒）—— 从帧集 meta 里拿。
        times = _frame_times(con, {h["asset_id"] for h in page_hits})
        # 阶段20：哪些命中打了「审核敏感」—— 只标记，不排掉、不改排序。
        sensitive = manual_tagged_ids(con)

        rows = []
        for h in page_hits:
            info = con.execute(
                "SELECT path, sha256, size_bytes, mtime, shot_date FROM assets "
                "WHERE asset_id=?", (h["asset_id"],)).fetchone()
            if info is None:
                continue
            fi = int(h.get("frame_idx") or h.get("best_frame") or 0)
            rows.append(SceneHit(
                asset_id=h["asset_id"], path=info["path"],
                sha256=info["sha256"] or "", size_bytes=info["size_bytes"],
                mtime=float(info["mtime"] or 0),
                shot_date=info["shot_date"],
                is_video=videoframe.is_video(info["path"]),
                score=round(float(h["score"]), 4),
                frame_idx=fi, frame_t=times.get((h["asset_id"], fi)),
                hits=int(h.get("hits") or 1),
                sensitive=int(h["asset_id"]) in sensitive))
        asset_count = len({r.asset_id for r in rows})
        return SceneSearchResponse(query=q, count=len(rows), hits=rows,
                                   asset_count=asset_count, indexed=indexed,
                                   total=total)
    finally:
        con.close()


def _frame_times(con, asset_ids: set[int]) -> dict[tuple[int, int], float]:
    """取每个素材每一帧的时刻（秒）。{ (asset_id, frame_idx): 秒 }。

    ⚠️ 实现搬到 `faces.frame_times` 了（阶段21）—— 原来这里有一份，
    两份一模一样的函数迟早改一处漏一处。
    """
    return fcs.frame_times(con, asset_ids)


@app.get("/api/empty-assets")
def api_empty_assets(
    db: Optional[str] = Query(None),
    mode: str = Query("all", pattern="^(all|empty|people)$",
                      description="all=全部检测过的 / empty=只有空镜 / people=只有人"),
    q: str = Query("", description="按文件名/路径找（走 FTS5，跟「搜文件名」同一套）"),
    # ---- 阶段16：跟 /api/search 一模一样的筛选维度 ----
    dir: Optional[str] = Query(None, description="按目录筛（相对 root 的路径前缀）"),
    ext: Optional[str] = Query(None, description="按扩展名筛（jpg/png/mp4）"),
    tag: Optional[str] = Query(None, description="按标签筛"),
    size_min: Optional[int] = Query(None, ge=0, description="文件大小下限（字节）"),
    size_max: Optional[int] = Query(None, ge=0, description="文件大小上限（字节）"),
    date_from: Optional[str] = Query(None, description="修改时间下限，YYYY-MM-DD"),
    date_to: Optional[str] = Query(None, description="修改时间上限，YYYY-MM-DD（含当天）"),
    shot_from: Optional[str] = Query(None, description="拍摄时间下限，YYYY-MM-DD"),
    shot_to: Optional[str] = Query(None, description="拍摄时间上限，YYYY-MM-DD（含当天）"),
    shot_undated: bool = Query(False, description="只看认不出日期的素材"),
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0),
) -> dict[str, Any]:
    """列出带视觉分析结果的素材（阶段15：「看画面」板块用）。

    mode 三选一：全部 / 只有空镜 / 只有人。

    阶段16 加了两样：
      - `q`：在**已检测的**素材里按文件名找。
        走 FTS5（跟「搜台词」板块的「搜文件名」同一套索引和分词），
        用户不用学第二种搜法。
      - 筛选维度：顶栏的「筛选」现在是两个板块共用的，
        所以这边要能套用跟 /api/search 一样的条件。
    """
    db_path = str(resolve_dir(db)) if db else load_config()["db"]
    f = _parse_filters(
        dir=dir, ext=ext, tag=tag, size_min=size_min, size_max=size_max,
        date_from=date_from, date_to=date_to,
        shot_from=shot_from, shot_to=shot_to, shot_undated=shot_undated)
    where_extra, params_extra = filter_sql(f)
    match = ""
    if q.strip():
        try:
            match = fts_query(q)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    con = connect(db_path)
    try:
        vis.ensure_visual_schema(con)
        _ensure_frame_times(con, db_path)
        items = vis.list_visual_assets(
            con, mode=mode, limit=limit, offset=offset,
            match=match, where_extra=where_extra, params_extra=params_extra)
        total = vis.count_visual_assets(
            con, mode=mode, match=match,
            where_extra=where_extra, params_extra=params_extra)
        health = vis.visual_health(con)
        # 阶段20：「审核敏感」标记。
        # ⚠️ 在 API 层贴，不改 vision.py 的 SQL ——
        #    vision.py 是「视觉检测」那一层的，跟人工标签没关系，
        #    让它去 JOIN manual_tags 会把两件事缠在一起。
        sensitive = manual_tagged_ids(con)
    finally:
        con.close()
    for it in items:
        it["sensitive"] = int(it["asset_id"]) in sensitive
        # 阶段52：抽的帧太少 → 空镜判定不可靠（见 vision.MIN_FRAMES_FOR_EMPTY）。
        #
        # ⚠️ 不改 vision.py 的 SQL —— 它只管「检出了什么」，
        #    「这个判定可不可信」是给界面看的，留在 API 这一层说清楚。
        it["low_confidence"] = int(it.get("frames_total") or 0) < vis.MIN_FRAMES_FOR_EMPTY
    return {"mode": mode, "query": q, "count": len(items), "total": total,
            "items": items, "health": health}


def _ensure_frame_times(con, db_path: str) -> None:
    """确保 asset_frames 表里有每一帧的时刻（缺了就从帧集回填）。

    ⚠️ 这是**升级旧库**时的一次性修复：
    asset_frames 是后来加的表，早先检测过的视频没有它 ——
    于是「没检出东西的帧」的时刻丢了（「时刻未知」）。
    从帧集 zip 的 meta.json 回填最准（它是帧的权威来源）。

    只在**缺数据**时才回填（判据：asset_frames 行数 < 已分析视频的帧总数），
    所以正常情况下零开销。
    """
    try:
        have = int(con.execute("SELECT count(*) FROM asset_frames").fetchone()[0])
        need = int(con.execute(
            "SELECT COALESCE(sum(frames_total), 0) FROM asset_visual").fetchone()[0])
    except sqlite3.Error:
        return
    if have >= need:
        return
    data_dir = Path(db_path).resolve().parent
    vpipe.backfill_frame_times(con, data_dir)


@app.get("/api/assets/{asset_id}/detections")
def api_asset_detections(asset_id: int) -> dict[str, Any]:
    """某个素材的逐帧检测详情（阶段15）。

    返回每一帧：第几帧、在第几秒、检出几个、最高置信度多少。
    ⚠️ **包含没检出东西的帧** —— 「这一帧没人」本身是信息。
    """
    db_path = load_config()["db"]
    con = connect(db_path)
    try:
        vis.ensure_visual_schema(con)
        frames = vis.asset_frame_summary(con, asset_id)
        dets = vis.asset_detections(con, asset_id)
        row = con.execute(
            "SELECT a.path, v.frames_total, v.frames_person, "
            "       v.person_ratio, v.is_empty "
            "FROM asset_visual v JOIN assets a ON a.asset_id = v.asset_id "
            "WHERE v.asset_id = ?", (asset_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="这个素材还没有检测过")
        summary = dict(row)
    finally:
        con.close()
    return {"asset_id": asset_id, "summary": summary,
            "frames": frames, "detections": dets}


@app.get("/api/transcript-health")
def api_transcript_health(db: Optional[str] = Query(None)) -> dict[str, Any]:
    """转写索引的健康状况 + **整个项目**的转写进度。

    阶段13 补：加了 project 字段。
    用户看到「上次转写停在 1%」会困惑 ——
    那个 1% 是「这次任务」的进度（这一轮处理了 1 个），
    不是「这个项目」的进度（库里 501 个视频才转了 1 个）。
    差着两个数量级。所以这里给的是项目级的：已处理 / 视频总数。
    """
    db_path = str(resolve_dir(db)) if db else load_config()["db"]
    con = connect(db_path)
    try:
        health = tx.transcript_health(con)
        health["project"] = tx.project_progress(con)
        return health
    finally:
        con.close()


@app.get("/api/facets", response_model=FacetsResponse)
def api_facets(db: Optional[str] = Query(None)) -> FacetsResponse:
    """库里有哪些可筛的维度：目录 / 扩展名 / 标签 / 大小范围 / 时间范围。

    前端启动时拉一次，把筛选面板的下拉框填上。
    """
    db_path = str(resolve_dir(db)) if db else load_config()["db"]
    con = connect(db_path)
    try:
        data = facets(con)
    finally:
        con.close()
    return FacetsResponse(
        dirs=[FacetDir(path=d["path"], count=d["count"]) for d in data["dirs"]],
        exts=[FacetItem(name=e["ext"], count=e["count"]) for e in data["exts"]],
        tags=[FacetItem(name=t["name"], count=t["count"]) for t in data["tags"]],
        size=data["size"], date=data["date"], shot=data["shot"],
        total_assets=data["total_assets"],
    )


# ---------- 阶段5.2：重复文件视图 ----------

@app.get("/api/duplicates", response_model=DuplicatesResponse)
def api_duplicates(
    db: Optional[str] = Query(None),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    sort: str = Query("wasted", description="排序：wasted/copies/size/oldest"),
    dir: Optional[str] = Query(None, description="按目录筛，逗号分隔多个"),
    ext: Optional[str] = Query(None, description="按扩展名筛，逗号分隔多个"),
    tag: Optional[str] = Query(None, description="按标签筛，逗号分隔多个"),
    size_min: Optional[int] = Query(None, ge=0),
    size_max: Optional[int] = Query(None, ge=0),
    date_from: Optional[str] = Query(None, description="YYYY-MM-DD"),
    date_to: Optional[str] = Query(None, description="YYYY-MM-DD（含当天）"),
    shot_from: Optional[str] = Query(None, description="拍摄日期下限，YYYY-MM-DD"),
    shot_to: Optional[str] = Query(None, description="拍摄日期上限，YYYY-MM-DD（含当天）"),
    shot_undated: bool = Query(False, description="只看认不出拍摄日期的素材"),
) -> DuplicatesResponse:
    """重复文件视图：内容相同（sha256 相同）却存了好几遍的素材。

    **筛选条件的语义**：先筛出符合条件的素材，再在这些素材**内部**找重复。
    不是「先找全库重复，再看哪几份符合条件」——
    后者会出现「3 份重复只显示 1 份」这种看不懂的结果。
    """
    if sort not in ("wasted", "copies", "size", "oldest"):
        raise HTTPException(status_code=400, detail=f"bad sort: {sort}")

    f = _parse_filters(
        dir=dir, ext=ext, tag=tag, size_min=size_min, size_max=size_max,
        date_from=date_from, date_to=date_to,
        shot_from=shot_from, shot_to=shot_to, shot_undated=shot_undated)

    db_path = str(resolve_dir(db)) if db else load_config()["db"]
    con = connect(db_path)
    try:
        data = duplicates(con, filters=f, sort=sort, limit=limit, offset=offset)
    finally:
        con.close()
    groups = [
        DuplicateGroup(
            sha256=g["sha256"], copies=g["copies"], size_bytes=g["size_bytes"],
            wasted_bytes=g["wasted_bytes"], oldest_mtime=g["oldest_mtime"],
            paths=g["paths"], asset_ids=g["asset_ids"],
            has_thumb=bool(g["thumb_path"]),
        )
        for g in data["groups"]
    ]
    return DuplicatesResponse(
        groups=groups, total_groups=data["total_groups"],
        total_files=data["total_files"], total_wasted=data["total_wasted"],
        sort=sort, filters=f.as_dict(),
    )


@app.get("/api/duplicates/summary", response_model=DuplicatesSummaryResponse)
def api_duplicates_summary(db: Optional[str] = Query(None)) -> DuplicatesSummaryResponse:
    """重复文件总览（不受筛选影响）。页面顶部显示「12 组重复，白占 340MB」。"""
    db_path = str(resolve_dir(db)) if db else load_config()["db"]
    con = connect(db_path)
    try:
        return DuplicatesSummaryResponse(**duplicates_summary(con))
    finally:
        con.close()


# ---------- 给前端预览图片用 ----------

@app.get("/api/preview")
def api_preview(
    path: str,
    root: Optional[str] = Query(None),
    db: Optional[str] = Query(None),
    size: str = Query("thumb", pattern="^(thumb|full)$",
                      description="thumb=缩略图（默认，快），full=原图"),
) -> Any:
    """按 assets.path 取文件。path 必须已存在于库里，防止变成任意文件读取漏洞。

    size=thumb 时优先返回缩略图。
    没有缩略图时：**图片**退回原图，**视频**返回 404。

    ⚠️ 视频为什么不退回原文件：
    前端是拿这个 URL 当 `<img src>` 用的。返回原视频的话，
    浏览器会把整个视频下载下来当图片解码 —— 几十 MB 的 MOV，
    而且必然解不出来（最后显示成「无缩略图」）。
    返回 404 反而更快，前端的 onerror 会直接显示占位文字。
    """
    cfg = load_config()
    # ⚠️ base 和 cdir 都必须 **resolve()** 之后再拿去跟子路径比较。
    # 原因：macOS 上 /tmp 是 /private/tmp 的符号链接。
    # 「跟子路径比较」的那一侧 resolve 了、容器这侧没 resolve，
    # 前缀检查就会误判为「越界」—— 缩略图明明在缓存目录里，却返回 404。
    # （原来的代码只在 root 参数显式传进来时才 resolve，
    #  走 config 的默认路径就不 resolve，正好踩中这个坑。）
    base = (resolve_dir(root) if root else Path(cfg["root"])).resolve()
    db_path = str(resolve_dir(db)) if db else cfg["db"]

    con = connect(db_path)
    try:
        row = con.execute(
            "SELECT a.asset_id, t.thumb_path FROM assets a "
            "LEFT JOIN thumbs t ON t.asset_id = a.asset_id WHERE a.path=?",
            (path,),
        ).fetchone()
    finally:
        con.close()
    if row is None:
        raise HTTPException(status_code=404, detail="not found")

    # 原图：必须落在 root 之内，否则就是任意文件读取漏洞。
    full = (base / path).resolve()
    if not str(full).startswith(str(base) + os.sep):
        raise HTTPException(status_code=400, detail="path escapes root")

    if size == "thumb" and row["thumb_path"]:
        # 用 resolve_cache_dir 而不是 Path(...).resolve() ——
        # 前者会展开 `~`，后者不会（会得到字面量的 "~/..." 路径）。
        cdir = resolve_cache_dir(cfg["cache_dir"])
        thumb = (cdir / row["thumb_path"]).resolve()
        if str(thumb).startswith(str(cdir) + os.sep) and thumb.is_file():
            return FileResponse(thumb, media_type="image/jpeg")

    # 阶段5.1：视频没有缩略图（ffmpeg 没装 / 抽帧失败）→ 404，别退回原视频。
    if size == "thumb" and videoframe.is_video(path):
        raise HTTPException(status_code=404, detail="no thumbnail for video")

    if not full.is_file():
        raise HTTPException(status_code=404, detail="file missing on disk")
    return FileResponse(full)


# ---------- 打开原文件 ----------

# 「打开原文件」只放行这些扩展名。
# ⚠️ 为什么要有白名单：
#    这个端点会让后端进程调系统的 `open` 命令。
#    `open` 是按文件类型选程序的 —— 如果放行任意后缀，
#    一个恶意本地页面就能让后端 `open` 一个 `.command` / `.app`
#    把脚本跑起来（本地 API 默认只监听 127.0.0.1，但浏览器里任何
#    页面都能往 localhost 发请求，这是已知的 CSRF 面）。
#    只开我们自己扫进来的图片和视频，攻击面最小。
IMAGE_EXTS = frozenset({
    "jpg", "jpeg", "png", "gif", "bmp", "tif", "tiff",
    "webp", "heic", "heif", "avif", "raw", "cr2", "cr3",
    "nef", "arw", "dng", "orf", "rw2", "raf", "sr2",
})
MEDIA_EXTS = IMAGE_EXTS | frozenset(videoframe.VIDEO_EXTS)


class OpenAssetRequest(BaseModel):
    """打开原文件：给库里的相对路径。

    t（秒）现在**真的用了**：给了 t 且是视频 → 用 QuickTime 打开并跳到那一秒。
    不给了就走系统默认程序（原来的行为，尊重用户的文件关联）。
    """
    path: str = Field(description="素材在库里的相对路径（assets.path）")
    t: Optional[float] = Field(
        default=None,
        description="跳转时间点（秒）。给了就用 QuickTime 打开并跳到这一秒；"
                    "不给就用系统默认程序打开")
    root: Optional[str] = Field(default=None, description="素材根目录，默认用配置里的")


# QuickTime 跳转用的 AppleScript。
#
# **为什么必须用 AppleScript 而不是 open**：实测过 ——
#   `open <文件>`              只打开文件，从头播，不会跳到第几秒
#   `open -a "QuickTime Player" <文件>`  同上，还是从头播
#   控制 QuickTime 的 current time    ✅ 实测 set 4.2 → 读回来就是 4.2
#
# ⚠️ 路径和秒数是**当参数传进去**的（on run argv），不是拼进脚本文本 ——
#    文件名里带引号或反斜杠会把脚本搞坏，那是个注入面。
#
# 等和查答案各就各位：
#   - 打开后循环等 duration > 0（视频还没解析完时 current time 设不进去）
#   - activate 把 QuickTime 提到前台（不然用户看不到）
#   - 返回实际设进去的时间，调用方可以核对
_QT_SEEK_SCRIPT = """
on run argv
  set thePath to item 1 of argv
  set theTime to (item 2 of argv) as real

  -- ⚠️ **必须用 shell 的 open，不能用 AppleScript 的 open**。
  --   AppleScript 的 `open (POSIX file ...)` 会返回 **missing value**，
  --   哪怕文件真的打开了 —— 于是下一行
  --   `set current time of theDoc` 就报
  --   「不能将"time of missing value"设置为"10.3"」(-10006)。
  --   实测踩到过：用户报的就是这个错。
  --
  --   而且 shell 的 open 还能处理**中文路径**（AppleScript 的不行，
  --   实测「/tmp/测试中文名.MOV」用 AppleScript 打开 → documents 为 0）。
  set cmd to "open -a " & quoted form of "QuickTime Player" & " " & quoted form of thePath
  do shell script cmd

  tell application "QuickTime Player"
    -- ⚠️ **不能用 open 的返回值**（永远是 missing value），
    --    要从 documents 列表里取。
    set theDoc to missing value
    repeat 60 times
      if (count of documents) > 0 then
        set theDoc to item 1 of documents
        exit repeat
      end if
      delay 0.1
    end repeat
    if theDoc is missing value then return "NO_DOC"
    -- 等视频解析完（duration > 0）。短视频 <1 秒，长视频可能几秒。
    repeat 60 times
      try
        if duration of theDoc > 0 then exit repeat
      end try
      delay 0.1
    end repeat
    set current time of theDoc to theTime
    activate
    return (current time of theDoc)
  end tell
end run
"""

# osascript 超时。正常 1~3 秒，超过 20 秒基本是 QuickTime 卡住了
# （比如弹了个「这个文件来自互联网，确定要打开吗？」的对话框在等用户点）。
QT_TIMEOUT = 20


def _open_in_quicktime_and_seek(path: Path, seconds: float) -> tuple[bool, str]:
    """用 QuickTime 打开并跳到 seconds 秒。返回 (成功?, 说明)。

    **任何失败都返回 False + 原因，不抛异常** ——
    调用方要能退回「只打开文件」，
    不能因为 QuickTime 出问题就让用户连文件都打不开。
    """
    try:
        proc = subprocess.run(
            ["osascript", "-e", _QT_SEEK_SCRIPT, str(path), f"{seconds:.3f}"],
            capture_output=True, text=True, timeout=QT_TIMEOUT)
    except FileNotFoundError:
        return False, "找不到 osascript（只能在 macOS 上用）"
    except subprocess.TimeoutExpired:
        return False, f"QuickTime 超过 {QT_TIMEOUT} 秒没响应（可能有对话框在等确认）"

    if proc.returncode != 0:
        msg = (proc.stderr or "").strip().splitlines()
        return False, (msg[-1] if msg else "osascript 执行失败")

    # 读回来的实际时间。偏差超过 1 秒说明视频短于目标位置（被夹到末尾了）。
    try:
        got = float(proc.stdout.strip())
    except ValueError:
        return True, "已跳转（没读到回来的时间）"
    return True, f"已跳到 {got:.1f} 秒"


@app.post("/api/open-asset")
def api_open_asset(req: OpenAssetRequest) -> dict[str, Any]:
    """用系统默认程序打开磁盘上的**原始文件**。

    和 /api/preview 的区别：preview 是把文件内容吐回浏览器（等于在新标签页
    「预览」）；这里是让**后端进程**调 macOS 的 `open`，用系统默认程序
    （QuickTime / 预览 / 你给 .mov 关联的剪辑软件）打开原文件本身。

    安全校验（顺序很重要）：
      1. path 必须在 assets 表里（防任意文件打开）
      2. 解析后的绝对路径必须落在 root 之内（防目录穿越）
      3. 扩展名必须在白名单里（防 open 执行脚本/程序）
      4. 文件得真的在磁盘上（盘拔了/被删了要给明确报错）

    **给了 t 且是视频** → 走 QuickTime 跳转（阶段12）。
    其余情况行为**完全不变**（验收标准 H2）——
    不传 t 的调用方感觉不到这次改动。

    ⚠️ 只支持 macOS（`open` / `osascript`）。和「在访达里打开数据目录」一个路子。
    """
    cfg = load_config()
    base = (resolve_dir(req.root) if req.root else Path(cfg["root"])).resolve()
    db_path = cfg["db"]

    # 1. 必须已在库里 —— 这是「任意文件打开」的第一道闸。
    con = connect(db_path)
    try:
        row = con.execute("SELECT path FROM assets WHERE path=?",
                          (req.path,)).fetchone()
    finally:
        con.close()
    if row is None:
        raise HTTPException(status_code=404, detail="这个素材不在库里")

    # 2. 必须落在 root 之内 —— 防 `../../etc/xxx` 这类穿越。
    full = (base / req.path).resolve()
    if not str(full).startswith(str(base) + os.sep):
        raise HTTPException(status_code=400, detail="path escapes root")

    # 3. 扩展名白名单 —— 别让 open 去执行 .command / .app。
    ext = full.suffix.lower().lstrip(".")
    if ext not in MEDIA_EXTS:
        raise HTTPException(
            status_code=400, detail=f"不支持的打开类型：.{ext}")

    # 4. 文件得真的在。
    if not full.is_file():
        raise HTTPException(status_code=404,
                            detail=f"原文件不在了：{full}")

    # 阶段12：给了时间点且是视频 → QuickTime 打开并跳过去。
    if req.t is not None and videoframe.is_video(str(full)):
        ok, note = _open_in_quicktime_and_seek(full, float(req.t))
        if ok:
            return {"opened": str(full), "app": "quicktime",
                    "seeked_to": float(req.t), "note": note}
        # 跳转失败**不能让用户连文件都打不开** ——
        # 退回普通打开，但把失败原因带回去（不静默）。
        try:
            subprocess.run(["open", str(full)], capture_output=True, check=False)
        except FileNotFoundError:
            pass
        return {"opened": str(full), "app": "default",
                "seeked_to": None, "note": f"跳转失败，已用默认程序打开：{note}"}

    try:
        subprocess.run(["open", str(full)], capture_output=True, check=False)
    except FileNotFoundError as exc:
        raise HTTPException(
            status_code=500, detail="找不到 open 命令（只能在 macOS 上用）"
        ) from exc

    return {"opened": str(full), "app": "default"}


@app.post("/api/reveal-asset")
def api_reveal_asset(req: RevealAssetRequest) -> dict[str, Any]:
    """在**访达里定位到这个文件**：打开它所在的文件夹，并**选中文件本身**。

    和 /api/open-asset 的区别：
        open-asset    用系统程序**打开**文件
        reveal-asset  在访达里**定位并选中**它（`open -R`），不打开文件

    安全校验和 open-asset 完全一样（同一套四步），
    因为两者都是「按路径操作磁盘上的文件」。
    """
    cfg = load_config()
    base = (resolve_dir(req.root) if req.root else Path(cfg["root"])).resolve()

    con = connect(cfg["db"])
    try:
        row = con.execute("SELECT path FROM assets WHERE path=?",
                          (req.path,)).fetchone()
    finally:
        con.close()
    if row is None:
        raise HTTPException(status_code=404, detail="这个素材不在库里")

    full = (base / req.path).resolve()
    if not str(full).startswith(str(base) + os.sep):
        raise HTTPException(status_code=400, detail="path escapes root")

    ext = full.suffix.lower().lstrip(".")
    if ext not in MEDIA_EXTS:
        raise HTTPException(
            status_code=400, detail=f"不支持的类型：.{ext}")

    if not full.is_file():
        raise HTTPException(status_code=404, detail=f"原文件不在了：{full}")

    # `open -R`：**打开它所在的文件夹，并选中这个文件本身**（不打开文件）。
    #   不带 -R 只会打开文件夹，用户还得按文件名一个个找。
    try:
        proc = subprocess.run(["open", "-R", str(full)],
                              capture_output=True, text=True, check=False)
    except FileNotFoundError as exc:
        raise HTTPException(
            status_code=500, detail="找不到 open 命令（只能在 macOS 上用）"
        ) from exc

    if proc.returncode != 0:
        # 极少见（访达被禁用之类）：退回「只开文件夹」，并把原因带回去，不静默。
        try:
            subprocess.run(["open", str(full.parent)],
                           capture_output=True, check=False)
        except FileNotFoundError:
            pass
        return {"revealed": str(full), "folder": str(full.parent),
                "selected": False,
                "note": "没法在访达里选中文件，已打开它所在的文件夹"}

    return {"revealed": str(full), "folder": str(full.parent), "selected": True}


# ---------- 阶段10：帧集 ----------

class FrameInfo(BaseModel):
    """一帧的信息。"""
    idx: int
    member: str            # zip 里的文件名
    t: float               # 在视频里的时间点（秒）
    w: int = 0
    h: int = 0
    bytes: int = 0


class AssetFramesResponse(BaseModel):
    """某个素材的帧集。"""
    asset_id: int
    path: str = ""
    zip_path: str = ""
    frame_count: int = 0
    duration_s: Optional[float] = None
    frames: list[FrameInfo] = []


class ManifestAsset(BaseModel):
    """manifest 里的一个素材。"""
    asset_id: int
    path: str
    name: str = ""
    duration_s: Optional[float] = None
    shot_date: Optional[str] = None
    frame_count: int = 0
    zip: str = ""
    frames: list[FrameInfo] = []


class FramesManifest(BaseModel):
    """整个项目的帧清单 —— AI 脚本直接拿这个去分析。"""
    root: str = ""
    generated_at: str = ""
    asset_count: int = 0
    frame_total: int = 0
    assets: list[ManifestAsset] = []


def _frames_rows(con, asset_id: Optional[int] = None) -> list:
    if asset_id is None:
        return con.execute(
            "SELECT f.asset_id, f.zip_path, f.frame_count, f.duration_s, "
            "       f.meta_json, a.path, a.shot_date "
            "FROM frame_sets f JOIN assets a ON a.asset_id = f.asset_id "
            "ORDER BY f.asset_id"
        ).fetchall()
    return con.execute(
        "SELECT f.asset_id, f.zip_path, f.frame_count, f.duration_s, "
        "       f.meta_json, a.path, a.shot_date "
        "FROM frame_sets f JOIN assets a ON a.asset_id = f.asset_id "
        "WHERE f.asset_id=?",
        (asset_id,),
    ).fetchall()


def _row_to_frames(row) -> list[FrameInfo]:
    """从 meta_json 还原帧列表。

    ⚠️ 用表里存的那份 meta_json，不去开 zip 读 ——
       导出整个项目的 manifest 时要读几千行，
       挨个开 zip 会慢 100 倍（实测开一个 zip 5.5ms）。
    """
    if not row["meta_json"]:
        return []
    try:
        meta = json.loads(row["meta_json"])
    except ValueError:
        return []
    return [FrameInfo(**f) for f in (meta.get("frames") or [])]


@app.get("/api/assets/{asset_id}/frames", response_model=AssetFramesResponse)
def api_asset_frames(asset_id: int) -> AssetFramesResponse:
    """某个素材的 帧集。"""
    cfg = load_config()
    con = connect(cfg["db"])
    try:
        rows = _frames_rows(con, asset_id)
    finally:
        con.close()
    if not rows:
        raise HTTPException(status_code=404, detail="这个素材还没有帧集")
    row = rows[0]
    return AssetFramesResponse(
        asset_id=row["asset_id"], path=row["path"] or "",
        zip_path=row["zip_path"] or "", frame_count=row["frame_count"] or 0,
        duration_s=row["duration_s"], frames=_row_to_frames(row))


class FrameTierInfo(BaseModel):
    """一个抽帧档位的说明。给前端显示下拉框的选项。"""
    value: str
    label: str
    desc: str


class ProjectSettings(BaseModel):
    """项目设置。"""
    frame_tier: str = "standard"
    tiers: list[FrameTierInfo] = []


class FrameTierRequest(BaseModel):
    frame_tier: str = "standard"


# 档位的中文说明。放在后端 —— 前端不硬编码文案，
# 改说明只改这一处。
TIER_LABELS = [
    # ⚠️ 档位名字改过（阶段26）：标准 / 精细 / 密集 → 稀疏 / 适中 / 密集。
    # 存的值没变（standard / fine / dense），只改显示文案。
    # 改名原因：「新增人物」里也有「标准 / 精细」三档（那是**认人相似度阈值**，
    # 完全另一回事），两个地方都叫「标准」「精细」会让人以为是同一个档位。
    FrameTierInfo(
        value="standard", label="稀疏",
        desc="每隔 6～50 秒抽一张，2～16 帧。省空间，够看出内容。"
             "⚠️ 短片只给 2 帧 —— 「画面里有没有人」这时候判不准（空镜会漏判），"
             "要判空镜请用「密集」。"),
    FrameTierInfo(
        value="fine", label="适中",
        desc="每隔 4～30 秒抽一张，3～32 帧。细节更多，磁盘占用约翻倍。"),
    FrameTierInfo(
        value="dense", label="密集",
        desc="基本每秒 1 帧、最少 6 帧、最多 16 帧。短片也能抽到好几帧 —— "
             "「画面里有没有人」的判定靠这个（2 帧的话阈值形同虚设）。"
             "检测会重跑一遍。"),
]


@app.get("/api/project/settings", response_model=ProjectSettings)
def api_project_settings() -> ProjectSettings:
    """读项目设置（当前只有抽帧档位）。"""
    cfg = load_config()
    tier = library.read_frame_tier(cfg.get("data_dir") or "")
    return ProjectSettings(frame_tier=tier, tiers=TIER_LABELS)


@app.post("/api/project/settings", response_model=ProjectSettings)
def api_project_settings_set(req: FrameTierRequest) -> ProjectSettings:
    """改项目设置。

    ⚠️ 改档位**不会立刻重抽帧** ——
    档位是在下次扫描/重新扫描时才生效的。
    旧档位的帧集还在（下次扫描时会被清掉重抽）。
    """
    cfg = load_config()
    data_dir = cfg.get("data_dir") or ""
    tier = library.write_frame_tier(data_dir, req.frame_tier)
    return ProjectSettings(frame_tier=tier, tiers=TIER_LABELS)


@app.get("/api/project/frames-manifest", response_model=FramesManifest)
def api_frames_manifest() -> FramesManifest:
    """整个项目的帧清单 —— 给 AI 脚本用的入口。

    每个视频一项，含帧的时间点、宽高、字节数。
    `zip` 是帧集 zip 相对**数据目录**的路径，`frames[].member` 是 zip 里的成员名。

    AI 脚本怎么用（不用解压到磁盘）：
        import zipfile, io, json
        from PIL import Image
        for a in manifest["assets"]:
            with zipfile.ZipFile(f"{data_dir}/{a['zip']}") as z:
                for f in a["frames"]:
                    img = Image.open(io.BytesIO(z.read(f["member"])))
    """
    cfg = load_config()
    con = connect(cfg["db"])
    try:
        rows = _frames_rows(con)
    finally:
        con.close()
    items: list[ManifestAsset] = []
    frame_total = 0
    for row in rows:
        frames = _row_to_frames(row)
        frame_total += len(frames)
        path = row["path"] or ""
        items.append(ManifestAsset(
            asset_id=row["asset_id"], path=path, name=Path(path).name,
            duration_s=row["duration_s"], shot_date=row["shot_date"],
            frame_count=row["frame_count"] or len(frames),
            zip=row["zip_path"] or "", frames=frames))
    return FramesManifest(
        root=cfg["root"], generated_at=time.strftime("%Y-%m-%d %H:%M:%S"),
        asset_count=len(items), frame_total=frame_total, assets=items)


@app.get("/api/frames/{asset_id}/{idx}")
def api_frame_image(asset_id: int, idx: int) -> Any:
    """取帧集里的某一帧（返回 JPEG）。

    从 zip 里读出来直接返回 —— 不解压到磁盘。
    """
    cfg = load_config()
    data_dir = Path(cfg.get("data_dir") or ".")
    con = connect(cfg["db"])
    try:
        row = con.execute(
            "SELECT zip_path FROM frame_sets WHERE asset_id=?", (asset_id,)
        ).fetchone()
    finally:
        con.close()
    if row is None:
        raise HTTPException(status_code=404, detail="这个素材还没有帧集")
    zip_path = data_dir / row["zip_path"]
    try:
        with zipfile.ZipFile(str(zip_path)) as z:
            names = [n for n in z.namelist() if n.endswith(".jpg")]
            names.sort()
            if idx < 0 or idx >= len(names):
                raise HTTPException(status_code=404, detail="帧序号超出范围")
            data = z.read(names[idx])
    except HTTPException:
        raise
    except (OSError, KeyError, zipfile.BadZipFile) as exc:
        raise HTTPException(status_code=404, detail=f"帧集读不出来：{exc}")
    return Response(content=data, media_type="image/jpeg")


# ---------- 托管阶段2 的前端页面 ----------

# 放在最后挂载：StaticFiles 挂在 "/" 会吃掉所有它不认识的路径，
# 所以必须让上面所有 /api/* 路由先注册完。
WEB_DIR = BASE_DIR / "web"
if WEB_DIR.is_dir():
    app.mount("/", StaticFiles(directory=str(WEB_DIR), html=True), name="web")
