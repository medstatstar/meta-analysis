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
import threading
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

# 2026-12-13 集中式报告语言归一：把采集时固化的中文叙述字段在渲染前统一英文化
# （词表 + LLM 兜底），根治英文报告残留中文。fail-soft：模块缺失不影响原报告生成。
try:
    from report_i18n import localize_report_data as _localize_report_data
    from report_i18n import localize_rendered_text as _localize_rendered_text
except ImportError:
    _localize_report_data = None
    _localize_rendered_text = None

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

VERDICT_EN = {
    "strongly_recommend": "Strongly recommend",
    "recommend": "Recommend",
    "hold": "Hold",
    "not_recommended": "Not recommended",
    "veto": "Veto",
    "unverified": "Unverified (probe unavailable; do not extrapolate)",
}

RISK_ZH = {"green": "🟢 低", "yellow": "🟡 中", "red": "🔴 高"}
RISK_EN = {"green": "🟢 Low", "yellow": "🟡 Medium", "red": "🔴 High"}

VETO_DIM_EN = {
    "novelty": "Novelty",
    "clinical": "Clinical value",
    "feasibility": "Methodological feasibility",
    "data": "Data availability",
    "heterogeneity": "Heterogeneity controllability",
    "reproducibility": "Bias & reproducibility",
}


VETO_DIM_ZH = {
    "novelty": "新颖性",
    "clinical": "临床价值",
    "feasibility": "方法学可行性",
    "data": "数据可得性",
    "heterogeneity": "异质性可控性",
    "reproducibility": "偏倚与可重复性",
}


def verdict_label(v, lang=None):
    lang = lang or _cur_lang()
    _zh = (lang == "zh")
    if not v:
        return "—"
    if isinstance(v, str) and v.startswith("veto:"):
        dim = v.split(":", 1)[1]
        dim_name = (VETO_DIM_ZH.get(dim, dim) if _zh else VETO_DIM_EN.get(dim, dim))
        return (f"一票否决 (veto:{dim} · {dim_name}维度触发)" if _zh
                else f"Veto (veto:{dim} · {dim_name} triggered)")
    if isinstance(v, str) and v.startswith("reconstruct:"):
        dim = v.split(":", 1)[1]
        dim_name = (VETO_DIM_ZH.get(dim, dim) if _zh else VETO_DIM_EN.get(dim, dim))
        return (f"须重构 (reconstruct:{dim} · {dim_name}饱和)" if _zh
                else f"Reconstruction required (reconstruct:{dim} · {dim_name} saturated)")
    return (VERDICT_ZH if _zh else VERDICT_EN).get(v, v)


def risk_label(r, lang=None):
    lang = lang or _cur_lang()
    if isinstance(r, dict):
        r = r.get("overall_risk", r.get("risk", "yellow"))
    return (RISK_ZH if lang == "zh" else RISK_EN).get(r, r or "—")


def _chart_placeholder(kind):
    """md 交付物里的图表说明；HTML 版会把同一段说明替换成实际 SVG。

    2026-12-12：不再把内部 token（RADAR_CHART_PLACEHOLDER 等）暴露给 md 读者。
    """
    if kind == "radar":
        return _L("（六维评分雷达图在 HTML 版中显示）",
                  "(Six-dimension radar chart is shown in the HTML version)")
    return _L("（候选方向条形图在 HTML 版中显示）",
              "(Candidate-direction bar chart is shown in the HTML version)")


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
    _zh = (_cur_lang() == "zh")
    _rows = ([("P 人群", "P"), ("I/E 干预/暴露", "I"), ("C 对照", "C"),
              ("O 结局", "O"), ("S 研究设计", "S")] if _zh else
             [("P Population", "P"), ("I/E Intervention", "I"), ("C Comparator", "C"),
              ("O Outcome", "O"), ("S Study design", "S")])
    rows, borrowed, filled = [], [], 0
    # 2026-12-10 精简：真实检索式是整体式（P/I/C 共用同一串），原实现把它在
    # P/I/C 三行逐字重复 3 次。改为只在 P 行显示完整检索式，I/C 行标注「同 P 行」。
    _real_shown = False
    for label, key in _rows:
        val = p.get(key, "") or "—"
        if val != "—":
            filled += 1
        if key in ("O", "S"):
            term = _L("不参与检索（O 噪声大 / S 由出版类型覆盖）",
                      "Not used in search (O too noisy / S covered by publication type)")
        elif real:
            if not _real_shown:
                term = real_text
                _real_shown = True
            else:
                term = _L("同 P 行（整体检索式，不按维度拆分）",
                          "Same as the P row (one overall query, not split by element)")
        else:
            term = st.get(key, "")
            if not term:
                term = val
                if term != "—":
                    borrowed.append(key)
        rows.append([label, val, term])
    table = _md_table([_L("要素", "Element"), _L("定义", "Definition"),
                       _L("检索词", "Search terms")], rows)
    if filled == 0:
        # 2026-11-19 用户实测：PICOS 明明在 §2/§4 被当作「齐备」用于评分，
        # §11 表格却四个格子全空，读者无从判断是漏填还是没给。
        table += ("\n\n> ⚠️ " + _L(
            "本报告未收到 PICOS 定义（评分所用的 PICOS 来自输入侧）。上表按「未提供」显示，不代表该维度为空。",
            "No PICOS definition was received for this report (the PICOS used for scoring came "
            "from the input side). The table shows \"not provided\"; this does not mean the "
            "dimension is empty."))
    if borrowed:
        table += ("\n\n> " + _L("注：%s 未单列检索词，暂以该维定义代替；完整检索式见下方检索策略。",
                               "Note: %s has no separate search terms; the dimension definition is "
                               "used instead. See the search strategy below for the full query.")
                  % "、".join(borrowed))
    if st.get("filters"):
        table += "\n\n%s: " % _L("过滤", "Filters") + str(st["filters"])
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
    return _L("未验证", "Unverified") if v is None else v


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
            first = _L("临床价值属判断项，检索代理（RCT 样本统计）判断关注度%s",
                      "Clinical value is a judgement item; the retrieval proxy (RCT sample "
                      "statistics) rates attention as %s") % m.group(1)
        else:
            first = _L("临床价值属判断项，检索代理无足够信号",
                      "Clinical value is a judgement item; the retrieval proxy has "
                      "insufficient signal")
    # novelty：PROSPERO 按权重折算（2026-11-20 起 sqrt，上限 25）并入精确下限，
    # 原文「PROSPERO 171 = 13」
    # 会让读者对不上账。标注只说「加权综合」，不暴露内部折算公式与折算值
    # （用户 2026-11-19 反馈：「折11」属内部算法细节，报告不该出现）。
    if dim == "novelty" and "PROSPERO" in first and "加权综合" not in first and "折" not in first:
        m = re.search(r"PROSPERO\s*(\d+)", first)
        if m and int(m.group(1)) > 0:
            first = first.replace(m.group(0),
                                  _L("PROSPERO %s 加权综合",
                                     "PROSPERO %s (weighted composite)") % m.group(1))
    return first or t.strip()


def _score_table(scores, anchors):
    """Render the six-dimension score table (0–5 per dim, total 0–30)."""
    s = scores or {}
    a = anchors or {}
    rows = [
        [_L("临床价值", "Clinical value"), _dim_cell(s, "clinical"), _concise_anchor(a.get("clinical"), "clinical")],
        [_L("方法学可行性", "Methodological feasibility"), _dim_cell(s, "feasibility"), _concise_anchor(a.get("feasibility"))],
        [_L("数据可得性", "Data availability"), _dim_cell(s, "data"), _concise_anchor(a.get("data"))],
        [_L("新颖性", "Novelty"), _dim_cell(s, "novelty"), _concise_anchor(a.get("novelty"), "novelty")],
        [_L("异质性可控性", "Heterogeneity controllability"), _dim_cell(s, "heterogeneity"), _concise_anchor(a.get("heterogeneity"))],
        [_L("偏倚与可重复性", "Bias & reproducibility"), _dim_cell(s, "reproducibility"), _concise_anchor(a.get("reproducibility"))],
    ]
    total = s.get("total", "—")
    total_max = s.get("total_max")
    if not isinstance(total_max, int):
        _n = len([k for k in ("clinical", "feasibility", "data", "novelty",
                              "heterogeneity", "reproducibility")
                  if isinstance(s.get(k), int)])
        total_max = 5 * _n if _n else 30
    # 2026-11-19：删掉阈值规则尾巴（≥25/21/15…）——内部规则不展示
    return _md_table([_L("维度", "Dimension"), _L("评分", "Score /5"),
                      _L("评分锚点", "Anchor reason")], rows) + \
        f"\n\n**{_L('总分', 'Total')}**: {total}/{total_max}"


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
        return _L("未记录（Full 模式必须运行 %s）" % span,
                  "Not recorded (Full mode must run %s)" % span)
    lines = ["**%s**: %s" % (_L("规则区间", "Rule span"), span), ""]
    for c in checks:
        note = str(c.get("note") or "")
        # 2026-11-20 审计：R7「未提供候选方向，无法校验」原先把 triggered=False
        # 渲染成 🟢 通过 —— 未校验被当成通过，属于掩盖缺口。显式加第三态。
        if any(k in note for k in _UNCHECKED_MARKERS):
            fired = _L("⚪ 无法校验", "⚪ Unchecked")
        else:
            fired = (_L("🔴 触发", "🔴 Fired") if c.get("triggered")
                     else _L("🟢 通过", "🟢 Passed"))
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
    lines += ["", "**%s**: %d %s / %d %s / %d %s。"
              % (_L("小结", "Summary"),
                 _fired, _L("条触发", "fired"),
                 _passed, _L("条通过", "passed"),
                 _unchecked, _L("条无法校验", "unchecked"))]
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
            _p9["note"] = _L("提取表待方案阶段构建",
                             "Extraction table to be built at the protocol stage")
        if "11" not in by_num:
            prisma.append({"item": 11, "status": "plan",
                           "note": _L("按设计选 RoB 2 / ROBINS-I",
                                      "Choose RoB 2 / ROBINS-I per design")})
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
    _p_map = _prisma_item_map()
    _a_map = _amstar_domain_map()
    prisma_rows = ""
    for item in prisma:
        num = str(item.get("item", ""))
        name = _p_map.get(num, "")
        label = ("%s · %s" % (num, name)) if name else num
        prisma_rows += f"| {label} | {item.get('status', '')} | {item.get('note', '')} |\n"
    amstar_rows = ""
    for dom in comp.get("amstar2", []):
        key = str(dom.get("domain", ""))
        name = _a_map.get(key, "")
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
        (_L("临床价值", "Clinical value"), _num("clinical")),
        (_L("方法学可行性", "Methodological feasibility"), _num("feasibility")),
        (_L("数据可得性", "Data availability"), _num("data")),
        (_L("新颖性", "Novelty"), _num("novelty")),
        (_L("异质性可控性", "Heterogeneity controllability"), _num("heterogeneity")),
        (_L("偏倚与可重复性", "Bias & reproducibility"), _num("reproducibility")),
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
                  f'stroke="#D9C9E8" stroke-width="1"/>')
    axes, labels = "", ""
    for i, (name, val) in enumerate(dims):
        a = angles[i]
        x2, y2 = cx + R * math.cos(a), cy + R * math.sin(a)
        axes += (f'<line x1="{cx}" y1="{cy}" x2="{x2:.1f}" y2="{y2:.1f}" '
                 f'stroke="#D9C9E8" stroke-width="1"/>')
        lx, ly = cx + (R + 22) * math.cos(a), cy + (R + 22) * math.sin(a)
        anchor = "middle" if abs(math.cos(a)) < 0.01 else ("start" if math.cos(a) > 0 else "end")
        labels += (f'<text x="{lx:.1f}" y="{ly:.1f}" font-size="11" text-anchor="{anchor}" '
                   f'fill="#1F2430" dominant-baseline="middle">{name} ({val})</text>')

    data_pts = []
    for i, (name, val) in enumerate(dims):
        a = angles[i]
        rr = R * (val / maxv)
        data_pts.append(f"{cx + rr * math.cos(a):.1f},{cy + rr * math.sin(a):.1f}")
    data_poly = (f'<polygon points="{" ".join(data_pts)}" '
                 f'fill="rgba(150,45,145,0.30)" stroke="#962D91" stroke-width="2"/>')
    dots = "".join(
        f'<circle cx="{cx + (R * (val / maxv)) * math.cos(angles[i]):.1f}" '
        f'cy="{cy + (R * (val / maxv)) * math.sin(angles[i]):.1f}" r="3" fill="#962D91"/>'
        for i, (name, val) in enumerate(dims))
    total = s.get("total", "")
    total_max = s.get("total_max")
    if not isinstance(total_max, int):
        total_max = 5 * len([k for k in ("clinical", "feasibility", "data", "novelty",
                                         "heterogeneity", "reproducibility")
                             if isinstance(s.get(k), int)]) or 30
    title = (f'<text x="{cx}" y="20" font-size="13" text-anchor="middle" fill="#7A2474">'
             f'{_L("六维评分", "Six-Dimension Scores")}（{_L("满分", "Max")} 5，'
             f'{_L("合计", "Total")} {total}/{total_max}）</text>')
    return (f'<svg viewBox="0 0 520 410" xmlns="http://www.w3.org/2000/svg" '
            f'style="max-width:520px;width:100%;height:auto">{title}{rings}{axes}'
            f'{data_poly}{dots}{labels}</svg>')


# 候选方向排序/配色唯一映射（表格与条形图共用，避免两套逻辑漂移）
# 2026-12-10 语义色收敛：与工作台 --wb-ok/warn/err/neutral 同值（降饱和、统一色温）
_VERDICT_COLOR = {"real_gap": "#0F6E56", "empty": "#0F6E56",
                  "caution": "#A45A05", "saturated": "#A32D2D",
                  "oversaturated": "#A32D2D", "unverified": "#8493A3"}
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
    # 2026-12-12 排版修复（用户实测：图形缩在中间 + 候选方向标题显示不全）：
    #   ① 标签区 x0 由 240→330，长中文标签折行（tspan），不再溢出被裁；
    #   ② viewBox 加宽到 900 + 去掉 max-width:760 硬上限，图表撑满容器宽度；
    #   ③ 标题移出 SVG，改用 HTML div（SVG <text> 不换行，长标题必被截断）。
    W, x0, bar_max = 900, 330, 400
    ROW_H = 52
    # 2026-12-12：参考线标签（缺口线/谨慎线/饱和线）基线原在 y=7，文字上半部被
    # viewBox 顶部裁掉。顶部留白 TOP=26，标签落在 y=18，条形区整体下移。
    TOP = 26
    H = TOP + len(items) * ROW_H + 20
    import math
    def _bw(n):
        return 0 if n is None or n <= 0 else bar_max * min(math.log10(n + 1) / math.log10(201), 1.0)
    ref = ""
    for rf_val, lab in [(5, _L("缺口线 5", "Gap line 5")),
                        (20, _L("谨慎线 20", "Caution line 20")),
                        (100, _L("饱和线 100", "Saturation line 100"))]:
        rx = x0 + _bw(rf_val)
        ref += (f'<line x1="{rx:.1f}" y1="{TOP}" x2="{rx:.1f}" y2="{H - 16}" '
                f'stroke="#8493A3" stroke-width="1" stroke-dasharray="4 3"/>')
        ref += (f'<text x="{rx:.1f}" y="{TOP - 8}" font-size="11" fill="#5F6B7A" '
                f'text-anchor="middle">{lab}</text>')
    def _label_tspans(label, y, per=16):
        """长中文标签截到 per 字（超出省略号）——完整标题在上方表格里，
       图表标签只作定位。SVG <text> 不会自动换行，多行 tspan 在密排行距下会
       互相重叠（实测），故改单行截断 + title 属性承载完整文本。
       y 必须取本行条形中心（初版误写死 y=20，三条标签叠成一团）。"""
        s = str(label or "").strip()
        short = s if len(s) <= per else s[:per] + "…"
        return (f'<text x="{x0 - 12}" y="{y + 4:.1f}" font-size="11" text-anchor="end" '
                f'fill="#1F2430"><title>{html.escape(s)}</title>{html.escape(short)}</text>')
    bars = ""
    y = TOP
    for label, bn, ratio, color, _ in items:
        bh = 22
        by = y + (ROW_H - bh) / 2 - 4
        bars += _label_tspans(label, by)
        bw = _bw(bn)
        bars += (f'<rect x="{x0}" y="{by:.1f}" width="{bw:.1f}" height="{bh}" rx="3" fill="{color}"/>')
        extra = "" if ratio is None else _L("  · 窄/宽 %.2f", "  · narrow/broad %.2f") % ratio
        bn_txt = (_L("同类 SR/MA %d 篇", "Same-topic SR/MA %d studies") % int(bn)
                  if bn is not None
                  else _L("同类 SR/MA —（未提供严格数）",
                          "Same-topic SR/MA — (strict count not provided)"))
        bars += (f'<text x="{x0 + bw + 6:.1f}" y="{by + 16:.1f}" font-size="11" fill="#1F2430">'
                 f'{html.escape(bn_txt + extra)}</text>')
        y += ROW_H
    title = (_L('<div class="chart-title">候选方向同类 SR/MA（严格口径 · 与工作台同一判定标准；'
                '纵序：缺口→饱和，条长为绝对数）</div>',
                '<div class="chart-title">Candidate directions — same-topic SR/MA (strict '
                'criterion · same verdict standard as the workbench; ordered gap→saturated; '
                'bar length = absolute count)</div>'))
    return (title + f'<svg viewBox="0 0 {W} {H}" xmlns="http://www.w3.org/2000/svg" '
            f'style="width:100%;height:auto">{ref}{bars}</svg>')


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
    header = [_L("候选方向", "Candidate"), _L("缺口判定", "Gap"),
              _L("同类SR/MA(严格)", "Broad N"), _L("窄PubMed(5y)", "Narrow")]
    if has_ratio:
        header.append(_L("窄/宽比（仅参考）", "Ratio (reference only)"))
    header += ["Cochrane", _L("处置", "Disposition")]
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
        unit = _L("篇", "studies")
    elif "项" in s or "方案" in s:
        unit = _L("项", "records")
    else:
        unit = _L("篇", "studies")
    extra = _L("（近 5 年）", " (last 5 years)") if "近 5 年" in s else ""
    return "%s %s%s" % (n, unit, extra)


