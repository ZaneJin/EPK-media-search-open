#!/usr/bin/env python3
"""阶段56：桌面外壳 —— 用原生窗口（pywebview）打开本地服务。

跑法：
    ./run_desktop.sh                    # 推荐（自动装依赖）
    python3 -I desktop.py        # 直接跑
    python3 -I desktop.py --port 9000
    python3 -I desktop.py --no-window   # 只起服务，不开窗口（调试用）

⚠️ **这一轮只做外壳，不做打包**。真正的 .app（PyInstaller + 签名 + 公证）
是阶段57。这一轮先把「双击图标 → 弹出原生窗口」这个体验做出来，
而且**代码还在源码目录里**，随时能改能回退。

为什么要有这个：
用浏览器打开 http://127.0.0.1:8848 是「开一个网页」——
标签页、地址栏、书签栏，跟别的网页混在一起。
装成桌面 app 才是「打开一个软件」。

⚠️ **端口是自动探测的**，不是写死 8848：
- 写死 8848 的话，你自己在终端起的那个服务会把端口占住，
  外壳就起不来（而且**不能杀你的进程**——8848 上跑的可能是你正在用的东西）。
- 所以这里从 8848 开始往上找第一个能 bind 的端口。
  前端用的是 `window.location.origin`（同源），端口变了它自己就知道。

⚠️ **服务跑在后台线程里**，窗口是主线程：
pywebview 的 Cocoa 后端要求 GUI 循环必须在主线程（webview.start() 会检查），
所以 uvicorn 只能起在另一个线程。
"""
from __future__ import annotations

import argparse
import fcntl
import os
import socket
import sys
import threading
import time
from pathlib import Path

# ⚠️ **必须把自己所在目录加进 sys.path** ——
#    uvicorn 用 "api:app" 这个字符串去 import 模块，import 靠的是 sys.path，
#    不是 CWD。
#    而且 `python -I`（isolated 模式）会把脚本所在目录**从 sys.path 里踢掉** ——
#    实测：不加这一行，`python -I desktop.py` 报
#    "Error loading ASGI app. Could not import module 'api'"。
#    这跟 uvicorn 自己的 -I 无关，是 Python 的 isolated 模式干的。
STAGE_DIR = Path(__file__).resolve().parent
if str(STAGE_DIR) not in sys.path:
    sys.path.insert(0, str(STAGE_DIR))

# 优先试的端口。从这里往上找第一个能 bind 的。
DEFAULT_PORT = 8848
# 最多往上找多少个 —— 找 100 个还找不到，说明机器有问题，别无限找下去。
PORT_SCAN_LIMIT = 100

# 窗口最小尺寸。再小的话「设置」面板那三张卡就挤不下了。
MIN_WIDTH = 1000
MIN_HEIGHT = 640

# ---------- 阶段57：打包成 .app 之后要用的东西 ----------

# 应用支持目录（配置 + 日志 + 锁文件）。
# ⚠️ **跟 api.py 里的 APP_SUPPORT_DIR 是同一个** ——
#    打包成 .app 之后代码目录是只读的，所有「运行时可写」的东西都得在这。
APP_SUPPORT_DIR = Path.home() / "Library/Application Support/MiniMedia"
LOG_DIR = APP_SUPPORT_DIR / "logs"
LOCK_PATH = APP_SUPPORT_DIR / "app.lock"

# bundle id。**Info.plist 里也是这个**（build_app.sh 里写死了同一个值）。
# 用途：第二个实例靠它找到第一个实例，把窗口叫到前面来。
BUNDLE_ID = "com.epkdb.desktop"

# ⚠️ **是不是打包成 .app 了**（PyInstaller 会设 sys.frozen）。
#    开发模式（跑源码）下是 False。
IS_FROZEN = bool(getattr(sys, "frozen", False))

# 日志保留几天。
LOG_KEEP_DAYS = 30

# 单实例锁的句柄。⚠️ **必须一直活着** ——
# flock 是「进程退出就自动释放」的，句柄一关锁就没了。
_lock_file = None


