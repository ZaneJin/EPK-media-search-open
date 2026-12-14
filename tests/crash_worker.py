#!/usr/bin/env python3
"""崩溃模拟器：在抽第 N 个视频时「猝死」。

用法：
    MM_CRASH_AFTER=8 MM_ROOT=... MM_DB=... MM_CACHE=... \
        python3 -I crash_worker.py

用 os._exit() 而不是抛异常 ——
抛异常的话 finally 会跑、连接会正常关闭，那是「优雅退出」不是「崩溃」。
os._exit() 直接跳进程，模拟的是断电 / 被 kill -9：
SQLite 得靠 WAL 自己恢复。

这个脚本是 test_crash.py 的子进程，别单独跑。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

# ⚠️ 不能用 os.getcwd() —— 子进程的 cwd 未必是 stage0。
#    从 __file__ 推导，跟调用方在哪个目录无关。
STAGE0 = Path(__file__).resolve().parent.parent
if str(STAGE0) not in sys.path:
    sys.path.insert(0, str(STAGE0))

import mini_media_db as m  # noqa: E402
import thumbs as T  # noqa: E402

CRASH_AFTER = int(os.environ.get("MM_CRASH_AFTER", "0"))
ROOT = os.environ["MM_ROOT"]
DB = os.environ["MM_DB"]
CACHE = Path(os.environ["MM_CACHE"])

# 包一层，抽够 N 个就「猝死」
count = {"n": 0}
_orig = T.make_video_thumb


def crashing(src, dst, size=T.THUMB_SIZE):
    if count["n"] >= CRASH_AFTER:
        sys.stderr.write(f"[crash] 第 {count['n']} 个抽帧时猝死\n")
        sys.stderr.flush()
        print(f"EXTRACTED={count['n']}", flush=True)
        os._exit(9)   # 等价于 kill -9：不跑 finally、不关连接
    count["n"] += 1
    return _orig(src, dst, size)


T.make_video_thumb = crashing

con = m.connect(DB)
stats = T.ensure_thumbs(con, ROOT, CACHE)
# 报告这一轮真正抽了多少个帧 —— 用来验证「同一个视频不会被抽两遍」。
print(f"EXTRACTED={count['n']}", flush=True)
print("正常跑完:", stats)
con.close()
