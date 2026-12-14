#!/usr/bin/env python3
"""阶段19：SigLIP 向量编码 worker（跑在独立的 vision venv 里）。

契约：**按行**的 JSON，跟 asr_batch_worker 一个套路。
  stdin  每一行一个请求
  stdout 每一行一个响应

    请求 {"op": "encode_images", "items": [{"frame": "/tmp/x/000.jpg"}, ...]}
    响应 {"op": "encode_images", "results": [{"frame": "...", "vec_b64": "..."}]}

    请求 {"op": "encode_text", "text": "导演在讲戏"}
    响应 {"op": "encode_text", "vec_b64": "..."}

### 为什么是常驻进程

SigLIP SO400M 加载一次 **26.4 秒**（实测，4.2 GiB 权重）。
17894 帧要是每批重新加载，光冷启动就要几小时。
所以模型只加载一次，进程一直活着。

### 离线保证

跟 detect_worker 一样：**socket 拦截 + 离线环境变量**，
必须在 import torch / open_clip **之前**生效。

⚠️ open_clip 的 `local-dir:` 加载路径**不会**联网（不查 HF），
但 tokenizer 走的是 HF 的 tokenizer —— 保险起见还是全拦。
"""
from __future__ import annotations

import base64
import json
import os
import socket
import struct
import sys
import time
from pathlib import Path

# ============ 离线闸门（必须在 import torch 之前） ============

_ALLOWED_HOSTS = {"127.0.0.1", "::1", "localhost"}
_blocked: list[str] = []


class _OfflineSocket(socket.socket):
    """只允许连本机的 socket。"""

    def connect(self, address):  # noqa: D102
        host = address[0] if isinstance(address, tuple) else str(address)
        if host not in _ALLOWED_HOSTS:
            _blocked.append(str(address))
            raise OSError(f"OFFLINE_BLOCKED: 禁止连接 {address}")
        return super().connect(address)


socket.socket = _OfflineSocket  # type: ignore[misc,assignment]


def _block_dns(*args, **kwargs):
    raise OSError("OFFLINE_BLOCKED: 禁止 DNS 解析")


socket.getaddrinfo = _block_dns  # type: ignore[misc,assignment]

os.environ["HF_HUB_OFFLINE"] = "1"
os.environ["TRANSFORMERS_OFFLINE"] = "1"
os.environ["HF_DATASETS_OFFLINE"] = "1"

_CONTRACT = "minimedia_embed_worker_v1"

# 模型目录（本地路径，绝不下载）。
# ⚠️ **不再有硬编码的兜底路径** —— 那种写法在别人机器上会去找
# 一个不存在的目录，然后报一个看不懂的错。
# 找不到就说清楚「去哪儿设」。

# 模型只加载一次。
_MODEL = None
_PREPROCESS = None
_TOKENIZER = None


def _model_dir() -> Path:
    """SigLIP 模型目录。

    顺序：环境变量 → 内置盘 models 目录 → 报错。
    """
    env = os.environ.get("MINIMEDIA_SIGLIP_DIR", "").strip()
    if env:
        return Path(env).expanduser()
    home = Path.home() / "Library/Application Support/MiniMedia/models/siglip"
    if home.is_dir():
        return home
    raise FileNotFoundError(
        "找不到 SigLIP 模型目录。\n"
        "  · 界面 →「设置」→「模型目录」里填「看画面」那一栏；\n"
        "  · 或者在启动前 export MINIMEDIA_SIGLIP_DIR=/你的/模型目录；\n"
        f"  · 本来会去找的地方：{home}\n"
        "  · 也可以跑 ./setup.sh --models 让脚本把模型放到上面那个位置。"
    )


def _load_model():
    """加载 SigLIP + 预处理 + tokenizer。只做一次。"""
    global _MODEL, _PREPROCESS, _TOKENIZER
    if _MODEL is not None:
        return _MODEL, _PREPROCESS, _TOKENIZER

    import open_clip
    import torch

    d = _model_dir()
    if not d.is_dir():
        raise FileNotFoundError(f"找不到 SigLIP 模型目录：{d}")

    # ⚠️ `local-dir:` 前缀让 open_clip 直接读本地目录，不查 HF。
    #    pretrained 参数在 local-dir 模式下会被忽略。
    model, _, preprocess = open_clip.create_model_and_transforms(
        f"local-dir:{d}")
    tokenizer = open_clip.get_tokenizer(f"local-dir:{d}")

    device = "cpu"
    if torch.backends.mps.is_available():
        device = "mps"
    model = model.to(device).eval()

    _MODEL, _PREPROCESS, _TOKENIZER = model, preprocess, tokenizer
    return model, preprocess, tokenizer