def find_free_port(start: int = DEFAULT_PORT, limit: int = PORT_SCAN_LIMIT) -> int:
    """找一个没人占用的端口。

    从 start 开始往上试，第一个能 bind 的就是它。

    ⚠️ **用 bind 试，不用 connect 试**：
    - bind 成功 = 「现在没人占」→ 这个端口我能用
    - connect 成功 = 「有人在监听」→ 这个端口不能用

    连错了会得到相反的结论：占着的端口 connect 成功，
    空着的端口 connect 失败（没人听）—— 那就正好反了。

    ⚠️ **bind 成功到 uvicorn 真正 listen 之间有个空隙**：
    这段时间里别人抢走这个端口是有可能的。概率极低（毫秒级），
    真撞上了 uvicorn 会起不来（报 "address already in use"），
    不会静默连到别人的服务上。

    为什么要往上找而不是随便挑一个：
    8848 是这个应用的老端口（run_api.sh 用的就是它）。
    优先用它 = 习惯不用改；它被占了才退让。
    """
    for port in range(start, start + limit):
        if _can_bind(port):
            return port
    raise RuntimeError(
        f"从 {start} 到 {start + limit - 1} 都找不到空闲端口 —— "
        f"机器上是不是开了几百个服务？"
    )


def _can_bind(port: int) -> bool:
    """这个端口现在能不能 bind。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        # ⚠️ SO_REUSEADDR 是**必要的** ——
        #    刚关掉的端口会留在 TIME_WAIT 状态，不设这个会 bind 失败，
        #    于是「刚重启完就起不来」—— 实测踩过。
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def _wait_for_server(server, port: int, timeout: float = 20.0) -> bool:
    """等服务**真的**起来了（不是「线程起了」，是「能连上」）。

    ⚠️ 为什么要等：uvicorn 起在后台线程，线程返回不代表端口已经在监听。
    窗口要是开早了，页面加载会拿到「连不上本地 API」的错误页 ——
    而那个错误页**不会自己刷新**（它就是个 div 的显隐）。

    ⚠️ **两个条件都要满足**：
    1. `server.started` —— uvicorn 自己说「我启动完了」。
       只看 socket 不够：**端口上已经有别人在监听**的话，
       connect 立刻就成功，我们会以为服务好了，
       然后把窗口指向**别人的服务**。
    2. socket 能连上 —— 端口真的在监听。
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        if getattr(server, "started", False):
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.3):
                    return True
            except OSError:
                pass
        time.sleep(0.1)
    return False


# ---------- 阶段57：ffmpeg 的 PATH、单实例、日志 ----------

def extend_path_for_tools() -> list[str]:
    """把装了 ffmpeg 的目录加进 PATH。

    ⚠️ **打包成 .app 之后 ffmpeg 找不到** ——
    macOS 给 GUI 应用的默认 PATH 只有
    `/usr/bin:/bin:/usr/sbin:/sbin`，
    **没有 `/opt/homebrew/bin`**（brew 装的东西都在那儿），
    所以 `shutil.which("ffmpeg")` 返回 None → 视频抽帧降级（没预览帧）。

    ⚠️ **只加「真的有 ffmpeg / ffprobe」的目录** ——
    无脑把 `/usr/local/bin` 加进去可能顶掉别的同名命令
    （那儿常有 `python`、`pip`）。宁可漏加，不可加错。

    ⚠️ **要在起 worker 之前做** —— worker 是子进程，继承父进程的 PATH。
    （不过 worker 自己用的是绝对路径的解释器，所以主要影响的是主进程。）

    返回加进去的目录（给日志用）。
    """
    added: list[str] = []
    cur = os.environ.get("PATH", "")
    parts = cur.split(os.pathsep)
    for d in ("/opt/homebrew/bin", "/usr/local/bin", "/opt/local/bin",
              str(Path.home() / "bin")):
        p = Path(d)
        if not p.is_dir() or d in parts:
            continue
        if not ((p / "ffmpeg").is_file() or (p / "ffprobe").is_file()):
            continue
        os.environ["PATH"] = d + os.pathsep + cur
        parts.append(d)
        added.append(d)
    return added


