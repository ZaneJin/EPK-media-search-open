#!/usr/bin/env python3
"""阶段7：库的数据目录（database + thumbs + library.json）。

一个「库」= 一个**自包含的数据目录**：

    <data_dir>/
    ├── library.json       库的元信息（名字、素材目录、格式版本）
    ├── mini_media.db      索引库
    ├── mini_media.db-wal
    └── thumbs/            缩略图（固定子目录）
        └── 61/6196....v1.jpg

为什么要有这个概念
------------------
用户想把附带文件放在外接盘上 —— 换电脑时插上盘就能用。
要做到这点，**配置必须跟着盘走**，所以 library.json 必须在数据目录里，
不能留在项目目录里（项目目录每台电脑各一份，插上盘也没用）。

为什么缩略图固定在 thumbs/ 子目录
--------------------------------
clear_thumbs() 会对 cache_dir 做 rglob("*.jpg") 无差别删除。
如果 cache_dir 就是用户亲手选的那个目录，一次误操作就会删掉用户自己的照片。
放在固定子目录里，最坏情况也只是删掉我们自己生成的东西。

同卷存相对路径
--------------
素材目录和数据目录在同一个卷上时，把素材目录存成**相对路径**。
这样整块盘插到任何一台电脑、挂到任何挂载点，路径都对。
跨卷才存绝对路径（那种情况需要「重新定位」，见第 2 步）。
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import time
from datetime import datetime
from pathlib import Path

# 阶段52：边车文件（相机元数据 .xml 之类）的判定跟扫描器**共用同一个真相源** ——
# 扫描器在 mini_media_db 里定，这里直接用它，别各写一份（改了一处漏一处的事故）。
from mini_media_db import is_sidecar_name

DB_FILENAME = "mini_media.db"
THUMBS_DIRNAME = "thumbs"
LIBRARY_FILENAME = "library.json"
# 阶段13 补：转写的临时音频（抽出来的 wav）。
# 放在数据目录里，位置可预测 —— 用户能自己找到、自己删。
TMP_DIRNAME = "tmp"
ASR_TMP_DIRNAME = "minimedia-asr"
LIBRARY_FORMAT_VERSION = 1

# 数据目录在项目根目录里的默认子目录名。
# ⚠️ 提到常量区来 —— is_auto_data_dir_name() 要用它，
#    而那个函数定义在下面（定义顺序不能反过来）。
DEFAULT_SUBDIR = ".素材库"

# 缩略图文件名的后缀（跟 thumbs.py 的版本号机制一致）
THUMB_GLOB = "*.jpg"


class DataDirError(Exception):
    """数据目录不可用（等于素材目录、互相包含、不可写等）。"""


# ---------- 路径工具 ----------

def default_data_dir() -> Path:
    """默认数据目录。

    为什么是 Application Support 而不是 Caches：
    macOS 会**定期清空** ~/Library/Caches/，数据库放那里会被清掉。
    缩略图放 Caches 没问题（可重建），但它们要待在一起，所以整体用
    Application Support —— 这是 macOS 规范的应用数据位置。

    ⚠️ 环境变量 **MM_DEFAULT_DATA_DIR** 可以改它（2026-12-07 加）。
    为什么要有这个：默认目录是**用户真实的数据**，
    测试要是碰了它，就会把测试数据搬进用户的库、
    还可能把用户的索引顶掉（实测踩过一次）。
    测试统一用临时目录指过来，就不会再碰用户的数据。
    """
    override = os.environ.get("MM_DEFAULT_DATA_DIR")
    if override and override.strip():
        return Path(override.strip()).expanduser()
    return Path.home() / "Library" / "Application Support" / "mini-media"


def db_path(data_dir: Path | str) -> Path:
    return Path(data_dir) / DB_FILENAME


def thumbs_dir(data_dir: Path | str) -> Path:
    return Path(data_dir) / THUMBS_DIRNAME


def tmp_dir(data_dir: Path | str) -> Path:
    """数据目录里的临时区（阶段13）。

    转写的 wav 抽出来放这儿，用完即删。
    放数据目录里而不是系统临时目录，是因为**位置要可预测** ——
    用户会问「这些文件到底在哪」，随机名的目录没法自己找。
    """
    return Path(data_dir) / TMP_DIRNAME / ASR_TMP_DIRNAME


def library_path(data_dir: Path | str) -> Path:
    return Path(data_dir) / LIBRARY_FILENAME


def _device_of(path: Path | str) -> int | None:
    """取路径所在卷的设备号。路径不存在时往上找最近的祖先。

    ⚠️ 路径可能还不存在 —— 用户选了一个还没建的新文件夹，
    或者素材目录被删了。这时候直接 stat 会失败，
    如果因此判定「跨卷」，相对路径就存不下来了，
    整块盘的可移植性就没了。所以必须往上找到存在的祖先。
    """
    p = Path(path)
    while True:
        try:
            return os.stat(p).st_dev
        except OSError:
            parent = p.parent
            if parent == p:      # 根目录的父目录还是它自己 → 到底了
                return None
            p = parent


def is_same_volume(a: Path | str, b: Path | str) -> bool:
    """两个路径是不是在同一个卷上。

    判据是 st_dev（设备号）—— 同一个卷上的所有路径 st_dev 相同。
    """
    da = _device_of(a)
    db = _device_of(b)
    if da is None or db is None:
        return False
    return da == db


def store_path(target: Path | str, base: Path | str) -> str:
    """存路径时用：同卷存相对路径，跨卷存绝对路径。

    ⚠️ 两边都要 resolve 再算 relpath。
    macOS 上 /var 是 /private/var 的符号链接，
    「未 resolve 的 /var/...」对「已 resolve 的 /private/var/...」
    算出来是 `../../../../../../var/folders/.../素材` 这种丑陋路径 ——
    虽然还能还原，但换个挂载点就彻底废了。
    """
    t = Path(target).expanduser().resolve()
    b = Path(base).expanduser().resolve()
    if is_same_volume(t, b):
        try:
            return os.path.relpath(t, b)
        except ValueError:
            pass   # 不同卷，relpath 会抛，落到下面存绝对路径
    return str(t)


def load_path(stored: str, base: Path | str) -> Path:
    """读路径时用：相对路径按 base 展开，绝对路径按 resolve 归一化。

    ⚠️ 新格式配置走这里，**绝对路径也要 resolve** ——
    归一化之后 `/var/...` 和 `/private/var/...` 是同一个字符串，
    比较目录时不会再误判成「变了」（老格式那边是「原样保留」，
    语义不同 —— 见 api.py 的 load_config() 老格式分支）。
    """
    p = Path(stored).expanduser()
    if not p.is_absolute():
        p = Path(base).expanduser() / p
    # resolve() 用非严格模式：路径不存在也能算出绝对路径。
    # 不做 resolve 的话，「..」会留在路径里，后面拼相对路径就错了。
    return p.resolve()


# ---------- 库元信息 ----------

def read_library(data_dir: Path | str) -> dict | None:
    """读数据目录里的 library.json。文件不存在或坏了返回 None。"""
    p = library_path(data_dir)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def is_auto_data_dir_name(name: str) -> bool:
    """这个名字是不是**程序自己**给数据目录起的？

    只有两个：项目模式下的「.素材库」，和默认数据目录的「mini-media」。

    ⚠️ 用它来判断「项目名是不是被写坏了」：
    存下来的 name 正好是**程序给数据目录起的那个名字**，
    而那个名字用户没选过 ——
    那就只可能是当年那个兜底逻辑写出来的，不是用户起的名。
    拿它当项目名 = 「打开项目」里所有项目都显示成同一个名字
    （实测 2026-12-07：用户的项目叫「6.1」，却显示成「.素材库」）。

    ⚠️ 故意**不**用「名字碰巧相同」来判断 ——
    用户完全可能把项目和数据目录都起名叫「我的项目」，
    那种情况下名字是对的，不该被改掉。
    """
    if not name:
        return False
    if name == DEFAULT_SUBDIR:
        return True
    try:
        return name == default_data_dir().name
    except OSError:
        return False


def default_project_name(data_dir: Path | str, root: Path | str = "") -> str:
    """项目名没给的时候用什么。

    ⚠️ **不能用数据目录的文件夹名** —— 项目模式下数据目录恒叫「.素材库」，
    拿它当项目名 = 所有项目在「打开项目」里都显示成「.素材库」，
    用户根本认不出哪个是哪个（实测 2026-12-07：项目叫「6.1」，
    换一次数据目录后显示成了「.素材库」）。

    所以兜底用**素材目录（root）的文件夹名** ——
    那才是用户给项目起名字时看到的东西（新建项目的输入框默认值也是它）。
    """
    r = Path(root).expanduser() if root else None
    if r is not None and r.name:
        return r.name
    d = Path(data_dir).expanduser()
    # 数据目录的**上级**目录（项目模式下就是素材目录）——
    # 比数据目录自己的名字有意义得多。
    return d.parent.name or d.name or "我的素材库"


def write_library(data_dir: Path | str, root: Path | str,
                  name: str = "") -> dict:
    """写 library.json。

    root 存成相对路径（如果和 data_dir 同卷）——
    这样整块盘换台电脑、换个挂载点，素材目录照样找得到。

    ⚠️ data_dir 为空时**什么都不做**。
    Path("") 是 "."，直接 mkdir + 写文件的话，
    library.json 会落到**当前工作目录**里 —— 那是个谁也想不到的地方。
    """
    if not data_dir:
        return {}
    d = Path(data_dir)
    d.mkdir(parents=True, exist_ok=True)
    lib = {
        "format_version": LIBRARY_FORMAT_VERSION,
        "name": name or default_project_name(d, root),
        "root": store_path(root, d),
        "created": datetime.now().isoformat(timespec="seconds"),
    }
    # ⚠️ 阶段52：**保留已有的抽帧档位**。
    #
    # write_library 是「重建整个文件」——
    # 以前这里只写上面四个键，于是**档位字段被抹掉了**：
    # 用户选了「密集」档，同一个项目再走一次 write_library（比如重新打开项目、
    # 迁移数据目录），档位就悄悄退回「稀疏」，而且帧集还是密集档的 ——
    # 判定和帧对不上（实测 2026-12-11）。
    old = read_library(d) or {}
    if old.get("frame_tier"):
        lib["frame_tier"] = old["frame_tier"]
    library_path(d).write_text(
        json.dumps(lib, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return lib


def sync_library(data_dir: Path | str, root: Path | str,
                 name: str = "") -> dict:
    """把 library.json 跟当前状态对齐：**保留**项目名和创建时间，只更新 root。

    ⚠️ 为什么不能用 write_library：
    write_library 是「重建整个文件」——
    name 传空就落成兜底名（以前是数据目录的文件夹名 =「.素材库」），
    created 也被重置成现在。
    而项目模式下数据目录恒叫「.素材库」，
    于是**换一次数据目录，项目名就没了**（实测 2026-12-07）。

    换数据目录不该改项目身份 —— 项目还是同一个项目，
    只是索引库换了个地方放。

    ⚠️ 顺手**自愈**已经被写坏的项目：
    存下来的 name 是「程序自己给数据目录起的那个名字」
    （项目模式下的「.素材库」、默认目录的「mini-media」）——
    那只可能是当年那个兜底逻辑写出来的，不是用户起的名字。
    这时候换成素材目录的名字（实测 2026-12-07：用户的 6.1 就被写成了「.素材库」）。
    """
    d = Path(data_dir).expanduser()
    lib = read_library(d) or {}
    if not lib:
        lib = {
            "format_version": LIBRARY_FORMAT_VERSION,
            "name": name or default_project_name(d, root),
            "created": datetime.now().isoformat(timespec="seconds"),
        }
    if name:
        lib["name"] = name
    else:
        old_name = lib.get("name") or ""
        # 存的是「程序自己给数据目录起的那个名字」→ 当年写坏的，自愈。
        # （用户真给项目起名叫「.素材库」的可能性极低，
        #    而写坏几乎必然 —— 所以这个判断是安全的。）
        if not old_name or is_auto_data_dir_name(old_name):
            lib["name"] = default_project_name(d, root)
    lib["root"] = store_path(root, d)
    d.mkdir(parents=True, exist_ok=True)
    library_path(d).write_text(
        json.dumps(lib, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return lib


def update_library(data_dir: Path | str, **fields: object) -> dict:
    """**局部**更新 library.json 里的几个字段，其它字段原样保留。

    ⚠️ 为什么不能直接用 write_library 改单个设置：
    write_library 会用传入的 name/root 重建整个文件，
    而 name 传空的话会落成目录名（项目名被抹掉）、
    created 时间戳也会被重置。
    改一个设置就把项目名冲掉，这种坑太隐蔽了。

    所以改设置一律走这个函数：读出来 → 只改要改的键 → 写回去。
    """
    d = Path(data_dir).expanduser()
    lib = read_library(d) or {}
    if not lib:
        lib = {
            "format_version": LIBRARY_FORMAT_VERSION,
            "name": default_project_name(d, d.parent),
            "root": store_path(d.parent, d),
            "created": datetime.now().isoformat(timespec="seconds"),
        }
    lib.update(fields)
    d.mkdir(parents=True, exist_ok=True)
    library_path(d).write_text(
        json.dumps(lib, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return lib


# 抽帧档位。standard = 标准，fine = 精细，dense = 密集（阶段17）。
# ⚠️ 这里只有这几档，**没有「关闭」** ——
#    关掉抽帧不是「档位」，是另一个操作（清理帧集），
#    混在一个下拉框里会让人以为「选了关闭就会删掉已有的帧」。
#
# ⚠️ dense（密集）是给**空镜判定**用的：
#    标准档对 15 秒以下的片子只给 2 帧，「有人的帧占比」只能取 0/0.5/1，
#    20% 阈值形同虚设（阶段15 文档 3.4）。密集档基本每秒一帧、最少 6 帧。
FRAME_TIERS = ("standard", "fine", "dense")
DEFAULT_FRAME_TIER = "standard"


def read_frame_tier(data_dir: Path | str) -> str:
    """读项目的抽帧档位。读不到或不认识就返回默认档。"""
    lib = read_library(data_dir) or {}
    tier = lib.get("frame_tier") or DEFAULT_FRAME_TIER
    return tier if tier in FRAME_TIERS else DEFAULT_FRAME_TIER


def write_frame_tier(data_dir: Path | str, tier: str) -> str:
    """写项目的抽帧档位。返回真正写进去的档位。"""
    if tier not in FRAME_TIERS:
        tier = DEFAULT_FRAME_TIER
    update_library(data_dir, frame_tier=tier)
    return tier


# ---------- 边界防御 ----------
def check_data_dir(data_dir: Path | str, root: Path | str = "",
                   allow_inside: bool = False) -> None:
    """检查数据目录能不能用。不行就抛 DataDirError（带明确原因）。

    这是**必须**有的防御，不是可选的：
    - 数据目录 == 素材目录 → 扫描时会把整个素材目录跳掉，扫不到任何东西
    - 数据目录在素材目录里面 → 缩略图会被扫描进素材库（**项目模式下允许**）
    - 数据目录包含素材目录 → 扫描时会绕进自己的数据目录
    - 素材目录在数据目录里面 → 素材会被当成「附带文件」对待

    allow_inside=True 是**项目模式**（阶段8）：
    数据目录就放在项目内部（<项目>/.素材库/），这样删项目文件夹 = 删干净，
    索引和缩略图跟着项目走。
    这个模式安全的前提是**扫描时跳过数据目录** ——
    mini_media_db.scan() 的 skip_dirs 参数就是干这个的。
    少了这一步，几万个缩略图会被当成素材扫进库里。
    """
    d = Path(data_dir).expanduser().resolve()
    if not root:
        return

    r = Path(root).expanduser().resolve()

    if d == r:
        raise DataDirError(
            "数据目录不能和素材目录是同一个文件夹 —— "
            "扫描时会把这个目录整个跳过，扫不到任何素材。"
        )

    # 用 is_relative_to 判断包含关系（Python 3.9+）
    def _under(child: Path, parent: Path) -> bool:
        try:
            child.relative_to(parent)
            return True
        except ValueError:
            return False

    if _under(d, r) and not allow_inside:
        raise DataDirError(
            f"数据目录不能放在素材目录里面（{r}）—— "
            "缩略图会被当成素材扫进去。"
        )
    if _under(r, d):
        raise DataDirError(
            f"素材目录不能放在数据目录里面（{d}）—— "
            "扫描素材时会绕进数据目录。"
        )


def check_writable(data_dir: Path | str) -> None:
    """检查数据目录可不可写。"""
    d = Path(data_dir).expanduser()
    parent = d if d.exists() else d.parent
    if not parent.is_dir():
        raise DataDirError(f"上级目录不存在：{parent}")
    if not os.access(parent, os.W_OK):
        raise DataDirError(f"没有写入权限：{parent}")


# ---------- 迁移 ----------

def _checkpoint(db: Path) -> None:
    """把 WAL 里的数据落盘，并截断 WAL 文件。

    为什么迁移前要做：
    WAL 里可能有还没写回主库的数据。只搬 .db 文件的话，那部分数据就丢了。
    checkpoint 之后主库文件是完整的，WAL 可以扔掉 —— 迁移就只搬一个文件，
    不用管「.db + .db-wal + .db-shm 三个文件要对齐」的麻烦。
    """
    if not db.exists():
        return
    try:
        con = sqlite3.connect(str(db), timeout=30)
        try:
            con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            con.close()
    except sqlite3.Error:
        # checkpoint 失败不该阻断迁移 —— WAL 模式本身可能没开，
        # 或者库正在被别的进程用着。后面搬文件时会一起搬 .db-wal。
        pass


def _move_file(src: Path, dst: Path) -> None:
    """搬一个文件。同卷用 rename（原子、瞬时），跨卷用复制+校验+删源。

    ⚠️ 源文件**可能已经不在了**（2026-12-07 实测）：
    exFAT 上每个文件旁边还有一个 `._xxx` 资源叉文件（AppleDouble）。
    搬主文件时 macOS 会**顺带把 `._` 文件一起搬走**（或者删掉），
    于是我们预先列好的文件清单里那些 `._` 条目就失效了 ——
    再去搬它们就报 "No such file or directory"，
    整个迁移失败（实测：用户点「恢复默认」报错）。

    所以：源文件不见了就**跳过**（它已经跟着主文件走了），
    不当错误。
    """
    if not src.exists():
        return
    dst.parent.mkdir(parents=True, exist_ok=True)
    if is_same_volume(src, dst.parent):
        os.replace(src, dst)
        return

    # 跨卷：先复制，校验大小一致，再删源。
    # 顺序不能反 —— 先删后复制，中途失败就两头都没了。
    shutil.copy2(src, dst)
    if dst.stat().st_size != src.stat().st_size:
        dst.unlink(missing_ok=True)
        raise DataDirError(f"复制后大小不一致，已回滚：{src.name}")
    src.unlink()


def _move_dir(src: Path, dst: Path) -> tuple[int, int]:
    """把一个目录**合并**到另一个目录，返回 (文件数, 字节数)。

    ⚠️ 阶段26 修的坑：以前目标目录已存在时两种走法都不对 ——
      - 同卷：`shutil.move(src, dst)` 在 dst 已存在时会把 src **搬进 dst 里面**
        （变成 dst/thumbs/thumbs），/api/preview 按老路径找 → 缩略图全都读不到；
      - 跨卷：`copytree` 不能覆盖已存在的目录，所以先 `rmtree(dst)`
        → 目标里已有的东西被删掉（可能正是用户仅剩的那份）。
    现在改成**逐个文件搬**：同名文件覆盖（缩略图按 sha256 命名，同名即同内容），
    目标里多出来的文件保留，源目录搬空后删掉。
    """
    if not src.exists():
        return (0, 0)
    files = [f for f in src.rglob("*") if f.is_file()]
    n = len(files)
    total = sum(f.stat().st_size for f in files)
    same = is_same_volume(src, dst.parent)
    for f in files:
        # ⚠️ 源文件可能已经不在了（exFAT 的 `._` 资源叉文件会跟着主文件一起走）——
        #    跳过就行，不当错误（见 _move_file 的说明）。
        if not f.exists():
            continue
        target = dst / f.relative_to(src)
        target.parent.mkdir(parents=True, exist_ok=True)
        if same:
            os.replace(f, target)          # 同名就覆盖
            continue
        # 跨卷：先复制，校验大小一致，再删源。顺序不能反。
        shutil.copy2(f, target)
        if target.stat().st_size != f.stat().st_size:
            target.unlink(missing_ok=True)
            raise DataDirError(f"复制后大小不一致，已回滚：{f.name}")
        f.unlink()
    # 源目录里剩下的空壳也清掉
    shutil.rmtree(src, ignore_errors=True)
    return (n, total)


def migrate_to_data_dir(old_db: Path | str,
                        old_cache: Path | str,
                        new_data_dir: Path | str,
                        move_thumbs: bool = True,
                        old_data_dir: Path | str = "") -> dict:
    """把数据库和缩略图搬到新的数据目录。

    返回迁移报告：
      {"db_moved": bool, "thumbs_moved": bool, "thumbs_skipped": bool,
       "thumb_files": int, "thumb_bytes": int, "data_dir": str,
       "rest_moved": int, "rest_bytes": int}

    move_thumbs=False 表示缩略图留在原处（在新目录重新生成）。
    为什么要有这个选项：缩略图是纯派生物，跨卷搬运几千个小文件很慢，
    而且 exFAT 上每个文件占 1MB 分配块 —— 有时「重新生成」反而更快。

    old_data_dir: 旧的数据目录（项目模式下库、缩略图、帧集都在里面）。
    给了就把**其余**的东西（帧集 frames/、tmp/、library.json）也搬过去 ——
    不搬的话换完数据目录，「看画面」的帧集就全丢了（2026-12-07 实测踩过）。
    """
    new_dir = Path(new_data_dir).expanduser().resolve()
    old_db_p = Path(old_db).expanduser()
    old_cache_p = Path(old_cache).expanduser()

    new_dir.mkdir(parents=True, exist_ok=True)
    report = {
        "data_dir": str(new_dir),
        "db_moved": False,
        "thumbs_moved": False,
        "thumbs_skipped": False,
        "thumb_files": 0,
        "thumb_bytes": 0,
        "rest_moved": 0,
        "rest_bytes": 0,
        "db_backup": "",
    }

    target_db = db_path(new_dir)

    # 0. 目标位置**已经有库** → 先备份，绝不静默覆盖
    #
    # ⚠️ 实测踩过（2026-12-07）：一次失败的迁移把库搬走了、配置没跟上，
    #    用户再点一次「恢复默认」时，源位置只剩一个 1 字节的空壳 ——
    #    覆盖过去就等于把用户真正的索引（159 KB）冲掉了。
    #    现在：目标位置有**有内容的**库（> 4 KB）就先改名备份一份，
    #    报告里写清楚备份在哪 —— 用户的索引不会被静默销毁。
    if (target_db.exists() and old_db_p.exists()
            and target_db.resolve() != old_db_p.resolve()
            and target_db.stat().st_size > 4096):
        backup = target_db.with_name(
            target_db.name + ".bak-" + time.strftime("%Y%m%d-%H%M%S"))
        os.replace(target_db, backup)
        report["db_backup"] = str(backup)

    # 1. 缩略图
    target_thumbs = thumbs_dir(new_dir)
    if move_thumbs and old_cache_p.exists():
        if old_cache_p.resolve() != target_thumbs.resolve():
            n, total = _move_dir(old_cache_p, target_thumbs)
            report["thumbs_moved"] = True
            report["thumb_files"] = n
            report["thumb_bytes"] = total
    elif old_cache_p.exists():
        report["thumbs_skipped"] = True

    # 2. 数据目录里**其余**的东西（frames/ 帧集、tmp/、library.json）
    #
    # ⚠️ 阶段26 补：以前只搬「库 + 缩略图」，**帧集留在原地** ——
    #    换完数据目录，「看画面」的三个任务（检测 / 向量 / 人脸）
    #    全部读不到帧了（帧集 zip 的路径是相对数据目录存的）。
    #    所以这里把剩下的东西一起搬走。
    if old_data_dir:
        n, total = _move_data_dir_rest(old_data_dir, new_dir)
        report["rest_moved"] = n
        report["rest_bytes"] = total

    # 3. 数据库 —— **最后搬**
    #
    # ⚠️ 为什么放最后：前面两步（缩略图、帧集）失败的话，
    #    库还在原地、配置也还没改 —— 程序照常能用（最多少几张缩略图）。
    #    反过来（库先搬）的话，搬缩略图失败就变成「配置指着空地方」，
    #    用户打开程序看到的是**空的素材库**（实测 2026-12-07）。
    if old_db_p.exists() and old_db_p.resolve() != target_db.resolve():
        _checkpoint(old_db_p)
        _move_file(old_db_p, target_db)
        # WAL / SHM 是副产物，搬过去也没用（主库已经 checkpoint 过了）
        for suffix in ("-wal", "-shm"):
            old_db_p.with_name(old_db_p.name + suffix).unlink(missing_ok=True)
        report["db_moved"] = True

    return report


def _move_data_dir_rest(old_dir: Path | str, new_dir: Path | str) -> tuple[int, int]:
    """把数据目录里「除库和缩略图以外」的东西搬到新数据目录。

    搬的是：帧集目录（frames/）、临时目录（tmp/）、library.json 等。

    ⚠️ **帧集必须一起搬**（2026-12-07 实测踩过）：
    帧集 zip 的路径在 frame_sets 表里是**相对数据目录**存的
    （`frames/xx/yy.zip`）。只搬库和缩略图的话，换完数据目录
    那些 zip 就留在旧地方了 —— 数据库里的路径全指不到东西，
    「看画面」的检测 / 向量 / 人脸全部失效。

    搬完如果旧目录空了，就把它删掉 ——
    不然素材目录里会剩一个空壳（里面残留的 library.json
    会被扫描器当成素材收进库！实测踩过）。
    """
    src = Path(old_dir).expanduser()
    dst = Path(new_dir).expanduser()
    if not src.is_dir():
        return (0, 0)
    skip = {db_path(src).name, thumbs_dir(src).name}
    n = 0
    total = 0
    for item in sorted(src.iterdir()):
        if item.name in skip or item.name.startswith("."):
            continue
        try:
            if item.is_dir():
                a, b = _move_dir(item, dst / item.name)
            else:
                size = item.stat().st_size
                _move_file(item, dst / item.name)
                a, b = 1, size
            n += a
            total += b
        except (OSError, DataDirError):
            # 搬不动就留在原地 —— 总比整个迁移失败好。
            continue
    # 旧目录空了就删掉（避免留下空壳被扫描器收进库）
    _cleanup_old_data_dir(src)
    return (n, total)


def _cleanup_old_data_dir(src: Path) -> None:
    """旧数据目录搬空之后清理掉：删掉残留的 `._` 资源叉文件，再删目录。

    ⚠️ exFAT 上每个文件旁边都有一个 `._xxx`（AppleDouble 资源叉）。
    搬主文件时 macOS 会把它一起带走，**有时候没带走** ——
    旧目录里就剩下一堆 `._` 垃圾（实测：搬 7 张缩略图，
    旧目录里留下 7 MB 的 `._` 文件）。

    这些 `._` 文件：
    - 主文件已经不在了 → 是纯垃圾，删掉；
    - 主文件还在（比如搬不动的） → 留着（它是那个文件的资源叉，删了会丢信息）。

    删完还是空的 → 把整个旧目录删掉（不然素材目录里留个空壳，
    里面残留的 library.json 会被扫描器当成素材收进库）。
    """
    try:
        for f in list(src.rglob("._*")):
            base = f.with_name(f.name[2:])       # 去掉 "._" 前缀 = 主文件
            if base.exists():
                continue                        # 主文件还在，别动
            try:
                f.unlink()
            except OSError:
                pass
        # 搬空了的空目录也清掉
        for d in sorted((p for p in src.rglob("*") if p.is_dir()),
                        key=lambda p: len(p.parts), reverse=True):
            try:
                if not any(d.iterdir()):
                    d.rmdir()
            except OSError:
                pass
        if not any(src.iterdir()):
            src.rmdir()
    except OSError:
        pass


def plan_data_dir_move(old_data_dir: Path | str,
                       new_data_dir: Path | str) -> dict:
    """换数据目录时「要搬多少」的报告（给前端弹确认框用）。

    ⚠️ 为什么要有这个（2026-12-07 用户提的）：
    换数据目录会把索引库 + 缩略图 + **帧集**一起搬走 ——
    真库实测 1212 个帧集 / 2.4 GB，搬到内置盘要好几分钟，
    内置盘空间不够的话搬一半就失败。
    所以搬之前先告诉用户「要搬多少、目标盘还剩多少」，
    **由用户自己决定**要不要搬。

    返回：
      {"data_dir", "db_bytes", "thumb_files", "thumb_bytes",
       "frame_files", "frame_bytes", "total_bytes", "free_bytes"}
    """
    u = usage(old_data_dir) if old_data_dir else {}
    db_bytes = int(u.get("db_bytes") or 0)
    thumb_files = int(u.get("thumb_files") or 0)
    thumb_bytes = int(u.get("thumb_bytes") or 0)
    frame_files = int(u.get("frame_files") or 0)
    frame_bytes = int(u.get("frame_bytes") or 0)
    free_bytes: int | None = None
    try:
        p = Path(new_data_dir).expanduser()
        while not p.exists() and p.parent != p:
            p = p.parent
        free_bytes = int(shutil.disk_usage(str(p)).free)
    except OSError:
        free_bytes = None
    return {
        "data_dir": str(Path(new_data_dir).expanduser()),
        "db_bytes": db_bytes,
        "thumb_files": thumb_files,
        "thumb_bytes": thumb_bytes,
        "frame_files": frame_files,
        "frame_bytes": frame_bytes,
        "total_bytes": db_bytes + thumb_bytes + frame_bytes,
        "free_bytes": free_bytes,
    }


def usage(data_dir: Path | str) -> dict:
    """数据目录的占用情况（给 UI 显示）。

    data_dir 为空串时表示「还没设置数据目录」（老格式）——
    这时只报告老格式里的 db 和缩略图在哪，不报新位置。
    """
    d = Path(data_dir) if data_dir else None
    thumbs = thumbs_dir(d) if d else None
    thumb_files = 0
    thumb_bytes = 0
    if thumbs is not None and thumbs.is_dir():
        for f in thumbs.rglob(THUMB_GLOB):
            # 阶段52：跳过 `._` 伴生文件。
            #
            # ⚠️ exFAT/macOS 上每个 jpg 旁边都跟着一个 `._xxx.jpg`，
            #    它**也匹配 *.jpg**，所以老代码把 248 张真缩略图
            #    数成了 496 张（实测 2026-12-11，新项目）。
            if f.name.startswith("._"):
                continue
            thumb_files += 1
            thumb_bytes += f.stat().st_size
    db = db_path(d) if d else None
    # 阶段26 补：帧集（frames/）的个数和占用。
    #
    # 为什么要报：换数据目录时**帧集也跟着搬**（不搬「看画面」就没帧用了），
    # 真库实测 1212 个帧集 / 2.4 GB —— 用户点「恢复默认」之前
    # 得先知道要搬多少过去（内置盘空间够不够）。
    frames = Path(d) / "frames" if d else None
    frame_files = 0
    frame_bytes = 0
    if frames is not None and frames.is_dir():
        for f in frames.rglob("*.zip"):
            # 阶段52：跳过 `._` 伴生文件（它的后缀也是 .zip）。
            if f.name.startswith("._"):
                continue
            frame_files += 1
            try:
                frame_bytes += f.stat().st_size
            except OSError:
                pass
    # 阶段13 补：转写的临时音频目录。
    #
    # 放在数据目录里（tmp/minimedia-asr/），所以这里能直接报出来 ——
    # 用户问「这些文件到底在哪、怎么清掉」时，答案就在设置面板上。
    #
    # ⚠️ 正常情况下这里应该是空的（转写完就删）：
    #    只有进程被强杀才会留下残留。
    #    每次开跑会先清空（见 asr_pipeline._clear_stale_temp），
    #    所以最多留一个文件。
    #
    # ⚠️ **转写任务正在跑的时候，这里会有一个 wav**（当前正在处理的那个）。
    #    那不是残留，是正常的 —— 所以前端只在**任务没在跑**时才提示用户。
    temp = tmp_dir(d) if d else None
    temp_files = 0
    temp_bytes = 0
    if temp is not None and temp.is_dir():
        for f in temp.rglob("*"):
            # 阶段52：`._` 伴生文件不算「残留」——
            # 前端看到「有 N 个残留」才提示用户清理，一个伴生文件不该惊动他。
            if f.name.startswith("._"):
                continue
            if f.is_file():
                temp_files += 1
                try:
                    temp_bytes += f.stat().st_size
                except OSError:
                    pass
    return {
        "data_dir": str(d) if d else "",
        "db_path": str(db) if db else "",
        "db_bytes": db.stat().st_size if db and db.exists() else 0,
        "thumbs_path": str(thumbs) if thumbs else "",
        "thumb_files": thumb_files,
        "thumb_bytes": thumb_bytes,
        # 阶段26 补：帧集的个数和占用（换数据目录时会一起搬）。
        "frame_files": frame_files,
        "frame_bytes": frame_bytes,
        # 阶段13 补：转写临时音频的位置和占用。
        "temp_path": str(temp) if temp else "",
        "temp_files": temp_files,
        "temp_bytes": temp_bytes,
        "library_exists": bool(d and library_path(d).exists()),
    }


# ---------- 阶段8：项目（一个项目 = 一个数据目录） ----------


def default_data_dir_for(root: Path | str) -> Path:
    """给一个项目根目录，推荐的数据目录位置。

    默认放在项目内部（<项目>/.素材库/），这样删项目文件夹 = 删干净，
    索引和缩略图跟着项目走。
    """
    return Path(root).expanduser() / DEFAULT_SUBDIR


# ---------- 阶段26：数据目录该落在哪儿 ----------

# 数据目录里**我们自己的**那些东西。判断「这个文件夹里有没有素材」时，
# 这些不算 —— 它们本来就是数据目录自己放的。
OWN_DATA_NAMES = frozenset({DB_FILENAME, LIBRARY_FILENAME, "people.json", "jobs.db"})

# 数据目录里我们自己放的子目录，及其里面**应有的**文件类型。
#
# ⚠️ 要看文件类型，不能只看名字：用户自己的素材子文件夹也可能叫 frames，
#    里面装的是 .mp4 —— 那不是我们的数据目录，是素材
#    （放过去的话扫描会跳过它，那些素材就搜不到了）。
OWN_DATA_DIRS = {
    # ".tmp" 是我们自己的**半成品**（抽帧 / 缩略图都是先写临时文件再改名）。
    # 不认它的话，一次中断的抽帧会留下 `xxx.v2.std.zip.tmp`，
    # 于是 frames/ 不再被认成数据目录（实测 2026-12-11，旧项目就有一个）。
    THUMBS_DIRNAME: (".jpg", ".tmp"),
    "frames": (".zip", ".tmp"),
    TMP_DIRNAME: (".wav", ".mp3"),
    # 参考照片：阶段21 起我们自己往里放（按人物分的子目录）。
    "people_refs": (".jpg", ".jpeg", ".png", ".webp"),
}


def _is_own_data_dir(path: Path) -> bool:
    """这个目录是不是我们自己的数据子目录（thumbs/ / frames/ / tmp/ / people_refs/）。"""
    exts = OWN_DATA_DIRS.get(path.name)
    if exts is None:
        return False
    for f in path.rglob("*"):
        # 阶段52：跳过 AppleDouble 伴生文件（._xxx）。
        #
        # ⚠️ macOS/exFAT 上每个文件旁边都会多出一个 `._` 伴生文件，
        #    而 `Path("._00").suffix == ""`（**没有扩展名**）——
        #    所以老代码会把它们当成「不该出现在 thumbs/ 里的文件」，
        #    于是 `_is_own_data_dir(thumbs)` 永远返回 False，
        #    结果用户**没法把自己的 .素材库 重新选成数据目录**（实测 2026-12-11）。
        if f.name.startswith("._"):
            continue
        if f.is_file() and f.suffix.lower() not in exts:
            return False
    return True


def material_files_in(folder: Path | str, limit: int = 5) -> list[str]:
    """这个文件夹里有没有「素材」（会被扫描器收进库的文件）。

    扫描器收**所有非隐藏文件**（不按扩展名过滤），只跳过**相机元数据边车文件**
    （.xml / .xmp / .aae，见 mini_media_db.SIDECAR_EXTS）—— 所以这里也这么判。

    ⚠️ 只在**第一层**认「我们自己的东西」（mini_media.db / library.json /
    people.json / thumbs/ / frames/ / tmp/ / people_refs/）——
    再往下的同名目录可能是用户自己的素材。

    返回找到的前几个文件名（最多 limit 个）—— 用来在报错里举例。
    """
    f = Path(folder).expanduser()
    if not f.is_dir():
        return []
    found: list[str] = []
    for item in sorted(f.iterdir()):
        # 隐藏的东西（.DS_Store、._xxx、.素材库 本身）不算素材
        if item.name.startswith("."):
            continue
        if item.is_dir():
            if _is_own_data_dir(item):
                continue          # 我们自己的 thumbs/ frames/ tmp/ people_refs/
            for sub in sorted(item.rglob("*")):
                if sub.is_file() and not sub.name.startswith("."):
                    # 阶段52：边车文件（.xml）不算素材 —— 跟扫描器一个规矩。
                    if is_sidecar_name(sub.name):
                        continue
                    found.append(str(sub.relative_to(f)))
                    if len(found) >= limit:
                        return found
            continue
        if item.name in OWN_DATA_NAMES:
            continue              # mini_media.db / library.json / people.json
        if item.name.startswith(DB_FILENAME):
            # 阶段52：库文件自己的伴生文件（-wal / -shm / .bak-时间戳）也是我们的。
            #
            # ⚠️ 不认它们的话，用户选了「已经用过的数据目录」会被拒：
            #    「这个文件夹里有 1 个素材（比如 mini_media.db.bak-20261207-200640）」。
            continue
        if item.name.endswith(".stop"):
            continue              # 任务的停止标记
        if is_sidecar_name(item.name):
            continue              # 阶段52：相机元数据（.xml）不是素材
        found.append(item.name)
        if len(found) >= limit:
            return found
    return found


def resolve_data_dir_target(chosen: Path | str, root: Path | str,
                            subdir: str = DEFAULT_SUBDIR) -> tuple[Path, str]:
    """决定数据目录最终落在哪儿。返回 (最终路径, 给用户看的一句话)。

    阶段26 的三条规则（用户定的）：

    1. 选中的**就是素材目录本身** → 用「素材目录里的 <subdir> 子目录」
       （= 项目模式）。扫描会跳过那个子目录，所以是安全的。
       以前这里直接报错「不能和素材目录是同一个文件夹」——
       结果用户点完「恢复默认」就再也迁不回来了（实测 2026-12-07）。
    2. 选中的**在素材目录里面** → 允许，但里面**有素材**就拒绝：
       数据目录会被整个跳过，里面的素材就搜不到了。
    3. 选中的**在素材目录外面** → 直接用（跟以前一样）。

    规则 1、2 都要靠扫描跳过数据目录才安全 —— 那件事由
    jobs._skip_dirs_for(cfg) 按配置里的 data_dir 保证。
    """
    d = Path(chosen).expanduser().resolve()
    r = Path(root).expanduser().resolve()

    if d == r:
        target = r / subdir
        return target, (
            f"数据目录放在素材目录里的「{subdir}」子目录：{target}。"
            f"扫描时会跳过这个子目录，不会把它当成素材。"
        )

    try:
        d.relative_to(r)
    except ValueError:
        pass  # 不在素材目录里面 → 规则 3
    else:
        bad = material_files_in(d)
        if bad:
            raise DataDirError(
                f"这个文件夹里有 {len(bad)} 个素材（比如 {bad[0]}）—— "
                f"数据目录放进去的话，扫描会跳过整个文件夹，这些素材就搜不到了。"
                f"换一个空文件夹，或者直接选素材文件夹本身"
                f"（程序会自动用里面的「{subdir}」子目录）。"
            )
        return d, ""

    # 数据目录是素材目录的上级 → 扫描素材时会绕进数据目录，不行。
    try:
        r.relative_to(d)
    except ValueError:
        pass
    else:
        raise DataDirError(
            f"数据目录不能是素材目录的上级文件夹（{d}）—— "
            f"扫描素材时会绕进数据目录。"
        )
    return d, ""


def is_library_dir(path: Path | str) -> bool:
    """这个目录是不是一个素材库的数据目录（有 library.json）。"""
    return library_path(path).exists()


def guess_data_dir(chosen: Path | str) -> str:
    """用户选错目录时的猜测。

    典型错误：选了项目根目录，而不是里面的 .素材库/。
    这时候提示「你是不是想选 <父目录>/.素材库/」比只说「不是数据目录」有用得多。
    """
    p = Path(chosen).expanduser()
    guess = p / DEFAULT_SUBDIR
    if library_path(guess).exists():
        return str(guess.resolve())
    return ""


def project_info(data_dir: Path | str, name: str = "",
                 root: Path | str = "") -> dict:
    """项目的完整信息（给 UI 显示）。

    root 参数不给的话，从 library.json 里读（相对路径按数据目录解析）。
    """
    d = Path(data_dir).expanduser().resolve()
    lib = read_library(d) or {}
    if not root:
        stored = lib.get("root") or ""
        root = load_path(stored, d) if stored else ""
    if not name:
        # ⚠️ 兜底用**素材目录**的名字，不是数据目录的 ——
        #    数据目录在项目模式下恒叫「.素材库」，
        #    拿它当项目名 = 所有项目都显示成「.素材库」。
        stored_name = lib.get("name") or ""
        # 存下来的名字是「程序自己给数据目录起的那个名字」→ 当年写坏的，
        # 当成「没名字」，用素材目录的名字顶上（实测 2026-12-07：6.1）。
        if not stored_name or is_auto_data_dir_name(stored_name):
            stored_name = default_project_name(d, root)
        name = stored_name
    u = usage(d)
    return {
        "name": name,
        "root": str(root),
        "data_dir": str(d),
        "db_path": u["db_path"],
        "db_bytes": u["db_bytes"],
        "thumb_files": u["thumb_files"],
        "thumb_bytes": u["thumb_bytes"],
        "created": lib.get("created", ""),
    }
