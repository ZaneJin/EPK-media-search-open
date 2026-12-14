#!/usr/bin/env python3
"""阶段21：人脸 worker（SCRFD 检测 + ArcFace 嵌入 + 性别年龄）。

跑在**独立的 face venv** 里（onnxruntime + numpy + opencv，不装 insightface 包）。

契约：stdin 读一个 JSON 请求，stdout 写一个 JSON 响应。

    帧集模式（阶段21）
        请求 {"zip": "/…/xxx.v2.dense.zip",
              "frames": [{"idx": 0, "member": "000.jpg"}, …],
              "det_size": 1280, "conf": 0.5, "min_face": 32}
        响应 {"status": "ok",
              "results": [{"idx": 0,
                           "faces": [{"box": [x1,y1,x2,y2], "conf": 0.93,
                                      "embedding_b64": "…"}]}]}

    单图模式（阶段21b：用户上传的参考照片）
        请求 {"image_b64": "…", "det_size": 1280, "conf": 0.5, "min_face": 16,
              "embed": -1 | null | N}
        响应 {"status": "ok",
              "image": {"w": 1280, "h": 720,
                        "faces": [{"index": 0, "box": [...], "conf": 0.93,
                                   "width": 412.0, "height": 430.0,
                                   "embedding_b64": "…"}]}}

### 为什么自己用 onnxruntime 跑，不装 insightface 包

`pip install insightface` 要 Cython 编译（它有个 C 扩展），
macOS ARM 上装不上的概率不低。模型本身是 ONNX，
onnxruntime 直接跑就行 —— 推理代码就是「预处理 → run → 后处理」，
SCRFD 的后处理约 60 行，ArcFace 的对齐约 30 行。

### 帧从哪来

**直接从帧集 zip 里读**（`zipfile` 读成员 → `cv2.imdecode`），
不解压到临时目录 —— 帧图不落盘，也就不会有临时文件忘了清。
这跟 detect_worker（解压到临时目录再传路径）不一样，
因为那个 worker 要把**路径**交给 ultralytics；这里自己解码更省事。

### 离线保证（跟 detect_worker 一个套路）

socket 拦截装在 **import onnxruntime 之前** —— 只放行 localhost。
模型从本地目录加载（`MINIMEDIA_FACE_DIR` 或内置盘的 models 目录）。
"""
from __future__ import annotations

import json
import os
import socket
import sys
import time
import zipfile
from pathlib import Path

# ============ 离线闸门：必须在 import onnxruntime 之前 ============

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

_CONTRACT = "minimedia_face_worker_v2"   # v2：加了单图模式（参考照片）

# ArcFace 的 5 点对齐模板（112×112 上的标准人脸位置）。
# 这是 insightface / arcface 的公开常量，五个点依次是
# 左眼、右眼、鼻尖、左嘴角、右嘴角。
ARCFACE_DST = (
    (38.2946, 51.6963),
    (73.5318, 51.5014),
    (56.0252, 71.7366),
    (41.5493, 92.3655),
    (70.7299, 92.2041),
)

# SCRFD 的三个步长（8/16/32），输出按这个顺序排。
STRIDES = (8, 16, 32)
NUM_ANCHORS = 2

# 模型只加载一次。批量识别时冷启动是最大的一笔开销。
_SESS: dict[str, object] = {}


def _model_dir() -> Path:
    """InsightFace buffalo_l 的目录（本地路径，绝不下载）。

    顺序：环境变量 → 内置盘 models 目录 → 报错。
    ⚠️ **不再有硬编码的兜底路径** —— 那种写法在别人机器上会去找
    一个不存在的目录，然后报一个看不懂的错。
    找不到就说清楚「去哪儿设」。
    """
    env = os.environ.get("MINIMEDIA_FACE_DIR", "").strip()
    if env:
        return Path(env).expanduser()
    home = Path.home() / "Library/Application Support/MiniMedia/models/insightface/buffalo_l"
    if home.is_dir():
        return home
    raise FileNotFoundError(
        "找不到 InsightFace (buffalo_l) 模型目录。\n"
        "  · 界面 →「设置」→「模型目录」里填「搜人物」那一栏；\n"
        "  · 或者在启动前 export MINIMEDIA_FACE_DIR=/你的/模型目录；\n"
        f"  · 本来会去找的地方：{home}\n"
        "  · 也可以跑 ./setup.sh --models 让脚本把模型放到上面那个位置。\n"
        "  ⚠️ buffalo_l 上游标注「仅限非商业研究用途」——商用要先确认授权。"
    )


