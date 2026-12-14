#!/usr/bin/env python3
"""阶段21：人脸识别管线（读帧集 → 调 worker → 写库）。

编排层，跑在**主程序**的 venv 里（纯标准库）。
真正的推理在另一个 venv 的 face_worker.py 里跑，两边 JSON 通信。

### 帧从哪来

复用阶段10 已经抽好的帧集（`<数据目录>/frames/*.zip`）—— 不重新抽帧。
而且**不解压到临时目录**：把 zip 路径 + 成员名交给 worker，
worker 自己 `zipfile` 读 + 解码（帧图不落盘，也就没有临时文件忘了清）。

### 增量

靠 face_runs 表：这个视频识别过、且内容（sha256）没变、且模型没换、
且算法版本没换、且**帧档位没换** → 跳过。

### 暂停 / 取消

`stop_check()` 在**每个视频开头**看一次；调用 worker 期间每 0.3 秒看一次。
要停就**先给当前这个视频 GRACE_S 秒自己跑完**（一个视频约 3 秒），
超时才 kill —— kill 掉的话下次续跑要重载模型（onnxruntime 加载约 0.5 秒，
比 SigLIP 的 26 秒便宜得多，所以这里等得起也杀得起）。
"""
from __future__ import annotations

import json
import os
import subprocess
import threading
import zipfile
from pathlib import Path
from typing import Any, Callable, Iterable

import faces as fc

HERE = Path(__file__).resolve().parent
DEFAULT_FACE_ENV = Path.home() / "Library/Application Support/MiniMedia/face_env"

# 检测输入尺寸（正方形，SCRFD 的步长是 8/16/32，必须是 32 的倍数）。
#
# ⚠️ 1280 而不是 640：帧是 1280×720，缩到 640×360 之后远景里的小脸会丢。
#    实测 182 ms/帧（640 是 48 ms/帧）—— 「宁可多」就要看得清。
#    全库 17894 帧 ≈ 54 分钟，值。
DEFAULT_DET_SIZE = 1280

# 检测置信度下限。SCRFD 的常用值是 0.5。
DEFAULT_CONF = 0.5

# 小于这个边长（像素）的脸直接丢。
# 太小的脸（远景里的后脑勺）算出来的向量是噪声，进聚类只会污染簇。
DEFAULT_MIN_FACE = 32

# 叫停的时候，先给当前这个视频多久自己跑完。
GRACE_S = 3.0

# 单个视频的超时。16 帧 × 182 ms ≈ 3 秒；给 5 分钟是防卡死。
WORKER_TIMEOUT_S = 300


def face_env_python(env_var: str = "MINIMEDIA_FACE_ENV") -> Path | None:
    """face venv 里的 python。找不到返回 None。"""
    base = Path(os.environ.get(env_var) or str(DEFAULT_FACE_ENV)).expanduser()
    py = base / "bin" / "python"
    return py if py.is_file() else None


def face_env_ready(env_var: str = "MINIMEDIA_FACE_ENV") -> bool:
    return face_env_python(env_var) is not None


def _worker_script() -> Path:
    return HERE / "face_worker.py"


def plan(con, *, force: bool = False, model: str = fc.DEFAULT_MODEL,
         algo_ver: int = fc.ALGO_VER, params: str = "",
         only: Iterable[int] | None = None) -> list[dict[str, Any]]:
    """算出要识别哪些视频。

    跳过条件（跟 vision_pipeline.plan / vector_pipeline.plan 一个套路）：
      - 已经识别过
      - 内容（sha256）没变
      - 模型没换
      - 算法版本没换
      - **帧档位没换**
      - **识别参数没换**（`params` 签名：det_size / conf / min_face）

    ⚠️ **必须有帧集**才能识别 —— 没有帧集的视频跳过
    （它们没法被识别，也不该被反复尝试）。

    `only`：只处理这些 asset_id（试点用）。
    """
    rows = con.execute(
        "SELECT a.asset_id, a.path, a.sha256, f.zip_path, "
        "       COALESCE(f.tier, 'standard') AS frame_tier, "
        "       fr.sha256 AS seen_sha, fr.model AS seen_model, "
        "       fr.algo_ver AS seen_algo, "
        "       COALESCE(fr.f_tier, 'standard') AS seen_tier, "
        "       COALESCE(fr.params, '') AS seen_params "
        "FROM assets a "
        "JOIN frame_sets f ON f.asset_id = a.asset_id "
        "LEFT JOIN face_runs fr ON fr.asset_id = a.asset_id "
        "ORDER BY a.asset_id"
    ).fetchall()

    only_set = {int(x) for x in only} if only is not None else None
    todo: list[dict[str, Any]] = []
    for r in rows:
        aid = int(r["asset_id"])
        if only_set is not None and aid not in only_set:
            continue
        if (not force and r["seen_sha"] == r["sha256"]
                and r["seen_model"] == model
                and r["seen_algo"] == algo_ver
                and r["seen_tier"] == r["frame_tier"]
                and (not params or r["seen_params"] == params)):
            continue
        todo.append({"asset_id": aid, "path": r["path"],
                     "sha256": r["sha256"], "zip_path": r["zip_path"],
                     "tier": r["frame_tier"]})
    return todo


