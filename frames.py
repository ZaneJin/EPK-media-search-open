#!/usr/bin/env python3
"""阶段10：帧集 —— 按视频长度抽 N 帧，打包成 zip。

**帧集是干什么的**：一组覆盖整段视频内容的帧。
缩略图只有一张、还要挑「最好看的」，看不出一个视频里发生了什么；
帧集按视频长度均匀铺满整段时间，能看出
「这是个什么场景 / 谁在做什么 / 拍的是什么机位」。

⚠️ **这里不调用任何 AI**：抽帧全程是 ffmpeg 这个命令行工具在干活，
纯本地、纯离线。帧集是**给将来做内容分析时用的素材**，
生成本身不碰模型、不联网。

**跟缩略图的区别**（两者生命周期不同，所以分开放）：

| | 缩略图 | 帧集 |
|---|---|---|
| 数量 | 每个素材 1 张 | 每个视频 N 张（N 跟时长走） |
| 目标 | 人看，要好看 | 模型看，要覆盖 |
| 大小 | 400px | 1280px（模型要能读 slate 上的字） |
| 失败处理 | 失败就没预览，不影响别的 | 同左 |

**为什么打包成 zip 而不是散文件**：
外置 exFAT 盘的分配单位是 1MB —— 一张 127KB 的帧散着放，实际占盘 1MB。
8 帧散存 = 8MB；打包成一个文件 = 1MB（实测放大 0.2%）。
而且 zip 自带 CRC32，文件损坏能被发现。

**为什么 zip 用「不压缩」**：
JPEG 本身就是压缩数据，再压一遍压不动（压缩率 0~2%）。
不压缩省 CPU，而且解压出来字节数 1:1 —— AI 脚本可以直接
`zipfile` 读成 bytes 喂给模型，**不落盘、磁盘零占用**。

**并发模型**：线程池 + subprocess。
ffmpeg 是外部进程，不受 Python 的 GIL 限制，所以线程池就够，
不用进程池（进程池要重新加载 ffmpeg 环境，麻烦）。

这个模块只依赖标准库 + videoframe（+ 可选的 PIL 读图片宽高）。
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import tempfile
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import videoframe

# 帧集在数据目录里的子目录名。
FRAME_DIRNAME = "frames"

# 抽帧算法版本号。改抽帧规则（改帧数公式、改尺寸、改质量）就 +1。
#
# 为什么版本号要写在**路径**里：改了算法以后旧帧集就过期了，
# 但「过期」这件事光看 DB 是看不出来的 —— 崩溃恢复时事务回滚了，
# 表里没记录，磁盘上那个 zip 却还在。只有文件名能证明
# 「这个 zip 是当前算法生成的」。路径带版本 → 改了算法路径就变 →
# 旧的自动当孤儿清掉，用户不用手动删。
#
# 阶段18：2 —— 每帧多记了一个 yhigh（亮度）。
# 没有它就判不了黑帧，「有人帧占比」的分母剔不掉黑帧。
FRAME_ALGO_VER = 2

# 帧的最长边像素。模型要能读 slate 上的字、看清人脸，400px 不够。
FRAME_SIZE = 1280
# mjpeg 质量 2~31，越小越好。实测 1280px 下：
#   q3=127KB  q4=105KB  q5=92KB  q6=81KB
FRAME_QUALITY = 3

# 并发数。默认取 CPU 核数 —— 实测这台机器（10 核）上：
#   1 线程 → 10.8 帧/秒    4 并发 → 40.5    8 并发 → 57.2   10 并发 → 60.8
# 再往上（12 并发 → 67.5）提升有限，反而跟别的活抢 CPU。
DEFAULT_WORKERS = 0        # 0 = 自动按 CPU 核数

# 档位 → 路径里的短名字。
# ⚠️ **档位必须写进路径**：换了档位意味着要抽的帧数不一样，
#    如果路径不变，第二次扫描会以为「帧集还在」直接复用 ——
#    结果是拿到了上一档的帧数（标准档 10 帧 vs 精细档 19 帧）。
#    写进路径 → 换档位就是换路径 → 旧的自动成孤儿被清理。
TIER_TAGS = {"standard": "std", "fine": "fine", "dense": "dense"}


def tier_tag(tier: str) -> str:
    return TIER_TAGS.get(tier, TIER_TAGS["standard"])


# zip 里每帧的文件名格式。
MEMBER_FMT = "{idx:03d}.jpg"
META_NAME = "meta.json"

# 写库批量提交的间隔（多少个视频攒一批）。
DB_BATCH = 50


def frames_dir(data_dir: Path | str) -> Path:
    """帧集目录。放在**数据目录**里 —— 项目跟着走，换电脑帧也还在。"""
    return Path(data_dir) / FRAME_DIRNAME


def frame_zip_rel(sha256: str, tier: str = "standard") -> str:
    """帧集 zip 的相对路径（相对数据目录）。

    前两位做分桶 —— 否则一个目录下塞几万个 zip，某些文件系统会变慢。
    档位也写进去 —— 换档位就是换路径（理由见 TIER_TAGS 上面）。
    """
    tag = tier_tag(tier)
    return (f"{FRAME_DIRNAME}/{sha256[:2]}/"
            f"{sha256}.v{FRAME_ALGO_VER}.{tag}.zip")


def default_workers() -> int:
    """默认并发数。CPU 核数，至少 2。"""
    if DEFAULT_WORKERS > 0:
        return DEFAULT_WORKERS
    n = os.cpu_count() or 4
    return max(2, min(n, 10))


# ---------- 读 ----------

def read_meta(zip_path: Path | str) -> dict[str, Any] | None:
    """读 zip 里的 meta.json。zip 坏了/不存在返回 None。"""
    try:
        with zipfile.ZipFile(str(zip_path)) as z:
            with z.open(META_NAME) as f:
                return json.loads(f.read().decode("utf-8"))
    except (OSError, KeyError, ValueError, zipfile.BadZipFile):
        return None


def list_frames(data_dir: Path | str, rel_path: str) -> list[dict[str, Any]]:
    """列出某个帧集里的所有帧（从 zip 的 meta.json 读）。"""
    meta = read_meta(Path(data_dir) / rel_path)
    if not meta:
        return []
    return list(meta.get("frames") or [])


# ---------- 抽 ----------

def _jpeg_size(path: Path) -> tuple[int, int]:
    """读 JPEG 宽高。读不出来返回 (0, 0)。

    只读文件头（PIL 的 lazy open），不解码整张图，很便宜。
    """
    try:
        from PIL import Image
        with Image.open(path) as im:
            return im.width, im.height
    except Exception:
        return 0, 0


def extract_frame_set(src: Path, sha256: str, out_zip: Path,
                      size: int = FRAME_SIZE, quality: int = FRAME_QUALITY,
                      threads: int = 1, tier: str = "standard") -> tuple[bool, str, dict[str, Any]]:
    """抽一个视频的帧集，写成 zip。返回 (成功?, 原因, meta)。

    **这个函数在 worker 线程里跑** —— 它只碰磁盘，
    **绝对不能碰 sqlite 连接**（sqlite 连接不是线程安全的，
    两个线程写同一个库必然 "database is locked"）。

    临时帧写在**系统临时目录**（内置 APFS 盘，4KB 簇）而不是数据目录 ——
    exFAT 是 1MB 簇，临时帧散着放会白占 8 倍空间。
    最后打包成一个文件写进数据目录（顺序写，只占 1 个簇）。

    ### 阶段18：每帧记下亮度
    抽帧的同时用 signalstats 量一下**这一帧的有效画面的亮度**（YHIGH），
    写进 meta 的每一项。这样后面判「空镜」时，
    能把**黑帧**（真的没内容）从「有人帧占比」的分母里剔出去 ——
    黑帧不是「没人」，是「没信息」，算进去会误判。

    代价：零。signalstats 是 ffmpeg 的滤镜，跟抽帧在**同一次调用**里做完。
    """
    duration = videoframe.probe_duration(src)
    times = videoframe.plan_frames(duration, tier)
    if not times:
        return False, "拿不到视频时长（ffprobe 读不出来）", {}

    tmp_dir = Path(tempfile.mkdtemp(prefix="mmframes_"))
    try:
        members: list[dict[str, Any]] = []
        for idx, t in enumerate(times):
            jpg = tmp_dir / MEMBER_FMT.format(idx=idx)
            # 亮度跟抽帧同一次 ffmpeg 调用出来（不额外跑进程）。
            stat: list[float | None] = []
            ok, reason = videoframe.extract_frame(
                src, jpg, size=size, seek=t, fast=True, threads=threads,
                quality=quality, yhigh_out=stat)
            if not ok:
                # 快速模式（只解关键帧）在个别文件上会失败，
                # 退回精确 seek 再试一次 —— 慢一点但更保险。
                stat = []
                ok, reason = videoframe.extract_frame(
                    src, jpg, size=size, seek=t, fast=False, threads=threads,
                    quality=quality, yhigh_out=stat)
            if not ok:
                continue
            w, h = _jpeg_size(jpg)
            members.append({
                "idx": len(members),
                "member": MEMBER_FMT.format(idx=idx),
                "t": round(t, 3),
                "w": w, "h": h,
                "bytes": jpg.stat().st_size,
                # 阶段18：这一帧的最亮 10% 像素的亮度。
                # 拿不到（老版本 ffmpeg / 读不出来）就是 None = 「没测过」。
                "yhigh": stat[0] if stat else None,
            })

        if not members:
            return False, "一帧都没抽出来", {}

        meta = {
            "algo_ver": FRAME_ALGO_VER,
            "tier": tier,
            "sha256": sha256,
            "source": src.name,
            "duration_s": round(duration, 3) if duration else None,
            "size": size,
            "quality": quality,
            "frame_count": len(members),
            # ⚠️ 这些是**请求**的时刻。实际拿到的帧可能早一点
            #    （快速模式只解关键帧，误差 ≤ 一个 GOP，实测这批素材 1 秒）。
            "times_are_approximate": True,
            "frames": members,
        }

        # 打包。STORED = 不压缩（JPEG 压不动），解压出来字节数 1:1。
        out_zip.parent.mkdir(parents=True, exist_ok=True)
        tmp_zip = out_zip.with_name(out_zip.name + ".tmp")
        with zipfile.ZipFile(tmp_zip, "w", zipfile.ZIP_STORED) as z:
            for m in members:
                z.write(tmp_dir / m["member"], m["member"])
            z.writestr(META_NAME, json.dumps(meta, ensure_ascii=False,
                                             indent=1))
        # 原子替换 —— 写到一半崩溃不会留下半个 zip 被当成有效的。
        os.replace(tmp_zip, out_zip)
        total = out_zip.stat().st_size
        meta["zip_bytes"] = total
        return True, "", meta
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


# ---------- 并发引擎 ----------

def ensure_frame_sets(con: sqlite3.Connection, root: str, data_dir: Path | str,
                      size: int = FRAME_SIZE, quality: int = FRAME_QUALITY,
                      workers: int = 0, force: bool = False,
                      tier: str = "standard",
                      progress: Any = None, on_error: Any = None,
                      stop_check: Any = None) -> dict[str, Any]:
    """给所有视频素材生成帧集。已有且没过期的直接复用。

    progress: 可选回调 progress(done, total)，每处理完一个视频调一次。
    on_error: 可选回调 on_error(path, reason)，记下失败原因。
    stop_check: 可选回调 stop_check() -> bool，返回 True 就停下来。
                用于「暂停」。
    tier: 抽帧档位（standard / fine / dense）。换了档位就是换一套帧 ——
          路径里带档位，所以旧档位的帧自动成孤儿被清理。

    返回 {"generated": 新生成数, "reused": 复用数, "failed": 失败数,
          "skipped": 非视频素材数, "stopped": 是否提前停了}
    """
    stats = {"generated": 0, "reused": 0, "failed": 0, "skipped": 0,
             "stopped": 0}
    fdir = frames_dir(data_dir)

    # 查要处理的视频素材。
    # ⚠️ 判断「是不是视频」靠**扩展名**，不靠 ffprobe ——
    #    每个文件都跑一次 ffprobe 太慢（几万文件 = 好几分钟）。
    rows = con.execute(
        "SELECT a.asset_id, a.path, a.sha256, a.mtime, "
        "       f.zip_path, f.algo_ver, f.sha256 AS f_sha, f.tier AS f_tier "
        "FROM assets a LEFT JOIN frame_sets f ON f.asset_id = a.asset_id"
    ).fetchall()

    todo: list[dict[str, Any]] = []
    for r in rows:
        if not videoframe.is_video(r["path"]):
            stats["skipped"] += 1
            continue
        # 复用条件：版本、档位、内容身份都对得上，且 zip 真的在磁盘上。
        # ⚠️ 档位必须比对 —— 用户从「标准」改成「精细」，
        #    帧数要从 10 帧变 19 帧，直接复用旧的就不对了。
        if (not force and r["zip_path"]
                and r["algo_ver"] == FRAME_ALGO_VER
                and (r["f_tier"] or "standard") == tier
                and r["f_sha"] == r["sha256"]
                and (Path(data_dir) / r["zip_path"]).is_file()):
            stats["reused"] += 1
            continue
        todo.append(dict(r))

    if not todo:
        return stats

    total = len(todo)
    if progress:
        progress(0, total)

    # ⚠️ **按 sha256 去重**：内容相同的两个视频（重复素材），
    #    帧集路径也一样 —— 并发抽的话两个线程会同时写同一个 zip。
    #    只跑一个，另一个直接复用它的结果。
    by_sha: dict[str, list[dict[str, Any]]] = {}
    for r in todo:
        by_sha.setdefault(r["sha256"], []).append(r)

    n_workers = workers if workers > 0 else default_workers()
    done = 0
    stopped = False
    batch: list[tuple[dict[str, Any], str, dict[str, Any]]] = []

    def flush() -> None:
        """把攒下的结果写进库。一批一次事务。"""
        if not batch:
            return
        # ⚠️ 这里**不能**长时间持有写事务 ——
        #    收集结果的时候 worker 还在跑，
        #    抱着写锁会让搜索接口（读）变慢。
        #    所以只在真正写的那一瞬间开事务，写完立刻提交。
        con.execute("BEGIN IMMEDIATE")
        try:
            for row, _zip_rel, meta in batch:
                con.execute(
                    "INSERT INTO frame_sets(asset_id, sha256, zip_path, "
                    "frame_count, duration_s, algo_ver, tier, total_bytes, "
                    "meta_json) "
                    "VALUES(?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(asset_id) DO UPDATE SET "
                    "sha256=excluded.sha256, zip_path=excluded.zip_path, "
                    "frame_count=excluded.frame_count, "
                    "duration_s=excluded.duration_s, algo_ver=excluded.algo_ver, "
                    "tier=excluded.tier, "
                    "total_bytes=excluded.total_bytes, "
                    "meta_json=excluded.meta_json",
                    (row["asset_id"], row["sha256"],
                     _zip_rel, meta.get("frame_count", 0),
                     meta.get("duration_s"), FRAME_ALGO_VER, tier,
                     meta.get("zip_bytes", 0),
                     json.dumps(meta, ensure_ascii=False)),
                )
            con.commit()
        except Exception:
            con.rollback()
            raise
        batch.clear()

    def work(item: tuple[str, dict[str, Any]]) -> tuple[str, dict[str, Any],
                                                          bool, str]:
        """worker 线程里的活：只碰磁盘，不碰数据库。"""
        sha, row = item
        src = Path(root) / row["path"]
        out_zip = Path(data_dir) / frame_zip_rel(sha, tier)
        ok, reason, meta = extract_frame_set(
            src, sha, out_zip, size=size, quality=quality, threads=1, tier=tier)
        return sha, meta, ok, reason

    with ThreadPoolExecutor(max_workers=n_workers) as pool:
        # 按 sha 分组，同 sha 只提交一个任务。
        # ⚠️ `rows` 这个名字别跟外层的查询结果重名 —— 重名了
        #    下面 `rows[0]` 取到的就是「这一组里的第一个素材」，
        #    读代码的时候极易看错。
        futures = {pool.submit(work, (sha, group[0])): sha
                   for sha, group in by_sha.items()}
        pending = set(futures.keys())

        while pending:
            finished = {f for f in pending if f.done()}
            if not finished:
                # 没有任务完成 → 睡一小会儿再看。
                # ⚠️ 不能 busy-wait —— 10 个 ffmpeg 在跑的时候，
                #    CPU 全被它们占了，主线程再空转会抢 CPU。
                time.sleep(0.05)
                continue
            for fut in finished:
                pending.discard(fut)
                sha, meta, ok, reason = fut.result()
                # 同一个 sha 的其它素材复用这个结果。
                for row in by_sha[sha]:
                    if ok:
                        batch.append((row, frame_zip_rel(sha, tier), meta))
                        stats["generated"] += 1
                    else:
                        stats["failed"] += 1
                        if on_error:
                            on_error(row["path"], reason)
                done += 1

            if len(batch) >= DB_BATCH:
                flush()

            if progress:
                progress(done, total)

            # 暂停检查点：**每处理完一个视频问一次**。
            # 单个视频最多 16 帧 × 0.1 秒 = 1.6 秒，所以暂停最多迟 1.6 秒。
            if stop_check is not None and stop_check():
                stopped = True
                # ⚠️ **必须取消排队中的任务**！
                #    不取消的话，线程池退出时会等所有排队任务跑完 ——
                #    暂停一个一万个视频的项目要等几十分钟，
                #    「暂停」就变成了「暂停完才停」。
                for f in pending:
                    f.cancel()
                break

    flush()
    stats["stopped"] = 1 if stopped else 0
    return stats


def prune_orphan_zips(con: sqlite3.Connection, data_dir: Path | str) -> int:
    """删掉表里已经没人引用的帧集 zip（源文件被删了 / 改了内容）。"""
    fdir = frames_dir(data_dir)
    if not fdir.is_dir():
        return 0
    known = {r[0] for r in con.execute("SELECT zip_path FROM frame_sets")}
    removed = 0
    for p in fdir.rglob("*.zip"):
        # 阶段52：跳过 `._` 伴生文件（跟 thumbs.prune_orphan_files 一个规矩）。
        #
        # ⚠️ `._xxx.v2.std.zip` 的后缀**也是 .zip** —— 它会被这个 glob 捞到。
        #    它不是我们的帧集（表里没有它），以前会被当成「没人引用的孤儿」删掉。
        #    删了它 macOS 还会再生成一个 —— 白折腾。
        if p.name.startswith("._"):
            continue
        rel = str(p.relative_to(Path(data_dir)))
        if rel not in known:
            p.unlink(missing_ok=True)
            removed += 1
    # 清掉空的分桶目录
    for d in list(fdir.iterdir()) if fdir.is_dir() else []:
        if d.is_dir() and not any(d.iterdir()):
            d.rmdir()
    return removed
