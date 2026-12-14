#!/usr/bin/env python3
"""阶段58：进到簇里之后也能多选（按素材归类）+ 「返回」按钮。

跑法：
    python3 -I tests/test_ui_phase58.py

背景（用户实测报的）：
「看画面 → 搜人物 → 其他」里点某个簇的「查看素材」进到簇里面，
**多选就不管用了** —— 只能整簇归人，没法在簇里挑几个素材单独归人。

这一轮定的方案：**素材级**。
- 进到簇里之后，工具条上还是那套「多选」；
- 勾的是**素材**（一行一个素材，跟「其他」视图里勾簇一个手感）；
- 勾完点「选择人物组…」→ 选一个人 → **这些素材里属于本簇的脸**归给他；
- 工具条最右边加一个「← 返回」，回到「其他」的簇列表。

测什么：
  A. 进到簇里 → 工具条还在，「返回」按钮在**最右边**
  B. 簇里开多选 → 每个素材前面一个勾选框
  C. 勾素材 → 工具条写「已选 N 个素材 · X 张脸」
  D. 「选择人物组…」→ 弹窗 → 选人 → **真的归到那个人名下**（且打了人工标记）
  E. 点「返回」→ 回到「其他」的簇列表
  F. 没有 JS 报错、没有失败请求

⚠️ **不跑真模型**：脸是直接写进库的（write_faces），
   没有真检测 —— 测试要的是**界面行为**，不是检测准不准。
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import Report  # noqa: E402
from _ui_common import (  # noqa: E402
    TestServer, console_errors_filtered, failed_requests_filtered,
    find_playwright_python, playwright_available,
)

R = Report("阶段58：簇内多选（素材级）+ 返回按钮")

DIM = 512


def vec(axis: int) -> list[float]:
    """512 维向量：第 axis 维是 1，其余 0.01。

    同一 axis 的两张脸余弦 = 1.0；不同 axis ≈ 0.07（过不了阈值）。
    不用随机数 —— 测试要可重复。
    """
    v = [0.01] * DIM
    v[axis] = 1.0
    return v


def main() -> int:
    py = find_playwright_python()
    if not playwright_available(py):
        R.skip("整个套件",
               f"{py} 里没有 playwright + pillow。"
               f"装法：{py} -m pip install playwright pillow && "
               f"{py} -m playwright install chromium")
        return R.finish()
    return subprocess.run([py, "-I", __file__],
                          env={**os.environ, "MM_UI_INNER": "1"}).returncode


def inner_main() -> int:
    from playwright.sync_api import sync_playwright

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    import face_pipeline
    import mini_media_db as m
    import people_refs as pr

    # ⚠️ face_pipeline 只是门面，编码函数在 fc 那个子模块里。
    fc = face_pipeline.fc

    import io as _io
    import zipfile

    from PIL import Image

    tmp = Path(tempfile.mkdtemp(prefix="mmuip58_"))
    # ⚠️ **用「数据目录」的目录结构**（库在数据目录里）——
    #    这样帧集 zip 的相对路径才对得上（frame_sets.zip_path 是相对数据目录存的）。
    data_dir = tmp / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    corpus = tmp / "corpus"
    root = corpus / "4月21号"
    root.mkdir(parents=True, exist_ok=True)
    names = ["素材_A.MOV", "素材_B.MOV", "素材_C.MOV", "素材_D.MOV"]
    for i, n in enumerate(names):
        (root / n).write_bytes(b"\xff\xd8\xff\xe0" + bytes([i * 40]) * 2000)

    db = data_dir / "mini_media.db"
    cache = tmp / "cache"

    # 一张真的 jpg（帧集里的图）—— 假字节会让浏览器解码失败。
    _buf = _io.BytesIO()
    Image.new("RGB", (48, 36), (180, 190, 200)).save(_buf, format="JPEG")
    JPEG = _buf.getvalue()

    # ── 建库 + 扫描 + 造帧集 ───────────────────────────────
    con = m.connect(str(db))
    m.scan(str(corpus), con)
    # ⚠️ **每个素材都要有帧集** —— 不造的话缩略图 404，
    #    页面上会刷一片红色报错（那是测试数据不齐，不是产品坏了）。
    for aid, sha in con.execute("SELECT asset_id, sha256 FROM assets"):
        zpath = data_dir / "frames" / f"{sha}.zip"
        zpath.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(zpath, "w") as z:
            z.writestr("frame_00000.jpg", JPEG)
        con.execute(
            "INSERT OR REPLACE INTO frame_sets(asset_id, sha256, zip_path,"
            " frame_count, duration_s, algo_ver, tier, total_bytes)"
            " VALUES(?,?,?,?,?,?,?,?)",
            (aid, sha, f"frames/{sha}.zip", 1, 5.0, 1, "standard", len(JPEG)))

    pr.ensure_schema(con)
    # 一个参考人物（「测试人物A」）
    pid = pr.create_person(con, "测试人物A")
    pr.add_photo(con, data_dir / "refs", pid, "a1.jpg", b"\xff\xd8a", [
        {"index": 0, "box": [10.0, 10.0, 410.0, 410.0], "conf": 0.93,
         "width": 400.0, "height": 400.0,
         "embedding_b64": fc.encode_vec_b64(vec(0))}])

    def aid_of(name):
        return int(con.execute("SELECT asset_id FROM assets WHERE path LIKE ?",
                                ("%" + name,)).fetchone()[0])

    def put(con, aid, faces):
        """一个素材一次写完（write_faces 是「先删后插」）。"""
        fc.write_faces(con, aid, [
            {"frame_idx": 0, "faces": [
                {"box": [1, 1, 80, 80], "conf": 0.9, "embedding": v}
                for v in faces]}])

    # A、B、C 三个素材各**一张**脸；D 有**两张**脸 ——
    # 全都在簇 7 里。D 用来验「X 张脸」这个数不是帧数。
    ids = {n: aid_of(n) for n in names}
    put(con, ids["素材_A.MOV"], [vec(3)])
    put(con, ids["素材_B.MOV"], [vec(4)])
    put(con, ids["素材_C.MOV"], [vec(5)])
    put(con, ids["素材_D.MOV"], [vec(6), vec(7)])
    con.execute("UPDATE face_detections SET cluster_id=7")
    con.commit()
    con.close()

    with TestServer(corpus, db, cache, data_dir=data_dir) as srv:
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            page = browser.new_page(viewport={"width": 1400, "height": 900})
            errors = console_errors_filtered(page)
            failed = failed_requests_filtered(page)
            page.goto(srv.base, wait_until="domcontentloaded")
            page.wait_for_timeout(1500)

            # ── 进到「其他」 → 点「查看素材」进簇 ──────────────
            page.click("#tab-vision")
            page.wait_for_timeout(700)
            # ⚠️ **必须先切到「搜人物」** —— 人物选择器（#person-picker）
            #    默认是藏着的，「其他」那个 chip 在里面。
            page.click("#vmode-person")
            page.wait_for_timeout(1200)
            page.click("#btn-person-other")
            page.wait_for_timeout(1800)
            rows = page.query_selector_all("#vision-list > div")
            R.check("「其他」里 1 个簇", len(rows), 1)
            R.check_true("簇名是「簇 7」",
                         "簇 7" in (rows[0].inner_text() if rows else ""),
                         rows[0].inner_text() if rows else "")

            page.click("#vision-list .btn-reveal")
            page.wait_for_timeout(1800)
            assets = page.query_selector_all("#vision-list > div")
            R.check("簇里有 4 个素材", len(assets), 4)

            # ── A. 工具条 + 返回按钮 ──────────────────────────
            R.section("A. 簇里也有工具条，最右边是「返回」")
            R.check_true("工具条在簇里也露着",
                         not page.eval_on_selector(
                             "#other-select-bar",
                             "e => e.classList.contains('hidden')"), "")
            R.check_true("「返回」按钮露着",
                         not page.eval_on_selector(
                             "#btn-other-back",
                             "e => e.classList.contains('hidden')"), "")
            # ⚠️ **位置**：必须是工具条**最后一个**元素（用户要求「最右边」）
            last = page.evaluate("""() => {
              const bar = document.getElementById('other-select-bar');
              const kids = Array.from(bar.children).filter(
                e => !e.classList.contains('hidden'));
              const back = document.getElementById('btn-other-back');
              return {n: kids.length,
                      isLast: kids.length ? kids[kids.length - 1] === back : false};
            }""")
            R.check_true("「返回」是工具条最右边的元素", last["isLast"], str(last))
            R.check_true("「返回」在最右边（视觉上）",
                         page.eval_on_selector(
                             "#btn-other-back",
                             "e => getComputedStyle(e).marginLeft !== '0px'"),
                         "")

            # ── B. 簇里开多选 ─────────────────────────────────
            R.section("B. 簇里开多选 → 每个素材前面一个勾选框")
            R.check("没开多选时没有勾选框",
                    len(page.query_selector_all("#vision-list .asset-cb")), 0)
            page.click("#btn-other-multi")
            page.wait_for_timeout(500)
            R.check("开了多选：每个素材前面一个勾选框",
                    len(page.query_selector_all("#vision-list .asset-cb")), 4)
            R.check_true("按钮变成「取消多选」",
                         (page.inner_text("#btn-other-multi") or "").strip()
                         == "取消多选", page.inner_text("#btn-other-multi") or "")

            # ── C. 勾素材 → 计数 ──────────────────────────────
            R.section("C. 勾素材 → 工具条写「已选 N 个素材 · X 张脸」")
            page.check("#vision-list .asset-cb >> nth=0")
            page.wait_for_timeout(300)
            stext = (page.inner_text("#other-select-text") or "").strip()
            R.check_true("工具条写「已选 1 个素材 · 1 张脸」",
                         "1 个素材" in stext and "1 张脸" in stext, stext)
            # ⚠️ 第 4 个素材（D）有**两张**脸 ——
            #    工具条上要写「3 张脸」而不是「2 帧」。
            #    （接口的 frames 是**去重过的帧**，同一帧两张脸只算一帧 ——
            #      所以这里只能靠接口给的真实脸数 faces。）
            page.check("#vision-list .asset-cb >> nth=3")
            page.wait_for_timeout(300)
            stext = (page.inner_text("#other-select-text") or "").strip()
            R.check_true("再勾一个（两张脸的）→「已选 2 个素材 · 3 张脸」",
                         "2 个素材" in stext and "3 张脸" in stext, stext)
            page.uncheck("#vision-list .asset-cb >> nth=3")
            page.wait_for_timeout(300)
            stext = (page.inner_text("#other-select-text") or "").strip()
            R.check_true("取消勾选 → 回到 1 个素材", "1 个素材" in stext, stext)
            # 点整行也能勾（跟「其他」视图里勾簇一个手感）
            page.click("#vision-list > div:nth-child(4) h3")
            page.wait_for_timeout(300)
            stext = (page.inner_text("#other-select-text") or "").strip()
            R.check_true("点整行也能勾上 → 2 个素材 · 3 张脸",
                         "2 个素材" in stext and "3 张脸" in stext, stext)

            # ── D. 归类 ───────────────────────────────────────
            R.section("D. 「选择人物组…」→ 选人 → 真的归过去了")
            page.click("#btn-other-assign")
            page.wait_for_selector("#assign-cluster-modal:not(.hidden)")
            ac_text = (page.inner_text("#ac-info") or "").strip()
            R.check_true("弹窗里写着「2 个素材」和 3 张脸",
                         "2 个素材" in ac_text and "3 张脸" in ac_text, ac_text)
            pbtns = page.query_selector_all("#ac-persons button")
            R.check("弹窗里列出可选的人物", len(pbtns), 1)
            page.click("#ac-persons button")
            page.wait_for_timeout(2500)

            import sqlite3
            con2 = sqlite3.connect(str(db))
            rows2 = con2.execute(
                "SELECT asset_id, person_id, person_manual FROM face_detections "
                "ORDER BY asset_id").fetchall()
            con2.close()
            got = {(r[0], r[1], r[2]) for r in rows2}
            # 勾的两个素材（A 和 D）里的脸归了测试人物A，打了人工标记
            a_id, d_id = ids["素材_A.MOV"], ids["素材_D.MOV"]
            R.check_true("勾的素材里的脸归了测试人物A",
                         (a_id, pid, 1) in got, str(got))
            # ⚠️ D 有两张脸，但**都在同一帧** ——
            #    同一帧里不能是两个人（除非是同一张脸被检了两次），
            #    所以第二张会被**跳过**（老规矩，跟整簇归人一样）。
            #    归进去的是 2 张（不是 3 张），跳过的 1 张要说清楚。
            R.check("归了 2 张（第 3 张是同帧的另一张脸，按老规矩跳过）",
                    len([r for r in rows2 if r[1] == pid]), 2)
            R.check("D 里的另一张脸还留在「其他」",
                    len([r for r in rows2 if r[0] == d_id and r[1] is None]), 1)
            toast = (page.inner_text("#toast") or "").strip()
            R.check_true("提示里说清跳过了 1 张", "跳过" in toast, toast)
            # 没勾的两个没动
            b_id, c_id = ids["素材_B.MOV"], ids["素材_C.MOV"]
            R.check_true("没勾的素材没被动",
                         (b_id, None, 0) in got and (c_id, None, 0) in got,
                         str(got))

            # ── E. 返回 ───────────────────────────────────────
            R.section("E. 点「返回」→ 回到「其他」的簇列表")
            page.click("#btn-other-back")
            page.wait_for_timeout(1800)
            R.check_true("回到「其他」的簇列表（又有「查看素材」按钮了）",
                         len(page.query_selector_all(
                             "#vision-list .btn-reveal")) >= 1, "")
            R.check_true("「返回」按钮收起来了",
                         page.eval_on_selector(
                             "#btn-other-back",
                             "e => e.classList.contains('hidden')"), "")
            R.check_true("工具条还在（「其他」视图也要能多选）",
                         not page.eval_on_selector(
                             "#other-select-bar",
                             "e => e.classList.contains('hidden')"), "")

            # ── F. 控制台 ─────────────────────────────────────
            R.section("F. 控制台")
            R.check_true("没有 JS 报错", not errors, str(errors[:3]))
            R.check_true("没有失败请求", not failed, str(failed[:3]))

            browser.close()

    return R.finish()


if __name__ == "__main__":
    if os.environ.get("MM_UI_INNER"):
        sys.exit(inner_main())
    sys.exit(main())
