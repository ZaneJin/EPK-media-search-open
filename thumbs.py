#!/usr/bin/env python3
"""阶段3a：缩略图缓存。

核心观念：原始数据 vs 派生数据
    assets 表 = 原始数据，事务保证落库，丢了就是数据丢失；
    thumbs 表 = 派生数据，丢了随时可以重建，不该拖垮主流程。

所以：
    1. 缩略图跑在扫描事务之外的独立阶段 —— Pillow 崩了不会回滚素材入库；
    2. 生成失败只记账（thumbs 表无记录），不抛异常、不中断其他文件；
    3. 缩略图按 sha256 内容寻址存盘 —— 同一份内容只存一张，改图自动换新路径。

为什么缓存不放在素材目录旁边？
    素材通常在外置 exFAT 盘上，而 exFAT 的分配单位是 1MB。
    意味着 34 张 28KB 的缩略图实际要占 34MB（+ 31 个 AppleDouble 垃圾文件），
    空放大几百倍。缩略图是缓存，应该放在系统缓存目录（内置 APFS，4KB 块）。
"""
from __future__ import annotations

import os
import sqlite3
import sys
from pathlib import Path
from typing import Any

try:
    from PIL import Image, ImageOps
    PIL_OK = True
except ImportError:  # 没装 Pillow 就退化成「不生成缩略图」，不炸
    PIL_OK = False

# 阶段5.1：视频抽帧。这个模块只依赖标准库 + ffmpeg 二进制，
# 不会把第三方依赖漏进核心层。
import videoframe

THUMB_SIZE = 400      # 缩略图最长边（像素）
THUMB_QUALITY = 72    # JPEG 质量。实测 400px 下 q=72 → ~28KB，肉眼看不出差别
CACHE_DIRNAME = "mini-media-thumbs"

# 抽帧/缩略图算法的版本号。改算法（比如给 HDR 加 tonemap）时 +1。
#
# 为什么版本号要写在**路径**里，不能只存 DB：
# 崩溃恢复时 DB 事务已经回滚，表里没有任何记录，
# 只有文件名能证明「磁盘上这张图是当前算法生成的」。
# 路径带版本 → 改了算法路径就变 → 旧缩略图自动失效，
# 再由 prune_orphan_files 当孤儿清掉，用户不用手动删缓存。
THUMB_ALGO_VER = 1


def default_cache_dir() -> Path:
    """系统缓存目录。缓存就该放这里：可丢弃、随时重建、不占素材盘。"""
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / CACHE_DIRNAME
    return Path.home() / ".cache" / CACHE_DIRNAME


def resolve_cache_dir(raw: str = "") -> Path:
    """cache_dir 没配就用系统默认。"""
    if raw:
        return Path(raw).expanduser().resolve()
    return default_cache_dir()


def thumb_rel(sha256: str) -> str:
    """内容寻址的相对路径：前两位做分桶，避免一个目录塞进几万个文件。

    文件名里带算法版本号（.v1）：
    改了抽帧/缩略图算法（比如给 HDR 加 tonemap）以后把 THUMB_ALGO_VER +1，
    路径就对不上了 → 旧文件自动失效 → 重新生成 → 旧文件被 prune 清掉。
    不用手动清缓存目录，也不用写迁移脚本。
    """
    return f"{sha256[:2]}/{sha256}.v{THUMB_ALGO_VER}.jpg"


def make_thumb(src: Path, dst: Path, size: int = THUMB_SIZE) -> tuple[bool, str, int, int, int]:
    """生成一张缩略图。任何异常都吞掉并返回失败。

    派生数据失败绝不能拖垮主流程 —— 所以这里不 raise。
    返回 (成功?, 失败原因, 宽, 高, 字节数)
    """
    if not PIL_OK:
        return False, "Pillow 未安装", 0, 0, 0
    try:
        with Image.open(src) as im:
            # 相机照片靠 EXIF 记录方向，不转的话缩略图会躺着。
            im = ImageOps.exif_transpose(im)
            im.thumbnail((size, size))  # 等比缩放，不裁切
            if im.mode not in ("RGB", "L"):
                im = im.convert("RGB")
            dst.parent.mkdir(parents=True, exist_ok=True)
            tmp = dst.with_suffix(".tmp")  # 先写临时文件再改名，避免半张图
            im.save(tmp, format="JPEG", quality=THUMB_QUALITY, optimize=True)
            os.replace(tmp, dst)
            return True, "", im.width, im.height, dst.stat().st_size
    except Exception as exc:
        # 视频、损坏文件、Pillow 不认识的格式……全走这里。
        return False, f"{type(exc).__name__}: {exc}", 0, 0, 0


