#!/usr/bin/env python3
"""阶段56：桌面外壳（pywebview）+ 应用 logo。

跑法：
    python3 -I tests/test_phase56.py

测什么：
  A. 端口探测：自动找空闲端口（bind / connect 的语义别搞反）
  B. 命令行：--help / --port / --no-window
  C. --no-window 端到端：服务能起、页面能取、**退出后端口就释放**
  D. 窗口生命周期（用**假** webview，不开真窗口）：
     关窗口 → 服务跟着停 → 端口释放
  E. logo：唯一来源 + favicon + 顶栏
  F. 源码级纪律（不写死端口 / 不开 reload / 依赖清单 / -m pip）

⚠️ **本测试绝不去碰 8848** —— 那是用户自己可能在用的服务。
   所有端口都用 19xxx 段，测完清掉。

⚠️ 配置文件走 MM_CONFIG 指到临时目录 ——
   不然 import api 就可能去搬**用户真实的** stage0/config.json。
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import types
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
STAGE0_DIR = TESTS_DIR.parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
if str(STAGE0_DIR) not in sys.path:
    sys.path.insert(0, str(STAGE0_DIR))

from _common import Report, venv_python  # noqa: E402

R = Report("阶段56 桌面外壳 + logo")

WORK = Path(tempfile.mkdtemp(prefix="mm-p56-"))

# ⚠️ 测试配置：root / data_dir 都指到临时目录 ——
#    db 和 cache_dir 是从 data_dir 派生的，所以整个库都在临时目录里，
#    **不会碰到用户真实的库**。
CFG = WORK / "config.json"
CFG.write_text(json.dumps({
    "root": str(WORK / "root"),
    "data_dir": str(WORK / "data"),
}, ensure_ascii=False), encoding="utf-8")
os.environ["MM_CONFIG"] = str(CFG)

import desktop  # noqa: E402  ← 顶层没有副作用，import 很轻


def _http(url: str, timeout: float = 5.0) -> tuple[int, str, bytes]:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return r.status, r.headers.get("Content-Type", ""), r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers.get("Content-Type", ""), e.read()
    except OSError as e:
        return 0, str(e), b""


def _png_size(path: Path) -> tuple[int, int]:
    """只读 PNG 的 IHDR 拿尺寸 —— 不解码像素（纯标准库）。"""
    data = path.read_bytes()[:24]
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("不是 PNG")
    return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")


# ══════════════════════════════════════════════════════════════
# A. 端口探测
# ══════════════════════════════════════════════════════════════
R.section("A. 端口探测：自动找空闲端口")

free = desktop.find_free_port(start=19100)
R.check_true("19xxx 段能找到空闲端口", 19100 <= free < 19200, f"拿到 {free}")
R.check_true("找到的端口确实能 bind", desktop._can_bind(free))

# 占一个端口，然后看探测会不会绕开它
busy_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
busy_srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
busy_srv.bind(("127.0.0.1", 0))
busy_srv.listen(1)
busy = busy_srv.getsockname()[1]

# ⚠️ 得有个 accept 循环 —— 光 listen 不 accept 的话，
#    对面连上来会被 reset（连不上不等于「没人占」）。
_stop = threading.Event()


def _accept_loop():
    busy_srv.settimeout(0.5)
    while not _stop.is_set():
        try:
            conn, _ = busy_srv.accept()
            conn.close()
        except (socket.timeout, OSError):
            pass


_acceptor = threading.Thread(target=_accept_loop, daemon=True)
_acceptor.start()

try:
    R.check_true("被占用的端口 bind 不行", not desktop._can_bind(busy))
    # ⚠️ 语义不能反：**bind 成功 = 我能用；connect 成功 = 有人在用**。
    #    用反了就会「占着的端口说能用，空着的端口说不能用」。
    with socket.create_connection(("127.0.0.1", busy), timeout=2):
        R.check_true("有人在监听 → connect 成功（所以不能拿 connect 判占用）", True)
    excepted = False
    try:
        desktop.find_free_port(start=busy, limit=1)
    except RuntimeError:
        excepted = True
    R.check_true("limit 用完 → 抛 RuntimeError（不无限找下去）", excepted)
    got = desktop.find_free_port(start=busy)
    R.check_true("探测会绕开被占用的端口", got != busy, f"拿到 {got}，被占的是 {busy}")
    R.check_true("绕开后拿到的端口能 bind", desktop._can_bind(got))
finally:
    _stop.set()
    busy_srv.close()

# ⚠️ 默认起点是 8848（老端口），但**不写死** ——
#    它只是「往上找」的第一个候选。
R.check("默认起点是老端口 8848", desktop.DEFAULT_PORT, 8848)
R.check_true("扫描上限有限（别无限找）", 0 < desktop.PORT_SCAN_LIMIT <= 1000,
              f"{desktop.PORT_SCAN_LIMIT}")

# ══════════════════════════════════════════════════════════════
# B. 命令行
# ══════════════════════════════════════════════════════════════
R.section("B. 命令行")

py = venv_python()
h = subprocess.run([py, "-I", str(STAGE0_DIR / "desktop.py"), "--help"],
                   capture_output=True, text=True, timeout=120)
R.check_true("--help 能跑（退出码 0）", h.returncode == 0, h.stderr[-400:])
R.check_true("--help 里有 --port", "--port" in h.stdout)
R.check_true("--help 里有 --no-window", "--no-window" in h.stdout)
R.check_true("--help 说的是「自动探测」", "自动" in h.stdout or "auto" in h.stdout,
              h.stdout[:200])

# ⚠️ --help **不能** import api —— 那一层又慢又会碰配置文件。
R.check_true("--help 不 import api（快且不碰配置）",
              "api" not in h.stderr.lower(), h.stderr[:300])

# ⚠️ **指定了一个被占着的端口** → 必须**拒绝起**，不能将就。
#    不检查就起 → uvicorn 起不来，而「端口上有人」会让等待逻辑
#    以为服务好了 → **窗口指向别人的服务**（很隐蔽：能显示，只是显示错了）。
busy2 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
busy2.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
busy2.bind(("127.0.0.1", 0))
busy2.listen(1)
busy2_port = busy2.getsockname()[1]
try:
    r2 = subprocess.run(
        [py, "-I", str(STAGE0_DIR / "desktop.py"), "--no-window",
         "--port", str(busy2_port)],
        capture_output=True, text=True, timeout=120,
        env=dict(os.environ, MM_CONFIG=str(CFG)),
    )
    R.check_true("指定被占端口 → 退出码 1", r2.returncode == 1,
                 f"returncode={r2.returncode} out={r2.stdout[-200:]}")
    R.check_true("指定被占端口 → 说清楚为什么",
                 "已经被占用" in r2.stdout, r2.stdout[-200:])
finally:
    busy2.close()

# ⚠️ **「服务起来了」不能只看 socket** ——
#    端口上已经有别人在监听时，connect 立刻成功，
#    但那是**别人的**服务。必须等 uvicorn 自己说 started。
class _NotStarted:
    started = False


class _Started:
    started = True


srv2 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
srv2.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
srv2.bind(("127.0.0.1", 0))
srv2.listen(1)
srv2_port = srv2.getsockname()[1]
try:
    R.check_true("端口有人监听但服务没 started → 不算起来（别指向别人的服务）",
                 not desktop._wait_for_server(_NotStarted(), srv2_port, timeout=0.5))
    R.check_true("服务 started + 端口能连 → 算起来",
                 desktop._wait_for_server(_Started(), srv2_port, timeout=2.0))
finally:
    srv2.close()
R.check_true("服务没 started + 端口没人 → 也不算起来",
             not desktop._wait_for_server(_NotStarted(),
                                         desktop.find_free_port(start=19400),
                                         timeout=0.5))

# ══════════════════════════════════════════════════════════════
# C. --no-window 端到端
# ══════════════════════════════════════════════════════════════
R.section("C. --no-window：服务起得来、退得干净")

port = desktop.find_free_port(start=19200)
env = dict(os.environ, MM_CONFIG=str(CFG))
proc = subprocess.Popen(
    [py, "-I", str(STAGE0_DIR / "desktop.py"), "--no-window", "--port", str(port)],
    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env,
)
try:
    # 等服务起来（最多 40 秒）
    ok = False
    for _ in range(400):
        if proc.poll() is not None:
            break
        st, _, _ = _http(f"http://127.0.0.1:{port}/api/health", timeout=1)
        if st == 200:
            ok = True
            break
        time.sleep(0.1)
    R.check_true("服务起来了（/api/health 有应答）", ok)

    if ok:
        st, _, body = _http(f"http://127.0.0.1:{port}/")
        R.check("首页 200", st, 200)
        R.check_true("首页是 EPK数据库", "EPK数据库" in body.decode("utf-8", "replace"))
        st, _, body = _http(f"http://127.0.0.1:{port}/api/health")
        R.check_true("health 说 ok", b'"ok"' in body, body[:120])

        # ⚠️ logo 是不是真的能取到（favicon / 顶栏都指着它）
        st, ctype, body = _http(f"http://127.0.0.1:{port}/logo.svg")
        R.check("logo.svg 取得到", st, 200)
        R.check_true("logo.svg 是 SVG", "svg" in ctype.lower(), ctype)
        st, ctype, body = _http(f"http://127.0.0.1:{port}/logo.png")
        R.check("logo.png 取得到", st, 200)
        R.check_true("logo.png 是 PNG", "png" in ctype.lower(), ctype)
finally:
    # ⚠️ 只杀**我起的这个**子进程 —— 用户的 8848 服务不碰。
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)

time.sleep(1.0)
R.check_true("退出后端口就释放了（不占着下次起不来）", desktop._can_bind(port))

# ══════════════════════════════════════════════════════════════
# D. 窗口生命周期（假 webview）
# ══════════════════════════════════════════════════════════════
R.section("D. 窗口生命周期（假 webview，不开真窗口）")


class _FakeEvent:
    def __init__(self):
        self.handlers = []
        self.fired = False

    def __iadd__(self, h):
        self.handlers.append(h)
        return self

    def fire(self):
        self.fired = True
        return [h() for h in self.handlers]


class _FakeWindow:
    def __init__(self):
        self.events = types.SimpleNamespace(closing=_FakeEvent())


calls: dict = {}
win = _FakeWindow()

fake = types.ModuleType("webview")


def _create_window(title, url, **kw):
    calls["create"] = dict(title=title, url=url, **kw)
    return win


def _start(**kw):
    calls["start"] = kw
    # 模拟「用户点了窗口的关闭按钮」
    calls["closing_results"] = win.events.closing.fire()


fake.create_window = _create_window
fake.start = _start

real_webview = sys.modules.get("webview")
sys.modules["webview"] = fake
old_argv = sys.argv
try:
    dport = desktop.find_free_port(start=19300)
    sys.argv = ["desktop.py", "--port", str(dport)]
    rc = desktop.main()
    R.check("main() 正常返回", rc, 0)

    create = calls.get("create", {})
    start = calls.get("start", {})
    R.check("窗口标题是 EPK数据库", create.get("title"), "EPK数据库")
    R.check_true("窗口指向本地服务", str(create.get("url", "")).startswith("http://127.0.0.1:"),
                 str(create.get("url")))
    R.check("窗口尺寸", (create.get("width"), create.get("height")), (1440, 900))
    R.check("最小尺寸", create.get("min_size"), (1000, 640))

    # ⚠️ **private_mode 和 icon 是 start() 的参数，不是 create_window 的** ——
    #    传错地方直接 TypeError（create_window 没这两个形参）。
    R.check_true("private_mode 没传错地方（不在 create_window 里）",
                 "private_mode" not in create, str(create.keys()))
    R.check("private_mode 传给了 start()", start.get("private_mode"), False)

    # ⚠️ icon = Dock 图标 = 那个蓝方块（logo.png）
    icon = start.get("icon")
    R.check_true("start() 拿到了图标路径", bool(icon), str(icon))
    R.check_true("图标是 logo.png", str(icon or "").endswith("logo.png"), str(icon))
    R.check_true("图标文件真的存在", Path(str(icon)).is_file() if icon else False,
                 str(icon))

    # ⚠️ **阶段58 补充：打包成 .app 之后不能给图标** ——
    #    给了 pywebview 会 setApplicationIconImage_(logo.png)，
    #    把 macOS 自己画的图标整个替换掉 →
    #    **Dock 里的图标跟访达里的长得不一样**（用户实测报的）。
    #    不给 → macOS 用自己的（Info.plist 的 CFBundleIconFile = app.icns）。
    old_frozen = desktop.IS_FROZEN
    try:
        desktop.IS_FROZEN = True
        R.check("冻结之后不给图标（让 macOS 用 app.icns）",
                desktop.dock_icon(), None)
    finally:
        desktop.IS_FROZEN = old_frozen
    R.check_true("开发模式还是要给图标（否则 Dock 上是 Python 图标）",
                 str(desktop.dock_icon() or "").endswith("logo.png"),
                 str(desktop.dock_icon()))

    # ⚠️ 关窗口 → 服务跟着停 → 端口释放
    R.check_true("关窗口时 closing 事件被触发了", win.events.closing.fired)
    R.check_true("closing 处理器返回 True（允许关闭，不是取消）",
                 all(r is not False for r in calls.get("closing_results", [])),
                 str(calls.get("closing_results")))
    R.check_true("关窗口后端口释放了", desktop._can_bind(dport))
finally:
    sys.argv = old_argv
    if real_webview is not None:
        sys.modules["webview"] = real_webview
    else:
        sys.modules.pop("webview", None)

# ══════════════════════════════════════════════════════════════
# E. logo
# ══════════════════════════════════════════════════════════════
R.section("E. logo：唯一来源 + favicon + 顶栏")

logo_svg = STAGE0_DIR / "web" / "logo.svg"
logo_png = STAGE0_DIR / "web" / "logo.png"
R.check_true("web/logo.svg 在", logo_svg.is_file(), str(logo_svg))
R.check_true("web/logo.png 在", logo_png.is_file(), str(logo_png))

if logo_svg.is_file():
    svg_text = logo_svg.read_text(encoding="utf-8")
    try:
        root = ET.fromstring(svg_text)
        parsed = True
    except ET.ParseError as e:
        parsed = False
        R.check_true("logo.svg 是合法 XML", False, str(e))
    if parsed:
        R.check_true("logo.svg 是合法 XML", True)
        R.check_true("根标签是 svg", root.tag.endswith("svg"), root.tag)
    # 蓝色 = Tailwind blue-600（顶栏原来那个方块的颜色）
    R.check_true("用的是 blue-600 的色值 #2563eb", "#2563eb" in svg_text.lower())
    # 圆角 —— 顶栏那个是 rounded-xl（12px）
    R.check_true("有圆角（rx=12，对应 rounded-xl）", 'rx="12"' in svg_text)
    # ⚠️ 白色描边的公文包（原来内联 SVG 的那个图形）
    R.check_true("有白色描边的图形", "#ffffff" in svg_text.lower())

if logo_png.is_file():
    try:
        w, h = _png_size(logo_png)
        R.check("logo.png 是 512×512", (w, h), (512, 512))
    except Exception as e:  # noqa: BLE001
        R.check_true("logo.png 尺寸读得到", False, str(e))

# ⚠️ **顶栏不再内联 SVG** —— 改成 <img src="./logo.svg">
#    （单一来源：顶栏 / favicon / Dock 图标 同一个文件）
html = (STAGE0_DIR / "web" / "index.html").read_text(encoding="utf-8")
R.check_true("顶栏用 <img> 指向 logo.svg", 'src="./logo.svg"' in html)
R.check_true("顶栏不再内联那段 SVG（避免两处各画各的）",
             'd="M19 11H5m14 0a2 2 0 012 2v6' not in html)
R.check_true("顶栏图标有 alt", 'alt="EPK数据库"' in html)
# favicon
R.check_true("有 favicon（png 兜底 + svg）",
             'rel="icon" href="./logo.png"' in html
             and 'rel="icon" href="./logo.svg"' in html)
R.check_true("有 apple-touch-icon", 'rel="apple-touch-icon"' in html)

# ⚠️ **PNG 必须是从 SVG 生成的**，不是各画各的 ——
#    所以要有 build_logo.sh，且它引用 logo.svg。
bl = STAGE0_DIR / "build_logo.sh"
R.check_true("build_logo.sh 在（PNG 的来源）", bl.is_file(), str(bl))
if bl.is_file():
    bl_text = bl.read_text(encoding="utf-8")
    R.check_true("build_logo.sh 从 logo.svg 生成 logo.png",
                 "logo.svg" in bl_text and "logo.png" in bl_text)

# ══════════════════════════════════════════════════════════════
# F. 源码级纪律
# ══════════════════════════════════════════════════════════════
R.section("F. 源码级纪律")

dtext = (STAGE0_DIR / "desktop.py").read_text(encoding="utf-8")
R.check_true("不开 reload（reload 会另起子进程，关窗口就管不住它了）",
             "reload=False" in dtext)
R.check_true("端口是探测来的，不是写死",
             "find_free_port()" in dtext and 'port=port' in dtext)
R.check_true("服务跑在后台线程（GUI 循环要占主线程）",
             "threading.Thread" in dtext)
R.check_true("关窗口用 events.closing（不是 webview.start(func)）",
             "events.closing" in dtext)

# 依赖清单
main_req = (STAGE0_DIR / "requirements" / "main.txt").read_text(encoding="utf-8")
R.check_true("requirements/main.txt 里有 pywebview", "pywebview" in main_req)

# ⚠️ run_api.sh 里 pywebview 是**可选**的 —— 装不上不该拦住服务。
run_api = (STAGE0_DIR / "run_api.sh").read_text(encoding="utf-8")
R.check_true("run_api.sh 认得 pywebview", "webview" in run_api)

# ⚠️ **pip 的 shebang 在这个路径下是坏的** ——
#    项目目录名里有空格和引号，.venv/bin/pip 的 shebang 解析不了。
#    所以脚本里必须用 `python -m pip`，不能直接跑 pip。
for script in ("run_api.sh", "run_desktop.sh"):
    p = STAGE0_DIR / script
    R.check_true(f"{script} 在", p.is_file(), str(p))
    if p.is_file():
        t = p.read_text(encoding="utf-8")
        R.check_true(f"{script} 用 `python -m pip`（pip 脚本的 shebang 在这路径下是坏的）",
                     "-m pip" in t and not t.count("\n$PY pip") and "bin/pip" not in t,
                     "")

# 桌面外壳的启动脚本
rd = STAGE0_DIR / "run_desktop.sh"
if rd.is_file():
    rdt = rd.read_text(encoding="utf-8")
    R.check_true("run_desktop.sh 用 isolated 模式（-I）", "-I" in rdt)
    R.check_true("run_desktop.sh 起的是 desktop.py", "desktop.py" in rdt)

# ══════════════════════════════════════════════════════════════
shutil.rmtree(WORK, ignore_errors=True)

sys.exit(R.finish())
