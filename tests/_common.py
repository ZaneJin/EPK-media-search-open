#!/usr/bin/env python3
"""测试公共设施。

所有测试脚本共用这里的：
  - 路径（项目根、stage0、素材目录、临时目录）
  - 断言助手（check / check_true）
  - ffmpeg 造测试素材

设计原则：**测试不依赖调用者的工作目录**。
之前所有脚本都写死 `sys.path.insert(0, os.getcwd())`，
意思是要先 cd 到 stage0 才能跑 —— 换个目录就 ModuleNotFoundError。
这里改成从 __file__ 推导，任何地方都能跑。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

# ---------- 路径 ----------
# tests/ 的上一级就是仓库根 —— 代码、项目根、venv 都在这一层。
TESTS_DIR = Path(__file__).resolve().parent
STAGE0_DIR = TESTS_DIR.parent
# ⚠️ 公开仓里**代码就在仓库根**，所以项目根 = 仓库根 = STAGE0_DIR。
#    （不是它的上级 —— 那样 venv 会落到仓库外面去。）
PROJECT_DIR = STAGE0_DIR

# 让「import mini_media_db」能工作。
# ⚠️ 必须用 STAGE0_DIR 的绝对路径，不能用 os.getcwd() ——
#    python3 -I 会把 cwd 从 sys.path 里踢掉，
#    而且测试本来就不该依赖「你在哪个目录敲的命令」。
if str(STAGE0_DIR) not in sys.path:
    sys.path.insert(0, str(STAGE0_DIR))


# ---------- 素材目录 ----------
# 「测试图片」是**项目的同级目录**，不是子目录。
# （早期 README 里写成 AI/测试图片 是错的，路径对不上。）
REAL_IMAGE_DIR = PROJECT_DIR / "测试图片"

# 视频素材放在项目外面（1.2GB，不适合塞进项目）。
# 找不到就跳过相关测试 —— 不该因为「没装测试素材」就整个套件失败。
#
# ⚠️ 路径是相对于 PROJECT_DIR 推导的，**不是写死的绝对路径**：
#   PROJECT_DIR = 项目根目录（公开仓里就是这个仓的根）
#   素材默认在 PROJECT_DIR.parent / "测试视频素材" / "手机素材"，
#   也可以用环境变量 MM_REAL_VIDEO_DIR 指到别处。
# 找不到就跳过 —— 不该因为「没装测试素材」就整个套件失败。
REAL_VIDEO_DIR = Path(os.environ.get(
    "MM_REAL_VIDEO_DIR",
    str(PROJECT_DIR.parent / "测试视频素材" / "手机素材"),
))

# 所有测试的临时文件都放这儿，测完统一清。
# 用系统临时目录而不是项目里 —— 免得测试残留物混进 git。
TMP_ROOT = Path(tempfile.gettempdir()) / "mini-media-tests"


# ---------- 纯标准库检查 ----------

def top_level_imports(fname: str) -> set[str]:
    """一个模块**顶层** import 了哪些模块名（只看模块顶层，不看函数里）。"""
    import ast
    path = STAGE0_DIR / fname
    tree = ast.parse(path.read_text(encoding="utf-8"))
    mods: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            mods.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            mods.add(node.module.split(".")[0])
    return mods


def third_party_imports(fname: str, _seen: set[str] | None = None) -> set[str]:
    """这个模块（**连同它顶层 import 的本地模块**）有没有第三方依赖。

    阶段52：以前只查一层，而且是「不是标准库就算第三方」——
    于是本地模块（``transcript`` / ``vision`` 这些同目录的纯标准库模块）
    一律算「第三方」，测试逼着代码不许 import 同目录的模块。

    ⚠️ 但这条纪律真正要防的是**第三方依赖漏进核心层**
    （PIL / numpy / torch 那些）——
    本地模块只要**自己**也纯标准库，就不违反纪律。

    所以现在**递归**查：本地模块 → 再查它的顶层 import，
    一路查到底。核心层 import 派生数据层（比如 thumbs → PIL）照样会被抓出来。
    """
    seen = _seen if _seen is not None else set()
    stem = fname[:-3] if fname.endswith(".py") else fname
    if stem in seen:
        return set()
    seen.add(stem)
    local = {p.stem for p in STAGE0_DIR.glob("*.py")}
    mods = top_level_imports(fname)
    third = mods - set(sys.stdlib_module_names) - local - {"__future__"}
    for name in sorted(mods & local):
        third |= third_party_imports(name + ".py", seen)
    return third


# ---------- 断言 ----------

class Report:
    """收集断言结果，最后统一汇报。

    为什么不用 pytest：
    这个项目没有测试依赖（PEP 668 挡住系统 pip install），
    脚本化 + 零依赖是最省事的做法。
    """

    def __init__(self, title: str) -> None:
        self.title = title
        self.passes: list[str] = []
        self.fails: list[str] = []
        self.skips: list[str] = []

    def check(self, name: str, got, want) -> None:
        if got == want:
            self.passes.append(name)
            print(f"  ✓ {name}: {got!r}")
        else:
            self.fails.append(f"{name}: got={got!r} want={want!r}")
            print(f"  ✗ {name}: got={got!r} want={want!r}")

    def check_true(self, name: str, cond, detail: str = "") -> None:
        if cond:
            self.passes.append(name)
            print(f"  ✓ {name}")
        else:
            self.fails.append(f"{name}: {detail}")
            print(f"  ✗ {name}: {detail}")

    def skip(self, name: str, why: str) -> None:
        self.skips.append(f"{name}: {why}")
        print(f"  ○ 跳过 {name} —— {why}")

    def section(self, title: str) -> None:
        print(f"\n[{title}]")

    def finish(self) -> int:
        """打印汇总。返回进程退出码（0 = 通过）。"""
        print("\n" + "=" * 60)
        print(f"{self.title}：通过 {len(self.passes)} 项，"
              f"失败 {len(self.fails)} 项，跳过 {len(self.skips)} 项")
        if self.fails:
            print("\n失败明细：")
            for f in self.fails:
                print(f"  - {f}")
            return 1
        print("全部通过 ✅")
        return 0


# ---------- 模型目录在不在 ----------

APP_SUPPORT_DIR = Path.home() / "Library/Application Support/MiniMedia"
CONFIG_PATH = APP_SUPPORT_DIR / "config.json"

# 三个视觉/语音模型各自的「环境变量名 → 配置字段名 → 默认子目录」
MODEL_SLOTS = {
    "yoloe": ("MINIMEDIA_YOLOE_DIR", "model_yoloe", "yoloe26-l-seg"),
    "siglip": ("MINIMEDIA_SIGLIP_DIR", "model_siglip", "siglip"),
    "face": ("MINIMEDIA_FACE_DIR", "model_face", "insightface/buffalo_l"),
    "asr": ("MINIMEDIA_ASR_DIR", "model_asr", "whisper-large-v3-turbo"),
    "vad": ("MINIMEDIA_VAD_DIR", "model_vad", "silero-vad"),
}


def model_dir(slot: str) -> Path | None:
    """模型目录在哪儿；**不在就返回 None**。

    查找顺序跟 worker 一致：
    环境变量 → 配置文件（界面上「设置」里填的） → 内置盘 models 目录。

    ⚠️ **为什么需要这个**：
    模型权重 2.8 GB，**不会跟着仓库走**，CI 上更没有。
    所以「要模型才能跑」的断言，在模型不在时必须**跳过**，
    不能失败 —— 否则一上来就是红的，没人知道是环境问题还是代码坏了。
    """
    env_var, config_field, default_rel = MODEL_SLOTS[slot]
    env = os.environ.get(env_var, "").strip()
    if env:
        return Path(env).expanduser()
    try:
        cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        val = str(cfg.get(config_field) or "").strip()
        if val:
            return Path(val).expanduser()
    except (OSError, ValueError):
        pass
    return APP_SUPPORT_DIR / "models" / default_rel


def model_available(slot: str) -> bool:
    """模型目录在不在（存在才算在）。"""
    d = model_dir(slot)
    return d is not None and d.is_dir()


# ---------- 跑子进程 ----------

def venv_python() -> str:
    """项目 venv 里的 python。找不到就退回当前解释器。"""
    candidate = PROJECT_DIR / ".venv" / "bin" / "python"
    if candidate.is_file():
        return str(candidate)
    return sys.executable


def stage0_python() -> str:
    """stage0 同级 venv 里的 python（跟 venv_python 一样，保留语义清晰）。"""
    return venv_python()


# ---------- 造素材 ----------

def ffmpeg_bin() -> str:
    """找 ffmpeg。找不到返回空串。"""
    return shutil.which("ffmpeg") or ""


def make_test_videos(dest: Path, only: list[str] | None = None) -> list[str]:
    """用 ffmpeg 造一批不同编码的视频。返回生成的文件名列表。

    覆盖的是「真实世界会遇到、但自己不一定有的」那些格式：
    ProRes（剪辑中间产物）、10-bit（Sony/Panasonic）、VFR（很多手机）、
    4K（性能上限）、MPEG-4（很老的设备）、无音轨、120fps（运动相机）、灰度。

    ⚠️ 造 4K + ProRes 很吃 CPU 和磁盘（全套约 13MB，10 秒左右）。
       only=[...] 可以只造指定的几个。
    """
    dest.mkdir(parents=True, exist_ok=True)
    v = "testsrc2=size=640x360:rate=25:duration=3"
    recipes: dict[str, list[str]] = {
        # H.264 —— 最常见，Android / 老相机
        "h264.mp4": ["-c:v", "libx264", "-pix_fmt", "yuv420p"],
        # HEVC —— iPhone
        "hevc.mp4": ["-c:v", "libx265", "-pix_fmt", "yuv420p", "-tag:v", "hvc1"],
        # ProRes —— 剪辑中间产物，文件巨大
        "prores.mov": ["-c:v", "prores_ks", "-profile:v", "3"],
        # 10-bit —— Sony / Panasonic 相机
        "tenbit.mp4": ["-c:v", "libx265", "-pix_fmt", "yuv420p10le",
                       "-tag:v", "hvc1"],
        # MPEG-4 Part 2 —— 很老的设备
        "mpeg4.avi": ["-c:v", "mpeg4"],
        # 无音轨 —— 有些相机视频没声音
        "silent.mp4": ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-an"],
        # 灰度 —— 罕见但存在
        "gray.mp4": ["-f", "lavfi", "-i",
                     "testsrc2=size=320x240:rate=25:duration=2",
                     "-vf", "format=gray", "-c:v", "libx264",
                     "-pix_fmt", "yuv420p"],
        # 120fps —— 运动相机
        "highfps.mp4": ["-f", "lavfi", "-i",
                        "testsrc2=size=640x360:rate=120:duration=2",
                        "-c:v", "libx264", "-pix_fmt", "yuv420p"],
        # VFR 可变帧率 —— 很多手机
        "vfr.mp4": ["-vf", "setpts='if(eq(N,0),0,TB*0.5)'",
                    "-fps_mode", "vfr"],
        # 4K —— 性能压力测试
        "fourk.mp4": ["-f", "lavfi", "-i",
                      "testsrc2=size=3840x2160:rate=30:duration=2",
                      "-c:v", "libx264", "-pix_fmt", "yuv420p"],
    }
    if only:
        recipes = {k: v for k, v in recipes.items()
                   if Path(k).stem in only or k in only}

    made: list[str] = []
    for name, args in recipes.items():
        out = dest / name
        cmd = ["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", v,
               *args, str(out)]
        # 有些 ffmpeg 编译没带 libx265/prores —— 造不出来就跳过，不算失败。
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode == 0 and out.is_file():
            made.append(name)
        else:
            err = (proc.stderr or "").strip().splitlines()
            print(f"    ⚠️ 造不出 {name}：{err[-1] if err else '未知原因'}")
    return made


def make_real_photos(dest: Path, limit: int = 0) -> list[str]:
    """从「测试图片」复制真实照片过来。返回文件名列表。"""
    if not REAL_IMAGE_DIR.is_dir():
        return []
    names = sorted(f for f in os.listdir(REAL_IMAGE_DIR)
                   if f.lower().endswith((".jpg", ".jpeg", ".png", ".heic"))
                   and not f.startswith("._"))
    if limit:
        names = names[:limit]
    dest.mkdir(parents=True, exist_ok=True)
    for name in names:
        shutil.copy2(REAL_IMAGE_DIR / name, dest / name)
    return names


def make_real_videos(dest: Path, limit: int = 0,
                     ext: str = ".mov") -> list[str]:
    """从真实视频素材目录复制视频过来。返回文件名列表。"""
    if not REAL_VIDEO_DIR.is_dir():
        return []
    names = sorted(f for f in os.listdir(REAL_VIDEO_DIR)
                   if f.lower().endswith(ext) and not f.startswith("._"))
    if limit:
        names = names[:limit]
    dest.mkdir(parents=True, exist_ok=True)
    for name in names:
        try:
            shutil.copy2(REAL_VIDEO_DIR / name, dest / name)
        except OSError:
            pass
    return names


def make_broken_video(dest: Path, name: str = "broken.mp4") -> str:
    """造一个「扩展名是视频但内容不是」的文件。

    用来测抽帧失败时前端的表现。
    """
    dest.mkdir(parents=True, exist_ok=True)
    path = dest / name
    path.write_bytes(b"NOT-A-REAL-VIDEO" * 100)
    return name


def write_config(path: Path, root: Path, db: Path, cache_dir: Path) -> Path:
    """写一个测试用的 config.json。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "root": str(root),
        "db": str(db),
        "cache_dir": str(cache_dir),
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    return path