def acquire_single_instance() -> bool:
    """抢「本机唯一实例」的锁。抢不到 = 已经有实例在跑。

    ⚠️ **为什么用 flock 而不是「看 pid 活没活」**：
    pid 会被回收（关掉之后 pid 可能被别的进程拿去用），
    而且进程崩了之后锁文件会留下 —— 用 flock 的话，
    **进程一退出，操作系统自动释放锁**，不会有「残留锁卡住以后都起不来」。

    ⚠️ **锁文件必须在进程活着的时候一直开着** ——
    文件句柄一关，锁就跟着没了（见模块里的 _lock_file）。
    """
    global _lock_file
    try:
        LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
        fh = open(LOCK_PATH, "a+", encoding="utf-8")
    except OSError:
        # ⚠️ 建不了锁文件**不能当成「已经有实例」** ——
        #    那是「没锁住」，不是「有人在跑」。宁可有多个实例，
        #    也不能因为磁盘权限问题就起不来。
        return True
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return False
    try:
        fh.seek(0)
        fh.truncate()
        fh.write(str(os.getpid()))
        fh.flush()
    except OSError:
        pass
    _lock_file = fh     # 保持活着
    return True


def activate_running_instance() -> bool:
    """把已经在跑的实例的窗口叫到前面来。返回有没有找到。

    ⚠️ **开发模式下没用** —— 那时候没有 bundle id，
    系统里根本不存在这个 app，NSRunningApplication 找不到。
    这时只提示一句就退出。

    ⚠️ **别把异常吞掉**（原来 `except Exception: pass`）——
    吞掉的话，冻结版里「叫不醒」和「系统里没有这个 app」
    看起来一模一样，排查时完全没头绪（实测踩过：
    冻结版里这一步静默失败，日志里什么线索都没有）。
    """
    # 1) pyobjc（macOS 原生，最可靠）
    try:
        from AppKit import NSRunningApplication
        apps = NSRunningApplication.runningApplicationsWithBundleIdentifier_(
            BUNDLE_ID)
        if apps:
            for app in apps:
                app.activateIgnoringOtherApps_(True)
            return True
        print(f"   （系统里没有 bundle id {BUNDLE_ID} 的 app）", flush=True)
    except Exception as e:
        print(f"⚠️  叫不醒（pyobjc 这条路）：{type(e).__name__}: {e}", flush=True)
    # 2) 兜底：osascript（系统自带）
    try:
        import subprocess
        r = subprocess.run(
            ["osascript", "-e",
             f'tell application id "{BUNDLE_ID}" to activate'],
            capture_output=True, timeout=5)
        if r.returncode == 0:
            return True
        print(f"⚠️  叫不醒（osascript 这条路）：{r.stderr.decode(errors='replace').strip()}",
              flush=True)
    except Exception as e:
        print(f"⚠️  叫不醒（osascript 抛错）：{type(e).__name__}: {e}", flush=True)
    return False


class _Tee:
    """同时写到「原来的 stdout」和日志文件。

    ⚠️ **为什么要有这个**：
    打包成 .app 之后是 `--windowed` —— **没有终端**，stdout 没人看。
    但开发时又想在终端看到东西。
    所以两个都要：终端一份，日志文件一份。

    ⚠️ `--windowed` 的 app 里 `sys.stdout` 可能是 None ——
    那时候就只写文件。
    """

    def __init__(self, stream, file):
        self.stream = stream
        self.file = file

    def write(self, data):
        if self.stream is not None:
            try:
                self.stream.write(data)
            except Exception:
                pass
        try:
            self.file.write(data)
        except Exception:
            pass

    def flush(self):
        for s in (self.stream, self.file):
            if s is None:
                continue
            try:
                s.flush()
            except Exception:
                pass

    def isatty(self):
        return False

    def fileno(self):
        raise OSError("no fileno")


