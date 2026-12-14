#!/usr/bin/env python3
"""跑全部测试。

用法：
    python3 -I tests/run_all.py
    python3 -I tests/run_all.py --no-ui     # 跳过需要 Playwright 的
    python3 -I tests/run_all.py test_crash.py test_codecs.py

每个测试是独立进程 —— 一个挂了不影响别的，
而且能模拟「从干净状态跑」的真实情况。

退出码：0 = 全过，1 = 有失败。
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
PROJECT_DIR = TESTS_DIR.parent

# 顺序有讲究：便宜的先跑，快的失败能早点暴露。
ALL_TESTS = [
    ("test_regress.py", "回归（图片缩略图 + 5.4 + 版本号）", False),
    ("test_picker.py", "阶段6 原生文件夹选择器", False),
    ("test_library.py", "阶段7 数据目录（单元）", False),
    ("test_data_dir.py", "阶段7 数据目录（端到端）", False),
    ("test_project.py", "阶段8 新建/打开项目", False),
    ("test_project_name.py", "修复 换数据目录后项目名被冲掉", False),
    ("test_data_dir_rules.py", "阶段26 数据目录的三条规则", False),
    ("test_jobs_missing_table.py", "修复 新建/打开项目后任务表缺失（同步 500）", False),
    ("test_job_kind_guard.py", "阶段37 任务复用分种类（后端）", False),
    ("test_worker_crash.py", "修复 worker 崩溃后任务卡在「运行中」", False),
    ("test_pause.py", "阶段9 暂停/断点续跑/取消", False),
    ("test_clear_paused.py", "阶段9 补 一键清掉断电遗留任务", False),
    ("test_scan_projects.py", "阶段8 补 扫盘找项目", False),
    ("test_open_asset.py", "阶段8 补 点卡片打开原文件", False),
    ("test_video_frame.py", "阶段5.1 视频抽帧", False),
    ("test_codecs.py", "阶段5.1 多编码兼容性", False),
    ("test_crash.py", "阶段5.1 崩溃恢复", False),
    ("test_frames_plan.py", "阶段10 抽帧点规划（单元）", False),
    ("test_frames.py", "阶段10 并发抽帧引擎", False),
    ("test_frame_tier.py", "阶段10 抽帧档位", False),
    ("test_dark_frame.py", "阶段18 黑帧过滤", False),
    ("test_vectors.py", "阶段19 视觉向量（SigLIP）", False),
    ("test_vector_job.py", "阶段19 补 向量任务控制（进度/暂停/继续）", False),
    ("test_transcript.py", "阶段11 转写存储与检索（纯标准库）", False),
    ("test_vision.py", "阶段15 视觉识别/空镜（纯标准库）", False),
    ("test_manual_tags.py", "阶段20 人工标签（审核敏感）", False),
    ("test_faces.py", "阶段21 人脸（存储 / 聚类 / 按人查，纯标准库）", False),
    ("test_face_job.py", "阶段21 补 人脸任务控制（进度/暂停/继续/取消）", False),
    ("test_people_refs.py", "阶段21b 参考人物（存储层，纯标准库）", False),
    ("test_trash.py", "阶段23 回收站 + 变动检测（纯标准库）", False),
    ("test_trash_expire.py", "阶段27 回收站自动过期（30 天）", False),
    ("test_sync_api.py", "阶段23 同步 + 回收站 HTTP 层", False),
    ("test_asr_estimate.py", "阶段25 转写前空间 / 时间预估（纯标准库）", False),
    ("test_asr_estimate_api.py", "阶段25 转写前空间预估 HTTP 层", False),
    ("test_content_filter.py", "阶段29 「搜说过的内容」带筛选（HTTP 层）", False),
    ("test_paging.py", "阶段30 结果分页（HTTP 层）", False),
    ("test_search_history.py", "阶段31 搜索历史（HTTP 层）", False),
    ("test_asr_pipeline.py", "阶段11 转写管线（端到端，需 AI 环境）", False),
    ("test_ui_video.py", "阶段5.1 前端 UI", True),
    ("test_ui_broken.py", "阶段5.1 抽帧失败的表现", True),
    ("test_ui_project.py", "阶段8 新建/打开项目 UI", True),
    ("test_ui_pause.py", "阶段9 暂停/断点续跑 UI", True),
    ("test_ui_clear_paused.py", "阶段9 补 一键清掉断电遗留任务 UI", True),
    ("test_ui_scan_projects.py", "阶段8 补 扫盘找项目 UI", True),
    ("test_ui_open_asset.py", "阶段8 补 点卡片打开原文件 UI", True),
    ("test_ui_frames.py", "阶段10 抽帧档位 UI", True),
    ("test_ui_content.py", "阶段12 内容搜索 UI", True),
    ("test_ui_content_filter.py", "阶段29 内容搜索带筛选 UI", True),
    ("test_ui_paging.py", "阶段30 行高一致 + 分页 UI", True),
    ("test_ui_search_history.py", "阶段31 搜索历史 + 按钮配色 UI", True),
    ("test_ui_vision.py", "阶段15b 看画面板块 UI", True),
    ("test_ui_scene.py", "阶段19 按画面内容搜 UI", True),
    ("test_ui_vision_tier.py", "阶段35 看画面 · 同步素材选档位 UI", True),
    ("test_ui_vision_tasks.py", "阶段36 看画面 · 三条进度行 + 换档位自动重跑 UI", True),
    ("test_ui_vision_layout.py", "阶段38 看画面 · 工具行重排（三个按钮到搜索框右边）UI", True),
    ("test_ui_vision_refs_modal.py", "阶段39–41 看画面 · 工具行 + 合并后的参考人物弹窗 UI", True),
    ("test_ui_asr_board.py", "阶段37 转写进度条只留在搜台词板块 UI", True),
    ("test_ui_manual_tags.py", "阶段20 审核敏感徽标 UI", True),
    ("test_ui_person_refs.py", "阶段21b 按参考照片归类 UI", True),
    ("test_ui_data_dir.py", "阶段26 换数据目录的确认框 UI", True),
    ("test_ui_sync.py", "阶段23 素材变动同步 + 回收站 UI", True),
    ("test_ui_settings_panel.py", "阶段27 设置面板卡片框 UI", True),
    ("test_ui_filter_panel.py", "阶段28 筛选瘦身 + 目录树 + 删重复文件 UI", True),
    ("test_ui_layout.py", "阶段16 界面重排 UI", True),
    ("test_ui_stage16b.py", "阶段16 补 取消收尾 + 板块隔离 UI", True),
    ("test_ui_asr_estimate.py", "阶段25 转写前空间预估 UI", True),
    ("test_ui_empty_library.py", "阶段44 空库时别弹「所有视频都 X 过了」 UI", True),
    ("test_ui_scan_errors.py", "阶段45 失败文件提示框 · 逐条删除 UI", True),
    ("test_scan_progress.py", "阶段46 进度：完成一个显示一个", False),
    ("test_ui_clear_running.py", "阶段47 清空目录 · 正在跑的任务 UI", True),
    ("test_ui_dismiss_paused.py", "阶段48 「不再提醒」只藏提示，不取消进度条 UI", True),
    ("test_dismiss_job.py", "阶段48 「不再提醒」后端（只打标记，不取消）", False),
    ("test_jobs_same_db.py", "阶段48 补 后端：同一个库不能死锁（realpath）", False),
    ("test_ui_sync_banner.py", "阶段49 点「同步」「稍后」→ 提示条两个板块都隐藏", True),
    ("test_ui_vision_history.py", "阶段49 看画面三个功能各有一份搜索记录", True),
    ("test_ui_project_switch.py", "阶段50 提示条两个板块 / 取消真的取消 / 换项目清空一切", True),
    ("test_vision_paging.py", "阶段51 后端：看画面三个接口的分页", False),
    ("test_ui_vision_paging.py", "阶段51 前端 UI：看画面的三个功能都有翻页", True),
    ("test_phase52.py", "阶段52 审计问题（.xml 边车 / 拍摄日期 / 数据目录 / .webm / 空镜可信度）", False),
    ("test_ui_phase52.py", "阶段52 前端 UI：帧太少 → 空镜判定不可靠的提示", True),
    ("test_phase53.py", "阶段53 搜台词：点缩略图跳到上一句开头（后端）", False),
    ("test_ui_phase53.py", "阶段53 前端 UI：点缩略图跳到上一句开头", True),
    ("test_ui_phase54.py", "阶段54 前端 UI：五个列表的缩略图尺寸统一", True),
    ("test_phase55.py", "阶段55 配置搬出代码目录 + 模型目录可配（打包前置）", False),
    ("test_ui_phase55.py", "阶段55 前端 UI：设置面板的模型目录卡片", True),
    ("test_ui_phase55b.py", "阶段55 补充小修改：改名 EPK数据库", True),
    ("test_phase56.py", "阶段56 桌面外壳（pywebview）+ 应用 logo", False),
    ("test_ui_phase56b.py", "阶段56 补充：三个状态块不能同时露出来 + 端口提示", True),
    ("test_phase57.py", "阶段57 打包成 .app（单实例 / 日志 / 授权 / CORS）", False),
    ("test_ui_phase58.py", "阶段58 簇内多选（素材级）+ 返回按钮", True),
    ("test_ui_phase61.py", "阶段61 筛选只对当前功能生效", True),
]


def venv_python() -> str:
    candidate = PROJECT_DIR / ".venv" / "bin" / "python"
    if candidate.is_file():
        return str(candidate)
    return sys.executable


def main(argv: list[str]) -> int:
    no_ui = "--no-ui" in argv
    only = [a for a in argv if not a.startswith("--")]

    if only:
        selected = [t for t in ALL_TESTS if t[0] in only or
                    Path(t[0]).stem in only]
    else:
        selected = [t for t in ALL_TESTS if not (no_ui and t[2])]

    if not selected:
        print(f"没有匹配的测试。可选：{[t[0] for t in ALL_TESTS]}")
        return 1

    print(f"用 {venv_python()} 跑 {len(selected)} 个测试套件\n")

    results: list[tuple[str, bool, float, str]] = []
    for name, title, needs_ui in selected:
        print("\n" + "━" * 62)
        print(f"▶ {title}  ({name})")
        print("━" * 62, flush=True)   # flush！否则下面的子进程输出会插到前面
        t0 = time.time()
        env = dict(os.environ)
        # 让 UI 测试自己找 playwright
        env.setdefault("MM_PW_PYTHON", os.environ.get("MM_PW_PYTHON", ""))
        # ⚠️ 默认数据目录指到**临时目录** —— 2026-12-07 加。
        #    默认目录是用户真实的数据（~/Library/Application Support/mini-media），
        #    测试要是碰了它，就会把自己的数据搬进用户的库、
        #    还可能把用户的索引顶掉（实测踩过一次）。
        #    放在系统临时目录里 —— 不能放项目里（那是源码仓库）。
        env.setdefault("MM_DEFAULT_DATA_DIR", str(
            Path(tempfile.gettempdir()) / "mini-media-tests" / "default-data-dir"))
        proc = subprocess.run([venv_python(), "-I", str(TESTS_DIR / name)],
                              env=env)
        elapsed = time.time() - t0
        ok = proc.returncode == 0
        results.append((title, ok, elapsed, name))
        print(flush=True)

    print("\n" + "═" * 62)
    print("汇总")
    print("═" * 62)
    n_ok = sum(1 for _, ok, _, _ in results if ok)
    for title, ok, elapsed, name in results:
        mark = "✅" if ok else "❌"
        print(f"  {mark} {title:32} {elapsed:6.1f}s  {name}")
    print("─" * 62)
    print(f"  {n_ok}/{len(results)} 个套件通过")
    return 0 if n_ok == len(results) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
