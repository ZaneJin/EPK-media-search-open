"""EPK数据库的**版本号** —— 全应用只有这一份。

⚠️ **为什么单独一个文件**：
以前版本号只写在 `build_app.sh` 里的一行 `VERSION="1.0.0"`。
问题是「版本号」这东西天生**到处都要出现**：

| 出现在哪 | 谁填的 |
|---|---|
| 打包后的 .app（Finder「显示简介」→ 版本） | `build_app.sh` 写进 `Info.plist` |
| 界面里的「设置」面板 | 前端调 `/api/version` |
| GitHub 的 tag / Release | 手动打 |
| README 的徽标 | 手动写 |

分散在各处 = **迟早有一处忘了改**（界面上写着 1.0.0，打出来的包是 0.9.0，
用户报 bug 的时候都不知道自己跑的是哪个版本）。

所以：**版本号只在这里改一次**，其余全从这儿取。

⚠️ **构建日期不写在这儿** —— 写死就会过期。
要构建日期就读本文件的修改时间（打包/复制的时候它就是那天的）。

⚠️ **别在这里 import 任何东西** —— 这个文件要被 `build_app.sh` 用
一行 `python -c` 读出来，必须是**纯标准库、零依赖**。
"""
from __future__ import annotations

import sys
from pathlib import Path

# ── 版本号（改版本就改这一行）──────────────────────────────
VERSION = "1.0.0"

# ── 应用名（界面标题、设置面板、.app 的显示名）─────────────
APP_NAME = "EPK数据库"

# ── 构建日期（从本文件的修改时间算，不写死）────────────────
def build_date() -> str:
    """这个版本是什么时候构建出来的（`YYYY-MM-DD`）。

    ⚠️ 取的是**本文件的修改时间** —— 打包（`build_app.sh` 会把源码拷到
    临时目录）或复制这份代码的时候，它就是那天的日期。
    写死的话会永远停在第一次写的那天。

    ⚠️ **打包版会走 fallback**：
    PyInstaller 把源码塞进 `PYZ.pyz`，磁盘上**没有** `version.py` 这份文件，
    `Path(__file__).stat()` 会直接抛 `FileNotFoundError`
    （`__file__` 指向的是 `…/Contents/Frameworks/version.py`，那个路径是假的）。
    所以拿不到就用**可执行文件自己的修改时间** ——
    那正是这次打包的时间。
    """
    import time
    try:
        mtime = Path(__file__).stat().st_mtime
    except OSError:
        mtime = Path(sys.executable).stat().st_mtime
    return time.strftime("%Y-%m-%d", time.localtime(mtime))
