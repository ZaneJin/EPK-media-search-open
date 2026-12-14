#!/usr/bin/env python3
"""项目名不许被换数据目录冲掉。

跑法：
    python3 -I tests/test_project_name.py

测什么：
  A. 新建项目 → library.json 里的 name 是用户起的名字
  B. 换数据目录（恢复默认 / 选择… 走的就是这条）→ **项目名不变**
  C. 来回换好几趟 → 项目名一直不变
  D. 换数据目录时 created 时间戳不被重置
  E. 兜底名用**素材目录**的名字，不是数据目录的
     （项目模式下数据目录恒叫「.素材库」——
      拿它当项目名 = 「打开项目」里全叫「.素材库」）
  F. 扫盘找项目显示的是项目名，不是「.素材库」

背景（用户 2026-12-07 实测）：
  新建项目时起名「6.1」，点一次「恢复默认」再点「选择…」回来，
  再打开「扫盘找项目」，项目名显示成了「.素材库」。
  原因：换数据目录那条路调的是 write_library()，
  它是「重建整个文件」，name 传空就落成数据目录的文件夹名。

⚠️ 这个测试只碰临时目录，不碰用户真实的库。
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
import library  # noqa: E402
import volumes  # noqa: E402

R = Report("项目名不被换数据目录冲掉")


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
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()


def api(base: str, path: str, method: str = "GET", body: dict | None = None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        f"{base}{path}", data=data, method=method,
        headers={"Content-Type": "application/json"} if data else {})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read().decode("utf-8"))


def read_lib(data_dir: Path) -> dict:
    return json.loads((data_dir / "library.json").read_text(encoding="utf-8"))


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="mmpname_"))
    try:
        root = tmp / "6.1"
        root.mkdir()
        (root / "a.mov").write_bytes(b"x" * 32)
        data_dir = root / ".素材库"
        data_dir.mkdir()
        cfg = tmp / "cfg.json"
        cfg.write_text(json.dumps({"root": str(root), "data_dir": str(data_dir)}),
                       encoding="utf-8")

        with Server(cfg) as srv:
            R.section("A. 新建项目 → name 是用户起的名字")
            res = api(srv.base, "/api/project/new", "POST",
                      {"root": str(root), "data_dir": str(data_dir),
                       "name": "6.1"})
            R.check("接口返回的名字", res.get("name"), "6.1")
            lib = read_lib(data_dir)
            R.check("library.json 里的名字", lib.get("name"), "6.1")
            created = lib.get("created")
            R.check_true("created 有值", bool(created), str(created))

            R.section("B. 换数据目录 → 项目名不变")
            other = tmp / "别处"
            other.mkdir()
            api(srv.base, "/api/config", "POST", {"data_dir": str(other)})
            lib2 = read_lib(other)
            R.check("搬过去之后名字还是「6.1」", lib2.get("name"), "6.1")
            R.check("created 没被重置", lib2.get("created"), created)

            R.section("C. 来回搬好几趟 → 名字一直不变")
            for i in range(3):
                api(srv.base, "/api/config", "POST", {"data_dir": str(data_dir)})
                back = read_lib(data_dir)
                R.check(f"第 {i + 1} 趟搬回来还是「6.1」", back.get("name"), "6.1")
                api(srv.base, "/api/config", "POST", {"data_dir": str(other)})
                away = read_lib(other)
                R.check(f"第 {i + 1} 趟搬出去还是「6.1」", away.get("name"), "6.1")

            R.section("D. 打开项目返回的名字")
            res = api(srv.base, "/api/project/open", "POST",
                      {"data_dir": str(other)})
            R.check("打开项目返回的名字", res.get("name"), "6.1")

            R.section("E. 扫盘找项目显示的是项目名")
            old = os.environ.get("MM_SCAN_ROOTS")
            os.environ["MM_SCAN_ROOTS"] = str(tmp)
            try:
                found = volumes.scan_projects()
            finally:
                if old is None:
                    os.environ.pop("MM_SCAN_ROOTS", None)
                else:
                    os.environ["MM_SCAN_ROOTS"] = old
            names = [p.get("name") for v in found.get("volumes", [])
                     for p in v.get("projects", [])]
            print(f"     扫到: {names}")
            R.check_true("扫盘找到的项目叫「6.1」", "6.1" in names, str(names))
            R.check_true("没有项目叫「.素材库」",
                         ".素材库" not in names, str(names))

        R.section("F. 兜底名用素材目录的名字，不是数据目录的")
        # 数据目录在项目模式下恒叫「.素材库」——
        # 拿它当项目名 = 所有项目都显示成「.素材库」。
        R.check("兜底名是素材目录的名字",
                library.default_project_name(root / ".素材库", root), "6.1")
        R.check("没有 root 时用数据目录的上级目录名",
                library.default_project_name(root / ".素材库", ""), "6.1")
        # 兜底名也不能是「.素材库」
        R.check_true("兜底名不是「.素材库」",
                     library.default_project_name(root / ".素材库", root)
                     != ".素材库", "")

        R.section("G. 已经被写坏的项目能自愈")
        # 模拟用户 2026-12-07 的实际状态：name 被写成了「.素材库」
        broken = tmp / "坏项目"
        broken.mkdir()
        (broken / "a.mov").write_bytes(b"x" * 16)
        broken_data = broken / ".素材库"
        broken_data.mkdir()
        (broken_data / "library.json").write_text(json.dumps({
            "format_version": 1,
            "name": ".素材库",          # ← 当年那个兜底逻辑写出来的
            "root": "..",
            "created": "2026-12-07T18:49:01",
        }, ensure_ascii=False, indent=2), encoding="utf-8")

        # 显示层（只读）就该显示对，不该等用户去改设置
        info = library.project_info(broken_data)
        R.check("project_info 显示的是「坏项目」", info.get("name"), "坏项目")
        old = os.environ.get("MM_SCAN_ROOTS")
        os.environ["MM_SCAN_ROOTS"] = str(tmp)
        try:
            found = volumes.scan_projects()
        finally:
            if old is None:
                os.environ.pop("MM_SCAN_ROOTS", None)
            else:
                os.environ["MM_SCAN_ROOTS"] = old
        names = [p.get("name") for v in found.get("volumes", [])
                 for p in v.get("projects", [])]
        print(f"     扫到: {names}")
        R.check_true("扫盘找项目也显示「坏项目」", "坏项目" in names, str(names))
        R.check_true("还是没有项目叫「.素材库」",
                     ".素材库" not in names, str(names))

        # 写层（sync_library）也会自愈
        library.sync_library(broken_data, broken)
        healed = read_lib(broken_data)
        R.check("sync_library 把名字改回来了", healed.get("name"), "坏项目")
        R.check("created 没动", healed.get("created"), "2026-12-07T18:49:01")

        R.section("H. 用户真给项目起的名字不会被改掉")
        named = tmp / "用户起的名字"
        named.mkdir()
        named_data = named / ".素材库"
        named_data.mkdir()
        (named_data / "library.json").write_text(json.dumps({
            "format_version": 1, "name": "电影特辑 2026", "root": "..",
            "created": "2026-12-01T10:00:00",
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        library.sync_library(named_data, named)
        R.check("用户起的名字还在",
                read_lib(named_data).get("name"), "电影特辑 2026")

        R.section("I. 自愈只认「程序起的那个名字」")
        # 用户把自己的数据目录和项目**都**起名叫「我的项目」——
        # 那是用户自己的选择，不该被当成写坏的。
        same = tmp / "素材"
        same.mkdir()
        same_data = same / "我的项目"
        same_data.mkdir()
        (same_data / "library.json").write_text(json.dumps({
            "format_version": 1, "name": "我的项目", "root": "..",
            "created": "2026-12-01T10:00:00",
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        library.sync_library(same_data, same)
        R.check("同名不是程序起的名字 → 不动",
                read_lib(same_data).get("name"), "我的项目")

        R.check_true("「.素材库」是程序起的名字",
                     library.is_auto_data_dir_name(".素材库"), "")
        R.check_true("「我的项目」不是程序起的名字",
                     not library.is_auto_data_dir_name("我的项目"), "")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return R.finish()


if __name__ == "__main__":
    sys.exit(main())
