#!/usr/bin/env python3
"""阶段19：视觉向量管线（读帧 → 编码 → 写库）。

编排层，跑在**主程序**的 venv 里（纯标准库）。
真正的推理在 vision venv 的 embed_worker.py 里跑，两边 JSON 通信。

跟 vision_pipeline 一个套路，区别是：
  - YOLOE 每批 32 帧起一个进程（模型小，26L 加载几秒）
  - SigLIP 是**常驻进程**（模型 4.2 GiB，加载 26.4 秒 —— 每批重载光冷启动就几小时）

### 帧从哪来

复用阶段10 已抽好的帧集（`<数据目录>/frames/*.zip`），
不重新抽帧 —— 抽帧要解码视频，很慢。

### 增量

靠 vector_runs 表：内容（sha256）没变、模型没变、算法版本没变、
帧档位没变 → 跳过。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import threading
import zipfile
from pathlib import Path
from typing import Any, Callable

import vectors as vec

HERE = Path(__file__).resolve().parent
DEFAULT_VISION_ENV = Path.home() / "Library/Application Support/MiniMedia/vision_env"

# 一次送多少帧给 worker。worker 内部也会按 32 张切批。
BATCH_SIZE = 64

# 叫停的时候，先给当前这批帧多久自己跑完。
# 模型热的时候一批 1.5 秒 → 等得起，worker 活着，续跑不用重载 26 秒；
# 模型正在加载的那 26 秒 → 等不起，超时就 kill（实测点暂停 0.3 秒就停）。
GRACE_S = 2.0


def vision_env_python(env_var: str = "MINIMEDIA_VISION_ENV") -> Path | None:
    """vision venv 里的 python。找不到返回 None。"""
    base = Path(os.environ.get(env_var) or str(DEFAULT_VISION_ENV)).expanduser()
    py = base / "bin" / "python"
    return py if py.is_file() else None


def vision_env_ready(env_var: str = "MINIMEDIA_VISION_ENV") -> bool:
    return vision_env_python(env_var) is not None


def _worker_script() -> Path:
    return HERE / "embed_worker.py"


class EmbedWorker:
    """常驻的向量编码 worker。

    ⚠️ 为什么必须常驻：SigLIP 加载 26.4 秒。
    用完记得 close()（或者用 with）。
    """

    def __init__(self, env_var: str = "MINIMEDIA_VISION_ENV") -> None:
        self._env_var = env_var
        self._proc: subprocess.Popen | None = None

    def start(self) -> None:
        py = vision_env_python(self._env_var)
        if py is None:
            raise RuntimeError(
                f"找不到 vision venv 的 python（{self._env_var}）")
        self._proc = subprocess.Popen(
            [str(py), str(_worker_script())],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, bufsize=1)

    def close(self) -> None:
        if self._proc is None:
            return
        try:
            if self._proc.stdin:
                self._proc.stdin.write(json.dumps({"op": "quit"}) + "\n")
                self._proc.stdin.flush()
                self._proc.stdin.close()
            self._proc.wait(timeout=10)
        except Exception:
            try:
                self._proc.kill()
            except Exception:
                pass
        self._proc = None

    def kill(self) -> None:
        """硬杀（不等它响应）。

        ⚠️ 用在「暂停/取消要**立刻**生效」的时候：
        调用方正卡在 `readline()` 上（模型加载 26 秒 / 编码一批帧），
        杀掉进程 → readline 立刻返回空串 → 那边抛 RuntimeError 自己收尾。
        之后 `_proc` 是 None，下次调用会**自动重起**一个（重载模型）。
        """
        if self._proc is None:
            return
        try:
            self._proc.kill()
        except Exception:
            pass
        self._proc = None

    def __enter__(self) -> "EmbedWorker":
        self.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def _call(self, req: dict) -> dict:
        if self._proc is None:
            self.start()
        assert self._proc is not None
        try:
            self._proc.stdin.write(json.dumps(req, ensure_ascii=False) + "\n")
            self._proc.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            raise RuntimeError(f"worker 挂了：{exc}") from exc
        line = self._proc.stdout.readline()
        if not line:
            err = ""
            try:
                err = self._proc.stderr.read()[-800:]
            except Exception:
                pass
            raise RuntimeError(f"worker 没响应：{err}")
        try:
            body = json.loads(line)
        except ValueError as exc:
            raise RuntimeError(f"worker 输出不是 JSON：{line[:200]}") from exc
        if body.get("error"):
            raise RuntimeError(str(body["error"]))
        return body

    def encode_images(self, items: list[dict]) -> list[dict]:
        return self._call({"op": "encode_images", "items": items})["results"]

    def encode_text(self, text: str) -> str:
        return self._call({"op": "encode_text", "text": text})["vec_b64"]


# ---------- 常驻 worker（给 API 用） ----------

_SHARED: "EmbedWorker | None" = None
_SHARED_LOCK = None


def _lock():
    global _SHARED_LOCK
    if _SHARED_LOCK is None:
        import threading
        # ⚠️ 必须是 **RLock**（可重入）——
        #    encode_text_shared 持着锁调 shared_worker()，
        #    后者又要拿同一把锁。普通 Lock 会死锁。
        _SHARED_LOCK = threading.RLock()
    return _SHARED_LOCK


def shared_worker(env_var: str = "MINIMEDIA_VISION_ENV") -> "EmbedWorker":
    """拿那个**常驻**的编码 worker（没有就起一个）。

    ⚠️ **为什么需要常驻**：
    SigLIP 加载一次 26.4 秒（4.2 GiB 权重）。
    每次查询都新起一个进程的话，**每次查询都要等 26 秒** ——
    搜个画面等半分钟，这个功能等于没有。

    起一次之后一直在那儿，第二次查询只要 0.13 秒（文本编码）
    + 0.39 秒（17894×1152 全量余弦）。

    ⚠️ 线程安全：FastAPI 的同步端点跑在线程池里，
    多个请求可能同时打进来 —— 所以所有调用都要走同一把锁。
    """
    global _SHARED
    with _lock():
        if _SHARED is None:
            w = EmbedWorker(env_var)
            w.start()
            _SHARED = w
        return _SHARED


def close_shared_worker() -> None:
    """关掉常驻 worker（进程退出时调）。"""
    global _SHARED
    with _lock():
        if _SHARED is not None:
            try:
                _SHARED.close()
            except Exception:
                pass
            _SHARED = None
        _mark_cold()


def encode_text_shared(text: str,
                       env_var: str = "MINIMEDIA_VISION_ENV") -> list[float]:
    """用常驻 worker 编码一段文字。返回向量（失败返回 []）。"""
    import vectors as _vec
    with _lock():
        b64 = shared_worker(env_var).encode_text(text)
    return _vec.decode_vec_b64(b64)


def plan(con, *, force: bool = False, model: str = vec.DEFAULT_MODEL,
         algo_ver: int = vec.ALGO_VER) -> list[dict[str, Any]]:
    """算出要算向量的视频。

    跳过条件（跟 vision_pipeline.plan 一个套路）：
      - 已经算过
      - 内容（sha256）没变
      - 模型没换
      - 算法版本没换
      - **帧档位没换**
    """
    rows = con.execute(
        "SELECT a.asset_id, a.path, a.sha256, f.zip_path, "
        "       COALESCE(f.tier, 'standard') AS frame_tier, "
        "       vr.sha256 AS seen_sha, vr.model AS seen_model, "
        "       vr.algo_ver AS seen_algo, "
        "       COALESCE(vr.f_tier, 'standard') AS seen_tier "
        "FROM assets a "
        "JOIN frame_sets f ON f.asset_id = a.asset_id "
        "LEFT JOIN vector_runs vr ON vr.asset_id = a.asset_id "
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


def _extract_frames(zip_path: Path, dest: Path) -> list[dict]:
    """把帧集 zip 解到临时目录，返回 [{'idx', 't', 'frame'}]。"""
    try:
        with zipfile.ZipFile(str(zip_path)) as z:
            meta = json.loads(z.read("meta.json"))
    except (OSError, KeyError, ValueError, zipfile.BadZipFile):
        return []
    frames = meta.get("frames") or []
    out: list[dict] = []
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
                out.append({"idx": idx, "t": fr.get("t"), "frame": str(dst)})
    except (OSError, zipfile.BadZipFile):
        return []
    return out


def _encode_batch(worker: "EmbedWorker", items: list[dict],
                  stop_check: Callable[[], bool] | None,
                  poll_s: float = 0.3) -> tuple[list[dict] | None, bool]:
    """编码一批帧，**期间每 poll_s 看一眼暂停/取消标记**。

    返回 `(结果, 是否被叫停)`。被叫停时结果为 None。

    ⚠️ 为什么不能直接 `worker.encode_images(items)`：
    那一行会**阻塞**到这批跑完 —— 而第一批里含 SigLIP 的**模型加载
    （26.4 秒）**，这段时间主线程什么都做不了，用户点的「暂停/取消」
    要等 26 秒以上才生效（实测：点暂停后 38 秒才停）。

    所以把调用放到后台线程里跑，主线程只管轮询标记；
    一旦要停就 `kill()` 掉 worker —— readline 立刻返回空串，
    那个线程自己抛错收尾，不会泄漏。

    ⚠️ 锁：worker 是**共用**的（常驻那一个），所以调用要拿同一把锁，
    否则跟「搜画面」的文本编码抢同一个进程的 stdin/stdout。
    """
    box: dict[str, Any] = {}
    th = threading.Thread(
        target=lambda: _call_guarded(worker, items, box), daemon=True)
    th.start()
    while th.is_alive():
        th.join(poll_s)
        if stop_check is not None and stop_check():
            # ⚠️ 先**等这一批自己跑完**（最多 GRACE_S 秒），别急着杀 ——
            #    模型热的时候一批只要 1.5 秒，杀掉的话下次续跑要重载 26 秒。
            #    但模型**正在加载**的那 26 秒不能干等 ——
            #    所以超时才 kill（实测：点暂停后 0.3 秒就停）。
            th.join(GRACE_S)
            if th.is_alive():
                worker.kill()
                _mark_cold()   # 进程没了，模型也没了 —— 下次要重载
                th.join(1.0)   # 真 worker：readline 立刻返回，线程自己收尾
            return None, True
    if "err" in box:
        raise box["err"]
    return box.get("got") or [], False


def _call_guarded(worker: "EmbedWorker", items: list[dict],
                  box: dict[str, Any]) -> None:
    try:
        with _lock():
            box["got"] = worker.encode_images(items)
    except Exception as exc:  # noqa: BLE001 —— 原样带回给主线程
        box["err"] = exc


# 常驻 worker 有没有**已经加载过模型**。
# 第一次编码要等 26.4 秒 —— 那段时间界面上得说人话，
# 不然用户看着进度条不动，以为什么都没发生（实测踩过）。
_WARM = False


def _set_warm() -> None:
    global _WARM
    _WARM = True


def _mark_cold() -> None:
    """worker 进程没了（被 kill / 关掉了）→ 下次调用要重新加载模型。"""
    global _WARM
    _WARM = False


def is_warm() -> bool:
    return _WARM


def run_pipeline(con, data_dir: Path | str, *, force: bool = False,
                 model: str = vec.DEFAULT_MODEL,
                 algo_ver: int = vec.ALGO_VER,
                 progress: Callable[[int, int, dict[str, Any]], None] | None = None,
                 on_error: Callable[[str, str], None] | None = None,
                 on_note: Callable[[str], None] | None = None,
                 stop_check: Callable[[], bool] | None = None,
                 env_var: str = "MINIMEDIA_VISION_ENV") -> dict[str, Any]:
    """跑完整的向量管线。

    返回 {"total","done","encoded","failed","stopped","vectors"}。

    ⚠️ 用**常驻** worker（`shared_worker`），不是每次新起一个：
      - 每次续跑不用重载 26.4 秒的模型（实测：暂停→继续后任务又卡 26 秒）
      - 整个程序里只有**一个** SigLIP 进程在内存里（4.2 GiB），
        「算向量」和「搜画面」共用它

    ⚠️ 暂停/取消在**三个地方**检查（实测踩过的坑）：
      1. 每个视频开头（原来只有这一处）
      2. 编码一批帧的**过程中**（模型加载那 26 秒也能立刻停）
      3. 全部跑完之后 —— 取消标记如果落在**最后一个视频**的处理过程中，
         循环会直接结束，标记就**被吞掉**了（实测：任务最后走了 DONE）
    """
    stats = {"total": 0, "done": 0, "encoded": 0, "failed": 0,
             "skipped": 0, "stopped": 0, "vectors": 0}
    todo = plan(con, force=force, model=model, algo_ver=algo_ver)
    stats["total"] = len(todo)
    if progress:
        progress(0, stats["total"], stats)
    if not todo:
        return stats

    data_dir = Path(data_dir)
    tmpdir = Path(tempfile.mkdtemp(prefix="minimedia-vec-"))
    worker = shared_worker(env_var)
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

                # 分批送。按帧的顺序送，返回也按顺序 ——
                # 用「送出去时的顺序」对齐，不要靠 idx 反查
                # （worker 失败时会跳过某一帧，长度对不上）。
                results: list[dict] = []
                for i in range(0, len(frames), BATCH_SIZE):
                    batch = frames[i:i + BATCH_SIZE]
                    if on_note and not _WARM:
                        on_note("正在加载 SigLIP 模型（第一次约 26 秒）…")
                    got, aborted = _encode_batch(
                        worker, [{"frame": f["frame"]} for f in batch],
                        stop_check)
                    if aborted:
                        stats["stopped"] = 1
                        break
                    if not _WARM:
                        _set_warm()
                        if on_note:
                            on_note("")
                    for f, g in zip(batch, got or []):
                        if g.get("error"):
                            continue
                        results.append({"frame_idx": f["idx"],
                                        "vec": vec.decode_vec_b64(
                                            g.get("vec_b64") or "")})
                if stats["stopped"]:
                    break

                summary = vec.write_vectors(
                    con, asset_id, results, sha256=item["sha256"],
                    model=model, algo_ver=algo_ver,
                    f_tier=item.get("tier") or "standard")
                stats["encoded"] += 1
                stats["vectors"] += summary["written"]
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

        # ⚠️ 全部跑完再查一次标记 ——
        #    取消/暂停如果落在**最后一个视频**的处理过程中，
        #    循环已经结束了，不查这一次的话标记就被吞掉了
        #    （实测：任务最后走了 DONE，用户点的「取消」石沉大海）。
        if not stats["stopped"] and stop_check is not None and stop_check():
            stats["stopped"] = 1
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    return stats


def search_text(con, data_dir: Path | str, text: str, *, top_k: int = 20,
                model: str = vec.DEFAULT_MODEL, algo_ver: int = vec.ALGO_VER,
                env_var: str = "MINIMEDIA_VISION_ENV") -> list[dict[str, Any]]:
    """用一段中文（英文也行）检索最像的帧。

    返回 [{"asset_id", "frame_idx", "score"}]，按相似度倒序。
    """
    with EmbedWorker(env_var) as worker:
        b64 = worker.encode_text(text)
    qvec = vec.decode_vec_b64(b64)
    if not qvec:
        return []
    return vec.search(con, qvec, top_k=top_k, model=model,
                      algo_ver=algo_ver)
