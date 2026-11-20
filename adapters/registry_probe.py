#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
registry_probe.py — In-skill ClinicalTrials.gov registry probe for meta-analysis
topic selection (local, self-contained, no coze / no ct-registry deploy needed).

WHY THIS EXISTS
---------------
`a1_topic_selection` previously left the registry crowding dimension as
`registry_probe:"skipped"` in the local flow, so the "expected studies /
direction crowding" signal was unavailable without deploying ct-registry.
ClinicalTrials.gov exposes a public, unauthenticated v2 REST API
(https://clinicaltrials.gov/api/v2/studies) — we query it directly with the
standard library only (urllib), mirroring `literature_probe.py`'s zero-dependency
design. This fills the crowding dimension with REAL registered-trial counts.

## 执行层归一（P3，2026-11-03）

检索**执行**层（HTTP / 重试 / 解析 / totalCount）复用 ct-registry 的
`search_ctgov.search()`——两技能各维护一套 ClinicalTrials.gov v2 通道是纯重复
（ct-base §20.19「coze 后端合并判定框架」的消除重复原则）。本模块只保留
**检索式构造**（`_normalize_ctgov_term` 的停用词表与核心词 AND 归一化，2026-10-30
修复「整串短语精确匹配只命中 2 项」的假阴性）与**判读**（`status` / `note` /
拥挤度口径）。ct-registry 不可用时回落 `_registry_local_execute()`（末位兜底，
§20.19.7 红线 2：不取消本地引擎）。新增返回字段 `engine`（`ct-registry` |
`local`）供诊断归一是否生效。

**反向移植**：ct-registry 的 `_fetch_page_urllib` 原本只有一次生 urlopen（无重试），
而本模块的 `_get_json` 具备 429/5xx 退避重试。按「融合不丢弃有用功能」，已把该
重试能力反向移植进 ct-registry（`search_ctgov._fetch_page_urllib` /
`_fetch_page_session` 新增 `timeout` / `max_retries` / `backoff`，默认值保持既有
行为不变），归一后重试能力不丢失。

Returns a dict shaped exactly like the legacy ct-registry probe consumed by
`block_a.a1_topic_selection` (reads `.get("total")`), so the two are drop-in
interchangeable:
    {"status", "total", "returned", "sample":[{nct,title,status}], "note", "engine"}

Degrades gracefully (status="error", total=None) on network failure — never
aborts the topic-selection stage.
"""
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

import http_fetch  # P5：共享 HTTP 取数层（末位兜底用，纯 stdlib）

BASE = "https://clinicaltrials.gov/api/v2/studies"
UA = "meta-analysis-skill/2.1.1"

# 仅取选题查重需要的字段，减小响应体
_FIELDS = "NCTId,BriefTitle,OverallStatus,Condition,InterventionName"

# 检索归一化停用词：仅去除连接词 / 方法学词 / 纯泛义词，保留药名、疾病名、
# 器官名、结局词等医学核心词（如 disease / kidney / renal / cardiovascular 保留）。
# 目的：把「SGLT2 inhibitors in chronic kidney disease: renal protection and
# cardiovascular benefit」这类自动翻译长句归一成核心词 AND 检索式，避免 query.term
# 整串短语精确匹配只命中 2 项的假阴性（2026-10-30 修复）。
_CT_STOP = {
    "in", "the", "and", "or", "of", "for", "with", "to", "a", "an", "on", "by",
    "vs", "versus", "among", "between", "after", "before", "benefit", "benefits",
    "protection", "protective", "effect", "effects", "efficacy", "safety",
    "study", "studies", "trial", "trials", "review", "reviews", "meta",
    "analysis", "randomized", "randomised", "controlled", "patients", "adults",
    "impact", "impacts", "role", "roles", "use", "using", "used", "based",
    "association", "risk", "prevention", "management", "compared", "outcome",
    "outcomes", "treatment", "therapy", "therapies", "its", "their", "this",
    "that", "whether", "which", "than", "against", "vs.",
}


# CT.gov query.term 的 AND 词数上限（2026-11-17 修复）。
# 背景：长标题（如 "PD-1/PD-L1 inhibitors monotherapy versus platinum-based
# doublet chemotherapy for objective response rate in advanced NSCLC"）归一化后
# 仍有 12 个核心词，CT.gov v2 对 >8 词的 query.term 直接返回 HTTP 400；两级执行器
# （ct-registry + 本地兜底）用同一超长 term，双双失败 → total=None → 下游把
# feasibility/data 误判 0 分、裁决从 veto:novelty 变成 unverified（整份评估被带偏）。
# 修复：归一化后封顶 8 词，取「前 6 + 末 2」以保住末尾的疾病/人群限定词（如 nsclc）。
_CT_TERM_MAX_WORDS = 8
_CT_TERM_HEAD = 6   # 8 词里前 6 个：干预/药名/对照等主信号


def _normalize_ctgov_term(topic):
    """把自由文本长句归一成 CT.gov 友好的检索式。

    - 去标点（保留字母/数字/空格/连字符）；
    - 去英文停用词；
    - 核心词用空格连接（CT.gov 视作 AND）；
    - 2026-11-17：核心词 > `_CT_TERM_MAX_WORDS` 时收敛到 8 词（前 6 + 末 2），
      避免 CT.gov query.term 过长返回 400。
    若归一化后词数 <=2（已是简短检索式或去得太狠），退回原词以避免过度收窄。
    """
    if not topic or not topic.strip():
        return topic
    raw = re.sub(r"[^a-z0-9\s-]", " ", topic.lower())
    words = [w.strip("-") for w in raw.split() if w.strip("-") and w not in _CT_STOP]
    if len(words) <= 2:
        return topic.strip()
    if len(words) > _CT_TERM_MAX_WORDS:
        tail = _CT_TERM_MAX_WORDS - _CT_TERM_HEAD  # 末 2 词：保疾病/人群限定词
        words = words[:_CT_TERM_HEAD] + words[-tail:]
    return " ".join(words)


def _high_signal_term(topic):
    """从归一化检索式里抽取高信号核心词，供 400 / 0 命中后的降级重查。

    只保留「药名/基因/干预 + 疾病缩写」这类主信号：保留所有含数字或连字符的词
    （pd-1 / pd-l1 / egfr / nsclc 等），再补最多 1 个通用干预词（inhibitors /
    monotherapy / chemotherapy），总数控制在 5 词内——CT.gov 短查询命中更稳，
    避免长 AND 串造成的假阴性 0（2026-11-17）。
    """
    raw = re.sub(r"[^a-z0-9\s-]", " ", (topic or "").lower())
    words = [w.strip("-") for w in raw.split() if w.strip("-") and w not in _CT_STOP]
    if not words:
        return topic
    signal = [w for w in words if any(ch.isdigit() for ch in w) or "-" in w]
    # 末词若是疾病/人群缩写（nsclc / hf / ckd）才是高信号，须保留；
    # 若是泛词（disease / cancer / patients / failure）则跳过——否则
    # "SGLT2 inhibitors chronic kidney disease" 会错保 disease 而丢掉 kidney。
    _GENERIC_TAIL = {"disease", "diseases", "cancer", "cancers", "patients",
                     "failure", "disorder", "syndrome", "condition", "injury"}
    _last = words[-1]
    disease = _last if (_last not in signal and _last not in _GENERIC_TAIL
                        and len(_last) <= 8) else None
    generic = [w for w in words if w not in signal and w != disease]
    out = signal[:4] + ([disease] if disease else []) + generic[:1]
    # 去重保序
    seen, uniq = set(), []
    for w in out:
        if w not in seen:
            seen.add(w)
            uniq.append(w)
    return " ".join(uniq[:5]) if uniq else words[0]


def _get_json(url, timeout=30, max_retries=3, backoff=2.0):
    """GET `url`, parse JSON, with unified retry/backoff.

    **末位兜底执行器**（P3 归一后）：主路径已改用 ct-registry 的
    `search_ctgov.search()`（见 `_ensure_ct_registry`）；本函数仅在 ct-registry
    不可用时（技能未安装 / 发布沙箱未 bundled）被 `_registry_local_execute`
    调用，保证本地能力不取消（§20.19.7 红线 2）。

    P5（2026-11-03）：实现统一到 `http_fetch.get_json`（与 literature_probe 的
    拷贝合并）；行为与归一前逐项等价——429 尊重 Retry-After、5xx 退避、
    其他 4xx 立即抛出、网络异常退避、耗尽 RuntimeError。
    """
    return http_fetch.get_json(url, ua=UA, timeout=timeout,
                               max_retries=max_retries, backoff=backoff,
                               what="ClinicalTrials.gov request")


# ── ct-registry 执行器归一（P3，2026-11-03）────────────────────────────────────
# ClinicalTrials.gov v2 检索的「执行」层（HTTP / 重试 / 解析 / totalCount）复用
# ct-registry 的 `search_ctgov.search()`。本模块只保留**检索式构造**
# （`_normalize_ctgov_term`）与**判读**（status / note / 拥挤度口径）。
# ct-registry 不可用时回落 `_registry_local_execute()`（末位兜底）。
#
# 解析顺序（与 literature_probe._ensure_ct_lit 同源）：
#   ① 技能树兄弟目录（开发机：<meta-analysis>/../ct-registry）
#   ② ~/.workbuddy/skills/ct-registry（本机安装，经 coze_client.resolve_skill_dir）
#   ③ 载荷 bundled/ct-registry（发布沙箱）
_CT_REGISTRY = None
_CT_REGISTRY_PROBED = False


def _bundled_skill_dir(skill_name):
    """载荷内置技能子集目录（与 literature_probe._bundled_skill_dir 同构）。

    `registry_probe.py` 位于 `<payload>/adapters/`，故候选根为「adapters 的父
    目录」与「adapters 自身」。本机技能树布局下该目录不存在 → 返回 None。
    """
    here = os.path.dirname(os.path.abspath(__file__))
    for root in (os.path.dirname(here), here):
        cand = os.path.join(root, "bundled", skill_name)
        if os.path.isdir(cand):
            return cand
    return None


def _ensure_ct_registry():
    """惰性加载 ct-registry 的 `search_ctgov` 执行器。

    返回模块或 None。失败原因只打印一次告警，不抛异常——探针是 best-effort，
    绝不因跨技能加载失败而中断选题流程（调用方回落到 `_registry_local_execute`）。

    命名空间保护：`from adapters import search_ctgov` 依赖 ct-registry 根目录在
    `sys.path` 中且 `adapters` 包未被别的根占用。若导入到的模块不在候选根下，
    则视为不可用——绝不顶替已加载的 `adapters` 包（会波及 ct-literature 的
    `from adapters import http_utils` 之类的 import）。
    """
    global _CT_REGISTRY, _CT_REGISTRY_PROBED
    if _CT_REGISTRY_PROBED:
        return _CT_REGISTRY
    _CT_REGISTRY_PROBED = True
    # 2026-11-20 上移 ct-base：统一走 cross_skill_loader（含 sys.modules 命名空间修复，
    # 旧实现漏了这步 → 归一恒失败走兜底）。attr_check 保留 search 属性校验。
    try:
        from cross_skill_loader import load_modules
        _b = _bundled_skill_dir("ct-registry")
        (_sc,) = load_modules(
            "ct-registry", ["search_ctgov"], caller_file=__file__,
            label="ClinicalTrials.gov 检索", bundled_dirs=[_b] if _b else None,
            attr_check="search")
        if _sc is not None:
            _CT_REGISTRY = _sc
    except Exception as _e:  # noqa: BLE001 - 加载器不可用 → 走本地兜底
        print("[WARN] cross_skill_loader 不可用，注册库检索走本地兜底：%s" % _e)
    return _CT_REGISTRY


def _project_ctgov_records(studies, limit):
    """CT.gov v2 studies[] → 本模块 sample 契约 `[{nct, title, status}]`。"""
    sample = []
    for s in (studies or [])[:limit]:
        ps = (s.get("protocolSection") or {}) if isinstance(s, dict) else {}
        ident = ps.get("identificationModule") or {}
        st = ps.get("statusModule") or {}
        sample.append({
            "nct": ident.get("nctId"),
            "title": ident.get("briefTitle"),
            "status": st.get("overallStatus"),
        })
    return sample


def _ct_registry_execute(term, timeout=30, max_results=5,
                         condition=None, intervention=None, _sc=None):
    """经 ct-registry 执行器查 CT.gov。返回与 `probe()` 同构的 dict。

    `term` 是本模块 `_normalize_ctgov_term` 归一后的检索式，经 `query=`
    （`query.term`）透传——检索式构造仍在本地。`condition` / `intervention`
    非空时改用 ct-registry 的结构化参数（`query.cond` / `query.intr`），
    与本模块原 `probe()` 的参数语义一致。

    `_sc` 仅供测试注入 stub 执行器；生产路径传 None（内部走 `_ensure_ct_registry`）。
    """
    sc = _sc if _sc is not None else _ensure_ct_registry()
    kw = {"max_n": max(1, min(max_results, 50)), "fields": _FIELDS,
          "timeout": timeout, "max_retries": 3, "backoff": 2.0}
    if condition or intervention:
        if condition:
            kw["cond"] = condition
        if intervention:
            kw["intr"] = intervention
    else:
        kw["query"] = term
    data = sc.search(**kw)
    total = data.get("totalCount")
    studies = (data.get("studies") or []) if isinstance(data.get("studies"), list) else []
    sample = _project_ctgov_records(studies, max_results)
    if total is None:
        note = "ClinicalTrials.gov 未返回 totalCount（响应异常）；样本 %d 条仍可用作参考。" % len(sample)
        status = "partial" if sample else "error"
    else:
        note = "已注册试验 %d 项（ClinicalTrials.gov 实时）。" % total
        status = "ok"
    return {"status": status, "total": total, "returned": len(sample),
            "sample": sample, "note": note}


def _registry_local_execute(term, timeout=30, max_results=5,
                            condition=None, intervention=None):
    """末位兜底执行器（P3 归一后）：本模块原 ClinicalTrials.gov 直连逻辑。

    仅在 ct-registry 不可用（技能未安装 / 发布沙箱未 bundled）时被 `probe()`
    回落调用——不得删除（§20.19.7 红线 2：不取消本地引擎）。
    """
    params = {
        "format": "json",
        "countTotal": "true",
        "pageSize": str(max(1, min(max_results, 50))),
        "fields": _FIELDS,
    }
    if condition or intervention:
        if condition:
            params["query.cond"] = condition
        if intervention:
            params["query.int"] = intervention
    else:
        params["query.term"] = term
    url = BASE + "?" + urllib.parse.urlencode(params)
    j = _get_json(url, timeout=timeout)
    total = j.get("totalCount")
    studies = (j.get("studies") or []) if isinstance(j.get("studies"), list) else []
    sample = _project_ctgov_records(studies, max_results)
    if total is None:
        note = "ClinicalTrials.gov 未返回 totalCount（响应异常）；样本 %d 条仍可用作参考。" % len(sample)
        status = "partial" if sample else "error"
    else:
        note = "已注册试验 %d 项（ClinicalTrials.gov 实时）。" % total
        status = "ok"
    return {"status": status, "total": total, "returned": len(sample),
            "sample": sample, "note": note}


def probe(topic, max_results=5, condition=None, intervention=None, timeout=30):
    """Probe ClinicalTrials.gov for registered trials on a topic.

    Args:
        topic: free-text query (used as `query.term` when condition/intervention
               are not supplied). Europe PMC-style PICO strings work fine here
               because CT.gov `query.term` searches across all fields.
        max_results: cap on returned sample records (totalCount is always the
                     full API total, uncapped).
        condition / intervention: optional structured overrides — when given,
               mapped to `query.cond` / `query.int` for a tighter count.
        timeout: per-request timeout in seconds (default 30).

    Returns:
        dict: {status, total, returned, sample[], note, engine}
              `engine` ∈ {"ct-registry", "local"} — 执行层归一诊断（P3）。
    """
    # 检索式构造留本地：结构化覆盖优先，否则把长句归一成核心词 AND 检索式。
    term = None if (condition or intervention) else _normalize_ctgov_term(topic)

    def _execute(t):
        """用给定 term 走「ct-registry → 本地兜底」两级执行器。"""
        _ct = _ensure_ct_registry()
        if _ct is not None:
            try:
                out = _ct_registry_execute(t, timeout=timeout, max_results=max_results,
                                           condition=condition, intervention=intervention)
                out["engine"] = "ct-registry"
                return out
            except Exception as e:  # noqa: BLE001 - 归一失败则回落末位兜底
                print("[WARN] ct-registry 执行失败，回落本地执行器：%s" % e)
        try:
            out = _registry_local_execute(t, timeout=timeout, max_results=max_results,
                                          condition=condition, intervention=intervention)
        except Exception as e:  # noqa: BLE001 - degrade, never abort A1
            return {"status": "error", "total": None, "returned": None,
                    "sample": [], "note": "ClinicalTrials.gov 探针失败: %s" % e,
                    "engine": "local"}
        out["engine"] = "local"
        return out

    out = _execute(term)

    # 2026-11-17：失败 / 0 命中降级重查一次。
    # 长 AND 串即使不 400，也可能因词太多假阴性（total=0 → 下游误判可行性/数据为 0）。
    # 结构化 cond/int 路径不降级（已是精确查询）；短查询不降级（无需）；只降一次，不循环。
    _needs_retry = (
        term and not (condition or intervention)
        and (out.get("status") == "error" or out.get("total") == 0)
    )
    if _needs_retry:
        fallback = _high_signal_term(term)
        if fallback and fallback != term:
            print("[WARN] CT.gov 探针 %s（term=%s），降级高信号核心词重查：%s"
                  % ("失败" if out.get("status") == "error" else "0 命中", term, fallback))
            retry = _execute(fallback)
            if retry.get("status") == "ok" and (retry.get("total") or 0) > 0:
                retry["note"] = (retry.get("note", "") +
                                 "（原长检索式 %s 失败/0 命中，已降级核心词重查）" % term).strip()
                return retry
    return out


def probe_local(topic, max_results=5):
    """Convenience wrapper used by `a1_topic_selection` when no coze/ct-registry
    probe is supplied. Same return shape as the legacy ct-registry probe."""
    return probe(topic, max_results=max_results)


if __name__ == "__main__":
    import sys
    _t = sys.argv[1] if len(sys.argv) > 1 else "SGLT2 inhibitors heart failure"
    print(json.dumps(probe_local(_t), ensure_ascii=False, indent=2))
