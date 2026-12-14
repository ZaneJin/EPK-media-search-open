#!/usr/bin/env python3
"""阶段5.1：视频抽帧（ffmpeg）。

职责边界（为什么要单独一个模块）：
    videoframe.py  只管「怎么用 ffmpeg 解出一帧」——
                   探测时长、选时间点、跑命令、判成功失败。
    thumbs.py      管「缓存策略」——
                   什么时候重建、存哪、怎么判过期、要不要复用。
    两者的失败模式完全不同（ffmpeg 可能没装、可能超时、可能撞上坏文件），
    分开放，缓存策略那套逻辑就不会被 ffmpeg 的细节污染。

支持的格式：mp4 / mov / mxf（用户后续提供的素材就是这几种）。
.R3D **不支持** —— 要专门转码，且素材里没有这个格式。

依赖边界：这个模块只依赖标准库 + 外部 ffmpeg 二进制，
不 import 核心层（mini_media_db），也不 import PIL。
核心层要保持 `python3 -I` 能跑，派生数据层的依赖不能漏进去。
"""
from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
from pathlib import Path

# 视频扩展名（小写，不含点）。
# 判定靠扩展名而不是 ffprobe 探测：扫描时每个文件都跑一次 ffprobe 太慢，
# 而素材库里的视频后缀是明确的。ffprobe 留到真要抽帧时才用。
VIDEO_EXTS = frozenset({"mp4", "mov", "mxf", "m4v", "avi", "mkv", "webm"})

# ffmpeg 超时。抽一帧正常在 0.3~2 秒，超过 30 秒基本是坏文件卡死了。
EXTRACT_TIMEOUT = 30
# ffprobe 只读元数据，应该很快。给 10 秒够宽松了。
PROBE_TIMEOUT = 10

# 抽帧时间点 = 时长的这个比例。
# 为什么不是开头：片头常有黑场或淡入，DJI Action 这类运动相机尤其明显，
# 在 0 秒抽大概率得到一张纯黑图，用户看着像「坏了」。
SEEK_FRACTION = 0.1
# 抽帧时间点的上限。时长 10 分钟的视频，10% 是 1 分钟，太深了；
# 越深的帧越要 seek，keyframe 找不到就得解码前面的内容，越慢。
SEEK_MAX_SECONDS = 30.0


def _tool(name: str, env_var: str) -> str | None:
    """找一个外部工具。优先用环境变量指定的绝对路径。

    环境变量存在的意义：ffmpeg 不在 PATH 上的时候（比如装在 /opt/homebrew/bin
    但用户的 shell 没初始化），还能显式指定一下，不用改代码。
    """
    override = os.environ.get(env_var, "").strip()
    if override:
        p = Path(override).expanduser()
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
        return None
    return shutil.which(name)


def ffmpeg_bin() -> str | None:
    """ffmpeg 的路径。没装就返回 None（调用方负责降级，不抛异常）。"""
    return _tool("ffmpeg", "MINI_MEDIA_FFMPEG")


def ffprobe_bin() -> str | None:
    """ffprobe 的路径。"""
    return _tool("ffprobe", "MINI_MEDIA_FFPROBE")


def ffmpeg_available() -> bool:
    """能不能抽帧。页面上要提示用户「你的 ffmpeg 没装，所以视频没有预览帧」。"""
    return ffmpeg_bin() is not None


def is_video(path: str | os.PathLike[str]) -> bool:
    """这个路径是不是视频（按扩展名判断）。"""
    return Path(path).suffix.lower().lstrip(".") in VIDEO_EXTS


