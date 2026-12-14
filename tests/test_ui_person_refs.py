#!/usr/bin/env python3
"""阶段21b：「按参考照片归类」—— 前端 UI 测试。

跑法：
    python3 -I tests/test_ui_person_refs.py

测什么：
  M. 模式切换 + 排版（字 ≥ 14px、不互相压住）
  E. 还没有参考人物时的空状态
  A. 「识别人脸」跑完 → 自动弹出「新增人物」
  N. 新增人物：选照片 → 上传 → 识别 → 归类 → 结果行写清楚认出了几张脸
  C. 名字 chip + 「其他」chip 的数字对得上库
  S. 点名字 → 列出这个人的所有素材；缩略图打开原文件；「在访达中显示」
  O. 「其他」视图：子簇清单 → 某个子簇的素材 → 点缩略图看大图
  P. 合影（一张图多张脸）→ 「点选哪张脸」：太小的脸灰掉、选完入库
  I. 增量：加新人 / 补照片 / 改阈值都不动已经分给人的脸
  R. 管理弹窗：补照片（拒收 / 待选脸）、改阈值、全部重算（两次确认）、删除
  Q. 搜索框：按名字找人
  H. 不打架：没有 JS 报错、没有失败请求

⚠️ **不跑真模型**。人脸检测用**假 worker**：
   把 `MINIMEDIA_FACE_ENV` 指到一个假 venv（`bin/python` 是个 shell 脚本，
   转发到一段纯标准库的假 worker）。假 worker 不看图，只看照片字节里的
   **标记**（`ONE0` / `ONE1` / `GROUP` / `GROUP0` / `NOFACE`）决定检出几张脸、
   脸是哪个人 —— 这样测试完全不碰像素，也不需要 onnxruntime。
   归类、存储、检索、界面全是**真的**（打真的临时库）。
"""
from __future__ import annotations

import json
import os
import shutil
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

from _common import Report  # noqa: E402
from _ui_common import (  # noqa: E402
    TestServer, console_errors_filtered, failed_requests_filtered,
    find_playwright_python, playwright_available,
)

R = Report("阶段21b 前端 UI：按参考照片归类")

DIM = 512


def vec(axis: int) -> list[float]:
    """512 维向量：第 axis 维是 1，其余全是 0.01。

    同一 axis 的两张脸余弦 = 1.0（稳稳过阈值）；不同 axis ≈ 0.07（过不了）。
    不用随机数 —— 测试要可重复。
    """
    v = [0.01] * DIM
    v[axis] = 1.0
    return v


# 假 worker：读 stdin 的 JSON，按照片字节里的标记决定检出什么。
FAKE_WORKER = r'''
import base64, json, struct, sys

DIM = 512

def vec(axis):
    v = [0.01] * DIM
    v[axis] = 1.0
    return v

def enc(v):
    return base64.b64encode(struct.pack("<%df" % len(v), *v)).decode("ascii")

req = json.loads(sys.stdin.read() or "{}")
raw = base64.b64decode(req.get("image_b64") or "")
embed = req.get("embed", -1)

# (是哪个人, 脸宽, 第几列)
if b"NOFACE" in raw:
    spec = []
elif b"GROUP0" in raw:      # 两个人：测试人物A + 一个别人
    spec = [(0, 300.0, 0), (2, 220.0, 1)]
elif b"GROUP" in raw:       # 三个人：编剧、一张太小的脸、测试人物A
    spec = [(1, 300.0, 0), (2, 40.0, 1), (0, 260.0, 2)]
elif b"ONE1" in raw:
    spec = [(1, 300.0, 0)]
else:                        # ONE0 和别的都当成测试人物A
    spec = [(0, 300.0, 0)]

faces = []
for i, (axis, width, col) in enumerate(spec):
    x = 40.0 + col * 240.0
    f = {"index": i, "box": [x, 100.0, x + width, 100.0 + width],
         "conf": 0.93, "width": width, "height": width}
    if embed == -1 or embed == i:
        f["embedding_b64"] = enc(vec(axis))
    faces.append(f)
print(json.dumps({"status": "ok", "contract": "fake",
                  "image": {"w": 800, "h": 800, "faces": faces},
                  "elapsed_s": 0.0, "blocked": []}))
'''


def make_fake_face_env(tmp: Path) -> Path:
    """造一个假 face venv：`<dir>/bin/python` 转发到假 worker。"""
    base = tmp / "fake_face_env"
    (base / "bin").mkdir(parents=True, exist_ok=True)
    worker = base / "fake_worker.py"
    worker.write_text(FAKE_WORKER, encoding="utf-8")
    shim = base / "bin" / "python"
    shim.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "{worker}" "$@"\n', encoding="utf-8")
    shim.chmod(0o755)
    return base


def _jpeg(seed: int) -> bytes:
    """一张**真** JPEG（320×240 纯色）—— 浏览器要能解码。"""
    try:
        import io as _io

        from PIL import Image
        buf = _io.BytesIO()
        Image.new("RGB", (320, 240), (60 + seed * 40, 120, 200)).save(buf, "JPEG")
        return buf.getvalue()
    except Exception:
        return b"\xff\xd8\xff\xe0" + bytes([seed]) * 64


def photo(marker: str, seed: int = 1) -> dict:
    """给 `set_input_files` 用的照片：真 JPEG 后面跟一个标记。

    标记在 JPEG 的 EOI 之后，浏览器解码不受影响；假 worker 只认标记。
    """
    return {"name": f"{marker.lower()}.jpg", "mimeType": "image/jpeg",
            "buffer": _jpeg(seed) + marker.encode("ascii")}


