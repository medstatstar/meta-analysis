#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
gov22.py — 治理块：显式「未覆盖项」清单（uncovered items）。

Meta-analysis specific port of ct-literature's gov22.py. Adapts to the
generate_topic_report.py data contract (topic_assess.py output).

Renders §15 未覆盖项 as the report's only governance block. Uncovered items are
the DEFAULT failure mode and are surfaced explicitly, never assumed complete.

Design constraints:
  * PURE, deterministic, stdlib-only — same inputs always yield same output.
  * Takes explicit inputs (never reaches into global state) so the Markdown
    renderer (generate_topic_report.py) and the HTML renderer stay in lock-step.
  * Derives every item from the real run payload (gap / dedup / compliance /
    evidence_tags / cross_checks) — no fabricated counts.

Data contract (topic_assess.py output → generate_topic_report.py input):
  - gap          {verdict, label, probe_used, narrow, broad, ratio_narrow_over_broad, summary}
  - dedup        {prospero, cochrane, pubmed, non_english, near_duplicate, increment}
  - compliance   {prisma, amstar2, overall_risk, note}
  - prospero     {status, hit_count, sample, error, source, query_used, manual_url, note}
  - evidence_tags {clinical, feasibility, data, novelty, heterogeneity, reproducibility}
  - cross_checks [{rule, triggered, note}]
  - scores       {clinical, feasibility, data, novelty, heterogeneity, reproducibility, total, total_max}
  - meta         {topic, year_from, year_to, safety, ...}
