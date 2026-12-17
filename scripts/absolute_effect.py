#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""absolute_effect.py —— 把合并相对效应用本地事件率换算为绝对效应，并按「预注册决策阈值」判读。

来源：ct- 情报 IMP-1215-01（Ann Intern Med 2026 PSA 筛查 SR/MA 的阈值前置做法）。
纪律（与 ct-base 溯源规则一致）：
  * 阈值必须在看数据前设定，本脚本只做换算与判读，不生成阈值；
  * 结论表述由「点估计是否越过阈值 + 确定性等级」共同决定，**统计显著性不单独作为结论依据**；
  * 区间宽度用于提示 DL / HKSJ 等合并方法的不确定性，不替代确定性评级。

用法：
  python scripts/absolute_effect.py --rr 0.74 --ci-low 0.64 --ci-high 0.85 \
      --control-risk 0.015 --threshold-per-1000 1 --certainty moderate --outcome "前列腺癌死亡"

  --self-test  内置断言，返回 SELFTEST OK
"""
import argparse
import json
import sys

WORD = {"high": "有把握", "moderate": "很可能", "low": "可能", "verylow": "难以确定"}


def per1000(risk):
    return risk * 1000.0


def absolute(rr, lo, hi, control_risk):
    """返回每千人绝对差值（>0 表示干预组更少发生事件）及区间。"""
    base = per1000(control_risk)
    point = base * (1.0 - rr)
    # 事件减少方向：rr<1 时上界由 ci-low 决定（效应最大），下界由 ci-high 决定（效应最小）
    if rr <= 1.0:
        low = base * (1.0 - hi)
        high = base * (1.0 - lo)
    else:
        low = base * (1.0 - hi)
        high = base * (1.0 - lo)
    return point, low, high


def judge(point, low, high, threshold, certainty):
    crossed_point = abs(point) >= threshold if point > 0 else False
    crossed_lower = low >= threshold
    if crossed_lower:
        verdict = "越过阈值（区间下限已过线）"
        strength = 2
    elif crossed_point:
        verdict = "点估计越过阈值，但区间跨线（稳健性不足）"
        strength = 1
    else:
        verdict = "未越过阈值"
        strength = 0
    word = WORD.get(certainty, "可能")
    if strength == 2:
        statement = "%s每千人至少%s %.2f 例（区间 %.2f–%.2f）" % (
            word, "少" if point > 0 else "多", threshold, low, high)
    elif strength == 1:
        statement = "%s每千人%s约 %.2f 例，但未排除小于阈值的可能（区间 %.2f–%.2f）" % (
            word, "少" if point > 0 else "多", point, low, high)
    else:
        statement = "%s不足以判定越过阈值（点估计 %.2f，阈值 %.2f）" % (word, point, threshold)
    return {"crossed_point_estimate": crossed_point, "crossed_interval_lower": crossed_lower,
            "verdict": verdict, "statement": statement, "certainty": certainty}


def run(args):
    point, low, high = absolute(args.rr, args.ci_low, args.ci_high, args.control_risk)
    res = judge(point, low, high, args.threshold_per_1000, args.certainty)
    res.update({
        "outcome": args.outcome or "",
        "rr": args.rr, "ci": [args.ci_low, args.ci_high],
        "control_risk": args.control_risk,
        "control_per_1000": round(per1000(args.control_risk), 3),
        "absolute_per_1000": round(point, 3),
        "absolute_ci_per_1000": [round(low, 3), round(high, 3)],
        "threshold_per_1000": args.threshold_per_1000,
        "note": "阈值须预先设定；统计显著性不单独作为结论依据；区间过宽时应下调确定性等级。",
    })
    return res


def self_test():
    # 例：RR 0.74 (0.64–0.85)，对照事件率 1.5% → 每千人 15 例，绝对减少 3.9 例（区间 2.25–5.4）
    point, low, high = absolute(0.74, 0.64, 0.85, 0.015)
    assert abs(point - 3.9) < 0.05, point
    assert abs(low - 2.25) < 0.05, low
    assert abs(high - 5.4) < 0.05, high
    j = judge(point, low, high, 1.0, "moderate")
    assert j["crossed_interval_lower"] is True, j
    assert "至少少" in j["statement"], j["statement"]
    # 阈值过高（20 例）→ 未越过，且表述不得暗示获益
    j2 = judge(point, low, high, 20.0, "moderate")
    assert j2["crossed_point_estimate"] is False
    assert "不足以判定" in j2["statement"], j2["statement"]
    # 点估计过线但区间跨线 → 稳健性不足
    j3 = judge(1.2, 0.5, 2.0, 1.0, "low")
    assert j3["crossed_point_estimate"] is True and j3["crossed_interval_lower"] is False
    print("SELFTEST OK")


def main():
    ap = argparse.ArgumentParser(description="相对效应 → 每千人绝对效应 + 预注册阈值判读")
    ap.add_argument("--rr", type=float)
    ap.add_argument("--ci-low", type=float)
    ap.add_argument("--ci-high", type=float)
    ap.add_argument("--control-risk", type=float, help="对照组事件率（0–1）")
    ap.add_argument("--threshold-per-1000", type=float, default=1.0)
    ap.add_argument("--certainty", default="moderate", choices=list(WORD))
    ap.add_argument("--outcome", default="")
    ap.add_argument("--json", action="store_true", help="以 JSON 输出")
    ap.add_argument("--self-test", action="store_true")
    a = ap.parse_args()
    if a.self_test:
        self_test()
        return 0
    if a.rr is None or a.ci_low is None or a.ci_high is None or a.control_risk is None:
        ap.error("需要 --rr --ci-low --ci-high --control-risk（或使用 --self-test）")
    r = run(a)
    if a.json:
        print(json.dumps(r, ensure_ascii=False, indent=2))
    else:
        print("结局：%s" % (r["outcome"] or "-"))
        print("对照每千人 %.2f 例 → 绝对差 %.2f 例（95%%CI %.2f–%.2f）" % (
            r["control_per_1000"], r["absolute_per_1000"], *r["absolute_ci_per_1000"]))
        print("判读：%s" % r["verdict"])
        print("表述：%s" % r["statement"])
        print("提示：%s" % r["note"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
