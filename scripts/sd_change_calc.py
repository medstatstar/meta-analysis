#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
sd_change_calc.py — 基线/随访 SD → 变化值 SD 换算（2026-11-26，P1-1 代码承载）

规范真源：references/forest-continuous.md §2B。v2 R 引擎的
effect_size_conversions.R 未实现此换算（2026-11-26 实测），故在本地预处理层提供
确定性工具；换算结果须在提取表 provenance 标注 estimated + 所用 r，并做排除
估算研究的敏感性分析。

公式：
    SD_change = sqrt(SD_baseline² + SD_followup² − 2·r·SD_baseline·SD_followup)

纪律（对齐 forest-continuous.md §2B）：
  - r 未报告时保守取 0.5，但必须标注 estimated（不可默默当精确值）；
  - 负方差 fail-loud（不 sqrt(abs)）：换用的 r 与所报 SD 不相容 → 阻断，要求真实 r；
  - 同研究干预组与对照组用同一 r；
  - 换算结果不覆盖原始 SD 值。

用法：
    python sd_change_calc.py --baseline-sd 3.2 --followup-sd 2.8 [--r 0.5]
    python sd_change_calc.py --batch studies.csv --out changes.csv

batch 输入列：study, sd_baseline, sd_followup [, r, arm]
输出追加列：sd_change, r_used, sd_change_estimated

纯标准库，无第三方依赖。
"""
import argparse
import csv
import json
import math
import sys


def calc_sd_change(baseline_sd, followup_sd, r=0.5, study=""):
    """返回 {sd_change, r_used, estimated, warning}；负方差 raise ValueError。"""
    for name, v in (("baseline_sd", baseline_sd), ("followup_sd", followup_sd)):
        if not isinstance(v, (int, float)) or v <= 0:
            raise ValueError("%s must be a positive number (got %r)" % (name, v))
    if not isinstance(r, (int, float)) or not -1 <= r <= 1:
        raise ValueError("r must be in [-1, 1] (got %r)" % r)
    var = baseline_sd ** 2 + followup_sd ** 2 - 2 * r * baseline_sd * followup_sd
    if var < 0:
        raise ValueError(
            "negative change variance for study %s: r=%s incompatible with "
            "SD_baseline=%s / SD_followup=%s — do NOT sqrt(abs()); "
            "require the study's true correlation or a different estimator"
            % (study or "<unnamed>", r, baseline_sd, followup_sd))
    return {
        "sd_change": round(math.sqrt(var), 6),
        "r_used": r,
        "sd_change_estimated": (r == 0.5),
        "warning": ("r=0.5 assumed (not reported by study); run sensitivity analysis "
                    "excluding estimated-SD studies" if r == 0.5 else ""),
    }


def batch_process(inp, out):
    with open(inp, encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        rows = list(reader)
        fields = reader.fieldnames or []
    if not {"sd_baseline", "sd_followup"}.issubset(fields):
        raise ValueError("batch input needs columns: study, sd_baseline, sd_followup [, r, arm]")
    out_rows = []
    for row in rows:
        r_raw = (row.get("r") or "").strip()
        r = float(r_raw) if r_raw else 0.5
        res = calc_sd_change(float(row["sd_baseline"]), float(row["sd_followup"]),
                             r=r, study=row.get("study", ""))
        merged = dict(row)
        merged.update({"sd_change": res["sd_change"],
                       "r_used": res["r_used"],
                       "sd_change_estimated": str(res["sd_change_estimated"]).lower()})
        out_rows.append(merged)
    with open(out, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(out_rows[0].keys()) if out_rows else fields + [
            "sd_change", "r_used", "sd_change_estimated"])
        w.writeheader()
        w.writerows(out_rows)
    return len(out_rows)


def main(argv=None):
    ap = argparse.ArgumentParser(description="SD_change conversion (forest-continuous §2B)")
    ap.add_argument("--baseline-sd", type=float)
    ap.add_argument("--followup-sd", type=float)
    ap.add_argument("--r", type=float, default=0.5)
    ap.add_argument("--batch", help="input CSV (study,sd_baseline,sd_followup[,r,arm])")
    ap.add_argument("--out", help="output CSV for --batch")
    args = ap.parse_args(argv)
    try:
        if args.batch:
            if not args.out:
                print("ERROR: --batch requires --out", file=sys.stderr)
                return 3
            n = batch_process(args.batch, args.out)
            print("OK: %d rows -> %s" % (n, args.out))
            return 0
        if args.baseline_sd is None or args.followup_sd is None:
            print("ERROR: provide --baseline-sd and --followup-sd (or --batch)", file=sys.stderr)
            return 3
        res = calc_sd_change(args.baseline_sd, args.followup_sd, args.r)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    except (ValueError, OSError) as exc:
        print("BLOCK: %s" % exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
