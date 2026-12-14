#!/usr/bin/env python3
"""阶段9：暂停 / 断点续跑 / 取消 的测试。

跑法：
    python3 -I tests/test_pause.py

测什么：
  A. 暂停：点暂停 → 状态变 PAUSED，进度保留
  B. 断点续跑：继续后，已扫过的文件不重做
  C. 取消：取消后状态变 CANCELED，已入库的数据保留
  D. 边界防御：暂停/取消不存在的任务、恢复已完成的任务
  E. 暂停任务清单
  F. 关电脑模拟：进程被杀 → 重启后僵尸 RUNNING 变成 PAUSED（不是 FAILED）
  G. scan() 提前停下：不会把「还没扫到」的文件当成「源文件已删除」抹掉

⚠️ 测「停在半路」的两个坑：
  1. 120 个小文件扫完只要几毫秒 —— 等状态变成 RUNNING 时任务早 DONE 了，
     那样测不到中途停止。所以用**真图**（PIL 生成），
     让缩略图阶段变成慢活，整个任务能跑好几秒。
  2. 用户点「暂停」的时候任务很可能**还在排队**（worker 每 0.5 秒才认领一次），
     所以暂停请求一提交就写标记，worker 领走后在第一个提交点（50 个文件）就停。
     这也正是真实场景 —— 所以「排队中也能暂停」本身就是个该支持的状态。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
STAGE0_DIR = TESTS_DIR.parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
if str(STAGE0_DIR) not in sys.path:
    sys.path.insert(0, str(STAGE0_DIR))

from _common import Report, venv_python  # noqa: E402

R = Report("阶段9 暂停 / 断点续跑 / 取消")

N_FILES = 120          # > 50（一个提交批次），这样暂停才有「停在半路」的效果
N_PHOTOS = 80          # F 段（关电脑模拟）用的真图数量
PHOTO_SIZE = 2400      # 大一点 → 缩略图阶段慢 → 杀进程杀得准


def _free_port() -> int:
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Server:
    def __init__(self, config_path: Path) -> None:
        self.config_path = config_path
        self.port = _free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.proc: subprocess.Popen | None = None

    def __enter__(self) -> "Server":
        env = dict(os.environ, MM_CONFIG=str(self.config_path))
        self.proc = subprocess.Popen(
            [venv_python(), "-m", "uvicorn", "api:app",
             "--host", "127.0.0.1", "--port", str(self.port)],
            cwd=str(STAGE0_DIR), env=env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        deadline = time.time() + 30
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"服务器启动失败：\n{self.proc.stdout.read()}")
            try:
                with urllib.request.urlopen(f"{self.base}/api/health", timeout=1):
                    return self
            except (urllib.error.URLError, OSError):
                time.sleep(0.3)
        raise RuntimeError("服务器 30 秒内没起来")

    def __exit__(self, *exc) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()

    def req(self, path: str, method: str = "GET", body=None):
        data = json.dumps(body).encode() if body is not None else None
        r = urllib.request.Request(
            f"{self.base}{path}", data=data, method=method,
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(r, timeout=60) as resp:
                raw = resp.read().decode()
                code = resp.status
        except urllib.error.HTTPError as e:
            raw = e.read().decode()
            code = e.code
        try:
            return code, json.loads(raw or "{}")
        except ValueError:
            return code, {"_raw": raw[:600]}


def _make_real_photos(root: Path, n: int, size: int = 1200) -> int:
    """造 n 张**真实**的 JPEG 图（用 PIL 生成）。

    为什么不能用假 JPEG：
    假文件 PIL 打不开，缩略图阶段会**瞬间失败**（每个文件几微秒），
    整个任务一秒不到就结束 —— 根本来不及「跑到一半时喊停」。

    颜色随序号变 → 每张内容不同 → sha256 不同 → 缩略图各不相同
    （内容寻址，相同内容只存一张）。

    返回造出来的文件数（PIL 不可用时返回 0）。
    """
    try:
        from PIL import Image
    except ImportError:
        return 0
    root.mkdir(parents=True, exist_ok=True)
    for i in range(n):
        img = Image.new("RGB", (size, size),
                        ((i * 37) % 256, (i * 91) % 256, (i * 53) % 256))
        img.save(root / f"照片_{i:04d}.jpg", quality=70)
    return n


def _assets_count(db: Path) -> int:
    import sqlite3
    if not db.exists():
        return -1
    con = sqlite3.connect(str(db))
    try:
        return con.execute("SELECT COUNT(*) FROM assets").fetchone()[0]
    except sqlite3.Error:
        return -1
    finally:
        con.close()


def _wait_status(srv: "Server", job_id: int, want: set[str],
                 timeout: float = 60.0) -> str:
    """等任务进入指定状态之一。返回实际状态。"""
    deadline = time.time() + timeout
    last = ""
    while time.time() < deadline:
        _, job = srv.req(f"/api/jobs/{job_id}")
        last = job.get("status", "")
        if last in want:
            return last
        time.sleep(0.2)
    return last


def _wait_until_progress(srv: "Server", job_id: int,
                         timeout: float = 60.0) -> bool:
    """等任务真的动起来（扫了至少一个文件）。返回有没有等到。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        _, job = srv.req(f"/api/jobs/{job_id}")
        if (job.get("scan_done") or 0) > 0 or (job.get("thumb_done") or 0) > 0:
            return True
        if job.get("status") in ("DONE", "FAILED"):
            return False
        time.sleep(0.2)
    return False