def probe_duration(src: str | os.PathLike[str]) -> float | None:
    """探测视频时长（秒）。拿不到就返回 None。

    为什么要时长：为了选一个「有内容」的时间点抽帧，而不是盲抽第 0 秒。
    （真实时长还要减去一点点，避免 seek 到最后一帧之后。）

    ffprobe 只读容器元数据，不解码，所以很快。
    """
    probe = ffprobe_bin()
    if not probe:
        return None
    cmd = [
        probe, "-v", "error",
        "-show_entries", "format=duration:stream=duration",
        "-of", "json",
        str(src),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              timeout=PROBE_TIMEOUT)
    except (subprocess.TimeoutExpired, OSError):
        return None
    if proc.returncode != 0:
        return None
    try:
        data = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        return None

    # 优先用 format.duration（整个文件）。
    # 拿不到就退到各条 stream 的 duration 取最大那个
    # （mxf 这类容器 format.duration 经常是 N/A）。
    for raw in [data.get("format", {}).get("duration")]:
        dur = _parse_seconds(raw)
        if dur is not None:
            return dur
    stream_durs = [_parse_seconds(s.get("duration"))
                    for s in data.get("streams", [])]
    stream_durs = [d for d in stream_durs if d is not None]
    return max(stream_durs) if stream_durs else None


