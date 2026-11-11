#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
topic_assess.py — Deterministic local topic-selection assessment for the
meta-analysis skill (no coze / no LLM required for the evidence-grounded dims).

This is the missing local half of the "Full" topic-selection path
(`scripts/generate_topic_report.py` renders a 3-part / 15-section report from an
assessment JSON; previously that JSON's `scores` could ONLY be produced by
coze/LLM, so the standalone local flow never emitted a real evaluation).

What this module computes LOCALLY and DETERMINISTICALLY, grounded in REAL
probes (Europe PMC dedup + ClinicalTrials.gov registry):
  - data availability       (from real registered-trial / SR-MA counts)
  - novelty / saturation    (from real existing SR/MA counts)
  - methodological feasibility (from expected study count k + PICOS completeness)
  - heterogeneity controllability (from expected study count k + PICOS precision)
  - bias & reproducibility  (from PROSPERO registration status + grey-lit risk)
  - clinical value          (JUDGMENT dimension — local default = mid, flagged
                             `needs_human`; override via `clinical_override`
                             when an LLM/coze is in the loop, per user intent)
  - total / verdict         (>=25 strongly_recommend / >=21 recommend /
                             >=15 hold / <15 not_recommended; any dim <=2 → veto)
  - R1–R7 cross-checks      (rule-based)
  - PRISMA 2020 / AMSTAR-2 pre-check (static topic-stage rubric)
  - dedup paragraph          (real Cochrane/PubMed counts + PROSPERO auto-probe
                               status / manual link)
  - real-gap evidence        (saturation label)

Every dimension carries an explicit `evidence` tag so the rendered report can
show which numbers are real vs which need human/LLM confirmation. Degrades
gracefully when probes are unavailable (scores still emitted, flagged
`unverified`).