def _source_cell(d, metric, extra=""):
    """把 sources[metric] 压成表格用的来源串（2026-12-11）。

    返回 "Europe PMC · 兜底" 这类短串；无来源表时返回 ""，调用方据此退回旧排版，
    避免旧调用方（没有 sources 的输入）看到空列。
    """
    src = (d or {}).get("sources") or {}
    m = src.get(metric) if isinstance(src, dict) else None
    if not isinstance(m, dict):
        return ""
    s = str(m.get("source") or "").strip()
    if not s:
        return ""
    if m.get("fallback"):
        s += _L(" · 兜底", " · fallback")
    if extra:
        s += _L(" · ", " · ") + extra
    return s


def _sources_footnote(d):
    """§4 表下方的一句话来源说明：逐指标列出「数字 ← 来源/口径」。"""
    src = (d or {}).get("sources") or {}
    if not isinstance(src, dict) or not src:
        return ""
    order = [("cochrane", _L("Cochrane 系统评价", "Cochrane systematic reviews"),
              _L("篇", "studies")),
             ("pubmed_strict", _L("PubMed 严格口径 SR/MA", "PubMed strict SR/MA"),
              _L("篇", "studies")),
             ("rct", _L("原始 RCT", "Primary RCTs"), _L("篇", "studies")),
             ("prospero", _L("PROSPERO 方案", "PROSPERO protocols"),
              _L("项", "protocols"))]
    parts = []
    for key, label, unit in order:
        m = src.get(key)
        if not isinstance(m, dict) or m.get("value") is None:
            continue
        s = str(m.get("source") or "").strip()
        if not s:
            continue
        cal = str(m.get("caliber") or "").strip()
        parts.append("%s %s %s ← %s%s%s" % (label, m.get("value"), unit, s,
                                             _L("（兜底口径）", " (fallback caliber)")
                                             if m.get("fallback") else "",
                                             _L("｜", " | ") + cal if cal else ""))
    if not parts:
        return ""
    note = ("\n\n**" + _L("数据源与口径", "Data sources") + "**：" + "；".join(parts) +
            _L("。每个数字只取自上一列标注的源，跨源不可直接相加。",
                ". Each figure comes only from the source marked in the preceding "
                "column; figures from different sources are not directly additive."))
    aligned = (d or {}).get("_src_aligned") or []
    if aligned:
        # 上游计数与探针不一致时如实留痕，避免读者以为「表里 0、脚注 1」是笔误
        note += ("\n\n> " + _L("本表计数已按本轮探针统一（",
                                "Counts in this table are aligned to this run\'s probes (") + _L("、", ", ").join(aligned)
                 + _L("）；评分节按评分链路自身口径计算，二者差异来自取数时点。",
                      "); the scorecard section follows its own pipeline caliber; "
                      "differences come from data-capture timing."))
    return note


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
    # 严格口径 + Cochrane（当时两库取高者，122），同一份报告 §6 表里 120、正文 122，
    # 用户实测后判定为「两套数」。现优先取 gap.broad_n。
    # 2026-12-10 裁定 A：已不再「两库取高者」，主口径唯一为 NCBI。
    _sr_n = gap.get("broad_n")
    if _sr_n is not None:
        _sr_src = _source_cell(d, "pubmed_strict")
        if _sr_src:
            _sr_cell = _L("%s 篇（%s判定口径，见 §4）",
                          "%s studies (strict criterion via %s, see §4)") % (_sr_n, _sr_src)
        else:
            _sr_cell = _L("%s 篇（判定口径，见 §4）",
                          "%s studies (strict criterion, see §4)") % _sr_n
        rows.append([_L("同类 SR/MA（严格口径）", "Same-topic SR/MA (strict)"),
                     _sr_cell,
                     _L("本题是否已被系统综合过——决定「原题还能不能做」",
                        "Whether this question has already been systematically reviewed — "
                        "decides whether the original topic is still viable")])
    elif dd.get("pubmed"):
        rows.append([_L("同类 SR/MA（严格口径）", "Same-topic SR/MA (strict)"),
                     _count_cell(dd["pubmed"]),
                     _L("本题是否已被系统综合过——决定「原题还能不能做」",
                        "Whether this question has already been systematically reviewed — "
                        "decides whether the original topic is still viable")])
    _co_n = gap.get("cochrane_hits")
    if _co_n is not None:
        _co_src = _source_cell(d, "cochrane")
        rows.append([_L("Cochrane 系统评价", "Cochrane systematic reviews"),
                     "%s %s%s" % (_co_n, _L("篇", "studies"),
                                  ("（%s）" % _co_src) if _co_src else ""),
                     _L("权威库里的同题综述，权重高于普通期刊 SR",
                        "Same-topic reviews from an authoritative database, weighted above "
                        "ordinary journal SRs")])
    elif dd.get("cochrane"):
        rows.append([_L("Cochrane 系统评价", "Cochrane systematic reviews"),
                     _count_cell(dd["cochrane"]),
                     _L("权威库里的同题综述，权重高于普通期刊 SR",
                        "Same-topic reviews from an authoritative database, weighted above "
                        "ordinary journal SRs")])
    _pr_n = gap.get("pros_pero_hits")
    if _pr_n is not None:
        _pr_src = _source_cell(d, "prospero")
        rows.append([_L("PROSPERO 在册方案", "PROSPERO registered protocols"),
                     "%s %s%s" % (_pr_n, _L("项", "protocols"),
                                  ("（%s）" % _pr_src) if _pr_src else ""),
                     _L("同题方案是否已被抢注——决定「晚做还有没有位置」",
                        "Whether a same-topic protocol has already been claimed — "
                        "decides whether there is still room to do it later")])
    elif dd.get("prospero"):
        rows.append([_L("PROSPERO 在册方案", "PROSPERO registered protocols"),
                     _count_cell(dd["prospero"]),
                     _L("同题方案是否已被抢注——决定「晚做还有没有位置」",
                        "Whether a same-topic protocol has already been claimed — "
                        "decides whether there is still room to do it later")])
    # 2026-12-10 裁定 A 补漏：RCT 原始文献数必须与六维评分同源（rct_probe.total，
    # 主口径 NCBI [pt]），作为独立硬数字行展示；此前只有 expected_studies 的
    # 文字描述（「约 N 项已发表 RCT」），用户看不到明确数字与来源。
    _rct = d.get("rct_probe") or {}
    if isinstance(_rct, dict) and _rct.get("total") is not None:
        # 2026-12-11：优先用统一来源表（sources.rct）；无来源表时按主口径标签回退，
        # 避免出现「（Europe PMC（兜底），全年份）」这种双括号。
        _rct_src = _source_cell(d, "rct") or (
            "NCBI PubMed" if _rct.get("primary_source", "ncbi") == "ncbi"
            else _L("Europe PMC · 兜底", "Europe PMC · fallback"))
        _rct_cell = _L("%s 篇（%s，全年份）", "%s studies (%s, all years)") % (
            _rct["total"], _rct_src)
        if _rct.get("crosscheck_total") is not None \
                and _rct["crosscheck_total"] != _rct["total"]:
            _rct_cell += _L(" · 交叉校验 %s 篇", " · cross-check %s studies") % _rct["crosscheck_total"]
        rows.append([_L("原始 RCT 文献（可纳入 Meta）", "Primary RCTs (eligible for Meta)"),
                     _rct_cell,
                     _L("数据可得性维度直接取此数评分；Meta 至少需 k≥2 项可纳入研究",
                        "The data-availability dimension is scored directly from this count; "
                        "Meta needs at least k≥2 eligible studies")])
    if d.get("expected_studies"):
        rows.append([_L("可纳入原始研究（预期）", "Eligible primary studies (expected)"),
                     _count_cell(d.get("expected_studies")),
                     _L("重构后的新 PICO 是否仍撑得起 k≥2",
                        "Whether the reconstructed PICO still supports k≥2")])
    w = _weakest_dim(d.get("scores"))
    if w:
        _dim_map = VETO_DIM_ZH if _cur_lang() == "zh" else VETO_DIM_EN
        rows.append([_L("最弱维度", "Weakest dimension"),
                     _L("%s %s/5（评分卡 §2）", "%s %s/5 (scorecard §2)")
                     % (_dim_map.get(w[0], w[0]), w[1]),
                     _L("重构必须直接抬高这一维，动其他维度不解决否决",
                        "Reconstruction must directly raise this dimension; changing others "
                        "does not lift the veto")])
    return rows


def _recon_evidence_block(d):
    rows = _recon_evidence_rows(d or {})
    if not rows:
        return ""
    return (_L("**证据底座（本次探针实测，与 §2/§4 同源）**",
               "**Evidence base (measured by this run's probes, same source as §2/§4)**")
            + "\n\n"
            + _md_table([_L("证据", "Evidence"), _L("本次结果", "Result"),
                         _L("它决定了什么", "What it settles")], rows))


def _picos_reframe_table(rec, d):
    """§7 「重构前后对照」：原题 PICOS → 重构后 PICOS + 改动理由。

    只在模型给出结构化 `picos_reframe` 时渲染；老契约（纯文本 outcomes）不渲染此表，
    退回原有 bullet 结构，保证向后兼容（云端 prompt 未更新时不会出空表）。
    """
    ref = rec.get("picos_reframe")
    if not isinstance(ref, dict) or not ref:
        return ""
    pico = (d or {}).get("pico") or {}
    _zh = (_cur_lang() == "zh")
    _names = ({"P": "P 人群", "I": "I/E 干预", "C": "C 对照",
               "O": "O 结局", "S": "S 研究设计"} if _zh else
              {"P": "P Population", "I": "I/E Intervention", "C": "C Comparator",
               "O": "O Outcome", "S": "S Study design"})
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
            to_v = _L("（不变）%s", "(unchanged) %s") % to_v
        rows.append([_names[k], old, to_v, why or "—"])
    if not rows:
        return ""
    return (_L("**重构前后对照（改什么、为什么改）**\n\n",
               "**Before / after comparison (what changes and why)**\n\n")
            + _md_table([_L("维度", "Dimension"), _L("原题", "Original"),
                         _L("重构后", "Reconstructed"), _L("改动理由", "Rationale")], rows))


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
    return _md_table([_L("结局", "Outcome"), _L("时间点/随访", "Timepoint"),
                      _L("效应量", "Effect measure")], rows)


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
                parts[i] = (_lead + (_L("%s 已注册 %d %s方案",
                                       "%s: %d registered protocols")
                                     % (name, n, unit)
                                     if name == "PROSPERO"
                                     else _L("%s 已收录 %d %s系统评价",
                                             "%s: %d systematic reviews included")
                                     % (name, n, unit)))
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
    rows = [[_L("推荐类型", "Recommended"), rec_type],
            [_L("理由", "Why"), why or "—"]]
    # 2026-11-20：另一 worker 可能在 meta_type 里生成 meta_type_check（选型核对），
    # 有则作为一行显示，避免该字段被静默丢弃。
    _check = str(mt.get("meta_type_check") or "").strip()
    if _check:
        rows.append([_L("类型核对", "Meta type check"), _check])
    out = [_L("**Meta 类型判定（重构后；原题类型见 §11）**",
              "**Meta type verdict (after reconstruction; original type in §11)**"), "",
           _md_table([_L("项", "Item"), _L("结论", "Conclusion")], rows)]
    # 2026-12-11 修复（内容组织）：上游偶发把"逐类型判定"塞进 ruled_out，每条形如
    #   "类型：结论；理由"，其中结论可能是"推荐采用"而非"排除"。原实现把整个列表
    #   无脑套进「已排除的类型」标题，导致"推荐采用"的 pairwise 被误列为排除项。
    #   这里先按 conclusion 词把条目分流：肯定结论（推荐采用/建议/纳入/可选）单列到
    #   「可用的类型 Adopted / available」，否认结论才进「已排除的类型 Ruled out」。
    #   无冒号/无结论词的老格式条目一律留在排除组（保守，不改语义）。
    _ADOPT_WORDS = ("推荐采用", "建议采用", "建议优先", "可采用", "纳入", "适用", "优先考虑", "推荐")
    _REJECT_WORDS = ("排除", "否决", "不适用", "舍弃", "不推荐", "不可行")
    ruled_rows = []
    if isinstance(ruled, (list, tuple)):
        ruled_rows = [str(x).strip() for x in ruled if str(x).strip()]
    elif isinstance(ruled, str) and ruled.strip():
        ruled_rows = [ruled.strip()]

    def _verdict(text):
        # 只认"：结论；"或"：结论。"结构里的结论词，避免在理由里误判
        m = re.search(r"[：:]\s*([^；;。，,]{1,24})", text)
        if not m:
            return None
        head = m.group(1)
        if any(w in head for w in _REJECT_WORDS):
            return "reject"
        if any(w in head for w in _ADOPT_WORDS):
            return "adopt"
        return None

    adopted = [x for x in ruled_rows if _verdict(x) == "adopt"]
    excluded = [x for x in ruled_rows if _verdict(x) != "adopt"]
    if adopted:
        out += ["", "**%s**" % _L("可用的类型", "Adopted / available"), "", _fmt_bullets(adopted)]
    if excluded:
        title = "**%s**" % _L("已排除的类型", "Ruled out")
        out += ["", title + ("：" + excluded[0] if len(excluded) == 1 and len(ruled_rows) == 1 else ""), ""]
        if not (len(excluded) == 1 and len(ruled_rows) == 1):
            out += [_fmt_bullets(excluded)]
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
        return _L("时间-事件结局以 HR 为准（§12 R5）；若按发生率提取才用 RR/OR，"
                  "须在方案阶段统一",
                  "Time-to-event outcomes use HR (§12 R5); RR/OR only if extracted as "
                  "incidence — standardise this at the protocol stage")
    return ""


