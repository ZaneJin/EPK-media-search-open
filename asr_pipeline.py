#!/usr/bin/env python3
"""阶段11：转写管线 —— 抽音轨 → VAD → 转写 → 写库。

这个模块是「主程序」侧的实现，负责编排；
**模型推理本身**在另一个 venv 里跑（asr_batch_worker.py），两边用 JSON 契约通信。

为什么分开跑：
    主程序跑在用户的 venv（Python 3.15，纯标准库 + fastapi）。
    MLX 需要 Python 3.12/3.13（onnxruntime 没有 cp315 的轮子）。
    硬塞进一个进程会让整个主程序绑死在一个 Python 版本上。

为什么 worker 要**常驻**：
    模型冷启动约 10 秒。1000 个文件各起一个进程，光冷启动就是 2.8 小时。
    所以这里起一个长驻子进程，把文件一个个喂给它。

连接策略（跟 jobs.py 一致）：
    转写期间**不能长时间持有写锁** —— 否则搜索接口会被挡 6 小时。
    所以每转写完一个文件就提交一次。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Callable

import transcript as tx
from videoframe import VIDEO_EXTS

# AI venv 的位置（Python 3.12 + MLX）。
# ⚠️ 故意**不**写死绝对路径到项目里 —— 项目可能在别的盘上。
# 环境变量可以覆盖。
DEFAULT_AI_ENV = Path.home() / "Library/Application Support/MiniMedia/ai_env"

# 抽音轨的超时。正常 1~3 秒，超过 60 秒基本是坏文件卡死了。
EXTRACT_TIMEOUT = 60


def ai_env_python(env_var: str = "MINIMEDIA_AI_ENV") -> Path | None:
    """AI venv 里的 python 路径。没装就返回 None。"""
    base = Path(os.environ.get(env_var) or str(DEFAULT_AI_ENV)).expanduser()
    py = base / "bin" / "python"
    return py if py.is_file() else None


def ai_env_available(env_var: str = "MINIMEDIA_AI_ENV") -> bool:
    return ai_env_python(env_var) is not None


def worker_script() -> Path:
    """批量 worker 的路径（和本文件同一个目录）。"""
    return Path(__file__).resolve().parent / "asr_batch_worker.py"


def temp_root(db_path: str = "") -> Path:
    """临时音频的根目录。

    **放在数据目录里**（`<数据目录>/tmp/minimedia-asr/`）——
    用户提的建议，理由很实在：
      1. 位置**可预测**。之前用 mkdtemp 随机名（`minimedia-asr-brj1j95f`），
         用户问「这些文件到底在哪」时没法自己找。
      2. 在数据目录里，**整个文件夹可以删掉**，不用记路径。
      3. 跟项目一起走 —— 换电脑时连它一起拷过去（虽然里面是垃圾，
         但至少不会「有东西不知道在哪」。

    ⚠️ **为什么不放系统临时目录**（/var/folders/...）：
       那个路径长得离谱，而且 macOS 会定期清理它
       （实测清掉过一整个 venv）。用户要的是「我知道在哪、能自己删」。

    ⚠️ **exFAT 的簇是 1MB**，480KB 的 wav 在外接盘上实际占 1MB
       （内置 APFS 只占 472KB）。但转写时**同时只存在一个 wav**
       （转完立刻删），多占的那 500KB 是瞬时的，可以忽略。
       实测写盘也只慢 1.4ms（2.2ms vs 0.8ms）。

    ⚠️ **路径只在这里定义一次**（library.tmp_dir 是权威）。
       两个地方各写一遍的话，改了一处另一处就对不上 ——
       「设置面板显示的路径」和「实际写入的路径」会不一致。
    """
    if db_path:
        # 库文件就在数据目录里（<数据目录>/mini_media.db），
        # 所以它的父目录就是数据目录 —— 不用额外传参。
        import library
        return library.tmp_dir(Path(db_path).expanduser().resolve().parent)
    import library
    return library.tmp_dir(
        Path.home() / "Library" / "Caches" / "mini-media")


def temp_usage(db_path: str = "") -> dict[str, Any]:
    """临时目录占了多少空间、有几个文件。

    给「这些文件到底在哪」这个问题一个答案 ——
    用户能在界面上看到确切路径和占用，必要时自己删。
    """
    root_dir = temp_root(db_path)
    total_bytes = 0
    total_files = 0
    if root_dir.is_dir():
        for f in root_dir.rglob("*"):
            if f.is_file():
                total_files += 1
                try:
                    total_bytes += f.stat().st_size
                except OSError:
                    pass
    return {
        "path": str(root_dir),
        "total_bytes": total_bytes,
        "total_files": total_files,
        "exists": root_dir.is_dir(),
    }


def cleanup_temp(db_path: str = "") -> dict[str, Any]:
    """清掉临时音频目录。

    ⚠️ **只删自己的目录**（数据目录下的 tmp/minimedia-asr），
    绝不碰同级的其他东西（thumbs / frames / 库文件都在 tmp 之外）。
    """
    root_dir = temp_root(db_path)
    freed = 0
    n = 0
    if root_dir.is_dir():
        for f in root_dir.rglob("*"):
            if f.is_file():
                try:
                    freed += f.stat().st_size
                except OSError:
                    pass
                n += 1
        shutil.rmtree(root_dir, ignore_errors=True)
    return {"removed_files": n, "freed_bytes": freed, "path": str(root_dir)}


def _clear_stale_temp(tmpdir: Path) -> None:
    """开跑之前先把这个目录里上次留下的东西清掉。

    为什么需要：进程被强杀（关电脑 / kill -9）时，
    `finally` 里的清理不会执行，wav 就留在那儿了。
    下次开跑时先清一遍 —— 那些文件是上次没处理完的，
    这次会重新抽，不需要留。

    这就是「暂停很多次攒下一堆大文件」的根因：
    之前每次都新建一个**随机名**的目录（mkdtemp），
    强杀一次留一个目录，攒下来就多了。
    现在固定目录 + 每次开跑清空 → **最多只有一个残留文件**。
    """
    if not tmpdir.is_dir():
        return
    for f in tmpdir.iterdir():
        try:
            if f.is_file():
                f.unlink()
            elif f.is_dir():
                shutil.rmtree(f, ignore_errors=True)
        except OSError:
            pass


def extract_audio(src: Path, dst: Path) -> bool:
    """用 ffmpeg 把音轨抽成 16kHz 单声道 wav。成功返回 True。

    whisper 要的就是这个格式（16kHz 单声道 PCM）。
    抽成 wav 而不是直接喂视频 —— whisper 的 load_audio 也要跑一遍 ffmpeg，
    自己抽好能控制临时文件的位置（放内置盘，不放 exFAT 外接盘）。
    """
    ffmpeg = os.environ.get("MINIMEDIA_FFMPEG") or "ffmpeg"
    cmd = [ffmpeg, "-nostdin", "-y", "-i", str(src),
           "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(dst)]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=EXTRACT_TIMEOUT)
    except (subprocess.TimeoutExpired, OSError):
        return False
    return proc.returncode == 0 and dst.is_file() and dst.stat().st_size > 44


def has_audio_stream(src: Path) -> bool:
    """这个文件有没有音轨。

    用 ffprobe 读容器元数据（不解码，很快）。
    没有音轨的视频要**跳过**，不该报「转写失败」——
    这两件事对用户意义完全不同。
    """
    ffprobe = os.environ.get("MINIMEDIA_FFPROBE") or "ffprobe"
    cmd = [ffprobe, "-v", "error", "-select_streams", "a:0",
           "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(src)]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=15)
    except (subprocess.TimeoutExpired, OSError):
        return False
    return proc.returncode == 0 and b"audio" in proc.stdout


def plan(con, *, force: bool = False, model: str = tx.DEFAULT_MODEL,
         algo_ver: int = tx.ALGO_VER) -> list[dict[str, Any]]:
    """算出要转写哪些素材。

    **复用条件**（对应验收标准 A6）：
      - 之前**看过**（transcript_runs 里有记录，不管有没有声音）
      - 看的时候内容身份（sha256）和现在一样
      - 模型没换
      - 算法版本没变

    四个条件缺一不可：
      sha256 变了 → 文件内容改了，旧的转写是过时的
      model 变了 → 新模型的结果更好，应该重跑
      algo_ver 变了 → 解码参数改了（比如幻觉阈值），结果会不同

    ⚠️ **为什么必须查 transcript_runs 而不是 transcript_segments**：
    无人声的素材在 transcript_segments 里是 **0 行** ——
    和「还没转过」长得一模一样。不记的话，每次重跑都要把
    所有航拍空镜重新抽音轨 + 跑 VAD（实测 8 个素材重跑要白烧 3 个）。

    只处理视频（按扩展名判断，不跑 ffprobe —— 几万文件跑一遍太慢）。
    """
    rows = con.execute(
        "SELECT a.asset_id, a.path, a.sha256, "
        "       r.sha256 AS seen_sha, r.model AS seen_model, "
        "       r.algo_ver AS seen_algo_ver "
        "FROM assets a LEFT JOIN transcript_runs r ON r.asset_id = a.asset_id "
        "ORDER BY a.asset_id"
    ).fetchall()

    todo: list[dict[str, Any]] = []
    for r in rows:
        path = r["path"]
        if Path(path).suffix.lower().lstrip(".") not in VIDEO_EXTS:
            continue
        if (not force
                and r["seen_sha"] == r["sha256"]
                and r["seen_model"] == model
                and r["seen_algo_ver"] == algo_ver):
            continue
        todo.append({"asset_id": r["asset_id"], "path": path, "sha256": r["sha256"]})
    return todo


class BatchWorker:
    """常驻的批量转写子进程。

    协议：stdin 收一个 JSON（{"items": [...]}），stdout 逐行吐 JSON。
    每个文件的结果是**一行**，主进程可以边收边写库 ——
    不用等整批跑完。
    """

    def __init__(self, env_var: str = "MINIMEDIA_AI_ENV",
                 language: str | None = "zh") -> None:
        self.python = ai_env_python(env_var)
        self.script = worker_script()
        self.language = language
        self._proc: subprocess.Popen | None = None

    def start(self) -> None:
        if self._proc is not None:
            return
        if self.python is None:
            raise RuntimeError(
                "ASR_ENV_MISSING:找不到 AI venv 的 python。"
                "装法：brew install python@3.12 → 建 venv → pip install mlx mlx-whisper"
            )
        self._proc = subprocess.Popen(
            [str(self.python), str(self.script)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, bufsize=1,
        )

    def close(self) -> None:
        if self._proc is None:
            return
        try:
            if self._proc.stdin:
                self._proc.stdin.close()
            self._proc.wait(timeout=10)
        except Exception:
            try:
                self._proc.kill()
            except Exception:
                pass
        self._proc = None

    def __enter__(self) -> "BatchWorker":
        self.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def run(self, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """转写一批文件，返回每个文件的结果。

        注意：这里返回的是**全部**结果，不是流式的。
        真正的流式用法是逐个文件调（见 run_one），因为
        流水线要边收边写库，不能等整批结束。
        """
        if self._proc is None:
            self.start()
        assert self._proc is not None
        req = {"items": items, "language": self.language, "use_vad": True}
        self._proc.stdin.write(json.dumps(req, ensure_ascii=False) + "\n")
        self._proc.stdin.flush()

        out: list[dict[str, Any]] = []
        for line in self._proc.stdout:
            line = line.strip()
            if not line:
                continue
            row = json.loads(line)
            if row.get("summary"):
                break
            out.append(row)
        return out


def write_result(con, asset_id: int, row: dict[str, Any], *, sha256: str = "",
                 model: str = tx.DEFAULT_MODEL,
                 algo_ver: int = tx.ALGO_VER) -> int:
    """把一个转写结果写进库。返回写入的句子数。

    没有语音的素材**不写句子行**，但仍然记一笔「看过了」——
    不然下次重跑还会把它捞出来重新抽音轨。
    """
    if not row.get("has_speech"):
        tx.delete_transcript(con, asset_id)
        tx.record_run(con, asset_id, has_speech=False, seg_count=0,
                      sha256=sha256, model=model, algo_ver=algo_ver)
        return 0

    segments = []
    for s in (row.get("segments") or []):
        start = float(s.get("start") or 0)
        end = float(s.get("end") or 0)
        text = str(s.get("text") or "").strip()
        if not text:
            continue
        segments.append({
            "start_ms": int(round(start * 1000)),
            "end_ms": int(round(end * 1000)),
            "text": text,
            "words": _words_for(row, start, end),
        })
    return tx.write_transcript(con, asset_id, segments, sha256=sha256,
                               model=model, algo_ver=algo_ver)


def record_skipped(con, asset_id: int, *, sha256: str = "",
                   model: str = tx.DEFAULT_MODEL,
                   algo_ver: int = tx.ALGO_VER) -> None:
    """记一笔「这个文件没有音轨，跳过」。

    也要记 —— 否则每次重跑都要重新 ffprobe 一遍。
    没有音轨和「有音轨但没人说话」是两件事，但对「要不要重跑」这个
    问题来说是一样的：都不用再看。
    """
    tx.record_run(con, asset_id, has_speech=False, seg_count=0,
                  sha256=sha256, model=model, algo_ver=algo_ver)


def _words_for(row: dict[str, Any], start: float, end: float) -> list[dict[str, Any]]:
    """取出属于这一段时间的词级时间戳。

    worker 返回的 words 是**平的**（不在 segments 里面），
    所以要按时间范围筛出属于这一句的词。
    """
    out: list[dict[str, Any]] = []
    for w in (row.get("words") or []):
        ws = float(w.get("start") or 0)
        we = float(w.get("end") or 0)
        # 词和句子有 0.3 秒的重叠是正常的（whisper 的时间戳有重叠）。
        # 用「词的中点落在句子里」来判定，边界更稳。
        mid = (ws + we) / 2
        if start - 0.3 <= mid <= end + 0.3:
            out.append({"start": ws, "end": we, "word": w.get("word") or ""})
    return out


def run_pipeline(con, root: str, *, force: bool = False,
                 model: str = tx.DEFAULT_MODEL,
                 algo_ver: int = tx.ALGO_VER,
                 db_path: str = "",
                 progress: Callable[[int, int, dict[str, Any]], None] | None = None,
                 on_error: Callable[[str, str], None] | None = None,
                 stop_check: Callable[[], bool] | None = None,
                 env_var: str = "MINIMEDIA_AI_ENV") -> dict[str, Any]:
    """跑完整的转写流水线。

    流程：
      1. 算出要转写的素材（plan）
      2. 逐个：ffmpeg 抽音轨 → 常驻 worker 转写 → 写库 → 提交
      3. 提交点问一次要不要停（支持暂停/断点续跑）

    db_path: 库文件路径。用来定位临时音频目录（<数据目录>/tmp/minimedia-asr）。
             不给就退回内置缓存目录（测试场景）。

    返回 {"total":…, "done":…, "transcribed":…, "no_speech":…, "skipped":…,
          "reused":…, "failed":…, "stopped":…, "media_seconds":…,
          "transcribe_seconds":…, "files":[(时长, 转写耗时), …]}

    三个「成功」的口径要分清：
      transcribed  转写跑完，**有语音**，句子里写了东西
      no_speech    转写跑完，但里面没人说话（航拍空镜、纯音乐）
      skipped      **没有音轨**，压根没跑模型（图片、无声视频）
    """
    stats = {"total": 0, "done": 0, "transcribed": 0, "skipped": 0,
             "no_speech": 0, "reused": 0, "failed": 0, "stopped": 0,
             # 转写耗时（秒）和覆盖的媒体时长（秒）。
             # ⚠️ 这两个是**不含模型冷启动**的 —— 用它们才能算出
             #    「模型本身有多快」。用墙钟算的话，处理 4 个 9 秒的短片时
             #    10 秒冷启动占了四分之一，会得出「比实时还慢」的荒谬结论。
             "media_seconds": 0.0, "transcribe_seconds": 0.0,
             # 逐文件明细 [(时长秒, 转写秒), ...]。
             # **必须逐文件记**：whisper 每次都把输入补齐成 30 秒的窗口，
             # 所以 6 秒的片段要花 30 秒窗口的代价（实测 2.2× 实时），
             # 而 119 秒的片段能跑到 9.2×。只看总数会把这两种情况混在一起。
             "files": [],
             # ⚠️ **当前正在处理哪个文件**。
             #   用户点「暂停」时要等当前文件转完（几秒到几十秒），
             #   不知道在等什么就会以为卡死了。
             #   界面上显示这个文件名，就知道还要等多久。
             "current_path": ""}

    todo = plan(con, force=force, model=model, algo_ver=algo_ver)
    total = len(todo)
    stats["total"] = total
    if progress:
        progress(0, total, stats)
    if not todo:
        return stats

    # 音频临时文件放**数据目录里的固定子目录**（<数据目录>/tmp/minimedia-asr/）。
    # 理由和取舍见 temp_root() 的注释：
    #   - 位置可预测，用户能自己找到、自己删
    #   - 固定目录 + 每次开跑先清空 → 强杀最多留**一个**文件
    #     （之前每次新建随机名目录，强杀一次留一个，攒起来就多了）
    tmpdir = temp_root(db_path)
    _clear_stale_temp(tmpdir)
    tmpdir.mkdir(parents=True, exist_ok=True)
    try:
        with BatchWorker(env_var=env_var) as worker:
            for i, item in enumerate(todo):
                if stop_check is not None and stop_check():
                    stats["stopped"] = 1
                    break

                src = Path(root) / item["path"] if not os.path.isabs(item["path"]) \
                    else Path(item["path"])
                wav = Path(tmpdir) / f"{item['asset_id']}.wav"

                # ⚠️ **先报「正在处理哪个文件」，再干活**。
                #   用户点「暂停」时，暂停要等当前文件转完
                #   （几秒到几十秒，取决于视频长度）。
                #   界面上显示文件名，就知道还要等多久 ——
                #   不然会以为卡死了（实测用户报「点了没反应」）。
                stats["current_path"] = item["path"]
                if progress:
                    progress(stats["done"], total, stats)

                try:
                    if not src.is_file():
                        raise FileNotFoundError(str(src))
                    if not has_audio_stream(src):
                        # 没有音轨 → 跳过，不算失败。
                        # 也要记一笔「看过了」，否则下次重跑又要 ffprobe 一遍。
                        stats["skipped"] += 1
                        tx.delete_transcript(con, item["asset_id"])
                        record_skipped(con, item["asset_id"], sha256=item["sha256"],
                                       model=model, algo_ver=algo_ver)
                        con.commit()
                        continue
                    if not extract_audio(src, wav):
                        raise RuntimeError("ffmpeg 抽音轨失败")

                    rows = worker.run([{"audio": str(wav)}])
                    if not rows:
                        raise RuntimeError("worker 没有返回结果")
                    row = rows[0]
                    if row.get("status") != "ok":
                        raise RuntimeError(
                            str(row.get("message") or row.get("reason_code") or "转写失败"))

                    # 累计「转写耗时 / 覆盖时长」——
                    # 用 worker 自己报的 elapsed_s（不含模型冷启动）。
                    stats["transcribe_seconds"] += float(row.get("elapsed_s") or 0.0)

                    # ⚠️ 两个计数**不能混**：
                    #   transcribed = 真的写进了句子
                    #   no_speech   = 转写跑完了，但一句话都没写出来
                    # 混成一个「成功数」的话，总结会说「有语音 40 个」，
                    # 而库里其实只有 30 个有句子 —— 用户看到的数字是假的。
                    # （实测踩到：40 个素材报「有语音 40」，库里 10 个是空的。）
                    #
                    # ⚠️ 更不能只看 worker 报的 has_speech：
                    # VAD 偶尔会「觉得有人说话」，但 whisper 一个字都没吐出来
                    # （实测有这种素材：has_speech=True 但 text 是空的）。
                    # 那种情况下库里也没句子 —— 用**实际写入的句子数**才算得准。
                    written = write_result(con, item["asset_id"], row,
                                           sha256=item["sha256"],
                                           model=model, algo_ver=algo_ver)
                    con.commit()
                    if written > 0:
                        stats["transcribed"] += 1
                        stats["media_seconds"] += float(row.get("duration_s") or 0.0)
                    else:
                        stats["no_speech"] += 1

                    stats["files"].append((
                        float(row.get("duration_s") or 0.0),
                        float(row.get("elapsed_s") or 0.0),
                    ))
                except Exception as exc:
                    stats["failed"] += 1
                    if on_error:
                        on_error(item["path"], f"{type(exc).__name__}: {exc}")
                    # 失败**不记**「看过了」—— 下次重跑要再试一次。
                    # 记了的话，一个坏文件会被永远跳过，用户不知道有东西漏了。
                    try:
                        con.rollback()
                    except Exception:
                        pass
                finally:
                    try:
                        wav.unlink()
                    except OSError:
                        pass

                stats["done"] += 1
                if progress:
                    # ⚠️ 必须把三个计数**实时**带出去。
                    # 只报 done/total 的话，前端在任务跑完之前
                    # 看到的永远是「有语音 0」—— 用户以为一个都没转出来。
                    progress(stats["done"], total, stats)
    finally:
        # 清理临时目录。
        try:
            for p in Path(tmpdir).glob("*"):
                p.unlink()
            os.rmdir(tmpdir)
        except OSError:
            pass

    return stats
