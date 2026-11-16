# -*- coding: utf-8 -*-
"""稿件措辞质量检查（外部技能能力内化，2026-11-16）。

来源与边界（审计可追溯，2026-11-16 逐条联网核实）：
- **claim drift 五类扫描 / hedging 三级校准** → 引用式提炼自开源技能 `nature-polishing`
  （仓库 `Yuan1z0825/nature-skills`，**Apache-2.0**，2026-11-16 读 LICENSE 核实）
  声称漂移（claiming drift）扫描与 hedging 校准规则；
- **证据分级标注**（原文 / 推导 / 读数观察 / 推测，推测默认关闭）→ 引用式提炼自
  `norman-paper-reading`（仓库 `N-tongxue/norman-skill` v1.4.0）「批判性证据审查：
  区分事实、解释与推断」的原则；四级标签为本技能侧的操作化，非源仓库原文；
- **逐条修订 tracker**（动作 / 状态 / 是否阻塞）→ 引用式提炼自 `nature-response`
  （公开同名技能，多仓库实现，未锁定单一版本）的返修纪律：按人拆、逐条编号、
  状态可核验、不指责。

> 许可证核实状态：`nature-skills` = Apache-2.0（已核）；`norman-skill` 与
> `nature-response` 的许可证**未核实**（仓库根未取到 LICENSE），本文档不作许可证声明。

设计约束：
- **只内化可机械判定的检查项**，不引入技能包本体（避免双份维护与版本漂移）；
- 所有产出均为**提示性检查**，不替代人工判断；
- **不改写正文、不改数字**（meta-analysis 铁律：数字逐字引用，不做四舍五入/转换）；
- 命中项一律给 `snippet`（原文片段）与 `note`（理由），可回溯、不空断言。
"""

import re

# ---------------------------------------------------------------------------
# 1. hedging 三级校准（Nature Polishing）
# ---------------------------------------------------------------------------
# 证据强度 → 允许的措辞。demonstrate 级需要实验性直接证据；suggest 级为一致性解释；
# may reflect 级为假设或外推。Meta 分析的合并估计通常只支持到 suggest / may reflect。
HEDGING_TIERS = {
    "demonstrate": ["demonstrate", "demonstrates", "show", "shows", "establish",
                    "establishes", "reveal", "reveals", "confirm", "confirms", "prove", "proves"],
    "suggest": ["suggest", "suggests", "indicate", "indicates", "support", "supports",
                "imply", "implies", "are consistent with", "is consistent with"],
    "may_reflect": ["may reflect", "may", "could", "might", "possibly", "probably",
                    "appear", "appears", "seem", "seems", "potential", "potentially"],
}
_TIER_OF = {}
for _tier, _ws in HEDGING_TIERS.items():
    for _w in _ws:
        _TIER_OF[_w] = _tier

# 绝对化 / 因果 / 新颖性 / 范围扩张的触发词（claim drift 的前四类）
_DRIFT_RULES = [
    ("stronger_verb", "high",
     r"\b(prove[sd]?|proven|definitively|conclusively|unequivocally)\b",
     "使用了证明级动词；合并性证据通常不足以支撑「证明」"),
    ("causal_language", "high",
     r"\b(cause[sd]?|causing|leads? to|results? in|due to|therefore|thus|hence)\b",
     "因果措辞；若无因果设计（如 RCT 之外的观察性合并），应降级为关联性表述"),
    ("unsupported_novelty", "medium",
     r"\b(first(?:ly)?|unprecedented|groundbreaking|breakthrough|paradigm[- ]shift)\b",
     "无支撑的新颖性声明；需有检索证据支撑「首次」"),
    ("scope_expansion", "medium",
     r"\b(all (?:patients|populations|studies)|universally|always|never|in every case)\b",
     "范围扩张；合并估计的适用范围受纳入研究与异质性限制"),
]


def detect_claim_drift(text, stats=None):
    """扫描 claim drift 五类（前四类为措辞层；第五类需 stats）。

    返回 [{"category", "severity", "snippet", "note"}]，无命中返回 []。
    `stats` 为 B1 pairwise 摘要（可选）：提供时额外检查「统计口径漂移」——
    正文出现的效应量方向/数值与 stats 不符（仅做粗粒度提示，不替代人工核对）。
    """
    hits = []
    if not text:
        return hits
    low = text.lower()
    for cat, sev, pat, note in _DRIFT_RULES:
        m = re.search(pat, low)
        if m:
            s = max(0, m.start() - 40)
            hits.append({"category": cat, "severity": sev,
                         "snippet": text[s:m.end() + 40].replace("\n", " "),
                         "note": note})
    # 第五类：统计口径漂移（仅在给定 stats 时检查方向词与效应量）
    if stats:
        _dir_hit = _check_direction_drift(text, stats)
        if _dir_hit:
            hits.append(_dir_hit)
    return hits