def _write_cfg(cfg_path: Path, root: Path, data_dir: Path) -> None:
    cfg_path.write_text(json.dumps({
        "root": str(root), "data_dir": str(data_dir)},
        ensure_ascii=False), encoding="utf-8")


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="mmspause_"))
    try:
        root = tmp / "电影特辑"
        made = _make_real_photos(root, N_FILES)
        if made == 0:
            R.skip("暂停/续跑/取消", "没有 PIL，造不出真图")
            return R.finish()

        data_dir = tmp / "库"
        data_dir.mkdir()
        cfg_path = tmp / "config.json"
        _write_cfg(cfg_path, root, data_dir)
        db = data_dir / "mini_media.db"

        with Server(cfg_path) as srv:
            # ── A. 暂停 ──
            R.section("A1. 排队中点暂停 → 立刻停，一个文件都没扫")
            st, res = srv.req("/api/scan", "POST", {})
            R.check("提交扫描 → 200", st, 200)
            job_id = res.get("job_id")
            R.check_true("拿到 job_id", bool(job_id), str(res))

            # 立刻点暂停 —— 任务多半还在排队。
            # ⚠️ 阶段19 补：排队中的任务点暂停是**立刻**生效的
            #    （后端直接 PENDING → PAUSED，不再等 worker 领走它）。
            #    以前是「写标记，worker 领走后干完第一批（50 个文件）再停」——
            #    用户看着像按钮坏了（实测前面那个任务跑了 21 分钟，
            #    排队里的任务点暂停后要等 21 分钟才生效）。
            #    新语义：**没跑过就一个文件都不扫**。
            st, res = srv.req(f"/api/jobs/{job_id}/pause", "POST")
            R.check("点暂停 → 200", st, 200)

            status = _wait_status(srv, job_id, {"PAUSED", "DONE", "FAILED"},
                                  timeout=30)
            R.check("任务变成 PAUSED", status, "PAUSED")
            # assets 计数：0 = 库建了但没扫进东西；
            # -1 = 扫描库压根没建（一次都没跑过）。
            n_queued = _assets_count(db)
            R.check_true("排队中暂停：一个文件都没扫", n_queued <= 0,
                         f"assets={n_queued}")

            # ── A2. 跑起来之后点暂停 → 停在半路 ──
            R.section("A2. 跑起来之后点暂停 → 停在半路，进度保留")
            st, res = srv.req("/api/scan", "POST", {"resume": True})
            R.check("继续 → 200", st, 200)
            R.check_true("是恢复的任务（不是新建）", res.get("resumed") is True,
                         str(res))
            R.check("job_id 还是同一个", res.get("job_id"), job_id)

            # 等它真的跑起来、扫了一些文件，再喊停。
            R.check_true("任务跑起来了（扫到了文件）",
                         _wait_until_progress(srv, job_id, timeout=60), "")
            st, res = srv.req(f"/api/jobs/{job_id}/pause", "POST")
            R.check("跑到一半点暂停 → 200", st, 200)
            status = _wait_status(srv, job_id, {"PAUSED", "DONE", "FAILED"},
                                  timeout=120)
            R.check("任务变成 PAUSED", status, "PAUSED")

            _, job = srv.req(f"/api/jobs/{job_id}")
            done_at_pause = job.get("scan_done") or 0
            print(f"     暂停在 scan_done={done_at_pause} "
                  f"thumb_done={job.get('thumb_done')}")
            R.check_true("暂停时有进度记录",
                         done_at_pause > 0 or (job.get("thumb_done") or 0) > 0,
                         str(job))

            n_paused = _assets_count(db)
            print(f"     暂停时 assets={n_paused}")
            R.check_true("已经入库了一部分", 0 < n_paused <= N_FILES,
                         f"assets={n_paused}")

            # ── B. 断点续跑 ──
            R.section("B. 断点续跑")
            st, res = srv.req("/api/scan", "POST", {"resume": True})
            R.check("继续 → 200", st, 200)
            R.check_true("是恢复的任务（不是新建）", res.get("resumed") is True,
                         str(res))
            R.check("job_id 还是同一个", res.get("job_id"), job_id)

            status = _wait_status(srv, job_id, {"DONE", "FAILED"}, timeout=300)
            R.check("跑完了", status, "DONE")

            _, job = srv.req(f"/api/jobs/{job_id}")
            added = job.get("added") or 0
            skipped = job.get("skipped") or 0
            hashed = job.get("hashed") or 0
            print(f"     续跑结果: added={added} skipped={skipped} "
                  f"hashed={hashed}")

            R.check("全部素材都在库里", _assets_count(db), N_FILES)

            # 关键断言：已经处理过的那部分**不该重算哈希**。
            # 续跑时每个文件要么「跳过」（大小和 mtime 没变），
            # 要么「重新处理」（新增或改动过）。
            # 所以 skipped + (重新处理的数) 应当正好等于总数，
            # 而 hashed（真正算了哈希的数）应当小于总数。
            R.check("跳过的 + 新处理的 = 总数",
                    skipped + added, N_FILES)
            R.check_true("续跑没有重做已处理的部分（hashed < 总数）",
                         hashed < N_FILES, f"hashed={hashed}")
            R.check("没误删任何记录", job.get("removed") or 0, 0)

            # ── C. 取消 ──
            R.section("C. 取消")
            st, res = srv.req("/api/scan", "POST", {})
            job2 = res.get("job_id")
            R.check("又提交一个 → 200", st, 200)
            # 立刻取消（同 A 段的理由）
            st, res = srv.req(f"/api/jobs/{job2}/cancel", "POST")
            R.check("点取消 → 200", st, 200)
            status = _wait_status(srv, job2, {"CANCELED", "DONE"}, timeout=120)
            R.check("任务变成 CANCELED", status, "CANCELED")

            n_after_cancel = _assets_count(db)
            R.check_true("取消后已入库的数据**保留**",
                         n_after_cancel >= N_FILES, f"assets={n_after_cancel}")

            # ── D. 边界防御 ──
            R.section("D. 边界防御")
            st, err = srv.req("/api/jobs/999999/cancel", "POST")
            R.check("取消不存在的任务 → 400", st, 400)
            st, err = srv.req("/api/jobs/999999/pause", "POST")
            R.check("暂停不存在的任务 → 400", st, 400)
            st, err = srv.req(f"/api/jobs/{job_id}/resume", "POST")
            R.check("恢复已完成的任务 → 400", st, 400)
            R.check_true("错误信息说得清楚",
                         "完成" in json.dumps(err, ensure_ascii=False)
                         or "DONE" in json.dumps(err, ensure_ascii=False),
                         str(err))

            # ── E. 暂停清单 ──
            R.section("E. 暂停任务清单")
            st, body = srv.req("/api/jobs/paused")
            R.check("查暂停任务 → 200", st, 200)
            R.check("现在没有暂停的任务了", body.get("count"), 0)

    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    # ── F. 关电脑模拟 ──
    # 单独起一个进程：模拟「扫描到一半，进程被杀了」。
    R.section("F. 关电脑模拟（进程被杀）")
    tmp2 = Path(tempfile.mkdtemp(prefix="mmspause2_"))
    try:
        root = tmp2 / "电影特辑"
        made = _make_real_photos(root, N_PHOTOS, size=PHOTO_SIZE)
        if made == 0:
            R.skip("关电脑模拟", "没有 PIL，造不出真图")
        else:
            data_dir = tmp2 / "库"
            data_dir.mkdir()
            cfg_path = tmp2 / "config.json"
            _write_cfg(cfg_path, root, data_dir)
            db = data_dir / "mini_media.db"

            port = _free_port()
            env = dict(os.environ, MM_CONFIG=str(cfg_path))
            proc = subprocess.Popen(
                [venv_python(), "-m", "uvicorn", "api:app",
                 "--host", "127.0.0.1", "--port", str(port)],
                cwd=str(STAGE0_DIR), env=env,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            base = f"http://127.0.0.1:{port}"
            deadline = time.time() + 30
            while time.time() < deadline:
                try:
                    with urllib.request.urlopen(f"{base}/api/health", timeout=1):
                        break
                except (urllib.error.URLError, OSError):
                    time.sleep(0.3)

            def req2(path, method="GET", body=None):
                data = json.dumps(body).encode() if body is not None else None
                r = urllib.request.Request(f"{base}{path}", data=data,
                                           method=method,
                                           headers={"Content-Type": "application/json"})
                try:
                    with urllib.request.urlopen(r, timeout=30) as resp:
                        return resp.status, json.loads(resp.read().decode() or "{}")
                except urllib.error.HTTPError as e:
                    return e.code, json.loads(e.read().decode() or "{}")

            _, res = req2("/api/scan", "POST", {})
            job_id = res.get("job_id")

            # 等它进到**缩略图阶段**并且已经做了一些 ——
            # 那是个慢活（每张真图要解码+缩放），才有机会在中间杀进程。
            entered = False
            j = {}
            deadline = time.time() + 90
            # 等它进到**缩略图阶段**并且已经做了一些 ——
            # 那是个慢活（每张真图要解码+缩放），才有机会在中间杀进程。
            #
            # ⚠️ 轮询间隔要密（0.05 秒）：缩略图阶段快的话，
            #    两次轮询之间任务就跑完了 → 杀进程杀晚了 →
            #    任务状态是 DONE 而不是 RUNNING → 重启后不会被认成 PAUSED →
            #    「继续」就找不到它了。下面那条断言会明确指出是这个问题。
            entered = False
            j = {}
            deadline = time.time() + 90
            while time.time() < deadline:
                _, j = req2(f"/api/jobs/{job_id}")
                if j.get("phase") == "thumb" and (j.get("thumb_done") or 0) > 0:
                    entered = True
                    break
                if j.get("status") in ("DONE", "FAILED"):
                    break
                time.sleep(0.05)
            R.check_true("任务进到了缩略图阶段（慢活，能卡住）", entered,
                         f"phase={j.get('phase')} status={j.get('status')}")

            # 💥 模拟关电脑：直接杀进程
            proc.kill()
            proc.wait(timeout=5)

            # 杀完看一眼数据库里的状态 ——
            # 必须还是 RUNNING 才对：只有「跑到一半被杀掉」，
            # 重启后才会被认成 PAUSED。
            # 如果这里是 DONE，说明任务在杀之前就自己跑完了
            # （缩略图阶段太快），这一段就测不到「关电脑」的意思了。
            import sqlite3 as _sq
            _c = _sq.connect(str(db))
            _c.row_factory = _sq.Row
            _rows = list(_c.execute("SELECT job_id,status FROM jobs"))
            _c.close()
            print(f"     杀进程后 assets={_assets_count(db)}  "
                  f"jobs={[(r['job_id'], r['status']) for r in _rows]}")
            R.check("杀进程时任务确实还在 RUNNING",
                    _rows[0]["status"] if _rows else "", "RUNNING")

            # 再起一个服务器 → 启动时应该把僵尸 RUNNING 认成 PAUSED
            with Server(cfg_path) as srv2:
                status = _wait_status(srv2, job_id, {"PAUSED", "DONE", "FAILED"},
                                      timeout=30)
                R.check("重启后任务变成 PAUSED（不是 FAILED）", status, "PAUSED")

                _, job = srv2.req(f"/api/jobs/{job_id}")
                R.check_true("进度还在（能看出上次停在哪）",
                             (job.get("thumb_done") or 0) > 0
                             or (job.get("scan_done") or 0) > 0, str(job))

                st, body = srv2.req("/api/jobs/paused")
                R.check("暂停任务清单里有它", body.get("count"), 1)

                # 继续跑 → 应该能跑完
                st, res = srv2.req("/api/scan", "POST", {"resume": True})
                R.check("继续 → 200", st, 200)
                R.check_true("是恢复的任务", res.get("resumed") is True, str(res))
                status = _wait_status(srv2, job_id, {"DONE", "FAILED"}, timeout=300)
                R.check("跑完了", status, "DONE")
                R.check("全部照片都在库里", _assets_count(db), N_PHOTOS)

    finally:
        shutil.rmtree(tmp2, ignore_errors=True)

    # ── G. scan() 提前停下：不能误删记录 ──
    # 这段直接调核心函数，不经过 HTTP —— 因为要**确定性地**
    # 在指定的提交点停下，验证最危险的那段逻辑。
    R.section("G. scan() 提前停下不会误删记录")
    tmp3 = Path(tempfile.mkdtemp(prefix="mmspause3_"))
    try:
        import mini_media_db as mmdb

        g_root = tmp3 / "素材"
        g_root.mkdir(parents=True, exist_ok=True)
        for i in range(N_FILES):
            (g_root / f"素材_{i:04d}.jpg").write_bytes(
                b"\xff\xd8\xff\xe0" + bytes([i % 256]) * 200)
        g_db = tmp3 / "g.db"

        con = mmdb.connect(str(g_db))
        # 第一遍：完整扫一遍 → N_FILES 个全在库里
        mmdb.scan(str(g_root), con, progress=lambda d, t: None)
        R.check("第一遍全部入库", _assets_count(g_db), N_FILES)

        # 第二遍：在第二个提交点（约 100 个文件）停
        calls = {"n": 0}

        def stop_now() -> bool:
            calls["n"] += 1
            return calls["n"] >= 2

        counts = mmdb.scan(str(g_root), con, progress=lambda d, t: None,
                           stop_check=stop_now)
        con.close()

        R.check("scan 说它停了", counts.get("stopped"), True)
        # ⚠️ 这是整段代码里最危险的地方：
        #    scan() 结尾有个「源文件被删了 → 删掉它的记录」的清理。
        #    但提前停下时 seen 只覆盖了处理过的那一部分，
        #    不跳过这个清理的话，本次没扫到的文件会被**误判成已删除**而抹掉。
        R.check("一个都没被误删", _assets_count(g_db), N_FILES)
        R.check("removed 计数是 0", counts.get("removed"), 0)
    finally:
        shutil.rmtree(tmp3, ignore_errors=True)

    return R.finish()


if __name__ == "__main__":
    sys.exit(main())