def make_video_thumb(src: Path, dst: Path,
                     size: int = THUMB_SIZE) -> tuple[bool, str, int, int, int]:
    """从视频里抽一帧当缩略图。任何异常都吞掉并返回失败。

    流程是**两步**：
      1. ffmpeg 抽出一帧原始画面（存临时文件）
      2. PIL 把这一帧缩放成缩略图（跟图片走完全一样的链路）

    为什么不让 ffmpeg 直接输出最终缩略图：
    图片缩略图是 PIL 生成的（EXIF 方向修正、等比缩放、质量 72），
    视频帧如果由 ffmpeg 直接出，两类缩略图的观感/体积就不一致了。
    统一走 PIL，缩略图的长相才一致。

    ffmpeg 已经自己应用了旋转矩阵（iPhone 竖拍视频存成横向 + 旋转标记，
    ffmpeg 会转正），所以 PIL 这边不用再管方向。

    返回 (成功?, 失败原因, 宽, 高, 字节数)
    """
    if not PIL_OK:
        return False, "Pillow 未安装", 0, 0, 0
    if not videoframe.ffmpeg_available():
        return False, "ffmpeg 未安装（视频没有预览帧）", 0, 0, 0

    # 临时帧放哪？跟目标缩略图同一个目录 —— os.replace 要求同卷，
    # 放系统临时目录（/tmp）的话跨卷会失败。
    #
    # ⚠️ 抽出来的帧必须带 **.jpg 后缀**：PIL 是靠扩展名判断格式的，
    # 叫 ".frame.tmp" 的话 Image.open 会报 "unknown file extension: .tmp"。
    tmp_frame = dst.with_suffix(".frame.jpg")
    tmp_thumb = dst.with_suffix(".tmp")
    try:
        # ⚠️ 分桶目录（xx/）可能还不存在 —— 内容寻址的路径是
        # 第一次遇到这个 sha256 时才建的。ffmpeg 写不进去会报
        # "No such file or directory"，所以**必须先建目录**。
        dst.parent.mkdir(parents=True, exist_ok=True)

        duration = videoframe.probe_duration(src)
        picked = None
        reason = ""
        for seek in videoframe.seek_candidates(duration):
            ok, reason = videoframe.extract_frame(src, tmp_frame, size=size * 2,
                                                  seek=seek)
            if not ok:
                continue
            # 抽到黑帧就换下一个时间点重试（片头黑场很常见）
            if videoframe.is_dark_frame(tmp_frame):
                tmp_frame.unlink(missing_ok=True)
                continue
            picked = tmp_frame
            break

        if picked is None:
            # 候选点全试完都没成功。可能是黑帧，也可能是真的解不开。
            # 最后一个原因留着报错。
            return False, reason or "抽不到可用帧", 0, 0, 0

        with Image.open(picked) as im:
            if im.mode not in ("RGB", "L"):
                im = im.convert("RGB")
            im.thumbnail((size, size))  # 等比缩放，不裁切
            dst.parent.mkdir(parents=True, exist_ok=True)
            im.save(tmp_thumb, format="JPEG", quality=THUMB_QUALITY, optimize=True)
            os.replace(tmp_thumb, dst)
            return True, "", im.width, im.height, dst.stat().st_size
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}", 0, 0, 0
    finally:
        # 临时文件一定要清掉 —— .frame.tmp 不在 prune_orphan_files 的清理范围里
        # （它只清 *.tmp，不清 *.frame.tmp）
        tmp_frame.unlink(missing_ok=True)
        tmp_thumb.unlink(missing_ok=True)


def probe_jpeg_size(path: Path) -> tuple[int, int] | None:
    """读一个 JPEG 的宽高。读不出来返回 None。

    干什么用：崩溃恢复。
    缩略图是**内容寻址**的（路径由源文件的 sha256 推导），
    所以「文件在磁盘上」本身就说明「它是这个源文件对应的缩略图」。
    崩溃时事务回滚了、thumbs 表里没有记录，但文件已经写好了 ——
    这时把宽高读出来补进表里就行，不用重新抽一遍帧。
    """
    try:
        with Image.open(path) as im:
            return im.width, im.height
    except Exception:
        return None


def _make_thumb(src: Path, rel_path: str, dst: Path,
                size: int) -> tuple[bool, str, int, int, int]:
    """按文件类型选生成方式：视频走 ffmpeg 抽帧，图片走 PIL。"""
    if videoframe.is_video(rel_path):
        return make_video_thumb(src, dst, size)
    return make_thumb(src, dst, size)