def _entity_consistency_warnings(rec, d=None):
    """检测重构文本里出现、但原题/PICOS 从未给出的疾病实体（2026-11-20）。

    这是**提示**而非改写：大模型偶发把原题疾病替换成无关病种（实测 SGLT2i/CKD
    被写成「常染色体显性多囊肾病」），若静默渲染会变成看似权威的错误结论。
    用词表里的疾病类中文术语做确定性比对，只报原文未出现过的项，最多 3 条。

    2026-12-10 · R15.1 词典上收：词表来源改为后端
    `kw_localize.load_lexicon("term_map")`，技能端不再携带明文副本。
    """
    try:
        import kw_localize as _kwl
        terms = _kwl.load_lexicon("term_map")
    except Exception:  # noqa: BLE001 - 薄壳缺失 / 后端不可用 → 不提示，不阻断报告
        return []
    if not isinstance(terms, dict):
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
        return _L("NMA 推荐依据不足：重构后干预/对照只给出单一干预与泛化对照"
                  "（如 other analgesics），可辨识的具体臂不足 3 个；"
                  "须先明确具体对照药，否则退回 pairwise。",
                  "Insufficient basis for NMA: the reconstructed intervention/comparator "
                  "gives only one intervention and a generic comparator (e.g. other "
                  "analgesics), yielding fewer than 3 identifiable arms; specify the "
                  "concrete comparator first or fall back to pairwise.")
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
        _head = ("| %s | %s | %s | %s |\n"
                 "|---|---|---|---|\n"
                 % (_L("维度", "Dimension"), _L("当前分", "Current"),
                    _L("预期方向", "Expected"), _L("触发依据（§7 重构）", "Trigger basis (§7)")))
        _tail = ("\n> " + _L(
            "本表预期方向与依据由大模型按 §7 重构语义判断，当前分为评分卡实测值；"
            "↑/↓ 是变化方向不是加分承诺。按新 PICOS 重跑 A1 探针后以实测分为准。",
            "Expected directions and rationales in this table are judged by the LLM from the "
            "§7 reconstruction semantics; current scores are measured values from the scorecard. "
            "↑/↓ indicate direction of change, not a score guarantee. Re-run the A1 probe with "
            "the new PICOS and use the measured scores."))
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
            delta = _L("→（已封顶）", "→ (capped)")
        if delta == "↓" and isinstance(cur, int) and cur <= 2:
            delta = _L("↓（须重点复核）", "↓ (review required)")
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
        _basis = _L("缺口判定为「加」：须补充原始研究/扩展证据来源以抬高数据可得性",
                    "Gap verdict is 'add': primary studies must be supplemented / evidence "
                    "sources expanded to raise data availability")
    else:
        _basis = ""
    if _sig("S") == "expand" or _sig("I") == "expand" or _sig("C") == "expand" \
            or texts.get("I", "").startswith("任意") or _dir == "add":
        _row("data", _L("数据可得性", "Data availability"), "↑",
             _basis or _L("重构放宽干预/设计/对照以扩大可纳入研究",
                           "Reconstruction relaxed intervention/design/comparator to widen "
                           "eligible studies"))
    elif _sig("P") == "narrow" or _sig("I") == "narrow":
        _row("data", _L("数据可得性", "Data availability"), "↓", texts.get("P") or texts.get("I"))
    else:
        _row("data", _L("数据可得性", "Data availability"), "→",
             _L("重构未改变纳入量口径", "Reconstruction did not change the eligibility count"))

    # 新颖性：收窄到未覆盖亚组/结局 → 上升；泛化扩展 → 下降
    if _sig("P") == "narrow" or _sig("O") == "narrow":
        _row("novelty", _L("新颖性", "Novelty"), "↑", texts.get("P") or texts.get("O"))
    elif _dir == "add" or _sig("P") == "expand" or _sig("C") == "expand":
        _row("novelty", _L("新颖性", "Novelty"), "↓",
             _L("扩展对照/人群须重新查重，近重复风险上升",
                "Expanding comparator/population requires re-running dedup; near-duplicate "
                "risk rises"))
    else:
        _row("novelty", _L("新颖性", "Novelty"), "→",
             _L("重构未改变差异化定位", "Reconstruction did not change the differentiation"))

    # 方法学可行性：新增灰色文献/注册平台数据 → 上升；罕见亚组收窄 → 下降
    if "灰色" in all_text or "注册平台" in all_text or _sig("S") == "expand":
        _row("feasibility", _L("方法学可行性", "Methodological feasibility"), "↑",
             texts.get("S") or _L("扩展数据来源", "Expanded data sources"))
    elif _sig("P") == "narrow":
        _row("feasibility", _L("方法学可行性", "Methodological feasibility"), "↓", texts.get("P"))
    else:
        _row("feasibility", _L("方法学可行性", "Methodological feasibility"), "→",
             _L("检索口径未实质变化", "Search caliber did not change materially"))

    # 异质性：预设亚组≥2 → 可控性上升；放宽人群/干预/结局 → 下降
    # 2026-11-20 修复 basis 过宽：旧版 ↓ 分支把 all_text（P/I/C/O/S 全部理由）
    # 塞进「触发依据」，读者看到的是无关维度的套话。按真正触发的维度取。
    if len([x for x in (rec.get("subgroups") or []) if str(x).strip()]) >= 2:
        _row("heterogeneity", _L("异质性可控性", "Heterogeneity controllability"), "↑",
             _L("预设亚组：", "Prespecified subgroups: ") + sub)
    else:
        _h_basis = next((texts.get(k) for k in ("P", "I", "O")
                         if _sig(k) == "expand"), "")
        if _h_basis:
            _row("heterogeneity", _L("异质性可控性", "Heterogeneity controllability"), "↓", _h_basis)
        else:
            _row("heterogeneity", _L("异质性可控性", "Heterogeneity controllability"), "→",
                 _L("异质性来源未新增", "No new heterogeneity source"))

    # 临床价值：聚焦具体临床亚组/结局 → 上升；仅扩量 → 持平
    if _sig("P") == "narrow" or _sig("O") == "narrow":
        _row("clinical", _L("临床价值", "Clinical value"), "↑", texts.get("P") or texts.get("O"))
    else:
        _row("clinical", _L("临床价值", "Clinical value"), "→",
             _L("临床问题未重锚定，仍沿用当前判断",
                "Clinical question not re-anchored; current judgement still applies"))

    # 偏倚与可重复性：方案预注册 / RoB 2 → 上升
    if "PROSPERO" in ana or "RoB 2" in ana or "偏倚风险" in ana:
        _row("reproducibility", _L("偏倚与可重复性", "Bias & reproducibility"), "↑", ana)
    else:
        _row("reproducibility", _L("偏倚与可重复性", "Bias & reproducibility"), "→",
             _L("预注册/RoB 安排未写入分析要点",
                "Pre-registration / RoB arrangements not written into the analysis points"))

    head = ("| %s | %s | %s | %s |\n"
            "|---|---|---|---|\n"
            % (_L("维度", "Dimension"), _L("当前分", "Current"),
               _L("预期方向", "Expected"), _L("触发依据（§7 重构）", "Trigger basis (§7)")))
    tail = _L("\n> 本表按当前评分卡与 §7 重构差异**推导**，不是新的实测分：↑/↓ 是变化方向与触发条件，"
              "不是加分承诺。按新 PICOS 重跑 A1 探针（去重 + RCT 计数）后，以新的六维评分结果为准。",
              "\n> This table is **derived** from the current scorecard and the §7 "
              "reconstruction differences, not new measured scores: ↑/↓ indicate direction and "
              "trigger conditions, not promised gains. Re-run the A1 probes (dedup + RCT count) "
              "with the new PICOS, then take the new six-dimension scores as authoritative.")
    return head + "\n".join(rows) + tail


# 2026-12-11：模型散文里引用了「证据面」数字却没写来源 → 本地补标。
# 只在该分句同时出现「渠道关键词」和「与 sources 完全相等的数字」时才加括号，
# 任一不满足就原样保留（宁可少标，不可错标）。
_SRC_NAME_RE = re.compile(r"Europe PMC|PubMed|Cochrane|PROSPERO|Embase|CDSR|CNKI|万方|维普",
                          re.I)
_SRC_ALIASES = {
    "europe pmc": ("Europe PMC", "EPMC"),
    "pubmed": ("PubMed",),
    "cochrane": ("Cochrane",),
    "prospero": ("PROSPERO",),
}


def _src_present(name, text):
    """该指标自己的来源名是否已出现在这段文字里（判断是否已标过）。"""
    key = str(name or "").strip().lower()
    for k, aliases in _SRC_ALIASES.items():
        if k in key:
            return any(a in text for a in aliases)
    return str(name or "") in text


# 「该综述纳入 17 篇 RCT」说的是别人综述的样本量，不是本主题探针计数 → 不标源。
_OTHER_STUDY_RE = re.compile(r"该综述|该研究|该文|其纳入|本文|本研究|上述综述|对标《|该 meta")
_METRIC_HINT = {
    "cochrane": re.compile(r"Cochrane", re.I),
    "prospero": re.compile(r"PROSPERO", re.I),
    "rct": re.compile(r"RCT|随机对照|原始研究"),
    "pubmed_strict": re.compile(r"SR/MA|系统评价|Meta[\s-]?分析|荟萃"),
}


def _annotate_sources(items, d):
    """给 why / differential_vs / analysis / caveats 里的裸数字补来源标注。

    prompt 已要求模型标注（F2），但模型会漏；此处做确定性兜底：分句内命中
    渠道关键词 + 数字等于 sources 里的值 + 该分句尚无来源名 → 在「N 篇/项」后
    插入「（Europe PMC · 兜底）」这类短串。不改数字、不改其余措辞。
    """
    src = (d or {}).get("sources") or {}
    if not isinstance(src, dict) or not src or not items:
        return items
    seq = items if isinstance(items, list) else [items]
    out = []
    for raw in seq:
        text = str(raw or "")
        cells = re.split(r"([，。；;\n])", text)
        orig_cells = list(cells)      # 判重用原文，避免把本函数刚插入的标注当成「已标过」
        for i, clause in enumerate(cells):
            if not clause or re.fullmatch(r"[，。；;\n]+", clause):
                continue
            _sent = "".join(orig_cells[:i]).split("。")[-1]
            _scope = orig_cells[i] + "\u0000" + _sent
            if _OTHER_STUDY_RE.search(clause):
                continue          # 指代被引综述/本研究自身的样本量，不是探针计数
            for key, hint in _METRIC_HINT.items():
                m = src.get(key)
                if not isinstance(m, dict) or m.get("value") is None:
                    continue
                name = str(m.get("source") or "").strip()
                if not name or not hint.search(clause):
                    continue
                if _src_present(name, _scope):
                    break             # 同句已出现该指标自己的来源名，视为已标注
                # 保留原有空格；把标注挂在「数量 +（可选的）单位名词」之后，
                # 如「17 篇 RCT（Europe PMC · 兜底）」，而不是「17 篇（…） RCT」。
                pat = re.compile(
                    r"(%s)(\s*)(篇|项)((?:\s*(?:RCT|SR/MA|SR|MA|系统评价|Meta\s?分析|"
                    r"荟萃分析|原始研究|注册方案))?)" % re.escape(str(m["value"])))
                mt = pat.search(clause)
                if not mt:
                    continue
                tag = "（%s%s）" % (name, " · 兜底" if m.get("fallback") else "")
                _tail = clause[mt.end():]
                if _tail.startswith(" "):
                    _tail = _tail[1:]      # 去掉标注前多余空格
                cells[i] = clause[:mt.end()] + tag + _tail
                break
        out.append("".join(cells))
    return out if isinstance(items, list) else out[0]


# ---- §8 联动裁剪（2026-12-11 用户裁定）------------------------------------
# 背景：§8 的 subgroups/analysis 应是 §7 已定 Meta 类型与主要结局的下游执行细则。
# LLM 有时仍输出通用统计学清单，并重复 ruled_out 已否决类型的专属手段、重复
# PICOS 缺项提示。这里做确定性、保守的兜底裁剪：只删能被规则明确判为多余的条目；
# 任一簇被删空则回退到清理后的原文，避免空节或信息丢失。通用套话的收敛由 prompt
# 的 I2 段治本，本函数不靠关键词硬猜「是否流水账」以免误伤针对性建议。
_M8_TYPE_RULES = (
    # (类型识别词, 该类型专属分析手段——只列真正专属、不会在正常 pairwise 里出现的)
    (("nma", "网络meta", "网络 meta", "network meta", "混合治疗比较"),
     ("node-split", "nodesplit", "design-by-treatment", "sucra", "p-score",
      "一致性检验", "不一致性检验", "相对排序", "间接比较", "传递性假设")),
    (("ipd", "个体患者数据", "个体数据", "individual patient data"),
     ("两阶段模型", "two-stage", "一阶段合并", "个体水平亚组")),
    (("剂量-反应", "剂量反应", "dose-response"),
     ("趋势检验", "剂量-反应趋势", "剂量梯度拟合", "非线性剂量")),
    (("诊断准确性", "diagnos", "sroc", "hsroc"),
     ("sroc", "hsroc", "quadas", "综合受试者工作特征", "合并敏感度", "合并特异度")),
    (("单臂", "single-arm", "患病率合并"), ("绝对率合并", "单臂合并", "患病率合并")),
    (("umbrella", "overview of reviews", "伞形"), ("amstar", "再评价", "综述间重叠")),
    (("多结局", "多变量", "multivariate", "multiple outcome"),
     ("联合建模", "多重比较控制", "相关结局联合")),
    (("叙事", "narrative", "定性综合"), ("不能定量合并", "叙事综合", "仅作定性描述")),
    (("living", "动态更新"), ("更新触发条件", "维持时效", "动态更新机制")),
)
_M8_PICOS_ONLY = re.compile(r"^\s*PICOS\s*(?:尚缺|缺|信息不完整)[^。]{0,120}[。.]?\s*$", re.I)
_M8_PICOS_TAIL = re.compile(
    r"\s*[；;]\s*PICOS\s*(?:尚缺|缺|信息不完整)[^。；;]*?(?:补全|补充)[^。；;]*?(?:精度|准确|方案)?[。.]?\s*$", re.I)


