"""ASR 批量 worker：常驻进程，一次转写多个文件。

为什么要有它：
  单文件探针每次都要重新加载 1.5GB 模型（≈10 秒）。
  批量处理 1000 个视频时，模型必须**加载一次复用**，
  否则光冷启动就要 3 小时。

协议（**按行**，不是一次性读完）：
  stdin  每一行一个 JSON 请求：{"items": [{"audio": "..."}], "language": "zh"}
  stdout 每一行一个 JSON：
      {"index": 0, "audio": "...", "status": "ok", "text": "...", ...}
      ...（每个文件一行）
      {"summary": true, "count": N, ...}   ← 这批的汇总

  ⚠️ **必须按行读，不能用 sys.stdin.read()**：
  一次性读到 EOF 的进程只能处理**一批**，发完就退出了。
  而流水线要的是「发一个请求、收一个结果、再发下一个」——
  边收边写库，不用等整批跑完（转写 1000 个视频要 6 小时，
  等整批结束意味着用户 6 小时看不到任何结果，中途也停不下来）。

  所以这里读一行、处理一行、吐一行，循环到 stdin 关闭。

失败也写成一行 JSON，绝不中断整批（除非收到 stop 信号）。
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
os.environ.setdefault("HF_DATASETS_OFFLINE", "1")

sys.path.insert(0, str(Path(__file__).resolve().parent))

import asr_worker  # noqa: E402  —— 复用同一套模型加载逻辑

_CONTRACT = "minimedia_asr_batch_worker_v1"


def handle(req: dict, out) -> None:
    """处理一个请求，把结果逐行写出去。"""
    items = req.get("items") or []
    language = req.get("language")
    use_vad = bool(req.get("use_vad", True))

    t_start = time.perf_counter()
    ok = skipped = failed = 0
    speech_seconds = 0.0

    for i, item in enumerate(items):
        audio = item.get("audio") if isinstance(item, dict) else item
        if not audio:
            continue
        try:
            res = asr_worker.transcribe(
                str(audio),
                language=language,
                word_timestamps=True,
                use_vad=use_vad,
            )
        except Exception as exc:
            failed += 1
            row = {"index": i, "audio": str(audio), "status": "error",
                   "reason_code": "TRANSCRIBE_FAILED",
                   "message": f"{type(exc).__name__}: {exc}"}
        else:
            if res.get("has_speech"):
                ok += 1
                speech_seconds += float(res.get("duration_s") or 0.0)
            else:
                skipped += 1
            row = {"index": i, "audio": str(audio), "status": "ok",
                   "has_speech": res.get("has_speech"),
                   "language": res.get("language"),
                   "text": res.get("text"),
                   "duration_s": res.get("duration_s"),
                   "elapsed_s": res.get("elapsed_s"),
                   "segments": res.get("segments"),
                   "words": res.get("words"),
                   "vad_spans": res.get("vad_spans")}
        json.dump(row, out, ensure_ascii=False)
        out.write("\n")
        out.flush()

    elapsed = time.perf_counter() - t_start
    json.dump({
        "summary": True, "contract": _CONTRACT, "count": len(items),
        "with_speech": ok, "no_speech": skipped, "failed": failed,
        "media_seconds": round(speech_seconds, 1),
        "elapsed_s": round(elapsed, 2),
    }, out, ensure_ascii=False)
    out.write("\n")
    out.flush()


def main() -> int:
    # 第一行读到的东西不一定是 JSON（比如启动时的日志），
    # 所以要能跳过空行、并在遇到坏行时给出明确错误而不是崩掉。
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as exc:
            json.dump({"status": "error", "reason_code": "INVALID_JSON",
                       "message": f"请求不是合法 JSON: {exc}"},
                      sys.stdout, ensure_ascii=False)
            sys.stdout.write("\n")
            sys.stdout.flush()
            continue
        try:
            handle(req, sys.stdout)
        except Exception as exc:  # 一批挂了不能拖垮整个 worker
            json.dump({"summary": True, "contract": _CONTRACT,
                       "status": "error", "reason_code": "BATCH_FAILED",
                       "message": f"{type(exc).__name__}: {exc}"},
                      sys.stdout, ensure_ascii=False)
            sys.stdout.write("\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
