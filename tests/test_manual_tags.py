#!/usr/bin/env python3
"""阶段20：人工标签（「审核敏感」）的回归测试。

跑法：
    python3 -I tests/test_manual_tags.py

**为什么这个测试最要紧**：
「审核敏感」是 AI 侧唯一的安全闸门，而它存在 `manual_tags` 里。
`rebuild --retag` 会 `DELETE FROM asset_tags` 全表重算 ——
如果人工标签只写在 asset_tags 里，retag 之后它会被**静默抹掉**
（标签数从 15 变回 14，不报任何错），闸门就没了。
这种「不报错、只是悄悄失效」的路径，正是最需要回归保护的那一类。

测什么：
  A. 打标签：写 manual_tags（真相源）+ 同步 asset_tags；重复打只更新备注
  B. **retag 之后标签仍在**（核心）—— 而且不重复、推导标签也没丢
  C. 不带 retag 的 rebuild 不影响人工标签
  D. 摘标签：两边都摘掉；之后再 retag 也不会复活
  E. 删素材级联：manual_tags 不留孤儿行（否则 AI 的跳过名单会虚大）
  F. 老库兼容：没有 manual_tags 表时查询返回空、retag 不炸
  G. **产品侧不排除**：打了标签的素材照常能被搜到、照常排序
  H. 命令行 mark / marked / unmark（子进程，--db 指到别的目录）
  I. 接口契约：三个命中模型都有 sensitive 字段且真的被填充；
     前端有 sensitiveBadge 且四条渲染路径都调了它

⚠️ 全程只碰文本和元数据表 —— 不读任何图片（见项目根 CLAUDE.md 第一节）。
"""
from __future__ import annotations

import ast
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
STAGE0_DIR = TESTS_DIR.parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
if str(STAGE0_DIR) not in sys.path:
    sys.path.insert(0, str(STAGE0_DIR))

from _common import Report, venv_python  # noqa: E402

import mini_media_db as mm  # noqa: E402

R = Report("阶段20 人工标签（审核敏感）")

WORK = Path(tempfile.mkdtemp(prefix="mm-manual-tags-"))


def make_root(name: str) -> Path:
    """造一个小的素材目录。文件名带中文，好让 FTS 有东西可搜。"""
    root = WORK / name
    (root / "4月21号某场戏后街").mkdir(parents=True, exist_ok=True)
    (root / "4月27号").mkdir(parents=True, exist_ok=True)
    (root / "4月21号某场戏后街" / "a.mp4").write_bytes(b"AAA" * 10)
    (root / "4月21号某场戏后街" / "b.mp4").write_bytes(b"BBB" * 10)
    (root / "4月27号" / "c.mp4").write_bytes(b"CCC" * 10)
    return root


def build_lib(name: str) -> tuple[Path, Path, sqlite3.Connection]:
    """扫一个小库出来。返回 (root, db_path, con)。"""
    root = make_root(name)
    db = WORK / f"{name}.db"
    con = mm.connect(str(db))
    mm.scan(str(root), con)
    return root, db, con


def asset_id_of(con: sqlite3.Connection, rel: str) -> int:
    row = con.execute("SELECT asset_id FROM assets WHERE path=?", (rel,)).fetchone()
    return int(row[0])


def tag_links(con: sqlite3.Connection, asset_id: int, tag: str) -> int:
    """asset_tags 里 (asset_id, 标签名) 有几行。"""
    return con.execute(
        "SELECT count(*) FROM asset_tags at JOIN tags t ON t.tag_id=at.tag_id "
        "WHERE at.asset_id=? AND t.name=?", (asset_id, tag)).fetchone()[0]


def manual_rows(con: sqlite3.Connection) -> int:
    return con.execute("SELECT count(*) FROM manual_tags").fetchone()[0]


# ---------------------------------------------------------------- A
R.section("A 打标签")

root, db, con = build_lib("libA")
AID = asset_id_of(con, "4月21号某场戏后街/a.mp4")
R.check("库里扫进 3 个素材", con.execute("SELECT count(*) FROM assets").fetchone()[0], 3)