def _session(name: str):
    """拿一个 ONNX 会话（惰性加载 + 缓存）。"""
    if name in _SESS:
        return _SESS[name]
    import onnxruntime as ort
    path = _model_dir() / name
    if not path.is_file():
        raise FileNotFoundError(f"找不到模型文件 {path}")
    so = ort.SessionOptions()
    # 日志太吵（onnxruntime 会打一堆 warning），关掉。
    so.log_severity_level = 3
    sess = ort.InferenceSession(str(path), sess_options=so,
                                providers=["CPUExecutionProvider"])
    _SESS[name] = sess
    return sess


def _preprocess(img, mean: float, std: float):
    """BGR 图 → 模型要的 [1,3,H,W] float32（转 RGB，减均值除标准差）。"""
    import numpy as np
    rgb = img[:, :, ::-1].astype(np.float32)
    x = (rgb - mean) / std
    return np.ascontiguousarray(x.transpose(2, 0, 1)[None])


def _letterbox(img, det_size: int):
    """等比缩放 + 居中贴到 det_size×det_size 的画布上。

    返回 (画布, 缩放比例)。检测框要除以这个比例才回到原图坐标。
    """
    import numpy as np
    h, w = img.shape[:2]
    scale = det_size / max(h, w)
    nh, nw = max(1, int(round(h * scale))), max(1, int(round(w * scale)))
    import cv2
    resized = cv2.resize(img, (nw, nh), interpolation=cv2.INTER_LINEAR)
    canvas = np.zeros((det_size, det_size, 3), dtype=np.uint8)
    canvas[:nh, :nw] = resized
    return canvas, scale


def _nms(boxes, scores, iou_thresh: float):
    """贪心 NMS。boxes: [(x1,y1,x2,y2)], scores: [...]。返回保留下来的下标。"""
    order = sorted(range(len(boxes)), key=lambda i: scores[i], reverse=True)
    keep: list[int] = []
    while order:
        i = order.pop(0)
        keep.append(i)
        x1, y1, x2, y2 = boxes[i]
        area_i = max(0.0, x2 - x1) * max(0.0, y2 - y1)
        rest: list[int] = []
        for j in order:
            a1, b1, a2, b2 = boxes[j]
            xx1, yy1 = max(x1, a1), max(y1, b1)
            xx2, yy2 = min(x2, a2), min(y2, b2)
            inter = max(0.0, xx2 - xx1) * max(0.0, yy2 - yy1)
            area_j = max(0.0, a2 - a1) * max(0.0, b2 - b1)
            union = area_i + area_j - inter
            if union > 0 and inter / union > iou_thresh:
                continue
            rest.append(j)
        order = rest
    return keep


def detect_faces(img, *, det_size: int = 1280, conf: float = 0.5):
    """SCRFD 检测人脸。返回 [(box, score, kps5)]，按置信度从高到低。

    box 是**原图**坐标 [x1,y1,x2,y2]，kps5 是 5 个关键点（也是原图坐标）。
    """
    import numpy as np
    canvas, scale = _letterbox(img, det_size)
    blob = _preprocess(canvas, 127.5, 128.0)
    sess = _session("det_10g.onnx")
    outs = sess.run(None, {sess.get_inputs()[0].name: blob})

    boxes: list[tuple] = []
    scores: list[float] = []
    kpss: list[list] = []
    fmc = len(STRIDES)
    for idx, stride in enumerate(STRIDES):
        sc = np.asarray(outs[idx]).reshape(-1)
        bb = np.asarray(outs[idx + fmc]).reshape(-1, 4) * stride
        kp = np.asarray(outs[idx + fmc * 2]).reshape(-1, 10) * stride
        h = canvas.shape[0] // stride
        w = canvas.shape[1] // stride
        ys, xs = np.mgrid[:h, :w]
        centers = np.stack([xs, ys], axis=-1).astype(np.float32).reshape(-1, 2) * stride
        centers = np.repeat(centers, NUM_ANCHORS, axis=0)
        pos = np.where(sc >= conf)[0]
        if len(pos) == 0:
            continue
        c = centers[pos]
        d = bb[pos]
        bx = np.stack([c[:, 0] - d[:, 0], c[:, 1] - d[:, 1],
                       c[:, 0] + d[:, 2], c[:, 1] + d[:, 3]], axis=-1)
        k = kp[pos]
        pts = []
        for i in range(0, 10, 2):
            pts.append(c[:, 0] + k[:, i])
            pts.append(c[:, 1] + k[:, i + 1])
        kk = np.stack(pts, axis=-1)
        for i in range(len(pos)):
            boxes.append(tuple(float(v) for v in bx[i]))
            scores.append(float(sc[pos[i]]))
            kpss.append([float(v) for v in kk[i]])

    if not boxes:
        return []
    keep = _nms(boxes, scores, 0.4)
    out = []
    for i in keep:
        box = [v / scale for v in boxes[i]]
        kps = [v / scale for v in kpss[i]]
        out.append((box, scores[i], kps))
    out.sort(key=lambda t: t[1], reverse=True)
    return out


