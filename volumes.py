#!/usr/bin/env python3
"""扫盘找项目：换电脑时快速定位已有的索引。

为什么需要这个
--------------
索引、缩略图、library.json 都在**数据目录**里，而数据目录在素材目录内部
（`<项目>/.素材库/`）—— 也就是**跟着外置盘走**。
所以换电脑、插上盘，素材和索引都还在，**不需要重新扫描**。

但「怎么找到那个 .素材库」是个真问题：

- `.素材库` 是隐藏目录，在原生选择器里默认看不见（得按 Cmd+Shift+.）
- 一块 4TB 盘上可能有多个项目（每个项目一个 .素材库），
  光靠翻目录很难确认哪个是哪个

所以这里做一件事：**扫一遍已挂载的卷，把所有项目找出来列给用户**。

扫的规矩
--------
- 只扫 `/Volumes/*`（外置盘）。**不扫内置盘根目录 `/`** ——
  那个太大了，扫一遍要几十分钟，而且内置盘上的库路径是固定的
  （`~/Library/Application Support/mini-media`），直接检查那个路径就行。
- 深度有限（默认 6 层）。实测一个 5 层深的库（`<外接盘>/某目录/某子目录/某库/6.1/.素材库`）
  是第 5 层 —— 6 层够用，再深就交给用户手动选。
- 有时间预算（默认 5 秒）。扫到点就停，返回 `truncated=True`，
  前端告诉用户「可能还有没扫到的」，让他手动选。
- 遇到系统垃圾目录（.Trashes / .Spotlight-V100 / …）直接跳过。

⚠️ 这个模块**只读**，不创建、不修改、不删除任何东西。
"""
from __future__ import annotations

import os
import shutil
import sqlite3
import time
from pathlib import Path

from library import (
    LIBRARY_FILENAME, db_path, default_project_name, is_auto_data_dir_name,
    load_path, read_library,
)

# 扫描时跳过的目录名。
# ⚠️ 隐藏目录**不能**一律跳过 —— `.素材库` 本身就是隐藏的，
#    而我们要找的 library.json 就在它里面。
#    所以只跳这几个「已知是垃圾」的。
SKIP_DIR_NAMES = {
    ".Trashes",
    ".Spotlight-V100",
    ".fseventsd",
    ".TemporaryItems",
    ".DocumentRevisions-V100",
    ".VolumeIcon.icns",
    "System Volume Information",
    "$RECYCLE.BIN",
    ".git",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
}

# 扫盘时的时间预算（秒）。到了就停。
SCAN_TIME_BUDGET = 5.0

# 深度限制：从卷根算起，最多往下走几层。
SCAN_MAX_DEPTH = 6


def _is_junk_dir(name: str) -> bool:
    """这个目录要不要跳过。"""
    if name in SKIP_DIR_NAMES:
        return True
    # exFAT 上 macOS 给每个文件都造一个 `._` 开头的影子文件。
    # `._.素材库` 这种是**文件**不是目录，但保险起见一起跳。
    if name.startswith("._"):
        return True
    return False


def list_volumes() -> list[dict]:
    """列出已挂载的卷（/Volumes 下的）。

    只用 os.listdir，不用 diskutil ——
    拿挂载点路径和卷名就够了，UUID 那套是以后的事，
    现在加进来只是多一个 subprocess 依赖。

    ⚠️ **必须跳过系统盘**（/Volumes/Macintosh HD 是指向 / 的符号链接）。
    扫它 = 扫整个内置盘（实测 3 万多个目录），
    时间预算会被吃光，外置盘根本轮不到 —— 而外置盘才是要找的目标。
    """
    vols_dir = Path("/Volumes")
    out: list[dict] = []
    try:
        entries = sorted(vols_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return out
    for p in entries:
        try:
            if not p.is_dir():
                continue
            # ⚠️ 系统盘的挂载点是符号链接（/Volumes/Macintosh HD -> /）。
            #    跟着它走就等于扫整个内置盘 —— 必须排除。
            if p.is_symlink():
                continue
            usage = shutil.disk_usage(str(p))
        except OSError:
            continue
        out.append({
            "name": p.name,
            "mount": str(p),
            "total_bytes": usage.total,
            "free_bytes": usage.free,
        })
    return out


def _count_assets(db: Path) -> int:
    """数一下索引里有多少素材。

    ⚠️ 只读地打开，而且**必须容忍失败**：
    库可能被另一个 app 实例锁着，也可能格式不对。
    数不出来就返回 0 —— 只是个显示用的数字，不值得为此报错。
    """
    if not db.exists():
        return 0
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=1)
    except sqlite3.Error:
        return 0
    try:
        row = con.execute("SELECT COUNT(*) FROM assets").fetchone()
        return int(row[0]) if row else 0
    except sqlite3.Error:
        return 0
    finally:
        con.close()


def _volume_info(path: Path) -> dict | None:
    """一个路径所在卷的名字和容量。拿不到就返回 None。"""
    try:
        usage = shutil.disk_usage(str(path))
    except OSError:
        return None
    return {
        "name": path.name or str(path),
        "mount": str(path),
        "total_bytes": usage.total,
        "free_bytes": usage.free,
    }