def seed_db(db: Path, data_dir: Path) -> None:
    """造一个有人脸、但一个参考人物都没有的库。

    三个人：
      axis 0（测试人物A）  —— 素材1（3 帧）、素材2（2 帧）           = 5 张脸
      axis 1（编剧）  —— 素材2（2 帧）、素材3（2 帧）           = 4 张脸
      axis 2（别人）  —— 素材3（1 帧）                          = 1 张脸
    素材2 的第 0 帧里两个人同时出现（同一帧的两张脸必须归给不同的人）。
    """
    import zipfile

    import faces as fcs
    import mini_media_db as mdb

    rel = "frames/aa/bb.zip"
    zpath = data_dir / rel
    zpath.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(str(zpath), "w", zipfile.ZIP_STORED) as z:
        for fi in range(4):
            z.writestr(f"{fi:03d}.jpg", _jpeg(fi))
        z.writestr("meta.json", json.dumps({
            "algo_ver": 2, "tier": "standard", "sha256": "x",
            "duration_s": 10.0, "frame_count": 4,
            "frames": [{"idx": i, "member": f"{i:03d}.jpg", "t": 1.0 + i * 3.0}
                       for i in range(4)],
        }))

    def face(axis: int, conf: float = 0.9, tilt: float = 0.0) -> dict:
        """tilt：往第 5 维加一点分量 —— 让这张脸跟参考照片只有 0.39 左右像。

        用来测「精细」档：0.35 收它，0.42 不收它。
        """
        v = vec(axis)
        if tilt:
            v[5] += tilt
        return {"box": [10.0, 10.0, 90.0, 90.0], "conf": conf,
                "embedding": v}

    plan = {
        # 素材1 第 2 帧是「换了个妆造 / 侧脸」：标准档收、精细档不收
        "CAM0001.MOV": {0: [face(0)], 1: [face(0)], 2: [face(0, tilt=2.5)]},
        "CAM0002.MOV": {0: [face(0), face(1)], 1: [face(0)], 2: [face(1)]},
        "CAM0003.MOV": {0: [face(1), face(2)], 1: [face(1)]},
    }

    con = mdb.connect(str(db))
    fcs.ensure_face_schema(con)
    for i, (name, frames) in enumerate(plan.items()):
        con.execute(
            "INSERT INTO assets(path, sha256, size_bytes, mtime) VALUES(?,?,?,?)",
            (name, f"sha_{i}", 100, 1700000000.0 + i))
        aid = int(con.execute(
            "SELECT asset_id FROM assets WHERE path=?", (name,)).fetchone()[0])
        con.execute(
            "INSERT INTO assets_fts(rowid, path, path_rev, tags) VALUES(?,?,?,?)",
            (aid, name, name[::-1], ""))
        con.execute(
            "INSERT OR REPLACE INTO frame_sets"
            "(asset_id, sha256, zip_path, frame_count, duration_s, algo_ver,"
            " tier, total_bytes, meta_json) VALUES(?,?,?,?,?,?,?,?,?)",
            (aid, f"sha_{i}", rel, 4, 10.0, 2, "standard", 200,
             json.dumps({"frames": [{"idx": k, "t": 1.0 + k * 3.0}
                                    for k in range(4)]})))
        rows = [{"frame_idx": fidx, "faces": fl}
                for fidx, fl in sorted(frames.items())]
        fcs.write_faces(con, aid, rows, sha256=f"sha_{i}",
                        params=fcs.params_signature(1280, 0.5, 32))
    con.commit()
    con.close()


def db_state(db: Path) -> dict:
    """直接从库里读「谁是谁的」—— 界面说归好了不算，库里得真是那样。"""
    import mini_media_db as mdb

    con = mdb.connect(str(db))
    try:
        persons = {int(r[0]): r[1] for r in
                   con.execute("SELECT person_id, name FROM people_refs")}
        faces: dict = {}
        for pid, n in con.execute(
                "SELECT person_id, count(*) FROM face_detections "
                "GROUP BY person_id"):
            faces[None if pid is None else int(pid)] = int(n)
        photos: dict[int, int] = {}
        pending: dict[int, int] = {}
        for pid, n, p in con.execute(
                "SELECT person_id, count(*), sum(embedding IS NULL) "
                "FROM people_ref_photos GROUP BY person_id"):
            photos[int(pid)] = int(n)
            pending[int(pid)] = int(p or 0)
        thresholds = {int(r[0]): r[1] for r in
                      con.execute("SELECT person_id, threshold FROM people_refs")}
        manual = {int(r[0]): int(r[1]) for r in con.execute(
            "SELECT person_id, sum(person_manual) FROM face_detections "
            "WHERE person_id IS NOT NULL GROUP BY person_id")}
        return {"persons": persons, "faces": faces, "photos": photos,
                "pending": pending, "thresholds": thresholds, "manual": manual}
    finally:
        con.close()