Output dict is aligned with `references/topic-selection.md` + `topic_report.example.json`
so `generate_topic_report.py` can render it directly.
"""
import datetime

# 输出语言（2026-10-29）：仅影响叙述文案，不影响任何评分口径。
import contextvars as _ctxvars

_LANG = _ctxvars.ContextVar("topic_assess_lang", default="zh")


def _tr(zh: str, en: str) -> str:
    """按当前语言取文案。"""
    return en if str(_LANG.get() or "zh").lower().startswith("en") else zh


GAP_EN = {
    "real_gap": "Real gap (this narrow question is still under-studied within the broader field)",
    "saturated": "Saturated (many similar meta-analyses; the increment must be explicit)",
    "oversaturated": "Oversaturated (the field is crowded with similar reviews; near-duplication risk is high)",
    "caution": "Caution (the direction is already covered; differentiate it)",
    "empty": "Near-empty (novel but possibly under-powered; watch out for k<2)",
    "unverified": "Unverified (probe unavailable)",
}

GAP_ZH = {
    "real_gap": "真实缺口（该窄方向在大类中仍欠研究）",
    "saturated": "已饱和（已有大量同类 Meta，须明确增量）",
    "oversaturated": "高度饱和（同类综述已拥挤，近重复风险高）",
    "caution": "需谨慎（方向已有覆盖，须差异化）",
    "empty": "近空白（新颖但可能数据不足，需警惕 k<2）",
    "unverified": "未验证（探针不可用）",
}

VERDICT_ZH = {
    "strongly_recommend": "强烈建议",
    "recommend": "建议",
    "hold": "暂缓",
    "not_recommended": "不建议",
}


def _extract_dedup_counts(dedup):
    """Pull real Cochrane / PubMed SR-MA hit counts from either the
    literature_probe result shape (layers.*.hit_count) or a flat dict.

    2026-11-03：**NCBI 优先，Europe PMC 兜底**。理由：Europe PMC 对英文长句做 OR
    拆词检索（实测同主题 66608 命中 vs NCBI 2202，差 30 倍，抽样混入肾癌/卵巢癌等
    不相关文献），且其 PUB_TYPE 部分来自自动抽取；PubMed 出版类型由 NLM 标引员
    人工标注、检索式经 ATM 精确映射，权威性更高。评分口径必须与前端展示一致
    （前端已标注「以 NCBI 为主口径」），否则同一面板里数字与分数各说各话。
    """
    cochrane = pubmed = None
    if isinstance(dedup, dict):
        layers = dedup.get("layers") or {}
        if layers:
            # 主口径：NCBI（PubMed 官方）
            nco = layers.get("ncbi_cochrane") or {}
            npm = layers.get("ncbi_pubmed") or {}
            cochrane = nco.get("hit_count")
            # 严格口径（pt 过滤）优先，宽松自由词数兜底
            pubmed = npm.get("strict_hit_count")
            if pubmed is None:
                pubmed = npm.get("hit_count")
            # 兜底：Europe PMC（NCBI 两层都拿不到数时）
            if cochrane is None:
                cochrane = (layers.get("cochrane") or {}).get("hit_count")
            if pubmed is None:
                pm = layers.get("pubmed_meta") or {}
                pubmed = (pm.get("strict_hit_count")
                          if isinstance(pm, dict) else None)
                if pubmed is None:
                    pubmed = pm.get("hit_count") if isinstance(pm, dict) else None
        else:
            cochrane = dedup.get("cochrane")
            pubmed = dedup.get("pubmed")
    try:
        cochrane = int(cochrane) if cochrane is not None else None
    except (TypeError, ValueError):
        cochrane = None
    try:
        pubmed = int(pubmed) if pubmed is not None else None
    except (TypeError, ValueError):
        pubmed = None
    return cochrane, pubmed


def _registry_total(registry):
    if isinstance(registry, dict):
        t = registry.get("total")
        try:
            return int(t) if t is not None else None
        except (TypeError, ValueError):
            return None
    return None


def _rct_total(rct):
    """从 rct_probe 结果取「已发表 RCT 文献数」（可为 0；None=未探针/失败）。"""
    if isinstance(rct, dict):
        t = rct.get("total")
        try:
            return int(t) if t is not None else None
        except (TypeError, ValueError):
            return None
    return None


def _primary_total(registry_total, rct_total, pubmed_hits, cochrane_hits):
    """统一「可纳入原始研究数」代理：已发表 RCT 文献数优先，交叉 CT.gov 注册数。

    返回 (total, source)，source ∈ {"rct","registry","unverified"}。
    已发表 RCT（Europe PMC PUB_TYPE:RCT）是最直接的「可纳入 Meta 的原始研究」代理；
    ClinicalTrials.gov 注册数仅反映试验注册活跃度（含进行中/未发表），作次选。
    两者都不可用 → (None, "unverified")，由上游降级处理。
    """
    if rct_total is not None:
        return rct_total, "rct"
    if registry_total is not None:
        return registry_total, "registry"
    return None, "unverified"


# ---------------------------------------------------------------------------
# Deterministic per-dimension scorers (0–5)
# ---------------------------------------------------------------------------
def _score_data(primary_total, pubmed_hits, cochrane_hits, primary_source="registry"):
    # 2026-10-30 修：primary_total 现统一为「可纳入原始研究数」代理——优先已发表
    # RCT 文献数（rct 探针），其次 ClinicalTrials.gov 注册数（registry）。原「注册库 0
    # 命中、文献库却已有大量同类 SR/MA」的降级逻辑保留（此时注册库计数不可信）。
    _sr = (pubmed_hits or 0) + (cochrane_hits or 0)
    degraded = False
    if primary_total == 0 and _sr >= 20:
        primary_total = None
        pubmed_hits = max(pubmed_hits or 0, _sr)
        degraded = True
    if primary_total is not None:
        t, conf = primary_total, primary_source
    elif pubmed_hits is not None:
        t, conf = pubmed_hits, "pubmed_proxy"
    else:
        return 0, "unverified", _tr("无真实探针数据（注册库/文献均未返回）",
                                    "no real probe data (neither registry nor literature returned results)")
    if t >= 50:
        s = 5
    elif t >= 20:
        s = 4
    elif t >= 10:
        s = 3
    elif t >= 5:
        s = 2
    elif t >= 1:
        s = 1
    else:
        s = 0
    if degraded:
        note = _tr("注册库未命中但文献库有 %d 篇同类 SR/MA → 按文献代理估计（原始研究数需人工核实）" % t,
                   "no registry hits, but %d similar SR/MA in the literature → literature-proxy estimate (primary-study count needs manual verification)" % t)
    elif conf == "rct":
        note = (_tr("已发表 RCT %d 篇 → 原始研究充足" % t,
                    "%d published RCTs → primary studies are plentiful" % t)
                if t >= 10 else
                _tr("已发表 RCT 仅 %d 篇 → 原始研究可能不足，需人工核实" % t,
                    "only %d published RCTs → primary studies may be insufficient; verify manually" % t))
    elif conf == "registry":
        note = (_tr("注册库 %d 项 → 原始研究充足" % t,
                    "%d registry records → primary studies are plentiful" % t)
                if t >= 10 else
                _tr("注册库仅 %d 项 → 原始研究可能不足，需人工核实" % t,
                    "only %d registry records → primary studies may be insufficient; verify manually" % t))
    else:
        note = _tr("PubMed SR/MA %d 篇（代理，置信低于注册库）" % pubmed_hits,
                   "%d PubMed SR/MA (proxy; lower confidence than the registry)" % pubmed_hits)
    return s, conf, note


def _novelty_counts(dedup, prospero=None):
    """拆出两类计数，供 _score_novelty 做饱和判定：

    - precise_n（高精确下限，确定存在的 SR/MA）：
        = Cochrane(CDSR via PubMed) + PROSPERO 已注册方案。
        ⚠️ Cochrane 本体（cochranelibrary.com）对脚本请求返回 403（Cloudflare 机器人
        防护），线上直爬不稳；改用 NCBI 的 `JOURNAL:"The Cochrane database of systematic
        reviews"` 过滤——查的正是 Cochrane Library 出版的系统评价，权威且走 PubMed 官方
        API。PROSPERO 可用时并入分子，不可用则仅 Cochrane（用户 2026-11-06 裁定）。
    - broad_n（高召回的「去重威胁估计」）：
        = Europe PMC 交叉对照（Cochrane 层 + PubMed 宽松层）。其自由词口径会高估，但用于
        「是否拥挤」判定时取上限更稳——漏报近重复的代价远大于多报。

    返回 (precise_n, broad_n, cl_n, pro_n)；任一项无信号时为 None。
    """
    cl_n = None
    broad_n = None
    if isinstance(dedup, dict):
        layers = dedup.get("layers") or {}
        _nco = (layers.get("ncbi_cochrane") or {}).get("hit_count")
        try:
            cl_n = int(_nco) if _nco is not None else None
        except (TypeError, ValueError):
            cl_n = None
        _ep_co = (layers.get("cochrane") or {}).get("hit_count")
        _ep_pm = (layers.get("pubmed_meta") or {}).get("hit_count")
        try:
            _bc = int(_ep_co) if _ep_co is not None else None
        except (TypeError, ValueError):
            _bc = None
        try:
            _bp = int(_ep_pm) if _ep_pm is not None else None
        except (TypeError, ValueError):
            _bp = None
        if _bc is not None or _bp is not None:
            broad_n = (_bc or 0) + (_bp or 0)
    pro_n = None
    if isinstance(prospero, dict) and prospero.get("status") == "available":
        _h = prospero.get("hit_count")
        try:
            pro_n = int(_h) if _h is not None else None
        except (TypeError, ValueError):
            pro_n = None
    precise_n = (cl_n or 0) + (pro_n or 0)
    return precise_n, broad_n, cl_n, pro_n


def _sev_broad(broad_n):
    """广口径严重度（overcount 感知）：阈值整体抬高，仅当远超阈值才稳判拥挤。

    0 空白 · 1 真实缺口 · 2 需谨慎 · 3 已饱和 · 4 高度饱和
    Europe PMC 自由词口径实测高估 ~10–30×，故 30 以下不轻易判饱和（避免把
    小众方向误伤）；≥200 已是经重折扣后仍显著拥挤，稳判饱和。
    """
    if broad_n is None:
        return None
    if broad_n >= 300:
        return 4
    if broad_n >= 200:
        return 3
    if broad_n >= 50:
        return 2
    if broad_n >= 5:
        return 1
    return 0


def _sev_precise(precise_n):
    """精确下限严重度：高精确、低召回，仅作「上调」用（漏报才危险）。

    0（中性，不下判缺口）· 1 真实缺口 · 2 需谨慎 · 3 已饱和。
    精确数为 floor：即使较小也只说明「至少这么多」，不能据此判缺口，故 <3 不推高 severity。
    """
    if precise_n is None:
        return None
    if precise_n >= 20:
        return 3
    if precise_n >= 10:
        return 2
    if precise_n >= 3:
        return 1
    return 0


_SEV_SCORE = {0: 5, 1: 4, 2: 3, 3: 2, 4: 1}
_SEV_LABEL = {0: "empty", 1: "real_gap", 2: "caution", 3: "saturated", 4: "oversaturated"}


def _score_novelty(dedup=None, prospero=None):
    """新颖性 / 饱和评分（2026-11-06 重构）：

    以**广口径（Europe PMC 交叉对照）为主导**判定是否拥挤——去重风险漏报（发了近重复）
    的代价远大于多报。精确下限（Cochrane CDSR + PROSPERO）作为权威 floor，可把严重度
    **上调**但不能据此判「真实缺口」。两者取较饱和者。

    例：DHA 鱼油+抑郁 → 精确 2（Cochrane 2 + PROSPERO 暂不可用）、广口径 533 → 高度饱和 → 1 分。
    """
    precise_n, broad_n, cl_n, pro_n = _novelty_counts(dedup, prospero)
    sb = _sev_broad(broad_n)
    sp = _sev_precise(precise_n)
    # 任一源真正跑出过数（非全 None）→ 视为「已验证」；全 None 才是「未验证」，
    # 不得把「探针没跑」误当成「近空白/新颖」（否则网络故障会凭空给 5/5）。
    any_signal = (cl_n is not None) or (pro_n is not None) or (broad_n is not None)
    if not any_signal:
        return None, "unverified", _tr(
            "去重探针不可用（Cochrane/PROSPERO 与 Europe PMC 均未取到命中数）→ 新颖性未验证，"
            "不给分、不参与总分；须先跑通探针再判定",
            "dedup probe unavailable (no hit counts from Cochrane/PROSPERO or Europe PMC) → "
            "novelty unverified; not scored and excluded from the total")
    sevs = [s for s in (sb, sp) if isinstance(s, int)]
    sev = max(sevs) if sevs else 0
    label = _SEV_LABEL[sev]
    score = _SEV_SCORE[sev]
    note = _tr(
        "精确 SR/MA（Cochrane %s + PROSPERO %s）= %s；同类提及（Europe PMC 宽松）= %s → %s" % (
            "—" if cl_n is None else cl_n, "—" if pro_n is None else pro_n,
            precise_n, broad_n, GAP_ZH[label]),
        "precise SR/MA (Cochrane %s + PROSPERO %s) = %s; similar mentions (Europe PMC loose) = %s → %s" % (
            "—" if cl_n is None else cl_n, "—" if pro_n is None else pro_n,
            precise_n, broad_n, GAP_EN[label]))
    return score, label, note


def _score_feasibility(primary_total, pubmed_hits, missing, primary_source="registry"):
    # 2026-10-30 修：primary_total 统一为「可纳入原始研究数」代理（已发表 RCT 优先）。
    _proxy = (primary_total == 0 and (pubmed_hits or 0) >= 20)
    if _proxy:
        s = 3
        k = None
    else:
        k = primary_total if primary_total is not None else (pubmed_hits
                                                                if pubmed_hits is not None else 0)
        if k >= 10:
            s = 5
        elif k >= 5:
            s = 4
        elif k >= 2:
            s = 3
        elif k >= 1:
            s = 1
        else:
            s = 0
    if len(missing or []) >= 3:
        s = min(s, 2)
    _src = (_tr("已发表 RCT", "published RCT") if primary_source == "rct"
            else _tr("注册库", "registry") if primary_source == "registry"
            else _tr("文献代理", "literature proxy"))
    if _proxy:
        note = _tr("注册库未命中，但文献库已有 %d 篇同类 SR/MA → 原始研究数按「可纳入、待核实」处理，不判空白方向" % pubmed_hits,
                   "no registry hits, but %d similar SR/MA in the literature → treat the primary-study count as \"includable, pending verification\" rather than a blank direction" % pubmed_hits)
    else:
        note = _tr("预期可纳入研究数 k=%s（来源：%s）" % (k, _src),
                   "expected includable studies k=%s (source: %s)" % (k, _src))
    return s, note


def _score_clinical(topic, override):
    rationale = None
    score = None
    if isinstance(override, dict):
        try:
            score = int(override.get("score"))
        except (TypeError, ValueError):
            score = None
        rationale = override.get("rationale")
    elif override is not None:
        try:
            score = int(override)
        except (TypeError, ValueError):
            score = None
    if score is not None:
        return score, False, _tr("由 LLM/Coze 评估覆盖", "assessed by LLM/Coze"), rationale
    # 本地默认中值：临床价值是判断项，无公开 API 可算，明确标注需人工确认。
    return 3, True, _tr("本地默认中值；临床价值属判断项，建议人工/LLM 确认",
                        "local default mid-point; clinical value is a judgement item — confirm manually or with an LLM"), None


def _score_heterogeneity(primary_total, pubmed_hits, missing, sources=None):
    """F4 异质性可控性（0–5）。

    选题阶段无法直接测 I²（需数据），用两个可观测代理：
      ① 预期可纳入研究数 k——研究越多，越可能预设亚组/元回归；
      ② PICOS 精度——四要素齐备、精度无缺口 → 人群/干预定义清晰，
        异质性来源可控。
    可选 sources（异质性来源类别数，来自 enrichment/LLM）≥3 类时降档。
    """
    k = primary_total if primary_total is not None else pubmed_hits
    if k is None:
        return None, "unverified", _tr(
            "无真实探针数据 → 无法评估异质性可控性",
            "no real probe data → heterogeneity controllability cannot be assessed")
    n_missing = len(missing or [])
    if k < 2:
        return 1, "low_k", _tr(
            "预期可纳入研究 k=%s < 2 → 无法做亚组/异质性分析" % k,
            "expected includable studies k=%s < 2 → subgroup/heterogeneity analysis not feasible" % k)
    if n_missing >= 3:
        return 2, "coarse_picos", _tr(
            "PICOS 缺 %d 要素 → 人群/干预定义粗，异质性来源多" % n_missing,
            "PICOS missing %d elements → coarse population/intervention definition; many heterogeneity sources" % n_missing)
    if isinstance(sources, int) and sources >= 3:
        return 3, "multi_source", _tr(
            "≥3 类异质性来源 → 须预设分层/元回归",
            "≥3 categories of heterogeneity sources → pre-specified stratification / meta-regression required")
    if k >= 10 and n_missing <= 1:
        return 5, "controlled", _tr(
            "k=%s 且 PICOS 齐备 → 可预设亚组/元回归，异质性可控" % k,
            "k=%s with complete PICOS → pre-specified subgroups / meta-regression feasible; heterogeneity controllable" % k)
    if k >= 5:
        return 4, "mostly_controlled", _tr(
            "k=%s → 具备分层分析条件" % k,
            "k=%s → stratified analysis is feasible" % k)
    return 3, "moderate", _tr(
        "k=%s 有限 → 常规随机效应模型" % k,
        "k=%s is limited → conventional random-effects model" % k)


def _score_reproducibility(prospero, grey_risk=None):
    """F6 偏倚与可重复性（0–5）。

    选题阶段最可行的代理是 PROSPERO 注册状态（协议预发表 = 偏倚控制的核心
    证据）+ 灰色文献风险。允许 reproducibility_override 覆盖。
    """
    if grey_risk == "high":
        return 2, "high_grey_risk", _tr(
            "灰色文献风险高 → 发表偏倚风险显著",
            "high grey-literature risk → substantial publication-bias risk")
    status = (prospero or {}).get("status")
    hit = (prospero or {}).get("hit_count")
    if status == "available" and hit:
        return 5, "registered", _tr(
            "已在 PROSPERO 注册（有匹配方案）",
            "registered in PROSPERO (matching protocol found)")
    if status == "available":
        return 4, "planned", _tr(
            "PROSPERO 可检索但未注册 → 建议尽早预登记",
            "PROSPERO searchable but not registered → register as early as possible")
    return 3, "unregistered", _tr(
        "未检索到 PROSPERO 注册记录 → 需在数据提取前完成预登记",
        "no PROSPERO registration found → complete pre-registration before data extraction")


def _apply_override(base, override, base_note):
    """应用 LLM/coze 覆盖（int 或 {"score":int,"rationale":str}）。"""
    if isinstance(override, dict):
        try:
            return int(override.get("score")), (override.get("rationale") or base_note)
        except (TypeError, ValueError):
            return base, base_note
    if override is not None:
        try:
            return int(override), base_note
        except (TypeError, ValueError):
            return base, base_note
    return base, base_note


# ---------------------------------------------------------------------------
# Verdict
# ---------------------------------------------------------------------------
_VETO_DIMS = ("clinical", "feasibility", "data", "novelty",
              "heterogeneity", "reproducibility")
_DIM_ZH = {"clinical": "临床价值", "feasibility": "方法学可行性",
           "data": "数据可得性", "novelty": "新颖性",
           "heterogeneity": "异质性可控性",
           "reproducibility": "偏倚与可重复性"}
_DIM_EN = {"clinical": "clinical value", "feasibility": "methodological feasibility",
           "data": "data availability", "novelty": "novelty",
           "heterogeneity": "heterogeneity controllability",
           "reproducibility": "bias & reproducibility"}


def _verdict(total, scores):
    """裁决（2026-11-02 重写，对齐 SKILL.md §107 与报告正文口径）。

    三条优先级：
      1. **任一维未验证（None）** → `unverified`：探针不可用时结论不得外推
         （契约 topic-selection.md §89）。
      2. **任一维 ≤2 → 一票否决**（`veto:<dim>`）。原实现只判 `data <= 1`，
         导致「任一维 ≤2 一票否决」这条规范长期只写在文字里、从未生效。
      3. 总分阈值（六维满分 30）：≥25 强烈建议 / ≥21 建议 / ≥15 暂缓 / <15 不建议。
    """
    scores = scores or {}
    if any(scores.get(k) is None for k in _VETO_DIMS):
        return "unverified", _tr(
            "存在未验证维度（去重探针不可用）→ 结论不得外推，须补齐数据后重评",
            "at least one dimension is unverified (dedup probe unavailable) — "
            "conclusions must not be extrapolated; re-assess once data is available")
    _veto = [(k, scores[k]) for k in _VETO_DIMS
             if isinstance(scores.get(k), int) and scores[k] <= 2]
    if _veto:
        dim, val = min(_veto, key=lambda kv: kv[1])
        return "veto:%s" % dim, _tr(
            "%s仅 %d/5（任一维 ≤2 → 一票否决）" % (_DIM_ZH[dim], val),
            "%s scored %d/5 (any dimension <=2 triggers a veto)" % (_DIM_EN[dim], val))
    if total >= 25:
        return "strongly_recommend", _tr("证据充分、缺口明确，可推进",
                                         "adequate evidence with a clear gap — proceed")
    if total >= 21:
        return "recommend", _tr("总体可行，推进前补齐缺口说明",
                                "generally feasible; document the gap before proceeding")
    if total >= 15:
        return "hold", _tr("存在短板，建议先补强再启动",
                           "there are weak points — strengthen them before starting")
    return "not_recommended", _tr("多项偏弱，暂不建议启动",
                                  "several dimensions are weak — starting is not recommended yet")


# ---------------------------------------------------------------------------
# Cross-checks R1–R7 (rule-based)
# ---------------------------------------------------------------------------
def _cross_checks(picos, missing, pubmed_hits, cochrane_hits, novelty_label,
                  novelty_score=None, probe_used=True, candidates=None):
    """R1–R7 交叉检查。

    规则族统一口径（契约 references/topic-selection.md §R1–R7）：
    **某维度打了高分，但配套证据/预案缺失 → 触发，逼重审该维**。
    触发不等于结论错误，只表示"这一维的支撑不足，必须在报告里点名重新核查过"。

    2026-11-02 修：R3 原实现写成 `novelty_label in ("saturated",)`，
    即"新颖性低就触发"，与契约「新颖性≥4 但没有去重检索证据」**方向相反**。
    后果是双向失效：探针故障打高分时漏报（最该抓的场景），
    而新颖性本已饱和、证据齐全时误报。
    """
    n_sr = (pubmed_hits or 0) + (cochrane_hits or 0)

    # R3 契约口径：新颖性 ≥4（声称这方向几乎没人做过）必须由检索记录兜底。
    _nov_unverified = novelty_score is None
    _nov_high = isinstance(novelty_score, int) and novelty_score >= 4
    _no_evidence = (not probe_used) or (pubmed_hits is None and cochrane_hits is None)
    _r3 = _nov_unverified or (_nov_high and _no_evidence)
    if _nov_unverified:
        _r3_note = _tr("新颖性未验证：去重探针不可用，不得声称方向新颖，须先跑通检索",
                       "novelty unverified: the dedup probe is unavailable — do not claim "
                       "the direction is novel until the search has actually run")
    elif _nov_high and _no_evidence:
        _r3_note = _tr("新颖性 %s/5 却无去重检索记录 —— 高分必须由检索证据支撑" % novelty_score,
                       "novelty %s/5 but no dedup search evidence recorded — a high score "
                       "must be backed by retrieval evidence" % novelty_score)
    else:
        _r3_note = _tr("新颖性 %s/5，已由 %d 篇同类 SR/MA 检索记录支撑" % (novelty_score, n_sr),
                       "novelty %s/5, backed by %d similar SR/MA retrieval records"
                       % (novelty_score, n_sr))

    # R7 契约口径：候选方向必须按「真实缺口」排序（ratio = 窄/宽 PubMed，越小越缺），
    # 且不得把已饱和/泛化方向列为首选。2026-11-02 新增——此前只实现 R1–R6，
    # 但契约 §R7 与 §293 已明确要求，导致「候选排序是否合规」无法被核验。
    _cands = [c for c in (candidates or []) if isinstance(c, dict)]
    if not _cands:
        _r7, _r7_note = False, _tr(
            "未提供候选方向，R7 无法校验（须人工确认排序基于真实缺口）",
            "no candidate directions supplied — R7 cannot be checked; confirm manually "
            "that the ranking is grounded in the real gap")
    else:
        _top = _cands[0]
        _top_ratio = _top.get("ratio")
        _top_v = str(_top.get("verdict") or "").lower()
        _top_sat = _top_v == "saturated" or (
            isinstance(_top_ratio, (int, float)) and _top_ratio >= 0.5)
        _ratios = [c.get("ratio") for c in _cands if isinstance(c.get("ratio"), (int, float))]
        _misordered = any(_ratios[i] > _ratios[i + 1] for i in range(len(_ratios) - 1))
        if _top_sat:
            _r7, _r7_note = True, _tr(
                "首选方向「%s」已饱和（verdict=%s, ratio=%s）—— 须改选真实缺口方向"
                % (_top.get("label") or "—", _top_v or "未标注", _top_ratio),
                "the top candidate \"%s\" is saturated (verdict=%s, ratio=%s) — "
                "pick a direction with a real gap instead"
                % (_top.get("label") or "—", _top_v or "unlabelled", _top_ratio))
        elif _misordered:
            _r7, _r7_note = True, _tr(
                "候选方向未按缺口排序（ratio 非升序：%s）—— 须按 narrow/broad 真实比值重排"
                % _ratios,
                "candidates are not ranked by evidence gap (ratio not ascending: %s) — "
                "re-rank by the real narrow/broad ratio" % _ratios)
        else:
            _r7, _r7_note = False, _tr(
                "首选方向「%s」非饱和（verdict=%s, ratio=%s），排序按缺口升序"
                % (_top.get("label") or "—", _top_v or "未标注", _top_ratio),
                "the top candidate \"%s\" is not saturated (verdict=%s, ratio=%s); "
                "ranking follows ascending gap ratio"
                % (_top.get("label") or "—", _top_v or "unlabelled", _top_ratio))

    checks = [
        {"rule": "R1", "triggered": bool(missing),
         "note": (_tr("PICO 可分解", "PICO can be decomposed") if not missing else
                  _tr("缺失维度 %s，须先明确研究问题" % "、".join(missing),
                      "missing dimension(s): %s — clarify the research question first" % ", ".join(missing)))},
        {"rule": "R2", "triggered": False,
         "note": _tr("默认 pairwise；若涉及 ≥3 同时干预需评估 NMA",
                     "default is pairwise; if ≥3 interventions are compared concurrently, consider NMA")},
        {"rule": "R3", "triggered": _r3, "note": _r3_note},
        {"rule": "R4", "triggered": False,
         "note": _tr("异质性预案（I²>50% 触发亚组）由技能提供",
                     "heterogeneity contingency (subgroup analysis triggered at I²>50%) is provided by the skill")},
        {"rule": "R5", "triggered": False,
         "note": _tr("结局-效应量对齐（时间-事件→HR，二分类→RR/OR）",
                     "outcome–effect-measure alignment (time-to-event → HR, binary → RR/OR)")},
        {"rule": "R6", "triggered": False,
         "note": _tr("PROSPERO 注册列入后续动作", "PROSPERO registration is listed as a follow-up action")},
        {"rule": "R7", "triggered": _r7, "note": _r7_note},
    ]
    return checks


# ---------------------------------------------------------------------------
# Compliance rubric (topic stage)
# ---------------------------------------------------------------------------
def _compliance():
    return {
        "prisma": [
            {"item": "1", "status": "ok", "note": _tr("标题将标识为系统评价/Meta", "the title will identify this as a systematic review/meta-analysis")},
            {"item": "5", "status": "plan", "note": _tr("纳入标准草案（选题阶段）", "draft eligibility criteria (topic stage)")},
            {"item": "9", "status": "gap", "note": _tr("提取表待方案阶段构建", "extraction form to be built at the protocol stage")},
        ],
        "amstar2": [
            {"domain": "protocol", "status": "plan", "note": _tr("PROSPERO 注册应在数据提取前完成", "PROSPERO registration should be completed before data extraction")},
            {"domain": "publication_bias", "status": "ok", "note": _tr("Egger/Begg/trim-fill 由技能提供", "Egger/Begg/trim-and-fill are provided by the skill")},
        ],
        "overall_risk": "yellow",
        "note": _tr("选题阶段预检：2 项待补，方案阶段复检", "topic-stage pre-check: 2 items outstanding, re-check at the protocol stage"),
    }


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------
def assess(topic, picos=None, missing=None, dedup=None, registry=None, rct=None,
           clinical_override=None, prospero=None, curation=None, topic_en=None,
           lang="zh", candidates=None,
           heterogeneity_override=None, reproducibility_override=None,
           heterogeneity_sources=None, grey_risk=None):
    """Build the full local topic assessment.

    Args:
        topic: original topic string.
        picos: dict {P,I,C,O,S} (from _infer_picos).
        missing: list of missing PICOS keys.
        dedup: literature_probe.dedup_probe result (real Cochrane/PubMed hits)
               or a flat {cochrane, pubmed} dict.
        registry: registry_probe result {total, sample, status} (real CT.gov).
        clinical_override: optional int (0-5) OR dict {"score":int,"rationale":str}
               supplied by LLM/coze for the judgment dimension; when present,
               clinical is NOT flagged needs_human (tag="coze") and rationale kept.
        curation: optional dict {"recommend":bool,"reason":str} from coze topic
               curation; rendered as a separate panel in the web UI.
        heterogeneity_override / reproducibility_override: optional int (0-5)
               or {"score":int,"rationale":str} to override F4/F6 (e.g. from
               enrichment or an LLM that has seen the protocol).
        heterogeneity_sources: optional int — number of distinct heterogeneity
               source categories (from enrichment); >=3 downgrades F4.
        grey_risk: optional str ("high") — grey-literature risk flag for F6.
        topic_en: optional English search term; PROSPERO probe uses this
                  for the manual-check URL instead of the raw Chinese topic.
        candidates: optional list of candidate directions
                  [{label, ratio, narrow_pubmed, cochrane, verdict, disposition}]
                  used by R7 to verify the ranking is grounded in the real gap
                  (ascending narrow/broad ratio, saturated direction must not be top).

    Returns: assessment dict aligned with generate_topic_report schema.
    """
    _LANG.set("en" if str(lang or "zh").lower().startswith("en") else "zh")
    picos = picos or {}
    missing = missing or []
    cochrane_hits, pubmed_hits = _extract_dedup_counts(dedup)
    registry_total = _registry_total(registry)
    rct_total = _rct_total(rct)
    # 2026-10-30：统一「可纳入原始研究数」代理——已发表 RCT 文献数优先，
    # 交叉 ClinicalTrials.gov 注册数；两者都不可用时退回 unverified。
    primary_total, primary_source = _primary_total(registry_total, rct_total,
                                                  pubmed_hits, cochrane_hits)

    data_s, data_conf, data_note = _score_data(primary_total, pubmed_hits, cochrane_hits, primary_source)
    fea_s, fea_note = _score_feasibility(primary_total, pubmed_hits, missing, primary_source)
    cli_s, cli_needs, cli_note, cli_rationale = _score_clinical(topic, clinical_override)
    het_s, het_label, het_note = _score_heterogeneity(
        primary_total, pubmed_hits, missing, heterogeneity_sources)
    het_s, het_note = _apply_override(het_s, heterogeneity_override, het_note)

    # PROSPERO 自动检索（真实尝试 + 优雅降级；上游故障时不编造数据）
    # 2026-09-25：优先用英文检索词（PROSPERO 是英文注册库，中文 topic 检索≈0 命中）
    if isinstance(prospero, dict) and prospero.get("status") in ("available", "unavailable"):
        _prospero = prospero
    else:
        try:
            import prospero_probe
            _prospero = prospero_probe.probe(topic_en or topic, picos=picos)
        except Exception as _pe:  # noqa: BLE001
            _prospero = {"status": "unavailable", "hit_count": None, "sample": [],
                         "error": "probe import failed: %s" % _pe,
                         "manual_url": None, "note": ""}
    if _prospero.get("status") == "available":
        _prospero_line = _tr("已自动检索：命中 %s 项已注册方案（来源 %s）" % (
            _prospero.get("hit_count"), _prospero.get("source")),
            "auto-searched: %s registered protocols found (source: %s)" % (
            _prospero.get("hit_count"), _prospero.get("source")))
    else:
        _pu = _prospero.get("manual_url") or (
            "https://www.crd.york.ac.uk/prospero/#searchadvanced?search="
            + __import__("urllib.parse").parse.quote(topic))
        _prospero_line = _tr("自动检索暂不可用（%s）；手动核查：%s" % (
            (_prospero.get("error") or "上游故障"), _pu),
            "auto-search unavailable (%s); check manually: %s" % (
            (_prospero.get("error") or "upstream failure"), _pu))

    rep_s, rep_label, rep_note = _score_reproducibility(_prospero, grey_risk)
    rep_s, rep_note = _apply_override(rep_s, reproducibility_override, rep_note)

    # 新颖性 / 饱和评分（2026-11-06 重构）：以广口径（Europe PMC 交叉对照）为主导，
    # PROSPERO 已在上方位解析完毕，此处并入精确下限（Cochrane+PROSPERO）。
    _precise_n, _broad_n, _cl_n, _pro_n = _novelty_counts(dedup, _prospero)
    nov_s, nov_label, nov_note = _score_novelty(dedup, _prospero)

    # 2026-11-02：六维评分（新增 F4 异质性可控性 / F6 偏倚与可重复性）。
    # 未验证维度（值 None）不参与总分，同时输出 total_max 让渲染层知道分母
    # （六维满分 30，缺维则按实际维度数）。
    _dims = ("clinical", "feasibility", "data", "novelty",
             "heterogeneity", "reproducibility")
    _vals = {"clinical": cli_s, "feasibility": fea_s, "data": data_s,
             "novelty": nov_s, "heterogeneity": het_s, "reproducibility": rep_s}
    _scored = [k for k in _dims if isinstance(_vals.get(k), int)]
    scores = dict(_vals)
    scores["total"] = sum(_vals[k] for k in _scored)
    scores["total_max"] = 5 * len(_scored)
    verdict_key, verdict_note = _verdict(scores["total"], scores)
    cross_checks = _cross_checks(picos, missing, pubmed_hits, cochrane_hits, nov_label,
                                 novelty_score=nov_s,
                                 probe_used=nov_label != "unverified",
                                 candidates=candidates)

    # dedup paragraph
    cochrane_txt = ("%s Cochrane reviews" % cochrane_hits) if cochrane_hits is not None else _tr("未探针", "not probed")
    pubmed_txt = _tr("%s 篇 SR/MA（近 5 年）" % pubmed_hits, "%s SR/MA (last 5 years)" % pubmed_hits) if pubmed_hits is not None else _tr("未探针", "not probed")
    pros_url = ("https://www.crd.york.ac.uk/prospero/#searchadvanced"
                "?search=%s" % urllib_parse_quote(topic))
    if nov_label == "saturated":
        near_dup = _tr("高饱和，须明确增量以避免近重复拒稿", "highly saturated; a clear increment is needed to avoid rejection for near-duplication")
        increment = _tr("需提出既往综述未覆盖的亚组/人群/结局作为增量", "propose a subgroup/population/outcome not covered by existing reviews as the increment")
    elif nov_label == "caution":
        near_dup = _tr("存在同类综述，须差异化", "similar reviews exist; differentiate")
        increment = _tr("明确与现有综述的差异点", "state explicitly how this differs from existing reviews")
    elif nov_label == "empty":
        near_dup = _tr("暂无近重复风险（但需警惕数据不足）", "no near-duplication risk (but watch out for insufficient data)")
        increment = _tr("空白方向，先确认是否有足够原始研究（k≥2）", "blank direction — first confirm there are enough primary studies (k≥2)")
    else:
        near_dup = _tr("暂无近重复风险", "no near-duplication risk")
        increment = _tr("真实缺口方向，常规推进", "genuine gap — proceed as usual")

    dedup = {
        "prospero": _prospero_line,
        "cochrane": cochrane_txt,
        "pubmed": pubmed_txt,
        "non_english": _tr("未覆盖（英文文献为主，按需手动补中文库）", "not covered (English literature dominates; add Chinese databases manually if needed)"),
        "near_duplicate": near_dup,
        "increment": increment,
    }

    gap = {
        "verdict": nov_label,
        "label": _tr(GAP_ZH.get(nov_label, nov_label), GAP_EN.get(nov_label, nov_label)),
        "probe_used": (_cl_n is not None or _pro_n is not None or _broad_n is not None),
        "precise_n": _precise_n,
        "broad_n": _broad_n,
        "cochrane_hits": _cl_n,
        "pros_pero_hits": _pro_n,
        "summary": nov_note,
    }

    # 2026-10-25：注册库 0 命中但文献库已有大量同类 SR/MA 时，不能写「约 0 项注册试验」——
    # 与「同类 SR/MA 已饱和」并列会自相矛盾，改为如实标注待核实。
    _sr_n = (pubmed_hits or 0) + (cochrane_hits or 0)
    if primary_total == 0 and _sr_n >= 20:
        expected = _tr("待核实（注册库未命中，但文献库已有 %d 篇同类 SR/MA）" % _sr_n,
                       "to be verified (no registry hits, but %d similar SR/MA in the literature)" % _sr_n)
    elif primary_total is not None:
        _src = (_tr("已发表 RCT", "published RCT") if primary_source == "rct"
                else _tr("注册试验", "registered trials"))
        expected = _tr("约 %s 项%s / 预期可纳入研究" % (primary_total, _src),
                       "about %s %s / expected includable studies" % (primary_total, _src))
    else:
        expected = _tr("未探针，预期研究数未知", "not probed; expected study count unknown")

    compliance = _compliance()

    assessment = {
        "topic": topic,
        "scores": scores,
        "clinical_rationale": cli_rationale,
        "score_anchors": {
            "clinical": cli_note,
            "feasibility": fea_note,
            "data": data_note,
            "novelty": nov_note,
            "heterogeneity": het_note,
            "reproducibility": rep_note,
        },
        "evidence_tags": {
            "clinical": "coze" if not cli_needs else "judgment",
            "feasibility": data_conf if data_conf != "unverified" else "unverified",
            "data": data_conf,
            "novelty": "probe" if gap["probe_used"] else "unverified",
            "heterogeneity": het_label,
            "reproducibility": rep_label,
        },
        "verdict": verdict_key if not verdict_key.startswith("veto") else "veto",
        "verdict_raw": verdict_key,
        "verdict_note": verdict_note,
        "cross_checks": cross_checks,
        "dedup": dedup,
        "gap": gap,
        "expected_studies": expected,
        "compliance": compliance,
        "prospero": {
            "status": _prospero.get("status"),
            "hit_count": _prospero.get("hit_count"),
            "sample": _prospero.get("sample") or [],
            "error": _prospero.get("error"),
            "source": _prospero.get("source"),
            # 2026-10-25：新版 PROSPERO 探针会回报实际生效的检索式，
            # 前端挂在命中数的 title 上，便于用户核对「51 条」是按什么口径查出来的。
            "query_used": _prospero.get("query_used"),
            "manual_url": _prospero.get("manual_url"),
            "note": _prospero.get("note") or "",
            "register_before_extraction": _tr("PROSPERO 注册应在数据提取前完成（AMSTAR-2 要求）",
                                              "PROSPERO registration should be completed before data extraction (AMSTAR-2 requirement)"),
        },
        "curation": curation,
        "assessed_on": datetime.date.today().isoformat(),
        "local": True,
        "note": _tr(
            "本地确定性评估：数据/新颖性/方法可行性/异质性/可重复性由真实探针（Europe PMC + "
            "ClinicalTrials.gov + PROSPERO 状态）驱动；临床价值维度"
            + ("已由 Coze/LLM 评估覆盖" if not cli_needs else
               "属判断项，默认中值并标注需人工/LLM 确认（可用 clinical_override 由 Coze 覆盖）")
            + "。",
            "Local deterministic assessment: data / novelty / feasibility / heterogeneity / "
            "reproducibility are driven by real probes (Europe PMC + ClinicalTrials.gov + "
            "PROSPERO status); the clinical-value dimension "
            + ("was assessed by Coze/LLM" if not cli_needs else
               "is a judgement item, defaulted to the mid-point and flagged for manual/LLM confirmation "
               "(Coze can override it via clinical_override)")
            + "."),
    }
    return assessment


def urllib_parse_quote(s):
    import urllib.parse
    return urllib.parse.quote(s)


if __name__ == "__main__":
    import json as _json
    import sys
    _t = sys.argv[1] if len(sys.argv) > 1 else "SGLT2 inhibitors heart failure"
    _a = assess(_t, picos={}, missing=[], dedup=None, registry=None)
    print(_json.dumps(_a, ensure_ascii=False, indent=2))
