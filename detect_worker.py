#!/usr/bin/env python3
"""阶段15：YOLOE 检测 worker（跑在独立的 vision venv 里）。

契约：stdin 读一个 JSON 请求，stdout 写一个 JSON 响应。

    请求 {"items": [{"frame": "/tmp/x/0.jpg", "idx": 0, "t": 2.877}, ...]}
    响应 {"status": "ok", "results": [{"idx": 0, "t": 2.877,
                                     "detections": [{"label":"person","conf":0.55,
                                                    "box":[x1,y1,x2,y2]}]}]}

### 为什么跑在独立 venv

ultralytics 的依赖树很重（torch + torchvision + opencv + matplotlib + polars），
跟调好参数的 ASR venv（mlx-whisper）混在一起有 numpy 版本冲突的风险。
隔离更稳 —— 出问题互不影响。

### 离线保证（三道闸，全都在**导入 ultralytics 之前**生效）

1. **socket 拦截**：只放行 localhost，其它连接直接报错。
   这是最硬的一道 —— 就算 ultralytics 里有别的网络调用，也出不去。
2. **YOLO_OFFLINE=1**：让 ultralytics 跳过在线检查（各种 check_*）。
3. **SETTINGS['sync']=False**：关掉遥测。
   ⚠️ YOLO_OFFLINE **不会**自动关它 —— 它只让 ONLINE=False。
   遥测发到 Google Analytics，带的是模型文件名（不是路径）、设备、版本，
   不含素材 —— 但我们照样关掉。

### mobileclip2_b.ts（文字编码器）

YOLOE 用文字提示（「person」）时需要它。ultralytics 会先查本地，
找不到才去 GitHub 下载（242MB）。

我们把它放在 ultralytics 的 weights_dir 里 —— `attempt_download_asset`
的第一个检查就是 `SETTINGS["weights_dir"] / file`，命中即返回，**绝不下载**。
"""
from __future__ import annotations

import json
import os
import socket
import sys
import time
from pathlib import Path

# ============ 离线闸门 1：socket 拦截（必须在 import ultralytics 之前） ============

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


socket.getaddrinfo = _block_dns  # type: ignore[assignment]

# ============ 离线闸门 2：环境变量（也必须在 import 之前） ============

os.environ["YOLO_OFFLINE"] = "1"
os.environ["HF_HUB_OFFLINE"] = "1"
os.environ["TRANSFORMERS_OFFLINE"] = "1"
os.environ["NO_ALBUMENTATIONS_UPDATE"] = "1"
os.environ["ULTRALYTICS_NO_ANALYTICS"] = "1"

_CONTRACT = "minimedia_detect_worker_v1"

# 模型只加载一次。批量检测时冷启动是最大的一笔开销。
_MODEL = None
_CLASSES: list[str] = []


def _model_dir() -> Path:
    """YOLOE 模型目录（本地路径，绝不下载）。

    顺序：环境变量 → 内置盘 models 目录 → 报错。
    ⚠️ **不再有硬编码的兜底路径** —— 那种写法在别人机器上会去找
    一个不存在的目录，然后报一个看不懂的错。
    找不到就说清楚「去哪儿设」。
    """
    env = os.environ.get("MINIMEDIA_YOLOE_DIR", "").strip()
    if env:
        return Path(env).expanduser()
    home = Path.home() / "Library/Application Support/MiniMedia/models/yoloe26-l-seg"
    if home.is_dir():
        return home
    raise FileNotFoundError(
        "找不到 YOLOE 模型目录。\n"
        "  · 界面 →「设置」→「模型目录」里填「看画面」那一栏；\n"
        "  · 或者在启动前 export MINIMEDIA_YOLOE_DIR=/你的/模型目录；\n"
        f"  · 本来会去找的地方：{home}\n"
        "  · 也可以跑 ./setup.sh --models 让脚本把模型放到上面那个位置。"
    )


def _weight_file(model_dir: Path) -> Path:
    """找权重文件。

    ⚠️ ultralytics 8.4.225 认的名字是 `yoloe-26l-seg.pt`（**有连字符**），
    见 ultralytics/utils/downloads.py 里的
    `f"yoloe-26{k}{suffix}.pt"`。名字不对它就会去下载。
    """
    weights = model_dir / "weights"
    for name in ("yoloe-26l-seg.pt", "yoloe26-l-seg.pt", "yoloe-26l-seg-pf.pt"):
        p = weights / name
        if p.is_file():
            return p
    # 兜底：目录里第一个 .pt
    for p in sorted(weights.glob("*.pt")):
        if not p.name.startswith("._"):
            return p
    raise FileNotFoundError(f"在 {weights} 里找不到 YOLOE 权重")