def _project_at(data_dir: Path) -> dict | None:
    """这个目录是个素材库吗？是的话返回项目信息。"""
    lib = read_library(data_dir)
    if lib is None:
        return None
    stored_root = lib.get("root") or ""
    try:
        root = load_path(stored_root, data_dir) if stored_root else Path("")
    except OSError:
        root = Path("")
    db = db_path(data_dir)
    stored_name = lib.get("name") or ""
    # ⚠️ 存下来的 name 是「程序自己给数据目录起的那个名字」
    #    （项目模式下就是「.素材库」）→ 当年那个兜底逻辑写出来的，
    #    不是用户起的名字。
    #    这里当成「没名字」，用素材目录的名字顶上（**只读**，不改盘上的文件）。
    #    实测 2026-12-07：用户的 6.1 就被写成了「.素材库」。
    if not stored_name or is_auto_data_dir_name(stored_name):
        stored_name = default_project_name(data_dir, root)
    return {
        # ⚠️ 兜底用**素材目录**的名字（root 的文件夹名），不是数据目录的 ——
        #    数据目录在项目模式下恒叫「.素材库」，
        #    拿它当项目名 = 「打开项目」里所有项目都显示成「.素材库」，
        #    用户根本认不出哪个是哪个（实测 2026-12-07）。
        "name": stored_name,
        "root": str(root),
        "data_dir": str(data_dir),
        "db_bytes": db.stat().st_size if db.exists() else 0,
        "asset_count": _count_assets(db),
        "created": lib.get("created", ""),
        # 素材目录不在了 —— 盘没插？文件夹被改名/挪走了？
        "root_missing": not (root and Path(root).is_dir()),
    }


def scan_roots() -> list[Path]:
    """要扫哪些根目录。

    默认 = 所有 /Volumes 下的外置盘。

    ⚠️ 环境变量 MM_SCAN_ROOTS 可以覆盖（用 : 分隔多个路径）——
    测试用。理由跟 MM_CONFIG 一样：**测试不能去扫用户真实的硬盘**，
    既慢又不确定（扫到什么算什么）。
    """
    override = os.environ.get("MM_SCAN_ROOTS", "").strip()
    if override:
        out = []
        for part in override.split(":"):
            p = part.strip()
            if p and Path(p).is_dir():
                out.append(Path(p))
        if out:
            return out
    return [Path(v["mount"]) for v in list_volumes()]


def scan_projects(max_depth: int = SCAN_MAX_DEPTH,
                  time_budget: float = SCAN_TIME_BUDGET,
                  roots: list[Path] | None = None,
                  extra_dirs: list[Path] | None = None) -> dict:
    """扫所有已挂载的外置卷，找出所有项目。

    roots      —— 扫哪些根目录。默认 = 所有 /Volumes 下的卷。
                  测试时用 MM_SCAN_ROOTS 覆盖。
    extra_dirs —— 额外**直接检查**的目录（不走遍历）。
                  用来把「当前这个库」也算进去 ——
                  它可能在内置盘上（默认路径 ~/Library/Application Support/mini-media），
                  而内置盘不遍历。

    返回 {"volumes": [...], "truncated": bool, "scanned": int}。

    ⚠️ **只读**：不创建、不修改、不删除任何东西。
    """
    deadline = time.monotonic() + time_budget
    volumes: list[dict] = []
    truncated = False
    scanned = 0

    if roots is None:
        roots = scan_roots()

    for mount in roots:
        vol = _volume_info(mount)
        if vol is None:
            continue
        found: list[dict] = []
        truncated_here = False

        # os.walk 的 topdown=True 让我们能在遍历中**剪枝**
        # （在 dirnames 上原地修改就能阻止进入子目录）。
        for dirpath, dirnames, filenames in os.walk(mount, topdown=True,
                                                    onerror=lambda e: None):
            if time.monotonic() > deadline:
                truncated = True
                truncated_here = True
                break

            here = Path(dirpath)
            scanned += 1

            # 剪枝：把要跳过的目录从遍历列表里删掉
            dirnames[:] = [d for d in dirnames if not _is_junk_dir(d)]

            # 这个目录本身是个素材库吗？
            # ⚠️ 精确匹配 "library.json" —— exFAT 上还有个 "._library.json"
            #    影子文件，那个不是。
            if LIBRARY_FILENAME in filenames:
                info = _project_at(here)
                if info:
                    info["volume"] = vol["name"]
                    found.append(info)
                # 素材库里面不用再往下找了（thumbs/ 里成千上万个文件）
                dirnames[:] = []

            # 深度到了就停在这一层
            try:
                depth = len(here.relative_to(mount).parts)
            except ValueError:
                depth = 0
            if depth >= max_depth:
                dirnames[:] = []

        if found:
            vol["projects"] = found
            volumes.append(vol)
        elif truncated_here:
            truncated = True

    # 额外指定的目录（当前这个库）—— 不遍历，直接检查。
    for d in (extra_dirs or []):
        info = _project_at(Path(d))
        if not info:
            continue
        info["volume"] = "本机"
        # 别跟扫描结果重复
        if any(p["data_dir"] == info["data_dir"]
               for v in volumes for p in v["projects"]):
            continue
        local = _volume_info(Path(d).parent)
        local_vol = {
            "name": "本机",
            "mount": str(Path(d).parent),
            "total_bytes": local["total_bytes"] if local else 0,
            "free_bytes": local["free_bytes"] if local else 0,
            "projects": [info],
        }
        volumes.insert(0, local_vol)

    return {"volumes": volumes, "truncated": truncated, "scanned": scanned}