R.check("第一次打标签返回 True（新打的）",
        mm.set_manual_tag(con, AID, mm.SENSITIVE_TAG, note="上游审核拦截"), True)
R.check("manual_tags 有 1 行", manual_rows(con), 1)
R.check("asset_tags 也挂上了（现成的标签筛选能用）",
        tag_links(con, AID, mm.SENSITIVE_TAG), 1)
R.check("tags 表里有「审核敏感」这个名字",
        con.execute("SELECT count(*) FROM tags WHERE name=?",
                    (mm.SENSITIVE_TAG,)).fetchone()[0], 1)

R.check("重复打返回 False（不是新打的）",
        mm.set_manual_tag(con, AID, mm.SENSITIVE_TAG, note="改备注"), False)
R.check("重复打不会多出一行", manual_rows(con), 1)
R.check("备注被更新",
        con.execute("SELECT note FROM manual_tags WHERE asset_id=?", (AID,)).fetchone()[0],
        "改备注")

R.check("manual_tagged_ids 认出这个素材", mm.manual_tagged_ids(con), {AID})
R.check("别的标签名查出来是空的",
        mm.manual_tagged_ids(con, "不存在的标签"), set())
rows = mm.list_manual_tags(con)
R.check("list_manual_tags 返回 1 条", len(rows), 1)
R.check("list_manual_tags 带上了路径", rows[0]["path"], "4月21号某场戏后街/a.mp4")
R.check("list_manual_tags 带上了标签名", rows[0]["tag"], mm.SENSITIVE_TAG)

# 第二个素材也打上，验证集合不是一个
BID = asset_id_of(con, "4月21号某场戏后街/b.mp4")
mm.set_manual_tag(con, BID, mm.SENSITIVE_TAG)
R.check("两个素材都在名单里", mm.manual_tagged_ids(con), {AID, BID})

# ---------------------------------------------------------------- B
R.section("B retag 之后人工标签仍在（核心）")

before_links = con.execute("SELECT count(*) FROM asset_tags").fetchone()[0]
before_tags = con.execute("SELECT count(*) FROM tags").fetchone()[0]
mm.rebuild_index(con, retag=True, root=str(root))

R.check("retag 后 manual_tags 一行没少", manual_rows(con), 2)
R.check("retag 后名单不变", mm.manual_tagged_ids(con), {AID, BID})
R.check("retag 后 asset_tags 里的「审核敏感」补回来了（a）",
        tag_links(con, AID, mm.SENSITIVE_TAG), 1)
R.check("retag 后 asset_tags 里的「审核敏感」补回来了（b）",
        tag_links(con, BID, mm.SENSITIVE_TAG), 1)
R.check("补回来的是**一行**，没有重复", tag_links(con, AID, mm.SENSITIVE_TAG), 1)
R.check("路径推导的标签没被挤掉（扩展名 mp4）", tag_links(con, AID, "mp4"), 1)
R.check("路径推导的标签没被挤掉（目录名）", tag_links(con, AID, "4月21号某场戏后街"), 1)
R.check("asset_tags 总数 = retag 前（不重复、不丢）",
        con.execute("SELECT count(*) FROM asset_tags").fetchone()[0], before_links)
R.check("tags 总数不变（没有多出重复的标签名）",
        con.execute("SELECT count(*) FROM tags").fetchone()[0], before_tags)

# 再 retag 一次 —— 幂等，不会越补越多
mm.rebuild_index(con, retag=True, root=str(root))
R.check("连续 retag 两次，asset_tags 总数仍不变",
        con.execute("SELECT count(*) FROM asset_tags").fetchone()[0], before_links)

# ---------------------------------------------------------------- C
R.section("C 不带 retag 的 rebuild")

mm.rebuild_index(con, retag=False)
R.check("rebuild（不 retag）后名单不变", mm.manual_tagged_ids(con), {AID, BID})
R.check("rebuild（不 retag）后 asset_tags 里的标签还在",
        tag_links(con, AID, mm.SENSITIVE_TAG), 1)