def setup_logging() -> Path | None:
    """把 stdout / stderr 同时接到日志文件上。返回日志文件的路径。

    ⚠️ **打包成 .app 之后没有终端** —— 出了错就「什么都没发生」，
    用户只看到窗口白屏。所以必须写文件。

    ⚠️ **日志按天分文件** —— 一天一个 `epk-YYYYMMDD.log`，
    超过 30 天的删掉。
    """
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        path = LOG_DIR / f"epk-{time.strftime('%Y%m%d')}.log"
        fh = open(path, "a", encoding="utf-8", buffering=1)
    except OSError:
        return None

    # ⚠️ 先接上 stdout/stderr，再打这行 —— 不然这行自己进不了日志。
    sys.stdout = _Tee(sys.stdout, fh)
    sys.stderr = _Tee(sys.stderr, fh)

    # 清理旧日志（失败无所谓）
    try:
        cutoff = time.time() - LOG_KEEP_DAYS * 86400
        for old in LOG_DIR.glob("epk-*.log"):
            try:
                if old.stat().st_mtime < cutoff:
                    old.unlink()
            except OSError:
                pass
    except OSError:
        pass
    return path


def _can_write_db(db_path: str) -> bool:
    """这个库现在能不能**打开**（读 + 写）。

    ⚠️ **为什么不能只判断「文件在不在」** ——
    macOS 的 TCC「可移动卷」保护下，**文件读得了、写不了**
    （写要建 `-wal` / `-shm` 文件）。文件在，但 SQLite 一打开就炸。

    ⚠️ `sqlite3.connect()` 是**懒的** —— 它不真的碰文件。
    所以必须执行一句 SQL（读 sqlite_master）才会真的去开。
    在 WAL 模式下，读也要建 `-shm` → **正好把「能不能写」也测出来了**。
    """
    import sqlite3
    try:
        con = sqlite3.connect(db_path, timeout=2)
        try:
            con.execute("SELECT count(*) FROM sqlite_master").fetchone()
        finally:
            con.close()
        return True
    except Exception:
        return False


def _is_on_external_volume(path: Path) -> bool:
    """这个路径是不是在**外接卷**上（macOS 把外接盘挂在 /Volumes/ 下）。

    ⚠️ **为什么要判断这个** ——
    TCC「可移动卷」只拦外接盘。内置盘上还打不开库的话，
    那是别的原因（权限、路径写错、盘满了），
    **弹选择器解决不了**（用户选了也没用，只会白折腾一趟）。
    """
    return str(path).startswith("/Volumes/")