def _prune_section8_items(rec):
    """返回 §8 的 (subgroups, analysis) 清理后列表。

    只剔除两类确定多余项：
      1) 命中 ruled_out 中「被否决类型」专属手段、且不含推荐类型依据的条目；
      2) 整条或句尾重复的 PICOS 缺项提示（caveats 已按 4b 写）。
    删空则回退到清理后的原文，避免 §8 变空节。
    """
    rec = rec or {}

    def _clean(lst):
        if not isinstance(lst, list):
            return [] if lst is None else [str(lst).strip()]
        out = []
        for x in lst:
            s = str(x).strip()
            if not s or _M8_PICOS_ONLY.match(s):
                continue
            s2 = _M8_PICOS_TAIL.sub("", s).strip(" ；;，,。.")
            if not s2:
                continue
            out.append(s2)
        return out

    def _low(x):
        return str(x).lower()

    mt = rec.get("meta_type")
    if isinstance(mt, str):
        mt = {"recommended": mt}
    if not isinstance(mt, dict):
        mt = {}
    rec_type = _low(mt.get("recommended") or "")
    ruled = mt.get("ruled_out") or []
    if isinstance(ruled, str):
        ruled = [ruled]
    ruled_text = " | ".join(_low(x) for x in ruled if x)

    banned = []
    for _ids, _sigs in _M8_TYPE_RULES:
        if not any(_low(w) in ruled_text for w in _ids):
            continue
        # 推荐类型本身属于该类时不算被否决，防止误伤（如 ruled_out 写 pairwise、
        # 但推荐 NMA——此时 NMA 专属手段是合法增量，必须保留）。
        if rec_type and any(_low(w) in rec_type for w in _ids):
            continue
        banned.extend(_sigs)

    def _keep(item):
        t = _low(item)
        return not any(sig in t for sig in banned)

    groups = _clean(rec.get("subgroups"))
    analysis = _clean(rec.get("analysis"))
    kept_g = [x for x in groups if _keep(x)]
    kept_a = [x for x in analysis if _keep(x)]
    return (kept_g or groups), (kept_a or analysis)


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
            # 2026-12-11：数字补来源（prompt 已强制，模型漏标时本地兜一层）
            rec[_k] = _annotate_sources(rec[_k], d)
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
        _stale_note = _L(
            "> ⚠️ **Part Two 非本轮产出**：云端未生成重构结果，本报告复用了上一版"
            " reconstruction；其中的命中数/题录/评分判断均不代表本轮探针。"
            "须重跑云端重构后再定稿。\n\n",
            "> ⚠️ **Part Two not produced this run**: the cloud did not generate a "
            "reconstruction, so this report reuses the previous reconstruction; its hit counts / "
            "records / score judgements do not represent this run's probes. Re-run the cloud "
            "reconstruction before finalising.\n\n")
    _emit(6, _L("重构动因", "Why Reconstruct"), _fix_negation_claims(rec.get("why"), d),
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
        _q7.append(_L("**与已有综述的差异定位（须逐篇核对）**",
                      "**Positioning against existing reviews (verify item by item)**")
                   + "\n\n" + _fmt_bullets(rec.get("differential_vs")))
    if _po_tab:
        _q7.append("**%s**\n\n" % _L("主要结局", "Primary outcomes") + _po_tab)
    if _po_candidates:
        _q7.append("**%s**\n\n" % _L("主要结局候选（待确认唯一性）", "Primary outcome candidates")
                   + (_po_cand_tab or _fmt_bullets(_po_candidates))
                   + _L("\n\n> 以上候选尚未确认唯一性：方案阶段须从中指定**唯一**主要结局，"
                        "其余降为次要结局（§12「主要结局须唯一」）。",
                        "\n\n> The candidates above have not yet been confirmed as unique: at the "
                        "protocol stage, designate **one** primary outcome and demote the rest to "
                        "secondary (§12 'primary outcome must be unique')."))
    _t2e_hint = _time_to_event_hint(rec, d)
    if _t2e_hint:
        _q7.append("> " + _t2e_hint)
    if _so_tab:
        _q7.append("**%s**\n\n" % _L("次要结局", "Secondary outcomes") + _so_tab)
    # 表格未覆盖的部分（或格式不符时的全部内容）仍以 bullet 呈现
    _rest = _labeled_groups([
        (_L("主要结局", "Primary outcomes"), None if _po_tab else _po_first),
        (_L("次要结局", "Secondary outcomes"), None if _so_tab else _so),
    ])
    if _rest:
        _q7.append(_rest)
    # 2026-11-20 云端实跑发现：重构文本可能引入原题没有的疾病/人群词。
    # 只提示、不改写，避免把幻觉当成既定事实静默交付。
    _entity_bad = _entity_consistency_warnings(rec, d)
    if _entity_bad:
        _q7.append(_L("> ⚠️ 实体一致性提示：重构文本出现原题/PICOS 未给出的疾病实体「%s」；"
                      "须逐句核对并删除无依据的病种替换，不得据此定稿。",
                      "> ⚠️ Entity-consistency warning: the reconstruction mentions a "
                      "disease entity \"%s\" not present in the original topic/PICOS; "
                      "check each sentence and remove unsupported disease substitutions "
                      "before finalising.") % "」, 「".join(_entity_bad))
    if _q7:
        out.append(_sub(7, _L("重构后的研究问题与结局", "Reconstructed Question & Outcomes"),
                        "\n\n".join(_q7)))
    # NMA 守卫：推荐网络 Meta 却没写一致性检验/排序 → 显式补必备分析项，
    # 避免报告给出「做 NMA」但分析策略仍是 pairwise 的空心建议。
    _mt = rec.get("meta_type")
    _mt = _mt if isinstance(_mt, dict) else ({"recommended": _mt} if isinstance(_mt, str) else {})
    _rec_type = str(_mt.get("recommended") or "").lower()
    # 2026-12-11：§8 联动裁剪——analysis/subgroups 只留与 §7 推荐类型/结局对齐、
    # 且非 ruled_out 类型手段、非重复 PICOS 缺项的条目。守卫基于裁剪后的文本判断。
    _s8_sub, _s8_an = _prune_section8_items(rec)
    _an = " ".join(str(x) for x in _s8_an).lower()
    _notes = []
    if "nma" in _rec_type or "网络" in _rec_type:
        if not any(k in _an for k in ("node-split", "design-by-treatment", "sucra",
                                      "p-score", "一致性", "排序", "间接比较")):
            _notes.append(_L("NMA 必备分析项：一致性检验（node-splitting / "
                             "design-by-treatment interaction）、排序（SUCRA / P-score）、"
                             "多臂研究处理与传递性假设；仅写 pairwise 的合并与亚组不足以"
                             "支撑网络 Meta。",
                             "NMA essentials: consistency checks (node-splitting / "
                             "design-by-treatment interaction), ranking (SUCRA / "
                             "P-score), multi-arm handling and transitivity assumptions; "
                             "pairwise-only pooling and subgroups are insufficient."))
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
    _emit(8, _L("差异化设计与分析策略", "Differentiation Design & Analysis"),
          _labeled_groups([
              (_L("预设亚组（增量核心）", "Pre-specified subgroups (core increment)"), _s8_sub),
              (_L("分析要点", "Analysis considerations"), _s8_an),
          ]), note=" ".join(_notes) if _notes else None)
    _emit(9, _L("预期评分影响", "Expected Score Impact"), _score_impact_body(rec, d))
    _emit(10, _L("风险与注意事项", "Caveats & Risks"), rec.get("caveats"))
    return out


def _part(num, title):
    """Render a Part header (h2)."""
    return f"\n---\n\n## {_L('第 %d 部分' % num, 'Part %d' % num)} · {title}"


def _sub(num, title, body):
    """Render a numbered subsection (h3)."""
    return f"\n\n### {num}. {title}\n\n{body}"


# 2026-12-12：报告骨架标题双语单语化。
# 旧版所有 Part/§标题硬编码为「中文（English）」并列——英文模式下骨架仍是中文，
# 中文模式下又多了不必要的英文。现按语言取单语标题：zh 纯中文、en 纯英文。
def _report_lang(lang=None, d=None):
    """语言来源优先级：显式参数 > d["lang"] > d.meta.lang > 默认 zh。"""
    if lang in ("zh", "en"):
        return lang
    d = d or {}
    v = d.get("lang")
    if v in ("zh", "en"):
        return v
    meta = d.get("meta") or {}
    if isinstance(meta, dict):
        mv = meta.get("lang")
        if mv in ("zh", "zh-CN", "zh-cn"):
            return "zh"
        if mv in ("en", "en-US", "en-us"):
            return "en"
    return "zh"


def _t(zh, en, lang):
    """按语言取单语标题（zh 中文 / en 英文）。"""
    return zh if lang == "zh" else en


# 正文各 body 函数共享的当前语言（由 build_markdown/build_html 在入口设置）。
# 这样不必给十几个固定标签函数逐一加 lang 参数，也能保持单语输出。
# ⚠ 必须用 threading.local 而非模块级字符串：server.py 每次深入评估都起独立
# 线程跑 _run_full_report，若用全局变量，中文/英文两个并发请求会互相覆盖语言
# （A 设 en、B 设 zh，A 可能渲染出中文骨架）。threading.local 保证线程隔离。
_TL = threading.local()


def _cur_lang():
    """当前线程的渲染语言（默认 zh）。"""
    return getattr(_TL, "lang", "zh")


def _set_cur_lang(lang):
    _TL.lang = lang


def _L(zh, en):
    """按当前渲染语言取单语标签（zh 中文 / en 英文）。"""
    return _t(zh, en, _cur_lang())


def _meta_type_body(d):
    """§3 分析类型与依据（含选型决策树）。"""
    _rec_mt = ((d.get("reconstruction") or {}).get("meta_type")
               if isinstance(d.get("reconstruction"), dict) else None)
    _rec_type = (_rec_mt.get("recommended") if isinstance(_rec_mt, dict)
                 else (_rec_mt if isinstance(_rec_mt, str) else ""))
    _diff_note = ""
    if str(_rec_type or "").strip() and str(_rec_type).split("（")[0].strip() not in str(d.get("meta_type") or ""):
        _diff_note = (_L("\n\n> §11 为**原题**按 PICOS 推得的类型；§7 的「Meta 类型判定」是"
                           "**重构后**建议类型。两者不同属预期结果，按 §7 的新 PICOS 重跑后再定稿。",
                           "\n\n> §11 is the type derived from the **original** question via PICOS; "
                           "§7 'Meta type determination' is the **reconstructed** recommendation. "
                           "A difference is expected; finalize after re-running with the §7 PICOS."))
    return (f"**{_L('类型', 'Type')}**: {d.get('meta_type', '—')}\n\n"
            f"{d.get('meta_type_rationale', '')}"
            "\n\n**" + _L("选型决策树", "Decision tree") + "**: " + _L(
                "pairwise（2 臂，OR/RR/MD）→ NMA（≥3 臂，排序与间接比较）→ IPD-MA"
                "（需个体数据，时间-to-事件分层）。R2 守卫：≥3 干预臂不得选 pairwise。",
                "pairwise (2 arms, OR/RR/MD) → NMA (≥3 arms, ranking & indirect comparison) → "
                "IPD-MA (requires individual data, time-to-event stratification). "
                "R2 guard: ≥3 intervention arms must not use pairwise.") + _diff_note)


def _outcomes_body(d):
    """§12 主要结局与效应量（含 R5 映射守卫）。

    2026-11-19：assess() 不产出 outcomes 时按 PICOS 的 O 推「结局→数据类型→
    效应量」表（_derive_outcomes），并在表下注明来源；旧版此节只有一行「—」。
    """
    items = d.get("outcomes")
    if isinstance(items, list) and items and isinstance(items[0], dict):
        rows = [[str(x.get("name") or "—"), str(x.get("role") or "—"),
                 str(x.get("measure") or "—")] for x in items]
        body = _md_table([_L("结局", "Outcome"), _L("定位", "Role"),
                          _L("效应量", "Effect measure")], rows)
        if d.get("outcomes_derived"):
            body += ("\n\n> " + _L("上表由 PICOS 的 O 维度按数据类型推得（第一个结局作主要结局），"
                                   "方案阶段须确认具体量表与时间点。",
                                   "The table above is derived from the PICOS O dimension by data "
                                   "type (the first outcome is the primary outcome); confirm the "
                                   "specific scale and timepoint at the protocol stage."))
    else:
        body = _fmt_bullets(items) if items else _L(
            "未提供（PICOS 的 O 维度为空，无法给出结局）",
            "Not provided (PICOS O dimension is empty; cannot derive outcomes)")
    # 2026-12-10 精简：原句带内部规则名「R5 守卫」与重复约束（主要结局唯一/次要不得
    # 喧宾夺主在 §7 与方案阶段已述），改为一行纯映射说明，读者可直接用。
    return (body +
            "\n\n" + _L("结局 ↔ 效应量：二分类 → OR/RR；时间-to-事件 → HR；连续变量 → MD/SMD。",
                        "Outcome ↔ effect measure: dichotomous → OR/RR; time-to-event → HR; "
                        "continuous → MD/SMD."))


def _subgroups_body(d):
    """§12 预设亚组与敏感性（含异质性阈值预设）。"""
    body = (f"{_L('亚组', 'Subgroups')}: {_fmt_list(d.get('subgroups'))}\n\n"
            f"{_L('敏感性分析', 'Sensitivity')}: {_fmt_list(d.get('sensitivity'))}")
    if d.get("subgroups_derived") or d.get("sensitivity_derived"):
        body += ("\n\n> " + _L(
            "上列亚组/敏感性分析为按 PICOS 与常规做法给出的预案，方案阶段须按实际纳入研究裁剪并写明每个亚组的临床理由。",
            "The subgroup/sensitivity analyses above are a plan based on PICOS and standard "
            "practice; trim them at the protocol stage to the studies actually included and "
            "state the clinical rationale for each subgroup."))
    return (body +
            "\n\n" + _L("**异质性阈值预设**: I²>50% 或 Cochran Q p<0.10 → 触发亚组分析/元回归；"
                        "预设亚组 ≥3 个（trap #4），每个亚组须带临床理由。",
                        "**Heterogeneity thresholds**: I²>50% or Cochran Q p<0.10 → trigger "
                        "subgroup analysis / meta-regression; ≥3 pre-specified subgroups "
                        "(trap #4), each with a clinical rationale."))


def _verdict_summary_body(d, verdict, total, total_max, lang="zh"):
    """§1 结论摘要：一句话说清「能不能过」、为什么、以及出路。

    2026-11-02 结构再梳理：报告开头原先只有 header 里一行 verdict，读者要翻到
    §4 才知道为什么。现把「裁决 + 原因 + 缺口证据 + 出路」压成 4 行放在最前。
    2026-12-12：行首标签按语言单语化（zh 不列英文标签，en 用英文标签）。
    """
    s = d.get("scores") or {}
    _lbl = lambda zh, en: _t(zh, en, lang)
    lines = [f"**{_lbl('裁决', 'Verdict')}**: **{verdict_label(verdict)}** — "
             f"{_lbl('总分', 'Total')} **{total}/{total_max}**"]
    note = d.get("verdict_note")
    if not note and isinstance(verdict, str) and verdict.startswith("veto:"):
        dim = verdict.split(":", 1)[1]
        _dn = VETO_DIM_ZH.get(dim, dim) if _cur_lang() == "zh" else VETO_DIM_EN.get(dim, dim)
        note = _L(f"「{_dn}」仅 {s.get(dim, '—')}/5，触发一票否决；"
                  "指原题不能直接推进，非本方向不可做",
                  f"\"{_dn}\" is only {s.get(dim, '—')}/5, triggering a veto; the "
                  "original topic cannot proceed as-is, but the direction itself is not "
                  "ruled out")
    elif not note and isinstance(verdict, str) and verdict.startswith("reconstruct:"):
        dim = verdict.split(":", 1)[1]
        _dn = VETO_DIM_ZH.get(dim, dim) if _cur_lang() == "zh" else VETO_DIM_EN.get(dim, dim)
        note = _L(f"「{_dn}」{s.get(dim, '—')}/5：同类 SR 已饱和，"
                  "但原始研究充足；原题须按 §7/§8 收窄或换结局后重评，不表示本方向不能做",
                  f"\"{_dn}\" is {s.get(dim, '—')}/5: same-topic SRs are saturated "
                  "but primary studies are sufficient; narrow the original topic or change "
                  "the outcome per §7/§8 and re-assess — this does not rule out the "
                  "direction")
    # A（语义澄清）：云端旧包仍可能给出 veto:novelty 且 note 写「一票否决」；
    # 本地渲染补一句，明确它指原题须重构，而非本方向不能做。C（条件降级）仍需云端 v15。
    _semantic_add = ""
    if (isinstance(verdict, str) and verdict.startswith("veto:novelty")
            and s.get("novelty") == 2):
        _semantic_add = _L("（指原题须按 §7/§8 收窄或换结局后重评，非本方向不能做）",
                           "(means the original question needs narrowing per §7/§8 or an "
                           "outcome change before re-assessment, not that this direction is "
                           "infeasible)")
    if note:
        lines.append(f"**{_lbl('原因', 'Reason')}**: {note}{_semantic_add}")
    gap = d.get("gap") or {}
    # 2026-11-18：§4 已用「口径对照表」给出全部宽/窄口径计数与判定依据，
    # §1 只留一句结论，避免同一批数字在摘要与正文各写一遍（用户要求不重复）。
    _gap_lbl = _lbl("缺口证据", "Gap evidence")
    if gap.get("label"):
        lines.append(f"**{_gap_lbl}**: {gap['label']}"
                     f"{_t('（判定依据见 §4 口径对照表）', ' (see §4 evidence table)', lang)}")
    elif gap.get("summary"):
        lines.append(f"**{_gap_lbl}**: {gap['summary']}")
    _path_lbl = _lbl("出路", "Path forward")
    if d.get("reconstruction"):
        lines.append(f"**{_path_lbl}**: "
                     f"{_t('重构方向见 §7/§8；§5 仅列待核对的增量切口。', 'See §7/§8 for refinement; §5 lists incremental angles to verify.', lang)}")
    else:
        lines.append(f"**{_path_lbl}**: "
                     f"{_t('按 §14 建议后续步骤推进。', 'Follow the next actions in §14.', lang)}")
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
            return _L("未取到", "not retrieved")
        m = re.search(r"(\d+)\s*项", t) or re.search(r"(\d+)", t)
        return (_L("%s 已注册方案", "%s registered protocols") % m.group(1)) if m else t
    if layer == "cochrane":
        m = re.search(r"(\d+)", t)
        return (_L("%s 系统评价", "%s reviews") % m.group(1)) if m else t
    if layer == "pubmed":
        m = re.search(r"(\d+)\s*篇", t)
        return ("%s SR/MA" % m.group(1)) if m else t
    if layer == "non_english":
        return re.split(r"[（(]", t)[0].strip() or t
    return t


def _dedup_gap_body(dedup, gap, sources=None):
    """§4 查重与真实缺口证据（dedup 表 + 缺口探针 + 增量声明）。

    2026-11-02 结构再梳理：原 §7 查重表与 §8 缺口证据是两节，内容相邻且互相引用
    （查重表说「已饱和信号」、缺口证据说「已饱和」），现合并为一节。
    """
    # gap 结构化字段缺失但 dedup 叙述已记录真实探针数时，避免「未提供」与
    # 上方 dedup 表的真实数字自相矛盾（v3 实测：表里有 3965/15/254，gap 段
    # 却写「未提供 — 将运行探针」）。改为显式提示补跑 judge_gap。
    _gap_txt = _gap_evidence_body(gap)
    if not gap and re.search(r"\d+\s*篇|\d+\s*项|真实检索|real hits", str(dedup)):
        _gap_txt = _L("⚠️ 上方查重叙述已记录探针命中数，但缺少结构化 `gap` 判定"
                      "（须由 `topic_assess.judge_gap()` 产出 verdict / broad_n）。"
                      "本段不重复叙述里的数字，也不宣称探针缺失——请补跑 gap 判定。",
                      "⚠️ The dedup narrative above records probe hit counts, but the "
                      "structured `gap` verdict is missing (must be produced by "
                      "`topic_assess.judge_gap()` as verdict / broad_n). This section does "
                      "not repeat the numbers in the narrative, nor claim the probe is "
                      "absent — please re-run the gap judgement.")
    _sd = {"sources": sources} if isinstance(sources, dict) and sources else {}
    _rows4 = [
        ["PROSPERO", _dedup_cell(dedup.get("prospero", ""), "prospero")],
        ["Cochrane", _dedup_cell(dedup.get("cochrane", ""), "cochrane")],
        [_L("PubMed (近5年)", "PubMed (last 5y)"),
         _dedup_cell(dedup.get("pubmed", ""), "pubmed")],
        [_L("非英文库", "Non-English"), _dedup_cell(dedup.get("non_english", ""), "non_english")],
    ]
    if _sd:
        # 2026-12-11：逐行标出该数字实际来自哪个源（本表 PubMed 行是 Europe PMC
        # 宽松口径计数；严格口径见 §6 证据底座与 §2 评分）。
        # 本表 PubMed 行显示的是判定用的严格口径数（与评分同源），故标 pubmed_strict。
        _map = {"PROSPERO": "prospero", "Cochrane": "cochrane",
                _L("PubMed (近5年)", "PubMed (last 5y)"): "pubmed_strict"}
        _rows4 = [r + [_source_cell(_sd, _map.get(r[0], "")) or "—"]
                  for r in _rows4]
        _head4 = [_L("层级", "Layer"), _L("结果", "Result"), _L("数据源", "Source")]
    else:
        _head4 = [_L("层级", "Layer"), _L("结果", "Result")]
    lines = [
        _md_table(_head4, _rows4),
        f"\n\n{_L('近重复', 'Near-duplicate')}: **{dedup.get('near_duplicate', '')}**",
        f"\n\n**{_L('增量', 'Increment')}**: {dedup.get('increment', '')}",
        "\n\n" + _gap_txt,
        _sources_footnote(_sd),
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
        return _L("连续变量 → MD（若为至事件时间则 HR）",
                  "Continuous → MD (HR if time-to-event)")
    if re.search(r"复合终点|composite", t):
        return _L("复合终点 → 二分（RR/OR）；取首次事件时用 HR",
                  "Composite endpoint → binary (RR/OR); HR for first event")
    if re.search(r"死亡|生存|至事件|mortality|survival|death|住院|hospitali", t):
        return _L("时间-事件 → HR", "Time-to-event → HR")
    if re.search(r"率|比例|人数|缓解|应答|有效|发生|proportion|rate|response|incidence|remission", t):
        return _L("二分类 → RR 或 OR", "Binary → RR or OR")
    if re.search(r"评分|量表|强度|均值|score|scale|intensity|vas|mean", t):
        return _L("连续变量 → MD 或 SMD", "Continuous → MD or SMD")
    return _L("按数据类型定：二分类 RR/OR；连续 MD/SMD；至事件 HR",
              "By data type: binary RR/OR; continuous MD/SMD; time-to-event HR")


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
                    "role": _L("主要结局", "Primary outcome") if i == 0
                            else _L("次要结局", "Secondary outcome"),
                    "measure": _measure_for(name)})
    return out


