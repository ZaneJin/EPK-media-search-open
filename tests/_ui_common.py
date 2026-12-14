#!/usr/bin/env python3
"""Playwright UI 测试的公共设施。

为什么要自己起服务器：
之前的 UI 测试假设「服务已经在 8848 端口跑着、config.json 指向测试素材」。
这有两个问题：
  1. 忘了起服务 → 测试报「连接被拒」，看不出真实原因
  2. 要改 config.json → 中途崩了就把用户的配置留在测试状态

这里改成：测试自己起一个 uvicorn 子进程，用**独立的配置文件**
（通过 MM_CONFIG 环境变量指定），跑完就杀。
用户的 config.json 一个字节都不动。

⚠️ Playwright 需要单独装：
    python3 -m venv /tmp/pwvenv && /tmp/pwvenv/bin/pip install playwright pillow
    /tmp/pwvenv/bin/playwright install chromium
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import PROJECT_DIR, STAGE0_DIR, venv_python  # noqa: E402

# UI 测试需要 playwright + pillow，通常装在独立的 venv 里。
# 优先用带 playwright 的解释器；没有就用当前解释器（然后会跳过 UI 测试）。
PW_PYTHON = os.environ.get("MM_PW_PYTHON", "")


def find_playwright_python() -> str:
    """找一个装了 playwright 的 python。

    顺序：
      1. MM_PW_PYTHON 环境变量（显式指定）
      2. 项目 venv（如果装了）
      3. ~/.cache/mini-media-pwvenv（**推荐位置** —— 见下面注释）
      4. 当前解释器

    ⚠️ 为什么推荐 ~/.cache 而不是 /tmp：
       macOS 会定期清理 /tmp（实测清掉过一整个 venv）。
       ~/.cache 不会被清，重建一次能用很久。
    """
    if PW_PYTHON:
        return PW_PYTHON
    candidates = [
        PROJECT_DIR / ".venv" / "bin" / "python",
        Path.home() / ".cache" / "mini-media-pwvenv" / "bin" / "python",
        Path("/tmp/pwvenv/bin/python"),
        Path("/tmp/mm54/pwvenv/bin/python"),
    ]
    for c in candidates:
        if c.is_file():
            probe = subprocess.run(
                [str(c), "-c", "import playwright, PIL"],
                capture_output=True, text=True)
            if probe.returncode == 0:
                return str(c)
    return sys.executable


def playwright_available(python: str) -> bool:
    """这个 python 能不能跑 Playwright。"""
    probe = subprocess.run([python, "-c", "import playwright, PIL"],
                           capture_output=True, text=True)
    return probe.returncode == 0


def confirm_asr_dialog(page, timeout: int = 8000) -> bool:
    """阶段25：点「开始转写」之后会先弹「空间 / 时间预估」框 —— 弹了就点「开始转写」。

    返回 True = 弹了框并确认了；False = 没弹框
    （没有要转写的 / 预估接口报错 —— 这两种情况前端不拦，直接提交）。

    老测试都是「点一下就开始转写」，阶段25 之后要点两下；用这个函数统一处理。
    """
    try:
        page.wait_for_selector("#project-modal:not(.hidden)", timeout=timeout)
    except Exception:
        return False
    page.click("#pm-actions button:has-text('开始转写')")
    page.wait_for_selector("#project-modal", state="hidden", timeout=5000)
    return True


def click_asr(page, timeout: int = 8000) -> bool:
    """点搜索行上的「开始转写」（`#btn-asr`），顺手确认预估框。"""
    page.click("#btn-asr")
    return confirm_asr_dialog(page, timeout)


def free_port() -> int:
    """找一个空闲端口。"""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class TestServer:
    """起一个临时 API 服务器。

    用法：
        with TestServer(root, db, cache) as srv:
            srv.base   # "http://127.0.0.1:PORT"
    """

    def __init__(self, root: Path, db: Path, cache_dir: Path,
                 port: int | None = None,
                 data_dir: Path | None = None,
                 env_overrides: dict[str, str | None] | None = None) -> None:
        self.root = root
        self.db = db
        self.cache_dir = cache_dir
        self.port = port or free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.tmp = Path(f"/tmp/mini-media-ui-{self.port}")
        self.config_path = self.tmp / "config.json"
        # 给了 data_dir 就写**新格式**（root + data_dir），
        # 否则写老格式（root + db + cache_dir）。
        # ⚠️ 别用老格式跑项目相关的测试 —— 老格式下 data_dir 是空的，
        #    扫描不会跳过数据目录，缩略图会被当成素材扫进去。
        self.data_dir = data_dir
        # ⚠️ 环境变量覆盖 —— 给 None 表示「删掉这个变量」。
        #    测试服务器继承父进程的环境，而父进程（开发者本机）
        #    可能 export 了 MINIMEDIA_SIGLIP_DIR 之类 ——
        #    那会让「设置面板显示什么」变得不确定，测试就不稳了。
        self.env_overrides = env_overrides or {}
        self.proc: subprocess.Popen | None = None

    def __enter__(self) -> "TestServer":
        self.tmp.mkdir(parents=True, exist_ok=True)
        if self.data_dir is not None:
            self.config_path.write_text(json.dumps({
                "root": str(self.root),
                "data_dir": str(self.data_dir),
            }, ensure_ascii=False, indent=2), encoding="utf-8")
        else:
            self.config_path.write_text(json.dumps({
                "root": str(self.root),
                "db": str(self.db),
                "cache_dir": str(self.cache_dir),
            }, ensure_ascii=False, indent=2), encoding="utf-8")

        env = dict(os.environ, MM_CONFIG=str(self.config_path))
        # 环境变量覆盖（值是 None = 删掉这个变量）
        for k, v in self.env_overrides.items():
            if v is None:
                env.pop(k, None)
            else:
                env[k] = v
        self.proc = subprocess.Popen(
            [venv_python(), "-m", "uvicorn", "api:app",
             "--host", "127.0.0.1", "--port", str(self.port)],
            cwd=str(STAGE0_DIR), env=env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self._wait_ready()
        return self

    def _wait_ready(self, timeout: float = 30.0) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.proc and self.proc.poll() is not None:
                out = self.proc.stdout.read() if self.proc.stdout else ""
                raise RuntimeError(f"服务器启动失败：\n{out}")
            try:
                with urllib.request.urlopen(f"{self.base}/api/health",
                                            timeout=1) as r:
                    if r.status == 200:
                        return
            except (urllib.error.URLError, OSError):
                time.sleep(0.3)
        raise RuntimeError(f"服务器 {timeout} 秒内没起来")

    def __exit__(self, *exc) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def req(self, path: str, method: str = "GET", body=None) -> tuple[int, dict]:
        """发一个 HTTP 请求，返回 (状态码, 解析后的 JSON)。

        404 也**正常返回**（不是抛异常）——
        测试经常要断言「这个接口该 404」。
        """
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


def http_status(url: str) -> tuple[int, str]:
    """请求一个 URL，返回 (状态码, content-type)。404 也算正常返回。"""
    try:
        with urllib.request.urlopen(url, timeout=10) as r:
            return r.status, r.headers.get("content-type", "")
    except urllib.error.HTTPError as e:
        return e.code, e.headers.get("content-type", "")


# ---------- 可选资源 ----------
#
# 字体走 Google Fonts CDN，但**加载不到也能用**（系统字体兜底）。
# 问题是 Google Fonts 在国内不稳，会间歇性失败；
# 失败时浏览器往 console 写一条 "Failed to load resource"。
# 那不是应用的 bug，是外部资源抖动 —— 断言必须排除掉，否则测试随机红。
#
# 怎么区分：看 ConsoleMessage.location.url —— 它带 URL，
# 而 m.text 只有一句没有 URL 的 "Failed to load resource"。
OPTIONAL_HOSTS = ("fonts.googleapis.com", "fonts.gstatic.com")


def is_optional_url(url: str | None) -> bool:
    """这个 URL 是不是「可选资源」（失败不影响页面功能）。"""
    return any(h in (url or "") for h in OPTIONAL_HOSTS)


def console_errors_filtered(page) -> list[str]:
    """挂上 console 监听，**排除可选资源**的失败。

    用法：
        errors = console_errors_filtered(page)
    """
    errors: list[str] = []

    def on_console(m) -> None:
        if m.type != "error":
            return
        url = m.location.get("url", "")
        if is_optional_url(url):
            return
        errors.append(f"{m.text}  ←  {url}")

    page.on("console", on_console)
    return errors


def failed_requests_filtered(page) -> list[str]:
    """挂上 requestfailed / HTTP>=400 监听，排除可选资源。"""
    failed: list[str] = []

    def on_failed(r) -> None:
        if not is_optional_url(r.url):
            # ⚠️ **导航掐断的请求不算失败**。
            #    测试里 page.reload() 会把正在轮询的请求中断掉，
            #    浏览器报 ERR_ABORTED —— 那是导航的**正常结果**，
            #    不是应用出错。实测会随机挂（3 次里挂 1 次）。
            if "ERR_ABORTED" in str(r.failure):
                return
            failed.append(f"{r.url} → {r.failure}")

    def on_response(r) -> None:
        if r.status >= 400 and not is_optional_url(r.url):
            failed.append(f"HTTP {r.status} {r.url}")

    page.on("requestfailed", on_failed)
    page.on("response", on_response)
    return failed