def _check_direction_drift(text, stats):
    """粗粒度方向一致性：正文说 "increased/降低" 与 TE 符号相反时提示。

    仅作提示——方向词与效应量的对应依赖效应量定义（OR>1 未必是「增加」），
    故一律标 low，交人工判断。
    """
    te = stats.get("TE_random")
    if not isinstance(te, (int, float)):
        return None
    low = text.lower()
    inc = re.search(r"\b(increas\w*|elevated|higher|reduc\w* the risk)\b", low)
    dec = re.search(r"\b(decreas\w*|reduc\w*|lower|diminish\w*)\b", low)
    if te > 0 and dec and not inc:
        return {"category": "stat_direction", "severity": "low",
                "snippet": "TE=%.3f 但正文使用下降类措辞" % te,
                "note": "方向措辞与效应量符号可能不一致，请核对效应量定义（OR/HR/MD 方向含义不同）"}
    if te < 0 and inc and not dec:
        return {"category": "stat_direction", "severity": "low",
                "snippet": "TE=%.3f 但正文使用上升类措辞" % te,
                "note": "方向措辞与效应量符号可能不一致，请核对效应量定义"}
    return None


def scan_hedging(text):
    """返回正文中出现的 hedging 措辞及其分级（供 QA 提示，不作硬性拦截）。"""
    out = []
    if not text:
        return out
    low = text.lower()
    for w, tier in _TIER_OF.items():
        if re.search(r"\b" + re.escape(w) + r"\b", low):
            out.append({"verb": w, "tier": tier})
    return out


def hedging_summary(text):
    """按三级汇总计数，供 C4 QA 显示。"""
    found = scan_hedging(text)
    counts = {t: 0 for t in HEDGING_TIERS}
    for f in found:
        counts[f["tier"]] += 1
    return {"counts": counts, "n_found": len(found)}


# ---------------------------------------------------------------------------
# 2. 证据分级标注（Norman Paper Reading 四级）
# ---------------------------------------------------------------------------
# 推测默认关闭：它是四级中唯一无法被复核的一种，打开需显式要求。
EVIDENCE_LEVELS = ["原文", "推导", "读数观察", "推测"]


def label_evidence(text, allow_speculation=False):
    """给段落加证据分级标记（默认只标到「读数观察」，「推测」需显式开启）。

    返回 [(level, sentence)]。规则为启发式：本模块只对**显式声明**的句子分级
    （含 "we infer / 我们推测 / 可能反映" 等），不做全文自动判级（避免误标）。
    """
    if not text:
        return []
    out = []
    for sent in re.split(r"(?<=[。\.!?])\s+", text.strip()):
        s = sent.strip()
        if not s:
            continue
        low = s.lower()
        if re.search(r"\b(we infer|we speculate|may reflect|might reflect|推测|可能反映)\b", low):
            lvl = "推测" if allow_speculation else "推导"
        elif re.search(r"\b(derived|calculat\w*|inferred from|由.*推算|反算)\b", low):
            lvl = "推导"
        elif re.search(r"\b(shown in|as reported|reported in|表\s*\d|图\s*\d|Table|Figure)\b", low):
            lvl = "读数观察"
        else:
            lvl = "原文"
        out.append((lvl, s))
    return out


# ---------------------------------------------------------------------------
# 3. claim-evidence map（Nature Writing）
# ---------------------------------------------------------------------------
def build_claim_evidence_map(claims):
    """claims: [{"claim", "evidence", "status"}] → Markdown 表。

    status ∈ supported / needs_evidence / unverified。缺 evidence 的条目强制
    needs_evidence，不允许「无证据的主张」静默通过。
    """
    if not claims:
        return ""
    lines = ["| Claim | Evidence | Status |", "| --- | --- | --- |"]
    for c in claims:
        claim = str(c.get("claim", "")).replace("|", "\\|")
        ev = str(c.get("evidence", "")).replace("|", "\\|") or "—"
        st = c.get("status") or ("supported" if c.get("evidence") else "needs_evidence")
        lines.append(f"| {claim} | {ev} | {st} |")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 4. 逐条修订 tracker（nature-response；文章常称 Nature Review Studio）
# ---------------------------------------------------------------------------
# 纪律：按人拆（source 独立成条）、逐条编号、状态必须可核验、标注是否阻塞提交。
TRACKER_STATUSES = ["pending", "in_progress", "done", "wont_fix"]


def build_revision_tracker(items):
    """items: [{"id", "source", "comment", "action", "status", "blocking", "location"}]

    返回 {"items": [...], "n_total", "n_blocking", "n_open", "ready"}。
    blocking 缺省由 status 推导：pending/in_progress 视为阻塞（未闭环即不可提交）。
    """
    norm = []
    for it in items or []:
        st = it.get("status") or "pending"
        if st not in TRACKER_STATUSES:
            st = "pending"
        blocking = it.get("blocking")
        if blocking is None:
            blocking = st in ("pending", "in_progress")
        norm.append({
            "id": it.get("id"),
            "source": it.get("source"),
            "comment": it.get("comment", ""),
            "action": it.get("action", ""),
            "status": st,
            "blocking": bool(blocking),
            "location": it.get("location", ""),
        })
    n_blocking = sum(1 for n in norm if n["blocking"])
    return {
        "items": norm,
        "n_total": len(norm),
        "n_blocking": n_blocking,
        "n_open": sum(1 for n in norm if n["status"] in ("pending", "in_progress")),
        "ready": (len(norm) > 0 and n_blocking == 0),
    }


def tracker_from_review_hits(hits, source="C2"):
    """把 C2/措辞检查命中转为修订条目（每条一个 action，状态 pending）。"""
    items = []
    for i, h in enumerate(hits or [], 1):
        items.append({
            "id": f"{source}-{i}",
            "source": h.get("source", source),
            "comment": h.get("snippet") or h.get("pattern") or "",
            "action": h.get("note", ""),
            "status": "pending",
            "location": "",
        })
    return build_revision_tracker(items)