def ensure_thumbs(con: sqlite3.Connection, root: str, cache_dir: Path,
                  size: int = THUMB_SIZE,
                  progress: Any = None, on_error: Any = None,
                  stop_check: Any = None) -> dict[str, int]:
    """给所有素材补上缩略图。已有且没过期的直接复用。

    progress: 可选回调 progress(done, total)，**每完成一个**报一次
               （阶段46：以前是每 10 张 —— 界面上看着是 50、100 这样跳的）。
    on_error: 可选回调 on_error(path, stage, reason)，记下失败原因。
    stop_check: 可选回调 stop_check() -> bool。每 50 张（提交点）问一次，
                返回 True 就停下来（提交已做的部分然后返回）。
                用于「暂停」—— 抽帧是最慢的一步，必须能中断。

    返回 {"generated": 新生成数, "reused": 复用数, "failed": 失败数, "stopped": 是否提前停了}
    """
    stats = {"generated": 0, "reused": 0, "failed": 0, "stopped": 0}
    if not PIL_OK:
        return stats

    cache_dir = Path(cache_dir)
    rows = con.execute(
        "SELECT a.asset_id, a.path, a.sha256, a.mtime, t.thumb_path, t.src_mtime "
        "FROM assets a LEFT JOIN thumbs t ON t.asset_id = a.asset_id"
    ).fetchall()
    total = len(rows)
    if progress:
        progress(0, total)

    # 显式管事务：连接是 isolation_level=None（autocommit），
    # 每条 INSERT 单独提交就是 2000 次 fsync，慢得离谱。
    # 所以自己 BEGIN，每 50 张提交一次。
    con.execute("BEGIN IMMEDIATE")
    try:
        # 同一份内容只存一张图（内容寻址），所以同一批里
        # 相同 sha256 的文件不用重复生成 —— 记一下已做过的。
        done_shas: dict[str, tuple[int, int, int]] = {}

        def upsert_row(asset_id: int, sha: str, rel_path: str,
                       w: int, h: int, b: int, mtime: float) -> None:
            """每个 asset 都要有自己的 thumbs 行（行数 = 素材数），
            但它们可以指向同一个磁盘文件。"""
            con.execute(
                "INSERT INTO thumbs(asset_id, sha256, thumb_path, width, height, bytes, src_mtime) "
                "VALUES(?,?,?,?,?,?,?) ON CONFLICT(asset_id) DO UPDATE SET "
                "sha256=excluded.sha256, thumb_path=excluded.thumb_path, "
                "width=excluded.width, height=excluded.height, "
                "bytes=excluded.bytes, src_mtime=excluded.src_mtime",
                (asset_id, sha, rel_path, w, h, b, mtime),
            )

        for i, r in enumerate(rows, start=1):
            rel = thumb_rel(r["sha256"])
            dst = cache_dir / rel
            src = Path(root) / r["path"]

            # ── 缓存有效性判据（阶段5.1 改过）──
            #
            # 原来是三条都要成立：表里有记录 且 src_mtime 没变 且 文件在磁盘上。
            # 崩溃时事务回滚了、表里没记录，但文件**已经写好了** ——
            # 于是第一条不成立，把已经抽好的帧又抽了一遍。
            # 3 万个视频重抽一次 = 白干 100 分钟。
            #
            # 现在改成：**文件在磁盘上就算数**。
            # 缩略图是内容寻址的，路径 = f(源文件 sha256, 算法版本)，
            # 所以「文件在正确的路径上」本身就说明它对应该源文件的当前内容。
            # 表里的记录只是元数据（宽高、字节数），缺了能从文件本身读回来。
            #
            # ⚠️ src_mtime 还是要比：源文件 mtime 变了（被 touch 过）
            #    缩略图内容虽然一样，也得把元数据同步一下。

            # 情况 1：同一批里刚生成过（内容相同的另一个文件）
            if r["sha256"] in done_shas:
                width, height, byte_size = done_shas[r["sha256"]]
                stats["reused"] += 1
                upsert_row(r["asset_id"], r["sha256"], rel,
                           width, height, byte_size, r["mtime"])

            # 情况 2：磁盘上已经有这个内容寻址的文件
            elif dst.is_file():
                # 表里的记录已经是当前路径、且 src_mtime 没变 → 什么都不用做。
                # （这是最常见的情况：重复扫描全部命中缓存。
                #  特意不在这里 probe_jpeg_size —— 3 万个文件就是 3 万次
                #  PIL 开图，白花好几秒。）
                if r["thumb_path"] == rel and r["src_mtime"] == r["mtime"]:
                    stats["reused"] += 1
                else:
                    # 表里没记录（崩溃恢复）/ src_mtime 过期 / 路径是旧版本。
                    # 从文件本身把宽高读回来，补一条 / 同步一下。
                    dims = probe_jpeg_size(dst)
                    if dims:
                        width, height = dims
                        byte_size = dst.stat().st_size
                        stats["reused"] += 1
                        done_shas[r["sha256"]] = (width, height, byte_size)
                        upsert_row(r["asset_id"], r["sha256"], rel,
                                   width, height, byte_size, r["mtime"])
                    else:
                        # 文件坏了（理论上不会：生成走的是「写临时文件 + 改名」，
                        # 改名是原子的，所以 dst 要么不存在要么是完整的）。
                        # 真遇到了就删掉重抽。
                        dst.unlink(missing_ok=True)
                        ok, reason, width, height, byte_size = _make_thumb(
                            src, r["path"], dst, size)
                        if ok:
                            stats["generated"] += 1
                            done_shas[r["sha256"]] = (width, height, byte_size)
                            upsert_row(r["asset_id"], r["sha256"], rel,
                                       width, height, byte_size, r["mtime"])
                        else:
                            stats["failed"] += 1
                            if on_error:
                                on_error(r["path"], "thumb", reason)

            # 情况 3：没有缓存 —— 生成
            else:
                # 阶段5.1：视频走 ffmpeg 抽帧，图片走 PIL。
                # 视频原来在这条路上是必然失败的（PIL 打不开 mp4），
                # 现在有专门的抽帧路径了。
                ok, reason, width, height, byte_size = _make_thumb(
                    src, r["path"], dst, size)
                if not ok:
                    stats["failed"] += 1
                    if on_error:
                        on_error(r["path"], "thumb", reason)
                    width = height = byte_size = 0
                else:
                    stats["generated"] += 1
                    done_shas[r["sha256"]] = (width, height, byte_size)

                if width:
                    upsert_row(r["asset_id"], r["sha256"], rel,
                               width, height, byte_size, r["mtime"])

            # 进度按循环序号 i 报，不是按 generated 计数 ——
            # 命中缓存（reused）和失败的项也要算进去，
            # 否则「全部命中缓存」时进度条会一直停在 0% 直到最后一刻。
            #
            # ⚠️ 阶段46：**每完成一个就报一次，而且立刻提交**。
            #
            #    以前是「每 10 个报 + 每 50 个提交」——
            #    关键是那个**提交**：进度写进当前事务，
            #    而前端是**另一个连接**在轮询 → 不提交它就看不见
            #    → 界面上是 50、100、150 这样跳的
            #    （用户 2026-12-10 反馈：「完成一个显示一个」）。
            #
            #    提交提到「每完成一个」的成本：一次 fsync（几毫秒），
            #    比生成一张缩略图（视频走 ffmpeg，要零点几秒到几秒）小得多。
            if progress:
                progress(i, total)
            con.commit()
            con.execute("BEGIN IMMEDIATE")
            # 提交点 = 安全点。这里问一次要不要停。
            # ⚠️ 必须在提交**之后**才停 —— 停下时手上的事务
            #    已经落库了，下次继续不会白抽一遍。
            if stop_check is not None and stop_check():
                stats["stopped"] = 1
                break
        con.commit()
    except Exception:
        con.rollback()
        raise

    if progress and not stats["stopped"]:
        progress(total, total)
    return stats