# ---------------------------------------------------------------- D
R.section("D 摘标签")

R.check("摘掉返回 True", mm.clear_manual_tag(con, AID, mm.SENSITIVE_TAG), True)
R.check("manual_tags 只剩 1 行", manual_rows(con), 1)
R.check("asset_tags 里的也摘了", tag_links(con, AID, mm.SENSITIVE_TAG), 0)
R.check("名单里只剩 b", mm.manual_tagged_ids(con), {BID})
R.check("再摘一次返回 False（本来就没有）",
        mm.clear_manual_tag(con, AID, mm.SENSITIVE_TAG), False)
R.check("摘一个不存在的标签名返回 False",
        mm.clear_manual_tag(con, BID, "根本没这个标签"), False)

mm.rebuild_index(con, retag=True, root=str(root))
R.check("摘掉之后再 retag 也不会复活", tag_links(con, AID, mm.SENSITIVE_TAG), 0)
R.check("没摘的那个 retag 之后还在", tag_links(con, BID, mm.SENSITIVE_TAG), 1)

# ---------------------------------------------------------------- E
R.section("E 删素材级联")

con.execute("DELETE FROM assets WHERE asset_id=?", (BID,))
R.check("素材删掉后 manual_tags 的行被级联清掉（不留孤儿）", manual_rows(con), 0)
R.check("名单不会留着已删除的 asset_id", mm.manual_tagged_ids(con), set())
R.check("list_manual_tags 也是空的", mm.list_manual_tags(con), [])
con.close()

# ---------------------------------------------------------------- F
R.section("F 老库兼容（没有 manual_tags 表）")

old_db = WORK / "old.db"
ocon = mm.connect(str(old_db))
mm.scan(str(make_root("libOld")), ocon)
ocon.execute("DROP TABLE manual_tags")
R.check("老库上 manual_tagged_ids 返回空集合", mm.manual_tagged_ids(ocon), set())
R.check("老库上 list_manual_tags 返回空列表", mm.list_manual_tags(ocon), [])
try:
    mm.rebuild_index(ocon, retag=True, root=str(WORK / "libOld"))
    R.check_true("老库上 retag 不炸", True)
except Exception as exc:  # noqa: BLE001
    R.check_true("老库上 retag 不炸", False, f"{type(exc).__name__}: {exc}")
ocon.close()

# ---------------------------------------------------------------- G
R.section("G 产品侧不排除")

root2, db2, con2 = build_lib("libG")
GID = asset_id_of(con2, "4月21号某场戏后街/a.mp4")
mm.set_manual_tag(con2, GID, mm.SENSITIVE_TAG)
hits = mm.search(con2, "某场戏")
R.check("打了「审核敏感」的素材照常被搜到", len(hits), 2)
R.check_true("命中里包含被打标签的那一条",
             any(int(h["asset_id"]) == GID for h in hits),
             f"hits={[h['path'] for h in hits]}")
R.check("按标签筛「审核敏感」也能筛出来",
        mm.search_count(con2, "", filters=mm.Filters(tags=(mm.SENSITIVE_TAG,))), 1)
con2.close()

# ---------------------------------------------------------------- H
R.section("H 命令行 mark / marked / unmark")

CLI = str(STAGE0_DIR / "mini_media_db.py")


def cli(*args: str) -> str:
    proc = subprocess.run([venv_python(), "-I", CLI, *args],
                          capture_output=True, text=True)
    if proc.returncode != 0:
        return f"!! exit={proc.returncode} {proc.stderr.strip()}"
    return proc.stdout


root3, db3, con3 = build_lib("libH")
CID = asset_id_of(con3, "4月27号/c.mp4")
con3.close()

R.check("空库 marked 提示没有任何人工标签",
        "没有任何人工标签" in cli("marked", "--db", str(db3)), True)
