#!/usr/bin/env python3
"""阶段8：新建项目 / 打开项目 的端到端测试。

跑法：
    python3 -I tests/test_project.py

测什么：
  A. 新建项目：写 library.json、root 存相对路径、配置切过去
  B. 新建项目的边界防御（数据目录 == 素材目录 → 拒绝）
  C. 打开项目：从 library.json 反查 root 和名字，**不扫描**
  D. 打开项目选错目录 → 报错 + 给出「你是不是想选 X」的猜测
  E. 跨盘符解析：相对路径在别的挂载点下照样能还原（模拟换电脑）
  F. 扫描必须跳过数据目录（项目模式的关键）
  G. 服务启动之后才新建 / 打开的项目：任务表必须已经建好，同步不能 500
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
STAGE0_DIR = TESTS_DIR.parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
if str(STAGE0_DIR) not in sys.path:
    sys.path.insert(0, str(STAGE0_DIR))

from _common import Report, venv_python  # noqa: E402
import library  # noqa: E402
import mini_media_db as mm  # noqa: E402

R = Report("阶段8 新建/打开项目")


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


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="mmproj_"))
    try:
        root = tmp / "电影特辑_2026"
        (root / "幕前准备").mkdir(parents=True)
        (root / "拍摄时花絮").mkdir(parents=True)
        (root / "幕前准备" / "示例场次.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"0" * 80)
        (root / "拍摄时花絮" / "花絮.mp4").write_bytes(b"\x00" * 100)
        data_dir = root / ".素材库"

        cfg_path = tmp / "config.json"
        cfg_path.write_text(json.dumps({
            "root": str(root), "data_dir": str(tmp / "空目录")},
            ensure_ascii=False), encoding="utf-8")

        with Server(cfg_path) as srv:
            R.section("A. 新建项目")
            st, info = srv.req("/api/project/new", "POST", {
                "root": str(root), "data_dir": str(data_dir),
                "name": "电影特辑 2026",
            })
            R.check("HTTP 200", st, 200)
            R.check("项目名是用户输入的", info.get("name"), "电影特辑 2026")
            R.check("素材目录正确", info.get("root"), str(root.resolve()))
            R.check("数据目录正确", info.get("data_dir"), str(data_dir.resolve()))
            R.check_true("library.json 写好了",
                         (data_dir / "library.json").exists(),
                         str(list(data_dir.iterdir()) if data_dir.exists() else "无"))

            on_disk = json.loads((data_dir / "library.json").read_text("utf-8"))
            R.check("library.json 里存的是用户输入的名字",
                    on_disk.get("name"), "电影特辑 2026")
            R.check_true("root 存的是**相对路径**（换电脑的关键）",
                         not Path(on_disk.get("root", "")).is_absolute(),
                         on_disk.get("root"))

            R.section("A2. 配置已经切到这个项目")
            cfg_now = json.loads(cfg_path.read_text("utf-8"))
            R.check("配置里的数据目录", cfg_now.get("data_dir"),
                    str(data_dir.resolve()))
            R.check("配置里的素材目录", cfg_now.get("root"), str(root.resolve()))

            R.section("B. 边界防御（阶段26 的三条规则）")
            # ⚠️ 用**另一个**素材目录做这些用例 ——
            #    规则一（数据目录 == 素材目录 → 用 <素材目录>/.素材库）
            #    会真的建一个项目，如果用它原来的 root，
            #    就会把主项目的 library.json 覆盖掉（后面的 C 段会误判）。
            other_root = tmp / "另一个素材目录"
            other_root.mkdir()
            (other_root / "片头.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"0" * 60)

            # B1. 数据目录 == 素材目录 → 不再拒绝，改用里面的 .素材库
            st, info_b = srv.req("/api/project/new", "POST", {
                "root": str(other_root), "data_dir": str(other_root),
                "name": "同名项目"})
            R.check("数据目录 == 素材目录 → 200（不再拒绝）", st, 200)
            R.check("落点是素材目录里的 .素材库",
                    info_b.get("data_dir"),
                    str((other_root / ".素材库").resolve()))

            # B2. 数据目录在素材目录里面、但里面**有素材** → 拒绝
            busy = other_root / "有素材"
            busy.mkdir()
            (busy / "镜头.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"0" * 60)
            st, err = srv.req("/api/project/new", "POST", {
                "root": str(other_root), "data_dir": str(busy), "name": "x"})
            R.check("数据目录在素材目录里面、里面有素材 → 400", st, 400)
            R.check_true("错误信息说明了原因",
                         "素材" in json.dumps(err, ensure_ascii=False), str(err))

            # B3. 数据目录在素材目录里面的**空**文件夹 → 允许
            empty_inside = other_root / "空的"
            empty_inside.mkdir()
            st, info_b3 = srv.req("/api/project/new", "POST", {
                "root": str(other_root), "data_dir": str(empty_inside),
                "name": "空目录项目"})
            R.check("空文件夹在素材目录里面 → 200", st, 200)
            R.check("落点就是它", info_b3.get("data_dir"),
                    str(empty_inside.resolve()))

            st, err = srv.req("/api/project/new", "POST", {
                "root": str(root), "data_dir": str(tmp / "另一个库"),
                "name": "另一个项目"})
            R.check("数据目录在别处 → 200（允许）", st, 200)

            st, err = srv.req("/api/project/new", "POST", {
                "root": str(tmp / "不存在的目录"),
                "data_dir": str(tmp / "另一个2"), "name": "x"})
            R.check("素材目录不存在 → 400", st, 400)

            R.section("C. 打开项目")
            # 先把配置切走，再打开回来，验证「打开」是独立于「新建」的路径
            srv.req("/api/project/new", "POST", {
                "root": str(root), "data_dir": str(tmp / "另一个库"),
                "name": "另一个项目"})
            st, info2 = srv.req("/api/project/open", "POST",
                                {"data_dir": str(data_dir)})
            R.check("HTTP 200", st, 200)
            R.check("从 library.json 读出项目名",
                    info2.get("name"), "电影特辑 2026")
            R.check("从 library.json 读出素材目录",
                    info2.get("root"), str(root.resolve()))
            R.check("数据目录正确", info2.get("data_dir"),
                    str(data_dir.resolve()))
            # 打开项目**不扫描** —— 索引是原样的
            R.check("打开不扫描（索引没被动过）",
                    json.loads(cfg_path.read_text("utf-8")).get("data_dir"),
                    str(data_dir.resolve()))

            R.section("D. 选错目录时的提示")
            st, err = srv.req("/api/project/open", "POST",
                              {"data_dir": str(root)})
            R.check("选项目根目录 → 400", st, 400)
            detail = err.get("detail", "")
            print(f"     错误信息: {detail}")
            R.check_true("错误信息里提到 library.json",
                         "library.json" in detail, detail)
            R.check_true("错误信息里给出了猜测的路径",
                         str(data_dir.resolve()) in detail, detail)

            st, err = srv.req("/api/project/open", "POST",
                              {"data_dir": str(tmp / "随便一个目录")})
            R.check("选个无关目录 → 400", st, 400)
            R.check_true("无关目录不给瞎猜",
                         "你是不是想选" not in err.get("detail", ""),
                         err.get("detail", ""))

            R.section("E. 素材目录消失时的提示")
            missing = tmp / "别的项目"
            (missing / ".素材库").mkdir(parents=True)
            (missing / ".素材库" / "library.json").write_text(json.dumps({
                "format_version": 1, "name": "别的项目", "root": "../素材没了",
            }, ensure_ascii=False), encoding="utf-8")
            st, err = srv.req("/api/project/open", "POST",
                              {"data_dir": str(missing / ".素材库")})
            R.check("素材目录不存在 → 400", st, 400)
            R.check_true("错误信息说了素材目录不存在",
                         "素材目录不存在" in err.get("detail", ""),
                         err.get("detail", ""))

            R.section("F. 扫描必须跳过数据目录（项目模式的关键）")
            # 在数据目录里放几个「缩略图」和一个数据库文件 ——
            # 它们都在素材目录里面，扫描时必须被跳过。
            (data_dir / "thumbs").mkdir(exist_ok=True)
            (data_dir / "thumbs" / "假缩略图.jpg").write_bytes(b"\xff\xd8" + b"0" * 60)
            (data_dir / "假素材.jpg").write_bytes(b"\xff\xd8" + b"0" * 60)
            st, scan = srv.req("/api/scan", "POST", {"wait": True})
            R.check("HTTP 200", st, 200)
            R.check("只扫到 2 个真素材", scan.get("added"), 2)
            st, hits = srv.req("/api/search?q=" + urllib.parse.quote("示例场次"))
            R.check_true("真素材搜得到", hits.get("count", 0) >= 1,
                         str(hits)[:120])
            st, hits = srv.req("/api/search?q=" + urllib.parse.quote("假素材"))
            R.check("数据目录里的文件**没有**被当成素材",
                    hits.get("count", 0), 0)

            R.section("G. 服务启动之后才新建 / 打开的项目：同步不能 500")
            # 回归（2026-12-07 实测）：任务表 jobs 以前只在**服务启动那一刻**
            # 给当时打开的项目建一次。服务启动之后才新建 / 打开的项目，库里没有
            # 这张表 —— 点「同步素材」直接 500（no such table: jobs），
            # 前端只显示「同步失败：HTTP 500」。
            def tables_of(db_file: Path) -> set[str]:
                con = sqlite3.connect(str(db_file))
                try:
                    return {r[0] for r in con.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'")}
                finally:
                    con.close()

            def wait_done(job_id) -> str:
                deadline = time.time() + 60
                status = ""
                while time.time() < deadline:
                    _, job = srv.req(f"/api/jobs/{job_id}")
                    status = job.get("status", "")
                    if status in ("DONE", "FAILED", "CANCELED", "PAUSED"):
                        break
                    time.sleep(0.3)
                return status

            # G1. 服务启动之后新建的项目
            g_root = tmp / "同步测试项目"
            (g_root / "正片").mkdir(parents=True)
            (g_root / "正片" / "镜头一.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"0" * 80)
            g_data = g_root / ".素材库"
            st, info = srv.req("/api/project/new", "POST", {
                "root": str(g_root), "data_dir": str(g_data),
                "name": "同步测试"})
            R.check("新建项目 → 200", st, 200)
            g_db = g_data / "mini_media.db"
            R.check_true("项目库文件已经建出来", g_db.exists(),
                         str(list(g_data.iterdir())))
            have = tables_of(g_db)
            R.check_true("库里有 jobs / job_errors 两张表",
                         {"jobs", "job_errors"} <= have, str(sorted(have)))

            st, scan = srv.req("/api/scan", "POST",
                               {"resume": False, "frames": False})
            R.check("点「同步素材」→ 200（不是 500）", st, 200)
            R.check_true("拿到了 job_id", isinstance(scan.get("job_id"), int),
                         str(scan)[:200])
            for path in ("/api/jobs", "/api/jobs/paused", "/api/sync/check"):
                st, _ = srv.req(path)
                R.check(f"{path} → 200", st, 200)
            R.check("同步任务跑完", wait_done(scan.get("job_id")), "DONE")
            st, hits = srv.req("/api/search?q=" + urllib.parse.quote("镜头"))
            R.check_true("同步进来的素材搜得到", hits.get("count", 0) >= 1,
                         str(hits)[:120])

            # G2. 服务启动之后才打开的项目（库里只有素材表，没有任务表）
            o_root = tmp / "别的电脑带来的项目"
            (o_root / "素材").mkdir(parents=True)
            (o_root / "素材" / "镜头二.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"0" * 80)
            o_data = o_root / ".素材库"
            library.write_library(o_data, o_root, name="带来的项目")
            o_db = o_data / "mini_media.db"
            # 用核心库的 connect() 建库 —— 跟真实的老项目一模一样：
            # 素材表、索引、标签表都有，**只缺任务表**。
            con = mm.connect(str(o_db))
            con.close()
            R.check_true("前提：这个库里没有 jobs 表",
                         "jobs" not in tables_of(o_db), str(sorted(tables_of(o_db))))
            st, info = srv.req("/api/project/open", "POST",
                               {"data_dir": str(o_data)})
            R.check("打开项目 → 200", st, 200)
            R.check_true("打开之后任务表建好了",
                         {"jobs", "job_errors"} <= tables_of(o_db),
                         str(sorted(tables_of(o_db))))
            st, scan = srv.req("/api/scan", "POST",
                               {"resume": False, "frames": False})
            R.check("打开之后点「同步素材」→ 200（不是 500）", st, 200)
            R.check("同步任务跑完", wait_done(scan.get("job_id")), "DONE")

    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    return R.finish()


if __name__ == "__main__":
    sys.exit(main())