def photo_axis(db: Path, photo_id: int) -> int:
    """某张参考照片的特征落在哪个人身上（argmax 维）。"""
    import faces as fcs
    import mini_media_db as mdb

    con = mdb.connect(str(db))
    try:
        blob = con.execute("SELECT embedding FROM people_ref_photos "
                           "WHERE photo_id=?", (int(photo_id),)).fetchone()[0]
    finally:
        con.close()
    if blob is None:
        return -1
    v = fcs.decode_vec(blob)
    return max(range(len(v)), key=lambda i: v[i])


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

    tmp = Path(tempfile.mkdtemp(prefix="mmuirefs-"))
    try:
        root = tmp / "素材"
        root.mkdir(parents=True)
        for name in ("CAM0001.MOV", "CAM0002.MOV", "CAM0003.MOV"):
            (root / name).write_bytes(b"\x00" * 100)
        data_dir = root / ".素材库"
        data_dir.mkdir(parents=True, exist_ok=True)
        db = data_dir / "mini_media.db"
        seed_db(db, data_dir)
        # 假 face venv：服务器子进程继承这个环境变量
        os.environ["MINIMEDIA_FACE_ENV"] = str(make_fake_face_env(tmp))

        with TestServer(root, db, tmp / "cache", data_dir=data_dir) as srv:
            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                page = browser.new_page(viewport={"width": 1440, "height": 1000})
                errors = console_errors_filtered(page)
                failed = failed_requests_filtered(page)

                # 打开原文件 / 在访达中显示会真的弹 QuickTime 和访达 ——
                # 测试里必须拦下来，只验证「请求打对了」。
                opened: list[dict] = []
                revealed: list[dict] = []
                page.route("**/api/open-asset", lambda route: (
                    opened.append(json.loads(route.request.post_data or "{}")),
                    route.fulfill(status=200, content_type="application/json",
                                  body=json.dumps({"opened": "fake"}))
                )[1])
                page.route("**/api/reveal-asset", lambda route: (
                    revealed.append(json.loads(route.request.post_data or "{}")),
                    route.fulfill(status=200, content_type="application/json",
                                  body=json.dumps({"revealed": "fake"}))
                )[1])

                page.goto(srv.base, wait_until="domcontentloaded")
                page.wait_for_timeout(900)
                page.click("#tab-vision")
                page.wait_for_timeout(1000)

                # ── M. 模式切换 + 排版 ──
                R.section("M. 「按人物」模式 + 排版")
                R.check_true("有「+ 新增人物」按钮",
                             page.query_selector("#btn-person-new") is not None, "")
                # ⚠️ 阶段39：「管理…」按钮**删掉了** ——
                #    管理（补照片 / 改档位 / 删除 / 重算）合并进
                #    「+ 新增人物」弹窗里的「参考人物」板块。
                R.check_true("没有「管理…」按钮了",
                             page.query_selector("#btn-person-manage") is None, "")
                R.check_true("没有单独的「参考人物管理」弹窗了",
                             page.query_selector("#refs-modal") is None, "")
                R.check_true("人物选择器一开始是藏着的",
                             page.eval_on_selector(
                                 "#person-picker",
                                 "e => e.classList.contains('hidden')"), "")
                page.click("#vmode-person")
                page.wait_for_timeout(1200)
                R.check_true("切了之后人物选择器露出来",
                             not page.eval_on_selector(
                                 "#person-picker",
                                 "e => e.classList.contains('hidden')"), "")
                boxes = page.evaluate("""() => {
                  // ⚠️ 阶段38：人物搜索框挪到了**搜索框那一行**
                  //    （#person-search-form），三个任务按钮也在那一行
                  //    （#vision-search-row）—— 旧的 #vision-task-row 没了。
                  const sel = '#vision-mode-switch button, #person-search-form,'
                    + ' #btn-person-new,'
                    + ' #person-chips button, #vision-search-row button';
                  return [...document.querySelectorAll(sel)].map(e => {
                    const r = e.getBoundingClientRect();
                    const cs = getComputedStyle(e);
                    return {text: (e.innerText || '').trim().replace(/\\s+/g, ' '),
                            x: r.x, y: r.y, w: r.width, h: r.height,
                            fs: parseFloat(cs.fontSize),
                            clip: e.scrollWidth - e.clientWidth,
                            hidden: e.offsetParent === null};
                  }).filter(b => !b.hidden && b.w > 0 && b.h > 0);
                }""")
                small = [f"{b['text']}({b['fs']}px)" for b in boxes if b["fs"] < 14]
                R.check_true("所有按钮的字 ≥ 14px（看得清）", not small, str(small))
                clipped = [f"{b['text']}(+{b['clip']}px)" for b in boxes
                           if b["clip"] > 1]
                R.check_true("没有按钮的文字被裁掉", not clipped, str(clipped))
                overlaps = []
                for i in range(len(boxes)):
                    for j in range(i + 1, len(boxes)):
                        a, b = boxes[i], boxes[j]
                        ox = min(a["x"] + a["w"], b["x"] + b["w"]) - max(a["x"], b["x"])
                        oy = min(a["y"] + a["h"], b["y"] + b["h"]) - max(a["y"], b["y"])
                        if ox > 1 and oy > 1:
                            overlaps.append(f"{a['text']} × {b['text']}")
                R.check_true("按钮之间没有互相压住", not overlaps, str(overlaps))

                # ── E. 空状态 ──
                R.section("E. 还没有参考人物")
                title = (page.inner_text("#vision-empty-title") or "").strip()
                R.check_true("空状态说「还没有参考人物」",
                             "还没有参考人物" in title, title)
                chips = (page.inner_text("#person-chips") or "").strip()
                R.check_true("「其他」chip 显示 10 张脸",
                             "其他" in chips and "10" in chips, chips)

                # ── A. 识别人脸跑完 → 自动弹「新增人物」──
                R.section("A. 识别人脸完成 → 自动弹出「新增人物」")
                fake = {"job_id": 91, "status": "RUNNING", "progress": 0.33,
                        "done": 1, "total": 3,
                        "face_done": 1, "face_total": 3, "face_faces": 5,
                        "face_failed": 0}
                page.route("**/api/face", lambda route: route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps({"job_id": 91, "status": "PENDING",
                                     "reused": False, "total": 3,
                                     "root": str(root)})))
                page.route("**/api/jobs/91", lambda route: route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps(dict(fake), ensure_ascii=False)))
                page.click("#btn-face-scan")
                page.wait_for_timeout(1500)
                # ⚠️ 阶段36：进度文字写在**人脸自己那一行**里
                ptext = (page.inner_text("#vt-summary-face") or "").strip()
                R.check_true("进度文字显示「已识别 1 / 3」",
                             "1 / 3" in ptext, ptext)
                fake.update({"status": "DONE", "progress": 1.0, "done": 3,
                             "face_done": 3, "face_faces": 10})
                page.wait_for_selector("#new-person-modal:not(.hidden)",
                                       timeout=8000)
                res = (page.inner_text("#np-result") or "").strip()
                R.check_true("弹窗里写着「人脸识别完成」",
                             "人脸识别完成" in res, res)
                page.click("#btn-np-cancel")
                page.wait_for_timeout(600)
                R.check_true("点「取消」关掉弹窗",
                             page.eval_on_selector(
                                 "#new-person-modal",
                                 "e => e.classList.contains('hidden')"), "")

                # ── N1. 新增人物：测试人物A ──
                R.section("N1. 新增人物「测试人物A」（2 张照片）")
                page.click("#btn-person-new")
                page.wait_for_selector("#new-person-modal:not(.hidden)")
                R.check_true("没选照片时「创建并归类」是灰的",
                             page.is_disabled("#btn-np-create"), "")
                # ⚠️ 阶段39：没有「阈值」输入框了 —— 档位就是阈值。
                R.check_true("弹窗里没有「阈值」输入框了",
                             page.query_selector("#np-threshold") is None, "")
                R.check_true("弹窗里没有任何数字输入框",
                             page.query_selector(
                                 "#new-person-modal input[type=number]") is None, "")
                # ⚠️ 阶段40：上面「新增人物」这块的档位**也删掉了** ——
                #    「参考人物」那行里本来就有每个人自己的档位。
                R.check_true("「新增人物」这块没有档位行了",
                             page.query_selector("#np-presets") is None, "")
                R.check_true("弹窗里的档位按钮全在「参考人物」板块里（上面那块没有）",
                             page.evaluate(
                                 "() => [...document.querySelectorAll("
                                 "'#new-person-modal button[data-preset]')]"
                                 ".every(b => b.closest('#refs-modal-body'))"), "")
                page.fill("#np-name", "测试人物A")
                R.check_true("只有名字没照片还是灰的",
                             page.is_disabled("#btn-np-create"), "")
                page.set_input_files("#np-files", [photo("ONE0", 1),
                                                   photo("ONE0", 2)])
                page.wait_for_timeout(400)
                cnt = (page.inner_text("#np-files-count") or "").strip()
                R.check_true("显示「已选 2 张」", "2 张" in cnt, cnt)
                R.check_true("名字 + 照片都有了 → 按钮可点",
                             not page.is_disabled("#btn-np-create"), "")
                page.click("#btn-np-create")
                page.wait_for_function(
                    "() => /认出|没找到/.test("
                    "document.getElementById('np-result').textContent)",
                    timeout=15000)
                res = (page.inner_text("#np-result") or "").strip()
                R.check_true("结果行写「从「其他」里认出 5 张脸」",
                             "认出 5 张脸" in res, res)
                rows = page.query_selector_all("#np-photos > div")
                R.check("两张照片各一行", len(rows), 2)
                R.check_true("每行写「识别到 1 张脸」",
                             all("识别到 1 张脸" in (r.inner_text() or "")
                                 for r in rows),
                             str([r.inner_text() for r in rows]))
                st = db_state(db)
                pid_teng = next(p for p, n in st["persons"].items() if n == "测试人物A")
                R.check("库里：测试人物A 5 张脸", st["faces"].get(pid_teng), 5)
                R.check("库里：其他 5 张脸", st["faces"].get(None), 5)
                R.check("库里：2 张照片", st["photos"].get(pid_teng), 2)
                page.click("#btn-np-cancel")
                page.wait_for_timeout(900)

                # ── C. chips ──
                R.section("C. 名字 chip + 「其他」chip")
                chips = (page.inner_text("#person-chips") or "").strip()
                R.check_true("选择器里出现「测试人物A 2」（2 个素材）",
                             "测试人物A" in chips and "2" in chips, chips)
                R.check_true("「其他」变成 5", "其他" in chips and "5" in chips,
                             chips)

                # ── S. 按人查 ──
                R.section("S. 点名字 → 列出这个人的所有素材")
                page.click("#person-chips button:has-text('测试人物A')")
                page.wait_for_timeout(1500)
                cards = page.query_selector_all("#vision-list > div")
                R.check("渲染出 2 个素材（素材1、素材2）", len(cards), 2)
                # ⚠️ 阶段41：搜人物的结果**不再有那一行摘要**（用户要求）——
                #    数字在共用区的计数行里（「列出 N 个视频」），
                #    关键词在「当前关键词」标签里。
                summary = (page.inner_text("#vision-person-summary") or "").strip()
                R.check_true("工具行里没有「测试人物A：2 个素材」那一行",
                             "测试人物A" not in summary, summary)
                cline = (page.inner_text("#result-count-line") or "").strip()
                R.check_true("共用区的计数行写着「列出 2 个视频」",
                             "列出" in cline and "2" in cline, cline)
                R.check_true("旧的那行统计（#vision-summary）没有结果数字",
                             "测试人物A" not in (page.inner_text("#vision-summary") or "")
                             and "个素材" not in (page.inner_text("#vision-summary") or ""),
                             page.inner_text("#vision-summary") or "")
                body = page.inner_text("#vision-list")
                R.check_true("卡片上有「出现在 第 N 秒」", "出现在 第" in body,
                             body[:300])
                reveal_btns = page.query_selector_all("#vision-list .btn-reveal")
                R.check("每行都有一个「在访达中显示」", len(reveal_btns), 2)
                page.click("#vision-list .btn-thumb")
                page.wait_for_timeout(800)
                R.check("点缩略图打了一次 /api/open-asset", len(opened), 1)
                R.check_true("打开的是这一行的素材文件",
                             bool(opened) and opened[0].get("path", "").endswith(".MOV"),
                             str(opened))
                page.click("#vision-list .btn-reveal")
                page.wait_for_timeout(800)
                R.check("点「在访达中显示」打了一次 /api/reveal-asset",
                        len(revealed), 1)

                # ── O. 「其他」视图 ──
                R.section("O. 「其他」视图")
                page.click("#btn-person-other")
                page.wait_for_timeout(1500)
                orows = page.query_selector_all("#vision-list > div")
                R.check("「其他」里 1 个子簇（都还没聚过类 → 未归簇）",
                        len(orows), 1)
                otext = orows[0].inner_text() if orows else ""
                R.check_true("子簇写着「未归簇」和 5 张脸",
                             "未归簇" in otext and "5 张脸" in otext, otext)
                R.check_true("行上没有「选择人物组…」按钮（改成了多选）",
                             page.query_selector(
                                 "#vision-list .btn-assign-cluster") is None
                             and "选择人物组" not in otext, otext)
                R.check_true("工具条上有「多选」按钮",
                             (page.inner_text("#btn-other-multi") or "").strip()
                             == "多选", page.inner_text("#btn-other-multi") or "")
                page.click("#btn-other-multi")
                page.wait_for_timeout(400)
                R.check("「未归簇」那行开了多选也没有勾选框（不能整堆归人）",
                        len(page.query_selector_all("#vision-list .cluster-cb")), 0)
                page.click("#btn-other-multi")
                page.wait_for_timeout(300)
                # 点缩略图看大图
                page.click("#vision-list > div img")
                page.wait_for_timeout(900)
                R.check_true("大图浮层打开了",
                             not page.eval_on_selector(
                                 "#frame-lightbox",
                                 "e => e.classList.contains('hidden')"), "")
                top = page.evaluate("""() => {
                  const img = document.getElementById('frame-lightbox-img');
                  const r = img.getBoundingClientRect();
                  const el = document.elementFromPoint(r.x + r.width / 2,
                                                       r.y + r.height / 2);
                  return {w: r.width, h: r.height, vw: innerWidth, vh: innerHeight,
                          inLightbox: !!(el && el.closest('#frame-lightbox'))};
                }""")
                R.check_true("大图真的在最上面", top["inLightbox"], str(top))
                R.check_true("大图比缩略图大、没超出屏幕",
                             top["w"] > 200 and top["h"] > 150
                             and top["w"] <= top["vw"] and top["h"] <= top["vh"],
                             str(top))
                page.keyboard.press("Escape")
                page.wait_for_timeout(400)
                R.check_true("按 Esc 关掉大图",
                             page.eval_on_selector(
                                 "#frame-lightbox",
                                 "e => e.classList.contains('hidden')"), "")
                # 进子簇看素材
                page.click("#vision-list .btn-reveal")
                page.wait_for_timeout(1500)
                ocards = page.query_selector_all("#vision-list > div")
                R.check("子簇里有 2 个素材（素材2、素材3）", len(ocards), 2)
                osum = (page.inner_text("#vision-person-summary") or "").strip()
                R.check_true("「其他」视图也没有那一行摘要",
                             "未归簇" not in osum, osum)

                # ── N2. 新增人物：编剧（含一张合影 → 点选哪张脸）──
                R.section("N2. 新增人物「编剧」（含合影 → 点选哪张脸）")
                page.click("#btn-person-new")
                page.wait_for_selector("#new-person-modal:not(.hidden)")
                page.fill("#np-name", "编剧")
                page.set_input_files("#np-files", [photo("ONE1", 3),
                                                   photo("GROUP", 4)])
                page.wait_for_timeout(400)
                page.click("#btn-np-create")
                page.wait_for_function(
                    "() => /认出|没找到/.test("
                    "document.getElementById('np-result').textContent)",
                    timeout=15000)
                res = (page.inner_text("#np-result") or "").strip()
                R.check_true("先按 1 张照片归类：认出 4 张脸",
                             "认出 4 张脸" in res, res)
                R.check_true("并提醒「还有 1 张照片要选脸」",
                             "1 张照片要选脸" in res, res)
                st = db_state(db)
                pid_bian = next(p for p, n in st["persons"].items() if n == "编剧")
                R.check("库里：编剧 4 张脸", st["faces"].get(pid_bian), 4)
                R.check("库里：合影还是「待选脸」",
                        st["pending"].get(pid_bian), 1)

                # 点选哪张脸
                page.click("#np-photos button:has-text('点选哪张脸')")
                page.wait_for_selector("#ref-pick-modal:not(.hidden)")
                boxes_n = page.query_selector_all("#ref-pick-stage .ref-pick-box")
                R.check("合影上画了 3 个脸框", len(boxes_n), 3)
                R.check_true("太小的脸（宽 40）灰掉、不能选",
                             boxes_n[1].is_disabled(), "")
                R.check_true("没选之前「就用这张脸」是灰的",
                             page.is_disabled("#btn-pick-ok"), "")
                page.click("#ref-pick-stage .ref-pick-box >> nth=0")
                page.wait_for_timeout(300)
                chosen = (page.inner_text("#ref-pick-chosen") or "").strip()
                R.check_true("选中后写「选中的脸：宽 300 像素」",
                             "选中的脸" in chosen and "300" in chosen, chosen)
                R.check_true("「就用这张脸」可点了",
                             not page.is_disabled("#btn-pick-ok"), "")
                page.click("#btn-pick-ok")
                page.wait_for_selector("#ref-pick-modal", state="hidden",
                                      timeout=8000)
                page.wait_for_timeout(1500)
                st = db_state(db)
                R.check("库里：合影选完了", st["pending"].get(pid_bian), 0)
                R.check("库里：编剧还是 4 张脸（合影里是他自己）",
                        st["faces"].get(pid_bian), 4)
                R.check("库里：测试人物A没被动（增量）",
                        st["faces"].get(pid_teng), 5)
                R.check("库里：其他只剩 1 张",
                        st["faces"].get(None), 1)
                np_text = (page.inner_text("#np-photos") or "").strip()
                R.check_true("照片行变成「已选定」", "已选定" in np_text, np_text)
                page.click("#btn-np-cancel")
                page.wait_for_timeout(900)
                chips = (page.inner_text("#person-chips") or "").strip()
                R.check_true("选择器里两个人 + 「其他 1」",
                             "测试人物A" in chips and "编剧" in chips
                             and "其他" in chips and "1" in chips, chips)

                # ── R. 「参考人物」板块（在「+新增人物」弹窗里）──
                R.section("R. 「参考人物」板块：补照片（拒收 / 待选脸）")
                # ⚠️ 阶段39：管理功能**合并**进「+新增人物」弹窗了 ——
                #    「参考人物」板块就在「档位」的下面。
                page.click("#btn-person-new")
                page.wait_for_selector("#new-person-modal:not(.hidden)")
                R.check_true("弹窗里有「参考人物」板块",
                             "参考人物" in (page.inner_text("#new-person-modal") or ""),
                             "")
                # 弹窗先开、列表随后才渲染（要先去读一次人物列表）
                page.wait_for_selector("#refs-modal-body > div")
                page.wait_for_timeout(800)
                cnt = (page.inner_text("#refs-modal-count") or "").strip()
                R.check_true("标题行写「共 2 个参考人物 · 其他 1 张脸」",
                             "2 个参考人物" in cnt and "其他 1" in cnt, cnt)
                mrows = page.query_selector_all("#refs-modal-body > div")
                R.check("两行（两个人）", len(mrows), 2)
                imgs = page.query_selector_all("#refs-modal-body img")
                R.check("四个已选脸的照片缩略图都在（每人 2 张）", len(imgs), 4)
                loaded = page.evaluate(
                    "() => [...document.querySelectorAll('#refs-modal-body img')]"
                    ".filter(i => i.complete && i.naturalWidth > 0).length")
                R.check("缩略图真的加载出来了", loaded, 4)

                # ── R0. 阶段40：「参考人物」这一块的排版 ──
                R.section("R0. 「参考人物」板块的排版（阶段40）")
                lay = page.evaluate("""() => {
                  const row = document.querySelector('#refs-modal-body > div');
                  const box = e => { const r = e.getBoundingClientRect();
                                     return {x: Math.round(r.x), y: Math.round(r.y),
                                             w: Math.round(r.width),
                                             h: Math.round(r.height)}; };
                  const name = row.children[2];
                  const btnCol = row.lastElementChild;
                  return {lines: [...name.children].map(box),
                          btns: [...btnCol.children].map(box),
                          leftH: box(name).h, rightH: box(btnCol).h,
                          presetsInName: !!name.querySelector('button[data-preset]'),
                          nameW: box(name).w};
                }""")
                print(f"     左边各行: {[l['h'] for l in lay['lines']]}")
                print(f"     右边按钮: {[(b['h'], b['y']) for b in lay['btns']]}")
                print(f"     左栏高 {lay['leftH']} / 右栏高 {lay['rightH']}")
                R.check_true("档位按钮在名字那一栏里（名字下面）",
                             lay["presetsInName"], "")
                R.check_true("左边四行（名字/统计/提示/档位）",
                             len(lay["lines"]), 4)
                R.check_true("右边三行（撤销人工/补照片/删除）",
                             len(lay["btns"]), 3)
                R.check_true("右边三个格子竖着排（x 一样、y 依次往下）",
                             len({b["x"] for b in lay["btns"]}) == 1
                             and lay["btns"][0]["y"] < lay["btns"][1]["y"]
                             < lay["btns"][2]["y"], str(lay["btns"]))
                # ⚠️ 用户：「将左边的四行行高整体变成右边的三行整体行高」
                R.check("左边四行的总高度 = 右边三行的总高度",
                        lay["leftH"], lay["rightH"])
                R.check_true("名字那一栏够宽（不写死宽度）",
                             lay["nameW"] > 200, str(lay["nameW"]))
                # 列表能一直往下滚
                scroll = page.evaluate("""() => {
                  const e = document.getElementById('refs-modal-body');
                  const cs = getComputedStyle(e);
                  return {oy: cs.overflowY, maxH: cs.maxHeight,
                          sh: e.scrollHeight, ch: e.clientHeight};
                }""")
                print(f"     列表滚动: {scroll}")
                R.check_true("参考人物列表自己可以滚（overflow-y: auto）",
                             scroll["oy"] == "auto", str(scroll))
                R.check_true("列表有最大高度（不会把弹窗撑爆）",
                             scroll["maxH"] not in (None, "none"), str(scroll))
                # 底部按钮：创建并归类在最左，重算在它右边，返回在最右
                foot = page.evaluate("""() => {
                  const btns = [...document.querySelectorAll(
                    '#new-person-modal .px-5.bg-slate-50 button')];
                  return btns.map(b => ({text: b.innerText.trim(),
                                         x: Math.round(b.getBoundingClientRect().x),
                                         cls: b.className}));
                }""")
                print(f"     底部按钮: {foot}")
                texts = [f["text"] for f in foot]
                R.check_true("底部有「创建并归类」「重算」「返回」",
                             "创建并归类" in texts and "重算" in texts
                             and "返回" in texts, str(texts))
                R.check_true("「创建并归类」在最左边",
                             foot[0]["text"] == "创建并归类", str(texts))
                R.check_true("「重算」在「创建并归类」右边",
                             foot[1]["text"] == "重算", str(texts))
                R.check_true("「返回」在最右边",
                             foot[-1]["text"] == "返回", str(texts))
                R.check_true("「返回」没有「看画面」字样（改名了）",
                             "看画面" not in texts[-1], texts[-1])
                R.check_true("「返回」和「重算」的按钮框一样",
                             foot[1]["cls"] == foot[-1]["cls"],
                             f"{foot[1]['cls']} != {foot[-1]['cls']}")

                # 阈值三档：换档 → 只重算这一个人 → 再换回标准
                mpresets = page.query_selector_all("#refs-modal-body button[data-preset]")
                R.check("管理弹窗里每人三个档位按钮", len(mpresets), 6)
                page.click("#refs-modal-body button[data-preset='rough'] >> nth=0")
                page.wait_for_function(
                    "() => /按新阈值重新归类/.test("
                    "document.getElementById('refs-modal-status').textContent)",
                    timeout=15000)
                page.wait_for_timeout(800)
                st = db_state(db)
                R.check("点「粗略」→ 库里测试人物A的阈值变成 0.30",
                        st["thresholds"].get(pid_teng), 0.30)
                R.check("粗略：测试人物A还是 5 张脸", st["faces"].get(pid_teng), 5)
                R.check("粗略：编剧没被动（只重算这一个人）",
                        st["faces"].get(pid_bian), 4)
                R.check_true("「粗略」按钮是选中状态",
                             "bg-blue-600" in (page.get_attribute(
                                 "#refs-modal-body button[data-preset='rough']",
                                 "class") or ""), "")
                page.click("#refs-modal-body button[data-preset='fine'] >> nth=0")
                page.wait_for_function(
                    "() => /按新阈值重新归类/.test("
                    "document.getElementById('refs-modal-status').textContent)",
                    timeout=15000)
                page.wait_for_timeout(800)
                mstatus = (page.inner_text("#refs-modal-status") or "").strip()
                R.check_true("状态行说「比之前少 1 张」", "少 1 张" in mstatus,
                             mstatus)
                st = db_state(db)
                R.check("点「精细」→ 库里测试人物A的阈值变成 0.42",
                        st["thresholds"].get(pid_teng), 0.42)
                R.check("精细：测试人物A少收 1 张（那张只有 0.39 像）",
                        st["faces"].get(pid_teng), 4)
                R.check("精细：退回去的那张进了「其他」",
                        st["faces"].get(None), 2)
                R.check("精细：编剧没被动", st["faces"].get(pid_bian), 4)
                page.click("#refs-modal-body button[data-preset='standard'] >> nth=0")
                page.wait_for_function(
                    "() => /按新阈值重新归类/.test("
                    "document.getElementById('refs-modal-status').textContent)",
                    timeout=15000)
                page.wait_for_timeout(800)
                st = db_state(db)
                R.check("点「标准」→ 阈值回到 0.35",
                        st["thresholds"].get(pid_teng), 0.35)
                R.check("标准：测试人物A又回到 5 张", st["faces"].get(pid_teng), 5)
                R.check("标准：「其他」回到 1 张", st["faces"].get(None), 1)

                # 补一张没脸的照片 + 一张合影
                with page.expect_file_chooser() as fc_info:
                    page.click("#refs-modal-body button:has-text('补照片') >> nth=0")
                fc_info.value.set_files([photo("NOFACE", 5), photo("GROUP0", 6)])
                page.wait_for_function(
                    "() => /待选脸|认出|没有变化/.test("
                    "document.getElementById('refs-modal-status').textContent)",
                    timeout=15000)
                page.wait_for_timeout(1200)
                st = db_state(db)
                R.check("库里：测试人物A现在 3 张照片（没脸的那张拒收了）",
                        st["photos"].get(pid_teng), 3)
                R.check("库里：1 张待选脸", st["pending"].get(pid_teng), 1)
                R.check_true("管理弹窗里出现「待选脸」按钮",
                             page.query_selector(
                                 "#refs-modal-body button:has-text('待选脸')")
                             is not None, "")
                page.click("#refs-modal-body button:has-text('待选脸')")
                page.wait_for_selector("#ref-pick-modal:not(.hidden)")
                boxes_n = page.query_selector_all("#ref-pick-stage .ref-pick-box")
                R.check("从管理弹窗打开也能画脸框（2 张脸）", len(boxes_n), 2)
                page.click("#ref-pick-stage .ref-pick-box >> nth=0")
                page.wait_for_timeout(300)
                page.click("#btn-pick-ok")
                page.wait_for_selector("#ref-pick-modal", state="hidden",
                                      timeout=8000)
                page.wait_for_timeout(1500)
                st = db_state(db)
                R.check("库里：选完了", st["pending"].get(pid_teng), 0)
                R.check("库里：测试人物A还是 5 张脸（补照片不丢人）",
                        st["faces"].get(pid_teng), 5)
                R.check("库里：其他还是 1 张", st["faces"].get(None), 1)

                # ── T. 每行只有档位，没有阈值输入框 ──
                R.section("T. 参考人物每行只有档位（没有阈值输入框）")
                th = page.query_selector_all(
                    "#refs-modal-body input[type=number]")
                R.check("参考人物行里没有阈值输入框了", len(th), 0)
                # 阈值不是任何一个档位时 → 该行标出「自定义」，三个档位都不选中
                page.evaluate("""async (pid) => {
                  await fetch(API + '/api/people-refs/' + pid, {
                    method: 'PATCH',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({threshold: 0.5})});
                  await loadRefs();
                  renderRefsModal();
                }""", pid_bian)
                page.wait_for_timeout(1200)
                body_text = (page.inner_text("#refs-modal-body") or "")
                R.check_true("阈值不在档位里 → 该行标出「自定义」",
                             "自定义" in body_text, body_text[:200])
                R.check_true("三个档位都不选中",
                             not page.evaluate(
                                 "() => [...document.querySelectorAll("
                                 "'#refs-modal-body button[data-preset]')]"
                                 ".slice(3).some(b => b.className.includes('bg-blue-600'))"),
                             "")
                R.check("库里：编剧的阈值是 0.5",
                        db_state(db)["thresholds"].get(pid_bian), 0.5)
                # 改回标准档
                page.evaluate("""async (pid) => {
                  await fetch(API + '/api/people-refs/' + pid, {
                    method: 'PATCH',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({preset: 'standard'})});
                  await loadRefs();
                  renderRefsModal();
                }""", pid_bian)
                page.wait_for_timeout(1200)
                R.check("改回标准档 → 库里回到 0.35",
                        db_state(db)["thresholds"].get(pid_bian), 0.35)

                # ── R2. 删掉一张参考照片 ──
                R.section("R2. 删掉一张参考照片")
                photos_before = db_state(db)["photos"].get(pid_teng)
                page.click("#refs-modal-body button[title='删掉这张照片'] >> nth=0")
                page.wait_for_selector("#project-modal:not(.hidden)")
                page.click("#pm-actions button:has-text('删掉')")
                page.wait_for_function(
                    "() => /按新阈值重新归类/.test("
                    "document.getElementById('refs-modal-status').textContent)",
                    timeout=15000)
                page.wait_for_timeout(800)
                st = db_state(db)
                R.check("照片少了一张", st["photos"].get(pid_teng),
                        photos_before - 1)
                R.check("删照片不影响认领的脸（还是那批人）",
                        st["faces"].get(pid_teng), 5)
                R.check("其他人的脸没被动", st["faces"].get(pid_bian), 4)

                # ── F. 「重算」：勾选（可多选）→ 一起重算 + 进度条 ──
                R.section("F. 「重算」：勾选多选 → 一起重算（进度条）")
                R.check_true("有「重算」按钮",
                             page.query_selector("#btn-refs-recalc") is not None, "")
                R.check_true("没有「全部重算」按钮了",
                             page.query_selector("#btn-refs-full") is None, "")
                cbs = page.query_selector_all(
                    "#refs-modal-body input[type=checkbox]")
                R.check("每一行前面有一个多选框", len(cbs), 2)

                # F1：只勾一个 → 只重算这一个人
                page.click("#refs-modal-body input[type=checkbox] >> nth=0")
                page.wait_for_timeout(300)
                R.check("勾了一个", page.evaluate("() => refSel.size"), 1)
                page.click("#btn-refs-recalc")
                page.wait_for_function(
                    "() => !refRecalc.active && refRecalc.job.length === 1",
                    timeout=30000)
                page.wait_for_timeout(800)
                R.check("只重算了勾的那个人（一条进度条）",
                        len(page.query_selector_all(
                            "#refs-recalc-progress .np-bar")), 1)
                mstatus = (page.inner_text("#refs-modal-status") or "").strip()
                R.check_true("状态行写了「按新阈值重新归类」",
                             "按新阈值重新归类" in mstatus, mstatus)
                R.check_true("进度条显示「完成」",
                             "完成" in (page.inner_text("#refs-recalc-progress")
                                        or ""),
                             page.inner_text("#refs-recalc-progress") or "")
                st = db_state(db)
                R.check("没勾的人（编剧）没被动",
                        st["faces"].get(pid_bian), 4)

                # F2：勾两个 → 两条进度条 + 「排队中」
                # ⚠️ 用一个慢一点的假实现，好观察「排队中」的样子 ——
                #    真的那个接口是同步的，几十毫秒就跑完了，看不到中间态。
                page.evaluate("""() => {
                  window.__origReassign = reassignPerson;
                  reassignPerson = async (pid) => {
                    await new Promise(r => setTimeout(r, 1500));
                    return {person: {faces: 0, assets: 0}, stats: {}};
                  };
                }""")
                page.click("#refs-modal-body input[type=checkbox] >> nth=1")
                page.wait_for_timeout(300)
                R.check("勾了两个", page.evaluate("() => refSel.size"), 2)
                page.click("#btn-refs-recalc")
                page.wait_for_selector("#refs-recalc-progress .np-bar")
                page.wait_for_timeout(500)
                labels = page.eval_on_selector_all(
                    "#refs-recalc-progress > div",
                    "els => els.map(e => e.innerText.replace(/\\s+/g, ' ').trim())")
                print(f"     进度条: {labels}")
                R.check("勾了两个人 → 两条进度条", len(labels), 2)
                R.check_true("一条在重算、另一条「排队中」",
                             any("排队中" in t for t in labels)
                             and any("重算中" in t for t in labels), str(labels))
                R.check_true("重算的时候「重算」按钮是灰的",
                             page.is_disabled("#btn-refs-recalc"), "")
                # 关掉弹窗 → 「+新增人物」按钮上出现小圆圈
                page.click("#btn-np-cancel")
                page.wait_for_timeout(400)
                R.check_true("任务在跑 → 「+新增人物」按钮上有小圆圈",
                             page.is_visible("#btn-person-new-spin"), "")
                # 再打开 → 进度条还在
                page.click("#btn-person-new")
                page.wait_for_selector("#new-person-modal:not(.hidden)")
                page.wait_for_timeout(900)
                R.check_true("重开弹窗 → 进度条还在（没消失）",
                             len(page.query_selector_all(
                                 "#refs-recalc-progress .np-bar")) >= 1, "")
                page.wait_for_function("() => !refRecalc.active", timeout=30000)
                page.wait_for_timeout(900)
                R.check_true("全部做完后进度条显示「完成」",
                             (page.inner_text("#refs-recalc-progress") or "").count("完成") >= 2,
                             page.inner_text("#refs-recalc-progress") or "")
                R.check_true("做完了 → 小圆圈灭了",
                             not page.is_visible("#btn-person-new-spin"), "")
                # 换回真的实现
                page.evaluate("() => { reassignPerson = window.__origReassign; }")

                # ── D. 删除 ──
                R.section("D. 删除人物 → 脸退回「其他」")
                page.click("#refs-modal-body button:has-text('删除') >> nth=1")
                page.wait_for_selector("#project-modal:not(.hidden)")
                page.click("#pm-actions button:has-text('删除')")
                page.wait_for_timeout(1500)
                st = db_state(db)
                R.check_true("库里：编剧没了", pid_bian not in st["persons"], "")
                R.check("库里：他的 4 张脸退回「其他」", st["faces"].get(None), 5)
                mrows = page.query_selector_all("#refs-modal-body > div")
                R.check("「参考人物」板块里剩 1 行", len(mrows), 1)
                # ⚠️ 阶段39：没有「⬅️返回」按钮了 —— 用底部的「返回「看画面」」关窗。
                R.check_true("没有「⬅️返回」按钮了",
                             page.query_selector("#btn-refs-back") is None, "")
                page.click("#btn-np-cancel")
                page.wait_for_timeout(1200)
                R.check_true("点「返回「看画面」」关掉弹窗",
                             page.eval_on_selector(
                                 "#new-person-modal",
                                 "e => e.classList.contains('hidden')"), "")
                chips = (page.inner_text("#person-chips") or "").strip()
                R.check_true("选择器里只剩测试人物A + 「其他 5」",
                             "测试人物A" in chips and "编剧" not in chips
                             and "其他" in chips and "5" in chips, chips)

                # ── Q. 搜索框 ──
                R.section("Q. 搜索框：按名字找人")
                page.fill("#person-search-input", "测试人物A")
                page.press("#person-search-input", "Enter")
                page.wait_for_timeout(1500)
                cards2 = page.query_selector_all("#vision-list > div")
                R.check("列出测试人物A的所有素材（2 个）", len(cards2), 2)
                R.check_true("搜到的名字在选择器里是选中状态",
                             "bg-blue-600" in (page.get_attribute(
                                 "#person-chips button:has-text('测试人物A')",
                                 "class") or ""), "")
                page.fill("#person-search-input", "查无此人")
                page.press("#person-search-input", "Enter")
                page.wait_for_timeout(1000)
                etitle = (page.inner_text("#vision-empty-title") or "").strip()
                R.check_true("搜不到的人说「没有叫…的人」",
                             "没有叫" in etitle and "查无此人" in etitle, etitle)

                # ── V. 人工归类（「选择人物组」）──
                R.section("V. 「其他」里人工把一个簇放进某个人")
                import sqlite3
                con_v = sqlite3.connect(str(db))
                con_v.execute("UPDATE face_detections SET cluster_id=7 "
                              "WHERE person_id IS NULL")
                # 那个「别人」单独算一个簇（多选用）
                con_v.execute(
                    "UPDATE face_detections SET cluster_id=9 WHERE asset_id="
                    "(SELECT asset_id FROM assets WHERE path='CAM0003.MOV') "
                    "AND frame_idx=0 AND face_idx=1")
                con_v.commit()
                con_v.close()
                # ⚠️ 阶段49：搜人物的搜索框现在有**自己的搜索历史下拉**了，
                #    上面 `fill("#person-search-input", …)` 聚焦它的时候下拉就开了，
                #    而那个下拉正好**盖住**下面这一行（「+新增人物 / 其他」那些）。
                #    真人用户点「其他」是没问题的（mousedown 先把下拉收掉，
                #    click 才落到按钮上），但 Playwright 的可点性检查更严 ——
                #    这里显式按一下 Esc 把下拉收掉。
                page.keyboard.press("Escape")
                page.wait_for_timeout(300)
                page.click("#btn-person-other")
                page.wait_for_timeout(1800)
                vrows = page.query_selector_all("#vision-list > div")
                R.check("「其他」里 2 个簇", len(vrows), 2)
                R.check("没开多选时没有勾选框",
                        len(page.query_selector_all("#vision-list .cluster-cb")), 0)
                R.check_true("没开多选时「选择人物组…」是藏着的",
                             page.eval_on_selector(
                                 "#btn-other-assign",
                                 "e => e.classList.contains('hidden')"), "")
                # 点「多选」→ 每个簇前面冒出勾选框
                page.click("#btn-other-multi")
                page.wait_for_timeout(500)
                R.check("开了多选：每个簇前面一个勾选框",
                        len(page.query_selector_all("#vision-list .cluster-cb")), 2)
                R.check_true("按钮变成「取消多选」",
                             (page.inner_text("#btn-other-multi") or "").strip()
                             == "取消多选", page.inner_text("#btn-other-multi") or "")
                R.check_true("没勾的时候「选择人物组…」是灰的",
                             page.is_disabled("#btn-other-assign"), "")
                stext = (page.inner_text("#other-select-text") or "").strip()
                R.check_true("提示「勾上要归的簇」", "勾上" in stext, stext)
                # 勾两个簇 → 工具条 → 一次性归人
                page.check("#vision-list .cluster-cb >> nth=0")
                page.wait_for_timeout(300)
                stext = (page.inner_text("#other-select-text") or "").strip()
                R.check_true("工具条写「已选 1 个簇 · 4 张脸」",
                             "1 个簇" in stext and "4 张脸" in stext, stext)
                page.check("#vision-list .cluster-cb >> nth=1")
                page.wait_for_timeout(300)
                stext = (page.inner_text("#other-select-text") or "").strip()
                R.check_true("再勾一个 → 「已选 2 个簇 · 5 张脸」",
                             "2 个簇" in stext and "5 张脸" in stext, stext)
                page.uncheck("#vision-list .cluster-cb >> nth=1")
                page.wait_for_timeout(300)
                stext = (page.inner_text("#other-select-text") or "").strip()
                R.check_true("取消勾选 → 回到 1 个簇", "1 个簇" in stext, stext)
                # 点整行也能勾（不用非去点那个小方框）
                page.click("#vision-list > div:nth-child(2) h3")
                page.wait_for_timeout(300)
                stext = (page.inner_text("#other-select-text") or "").strip()
                R.check_true("点整行也能勾上 → 2 个簇", "2 个簇" in stext, stext)
                page.click("#btn-other-assign")
                page.wait_for_selector("#assign-cluster-modal:not(.hidden)")
                ac_text = (page.inner_text("#ac-info") or "").strip()
                R.check_true("弹窗里写着「2 个簇」和 5 张脸",
                             "2 个簇" in ac_text and "5 张脸" in ac_text, ac_text)
                R.check_true("弹窗里写着模型觉得最像谁", "最像" in ac_text, ac_text)
                pbtns = page.query_selector_all("#ac-persons button")
                R.check("弹窗里列出可选的人物", len(pbtns), 1)
                page.click("#ac-persons button")
                page.wait_for_timeout(2500)
                st = db_state(db)
                R.check("人工归类：3 张脸放进来了（同帧的 2 张被跳过）",
                        st["faces"].get(pid_teng), 8)
                R.check("人工归类：3 张打了人工标记",
                        st["manual"].get(pid_teng), 3)
                R.check("「其他」还剩 2 张（同帧被跳过的那些还在）",
                        st["faces"].get(None), 2)
                R.check_true("归完之后工具条还在（多选还开着，接着勾）",
                             not page.eval_on_selector(
                                 "#other-select-bar",
                                 "e => e.classList.contains('hidden')"), "")
                R.check("勾选框也还在（剩下 2 张脸，在 2 个簇里）",
                        len(page.query_selector_all("#vision-list .cluster-cb")), 2)
                page.click("#btn-other-multi")
                page.wait_for_timeout(400)
                R.check("点「取消多选」→ 勾选框收起来",
                        len(page.query_selector_all("#vision-list .cluster-cb")), 0)

                # 撤销人工
                R.section("V2. 撤销人工归类")
                # ⚠️ 阶段39：管理功能合并进「+新增人物」弹窗了。
                page.click("#btn-person-new")
                page.wait_for_selector("#new-person-modal:not(.hidden)")
                page.wait_for_selector("#refs-modal-body > div")
                page.wait_for_timeout(700)
                mtext = (page.inner_text("#refs-modal-body") or "")
                R.check_true("「参考人物」板块里写着「3 张人工放入」",
                             "3 张人工放入" in mtext, mtext[:200])
                page.click("#refs-modal-body button:has-text('撤销人工')")
                page.wait_for_selector("#project-modal:not(.hidden)")
                page.click("#pm-actions button:has-text('撤销')")
                page.wait_for_timeout(1800)
                st = db_state(db)
                R.check("撤销人工：3 张退回「其他」（一共 5 张）",
                        st["faces"].get(None), 5)
                R.check("撤销人工：演员甲回到 5 张", st["faces"].get(pid_teng), 5)
                R.check("撤销人工：人工标记清了", st["manual"].get(pid_teng, 0), 0)

                # ── H. 不打架 ──
                R.section("H. 控制台")
                # 「没脸的照片被拒收」是接口**故意**回的 400，浏览器会记一条
                # "Failed to load resource"，那不是页面出错
                js_err = [e for e in errors
                          if not ("/photos?" in e and "400" in e)]
                R.check_true("没有 JS 报错", not js_err, str(js_err))
                # 「没脸的照片被拒收」是接口**故意**回的 400，不算失败请求
                bad = [f for f in failed
                       if not ("/photos?" in f and "HTTP 400" in f)]
                R.check_true("没有失败请求", not bad, str(bad))
                browser.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    return R.finish()


if __name__ == "__main__":
    if os.environ.get("MM_UI_INNER") == "1":
        sys.exit(inner_main())
    sys.exit(main())