def _ask_volume_access(data_dir: str) -> bool:
    """用**原生文件选择器**让用户授权访问素材库所在的盘。

    ⚠️ **为什么需要这个**（实测，阶段57）：

    打包成 .app 之后**双击启动**（也就是 `open`），
    macOS 按 TCC「可移动卷」的规矩拦下来：
    外接盘上的文件**读得了、写不了** ——
    SQLite 要在数据目录里建 `-wal` 文件，写不了就报
    `unable to open database file`（**整个 app 的接口全 500**）。

    ⚠️ **同一个 .app 从终端直接跑就没问题** ——
    因为那时 macOS 认的「负责的进程」是终端，
    终端早就有了外接盘权限。

    ⚠️ **签名也解决不了** ——
    TCC 的授权是**按 app 记**的，重新构建（签名变了）授权就失效，
    要重新点一次。（签名的好处是授权能长期保持。）

    怎么办：**用 NSOpenPanel 让用户自己选一次那个文件夹** ——
    用户选过 = 系统把这个 app 加进那个盘的授权名单。

    ⚠️ **必须在主线程跑**（NSOpenPanel 是 Cocoa 的）。

    ⚠️⚠️ **必须先自己初始化 NSApplication**（实测踩过）：
    这个函数是在 `webview.start()` **之前**调用的 ——
    那时候 Cocoa 还没初始化过（pywebview 是在 start() 里才 setup 的）。
    不先 `NSApplication.sharedApplication()` 的话，
    面板可能弹不出来 / 直接抛异常 → 用户看到的是「app 一闪就没了」。
    先初始化是安全的：`sharedApplication()` 是**幂等**的，
    pywebview 后面再调一次拿到的是同一个实例。
    """
    try:
        from AppKit import (NSApplication, NSModalResponseOK, NSOpenPanel,
                             NSURL)
    except ImportError:
        print("⚠️  装不了 AppKit（pyobjc）—— 弹不出选择器。", flush=True)
        return False

    # ⚠️ **先有 NSApplication，面板才弹得出来**（见上面的说明）。
    try:
        NSApplication.sharedApplication()
    except Exception as e:
        print(f"⚠️  初始化 Cocoa 失败：{e}", flush=True)
        return False

    panel = NSOpenPanel.alloc().init()
    panel.setCanChooseFiles_(False)
    panel.setCanChooseDirectories_(True)
    panel.setAllowsMultipleSelection_(False)
    panel.setCanCreateDirectories_(False)
    panel.setPrompt_("授权访问")
    panel.setMessage_(
        "EPK数据库 需要访问你的素材库（在外接盘上）。\n"
        "请选一次素材库的数据目录（.素材库）—— 选完系统就记住这个盘了，以后不再问。")
    # ⚠️⚠️ **「.素材库」是隐藏文件夹**（前面有个点）——
    #    NSOpenPanel 默认**不显示隐藏文件**，
    #    不打开这一项的话，用户根本看不见那个目录，
    #    只能到处乱找 → 挫败 → 点「取消」→ app 起不来。
    panel.setShowsHiddenFiles_(True)
    # ⚠️ **停在素材库目录的上一层** ——
    #    这样列表里直接能看到「.素材库」，点它就行；
    #    要是停在它自己里面，用户得先往上退一层再回头找。
    try:
        p = Path(data_dir)
        parent = p.parent if p.is_dir() else p
        panel.setDirectoryURL_(NSURL.fileURLWithPath_(str(parent)))
    except Exception:
        pass

    print("📂 正在弹文件夹选择器 —— 选「.素材库」那个目录，点「授权访问」。",
          flush=True)
    try:
        resp = panel.runModal()
    except Exception as e:
        print(f"⚠️  选择器出错了：{e}", flush=True)
        return False
    print(f"   选择器返回：{resp}", flush=True)
    if resp != NSModalResponseOK:
        return False
    try:
        urls = panel.URLs()
        if not urls or len(urls) == 0:
            return False
        picked = urls[0].path()
        print(f"   选中了：{picked}", flush=True)
    except Exception:
        pass
    return True


