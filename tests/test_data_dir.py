#!/usr/bin/env python3
"""阶段7：数据目录的端到端测试（真起 uvicorn，打真 HTTP）。

跑法：
    python3 -I tests/test_data_dir.py

测什么：
  A. 老格式：能被识别，**不会自动迁移**（回归测试，见下）
  B. 新格式：换数据目录 = 真迁移，数据不丢
  C. 边界防御（阶段26）：选素材目录本身 → 用 .素材库；里面有素材 → 拒绝
  D. 迁移后扫描和搜索照常；素材目录不会被重置

⚠️ 两个回归测试（都是踩过的坑）：
  1. load_config() 的新格式分支一开始漏读了 root，
     保存配置后素材目录被重置成默认的 sample 目录 ——
     扫描照跑，只是扫的不是你以为的那个目录。症状极隐蔽。
  2. 老格式下 cfg["data_dir"] 曾经是**全局共享的默认目录**，
     于是「自动迁移」分支会把文件搬进用户真实的数据目录。
     现在老格式下 data_dir 是空串，迁移必须用户显式要求。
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
import urllib.parse
import urllib.request
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
STAGE0_DIR = TESTS_DIR.parent
PROJECT_DIR = TESTS_DIR.parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
if str(STAGE0_DIR) not in sys.path:
    sys.path.insert(0, str(STAGE0_DIR))

from _common import Report, venv_python  # noqa: E402

R = Report("阶段7 数据目录 E2E")


def _free_port() -> int:
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Server:
    """起一个真服务器（独立 config.json，不碰用户的配置）。"""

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
        """返回 (状态码, 解析后的 json 或原始文本)。"""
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


def make_corpus(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "海边的风景.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"0" * 100)


def seed_db(db: Path, n: int = 1) -> None:
    """造一个**结构完整**的库。

    ⚠️ 不能手写 CREATE TABLE —— 少一列（比如 sha256），
    init_db() 里的 CREATE INDEX 就会报 "no such column"，
    服务直接 500。必须用应用自己的 connect() 建，才能保证结构一致。
    """
    import mini_media_db as m
    con = m.connect(str(db))
    try:
        for i in range(n):
            con.execute(
                "INSERT OR IGNORE INTO assets(path, sha256, size_bytes, mtime) "
                "VALUES(?,?,?,?)",
                (f"老记录{i}.jpg", f"{i:064x}", 100, 1700000000.0),
            )
    finally:
        con.close()


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="mmdd_"))
    try:
        root = tmp / "素材"
        make_corpus(root)

        # ── A. 老格式 ──
        R.section("A. 老格式：识别 + 不自动迁移")
        old_data = tmp / "旧数据"
        old_data.mkdir()
        old_db = old_data / "mini_media.db"
        seed_db(old_db, 1)
        old_thumbs = old_data / "thumbs"
        old_thumbs.mkdir()
        (old_thumbs / "x.v1.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"x" * 50)

        legacy_cfg = tmp / "legacy.json"
        legacy_cfg.write_text(json.dumps({
            "root": str(root), "db": str(old_db),
            "cache_dir": str(old_thumbs)}, ensure_ascii=False), encoding="utf-8")

        with Server(legacy_cfg) as srv:
            st, info = srv.req("/api/data-dir")
            R.check("HTTP 200", st, 200)
            R.check_true("识别出老格式", info.get("legacy") is True, str(info))
            R.check_true("老格式下 data_dir 是空的（不是共享的默认目录）",
                         info.get("data_dir") == "", str(info.get("data_dir")))
            R.check("报告老数据库的位置", info.get("db_path"), str(old_db))
            R.check("报告老缩略图的位置", info.get("thumbs_path"), str(old_thumbs))
            R.check("统计到老缩略图数量", info.get("thumb_files"), 1)

            # 换素材目录 —— **不应该**触发迁移（回归测试 2）
            st, cfg = srv.req("/api/config", "POST", {"root": str(root)})
            R.check("HTTP 200", st, 200)
            R.check_true("老库还在原地（没被搬走）", old_db.exists(),
                         "老库被自动搬走了！")
            R.check_true("老缩略图还在原地（没被搬走）",
                         (old_thumbs / "x.v1.jpg").exists(),
                         "老缩略图被自动搬走了！")
            R.check_true("配置还是老格式",
                         json.loads(legacy_cfg.read_text(encoding="utf-8"))
                         .get("data_dir") is None,
                         legacy_cfg.read_text(encoding="utf-8"))

        # ── B. 新格式：迁移 ──
        R.section("B. 新格式：换数据目录 = 真迁移")
        data_dir = tmp / "数据目录"
        data_dir.mkdir()
        seed_db(data_dir / "mini_media.db", 3)
        (data_dir / "thumbs").mkdir()
        (data_dir / "thumbs" / "a.v1.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"a" * 50)

        cfg_path = tmp / "config.json"
        cfg_path.write_text(json.dumps({
            "root": str(root), "data_dir": str(data_dir)}, ensure_ascii=False),
            encoding="utf-8")

        with Server(cfg_path) as srv:
            st, info = srv.req("/api/data-dir")
            R.check_true("识别出新格式", info.get("legacy") is False, str(info))
            R.check("报告数据目录", info.get("data_dir"), str(data_dir.resolve()))
            R.check("统计到缩略图", info.get("thumb_files"), 1)

            new_dir = tmp / "新数据目录"
            st, cfg = srv.req("/api/config", "POST", {"data_dir": str(new_dir)})
            R.check("HTTP 200", st, 200)
            R.check("配置切到新目录",
                    cfg.get("data_dir"), str(new_dir.resolve()))
            R.check_true("数据库搬过去了",
                         (new_dir / "mini_media.db").exists(),
                         str(list(new_dir.iterdir()) if new_dir.exists() else "无"))
            R.check_true("library.json 写好了",
                         (new_dir / "library.json").exists())
            R.check_true("不再是老格式", cfg.get("legacy") is False,
                         str(cfg.get("legacy")))
            con = __import__("sqlite3").connect(str(new_dir / "mini_media.db"))
            n = con.execute("SELECT COUNT(*) FROM assets").fetchone()[0]
            con.close()
            R.check("数据没丢", n, 3)

            R.section("C. 边界防御（阶段26 的三条规则）")
            # C1. 选中的就是素材目录本身 → 自动用 <素材目录>/.素材库
            st, cfg3 = srv.req("/api/config", "POST", {"data_dir": str(root)})
            R.check("数据目录 == 素材目录 → 200（不再拒绝）", st, 200)
            R.check("落点是素材目录里的 .素材库",
                    cfg3.get("data_dir"), str((root / ".素材库").resolve()))
            R.check_true("响应里说明了放到了哪儿",
                         ".素材库" in (cfg3.get("data_dir_note") or ""),
                         str(cfg3.get("data_dir_note")))

            # C2. 素材目录里面的**空**文件夹 → 允许
            inside = root / "内部"
            inside.mkdir(exist_ok=True)
            st, cfg4 = srv.req("/api/config", "POST", {"data_dir": str(inside)})
            R.check("空文件夹在素材目录里面 → 200", st, 200)
            R.check("落点就是它", cfg4.get("data_dir"), str(inside.resolve()))

            # C3. 素材目录里面的**有素材**的文件夹 → 拒绝
            busy = root / "有素材"
            busy.mkdir(exist_ok=True)
            (busy / "素材.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"0" * 60)
            st, err = srv.req("/api/config", "POST", {"data_dir": str(busy)})
            R.check("有素材的文件夹 → 400", st, 400)
            R.check_true("错误信息说清了为什么",
                         "素材" in json.dumps(err, ensure_ascii=False), str(err))

            R.section("D. 迁移后照常工作")
            st, scan = srv.req("/api/scan", "POST", {"wait": True})
            R.check("HTTP 200", st, 200)
            # ⚠️ 数据目录现在在素材目录里面（规则一 / 规则二）——
            #    扫描必须**跳过它**，否则缩略图和数据库会被当成素材。
            # ⚠️ 素材目录里现在有**两个**素材：
            #    海边的风景.jpg + C3 里创建的「有素材/素材.jpg」。
            #    数据目录（素材/内部）里的文件**不算**。
            R.check("扫到了 2 个文件（数据目录被跳过了）", scan.get("added"), 2)
            st, hits = srv.req("/api/search?q=" + urllib.parse.quote("library"))
            R.check("数据目录里的文件没有被当成素材",
                    hits.get("count", 0), 0)
            st, hits = srv.req("/api/search?q=" + urllib.parse.quote("风景"))
            R.check_true("中文搜得到", hits.get("count", 0) >= 1,
                         str(hits)[:120])

            R.section("E. 素材目录不能被重置（回归测试 1）")
            st, cfg2 = srv.req("/api/config", "POST",
                               {"data_dir": str(new_dir)})
            R.check("HTTP 200", st, 200)
            R.check("素材目录还是原来那个",
                    cfg2.get("root"), str(root.resolve()))
            R.check("配置文件里的素材目录也是对的",
                    json.loads(cfg_path.read_text(encoding="utf-8")).get("root"),
                    str(root.resolve()))

    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    return R.finish()


if __name__ == "__main__":
    sys.exit(main())