R.check_true("mark 打印「已打标签」",
             "已打标签" in cli("mark", "--db", str(db3), "--asset-id", str(CID),
                               "--note", "上游审核拦截"))
R.check_true("marked 列出这个 asset_id 和标签名",
             f"asset_id={CID}" in cli("marked", "--db", str(db3))
             and mm.SENSITIVE_TAG in cli("marked", "--db", str(db3)))
R.check_true("marked 结尾有「共 1 条人工标签」",
             "共 1 条人工标签" in cli("marked", "--db", str(db3)))

# 命令行写的是不是**真相源**（manual_tags），而不只是 asset_tags？
con3 = mm.connect(str(db3))
R.check("命令行 mark 写进了 manual_tags", manual_rows(con3), 1)
R.check("命令行 mark 后名单正确", mm.manual_tagged_ids(con3), {CID})
con3.close()

R.check_true("unmark 打印「已摘掉」",
             "已摘掉" in cli("unmark", "--db", str(db3), "--asset-id", str(CID)))
R.check_true("再 unmark 打印「本来就没有」",
             "本来就没有" in cli("unmark", "--db", str(db3), "--asset-id", str(CID)))
R.check_true("unmark 之后 marked 又空了",
             "没有任何人工标签" in cli("marked", "--db", str(db3)))
R.check_true("mark 一个不存在的 asset_id 有提示、不是崩溃",
             "库里没有" in cli("mark", "--db", str(db3), "--asset-id", "99999"))

# ---------------------------------------------------------------- I
R.section("I 接口契约（api.py 模型 + 前端徽标）")

# ⚠️ 不用 import api —— 它会把 asr/vision/vectors 整条链拉进来（慢、还可能起线程）。
#    用 ast 直接读源码：字段在不在、函数里有没有真的去填，都查得到。
api_src = (STAGE0_DIR / "api.py").read_text(encoding="utf-8")
tree = ast.parse(api_src)
classes = {n.name: n for n in tree.body if isinstance(n, ast.ClassDef)}
funcs = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}

for cls_name in ("SearchHit", "ContentHit", "SceneHit"):
    cls = classes.get(cls_name)
    if cls is None:
        R.check_true(f"{cls_name} 存在", False, "api.py 里找不到这个类")
        continue
    has = any(isinstance(st, ast.AnnAssign) and st.target.id == "sensitive"
              and isinstance(st.value, ast.Constant) and st.value.value is False
              for st in cls.body if isinstance(st, ast.AnnAssign))
    R.check_true(f"{cls_name} 有 sensitive 字段（默认 False）", has)

for fn_name in ("api_search", "api_search_content", "api_search_scene",
                "api_empty_assets"):
    fn = funcs.get(fn_name)
    if fn is None:
        R.check_true(f"{fn_name} 存在", False, "api.py 里找不到这个函数")
        continue
    body = ast.get_source_segment(api_src, fn) or ""
    R.check_true(f"{fn_name} 里查了 manual_tagged_ids 并填 sensitive",
                 "manual_tagged_ids" in body and "sensitive" in body)

html = (STAGE0_DIR / "web" / "index.html").read_text(encoding="utf-8")
R.check_true("前端有 sensitiveBadge 函数", "function sensitiveBadge" in html)

# ⚠️ 按「四个渲染函数各自都调了」来查，不数次数 ——
#    renderCards 里调了两次（一次判断、一次渲染），数次数会得到 5。
for fn_name in ("renderCards", "renderContentHits", "renderSceneHits",
                "renderVisualAssets"):
    start = html.find(f"function {fn_name}(")
    if start < 0:
        R.check_true(f"{fn_name} 存在", False, "index.html 里找不到这个函数")
        continue
    nxt = html.find("\n    function ", start + 1)
    body = html[start:nxt if nxt > 0 else len(html)]
    R.check_true(f"{fn_name} 里画了 sensitiveBadge",
                 "sensitiveBadge(" in body)

# ---------------------------------------------------------------- 收尾
shutil.rmtree(WORK, ignore_errors=True)
sys.exit(R.finish())