def _align(img, kps5, size: int):
    """按 5 个关键点把人脸对齐到 size×size（相似变换：旋转 + 等比缩放 + 平移）。

    ⚠️ 用最小二乘的相似变换（Umeyama）自己算，不用 skimage ——
    insightface 用 skimage.transform.SimilarityTransform，
    但那个包我们没装，而且为 5 个点引一个依赖不值当。
    """
    import cv2
    import numpy as np
    src = np.asarray(kps5, dtype=np.float64).reshape(5, 2)
    dst = np.asarray(ARCFACE_DST, dtype=np.float64) * (size / 112.0)
    mu_s = src.mean(axis=0)
    mu_d = dst.mean(axis=0)
    sc = src - mu_s
    dc = dst - mu_d
    cov = (dc.T @ sc) / len(src)
    U, S, Vt = np.linalg.svd(cov)
    D = np.diag([1.0, 1.0 if np.linalg.det(U) * np.linalg.det(Vt) > 0 else -1.0])
    R = U @ D @ Vt
    var_s = float((sc ** 2).sum() / len(src))
    s = float((S * np.diag(D)).sum() / var_s) if var_s > 0 else 1.0
    t = mu_d - s * (R @ mu_s)
    M = np.hstack([s * R, t.reshape(2, 1)]).astype(np.float32)
    return cv2.warpAffine(img, M, (size, size), borderValue=0)


def embed_face(img, kps5) -> list[float]:
    """ArcFace：给一张对齐后的脸算 512 维向量（**未归一化**）。"""
    import numpy as np
    face = _align(img, kps5, 112)
    blob = _preprocess(face, 127.5, 127.5)
    sess = _session("w600k_r50.onnx")
    out = sess.run(None, {sess.get_inputs()[0].name: blob})[0]
    return [float(v) for v in np.asarray(out).reshape(-1)]


def gender_age(img, kps5) -> tuple[str, float | None]:
    """性别 / 年龄 —— **这一版不调用，保留函数只是留个记录**。

    ⚠️ 实测（2026-12-05，真实素材 5 个视频、127 张框 ≥ 60px 的脸）不可用：
      - 这个 ONNX 的预处理已经烘在图里，要喂**原始 0–255 的 RGB**；
        用 ArcFace 那套 (x-127.5)/127.5 的话性别 logit 接近 0、年龄全塌到 34 岁。
      - 换成原始像素后输出「有反应」了，但按 ArcFace 余弦 > 0.6 分出的
        7 个「同一人」组里，只有 **2 组性别一致**；组内年龄极差中位 13 岁、
        最大 34 岁。

    BTS 素材里帽子 / 口罩 / 侧脸 / 运动模糊太多，这个模型给不出可信结果。
    性别年龄本来只是辅助显示、不参与聚类 —— **显示错的比不显示更糟**，
    所以不接。`face_detections` 表里的 gender / age 两列先留着（默认空）。
    """
    return "", None


def process(zip_path: str, frames: list[dict], *, det_size: int = 1280,
            conf: float = 0.5, min_face: int = 32) -> list[dict]:
    """对一个帧集 zip 里的若干帧做人脸识别。

    ⚠️ 一帧里的脸按置信度从高到低排 —— face_idx 就是这个顺序。
    """
    import cv2
    import numpy as np

    from faces import encode_vec_b64

    out: list[dict] = []
    try:
        zf = zipfile.ZipFile(zip_path)
    except (OSError, zipfile.BadZipFile) as exc:
        raise RuntimeError(f"帧集 zip 读不出来：{exc}") from exc

    with zf:
        for fr in frames:
            idx = int(fr.get("idx") or 0)
            entry: dict = {"idx": idx, "faces": []}
            member = fr.get("member")
            if not member:
                out.append(entry)
                continue
            try:
                raw = zf.read(member)
            except KeyError:
                entry["error"] = f"zip 里没有 {member}"
                out.append(entry)
                continue
            img = cv2.imdecode(np.frombuffer(raw, dtype=np.uint8), cv2.IMREAD_COLOR)
            if img is None:
                entry["error"] = "JPEG 解码失败"
                out.append(entry)
                continue

            faces = []
            for box, score, kps in detect_faces(img, det_size=det_size, conf=conf):
                w = box[2] - box[0]
                h = box[3] - box[1]
                if min(w, h) < min_face:
                    # 太小的脸（远景里的后脑勺那种）算出来的向量是噪声，
                    # 进了聚类只会污染簇。宁可不认。
                    continue
                emb = embed_face(img, kps)
                faces.append({
                    "box": [round(v, 1) for v in box],
                    "conf": round(score, 4),
                    "embedding_b64": encode_vec_b64(emb),
                })
            entry["faces"] = faces
            out.append(entry)
    return out