def _ensure_mobileclip(model_dir: Path) -> Path | None:
    """把 mobileclip2_b.ts 放到 ultralytics 的 weights_dir 里。

    ultralytics 的 `attempt_download_asset` 先查
    `SETTINGS["weights_dir"] / file`，命中就返回、**不下载**。
    所以只要文件在那儿，就绝对不会联网取。

    源文件在模型目录里（`mobileclip2_b.ts`）。
    """
    src = model_dir / "mobileclip2_b.ts"
    if not src.is_file():
        return None
    try:
        from ultralytics.utils import SETTINGS
        dst_dir = Path(SETTINGS["weights_dir"]).expanduser()
    except Exception:
        return None
    if not dst_dir.is_absolute():
        # 相对路径会随 cwd 变 —— 子进程里就找不到了。
        dst_dir = (Path.cwd() / dst_dir).resolve()
    dst_dir.mkdir(parents=True, exist_ok=True)
    dst = dst_dir / "mobileclip2_b.ts"
    if not dst.is_file() or dst.stat().st_size != src.stat().st_size:
        try:
            dst.write_bytes(src.read_bytes())
        except OSError:
            return None
    return dst


def _load_model(classes: list[str]):
    """加载 YOLOE 并设置类别（文字编码只需算一次）。"""
    global _MODEL, _CLASSES
    if _MODEL is not None and classes == _CLASSES:
        return _MODEL

    # 离线闸门 3：遥测。必须在 ultralytics 导入后、任何操作前设。
    from ultralytics.utils import SETTINGS
    SETTINGS.update({"sync": False})

    from ultralytics import YOLO

    model_dir = _model_dir()
    weight = _weight_file(model_dir)
    _ensure_mobileclip(model_dir)

    model = YOLO(str(weight))
    if classes:
        model.set_classes(classes)
    _MODEL = model
    _CLASSES = list(classes)
    return model


def detect(items: list[dict], classes: list[str], conf: float,
           device: str) -> list[dict]:
    """对一批帧做检测。返回每帧的结果。"""
    model = _load_model(classes)
    out: list[dict] = []
    for it in items:
        path = it.get("frame")
        entry = {"idx": it.get("idx"), "t": it.get("t"), "detections": []}
        if not path or not Path(path).is_file():
            out.append(entry)
            continue
        try:
            res = model.predict(path, conf=conf, verbose=False, device=device)[0]
            for b in res.boxes:
                xyxy = [float(v) for v in b.xyxy[0]]
                entry["detections"].append({
                    "label": str(res.names[int(b.cls)]),
                    "conf": round(float(b.conf), 4),
                    "box": [round(v, 1) for v in xyxy],
                })
        except Exception as exc:
            entry["error"] = f"{type(exc).__name__}: {exc}"
        out.append(entry)
    return out


def main() -> int:
    try:
        req = json.loads(sys.stdin.read() or "{}")
    except json.JSONDecodeError as exc:
        json.dump({"status": "error", "reason_code": "INVALID_JSON",
                   "message": str(exc)}, sys.stdout, ensure_ascii=False)
        sys.stdout.write("\n")
        return 1

    items = req.get("items") or []
    classes = req.get("classes") or ["person"]
    conf = float(req.get("conf") or 0.25)
    device = str(req.get("device") or "cpu")

    t0 = time.perf_counter()
    try:
        results = detect(items, classes, conf, device)
    except Exception as exc:
        json.dump({"status": "error", "reason_code": "DETECT_FAILED",
                   "message": f"{type(exc).__name__}: {exc}",
                   "blocked": _blocked}, sys.stdout, ensure_ascii=False)
        sys.stdout.write("\n")
        return 1

    json.dump({
        "status": "ok", "contract": _CONTRACT,
        "results": results,
        "elapsed_s": round(time.perf_counter() - t0, 2),
        # 证明全程没出网（正常情况下这个列表是空的）
        "blocked": _blocked,
    }, sys.stdout, ensure_ascii=False)
    sys.stdout.write("\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
