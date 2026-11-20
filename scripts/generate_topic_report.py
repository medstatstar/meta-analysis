#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
generate_topic_report.py — Meta-analysis topic-selection report generator.

Reads a topic-assessment JSON (schema: references/topic-selection.md "Output
contract") and renders a 3-part / 15-section (+ Appendix A) Markdown or HTML
report. The report is organised around the two questions the reader actually
asks, everything else being condensed supporting material:
  Part 1 能不能过 — verdict + six-dimension scores + cross-checks + dedup/gap
  Part 2 怎么改   — reconstruction pathway (§6–§10)
  Part 3 依据与合规 — original-topic question/methods/compliance + actions + gaps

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

# 裁决归一化守卫：复用 adapters/topic_assess 的唯一标准（单一真源，不在本文件
# 另立阈值）。2026-11-18 加入，防对话手填 scores/verdict 与 gap 判定打架。
try:
    _adapters_dir = _os.path.join(_os.path.dirname(_script_dir), "adapters")
    if _adapters_dir not in sys.path:
        sys.path.insert(0, _adapters_dir)
    import topic_assess as _ta
except ImportError:  # 极端降级：守卫跳过，但报告仍可生成
    _ta = None

# gap 判定 label → novelty 分数；规则已上移云端（IP 保护），本地不保留数值副本。
# 2026-11-19 方案 B：从评估契约读取，缺失时不本地推导（fail-closed）。
# 惰性取值：pytest 同一会话会复用首个 import 的模块快照，常量快照会把「env 未就绪」
# 时的空映射固化下来，导致守卫假失效。
_SEV_TO_SCORE = {}
_SEV_LOADED = False


def _sev_map():
    """返回 gap label → novelty 分值映射；发布包无规则时返回空字典。"""
    global _SEV_TO_SCORE, _SEV_LOADED
    if _SEV_LOADED:
        return _SEV_TO_SCORE
    ta = sys.modules.get("topic_assess") or _ta
    score_map = getattr(ta, "_SEV_SCORE", None) if ta is not None else None
    label_map = getattr(ta, "_SEV_LABEL", None) if ta is not None else None
    if score_map and label_map:
        _SEV_TO_SCORE = {lab: score_map[sev] for sev, lab in label_map.items()}
        _SEV_LOADED = True
    return _SEV_TO_SCORE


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
    if isinstance(v, str) and v.startswith("reconstruct:"):
        dim = v.split(":", 1)[1]
        dim_zh = VETO_DIM_ZH.get(dim, dim)
        return f"须重构 (reconstruct:{dim} · {dim_zh}饱和)"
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


_REASON_RE = re.compile(r"(?:\*\*)?\s*理由(?:\*\*)?\s*[：:]\s*")
_REASON_LEAD = re.compile(r"^\s*(?:\*\*)?\s*理由(?:\*\*)?\s*[：:]")
_NOCHANGE_HEAD = ("维持", "保持", "沿用", "不变", "仍为", "仍以", "保留原")
_CHANGE_HEAD = ("提为", "升为", "新增", "替换", "改为", "扩展", "收窄", "细化", "重定义")


def _is_nochange(head):
    """结论段是否「未改动原结局」（维持/保留，且没有提出真正的改动动作）。"""
    return any(k in head for k in _NOCHANGE_HEAD) and not any(k in head for k in _CHANGE_HEAD)


def _drop_nochange_reason(items):
    """去掉「结局未改动」条目的理由句（用户 2026-11-19 反馈）。

    理由句的作用是解释**为什么改**。条目本身写「维持原题结局」时，理由只是
    内部硬约束的自我说明（如「不得将其再次定义为唯一主要结局」），对读者没有
    信息量，反而像在解释一件并未发生的事。因此仅在结论段确实改动了结局
    （提为/升为/新增/替换/收窄…）时才保留理由。

    两种形态都处理：理由与结论同在一项（「结论。理由：…」）、理由独立成项。
    """
    if not isinstance(items, list):
        return items
    out = []
    for it in items:
        if not isinstance(it, str):
            out.append(it)
            continue
        if _REASON_LEAD.match(it):
            prev = next((x for x in reversed(out) if isinstance(x, str) and x.strip()), "")
            if _is_nochange(prev):
                continue
            out.append(it)
            continue
        parts = _REASON_RE.split(it, maxsplit=1)
        if len(parts) > 1 and _is_nochange(parts[0].strip()):
            out.append(parts[0].strip())
            continue
        out.append(it)
    return out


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


def _pico_table(pico, d=None):
    """Render PICO table from pico dict.

    2026-11-18 CTQA：检索词列此前直接读 `pico.search_terms.<维>`，缺失时**静默
    留空**——用户看到整列空白、无从判断是「没做」还是「漏填」。现补兜底：
    该维检索词缺失时用该维定义顶上并在表下注明，维度定义也缺失才留「—」。

    2026-11-20 审计：O/S 本就不进检索式，明确写「不参与检索」；P/I/C 若本次
    探针有真实 query（dedup_layers / rct_probe / prospero）则回显实际检索式，
    否则沿用 picos_en 兜底并保留原注释。
    """
    p = pico or {}
    st = p.get("search_terms") or {}
    real = _real_queries(d)
    real_text = "；".join("%s：%s" % (src, _clip_text(q, 120)) for src, q in real)
    _rows = [("P 人群", "P"), ("I/E 干预/暴露", "I"), ("C 对照", "C"),
             ("O 结局", "O"), ("S 研究设计", "S")]
    rows, borrowed, filled = [], [], 0
    for label, key in _rows:
        val = p.get(key, "") or "—"
        if val != "—":
            filled += 1
        if key in ("O", "S"):
            term = "不参与检索（O 噪声大 / S 由出版类型覆盖）"
        elif real:
            term = real_text
        else:
            term = st.get(key, "")
            if not term:
                term = val
                if term != "—":
                    borrowed.append(key)
        rows.append([label, val, term])
    table = _md_table(["Element 要素", "Definition 定义", "Search terms 检索词"], rows)
    if filled == 0:
        # 2026-11-19 用户实测：PICOS 明明在 §2/§4 被当作「齐备」用于评分，
        # §11 表格却四个格子全空，读者无从判断是漏填还是没给。
        table += ("\n\n> ⚠️ 本报告未收到 PICOS 定义（评分所用的 PICOS 来自输入侧）。"
                  "上表按「未提供」显示，不代表该维度为空。")
    if borrowed:
        table += ("\n\n> 注：%s 未单列检索词，暂以该维定义代替；完整检索式见下方检索策略。"
                  % "、".join(borrowed))
    if st.get("filters"):
        table += "\n\nFilters 过滤: " + str(st["filters"])
    return table


def _dim_cell(s, key):
    """六维评分表单元格：缺键=不适用（—），键在但值 None=探针未验证。

    2026-11-02：原先一律用 `s.get(key, "—")`，把「该维度不适用」（旧四维输入
    没有 heterogeneity/reproducibility）与「探针故障导致未评分」混为一谈，读者
    无法分辨。现区分两者。
    """
    if key not in s:
        return "—"
    v = s.get(key)
    return "未验证" if v is None else v


def _concise_anchor(text, dim=None):
    """精简评分锚点：只留核心结论一句，去掉口径细节/多源 trail 括号（2026-11-19）。

    用户实测六维锚点解释过长、没必要。策略：
      - 去掉「（...）」括号补充（含嵌套），只保留主句；
      - 主句按「；」切分取第一段（评分依据），丢掉「建议人工/LLM 确认」等尾巴；
      - clinical 的检索代理句补来源标注（「近5年 RCT 1/8」是样本统计，非全库计数）。
    """
    if not text:
        return ""
    t = str(text)
    # 去括号内容（含全角/半角，简单一层——锚点嵌套最多一层）
    t = re.sub(r"（[^）]*）", "", t)
    t = re.sub(r"\([^)]*\)", "", t)
    # 取第一分句
    first = re.split(r"[；;]", t)[0].strip()
    # clinical：保留检索代理的核心判断（如「临床关注度低」），去掉分数细节；
    # 「1/8」等样本统计不是全库计数，保留但标注来源避免误读。
    if dim == "clinical" and "检索代理" in str(text):
        m = re.search(r"临床关注度(高|低)", str(text))
        if m:
            first = "临床价值属判断项，检索代理（RCT 样本统计）判断关注度%s" % m.group(1)
        else:
            first = "临床价值属判断项，检索代理无足够信号"
    # novelty：PROSPERO 按权重折算（2026-11-20 起 sqrt，上限 25）并入精确下限，
    # 原文「PROSPERO 171 = 13」
    # 会让读者对不上账。标注只说「加权综合」，不暴露内部折算公式与折算值
    # （用户 2026-11-19 反馈：「折11」属内部算法细节，报告不该出现）。
    if dim == "novelty" and "PROSPERO" in first and "加权综合" not in first and "折" not in first:
        m = re.search(r"PROSPERO\s*(\d+)", first)
        if m and int(m.group(1)) > 0:
            first = first.replace(m.group(0), "PROSPERO %s 加权综合" % m.group(1))
    return first or t.strip()


def _score_table(scores, anchors):
    """Render the six-dimension score table (0–5 per dim, total 0–30)."""
    s = scores or {}
    a = anchors or {}
    rows = [
        ["Clinical value 临床价值", _dim_cell(s, "clinical"), _concise_anchor(a.get("clinical"), "clinical")],
        ["Methodological feasibility 方法学可行性", _dim_cell(s, "feasibility"), _concise_anchor(a.get("feasibility"))],
        ["Data availability 数据可得性", _dim_cell(s, "data"), _concise_anchor(a.get("data"))],
        ["Novelty 新颖性", _dim_cell(s, "novelty"), _concise_anchor(a.get("novelty"), "novelty")],
        ["Heterogeneity controllability 异质性可控性", _dim_cell(s, "heterogeneity"), _concise_anchor(a.get("heterogeneity"))],
        ["Bias & reproducibility 偏倚与可重复性", _dim_cell(s, "reproducibility"), _concise_anchor(a.get("reproducibility"))],
    ]
    total = s.get("total", "—")
    total_max = s.get("total_max")
    if not isinstance(total_max, int):
        _n = len([k for k in ("clinical", "feasibility", "data", "novelty",
                              "heterogeneity", "reproducibility")
                  if isinstance(s.get(k), int)])
        total_max = 5 * _n if _n else 30
    # 2026-11-19：删掉阈值规则尾巴（≥25/21/15…）——内部规则不展示
    return _md_table(["Dimension 维度", "Score /5 评分", "Anchor reason 评分锚点"], rows) + \
        f"\n\n**Total 总分**: {total}/{total_max}"


def _rule_span(checks):
    """从实际 cross_checks 里派生规则区间（如 R1–R7），不再硬编码 R1–R6。

    2026-11-02 修：契约 §R1–R7 已定义 R7，但渲染层标题写死 R1–R6，
    导致即使输入含 R7 也不呈现，候选方向排序是否合规无法被核验。
    """
    rules = [str(c.get("rule")) for c in (checks or []) if c.get("rule")]
    if not rules:
        return "R1–R7"
    return rules[0] if len(rules) == 1 else "%s–%s" % (rules[0], rules[-1])


_UNCHECKED_MARKERS = ("无法校验", "未提供候选", "无法验证",
                      "not verif", "cannot be checked")


def _cross_checks_body(checks):
    """Render cross-check rules as a per-rule status list (§5).

    2026-11-02 结构梳理：原先只输出一行摘要（如「R1–R7 全部通过」），
    区间内每条的触发状态与重审说明被压平，读者无法逐条核验。现逐条列出。
    """
    span = _rule_span(checks)
    if not checks:
        return ("未记录 (Full 模式必须运行 %s) / Not recorded (Full mode must run %s)"
                % (span, span))
    lines = ["**规则区间 Rule span**: %s" % span, ""]
    for c in checks:
        note = str(c.get("note") or "")
        # 2026-11-20 审计：R7「未提供候选方向，无法校验」原先把 triggered=False
        # 渲染成 🟢 通过 —— 未校验被当成通过，属于掩盖缺口。显式加第三态。
        if any(k in note for k in _UNCHECKED_MARKERS):
            fired = "⚪ 无法校验 Unchecked"
        else:
            fired = "🔴 触发 Fired" if c.get("triggered") else "🟢 通过 Passed"
        lines.append("- **%s** %s: %s" % (c.get("rule", "—"), fired, note))
    # 2026-11-20：小结从「N/总 条触发」改为三态分列；与逐条渲染共用同一判据，
    # 避免 note=无法校验 但 triggered=True 的条目被同时计入触发和无法校验。
    states = []
    for c in checks:
        _note = str(c.get("note") or "")
        if any(k in _note for k in _UNCHECKED_MARKERS):
            states.append("unchecked")
        elif c.get("triggered"):
            states.append("fired")
        else:
            states.append("passed")
    _fired = states.count("fired")
    _unchecked = states.count("unchecked")
    _passed = states.count("passed")
    lines += ["", "**小结 Summary**: %d 条触发 / %d 条通过 / %d 条无法校验。"
              % (_fired, _passed, _unchecked)]
    return "\n".join(lines)


def _compliance_prisma_items(comp):
    """PRISMA 条目列表（含 2026-11-20 编号补正与两条必备 note 补全）。"""
    comp = comp or {}
    prisma = [dict(x) for x in (comp.get("prisma") or []) if isinstance(x, dict)]
    if prisma:
        by_num = {}
        for _x in prisma:
            by_num.setdefault(str(_x.get("item", "")), _x)
        _p9 = by_num.get("9")
        if _p9 and "提取表" not in str(_p9.get("note") or ""):
            _p9["note"] = "提取表待方案阶段构建"
        if "11" not in by_num:
            prisma.append({"item": 11, "status": "plan",
                           "note": "按设计选 RoB 2 / ROBINS-I"})
    return prisma


def _compliance_sections(comp):
    """Render PRISMA + AMSTAR-2 rows from compliance dict.

    2026-11-19 用户实测：表里只有裸编号「9」，读者不知道第九项是什么，
    §15 又只写「PRISMA #9 项待补」。现在条目列一律带条目名，AMSTAR-2 同理。

    2026-11-20 审计：PRISMA 2020 编号错位补正 —— #9=资料收集过程、
    #11=研究偏倚风险评估、#12=效应量指标、#13=合并方法。数据侧偶有错名/
    缺项，渲染层以 _PRISMA_ITEM_ZH 统一「编号→名称」，并补齐两条必备 note
    （#9 提取表待方案阶段构建；#11 按设计选 RoB 2 / ROBINS-I，plan 状态）。
    """
    comp = comp or {}
    prisma = _compliance_prisma_items(comp)
    prisma_rows = ""
    for item in prisma:
        num = str(item.get("item", ""))
        name = _PRISMA_ITEM_ZH.get(num, "")
        label = ("%s · %s" % (num, name)) if name else num
        prisma_rows += f"| {label} | {item.get('status', '')} | {item.get('note', '')} |\n"
    amstar_rows = ""
    for dom in comp.get("amstar2", []):
        key = str(dom.get("domain", ""))
        name = _AMSTAR_DOMAIN_ZH.get(key, "")
        label = ("%s · %s" % (key, name)) if name else key
        amstar_rows += f"| {label} | {dom.get('status', '')} | {dom.get('note', '')} |\n"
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

    def _num(key):
        """取分：键缺失或值为 None（探针故障→该维未验证）都按 0 绘制。

        2026-11-18 修：原用 ``s.get(key, 0)`` 只在**键缺失**时兜底；探针不可用时
        assess() 会把该维显式写成 None（如 novelty=None），``.get`` 返回 None，
        随后 ``val / maxv`` 抛 TypeError 直接崩掉报告生成（CTQA 实测）。
        """
        v = s.get(key)
        return v if isinstance(v, (int, float)) else 0

    dims = [
        ("临床价值", _num("clinical")),
        ("方法学可行性", _num("feasibility")),
        ("数据可得性", _num("data")),
        ("新颖性", _num("novelty")),
        ("异质性可控性", _num("heterogeneity")),
        ("偏倚与可重复性", _num("reproducibility")),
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


# 候选方向排序/配色唯一映射（表格与条形图共用，避免两套逻辑漂移）
_VERDICT_COLOR = {"real_gap": "#388e5a", "empty": "#388e5a",
                  "caution": "#f9a825", "saturated": "#d32f2f",
                  "oversaturated": "#d32f2f", "unverified": "#90a4ae"}
_VERDICT_ORDER = {"real_gap": 0, "empty": 0, "caution": 1,
                  "saturated": 2, "oversaturated": 3, "unverified": 4}


def _sorted_candidates(cands):
    """按 verdict 档位 → disposition（首选优先）→ broad_n 升序排序；None 排最后。

    2026-11-20 修复：旧版只按 verdict + broad_n 升序，导致「次选」方向（broad_n 更小）
    排在「首选」前面，读者直觉矛盾（文献更少的反倒次选）。disposition 是云端语义判断
    （结合可纳入研究量/可行性），应优先于纯命中数；同档内先按它排，再按 broad_n。
    """
    def key(c):
        v = c.get("verdict") or "unverified"
        bn = c.get("broad_n")
        try:
            bn = float(bn) if bn is not None else None
        except (TypeError, ValueError):
            bn = None
        disp = str(c.get("disposition") or "")
        disp_rank = 0 if "首选" in disp else (2 if "放弃" in disp else 1)
        return (_VERDICT_ORDER.get(v, 9), disp_rank,
                bn if bn is not None else float("inf"))
    return sorted([c for c in (cands or []) if c], key=key)


def _enrich_candidates(cands, gap=None):
    """原题方向 = 窄方向本身：候选缺 narrow_pubmed/ratio 时用 §4 真跑值回填。

    2026-11-18 用户实测：§4 已真跑得到窄方向 PubMed 与窄/宽比，§5 原题行却空着
    「—」——两节数据没打通。原题方向的这两个值本就等于 §4 的窄方向 / 窄宽比，
    故渲染前回填。仍无真实值则维持缺省，绝不编数。
    """
    if not cands:
        return []
    gap = gap or {}
    narrow_pm = (gap.get("narrow") or {}).get("pubmed")
    ratio = gap.get("ratio_narrow_over_broad")

    def _is_num(v):
        try:
            float(v)
            return True
        except (TypeError, ValueError):
            return False

    def _is_orig(c):
        lab = str(c.get("label") or "")
        return ("原题" in lab) or (str(c.get("disposition") or "") == "原题")

    out = []
    for c in cands:
        c = dict(c)
        if _is_orig(c):
            if c.get("narrow_pubmed") in (None, "") and narrow_pm is not None:
                c["narrow_pubmed"] = narrow_pm
            if not _is_num(c.get("ratio")) and _is_num(ratio):
                c["ratio"] = float(ratio)
        out.append(c)
    return out


def _gap_bar_svg(candidates, gap=None):
    """同类 SR/MA 严格口径条形图（2026-11-18 与工作台同一判定标准）。

    `candidates`: {label, broad_n (严格口径同类 SR/MA 数，唯一判定依据),
    verdict (由 topic_assess.judge_gap 判), ratio (窄/宽，仅展示), disposition}。
    条形按绝对数（log 缩放），参考线 5/20/100；颜色按 verdict。
    ⚠️ 无 broad_n 时不回退到 narrow_pubmed（那是宽口径，会与工作台矛盾）——标「—」。
    """
    if not candidates:
        return None
    candidates = _enrich_candidates(candidates, gap)   # 原题方向回填 §4 真跑窄/宽值
    items = []
    for c in candidates:
        # 只用严格口径 broad_n；绝不回退到 narrow_pubmed（宽口径，会造成两路径矛盾）
        try:
            bn = float(c["broad_n"]) if c.get("broad_n") is not None else None
        except (TypeError, ValueError):
            bn = None
        try:
            ratio = float(c.get("ratio"))
        except (TypeError, ValueError):
            ratio = None
        v = c.get("verdict") or "unverified"
        items.append((c.get("label", ""), bn, ratio,
                      _VERDICT_COLOR.get(v, "#90a4ae"), _VERDICT_ORDER.get(v, 9)))
    # 按判定档位（缺口→饱和）排序；同档按同类 SR/MA 数升序——与工作台「越拥挤越靠后」一致
    items.sort(key=lambda it: (it[4], it[1] if it[1] is not None else -1))
    W, x0, bar_max = 760, 240, 420
    H = 48 + len(items) * 44 + 16
    import math
    def _bw(n):
        return 0 if n is None or n <= 0 else bar_max * min(math.log10(n + 1) / math.log10(201), 1.0)
    ref = ""
    for rf_val, lab in [(5, "缺口线 5"), (20, "谨慎线 20"), (100, "饱和线 100")]:
        rx = x0 + _bw(rf_val)
        ref += (f'<line x1="{rx:.1f}" y1="38" x2="{rx:.1f}" y2="{H - 16}" '
                f'stroke="#90a4ae" stroke-width="1" stroke-dasharray="4 3"/>')
        ref += (f'<text x="{rx:.1f}" y="32" font-size="10" fill="#607d8b" '
                f'text-anchor="middle">{lab}</text>')
    bars = ""
    y = 48
    for label, bn, ratio, color, _ in items:
        bars += (f'<text x="{x0 - 8}" y="{y + 15}" font-size="11" text-anchor="end" '
                 f'fill="#333">{label}</text>')
        bw = _bw(bn)
        bars += (f'<rect x="{x0}" y="{y}" width="{bw:.1f}" height="22" rx="3" fill="{color}"/>')
        extra = "" if ratio is None else ("  · 窄/宽 %.2f" % ratio)
        bn_txt = ("同类 SR/MA %d 篇" % int(bn)) if bn is not None else "同类 SR/MA —（未提供严格数）"
        bars += (f'<text x="{x0 + bw + 6:.1f}" y="{y + 16}" font-size="11" fill="#333">'
                 f'{bn_txt}{extra}</text>')
        y += 44
    title = (f'<text x="10" y="18" font-size="13" fill="#164">'
             f'候选方向同类 SR/MA（严格口径 · 与工作台同一判定标准；纵序：缺口→饱和，条长为绝对数）</text>')
    return (f'<svg viewBox="0 0 {W} {H}" xmlns="http://www.w3.org/2000/svg" '
            f'style="max-width:760px;width:100%;height:auto">{title}{ref}{bars}</svg>')


def _candidate_landscape_table(cands, gap=None):
    """Compact Markdown table of candidate directions (derived field).

    2026-11-18 用户裁定：窄/宽比来自**父方向探针**，未跑就不得用「—」占位——
    故当所有候选都没有真实 ratio 时，**整列不渲染**（有则保留，缺失行仍显示「—」）。

    原题方向 = 窄方向本身：其 `narrow_pubmed` / `ratio` 若候选对象没给，
    用 §4 已真跑出的 `gap.narrow.pubmed` / `gap.ratio_narrow_over_broad`
    **回填**（2026-11-18 用户实测：§4 有真实值而 §5 原题行却空着「—」，
    两节数据没打通）。仍无真实值则维持缺省，不编数。
    """
    if not cands:
        return ""

    def _cell(v):
        """空值统一显示「—」：旧实现把 None 直接交给 _md_table → 渲染成空单元格，
        读者看不出是「未探针」还是漏填（2026-11-18 用户实测反馈）。"""
        return v if v not in (None, "") else "—"

    def _is_num(v):
        try:
            float(v)
            return True
        except (TypeError, ValueError):
            return False

    ordered = _sorted_candidates(_enrich_candidates(cands, gap))  # 缺口→饱和；原题回填 §4 真值
    has_ratio = any(_is_num(c.get("ratio")) for c in ordered)
    header = ["候选方向 Candidate", "缺口判定 Gap", "同类SR/MA(严格) Broad N",
              "窄PubMed(5y) Narrow"]
    if has_ratio:
        header.append("窄/宽比 Ratio(仅参考)")
    header += ["Cochrane", "处置 Disposition"]
    rows = []
    for c in ordered:
        row = [
            _cell(c.get("label")),
            _gap_label(c.get("verdict")),
            _cell(c.get("broad_n")),        # 严格口径同类 SR/MA 数 = 唯一判定依据
            _cell(c.get("narrow_pubmed")),
        ]
        if has_ratio:
            row.append(_ratio_str(c.get("ratio")))
        row += [_cell(c.get("cochrane")), _cell(c.get("disposition"))]
        rows.append(row)
    return _md_table(header, rows)


# ---------------------------------------------------------------------------
# Renderers
# ---------------------------------------------------------------------------

def _labeled_groups(groups):
    """Render [(label, value), ...] as '**label**\\n\\nbody' blocks (§7/§8)."""
    out = []
    for label, val in groups:
        if not val:
            continue
        body = _fmt_bullets(val) if isinstance(val, list) else str(val)
        out.append(f"**{label}**\n\n{body}")
    return "\n\n".join(out)


_OUTCOME_SEP = re.compile(r"\s*[｜|]\s*")
_DIM_ORDER = ("data", "novelty", "feasibility", "heterogeneity", "reproducibility", "clinical")


def _weakest_dim(scores):
    """最弱维度（并列按 data > novelty > feasibility > heterogeneity > repro > clinical）。"""
    scores = scores or {}
    best = None
    for d in _DIM_ORDER:
        v = scores.get(d)
        if isinstance(v, int):
            if best is None or v < best[1]:
                best = (d, v)
    return best


def _clip_text(text, limit=110):
    """按**词边界**截断长文本（题录标题），并补省略号。

    2026-11-19：原先直接 `[:110]`，实测切出
    「…and body mass index: a meta-analysis of r」「…for Chronic Kidney」这种
    半截单词，出现在 §5 题录表与 §6 对标句里，像数据损坏。现退到最后一个
    空白处再截；CJK 无空格时按字数截。
    """
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(s) <= limit:
        return s
    head = s[:limit]
    cut = head.rfind(" ")
    if cut >= 0:                         # 退到最后一个词边界；无空格时 cut=-1 按字数截
        head = head[:cut]
    return head.rstrip(" ,;:.-—") + "…"


def _count_cell(text):
    """把 dedup 的整句（「120 篇 SR/MA（近 5 年）」）压成「120 篇（近 5 年）」。

    §6 证据表的列名已经说明了是什么，值里再重复一遍「SR/MA」只会让表更难读。
    """
    s = str(text or "").strip()
    m = re.search(r"(\d[\d,]*)", s)
    if not m:
        return s
    n = m.group(1).replace(",", "")
    if "篇" in s:
        unit = "篇"
    elif "项" in s or "方案" in s:
        unit = "项"
    else:
        unit = "篇"
    extra = "（近 5 年）" if "近 5 年" in s else ""
    return "%s %s%s" % (n, unit, extra)


def _recon_evidence_rows(d):
    """§6 的「证据底座」：把本次探针的硬数字排成表并解释各自在决策中的作用。

    2026-11-19 用户反馈：§6 只有两句「已饱和 / novelty 仅 2 分」，读者看不到支撑，
    也不知道为什么必须重构。这里不引入任何新数据（全部来自 §4/§2 同源结果），
    只把「数字 → 它决定了什么」讲清楚，避免与 §4 出现两套数。
    """
    dd = d.get("dedup") or {}
    gap = d.get("gap") or {}
    rows = []
    # 2026-11-19：SR/MA 行必须与 §4/§5 的「判定依据」同数。
    # 旧版取 dedup.pubmed 展示串（PubMed 单库，如 120），而评分与 §4 用的是
    # 两库严格口径取高者 + Cochrane（122），同一份报告 §6 表里 120、正文 122，
    # 用户实测后判定为「两套数」。现优先取 gap.broad_n。
    _sr_n = gap.get("broad_n")
    if _sr_n is not None:
        rows.append(["同类 SR/MA（严格口径）", "%s 篇（判定口径，见 §4）" % _sr_n,
                     "本题是否已被系统综合过——决定「原题还能不能做」"])
    elif dd.get("pubmed"):
        rows.append(["同类 SR/MA（严格口径）", _count_cell(dd["pubmed"]),
                     "本题是否已被系统综合过——决定「原题还能不能做」"])
    _co_n = gap.get("cochrane_hits")
    if _co_n is not None:
        rows.append(["Cochrane 系统评价", "%s 篇" % _co_n,
                     "权威库里的同题综述，权重高于普通期刊 SR"])
    elif dd.get("cochrane"):
        rows.append(["Cochrane 系统评价", _count_cell(dd["cochrane"]),
                     "权威库里的同题综述，权重高于普通期刊 SR"])
    _pr_n = gap.get("pros_pero_hits")
    if _pr_n is not None:
        rows.append(["PROSPERO 在册方案", "%s 项" % _pr_n,
                     "同题方案是否已被抢注——决定「晚做还有没有位置」"])
    elif dd.get("prospero"):
        rows.append(["PROSPERO 在册方案", _count_cell(dd["prospero"]),
                     "同题方案是否已被抢注——决定「晚做还有没有位置」"])
    if d.get("expected_studies"):
        rows.append(["可纳入原始研究", _count_cell(d.get("expected_studies")),
                     "重构后的新 PICO 是否仍撑得起 k≥2"])
    w = _weakest_dim(d.get("scores"))
    if w:
        rows.append(["最弱维度", "%s %s/5（评分卡 §2）"
                     % (VETO_DIM_ZH.get(w[0], w[0]), w[1]),
                     "重构必须直接抬高这一维，动其他维度不解决否决"])
    return rows


def _recon_evidence_block(d):
    rows = _recon_evidence_rows(d or {})
    if not rows:
        return ""
    return ("**证据底座（本次探针实测，与 §2/§4 同源）**\n\n"
            + _md_table(["证据 Evidence", "本次结果 Result", "它决定了什么 What it settles"], rows))


def _picos_reframe_table(rec, d):
    """§7 「重构前后对照」：原题 PICOS → 重构后 PICOS + 改动理由。

    只在模型给出结构化 `picos_reframe` 时渲染；老契约（纯文本 outcomes）不渲染此表，
    退回原有 bullet 结构，保证向后兼容（云端 prompt 未更新时不会出空表）。
    """
    ref = rec.get("picos_reframe")
    if not isinstance(ref, dict) or not ref:
        return ""
    pico = (d or {}).get("pico") or {}
    _names = {"P": "P 人群", "I": "I/E 干预", "C": "C 对照",
              "O": "O 结局", "S": "S 研究设计"}
    rows = []
    for k in ("P", "I", "C", "O", "S"):
        cell = ref.get(k)
        if isinstance(cell, dict):
            to_v = str(cell.get("to") or "").strip()
            why = str(cell.get("why") or "").strip()
        else:
            to_v, why = str(cell or "").strip(), ""
        if not to_v:
            continue
        old = str(pico.get(k) or "—").strip() or "—"
        if to_v.strip() == old.strip():
            to_v = "（不变）%s" % to_v
        rows.append([_names[k], old, to_v, why or "—"])
    if not rows:
        return ""
    return ("**重构前后对照（改什么、为什么改）**\n\n"
            + _md_table(["维度 Dimension", "原题 Original", "重构后 Reconstructed",
                         "改动理由 Rationale"], rows))


def _outcome_table(items):
    """把「指标｜时间点｜效应量」三段式渲染成表格；无分隔符时返回空串（改走 bullet）。"""
    rows, structured = [], 0
    for it in (items or []):
        s = str(it or "").strip()
        if not s:
            continue
        parts = _OUTCOME_SEP.split(s)
        if len(parts) >= 3:
            structured += 1
            rows.append([parts[0], parts[1], parts[2]])
        elif len(parts) == 2:
            structured += 1
            rows.append([parts[0], parts[1], "—"])
        else:
            rows.append([s, "—", "—"])
    if not rows or structured == 0:
        return ""
    return _md_table(["结局 Outcome", "时间点/随访 Timepoint", "效应量 Effect measure"], rows)


_NEG_CLAIM = {
    # 渠道名 : (gap 字段, 单位, 否定断言在「渠道名之后」的匹配式)
    "PROSPERO": ("pros_pero_hits", "项",
                 re.compile(r"^[^，。；\n\d]{0,10}?"
                            r"(?:未检索到|未发现|未找到|未检出|未取到|未获得|未拿到|"
                            r"无匹配|没有(?:任何)?|暂无|0\s*项)"
                            r"[^，。；\n\d]{0,10}$", re.I)),
    "Cochrane": ("cochrane_hits", "篇",
                 re.compile(r"^[^，。；\n\d]{0,10}?"
                            r"(?:未检索到|未发现|未找到|未检出|未取到|未获得|未拿到|"
                            r"无匹配|没有(?:任何)?|暂无|0\s*篇)"
                            r"[^，。；\n\d]{0,10}$", re.I)),
}


def _fix_negation_claims(items, d):
    """把**整个分句都在说某库未检索到**的断言改成实测数字。

    2026-11-20 审计收紧：旧正则从「PROSPERO」一路吞到分号，会误改合法限定：
      · 「Cochrane 与 PROSPERO 均未检索到相关记录」（混合渠道，不该按单库改）；
      · 「PROSPERO 171 项中未检索到完全同 PICO 的方案」（限定语义，不该改）；
      · 「PROSPERO 未检索到 2019 年前的方案」（时间限定，不该改）。
    现在按标点切分，只改**分句以渠道名开头、且整句无数字**的裸否定；
    有数字/多渠道/后半句有限定语时原样保留。gap 无计数时也不猜。
    """
    if not items:
        return items
    gap = (d or {}).get("gap") or {}
    seq = items if isinstance(items, list) else [items]
    fixed = []
    for raw in seq:
        s = str(raw or "")
        parts = re.split(r"([，。；;\n])", s)
        for i, clause in enumerate(parts):
            core = re.sub(r"^[①②③④⑤⑥\s]+", "", clause)
            for name, (key, unit, pat) in _NEG_CLAIM.items():
                n = gap.get(key)
                if not isinstance(n, int) or n < 1 or not core.startswith(name):
                    continue
                if re.search(r"\d", core):        # 带数字 = 有明确限定，不动
                    continue
                if not pat.search(core[len(name):]):
                    continue
                _lead = clause[:len(clause) - len(core)]
                parts[i] = (_lead + ("%s 已注册 %d %s方案" % (name, n, unit)
                                     if name == "PROSPERO"
                                     else "%s 已收录 %d %s系统评价" % (name, n, unit)))
                break
        fixed.append("".join(parts))
    return fixed if isinstance(items, list) else fixed[0]


def _recon_meta_type_block(rec):
    """§7 的「Meta 类型判定」：推荐 + 理由 + 逐类排除（2026-11-20 补）。

    Part Two 原先只按 pairwise 写分析，网络 Meta / IPD / 剂量反应 / umbrella 等
    优化方向从不进入 LLM 视野。新 prompt 输出可选 `meta_type` 字段，有则渲染；
    旧契约/旧缓存没有该字段时整块跳过，不造成空表。
    """
    mt = rec.get("meta_type")
    if isinstance(mt, str) and mt.strip():
        mt = {"recommended": mt.strip()}
    if not isinstance(mt, dict) or not str(mt.get("recommended") or "").strip():
        return ""
    rec_type = str(mt.get("recommended") or "").strip()
    why = str(mt.get("why") or "").strip()
    ruled = mt.get("ruled_out") or []
    rows = [["推荐类型 Recommended", rec_type],
            ["理由 Why", why or "—"]]
    # 2026-11-20：另一 worker 可能在 meta_type 里生成 meta_type_check（选型核对），
    # 有则作为一行显示，避免该字段被静默丢弃。
    _check = str(mt.get("meta_type_check") or "").strip()
    if _check:
        rows.append(["类型核对 Meta type check", _check])
    out = ["**Meta 类型判定（重构后；原题类型见 §11）**", "",
           _md_table(["项 Item", "结论 Conclusion"], rows)]
    if isinstance(ruled, (list, tuple)) and ruled:
        out += ["", "**已排除的类型 Ruled out**", "",
                _fmt_bullets([str(x) for x in ruled if str(x).strip()])]
    elif isinstance(ruled, str) and ruled.strip():
        out += ["", "**已排除的类型 Ruled out**：" + ruled.strip()]
    return "\n\n".join(out)


def _time_to_event_hint(rec, d=None):
    """§7 时间-事件结局却写 RR/OR 时的确定性提示（2026-11-20）。

    §12 R5 规定时间-to-事件 → HR；若 §7 条目同时出现「死亡/住院/mortality/
    death/hospitali」与独立 RR/OR，说明效应量写错，必须在方案阶段统一。
    只在同一条目（或同一重构文本块）内同时命中才提示，避免跨条目误报。
    """
    _t2e = ("死亡", "住院", "mortality", "death", "hospitali")
    _bin = re.compile(r"(?<![A-Za-z])(?:RR|OR)(?![A-Za-z])", re.I)
    texts = []
    for k in ("primary_outcome", "secondary_outcome", "picos_reframe", "differential_vs"):
        v = (rec or {}).get(k)
        if isinstance(v, list):
            for x in v:
                if isinstance(x, dict):
                    texts.append(" ".join(str(y) for y in x.values()))
                else:
                    texts.append(str(x))
        elif isinstance(v, dict):
            texts.append(" ".join(str(y) for y in v.values()))
        elif v:
            texts.append(str(v))
    blob = " ".join(texts)
    low = blob.lower()
    if any(t in low for t in _t2e) and _bin.search(blob):
        return ("时间-事件结局以 HR 为准（§12 R5）；若按发生率提取才用 RR/OR，"
                "须在方案阶段统一")
    return ""


def _entity_consistency_warnings(rec, d=None):
    """检测重构文本里出现、但原题/PICOS 从未给出的疾病实体（2026-11-20）。

    这是**提示**而非改写：大模型偶发把原题疾病替换成无关病种（实测 SGLT2i/CKD
    被写成「常染色体显性多囊肾病」），若静默渲染会变成看似权威的错误结论。
    用词表里的疾病类中文术语做确定性比对，只报原文未出现过的项，最多 3 条。
    """
    try:
        terms = json.load(open(_os.path.join(_os.path.dirname(__file__), "..",
                                            "references", "term_map.json"),
                               encoding="utf-8"))
    except Exception:  # noqa: BLE001 - 词表缺失时降级为不提示，不阻断报告
        return []
    d = d or {}
    pico = d.get("pico") or {}
    base = " ".join([str(d.get("topic") or "")] +
                    [str(v) for v in pico.values() if isinstance(v, (str, int, float))])
    # 只查「重构定义」字段，不查 why/differential_vs（那里出现别的病名多为
    # 对标论文标题或正当亚组），否则会把合法引用误判成病种替换。
    rec = rec or {}
    _focus = []
    _pr = rec.get("picos_reframe")
    if isinstance(_pr, dict):
        for _k in ("P", "I", "C", "O", "S"):
            _v = _pr.get(_k)
            if isinstance(_v, dict):
                _focus.append(_v.get("to") or "")
            else:
                _focus.append(_v or "")
    # meta_type.why 也会引用对标研究的亚组（「其已完成的糖尿病分层」），同样
    # 不适合做实体判据；只以 PICO 重构后的定义为判据最稳。
    txt = " ".join(str(x) for x in _focus if x)
    suffix = ("病", "症", "炎", "癌", "瘤", "综合征", "障碍", "损伤")
    out = []
    for term in terms:
        if not isinstance(term, str) or len(term) < 3 or not term.endswith(suffix):
            continue
        # 「慢性肾病」vs 原题「慢性肾脏病」这类一字插入不应误报：按字符子序列
        # 判同题变体；「多囊肾病」的「多囊」不在原文 → 仍报警。
        def _subseq(needle, hay):
            it = iter(str(hay))
            return all(any(ch == c for ch in it) for c in needle)
        _same_topic_variant = _subseq(term, base)
        # 「排除常染色体显性多囊肾病」「非糖尿病性」是明确的排除/限定，
        # 不是把原题病种替换成别的病；这类上下文不报警。
        _neg = ("排除", "非", "不含", "除外", "不区分", "不论", "无论", "不管",
                "excluding", "without", "no ")
        _positions = [m.start() for m in re.finditer(re.escape(term), txt)]
        # 还包含 CKD 的病理亚型（「分层纳入…多囊肾病亚组」）属于合法细分，
        # 不是把 CKD 替换成别的病；前后窗口出现「亚组/分层/亚型」也不报警。
        _subgroup_markers = ("亚组", "分层", "亚型", "病理类型", "合并")
        _all_negated = bool(_positions) and all(
            any(n in txt[max(0, p - 12):p + len(term) + 8] for n in
                _neg + _subgroup_markers) for p in _positions)
        if (term in txt and term not in base and not _same_topic_variant
                and not _all_negated and term not in out):
            out.append(term)
        if len(out) >= 3:
            break
    return out


def _nma_grounding_warning(rec, d=None):
    """NMA 推荐依据必须用**重构后** I/C，不用原题 PICO（2026-11-20 实测纠错）。

    §7 的推荐基于重构后 PICOS；若仍拿原题的「ibuprofen vs placebo or other
    analgesics」判据，就会和 §7 推荐的 NMA 自相矛盾。重构后 C 已列出安慰剂、
    对乙酰氨基酚等具体对照时，≥3 臂成立，不应再提示。
    """
    d = d or {}
    mt = rec.get("meta_type") if isinstance(rec, dict) else None
    mt = mt if isinstance(mt, dict) else ({"recommended": mt} if isinstance(mt, str) else {})
    rec_type = str(mt.get("recommended") or "")
    if "NMA" not in rec_type and "网络" not in rec_type:
        return ""

    def _to(rec, key, fallback):
        _v = (rec.get("picos_reframe") or {}).get(key) if isinstance(rec, dict) else None
        if isinstance(_v, dict):
            _v = _v.get("to")
        return str(_v or fallback or "")

    pico = d.get("pico") or {}
    i = _to(rec, "I", pico.get("I"))
    c = _to(rec, "C", pico.get("C"))
    generic = re.compile(r"其他|其它|其他|other|常用|任意|unspecified|standard care|standard treatment",
                         re.I)

    def _arms(text):
        out = []
        for x in re.split(r"[,，、/]| or |等", text):
            x = x.strip(" （()）")
            if x and not generic.search(x):
                out.append(x)
        return out

    arms = []
    for x in _arms(i) + _arms(c):
        if x not in arms:
            arms.append(x)
    if len(arms) >= 3:
        return ""
    if "other" in c.lower() or "其他" in c or "或" in c:
        return ("NMA 推荐依据不足：重构后干预/对照只给出单一干预与泛化对照"
                "（如 other analgesics），可辨识的具体臂不足 3 个；"
                "须先明确具体对照药，否则退回 pairwise。")
    return ""


def _short_cloud(s, n=60):
    """云端结构化 score_impact.basis 的表格 cell 截断（保留语义、不造数字）。"""
    s = re.sub(r"\s+", " ", str(s or "")).strip(" ；;，,")
    return s[:n] + ("…" if len(s) > n else "")


def _score_impact_body(rec, d=None):
    """按当前评分卡 + §7 重构差异，给一条**可核对**的预期影响链（2026-11-20）。

    旧的 §9 直接渲染云端 `score_impact`，其中手写分数被 lint 剥离后只剩
    「分数与结论以评分卡为准，须重跑探针确认」这类套话，用户看不到任何判断。
    本函数不造新分数：用当前六维分 + 重构的扩/收窄信号推导变化方向与触发依据，
    并明确标注「须重跑 A1 才能成为实测分」。
    """
    d = d or {}
    rec = rec or {}
    scores = d.get("scores") or {}

    # 2026-11-20 上移 Coze：优先渲染云端 reconstruction 产出的**结构化** score_impact
    # （dimension/delta/basis 对象数组）——判断由云端 LLM 按 §7 真实改动语义给出，
    # 比本地关键词匹配准，且彻底消除 basis 串位/词表误判。旧的字符串数组（未部署新
    # prompt 时）继续走下方本地推导，保证兼容、不崩。
    _si = rec.get("score_impact")
    if isinstance(_si, list) and _si and isinstance(_si[0], dict) \
            and "dimension" in _si[0]:
        _dim_zh = {
            "data": "数据可得性", "novelty": "新颖性", "feasibility": "方法学可行性",
            "heterogeneity": "异质性可控性", "clinical": "临床价值",
            "reproducibility": "偏倚与可重复性", "all": "总体",
        }
        _rows = []
        for item in _si:
            if not isinstance(item, dict):
                continue
            _dim = str(item.get("dimension") or "")
            _cur = scores.get(_dim)
            _cur_s = "%s/5" % _cur if isinstance(_cur, int) else ("—" if _dim != "all" else "—")
            _rows.append("| %s | %s | %s | %s |" % (
                _dim_zh.get(_dim, _dim), _cur_s,
                str(item.get("delta") or "→"),
                _short_cloud(item.get("basis") or "")))
        _head = ("| 维度 Dimension | 当前分 Current | 预期方向 Expected | 触发依据（§7 重构） |\n"
                 "|---|---|---|---|\n")
        _tail = ("\n> 本表预期方向与依据由大模型按 §7 重构语义判断，当前分为评分卡实测值；"
                 "↑/↓ 是变化方向不是加分承诺。按新 PICOS 重跑 A1 探针后以实测分为准。")
        return _head + "\n".join(_rows) + _tail

    _dir = d.get("direction")
    if isinstance(_dir, dict):
        _dir = _dir.get("direction") or ""
    _dir = str(_dir or "").lower()
    pr = rec.get("picos_reframe") if isinstance(rec.get("picos_reframe"), dict) else {}

    def _r(k):
        v = pr.get(k)
        if isinstance(v, dict):
            return "%s；%s" % (v.get("to") or "", v.get("why") or "")
        return str(v or "")

    texts = {k: _r(k) for k in ("P", "I", "C", "O", "S")}
    all_text = " ".join(texts.values())
    sub = " ".join(str(x) for x in (rec.get("subgroups") or []))
    ana = " ".join(str(x) for x in (rec.get("analysis") or []))
    # 2026-11-20 修复词表误命中：「纳入」在「可纳入研究数量」里是描述词，不是扩展
    # 信号；且 narrow 优先——「不收窄人群」这类句子同时含「收窄」和「纳入」，
    # 旧版 expand 优先会误判。真正扩展由「放宽/扩大/扩展/补充/新增」表达。
    _expand_w = ("放宽", "扩大", "扩展", "新增", "补充", "不限制", "任意", "覆盖更多")
    _narrow_w = ("收窄", "限定", "排除", "聚焦", "仅", "标准剂量", "单列")

    def _sig(k):
        t = texts.get(k, "")
        # 否定式收窄（「暂不收窄」「避免收窄」）表达的是维持现状，不是收窄动作
        t = re.sub(r"(?:暂不|避免|无需|不必|不要)\s*(?:进一步\s*)?(?:收窄|限定|排除|聚焦)",
                   "", t)
        # 收窄是更强、更明确的意图信号，优先判定
        if any(w in t for w in _narrow_w):
            return "narrow"
        if any(w in t for w in _expand_w):
            return "expand"
        return ""

    def _short(s, n=52):
        s = re.sub(r"\s+", " ", str(s or "")).strip(" ；;，,")
        return s[:n] + ("…" if len(s) > n else "")

    rows = []

    def _row(dim, zh, delta, basis):
        cur = scores.get(dim)
        cur_s = "%s/5" % cur if isinstance(cur, int) else "—"
        if delta == "↑" and cur == 5:
            delta = "→（已封顶）"
        if delta == "↓" and isinstance(cur, int) and cur <= 2:
            delta = "↓（须重点复核）"
        rows.append("| %s | %s | %s | %s |" % (zh, cur_s, delta, _short(basis)))

    # 数据可得性：扩 I/C/S 或 add → 可纳入研究量上升；收窄 P/I → 下降
    # 2026-11-20 修复 basis 串位：旧版 `_dir=="add"` 就取 texts.C，而 C 的理由常是
    # 「不变，保持连续性」（无扩窄信号），导致 §9「数据可得性↑」的依据显示成对照维度
    # 的套话。现按**真正触发 delta 的信号**挑 basis，与判定条件一一对应。
    if _sig("S") == "expand":
        _basis = texts.get("S")
    elif _sig("I") == "expand" or texts.get("I", "").startswith("任意"):
        _basis = texts.get("I")
    elif _sig("C") == "expand":
        _basis = texts.get("C")
    elif _dir == "add":
        _basis = "缺口判定为「加」：须补充原始研究/扩展证据来源以抬高数据可得性"
    else:
        _basis = ""
    if _sig("S") == "expand" or _sig("I") == "expand" or _sig("C") == "expand" \
            or texts.get("I", "").startswith("任意") or _dir == "add":
        _row("data", "数据可得性", "↑", _basis or "重构放宽干预/设计/对照以扩大可纳入研究")
    elif _sig("P") == "narrow" or _sig("I") == "narrow":
        _row("data", "数据可得性", "↓", texts.get("P") or texts.get("I"))
    else:
        _row("data", "数据可得性", "→", "重构未改变纳入量口径")

    # 新颖性：收窄到未覆盖亚组/结局 → 上升；泛化扩展 → 下降
    if _sig("P") == "narrow" or _sig("O") == "narrow":
        _row("novelty", "新颖性", "↑", texts.get("P") or texts.get("O"))
    elif _dir == "add" or _sig("P") == "expand" or _sig("C") == "expand":
        _row("novelty", "新颖性", "↓", "扩展对照/人群须重新查重，近重复风险上升")
    else:
        _row("novelty", "新颖性", "→", "重构未改变差异化定位")

    # 方法学可行性：新增灰色文献/注册平台数据 → 上升；罕见亚组收窄 → 下降
    if "灰色" in all_text or "注册平台" in all_text or _sig("S") == "expand":
        _row("feasibility", "方法学可行性", "↑", texts.get("S") or "扩展数据来源")
    elif _sig("P") == "narrow":
        _row("feasibility", "方法学可行性", "↓", texts.get("P"))
    else:
        _row("feasibility", "方法学可行性", "→", "检索口径未实质变化")

    # 异质性：预设亚组≥2 → 可控性上升；放宽人群/干预/结局 → 下降
    # 2026-11-20 修复 basis 过宽：旧版 ↓ 分支把 all_text（P/I/C/O/S 全部理由）
    # 塞进「触发依据」，读者看到的是无关维度的套话。按真正触发的维度取。
    if len([x for x in (rec.get("subgroups") or []) if str(x).strip()]) >= 2:
        _row("heterogeneity", "异质性可控性", "↑", "预设亚组：" + sub)
    else:
        _h_basis = next((texts.get(k) for k in ("P", "I", "O")
                         if _sig(k) == "expand"), "")
        if _h_basis:
            _row("heterogeneity", "异质性可控性", "↓", _h_basis)
        else:
            _row("heterogeneity", "异质性可控性", "→", "异质性来源未新增")

    # 临床价值：聚焦具体临床亚组/结局 → 上升；仅扩量 → 持平
    if _sig("P") == "narrow" or _sig("O") == "narrow":
        _row("clinical", "临床价值", "↑", texts.get("P") or texts.get("O"))
    else:
        _row("clinical", "临床价值", "→", "临床问题未重锚定，仍沿用当前判断")

    # 偏倚与可重复性：方案预注册 / RoB 2 → 上升
    if "PROSPERO" in ana or "RoB 2" in ana or "偏倚风险" in ana:
        _row("reproducibility", "偏倚与可重复性", "↑", ana)
    else:
        _row("reproducibility", "偏倚与可重复性", "→", "预注册/RoB 安排未写入分析要点")

    head = ("| 维度 Dimension | 当前分 Current | 预期方向 Expected | 触发依据（§7 重构） |\n"
            "|---|---|---|---|\n")
    tail = ("\n> 本表按当前评分卡与 §7 重构差异**推导**，不是新的实测分：↑/↓ 是变化方向与触发条件，"
            "不是加分承诺。按新 PICOS 重跑 A1 探针（去重 + RCT 计数）后，以新的六维评分结果为准。")
    return head + "\n".join(rows) + tail


def _reconstruction_subsections(rec, d=None):
    """Render the Reconstruction Pathway as five numbered subsections (§6–§10).

    2026-11-19 用户反馈（「§6/§7 简单空泛」）后的增强：
      · §6 前置「证据底座」硬数据表（本地生成，不依赖模型），模型判断作为「动因」；
      · §7 增加「重构前后对照（PICOS）」表与「结局三段式」表（指标/时间点/效应量）；
      · 新增「与已有综述的差异定位」（differential_vs），要求点名对标的综述。
      全部新块均为「有则渲染、无则跳过」，兼容未更新的云端 prompt。

    Accepts a dict with keys: why, primary_outcome, secondary_outcome,
    subgroups, analysis, score_impact, caveats（+ 可选 picos_reframe /
    differential_vs）。All optional; only non-empty keys are rendered.
    """
    if not rec:
        return []
    # 数字/否定断言校订不只作用于 why：模型也可能在差异定位、风险里写
    # 「PROSPERO 未取到」。用副本，避免改动上游 assessment 对象。
    rec = dict(rec)
    for _k in ("why", "differential_vs", "caveats", "analysis"):
        if rec.get(_k):
            rec[_k] = _fix_negation_claims(rec[_k], d)
    out = []

    def _emit(num, title, val, note=None, prefix=""):
        if not val:
            return
        body = _fmt_bullets(val) if isinstance(val, list) else str(val)
        if prefix:
            body = prefix + "\n\n" + body
        if note:
            body += f"\n\n> {note}"
        out.append(_sub(num, title, body))

    _stale_note = ""
    if (d or {}).get("_recon_stale"):
        _stale_note = ("> ⚠️ **Part Two 非本轮产出**：云端未生成重构结果，本报告复用了上一版"
                       " reconstruction；其中的命中数/题录/评分判断均不代表本轮探针。"
                       "须重跑云端重构后再定稿。\n\n")
    _emit(6, "Why Reconstruct（重构动因）", _fix_negation_claims(rec.get("why"), d),
          prefix=_stale_note + _recon_evidence_block(d))
    # 守卫（2026-11-18）：§7 主要结局只认 rec.primary_outcome 一个字段，
    # 不得在 note 里塞具体效应量建议——曾硬编码「连续变量取代复合硬终点」，
    # 与正文按主题动态填的 ORR/二分类主要结局直接矛盾。故不传 note。
    # 2026-11-20：§12 承诺「主要结局须唯一」，但 rec.primary_outcome 可能多条。
    # 只把第一条当「主要结局」表，其余移入「候选（待确认唯一性）」小节，
    # 不再与唯一性承诺自相矛盾。
    _po_all = _drop_nochange_reason(rec.get("primary_outcome"))
    _so = _drop_nochange_reason(rec.get("secondary_outcome"))
    _multi_po = isinstance(_po_all, list) and len(_po_all) > 1
    _po_first = _po_all[:1] if _multi_po else _po_all
    _po_candidates = _po_all[1:] if _multi_po else []
    _po_tab, _so_tab = _outcome_table(_po_first), _outcome_table(_so)
    _po_cand_tab = _outcome_table(_po_candidates)
    _q7 = []
    _reframe = _picos_reframe_table(rec, d)
    if _reframe:
        _q7.append(_reframe)
    _mt_block = _recon_meta_type_block(rec)
    if _mt_block:
        _q7.append(_mt_block)
    if rec.get("differential_vs"):
        _q7.append("**与已有综述的差异定位（须逐篇核对）**\n\n"
                   + _fmt_bullets(rec.get("differential_vs")))
    if _po_tab:
        _q7.append("**主要结局 Primary outcomes**\n\n" + _po_tab)
    if _po_candidates:
        _q7.append("**主要结局候选（待确认唯一性）Primary outcome candidates**\n\n"
                   + (_po_cand_tab or _fmt_bullets(_po_candidates))
                   + "\n\n> 以上候选尚未确认唯一性：方案阶段须从中指定**唯一**主要结局，"
                     "其余降为次要结局（§12「主要结局须唯一」）。")
    _t2e_hint = _time_to_event_hint(rec, d)
    if _t2e_hint:
        _q7.append("> " + _t2e_hint)
    if _so_tab:
        _q7.append("**次要结局 Secondary outcomes**\n\n" + _so_tab)
    # 表格未覆盖的部分（或格式不符时的全部内容）仍以 bullet 呈现
    _rest = _labeled_groups([
        ("主要结局 Primary outcomes", None if _po_tab else _po_first),
        ("次要结局 Secondary outcomes", None if _so_tab else _so),
    ])
    if _rest:
        _q7.append(_rest)
    # 2026-11-20 云端实跑发现：重构文本可能引入原题没有的疾病/人群词。
    # 只提示、不改写，避免把幻觉当成既定事实静默交付。
    _entity_bad = _entity_consistency_warnings(rec, d)
    if _entity_bad:
        _q7.append("> ⚠️ 实体一致性提示：重构文本出现原题/PICOS 未给出的疾病实体「%s」；"
                   "须逐句核对并删除无依据的病种替换，不得据此定稿。" % "」「".join(_entity_bad))
    if _q7:
        out.append(_sub(7, "Reconstructed Question & Outcomes（重构后的研究问题与结局）",
                        "\n\n".join(_q7)))
    # NMA 守卫：推荐网络 Meta 却没写一致性检验/排序 → 显式补必备分析项，
    # 避免报告给出「做 NMA」但分析策略仍是 pairwise 的空心建议。
    _mt = rec.get("meta_type")
    _mt = _mt if isinstance(_mt, dict) else ({"recommended": _mt} if isinstance(_mt, str) else {})
    _rec_type = str(_mt.get("recommended") or "").lower()
    _an = " ".join(str(x) for x in (rec.get("analysis") or [])).lower()
    _notes = []
    if "nma" in _rec_type or "网络" in _rec_type:
        if not any(k in _an for k in ("node-split", "design-by-treatment", "sucra",
                                      "p-score", "一致性", "排序", "间接比较")):
            _notes.append("NMA 必备分析项：一致性检验（node-splitting / design-by-treatment "
                          "interaction）、排序（SUCRA / P-score）、多臂研究处理与传递性假设；"
                          "仅写 pairwise 的合并与亚组不足以支撑网络 Meta。")
    # 2026-11-20：非 NMA 特殊类型的最小守卫——推荐类型命中即补对应必备项，
    # 避免报告写「做 IPD/剂量/Umbrella…」却仍停留在 pairwise 的空心建议。
    _extra_guards = (
        (("ipd", "个体数据"), "IPD 必备项：个体数据可得性与两阶段分析（一阶段合并 / 两阶段模型）"),
        (("剂量", "dose"), "剂量反应必备项：剂量梯度分组与趋势检验，避免把剂量当二分类"),
        (("umbrella",), "Umbrella 必备项：只评价已有 SR、处理 SR 间重叠、用 AMSTAR-2 评估质量"),
        (("诊断", "diagnos"), "诊断准确性必备项：SROC/HSROC 曲线与 QUADAS-2 偏倚评估"),
        (("单臂", "single-arm"), "单臂必备项：绝对率合并（无对照不可套用 OR/RR）"),
        (("多结局", "multivariate", "multiple outcome"), "多结局必备项：联合建模或多重比较控制"),
        (("叙事", "narrative"), "叙事综合必备项：写明不能定量合并的理由"),
        (("living", "动态"), "Living review 必备项：更新触发条件与维持机制"),
    )
    for _keys, _hint in _extra_guards:
        if any(k in _rec_type for k in _keys):
            _notes.append(_hint)
    _nma_weak = _nma_grounding_warning(rec, d)
    if _nma_weak:
        _notes.append("⚠️ " + _nma_weak)
    _emit(8, "Differentiation Design & Analysis（差异化设计与分析策略）",
          _labeled_groups([
              ("预设亚组（增量核心）Pre-specified subgroups (core increment)", rec.get("subgroups")),
              ("分析要点 Analysis considerations", rec.get("analysis")),
          ]), note=" ".join(_notes) if _notes else None)
    _emit(9, "Expected Score Impact（预期评分影响）", _score_impact_body(rec, d))
    _emit(10, "Caveats & Risks（风险与注意事项）", rec.get("caveats"))
    return out


def _part(num, title):
    """Render a Part header (h2)."""
    return f"\n---\n\n## Part {num} · {title}"


def _sub(num, title, body):
    """Render a numbered subsection (h3)."""
    return f"\n\n### {num}. {title}\n\n{body}"


def _meta_type_body(d):
    """§3 分析类型与依据（含选型决策树）。"""
    _rec_mt = ((d.get("reconstruction") or {}).get("meta_type")
               if isinstance(d.get("reconstruction"), dict) else None)
    _rec_type = (_rec_mt.get("recommended") if isinstance(_rec_mt, dict)
                 else (_rec_mt if isinstance(_rec_mt, str) else ""))
    _diff_note = ""
    if str(_rec_type or "").strip() and str(_rec_type).split("（")[0].strip() not in str(d.get("meta_type") or ""):
        _diff_note = ("\n\n> §11 为**原题**按 PICOS 推得的类型；§7 的「Meta 类型判定」是"
                      "**重构后**建议类型。两者不同属预期结果，按 §7 的新 PICOS 重跑后再定稿。")
    return (f"**Type 类型**: {d.get('meta_type', '—')}\n\n"
            f"{d.get('meta_type_rationale', '')}"
            "\n\n**选型决策树 Decision tree**: pairwise（2 臂，OR/RR/MD）→ "
            "NMA（≥3 臂，排序与间接比较）→ IPD-MA（需个体数据，时间-to-事件分层）。"
            "R2 守卫：≥3 干预臂不得选 pairwise。" + _diff_note)


def _outcomes_body(d):
    """§12 主要结局与效应量（含 R5 映射守卫）。

    2026-11-19：assess() 不产出 outcomes 时按 PICOS 的 O 推「结局→数据类型→
    效应量」表（_derive_outcomes），并在表下注明来源；旧版此节只有一行「—」。
    """
    items = d.get("outcomes")
    if isinstance(items, list) and items and isinstance(items[0], dict):
        rows = [[str(x.get("name") or "—"), str(x.get("role") or "—"),
                 str(x.get("measure") or "—")] for x in items]
        body = _md_table(["结局 Outcome", "定位 Role", "效应量 Effect measure"], rows)
        if d.get("outcomes_derived"):
            body += ("\n\n> 上表由 PICOS 的 O 维度按数据类型推得（第一个结局作主要结局），"
                     "方案阶段须确认具体量表与时间点。")
    else:
        body = _fmt_bullets(items) if items else "未提供（PICOS 的 O 维度为空，无法给出结局）"
    return (body +
            "\n\n**结局 ↔ 效应量映射（R5 守卫）**: 二分类 → OR/RR；时间-to-事件 → HR；"
            "连续变量 → MD/SMD；缓解持续时间 → MD 或 HR。主要结局须唯一且预先指定，"
            "以 §7 所列为准；次要结局不得喧宾夺主。")


def _subgroups_body(d):
    """§12 预设亚组与敏感性（含异质性阈值预设）。"""
    body = (f"Subgroups 亚组: {_fmt_list(d.get('subgroups'))}\n\n"
            f"Sensitivity 敏感性分析: {_fmt_list(d.get('sensitivity'))}")
    if d.get("subgroups_derived") or d.get("sensitivity_derived"):
        body += ("\n\n> 上列亚组/敏感性分析为按 PICOS 与常规做法给出的预案，"
                 "方案阶段须按实际纳入研究裁剪并写明每个亚组的临床理由。")
    return (body +
            "\n\n**异质性阈值预设**: I²>50% 或 Cochran Q p<0.10 → 触发亚组分析/元回归；"
            "预设亚组 ≥3 个（trap #4），每个亚组须带临床理由。")


def _verdict_summary_body(d, verdict, total, total_max):
    """§1 结论摘要：一句话说清「能不能过」、为什么、以及出路。

    2026-11-02 结构再梳理：报告开头原先只有 header 里一行 verdict，读者要翻到
    §4 才知道为什么。现把「裁决 + 原因 + 缺口证据 + 出路」压成 4 行放在最前。
    """
    s = d.get("scores") or {}
    lines = [f"**裁决 Verdict**: **{verdict_label(verdict)}** — 总分 **{total}/{total_max}**"]
    note = d.get("verdict_note")
    if not note and isinstance(verdict, str) and verdict.startswith("veto:"):
        dim = verdict.split(":", 1)[1]
        note = (f"「{VETO_DIM_ZH.get(dim, dim)}」仅 {s.get(dim, '—')}/5，触发一票否决；"
                "指原题不能直接推进，非本方向不可做")
    elif not note and isinstance(verdict, str) and verdict.startswith("reconstruct:"):
        dim = verdict.split(":", 1)[1]
        note = (f"「{VETO_DIM_ZH.get(dim, dim)}」{s.get(dim, '—')}/5：同类 SR 已饱和，"
                "但原始研究充足；原题须按 §7/§8 收窄或换结局后重评，不表示本方向不能做")
    # A（语义澄清）：云端旧包仍可能给出 veto:novelty 且 note 写「一票否决」；
    # 本地渲染补一句，明确它指原题须重构，而非本方向不能做。C（条件降级）仍需云端 v15。
    _semantic_add = ""
    if (isinstance(verdict, str) and verdict.startswith("veto:novelty")
            and s.get("novelty") == 2):
        _semantic_add = "（指原题须按 §7/§8 收窄或换结局后重评，非本方向不能做）"
    if note:
        lines.append(f"**原因 Reason**: {note}{_semantic_add}")
    gap = d.get("gap") or {}
    # 2026-11-18：§4 已用「口径对照表」给出全部宽/窄口径计数与判定依据，
    # §1 只留一句结论，避免同一批数字在摘要与正文各写一遍（用户要求不重复）。
    if gap.get("label"):
        lines.append(f"**缺口证据 Gap evidence**: {gap['label']}（判定依据见 §4 口径对照表）")
    elif gap.get("summary"):
        lines.append(f"**缺口证据 Gap evidence**: {gap['summary']}")
    if d.get("reconstruction"):
        lines.append("**出路 Path forward**: 重构方向见 §7/§8；§5 仅列待核对的增量切口。")
    else:
        lines.append("**出路 Path forward**: 按 §14 建议后续步骤推进。")
    return "\n".join(lines)


def _dedup_cell(text, layer):
    """查重表单元格精简：只留计数与状态，不复述流程措辞（用户 2026-11-19）。

    上游给的是流程日志式长句（「已自动检索：命中 171 项已注册方案（云端判断）」、
    「7 篇 SR/MA（近 5 年）」），放进表格噪音大，且「云端判断」「近 5 年」在表头
    与正文已有交代。收敛成「N 单位」；取不到数时只留状态词。
    """
    t = str(text or "").strip()
    if not t:
        return "—"
    if layer == "prospero":
        if re.search(r"未取到|不可用|未探针|无英文检索式|N/A", t):
            return "未取到"
        m = re.search(r"(\d+)\s*项", t) or re.search(r"(\d+)", t)
        return ("%s 已注册方案" % m.group(1)) if m else t
    if layer == "pubmed":
        m = re.search(r"(\d+)\s*篇", t)
        return ("%s SR/MA" % m.group(1)) if m else t
    if layer == "non_english":
        return re.split(r"[（(]", t)[0].strip() or t
    return t


def _dedup_gap_body(dedup, gap):
    """§4 查重与真实缺口证据（dedup 表 + 缺口探针 + 增量声明）。

    2026-11-02 结构再梳理：原 §7 查重表与 §8 缺口证据是两节，内容相邻且互相引用
    （查重表说「已饱和信号」、缺口证据说「已饱和」），现合并为一节。
    """
    # gap 结构化字段缺失但 dedup 叙述已记录真实探针数时，避免「未提供」与
    # 上方 dedup 表的真实数字自相矛盾（v3 实测：表里有 3965/15/254，gap 段
    # 却写「未提供 — 将运行探针」）。改为显式提示补跑 judge_gap。
    _gap_txt = _gap_evidence_body(gap)
    if not gap and re.search(r"\d+\s*篇|\d+\s*项|真实检索|real hits", str(dedup)):
        _gap_txt = ("⚠️ 上方查重叙述已记录探针命中数，但缺少结构化 `gap` 判定"
                    "（须由 `topic_assess.judge_gap()` 产出 verdict / broad_n）。"
                    "本段不重复叙述里的数字，也不宣称探针缺失——请补跑 gap 判定。")
    lines = [
        _md_table(["Layer 层级", "Result 结果"], [
            ["PROSPERO", _dedup_cell(dedup.get("prospero", ""), "prospero")],
            ["Cochrane", dedup.get("cochrane", "")],
            ["PubMed (近5年)", _dedup_cell(dedup.get("pubmed", ""), "pubmed")],
            ["Non-English 非英文库", _dedup_cell(dedup.get("non_english", ""), "non_english")],
        ]),
        f"\n\nNear-duplicate 近重复: **{dedup.get('near_duplicate', '')}**",
        f"\n\n**Increment 增量**: {dedup.get('increment', '')}",
        "\n\n" + _gap_txt,
    ]
    return "".join(lines)


# ---------------------------------------------------------------------------
# 输入归一化（assess() 输出 → 报告 schema）
# ---------------------------------------------------------------------------
# 2026-11-19 用户实测：直接拿 topic_assess.assess() 的返回值喂渲染层时，报告
# 出现「# Untitled」「Slug: `` | Date:  | Path:」以及 §11 表格全空、§12 只有
# — 的骨架。根因是 assess 只产出评分侧字段（scores/gap/dedup），而 §11–§14
# 读的是**原选题侧**字段（pico / outcomes / subgroups / sensitivity / risks /
# next_actions），这些从来没人填。修法：渲染前统一归一化，能从 PICOS 与
# 探针结果确定性推出的就推出来（并注明来源），推不出的显式写「未提供」，
# 绝不吐空单元格。

_PICO_KEYS = ("P", "I", "C", "O", "S")


def _slugify_text(text, max_len=48):
    """ASCII slug；纯中文标题无法音译 → 用稳定短 id（topic-<8位hash>）。

    旧版保留了 `\\w`（含 CJK），于是抬头出现「Slug: `sglt2抑制剂对慢性肾脏病…`」。
    """
    import hashlib
    raw = str(text or "").strip()
    t = re.sub(r"[^\w\s-]", "", raw.lower(), flags=re.UNICODE)
    t = re.sub(r"[\s_-]+", "_", t).strip("_-")
    if re.search(r"[a-z0-9]", t):
        return t[:max_len].strip("_-") or "topic"
    return "topic-" + hashlib.md5(raw.encode("utf-8")).hexdigest()[:8]


def _split_terms(text):
    """把 PICOS 维度的枚举文本拆成条目（支持中英文逗号/分号/斜杠/顿号）。

    只做切分，不改写内容；长度 <2 的碎片（如 "vs"）丢弃。
    """
    parts = re.split(r"[;；,，/、]+", str(text or ""))
    # 只剥首尾空白与句读，不剥括号——否则 "pain intensity (VAS)" 会被截成
    # "pain intensity (VAS"，括弧失配（实测）。
    out = []
    for p in parts:
        p = p.strip().strip(" .。;；")
        if len(p) > 1:
            out.append(p)
    return out


def _measure_for(text):
    """结局 → 效应量（R5 守卫的确定性映射，按关键词判数据类型）。"""
    t = str(text or "").lower()
    if re.search(r"持续|duration", t):
        return "连续变量 → MD（若为至事件时间则 HR）"
    if re.search(r"复合终点|composite", t):
        return "复合终点 → 二分（RR/OR）；取首次事件时用 HR"
    if re.search(r"死亡|生存|至事件|mortality|survival|death|住院|hospitali", t):
        return "时间-事件 → HR"
    if re.search(r"率|比例|人数|缓解|应答|有效|发生|proportion|rate|response|incidence|remission", t):
        return "二分类 → RR 或 OR"
    if re.search(r"评分|量表|强度|均值|score|scale|intensity|vas|mean", t):
        return "连续变量 → MD 或 SMD"
    return "按数据类型定：二分类 RR/OR；连续 MD/SMD；至事件 HR"


def _derive_outcomes(pico):
    """从 PICOS 的 O 推「主要/次要结局 + 效应量」。

    只做两件事：① 第一个结局当主要结局（唯一），其余当次要；② 按数据类型
    给效应量。不改写结局名，不替用户挑结局。
    """
    o = str((pico or {}).get("O") or "").strip()
    if not o:
        return []
    items = _split_terms(o) or [o]
    out = []
    for i, name in enumerate(items):
        out.append({"name": name,
                    "role": "主要结局" if i == 0 else "次要结局",
                    "measure": _measure_for(name)})
    return out


def _derive_subgroups(pico):
    """从 PICOS 推 3 个预设亚组（各带临床理由），供方案阶段确认。"""
    p = str((pico or {}).get("P") or "").strip() or "目标人群"
    i = str((pico or {}).get("I") or "").strip() or "干预"
    c = str((pico or {}).get("C") or "").strip() or "对照"
    return [
        "剂量/给药方案（%s）—— 剂量-效应关系常非线性，合并前须检验剂量趋势" % i,
        "对照类型（%s）—— 安慰剂对照与活性对照的效应量不可直接合并，须分层" % c,
        "人群基线严重度（%s）—— 基线越重绝对效应越大，影响结论外推范围" % p,
    ]


def _derive_sensitivity():
    """常规敏感性分析预案（方案阶段按实际数据裁剪）。"""
    return [
        "留一法（leave-one-out）：逐一剔除单项研究，检验结论是否由单一研究主导",
        "固定效应 vs 随机效应模型互换：检验模型选择对合并效应量的影响",
        "剔除高偏倚风险研究（RoB 2 为 high）后重跑",
        "剔除样本量过小或单中心研究后重跑",
    ]


def _derive_risks(d):
    """按真实评分/探针结果给风险（只用已有数字，不编）。"""
    s = d.get("scores") or {}
    gap = d.get("gap") or {}
    out = []
    if isinstance(s.get("data"), int) and s["data"] <= 3:
        out.append("数据可得性 %s/5：可纳入原始研究偏少，合并效应量置信区间可能过宽，"
                   "结论稳健性须谨慎表述" % s["data"])
    if gap.get("verdict") in ("caution", "saturated"):
        out.append("已有 %s 篇同类 SR/MA：增量不清晰会被判近重复，须在人群/干预/结局层面"
                   "给出可核对的差异" % _dash(gap.get("broad_n")))
    if (d.get("evidence_tags") or {}).get("clinical") != "llm":
        out.append("临床价值为判断项（非大模型/人工确认），选题必要性须由临床方复核")
    if not out:
        out.append("暂无由评分/探针直接推出的风险；方案阶段须补做偏倚风险评估")
    return out


def _dedup_layer_nodes(d):
    """兼容 dedup_layers 的两种落盘结构，返回其中的层 dict 列表。

    ① `{layer_name: {query, works, ...}, ...}`（旧 assess 输出）
    ② `{"layers": [{name, query, works, ...}, ...]}`（2026-11-20 新结构，
       任务要求回显 `dedup_layers.layers[*].query`）。
    """
    layers = (d or {}).get("dedup_layers") or {}
    if not isinstance(layers, dict):
        return []
    nested = layers.get("layers")
    if isinstance(nested, list):
        return [x for x in nested if isinstance(x, dict)]
    return [x for x in layers.values() if isinstance(x, dict)]


def _real_queries(d):
    """回显本次评估真实用过的检索式（2026-11-20 审计）。

    来源：dedup_layers.layers[*].query / dedup_layers.<layer>.query、
    rct_probe.query、prospero.query_used。按来源标注、去重保序、不臆造；
    没有真实 query 时返回空列表，由调用方回退到 picos_en 兜底。
    """
    out = []
    for lyr in _dedup_layer_nodes(d or {}):
        q = str(lyr.get("query") or "").strip()
        if q:
            out.append(("查重", q))
    rct = (d or {}).get("rct_probe") or {}
    if isinstance(rct, dict) and str(rct.get("query") or "").strip():
        out.append(("RCT", str(rct["query"]).strip()))
    pros = (d or {}).get("prospero") or {}
    if isinstance(pros, dict) and str(pros.get("query_used") or "").strip():
        out.append(("PROSPERO", str(pros["query_used"]).strip()))
    seen, uniq = set(), []
    for src, q in out:
        if q not in seen:
            seen.add(q)
            uniq.append((src, q))
    return uniq


def _derive_next_actions(d):
    """按当前缺口与合规状态给后续动作（每条都可直接执行）。"""
    acts = []
    pros = d.get("prospero") or {}
    comp = d.get("compliance") or {}
    gap = d.get("gap") or {}
    if not pros.get("hit_count"):
        acts.append("在 PROSPERO 预注册本方案（须在数据提取前完成，AMSTAR-2 要求）")
    else:
        acts.append("核对 PROSPERO 已匹配的 %s 项注册方案，写明本题与它们的差异后再注册"
                    % pros.get("hit_count"))
    # 2026-11-20：与 §13 表格同源——补正后的 PRISMA #9/#11 必须同时进入
    # §14 待办，不能只在表里出现而下一步漏掉（实测两份报告都漏 #11）。
    pending = [p for p in _compliance_prisma_items(comp)
               if str(p.get("status") or "").lower() in ("gap", "pending", "plan")]
    pending += [a for a in (comp.get("amstar2") or [])
                if str(a.get("status") or "").lower() in ("gap", "pending", "plan")]
    if pending:
        acts.append("补齐合规预检待办项：%s" % "、".join(_compliance_item_label(p) for p in pending))
    # 2026-11-20：已有题录（d.existing_reviews 或 dedup_layers 的 works）即须逐篇核对，
    # 不再只在 gap=caution/saturated 时才写这条动作（布洛芬类 gap=real_gap 报告此前漏掉）。
    _has_reviews = bool(d.get("existing_reviews")) or any(
        lyr.get("works") for lyr in _dedup_layer_nodes(d))
    if gap.get("verdict") in ("caution", "saturated") or _has_reviews:
        acts.append("按 §5 列出的已有同类 SR/MA 逐篇核对，写明本题相对它们的增量")
    missing = d.get("missing_dimensions") or d.get("missing") or []
    if missing:
        acts.append("补齐 PICOS 缺失维度：%s" % "、".join(missing))
    # veto 时先说清「先补哪一维」，否则后续动作都无从推进
    verdict = str(d.get("verdict_raw") or d.get("verdict") or "")
    if verdict.startswith("reconstruct:"):
        # 2026-11-20 用户裁定 A+C：饱和但原始研究充足 → 不是「补强分数」，
        # 而是原题须收窄重构后重评；措辞不得让读者以为本方向不能做。
        acts.insert(0, "原题按 §7/§8 收窄人群或换结局后重评：新颖性 2 由同类 SR 饱和触发，"
                       "但原始研究充足、方法学成熟；不表示本方向不能做")
    elif verdict.startswith("veto:"):
        _dim = verdict.split(":", 1)[1]
        _dn = {"clinical": "临床价值", "feasibility": "方法学可行性",
               "data": "数据可得性", "novelty": "新颖性",
               "heterogeneity": "异质性可控性",
               "reproducibility": "偏倚与可重复性"}.get(_dim, _dim)
        acts.insert(0, "原题须先修正「%s」维度（%s）后再推进：一票否决指原题不能直接做，"
                       "非本方向不可做" % (_dn, (d.get("scores") or {}).get(_dim, "—")))
    # 2026-11-20：PRISMA 编号补正（#9=资料收集过程），并从实际待办派生文案，
    # 不再写死「#9 偏倚风险评估方法」这一错位名称。
    _recheck = [_compliance_item_label(p) for p in pending] or [
        "PRISMA #5 纳入排除标准定稿", "PRISMA #9 资料收集过程"]
    acts.append("方案阶段复检合规项：%s" % "、".join(_recheck))
    acts.append("增量确认后运行 A2 系统检索（PubMed / Europe PMC / Cochrane），导出题录供筛选")
    return acts


_PRISMA_ITEM_ZH = {
    "1": "标题（Title）",
    "2": "结构式摘要（Structured summary）",
    "3": "原理与理由（Rationale）",
    "4": "目的（Objectives）",
    "5": "纳入排除标准（Eligibility criteria）",
    "6": "信息来源（Information sources）",
    "7": "检索策略（Search strategy）",
    "8": "选择过程（Selection process）",
    "9": "资料收集过程（Data collection process）",
    "10": "数据条目（Data items）",
    "11": "研究偏倚风险评估（Study risk of bias assessment）",
    "12": "效应量指标（Effect measures）",
    "13": "合并方法（Synthesis methods）",
    "14": "研究选择结果（Study selection）",
    "15": "研究特征（Study characteristics）",
    "16": "偏倚风险结果（Risk of bias in studies）",
    "17": "单项研究结果（Results of individual studies）",
    "18": "合并结果（Results of syntheses）",
    "19": "合并偏倚结果（Reporting biases）",
    "20": "证据确定性（Certainty of evidence）",
    "21": "结果讨论（Discussion）",
    "22": "局限性（Limitations）",
}

_AMSTAR_DOMAIN_ZH = {
    "protocol": "方案预注册（Protocol registered in advance）",
    "search": "检索充分性（Adequate literature search）",
    "excluded_studies": "排除研究说明（Justification of excluded studies）",
    "risk_of_bias": "偏倚风险评估（Risk of bias assessment）",
    "meta_method": "合并方法恰当（Appropriate meta-analytical methods）",
    "publication_bias": "发表偏倚评估（Publication bias assessed）",
    "conflict": "利益冲突（Conflict of interest）",
}


def _compliance_item_label(item):
    """合规条目的人类可读名（PRISMA #9 输出「PRISMA #9 资料收集过程」）。"""
    if "item" in (item or {}):
        num = str(item.get("item") or "?")
        return "PRISMA #%s %s" % (num, _PRISMA_ITEM_ZH.get(num, ""))
    dom = str((item or {}).get("domain") or "?")
    return "AMSTAR-2 %s" % _AMSTAR_DOMAIN_ZH.get(dom, dom)


def _search_strategy_from_picos(pico, d=None):
    """如实描述**本次评估实际跑过的**检索口径（2026-11-20 审计重写）。

    旧版写成「(P) AND (I) AND (C)；PROSPERO 用 P AND I」，与探针实现不符：
      · dedup（同类 SR/MA）实际 = 主题字段限定 AND I AND C；
      · RCT 实际 = P 核心词 AND I 核心词（通用人群词剔除）；
      · PROSPERO 实际 = 主题 AND I AND C（全文 AND），不是 P AND I；
      · O 不参与检索（噪声大），S 由出版类型过滤覆盖，不直接进检索式。
    报告不得声称跑了没跑的限定，否则用户按报告复现会对不上命中数。

    2026-11-20：若本次探针落盘了真实 query（dedup_layers / rct_probe /
    prospero），优先逐条回显实际检索式，而不是只写文字概括。
    """
    real = _real_queries(d)
    if real:
        parts = ["实际检索式（本次探针回显）"]
        parts += ["%s：%s" % (src, _clip_text(q, 160)) for src, q in real]
        parts.append("结局 O 不进检索式（自由词噪声大）；研究设计 S 由出版类型过滤覆盖")
        return "；".join(parts) + "。"
    p = str((pico or {}).get("P") or "").strip()
    i = str((pico or {}).get("I") or "").strip()
    c = str((pico or {}).get("C") or "").strip()
    s = str((pico or {}).get("S") or "").strip()
    if not (p or i):
        return ""
    parts = ["查重（Europe PMC / PubMed / Cochrane，近 5 年 SR/MA）：主题字段限定"
             + (" AND (%s)" % i if i else "")
             + (" AND (%s)" % c if c else "")]
    parts.append("原始研究可得性（Europe PMC RCT）：(%s 的核心词) AND (%s 的核心词)"
                 % (p or "主题", i or "主题"))
    parts.append("PROSPERO 注册核查：主题" + (" AND (%s)" % i if i else "")
                 + (" AND (%s)" % c if c else "") + "（全文 AND）")
    parts.append("结局 O 不进检索式（自由词噪声大）；研究设计 S 由出版类型过滤覆盖"
                 + ("（原题：%s）" % s if s else ""))
    return "；".join(parts) + "。"


def _existing_reviews(d):
    """§5 已有同类 SR/MA 题录（探针 layers[*].works，按 P/I 关键词过滤）。

    2026-11-19：探针的宽口径检索式会把「儿童偏头痛 OTC」「ADHD 疼痛诊断」
    这类仅擦边命中的记录一起带回来，直接列表会让读者以为它们都是同类 SR。
    这里按 P/I 的关键 token 做一次轻量相关性过滤（命中任一 token 即保留），
    过滤后为空则退回原始列表（宁可全给，也不给空表）。
    """
    revs = d.get("existing_reviews")
    if not (isinstance(revs, list) and revs):
        layers = d.get("dedup_layers") or {}
        revs = []
        for layer in ("pubmed_meta", "pubmed", "cochrane"):
            for w in ((layers.get(layer) or {}).get("works") or []):
                if isinstance(w, dict) and w.get("title"):
                    revs.append(w)
    if not revs:
        return []
    pico = d.get("pico") or {}
    raw_terms = " ".join(str(pico.get(k) or "") for k in ("P", "I"))
    toks = [t.lower() for t in re.findall(r"[A-Za-z]{4,}", raw_terms)]
    # 去掉泛词，避免「adults」「placebo」之类把无关记录都放进来
    _stop = {"adults", "adult", "with", "placebo", "other", "patients", "randomized",
             "controlled", "trials", "trial", "chronic", "disease", "treatment", "therapy"}
    toks = [t for t in toks if t not in _stop]
    if not toks:
        return revs
    kept = [w for w in revs if any(t in str(w.get("title") or "").lower() for t in toks)]
    return kept or revs


def _normalize_report_input(d):
    """assess() 输出 → 报告 schema 的补齐（幂等；已有值一律不覆盖）。"""
    d = dict(d or {})

    # 2026-11-20 审计：云端偶发把 meta_type 输出成字符串/数组；渲染层按 dict 读会
    # 出现空表或 TypeError。统一归一为 {recommended, why, ruled_out}。
    rec0 = d.get("reconstruction")
    if isinstance(rec0, dict) and "meta_type" in rec0:
        _mt = rec0["meta_type"]
        if isinstance(_mt, str):
            rec0["meta_type"] = {"recommended": _mt.strip(), "why": "", "ruled_out": []}
        elif isinstance(_mt, (list, tuple)):
            _first = next((str(x).strip() for x in _mt if str(x).strip()), "")
            rec0["meta_type"] = {"recommended": _first,
                                 "why": "", "ruled_out": [str(x) for x in _mt[1:] if str(x).strip()]}

    # ---- 抬头：标题 / Slug / 日期 / 输出类型 ----
    topic = str(d.get("topic") or (d.get("meta") or {}).get("topic") or "").strip()
    if not str(d.get("title") or "").strip():
        d["title"] = topic or "选题评估报告"
    if not str(d.get("slug") or "").strip() or d.get("slug") == "``":
        d["slug"] = _slugify_text(d["title"])
    if not str(d.get("date") or "").strip():
        d["date"] = str(d.get("assessed_on") or date.today().isoformat())
    if not str(d.get("path") or "").strip():
        d["path"] = "full"

    # ---- §11 PICOS：assess 带 picos，报告 schema 要 pico ----
    picos = d.get("picos") or {}
    picos_en = d.get("picos_en") or {}
    pico = dict(d.get("pico") or {})
    for k in _PICO_KEYS:
        if not str(pico.get(k) or "").strip() and str(picos.get(k) or "").strip():
            pico[k] = picos[k]
    if not (pico.get("search_terms") or {}):
        st = {k: (picos_en.get(k) or "") for k in _PICO_KEYS if picos_en.get(k)}
        if st:
            pico["search_terms"] = st
    if pico:
        d["pico"] = pico
    if not str(d.get("missing_dimensions") or "").strip():
        miss = [k for k in ("P", "I", "C", "O") if not str(pico.get(k) or "").strip()]
        if miss:
            d["missing_dimensions"] = miss

    # ---- §11 分析类型 ----
    if not str(d.get("meta_type") or "").strip():
        c = str(pico.get("C") or "").strip()
        i = str(pico.get("I") or "").strip()
        if i and c:
            d["meta_type"] = "pairwise（%s vs %s）" % (i, c)
            d.setdefault("meta_type_rationale",
                         "由 PICOS 推出：单一干预对单一对照 → 两组直接比较（pairwise）；"
                         "若后续纳入 ≥3 个干预臂，须改用 NMA。")
        else:
            d["meta_type"] = "pairwise（默认；PICOS 未给出对照，无法判定臂数）"

    # ---- §11 检索策略 / 背景 ----
    if not str(d.get("search_strategy") or "").strip():
        d["search_strategy"] = _search_strategy_from_picos(pico, d) or "未提供（PICOS 缺 P/I，无法生成检索式）"
    if not str(d.get("background") or "").strip():
        d["background"] = ""

    # ---- §12 结局与效应量 / 亚组 / 敏感性 / 风险 ----
    if not d.get("outcomes"):
        derived = _derive_outcomes(pico)
        if derived:
            d["outcomes"] = derived
            d["outcomes_derived"] = True
    if not d.get("subgroups"):
        sg = _derive_subgroups(pico) if pico else []
        if sg:
            d["subgroups"] = sg
            d["subgroups_derived"] = True
    if not d.get("sensitivity"):
        d["sensitivity"] = _derive_sensitivity()
        d["sensitivity_derived"] = True
    if not d.get("risks"):
        d["risks"] = _derive_risks(d)

    # ---- §14 后续步骤 ----
    if not d.get("next_actions"):
        d["next_actions"] = _derive_next_actions(d)
    return d


def _gap_position_body(d, gap):
    """§5 缺口定位与已有覆盖。

    2026-11-19 用户实测：单题评估没有候选方向数据，旧版直接把 §5 整节跳过，
    编号从 §4 跳到 §6，读者以为「第五节丢了」；而 §4 末尾只剩一句
    「⚠️ 需谨慎（方向已有覆盖，须差异化）」，没有任何内容支撑。
    现改为恒定渲染：用探针真实数据说清「已有什么、为什么这么判、增量在哪」。
    """
    if not gap:
        return "未提供 — 缺口判定需先跑去重探针（Cochrane / PubMed / PROSPERO）。"

    verdict = gap.get("verdict", "")
    label = gap.get("label") or _gap_label(verdict)
    broad_n = gap.get("broad_n")
    precise_n = gap.get("precise_n")
    # 2026-11-19 F5：empty（同类综述少）不等于「原始研究不足」——两件事必须分开说。
    # 实测布洛芬：同类 SR/MA 2 篇（近空白），但已发表 RCT 15 篇（k 完全够）。
    # 旧文案一律写「须警惕 k<2」，会被读懂成「这题做不了」，与 §4 的 15 篇自相矛盾。
    _k = None
    try:
        _m = re.search(r"约\s*(\d+)\s*项", str(d.get("expected_studies") or ""))
        if _m:
            _k = int(_m.group(1))
    except Exception:  # noqa: BLE001
        _k = None
    if verdict == "empty" and (_k or 0) >= 5:
        _why_empty = ("同类 SR/MA 严格口径仅 %s 篇（<5 篇）—— 合并层面近空白、增量空间大；"
                      "已发表原始 RCT %d 篇，k 足够做 Meta，先核对合并口径（结局/时间点）"
                      "是否一致。" % (_dash(broad_n), _k))
    elif verdict == "empty" and (_k or 0) >= 2:
        _why_empty = ("同类 SR/MA 严格口径仅 %s 篇（<5 篇）—— 合并层面近空白；"
                      "已发表原始 RCT %d 篇，勉强够 k≥2，须先确认结局可合并。" % (_dash(broad_n), _k))
    else:
        _why_empty = ("同类 SR/MA 严格口径仅 %s 篇（<5 篇）—— 近空白，可做，但须先确认原始研究"
                      "足够（k≥2）且结局可合并。")
    _why = {
        "real_gap": "同类 SR/MA 严格口径仅 %s 篇 —— 该窄方向在大类中仍欠系统综合，增量空间明确。",
        "caution": "同类 SR/MA 严格口径已有 %s 篇 —— 该方向已被覆盖，合并本身不构成增量，"
                   "必须在人群/干预/结局层面给出可核对的差异。",
        "saturated": "同类 SR/MA 严格口径已达 %s 篇 —— 方向饱和，增量不显著会被判近重复。",
        "empty": _why_empty,
        "unverified": "探针不可用，缺口未验证 —— 不得据「0 命中」推断新颖。",
    }.get(verdict, "判定依据见 §4 口径对照表。")
    lines = ["**判定 Gap verdict**: %s %s" % (_gap_icon(verdict), label),
             "",
             "- " + (_why % _dash(broad_n) if "%s" in _why else _why),
             "- 精确下限（Cochrane + PROSPERO）%s 项（PROSPERO 已折算）；"
             "同类 SR/MA 严格口径 %s 篇"
             "（PubMed 与 Europe PMC 两库严格口径取较高值，再加 Cochrane；逐层明细见 §4）。"
             % (_dash(precise_n), _dash(broad_n))]

    revs = _existing_reviews(d)
    if revs:
        rows = []
        for w in revs[:8]:
            rows.append([_clip_text(w.get("title"), 110),
                         str(w.get("year") or "—"),
                         ("Cochrane" if w.get("is_cochrane") else (w.get("source") or "PubMed"))])
        lines += ["", "**已有同类 SR/MA 题录（探针返回，按 P/I 关键词筛过后取前 %d 条）**" % len(rows), "",
                  _md_table(["标题 Title", "年份", "来源 Source"], rows)]
    elif broad_n:
        lines += ["", "> 探针只回传命中数、未回传题录；请按下方增量方向在 Europe PMC 逐篇核对。"]

    # 2026-11-20 结构调整：原「可选增量切口」段已下移/合并进 Part 2 重构路径——
    # 切口（人群/结局/设计怎么改）属「怎么改」，与 §7/§8 的真实重构内容重复；且当
    # 输入缺 pico 时会渲染成「目标人群/结局/干预」空占位，质量低于 §7。§5 只保留
    # 「判定 + 证据 + 已有题录」作为 Part 1 裁决支撑，不再给改法建议。
    return "\n".join(lines)


def _question_body(d):
    """§12 研究问题与分析类型（背景 + PICO + 分析类型 + 检索策略）。

    2026-11-02 结构再梳理：原 §1 背景 / §2 PICO / §3 分析类型 / §9 检索策略
    分散在三个 Part，现合并为一节，作为「依据」支撑 Part 1 的裁决。
    """
    _bg = str(d.get("background") or "").strip()
    return ((f"{_bg}\n\n" if _bg else "") +
            f"{_pico_table(d.get('pico'), d)}\n\n"
            f"{_meta_type_body(d)}\n\n"
            f"**检索策略 Search strategy**: {d.get('search_strategy', '')}\n\n"
            f"**预期纳入研究 Expected studies**: {d.get('expected_studies', '')}")


def _methods_body(d):
    """§13 方法学预案（结局 + 亚组/敏感性 + 风险）。

    2026-11-02 结构再梳理：原 §10 结局 / §11 亚组 / §12 风险三节合并；其中
    结局与亚组在 Part 2 的重构路径里还会再出现一次（重构后的版本），此处只写原题。
    """
    return (f"**主要结局与效应量 Outcomes & effect measures**:\n\n{_outcomes_body(d)}\n\n"
            f"**预设亚组与敏感性 Subgroups & sensitivity**:\n\n{_subgroups_body(d)}\n\n"
            f"**潜在风险与对策 Risks & mitigations**:\n\n{_fmt_bullets(d.get('risks'))}")


def _compliance_body(d):
    """§13 PRISMA 2020 / AMSTAR-2 合规预检。"""
    comp = d.get("compliance") or {}
    prisma_rows, amstar_rows = _compliance_sections(comp)
    # 2026-11-20：「N 项待方案阶段完成」改为从实际 status=plan/gap 条目动态
    # 派生数量和名称（含 #5/#9/#11 与 AMSTAR protocol），不再写死 2。
    _pending = []
    for p in _compliance_prisma_items(comp):
        if str(p.get("status") or "").lower() in ("plan", "gap", "pending"):
            _pending.append(_compliance_item_label(p))
    for a in (comp.get("amstar2") or []):
        if str(a.get("status") or "").lower() in ("plan", "gap", "pending"):
            _pending.append(_compliance_item_label(a))
    _note = re.sub(r"\d+\s*项待方案阶段完成[^。；\n]*", "",
                   str(comp.get("note") or "")).strip(" ；;，,")
    _overall = f"\n**Overall compliance risk 总体合规风险**: {risk_label(comp)} — {_note}"
    if _pending:
        _overall += ("\n\n> 待方案阶段完成（%d 项）：%s。" %
                     (len(_pending), "、".join(_pending)))
    return ("**PRISMA 2020 key items 关键条目**:\n\n"
            "| Item 条目 | Status 状态 | Note 说明 |\n|---|---|---|\n" + prisma_rows +
            "\n**AMSTAR-2 critical domains 关键领域**:\n\n"
            "| Domain 领域 | Status 状态 | Note 说明 |\n|---|---|---|\n" + amstar_rows +
            _overall)


def _derive_verdict(scores, no_veto_dims=None):
    """核对裁决（2026-11-19 方案 B：规则上移云端，本地不保留阈值）。

    判定规则（veto 优先级 + 25/21/15 阈值）已随 scoring_engine.py 上移云端并
    被发布排除。本函数只做转发：
      - 本地开发通道（META_SCORING_LOCAL_DEV=1）：调云端引擎副本做核对；
      - 正式发布包：拿不到规则 → 返回 None（表示"无法本地核对"），
        调用方应信任 assessment 契约里的 verdict_raw，不再本地推导。

    no_veto_dims：不参与一票否决的维度。检索代理驱动的 clinical 低分**不应**
    否决选题（云端 assess 内部就是这么算的）；渲染层若不透传，会把
    「代理判断关注度低」的题重新判成 veto:clinical，与契约裁决冲突
    （2026-11-19 布洛芬实测：契约 recommend ≠ 渲染 veto:clinical）。
    """
    # 动态取当前 topic_assess 模块（可能被 reload），避免绑定过期引用
    try:
        ta = sys.modules.get("topic_assess") or _ta
        if ta is None or not hasattr(ta, "_verdict"):
            return None
        s = scores or {}
        key, _note = ta._verdict(s.get("total"), s, no_veto_dims=no_veto_dims)
        return key
    except Exception:  # noqa: BLE001 — fail-closed：发布包无规则，交给契约
        return None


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


def _reconcile_judgment(d):
    """渲染前归一化 novelty 分数 / 总分 / verdict，杜绝自相矛盾（2026-11-18）。

    背景：对话手填的输入常出现「gap=caution（严格口径 52 篇）但 novelty=2、
    verdict=暂缓、total=23」——三处对不上，且 novelty=2 按规则应一票否决，
    verdict 却写成 hold。本函数用唯一标准强制对齐：
      1. 若 gap 有有效判定（judge_gap 产出），novelty 分数 = 该判定对应分数
         （caution→3 / real_gap→4 / saturated→2 / oversaturated→1 / empty→5）；
      2. 总分 = 六维现值和；
      3. verdict = _derive_verdict(scores)（内部即 topic_assess._verdict 口径）。

    只在 gap 判定可反查到分数时覆盖 novelty（避免 unverified 时误伤），
    verdict 始终按 scores 重算以保证「任一维≤2 一票否决」与分数自洽。
    """
    d = _normalize_report_input(d)   # 抬头 / PICOS / 结局 / 亚组 / 敏感性 / 后续步骤补齐
    scores = dict(d.get("scores") or {})
    gap = d.get("gap") or {}
    changes = []

    def _show(v):
        """留痕文案：None/缺失统一写「缺失」，避免把字面 None 吐进用户可见报告。"""
        return "缺失" if v is None else str(v)

    # (1) novelty 分数 ← gap 判定（唯一标准 judge_gap 的 label）
    gv = gap.get("verdict")
    _sev = _sev_map()
    if gv in _sev:
        want = _sev[gv]
        if scores.get("novelty") != want:
            changes.append("novelty %s→%s" % (_show(scores.get("novelty")), want))
            scores["novelty"] = want

    # (2) 总分 ← 六维现值和（含被纠正的 novelty）
    dims = ("clinical", "feasibility", "data", "novelty",
            "heterogeneity", "reproducibility")
    present = [k for k in dims if isinstance(scores.get(k), int)]
    if present:
        recomputed = sum(scores[k] for k in present)
        if scores.get("total") != recomputed:
            changes.append("total %s→%s" % (_show(scores.get("total")), recomputed))
            scores["total"] = recomputed

    # (3) verdict —— 2026-11-19 P0 修复 A2：尊重来自 topic_assess.assess() 的权威裁决。
    #     assess() 已用 judge_gap + _verdict 产出 verdict_raw（含 veto:<dim>），工作台
    #     直接展示它。旧版在此无条件用 _derive_verdict 覆盖，导致与工作台口径分歧。
    #     现在：若输入带 verdict_raw（assess 路径）→ 保留，仅当它是 veto 但 scores
    #     已归一化后不再触发 veto 时才重算；若不带（手填路径）→ 按 scores 推导。
    raw = d.get("verdict_raw") or d.get("verdict")
    # 检索代理驱动的 clinical 低分不参与否决（与云端 assess 的 _no_veto 同源：
    # evidence_tags.clinical 不是 "llm" 即非人工/LLM 覆盖，属代理判断）。
    _ctag = (d.get("evidence_tags") or {}).get("clinical")
    _no_veto = ["clinical"] if _ctag not in (None, "llm") else []
    derived = _derive_verdict(scores, no_veto_dims=_no_veto)
    if raw:
        # 权威裁决优先（来自云端 scoring）；只有本地能核对且**明确冲突**时才重算。
        # 方案 B：发布包无规则 → derived=None → 一律信任契约裁决（不本地判）。
        if derived is None:
            final = raw
        else:
            # 2026-11-20：reconstruct:<dim> 是 veto:<dim> 的**条件性降级**
            # （同类 SR 饱和但原始研究充足），二者同维时必须保留契约裁决，
            # 否则本地推导会把「须重构」错误改回「一票否决」。
            def _blocking(x):
                return str(x).startswith(("veto", "reconstruct"))
            raw_block, derived_block = _blocking(raw), _blocking(derived)
            if raw_block and derived_block:
                final = raw
            elif raw_block != derived_block or (not raw_block and raw != derived):
                changes.append("verdict %s→%s（归一化后与权威裁决冲突）" % (_show(raw), derived))
                final = derived
            else:
                final = raw
    else:
        final = derived if derived is not None else "unverified"
    d["scores"] = scores
    d["verdict"] = ("veto" if str(final).startswith("veto")
                    else "reconstruct" if str(final).startswith("reconstruct:")
                    else final)
    d["verdict_raw"] = final
    d["_reconciled"] = changes
    return d


# ---------------------------------------------------------------------------
# 叙述层 lint：扫掉 LLM 自由文本里与确定性数据冲突的硬错误（2026-11-18）
# ---------------------------------------------------------------------------
# 分数陈述：中文「给 2 分 / 给 2 / 新颖性 2/5」、转换「2→4 / 23→25 / 升至 25」。
# 匹配整个分句（含前导的「新颖性/总分/由」等），整体换成定性表述，避免留半截。
_SCORE_SAY = re.compile(
    r"[^，。；、\n（）()]{0,12}?(?:给\s*\d+\s*分?|评分\s*(?:为|是)\s*\d+(?:\s*/\s*\d+)?|"
    r"\d+\s*/\s*\d+|\d+\s*→\s*\d+|"
    r"\d+\s*升(?:至|到)\s*\d+|总分\s*\d+(?:\s*/\s*\d+)?|"
    # 2026-11-20 审计：§9 的「从 2 分提升至 4 分」「预计 novelty 升至 4」
    # 旧式未覆盖，预期分（未经重跑）会混进正文。预期分一律不展示。
    r"\d+\s*分?\s*(?:提升|提高|升)(?:至|到)\s*\d+\s*分?|"
    r"预计[^，。；、\n]{0,8}\d+\s*分?|"
    r"(?:提升|提高|升)(?:至|到)\s*\d+\s*分)[^，。；、\n（）()]{0,6}"
)
_SCORE_REPLACE = "分数与结论以评分卡为准，须重跑探针确认"
# 2026-11-20 审计：§9 的「预期分」必须整段替换（先于按标点切分）。
# 旧流程先把文本按「，。；、」切碎，再逐句跑 _SCORE_SAY：
#   「预期novelty维度评分可从2分提升至4分，总评分可提升至27分」
#   被切成两句 → 第一句只吞掉「2分提升至4分」、留下「预期novelty维度评分可从」残片；
#   第二句「总评分可提升至27分」不带「预期」前缀，_SCORE_SAY 匹配不到 → 27 分残留。
# 预期分一律不经重跑，整段换成定性表述；本正则不跨句号/分号/换行，保留句界。
_EXPECTED_SCORE_SAY = re.compile(
    # 2026-11-20：不得吞掉括号里的定性说明（「（从高度饱和降为需谨慎）」），
    # 故在括号处停止；括号后的补充保留给正文。
    r"(?:预期|预计)[^。；\n（(]{0,30}?(?:评分|得分|总分|提升至|升至|提升|至|到)"
    r"[^。；\n（(]{0,60}\d+\s*分?"
)
# 复述原题终点的写法：把原 O 说成「提为主要/唯一主要终点」。
def _primary_endpoint_tokens(original_o):
    """从 pico.O 里取出**原题主要结局**的 token（用于判定「复述原题终点」）。

    2026-11-18 CTQA 修：旧实现把整句 pico.O 拆 token，于是「缓解持续时间（DoR）」
    这类原题**次要**结局也被当成原题终点——LLM 写「DoR 提为共主要结局」本是合理
    增量，却被整条替换成套话，直接造成 Part 2 实质内容丢失。现只取
    「主要结局：…；」段；无该标记时退化为整句（保持旧行为）。
    """
    s = str(original_o or "")
    m = re.search(r"主要结局\s*[:：]\s*([^；;]+)", s)
    seg = m.group(1) if m else s
    return re.findall(r"[A-Za-z]{2,}|[\u4e00-\u9fff]{2,}", seg)


def _restates_original_endpoint(text, original_o):
    if not original_o or not text:
        return False
    # 只对照原题**主要**结局：原题次要结局提为共主要属于允许的增量手段。
    core = _primary_endpoint_tokens(original_o)
    hit = any(t and len(t) >= 2 and t in str(text) for t in core)
    promote = re.search(r"提为.{0,6}(?:主要|唯一)|作为.{0,6}(?:唯一)?主要终点|"
                        r"设为.{0,4}主要终点|提为唯一", str(text))
    return bool(hit and promote)


def _lint_narratives(d):
    """渲染前清洗叙述字段的硬错误，保证与确定性数据一致（2026-11-18）。

    三类硬错误：
      1. 分数陈述 vs 归一化后的 scores —— 叙述写「给 2 分」但 novelty=3 等，
         剥离该数字短语（保留定性文字），避免与评分卡矛盾。
      2. 候选 disposition 复述 broad_n —— 表内已有 Broad N 列，叙述里的
         「严格口径 N 篇」若与本行 broad_n 不符，删掉该数字短语。
      3. 复述原题终点 —— 用 pico.O 做对照，reconstruction 里「把原终点提为
         主要/唯一主要终点」**只留痕告警、不改写正文**（2026-11-19 P0/D8）：
         旧版改写成「靠人群/亚组收窄实现差异化」是**减法话术**，data≤2（应做
         加法）的题被写反，正是「修改方向混乱」的直接来源。方向边界已上移
         云端 prompt（含「原题终点不得复述」约束），本地不注入任何带方向倾向
         的文字。

    只做「剥离冲突数字片段」，不改写正文定性内容；记录 warnings 供审计。
    """
    d = dict(d or {})
    warnings = []
    scores = d.get("scores") or {}

    def _strip_score_numbers(text):
        if not text:
            return text
        # 2026-11-20：先把「预期/预计…数字」整段替换成定性表述，
        # 再做原有的分句剥离。必须先做——否则按逗号切分后「总评分可提升至27分」
        # 这类承接句不带「预期」前缀，_SCORE_SAY 漏剥，27 分直接混进正文。
        source = _EXPECTED_SCORE_SAY.sub(_SCORE_REPLACE, str(text))

        def _fix_sentence(s):
            r"""剥掉本句的分数短语；若剥离造成括号失衡（句子被截断）则整句降级。

            2026-11-18 CTQA：旧实现只在整段上做一次 sub，遇到
            「预期新颖性：1 → 3–4（从高度饱和降为需谨慎 / 真实缺口），总分由 23/30…」
            会跨括号吃掉「（从高度饱和」，留下「…须重跑探针确认饱和降为…」这种
            残缺句；且 ``\d+/\d+`` 分母写死 5，``23/30`` 漏剥、与评分卡打架。
            现按句剥离 + 括号失衡兜底，保证句子完整。
            """
            c = _SCORE_SAY.sub(_SCORE_REPLACE, s)
            if c == s:
                return s
            if c.count("（") + c.count("(") != c.count("）") + c.count(")"):
                m = re.search(r"[，。；、]+$", s)
                return _SCORE_REPLACE + (m.group(0) if m else "")
            return c

        parts = re.split(r"(?<=[，。；、])", source)
        cleaned = "".join(_fix_sentence(p) for p in parts)
        # 相邻重复短语折叠（一句里有多处分数陈述时只留一处定性表述）。
        # 折叠单元允许带括号补充（如「…以评分卡为准（从高度饱和降为需谨慎）」），
        # 并保留首个单元的括号补充，避免「A（x），A（y）」里定性说明被吞。
        _unit = r"%s(?:[（(][^）)]{0,40}[）)])?" % re.escape(_SCORE_REPLACE)
        cleaned = re.sub(r"(%s)(?:[，,，]\s*%s)+" % (_unit, _unit), r"\1", cleaned)
        return cleaned

    # (0) cross_checks.note + caveats：复述的 ratio 数字 / DoR 效应量错配
    #     ratio 表格与条形图已有列，note 里手写数字易与表格对不上（v3 实测
    #     R7 note 写 0.117 但表里是 1/9）→ 改定性；DoR 是时间-事件，不是
    #     二分类，R5 note 写「DoR 二分类→RR」属错配 → 纠正为 HR。
    def _clean_note(text):
        """清洗 note 里复述 §5 表的 ratio 数字与 DoR 效应量错配。

        2026-11-18 CTQA 修：旧实现用 `\\d+\\s*%` 与裸 `1/\\d+` 全局替换，
        把「PD-L1 小于 1% 亚组」「ORR 8.3% vs 29.0%」这类**非 ratio** 的
        百分数也一并打掉，亚组名与效应量被破坏（实测踩坑）。现只在
        明确 ratio 语境（0.xxx 数字链 / ratio 后接分数）下剥离。
        """
        if not text:
            return text
        s = str(text)
        # ratio 复述：0.xxx 数字链（0.117 / 0.123 / 0.134）→ 定性
        s = re.sub(r"0\.\d{2,3}(?:\s*[→\-/、,，]\s*0\.\d{2,3})+",
                   "（数值详 §5 表）", s)
        # ratio/比值/比例 后接分数（1/10、2/3）→ 只替换该分数
        s = re.sub(r"((?:ratio|比值|比例)\s*(?:为|是|仍?为?|约)?\s*)\d+\s*/\s*\d+",
                   r"\g<1>（数值详 §5 表）", s)
        # ratio/比值/比例 后接 0.xxx
        s = re.sub(r"((?:ratio|比值|比例)\s*(?:为|是|仍?为?|约)?\s*)0\.\d{2,3}",
                   r"\g<1>（数值详 §5 表）", s)
        # 双重括号折叠
        s = s.replace("（（数值详 §5 表））", "（数值详 §5 表）")
        # DoR 效应量错配
        s = re.sub(r"DoR\s*二分类\s*[→至]\s*RR", "DoR 时间-事件→HR", s)
        return s

    ccs = d.get("cross_checks")
    if isinstance(ccs, list):
        new_ccs = []
        for cc in ccs:
            cc = dict(cc or {})
            if cc.get("note"):
                c = _clean_note(cc["note"])
                if c != cc["note"]:
                    warnings.append("cross_checks.%s note 手写数字/效应量已清洗" % cc.get("rule", "?"))
                    cc["note"] = c
            new_ccs.append(cc)
        d["cross_checks"] = new_ccs

    # (1) score_anchors + score_impact 的分数陈述剥离
    anchors = dict(d.get("score_anchors") or {})
    for k, v in list(anchors.items()):
        # 2026-11-19：clinical 锚点是判断项的解释性文字（含检索代理「1/8」「-1」等
        # 有效信号），分数剥离正则会把这些当「分数陈述」吞掉、留下残缺句
        # （实测「…须重跑探针确认，-1）」）。clinical 全程跳过分数剥离。
        # novelty 锚点也跳过分数剥离：其「折算」标注会被当分数陈述误删
        # feasibility 同属云端确定性锚点（含「同类 SR/MA N 篇」「窄/宽口径」等
        # 有效计数），剥离会把整句换成套话（2026-11-19 F2 实测）。
        if k in ("clinical", "feasibility"):
            continue
        # novelty 不整维跳过（会漏掉「给 2」这类与评分卡冲突的手填分数），
        # 只保护「折算 N」这类合法的确定性标注：先占位、剥离后还原。
        _src_v = v
        if k == "novelty" and isinstance(v, str):
            _keeps = []

            def _hold(m):
                _keeps.append(m.group(0))
                return "\x01KEEP%d\x01" % (len(_keeps) - 1)

            _src_v = re.sub(r"折算\s*\d+|折\s*\d+", _hold, v)
        cleaned = _strip_score_numbers(_src_v)
        if k == "novelty" and isinstance(v, str) and _src_v != v:
            for _i, _kv in enumerate(_keeps):
                cleaned = cleaned.replace("\x01KEEP%d\x01" % _i, _kv)
        if cleaned != v:
            warnings.append("score_anchors.%s 分数陈述已剥离" % k)
            anchors[k] = cleaned
    if anchors:
        # 2026-11-19：<数字（如「SR <5 篇」）在 md_to_html 时被当 HTML 标签吞掉，
        # 导致锚点句子从「<5」处截断（实测 clinical 锚点只剩「…须重跑探针确认，-1）」）。
        # 叙述性比较符统一转全角 ＜，不影响真正的 HTML 标签（标签以 <字母 开头）。
        for _k, _v in list(anchors.items()):
            if isinstance(_v, str):
                anchors[_k] = re.sub(r"<(?=\d)", "＜", _v)
        d["score_anchors"] = anchors

    rec = dict(d.get("reconstruction") or {})
    si = rec.get("score_impact")
    if si:
        if isinstance(si, list):
            cleaned_si = []
            for item in si:
                c = _strip_score_numbers(item)
                if c != item:
                    warnings.append("reconstruction.score_impact 分数陈述已剥离")
                cleaned_si.append(c)
            rec["score_impact"] = cleaned_si
        else:
            c = _strip_score_numbers(si)
            if c != si:
                warnings.append("reconstruction.score_impact 分数陈述已剥离")
            rec["score_impact"] = c

    # caveats 里的手写 ratio 数字（v3 实测「ratio 0.117/0.123/0.134」）
    cv = rec.get("caveats")
    if cv:
        if isinstance(cv, list):
            new_cv = []
            for item in cv:
                c = _clean_note(item)
                if c != item:
                    warnings.append("reconstruction.caveats ratio 数字已清洗")
                new_cv.append(c)
            rec["caveats"] = new_cv
        else:
            c = _clean_note(cv)
            if c != cv:
                warnings.append("reconstruction.caveats ratio 数字已清洗")
            rec["caveats"] = c

    # (2) 候选 disposition 复述 broad_n（数字与表内不符时剥离）
    cands = d.get("candidate_landscape")
    if isinstance(cands, list):
        new_cands = []
        for c in cands:
            c = dict(c or {})
            disp = c.get("disposition")
            bn = c.get("broad_n")
            if disp and bn is not None:
                # 找出叙述里的「N 篇」，凡不等于本行 broad_n 的判为复述错误
                def _fix(m):
                    n = int(m.group(1))
                    if n != bn:
                        warnings.append("候选「%s」disposition 数字 %d≠broad_n %s 已剥离"
                                        % (c.get("label", ""), n, bn))
                        return "【严格数见 Broad N 列】"
                    return m.group(0)
                c["disposition"] = re.sub(r"(\d+)\s*篇", _fix, str(disp))
            new_cands.append(c)
        d["candidate_landscape"] = new_cands

    # (3) 复述原题终点（pico.O 对照）—— 2026-11-19 P0 修复 D8：
    #     旧版在此无条件把命中的条目改写成「靠人群/亚组收窄」这类**减法**话术，
    #     不管 direction 是 add 还是 subtract。data≤2（应做加法）的题因此被写成
    #     收窄，方向直接写反——这是用户反馈「修改方向混乱」的直接来源。
    #     现改为**只留痕告警、不改写正文**：方向边界已上移云端 prompt（D11 同步补
    #     「原题终点不得复述」），本地不再注入任何带方向倾向的文字。
    pico = d.get("pico") or {}
    original_o = pico.get("O") if isinstance(pico, dict) else None
    if original_o:
        for key in ("why", "primary_outcome", "secondary_outcome"):
            v = rec.get(key)
            if not v:
                continue
            if isinstance(v, list):
                for item in v:
                    if _restates_original_endpoint(item, original_o):
                        warnings.append("reconstruction.%s 复述原题终点（云端 prompt 应避免出现，本地不改正文）" % key)
            elif _restates_original_endpoint(v, original_o):
                warnings.append("reconstruction.%s 复述原题终点（云端 prompt 应避免出现，本地不改正文）" % key)
    # (4) 方向与最弱维度一致性 —— 2026-11-18 用户裁定**全部上移云端**：
    #     Part Two 文字由云端大模型生成，方向校验在云端 prompt 的两步法 +
    #     `direction_check` 自查里完成；本地不再改写、不再前置方向声明块。
    #     本地保留此注释仅为标注边界，不含任何改写逻辑。
    if rec:
        d["reconstruction"] = rec

    # 保留先前调用已产生的留痕：build_html 会先清洗一次，再调用 build_markdown
    # （内部再清洗一次），若此处直接覆盖会把第一次的留痕清空（2026-11-18 修）。
    # 2026-11-19：重建文本里的「<数字」同样会被 md_to_html 当标签吞（如「SR <5 篇」）。
    # 叙述性比较符统一转全角 ＜，不影响真正 HTML 标签（标签以 <字母 开头）。
    if rec:
        for _k, _v in list(rec.items()):
            if isinstance(_v, str):
                rec[_k] = re.sub(r"<(?=\d)", "＜", _v)
            elif isinstance(_v, list):
                rec[_k] = [re.sub(r"<(?=\d)", "＜", str(x)) if isinstance(x, str) else x
                           for x in _v]
        d["reconstruction"] = rec

    _prev_warnings = list(d.get("_lint_warnings") or [])
    d["_lint_warnings"] = _prev_warnings + warnings
    return d


def build_markdown(d):
    """Build the full report: 3 parts / 15 sections (+ Appendix A).

    2026-11-02 结构再梳理：报告核心收敛为两点 ——
      ① 能不能过：裁决 + 六维评分 + 交叉检查 + 查重/缺口证据 + 候选方向
         （Part 1 §1–§5）
      ② 怎么改：重构路径（Part 2 §6–§10，无重构需求时仅渲染 §6 说明）
      ③ 依据与合规：原选题的研究问题 / 方法学 / 合规 + 行动 + 未覆盖项
         （Part 3 §11–§15）
    原 6 部分 / 22 节中重复的内容（结局、亚组、风险、合规在正文与治理块各写
    一遍）已合并；治理块只保留「未覆盖项」。
    """
    d = _reconcile_judgment(d)   # 唯一标准归一化：novelty/total/verdict 不手填
    d = _lint_narratives(d)      # 叙述层清洗：分数陈述/复述数字/复述原题终点
    scores = _score_table(d.get("scores"), d.get("score_anchors"))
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
    _verdict_note = (" — 由评分现场推导（输入未提供 verdict 字段）"
                     if _verdict_src == "derived" else "")

    parts = [
        f"# {d.get('title', 'Untitled')}\n\n"
        f"**Slug**: `{d.get('slug', '')}` | **Date**: {d.get('date', '')} | "
        f"**Path**: {d.get('path', '')}\n\n"
        f"**Verdict 结论**: **{verdict_label(_verdict)}** "
        f"(total 总分 {_total}/{_total_max}){_verdict_note}",
    ]

    # ---- Part 1 · 能不能过 ----
    parts.append(_part(1, "能不能过：裁决与评分（Verdict & Scores）"))
    parts.append(_sub(1, "结论摘要（Executive Summary）",
                      _verdict_summary_body(d, _verdict, _total, _total_max)))
    parts.append(_sub(2, "六维评分（Six-Dimension Scores）",
                      f"{scores}\n\nRADAR_CHART_PLACEHOLDER"))
    parts.append(_sub(3, "交叉检查（Cross-Check Rules R1–R7）",
                      _cross_checks_body(d.get("cross_checks"))))
    parts.append(_sub(4, "查重与真实缺口证据（Dedup & Real-Gap Evidence）",
                      _dedup_gap_body(dedup, d.get("gap"))))
    # 2026-11-20 结构调整：候选方向全景表（怎么改/选哪个方向）下移 Part 2；
    # §5 只保留「判定 + 证据 + 已有题录」作为 Part 1 裁决支撑，避免与 §7/§8 的
    # 重构内容重复、以及原题口径(7篇 caution)与候选口径(1841篇 oversaturated)混排。
    parts.append(_sub(5, "缺口定位与已有覆盖（Gap Positioning & Existing Coverage）",
                      _gap_position_body(d, d.get("gap"))))

    # ---- Part 2 · 怎么改 ----
    # 2026-11-18 用户裁定：Part Two 全部文字判断内容由云端大模型生成（方向校验也在云端）。
    # 云端不可用 → reconstruction 为空 → **整块不渲染 Part Two**（不降级本地模板、
    # 不输出「无需重构」占位）。本地不做方向声明、不做改写。
    rec_subs = _reconstruction_subsections(d.get("reconstruction"), d)
    if rec_subs:
        parts.append(_part(2, "怎么改：重构路径（Reconstruction Pathway）"))
        # 2026-11-20 用户裁定：候选方向全景表 + 对比图作为 **Part 2 第一部分** 输出，
        # 置于 §6 重构动因之前——先看「有哪些候选方向、各自多拥挤」，再读重构论证。
        # 仅在有 reconstruction（即 Part 2 存在）时渲染，无候选数据则完全不出现。
        _cand_table = _candidate_landscape_table(d.get("candidate_landscape"), d.get("gap"))
        if _cand_table:
            parts.append("\n\n**候选方向缺口全景（Candidate Landscape）**\n\n"
                         + _cand_table + "\n\nGAPBAR_CHART_PLACEHOLDER")
        parts.extend(rec_subs)

    # ---- Part 3 · 依据与合规（§11–§13 均针对「原选题」，即优化前的状态）----
    parts.append(_part(3, "依据与合规（Evidence & Compliance）"))
    parts.append(_sub(11, "原选题：研究问题与分析类型（Research Question & Meta Type）",
                      _question_body(d)))
    parts.append(_sub(12, "原选题：方法学预案（Methodological Plan）",
                      _methods_body(d)))
    parts.append(_sub(13, "原选题：合规预检（PRISMA 2020 / AMSTAR-2 Pre-check）",
                      _compliance_body(d)))
    parts.append(_sub(14, "建议后续步骤（Recommended Next Actions）",
                      _fmt_bullets(d.get("next_actions"))))

    # §15 governance (explicit uncovered items)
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
        parts.append(gov_md)

    # Appendix A: PROSPERO mapping (conditional)
    if pros.get("ready") or pros.get("mapping_note"):
        missing = _fmt_list(pros.get("missing")) or "none"
        parts.append(_sub("A", "PROSPERO Registration Mapping（PROSPERO 注册对照）",
                          f"Ready 就绪: {pros.get('ready', '—')} | Missing 缺失: {missing}\n\n"
                          f"{pros.get('mapping_note', '')}"))

    # 2026-11-19：一致性校正留痕属代码内部审计，不在面向用户的报告展示
    # （用户实测反馈：越看越糊涂）。数据仍在 d["_lint_warnings"] 里可供调试。

    body = "\n".join(parts)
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


def _dash(v):
    """空值统一「—」：None / 空串显示占位，避免空单元格让读者误判是「未探针」还是「漏填」。"""
    return v if v not in (None, "") else "—"


def _gap_icon(verdict):
    return ("✅" if verdict in ("real_gap", "empty")
            else ("🔴" if verdict in ("saturated", "oversaturated") else "⚠️"))


def _gap_caliber_table(gap):
    """§4 缺口判定口径对照表（2026-11-18 用户要求：宽/窄口径全部给出，与工作台对齐）。

    工作台 meter 把「下限 = Cochrane + PROSPERO」与「同类 SR/MA（严格口径）」并列，
    旧报告只有 3–4 个零散行、且 PROSPERO 命中数 / 精确下限小计 / 宽方向常缺。
    本表把判定涉及的计数整合到一处，并在「角色」列标明判定依据 vs 参考，
    与 §5 候选表（多方向对比）不重复。

    2026-11-18 用户裁定：**未跑父方向探针不得显示「—」占位**——要么真跑
    （`build_gap_probe.py --broad` / `assess(broad_topic=...)`），要么整行不渲染。
    故窄/宽方向行与窄/宽比行都按「有真实值才出现」处理；判定相关的四行
    （Cochrane / PROSPERO / 精确下限小计 / 同类 SR/MA）仍保留，缺失时显示「—」
    并注明「非 0 命中」，因为它们承载判定依据，缺失必须可见。
    """
    narrow = gap.get("narrow") or {}
    broad = gap.get("broad") or {}
    _n_pm = narrow.get("pubmed")
    _b_pm = broad.get("pubmed")
    _ratio = gap.get("ratio_narrow_over_broad")
    # 2026-11-20：判定依据行标签统一（不随 broad_source 漂移），与「参考」行区分开
    _sr_label = "同类 SR/MA 严格口径（判定依据）"
    rows = [
        ["Cochrane CDSR（期刊过滤）", _dash(gap.get("cochrane_hits")), "精确下限组成"],
        ["PROSPERO 已注册方案", _dash(gap.get("pros_pero_hits")), "精确下限组成"],
        ["精确下限小计（PROSPERO 已折算）", _dash(gap.get("precise_n")),
         "权威下限（只上调，不独立判缺口）"],
        [_sr_label, _dash(gap.get("broad_n")), "**判定依据**"],
    ]
    # 方向行：有真实探针值才渲染（无值 → 整行不出现，不留「—」）
    if _n_pm is not None:
        rows.append(["窄方向检索式 · PubMed SR/MA（近 5 年）（宽松全文口径，仅参考）",
                     _n_pm, "参考"])
    if _b_pm is not None:
        rows.append(["宽方向检索式 · PubMed SR/MA（近 5 年）",
                     _b_pm, "参考"])
    if _ratio is not None:
        rows.append(["窄/宽比 Ratio", _ratio_str(_ratio), "仅展示，不参与判定"])
    table = _md_table(["口径 Caliber", "命中数 Hits", "在判定中的角色 Role"], rows)
    # 2026-11-19：删掉阈值档位/口径定义长解释——用户实测「越解释越乱」。
    # 判定结果与真实命中数已在表格里，阈值属内部规则（且已上移云端 IP 保护）。
    notes = []
    # 2026-11-20 审计 P2：判定依据行（如 122）与 PubMed 单库 strict（如 120）
    # 不同源，读者容易误读为矛盾。补一句显式口径说明，不重复阈值解释。
    _cn = gap.get("cochrane_hits")
    if isinstance(_cn, int) and isinstance(gap.get("broad_n"), int):
        notes.append("判定依据 %d = Cochrane %d + PubMed strict（两路 strict 取较大者）；"
                     "表中 PubMed 命中为单库口径，不与判定依据直接比较。"
                     % (gap["broad_n"], _cn))
    # 2026-11-19：其余口径解释（宽/窄定义、精确下限、判定以何行为准）全部删除——
    # 表格的「角色 Role」列已标明每行用途，不再重复解释。
    return table + ("\n\n> " + " ".join(notes) if notes else "")


def _gap_evidence_body(gap, with_summary=False):
    """真实缺口证据（实时探针）正文，供 Full 报告 §4 与 Quick 卡复用。

    Grounded in `literature_probe.py` output (Cochrane hit_count / PubMed
    hit_count). 2026-11-18 用户要求：宽/窄口径全部给出、与工作台对齐、且不与
    §1 摘要重复 —— 故正文只渲染「口径对照表 + 判定结论」；`with_summary=True`
    （Quick 卡专用，因其无 §1）才附判定理由。
    """
    if not gap:
        return ("未提供 — Full 评估将运行实时去重探针 (Cochrane / PubMed) 补充。")
    if gap.get("verdict") == "unverified" or gap.get("probe_used") is False:
        return ("⚠️ 探针不可用（网络受限），缺口未验证；Full 评估将重跑去重检索。")
    label = gap.get("label") or _gap_label(gap.get("verdict"))
    lines = [_gap_caliber_table(gap),
             "**缺口判定 Gap verdict**: %s %s" % (_gap_icon(gap.get("verdict", "")), label)]
    if with_summary and gap.get("summary"):
        lines.append("- %s" % gap["summary"])
    return "\n\n".join(lines)


def _gap_section(gap):
    """Render the live real-gap evidence block for the Quick card.

    Quick 卡没有 §1 结论摘要，故保留 summary 判定理由（Full 报告 §4 不再重复）。
    """
    return ("\n## 真实缺口证据（实时探针） / Real-Gap Evidence (Live Probe)\n"
            + _gap_evidence_body(gap, with_summary=True))


def build_quick_card(d):
    """Quick assessment: 1-page decision card (not a full report).

    Fuses the 6-dimension score card with live real-gap evidence so the card
    carries BOTH the score verdict AND the dedup-probe gap signal (R7 grounding).
    """
    d = _reconcile_judgment(d)   # 唯一标准归一化：novelty/total/verdict 不手填
    d = _lint_narratives(d)      # 叙述层清洗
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
    2026-11-02 结构梳理：新增 h4 支持（#### → <h4>），供可选的子块标题使用；
    须先于 h3/h2/h1 判定，避免前缀误配。
    2026-11-02 修 blockquote 永不可达缺陷：结构标记须用未转义的 raw 行判断
    （`>` 经 html.escape 变成 `&gt;`，原实现先转义再判 `> `，引用块全部退化为
    `<p>&gt; …</p>`）；§7/§10 的重构提示依赖此修复。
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
        # 未转行的原始行，用于 `>` 这类会被 html.escape 改写的结构标记
        # （`>` → `&gt;`，若只看转义后的 line 会永远匹配不到引用块）。
        raw_line = raw.strip()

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
        if line.startswith("#### "):
            _close_list()
            out.append(f"<h4>{_inline_md(line[5:])}</h4>")
        elif line.startswith("### "):
            _close_list()
            out.append(f"<h3>{_inline_md(line[4:])}</h3>")
        elif line.startswith("## "):
            _close_list()
            out.append(f"<h2>{_inline_md(line[3:])}</h2>")
        elif line.startswith("# "):
            _close_list()
            out.append(f"<h1>{_inline_md(line[2:])}</h1>")
        elif raw_line.startswith("> "):
            _close_list()
            out.append(f"<blockquote>{_inline_md(_html_escape(raw_line[2:]).strip())}</blockquote>")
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
    # 2026-11-18 CTQA 修：图表与正文必须共用**同一份归一化数据**。
    # 原实现只在 build_markdown/build_quick_card 内部 reconcile，而这里给
    # 雷达图/条形图传的是原始 d —— 手填 novelty=5、gap 判定却是 oversaturated(1)
    # 时，评分表显示 1、雷达图仍画 5，自相矛盾（用户实测 sglt2_ckd.html）。
    d = _reconcile_judgment(d)
    d = _lint_narratives(d)
    md = build_markdown(d) if d.get("path") != "quick" else build_quick_card(d)
    radar = _radar_svg(d.get("scores"))
    gapbar = _gap_bar_svg(d.get("candidate_landscape"), d.get("gap"))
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
h4 {{ font-size: .98rem; margin-top: 1.1rem; color: #456; }}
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
    ap = argparse.ArgumentParser(
        description="Topic-selection report generator (3 parts / 15 sections + Appendix A).")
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