def process_image(raw: bytes, *, det_size: int = 1280, conf: float = 0.5,
                  min_face: int = 16,
                  embed: int | None = -1) -> dict[str, object]:
    """对**一张单独的图**（阶段21b 的参考照片）做人脸检测。

    `embed`：
      - `-1`  所有检出的脸都算特征
      - `None` 只检测、不算特征（给界面画框用，快）
      - `>= 0` 只算第 N 张脸的特征（「点选哪张是他」之后重新提一次）

    返回 `{"w", "h", "faces": [{"index", "box", "conf", "width", "height",
    "embedding_b64"?}]}`。

    ⚠️ `index` 是**过滤掉太小的脸之后**的序号。检测是确定性的，
    所以同一个文件重跑一次，同一张脸的 index 不变 —— 「点选」才能对得上。
    """
    import cv2
    import numpy as np

    from faces import encode_vec_b64

    img = cv2.imdecode(np.frombuffer(raw, dtype=np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        raise RuntimeError("图片解码失败（不是 JPEG / PNG？）")
    h, w = img.shape[:2]

    faces: list[dict] = []
    for box, score, kps in detect_faces(img, det_size=det_size, conf=conf):
        bw = float(box[2] - box[0])
        bh = float(box[3] - box[1])
        if min(bw, bh) < min_face:
            continue
        i = len(faces)
        entry: dict = {
            "index": i,
            "box": [round(float(v), 1) for v in box],
            "conf": round(float(score), 4),
            "width": round(bw, 1),
            "height": round(bh, 1),
        }
        if embed == -1 or embed == i:
            entry["embedding_b64"] = encode_vec_b64(embed_face(img, kps))
        faces.append(entry)
    return {"w": int(w), "h": int(h), "faces": faces}


def main() -> int:
    try:
        req = json.loads(sys.stdin.read() or "{}")
    except json.JSONDecodeError as exc:
        json.dump({"status": "error", "reason_code": "INVALID_JSON",
                   "message": str(exc)}, sys.stdout, ensure_ascii=False)
        sys.stdout.write("\n")
        return 1

    zip_path = str(req.get("zip") or "")
    frames = req.get("frames") or []
    det_size = int(req.get("det_size") or 1280)
    conf = float(req.get("conf") or 0.5)
    min_face = int(req.get("min_face") or 32)

    t0 = time.perf_counter()
    # 阶段21b：单图模式（参考照片）。请求里有 image_b64 就走这条。
    if "image_b64" in req:
        import base64
        try:
            raw = base64.b64decode(str(req.get("image_b64") or ""), validate=True)
            image = process_image(raw, det_size=det_size, conf=conf,
                                  min_face=int(req.get("min_face") or 16),
                                  embed=req.get("embed", -1))
        except Exception as exc:  # noqa: BLE001 —— 原样报给主程序
            json.dump({"status": "error", "reason_code": "IMAGE_FAILED",
                       "message": f"{type(exc).__name__}: {exc}",
                       "blocked": _blocked}, sys.stdout, ensure_ascii=False)
            sys.stdout.write("\n")
            return 1
        json.dump({
            "status": "ok", "contract": _CONTRACT,
            "image": image,
            "elapsed_s": round(time.perf_counter() - t0, 2),
            "blocked": _blocked,
        }, sys.stdout, ensure_ascii=False)
        sys.stdout.write("\n")
        sys.stdout.flush()
        return 0

    try:
        results = process(zip_path, frames, det_size=det_size, conf=conf,
                          min_face=min_face)
    except Exception as exc:
        json.dump({"status": "error", "reason_code": "FACE_FAILED",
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