def _frame_members(zip_path: Path) -> list[dict[str, Any]]:
    """读帧集 zip 的 meta.json，拿到每一帧的成员名。"""
    try:
        with zipfile.ZipFile(str(zip_path)) as z:
            meta = json.loads(z.read("meta.json"))
    except (OSError, KeyError, ValueError, zipfile.BadZipFile):
        return []
    return [{"idx": int(fr.get("idx") or 0), "member": fr.get("member")}
            for fr in (meta.get("frames") or []) if fr.get("member")]


def face_batch(zip_path: Path, frames: list[dict[str, Any]], *,
               det_size: int = DEFAULT_DET_SIZE, conf: float = DEFAULT_CONF,
               min_face: int = DEFAULT_MIN_FACE,
               env_var: str = "MINIMEDIA_FACE_ENV",
               timeout: int = WORKER_TIMEOUT_S) -> list[dict[str, Any]]:
    """调 worker 识别一个帧集。返回每帧的结果。

    ⚠️ 一次一个视频（一个 zip）—— worker 是「读一个 JSON → 写一个 JSON → 退出」
    的短命进程。模型加载只要约 0.5 秒（onnxruntime + 191 MB 权重），
    1212 个视频多花 10 分钟，但换来的是：暂停/取消直接 kill 就行，
    不会有「常驻 worker 卡住了」这种状态。
    """
    py = face_env_python(env_var)
    if py is None:
        raise RuntimeError(f"找不到 face venv 的 python（{env_var}）")
    req = {"zip": str(zip_path), "frames": frames, "det_size": det_size,
           "conf": conf, "min_face": min_face}
    body = _call_worker(req, env_var=env_var, timeout=timeout)
    return body.get("results") or []


def _call_worker(req: dict[str, Any], *, env_var: str, timeout: int) -> dict[str, Any]:
    """起一个 worker 子进程，喂一个 JSON 请求，拿回一个 JSON 响应。

    worker 是「读一个 JSON → 写一个 JSON → 退出」的短命进程 ——
    模型加载只要约 0.5 秒，换来的是「暂停 / 取消直接 kill 就行，
    不会有常驻 worker 卡住了这种状态」。
    """
    py = face_env_python(env_var)
    if py is None:
        raise RuntimeError(f"找不到 face venv 的 python（{env_var}）")
    try:
        proc = subprocess.run(
            [str(py), str(_worker_script())],
            input=json.dumps(req, ensure_ascii=False),
            capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"worker 超时（{timeout} 秒）") from exc
    except OSError as exc:
        raise RuntimeError(f"起不来 worker：{exc}") from exc

    if not proc.stdout.strip():
        raise RuntimeError((proc.stderr or "worker 没输出")[-800:])
    try:
        body = json.loads(proc.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError) as exc:
        raise RuntimeError(
            f"worker 输出不是 JSON：{(proc.stderr or '')[-400:]}") from exc
    if body.get("status") != "ok":
        raise RuntimeError(str(body.get("message") or "worker 报错"))
    return body


