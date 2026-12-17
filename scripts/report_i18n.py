#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""报告叙述内容的集中式语言归一（2026-12-13）。

## 为什么需要这一层（根因）

英文报告里残留中文，来自三个不同的层：
  1. 静态标签（"维度"/"Dimension"）——生成脚本用 _L(zh,en) 处理，本来就是对的；
  2. LLM 实时生成内容——prompt 带 user_language，大部分正确；
  3. **采集时固化的自由文本**——score note / cross-check note / verdict_note /
     gap label / compliance note 等，是快评时用当时的界面语言生成后写进结果的。
     深入评估复用快评结果时，即使界面切到 en，这些文本仍是中文。

第 3 层是"反复改反复出错"的病根：i18n 词表只负责拼接固定标签，翻不了自由文本；
而逐个词打补丁永远追不上新的中文句子。本模块在**渲染入口的数据层**统一处理：
  - 遍历叙述性字段（只动内容，不碰 title/topic 原始输入、数字、状态枚举）；
  - 固定句式先用词表精确替换（零成本、100% 准确）；
  - 剩余中文自由文本一次性打包送 LLM 译成英文（一次调用覆盖全文），带磁盘缓存；
  - 全程 fail-soft：翻译失败保留原文，绝不阻断报告生成。

## 用法

    from report_i18n import localize_report_data
    d = localize_report_data(d, lang="en", llm_config=cfg)   # 在 build 前调用

