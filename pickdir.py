#!/usr/bin/env python3
"""阶段6：调用 macOS 原生「选择文件夹」对话框。

为什么用 osascript 而不是让用户在网页里填路径：
- 用户手上有一个几万个文件的素材夹，让他手动敲路径既慢又容易打错。
- macOS 自带的选择器支持「新建文件夹」「浏览外置硬盘」「前往文件夹」，
  比任何自造的输入框都好用。

为什么不用 <input type="file" webkitdirectory>：
浏览器出于安全考虑**不会暴露真实的绝对路径**，只会给出相对路径和文件列表，
拿不到「/Volumes/某某/…」这种路径。这个产品需要的是磁盘上的真实位置，
所以只能走原生对话框。

只依赖标准库 + osascript（macOS 自带），不引入任何第三方依赖。

对外只暴露两个东西：
- pick_folder()  —— 弹对话框，返回用户选的路径（用户取消则返回 None）
- PickerError   —— 对话框开不出来时的异常，带明确原因
"""
from __future__ import annotations

import subprocess
from pathlib import Path

# 用户取消时 osascript 的错误编号。
# AppleScript 里「用户取消」的错误编号是 -128。
# 实测 stderr 形如： 0:17: execution error: 用户已取消。 (-128)
_CANCEL_ERRNO = -128

_PROMPT = "选择要扫描的文件夹"


class PickerError(Exception):
    """原生对话框打不开（osascript 缺失、超时、非 macOS 等）。"""


def _is_cancel(stderr: str, returncode: int) -> bool:
    """判断 osascript 是不是因为「用户点了取消」而退出。

    两条依据，任意一条命中就算取消：
    1. stderr 里出现错误编号 -128
    2. 返回码就是 -128（有些系统版本直接把它当退出码）
    """
    if returncode == _CANCEL_ERRNO:
        return True
    return f"({_CANCEL_ERRNO})" in stderr or str(_CANCEL_ERRNO) in stderr


def _build_script(default_dir: str | None) -> str:
    """拼 AppleScript。

    default_dir：对话框初始定位到的目录。传当前配置里的 root 最顺手，
    用户点开就能看到上次扫的地方，而不是从磁盘根目录开始找。
    """
    if default_dir:
        d = Path(default_dir).expanduser()
        # 路径里有引号或反斜杠会破坏 AppleScript 字符串 —— 直接跳过定位，
        # 总比整个对话框开不出来强。
        if d.is_dir() and '"' not in str(d) and "\\" not in str(d):
            return (f'POSIX path of (choose folder with prompt "{_PROMPT}" '
                    f'default location (POSIX file "{d}"))')
    return f'POSIX path of (choose folder with prompt "{_PROMPT}")'


def pick_folder(default_dir: str | None = None,
                timeout: float = 300.0) -> str | None:
    """弹 macOS 原生「选择文件夹」对话框。

    返回：
      - 用户选中的文件夹**绝对路径**（已展开 ~、已 resolve）
      - None：用户点了「取消」

    抛 PickerError：对话框开不出来（osascript 不存在 / 超时 / 权限问题）。

    default_dir：对话框初始定位到的目录。
    timeout：等待用户操作的上限（秒）。不给上限的话，
    一个挂着的对话框会永久占住 API 的一个工作线程。
    """
    script = _build_script(default_dir)

    try:
        proc = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except FileNotFoundError as exc:
        raise PickerError(
            "找不到 osascript —— 原生文件夹选择器只能在 macOS 上用"
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise PickerError(
            f"选择对话框超过 {int(timeout)} 秒没有响应，已放弃"
        ) from exc

    stderr = (proc.stderr or "").strip()

    if proc.returncode != 0:
        if _is_cancel(stderr, proc.returncode):
            return None
        raise PickerError(f"osascript 失败：{stderr or proc.returncode}")

    picked = (proc.stdout or "").strip()
    if not picked:
        # 有输出为空但退出码为 0 的情况 —— 当成取消处理，
        # 总比返回空字符串让下游去解析一个坏路径强。
        return None

    # AppleScript 返回的可能是带 ~ 的路径，展开 + 绝对化。
    try:
        return str(Path(picked).expanduser().resolve())
    except OSError:
        # resolve() 失败（比如路径已被删除）—— 原样返回，让调用方判断。
        return picked