def prune_orphan_files(con: sqlite3.Connection, cache_dir: Path) -> int:
    """删掉 thumbs 表里已经没人引用的缩略图文件（比如原图被删了）。"""
    cache_dir = Path(cache_dir)
    if not cache_dir.is_dir():
        return 0
    known = {r[0] for r in con.execute("SELECT thumb_path FROM thumbs")}
    removed = 0
    for p in cache_dir.rglob("*.jpg"):
        if p.name.startswith("._"):
            continue  # macOS AppleDouble 垃圾文件，不归我们管
        if str(p.relative_to(cache_dir)) not in known:
            p.unlink(missing_ok=True)
            removed += 1
    for p in cache_dir.rglob("*.tmp"):
        p.unlink(missing_ok=True)  # 上次生成中断留下的半成品
    # 清掉空的分桶目录
    for d in list(cache_dir.iterdir()) if cache_dir.is_dir() else []:
        if d.is_dir() and not any(d.iterdir()):
            d.rmdir()
    return removed


def clear_thumbs(con: sqlite3.Connection, cache_dir: Path) -> None:
    """整库清空缩略图（换 root / 换缓存目录时用）。"""
    con.execute("DELETE FROM thumbs")
    con.commit()
    cache_dir = Path(cache_dir)
    if cache_dir.is_dir():
        for p in list(cache_dir.rglob("*.jpg")):
            # 阶段52：跳过 `._` 伴生文件（跟 prune_orphan_files 一个规矩）。
            #
            # ⚠️ `._xxx.jpg` 的后缀**也是 .jpg** —— 会被这个 glob 捞到。
            #    那是 macOS/exFAT 的伴生文件，不是我们生成的缩略图。
            if p.name.startswith("._"):
                continue
            p.unlink(missing_ok=True)
        for p in list(cache_dir.rglob("*.tmp")):
            p.unlink(missing_ok=True)