def _parse_seconds(raw: object) -> float | None:
    """ffprobe 的时长字段 → 秒数。'N/A' / None / 非法值都当「拿不到」。"""
    if raw is None:
        return None
    try:
        val = float(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return val if val > 0 else None


def pick_seek_time(duration: float | None, fraction: float = SEEK_FRACTION) -> float:
    """选一个抽帧的时间点（秒）。

    - 时长拿不到 → 0.0（只能盲抽，能出图就行）
    - 否则取 时长 × fraction，并封顶 SEEK_MAX_SECONDS
    """
    if duration is None or duration <= 0:
        return 0.0
    return max(0.0, min(duration * fraction, SEEK_MAX_SECONDS))


# ---------- 阶段10：按视频长度规划抽帧点 ----------

# 抽帧规则。跟缩略图那套「挑一张最好看的」是**两码事**：
#   缩略图 = 给人看的一张预览图，要好看（避开黑场）
#   帧集   = 一组按视频长度均匀铺满整段内容的帧，要**覆盖**
#
# 帧数跟着视频长度走，靠一个「密度」公式而不是拍脑袋的表：
#
#   帧数 = ceil(有效区间长度 / 间隔)
#
# 间隔随长度增长（短片密、长片疏），因为长视频里相邻两秒的画面往往没区别，
# 而短视频每一秒都是新内容。
#
# ⚠️ 这里**没有任何 AI 调用**。抽帧全程是 ffmpeg 这个命令行工具在干活。
#    帧集的用途是将来给模型看（做内容分析时直接读 zip），
#    但生成本身是纯本地、纯离线的 —— 不调模型、不联网。
#
# 两档（用户可切）：
#   standard 标准 —— 帧够看出「这段视频讲了什么」，省空间
#   fine    精细 —— 帧更密，能看到更多细节，代价是空间翻倍
#
# 每一档的参数都集中在这里，改档位只要改这几个数。
FRAME_TIERS: dict[str, dict[str, float]] = {
    "standard": {
        "head_ratio": 0.03, "head_min": 2.0, "head_max": 8.0,
        "tail_ratio": 0.02, "tail_min": 1.0, "tail_max": 5.0,
        "interval_base": 6.0, "interval_div": 12.0,
        "interval_min": 12.0, "interval_max": 50.0,
        "count_min": 2, "count_max": 16,
    },
    "fine": {
        "head_ratio": 0.03, "head_min": 2.0, "head_max": 8.0,
        "tail_ratio": 0.02, "tail_min": 1.0, "tail_max": 5.0,
        "interval_base": 4.0, "interval_div": 24.0,
        "interval_min": 6.0, "interval_max": 30.0,
        "count_min": 3, "count_max": 32,
    },
    # 阶段17：密集档 —— 给**短片**加密抽帧。
    #
    # ⚠️ 为什么需要这一档（阶段15 文档 3.4 的那个坑）：
    #   抽帧密度是**按时长**算的，所以标准档对 15 秒以下的片子
    #   只给 2 帧 —— 实测这批素材 501 个视频里 332 个不到 15 秒。
    #   2 帧意味着「有人的帧占比」只能取 0 / 0.5 / 1，
    #   「占比 < 20% 判空镜」这个阈值就**形同虚设**
    #   （实际等价于「只要 1 帧里有人就不算空镜」）。
    #
    #   密集档改成**基本每秒一帧**（interval_div = 0 = 不随时长变），
    #   最少 6 帧 —— 这样 6 帧里 1 帧有人 = 16.7% < 20% → 判空镜，
    #   阈值终于名副其实。
    #
    #   interval_div = 0 表示「不随时长加间隔」（见 frame_count 的处理）。
    "dense": {
        "head_ratio": 0.03, "head_min": 1.0, "head_max": 8.0,
        "tail_ratio": 0.02, "tail_min": 0.5, "tail_max": 5.0,
        "interval_base": 0.5, "interval_div": 0,
        "interval_min": 1.0, "interval_max": 2.0,
        "count_min": 6, "count_max": 16,
    },
}
DEFAULT_TIER = "standard"


def tier_params(tier: str = DEFAULT_TIER) -> dict[str, float]:
    """取某一档的参数。档位名不认识就退回默认档。"""
    return FRAME_TIERS.get(tier, FRAME_TIERS[DEFAULT_TIER])


def frame_count(duration: float | None, tier: str = DEFAULT_TIER) -> int:
    """按视频时长算该抽几帧。

    时长拿不到 → 给最少帧数（盲抽，能出图就行）。
    """
    p = tier_params(tier)
    if duration is None or duration <= 0:
        return int(p["count_min"])
    _head, _tail, usable = _frame_window(duration, tier)
    # ⚠️ interval_div = 0 = 「不随时长加间隔」（密集档：基本每秒一帧）。
    #    以前直接 duration / interval_div 会除零。
    div = p["interval_div"]
    extra = (duration / div) if div else 0.0
    interval = min(max(p["interval_base"] + extra, p["interval_min"]), p["interval_max"])
    n = math.ceil(usable / interval)
    return max(int(p["count_min"]), min(int(p["count_max"]), n))


def _frame_window(duration: float,
                  tier: str = DEFAULT_TIER) -> tuple[float, float, float]:
    """算出「有效区间」= (片头跳过, 片尾跳过, 有效长度)。

    ⚠️ 跳过的时间**必须按比例夹紧**：
    1.1 秒的短视频，如果固定跳 2 秒头 + 1 秒尾，有效区间就成了负数，
    采样点会算到视频外面去（ffmpeg 只能返回最后一帧，或者直接失败）。
    所以片头最多跳「时长的 25%」，片尾最多跳「时长的 15%」。
    """
    p = tier_params(tier)
    head = min(max(duration * p["head_ratio"], p["head_min"]),
               p["head_max"], duration * 0.25)
    tail = min(max(duration * p["tail_ratio"], p["tail_min"]),
               p["tail_max"], duration * 0.15)
    usable = max(duration - head - tail, 0.1)
    return head, tail, usable


def plan_frames(duration: float | None,
                tier: str = DEFAULT_TIER) -> list[float]:
    """按视频时长规划抽帧的时间点（秒）。

    返回空列表 = 时长拿不到，调用方应该放弃抽帧
    （跟现有的缩略图逻辑不同 —— 缩略图时长拿不到还能盲抽 0 秒，
    但帧集没有「盲抽」的意义，宁可一帧都不给）。

    采样点在有效区间里**均匀取中点**：
    取中点而不是端点，是为了避开片头黑场和片尾淡出；
    均匀是为了让人（或模型）看到完整的时间线，而不是挤在前 1/3。
    """
    if duration is None or duration <= 0:
        return []
    head, _tail, usable = _frame_window(duration, tier)
    n = frame_count(duration, tier)
    step = usable / n
    return [head + (i + 0.5) * step for i in range(n)]

def seek_candidates(duration: float | None, count: int = 4) -> list[float]:
    """抽帧时间点的候选列表（从前往后试）。

    为什么要多个：片头黑场 / 淡入 / 字幕板都可能落在第一个候选点上。
    抽到黑图就换下一个点重试 —— 用户看到纯黑的预览会以为功能坏了。

    候选点按「时长比例」递增：10% → 30% → 50% → 70%，
    越往后越可能是有内容的地方（片头通常只占开头几秒）。
    最后一个候选兜底用「时长的 85%」（太靠后可能撞上片尾黑场）。
    """
    if duration is None or duration <= 0:
        # 时长未知 → 只能试几个固定偏移，覆盖「片头黑场」这个最常见的情况
        return [0.0, 1.0, 3.0, 8.0][:count]

    ratios = [SEEK_FRACTION, 0.3, 0.5, 0.7, 0.85][:count]
    out: list[float] = []
    for r in ratios:
        t = min(duration * r, SEEK_MAX_SECONDS)
        # 略微回退一点（除了 0 以外），避免正好落在关键帧边界上取到过渡画面
        t = max(0.0, t - 0.15) if t > 0 else 0.0
        if t not in out:
            out.append(t)
    return out


def frame_yhigh(path: str | os.PathLike[str]) -> float | None:
    """量一张图的**有效画面**亮度（YHIGH = 亮度的 90 分位，0~255）。

    读不出来返回 None（= 「没测过」，调用方按未知处理）。

    ### 为什么不直接用平均亮度（YAVG）

    实测四组画面（示例素材库）：

    | 画面 | YAVG | YHIGH | 该判黑帧？ |
    |---|---|---|---|
    | 纯黑场 | 0.0 | **0** | 是 |
    | 纯黑 + 一个小白块 | 2.0 | **0** | 是 |
    | 烛光餐厅（暗场景 + 上下黑边） | 17.2 | **39** | **否** |
    | 暗光监视器（YAVG 只有 19.9） | 19.9 | **58** | **否** |

    YAVG 会被黑边拉低（那帧带 24% 黑边，YAVG 17.2 而有效区是 26.5），
    也会被整体偏暗骗到 —— 用它会把真实的暗场景误判成黑帧。
    YHIGH 只看「最亮的那 10% 像素」，只要画面里有内容就 > 0。

    ### 为什么用 ffmpeg 而不是 PIL

    这个模块坚持「只依赖标准库 + ffmpeg 二进制」。
    signalstats 是 ffmpeg 自带的滤镜，不用装任何东西。

    ⚠️ **metadata=print:file=- 把结果写 stdout**，
    因为 ffmpeg 的 image2 输出器占着 stderr（写错误信息）。
    """
    ff = ffmpeg_bin()
    if not ff:
        return None
    cmd = [
        ff, "-nostdin", "-loglevel", "error",
        "-i", str(path),
        "-vf", "signalstats,metadata=print:file=-",
        "-f", "null", "-",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              timeout=EXTRACT_TIMEOUT)
    except (subprocess.TimeoutExpired, OSError):
        return None
    for line in (proc.stdout or "").splitlines():
        if "signalstats.YHIGH=" in line:
            try:
                return float(line.split("YHIGH=", 1)[1].strip().split()[0])
            except (IndexError, ValueError):
                continue
    return None


def extract_frame(src: str | os.PathLike[str], dst: str | os.PathLike[str],
                  size: int = 400, seek: float | None = None,
                  fast: bool = False, threads: int = 0,
                  quality: int = 3,
                  yhigh_out: list[float | None] | None = None
                  ) -> tuple[bool, str]:
    """从视频里抽一帧，写成 JPEG 存到 dst。返回 (成功?, 失败原因)。

    **任何失败都返回 False + 原因，不抛异常** ——
    派生数据失败绝不能拖垮主流程（跟缩略图一个道理）。

    参数：
        src     视频文件
        dst     输出 JPEG 的路径（扩展名可以不是 .jpg，格式由 -c:v mjpeg 指定）
        size    缩放后的最长边像素
        seek    抽帧时间点（秒）。None = 自己按时长算。
        fast    True = 快速模式（-skip_frame nokey，只解关键帧）。
        threads >0 = 限制 ffmpeg 用几个线程（0 = 不限制）。
        quality mjpeg 质量 2~31，越小越好（3 = 很好，5 = 稍差一点）。
        yhigh_out  可选。传一个长度为 1 的列表进去，
                    抽帧成功时会往里塞这一帧的亮度（YHIGH）。
                    **不额外跑 ffmpeg** —— signalstats 跟抽帧在同一次调用里做完。

    ⚠️ **threads 必须同时放在 -i 前后**：
    放 -i 之前 → 限制**解码器**；放 -i 之后 → 限制**编码器**。
    只放后面的话，解码器照样吃 4.5 个核 —— 并发抽帧时 10 个核被抢爆，
    实测并发只能到 2.7 倍（修正后 6.2 倍）。

    ⚠️ **fast 模式的代价**：只解关键帧，所以拿到的是「目标时刻之前最近的那个
    关键帧」，误差 ≤ 一个 GOP（实测这批素材 GOP = 1 秒）。
    对「给模型看画面」这个用途完全够 —— 模型要的是覆盖，不是精确到帧的时间戳。
    """
    ff = ffmpeg_bin()
    if not ff:
        return False, "ffmpeg 未安装（视频没有预览帧）"

    if seek is None:
        seek = pick_seek_time(probe_duration(src))

    cmd = [ff, "-nostdin", "-loglevel", "error"]
    if threads > 0:
        cmd += ["-threads", str(threads)]
    if fast:
        # 只解关键帧：跳过「从关键帧解到目标位置」那一段。
        # 实测单帧 351ms → 96ms（3.7 倍），画质几乎一样。
        cmd += ["-skip_frame", "nokey"]
    want_stats = yhigh_out is not None
    vf = "scale={0}:{0}:force_original_aspect_ratio=decrease".format(size)
    if want_stats:
        # signalstats + metadata=print:file=- 把亮度写 stdout，
        # image2 输出器写 stderr —— 两条通道互不干扰。
        vf += ",signalstats,metadata=print:file=-"
    cmd += [
        "-ss", f"{seek:.3f}",
        "-i", str(src),
        "-frames:v", "1",              # 只要一帧
        "-vf", vf,
        "-q:v", str(quality),           # mjpeg 质量 2~31，越小越好
    ]
    if threads > 0:
        cmd += ["-threads", str(threads)]
    cmd += [
        "-an",                         # 不要音频（省解码，也避免音频报错）
        "-f", "image2", "-c:v", "mjpeg",
        "-y", str(dst),                # -y 覆盖已有文件
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              timeout=EXTRACT_TIMEOUT)
    except subprocess.TimeoutExpired:
        return False, f"ffmpeg 超时（>{EXTRACT_TIMEOUT}s）"
    except OSError as exc:
        return False, f"ffmpeg 起不来: {exc}"

    if proc.returncode != 0:
        err = (proc.stderr or "").strip().splitlines()
        # 只留最后一行 —— ffmpeg 的报错通常前面一堆上下文，最后一行才是结论
        return False, "ffmpeg: " + (err[-1] if err else f"退出码 {proc.returncode}")

    if not Path(dst).is_file() or Path(dst).stat().st_size == 0:
        return False, "ffmpeg 没有输出帧"

    # 亮度：跟抽帧同一次 ffmpeg 调用里出来的（signalstats）。
    # 拿不到就留 None —— 调用方按「没测过」处理，不能当成黑帧。
    if yhigh_out is not None:
        yhigh_out.append(_parse_yhigh(proc.stdout))
    return True, ""


def _parse_yhigh(stdout: str) -> float | None:
    """从 signalstats 的输出里抠出 YHIGH。取不到返回 None。"""
    for line in (stdout or "").splitlines():
        if "signalstats.YHIGH=" in line:
            try:
                return float(line.split("YHIGH=", 1)[1].strip().split()[0])
            except (IndexError, ValueError):
                continue
    return None


def is_dark_frame(path: str | os.PathLike[str], threshold: float = 8.0) -> bool:
    """判断抽出来的帧是不是几乎全黑（真的没有内容）。

    判断亮度用**视频本身**的信号，不用 PIL —— 这个模块保持零第三方依赖。
    用 ffmpeg 的 signalstats 滤镜算 YUV 的亮度分布：

        ffmpeg -i <帧> -vf signalstats,metadata=print -f null -

    ### 为什么用 YHIGH 而不是 YAVG（阶段18 实测出来的）

    **YAVG（平均亮度）会被黑边和整体偏暗骗到。** 实测四组画面：

    | 画面 | YAVG | YHIGH | 该判黑帧？ |
    |---|---|---|---|
    | 纯黑场 | 0.0 | **0** | 是 |
    | 纯黑 + 一个小白块 | 2.0 | **0** | 是 |
    | 烛光餐厅（暗场景 + 上下黑边） | 17.2 | **39** | **否** |
    | 暗光监视器（YAVG 只有 9.1） | 19.9 | **58** | **否** |

    - 「烛光餐厅」那帧**带 24% 的黑边**，YAVG 被拉低到 17.2，
      有效画面区的实际亮度是 26.5 —— 差 54%。
    - 「暗光监视器」YAVG 只有 19.9，但画面里明明有笔记本电脑的亮屏。

    用 YAVG 会把**真实的暗场景误杀成黑帧**（电影特辑那批素材里
    实测 596 帧有 11 帧 YAVG < 12，全是这种误判）。

    **YHIGH（亮度的 90 分位）没这个问题**：
    - 只要画面里有 10% 以上的像素是亮的，它就 > 0；
    - 纯黑场、哪怕纯黑里只有一个小 logo，它的 90 分位仍然是 0。

    阈值 8 的来历：电影特辑 596 帧实测 YHIGH 最小值是 26，
    零误伤；纯黑场是 0。8 留足了安全余量。

    为什么需要这个：DJI Action 这类运动相机的片头常有 1~2 秒黑场或淡入，
    在那附近抽帧会得到纯黑图，用户以为功能坏了。
    检测到黑帧就换个时间点再抽一次。
    """
    ff = ffmpeg_bin()
    if not ff:
        return False
    cmd = [
        ff, "-nostdin", "-loglevel", "error",
        "-i", str(path),
        # ⚠️ `file=-` 是必须的：metadata 的打印级别是 INFO，
        #    不加它的话 -loglevel error 会把输出**全压掉** ——
        #    老代码用 stderr + error 级别，结果永远读不到值
        #    （is_dark_frame 因此一直返回 False，从没真正工作过）。
        "-vf", "signalstats,metadata=print:file=-",
        "-f", "null", "-",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=EXTRACT_TIMEOUT)
    except (subprocess.TimeoutExpired, OSError):
        return False
    if proc.returncode != 0:
        return False
    # 输出形如：lavfi.signalstats.YHIGH=39.000000（在 stdout 上）
    yhigh = _parse_yhigh(proc.stdout)
    if yhigh is not None:
        return yhigh < threshold
    # 拿不到 YHIGH → 退回 YAVG（老逻辑，总比直接说「不黑」强）
    for line in (proc.stdout or "").splitlines():
        if "signalstats.YAVG=" in line:
            try:
                yavg = float(line.split("YAVG=", 1)[1].strip().split()[0])
            except (IndexError, ValueError):
                continue
            return yavg < threshold
    return False


if __name__ == "__main__":
    # 自测：python3 videoframe.py <视频路径>
    import sys
    if len(sys.argv) < 2:
        print("用法: python3 videoframe.py <视频路径>")
        sys.exit(2)
    src = sys.argv[1]
    print("是视频吗:", is_video(src))
    print("ffmpeg:", ffmpeg_bin())
    dur = probe_duration(src)
    print("时长:", dur)
    seek = pick_seek_time(dur)
    print("抽帧时间点:", seek)
    out = Path("/tmp/mm54/_probe.jpg")
    out.parent.mkdir(parents=True, exist_ok=True)
    ok, reason = extract_frame(src, out, 400, seek=seek)
    print("抽帧:", ok, reason)
    if ok:
        print("  输出:", out, out.stat().st_size, "字节")
        print("  是黑帧吗:", is_dark_frame(out))