def _encode_b64(vec) -> str:
    """张量 → base64 的 float32 字符串。"""
    import torch
    arr = vec.detach().float().cpu().numpy().reshape(-1).tolist()
    return base64.b64encode(struct.pack(f"<{len(arr)}f", *arr)).decode("ascii")


def _normalize(vec):
    """归一化到单位长度。"""
    import torch
    return vec / vec.norm(dim=-1, keepdim=True).clamp_min(1e-8)


def encode_images(items: list[dict]) -> list[dict]:
    """对一批帧做图像编码。"""
    import torch
    from PIL import Image

    model, preprocess, _ = _load_model()
    device = next(model.parameters()).device

    out: list[dict] = []
    batch_tensors = []
    batch_items: list[dict] = []

    def flush() -> None:
        if not batch_tensors:
            return
        with torch.no_grad():
            feats = model.encode_image(torch.stack(batch_tensors).to(device))
        feats = _normalize(feats)
        for it, f in zip(batch_items, feats):
            out.append({"frame": it["frame"], "vec_b64": _encode_b64(f)})
        batch_tensors.clear()
        batch_items.clear()

    for it in items:
        path = it.get("frame")
        if not path or not Path(path).is_file():
            out.append({"frame": path, "error": "文件不存在"})
            continue
        try:
            with Image.open(path) as im:
                tensor = preprocess(im.convert("RGB"))
            batch_tensors.append(tensor)
            batch_items.append({"frame": path})
            # 一批 32 张 —— 跟 detect_worker 的 BATCH_SIZE 一个量级。
            if len(batch_tensors) >= 32:
                flush()
        except Exception as exc:
            out.append({"frame": path,
                        "error": f"{type(exc).__name__}: {exc}"})
    flush()
    return out


def encode_text(text: str) -> str:
    """对一段文字编码。返回 base64 字符串。"""
    import torch
    model, _, tokenizer = _load_model()
    device = next(model.parameters()).device
    with torch.no_grad():
        tokens = tokenizer([text]).to(device)
        feat = model.encode_text(tokens)
    return _encode_b64(_normalize(feat)[0])


def handle(req: dict) -> dict:
    """处理一个请求，返回一个响应 dict。"""
    op = req.get("op") or "encode_images"
    t0 = time.perf_counter()
    if op == "encode_images":
        results = encode_images(req.get("items") or [])
        return {"op": op, "results": results,
                "elapsed_s": round(time.perf_counter() - t0, 2)}
    if op == "encode_text":
        text = str(req.get("text") or "")
        return {"op": op, "vec_b64": encode_text(text),
                "elapsed_s": round(time.perf_counter() - t0, 2)}
    if op == "ping":
        return {"op": op, "pong": True}
    raise ValueError(f"不认识的 op：{op}")


def main() -> int:
    # ⚠️ **必须按行读**：一次性读到 EOF 的进程只能处理一批。
    #    17894 帧要跑 36 分钟，得边收边写。
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as exc:
            _emit({"op": "error", "message": f"INVALID_JSON: {exc}"})
            continue
        if req.get("op") == "quit":
            _emit({"op": "quit", "ok": True})
            break
        try:
            _emit(handle(req))
        except Exception as exc:
            _emit({"op": req.get("op"), "error": f"{type(exc).__name__}: {exc}",
                   "blocked": _blocked})
    return 0


def _emit(obj: dict) -> None:
    obj.setdefault("contract", _CONTRACT)
    obj.setdefault("blocked", _blocked)
    json.dump(obj, sys.stdout, ensure_ascii=False)
    sys.stdout.write("\n")
    sys.stdout.flush()


if __name__ == "__main__":
    raise SystemExit(main())
