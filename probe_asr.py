"""ASR 探针驱动端：抽音轨 → 调 worker → 打印 JSON。

用法（在 AI venv 的 python 下）：
    ~/Library/Application\ Support/MiniMedia/ai_env/bin/python \
        probe_asr.py <视频或音频文件>

它只做三件事：准备 16kHz 单声道 wav、把请求喂给 asr_worker.py、把结果打出来。
不修改任何源文件，不写库。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
WORKER = HERE / "asr_worker.py"

# worker 所在的 AI venv（Python 3.12 + MLX）
AI_ENV = Path.home() / "Library/Application Support/MiniMedia/ai_env"
WORKER_PY = AI_ENV / "bin/python"


def extract_wav(src: str, dst: Path) -> None:
    """用 ffmpeg 抽成 16kHz 单声道 wav（whisper 的输入格式）。"""
    cmd = ["ffmpeg", "-nostdin", "-y", "-i", src,
           "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(dst)]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg 失败: {proc.stderr[-800:]}")


def run_worker(wav: Path, language: str | None = "zh") -> dict:
    """把请求喂给 worker，拿回 JSON。"""
    if not WORKER_PY.is_file():
        raise RuntimeError(f"找不到 AI venv 的 python: {WORKER_PY}")
    proc = subprocess.run(
        [str(WORKER_PY), str(WORKER)],
        input=json.dumps({"audio": str(wav), "language": language,
                          "word_timestamps": True}),
        capture_output=True, text=True,
    )
    if not proc.stdout.strip():
        raise RuntimeError(
            f"worker 没有输出。stderr:\n{proc.stderr[-1500:]}\n"
            f"（模型首次加载可能需要十几秒）")
    return json.loads(proc.stdout.strip().splitlines()[-1])


def main() -> int:
    if len(sys.argv) < 2:
        print("用法: probe_asr.py <媒体文件>", file=sys.stderr)
        return 2
    src = sys.argv[1]

    with tempfile.TemporaryDirectory(prefix="mm-asr-") as tmp:
        wav = Path(tmp) / "audio.wav"
        print(f"[1/3] 抽音轨: {src}", file=sys.stderr)
        extract_wav(src, wav)
        print(f"      wav = {wav.stat().st_size} bytes", file=sys.stderr)

        print("[2/3] 调 worker（首次要加载 1.5GB 模型，慢一点）...", file=sys.stderr)
        out = run_worker(wav)

    print("[3/3] 结果:", file=sys.stderr)
    if out.get("status") != "ok":
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 1

    print()
    print("=== 转写文本 ===")
    print(out["text"])
    print()
    print(f"=== 分段 ({len(out['segments'])} 段) ===")
    for s in out["segments"]:
        print(f"  [{s['start']:7.2f} → {s['end']:7.2f}]  {s['text']}")
    print()
    print(f"=== 词级时间戳 (前 20 个，共 {len(out['words'])} 个) ===")
    for w in out["words"][:20]:
        print(f"  [{w['start']:7.2f} → {w['end']:7.2f}]  {w['word']}")
    print()
    print("=== 元信息 ===")
    print(json.dumps({k: out[k] for k in
                      ("language", "duration_s", "elapsed_s", "model")},
                     ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
