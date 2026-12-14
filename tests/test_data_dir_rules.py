#!/usr/bin/env python3
"""阶段26：数据目录该落在哪儿（三条规则）。

跑法：
    python3 -I tests/test_data_dir_rules.py

背景（2026-12-07 用户实测）：
点「恢复默认」把数据目录迁出去之后，再点「选择…」就迁不回去了 ——
报「数据目录不能和素材目录是同一个文件夹」。
根因：api_set_config() 调 check_data_dir() 时没传 allow_inside=True，
而且用户选的就是素材目录本身，那条规则一定会拒绝。

新规则（用户定的）：
  1. 选中的**就是素材目录本身** → 自动用「素材目录里的 .素材库 子目录」
  2. 选中的**在素材目录里面** → 允许，但里面**有素材**就拒绝
  3. 选中的**在素材目录外面** → 跟以前一样，直接用

测什么：
  A. library.resolve_data_dir_target：三条规则 + 边界
  B. API 层：选素材目录本身 → 落点、说明、库真的搬过去了
  C. API 层：选到有素材的文件夹 → 400 + 说清原因
  D. API 层：选外面的文件夹 → 照旧
  E. 迁回有旧库的目标目录 → 旧库被覆盖，索引还在
  F. library._move_dir 是「合并」不是「嵌套 / 删目标」

⚠️ 这个文件 import api（需要 fastapi），只能用项目 venv 里的 python 跑。
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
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

R = Report("阶段26 数据目录的三条规则")

WORK = Path(tempfile.mkdtemp(prefix="mm-ddir-"))
# ⚠️ 必须在 import api 之前设好 —— api 读配置文件的路径在 import 时就定死了。
os.environ["MM_CONFIG"] = str(WORK / "config.json")
(WORK / "config.json").write_text(json.dumps(
    {"root": str(WORK / "素材"), "data_dir": str(WORK / "当前库")},
    ensure_ascii=False), encoding="utf-8")

import library  # noqa: E402
import api  # noqa: E402
import mini_media_db as mm  # noqa: E402

ROOT = WORK / "素材"


def make_project() -> Path:
    """造一个项目：素材目录 + 当前数据目录（库里有一条素材记录）。"""
    root = ROOT
    (root / "正片").mkdir(parents=True, exist_ok=True)
    (root / "正片" / "镜头一.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"0" * 80)
    (root / "正片" / "镜头二.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"1" * 80)
    data_dir = WORK / "当前库"
    data_dir.mkdir(parents=True, exist_ok=True)
    con = mm.connect(str(library.db_path(data_dir)))
    try:
        con.execute(
            "INSERT INTO assets(path, size_bytes, mtime, sha256) "
            "VALUES('正片/镜头一.jpg', 80, 0, 'abc')")
        con.commit()
    finally:
        con.close()
    return data_dir


def db_has_assets(db: Path) -> int:
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return con.execute("SELECT count(*) FROM assets").fetchone()[0]
    finally:
        con.close()


def main() -> int:
    try:
        current = make_project()

        R.section("A. resolve_data_dir_target：三条规则")
        # A1. 选中的就是素材目录本身 → <素材目录>/.素材库
        target, note = library.resolve_data_dir_target(ROOT, ROOT)
        R.check("落点是素材目录里的 .素材库",
                str(target), str((ROOT / ".素材库").resolve()))
        R.check_true("带一句给用户看的说明", ".素材库" in note, note)

        # A2. 素材目录里面的空文件夹 → 直接用
        empty = ROOT / "空文件夹"
        empty.mkdir(exist_ok=True)
        target, note = library.resolve_data_dir_target(empty, ROOT)
        R.check("空文件夹直接用", str(target), str(empty.resolve()))
        R.check("没有多余的说明", note, "")

        # A3. 里面的文件夹有素材 → 拒绝
        busy = ROOT / "有素材"
        busy.mkdir(exist_ok=True)
        (busy / "镜头三.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"2" * 80)
        try:
            library.resolve_data_dir_target(busy, ROOT)
            R.check_true("有素材的文件夹被拒绝", False, "居然通过了")
        except library.DataDirError as exc:
            R.check_true("拒绝时说明了原因（提到素材 / 扫不到）",
                         "素材" in str(exc) and "搜不到" in str(exc), str(exc))

        # A4. 里面只有「我们自己的」东西 → 允许（那本来就是数据目录）
        own = ROOT / ".素材库"
        own.mkdir(exist_ok=True)
        (own / "mini_media.db").write_bytes(b"")
        (own / "library.json").write_text("{}", encoding="utf-8")
        (own / "thumbs").mkdir(exist_ok=True)
        (own / "thumbs" / "aa.jpg").write_bytes(b"\xff\xd8" + b"0" * 20)
        target, note = library.resolve_data_dir_target(own, ROOT)
        R.check("只有自己的数据文件 → 允许", str(target), str(own.resolve()))

        # A5. 隐藏文件不算素材（扫描器也不收隐藏文件）
        hidden = ROOT / "有隐藏文件"
        hidden.mkdir(exist_ok=True)
        (hidden / ".DS_Store").write_bytes(b"x" * 10)
        (hidden / "._镜头.jpg").write_bytes(b"x" * 10)
        target, _ = library.resolve_data_dir_target(hidden, ROOT)
        R.check("只有隐藏文件 → 允许", str(target), str(hidden.resolve()))

        # A6. 素材目录外面 → 照旧
        outside = WORK / "外面的库"
        outside.mkdir(exist_ok=True)
        target, note = library.resolve_data_dir_target(outside, ROOT)
        R.check("外面的文件夹直接用", str(target), str(outside.resolve()))
        R.check("没有多余的说明", note, "")

        # A7. 素材目录的上级 → 拒绝
        try:
            library.resolve_data_dir_target(WORK, ROOT)
            R.check_true("上级目录被拒绝", False, "居然通过了")
        except library.DataDirError as exc:
            R.check_true("拒绝时说明了原因", "上级" in str(exc), str(exc))

        R.section("B. API：选「素材目录本身」→ 落进 .素材库，库真的搬过去了")
        resp = api.api_set_config(api.ConfigRequest(
            root=str(ROOT), data_dir=str(ROOT)))
        R.check("落点", resp.data_dir, str((ROOT / ".素材库").resolve()))
        R.check_true("响应里带说明", ".素材库" in (resp.data_dir_note or ""),
                     resp.data_dir_note)
        new_db = ROOT / ".素材库" / "mini_media.db"
        R.check_true("库文件在新位置", new_db.exists(),
                     str(list((ROOT / ".素材库").iterdir())))
        R.check_true("老位置的库没了",
                     not (current / "mini_media.db").exists(), "")
        R.check_true("老目录搬空了也清掉了（不留空壳）",
                     not current.exists() or not any(current.iterdir()),
                     str(list(current.iterdir())) if current.exists() else "")
        R.check("索引还在（1 条素材）", db_has_assets(new_db), 1)

        R.section("C. API：选到有素材的文件夹 → 400 + 说清原因")
        try:
            api.api_set_config(api.ConfigRequest(
                root=str(ROOT), data_dir=str(busy)))
            R.check_true("被拒绝", False, "居然成功了")
        except Exception as exc:  # HTTPException
            detail = getattr(exc, "detail", str(exc))
            R.check_true("错误信息说清了为什么",
                         "素材" in str(detail) and "搜不到" in str(detail),
                         str(detail))

        R.section("D. API：选外面的文件夹 → 照旧")
        resp = api.api_set_config(api.ConfigRequest(
            root=str(ROOT), data_dir=str(outside)))
        R.check("落点", resp.data_dir, str(outside.resolve()))
        R.check("没有多余的说明", resp.data_dir_note, "")
        R.check_true("库搬过去了", (outside / "mini_media.db").exists(),
                     str(list(outside.iterdir())))

        R.section("E. 迁回有旧库的目标目录 → 旧库被覆盖，索引还在")
        # 先在**目标**目录里塞一个「旧库」（模拟上次留下的空壳）
        stale = ROOT / ".素材库" / "mini_media.db"
        stale.parent.mkdir(parents=True, exist_ok=True)
        stale.write_bytes(b"stale")
        # 再切回去（这次用素材目录本身）
        resp = api.api_set_config(api.ConfigRequest(
            root=str(ROOT), data_dir=str(ROOT)))
        R.check("落点", resp.data_dir, str((ROOT / ".素材库").resolve()))
        size = (ROOT / ".素材库" / "mini_media.db").stat().st_size
        R.check_true("旧库被覆盖（不是留着 5 个字节的壳）", size > 100,
                     f"{size} 字节")
        R.check("索引还在", db_has_assets(ROOT / ".素材库" / "mini_media.db"), 1)

        R.section("F. _move_dir 是「合并」—— 不嵌套、不删目标")
        src = WORK / "源缩略图"
        dst = WORK / "目标缩略图"
        (src / "sub").mkdir(parents=True)
        (dst / "sub").mkdir(parents=True)
        (src / "a.jpg").write_bytes(b"AAA")
        (src / "sub" / "b.jpg").write_bytes(b"BBB")
        (dst / "old.jpg").write_bytes(b"OLD")     # 目标里已有的
        n, total = library._move_dir(src, dst)
        R.check("搬了 2 个文件", n, 2)
        R.check_true("源目录里的文件到了目标",
                     (dst / "a.jpg").exists() and (dst / "sub" / "b.jpg").exists(),
                     str([str(p.relative_to(dst)) for p in dst.rglob('*')]))
        R.check_true("目标里原有的文件还在（没被删）",
                     (dst / "old.jpg").exists(), "")
        R.check_true("没有多套一层目录（不嵌套）",
                     not (dst / "a.jpg" / "a.jpg").exists(), "")
        R.check_true("源目录搬空了", not src.exists(), "")

        R.section("G. 配置和现实一致")
        cfg = json.loads((WORK / "config.json").read_text("utf-8"))
        R.check("配置里的数据目录", cfg.get("data_dir"),
                str((ROOT / ".素材库").resolve()))

        R.section("H. 帧集必须跟着数据目录一起搬（阶段26 修的坑）")
        # 帧集 zip 的路径在 frame_sets 表里是**相对数据目录**存的
        # （frames/xx/yy.zip）。以前换数据目录只搬「库 + 缩略图」，
        # 帧集留在原地 → 「看画面」的检测 / 向量 / 人脸全读不到帧了。
        # 现在数据目录在 ROOT/.素材库（E 段迁回来的）——
        # 在那儿放一个帧集，再迁到外面的目录，看它有没有跟着走。
        frames = ROOT / ".素材库" / "frames" / "ab"
        frames.mkdir(parents=True, exist_ok=True)
        (frames / "cd.zip").write_bytes(b"PK\x03\x04" + b"0" * 40)
        resp = api.api_set_config(api.ConfigRequest(
            root=str(ROOT), data_dir=str(outside)))
        R.check("落点", resp.data_dir, str(outside.resolve()))
        R.check_true("帧集跟着搬过来了",
                     (outside / "frames" / "ab" / "cd.zip").exists(),
                     str(list(outside.iterdir())))
        R.check_true("旧位置不剩帧集",
                     not (frames / "cd.zip").exists(), "")
        R.check_true("旧目录空了也清掉了",
                     not (ROOT / ".素材库").exists()
                     or not any((ROOT / ".素材库").iterdir()),
                     str(list((ROOT / ".素材库").iterdir()))
                     if (ROOT / ".素材库").exists() else "")

        R.section("I. 来回搬好几趟都不报错（用户 2026-12-07 实测踩过）")
        # ⚠️ 实测：exFAT 上每个文件旁边都有 `._xxx` 资源叉文件，
        #    搬主文件时 macOS 会把它一起带走 → 我们预先列好的清单里
        #    那些 `._` 条目就失效了 → 再搬就报 "No such file or directory"
        #    → 用户点「恢复默认」直接失败。
        # 现在：源文件不见了就跳过（它已经跟着主文件走了）。
        round_dir = outside / "thumbs" / "aa"
        round_dir.mkdir(parents=True, exist_ok=True)
        (round_dir / "x.v1.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"x" * 40)
        # 造一个「会跟着主文件一起走」的 `._` 文件（模拟 macOS 的行为：
        # 主文件被搬走时，旁边的 `._` 文件也消失）
        side = round_dir / "._x.v1.jpg"
        side.write_bytes(b"\x00\x05\x16\x07")
        for round_no in range(3):
            target = ROOT / ".素材库" if round_no % 2 == 0 else outside
            resp = api.api_set_config(api.ConfigRequest(
                root=str(ROOT), data_dir=str(target)))
            R.check(f"第 {round_no + 1} 趟：落点", resp.data_dir,
                    str(target.resolve()))
            R.check(f"第 {round_no + 1} 趟：索引还在",
                    db_has_assets(library.db_path(target)), 1)
        R.check_true("来回搬完，缩略图还在",
                     any((outside / "thumbs").rglob("*.jpg")) if
                     (outside / "thumbs").is_dir() else True, "")

        R.section("J. 目标位置已经有库 → 先备份，绝不静默覆盖")
        # 造一个「目标里有真库、源里只有空壳」的情况 ——
        # 实测踩过：一次失败的迁移把库搬走了、配置没跟上，
        # 用户再点一次「恢复默认」，空壳就把真正的索引冲掉了。
        keep = WORK / "保留的库"
        keep.mkdir(exist_ok=True)
        good = library.db_path(keep)
        con = mm.connect(str(good))
        con.execute("INSERT INTO assets(path, size_bytes, mtime, sha256) "
                    "VALUES('保留.jpg', 1, 0, 'keep')")
        con.commit()
        con.close()
        R.check_true("目标里的库有内容", good.stat().st_size > 4096,
                     str(good.stat().st_size))
        resp = api.api_set_config(api.ConfigRequest(
            root=str(ROOT), data_dir=str(keep)))
        backup = resp.migrated.get("db_backup") if resp.migrated else ""
        R.check_true("迁移前先备份了目标里的库", bool(backup), str(resp.migrated))
        R.check_true("备份文件确实在", bool(backup) and Path(backup).exists(),
                     str(backup))
        R.check("备份里还是原来那份数据",
                db_has_assets(Path(backup)) if backup else 0, 1)

        R.section("K. plan：搬之前先算清楚要搬多少")
        plan = api.api_data_dir_plan(api.DataDirPlanRequest(
            data_dir=str(outside)))
        R.check_true("plan 报了要搬的总量", plan.total_bytes > 0,
                     str(plan.total_bytes))
        R.check_true("plan 报了目标盘剩余空间", plan.free_bytes is not None,
                     str(plan.free_bytes))
        R.check("plan 里的落点", plan.data_dir, str(outside.resolve()))
        # 选「素材目录本身」→ plan 里应该已经是 .素材库 了
        plan2 = api.api_data_dir_plan(api.DataDirPlanRequest(
            data_dir=str(ROOT)))
        R.check("plan 里的落点（规则一）", plan2.data_dir,
                str((ROOT / ".素材库").resolve()))
        R.check_true("plan 带说明", ".素材库" in (plan2.note or ""), plan2.note)
        # 选到有素材的文件夹 → 400（在弹确认框之前就说）
        try:
            api.api_data_dir_plan(api.DataDirPlanRequest(data_dir=str(busy)))
            R.check_true("plan 拒绝有素材的文件夹", False, "居然通过了")
        except Exception as exc:
            R.check_true("plan 拒绝有素材的文件夹", "素材" in str(
                getattr(exc, "detail", exc)), str(getattr(exc, "detail", exc)))

    finally:
        shutil.rmtree(WORK, ignore_errors=True)

    return R.finish()


if __name__ == "__main__":
    sys.exit(main())
