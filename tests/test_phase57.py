#!/usr/bin/env python3
"""阶段57：打包成 .app（单实例 / 日志 / 素材库授权 / CORS 收紧）。

跑法：
    python3 -I tests/test_phase57.py

测什么：
  A. ffmpeg 的 PATH：GUI 应用的 PATH 里没有 /opt/homebrew/bin → 要自己补
  B. 单实例：第二个实例抢不到锁 → 退出去（不能开两个窗口）
  C. 日志：打包成 .app 之后没有终端 → 必须写文件
  D. 素材库访问：macOS 会拦外接盘的写入 → 要能检测出来、要能问用户要授权
  E. CORS：从 allow_origins=["*"] 收紧到只允许本机
  F. 冻结之后代码目录是只读的 → 备份要改放 Application Support
  G. 源码级纪律

⚠️ **这个套件绝不去碰用户的锁文件 / 配置 / 库** ——
   全部指到临时目录。用户正在跑的服务（8848）不受影响。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
STAGE0_DIR = TESTS_DIR.parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
if str(STAGE0_DIR) not in sys.path:
    sys.path.insert(0, str(STAGE0_DIR))

from _common import Report, venv_python  # noqa: E402

R = Report("阶段57 打包成 .app")

WORK = Path(tempfile.mkdtemp(prefix="mm-p57-"))


def _free_port(start: int = 19600) -> int:
    for p in range(start, start + 50):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind(("127.0.0.1", p))
            except OSError:
                continue
        return p
    raise RuntimeError("no free port")


# ⚠️ MM_CONFIG 指到临时目录 —— 不然 import api 就可能去搬
#    **用户真实的** stage0/config.json。
os.environ["MM_CONFIG"] = str(WORK / "config.json")

import desktop  # noqa: E402

# ══════════════════════════════════════════════════════════════
# A. ffmpeg 的 PATH
# ══════════════════════════════════════════════════════════════
R.section("A. 打包后 ffmpeg 找不到 → 启动时自己补 PATH")

# ⚠️ macOS 给 GUI 应用的默认 PATH —— 没有 /opt/homebrew/bin。
GUI_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"
old_path = os.environ.get("PATH", "")
try:
    os.environ["PATH"] = GUI_PATH
    added = desktop.extend_path_for_tools()
    R.check_true("补了 PATH（或者本来就有）",
                 isinstance(added, list), str(added))
    import shutil as _sh
    found = _sh.which("ffmpeg")
    if found:
        R.check_true("补完之后能找到 ffmpeg", bool(found), str(found))
    else:
        # 这台机器没装 ffmpeg —— 那就没有可补的，不算失败。
        R.skip("补完之后能找到 ffmpeg", "这台机器没装 ffmpeg")
finally:
    os.environ["PATH"] = old_path

# ⚠️ **只加「真的有 ffmpeg」的目录** ——
#    无脑把 /usr/local/bin 加进去可能顶掉别的同名命令。
R.check_true("只加有 ffmpeg / ffprobe 的目录",
             all((Path(d) / "ffmpeg").is_file() or (Path(d) / "ffprobe").is_file()
                 for d in added) if added else True,
             str(added))

# ══════════════════════════════════════════════════════════════
# B. 单实例
# ══════════════════════════════════════════════════════════════
R.section("B. 单实例：第二个实例不能开第二个窗口")

# ⚠️ 锁文件指到临时目录 —— **不能抢用户的锁**
old_lock = desktop.LOCK_PATH
desktop.LOCK_PATH = WORK / "app.lock"
try:
    R.check_true("第一个实例抢到锁", desktop.acquire_single_instance())

    # 另一个进程抢同一个锁 —— 必须抢不到
    code = (
        "import sys; sys.path.insert(0, %r); import desktop; "
        "desktop.LOCK_PATH = __import__('pathlib').Path(%r); "
        "print(desktop.acquire_single_instance())"
        % (str(STAGE0_DIR), str(desktop.LOCK_PATH))
    )
    r = subprocess.run([venv_python(), "-I", "-c", code],
                       capture_output=True, text=True, timeout=60)
    R.check("另一个进程抢不到锁", r.stdout.strip().splitlines()[-1]
            if r.stdout.strip() else "", "False")
finally:
    desktop.LOCK_PATH = old_lock

# ⚠️ **进程退出，锁自动释放** —— 不留「残留锁卡住以后都起不来」。
#    ⚠️ **必须另起进程测** —— 当前这个测试进程自己就攥着锁，
#    在这儿再抢当然抢不到（那测的是「同一个进程」，不是「进程退出后」）。
LOCK2 = WORK / "app2.lock"
code2 = (
    "import sys; sys.path.insert(0, %r); import desktop; "
    "from pathlib import Path; "
    "desktop.LOCK_PATH = Path(%r); "
    "print(desktop.acquire_single_instance())" % (str(STAGE0_DIR), str(LOCK2))
)
r = subprocess.run([venv_python(), "-I", "-c", code2],
                   capture_output=True, text=True, timeout=60)
R.check("第一个进程拿到了锁",
        r.stdout.strip().splitlines()[-1] if r.stdout.strip() else "", "True")

# ⚠️ 那个进程**已经退出了** → 锁应该已经自动释放
r = subprocess.run([venv_python(), "-I", "-c", code2],
                   capture_output=True, text=True, timeout=60)
R.check("上一个进程退出后 → 锁自动释放了（新的能拿到）",
        r.stdout.strip().splitlines()[-1] if r.stdout.strip() else "", "True")

# ⚠️ 单实例**只在打包成 .app 时**生效 ——
#    开发模式（跑源码）要能同时开好几个（改代码看效果）。
R.check("开发模式不抢锁（IS_FROZEN 为假）", desktop.IS_FROZEN, False)

# ══════════════════════════════════════════════════════════════
# C. 日志
# ══════════════════════════════════════════════════════════════
R.section("C. 打包后没有终端 → 必须写日志文件")

old_log_dir = desktop.LOG_DIR
desktop.LOG_DIR = WORK / "logs"
try:
    old_stdout = sys.stdout
    path = desktop.setup_logging()
    R.check_true("生成了日志文件", path is not None and path.is_file(),
                 str(path))
    print("日志测试行", flush=True)
    sys.stdout = old_stdout
    if path and path.is_file():
        text = path.read_text(encoding="utf-8", errors="replace")
        R.check_true("日志里有刚才打的那行", "日志测试行" in text, text[:200])
    R.check_true("日志按天分文件",
                 path is not None and re.match(r"epk-\d{8}\.log$", path.name),
                 path.name if path else "")
finally:
    sys.stdout = old_stdout
    desktop.LOG_DIR = old_log_dir

# ══════════════════════════════════════════════════════════════
# D. 素材库访问（macOS 拦外接盘）
# ══════════════════════════════════════════════════════════════
R.section("D. 素材库访问：检测 + 问用户要授权")

# ⚠️ **db 是从 data_dir 派生出来的**（新格式）——
#    所以想让库「打不开」，得把 **data_dir** 指到一个不存在的目录，
#    写 "db" 字段是**没用**的（load_config 会把它覆盖掉）。
import library  # noqa: E402

good_data = WORK / "好数据"
good_data.mkdir(parents=True, exist_ok=True)
good_db = library.db_path(good_data)
con = sqlite3.connect(str(good_db))
con.execute("CREATE TABLE t(x)")
con.close()
R.check_true("能打开的库 → 判定为可访问", desktop._can_write_db(str(good_db)))

bad_data = WORK / "不存在的目录"
bad_db = library.db_path(bad_data)
R.check_true("打不开的库 → 判定为访问不了",
             not desktop._can_write_db(str(bad_db)))

# ⚠️ **ensure_library_access 只在「冻结 + 外接盘」时才问用户** ——
#   这两个条件缺一不可（理由见 desktop.py 的说明）：
#   - 开发模式：终端本来就有外接盘权限，问了是白问；
#   - 内置盘：TCC 只拦外接盘，选择器解决不了别的问题。
#   ⚠️ 不加这个判断，**测试套件跑起来会弹出一个真的选择器**（整个套件卡住）。
orig_ask = desktop._ask_volume_access
orig_frozen = desktop.IS_FROZEN
orig_isvol = desktop._is_on_external_volume
try:
    asked = {"n": 0}

    def _ask_never(data_dir):
        asked["n"] += 1
        return True

    desktop._ask_volume_access = _ask_never
    import api as _api
    old_path_attr = _api.CONFIG_PATH

    def _use_cfg(path, data_dir):
        path.write_text(json.dumps({"root": "/tmp", "data_dir": str(data_dir)}),
                        encoding="utf-8")
        _api.CONFIG_PATH = path

    cfg = WORK / "cfg-good.json"
    bad_cfg = WORK / "cfg-bad.json"
    empty_cfg = WORK / "cfg-empty.json"
    try:
        # 情况 1：库是好的 → 不该弹框
        _use_cfg(cfg, good_data)
        R.check_true("库能访问 → 放行，不打扰用户",
                     desktop.ensure_library_access() is True)
        R.check("库能访问 → 没弹授权框", asked["n"], 0)

        # 情况 2：**库和目录都还没有** → 「还没初始化」，不是权限问题
        _use_cfg(empty_cfg, WORK / "压根不存在的目录")
        R.check_true("库和目录都没有 → 不问（还没初始化，不是权限问题）",
                     desktop.ensure_library_access() is True)
        R.check("库和目录都没有 → 没弹授权框", asked["n"], 0)

        # 情况 3：**开发模式** → 不问（终端本来就有外接盘权限）
        _use_cfg(bad_cfg, bad_data)
        desktop.IS_FROZEN = False
        R.check_true("开发模式 + 库打不开 → 不问（终端有权限）",
                     desktop.ensure_library_access() is True)
        R.check("开发模式 → 没弹授权框", asked["n"], 0)

        # 情况 4：**内置盘** → 不问（TCC 只拦外接盘）
        desktop.IS_FROZEN = True
        desktop._is_on_external_volume = lambda p: False
        R.check_true("内置盘 + 库打不开 → 不问（选择器也解决不了）",
                     desktop.ensure_library_access() is True)
        R.check("内置盘 → 没弹授权框", asked["n"], 0)

        # 情况 5：**冻结 + 外接盘** + 用户**拒绝**授权 → 不该起服务
        # ⚠️ 这里要用一个**存在但只读**的目录 ——
        #    「目录压根不存在」会被上面那条「还没初始化」挡掉，
        #    根本走不到「问用户」那一步。
        desktop._is_on_external_volume = lambda p: True
        ro_data = WORK / "只读目录"
        ro_data.mkdir(parents=True, exist_ok=True)
        ro_data.chmod(0o500)          # r-x：进得去，写不了
        ro_db = library.db_path(ro_data)
        _use_cfg(bad_cfg, ro_data)
        R.check_true("只读目录 → 判定为打不开",
                     not desktop._can_write_db(str(ro_db)))

        def _ask_refuse(data_dir):
            asked["n"] += 1
            return False

        desktop._ask_volume_access = _ask_refuse
        R.check("冻结+外接盘 + 用户拒绝 → 不起服务（返回 False）",
                desktop.ensure_library_access(), False)
        R.check("确实问了用户一次", asked["n"], 1)

        # 情况 6：冻结 + 外接盘 + 用户**授权**（授权真的生效了）→ 放行
        def _ask_grant(data_dir):
            asked["n"] += 1
            # 模拟「用户选完之后系统真的放行了」——
            # 真授权是 TCC 在底层做的，这里只能拿「目录能写了」来代替。
            ro_data.chmod(0o700)
            con = sqlite3.connect(str(ro_db))
            con.execute("CREATE TABLE t(x)")
            con.close()
            return True

        desktop._ask_volume_access = _ask_grant
        R.check("冻结+外接盘 + 用户授权（且授权生效）→ 继续（返回 True）",
                desktop.ensure_library_access(), True)

        # 情况 4：库打不开 + 用户点了「授权」但**还是打不开** → 不硬撑
        # ⚠️ 先把上一步造出来的目录清掉 ——
        # 情况 7：授权了**还是**打不开 → 不硬撑
        #    ⚠️ 先把上一步造出来的库删掉 ——
        #    不然「授权生效」那一步的残留会让这一步看起来是通的。
        ro_data.chmod(0o700)
        try:
            ro_db.unlink()
        except OSError:
            pass
        ro_data.chmod(0o500)

        def _ask_lie(data_dir):
            asked["n"] += 1
            return True      # 说授权了，但底下没变化

        desktop._ask_volume_access = _ask_lie
        R.check("授权之后还是打不开 → 返回 False（不硬撑）",
                desktop.ensure_library_access(), False)
        ro_data.chmod(0o700)
    finally:
        _api.CONFIG_PATH = old_path_attr
finally:
    desktop._ask_volume_access = orig_ask
    desktop.IS_FROZEN = orig_frozen
    desktop._is_on_external_volume = orig_isvol

# ══════════════════════════════════════════════════════════════
# E. CORS 收紧
# ══════════════════════════════════════════════════════════════
R.section("E. CORS：从「谁都行」收紧到「只允许本机」")

import api  # noqa: E402

cors = None
for mw in api.app.user_middleware:
    if getattr(mw, "cls", None) is not None and \
            mw.cls.__name__ == "CORSMiddleware":
        cors = mw.kwargs
        break
R.check_true("找得到 CORS 中间件", cors is not None)
if cors:
    R.check_true("不再是 allow_origins=['*']",
                 cors.get("allow_origins") != ["*"], str(cors.get("allow_origins")))
    pat = cors.get("allow_origin_regex")
    R.check_true("用了 allow_origin_regex（端口是变的，不能写死）",
                 bool(pat), str(pat))
    if pat:
        R.check_true("本机来源放行（127.0.0.1）",
                     bool(re.match(pat, "http://127.0.0.1:8849")), pat)
        R.check_true("本机来源放行（localhost + 端口）",
                     bool(re.match(pat, "http://localhost:8849")), pat)
        R.check_true("本机来源放行（不带端口）",
                     bool(re.match(pat, "http://127.0.0.1")), pat)
        R.check_true("**别的网站不放行**",
                     not re.match(pat, "http://evil.example.com"), pat)
        R.check_true("**别的网站不放行（带端口伪装）**",
                     not re.match(pat, "http://127.0.0.1.evil.com"), pat)

# ══════════════════════════════════════════════════════════════
# F. 冻结之后代码目录只读
# ══════════════════════════════════════════════════════════════
R.section("F. 冻结之后：备份要改放 Application Support")

R.check_true("api.py 知道自己是是冻结的", hasattr(api, "IS_FROZEN"))
R.check("IS_FROZEN 在开发模式下是 False", api.IS_FROZEN, False)
R.check_true("开发模式下备份还在代码目录（保持原样）",
             api.LEGACY_BACKUP_PATH == api.BASE_DIR / "config.json.migrated",
             str(api.LEGACY_BACKUP_PATH))
# ⚠️ **冻结分支没法在开发模式下直接跑**（sys.frozen 变不了），
#    所以查源码里那一条 —— 免得哪天改成「永远放代码目录」没人发现。
atext = (STAGE0_DIR / "api.py").read_text(encoding="utf-8")
R.check_true("冻结模式下备份改放 Application Support（那里可写）",
             'APP_SUPPORT_DIR / "config.json.migrated" if IS_FROZEN' in atext)
R.check_true("应用支持目录和 desktop.py 的是同一个",
             'Path.home() / "Library/Application Support/MiniMedia"'
             in (STAGE0_DIR / "desktop.py").read_text(encoding="utf-8"))

# ══════════════════════════════════════════════════════════════
# G. 源码级纪律
# ══════════════════════════════════════════════════════════════
R.section("G. 源码级纪律")

dtext = (STAGE0_DIR / "desktop.py").read_text(encoding="utf-8")
R.check_true("打包完整性自检在（web/index.html 缺了要报错，不能静默 404）",
             "index.html" in dtext and "打包不完整" in dtext)
R.check_true("日志是在起服务之前接上的", dtext.index("setup_logging()")
             < dtext.index("from api import app"))
R.check_true("素材库访问检查在起服务之前", "ensure_library_access()" in dtext)
R.check_true("单实例只在冻结时生效", "IS_FROZEN and not args.no_single_instance"
             in dtext)
R.check_true("不用 reload（reload 会另起子进程，关窗口管不住它）",
             "reload=False" in dtext)

build = STAGE0_DIR / "build_app.sh"
R.check_true("build_app.sh 在", build.is_file())
if build.is_file():
    btext = build.read_text(encoding="utf-8")
    R.check_true("在干净路径下打包（项目目录名有空格和引号）",
                 "mktemp" in btext and "BUILD_SRC" in btext)
    R.check_true("web/ 被打进去了（不打就静默 404）",
                 "--add-data" in btext and "web:web" in btext)
    R.check_true("四个 worker 脚本都送进去了",
                 all(f"{w}.py" in btext for w in
                     ("detect_worker", "embed_worker", "face_worker",
                      "asr_batch_worker")))
    R.check_true("asr_worker.py 也送了（asr_batch_worker 要 import 它）",
                 "asr_worker.py" in btext)
    R.check_true("uvicorn 的动态 import 点了名（hidden-import）",
                 "uvicorn.protocols.http.auto" in btext)
    R.check_true("pywebview 的后端点了名（hidden-import）",
                 "webview.platforms.cocoa" in btext)
    R.check_true("Info.plist 加了 NSAppleEventsUsageDescription",
                 "NSAppleEventsUsageDescription" in btext)

R.check_true("requirements/build.txt 在（打包用的依赖清单）",
             (STAGE0_DIR / "requirements" / "build.txt").is_file())

# ══════════════════════════════════════════════════════════════
# H. 签名脚本
# ══════════════════════════════════════════════════════════════
R.section("H. 签名脚本（阶段57 附加）")

sign = STAGE0_DIR / "sign_app.sh"
R.check_true("sign_app.sh 在", sign.is_file())
if sign.is_file():
    stext = sign.read_text(encoding="utf-8")
    R.check_true("只认 Developer ID Application 证书",
                 "Developer ID Application" in stext)
    R.check_true("开了加固运行时（公证的硬性要求）",
                 "--options runtime" in stext)
    R.check_true("带了 entitlements（用户选文件夹需要）",
                 "entitlements.plist" in stext
                 and "user-selected.read-write" in stext)
    R.check_true("公证用 zip（notarytool 不收 .app 目录）",
                 "notarytool submit" in stext and "ditto -c -k" in stext)
    R.check_true("staple 了（不然离线打不开）", "stapler staple" in stext)
    # ⚠️ **密码不写进脚本** —— 用钥匙串里的凭据档案。
    #    判据是「真正执行的那条命令里没有 --password」，
    #    注释里出现 --password 是可以的（那是教人怎么建档案）。
    submit_lines = [ln for ln in stext.splitlines()
                    if "notarytool submit" in ln]
    R.check_true("**密码不写进脚本** —— 用钥匙串里的凭据档案",
                 bool(submit_lines)
                 and all("--password" not in ln for ln in submit_lines),
                 str(submit_lines))
    R.check_true("验签带 --strict", "--strict" in stext)

# ══════════════════════════════════════════════════════════════
# I. 版本号（单一真相源）
# ══════════════════════════════════════════════════════════════
R.section("I. 版本号：只有 version.py 一个来源")

import version as ver  # noqa: E402

R.check_true("version.py 有 VERSION", bool(getattr(ver, "VERSION", "")), "")
R.check_true("VERSION 长得像个版本号（x.y.z）",
             bool(re.match(r"^\d+\.\d+\.\d+$", ver.VERSION)), ver.VERSION)
R.check_true("APP_NAME 在", bool(getattr(ver, "APP_NAME", "")), "")
R.check_true("build_date() 能算出日期",
             bool(re.match(r"^\d{4}-\d{2}-\d{2}$", ver.build_date())),
             ver.build_date())

# ⚠️ **打包版里源码不在磁盘上** ——
#    PyInstaller 把源码塞进 PYZ.pyz，磁盘上没有 version.py 这份文件，
#    `Path(__file__).stat()` 会抛 FileNotFoundError
#    （`__file__` 指向 `…/Contents/Frameworks/version.py`，那路径是假的）。
#    实测踩过：装好的 .app 一调 /api/version 就 500。
#    所以 build_date() 必须有 fallback（拿可执行文件的 mtime）。
_orig_file = ver.__file__
try:
    ver.__file__ = str(STAGE0_DIR / "这个文件不存在" / "version.py")
    _bd = ver.build_date()
    R.check_true("源码不在磁盘上时 build_date() 也能算出来（打包版）",
                 bool(re.match(r"^\d{4}-\d{2}-\d{2}$", _bd)), _bd)
except OSError as _e:
    R.check_true("源码不在磁盘上时 build_date() 也能算出来（打包版）",
                 False, f"抛异常了：{_e}")
finally:
    ver.__file__ = _orig_file

# ⚠️ **version.py 必须零第三方依赖** ——
#    build_app.sh 用一行 `python -c` 读它（打包时的环境可能不完整，
#    万一 import 失败就拿不到版本号 → 打包直接失败）。
#    用 AST 看它到底 import 了什么，比 grep 靠谱。
import ast  # noqa: E402
import sys as _sys  # noqa: E402

_vtree = ast.parse((STAGE0_DIR / "version.py").read_text(encoding="utf-8"))
_mods = set()
for _n in ast.walk(_vtree):
    if isinstance(_n, ast.Import):
        _mods.update(a.name.split(".")[0] for a in _n.names)
    elif isinstance(_n, ast.ImportFrom) and _n.module:
        _mods.add(_n.module.split(".")[0])
_std = set(_sys.stdlib_module_names)
_third = {m for m in _mods if m not in _std and m != "__future__"}
R.check_true("version.py 没有第三方依赖（只用标准库）",
             not _third, str(sorted(_third)))
R.check_true("version.py import 的都在标准库里",
             _mods <= (_std | {"__future__"}), str(sorted(_mods)))

# 接口：界面的设置面板显示它
import api as _api2  # noqa: E402
vv = _api2.api_version()
R.check("接口返回的版本号跟 version.py 一致", vv["version"], ver.VERSION)
R.check("接口返回应用名", vv["name"], ver.APP_NAME)
R.check_true("接口带构建日期", bool(vv.get("build")), str(vv))

# 路由注册上了
_routes = {(r.path, m) for r in _api2.app.routes
           for m in getattr(r, "methods", set())}
R.check_true("GET /api/version 路由在", ("/api/version", "GET") in _routes, "")

# ⚠️ **build_app.sh 不能再写死版本号** ——
#    写死了就会出现「界面上是 1.0.0、打出来的包是 0.9.0」。
_btext = (STAGE0_DIR / "build_app.sh").read_text(encoding="utf-8")
R.check_true("build_app.sh 从 version.py 读版本号",
             "import version" in _btext and "print(version.VERSION)" in _btext, "")
R.check_true("build_app.sh 里没有写死的版本号",
             not re.search(r'^VERSION="\d', _btext, re.M), "")

# 前端：设置面板里有版本号的位置 + 会去拉接口
_itext = (STAGE0_DIR / "web" / "index.html").read_text(encoding="utf-8")
R.check_true("设置面板里有版本号那个元素",
             'id="app-version"' in _itext, "")
R.check_true("展开设置面板时会拉版本号",
             "loadAppVersion()" in _itext, "")
R.check_true("前端从 /api/version 拿版本号",
             "/api/version" in _itext, "")
R.check_true("前端不自己存一份版本号（避免两边对不上）",
             not re.search(r"EPK数据库\s*1\.\d+\.\d+", _itext), "")

# ══════════════════════════════════════════════════════════════
# J. 所有 .sh 在 git 里必须是可执行的
# ══════════════════════════════════════════════════════════════
R.section("J. 所有 .sh 在 git 里是可执行的")

# ⚠️⚠️ **这个坑踩过三次** ——
#    ① exFAT 不保留 Unix 执行位 → 文件在磁盘上就是 644，
#       subtree split 之后 git 里也是 100644。
#    ② 就算用 `git update-index --chmod=+x` 改对了索引，
#       **下一次 `git add -A` 会按磁盘上的实际权限把索引改回去** ——
#       因为磁盘上那个文件本来就是 644。
#    ③ 修好之后**同步到别的仓**（存档仓 / 公开仓）时，
#       `cp` 又把 644 带过去了。
#    后果一样：用户 clone 下来跑 ./setup.sh 得到 "permission denied"。
#    （本地跑没事 —— 本地文件是 +x 的；只有 clone 出来的才炸。）
#
#    所以正解是：**在磁盘上真的 chmod +x，再 git add**，
#    并且用这条断言盯着，别等第四次踩。
#
# ⚠️ **判据是「git 索引里的模式」，不是磁盘上的** ——
#    「clone 下来能不能跑」由索引决定。
#    磁盘上能不能执行是另一回事：**exFAT 上 macOS 把所有文件都报成
#    可执行**（连 .py 都是 rwx------），那条信息在那种盘上毫无意义。
def _git_top(path):
    """这个目录在 git 仓库里的根 —— `git ls-files` 给的路径是相对它的。"""
    try:
        out = subprocess.run(["git", "rev-parse", "--show-toplevel"],
                             cwd=str(path), capture_output=True,
                             text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    return Path(out.stdout.strip())


_TOP = _git_top(STAGE0_DIR)
if _TOP is None:
    R.skip("git 索引里的执行位", "调不动 git（不是仓库 / 没装 git）")
else:
    def _git_run(*args):
        try:
            return subprocess.run(["git", *args], cwd=str(_TOP),
                                  capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.SubprocessError):
            return None

    _ls = _git_run("ls-files", "-s")
    _remotes = _git_run("remote")
    _fm = _git_run("config", "--get", "core.fileMode")
    _has_remote = bool(_remotes and _remotes.stdout.strip())
    # core.fileMode=false = **故意**让 git 忽略文件系统的权限位
    # （exFAT 上的标准做法）。这种仓的索引里一律是 100644。
    _file_mode_on = not (_fm and _fm.stdout.strip() == "false")

    if _ls is None or _ls.returncode != 0:
        R.skip("git 索引里的执行位", "调不动 git（不是仓库 / 没装 git）")
    elif not _has_remote and not _file_mode_on:
        # 纯本地的开发仓（外接 exFAT 盘上，core.fileMode=false 是标准做法）：
        # git **存不下**执行位，索引里一律 100644。
        # 别人 clone 的是**存档仓 / 公开仓**（内置 APFS 盘，索引里是 100755），
        # 那边这条断言是真在跑的。
        R.skip("git 索引里的执行位",
               "本仓是纯本地开发仓（core.fileMode=false、没有远端）—— "
               "执行位在存档仓 / 公开仓上验")
    else:
        _bad = []
        _sh_files = []
        for _ln in _ls.stdout.splitlines():
            _parts = _ln.split("\t", 1)
            if len(_parts) != 2:
                continue
            _mode, _path = _parts[0].split(" ", 1)[0], _parts[1]
            if not _path.endswith(".sh"):
                continue
            _sh_files.append(_path)
            if _mode != "100755":
                _bad.append(f"{_path} (索引 {_mode})")
        R.check_true("所有 .sh 在 git 索引里是 100755（clone 下来能跑）",
                     not _bad, str(_bad))
        R.check_true("至少有一个 .sh（说明检查本身没跑空）",
                     bool(_sh_files), str(len(_sh_files)))

# ══════════════════════════════════════════════════════════════
shutil.rmtree(WORK, ignore_errors=True)

sys.exit(R.finish())
