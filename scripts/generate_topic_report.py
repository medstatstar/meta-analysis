#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
generate_topic_report.py — Meta-analysis topic-selection report generator.

Reads a topic-assessment JSON (schema: references/topic-selection.md "Output
contract") and renders an 11-section Markdown or HTML report.

Usage:
    python generate_topic_report.py input.json output.md
    python generate_topic_report.py input.json output.html
    python generate_topic_report.py input.json output.md --format html
    python generate_topic_report.py input.json -            # stdout

Python 3.8+ standard library only. No third-party dependencies.
"""

import argparse
import html
import json
import os as _os
import re
import sys
from datetime import date

# Ensure scripts/ is on path so gov22 can be imported when run from skill root
_script_dir = _os.path.dirname(_os.path.abspath(__file__))
if _script_dir not in sys.path:
    sys.path.insert(0, _script_dir)

try:
    from gov22 import build_gov22, render_gov22_md
    _GOV22_AVAILABLE = True
except ImportError:
    _GOV22_AVAILABLE = False
    build_gov22 = None
    render_gov22_md = None


# ---------------------------------------------------------------------------
# Verdict mapping
# ---------------------------------------------------------------------------

VERDICT_ZH = {
    "strongly_recommend": "强烈建议",
    "recommend": "建议",
    "hold": "暂缓",
    "not_recommended": "不建议",
    "veto": "一票否决",
    "unverified": "未验证（探针不可用，结论不得外推）",
}

RISK_ZH = {"green": "🟢 低", "yellow": "🟡 中", "red": "🔴 高"}


VETO_DIM_ZH = {
    "novelty": "新颖性",
    "clinical": "临床价值",
    "feasibility": "方法学可行性",
    "data": "数据可得性",
    "heterogeneity": "异质性可控性",
    "reproducibility": "偏倚与可重复性",
}


def verdict_label(v):
    if not v:
        return "—"
    if isinstance(v, str) and v.startswith("veto:"):
        dim = v.split(":", 1)[1]
        dim_zh = VETO_DIM_ZH.get(dim, dim)
        return f"一票否决 (veto:{dim} · {dim_zh}维度触发)"
    return VERDICT_ZH.get(v, v)


def risk_label(r):
    if isinstance(r, dict):
        r = r.get("overall_risk", r.get("risk", "yellow"))
    return RISK_ZH.get(r, r or "—")


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _g(d, key, default=""):
    """Safely get a nested value."""
    if d is None:
        return default
    return d.get(key, default)


def _fmt_list(items, sep="; "):
    """Render a list/tuple/string as a joined string."""
    if items is None:
        return ""
    if isinstance(items, str):
        return items
    if isinstance(items, (list, tuple)):
        return sep.join(str(x) for x in items if x not in (None, ""))
    return str(items)


def _fmt_bullets(items):
    """Render a list as Markdown bullets; dict items -> '**key**: value'."""
    if not items:
        return ""
    if isinstance(items, str):
        return "- " + items
    out = []
    for it in items:
        if isinstance(it, dict):
            parts = [f"**{k}**: {v}" for k, v in it.items() if v not in (None, "")]
            out.append("- " + "; ".join(parts))
        else:
            out.append("- " + str(it))
    return "\n".join(out)


def _md_table(headers, rows):
    """Render a Markdown table from headers + list-of-lists rows."""
    out = ["| " + " | ".join(str(h) for h in headers) + " |",
           "|" + "|".join("---" for _ in headers) + "|"]
    for row in rows:
        cells = [str(c) if c is not None else "" for c in row]
        out.append("| " + " | ".join(cells) + " |")
    return "\n".join(out)


def _pico_table(pico):
    """Render PICO table from pico dict."""
    p = pico or {}
    st = p.get("search_terms", {})
    rows = [
        ["P 人群", p.get("P", ""), st.get("P", "")],
        ["I/E 干预/暴露", p.get("I", ""), st.get("I", "")],
        ["C 对照", p.get("C", ""), st.get("C", "")],
        ["O 结局", p.get("O", ""), st.get("O", "")],
    ]
    table = _md_table(["Element 要素", "Definition 定义", "Search terms 检索词"], rows)
    if st.get("filters"):
        table += "\n\nFilters 过滤: " + str(st["filters"])
    return table


def _score_table(scores, anchors):
    """Render the six-dimension score table (0–5 per dim, total 0–30)."""
    s = scores or {}
    a = anchors or {}
    rows = [
        ["Clinical value 临床价值", s.get("clinical", "—"), a.get("clinical", "")],
        ["Methodological feasibility 方法学可行性", s.get("feasibility", "—"), a.get("feasibility", "")],
        ["Data availability 数据可得性", s.get("data", "—"), a.get("data", "")],
        ["Novelty 新颖性", s.get("novelty", "—"), a.get("novelty", "")],
        ["Heterogeneity controllability 异质性可控性", s.get("heterogeneity", "—"), a.get("heterogeneity", "")],
        ["Bias & reproducibility 偏倚与可重复性", s.get("reproducibility", "—"), a.get("reproducibility", "")],
    ]
    total = s.get("total", "—")
    total_max = s.get("total_max")
    if not isinstance(total_max, int):
        _n = len([k for k in ("clinical", "feasibility", "data", "novelty",
                              "heterogeneity", "reproducibility")
                  if isinstance(s.get(k), int)])
        total_max = 5 * _n if _n else 30
    return _md_table(["Dimension 维度", "Score /5 评分", "Anchor reason 评分锚点"], rows) + \
        f"\n\n**Total 总分**: {total}/{total_max} — 评分规则: ≥25 强烈建议 / ≥21 建议 / ≥15 暂缓 / <15 不建议; 任一维 ≤2 一票否决"


def _rule_span(checks):
    """从实际 cross_checks 里派生规则区间（如 R1–R7），不再硬编码 R1–R6。

    2026-11-02 修：契约 §R1–R7 已定义 R7，但渲染层标题写死 R1–R6，
    导致即使输入含 R7 也不呈现，候选方向排序是否合规无法被核验。
    """
    rules = [str(c.get("rule")) for c in (checks or []) if c.get("rule")]
    if not rules:
        return "R1–R7"
    return rules[0] if len(rules) == 1 else "%s–%s" % (rules[0], rules[-1])


def _cross_check_summary(checks):
    """Summarize cross-check results (span derived from the actual rule list)."""
    span = _rule_span(checks)
    if not checks:
        return ("未记录 (Full 模式必须运行 %s) / Not recorded (Full mode must run %s)"
                % (span, span))
    fired = [c for c in checks if c.get("triggered")]
    if not fired:
        return "%s 全部通过 (无规则触发) / All passed (no rule triggered)" % span
    parts = [f"{c.get('rule')} 触发 → {c.get('note', '已重审')}" for c in fired]
    return "; ".join(parts)


def _compliance_sections(comp):
    """Render PRISMA + AMSTAR-2 rows from compliance dict."""
    comp = comp or {}
    prisma_rows = ""
    for item in comp.get("prisma", []):
        prisma_rows += f"| {item.get('item', '')} | {item.get('status', '')} | {item.get('note', '')} |\n"
    amstar_rows = ""
    for dom in comp.get("amstar2", []):
        amstar_rows += f"| {dom.get('domain', '')} | {dom.get('status', '')} | {dom.get('note', '')} |\n"
    return prisma_rows, amstar_rows


# ---------------------------------------------------------------------------
# SVG charts (inline, no third-party deps) — injected into HTML output
# ---------------------------------------------------------------------------

def _radar_svg(scores):
    """Inline SVG radar chart of the six-dimension scores (0–5).

    Returns an <svg> string. Gracefully degrades to 0 when a value is missing.
    """
    import math
    s = scores or {}
    dims = [
        ("临床价值", s.get("clinical", 0)),
        ("方法学可行性", s.get("feasibility", 0)),
        ("数据可得性", s.get("data", 0)),
        ("新颖性", s.get("novelty", 0)),
        ("异质性可控性", s.get("heterogeneity", 0)),
        ("偏倚与可重复性", s.get("reproducibility", 0)),
    ]
    n = len(dims)
    cx, cy, R, maxv = 260, 210, 120, 5
    angles = [-math.pi / 2 + 2 * math.pi * i / n for i in range(n)]

    rings = ""
    for k in range(1, maxv + 1):
        pts = []
        for a in angles:
            rr = R * (k / maxv)
            pts.append(f"{cx + rr * math.cos(a):.1f},{cy + rr * math.sin(a):.1f}")
        rings += (f'<polygon points="{" ".join(pts)}" fill="none" '
                  f'stroke="#cfd8dc" stroke-width="1"/>')
    axes, labels = "", ""
    for i, (name, val) in enumerate(dims):
        a = angles[i]
        x2, y2 = cx + R * math.cos(a), cy + R * math.sin(a)
        axes += (f'<line x1="{cx}" y1="{cy}" x2="{x2:.1f}" y2="{y2:.1f}" '
                 f'stroke="#cfd8dc" stroke-width="1"/>')
        lx, ly = cx + (R + 22) * math.cos(a), cy + (R + 22) * math.sin(a)
        anchor = "middle" if abs(math.cos(a)) < 0.01 else ("start" if math.cos(a) > 0 else "end")
        labels += (f'<text x="{lx:.1f}" y="{ly:.1f}" font-size="11" text-anchor="{anchor}" '
                   f'fill="#333" dominant-baseline="middle">{name} ({val})</text>')

    data_pts = []
    for i, (name, val) in enumerate(dims):
        a = angles[i]
        rr = R * (val / maxv)
        data_pts.append(f"{cx + rr * math.cos(a):.1f},{cy + rr * math.sin(a):.1f}")
    data_poly = (f'<polygon points="{" ".join(data_pts)}" '
                 f'fill="rgba(56,142,90,0.30)" stroke="#388e5a" stroke-width="2"/>')
    dots = "".join(
        f'<circle cx="{cx + (R * (val / maxv)) * math.cos(angles[i]):.1f}" '
        f'cy="{cy + (R * (val / maxv)) * math.sin(angles[i]):.1f}" r="3" fill="#388e5a"/>'
        for i, (name, val) in enumerate(dims))
    total = s.get("total", "")
    total_max = s.get("total_max")
    if not isinstance(total_max, int):
        total_max = 5 * len([k for k in ("clinical", "feasibility", "data", "novelty",
                                         "heterogeneity", "reproducibility")
                             if isinstance(s.get(k), int)]) or 30
    title = (f'<text x="{cx}" y="20" font-size="13" text-anchor="middle" fill="#164">'
             f'六维评分 Six-Dimension Scores（满分 5，合计 {total}/{total_max}）</text>')
    return (f'<svg viewBox="0 0 520 410" xmlns="http://www.w3.org/2000/svg" '
            f'style="max-width:520px;width:100%;height:auto">{title}{rings}{axes}'
            f'{data_poly}{dots}{labels}</svg>')


def _gap_bar_svg(candidates):
    """Inline SVG horizontal bar chart of candidate real-gap ratios.

    `candidates` is a list of dicts: {label, ratio (narrow/broad), verdict,
    narrow_pubmed, cochrane, disposition}. Bars are colored by verdict
    (real_gap=green, saturated=red, caution=amber) with reference lines at
    0.3 (real-gap) and 0.5 (saturation). Returns None when no data.
    """
    if not candidates:
        return None
    items = []
    for c in candidates:
        try:
            ratio = float(c.get("ratio"))
        except (TypeError, ValueError):
            ratio = None
        v = c.get("verdict")
        color = "#388e5a" if v == "real_gap" else ("#d32f2f" if v == "saturated" else "#f9a825")
        items.append((c.get("label", ""), ratio, color))
    W, x0, bar_max = 760, 240, 480
    H = 44 + len(items) * 42 + 16
    ref = ""
    for rf_val, lab, col in [(0.3, "真实缺口线 0.3", "#388e5a"), (0.5, "饱和线 0.5", "#d32f2f")]:
        rx = x0 + bar_max * min(rf_val, 1.0)
        ref += (f'<line x1="{rx:.1f}" y1="34" x2="{rx:.1f}" y2="{H - 16}" '
                f'stroke="{col}" stroke-width="1" stroke-dasharray="4 3"/>')
        ref += (f'<text x="{rx:.1f}" y="28" font-size="10" fill="{col}" '
                f'text-anchor="middle">{lab}</text>')
    bars = ""
    y = 44
    for label, ratio, color in items:
        bars += (f'<text x="{x0 - 8}" y="{y + 15}" font-size="11" text-anchor="end" '
                 f'fill="#333">{label}</text>')
        bw = 0 if ratio is None else bar_max * min(ratio, 1.0)
        bars += (f'<rect x="{x0}" y="{y}" width="{bw:.1f}" height="22" rx="3" fill="{color}"/>')
        if ratio is None:
            rtxt = "—"
        elif ratio >= 0.01:
            rtxt = "%.0f%%" % (ratio * 100)
        else:
            rtxt = "1/%d" % round(1 / ratio)
        bars += (f'<text x="{x0 + bw + 6:.1f}" y="{y + 16}" font-size="11" fill="#333">{rtxt}</text>')
        y += 42
    title = (f'<text x="10" y="18" font-size="13" fill="#164">'
             f'候选方向真实缺口 Candidate Real-Gap（窄/宽 PubMed SR-MA 对比比，越短越值得做 / narrow-over-broad ratio, shorter = more worth doing）</text>')
    return (f'<svg viewBox="0 0 {W} {H}" xmlns="http://www.w3.org/2000/svg" '
            f'style="max-width:760px;width:100%;height:auto">{title}{ref}{bars}</svg>')


def _candidate_landscape_table(cands):
    """Compact Markdown table of candidate directions (derived field)."""
    if not cands:
        return ""
    rows = []
    for c in cands:
        rows.append([
            c.get("label", ""),
            _gap_label(c.get("verdict")),
            c.get("narrow_pubmed", "—"),
            _ratio_str(c.get("ratio")),
            c.get("cochrane", "—"),
            c.get("disposition", "—"),
        ])
    return _md_table(["候选方向 Candidate", "缺口判定 Gap", "窄PubMed(5y) Narrow", "对比比 Ratio", "Cochrane", "处置 Disposition"], rows)


# ---------------------------------------------------------------------------
# Renderers
# ---------------------------------------------------------------------------

def _reconstruction_section(rec):
    """Render the optional Novelty Reconstruction Pathway section (§12).

    Accepts a dict with keys: why, primary_outcome, secondary_outcome,
    subgroups, analysis, score_impact, validation, caveats. All optional;
    only non-empty keys are rendered. Values may be str or list of str.
    """
    if not rec:
        return ""
    out = []

    def _block(label, val, note=None):
        if not val:
            return
        body = _fmt_bullets(val) if isinstance(val, list) else str(val)
        line = f"**{label}**\n\n{body}"
        if note:
            line += f"\n\n> {note}"
        out.append(line)

    _block("为什么必须重构 / Why reconstruct", rec.get("why"))
    _block("重构后的主要结局 / Reconstructed primary outcomes", rec.get("primary_outcome"),
           "连续变量（MD/SMD）取代复合硬终点（HR）作为主要结局；复合硬终点降为次要/验证性结局。")
    _block("次要结局 / Secondary outcomes", rec.get("secondary_outcome"))
    _block("预设亚组（增量核心）/ Pre-specified subgroups (core increment)", rec.get("subgroups"))
    _block("分析要点 / Analysis considerations", rec.get("analysis"))
    _block("评分影响预估 / Expected score impact", rec.get("score_impact"))
    _block("缺口验证步骤 / Gap validation steps", rec.get("validation"),
           "重构方向在候选全景中标记为 unverified，须以独立探针（含 --cochrane）验证后方可定稿方案。")
    _block("风险与注意事项 / Caveats", rec.get("caveats"))
    if not out:
        return ""
    return "\n\n".join(out)


def _sec(num, title, body):
    return f"\n---\n\n## {num}. {title}\n\n{body}"


def _derive_verdict(scores):
    """输入契约缺 `verdict` 时按 scores 现场推导（与 adapters/topic_assess._verdict 同口径）。

    2026-11-02 修：原先只读不推导，缺字段就渲染成「—」——一份 13/20 的评估
    最终结论是空白。推导口径与规则层保持一致：
      任一维未验证 → unverified；任一维 ≤2 → veto:<dim>；其余按总分阈值。
    2026-11-02 扩维：六维满分 30，阈值 25/21/15。
    """
    s = scores or {}
    dims = ("clinical", "feasibility", "data", "novelty",
            "heterogeneity", "reproducibility")
    # 2026-11-02 兼容：旧输入只有四维，缺维按「不适用」处理（不参与总分），
    # 不因此判 unverified；但已有维度为 None（探针故障）时仍保持 unverified。
    present = [k for k in dims if isinstance(s.get(k), int)]
    if not present:
        return "unverified"
    veto = [(k, s[k]) for k in present if s[k] <= 2]
    if veto:
        return "veto:%s" % min(veto, key=lambda kv: kv[1])[0]
    total = s.get("total")
    total_max = s.get("total_max") or (5 * len(present))
    if not isinstance(total, (int, float)):
        total = sum(s[k] for k in present)
    # 动态阈值：按实际分母取同一比例（旧 4 维 20 分制 / 新 6 维 30 分制）。
    if not isinstance(total_max, (int, float)) or total_max <= 0:
        total_max = 5 * len(present)
    if total >= total_max * (25.0 / 30.0):
        return "strongly_recommend"
    if total >= total_max * (21.0 / 30.0):
        return "recommend"
    if total >= total_max * (15.0 / 30.0):
        return "hold"
    return "not_recommended"


def _resolve_verdict(d):
    """返回 (verdict, source)。source = 'contract' | 'derived'。

    `verdict_raw` 优先于 `verdict`：assess() 会把 `verdict` 归一成 `"veto"`、
    把带维度的 `veto:<dim>` 放在 `verdict_raw`。只读 `verdict` 会丢掉
    「哪一维触发否决」这个信息。
    """
    v = d.get("verdict_raw") or d.get("verdict")
    if v:
        return v, "contract"
    return _derive_verdict(d.get("scores")), "derived"


def build_markdown(d):
    """Build the full 11-section Markdown report."""
    pico = _pico_table(d.get("pico"))
    scores = _score_table(d.get("scores"), d.get("score_anchors"))
    cc = _cross_check_summary(d.get("cross_checks"))
    prisma_rows, amstar_rows = _compliance_sections(d.get("compliance"))
    comp = d.get("compliance") or {}
    dedup = d.get("dedup") or {}
    pros = d.get("prospero") or {}

    _verdict, _verdict_src = _resolve_verdict(d)
    _total = _g(d.get("scores"), "total", "—")
    _total_max = _g(d.get("scores"), "total_max", None)
    if not isinstance(_total_max, int):
        _sc0 = d.get("scores") or {}
        _n0 = len([k for k in ("clinical", "feasibility", "data", "novelty",
                               "heterogeneity", "reproducibility")
                   if isinstance(_sc0.get(k), int)])
        _total_max = 5 * _n0 if _n0 else 30
    _verdict_note = (" — 由六维评分现场推导（输入未提供 verdict 字段）"
                     if _verdict_src == "derived" else "")

    sections = [
        f"# {d.get('title', 'Untitled')}\n\n"
        f"**Slug**: `{d.get('slug', '')}` | **Date**: {d.get('date', '')} | "
        f"**Path**: {d.get('path', '')}\n\n"
        f"**Verdict 结论**: **{verdict_label(_verdict)}** "
        f"(total 总分 {_total}/{_total_max}){_verdict_note}",
        _sec(1, "Background & Rationale（背景与立题依据）", d.get("background", "")),
        _sec(2, "PICO/PECO Decomposition（研究问题解构）", pico),
        _sec(3, "Meta Type & Rationale（分析类型与依据）",
             f"**Type 类型**: {d.get('meta_type', '—')}\n\n{d.get('meta_type_rationale', '')}"),
        _sec(4, "Six-Dimension Assessment（六维评估）",
             f"{scores}\n\nRADAR_CHART_PLACEHOLDER\n\n"
             f"**Cross-check rules 交叉检查规则 ({_rule_span(d.get('cross_checks'))})**: {cc}\n\n"
             f"### 候选方向缺口全景 / Candidate Landscape\n\n{_candidate_landscape_table(d.get('candidate_landscape'))}\n\n"
             f"GAPBAR_CHART_PLACEHOLDER"),
        _sec(5, "Dedup Search Report（查重检索报告）",
             _md_table(["Layer 层级", "Result 结果"], [
                 ["PROSPERO", dedup.get("prospero", "")],
                 ["Cochrane", dedup.get("cochrane", "")],
                 ["PubMed (5y 近5年)", dedup.get("pubmed", "")],
                 ["Non-English 非英文库", dedup.get("non_english", "")],
             ]) + f"\n\nNear-duplicate 近重复: **{dedup.get('near_duplicate', '')}**\n\n"
                  f"**Increment 增量**: {dedup.get('increment', '')}"),
        _sec(6, "Search Strategy & Expected Yield（检索策略与预期产出）",
             f"{d.get('search_strategy', '')}\n\nExpected studies 预期纳入研究: {d.get('expected_studies', '')}"),
        _sec(7, "PRISMA 2020 / AMSTAR-2 Pre-check（合规预检）",
             "**PRISMA 2020 key items 关键条目**:\n\n| Item 条目 | Status 状态 | Note 说明 |\n|---|---|---|\n" + prisma_rows +
             "\n**AMSTAR-2 critical domains 关键领域**:\n\n| Domain 领域 | Status 状态 | Note 说明 |\n|---|---|---|\n" + amstar_rows +
             f"\n**Overall compliance risk 总体合规风险**: {risk_label(comp)} — {comp.get('note', '')}"),
        _sec(8, "Primary Outcomes & Effect Measures（主要结局与效应量）", _fmt_bullets(d.get("outcomes"))),
        _sec(9, "Pre-specified Subgroups & Sensitivity（预设亚组与敏感性分析）",
             f"Subgroups 亚组: {_fmt_list(d.get('subgroups'))}\n\nSensitivity 敏感性分析: {_fmt_list(d.get('sensitivity'))}"),
        _sec(10, "Potential Risks & Mitigations（潜在风险与对策）", _fmt_bullets(d.get("risks"))),
        _sec(11, "Recommended Next Actions（建议的后续步骤）", _fmt_bullets(d.get("next_actions"))),
    ]

    # §12 Novelty Reconstruction Pathway (optional, rendered only when provided)
    rec_body = _reconstruction_section(d.get("reconstruction"))
    if rec_body:
        sections.append(_sec(12, "Novelty Reconstruction Pathway（新颖性重构路径）", rec_body))

    # §22 governance (RAG checklist + stratified acceptance)
    # Default to zh (primary user); explicit lang in meta or score_anchors
    if _GOV22_AVAILABLE:
        meta_lang = d.get("meta", {}).get("lang")
        if meta_lang in ("zh", "zh-CN", "zh-cn"):
            lang = "zh"
        elif meta_lang in ("en",):
            lang = "en"
        else:
            lang = "zh"  # default zh for missing / auto
        gov = build_gov22(d, lang=lang)
        gov_md = render_gov22_md(gov, lang=lang)
        sections.append(gov_md)

    # PROSPERO mapping appendix (conditional)
    if pros.get("ready") or pros.get("mapping_note"):
        missing = _fmt_list(pros.get("missing")) or "none"
        sections.append(_sec("A", "PROSPERO Registration Mapping（PROSPERO 注册对照）",
                             f"Ready 就绪: {pros.get('ready', '—')} | Missing 缺失: {missing}\n\n"
                             f"{pros.get('mapping_note', '')}"))

    body = "\n".join(sections)
    body += ("\n\n---\n\n*Generated by meta-analysis skill — topic selection module. "
             "Sources: PRISMA 2020 (BMJ 2021;372:n71), AMSTAR-2 (BMJ 2017;358:j4008), "
             "Cochrane Handbook v6.x.*")
    return body


GAP_ZH = {
    "real_gap": "真实缺口（该窄方向在大类中仍欠研究）",
    "saturated": "已饱和（已有大量同类 Meta，须明确增量）",
    "caution": "需谨慎（方向已有覆盖，须差异化）",
    "unverified": "未验证",
}


def _gap_label(verdict):
    return GAP_ZH.get(verdict, verdict or "—")


def _ratio_str(r):
    """Render a narrow/broad hit-count ratio as '1/N' (if <1) or 'Nx' (if ≥1)."""
    if r is None:
        return "—"
    try:
        r = float(r)
    except (TypeError, ValueError):
        return "—"
    if r <= 0:
        return "—"
    if r >= 1:
        return "%.1fx" % r
    return "1/%d" % max(1, round(1.0 / r))


def _gap_section(gap):
    """Render the live real-gap evidence block for the Quick card.

    Grounded in `literature_probe.py` output (Cochrane hit_count / PubMed
    hit_count). The 'broad' topic comparison yields the narrow/broad ratio
    (e.g. 1/10 → 'real gap'). Degrades to 'unverified' when probe unavailable.
    """
    if not gap:
        return ("\n**真实缺口证据（实时探针）**: 未提供 — Full 评估将运行实时去重探针 "
                "(Cochrane / PubMed) 补充。")
    if gap.get("verdict") == "unverified" or gap.get("probe_used") is False:
        return ("\n**真实缺口证据（实时探针）**: ⚠️ 探针不可用（网络受限），缺口未验证；"
                "Full 评估将重跑去重检索。")
    narrow = gap.get("narrow", {}) or {}
    broad = gap.get("broad", {}) or {}
    ratio = gap.get("ratio_narrow_over_broad")
    lines = ["\n## 真实缺口证据（实时探针） / Real-Gap Evidence (Live Probe)",
             "- **Cochrane (CDSR)**: %s" % narrow.get("cochrane", "—"),
             "- **PubMed SR/MA（近 5 年 / last 5y）**: %s" % narrow.get("pubmed", "—")]
    if broad:
        bt = broad.get("topic", "宽泛方向")
        bp = broad.get("pubmed", "—")
        if ratio is not None:
            lines.append("- **对比 %s**: 约为其（PubMed %s）的 **%s**" % (bt, bp, _ratio_str(ratio)))
        else:
            lines.append("- **对比 %s**: PubMed %s" % (bt, bp))
    label = gap.get("label") or _gap_label(gap.get("verdict"))
    verdict = gap.get("verdict", "")
    icon = "✅" if verdict == "real_gap" else ("🔴" if verdict == "saturated" else "⚠️")
    lines.append("- **缺口判定**: %s %s" % (icon, label))
    if gap.get("summary"):
        lines.append("  - %s" % gap["summary"])
    return "\n".join(lines)


def build_quick_card(d):
    """Quick assessment: 1-page decision card (not a full report).

    Fuses the 6-dimension score card with live real-gap evidence so the card
    carries BOTH the score verdict AND the dedup-probe gap signal (R7 grounding).
    """
    s = d.get("scores") or {}
    lines = [
        f"# Quick Assessment 快速评估 — {d.get('title', 'Untitled')}",
        "",
        f"**Date 日期**: {d.get('date', '')} | **Slug**: `{d.get('slug', '')}`",
        "",
        "| Dimension 维度 | Score /5 评分 |",
        "|---|---|",
        f"| Clinical value 临床价值 | {s.get('clinical', '—')} |",
        f"| Methodological feasibility 方法学可行性 | {s.get('feasibility', '—')} |",
        f"| Data availability 数据可得性 | {s.get('data', '—')} |",
        f"| Novelty 新颖性 | {s.get('novelty', '—')} |",
        f"| Heterogeneity controllability 异质性可控性 | {s.get('heterogeneity', '—')} |",
        f"| Bias & reproducibility 偏倚与可重复性 | {s.get('reproducibility', '—')} |",
        f"| **Total 总分** | **{s.get('total', '—')}/{s.get('total_max', 30)}** |",
        "",
        f"**Verdict 结论 (screen 筛查)**: {verdict_label(d.get('verdict'))}",
        _gap_section(d.get("gap")),
        "",
        f"**Key risks 关键风险**: {_fmt_list(d.get('key_risks')) or '—'}",
        "",
        "> ⚠️ Quick assessment is a screen, NOT a final go/no-go. "
        "Recommend Full assessment if any dimension is ⚠️/❌ or verdict is hold/veto.\n"
        "> ⚠️ 快速评估仅为筛查，不是最终 go/no-go 结论；任一维度 ⚠️/❌ 或判定为 hold/veto 时，建议做 Full 完整评估。",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# HTML
# ---------------------------------------------------------------------------

def _html_escape(s):
    # 标准库 html.escape：完整转义 & < > 及引号（quote=True），避免手动 replace 漏引号
    return html.escape(str(s), quote=True)


_INLINE_CODE_RE = re.compile(r"`([^`]+)`")


def _inline_md(s):
    """行内标记：**bold** 交替配对 + `code`。输入须已 HTML 转义。"""
    parts = s.split("**")
    if len(parts) > 1:
        s = parts[0] + "".join(
            (f"<strong>{p}</strong>" if i % 2 else p) for i, p in enumerate(parts[1:], 1))
    return _INLINE_CODE_RE.sub(r"<code>\1</code>", s)


def md_to_html(md):
    """Markdown → HTML（报告显示用）。

    2026-11-02 重写，修四处渲染缺陷：
      ① 空行不再一律转 `<br>`（原实现导致 `<br>` 满屏、行距失控）；
      ② 列表项用 `<ul>` 包裹（原实现输出裸 `<li>`，HTML 不合法）；
      ③ 行内反引号渲染为 `<code>`（原实现把反引号原样吐出）；
      ④ 表格 header 用显式状态标志（原实现靠 `"<table>" in out[-1]` 字符串包含判断，
         单元格内容含 `<table>` 就会误判）。
    占位符仍以 `<p>RADAR_CHART_PLACEHOLDER</p>` 形式输出，保持与 build_html 的替换契约不变。
    """
    out = []
    in_table = False
    in_list = False
    header_seen = False

    def _close_table():
        nonlocal in_table, header_seen
        if in_table:
            out.append("</table>")
            in_table = False
            header_seen = False

    def _close_list():
        nonlocal in_list
        if in_list:
            out.append("</ul>")
            in_list = False

    for raw in md.splitlines():
        s = _html_escape(raw).rstrip()
        line = s.strip()

        if line.startswith("|"):
            _close_list()
            cells = [c.strip() for c in line.strip("|").split("|")]
            # 分隔行：全部单元格由 - : 空格 组成（如 `---` / `:--:`）
            if cells and all(c and set(c) <= {"-", ":", " "} for c in cells):
                continue
            if not in_table:
                out.append("<table>")
                in_table = True
                header_seen = False
            tag = "td" if header_seen else "th"
            out.append("<tr>" + "".join(
                f"<{tag}>{_inline_md(c)}</{tag}>" for c in cells) + "</tr>")
            header_seen = True
            continue

        _close_table()

        if not line:
            _close_list()
            continue
        if line.startswith("### "):
            _close_list()
            out.append(f"<h3>{_inline_md(line[4:])}</h3>")
        elif line.startswith("## "):
            _close_list()
            out.append(f"<h2>{_inline_md(line[3:])}</h2>")
        elif line.startswith("# "):
            _close_list()
            out.append(f"<h1>{_inline_md(line[2:])}</h1>")
        elif line.startswith("> "):
            _close_list()
            out.append(f"<blockquote>{_inline_md(line[2:])}</blockquote>")
        elif line.startswith("- ") or line.startswith("* "):
            if not in_list:
                out.append("<ul>")
                in_list = True
            out.append(f"<li>{_inline_md(line[2:])}</li>")
        elif len(line) >= 3 and not line.strip("-").strip():
            _close_list()
            out.append("<hr>")
        else:
            _close_list()
            out.append(f"<p>{_inline_md(line)}</p>")

    _close_table()
    _close_list()
    return "\n".join(out)


def build_html(d):
    md = build_markdown(d) if d.get("path") != "quick" else build_quick_card(d)
    radar = _radar_svg(d.get("scores"))
    gapbar = _gap_bar_svg(d.get("candidate_landscape"))
    rendered = md_to_html(md)
    # Replace placeholder tokens (wrapped as <p>…</p> by the converter) with charts
    rendered = rendered.replace("<p>RADAR_CHART_PLACEHOLDER</p>", radar)
    rendered = rendered.replace("<p>GAPBAR_CHART_PLACEHOLDER</p>", gapbar or "")
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{_html_escape(d.get('title', 'Topic Report'))}</title>
<style>
body {{ font-family: -apple-system, "Segoe UI", "Microsoft YaHei", sans-serif;
       max-width: 860px; margin: 2rem auto; padding: 0 1rem; color: #222; line-height: 1.65; }}
h1 {{ font-size: 1.5rem; border-bottom: 2px solid #4a7; padding-bottom: .4rem; }}
h2 {{ font-size: 1.15rem; margin-top: 1.8rem; color: #164; }}
h3 {{ font-size: 1.02rem; margin-top: 1.4rem; color: #2a7; }}
table {{ border-collapse: collapse; width: 100%; margin: .6rem 0; }}
th, td {{ border: 1px solid #ccc; padding: .35rem .55rem; font-size: .9rem; text-align: left; }}
th {{ background: #eef7f2; }}
blockquote {{ border-left: 4px solid #4a7; margin: .5rem 0; padding: .3rem .8rem;
             background: #f6fbf8; color: #345; }}
hr {{ border: none; border-top: 1px dashed #bbb; margin: 1.2rem 0; }}
code {{ background: #f4f4f4; padding: .1rem .3rem; border-radius: 3px; }}
svg {{ display: block; margin: .8rem auto; }}
</style>
</head>
<body>
{rendered}
</body>
</html>"""


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main(argv=None):
    ap = argparse.ArgumentParser(description="Topic-selection report generator (11 sections).")
    ap.add_argument("input", help="input JSON file")
    ap.add_argument("output", help="output file (.md/.html) or '-' for stdout")
    ap.add_argument("--format", choices=["md", "html", "auto"], default="auto",
                    help="output format (default: auto-detect from extension)")
    args = ap.parse_args(argv)

    try:
        with open(args.input, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        sys.exit(f"ERROR: input not found: {args.input}")
    except json.JSONDecodeError as e:
        sys.exit(f"ERROR: invalid JSON in {args.input}: {e}")

    fmt = args.format
    if fmt == "auto":
        fmt = "html" if args.output.lower().endswith((".html", ".htm")) else "md"

    if data.get("path") == "quick":
        body = build_quick_card(data)
    else:
        body = build_markdown(data)

    if fmt == "html":
        body = build_html(data)

    if args.output == "-":
        sys.stdout.write(body + "\n")
    else:
        with open(args.output, "w", encoding="utf-8") as f:
            f.write(body + "\n")
        print(f"OK wrote {args.output} ({fmt})")


if __name__ == "__main__":
    main()
