#!/usr/bin/env python3
"""阶段6：原生文件夹选择器的单元测试。

**不弹真对话框** —— 全部 mock subprocess。
理由：真对话框会阻塞测试进程（等人点），CI 里更是永远跑不完。
真对话框的行为由 test_picker_real.py 手动验证一次。

跑法：
    python3 -I tests/test_picker.py
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
STAGE0_DIR = TESTS_DIR.parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
if str(STAGE0_DIR) not in sys.path:
    sys.path.insert(0, str(STAGE0_DIR))

from _common import Report  # noqa: E402

import pickdir  # noqa: E402


class FakeProc:
    """假装是 subprocess.CompletedProcess。"""

    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def patch_run(monkey_result=None, monkey_exc=None):
    """把 pickdir.subprocess.run 换掉，记录调用参数。"""
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append({"cmd": cmd, "kwargs": kwargs})
        if monkey_exc is not None:
            raise monkey_exc
        return monkey_result

    return calls, fake_run


def main() -> int:
    r = Report("阶段6 原生文件夹选择器")
    real_run = pickdir.subprocess.run

    try:
        # ---------- 1. 正常选中 ----------
        r.section("正常路径")
        calls, fake = patch_run(FakeProc(0, "/Users/someone/Movies\n"))
        pickdir.subprocess.run = fake
        got = pickdir.pick_folder()
        r.check("选中后返回绝对路径",
                got, "/Users/someone/Movies")
        r.check_true("确实调用了 osascript",
                     calls and calls[0]["cmd"][0] == "osascript",
                     f"cmd={calls[0]['cmd'] if calls else None}")
        r.check_true("用了 capture_output（否则拿不到路径）",
                     calls[0]["kwargs"].get("capture_output") is True,
                     str(calls[0]["kwargs"].keys()))
        r.check_true("传了 timeout（否则会永久占住线程）",
                     "timeout" in calls[0]["kwargs"],
                     str(calls[0]["kwargs"].keys()))

        # ---------- 2. 用户取消 ----------
        r.section("用户取消")
        # 实测 macOS 的取消长这样：退出码非 0，stderr 里带 (-128)
        calls, fake = patch_run(
            FakeProc(1, "", "0:17: execution error: 用户已取消。 (-128)"))
        pickdir.subprocess.run = fake
        got = pickdir.pick_folder()
        r.check("取消返回 None（不是抛异常）", got, None)

        # 换个系统版本：直接用 -128 当退出码
        calls, fake = patch_run(FakeProc(-128, "", ""))
        pickdir.subprocess.run = fake
        got = pickdir.pick_folder()
        r.check("退出码就是 -128 时也算取消", got, None)

        # ---------- 3. 真正的错误 ----------
        r.section("错误处理")
        calls, fake = patch_run(FakeProc(1, "", "osascript: some real error"))
        pickdir.subprocess.run = fake
        try:
            pickdir.pick_folder()
            r.check_true("非取消的错误应该抛 PickerError", False, "没抛异常")
        except pickdir.PickerError as e:
            r.check_true("非取消的错误抛 PickerError", True)
            r.check_true("错误信息里带原因",
                         "some real error" in str(e), str(e))

        # osascript 不存在（非 macOS）
        calls, fake = patch_run(monkey_exc=FileNotFoundError())
        pickdir.subprocess.run = fake
        try:
            pickdir.pick_folder()
            r.check_true("osascript 缺失应该抛 PickerError", False, "没抛异常")
        except pickdir.PickerError as e:
            r.check_true("osascript 缺失抛 PickerError", True)
            r.check_true("错误信息提到 macOS",
                         "macOS" in str(e), str(e))

        # 超时
        calls, fake = patch_run(
            monkey_exc=subprocess.TimeoutExpired(cmd="osascript", timeout=5))
        pickdir.subprocess.run = fake
        try:
            pickdir.pick_folder(timeout=5)
            r.check_true("超时应该抛 PickerError", False, "没抛异常")
        except pickdir.PickerError as e:
            r.check_true("超时抛 PickerError", True)
            r.check_true("错误信息提到超时", "秒" in str(e), str(e))

        # ---------- 4. 路径处理 ----------
        r.section("路径处理")
        # 返回带 ~ 的路径应该被展开
        calls, fake = patch_run(FakeProc(0, "~/Movies\n"))
        pickdir.subprocess.run = fake
        got = pickdir.pick_folder()
        r.check_true("返回的 ~ 被展开成绝对路径",
                     got is not None and not got.startswith("~")
                     and got.startswith("/"), f"got={got!r}")

        # 空输出 + 退出码 0 → 当成取消
        calls, fake = patch_run(FakeProc(0, "   \n"))
        pickdir.subprocess.run = fake
        got = pickdir.pick_folder()
        r.check("空输出当成取消", got, None)

        # ---------- 5. 默认定位目录 ----------
        r.section("默认定位")
        calls, fake = patch_run(FakeProc(0, "/tmp\n"))
        pickdir.subprocess.run = fake
        pickdir.pick_folder(default_dir="/tmp")
        script = calls[0]["cmd"][-1]
        r.check_true("脚本里有 default location",
                     "default location" in script, script)
        r.check_true("脚本里有提示语",
                     "选择要扫描的文件夹" in script, script)

        # 目录不存在 → 不带 default location（否则 AppleScript 会报错）
        calls, fake = patch_run(FakeProc(0, "/tmp\n"))
        pickdir.subprocess.run = fake
        pickdir.pick_folder(default_dir="/这个路径不存在/xyz")
        script = calls[0]["cmd"][-1]
        r.check_true("目录不存在时不带 default location",
                     "default location" not in script, script)

        # 路径里有引号 → 跳过定位，别把 AppleScript 字符串搞坏
        calls, fake = patch_run(FakeProc(0, "/tmp\n"))
        pickdir.subprocess.run = fake
        pickdir.pick_folder(default_dir='/tmp/带"引号"的目录')
        script = calls[0]["cmd"][-1]
        r.check_true("路径含引号时跳过 default location",
                     "default location" not in script, script)

    finally:
        pickdir.subprocess.run = real_run

    return r.finish()


if __name__ == "__main__":
    sys.exit(main())
