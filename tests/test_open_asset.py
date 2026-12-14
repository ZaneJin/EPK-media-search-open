#!/usr/bin/env python3
"""「点卡片打开原文件」的后端测试。

跑法：
    python3 -I tests/test_open_asset.py

测什么：
  A. 正常打开：图片/视频 → 调 open，参数是解析后的绝对路径
  B. 不在库里的路径 → 404（防任意文件打开）
  C. 扩展名白名单：.command / .txt 等 → 400，绝不交给 open
  D. 文件不在磁盘上（盘拔了/被删）→ 404
  E. 目录穿越（..）→ 不通过（404/400 都算对，关键是不 open）
  F. 只打开原文件本身 —— open 只被调用一次，参数就是目标文件

⚠️ 为什么用假的 open：
   真的 open 会弹 QuickTime / 预览窗口。测试里把 PATH 前面放一个
   只把参数追加到日志文件的 `open` 脚本，既能验证「调没调、调的什么」，
   又不会真的开窗口。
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
import urllib.request
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
STAGE0_DIR = TESTS_DIR.parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
if str(STAGE0_DIR) not in sys.path:
    sys.path.insert(0, str(STAGE0_DIR))

from _common import Report, venv_python  # noqa: E402

R = Report("点卡片打开原文件")


def _free_port() -> int:
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _post(base: str, path: str, payload: dict) -> tuple[int, dict]:
    req = urllib.request.Request(
        f"{base}{path}", data=json.dumps(payload).encode(),
        method="POST", headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode())
        except Exception:
            return e.code, {}


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="mmopen_"))
    try:
        root = tmp / "root"
        data_dir = root / ".素材库"
        data_dir.mkdir(parents=True)

        # 造素材：正常的图片、假的视频、要拒绝的类型
        (root / "a.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"x" * 40)
        (root / "clip.mov").write_bytes(b"fakevideo")
        (root / "evil.command").write_text("#!/bin/sh\necho pwned\n")
        (root / "note.txt").write_text("hello")
        (root / "危险.HEIC").write_bytes(b"\xff\xd8\xff\xe0heic")

        # 建库 + 扫描（把这些文件都收进 assets 表）
        db = data_dir / "mini_media.db"
        con = sqlite3.connect(str(db))
        con.row_factory = sqlite3.Row
        import mini_media_db as m
        m.init_db(con)
        m.scan(str(root), con, skip_dirs=[str(data_dir)])
        con.close()

        # 假 open：把参数追加到日志
        bindir = tmp / "bin"
        bindir.mkdir()
        open_log = tmp / "open.log"
        fake_open = bindir / "open"
        fake_open.write_text(f"#!/bin/sh\necho \"$@\" >> {open_log}\n")
        fake_open.chmod(0o755)

        cfg_path = tmp / "config.json"
        cfg_path.write_text(json.dumps({
            "root": str(root), "data_dir": str(data_dir)}), encoding="utf-8")

        port = _free_port()
        base = f"http://127.0.0.1:{port}"
        env = dict(os.environ,
                   MM_CONFIG=str(cfg_path),
                   PATH=f"{bindir}:{os.environ.get('PATH', '')}")
        proc = subprocess.Popen(
            [venv_python(), "-m", "uvicorn", "api:app",
             "--host", "127.0.0.1", "--port", str(port)],
            cwd=str(STAGE0_DIR), env=env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

        def calls() -> list[str]:
            if not open_log.exists():
                return []
            return [ln for ln in open_log.read_text().splitlines() if ln.strip()]

        try:
            deadline = time.time() + 30
            ready = False
            while time.time() < deadline:
                if proc.poll() is not None:
                    raise RuntimeError("服务器启动失败：\n"
                                       + (proc.stdout.read() or ""))
                try:
                    with urllib.request.urlopen(f"{base}/api/health",
                                                timeout=1) as r:
                        if r.status == 200:
                            ready = True
                            break
                except (urllib.error.URLError, OSError):
                    time.sleep(0.3)
            if not ready:
                raise RuntimeError("服务器启动超时")

            # ── A. 正常打开图片 ──
            R.section("A. 正常打开图片")
            code, body = _post(base, "/api/open-asset", {"path": "a.jpg"})
            R.check("返回 200", code, 200)
            R.check_true("返回里带 opened", "opened" in body, str(body))
            time.sleep(0.2)
            c = calls()
            R.check_true("open 被调用了一次", len(c) == 1, str(c))
            if c:
                R.check("open 的参数就是原文件（绝对路径）",
                        c[0].strip(), str((root / "a.jpg").resolve()))

            # ── A2. 正常打开视频 ──
            R.section("A2. 正常打开视频")
            code, body = _post(base, "/api/open-asset", {"path": "clip.mov"})
            R.check("返回 200", code, 200)
            time.sleep(0.2)
            c = calls()
            R.check_true("又多了一次 open 调用", len(c) == 2, str(c))
            if len(c) >= 2:
                R.check("第二次 open 打开了 clip.mov",
                        c[1].strip(), str((root / "clip.mov").resolve()))

            # ── A3. 大小写混合的图片扩展名 ──
            R.section("A3. 大写扩展名也能开")
            code, body = _post(base, "/api/open-asset", {"path": "危险.HEIC"})
            R.check("返回 200", code, 200)

            # ── B. 不在库里的路径 ──
            R.section("B. 不在库里的路径 → 404")
            n_before = len(calls())
            code, body = _post(base, "/api/open-asset",
                               {"path": "no_such_file.jpg"})
            R.check("返回 404", code, 404)
            time.sleep(0.2)
            R.check_true("没有调用 open", len(calls()) == n_before, str(calls()))

            # ── C. 扩展名白名单 ──
            R.section("C. 危险类型不交给 open")
            for bad in ("evil.command", "note.txt"):
                n_before = len(calls())
                code, body = _post(base, "/api/open-asset", {"path": bad})
                R.check_true(f"{bad} 被拒（400）", code == 400, str((code, body)))
                time.sleep(0.1)
                R.check_true(f"{bad} 没有调用 open",
                             len(calls()) == n_before, str(calls()))

            # ── D. 文件不在磁盘上 ──
            R.section("D. 文件不在磁盘上 → 404")
            (root / "gone.mov").write_bytes(b"x")
            con = sqlite3.connect(str(db))
            con.execute("INSERT OR IGNORE INTO assets(path, sha256, size_bytes, mtime)"
                        " VALUES('gone.mov', 'h', 1, 0.0)")
            con.commit()
            con.close()
            (root / "gone.mov").unlink()          # 库里还有，磁盘上没了
            n_before = len(calls())
            code, body = _post(base, "/api/open-asset", {"path": "gone.mov"})
            R.check("返回 404", code, 404)
            time.sleep(0.2)
            R.check_true("没有调用 open", len(calls()) == n_before, str(calls()))

            # ── E. 目录穿越 ──
            R.section("E. 目录穿越不通过")
            n_before = len(calls())
            code, body = _post(base, "/api/open-asset",
                               {"path": "../../../etc/passwd"})
            R.check_true("被拒（400 或 404）", code in (400, 404),
                         str((code, body)))
            time.sleep(0.2)
            R.check_true("没有调用 open", len(calls()) == n_before, str(calls()))

            # ── F. 总账：只开了合法的那几个 ──
            R.section("F. open 只被合法的调用触发")
            all_calls = calls()
            R.check_true("一共 3 次（a.jpg / clip.mov / HEIC）",
                         len(all_calls) == 3, str(all_calls))
            R.check_true("没有任何危险类型进过 open",
                         not any("evil" in x or "note" in x or "passwd" in x
                                 for x in all_calls), str(all_calls))

            # ── G. 「在访达中显示」：选中文件本身（open -R）──
            R.section("G. reveal-asset：打开文件夹并选中文件（open -R）")
            n_before = len(calls())
            code, body = _post(base, "/api/reveal-asset", {"path": "clip.mov"})
            R.check("返回 200", code, 200)
            R.check_true("返回里说选中成功了", body.get("selected") is True,
                         str(body))
            time.sleep(0.2)
            c = calls()
            R.check_true("多了一次 open 调用", len(c) == n_before + 1, str(c))
            if len(c) > n_before:
                R.check("open 的参数是 -R + 原文件（绝对路径）",
                        c[-1].strip(),
                        f"-R {(root / 'clip.mov').resolve()}")
            # 校验跟 open-asset 同一套：不在库里 / 目录穿越都不碰 open
            n_before = len(calls())
            code, body = _post(base, "/api/reveal-asset",
                               {"path": "no_such_file.jpg"})
            R.check("不在库里的路径 → 404", code, 404)
            code, body = _post(base, "/api/reveal-asset",
                               {"path": "../../../etc/passwd"})
            R.check_true("目录穿越被拒（400 或 404）", code in (400, 404),
                         str((code, body)))
            time.sleep(0.2)
            R.check_true("这两次都没有调用 open", len(calls()) == n_before,
                         str(calls()))

        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()

    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    return R.finish()


if __name__ == "__main__":
    sys.exit(main())