def ensure_library_access() -> bool:
    """确认能访问配置里的素材库。访问不了就**让用户授权一次**。

    返回 True = 可以继续（没问题，或者用户授权过了）。
    返回 False = 访问不了，而且用户没授权 —— **这时候不该继续起服务**
    （起来了接口也全 500，用户只看到一堆报错，更懵）。

    ⚠️ **只有「打包成 .app + 外接盘」才问用户** ——
    这两个条件缺一不可，理由：

    | 情况 | 为什么不问 |
    |---|---|
    | **开发模式**（跑源码） | 终端本来就是「负责的进程」，早就有外接盘权限，问了是白问 |
    | **库和目录都还没有** | 那是「还没初始化」，不是权限问题（API 层会建） |
    | **内置盘** | TCC 只拦外接盘；内置盘上还打不开是别的原因，选择器解决不了 |

    ⚠️ 这三条是**实测踩出来的**：
    之前没加这些判断，**测试套件跑起来会弹出一个真的选择器**
    （测试的临时目录还没建 → 被当成权限问题 → 弹框 → 整个套件卡住）。
    """
    try:
        from api import load_config
        cfg = load_config()
    except Exception:
        return True          # 连配置都读不到 → 交给别的地方报错
    db = cfg.get("db") or ""
    if not db:
        return True

    db_path = Path(db)
    parent = db_path.parent

    # ⚠️ **库和它的目录都还没有 → 「还没初始化」，不是权限问题** ——
    #    ⚠️ 别在这里顺手建目录：那是 API 层 `_prepare_db()` 的活，
    #    这里建了会让「这个项目初始化过没有」的判断变味。
    if not db_path.exists() and not parent.exists():
        return True

    if _can_write_db(str(db_path)):
        return True

    # 到这儿 = 库（或它的目录）在，但 sqlite 打不开。
    # ⚠️ **只有冻结 + 外接盘**才值得问用户（见上面的表）。
    if not IS_FROZEN:
        return True
    if not _is_on_external_volume(parent):
        return True

    print("⚠️  打不开素材库：" + str(db_path), flush=True)
    print("   （多半是 macOS 拦了外接盘的写入权限 —— 未签名的 app 双击启动时"
          "会这样）", flush=True)
    print("   马上会弹一个文件夹选择器，选一次你的 .素材库 目录就行。", flush=True)

    if not _ask_volume_access(str(parent)):
        print("❌ 没有拿到访问授权，程序起不来。", flush=True)
        print("", flush=True)
        print("   为什么非要授权：", flush=True)
        print("     素材库在外接盘上。macOS 只让「你自己选的目录」被写。", flush=True)
        print("     拿不到授权的话，SQLite 连库都打不开（界面全是报错）。", flush=True)
        print("", flush=True)
        print("   三种办法，随便挑一个：", flush=True)
        print("     1) 重新打开 app，在弹出来的选择器里选「.素材库」", flush=True)
        print("        （记得打开「显示隐藏文件」，那个目录前面有个点）", flush=True)
        print("     2) 系统设置 → 隐私与安全性 → 文件与文件夹 →", flush=True)
        print("        找到 EPK数据库 → 把「移动磁盘」那个开关打开", flush=True)
        print("     3) 终端里跑（终端本来就有外接盘权限）：", flush=True)
        print(f"        \"{Path(sys.executable).parent / 'EPK数据库'}\"", flush=True)
        print("", flush=True)
        print("   日志在：", flush=True)
        print(f"     {LOG_DIR}", flush=True)
        return False

    if _can_write_db(str(db_path)):
        print("✅ 授权好了，能访问素材库了。", flush=True)
        return True
    print("❌ 授权之后还是打不开素材库。", flush=True)
    print("   请确认选的是**素材库所在的盘上的** .素材库 目录。", flush=True)
    return False


def dock_icon() -> str | None:
    """Dock 图标（`webview.start(icon=…)` 的那个）。冻结后返回 None。

    ⚠️⚠️ **打包成 .app 之后不能给图标**（实测，阶段58 补充）——

    pywebview 拿到 icon 会干这件事（`webview/platforms/cocoa.py`）：
        ns_image = NSImage.alloc().initByReferencingFile_(icon)
        BrowserView.app.setApplicationIconImage_(ns_image)

    那是**把 macOS 自己画的图标整个替换掉**。结果就是：
    **访达里看到的图标**（macOS 26 会给它套一层玻璃底座、画上阴影）
    跟 **Dock 里的图标**（一张扁平的蓝方块）**长得不一样** ——
    用户要的是「打开前后一致」。

    不给图标 → macOS 用自己的
    （`Info.plist` 的 `CFBundleIconFile` = `app.icns`）→
    Dock 里跟访达里**一模一样**。

    ⚠️ 开发模式（跑源码）**还是要给** —— 那时候没有 `.app`，
    系统里根本没有这个 app，不给的话 Dock 上是个 Python 图标。
    """
    if IS_FROZEN:
        return None
    logo = STAGE_DIR / "web" / "logo.png"
    # ⚠️ 用 PNG 不是 SVG —— NSImage 读 SVG 不稳。
    return str(logo) if logo.is_file() else None