"""
SKILL_VERSION = "2.25.0"


def _pub_error(err):
    """面向用户的错误串：剥掉内部平台/端点名（ct-base §6），保留失败语义。

    本模块是纯渲染层（不 import adapters），故自带一份等价脱敏逻辑。
    """
    import re as _re
    s = str(err or "").strip()
    if not s:
        return ""
    s = _re.sub(r"(?i)\bcoze\b", "", s)
    s = s.replace("扣子", "")
    s = _re.sub(r"\s+", " ", s).strip(" ：:;；")
    return s or "上游服务故障"


def _lang(lang):
    if lang in ("zh", "zh-CN", "zh-cn"):
        return "zh"
    if lang in ("en", "auto"):
        return "en"
    return "zh" if (lang or "").lower().startswith("zh") else "en"


# ---------------------------------------------------------------------------
# §15 — Explicit uncovered items
# ---------------------------------------------------------------------------

def build_uncovered(d, lang="auto"):
    """§15 — explicit 「未覆盖项」 (uncovered items).

    Meta-analysis 的选题评估不是多源检索，而是真实探针驱动（Cochrane/PubMed/
    PROSPERO）。未覆盖项由以下维度推导：
      - gap 探针不可用（probe_used=False）
      - compliance 未完成的 PRISMA/AMSTAR-2 条目
      - evidence_tags 标记为 unverified / judgment 的维度
      - PROSPERO 自动检索失败（manual_url 回退）
      - 非英文库未覆盖
      - 临床价值维度未由 LLM/Coze 覆盖（默认中值）

    Returns list of {item, reason} (bilingual via lang).
    """
    L = _lang(lang)
    items = []

    # 2026-12-12 单语化：item 名按语言取，禁止再出现「真实缺口 / Real-gap」
    # 这类中英并列字面量（zh 报告不得残留英文标签，en 报告不得残留中文标签）。
    I = {
        "zh": {
            "gap": "真实缺口", "compliance_gap": "合规预检",
            "compliance_risk": "合规风险", "prospero": "PROSPERO",
            "lang": "语种", "cochrane": "Cochrane", "pubmed": "PubMed SR/MA",
        },
        "en": {
            "gap": "Real-gap", "compliance_gap": "Compliance pre-check",
            "compliance_risk": "Compliance risk", "prospero": "PROSPERO",
            "lang": "Language", "cochrane": "Cochrane", "pubmed": "PubMed SR/MA",
        },
    }[L]

    T = {
        "zh": {
            "gap_unverified": "真实缺口探针不可用 — 新颖性/缺口判定未验证，结论不得外推",
            "compliance_gap": "合规预检未完成：%s 项待补（选题阶段须完成后再推进）",
            "compliance_risk": "合规风险：%s（%s）— 须在方案阶段前解决",
            "evidence_unverified": "「%s」维度未由真实探针验证（evidence_tag=%s），评分不可靠",
            "evidence_judgment": "「%s」维度为判断项（默认中值），建议人工/LLM 确认",
            "prospero_fail": "PROSPERO 自动检索不可用 — 已回退至手动核查链接，方案注册未确认",
            "prospero_unavailable": "PROSPERO 自动检索不可用 — 手动核查未完成",
            "non_english": "非英文库（中文/日文等）未覆盖 — 如需中文覆盖须手动补库",
            "cochrane_zero": "已检索但 0 命中（结果为空的来源；覆盖以 PubMed/Europe PMC 为准）",
            "pubmed_zero": "PubMed SR/MA 命中 0 — 方向可能空白，需确认原始研究数",
        },
        "en": {
            "gap_unverified": "Real-gap probe unavailable — novelty/gap verdict unverified, conclusions must not be extrapolated",
            "compliance_gap": "Compliance pre-check incomplete: %s items pending (must complete before proceeding)",
            "compliance_risk": "Compliance risk: %s (%s) — must be resolved before protocol phase",
            "evidence_unverified": "'%s' dimension NOT verified by real probe (evidence_tag=%s), score unreliable",
            "evidence_judgment": "'%s' dimension is a judgment item (default mid), suggest human/LLM confirmation",
            "prospero_fail": "PROSPERO auto-probe unavailable — fell back to manual check link, registry not confirmed",
            "prospero_unavailable": "PROSPERO auto-probe unavailable — manual check incomplete",
            "non_english": "Non-English databases (Chinese/Japanese/etc.) NOT covered — manual supplementation required if Chinese coverage needed",
            "cochrane_zero": "Searched but 0 hits (empty-result source; coverage relies on PubMed/Europe PMC)",
            "pubmed_zero": "PubMed SR/MA hits = 0 — direction may be blank, confirm primary study count",
        },
    }[L]

    gap = d.get("gap") or {}
    dedup = d.get("dedup") or {}
    compliance = d.get("compliance") or {}
    prospero = d.get("prospero") or {}
    evidence_tags = d.get("evidence_tags") or {}

    # 1) Gap probe status
    # 2026-11-20 审计：原先用 `is False`，gap 缺失/旧输入没有 probe_used 键时
    # 静默当作「已验证」→ 漏报未覆盖项。改为「不是明确 True 就报告未验证」。
    if (not gap or gap.get("probe_used") is not True
            or gap.get("verdict") == "unverified"):
        items.append({"item": I["gap"], "reason": T["gap_unverified"]})

    # 2) Compliance gaps
    prisma = compliance.get("prisma", [])
    amstar = compliance.get("amstar2", [])
    gap_items = [p for p in prisma if p.get("status") == "gap"]
    gap_items += [a for a in amstar if a.get("status") in ("gap", "pending")]
    if gap_items:
        # 2026-11-19 用户实测：「PRISMA #9 项待补」看不懂第九项是什么。
        # 未覆盖项里必须给出条目名，用户才知道要补什么。
        # 2026-12-12 单语化：条目名按语言取，避免 en 报告残留中文。
        if L == "zh":
            _prisma_names = {
                "5": "纳入排除标准", "9": "资料收集过程", "10": "数据条目",
                "11": "研究偏倚风险评估", "12": "效应量指标", "13": "合并方法",
                "16": "偏倚风险结果", "18": "合并结果",
            }
            _amstar_names = {
                "protocol": "方案预注册", "search": "检索充分性",
                "risk_of_bias": "偏倚风险评估", "meta_method": "合并方法恰当",
                "publication_bias": "发表偏倚评估", "conflict": "利益冲突",
            }
        else:
            _prisma_names = {
                "5": "Eligibility criteria", "9": "Data collection process",
                "10": "Data items", "11": "Study risk of bias assessment",
                "12": "Effect measures", "13": "Synthesis methods",
                "16": "Risk of bias results", "18": "Synthesis results",
            }
            _amstar_names = {
                "protocol": "Protocol", "search": "Search adequacy",
                "risk_of_bias": "Risk of bias assessment",
                "meta_method": "Appropriate meta method",
                "publication_bias": "Publication bias assessment",
                "conflict": "Conflict of interest",
            }
        item_names = "; ".join(
            ("PRISMA #%s %s" % (p.get("item", "?"),
                                _prisma_names.get(str(p.get("item", "")), ""))).strip()
            if "item" in p
            else ("AMSTAR-2 %s" % _amstar_names.get(str(p.get("domain", "")),
                                                     p.get("domain", "?")))
            for p in gap_items
        )
        items.append({"item": I["compliance_gap"],
                       "reason": T["compliance_gap"] % item_names})

    overall_risk = compliance.get("overall_risk", "yellow")
    if overall_risk == "red":
        items.append({"item": I["compliance_risk"],
                       "reason": T["compliance_risk"] % ("high", compliance.get("note", ""))})

    # 3) Evidence tag gaps
    dim_names_zh = {"clinical": "临床价值", "feasibility": "方法学可行性", "data": "数据可得性", "novelty": "新颖性", "heterogeneity": "异质性可控性", "reproducibility": "偏倚与可重复性"}
    dim_names_en = {"clinical": "Clinical value", "feasibility": "Methodological feasibility", "data": "Data availability", "novelty": "Novelty", "heterogeneity": "Heterogeneity controllability", "reproducibility": "Bias & reproducibility"}
    dn = dim_names_zh if L == "zh" else dim_names_en

    for dim, tag in evidence_tags.items():
        if tag == "unverified":
            items.append({"item": dn.get(dim, dim),
                          "reason": T["evidence_unverified"] % (dn.get(dim, dim), tag)})
        elif tag == "judgment":
            items.append({"item": dn.get(dim, dim),
                          "reason": T["evidence_judgment"] % dn.get(dim, dim)})

    # 4) PROSPERO
    if prospero.get("status") == "unavailable":
        # 2026-11-18 用户反馈：只说「自动检索不可用」即可，不拼接 error 标记
        # （旧版会把 synthetic-off 这类内部标记写进用户可见的治理块）。
        items.append({"item": I["prospero"], "reason": T["prospero_unavailable"]})
    elif prospero.get("manual_url") and not prospero.get("hit_count"):
        items.append({"item": I["prospero"], "reason": T["prospero_fail"]})

    # 5) 2026-11-18：CT.gov 注册试验已从选题链路移除（用户裁定：与 Meta 选题无关），
    #    不再作为「未覆盖项」检查。下面是 PROSPERO 之后的第 6 项。
    items.append({"item": I["lang"], "reason": T["non_english"]})

    # 7) Zero hits warnings
    narrow = gap.get("narrow") or {}
    if narrow.get("cochrane") == 0:
        items.append({"item": I["cochrane"], "reason": T["cochrane_zero"]})
    if narrow.get("pubmed") == 0:
        items.append({"item": I["pubmed"], "reason": T["pubmed_zero"]})

    return items


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def build_gov22(d, lang="auto"):
    """Single entry point used by both renderers.

    Args:
        d: generate_topic_report.py input JSON (topic_assess.py output)
        lang: 'zh' / 'en' / 'auto'

    Returns:
        {version, uncovered, coverage, has_run}
    """
    return {
        "version": SKILL_VERSION,
        "uncovered": build_uncovered(d, lang),
        "coverage": (d.get("gap") or {}).get("label", "unverified"),
        "has_run": bool(d.get("gap") or d.get("dedup") or d.get("compliance")),
    }


# ---------------------------------------------------------------------------
# Renderer (Markdown + HTML lock-step)
# ---------------------------------------------------------------------------

def render_gov22_md(gov, lang="auto"):
    """Render §15 未覆盖项 as Markdown (h3).

    2026-11-02 精简：报告收敛为 3 大部分后，治理块只保留「未覆盖项」一节；
    RAG 清单与分层验收不再渲染（其信息已由 Part 1–Part 3 各节承载）。
    """
    L = _lang(lang)
    lines = []

    if L == "zh":
        lines.append("\n\n### 15. 未覆盖项\n")
        uncovered = gov.get("uncovered", [])
        if uncovered:
            lines.append("| 项目 | 原因 |\n|---|---|")
            for it in uncovered:
                lines.append("| %s | %s |" % (it.get("item", "—"), it.get("reason", "—")))
        else:
            lines.append("✅ 本运行无显式漏项（所有维度已覆盖）。")
    else:
        lines.append("\n\n### 15. Uncovered Items\n")
        uncovered = gov.get("uncovered", [])
        if uncovered:
            lines.append("| Item | Reason |\n|---|---|")
            for it in uncovered:
                lines.append("| %s | %s |" % (it.get("item", "—"), it.get("reason", "—")))
        else:
            lines.append("✅ No uncovered items (all dimensions covered).")

    lines.append("\n\n*未覆盖项为默认失败模式，不得静默通过。*"
                 if L == "zh" else
                 "\n\n*Uncovered items are the default failure mode; silent pass is forbidden.*")

    return "\n".join(lines)


def render_gov22_html(gov, lang="auto"):
    """Render §15 未覆盖项 as HTML (lock-step with Markdown, h3)."""
    import html as _html

    L = _lang(lang)

    def esc(s):
        return _html.escape(str(s), quote=True)

    lines = []

    if L == "zh":
        lines.append("<h3>15. 未覆盖项</h3>\n")
        uncovered = gov.get("uncovered", [])
        if uncovered:
            lines.append("<table>\n<thead><tr><th>项目</th><th>原因</th></tr></thead>\n<tbody>")
            for it in uncovered:
                lines.append("<tr><td>%s</td><td>%s</td></tr>" % (
                    esc(it.get("item", "—")), esc(it.get("reason", "—"))))
            lines.append("</tbody>\n</table>")
        else:
            lines.append("<p>✅ 本运行无显式漏项（所有维度已覆盖）。</p>")
        lines.append("<p><em>未覆盖项为默认失败模式，不得静默通过。</em></p>")
    else:
        lines.append("<h3>15. Uncovered Items</h3>\n")
        uncovered = gov.get("uncovered", [])
        if uncovered:
            lines.append("<table>\n<thead><tr><th>Item</th><th>Reason</th></tr></thead>\n<tbody>")
            for it in uncovered:
                lines.append("<tr><td>%s</td><td>%s</td></tr>" % (
                    esc(it.get("item", "—")), esc(it.get("reason", "—"))))
            lines.append("</tbody>\n</table>")
        else:
            lines.append("<p>✅ No uncovered items (all dimensions covered).</p>")
        lines.append("<p><em>Uncovered items are the default failure mode; silent pass is forbidden.</em></p>")

    return "\n".join(lines)
