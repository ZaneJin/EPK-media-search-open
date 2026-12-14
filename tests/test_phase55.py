#!/usr/bin/env python3
"""阶段55：配置文件搬出代码目录（打包前置）。

跑法：
    python3 -I tests/test_phase55.py

背景：
配置文件原来放在**代码目录**里（stage0/config.json）。
打包成 .app 之后代码目录是只读的（而且会被新版本覆盖），
用户改配置会直接失败 —— 打包这一步走不下去。

配置是「设置」，该待在 Application Support 里。

⚠️ 搬的时候有个**真坑**：相对路径的基准是「配置文件所在目录」。
旧配置里的相对路径是相对 stage0/ 解析的；搬到新位置后基准变了，
同一个相对路径会指向**另一个地方** —— 用户的库会「凭空消失」。
所以搬之前必须按**旧目录**把相对路径展开成绝对路径。

测什么：
  A. 迁移：相对路径按旧基准展开
  B. 迁移：新位置已有配置 → 不覆盖
  C. 迁移：MM_CONFIG 指定了别处 → 不搬（测试和用户显式指定都不该被动）
  D. 迁移：旧文件是坏 JSON → 不崩、不生成新文件
  E. 迁移：旧文件不存在 → 什么都不做
  F. 迁移：旧文件不删，改名成 .migrated 留着
  G. 新位置：默认在 Application Support，不在代码目录
  H. 写配置：目录不存在时自动建
  I. 相对路径基准：新位置读相对路径 → 相对**新目录**解析

⚠️ 这个文件 import api（需要 fastapi），只能用项目 venv 里的 python 跑。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
STAGE0_DIR = TESTS_DIR.parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
if str(STAGE0_DIR) not in sys.path:
    sys.path.insert(0, str(STAGE0_DIR))

from _common import Report  # noqa: E402

R = Report("阶段55 配置文件搬出代码目录")

WORK = Path(tempfile.mkdtemp(prefix="mm-p55-"))

# ⚠️ 必须在 import api 之前设好 MM_CONFIG ——
#    否则 api 一 import 就可能去搬**用户真实的** stage0/config.json。
os.environ["MM_CONFIG"] = str(WORK / "test-config.json")

import api  # noqa: E402


def _fresh(tag: str) -> tuple[Path, Path, Path]:
    """造一个干净的现场：返回 (临时根, 旧代码目录, 新配置目录)。"""
    tmp = Path(tempfile.mkdtemp(prefix=f"mm-p55-{tag}-"))
    stage = tmp / "stage0"
    stage.mkdir(parents=True, exist_ok=True)
    app = tmp / "AppSupport"
    return tmp, stage, app


def _migrate(tag: str, legacy_body: str, *, app_exists: bool = False,
             app_body: str | None = None, with_mm_config: bool = False) -> tuple:
    """摆好现场 → 跑迁移 → 返回现场和结果。

    ⚠️ 跑完必须把 api 的全局变量还原 ——
    这个进程里后面还要测别的东西，不能让路径停在临时目录上。
    """
    tmp, stage, app = _fresh(tag)
    legacy = stage / "config.json"
    legacy.write_text(legacy_body, encoding="utf-8")

    if app_exists:
        app.mkdir(parents=True, exist_ok=True)
        (app / "config.json").write_text(app_body or "{}", encoding="utf-8")

    old_cfg = api.CONFIG_PATH
    old_legacy = api.LEGACY_CONFIG_PATH
    old_backup = api.LEGACY_BACKUP_PATH
    old_env = os.environ.get("MM_CONFIG")
    api.CONFIG_PATH = app / "config.json"
    api.LEGACY_CONFIG_PATH = legacy
    # ⚠️ 备份路径也要改 —— 否则迁移会把备份写到**真实项目**的目录里去。
    api.LEGACY_BACKUP_PATH = stage / "config.json.migrated"
    if with_mm_config:
        os.environ["MM_CONFIG"] = str(app / "elsewhere.json")
    else:
        os.environ.pop("MM_CONFIG", None)

    try:
        api._migrate_legacy_config()
    finally:
        api.CONFIG_PATH = old_cfg
        api.LEGACY_CONFIG_PATH = old_legacy
        api.LEGACY_BACKUP_PATH = old_backup
        if old_env is None:
            os.environ.pop("MM_CONFIG", None)
        else:
            os.environ["MM_CONFIG"] = old_env

    return tmp, stage, app, legacy


# ── A. 相对路径按旧基准展开 ─────────────────────────────────
R.section("A. 迁移：相对路径按旧目录展开成绝对路径")
tmp, stage, app, legacy = _migrate(
    "a", json.dumps({"root": "素材", "data_dir": "素材/.素材库"}, ensure_ascii=False))
new_cfg = json.loads((app / "config.json").read_text(encoding="utf-8"))
R.check_true("新配置生成了", (app / "config.json").is_file())
# 旧基准 = 旧的 stage0 目录
R.check("root 按旧目录展开", new_cfg["root"], str((stage / "素材").resolve()))
R.check("data_dir 按旧目录展开", new_cfg["data_dir"],
        str((stage / "素材" / ".素材库").resolve()))
R.check_true("展开后是绝对路径", Path(new_cfg["root"]).is_absolute())

# ── B. 新位置已有配置 → 不覆盖 ───────────────────────────────
R.section("B. 新位置已有配置 → 不覆盖")
tmp, stage, app, legacy = _migrate(
    "b", json.dumps({"root": "/OLD", "data_dir": "/OLD/.素材库"}),
    app_exists=True, app_body=json.dumps({"root": "/NEW", "data_dir": "/NEW/.素材库"}))
kept = json.loads((app / "config.json").read_text(encoding="utf-8"))
R.check("用户在新位置改过的配置没被覆盖", kept["root"], "/NEW")
R.check_true("旧文件保留（没搬）", legacy.exists())

# ── C. MM_CONFIG 指定了别处 → 不搬 ──────────────────────────
R.section("C. MM_CONFIG 指定了别处 → 不搬")
tmp, stage, app, legacy = _migrate(
    "c", json.dumps({"root": "/OLD", "data_dir": "/OLD/.素材库"}), with_mm_config=True)
R.check_true("没有生成新配置", not (app / "config.json").exists())
R.check_true("旧文件保留", legacy.exists())

# ── D. 坏 JSON → 不崩 ───────────────────────────────────────
R.section("D. 旧配置是坏 JSON → 不崩、不生成新文件")
tmp, stage, app, legacy = _migrate("d", "{ 这不是 json")
R.check_true("没有生成新配置", not (app / "config.json").exists())
R.check_true("旧文件保留", legacy.exists())

# ── E. 旧文件不存在 → 什么都不做 ────────────────────────────
R.section("E. 旧配置不存在 → 什么都不做")
tmp, stage, app = _fresh("e")
old_cfg = api.CONFIG_PATH
old_legacy = api.LEGACY_CONFIG_PATH
api.CONFIG_PATH = app / "config.json"
api.LEGACY_CONFIG_PATH = stage / "config.json"
try:
    api._migrate_legacy_config()
finally:
    api.CONFIG_PATH = old_cfg
    api.LEGACY_CONFIG_PATH = old_legacy
R.check_true("没有生成新配置", not (app / "config.json").exists())

# ── F. 旧文件不删，改名成 .migrated ─────────────────────────
R.section("F. 旧文件不删 —— 改名成 .migrated 留着")
tmp, stage, app, legacy = _migrate(
    "f", json.dumps({"root": "/OLD", "data_dir": "/OLD/.素材库"}))
R.check_true("旧路径上已经没有 config.json", not legacy.exists())
R.check_true("备份文件在（.json.migrated）", (stage / "config.json.migrated").is_file())
backup = json.loads((stage / "config.json.migrated").read_text(encoding="utf-8"))
R.check("备份内容跟原来一样", backup["root"], "/OLD")

# ── G. 默认位置在 Application Support ───────────────────────
R.section("G. 默认位置在 Application Support，不在代码目录")
R.check_true("默认配置在 Application Support 里",
              "Application Support" in str(api.APP_SUPPORT_DIR))
R.check_true("默认配置不在代码目录里",
              api.APP_SUPPORT_DIR not in api.BASE_DIR.parents
              and api.APP_SUPPORT_DIR != api.BASE_DIR)
# ⚠️ 必须和「数据目录」分开 —— 配置是设置，数据目录会被用户搬走。
R.check_true("配置目录 ≠ 数据目录",
              str(api.APP_SUPPORT_DIR) != str(api.library.default_data_dir()))

# ── H. 写配置时目录不存在 → 自动建 ──────────────────────────
R.section("H. 写配置：目录不存在时自动建")
tmp = Path(tempfile.mkdtemp(prefix="mm-p55-h-"))
old_cfg = api.CONFIG_PATH
api.CONFIG_PATH = tmp / "不存在的目录" / "config.json"
try:
    api.save_config(root="/R", data_dir="/D")
    R.check_true("配置写成功了", api.CONFIG_PATH.is_file())
    R.check_true("目录自动建了", api.CONFIG_PATH.parent.is_dir())
    got = json.loads(api.CONFIG_PATH.read_text(encoding="utf-8"))
    R.check("写进去的内容对", got["root"], "/R")
    # 老格式也要能写（不然切数据目录的老路径会挂）
    api.save_config_legacy(root="/R", db="/DB", cache_dir="/C")
    got2 = json.loads(api.CONFIG_PATH.read_text(encoding="utf-8"))
    R.check("老格式也写进去了 db", got2["db"], "/DB")
    R.check("老格式也写进去了 cache_dir", got2["cache_dir"], "/C")
finally:
    api.CONFIG_PATH = old_cfg

# ── I. 相对路径基准 = 配置文件所在目录 ───────────────────────
R.section("I. 相对路径的基准是配置文件所在目录")
tmp = Path(tempfile.mkdtemp(prefix="mm-p55-i-"))
cfg_dir = tmp / "cfg"
cfg_dir.mkdir()
(cfg_dir / "config.json").write_text(
    json.dumps({"root": "素材", "data_dir": "素材/.素材库"}, ensure_ascii=False),
    encoding="utf-8")
old_cfg = api.CONFIG_PATH
api.CONFIG_PATH = cfg_dir / "config.json"
try:
    cfg = api.load_config()
    R.check("相对路径按新目录解析", cfg["root"], str((cfg_dir / "素材").resolve()))
finally:
    api.CONFIG_PATH = old_cfg

# ── J. 新位置被删 → 从备份恢复 ─────────────────────────────
R.section("J. 新位置的配置被删 → 从 .migrated 备份自动恢复")
tmp, stage, app = _fresh("j")
legacy = stage / "config.json"
backup = stage / "config.json.migrated"
body = json.dumps({"root": "/OLD", "data_dir": "/OLD/.素材库"}, ensure_ascii=False)
legacy.write_text(body, encoding="utf-8")

old_cfg = api.CONFIG_PATH
old_legacy = api.LEGACY_CONFIG_PATH
old_backup = api.LEGACY_BACKUP_PATH
api.CONFIG_PATH = app / "config.json"
api.LEGACY_CONFIG_PATH = legacy
api.LEGACY_BACKUP_PATH = backup
# ⚠️ 标记不用单独重定向 —— 它是从 CONFIG_PATH 派生的，
#    CONFIG_PATH 一改，标记自动跟着走。
#    （以前它是个独立的全局变量，测试改了 CONFIG_PATH 却忘了改标记，
#      标记就写到**真实的** Application Support 里 —— 同一个形状的事故。）
os.environ.pop("MM_CONFIG", None)
try:
    # 第一步：正常迁移 → 旧文件改名成 .migrated
    api._migrate_legacy_config()
    R.check_true("迁移成功", (app / "config.json").is_file())
    R.check_true("旧文件改名成 .migrated", backup.is_file())
    R.check_true("旧路径上不再有 config.json", not legacy.exists())
    R.check_true("写了「迁移已完成」标记",
                 api._migrated_marker_path().is_file())

    # 第二步：模拟用户（或清理工具）把新位置的文件删了
    (app / "config.json").unlink()
    R.check_true("新位置的配置确实没了", not (app / "config.json").exists())

    # 第三步：再跑一次迁移 → 应该从备份恢复
    api._migrate_legacy_config()
    R.check_true("配置自动恢复了", (app / "config.json").is_file())
    restored = json.loads((app / "config.json").read_text(encoding="utf-8"))
    R.check("恢复出来的内容对", restored["root"], "/OLD")
finally:
    api.CONFIG_PATH = old_cfg
    api.LEGACY_CONFIG_PATH = old_legacy
    api.LEGACY_BACKUP_PATH = old_backup

# ── J2. 没有迁移标记 → 不该恢复（陈旧备份不能塞给新用户） ────
R.section("J2. 没有「迁移标记」→ 不恢复（陈旧备份不该塞给全新用户）")
tmp, stage, app = _fresh("j2")
# 只放一个陈旧的 .migrated 备份，没有标记
backup = stage / "config.json.migrated"
backup.write_text(json.dumps({"root": "/陈旧", "data_dir": "/陈旧/.素材库"},
                             ensure_ascii=False), encoding="utf-8")

old_cfg = api.CONFIG_PATH
old_legacy = api.LEGACY_CONFIG_PATH
old_backup = api.LEGACY_BACKUP_PATH
api.CONFIG_PATH = app / "config.json"
api.LEGACY_CONFIG_PATH = stage / "config.json"      # 不存在
api.LEGACY_BACKUP_PATH = backup
# 标记不存在（app 目录是空的）
os.environ.pop("MM_CONFIG", None)
try:
    api._migrate_legacy_config()
    R.check_true("没有生成新配置", not (app / "config.json").exists())
    R.check_true("陈旧的备份原样留着", backup.is_file())
finally:
    api.CONFIG_PATH = old_cfg
    api.LEGACY_CONFIG_PATH = old_legacy
    api.LEGACY_BACKUP_PATH = old_backup

# ── K. 写配置时先备份上一份 ────────────────────────────────
R.section("K. 写配置时先备份上一份（写错了能改回来）")
tmp = Path(tempfile.mkdtemp(prefix="mm-p55-k-"))
old_cfg = api.CONFIG_PATH
api.CONFIG_PATH = tmp / "config.json"
try:
    api.save_config(root="/FIRST", data_dir="/FIRST/.素材库")
    R.check_true("第一次写成功了", api.CONFIG_PATH.is_file())
    R.check_true("第一次写没有备份（本来就没有上一份）",
                 not (tmp / "config.json.bak").exists())
    api.save_config(root="/SECOND", data_dir="/SECOND/.素材库")
    R.check_true("第二次写之前备份了上一份", (tmp / "config.json.bak").exists())
    backup = json.loads((tmp / "config.json.bak").read_text(encoding="utf-8"))
    R.check("备份里是**上一份**的内容", backup["root"], "/FIRST")
    current = json.loads(api.CONFIG_PATH.read_text(encoding="utf-8"))
    R.check("当前文件是新内容", current["root"], "/SECOND")
finally:
    api.CONFIG_PATH = old_cfg

# ── L. 测试模式不许写用户真实配置 ──────────────────────────
R.section("L. 测试模式不许写用户真实配置")
R.check_true("当前是测试模式（MM_CONFIG 有值）", api.IS_TEST_MODE)

# ⚠️⚠️ **这个测试绝对不能碰用户的真实配置** ——
#    以前它写死了两件事：
#      1. 断言「用户真实配置一定存在」
#      2. 断言失败时从 except 里读它的内容
#    在新装的机器 / CI runner 上那个文件压根不存在 → FileNotFoundError
#    → 套件崩 → **finally 里的还原不执行** → 用户真实配置被冲掉。
#    （实测踩过：把 root 冲成了 /KEEP-ME。）
#    所以现在：**只读不写**。原来没有 → 断言「还是没被创建出来」；
#    原来有 → 断言「内容一个字没变」。
_real_existed = api.REAL_CONFIG_PATH.is_file()
_real_before = (api.REAL_CONFIG_PATH.read_bytes() if _real_existed else None)
old_cfg = api.CONFIG_PATH
api.CONFIG_PATH = api.REAL_CONFIG_PATH      # ← 模拟「测试忘了改回来」
try:
    api.save_config(root="/R", data_dir="/D")
    R.check_true("❌ 守卫没拦住 —— 用户真实配置会被冲掉", False,
                 "save_config 竟然写成功了")
except RuntimeError as e:
    R.check_true("守卫生效（直接报错）", "不允许写" in str(e))
    if _real_existed:
        R.check_true("真实配置没被动", api.REAL_CONFIG_PATH.is_file())
        kept = json.loads(api.REAL_CONFIG_PATH.read_text(encoding="utf-8"))
        R.check_true("真实配置的内容没变", kept["root"] != "/R")
        R.check("真实配置的内容一个字没动", kept.get("root"),
                json.loads(_real_before.decode("utf-8")).get("root"))
    else:
        # 本来就没有 → 守卫之后也还是不能有
        R.check_true("真实配置没被创建出来", not api.REAL_CONFIG_PATH.exists())
finally:
    api.CONFIG_PATH = old_cfg
    # 兜底：万一上面哪一步真的写了，把原样还回去
    try:
        if _real_before is None:
            api.REAL_CONFIG_PATH.unlink(missing_ok=True)
        else:
            api.REAL_CONFIG_PATH.write_bytes(_real_before)
    except OSError:
        pass

# ── M. 老格式的相对路径也按配置文件目录解析 ─────────────────
R.section("M. 老格式（root + db + cache_dir）的相对路径基准与新格式一致")
tmp = Path(tempfile.mkdtemp(prefix="mm-p55-m-"))
cfg_dir = tmp / "cfg"
cfg_dir.mkdir()
(cfg_dir / "config.json").write_text(json.dumps({
    "root": "素材", "db": "库/x.db", "cache_dir": "缓存",
}, ensure_ascii=False), encoding="utf-8")
old_cfg = api.CONFIG_PATH
api.CONFIG_PATH = cfg_dir / "config.json"
try:
    cfg = api.load_config()
    R.check("老格式的 root 按配置目录解析", cfg["root"], str((cfg_dir / "素材").resolve()))
    R.check("老格式的 db 按配置目录解析", cfg["db"], str((cfg_dir / "库" / "x.db").resolve()))
    R.check("老格式的 cache_dir 按配置目录解析",
            cfg["cache_dir"], str((cfg_dir / "缓存").resolve()))
    R.check_true("老格式的 data_dir 仍是空串（不指向共享默认目录）",
                 cfg["data_dir"] == "")
finally:
    api.CONFIG_PATH = old_cfg

# ═══ 55.4：模型目录 ═══════════════════════════════════════

# ── N. 模型目录：存 / 读 / 应用到环境变量 ───────────────────
R.section("N. 模型目录：存进配置 → 读回来 → 写进环境变量")
tmp = Path(tempfile.mkdtemp(prefix="mm-p55-n-"))
model_a = tmp / "模型A"
model_a.mkdir()
(model_a / "open_clip_config.json").write_text("{}", encoding="utf-8")
model_b = tmp / "模型B"
model_b.mkdir()

old_cfg = api.CONFIG_PATH
api.CONFIG_PATH = tmp / "config.json"
try:
    cfg = api.load_config()
    # 三个字段默认是空串（不是 None —— load_config 有好几条早退路径）
    for field, _e, _l, _b in api.MODEL_DIR_FIELDS:
        R.check(f"{field} 默认是空串", cfg.get(field), "")

    # 写进去
    api.save_config(cfg["root"], cfg["data_dir"],
                    model_dirs={"model_siglip": str(model_a),
                                "model_yoloe": "", "model_face": ""})
    cfg2 = api.load_config()
    R.check("SigLIP 路径写进去了", cfg2["model_siglip"], str(model_a.resolve()))
    R.check("YOLOE 是空串（没配）", cfg2["model_yoloe"], "")
    R.check("InsightFace 是空串（没配）", cfg2["model_face"], "")

    # 应用到环境变量
    for field, env, _l, _b in api.MODEL_DIR_FIELDS:
        os.environ.pop(env, None)
    api.apply_model_dirs(cfg2)
    R.check("MINIMEDIA_SIGLIP_DIR 设上了",
            os.environ.get("MINIMEDIA_SIGLIP_DIR"), str(model_a.resolve()))
    R.check("没配的不设环境变量",
            os.environ.get("MINIMEDIA_YOLOE_DIR"), None)

    # ⚠️ 清掉配置里的值 → 环境变量也要跟着清
    #    （不然 worker 会拿着旧路径继续跑，用户以为已经改了）
    api.save_config(cfg["root"], cfg["data_dir"],
                    model_dirs={"model_siglip": "", "model_yoloe": "",
                                "model_face": ""})
    cfg3 = api.load_config()
    api.apply_model_dirs(cfg3)
    R.check("清掉配置后环境变量也清了",
            os.environ.get("MINIMEDIA_SIGLIP_DIR"), None)
finally:
    api.CONFIG_PATH = old_cfg
    for field, env, _l, _b in api.MODEL_DIR_FIELDS:
        os.environ.pop(env, None)
        # ⚠️ 连「我们自己设过」的标记也要清 —— 不然下一段测试会以为
        #    这个环境变量是我们设的（清配置时就会被 pop 掉）。
        api._SELF_SET_ENV.discard(env)

# ── N2. 用户自己 export 的环境变量，不能被我们删掉 ────────────
R.section("N2. 用户自己 export 的环境变量 → 我们不能删")
tmp = Path(tempfile.mkdtemp(prefix="mm-p55-n2-"))
model_c = tmp / "模型C"
model_c.mkdir()
old_cfg = api.CONFIG_PATH
api.CONFIG_PATH = tmp / "config.json"
try:
    # 模拟「用户在 .zshrc 里 export MINIMEDIA_SIGLIP_DIR=...」
    os.environ["MINIMEDIA_SIGLIP_DIR"] = str(model_c)
    api._SELF_SET_ENV.discard("MINIMEDIA_SIGLIP_DIR")   # 不是我们设的

    # 配置里**没配** → apply 之后用户的 export 还在
    cfg = api.load_config()
    api.apply_model_dirs(cfg)
    R.check("用户自己 export 的环境变量还在",
            os.environ.get("MINIMEDIA_SIGLIP_DIR"), str(model_c))

    # ⚠️ 但如果配置里**配了**别的路径 → 以配置为准（配置是界面上的显式设置）
    api.save_config(cfg["root"], cfg["data_dir"],
                    model_dirs={"model_siglip": str(model_a),
                                "model_yoloe": "", "model_face": ""})
    api.apply_model_dirs(api.load_config())
    R.check("配置里配了就以配置为准",
            os.environ.get("MINIMEDIA_SIGLIP_DIR"), str(model_a.resolve()))

    # 清掉配置 → 这次是我们设的，该清掉
    api.save_config(cfg["root"], cfg["data_dir"],
                    model_dirs={"model_siglip": "", "model_yoloe": "",
                                "model_face": ""})
    api.apply_model_dirs(api.load_config())
    R.check("清掉配置 → 我们设的环境变量被清掉",
            os.environ.get("MINIMEDIA_SIGLIP_DIR"), None)

    # ⚠️ 但如果用户**本来就** export 过一个值，
    #    清掉我们设的之后要把**原来的那个还回去** ——
    #    不然用户 export 的路径就凭空丢了。
    #    （模拟：把「用户原本的值」登记进 _ORIGINAL_ENV）
    api._ORIGINAL_ENV["MINIMEDIA_SIGLIP_DIR"] = "/用户原本export的路径"
    api.save_config(cfg["root"], cfg["data_dir"],
                    model_dirs={"model_siglip": str(model_a),
                                "model_yoloe": "", "model_face": ""})
    api.apply_model_dirs(api.load_config())
    R.check("配上之后用的是配置的路径",
            os.environ.get("MINIMEDIA_SIGLIP_DIR"), str(model_a.resolve()))
    api.save_config(cfg["root"], cfg["data_dir"],
                    model_dirs={"model_siglip": "", "model_yoloe": "",
                                "model_face": ""})
    api.apply_model_dirs(api.load_config())
    R.check("清掉配置 → 用户原本 export 的值还回来了",
            os.environ.get("MINIMEDIA_SIGLIP_DIR"), "/用户原本export的路径")
finally:
    api.CONFIG_PATH = old_cfg
    api._ORIGINAL_ENV.pop("MINIMEDIA_SIGLIP_DIR", None)
    for field, env, _l, _b in api.MODEL_DIR_FIELDS:
        os.environ.pop(env, None)
        api._SELF_SET_ENV.discard(env)

# ── O. 改 root / 换数据目录时，模型路径不能被抹掉 ────────────
R.section("O. 改 root / 换数据目录时，模型路径不能被抹掉")
tmp = Path(tempfile.mkdtemp(prefix="mm-p55-o-"))
m_dir = tmp / "模型"
m_dir.mkdir()
old_cfg = api.CONFIG_PATH
api.CONFIG_PATH = tmp / "config.json"
try:
    cfg = api.load_config()
    api.save_config(cfg["root"], cfg["data_dir"],
                    model_dirs={"model_siglip": str(m_dir),
                                "model_yoloe": "", "model_face": ""})
    # 模拟「换个素材目录」—— 不传 model_dirs
    api.save_config("/新的素材目录", cfg["data_dir"])
    after = api.load_config()
    R.check("换素材目录后模型路径还在", after["model_siglip"], str(m_dir.resolve()))
    R.check("root 确实换了", after["root"], "/新的素材目录")

    # 老的 save_config_legacy 也要保留
    api.save_config_legacy(after["root"], "/db", "/cache")
    after2 = api.load_config()
    R.check("老格式也保留模型路径", after2["model_siglip"], str(m_dir.resolve()))
finally:
    api.CONFIG_PATH = old_cfg

# ── P. 子进程能继承到模型路径 ───────────────────────────────
R.section("P. worker（子进程）能继承到模型路径")
import subprocess
tmp = Path(tempfile.mkdtemp(prefix="mm-p55-p-"))
m_dir = tmp / "模型"
m_dir.mkdir()
old_cfg = api.CONFIG_PATH
api.CONFIG_PATH = tmp / "config.json"
try:
    cfg = api.load_config()
    api.save_config(cfg["root"], cfg["data_dir"],
                    model_dirs={"model_siglip": str(m_dir),
                                "model_yoloe": "", "model_face": ""})
    api.apply_model_dirs(api.load_config())
    # 起一个子进程，看它继承到什么 —— 这就是 worker 拿模型路径的机制
    out = subprocess.run(
        [sys.executable, "-c", "import os; print(os.environ.get('MINIMEDIA_SIGLIP_DIR') or '')"],
        capture_output=True, text=True)
    R.check("子进程继承到了模型路径", out.stdout.strip(), str(m_dir.resolve()))
finally:
    api.CONFIG_PATH = old_cfg
    for field, env, _l, _b in api.MODEL_DIR_FIELDS:
        os.environ.pop(env, None)

# ── Q. 模型按板块分组（阶段55 补充小修改） ──────────────────
R.section("Q. 模型目录按板块分组：看画面 3 个 / 搜台词 2 个")
# ⚠️ 用户原话：
#    「只需要在『看画面』界面的『设置』板块有就可以，
#      切换到『搜台词』界面，不需要有『看画面』界面的模型目录」
#    「『搜台词』界面…如果有，需要在『搜台词』界面的『设置』板块，
#      增加一个…一样的『模型目录』」
# 所以两个板块各有各的模型，界面上按板块分开显示。
R.check("看画面的三个模型",
        api.MODEL_DIRS_BY_BOARD["vision"],
        ["model_yoloe", "model_face", "model_siglip"])
R.check("搜台词的两个模型",
        api.MODEL_DIRS_BY_BOARD["dialogue"],
        ["model_asr", "model_vad"])
R.check("两个板块的模型不重叠",
        sorted(set(api.MODEL_DIRS_BY_BOARD["vision"])
               & set(api.MODEL_DIRS_BY_BOARD["dialogue"])),
        [])
R.check("五个模型都有环境变量",
        sorted(f for f, _e, _l, _b in api.MODEL_DIR_FIELDS),
        ["model_asr", "model_face", "model_siglip", "model_vad", "model_yoloe"])
# ⚠️ 顺序也是用户指定的（空镜 → 人脸 → 向量）
R.check("看画面的显示顺序是 空镜 → 人脸 → 向量",
        [l for f, _e, l, _b in api.MODEL_DIR_FIELDS if _b == "vision"],
        ["空镜检测（YOLOE）", "人脸识别（InsightFace）", "视觉向量（SigLIP）"])

# ── R. 搜台词那两个模型：存 → 读 → 应用到环境变量 ────────────
R.section("R. 搜台词的 whisper / silero-vad 也走同一套机制")
tmp = Path(tempfile.mkdtemp(prefix="mm-p55-r-"))
asr_dir = tmp / "whisper"
asr_dir.mkdir()
(asr_dir / "config.json").write_text("{}", encoding="utf-8")
vad_dir = tmp / "silero"
vad_dir.mkdir()
(vad_dir / "utils_vad.py").write_text("", encoding="utf-8")
old_cfg = api.CONFIG_PATH
api.CONFIG_PATH = tmp / "config.json"
try:
    cfg = api.load_config()
    R.check("model_asr 默认是空串", cfg.get("model_asr"), "")
    R.check("model_vad 默认是空串", cfg.get("model_vad"), "")
    api.save_config(cfg["root"], cfg["data_dir"],
                    model_dirs={"model_asr": str(asr_dir),
                                "model_vad": str(vad_dir)})
    cfg2 = api.load_config()
    R.check("whisper 路径写进去了", cfg2["model_asr"], str(asr_dir.resolve()))
    R.check("silero 路径写进去了", cfg2["model_vad"], str(vad_dir.resolve()))

    api.apply_model_dirs(cfg2)
    # ⚠️ 这两个环境变量是 asr_worker.py 读的（MINIMEDIA_ASR_MODEL /
    #    MINIMEDIA_VAD_PATH）—— 跟前面三个是同一套机制。
    R.check("MINIMEDIA_ASR_MODEL 设上了",
            os.environ.get("MINIMEDIA_ASR_MODEL"), str(asr_dir.resolve()))
    R.check("MINIMEDIA_VAD_PATH 设上了",
            os.environ.get("MINIMEDIA_VAD_PATH"), str(vad_dir.resolve()))

    # 清掉 → 环境变量也要清
    api.save_config(cfg["root"], cfg["data_dir"],
                    model_dirs={"model_asr": "", "model_vad": ""})
    api.apply_model_dirs(api.load_config())
    R.check("清掉后 MINIMEDIA_ASR_MODEL 也清了",
            os.environ.get("MINIMEDIA_ASR_MODEL"), None)
    R.check("清掉后 MINIMEDIA_VAD_PATH 也清了",
            os.environ.get("MINIMEDIA_VAD_PATH"), None)
finally:
    api.CONFIG_PATH = old_cfg
    for field, env, _l, _b in api.MODEL_DIR_FIELDS:
        os.environ.pop(env, None)
        api._SELF_SET_ENV.discard(env)

# ── S. /api/model-dirs 回显里带 board ───────────────────────
R.section("S. /api/model-dirs 的每一项都带 board")
status = api._model_dir_status(api.load_config())
boards = {d.field: d.board for d in status}
R.check("model_yoloe 是 vision", boards.get("model_yoloe"), "vision")
R.check("model_face 是 vision", boards.get("model_face"), "vision")
R.check("model_siglip 是 vision", boards.get("model_siglip"), "vision")
R.check("model_asr 是 dialogue", boards.get("model_asr"), "dialogue")
R.check("model_vad 是 dialogue", boards.get("model_vad"), "dialogue")

# 清理
for d in (WORK,):
    shutil.rmtree(d, ignore_errors=True)

sys.exit(R.finish())
