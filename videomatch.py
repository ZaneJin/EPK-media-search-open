#!/usr/bin/env python3
"""「哪些文件是视频」的**唯一**判定 + 它对应的 SQL 片段（阶段52）。

### 为什么单独一个模块

以前「按扩展名筛视频」这个 SQL 在**四个文件**里各写了一遍
（`api.py` / `transcript.py` / `vision.py` / `vision_pipeline.py`），
四份都写成：

    lower(substr(path, -4)) IN ('.mov','.mp4','.mxf','.m4v','.avi','.mkv','.webm')

而那个写法**只对三个字母的扩展名成立**：

    SELECT substr('a/b/x.webm', -4);   -- 'webm'（**没有点**）

`'webm'` 永远匹配不上 `'.webm'` → .webm 的视频**永远不算视频**：
转写、画面检测、算向量、识别人脸，全都悄悄跳过它。

复制粘贴的写法一旦有 bug，就是四处一起错 —— 所以收拢到一处。

### 为什么用 LIKE 而不是 substr

`substr(path, -N)` 的 N 是写死的，可扩展名有长有短
（`.mov` 三个字母、`.webm` 四个字母），固定 N 必然切错。
`LIKE '%.ext'` 天然按**结尾**匹配，扩展名多长都对。

### 依赖

**只依赖标准库** —— `vision.py` / `transcript.py` 这些「纯标准库」模块
可以放心 import 它（它们不能 import `videoframe`：
那会把核心层拖进派生数据层）。
"""

from __future__ import annotations

# 视频扩展名（**不带点**，小写）。
#
# ⚠️ 跟 videoframe.VIDEO_EXTS 一致 —— 那边是「能不能抽帧」，
#    这边是「算不算视频」。两个用途不同，但**列表必须一样**：
#    不一样的话会出现「能抽帧但不算视频」「算了视频但抽不了帧」这种鬼事。
VIDEO_EXTS = ("mov", "mp4", "mxf", "m4v", "avi", "mkv", "webm")


def video_ext_sql(column: str = "path") -> str:
    """按扩展名筛视频的 SQL 片段（大小写不敏感）。

    column 是列名（默认 ``path``）。

    用法：

        con.execute("SELECT count(*) FROM assets WHERE " + video_ext_sql())

    ⚠️ 返回的片段里**没有问号占位符** —— 扩展名是写死在代码里的常量，
       不是用户输入，插进 SQL 不会有注入问题（而且 LIKE 的通配符
       `%` / `_` 在扩展名里不会出现）。
    """
    return "(" + " OR ".join(
        f"lower({column}) LIKE '%.{ext}'" for ext in VIDEO_EXTS) + ")"


def video_ext_args(column: str = "path") -> tuple[str, ...]:
    """跟 :func:`video_ext_sql` 配套的**参数化**写法。

    有些地方（api.py 的 /api/sync/pending）习惯用问号占位符。
    这里的参数就是 ``%.mov`` 这样的模式串。

    返回 (SQL 片段, 参数元组) —— 片段里的问号数量跟参数数量一致。
    """
    sql = "(" + " OR ".join(
        f"lower({column}) LIKE ?" for _ in VIDEO_EXTS) + ")"
    args = tuple(f"%.{ext}" for ext in VIDEO_EXTS)
    return sql, args
