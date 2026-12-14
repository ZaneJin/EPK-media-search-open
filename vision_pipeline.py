#!/usr/bin/env python3
"""阶段15：视觉检测管线（读帧 → 检测 → 写库）。

编排层，跑在**主程序**的 venv 里（纯标准库）。
真正的推理在另一个 venv 的 detect_worker.py 里跑，两边 JSON 通信。

### 为什么要有这个文件

模型推理要 torch + ultralytics（依赖树很重），
主程序要保持纯标准库 + `python3 -I` 能跑。
所以拆成两个进程：
    主程序（本文件）        读帧集 → 调 worker → 写库
    vision venv（worker）  加载 YOLOE → 检测 → 回 JSON

### 帧从哪来

**复用阶段10 已经抽好的帧集**（`<数据目录>/frames/*.zip`）。
不重新抽帧 —— 抽帧要解码视频，很慢；而帧集里已经有带时间戳的 JPEG 了。

### 增量

靠 visual_runs 表：这个视频检测过、且内容（sha256）没变、且算法版本没变
→ 跳过。所以重跑只会处理新增/变更/改了参数的视频。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path
from typing import Any, Callable

import vision as vis
# 阶段52：「哪些文件算视频」的 SQL 片段收拢到一处（videomatch 纯标准库）。
from videomatch import video_ext_sql

HERE = Path(__file__).resolve().parent
DEFAULT_VISION_ENV = Path.home() / "Library/Application Support/MiniMedia/vision_env"

# 一次送多少帧给 worker。
# ⚠️ 不要太大：worker 是逐帧推理的，一次送太多会让 stdout 缓冲很大，
# 而且内存里要同时存所有帧的像素。32 是个稳妥值。
BATCH_SIZE = 32

# 检测置信度阈值。低于这个值的不算检出。
# 实测（测试素材）：人的脸/身体在 0.33~0.85 之间，
# 古镇建筑/航拍/随手拍全是 0 个 —— 说明 0.25 已经很保守了。
DEFAULT_CONF = 0.25

# 用 CPU 还是 MPS。
# ⚠️ 实测 **CPU 更快**（0.167 vs 0.299 秒/帧）——
#    26L 模型在 MPS 上有大量同步等待。所以默认 CPU。
DEFAULT_DEVICE = "cpu"


def vision_env_python(env_var: str = "MINIMEDIA_VISION_ENV") -> Path | None:
    """vision venv 里的 python。找不到返回 None。"""
    base = Path(os.environ.get(env_var) or str(DEFAULT_VISION_ENV)).expanduser()
    py = base / "bin" / "python"
    return py if py.is_file() else None


def vision_env_ready(env_var: str = "MINIMEDIA_VISION_ENV") -> bool:
    return vision_env_python(env_var) is not None


def ensure_clip_shim(env_var: str = "MINIMEDIA_VISION_ENV") -> bool:
    """把 `clip` 兼容层装进 vision venv 的 site-packages。

    为什么需要：ultralytics 的 `nn/text_model.py` 顶层 `import clip`，
    而那个 git 包离线装不上。我们用 open_clip 的 BPE 顶替
    （同一套 OpenAI CLIP 词表，行为一致）。

    ⚠️ **每次都检查**：venv 一旦重建（比如换机器、pip 升级），
    site-packages 里的东西就没了。装一次不够，得每次确保它在。
    """
    py = vision_env_python(env_var)
    if py is None:
        return False
    shim = HERE / "_vendor" / "clip" / "__init__.py"
    if not shim.is_file():
        return False
    # 找 site-packages
    probe = subprocess.run(
        [str(py), "-c", "import site,sys; print(site.getsitepackages()[0])"],
        capture_output=True, text=True)
    if probe.returncode != 0:
        return False
    site_dir = Path(probe.stdout.strip())
    target = site_dir / "clip" / "__init__.py"
    try:
        if target.is_file() and target.read_bytes() == shim.read_bytes():
            return True
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(shim, target)
        return True
    except OSError:
        return False


def _worker_script() -> Path:
    return HERE / "detect_worker.py"


def backfill_frame_times(con, data_dir: Path | str) -> int:
    """从帧集 zip 的 meta.json 回填**每一帧**的时刻。

    为什么需要：frame_detections 只记「检出了什么」——
    没检出的帧没有行，于是「第 2 帧在 3.2 秒，什么也没检出」这个信息丢了。
    而「哪几秒是空的」恰恰是空镜判断的证据。

    帧集 zip 里的 meta.json 有**所有**帧的时刻（不管有没有检出），
    所以从它回填最准 —— 它是帧的权威来源。

    ⚠️ 这是**修复**动作，不是正常流程的一部分：
    正常的检测流程里 write_detection() 会顺手写好 asset_frames。
    只有「表是后来加的、库里有旧数据」时才需要回填一次。

    返回回填了多少帧。
    """
    data_dir = Path(data_dir)
    rows = con.execute(
        "SELECT v.asset_id, f.zip_path FROM asset_visual v "
        "JOIN frame_sets f ON f.asset_id = v.asset_id").fetchall()
    n = 0
    for r in rows:
        z = data_dir / r["zip_path"]
        try:
            with zipfile.ZipFile(str(z)) as zf:
                meta = json.loads(zf.read("meta.json"))
        except (OSError, KeyError, ValueError, zipfile.BadZipFile):
            continue
        for fr in meta.get("frames") or []:
            con.execute(
                "INSERT OR REPLACE INTO asset_frames(asset_id, frame_idx, frame_t) "
                "VALUES(?,?,?)",
                (r["asset_id"], int(fr.get("idx") or 0), fr.get("t")))
            n += 1
    con.commit()
    return n


def plan(con, *, force: bool = False, model: str = vis.DEFAULT_MODEL,
         algo_ver: int = vis.ALGO_VER) -> list[dict[str, Any]]:
    """算出要检测哪些视频。

    跳过条件（跟 transcript.plan 一个套路）：
      - 已经检测过
      - 内容（sha256）没变
      - 模型没换
      - 算法版本没换
      - **帧档位没换**（阶段17）

    ⚠️ **必须有帧集**才能检测（我们要复用阶段10 的帧）。
    没有帧集的视频跳过 —— 它们没法被检测，也不该被反复尝试。

    ⚠️ 阶段17：帧档位也要算进「检测身份」。
       检测结果是用**某一档的帧**算出来的 ——
       档位一换（标准 → 密集），帧数变了，判定也就变了，
       旧结果必须作废重检，否则会拿着 2 帧的结果当 10 帧的用。
    """
    rows = con.execute(
        "SELECT a.asset_id, a.path, a.sha256, f.zip_path, "
        "       COALESCE(f.tier, 'standard') AS frame_tier, "
        "       vr.sha256 AS seen_sha, vr.model AS seen_model, "
        "       vr.algo_ver AS seen_algo, "
        "       COALESCE(vr.f_tier, 'standard') AS seen_tier "
        "FROM assets a "
        "JOIN frame_sets f ON f.asset_id = a.asset_id "
        "LEFT JOIN visual_runs vr ON vr.asset_id = a.asset_id "
        "WHERE " + video_ext_sql("a.path") + " "
        "ORDER BY a.asset_id"
    ).fetchall()

    todo: list[dict[str, Any]] = []
    for r in rows:
        if (not force and r["seen_sha"] == r["sha256"]
                and r["seen_model"] == model
                and r["seen_algo"] == algo_ver
                and r["seen_tier"] == r["frame_tier"]):
            continue
        todo.append({"asset_id": r["asset_id"], "path": r["path"],
                     "sha256": r["sha256"], "zip_path": r["zip_path"],
                     "tier": r["frame_tier"]})
    return todo


def _read_meta(zip_path: Path) -> dict[str, Any]:
    """读帧集里的 meta.json（帧的时间点在那儿）。"""
    try:
        with zipfile.ZipFile(str(zip_path)) as z:
            with z.open("meta.json") as f:
                return json.loads(f.read().decode("utf-8"))
    except (OSError, KeyError, ValueError, zipfile.BadZipFile):
        return {}


def _extract_frames(zip_path: Path, dest: Path) -> list[dict[str, Any]]:
    """把帧集 zip 解到临时目录，返回 [{'idx':..,'t':..,'frame': 路径}]。

    ⚠️ **dest 必须先建目录** —— 否则 write_bytes 抛 FileNotFoundError，
    而 FileNotFoundError 是 OSError 的子类，会被下面的 except 吞掉，
    结果变成「帧集读不出来」，所有视频全失败（实测踩过：
    348 个视频 0.6 秒全挂，看日志才发现是这里）。
    """
    meta = _read_meta(zip_path)
    frames = meta.get("frames") or []
    out: list[dict[str, Any]] = []
    try:
        dest.mkdir(parents=True, exist_ok=True)
    except OSError:
        return []
    try:
        with zipfile.ZipFile(str(zip_path)) as z:
            for fr in frames:
                member = fr.get("member")
                if not member:
                    continue
                idx = int(fr.get("idx") or 0)
                dst = dest / f"{idx:03d}.jpg"
                try:
                    dst.write_bytes(z.read(member))
                except KeyError:
                    continue
                out.append({"idx": idx, "t": fr.get("t"), "frame": str(dst),
                            # 阶段18：这一帧的亮度（YHIGH）。
                            # 黑帧要**从「有人帧占比」的分母里剔掉** ——
                            # 黑帧不是「没人」，是「没信息」。
                            "yhigh": fr.get("yhigh")})
    except (OSError, zipfile.BadZipFile):
        return []
    return out


def detect_batch(items: list[dict[str, Any]], *, classes: list[str],
                 conf: float = DEFAULT_CONF, device: str = DEFAULT_DEVICE,
                 env_var: str = "MINIMEDIA_VISION_ENV") -> tuple[list[dict], str]:
    """调 worker 检测一批帧。返回 (结果, 错误信息)。

    错误信息非空 = worker 没跑成功。
    """
    py = vision_env_python(env_var)
    if py is None:
        return [], f"找不到 vision venv 的 python（{env_var}）"
    if not ensure_clip_shim(env_var):
        return [], "装不上 clip 兼容层"

    req = {"items": items, "classes": classes, "conf": conf, "device": device}
    try:
        proc = subprocess.run(
            [str(py), str(_worker_script())],
            input=json.dumps(req), capture_output=True, text=True, timeout=1800)
    except subprocess.TimeoutExpired:
        return [], "worker 超时（30 分钟）"
    except OSError as exc:
        return [], f"起不来 worker：{exc}"

    if not proc.stdout.strip():
        return [], (proc.stderr or "worker 没输出")[-800:]
    try:
        body = json.loads(proc.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return [], (proc.stderr or "worker 输出不是 JSON")[-800:]
    if body.get("status") != "ok":
        return [], str(body.get("message") or "worker 报错")
    return body.get("results") or [], ""


def run_pipeline(con, data_dir: Path | str, *, force: bool = False,
                 classes: list[str] | None = None,
                 conf: float = DEFAULT_CONF, device: str = DEFAULT_DEVICE,
                 progress: Callable[[int, int, dict[str, Any]], None] | None = None,
                 on_error: Callable[[str, str], None] | None = None,
                 stop_check: Callable[[], bool] | None = None,
                 env_var: str = "MINIMEDIA_VISION_ENV") -> dict[str, Any]:
    """跑完整的视觉检测管线。

    返回 {"total","done","analyzed","empty","with_people","failed","stopped",...}
    """
    classes = list(classes or vis.DETECT_CLASSES)
    stats = {"total": 0, "done": 0, "analyzed": 0, "empty": 0,
             "with_people": 0, "failed": 0, "skipped": 0, "stopped": 0,
             "detections": 0}
    todo = plan(con, force=force)
    stats["total"] = len(todo)
    if progress:
        progress(0, stats["total"], stats)
    if not todo:
        return stats

    data_dir = Path(data_dir)
    tmpdir = Path(tempfile.mkdtemp(prefix="minimedia-vision-"))
    try:
        for item in todo:
            if stop_check is not None and stop_check():
                stats["stopped"] = 1
                break
            asset_id = item["asset_id"]
            zip_path = data_dir / item["zip_path"]
            try:
                frames = _extract_frames(zip_path, tmpdir / str(asset_id))
                if not frames:
                    raise RuntimeError("帧集读不出来")
                # 分批送
                results: list[dict[str, Any]] = []
                err = ""
                for i in range(0, len(frames), BATCH_SIZE):
                    batch = frames[i:i + BATCH_SIZE]
                    got, err = detect_batch(batch, classes=classes, conf=conf,
                                           device=device, env_var=env_var)
                    if err:
                        break
                    results.extend(got)
                if err:
                    raise RuntimeError(err)

                # 阶段18：把亮度补回检测结果。
                #
                # ⚠️ worker 的响应只回 {idx, t, detections} ——
                #    不改那个契约（它跑在独立 venv 里，改了要两边同步）。
                #    这里按 idx 把 meta 里的 yhigh 贴回去。
                yhigh_by_idx = {f["idx"]: f.get("yhigh") for f in frames}
                for r in results:
                    r["yhigh"] = yhigh_by_idx.get(r.get("idx"))

                summary = vis.write_detection(
                    con, asset_id, results, sha256=item["sha256"],
                    f_tier=item.get("tier") or "standard")
                con.commit()
                stats["analyzed"] += 1
                stats["detections"] += sum(len(r.get("detections") or [])
                                           for r in results)
                if summary["is_empty"]:
                    stats["empty"] += 1
                else:
                    stats["with_people"] += 1
            except Exception as exc:
                stats["failed"] += 1
                if on_error:
                    on_error(item["path"], f"{type(exc).__name__}: {exc}")
                try:
                    con.rollback()
                except Exception:
                    pass
            finally:
                shutil.rmtree(tmpdir / str(asset_id), ignore_errors=True)

            stats["done"] += 1
            if progress:
                progress(stats["done"], stats["total"], stats)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    return stats