def detect_image(raw: bytes, *, det_size: int = DEFAULT_DET_SIZE,
                 conf: float = DEFAULT_CONF, min_face: int = 16,
                 embed: int | None = -1,
                 env_var: str = "MINIMEDIA_FACE_ENV",
                 timeout: int = WORKER_TIMEOUT_S) -> dict[str, Any]:
    """阶段21b：对**一张单独的图**（参考照片）检测人脸。

    `embed`：-1 = 所有脸都算特征；None = 只检测不算；>= 0 = 只算第 N 张脸。
    返回 `{"w", "h", "faces": [{"index", "box", "conf", "width", "height",
    "embedding_b64"?}]}`。

    ⚠️ 参考照片的 `min_face` 默认比素材帧**低**（16 而不是 32）：
    太小的脸要**列出来给用户看**（界面灰掉、不让选），而不是悄悄丢掉。
    """
    import base64
    req = {"image_b64": base64.b64encode(raw).decode("ascii"),
           "det_size": det_size, "conf": conf, "min_face": min_face,
           "embed": embed}
    body = _call_worker(req, env_var=env_var, timeout=timeout)
    return body.get("image") or {"w": 0, "h": 0, "faces": []}


def ingest_photo(con, data_dir: Path | str, person_id: int, filename: str,
                 raw: bytes, *, det_size: int = DEFAULT_DET_SIZE,
                 conf: float = DEFAULT_CONF,
                 env_var: str = "MINIMEDIA_FACE_ENV") -> dict[str, Any]:
    """阶段21b：上传一张参考照片 → 检测 → 入库。

    返回 `{"photo_id", "status", "faces", "image"}`：
      - `status == "ok"`   一张脸，已经入库
      - `status == "pick"` 多张脸，等用户点选哪张是他（照片已存，特征留空）

    0 张脸 / 格式不对 / 重复上传 → 抛 `people_refs.PeopleRefError`。

    流程：先**只检测**（不算特征，快）→ 1 张脸再单独算特征；
    多张脸就等用户点选（`pick_photo_face`）。
    """
    import people_refs as pr

    img = detect_image(raw, det_size=det_size, conf=conf, min_face=16,
                       embed=None, env_var=env_var)
    faces = img.get("faces") or []
    if not faces:
        raise pr.PeopleRefError("这张图里没找到人脸")
    if len(faces) == 1:
        img = detect_image(raw, det_size=det_size, conf=conf, min_face=16,
                           embed=0, env_var=env_var)
        faces = img.get("faces") or []
    r = pr.add_photo(con, data_dir, person_id, filename, raw, faces,
                     model=fc.DEFAULT_MODEL, algo_ver=fc.ALGO_VER)
    # 图片的宽高给界面用（画脸框要按比例）
    r["image"] = {"w": int(img.get("w") or 0), "h": int(img.get("h") or 0)}
    return r


def pick_photo_face(con, data_dir: Path | str, photo_id: int, index: int, *,
                    det_size: int = DEFAULT_DET_SIZE,
                    conf: float = DEFAULT_CONF,
                    env_var: str = "MINIMEDIA_FACE_ENV") -> dict[str, Any]:
    """阶段21b：多张脸的照片，用户点选了第 `index` 张 → 重新提一次特征、只取那张。

    无状态：不在内存里记「谁待选」—— 照片和待选状态都在库里，
    刷新页面 / 换个人操作都不会丢。
    """
    import people_refs as pr

    photos = con.execute(
        "SELECT path FROM people_ref_photos WHERE photo_id=?",
        (int(photo_id),)).fetchone()
    if photos is None:
        raise pr.PeopleRefError(f"没有这张照片（photo_id={photo_id}）")
    raw = pr.photo_abs_path(data_dir, photos[0]).read_bytes()
    img = detect_image(raw, det_size=det_size, conf=conf, min_face=16,
                       embed=int(index), env_var=env_var)
    faces = img.get("faces") or []
    if int(index) >= len(faces):
        raise pr.PeopleRefError(
            f"这张图里没有第 {index} 张脸（这次检出 {len(faces)} 张）")
    return pr.pick_face(con, int(photo_id), int(index), faces[int(index)])


