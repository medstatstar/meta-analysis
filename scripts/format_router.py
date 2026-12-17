#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""异构原文报告格式 → 公开公式推导 → 规范效应量（P1-1 格式路由层）

定位：位于 PDF 抽取（extract_assist / pdf_extractor）与 extraction_guard 之间。
      **不替代人工核验闸**——本模块只做确定性公式推导，产物仍须 stamp --confirm。

方法来源（全部公开）：
  - CMA v4 官方 formats 页的"格式驱动列生成"思想（只借方法，不复制专有实现）。
  - metafor::escalc 的标准效应量换算公式（开源 R 包，GPL）。
  - 常见公开换算：p+N → d（Chinn 1997 近似）、2×2 → OR/RR、相关系数 r → Fisher z。

红线：
  - 换算失败 / 原文 NR → 保留 NR，**绝不猜测、绝不填 0**。
  - 不调用任何云端服务；不修改 provenance.json 的 verified_by_human。
  - 每次推导生成可重跑的 derivation.R（含输入行、格式、公式、产物），随产物归档。

用法：
    from format_router import route_and_derive
    result = route_and_derive(rows, output_dir="meta_analysis/")
    # result = {"rows": [...], "derivation_script": "...", "conversions": [...], "unresolved": [...]}
"""
from __future__ import annotations

import json
import math
import os
from typing import Any, Dict, List, Optional

MISSING = (None, "", "NA", "N/A", "NaN", "nan", ".", "null", "NR")

# 支持的源格式（与 CMA 官方分类对齐，仅列公开可推导者）
SUPPORTED_FORMATS = (
    "2x2", "mean_sd", "p_n", "or_ci", "rr_ci", "hr_ci",
    "cor_n", "single_rate", "person_time", "te_se",
)


def _num(x: Any) -> Optional[float]:
    if x is None or (isinstance(x, str) and x.strip() in MISSING):
        return None
    try:
        v = float(x)
        return v if math.isfinite(v) else None
    except (TypeError, ValueError):
        return None


def detect_source_format(row: Dict[str, Any]) -> Optional[str]:
    """从抽取行推断源格式。优先显式 source_format，否则按键存在性判定。"""
    explicit = row.get("source_format")
    if explicit is not None and str(explicit).strip().lower() in SUPPORTED_FORMATS:
        return str(explicit).strip().lower()
    keys = set(row.keys())
    # 2026-12-17（用户要求「多余/备用列直接忽略」）：只看**非空**取值列。
    # 原实现仅按 key 存在性判定，多格式合并导出时（审阅器同时输出 2×2 与两臂列），
    # 空占位的 event_exp 等仍算「存在」，连续型行被误判成 2x2 → 推导失败。
    # 现要求必需字段同时存在且非空（MISSING 语义），空的备用列不参与识别。
    def has(cols):
        return all(k in keys and str(row.get(k)).strip() not in MISSING for k in cols)
    if has({"event_exp", "n_exp", "event_ctrl", "n_ctrl"}):
        return "2x2"
    if has({"mean_exp", "sd_exp", "n_exp", "mean_ctrl", "sd_ctrl", "n_ctrl"}):
        return "mean_sd"
    if has({"p_value", "n_exp", "n_ctrl"}):
        return "p_n"
    if has({"odds_ratio", "ci_low", "ci_high"}):
        return "or_ci"
    if has({"risk_ratio", "ci_low", "ci_high"}):
        return "rr_ci"
    if has({"hazard_ratio", "ci_low", "ci_high"}):
        return "hr_ci"
    if has({"correlation", "n_total"}) or has({"correlation", "n_exp", "n_ctrl"}):
        return "cor_n"
    if has({"events", "n_total"}):
        return "single_rate"
    if has({"events", "person_time"}):
        return "person_time"
    # 2026-12-17：te/se 与 TE/seTE 归一为同一格式——确认表导出只保留大写 TE/seTE，
    # 旧数据的 te/se 仍兼容（大小写都识别为同一 te_se 格式）。抽取层 te/sete 走
    # block_a 转换路径，不经本路由。
    if has({"te", "se"}) or has({"TE", "seTE"}) or has({"te", "seTE"}):
        return "te_se"
    return None


def _derive_row(row: Dict[str, Any], fmt: str) -> Dict[str, Any]:
    """按公开公式返回 {te, se, formula}；失败时 te/se=None，绝不猜测。"""
    n = _num(row.get("n_exp"))
    n2 = _num(row.get("n_ctrl"))
    if fmt == "2x2":
        a, b, c, d = (_num(row.get(k)) for k in
                      ("event_exp", "n_exp", "event_ctrl", "n_ctrl"))
        if None in (a, b, c, d) or min(a, b - a, c, d - c) < 0:
            return {"te": None, "se": None, "formula": "2x2 invalid"}
        a2, b2, c2, d2 = (x + 0.5 for x in (a, b - a, c, d - c))  # 连续性校正
        te = math.log((a2 / b2) / (c2 / d2))
        se = math.sqrt(1 / a2 + 1 / (b2 - a2) + 1 / c2 + 1 / (d2 - c2))
        return {"te": round(te, 6), "se": round(se, 6),
                "formula": "log OR (Haldane-Anscombe +0.5 correction); metafor::escalc(measure='OR')"}
    if fmt == "mean_sd":
        m1, s1, m2, s2 = (_num(row.get(k)) for k in
                          ("mean_exp", "sd_exp", "mean_ctrl", "sd_ctrl"))
        if None in (m1, s1, m2, s2) or n is None or n2 is None or min(s1, s2) <= 0:
            return {"te": None, "se": None, "formula": "mean_sd invalid"}
        sp2 = (((n - 1) * s1 ** 2 + (n2 - 1) * s2 ** 2) / (n + n2 - 2))
        g = (m1 - m2) / math.sqrt(sp2)
        j = 1 - 3 / (4 * (n + n2 - 2) - 1)  # Hedges' g 小样本校正
        d = j * g
        se = math.sqrt((n + n2) / (n * n2) + d ** 2 / (2 * (n + n2 - 2)))
        return {"te": round(d, 6), "se": round(se, 6),
                "formula": "Hedges' g = J * (m1-m2)/s_pooled; metafor::escalc(measure='SMD')"}
    if fmt == "p_n":
        p = _num(row.get("p_value"))
        if p is None or n is None or n2 is None or not (0 < p < 1):
            return {"te": None, "se": None, "formula": "p_n invalid"}
        z = abs(_norm_quantile(p / 2))  # 双侧 p 对应 |z|
        dd = z * math.sqrt(1 / n + 1 / n2)
        se = math.sqrt(1 / n + 1 / n2 + dd ** 2 / (2 * (n + n2)))
        return {"te": round(dd, 6), "se": round(se, 6),
                "formula": "d = |z(p/2)| * sqrt(1/n1+1/n2); Chinn 1997 approx"}
    if fmt in ("or_ci", "rr_ci", "hr_ci"):
        key = {"or_ci": "odds_ratio", "rr_ci": "risk_ratio",
               "hr_ci": "hazard_ratio"}[fmt]
        est, lo, hi = (_num(row.get(k)) for k in (key, "ci_low", "ci_high"))
        if None in (est, lo, hi) or min(est, lo, hi) <= 0 or not (lo <= est <= hi):
            return {"te": None, "se": None, "formula": f"{fmt} invalid"}
        lte, llo, lhi = math.log(est), math.log(lo), math.log(hi)
        se = (lhi - llo) / (2 * 1.96)
        return {"te": round(lte, 6), "se": round(se, 6),
                "formula": f"log({key}); SE=(log(hi)-log(lo))/(2*1.96)"}
    if fmt == "cor_n":
        r = _num(row.get("correlation"))
        nt = _num(row.get("n_total")) or (
            (n or 0) + (n2 or 0) if n is not None and n2 is not None else None)
        if r is None or nt is None or not (-1 < r < 1) or nt < 4:
            return {"te": None, "se": None, "formula": "cor_n invalid"}
        z = 0.5 * math.log((1 + r) / (1 - r))
        se = 1 / math.sqrt(nt - 3)
        return {"te": round(z, 6), "se": round(se, 6),
                "formula": "Fisher z = 0.5*ln((1+r)/(1-r)); SE=1/sqrt(n-3)"}
    if fmt in ("single_rate", "person_time"):
        ev = _num(row.get("events"))
        den = _num(row.get("person_time")) if fmt == "person_time" else _num(row.get("n_total"))
        if ev is None or den is None or den <= 0 or ev < 0:
            return {"te": None, "se": None, "formula": f"{fmt} invalid"}
        rate = ev / den
        if rate <= 0 or rate >= 1:
            return {"te": None, "se": None, "formula": f"{fmt} rate out of (0,1)"}
        te = math.log(rate / (1 - rate))  # logit 变换
        se = math.sqrt(1 / ev + 1 / (den - ev)) if ev < den else None
        return {"te": round(te, 6) if se is not None else None,
                "se": round(se, 6) if se is not None else None,
                "formula": "logit(rate), SE=sqrt(1/events+1/(den-events))"}
    if fmt == "te_se":
        # 2026-12-17：优先小写 te/se（旧数据），其次大写 TE/seTE（确认表导出）
        te = _num(row.get("te")) if _num(row.get("te")) is not None else _num(row.get("TE"))
        se = _num(row.get("se")) if _num(row.get("se")) is not None else _num(row.get("seTE"))
        if te is None or se is None or se <= 0:
            return {"te": None, "se": None, "formula": "te_se invalid"}
        return {"te": round(te, 6), "se": round(se, 6),
                "formula": "pre-computed TE/SE (pass-through)"}
    return {"te": None, "se": None, "formula": f"unsupported format: {fmt}"}


def _norm_quantile(p: float) -> float:
    """标准正态分位数（Acklam 近似，无 scipy 依赖）。"""
    if p <= 0 or p >= 1:
        raise ValueError("p out of (0,1)")
    a = [-39.6968302866538, 220.946098424521, -275.928510446969,
         138.357751867269, -30.6647980661472, 2.50662827745924]
    b = [-54.4760987982241, 161.585836858041, -155.698979859887,
         66.8013118877197, -13.2806815528857]
    c = [-0.00778489400243029, -0.322396458041136, -2.40075827716184,
         -2.54973253934373, 4.37466414146497, 2.93816398269878]
    d = [0.00778469570904146, 0.32246712907004, 2.445134137143,
         3.75440866190742]
    plow, phigh = 0.02425, 1 - 0.02425
    if p < plow:
        q = math.sqrt(-2 * math.log(p))
        return (((((c[0]*q+c[1])*q+c[2])*q+c[3])*q+c[4])*q+c[5]) / \
               ((((d[0]*q+d[1])*q+d[2])*q+d[3])*q+1)
    if p > phigh:
        q = math.sqrt(-2 * math.log(1 - p))
        return -(((((c[0]*q+c[1])*q+c[2])*q+c[3])*q+c[4])*q+c[5]) / \
                ((((d[0]*q+d[1])*q+d[2])*q+d[3])*q+1)
    q = p - 0.5
    r = q * q
    return (((((a[0]*r+a[1])*r+a[2])*r+a[3])*r+a[4])*r+a[5])*q / \
           (((((b[0]*r+b[1])*r+b[2])*r+b[3])*r+b[4])*r+1)


def _r_literal(v: Any) -> str:
    if v is None:
        return "NA"
    return repr(float(v))


def build_derivation_r(conversions: List[Dict[str, Any]]) -> str:
    """生成可重跑 derivation.R —— 逐行记录输入/格式/公式/产物。"""
    lines = [
        "# Auto-generated by format_router.py — 公开公式推导记录（可重跑）",
        "# 核验日期 2026-11-27 · 仅公开公式，不含任何专有数据",
        "# 换算失败行以 NA 保留，绝不填 0 / 猜测",
        "",
        "derivation_log <- data.frame(",
        "  study = character(), source_format = character(), formula = character(),",
        "  te = numeric(), se = numeric(), stringsAsFactors = FALSE",
        ")",
        "",
    ]
    for c in conversions:
        study = str(c.get("study", "")).replace("'", "\\'")
        fmt = str(c.get("source_format", "")).replace("'", "\\'")
        formula = str(c.get("formula", "")).replace("'", "\\'")
        lines.append(
            "derivation_log <- rbind(derivation_log, data.frame("
            f"study='{study}', source_format='{fmt}', formula='{formula}', "
            f"te={_r_literal(c.get('te'))}, se={_r_literal(c.get('se' ))}, "
            "stringsAsFactors=FALSE))"
        )
    lines += [
        "",
        "# 对照 metafor 参考实现（需用户本地安装 metafor；本脚本不自动安装包）",
        "# metafor::escalc(measure='SMD', ...) / escalc(measure='OR', ...)",
        "write.csv(derivation_log, 'derivation_log.csv', row.names = FALSE)",
        "",
    ]
    return "\n".join(lines)


def route_and_derive(rows: List[Dict[str, Any]], output_dir: Optional[str] = None) -> Dict[str, Any]:
    """主入口：识别格式 → 公开公式推导 → 生成 derivation.R。"""
    conversions: List[Dict[str, Any]] = []
    unresolved: List[str] = []
    out_rows: List[Dict[str, Any]] = []
    for i, row in enumerate(rows):
        r = dict(row)
        # 2026-12-17（用户定稿·单一兜底）：导出侧已移除小写 te/se 重复列，确认 CSV
        # 只输出大写 TE/seTE。这里在读入后统一回填一次小写 te/se——大写是权威源，
        # 小写只作为别名供下游任何仍读 te/se 的段落使用，兜底漏改、无需逐段追兼容。
        # 仅当小写缺失/为空时回填，不覆盖显式提供的小写值；导出仍只有大写一套。
        for _lo, _up in (("te", "TE"), ("se", "seTE")):
            if _num(r.get(_lo)) is None and _num(r.get(_up)) is not None:
                r[_lo] = r[_up]
        fmt = detect_source_format(r)
        if fmt is None:
            unresolved.append(str(r.get("study", f"row_{i}")))
            r.update({"source_format": None, "te": None, "se": None,
                      "derivation_formula": "format undetected; kept as NR"})
        else:
            d = _derive_row(r, fmt)
            r.update({"source_format": fmt, "te": d["te"], "se": d["se"],
                      "derivation_formula": d["formula"]})
            if d["te"] is None or d["se"] is None:
                unresolved.append(str(r.get("study", f"row_{i}")))
        conversions.append({
            "study": r.get("study", f"row_{i}"),
            "source_format": r.get("source_format"),
            "formula": r.get("derivation_formula"),
            "te": r.get("te"), "se": r.get("se"),
        })
        out_rows.append(r)
    script = build_derivation_r(conversions)
    if output_dir:
        os.makedirs(output_dir, exist_ok=True)
        with open(os.path.join(output_dir, "derivation.R"), "w", encoding="utf-8") as f:
            f.write(script)
        with open(os.path.join(output_dir, "derivation_log.json"), "w", encoding="utf-8") as f:
            json.dump(conversions, f, ensure_ascii=False, indent=2)
    return {
        "rows": out_rows,
        "derivation_script": script,
        "conversions": conversions,
        "unresolved": unresolved,
        "note": "保留 NR、不猜测；仍须 extraction_guard 人工核验放行。",
    }


__all__ = ["SUPPORTED_FORMATS", "detect_source_format", "route_and_derive",
           "build_derivation_r"]