Python 3.8+ 标准库；LLM 通道复用 adapters/v2_llm_client（与报告生成同源）。
"""

import hashlib
import json
import os
import re as _re

_CJK = _re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")


def has_cjk(s):
    return bool(_CJK.search(str(s or "")))


# ---------------------------------------------------------------------------
# 1) 固定句式词表：精确整句 / 高频片段 → 英文。零成本、确定性。
#    键为规范化的中文（去空格），值为英文。整句命中优先，片段次之。
# ---------------------------------------------------------------------------
_PHRASE_EXACT = {
    "由大模型判断覆盖": "overridden by LLM judgment",
    "由大模型覆盖": "overridden by LLM",
    "由 LLM/Coze 评估覆盖": "overridden by LLM assessment",
    "由技能提供": "provided by the skill",
    "由大模型提供": "provided by the LLM",
    "真实缺口": "a genuine gap",
    "近空白（新颖但可能数据不足，需警惕 k<2）": "near-blank (novel but possibly data-poor; beware k<2)",
    "暂无近重复风险": "no near-duplicate risk at present",
    "首选": "primary", "次选": "secondary", "放弃": "discard",
    "默pairwise": "default pairwise", "默认 pairwise": "default pairwise",
    "触发亚组": "triggers subgroup analysis",
    "逐篇核对": "checked study by study",
    "无法校验": "cannot be verified",
    "缺失维度": "missing dimensions",
    "须先明确研究问题": "clarify the research question first",
    "真实缺口方向": "genuine-gap direction",
    "常规推进": "proceed as usual",
    "近5年": "last 5 years", "近 5 年": "last 5 years",
    "全年份": "all years", "不含时间窗": "no time window",
    "兜底": "fallback", "主口径": "primary caliber", "宽口径": "loose caliber",
    "精度提示": "precision note", "不扣分": "no score deduction",
    "补全可提升方案精度": "completing them improves protocol precision",
    "出版类型": "publication type", "严格口径": "strict caliber",
    "加权综合": "weighted composite", "加权": "weighted",
    "设为主": "set as primary", "预设亚组": "prespecified subgroup",
    "待方案阶段构建": "to be built at protocol stage",
    "选题阶段预检": "precheck at topic-selection stage",
    "方案阶段复检": "recheck at protocol stage",
    "项待补": "items to complete", "项已发表": "published",
    # 常见整句模式（数字用占位，词表按片段处理，剩余交给 LLM）
    "原始研究较充足": "sufficient primary studies",
    "原始研究充足": "sufficient primary studies",
    "原始研究基本够用": "primary studies largely sufficient",
    "原始研究可能不足": "primary studies may be insufficient",
    "具备分层分析条件": "sufficient for subgroup analysis",
    "同类 SR/MA 已": "similar SR/MA studies:",
    "已发表 RCT": "published RCTs",
    "项注册方案": "registered protocols", "篇": "studies", "项": "items",
    "约": "about", "篇同类": "similar studies",
    "补齐": "complete", "补全": "complete",
    "给药方案": "dosing regimen", "剂量趋势": "dose trend",
    "随机效应模型互换": "random-effects model swap",
    "留一法": "leave-one-out", "逐一剔除单项研究": "remove one study at a time",
    "合并前须检验剂量趋势": "test dose trend before pooling",
    "按 PICOS 与常规做法给出的预案": "a plan based on PICOS and standard practice",
    "方案阶段须按实际纳入研究裁剪": "trim at protocol stage per actually included studies",
    "写明每个亚组的临床理由": "state the clinical rationale for each subgroup",
    "预后": "prognosis", "时间-事件": "time-to-event", "二分类": "binary",
    "连续变量": "continuous", "时间": "time", "事件": "event",
    "疗效": "efficacy", "安全性": "safety", "患者报告": "patient-reported",
    "对标": "versus", "本题差异": "difference of this topic",
    "首选/次选/放弃": "primary / secondary / discard",
    "无注册方案": "no registered protocol",
    "自动检索暂不可用": "auto-search temporarily unavailable",
    "手动核查": "check manually", "未探针": "not probed",
    "未覆盖": "not covered", "按需手动补中文库": "add Chinese databases manually if needed",
    "英文文献为主": "mostly English-language literature",
    # PICO 启发式占位（internal sentinel）：内部仍是中文哨兵（picos_confirm_gate /
    # block_a 检索跳过依赖它），仅在 EN 报告渲染层替换为英文显示。
    "（疑似含对照，待确认）": "(comparator suspected, to be confirmed)",
    "（待填）": "(to be filled)",
    # 16:44 E2E §二-C：深入报告 meta_type/search_strategy/next_actions 快评快照
    # 固定串离线英译（这些字段走快照非空分支，_L() 不执行）。
    "pairwise（默认；PICOS 未给出对照，无法判定臂数）":
        "pairwise (default; no comparator given in PICOS, number of arms cannot be determined)",
    "实际检索式（本次探针回显）": "Actual search queries (echoed from this run's probes)",
    "结局 O 不进检索式（自由词噪声大）；研究设计 S 由出版类型过滤覆盖":
        "Outcome O is not in the search (free-text noise); study design S is covered by publication-type filters",
    "未提供（PICOS 缺 P/I，无法生成检索式）":
        "not provided (PICOS lacks P/I, cannot generate a search query)",
    "在 PROSPERO 预注册本方案（须在数据提取前完成，AMSTAR-2 要求）":
        "Pre-register this protocol in PROSPERO (before data extraction, required by AMSTAR-2)",
    "按 §5 列出的已有同类 SR/MA 逐篇核对，写明本题相对它们的增量":
        "Check each same-topic SR/MA listed in §5 and state this topic's increment over them",
    "补齐 PICOS 缺失维度：": "Complete missing PICOS elements: ",
    "补齐合规预检待办项（方案阶段复检）：": "Complete pending compliance pre-check items (recheck at protocol stage): ",
    "原题按 §7/§8 收窄人群或换结局后重评": "Narrow the original population or change the outcome per §7/§8, then re-assess",
    "增量确认后运行 A2 系统检索（PubMed / Europe PMC / Cochrane），导出题录供筛选":
        "After confirming the increment, run the A2 systematic search (PubMed / Europe PMC / Cochrane) and export records for screening",
    "方案阶段按 PRISMA 2020 / AMSTAR-2 复检合规项":
        "Recheck compliance items against PRISMA 2020 / AMSTAR-2 at the protocol stage",
    "核对 PROSPERO 已匹配的 ": "Review the ",
    " 项注册方案，写明本题与它们的差异后再注册":
        " matching PROSPERO protocols and state how this topic differs before registering",
    "已有 ": "There are ", "篇同类 SR/MA": " same-topic SR/MA studies",
    "原题须先修正「": "First fix the ", "」维度后再推进": " dimension in the original topic before proceeding",
    "新颖性": "novelty", "维度": " dimension",
    "一票否决指原题不能直接做，非本方向不可做":
        "a veto means the original topic cannot proceed as-is, not that the direction is ruled out",
    # 17:54 E2E 回执 §二-2：深入报告 §14 Next Actions 两行 action 快照残留。
    # 真因：这两句 generate_topic_report._derive_risks() 用 _L(zh,en) 生成，
    # 但在 d 里已有快评快照（非空）时 `_L()` 不执行，快照中文漏到渲染；
    # 与 16:44 meta_type/search_strategy 同类。快照里数字已固化（3/5、62），
    # 故按「固定前缀 + 固定后缀」片段离线英译，数字原位保留。
    "数据可得性 ": "Data availability ",
    "：可纳入原始研究偏少，合并效应量置信区间可能过宽，结论稳健性须谨慎表述":
        ": few eligible primary studies; pooled CI may be wide — state conclusions cautiously",
    # 数字紧跟时整段前缀先翻（长片段优先，数字原样保留）。
    "数据可得性 3/5": "Data availability 3/5", "数据可得性 2/5": "Data availability 2/5",
    "数据可得性 1/5": "Data availability 1/5",
    "篇同类 SR/MA：增量不清晰会被判近重复，须在人群/干预/结局层面给出可核对的差异":
        " same-topic SR/MA studies: an unclear increment risks a near-duplicate judgement — specify verifiable differences at the population/intervention/outcome level",

    # 叙述字段内全角标点（仅白名单字段命中，标题/原始输入在 _SKIP_KEYS 豁免）
    "，": ", ", "；": "; ", "、": ", ", "：": ": ", "（": " (", "）": ") ", "。": ". ",
}
# 长片段优先，避免短词先替换破坏长句
_PHRASE_ORDER = sorted(_PHRASE_EXACT.keys(), key=len, reverse=True)


def _apply_phrase_map(text):
    """整句/片段词表替换；返回 (替换后文本, 是否仍含中文)。"""
    if not text or not has_cjk(text):
        return text, False
    out = str(text)
    for k in _PHRASE_ORDER:
        if k in out:
            out = out.replace(k, _PHRASE_EXACT[k])
    return out, has_cjk(out)


# ---------------------------------------------------------------------------
# 2) 叙述字段路径：只翻这些"内容"字段；title/topic/picos 原始输入绝不翻译。
#    用 glob 式路径匹配（** 任意层级，* 单段）。
# ---------------------------------------------------------------------------
_NARRATIVE_KEYS = {
    "note", "notes", "rationale", "clinical_rationale", "verdict_note",
    "summary", "gap_summary", "expected_studies", "risk_alert", "scope_warning",
    "label", "gap_label", "anchor", "reason", "advice", "detail", "caliber",
    "near_duplicate", "increment", "non_english", "register_before_extraction",
    "translation_hits", "disposition",
    # 重构路径 Part Two 的叙述字段（2026-12-13 实测补齐）
    "caveats", "subgroups", "sensitivity", "differential_vs", "ruled_out",
    "why", "to", "analysis", "direction_check", "outcome", "recommended",
    "primary_outcome", "secondary_outcome", "basis", "search_query",
    # 16:44 E2E：深入报告 §11 分析类型 / §11 检索策略 / §14 后续步骤仍是中文。
    # 真因：这些字段在 d 里已有快评快照（非空），generate_topic_report 的
    # `if not d.get()` 判假 → _L() 分支不执行；而它们此前不在本白名单，
    # localize_report_data 收集不到 → 快照中文一路漏到渲染。纳入白名单后
    # 无论来源（派生 or 快照）统一由词表 + LLM 兜底英译。
    "meta_type", "meta_type_rationale", "search_strategy", "background",
    "next_actions",
}
# 结构键：这些是枚举/状态/数字，其值即便有中文也不送翻译（避免误伤）
_SKIP_KEYS = {
    "title", "topic", "topic_en", "picos", "picos_zh", "picos_en",
    "rule", "status", "verdict", "confidence", "engine", "model", "domain",
    "item", "score", "hits", "year", "total", "dimension", "source", "date",
}
# score_anchors 的值都是叙述文本
_ANCHOR_CONTAINERS = {"score_anchors", "anchors", "evidence_tags"}


def _walk_collect(obj, path, cjk_items, skipped, narrative_list=False):
    """收集需要翻译的 (path, text)。

    narrative_list=True 表示当前 list 的父键是叙述字段（如 caveats/ruled_out），
    其字符串元素都要翻译。
    """
    if isinstance(obj, dict):
        for k, v in obj.items():
            kl = str(k).lower()
            if kl in _SKIP_KEYS:
                if isinstance(v, str) and has_cjk(v):
                    skipped.append((path + "." + str(k), v))
                continue
            if kl in _ANCHOR_CONTAINERS and isinstance(v, dict):
                # score_anchors 的子键（clinical/data/...）是维度名，不是叙述字段名，
                # 其**值**才是要翻译的文本。直接收集，不再按 _NARRATIVE_KEYS 过滤。
                for ak, av in v.items():
                    if isinstance(av, str) and has_cjk(av):
                        cjk_items.append((path + "." + str(k) + "." + str(ak), av))
                continue
            is_narr = kl in _NARRATIVE_KEYS
            if is_narr and isinstance(v, str):
                if has_cjk(v):
                    cjk_items.append((path + "." + str(k), v))
                continue
            # 叙述字段若是 list（caveats/ruled_out/subgroups...），其字符串元素都翻
            if is_narr and isinstance(v, list):
                for i, item in enumerate(v):
                    if isinstance(item, str) and has_cjk(item):
                        cjk_items.append(("%s.%s[%d]" % (path, k, i), item))
                    elif isinstance(item, dict):
                        _walk_collect(item, "%s.%s[%d]" % (path, k, i),
                                      cjk_items, skipped)
                continue
            _walk_collect(v, path + "." + str(k), cjk_items, skipped)
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            if narrative_list and isinstance(v, str):
                if has_cjk(v):
                    cjk_items.append(("%s[%d]" % (path, i), v))
            else:
                _walk_collect(v, "%s[%d]" % (path, i), cjk_items, skipped)
    # 其它标量：不处理


def _set_by_path(root, dotted, value):
    """按 'a.b[0].c' 路径回写；失败静默（不阻断）。"""
    parts = _re.findall(r"[^.\[\]]+|\[\d+\]", dotted)
    cur = root
    try:
        for p in parts[:-1]:
            if p.startswith("["):
                cur = cur[int(p[1:-1])]
            else:
                cur = cur[p]
        last = parts[-1]
        if last.startswith("["):
            cur[int(last[1:-1])] = value
        else:
            cur[last] = value
    except Exception:
        pass


# ---------------------------------------------------------------------------
# 3) LLM 兜底翻译：一次调用翻译全部剩余中文片段；磁盘缓存。
# ---------------------------------------------------------------------------
_CACHE_ENV = "META_WB_LOCAL_DIR"
_CACHE_FILE = "report_i18n_cache.json"
_MEM = {}


def _cache_path():
    base = os.environ.get(_CACHE_ENV)
    if not base:
        base = os.path.join(os.environ.get("LOCALAPPDATA")
                            or os.environ.get("TEMP") or os.path.expanduser("~"),
                            "meta-analysis-wb")
    return os.path.join(base, _CACHE_FILE)


def _load_cache():
    try:
        with open(_cache_path(), "r", encoding="utf-8") as f:
            c = json.load(f)
        return c if isinstance(c, dict) else {}
    except Exception:
        return {}


def _save_cache(c):
    try:
        p = _cache_path()
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            json.dump(c, f, ensure_ascii=False)
    except Exception:
        pass


def _hash(s):
    return hashlib.sha1(s.strip().encode("utf-8")).hexdigest()


def _batch_translate(texts, llm_config=None, timeout=120):
    """把 list[str] 一次译成英文，返回等长 list[str]（失败项保留原文）。"""
    try:
        syspath = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        adapters = os.path.join(syspath, "adapters")
        if adapters not in __import__("sys").path:
            __import__("sys").path.insert(0, adapters)
        import v2_llm_client as v2
    except Exception:
        return list(texts)

    numbered = "\n".join("[%d] %s" % (i, t) for i, t in enumerate(texts))
    system = (
        "You translate clinical-research report snippets from Chinese to English. "
        "Keep all numbers, statistics, thresholds, study counts, database names, "
        "abbreviations (PICOS/RCT/SR/MA/NMA/HR/RR/OR/SMD/PROSPERO/Cochrane/PubMed), "
        "and symbols (≥, ≤, →, k, I²) EXACTLY as-is. "
        "Output concise, professional English. "
        "Return ONLY a JSON object mapping each index (as a string) to its English "
        "translation, e.g. {\"0\": \"...\", \"1\": \"...\"}. "
        "No markdown, no explanation, no code fences."
    )
    try:
        reply = v2.chat([
            {"role": "system", "content": system},
            {"role": "user", "content": numbered},
        ], llm_config=llm_config, timeout=timeout, temperature=0.1)
    except Exception:
        return list(texts)
    if not reply or not reply.get("ok"):
        return list(texts)
    raw = str(reply.get("content") or "").strip()
    # 去掉可能的 ```json 围栏
    raw = _re.sub(r"^```(?:json)?\s*|\s*```$", "", raw)
    try:
        m = json.loads(raw)
    except Exception:
        mm = _re.search(r"\{.*\}", raw, _re.S)
        if not mm:
            return list(texts)
        try:
            m = json.loads(mm.group(0))
        except Exception:
            return list(texts)
    out = []
    for i, t in enumerate(texts):
        v = m.get(str(i)) if isinstance(m, dict) else None
        out.append(str(v).strip() if v and str(v).strip() else t)
    return out


def _localize_pico_placeholders(work):
    """EN 模式下英文化 PICO 结构字段中的中文占位哨兵。

    这些占位值（如「（疑似含对照，待确认）」）在内部是哨兵——picos_confirm_gate
    的 _PLACEHOLDERS、block_a 检索跳过、literature_probe 审计都依赖其**中文原值**，
    故不能改源数据；本函数在报告渲染前的深拷贝上，仅按 _PHRASE_EXACT 精确替换
    这类括号占位。真实 PICO 值（英文题名/关键词）不含中文，原样保留。
    """
    sentinels = (("（疑似含对照，待确认）", _PHRASE_EXACT["（疑似含对照，待确认）"]),
                 ("（待填）", _PHRASE_EXACT["（待填）"]))

    def _fix(v):
        if not isinstance(v, str):
            return v
        for zh, en in sentinels:
            if zh in v:
                v = v.replace(zh, en)
        return v

    containers = ("pico", "picos", "picos_reframe", "picos_zh")
    for key in containers:
        node = work.get(key) if isinstance(work, dict) else None
        if not isinstance(node, dict):
            continue
        for k, v in list(node.items()):
            if isinstance(v, str):
                node[k] = _fix(v)
            elif isinstance(v, dict):
                for kk, vv in list(v.items()):
                    if isinstance(vv, str):
                        v[kk] = _fix(vv)
                    elif isinstance(vv, list):
                        v[kk] = [_fix(x) if isinstance(x, str) else x for x in vv]


def localize_rendered_text(text, lang="zh"):
    """EN 模式下对最终渲染字符串做哨兵精确替换（兜底深层派生字段里的中文占位）。

    PICO 哨兵可能在「搜索策略 / 研究类型 / search_terms」等派生字符串里二次出现，
    这些字段不在结构化 pico dict 中、数据层遍历不到。此处按 _PHRASE_EXACT 对已知
    占位串做确定性替换，避免把内部中文哨兵暴露给英文读者。仅动已知占位串，
    不碰真实数据（文献标题/摘要/用户输入）。
    """
    if str(lang or "zh").lower() != "en" or not text:
        return text
    out = str(text)
    # 只替换括号占位哨兵，不碰 _PHRASE_EXACT 里的短词（"时间"/"疗效"/"首选"等
    # 可能出现在真实中文文献标题/用户输入里，全局替换会误伤数据）。
    for zh in ("（疑似含对照，待确认）", "（待填）"):
        if zh in out:
            out = out.replace(zh, _PHRASE_EXACT[zh])
    # 17:54 E2E 回执 §二-3：深入报告 **Search strategy** 内 "RCT：" 全角冒号
    # 残留在英文句中。该串无汉字、en_cjk_residual 不抓，属标点规范残留。
    # 只归一这一个已知上下文（RCT：），不全局替换全角冒号，避免误伤数据/标题。
    out = out.replace("RCT：", "RCT:")
    return out


def localize_report_data(d, lang="zh", llm_config=None, timeout=120):
    """英文模式下把叙述字段统一译成英文；中文模式原样返回。

    Args:
        d: 报告数据 dict（会被浅拷贝，不修改原对象结构里的容器引用以外的东西；
           为安全起见内部先做一次 JSON 深拷贝）
        lang: 目标语言，'en' 时启用翻译
        llm_config: 用户系统选项里的大模型配置（可选）
    Returns:
        新的 dict（英文模式下叙述字段已英文化）
    """
    if str(lang or "zh").lower() != "en" or not isinstance(d, dict):
        return d
    try:
        work = json.loads(json.dumps(d, ensure_ascii=False, default=str))
    except Exception:
        work = dict(d)

    # PICO 占位哨兵英文化（内部哨兵不变，仅渲染副本替换）
    _localize_pico_placeholders(work)

    cjk_items, skipped = [], []
    _walk_collect(work, "", cjk_items, skipped)

    if not cjk_items:
        return work

    # ① 词表先翻
    need_llm = []   # (path, text)
    cache = _load_cache()
    for path, text in cjk_items:
        after, still = _apply_phrase_map(text)
        if not still:
            _set_by_path(work, path, after)
            continue
        h = _hash(after)
        if h in cache and cache[h] and not has_cjk(cache[h]):
            _set_by_path(work, path, cache[h])
            continue
        need_llm.append((path, after))

    # ② LLM 兜底（一次调用覆盖全部）
    if need_llm:
        texts = [t for _, t in need_llm]
        translated = _batch_translate(texts, llm_config=llm_config, timeout=timeout)
        dirty = False
        for (path, src), dst in zip(need_llm, translated):
            if dst != src and dst and not has_cjk(dst):
                _set_by_path(work, path, dst)
                cache[_hash(src)] = dst
                dirty = True
        if dirty:
            _save_cache(cache)

    return work