def _derive_subgroups(pico):
    """从 PICOS 推 3 个预设亚组（各带临床理由），供方案阶段确认。"""
    p = str((pico or {}).get("P") or "").strip() or _L("目标人群", "target population")
    i = str((pico or {}).get("I") or "").strip() or _L("干预", "intervention")
    c = str((pico or {}).get("C") or "").strip() or _L("对照", "comparator")
    return [
        _L("剂量/给药方案（%s）—— 剂量-效应关系常非线性，合并前须检验剂量趋势",
           "Dose / regimen (%s) — dose-response is often non-linear; test the dose "
           "trend before pooling") % i,
        _L("对照类型（%s）—— 安慰剂对照与活性对照的效应量不可直接合并，须分层",
           "Comparator type (%s) — placebo- and active-controlled effect sizes must "
           "not be pooled together; stratify") % c,
        _L("人群基线严重度（%s）—— 基线越重绝对效应越大，影响结论外推范围",
           "Baseline severity (%s) — more severe baselines yield larger absolute "
           "effects and affect generalisability") % p,
    ]


def _derive_sensitivity():
    """常规敏感性分析预案（方案阶段按实际数据裁剪）。"""
    return [
        _L("留一法（leave-one-out）：逐一剔除单项研究，检验结论是否由单一研究主导",
           "Leave-one-out: remove each study in turn to test whether the conclusion "
           "is driven by a single study"),
        _L("固定效应 vs 随机效应模型互换：检验模型选择对合并效应量的影响",
           "Fixed- vs random-effects model swap: test the impact of model choice on "
           "the pooled effect"),
        _L("剔除高偏倚风险研究（RoB 2 为 high）后重跑",
           "Re-run after excluding studies at high risk of bias (RoB 2 high)"),
        _L("剔除样本量过小或单中心研究后重跑",
           "Re-run after excluding very small or single-centre studies"),
    ]


def _derive_risks(d):
    """按真实评分/探针结果给风险（只用已有数字，不编）。"""
    s = d.get("scores") or {}
    gap = d.get("gap") or {}
    out = []
    if isinstance(s.get("data"), int) and s["data"] <= 3:
        out.append(_L("数据可得性 %s/5：可纳入原始研究偏少，合并效应量置信区间可能过宽，"
                      "结论稳健性须谨慎表述",
                      "Data availability %s/5: few eligible primary studies; pooled CIs "
                      "may be wide — state conclusions cautiously") % s["data"])
    if gap.get("verdict") in ("caution", "saturated"):
        out.append(_L("已有 %s 篇同类 SR/MA：增量不清晰会被判近重复，须在人群/干预/结局层面"
                      "给出可核对的差异",
                      "%s same-topic SR/MAs already exist: an unclear increment risks a "
                      "near-duplicate judgement — specify verifiable differences at the "
                      "population/intervention/outcome level")
                   % _dash(gap.get("broad_n")))
    if (d.get("evidence_tags") or {}).get("clinical") != "llm":
        out.append(_L("临床价值为判断项（非大模型/人工确认），选题必要性须由临床方复核",
                      "Clinical value is a judgement item (not LLM/human-confirmed); "
                      "necessity must be reviewed by clinicians"))
    if not out:
        out.append(_L("暂无由评分/探针直接推出的风险；方案阶段须补做偏倚风险评估",
                      "No risk directly derivable from scores/probes; risk-of-bias "
                      "assessment must be added at the protocol stage"))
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
        acts.append(_L("在 PROSPERO 预注册本方案（须在数据提取前完成，AMSTAR-2 要求）",
                      "Pre-register this protocol in PROSPERO (before data extraction, "
                      "required by AMSTAR-2)"))
    else:
        acts.append(_L("核对 PROSPERO 已匹配的 %s 项注册方案，写明本题与它们的差异后再注册",
                      "Review the %s matching PROSPERO protocols and state how this "
                      "topic differs before registering")
                   % pros.get("hit_count"))
    # 2026-11-20：与 §13 表格同源——补正后的 PRISMA #9/#11 必须同时进入
    # §14 待办，不能只在表里出现而下一步漏掉（实测两份报告都漏 #11）。
    pending = [p for p in _compliance_prisma_items(comp)
               if str(p.get("status") or "").lower() in ("gap", "pending", "plan")]
    pending += [a for a in (comp.get("amstar2") or [])
                if str(a.get("status") or "").lower() in ("gap", "pending", "plan")]
    if pending:
        # 2026-12-10 精简：原另有「方案阶段复检合规项：同一批 pending」一条，
        # 与这里逐字重复。合并为一条——在选题阶段补齐、方案阶段复检，语义完整且不重复。
        acts.append(_L("补齐合规预检待办项（方案阶段复检）：%s",
                      "Complete pending compliance pre-check items (recheck at protocol "
                      "stage): %s")
                   % _L("、", ", ").join(_compliance_item_label(p) for p in pending))
    # 2026-11-20：已有题录（d.existing_reviews 或 dedup_layers 的 works）即须逐篇核对，
    # 不再只在 gap=caution/saturated 时才写这条动作（布洛芬类 gap=real_gap 报告此前漏掉）。
    _has_reviews = bool(d.get("existing_reviews")) or any(
        lyr.get("works") for lyr in _dedup_layer_nodes(d))
    if gap.get("verdict") in ("caution", "saturated") or _has_reviews:
        acts.append(_L("按 §5 列出的已有同类 SR/MA 逐篇核对，写明本题相对它们的增量",
                      "Check each same-topic SR/MA listed in §5 and state this topic\'s "
                      "increment over them"))
    missing = d.get("missing_dimensions") or d.get("missing") or []
    if missing:
        acts.append(_L("补齐 PICOS 缺失维度：%s",
                      "Complete missing PICOS elements: %s")
                   % _L("、", ", ").join(missing))
    # veto 时先说清「先补哪一维」，否则后续动作都无从推进
    verdict = str(d.get("verdict_raw") or d.get("verdict") or "")
    if verdict.startswith("reconstruct:"):
        # 2026-11-20 用户裁定 A+C：饱和但原始研究充足 → 不是「补强分数」，
        # 而是原题须收窄重构后重评；措辞不得让读者以为本方向不能做。
        acts.insert(0, _L("原题按 §7/§8 收窄人群或换结局后重评：新颖性 2 由同类 SR 饱和触发，"
                          "但原始研究充足、方法学成熟；不表示本方向不能做",
                          "Narrow the original population or change the outcome per "
                          "§7/§8, then re-assess: novelty=2 stems from saturated "
                          "same-topic SRs, while primary studies are plentiful and "
                          "methods are mature — the direction is not ruled out"))
    elif verdict.startswith("veto:"):
        _dim = verdict.split(":", 1)[1]
        _dm = VETO_DIM_ZH if _cur_lang() == "zh" else VETO_DIM_EN
        _dn = _dm.get(_dim, _dim)
        acts.insert(0, _L("原题须先修正「%s」维度（%s）后再推进：一票否决指原题不能直接做，"
                          "非本方向不可做",
                          "Fix the \"%s\" dimension (%s) before proceeding: a veto means "
                          "the original topic cannot proceed as-is, not that the "
                          "direction is ruled out")
                       % (_dn, (d.get("scores") or {}).get(_dim, "—")))
    # 2026-11-20：PRISMA 编号补正（#9=资料收集过程），并从实际待办派生文案。
    # 2026-12-10 精简：pending 非空时已在上面那条一并写了「方案阶段复检」，
    # 这里不再重复追加；仅当 pending 为空时给一条通用复检提醒（防待办列表完全空白）。
    if not pending:
        acts.append(_L("方案阶段按 PRISMA 2020 / AMSTAR-2 复检合规项（重点 #5 纳入排除标准、"
                      "#9 资料收集过程）",
                      "Recheck compliance items against PRISMA 2020 / AMSTAR-2 at the "
                      "protocol stage (focus: #5 eligibility criteria, #9 data "
                      "collection process)"))
    acts.append(_L("增量确认后运行 A2 系统检索（PubMed / Europe PMC / Cochrane），导出题录供筛选",
                  "After confirming the increment, run the A2 systematic search "
                  "(PubMed / Europe PMC / Cochrane) and export records for screening"))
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

_PRISMA_ITEM_EN = {
    "1": "Title",
    "2": "Structured summary",
    "3": "Rationale",
    "4": "Objectives",
    "5": "Eligibility criteria",
    "6": "Information sources",
    "7": "Search strategy",
    "8": "Selection process",
    "9": "Data collection process",
    "10": "Data items",
    "11": "Study risk of bias assessment",
    "12": "Effect measures",
    "13": "Synthesis methods",
    "14": "Study selection",
    "15": "Study characteristics",
    "16": "Risk of bias in studies",
    "17": "Results of individual studies",
    "18": "Results of syntheses",
    "19": "Reporting biases",
    "20": "Certainty of evidence",
    "21": "Discussion",
    "22": "Limitations",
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

_AMSTAR_DOMAIN_EN = {
    "protocol": "Protocol registered in advance",
    "search": "Adequate literature search",
    "excluded_studies": "Justification of excluded studies",
    "risk_of_bias": "Risk of bias assessment",
    "meta_method": "Appropriate meta-analytical methods",
    "publication_bias": "Publication bias assessed",
    "conflict": "Conflict of interest",
}


def _prisma_item_map():
    return _PRISMA_ITEM_ZH if _cur_lang() == "zh" else _PRISMA_ITEM_EN


def _amstar_domain_map():
    return _AMSTAR_DOMAIN_ZH if _cur_lang() == "zh" else _AMSTAR_DOMAIN_EN


def _compliance_item_label(item):
    """合规条目的人类可读名（PRISMA #9 输出「PRISMA #9 资料收集过程」）。"""
    if "item" in (item or {}):
        num = str(item.get("item") or "?")
        return "PRISMA #%s %s" % (num, _prisma_item_map().get(num, ""))
    dom = str((item or {}).get("domain") or "?")
    return "AMSTAR-2 %s" % _amstar_domain_map().get(dom, dom)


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
        parts = [_L("实际检索式（本次探针回显）",
                    "Actual search queries (echoed from this run\'s probes)")]
        parts += ["%s：%s" % (src, _clip_text(q, 160)) for src, q in real]
        parts.append(_L("结局 O 不进检索式（自由词噪声大）；研究设计 S 由出版类型过滤覆盖",
                        "Outcome O is not in the search (free-text noise); "
                        "study design S is covered by publication-type filters"))
        return "；".join(parts) + "。"
    p = str((pico or {}).get("P") or "").strip()
    i = str((pico or {}).get("I") or "").strip()
    c = str((pico or {}).get("C") or "").strip()
    s = str((pico or {}).get("S") or "").strip()
    if not (p or i):
        return ""
    parts = [_L("查重（NCBI PubMed / Cochrane 主口径，Europe PMC 交叉校验；近 5 年 SR/MA）："
                "主题字段限定",
                "Dedup (NCBI PubMed / Cochrane primary, Europe PMC cross-check; "
                "last 5y SR/MA): subject-field limit")
             + (" AND (%s)" % i if i else "")
             + (" AND (%s)" % c if c else "")]
    parts.append(_L("原始研究可得性（Europe PMC RCT）：(%s 的核心词) AND (%s 的核心词)",
                    "Raw study availability (Europe PMC RCT): (%s core terms) AND (%s core terms)")
                 % (p or _L("主题", "subject"), i or _L("主题", "subject")))
    parts.append(_L("PROSPERO 注册核查：主题", "PROSPERO registry check: subject")
                 + (" AND (%s)" % i if i else "")
                 + (" AND (%s)" % c if c else "")
                 + _L("（全文 AND）", " (full-text AND)"))
    parts.append(_L("结局 O 不进检索式（自由词噪声大）；研究设计 S 由出版类型过滤覆盖",
                    "Outcome O is not in the search (free-text noise); "
                    "study design S is covered by publication-type filters")
                 + ((_L("（原题：%s）", " (original topic: %s)") % s) if s else ""))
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
            d["meta_type"] = _L("pairwise（%s vs %s）", "pairwise (%s vs %s)") % (i, c)
            d.setdefault("meta_type_rationale",
                         _L("由 PICOS 推出：单一干预对单一对照 → 两组直接比较（pairwise）；"
                            "若后续纳入 ≥3 个干预臂，须改用 NMA。",
                            "Derived from PICOS: single intervention vs single comparator → two-arm "
                            "direct comparison (pairwise); if ≥3 intervention arms are included "
                            "later, switch to NMA."))
        else:
            d["meta_type"] = _L(
                "pairwise（默认；PICOS 未给出对照，无法判定臂数）",
                "pairwise (default; no comparator given in PICOS, number of arms cannot be determined)")

    # ---- §11 检索策略 / 背景 ----
    if not str(d.get("search_strategy") or "").strip():
        d["search_strategy"] = _search_strategy_from_picos(pico, d) or _L(
            "未提供（PICOS 缺 P/I，无法生成检索式）",
            "not provided (PICOS lacks P/I, cannot generate a search query)")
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
        return _L("未提供 — 缺口判定需先跑去重探针（Cochrane / PubMed / PROSPERO）。",
                  "Not provided — run the dedup probe (Cochrane / PubMed / PROSPERO) first.")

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
        _why_empty = (_L("同类 SR/MA 严格口径仅 %s 篇（<5 篇）—— 合并层面近空白、增量空间大；"
                         "已发表原始 RCT %d 篇，k 足够做 Meta，先核对合并口径（结局/时间点）是否一致。",
                         "Same-topic SR/MA strict: only %s (<5) — synthesis nearly blank, large increment "
                         "space; %d published RCTs, k sufficient for Meta; first verify synthesis caliber "
                         "(outcome/timepoint) consistency.") % (_dash(broad_n), _k))
    elif verdict == "empty" and (_k or 0) >= 2:
        _why_empty = (_L("同类 SR/MA 严格口径仅 %s 篇（<5 篇）—— 合并层面近空白；"
                         "已发表原始 RCT %d 篇，勉强够 k≥2，须先确认结局可合并。",
                         "Same-topic SR/MA strict: only %s (<5) — synthesis nearly blank; %d published "
                         "RCTs, barely k≥2; verify outcomes are poolable first.")
                      % (_dash(broad_n), _k))
    else:
        _why_empty = (_L("同类 SR/MA 严格口径仅 %s 篇（<5 篇）—— 近空白，可做，但须先确认原始研究"
                         "足够（k≥2）且结局可合并。",
                         "Same-topic SR/MA strict: only %s (<5) — nearly blank, feasible, but verify "
                         "sufficient raw studies (k≥2) and poolable outcomes first."))
    _why = {
        "real_gap": _L("同类 SR/MA 严格口径仅 %s 篇 —— 该窄方向在大类中仍欠系统综合，增量空间明确。",
                       "Same-topic SR/MA strict: only %s — this narrow direction remains under-synthesized; "
                       "increment space is clear."),
        "caution": _L("同类 SR/MA 严格口径已有 %s 篇 —— 该方向已被覆盖，合并本身不构成增量，"
                      "必须在人群/干预/结局层面给出可核对的差异。",
                      "Same-topic SR/MA strict: %s already — direction covered; pooling alone is no "
                      "increment; provide verifiable differences at population/intervention/outcome level."),
        "saturated": _L("同类 SR/MA 严格口径已达 %s 篇 —— 方向饱和，增量不显著会被判近重复。",
                        "Same-topic SR/MA strict: %s reached — direction saturated; insignificant "
                        "increment will be judged near-duplicate."),
        "empty": _why_empty,
        "unverified": _L("探针不可用，缺口未验证 —— 不得据「0 命中」推断新颖。",
                         "Probe unavailable; gap unverified — do not infer novelty from '0 hits'."),
    }.get(verdict, _L("判定依据见 §4 口径对照表。", "See §4 caliber table for the verdict basis."))
    # 2026-12-10 精简：判定值已在 §4 末尾「缺口判定」给出，此处不再重复整句，
    # 改为一句引导 + 定位细节（真实缺口数、覆盖题录），避免读者连读两遍同一判定。
    lines = [_L("**缺口定位**（判定见 §4）：", "**Gap positioning** (verdict in §4):"),
             "",
             "- " + (_why % _dash(broad_n) if "%s" in _why else _why),
             "- " + (_L("精确下限（Cochrane + PROSPERO）%s 项（PROSPERO 已折算）；"
                       "同类 SR/MA 严格口径 %s 篇"
                       "（主口径 NCBI PubMed `[pt]`+`[tiab]`，Europe PMC 作交叉校验、不参与判定；"
                       "逐层明细见 §4）。",
                       "Exact lower bound (Cochrane + PROSPERO) %s (PROSPERO converted); "
                       "same-topic SR/MA strict %s "
                       "(primary: NCBI PubMed `[pt]`+`[tiab]`; Europe PMC cross-check only; "
                       "see §4 for layer details).")
                       % (_dash(precise_n), _dash(broad_n)))]

    revs = _existing_reviews(d)
    if revs:
        rows = []
        for w in revs[:8]:
            rows.append([_clip_text(w.get("title"), 110),
                         str(w.get("year") or "—"),
                         ("Cochrane" if w.get("is_cochrane") else (w.get("source") or "PubMed"))])
        lines += ["", _L("**已有同类 SR/MA 题录（探针返回，按 P/I 关键词筛过后取前 %d 条）**",
                        "**Existing same-topic SR/MA records (probe-returned, filtered by P/I keywords, "
                        "first %d shown)**" % len(rows)), "",
                  _md_table([_L("标题", "Title"), _L("年份", "Year"), _L("来源", "Source")], rows)]
    elif broad_n:
        lines += ["", "> " + _L("探针只回传命中数、未回传题录；请按下方增量方向在 Europe PMC 逐篇核对。",
                                "Probe returned hit counts only, no records; verify each in Europe PMC "
                                "per the increment directions below.")]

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
            f"**{_L('检索策略', 'Search strategy')}**: {d.get('search_strategy', '')}\n\n"
            f"**{_L('预期纳入研究', 'Expected studies')}**: {d.get('expected_studies', '')}")