def main() -> int:
    parser = argparse.ArgumentParser(
        description="阶段56 桌面外壳：用原生窗口打开 EPK数据库")
    parser.add_argument("--port", type=int, default=0,
                        help=f"指定端口（0 = 自动探测，从 {DEFAULT_PORT} 往上找）")
    parser.add_argument("--no-window", action="store_true",
                        help="不起窗口，只起服务（调试用）")
    parser.add_argument("--no-single-instance", action="store_true",
                        help="不抢单实例锁（调试用：想同时开好几个时）")
    parser.add_argument("--log-level", default="warning",
                        help="uvicorn 的日志级别（默认 warning；排查问题时用 info）")
    args = parser.parse_args()

    # ⚠️ **日志要先接上** —— 打包成 .app 之后没有终端，
    #    出错就「什么都没发生」。所以这是**第一件事**。
    log_path = setup_logging()
    if log_path:
        print(f"日志：{log_path}", flush=True)

    # ⚠️ **ffmpeg 的 PATH 要在起 worker 之前补** ——
    #    打包成 .app 之后 PATH 里没有 /opt/homebrew/bin。
    added = extend_path_for_tools()
    if added:
        print(f"补进 PATH：{'、'.join(added)}", flush=True)

    # ⚠️ **单实例** —— 双击第二次 .app 不该再开一个窗口，
    #    而是把**已有的那个**叫到前面来。
    #
    # ⚠️ **只有打包成 .app 才抢锁** ——
    #    开发模式（跑源码）不抢：开发时经常要「.app 开着一个，
    #    终端里再起一个改代码看效果」，两个都在跑才方便。
    #    而且开发模式**叫不动**另一个实例（没有 bundle id），
    #    抢了锁只会让「./run_desktop.sh」说「已经有实例在跑了」然后什么也不干。
    if IS_FROZEN and not args.no_single_instance and not acquire_single_instance():
        print("已经有实例在跑了 —— 把它的窗口叫到前面来。", flush=True)
        if not activate_running_instance():
            print("⚠️  没能把它叫到前面（试试从 Finder 双击图标）。", flush=True)
        return 0

    # ⚠️ **指定端口时先查它空不空** ——
    #    自动探测的那条路本来就保证了空闲；
    #    但 `--port 8848` 是用户自己给的，**可能已经被占着**。
    #    占着还不检查就起 → uvicorn 起不来，而「端口上有人」会让
    #    等待逻辑以为服务好了 → **窗口指向别人的服务**。
    #    （这个坑很隐蔽：窗口打开了、页面也能显示，只是显示的是别人的东西。）
    if args.port:
        if not _can_bind(args.port):
            print(f"❌ 端口 {args.port} 已经被占用。", flush=True)
            print(f"   不指定端口就是自动探测：./run_desktop.sh", flush=True)
            return 1
        port = args.port
    else:
        port = find_free_port()

    # ⚠️ **import 在这里，不在模块顶层** ——
    #    api.py 在 import 时就会挂 StaticFiles、建一堆全局对象。
    #    放在顶层的话，`--help` 也要先加载整个 API 层，慢且没意义。
    import uvicorn
    from api import app

    # ⚠️ **素材库访问权限** ——
    #    打包成 .app 双击启动时，macOS 会按 TCC「可移动卷」拦外接盘的写入
    #    （详见 ensure_library_access 的说明）。
    #    ⚠️ **必须在起服务之前查** —— 起来了接口也是全 500。
    if not ensure_library_access():
        return 1

    # ⚠️ **打包完整性自检** ——
    #    api.py 末尾是 `if WEB_DIR.is_dir(): app.mount(...)`：
    #    **打包时漏了 web/ → 静默跳过 → 所有页面 404，而且不报错。**
    #    用户看到的就是一个白窗口，什么提示都没有。
    #    这里检查一下，缺了就**说清楚**，别让人对着白屏猜。
    try:
        from api import WEB_DIR
        if not (WEB_DIR / "index.html").is_file():
            print("❌ 打包不完整：找不到前端页面（web/index.html）。", flush=True)
            print(f"   预期位置：{WEB_DIR}", flush=True)
            print("   重新跑 build_app.sh 就能修好。", flush=True)
            return 1
    except ImportError:
        pass

    print(f"端口：{port}", flush=True)
    config = uvicorn.Config(
        app, host="127.0.0.1", port=port,
        log_level=args.log_level,
        # ⚠️ **不能开 reload** ——
        #    reload 会另起一个子进程跑真正的服务，
        #    那么「关窗口 → 服务停掉」这条链就断了：
        #    子进程不知道窗口关了，主进程退了它还活着（端口一直占着）。
        #    桌面外壳要的是「一个进程，进退一致」。
        reload=False,
    )
    server = uvicorn.Server(config)

    # uvicorn 起在后台线程：pywebview 的 GUI 循环必须占着主线程。
    server_thread = threading.Thread(target=server.run, name="uvicorn", daemon=True)
    server_thread.start()

    if not _wait_for_server(server, port):
        print("❌ 服务没能在 20 秒内起来。", flush=True)
        server.should_exit = True
        return 1

    url = f"http://127.0.0.1:{port}"
    print(f"页面：{url}", flush=True)
    print(f"文档：{url}/docs", flush=True)

    if args.no_window:
        # 调试用：不起窗口，服务一直跑到 Ctrl+C。
        try:
            while server_thread.is_alive():
                server_thread.join(timeout=0.5)
        except KeyboardInterrupt:
            pass
        server.should_exit = True
        server_thread.join(timeout=10)
        return 0

    import webview

    # ⚠️ 打包成 .app 之后**不给图标** —— 见 dock_icon() 的说明：
    #    给了的话 pywebview 会把 macOS 自己画的图标整个替换掉，
    #    Dock 里的图标就跟访达里的长得不一样了。
    icon = dock_icon()
    if IS_FROZEN:
        print("图标：用 .app 自带的 app.icns（Dock 跟访达里一致）", flush=True)
    elif icon is None:
        print("⚠️  找不到 web/logo.png —— Dock 图标是默认的"
              "（不影响功能）。", flush=True)

    window = webview.create_window(
        "EPK数据库", url,
        width=1440, height=900,
        min_size=(MIN_WIDTH, MIN_HEIGHT),
    )

    def _on_closing() -> bool:
        """窗口要关了 —— 让服务跟着停。

        ⚠️ 返回 True = 允许关闭。返回 False = **取消关闭**。
        （pywebview 的事件语义：哪个 handler 返回 False 就取消。）
        """
        server.should_exit = True
        return True

    # ⚠️ **用 window.events.closing，不是 webview.start(func)** ——
    #    webview.start(func) 的 func 是「GUI 循环**开始**时」调的（不是关闭时），
    #    用它关服务会关错时机。
    #    events.closing 是「用户点了关闭按钮」时调的，才是关服务的地方。
    window.events.closing += _on_closing

    try:
        # ⚠️ **private_mode 和 icon 都是 start() 的参数，不是 create_window 的** ——
        #    传错地方会直接 TypeError（create_window 没有这两个形参）。
        #    private_mode=True 是 pywebview 的默认值：不保留 cookie / localStorage。
        #    这里设成 False —— 「默认关掉」是为了以后加「记住上次筛选条件」
        #    之类功能时不踩坑。现在页面上不用任何浏览器存储
        #    （实测 localStorage / sessionStorage 都是 0 处引用），
        #    所以开不开都不影响功能。
        webview.start(private_mode=False, icon=icon)
    finally:
        # 窗口关掉了（或者窗口根本没开起来）—— 服务必须跟着停。
        # ⚠️ 不停的话端口一直被占着，下次起外壳就换端口了 ——
        #    而且那个 uvicorn 线程还在跑（守护线程，主进程退了才结束）。
        server.should_exit = True
        server_thread.join(timeout=10)

    return 0


if __name__ == "__main__":
    sys.exit(main())
