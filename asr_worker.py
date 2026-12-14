"""ASR 子进程 worker（阶段 0 探针 / 阶段 1 正式件）。

契约：stdin 读一个 JSON 请求，stdout 写一个 JSON 响应。
永远是 JSON 进出，不抛未捕获异常 —— 失败也要变成结构化的错误，
这样主进程能区分「模型答错了」和「模型根本没答」。

跟目标项目（local-media-organizer）一致的做法：
  - 模型在**独立 venv** 里跑（这里 Python 3.12 + MLX），主程序不 import 它
  - 权重只从**本地路径**加载，禁止任何远程模型名 / 自动下载
  - 模型**加载一次复用**（批量转写时冷启动是最贵的一笔）

请求：
    {"audio": "/path/to.wav", "language": "zh", "word_timestamps": true}

响应（成功）：
    {"status": "ok", "language": "...", "duration_s": 12.3, "elapsed_s": 4.5,
     "text": "...", "segments": [{"start":..,"end":..,"text":".."}],
     "words": [{"start":..,"end":..,"word":".."}], "model": {...}}

响应（失败）：
    {"status": "error", "reason_code": "...", "message": "..."}
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import wave
from pathlib import Path

# --- 离线闸门：任何一条被违反就直接死，不给「偷偷联网」留缝 ---
os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
os.environ.setdefault("HF_DATASETS_OFFLINE", "1")

MODEL_PATH = Path(
    os.environ.get(
        "MINIMEDIA_ASR_MODEL",
        Path.home() / "Library/Application Support/MiniMedia/models/whisper-large-v3-turbo",
    )
)

VAD_PATH = Path(
    os.environ.get(
        "MINIMEDIA_VAD_PATH",
        Path.home() / "Library/Application Support/MiniMedia/models/silero-vad",
    )
)

_CONTRACT = "minimedia_asr_worker_v1"

# 繁体 → 简体。
#
# **为什么必须转**：whisper 偶尔输出繁体（实测出现过「然後幾月地址」）。
# 用户搜「笋干」而库里存「筍干」就搜不到 —— 直接打破验收标准 B3/B7。
#
# **为什么在这个模块做**：这里是「模型边界」——唯一能装第三方库的地方。
# 核心模块（mini_media_db / transcript）要保持纯标准库，
# 所以转换必须在数据进库**之前**做完，不能指望存储层去改。
#
# 用 opencc-python-reimplemented（纯 Python，无编译依赖）。
# 没装就退化成原样 —— 不能因为少一个可选依赖就让整个功能挂掉。
_SIMPLIFIER = None


def _to_simplified(text: str) -> str:
    global _SIMPLIFIER
    if _SIMPLIFIER is None:
        try:
            from opencc import OpenCC
            _SIMPLIFIER = OpenCC("t2s").convert
        except Exception:
            _SIMPLIFIER = lambda s: s
    return _SIMPLIFIER(text)


# 解码参数。这三个值是实测调出来的，不是抄来的默认值 —— 见下面每个参数的说明。
_DECODE_OPTIONS = {
    # 1) temperature=0.0（不要默认的 6 档回退）
    #    默认是 (0.0, 0.2, 0.4, 0.6, 0.8, 1.0)，低置信度时会一路重试到高温档，
    #    每次都要把 30 秒窗口重跑一遍。实测同一段 119 秒音频：28s → 13s；
    #    6 个短素材：79s → 13s。**快 2~6 倍**。
    #    而且高温档反而更容易产生幻觉（实测某个素材吐出了 114 个连续的「飞」）。
    "temperature": 0.0,
    # 2) condition_on_previous_text=False
    #    不要把上一段的文字喂给下一段。中文短句之间没有语法承接，
    #    带着上文反而会让错误自我强化。
    "condition_on_previous_text": False,
    # 3) hallucination_silence_threshold=2.0
    #    静音超过 2 秒就切段。用来压住 whisper 在环境噪声上
    #    反复吐同一个字的老毛病（实测尾部出现「三 三 三」）。
    #    关掉它，6 个短素材里有 1 个出现「种的这种的这种的这种的这种的」。
    "hallucination_silence_threshold": 2.0,
}

# 模型只加载一次。批量转写时冷启动是最贵的一笔，必须复用。
_MODEL = None
_MODEL_META = None
_VAD_MODEL = None


def _fail(reason_code: str, message: str) -> int:
    json.dump(
        {"status": "error", "reason_code": reason_code, "message": message,
         "contract": _CONTRACT},
        sys.stdout, ensure_ascii=False,
    )
    sys.stdout.write("\n")
    sys.stdout.flush()
    return 1


def _audio_duration_s(path: str) -> float:
    """从 wav 文件头读时长。

    mlx_whisper 的返回里只有 language / segments / text，没有 duration 字段，
    所以时长必须自己算 —— 否则永远是 0。
    """
    try:
        with wave.open(path, "rb") as w:
            frames = w.getnframes()
            rate = w.getframerate()
            if rate:
                return frames / float(rate)
    except (wave.Error, OSError):
        pass
    return 0.0


def _load_vad():
    """加载 silero VAD（阶段 1 切段用）。已加载则复用。"""
    global _VAD_MODEL
    if _VAD_MODEL is not None:
        return _VAD_MODEL
    jit = VAD_PATH / "data" / "silero_vad.jit"
    utils = VAD_PATH / "utils_vad.py"
    if not jit.is_file() or not utils.is_file():
        raise FileNotFoundError(f"VAD_MISSING:{VAD_PATH}")
    import importlib.util

    import torch

    spec = importlib.util.spec_from_file_location("minimedia_silero_vad", utils)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    model = module.init_jit_model(str(jit), device=torch.device("cpu"))
    _VAD_MODEL = (module, model)
    return _VAD_MODEL


def detect_speech(path: str, threshold: float = 0.5) -> list[dict]:
    """检测语音区间，返回 [{'start': 秒, 'end': 秒}, ...]。

    用标准库 wave 读 wav，绕开 torchaudio/torchcodec 的音频 IO 依赖
    （我们的 wav 一定是由 ffmpeg 抽出来的 16kHz 单声道 PCM，标准库够用）。
    """
    module, model = _load_vad()
    import numpy as np
    import torch

    with wave.open(path, "rb") as w:
        sr = w.getframerate()
        raw = w.readframes(w.getnframes())
    audio = torch.from_numpy(
        np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    )
    spans = module.get_speech_timestamps(
        audio, model, sampling_rate=sr, threshold=threshold,
        min_speech_duration_ms=250, min_silence_duration_ms=100,
        return_seconds=True,
    )
    return [{"start": round(float(s["start"]), 3),
             "end": round(float(s["end"]), 3)} for s in spans]



def _load_model():
    """加载本地模型。返回 (model, meta)。已加载则直接复用。"""
    global _MODEL, _MODEL_META
    if _MODEL is not None:
        return _MODEL, _MODEL_META

    if not MODEL_PATH.is_dir():
        raise FileNotFoundError(f"ASR_MODEL_MISSING:{MODEL_PATH}")
    # 本地路径必须真的带着权重，否则 mlx_whisper 会去 snapshot_download。
    if not (MODEL_PATH / "config.json").is_file():
        raise FileNotFoundError(f"ASR_MODEL_CONFIG_MISSING:{MODEL_PATH}")
    if not list(MODEL_PATH.glob("*.safetensors")):
        raise FileNotFoundError(f"ASR_MODEL_WEIGHTS_MISSING:{MODEL_PATH}")

    import mlx.core as mx
    from mlx_whisper.load_models import load_model

    model = load_model(str(MODEL_PATH), dtype=mx.float16)

    # checkpoint 里存着精确的 alignment_heads（shape [6,2]）。
    # mlx.nn.Module.update 会用它覆盖默认的「decoder 后半层全部 head」——
    # 覆盖成功才说明词级时间戳对齐到了正确的 head。
    heads = model.alignment_heads
    meta = {
        "model_path": str(MODEL_PATH),
        "model_name": MODEL_PATH.name,
        "alignment_heads_shape": list(heads.shape) if hasattr(heads, "shape") else None,
        "alignment_heads_from_checkpoint": bool(
            hasattr(heads, "shape") and list(heads.shape) == [6, 2]
        ),
    }
    _MODEL = model
    _MODEL_META = meta
    return _MODEL, _MODEL_META


def transcribe(audio_path: str, language: str | None = None,
               word_timestamps: bool = True, use_vad: bool = True) -> dict:
    """转写一段音频。

    VAD 的角色是**闸门**，不是切段器：
      先用 VAD 判断「这段音频里到底有没有人说话」。
        - 没有 → 直接返回空结果，**完全不调用 whisper**。
          这一步对大量无人声素材（航拍空镜、纯音乐）是最大的时间节省。
        - 有 → 整段交给 whisper。

    为什么不用「VAD 切段后逐段转写」：
      实测同一段 119 秒音频 —— 整段转写 21 秒，切成 31 段逐段转写 98 秒。
      因为每个 clip 都要补齐成 30 秒的 mel 窗口，段数越多，重复计算越多。

    为什么用 hallucination_silence_threshold=2.0：
      whisper 在非语音（环境噪声）上会反复吐同一个字（实测尾部出现「三 三 三」）。
      这个参数让静音/噪声段被判为静音。实测同一段音频：
      重复段 7 → 3，识别出的词 244 → 284，耗时 26s → 21s（反而更快）。

    时间戳：clip_timestamps 内部用绝对帧号计算，所以 whisper 返回的
    start/end **就是原视频时间轴上的绝对值**，不需要再平移。
    """
    import mlx_whisper

    duration = _audio_duration_s(audio_path)

    spans: list[dict] = []
    vad_error = None
    if use_vad:
        try:
            spans = detect_speech(audio_path)
        except FileNotFoundError as exc:
            vad_error = str(exc)
        except Exception as exc:  # VAD 挂了不该拖垮转写
            vad_error = f"{type(exc).__name__}: {exc}"

    # 没有人说话 → 不加载模型、不跑 whisper，直接返回空结果
    if use_vad and not spans and vad_error is None:
        return {
            "status": "ok",
            "contract": _CONTRACT,
            "language": language,
            "text": "",
            "duration_s": round(duration, 3),
            "elapsed_s": 0.0,
            "has_speech": False,
            "vad_spans": [],
            "segments": [],
            "words": [],
            "model": {"model_name": MODEL_PATH.name, "model_loaded": False},
        }

    model, meta = _load_model()
    meta["model_loaded"] = True

    t0 = time.perf_counter()
    result = mlx_whisper.transcribe(
        audio_path,
        path_or_hf_repo=str(MODEL_PATH),
        language=language,
        word_timestamps=word_timestamps,
        verbose=False,
        **_DECODE_OPTIONS,
    )
    elapsed = time.perf_counter() - t0

    raw_segments = result.get("segments") or []

    segments = [
        {"start": round(float(s.get("start", 0.0)), 3),
         "end": round(float(s.get("end", 0.0)), 3),
         "text": _to_simplified(str(s.get("text", "")).strip())}
        for s in raw_segments
        if str(s.get("text", "")).strip()
    ]
    words = []
    for s in raw_segments:
        for w in (s.get("words") or []):
            word_text = str(w.get("word", "")).strip()
            if not word_text:
                continue
            words.append({
                "start": round(float(w.get("start", 0.0)), 3),
                "end": round(float(w.get("end", 0.0)), 3),
                "word": _to_simplified(word_text),
            })

    text = "".join(s["text"] for s in segments).strip()

    return {
        "status": "ok",
        "contract": _CONTRACT,
        "language": language,
        "text": text,
        "duration_s": round(duration, 3),
        "elapsed_s": round(elapsed, 3),
        "has_speech": True,
        "vad_spans": spans,
        "vad_error": vad_error,
        "segments": segments,
        "words": words,
        "model": meta,
    }


def main() -> int:
    raw = sys.stdin.read()
    if not raw.strip():
        return _fail("EMPTY_REQUEST", "stdin 没有收到 JSON 请求")
    try:
        req = json.loads(raw)
    except json.JSONDecodeError as exc:
        return _fail("INVALID_JSON", f"请求不是合法 JSON: {exc}")

    audio = req.get("audio")
    if not audio:
        return _fail("MISSING_AUDIO", "请求缺少 audio 字段")
    if not Path(audio).is_file():
        return _fail("AUDIO_NOT_FOUND", f"音频文件不存在: {audio}")

    try:
        out = transcribe(
            str(audio),
            language=req.get("language"),
            word_timestamps=bool(req.get("word_timestamps", True)),
            use_vad=bool(req.get("use_vad", True)),
        )
    except FileNotFoundError as exc:
        return _fail("MODEL_MISSING", str(exc))
    except Exception as exc:  # 模型答错了也要结构化
        return _fail("TRANSCRIBE_FAILED", f"{type(exc).__name__}: {exc}")

    json.dump(out, sys.stdout, ensure_ascii=False)
    sys.stdout.write("\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