def _methods_body(d):
    """§13 方法学预案（结局 + 亚组/敏感性 + 风险）。

    2026-11-02 结构再梳理：原 §10 结局 / §11 亚组 / §12 风险三节合并；其中
    结局与亚组在 Part 2 的重构路径里还会再出现一次（重构后的版本），此处只写原题。
    """
    return (f"**{_L('主要结局与效应量', 'Outcomes & effect measures')}**:\n\n{_outcomes_body(d)}\n\n"
            f"**{_L('预设亚组与敏感性', 'Subgroups & sensitivity')}**:\n\n{_subgroups_body(d)}\n\n"
            f"**{_L('潜在风险与对策', 'Risks & mitigations')}**:\n\n{_fmt_bullets(d.get('risks'))}")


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
    _overall = f"\n**{_L('总体合规风险', 'Overall compliance risk')}**: {risk_label(comp)} — {_note}"
    if _pending:
        # 2026-12-10 精简：上表已逐条标 status=plan/gap，此处再列一遍完整清单
        # 与 §14「补齐合规预检待办项」重复。改为只报数量，具体条目见 §14。
        _overall += _L("\n\n> 另有 %d 项待方案阶段完成，逐项动作见 §14。",
                       "\n\n> Another %d items are pending for the protocol stage; see §14 "
                       "for item-by-item actions.") % len(_pending)
    return ("**" + _L("PRISMA 2020 关键条目", "PRISMA 2020 key items") + "**:\n\n"
            "| " + _L("条目", "Item") + " | " + _L("状态", "Status") + " | " + _L("说明", "Note") + " |\n|---|---|---|\n" + prisma_rows +
            "\n**" + _L("AMSTAR-2 关键领域", "AMSTAR-2 critical domains") + "**:\n\n"
            "| " + _L("领域", "Domain") + " | " + _L("状态", "Status") + " | " + _L("说明", "Note") + " |\n|---|---|---|\n" + amstar_rows +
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


def _align_one(target, src):
    """对单个含 gap/dedup 的字典做计数对齐，返回改动列表。"""
    if not isinstance(target, dict):
        return []

    def _v(key):
        m = src.get(key)
        return m.get("value") if isinstance(m, dict) else None

    co, st, pr = _v("cochrane"), _v("pubmed_strict"), _v("prospero")
    changed = []

    gap = target.get("gap")
    if isinstance(gap, dict) and gap:
        gap = dict(gap)
        if co is not None and gap.get("cochrane_hits") not in (None, co):
            changed.append("Cochrane %s→%s" % (gap.get("cochrane_hits"), co))
            gap["cochrane_hits"] = co
        if pr is not None and gap.get("pros_pero_hits") not in (None, pr):
            changed.append("PROSPERO %s→%s" % (gap.get("pros_pero_hits"), pr))
            gap["pros_pero_hits"] = pr
        if st is not None:
            _broad = st + (co or 0)
            if gap.get("broad_n") not in (None, _broad):
                changed.append(_L("SR/MA 判定口径 %s→%s",
                                  "SR/MA verdict caliber %s→%s")
                                % (gap.get("broad_n"), _broad))
                gap["broad_n"] = _broad
            elif gap.get("broad_n") is None:
                gap["broad_n"] = _broad
        target["gap"] = gap

    dd = target.get("dedup")
    if isinstance(dd, dict) and dd:
        dd = dict(dd)
        for key, val in (("cochrane", co), ("pubmed", st), ("prospero", pr)):
            cell = dd.get(key)
            if val is None or not isinstance(cell, str):
                continue
            mt = re.match(r"\s*(\d+)(.*)$", cell, re.S)
            if not mt or mt.group(1) == str(val):
                continue
            changed.append("%s %s→%s" % (key, mt.group(1), val))
            dd[key] = "%s%s" % (val, mt.group(2))
        target["dedup"] = dd
    return changed


def _align_counts_to_sources(d):
    """把 §4/§6 展示用的计数对齐到「数据源与口径」表（2026-12-11）。

    实跑发现：评分链路产出的 `dedup` 字符串（"0 Cochrane reviews"）与本轮探针
    `sources.cochrane=1` 会来自不同取数链路，同一份报告里出现「表里 0、脚注 1」。
    这里只改**展示字段**（gap.cochrane_hits / broad_n / pros_pero_hits 与 dedup
    字符串的数字前缀），不改评分本身；改过的项记入 `_src_aligned` 供表下注明。

    2026-12-11 补：gap/dedup 可能位于 `topic_analysis` / 再嵌一层
    `topic_analysis.topic_analysis`（_inner_assess 三种结构），逐层都要对齐，
    否则 prompt 拿到的仍是内层旧值（实测模型照抄写成「判定依据 0」）。
    """
    src = (d or {}).get("sources") or {}
    if not isinstance(src, dict) or not src or not isinstance(d, dict):
        return d

    changed = []
    layers = [d]
    ta = d.get("topic_analysis")
    if isinstance(ta, dict):
        layers.append(ta)
        inner = ta.get("topic_analysis")
        if isinstance(inner, dict):
            layers.append(inner)
    for t in layers:
        changed.extend(_align_one(t, src))

    if changed:
        _seen, _uniq = set(), []
        for c in changed:
            if c not in _seen:
                _seen.add(c)
                _uniq.append(c)
        d["_src_aligned"] = _uniq
    return d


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
    d = _align_counts_to_sources(d)  # 计数展示对齐「数据源与口径」表，杜绝表内自相矛盾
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
                        return _L("【严格数见 Broad N 列】",
                                  "[strict count: see the Broad N column]")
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


def build_markdown(d, lang=None, llm_config=None):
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
    _lang = _report_lang(lang, d)
    _set_cur_lang(_lang)         # 线程本地，避免并发 zh/en 串味
    d = _reconcile_judgment(d)   # 唯一标准归一化：novelty/total/verdict 不手填
    d = _lint_narratives(d)      # 叙述层清洗：分数陈述/复述数字/复述原题终点
    # 2026-12-13 集中式语言归一：英文模式下把采集时固化的中文叙述字段统一英文化。
    # 放在所有数据清洗之后、正文渲染之前，一处覆盖全部章节。fail-soft。
    if _lang == "en" and _localize_report_data is not None:
        d = _localize_report_data(d, lang="en", llm_config=llm_config)
    # 2026-12-10 口径更新：缺项已不再压分。本层兜底仅为兼容旧缓存/外部数据——
    # 若锚点里仍写「封顶」，改写为软提示；新云端版本已自带软提示则不重复追加。
    _anchors = dict(d.get("score_anchors") or {})
    _miss = d.get("missing_dimensions") or []
    if isinstance(_miss, str):
        _miss = [x.strip() for x in re.split(r"[、,，;；]", _miss) if x.strip()]
    _fea_txt = str(_anchors.get("feasibility") or "")
    if "封顶" in _fea_txt and "不扣分" not in _fea_txt:
        _fea_txt = re.sub(r"[，,]另因 PICOS 缺.*$", "", _fea_txt)
        if _miss:
            _fea_txt += (_L("，另 PICOS 缺 %s 共 %d 项仅作精度提示不扣分，补全可提升方案精度",
                            ", with %s missing from PICOS (%d items); these count only "
                            "towards precision, not scoring — completing them improves "
                            "protocol precision")
                        % (_L("、", ", ").join(str(x) for x in _miss[:5]), len(_miss)))
        else:
            # 无缺项时旧锚点的「封顶至 N 分」是完整短语，直接替换会留下
            #「不扣分至 2 分」这类病句——按逗号切分丢掉含「封顶」的分句，
            # 只留前面的主句；若整体就是封顶短语则退化为中性占位。
            _parts = [p for p in re.split(r"[，,]", _fea_txt)
                      if p.strip() and "封顶" not in p]
            _fea_txt = "，".join(_parts).strip("， ") or "方法学可行性按现有证据评估"
        _anchors["feasibility"] = _fea_txt
    scores = _score_table(d.get("scores"), _anchors)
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
    _verdict_note = (_t(" — 由评分现场推导（输入未提供 verdict 字段）",
                        " — derived from scores (no verdict field in input)", _lang)
                     if _verdict_src == "derived" else "")

    # 2026-12-10 用户裁定：删掉抬头的 Slug/Date/Path 技术元数据行（生成器内部
    # 开关值 leaking 到用户可见抬头，对读者无信息量）。path 字段保留用于渲染分派。
    # 2026-12-12：抬头标签按语言单语化（zh 不再列英文 Verdict/total）。
    parts = [
        f"# {d.get('title', 'Untitled')}\n\n"
        f"**{_t('结论', 'Verdict', _lang)}**: **{verdict_label(_verdict)}** "
        f"({_t('总分', 'Total', _lang)} {_total}/{_total_max}){_verdict_note}",
    ]

    # ---- Part 1 · 能不能过 ----
    # 2026-12-12：标题按语言取单语（zh 纯中文 / en 纯英文），不再中英并列。
    parts.append(_part(1, _t("裁决与评分", "Verdict & Scores", _lang)))
    parts.append(_sub(1, _t("结论摘要", "Executive Summary", _lang),
                      _verdict_summary_body(d, _verdict, _total, _total_max, lang=_lang)))
    parts.append(_sub(2, _t("六维评分", "Six-Dimension Scores", _lang),
                      f"{scores}\n\n" + _chart_placeholder("radar")))
    parts.append(_sub(3, _t("交叉检查（R1–R7）", "Cross-Check Rules R1–R7", _lang),
                      _cross_checks_body(d.get("cross_checks"))))
    parts.append(_sub(4, _t("查重与真实缺口证据", "Dedup & Real-Gap Evidence", _lang),
                      _dedup_gap_body(dedup, d.get("gap"), d.get("sources"))))
    # 2026-11-20 结构调整：候选方向全景表（怎么改/选哪个方向）下移 Part 2；
    # §5 只保留「判定 + 证据 + 已有题录」作为 Part 1 裁决支撑，避免与 §7/§8 的
    # 重构内容重复、以及原题口径(7篇 caution)与候选口径(1841篇 oversaturated)混排。
    parts.append(_sub(5, _t("缺口定位与已有覆盖", "Gap Positioning & Existing Coverage", _lang),
                      _gap_position_body(d, d.get("gap"))))

    # ---- Part 2 · 怎么改 ----
    # 2026-11-18 用户裁定：Part Two 全部文字判断内容由云端大模型生成（方向校验也在云端）。
    # 云端不可用 → reconstruction 为空 → **整块不渲染 Part Two**（不降级本地模板、
    # 不输出「无需重构」占位）。本地不做方向声明、不做改写。
    rec_subs = _reconstruction_subsections(d.get("reconstruction"), d)
    if rec_subs:
        parts.append(_part(2, _t("如何优化选题", "How to Improve the Topic", _lang)))
        # 2026-11-20 用户裁定：候选方向全景表 + 对比图作为 **Part 2 第一部分** 输出，
        # 置于 §6 重构动因之前——先看「有哪些候选方向、各自多拥挤」，再读重构论证。
        # 仅在有 reconstruction（即 Part 2 存在）时渲染，无候选数据则完全不出现。
        _cand_table = _candidate_landscape_table(d.get("candidate_landscape"), d.get("gap"))
        if _cand_table:
            parts.append("\n\n**" + _t("候选方向缺口全景", "Candidate Landscape", _lang) + "**\n\n"
                         + _cand_table + "\n\n" + _chart_placeholder("gapbar"))
        parts.extend(rec_subs)

    # ---- Part 3 · 依据与合规（§11–§13 均针对「原选题」，即优化前的状态）----
    parts.append(_part(3, _t("依据与合规", "Evidence & Compliance", _lang)))
    parts.append(_sub(11, _t("原选题：研究问题与分析类型",
                             "Original Topic: Research Question & Meta Type", _lang),
                      _question_body(d)))
    parts.append(_sub(12, _t("原选题：方法学预案", "Original Topic: Methodological Plan", _lang),
                      _methods_body(d)))
    parts.append(_sub(13, _t("原选题：合规预检",
                             "Original Topic: Compliance Pre-check (PRISMA 2020 / AMSTAR-2)", _lang),
                      _compliance_body(d)))
    parts.append(_sub(14, _t("建议后续步骤", "Recommended Next Actions", _lang),
                      _fmt_bullets(d.get("next_actions"))))

    # §15 governance (explicit uncovered items)
    # 2026-12-12：语言统一走 _lang（不再在此重算，避免覆盖显式参数）。
    if _GOV22_AVAILABLE:
        gov = build_gov22(d, lang=_lang)
        gov_md = render_gov22_md(gov, lang=_lang)
        parts.append(gov_md)

    # Appendix A: PROSPERO mapping (conditional)
    if pros.get("ready") or pros.get("mapping_note"):
        missing = _fmt_list(pros.get("missing")) or "none"
        parts.append(_sub("A", _t("PROSPERO 注册对照", "PROSPERO Registration Mapping", _lang),
                          f"{_t('就绪', 'Ready', _lang)}: {pros.get('ready', '—')} | "
                          f"{_t('缺失', 'Missing', _lang)}: {missing}\n\n"
                          f"{pros.get('mapping_note', '')}"))

    # 2026-11-19：一致性校正留痕属代码内部审计，不在面向用户的报告展示
    # （用户实测反馈：越看越糊涂）。数据仍在 d["_lint_warnings"] 里可供调试。

    body = "\n".join(parts)
    body += ("\n\n---\n\n*" + _L(
        "由 meta-analysis 技能生成 —— 选题评估模块。来源：PRISMA 2020 (BMJ 2021;372:n71)、"
        "AMSTAR-2 (BMJ 2017;358:j4008)、Cochrane Handbook v6.x。",
        "Generated by meta-analysis skill — topic selection module. "
        "Sources: PRISMA 2020 (BMJ 2021;372:n71), AMSTAR-2 (BMJ 2017;358:j4008), "
        "Cochrane Handbook v6.x.") + "*")
    return body


GAP_ZH = {
    "real_gap": "真实缺口（该窄方向在大类中仍欠研究）",
    "saturated": "已饱和（已有大量同类 Meta，须明确增量）",
    "caution": "需谨慎（方向已有覆盖，须差异化）",
    "unverified": "未验证",
}

GAP_EN = {
    "real_gap": "Real gap (this narrow direction remains under-studied)",
    "saturated": "Saturated (many same-topic Meta analyses; increment must be explicit)",
    "caution": "Caution (partially covered; differentiation required)",
    "unverified": "Unverified",
}


def _gap_label(verdict):
    return (GAP_ZH if _cur_lang() == "zh" else GAP_EN).get(verdict, verdict or "—")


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
    _sr_label = _L("同类 SR/MA 严格口径（判定依据）", "Same-topic SR/MA strict (basis)")
    rows = [
        [_L("Cochrane CDSR（期刊过滤）", "Cochrane CDSR (journal filter)"),
         _dash(gap.get("cochrane_hits")), _L("精确下限组成", "Exact lower bound")],
        [_L("PROSPERO 已注册方案", "PROSPERO registered protocols"),
         _dash(gap.get("pros_pero_hits")), _L("精确下限组成", "Exact lower bound")],
        [_L("精确下限小计（PROSPERO 已折算）", "Exact lower bound subtotal (PROSPERO converted)"),
         _dash(gap.get("precise_n")),
         _L("权威下限（只上调，不独立判缺口）", "Authoritative lower bound (upward only)")],
        [_sr_label, _dash(gap.get("broad_n")), "**%s**" % _L("判定依据", "Basis")],
    ]
    # 方向行：有真实探针值才渲染（无值 → 整行不出现，不留「—」）
    if _n_pm is not None:
        rows.append([_L("窄方向检索式 · PubMed SR/MA（近 5 年）（宽松全文口径，仅参考）",
                        "Narrow search · PubMed SR/MA (last 5y) (broad full-text, reference only)"),
                     _n_pm, _L("参考", "Reference")])
    if _b_pm is not None:
        rows.append([_L("宽方向检索式 · PubMed SR/MA（近 5 年）",
                        "Broad search · PubMed SR/MA (last 5y)"),
                     _b_pm, _L("参考", "Reference")])
    if _ratio is not None:
        rows.append([_L("窄/宽比", "Narrow/Broad ratio"), _ratio_str(_ratio),
                     _L("仅展示，不参与判定", "Display only, not used in verdict")])
    table = _md_table([_L("口径", "Caliber"), _L("命中数", "Hits"),
                       _L("在判定中的角色", "Role in verdict")], rows)
    # 2026-11-19：删掉阈值档位/口径定义长解释——用户实测「越解释越乱」。
    # 判定结果与真实命中数已在表格里，阈值属内部规则（且已上移云端 IP 保护）。
    notes = []
    # 2026-11-20 审计 P2：判定依据行（如 122）与 PubMed 单库 strict（如 120）
    # 不同源，读者容易误读为矛盾。补一句显式口径说明，不重复阈值解释。
    _cn = gap.get("cochrane_hits")
    if isinstance(_cn, int) and isinstance(gap.get("broad_n"), int):
        notes.append(_L("判定依据 %d = Cochrane %d + PubMed strict（两路 strict 取较大者）；"
                       "表中 PubMed 命中为单库口径，不与判定依据直接比较。",
                       "Verdict basis %d = Cochrane %d + PubMed strict (the larger of the two "
                       "strict counts); the PubMed figure in the table is a single-database "
                       "count and is not directly comparable to the verdict basis.")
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
        return _L("未提供 — Full 评估将运行实时去重探针 (Cochrane / PubMed) 补充。",
                  "Not provided — the Full assessment will run live dedup probes "
                  "(Cochrane / PubMed)")
    if gap.get("verdict") == "unverified" or gap.get("probe_used") is False:
        return _L("⚠️ 探针不可用（网络受限），缺口未验证；Full 评估将重跑去重检索。",
                  "⚠️ Probes unavailable (network restricted); gap unverified — the Full "
                  "assessment will re-run the dedup search")
    label = gap.get("label") or _gap_label(gap.get("verdict"))
    lines = [_gap_caliber_table(gap),
             "**%s**: %s %s" % (_L("缺口判定", "Gap verdict"),
                               _gap_icon(gap.get("verdict", "")), label)]
    if with_summary and gap.get("summary"):
        lines.append("- %s" % gap["summary"])
    return "\n\n".join(lines)


def _gap_section(gap):
    """Render the live real-gap evidence block for the Quick card.

    Quick 卡没有 §1 结论摘要，故保留 summary 判定理由（Full 报告 §4 不再重复）。
    """
    return ("\n## %s\n" % _L("真实缺口证据（实时探针）", "Real-Gap Evidence (Live Probe)")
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
        f"# {_L('快速评估', 'Quick Assessment')} — {d.get('title', 'Untitled')}",
        "",
        f"| {_L('维度', 'Dimension')} | {_L('评分', 'Score /5')} |",
        "|---|---|",
        f"| {_L('临床价值', 'Clinical value')} | {s.get('clinical', '—')} |",
        f"| {_L('方法学可行性', 'Methodological feasibility')} | {s.get('feasibility', '—')} |",
        f"| {_L('数据可得性', 'Data availability')} | {s.get('data', '—')} |",
        f"| {_L('新颖性', 'Novelty')} | {s.get('novelty', '—')} |",
        f"| {_L('异质性可控性', 'Heterogeneity controllability')} | {s.get('heterogeneity', '—')} |",
        f"| {_L('偏倚与可重复性', 'Bias & reproducibility')} | {s.get('reproducibility', '—')} |",
        f"| **{_L('总分', 'Total')}** | **{s.get('total', '—')}/{s.get('total_max', 30)}** |",
        "",
        f"**{_L('结论（筛查）', 'Verdict (screen)')}: {verdict_label(d.get('verdict'))}",
        _gap_section(d.get("gap")),
        "",
        f"**{_L('关键风险', 'Key risks')}**: {_fmt_list(d.get('key_risks')) or '—'}",
        "",
        "> " + _L("快速评估仅为筛查，不是最终 go/no-go 结论；任一维度 ⚠️/❌ 或判定为 hold/veto 时，"
                  "建议做 Full 完整评估。",
                  "Quick assessment is a screen, NOT a final go/no-go. Recommend Full assessment "
                  "if any dimension is ⚠️/❌ or verdict is hold/veto."),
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


# 2026-12-11：表格列宽画像（报告全局用 table-layout:fixed，默认三列各 33%，
# 「锚点/理由/角色」这类长文本列被挤成窄条）。按表头识别表型，输出百分比列表；
# 未命中的表走通用关键词权重兜底，保证总和恒为 100。
# 2026-12-13 修复：原画像 key 写成中英连写（如 "layer 层级" / "证据 evidence"），
# 拿去 `k in header` 匹配纯英文表头 "Layer" / "Evidence" 时必然 False（因为
# "layer 层级" 不是 "layer" 的子串）——英文报告的所有表头都匹配失败、退化成
# 通用兜底均分，长文本列被挤窄（用户实测）。改为：每个表头位置给一组可接受关键词
# （英文 / 中文任一命中即可），中英报告都能命中同一画像。
# 每个元素格式：(宽列..., (英文关键词, 中文关键词))，匹配时对该位置任一关键词命中即算匹配。
_COL_PROFILES = (
    ((("dimension", "维度"), ("score", "评分"), ("anchor", "锚点")), (22, 12, 66)),
    ((("dimension", "维度"), ("current", "当前"), ("expected", "预期"), ("trigger", "触发依据")),
     (15, 11, 13, 61)),
    ((("element", "要素"), ("definition", "定义"), ("search term", "检索词")), (14, 36, 50)),
    ((("evidence", "证据"), ("result", "结果"), ("settles", "决定了什么")), (24, 21, 55)),
    ((("dimension", "维度"), ("original", "原题"), ("reconstructed", "重构后"), ("rationale", "理由")),
     (13, 20, 20, 47)),
    ((("outcome", "结局"), ("timepoint", "时间点"), ("effect", "效应量")), (38, 32, 30)),
    ((("outcome", "结局"), ("role", "定位"), ("effect", "效应量")), (40, 28, 32)),
    ((("item", "项"), ("conclusion", "结论")), (22, 78)),
    ((("title", "标题"), ("year", "年份"), ("source", "来源")), (64, 12, 24)),
    ((("caliber", "口径"), ("hits", "命中数"), ("role", "角色")), (34, 14, 52)),
    ((("layer", "层级"), ("result", "结果"), ("source", "数据源")), (19, 22, 59)),
    # 状态/备注表（compliance）：Item/Domain + Status + Note，Note 为长文本列。
    ((("item", "项", "domain", "领域"), ("status", "状态"), ("note", "备注")), (16, 16, 68)),
    ((("item", "项"), ("reason", "理由", "依据")), (22, 78)),
    # 候选方向全景表——首列是 30–60 字长句，必须显著加宽；中间计数多为个位数或
    # 「—」，给窄列；「处置 disposition」是 2 字短标签。两档对应有/无 ratio 列。
    ((("candidate", "候选方向"), ("gap", "缺口"), ("broad", "同类"), ("narrow", "窄"),
      ("cochrane",), ("disposition", "处置")), (40, 10, 12, 12, 12, 14)),
    ((("candidate", "候选方向"), ("gap", "缺口"), ("broad", "同类"), ("narrow", "窄"),
      ("ratio", "窄/宽"), ("cochrane",), ("disposition", "处置")), (36, 9, 11, 11, 9, 11, 13)),
)
_WIDE_HINT = ("理由", "依据", "说明", "锚点", "定义", "检索词", "角色",
              "结论", "结果", "内容", "方向", "detail", "reason", "description",
              "note", "rationale", "anchor", "definition", "search term")
_NARROW_HINT = ("分", "评分", "命中数", "年份", "score", "hits", "year", "id",
                "status", "状态", "broad", "narrow", "cochrane")


def _colgroup_for(headers):
    """给 Markdown 表头匹配列宽比例；返回 [pct, ...] 或 []（不输出 colgroup）。

    画像按「表头位置」匹配：每个位置是 (英文关键词, 中文关键词...) 一组，任一
    命中即可。这样中英两种表头都命中同一画像，避免英文报告退化成均分列宽。
    """
    hs = [str(h or "").strip().lower() for h in (headers or [])]
    n = len(hs)
    if n < 2:
        return []
    for keys, widths in _COL_PROFILES:
        if len(keys) == n and all(
                any(kw in h for kw in alts) for alts, h in zip(keys, hs)):
            return list(widths)
    # 通用兜底：长文本列放大、短指标列收窄，其余均分剩余宽度。
    weights = []
    for h in hs:
        if any(k in h for k in _NARROW_HINT):
            weights.append(0.55)
        elif any(k in h for k in _WIDE_HINT):
            weights.append(1.7)
        else:
            weights.append(1.0)
    total = sum(weights)
    pct = [int(round(100.0 * w / total)) for w in weights]
    pct[-1] += 100 - sum(pct)   # 取整残差补到最后一列
    return pct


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
    图表说明以普通段落输出（语言化文本），由 build_html 按同一文本替换为 SVG；
    旧 token 形式仍作兼容兜底。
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
            if not header_seen:
                _widths = _colgroup_for(cells)
                if _widths:
                    out.append("<colgroup>" + "".join(
                        f'<col style="width:{w}%">' for w in _widths) + "</colgroup>")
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


def _enhance_report_html(rendered, d):
    """HTML 后处理（2026-12-12 全量 UI 优化 P0–P2）：只改版式与导航结构，
    不碰 build_markdown 的内容契约（测试关键词、Quick 卡、15 节正文全部保留）。

    优化项：
      P0-1 悬浮章节目录（sticky，Shadow DOM 内可用；相对滚动容器而非 fixed）
      P0-2 §1 结论摘要卡片化（裁决徽章 + 指标卡 + 下一步入口）
      P0-3 状态标记统一（emoji / ok-plan → 语义状态点）
      P1-4 表格分型（评分/证据/对照/题录各一档）
      P1-5 评分条（1–5 格，弱项高亮）
      P2-7 长章节折叠（Part 3 折叠，兼容 app.js 已有的 wb-part3 包装）
    返回 (new_body_html, toc_html)。
    """
    import html as _h

    # ---- ① 给 h1/h2/h3 加锚点 id，并收集目录 ----
    toc = []
    _counter = [0]

    def _h_anchor(m):
        tag, inner = m.group(1), m.group(2)
        plain = re.sub(r"<[^>]+>", "", inner)
        plain = _h.unescape(plain).strip()
        _counter[0] += 1
        hid = "sec-%d" % _counter[0]
        if tag == "2":
            toc.append((hid, plain, 2))
        elif tag == "3":
            toc.append((hid, plain, 3))
        return f'<h{tag} id="{hid}">{inner}</h{tag}>'

    rendered = re.sub(r"<h([123])[^>]*>(.*?)</h\1>", _h_anchor, rendered, flags=re.S)

    # ---- ② 目录 HTML（sticky 侧栏）----
    toc_html = ""
    if toc:
        links = "".join(
            f'<a class="toc-lv{n}" href="#{hid}">{_h.escape(t)}</a>'
            for hid, t, n in toc)
        toc_html = (f'<nav class="wb-toc"><div class="wb-toc-t">{_L("目录", "Contents")}</div>{links}</nav>')
        rendered = f'<div class="wb-report-layout">{toc_html}<div class="wb-report-main">' + rendered + "</div></div>"

    # ---- ③ §1 结论摘要卡片化 ----
    # 摘要由 _verdict_summary_body 产出四行 **加粗标签**: 值 <br>。用正则捕获这四段。
    s = d.get("scores") or {}
    verdict = str(d.get("verdict_raw") or d.get("verdict") or "")
    total = s.get("total", "—")
    total_max = s.get("total_max")
    if not isinstance(total_max, int):
        _n = len([k for k in ("clinical", "feasibility", "data", "novelty",
                              "heterogeneity", "reproducibility") if isinstance(s.get(k), int)])
        total_max = 5 * _n if _n else 30
    # 找 "**裁决**...出路..." 这段（可能落在同一个 <p> 里）
    # 2026-12-12：单语化后标签可能是纯中文或纯英文，正则须同时兼容两者。
    def _summary_card(m):
        block = m.group(0)
        def _grab(zh, en):
            mm = re.search(r"<strong>\s*(?:" + re.escape(zh) + r"|" + re.escape(en) + r")"
                           r"[^*<]*</strong>\s*[:：]?\s*(.*?)(?=<strong>|$)",
                           block, flags=re.S)
            return re.sub(r"<[^>]+>", "", mm.group(1)).strip() if mm else ""
        verdict_txt = _grab("裁决", "Verdict") or verdict_label(verdict)
        reason_txt = _grab("原因", "Reason")
        gap_txt = _grab("缺口证据", "Gap evidence")
        path_txt = _grab("出路", "Path forward") or ""
        # 徽章只留主 Label（去 "(veto:…)" 等括注），避免截断出半截括号
        badge_txt = re.split(r"[（(]", verdict_txt)[0].strip() or verdict_txt
        # 缺口只取首个括号前的短结论
        gap_short = re.split(r"[（(]", gap_txt)[0].strip() or gap_txt
        is_veto = "否决" in verdict_txt or "Veto" in verdict_txt or verdict.startswith("veto:")
        badge_cls = "wb-badge-fail" if is_veto else ("wb-badge-warn" if verdict.startswith("reconstruct:") else "wb-badge-ok")
        # 最弱维度
        dims = {k: s.get(k) for k in ("clinical", "feasibility", "data", "novelty",
                                      "heterogeneity", "reproducibility") if isinstance(s.get(k), int)}
        weak = min(dims.items(), key=lambda kv: kv[1]) if dims else ("—", "—")
        _dim_map = VETO_DIM_ZH if _cur_lang() == "zh" else VETO_DIM_EN
        weak_name = _dim_map.get(weak[0], weak[0])
        cards = (
            f'<div class="wb-kpi"><span class="wb-kpi-l">{_L("总分", "Total")}</span><span class="wb-kpi-v">{_h.escape(str(total))}<small>/{total_max}</small></span></div>'
            f'<div class="wb-kpi"><span class="wb-kpi-l">{_L("缺口", "Gap")}</span><span class="wb-kpi-v sm">{_h.escape(gap_short[:14] or "—")}</span></div>'
            f'<div class="wb-kpi"><span class="wb-kpi-l">{_L("最弱维度", "Weakest")}</span><span class="wb-kpi-v sm">{_h.escape(weak_name)} {weak[1]}/5</span></div>'
        )
        detail = f'<div class="wb-sum-reason">{_h.escape(reason_txt or _L("见 §4 口径对照表", "See §4 caliber table"))}</div>' if reason_txt else ""
        path = (f'<div class="wb-sum-path">{_L("下一步", "Next")} → {_h.escape(path_txt)}</div>') if path_txt else ""
        return (f'<div class="wb-verdict-card"><div class="wb-sum-head">'
                f'<span class="wb-badge {badge_cls}">{_h.escape(badge_txt[:24])}</span>'
                f'<span class="wb-sum-sub">{_L("六维评估结论", "Six-dimension verdict")}</span></div>'
                f'<div class="wb-kpis">{cards}</div>{detail}{path}</div>')

    # 摘要四行（裁决/原因/缺口/出路）在 md_to_html 里是四个独立 <p>，
    # 一次吃进卡片，避免卡片化后下方还留着同样的纯文本（重复）。
    rendered = re.sub(
        r'(?:<p>\s*<strong>\s*(?:裁决|Verdict|原因|Reason|缺口证据|Gap evidence|出路|Path forward).*?</p>\s*)+',
        _summary_card, rendered, count=1, flags=re.S)

    # ---- ④ 表格分型：按表头关键词给 <table> 加 class ----
    def _table_type(m):
        tbl = m.group(0)
        head = re.sub(r"<[^>]+>", "", tbl[:400]).lower()
        if ("dimension" in head or "维度" in head) and ("score" in head or "评分" in head):
            cls = "t-score"
        elif "evidence" in head or "证据" in head or "它决定了什么" in head:
            cls = "t-evidence"
        elif "caliber" in head or "口径" in head or "候选方向" in head:
            cls = "t-compare"
        elif "标题" in head and "来源" in head:
            cls = "t-biblio"
        else:
            cls = "t-generic"
        return tbl.replace("<table>", f'<table class="{cls}">', 1)

    rendered = re.sub(r"<table>.*?</table>", _table_type, rendered, flags=re.S)

    # ---- ⑤ 评分条：评分表的 "4" 单元格前插 5 格条 ----
    def _score_cell(m):
        cell = m.group(0)
        vm = re.match(r"<td>(\d)</td>", cell)
        if not vm:
            return cell
        v = int(vm.group(1))
        return f'<td class="wb-score-cell"><span class="wb-scorebar" data-v="{v}">' + \
               "".join(f'<i class="on" title="{v}/5"></i>' if i < v else '<i></i>' for i in range(5)) + \
               f'</span><b class="wb-score-n">{v}</b></td>'

    # 只在评分表（t-score）内替换，避免把其它表的单数字单元格（年份/计数）误加评分条
    def _score_table(m):
        return re.sub(r"<td>\d</td>", _score_cell, m.group(0))
    rendered = re.sub(r'<table class="t-score">.*?</table>', _score_table, rendered, flags=re.S)

    # ---- ⑥ 状态统一：emoji/ok-plan → 语义状态点 ----
    _status_map = [
        (r"✅\s*通过", '<span class="wb-st wb-st-ok">%s</span>' % _L("通过", "Pass")),
        (r"🔴\s*失败", '<span class="wb-st wb-st-fail">%s</span>' % _L("失败", "Fail")),
        (r"⚠️?\s*无法校验", '<span class="wb-st wb-st-warn">%s</span>' % _L("未校验", "Unchecked")),
    ]
    for pat, rep in _status_map:
        rendered = re.sub(pat, rep, rendered)
    # 2026-12-13：ok/plan 这类纯单词状态只在 <td> 内替换。全局替换会命中
    # class="wb-badge-ok" 里的 ok（'-' 非 \w），把徽章撕成嵌套 span，
    # 背景色丢失 → 白字压在浅紫卡片上完全看不清（用户实测截图）。
    _cell_status = [
        (r"(?<![\w])(ok)(?![\w])", '<span class="wb-st wb-st-ok">%s</span>' % _L("通过", "Pass")),
        (r"(?<![\w])(plan)(?![\w])", '<span class="wb-st wb-st-plan">%s</span>' % _L("待补", "Pending")),
    ]
    def _status_in_cell(m):
        cell = m.group(0)
        for pat, rep in _cell_status:
            cell = re.sub(pat, rep, cell)
        return cell
    rendered = re.sub(r"<td>.*?</td>", _status_in_cell, rendered, flags=re.S)
    # 2026-12-13：EN 报告兜底——把深层派生字段（搜索策略/研究类型）里二次出现的
    # 中文 PICO 占位哨兵替换为英文（内部哨兵不变，仅改渲染字符串）。
    if _cur_lang() == "en" and _localize_rendered_text is not None:
        rendered = _localize_rendered_text(rendered, lang="en")

    return rendered, toc_html


def build_html(d, lang=None, llm_config=None):
    # 2026-11-18 CTQA 修：图表与正文必须共用**同一份归一化数据**。
    # 原实现只在 build_markdown/build_quick_card 内部 reconcile，而这里给
    # 雷达图/条形图传的是原始 d —— 手填 novelty=5、gap 判定却是 oversaturated(1)
    # 时，评分表显示 1、雷达图仍画 5，自相矛盾（用户实测 sglt2_ckd.html）。
    _lang = _report_lang(lang, d)
    _set_cur_lang(_lang)         # 线程本地，避免并发 zh/en 串味
    d = _reconcile_judgment(d)
    d = _lint_narratives(d)
    # 2026-12-13 集中式语言归一（与 build_markdown 同源；翻译一次后数据已英文化，
    # 内部 build_markdown 再调用会因缓存/无中文而零成本通过）。
    if _lang == "en" and _localize_report_data is not None:
        d = _localize_report_data(d, lang="en", llm_config=llm_config)
    md = (build_markdown(d, lang=_lang, llm_config=None) if d.get("path") != "quick"
          else build_quick_card(d))
    radar = _radar_svg(d.get("scores"))
    gapbar = _gap_bar_svg(d.get("candidate_landscape"), d.get("gap"))
    rendered = md_to_html(md)
    # Replace chart notes (rendered as <p>…</p> by the converter) with real SVGs.
    # 新：语言化说明文本；旧 token 保留兼容，避免历史 md 缓存失效。
    rendered = rendered.replace("<p>" + _chart_placeholder("radar") + "</p>", radar)
    rendered = rendered.replace("<p>" + _chart_placeholder("gapbar") + "</p>", gapbar or "")
    rendered = rendered.replace("<p>RADAR_CHART_PLACEHOLDER</p>", radar)
    rendered = rendered.replace("<p>GAPBAR_CHART_PLACEHOLDER</p>", gapbar or "")
    # 2026-12-12 全量 UI 优化（P0–P2）：目录/结论卡/状态统一/表格分型/评分条。
    # 放在图表替换之后，避免占位符替换破坏锚点结构。
    rendered, _toc = _enhance_report_html(rendered, d)
    return f"""<!DOCTYPE html>
<html lang="{'en' if _lang == 'en' else 'zh-CN'}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{_html_escape(d.get('title', 'Topic Report'))}</title>
<style>
/* Purple theme + typography (2026-12-10): follows --wb-* tokens inside the workbench
   Shadow DOM, with identical hex fallbacks for standalone viewing. Style only;
   content and scoring logic are untouched. */
body {{ font-family: -apple-system, "Segoe UI", "Microsoft YaHei", sans-serif;
       max-width: 880px; margin: 1.5rem auto; padding: 0 1.2rem 2rem;
       color: var(--wb-ink, #1F2430); line-height: 1.75; font-size: 15px; }}
/* 1. Heading hierarchy: filled deep-purple bar for Parts, left border for sections */
h1 {{ font-size: 1.65rem; line-height: 1.4; margin: 0 0 1.2rem; padding-bottom: .5rem;
      border-bottom: 3px solid var(--wb-brand, #962D91); color: var(--wb-ink, #1F2430); }}
h2 {{ font-size: 1.12rem; margin: 2.2rem 0 1rem; padding: .55rem .85rem;
      color: #fff; background: var(--wb-brand-deep, #7A2474);
      border-radius: 5px; line-height: 1.5; }}
h3 {{ font-size: 1.02rem; margin: 1.6rem 0 .7rem; padding-left: .7rem;
      color: var(--wb-brand-deep, #7A2474); border-left: 3px solid var(--wb-brand, #962D91);
      line-height: 1.5; }}
h4 {{ font-size: .95rem; margin: 1.2rem 0 .5rem; color: var(--wb-sub, #5B6675); }}
/* 2. Body paragraphs: wider spacing for readability in mixed-language text */
p {{ margin: .55rem 0; }}
ul, ol {{ margin: .5rem 0 .7rem; padding-left: 1.5rem; }}
li {{ margin: .3rem 0; line-height: 1.7; }}
strong {{ color: var(--wb-ink, #1F2430); }}
/* 3. Tables: wrap long strings, roomier lines, darker header, zebra rows */
table {{ border-collapse: collapse; width: 100%; margin: .7rem 0 1rem;
         font-size: .88rem; table-layout: fixed; }}
th, td {{ border: 1px solid var(--wb-line, #E2E0ED); padding: .45rem .6rem;
          text-align: left; vertical-align: top; line-height: 1.6;
          overflow-wrap: break-word; word-break: break-word; }}
/* 2026-12-13：所有表格标题栏统一居中；正文栏统一左对齐（见下方 t-score/t-compare
   覆盖移除），消除同一报告内「有的居中有的靠左」的视觉混乱。长文本单元格左对齐更易读。 */
th {{ background: var(--wb-brand, #962D91); color: #fff; font-weight: 600; text-align: center; }}
tbody tr:nth-child(even) {{ background: var(--wb-bg-2, #F0EDF8); }}
/* 4. Blockquotes: stronger attribution and breathing room */
blockquote {{ border-left: 4px solid var(--wb-brand, #962D91); margin: .8rem 0;
              padding: .5rem .9rem; background: var(--wb-bg-2, #F0EDF8);
              color: var(--wb-sub, #5B6675); border-radius: 0 5px 5px 0; }}
/* 5. Section separators: more visible whitespace */
hr {{ border: none; border-top: 1px solid var(--wb-line, #D9C9E8); margin: 2rem 0; }}
/* 6. Charts: clear attribution, centred, no overflow.
   2026-12-12: the candidate-direction bar chart spans the full container width
   (no max-width:760 centring); titles are HTML text and wrap normally instead of
   being clipped by SVG <text>. */
svg {{ display: block; margin: .6rem auto 1rem; max-width: 100%; }}
.chart-title {{ color: var(--wb-brand-deep, #7A2474); font-size: .9rem; font-weight: 600;
                line-height: 1.6; margin: 1rem 0 .3rem; }}
code {{ background: var(--wb-bg-2, #F0EDF8); padding: .1rem .35rem; border-radius: 3px;
        font-size: .9em; }}

/* ===== 2026-12-12 full UI pass P0-P2 (standalone + workbench Shadow DOM) ===== */
/* P0-1 TOC: sticky relative to the scroll container (fixed does not know the
   viewport inside Shadow DOM, hence sticky) */
.wb-report-layout {{ display: grid; grid-template-columns: 178px minmax(0,1fr); gap: 1.6rem;
                     align-items: start; }}
.wb-report-main {{ min-width: 0; }}
.wb-toc {{ position: sticky; top: 1rem; max-height: calc(100vh - 2rem); overflow-y: auto;
           border-left: 2px solid var(--wb-line, #E2E0ED); padding: .3rem 0 .3rem .8rem;
           font-size: .8rem; line-height: 1.5; }}
.wb-toc-t {{ font-weight: 700; color: var(--wb-brand-deep, #7A2474); margin: .2rem 0 .6rem;
            letter-spacing: .02em; }}
.wb-toc a {{ display: block; color: var(--wb-sub, #5B6675); text-decoration: none;
             padding: .22rem .4rem; border-radius: 4px;
             transition: background .15s ease, color .15s ease; }}
.wb-toc a:hover {{ background: var(--wb-bg-2, #F0EDF8); color: var(--wb-brand-deep, #7A2474); }}
.wb-toc a.active {{ background: var(--wb-brand, #962D91); color: #fff; font-weight: 600; }}
/* Part 作为分组标题，小节缩进并带圆点，形成「组—项」两级排列 */
.wb-toc .toc-lv2 {{ font-weight: 700; margin-top: .6rem; padding-bottom: .25rem;
                    color: var(--wb-brand-deep, #7A2474);
                    border-bottom: 1px solid var(--wb-line, #E2E0ED); }}
.wb-toc .toc-lv3 {{ padding-left: .9rem; font-size: .76rem; position: relative; }}
.wb-toc .toc-lv3::before {{ content: "·"; position: absolute; left: .38rem;
                            color: var(--wb-brand, #962D91); font-weight: 700; }}
/* P0-2 Verdict card */
.wb-verdict-card {{ border: 1px solid var(--wb-line, #E2E0ED); border-left: 4px solid var(--wb-brand, #962D91);
                    border-radius: 8px; padding: .85rem 1rem; margin: .5rem 0 1rem;
                    background: var(--wb-bg-2, #F0EDF8); }}
.wb-sum-head {{ display: flex; align-items: center; gap: .6rem; flex-wrap: wrap; margin-bottom: .7rem; }}
.wb-badge {{ display: inline-block; padding: .3rem .85rem; border-radius: 999px;
             font-size: 1rem; font-weight: 800; color: #fff; letter-spacing: .02em;
             box-shadow: 0 1px 3px rgba(15,23,42,.14); }}
.wb-badge-fail {{ background: var(--wb-red, #C0392B); }}
.wb-badge-warn {{ background: var(--wb-orange, #D35400); }}
.wb-badge-ok {{ background: var(--wb-green, #24794B); }}
.wb-sum-sub {{ color: var(--wb-sub, #5B6675); font-size: .82rem; }}
.wb-kpis {{ display: grid; grid-template-columns: repeat(3, minmax(0,1fr)); gap: .6rem; }}
.wb-kpi {{ background: var(--card, #fff); border-radius: 6px; padding: .5rem .7rem;
           display: flex; flex-direction: column; gap: .15rem; }}
.wb-kpi-l {{ font-size: .74rem; color: var(--wb-sub, #5B6675); }}
.wb-kpi-v {{ font-size: 1.35rem; font-weight: 700; line-height: 1.2; }}
.wb-kpi-v.sm {{ font-size: .9rem; }}
.wb-kpi-v small {{ font-size: .7rem; font-weight: 400; color: var(--wb-sub, #5B6675); }}
.wb-sum-reason {{ margin-top: .7rem; font-size: .86rem; line-height: 1.65; }}
.wb-sum-path {{ margin-top: .5rem; padding-top: .5rem; border-top: 1px solid var(--wb-line, #E2E0ED);
                font-size: .86rem; }}
/* P0-3 Unified status markers */
.wb-st {{ display: inline-block; font-size: .78rem; padding: .05rem .45rem; border-radius: 10px;
          font-weight: 600; white-space: nowrap; }}
.wb-st-ok {{ background: var(--wb-green-soft, #E3F3EA); color: var(--wb-green, #24794B); }}
.wb-st-fail {{ background: var(--wb-red-soft, #FBE9E7); color: var(--wb-red, #C0392B); }}
.wb-st-warn {{ background: var(--wb-orange-soft, #FDF0E3); color: var(--wb-orange, #D35400); }}
.wb-st-plan {{ background: var(--wb-bg-2, #F0EDF8); color: var(--wb-sub, #5B6675); }}
/* P1-4 Table types */
table.t-score th {{ background: var(--wb-brand-deep, #7A2474); }}
table.t-score td:nth-child(2) {{ font-variant-numeric: tabular-nums; }}
table.t-evidence th {{ background: #3D6A8E; }}
table.t-compare th {{ background: #7A2474; }}
table.t-biblio {{ font-size: .82rem; }}
table.t-biblio th {{ background: #5B6675; }}
table.t-compare td:not(:first-child) {{ font-variant-numeric: tabular-nums; }}
/* P1-5 Score bars */
.wb-score-cell {{ white-space: nowrap; }}
.wb-scorebar {{ display: inline-flex; gap: 2px; vertical-align: middle; margin-right: .35rem; }}
.wb-scorebar i {{ width: 7px; height: 11px; border-radius: 2px; background: var(--wb-line, #E2E0ED); display: inline-block; }}
.wb-scorebar i.on {{ background: var(--wb-brand, #962D91); }}
.wb-scorebar[data-v="1"] i.on, .wb-scorebar[data-v="2"] i.on {{ background: var(--wb-red, #C0392B); }}
.wb-score-n {{ font-variant-numeric: tabular-nums; }}
/* P2-7 Collapsible sections (compatible with the existing wb-part3 wrapper in app.js) */
details.wb-part3>summary, details.wb-fold>summary {{ cursor: pointer; font-weight: 700;
   margin: 12px 0; color: var(--wb-brand-deep, #7A2474); padding: .4rem .6rem;
   background: var(--wb-bg-2, #F0EDF8); border-radius: 5px; }}
details.wb-part3>summary::-webkit-details-marker, details.wb-fold>summary::-webkit-details-marker {{ display: none; }}
/* Keep h2/h3 anchor targets clear of the viewport edge */
h2[id], h3[id] {{ scroll-margin-top: 1rem; }}
/* P2-8 Responsive layout + P2-9 print */
@media (max-width: 860px) {{
  .wb-report-layout {{ grid-template-columns: 1fr; }}
  .wb-toc {{ position: static; max-height: none; display: flex; flex-wrap: wrap; gap: .3rem;
             border-left: 0; border-bottom: 1px solid var(--wb-line, #E2E0ED); padding-bottom: .5rem; }}
  .wb-toc-t {{ width: 100%; }}
  .wb-kpis {{ grid-template-columns: 1fr 1fr; }}
}}
@media print {{
  body {{ max-width: none; margin: 0; padding: 0; font-size: 11pt; }}
  .wb-toc {{ display: none; }}
  .wb-report-layout {{ display: block; }}
  table, .wb-verdict-card {{ break-inside: avoid; }}
  h2, h3 {{ break-after: avoid; }}
}}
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
