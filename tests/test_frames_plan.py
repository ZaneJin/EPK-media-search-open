#!/usr/bin/env python3
"""阶段10：抽帧规则（按视频长度规划抽帧点）的单元测试。

跑法：
    python3 -I tests/test_frames_plan.py

测什么：
  A. 帧数随时长单调不减（不能出现「视频变长帧数反而变少」）
  B. 短视频（≤1 分钟）2~5 帧；长视频（6~10 分钟）10~12 帧
  C. 采样点全部落在视频时长内（1.1 秒那种极端情况也不能算出 1.5 秒）
  D. 采样点确实避开了片头片尾
  E. 边界值不炸（0 / 负数 / None / 极短 / 极长）
  F. 均匀性（相邻采样点的间距大致相等）
  G. 两档（standard / fine）各自都成立，且 fine 帧数更多
"""
from __future__ import annotations

import sys
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
STAGE0_DIR = TESTS_DIR.parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
if str(STAGE0_DIR) not in sys.path:
    sys.path.insert(0, str(STAGE0_DIR))

from _common import Report  # noqa: E402

R = Report("阶段10 抽帧规则")


def main() -> int:
    import videoframe as vf

    # ── A. 单调性 ──
    R.section("A. 帧数随时长单调不减")
    prev_n = 0
    prev_d = 0.0
    bad = []
    d = 0.5
    while d <= 3600:
        n = vf.frame_count(d)
        if n < prev_n:
            bad.append(f"{prev_d:.1f}s→{prev_n} 帧, {d:.1f}s→{n} 帧（变少了）")
        prev_n, prev_d = n, d
        d *= 1.15
    R.check_true("帧数从不减少", not bad, "; ".join(bad[:3]))

    # ── B. 你要的两档 ──
    R.section("B. 短视频 / 长视频的帧数")
    short = [(d, vf.frame_count(d)) for d in (1.1, 5, 10, 20, 30, 45, 60)]
    for dur, n in short:
        print(f"     {dur:>5.1f}s → {n} 帧")
    R.check_true("短视频（≤1 分钟）帧数在 2~5 之间",
                 all(2 <= n <= 5 for _, n in short), str(short))
    long_ = [(d, vf.frame_count(d)) for d in (360, 420, 480, 540, 600)]
    for dur, n in long_:
        print(f"     {dur:>5.1f}s → {n} 帧")
    R.check_true("长视频（6~10 分钟）帧数在 10~12 之间",
                 all(10 <= n <= 12 for _, n in long_), str(long_))
    R.check("超长视频封顶", vf.frame_count(7200),
            vf.tier_params("standard")["count_max"])

    # ── C. 采样点不越界 ──
    R.section("C. 采样点不越界")
    over = []
    for dur in [0.2, 0.5, 1.1, 2, 3, 5, 8, 13, 21, 34, 55, 89, 144, 233, 377,
                610, 987, 1597, 2584, 3600]:
        for t in vf.plan_frames(dur):
            if t < 0 or t > dur:
                over.append(f"{dur}s → {t:.2f}s 越界")
    R.check_true("所有采样点都在视频时长内", not over, "; ".join(over[:5]))

    # 1.1 秒的短视频曾经算出 1.5 秒（片头 2 + 片尾 1 超过了视频长度）
    R.check_true("1.1 秒的短视频不越界",
                 all(t <= 1.1 for t in vf.plan_frames(1.1)),
                 str(vf.plan_frames(1.1)))
    R.check("1.1 秒的短视频有 2 帧", len(vf.plan_frames(1.1)), 2)

    # ── D. 避开片头片尾 ──
    R.section("D. 采样点避开片头片尾")
    for dur in (10, 60, 180, 360, 600):
        head, tail, usable = vf._frame_window(dur)
        pts = vf.plan_frames(dur)
        R.check_true(f"{dur}s：第一个点在片头之后",
                     pts[0] >= head - 1e-6, f"head={head:.1f} pts[0]={pts[0]:.1f}")
        R.check_true(f"{dur}s：最后一个点在片尾之前",
                     pts[-1] <= dur - tail + 1e-6,
                     f"tail={tail:.1f} pts[-1]={pts[-1]:.1f} dur={dur}")

    # ── E. 边界值 ──
    R.section("E. 边界值不炸")
    R.check("时长 None → 0 帧", len(vf.plan_frames(None)), 0)
    R.check("时长 0 → 0 帧", len(vf.plan_frames(0)), 0)
    R.check("时长负数 → 0 帧", len(vf.plan_frames(-5)), 0)
    R.check("时长 None → 帧数下限", vf.frame_count(None),
            vf.tier_params("standard")["count_min"])
    R.check_true("极短（0.1 秒）不越界",
                 all(0 <= t <= 0.1 for t in vf.plan_frames(0.1)),
                 str(vf.plan_frames(0.1)))
    R.check("极长（3 小时）帧数封顶",
            vf.frame_count(10800), vf.tier_params("standard")["count_max"])

    # ── F. 均匀性 ──
    R.section("F. 采样点均匀")
    for dur in (60, 360, 600):
        pts = vf.plan_frames(dur)
        gaps = [pts[i + 1] - pts[i] for i in range(len(pts) - 1)]
        spread = (max(gaps) - min(gaps)) / max(gaps) if gaps else 0
        R.check_true(f"{dur}s：间距均匀（极差 ≤5%）", spread <= 0.05,
                     f"间距={['%.1f' % g for g in gaps]}")

    # ── G. 两档 ──
    R.section("G. 两档（standard / fine）")
    # 两档的规则各自都要成立
    for tier in ("standard", "fine"):
        p = vf.tier_params(tier)
        # 单调不减
        prev_n, prev_d, bad = 0, 0.0, []
        d = 0.5
        while d <= 3600:
            n = vf.frame_count(d, tier)
            if n < prev_n:
                bad.append(f"{prev_d:.1f}s→{prev_n}, {d:.1f}s→{n}")
            prev_n, prev_d = n, d
            d *= 1.15
        R.check_true(f"{tier}: 帧数从不减少", not bad, "; ".join(bad[:3]))
        # 不越界
        over = []
        for dur in (0.2, 1.1, 5, 30, 60, 360, 600, 3600, 10800):
            for t in vf.plan_frames(dur, tier):
                if t < 0 or t > dur:
                    over.append(f"{dur}s → {t:.2f}s")
        R.check_true(f"{tier}: 采样点都不越界", not over, "; ".join(over[:5]))
        # 上下限
        R.check(f"{tier}: 超长视频封顶在 count_max",
                vf.frame_count(10800, tier), p["count_max"])
        R.check(f"{tier}: None → count_min",
                vf.frame_count(None, tier), p["count_min"])
        # 均匀
        pts = vf.plan_frames(600, tier)
        gaps = [pts[i + 1] - pts[i] for i in range(len(pts) - 1)]
        spread = (max(gaps) - min(gaps)) / max(gaps) if gaps else 0
        R.check_true(f"{tier}: 10 分钟视频的采样点均匀", spread <= 0.05,
                     f"间距={['%.1f' % g for g in gaps]}")

    # fine 必须比 standard 多（不然「精细」就没意义了）
    for dur in (60, 180, 360, 600, 1800):
        n_s = vf.frame_count(dur, "standard")
        n_f = vf.frame_count(dur, "fine")
        R.check_true(f"{dur}s：fine 比 standard 多",
                     n_f > n_s, f"std={n_s} fine={n_f}")

    # 非法档位 → 兜底到默认档（不能让整个程序崩）
    R.check("非法档位兜底成 standard",
            vf.frame_count(600, "off"), vf.frame_count(600, "standard"))
    R.check("非法档位不会炸",
            len(vf.plan_frames(600, "off")),
            len(vf.plan_frames(600, "standard")))

    return R.finish()


if __name__ == "__main__":
    sys.exit(main())