def _call_guarded(fn: Callable[[], list[dict]], box: dict[str, Any]) -> None:
    """在后台线程里调 worker，把结果 / 异常放进 box。"""
    try:
        box["got"] = fn()
    except Exception as exc:  # noqa: BLE001 —— 原样带回给主线程
        box["err"] = exc


def run_pipeline(con, data_dir: Path | str, *, force: bool = False,
                 model: str = fc.DEFAULT_MODEL, algo_ver: int = fc.ALGO_VER,
                 only: Iterable[int] | None = None,
                 det_size: int = DEFAULT_DET_SIZE, conf: float = DEFAULT_CONF,
                 min_face: int = DEFAULT_MIN_FACE,
                 progress: Callable[[int, int, dict[str, Any]], None] | None = None,
                 on_error: Callable[[str, str], None] | None = None,
                 stop_check: Callable[[], bool] | None = None,
                 env_var: str = "MINIMEDIA_FACE_ENV") -> dict[str, Any]:
    """跑完整的人脸识别管线。

    返回 {"total","done","encoded","failed","stopped","faces","skipped"}。

    - `encoded`：成功识别完的视频数（**没认出脸也算成功**）
    - `faces`：一共认出多少张脸
    - `skipped`：识别成功但一张脸都没有的视频数
    """
    stats = {"total": 0, "done": 0, "encoded": 0, "failed": 0, "stopped": 0,
             "faces": 0, "skipped": 0}
    # ⚠️ 先确保表存在 —— 真实库里可能还没有 face_* 这几张表
    # （第一次跑的时候肯定没有），plan() 的 LEFT JOIN face_runs 会直接报
    # "no such table: face_runs"。
    fc.ensure_face_schema(con)
    sig = fc.params_signature(det_size, conf, min_face)
    todo = plan(con, force=force, model=model, algo_ver=algo_ver, params=sig,
                only=only)
    stats["total"] = len(todo)
    if progress:
        progress(0, stats["total"], stats)
    if not todo:
        return stats

    data_dir = Path(data_dir)
    for item in todo:
        if stop_check is not None and stop_check():
            stats["stopped"] = 1
            break
        asset_id = item["asset_id"]
        zip_path = data_dir / item["zip_path"]
        try:
            frames = _frame_members(zip_path)
            if not frames:
                raise RuntimeError("帧集读不出来（zip 不在 / meta.json 坏了）")

            # 调 worker 期间盯着暂停/取消标记（阶段19b 的教训：
            # 只在每个视频开头看的话，点了暂停要等一整个视频跑完）。
            box: dict[str, Any] = {}
            th = threading.Thread(
                target=_call_guarded,
                args=(lambda: face_batch(zip_path, frames, det_size=det_size,
                                         conf=conf, min_face=min_face,
                                         env_var=env_var), box),
                daemon=True)
            th.start()
            stopped = False
            while th.is_alive():
                th.join(0.3)
                if stop_check is not None and stop_check():
                    th.join(GRACE_S)   # 先让它自己跑完这一段
                    stopped = True
                    break
            if stopped:
                stats["stopped"] = 1
                break
            if "err" in box:
                raise box["err"]

            results = box.get("got") or []
            rows = []
            for r in results:
                faces = []
                for f in (r.get("faces") or []):
                    emb = fc.decode_vec_b64(f.get("embedding_b64") or "")
                    if not emb:
                        continue
                    faces.append({"box": f.get("box") or [],
                                  "conf": f.get("conf") or 0.0,
                                  "embedding": emb})
                rows.append({"frame_idx": r.get("idx"), "faces": faces})
            got = fc.write_faces(con, asset_id, rows, sha256=item["sha256"],
                                 model=model, algo_ver=algo_ver,
                                 f_tier=item.get("tier") or "standard",
                                 params=sig)
            con.commit()
            stats["encoded"] += 1
            stats["faces"] += got["written"]
            if not got["written"]:
                stats["skipped"] += 1
        except Exception as exc:  # noqa: BLE001 —— 一个视频挂不能带倒整条管线
            stats["failed"] += 1
            if on_error:
                on_error(item["path"], f"{type(exc).__name__}: {exc}")
            try:
                con.rollback()
            except Exception:
                pass

        stats["done"] += 1
        if progress:
            progress(stats["done"], stats["total"], stats)
    return stats
