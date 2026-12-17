#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
literature_probe.py — In-skill literature dedup probe for meta-analysis topic selection.

WHY THIS EXISTS
---------------
The meta-analysis skill must be **self-contained** for its core upstream gate
(topic selection / novelty dedup). It must NOT delegate every literature need
to another skill, and it must NOT fall back to "search-query templates only"
(the template-only path was the prior failure mode — it produced no real
evidence). This module runs a REAL, dependency-free probe against Europe PMC
(https://www.ebi.ac.uk/europepmc/webservices/rest/search) — the REST front-end
to MEDLINE + PubMed Central — and returns live hit counts + top titles for the
Cochrane and PubMed layers of the three-layer dedup.

PROVENANCE / 执行层归一（P1，2026-11-03）
----------
Field mapping and query syntax are adapted from ct-literature's verified
`adapters/fetch_europepmc.py` (Europe PMC fetcher) and its `http_utils`
retry/backoff policy.

**P1 归一（2026-11-03，设计稿 §11.2/§11.4）**：检索**执行**层（HTTP / 重试 /
限速 / 解析 / hitCount 提取）已归一到 ct-literature 的 `fetch_europepmc.fetch()`
与 `fetch_pubmed.fetch()`——两技能各自维护一套 NCBI E-utilities 通道是纯重复。
本模块只保留**检索式构造**（`_epmc_term` 引号策略、`_picos_en_terms`、
`_build_query`、`_ncbi_query`，与 123 篇真值集验证方法构成闭环）与**判读**
（评分 / 告警 / 双源主次口径）。

降级链（R1 豁免，设计稿 §11.6 R4 / §8 R6）：
    ct-literature 执行器（主）→ 本模块 `_fallback_*` 自有执行器（末位兜底）
ct-literature 不可用时（如发布沙箱未 bundled 该技能）自动走 `_fallback_*`，
**不取消本地能力**（§20.19.7 红线 2）。

Key facts confirmed against the live API (2026-08-26):
  - Cochrane reviews live in journal "The Cochrane database of systematic reviews";
    the reliable filter restricts to that journal via
    `AND (JOURNAL:"The Cochrane database of systematic reviews")`
    (verified accurate; NOT `PUBLICATION_TYPE:"Cochrane Reviews"` which returns 0
    — the pubType value is "Systematic Review", not "Cochrane Reviews"; and NOT a
    bare quoted phrase, which overcounts papers that merely cite Cochrane).
  - Year filter field is `PUB_YEAR:[lo TO hi]`.
  - `resultType=core` is required to populate journalInfo / pubTypeList.

Zero third-party dependencies — standard library only (urllib, json, re, time,
datetime). No confidential data input; reads only public literature.
"""
import argparse
import datetime
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

import http_fetch  # P5：共享 HTTP 取数层（末位兜底用，纯 stdlib）
# 2026-12-14 假 0 修复：结果词剔除以 ct-base/adapters/query_defuser.py 为
# MASTER，本技能用**逐字节副本**（发布端不保证安装了兄弟技能，禁止跨技能 import）。
try:
    from .query_defuser import drop_outcome_phrases as _qd_drop_outcome_phrases
except ImportError:  # 脚本直跑：adapters 目录已在 sys.path
    from query_defuser import drop_outcome_phrases as _qd_drop_outcome_phrases
import copy          # 缓存命中时深拷贝，避免回传对象被调用方 mutate 污染缓存
import threading     # 缓存表锁
from concurrent.futures import ThreadPoolExecutor  # 2026-11-06 止血②：子探针并发

BASE = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"
UA = "meta-analysis-skill/2.1.1"

# Cochrane Database of Systematic Reviews — restrict to the journal itself
# (verified 2026-08-26: `JOURNAL:"The Cochrane database of systematic reviews"`
# returns accurate counts; the looser quoted-phrase match overcounts because it
# also catches papers that merely *cite* Cochrane). All sample journals matched
# by this filter are true Cochrane reviews.
COCHRANE_JOURNAL_FILTER = '(JOURNAL:"The Cochrane database of systematic reviews")'
COCHRANE_JOURNAL_MARK = "cochrane database of systematic reviews"


# ════════════════════════════════════════════════════════════════════════════
# ct-literature 执行器归一（P1，2026-11-03）
# ════════════════════════════════════════════════════════════════════════════
# 设计稿 §11.4：literature_probe 的「检索执行」归一到 ct-literature，避免两个技能
# 各维护一套 Europe PMC / NCBI HTTP 通道。检索式构造与判读仍留本模块。
#
# 解析顺序（与 block_a._ct_scripts_dir / writing_advisor._ensure_ct_lit 同源）：
#   ① 技能树兄弟目录（开发机：<meta-analysis>/../ct-literature）
#   ② ~/.workbuddy/skills/ct-literature（本机安装，经 coze_client.resolve_skill_dir）
#   ③ 载荷 bundled/ct-literature（发布沙箱）
_CT_LIT = None            # (fetch_europepmc, fetch_pubmed) 或 None
_CT_LIT_PROBED = False    # 解析失败也只做一次，避免每次探针都重试


def _bundled_skill_dir(skill_name):
    """载荷内置技能子集目录（与 block_a._bundled_skill_dir 同构）。

    `literature_probe.py` 位于 `<payload>/adapters/`，故候选根为「adapters 的父
    目录」与「adapters 自身」。本机技能树布局下该目录不存在 → 返回 None。
    """
    here = os.path.dirname(os.path.abspath(__file__))
    for root in (os.path.dirname(here), here):
        cand = os.path.join(root, "bundled", skill_name)
        if os.path.isdir(cand):
            return cand
    return None


def _drop_tmp_syspath(paths):
    """把 _ensure_*() 临时插入 sys.path 的兄弟技能根移除（幂等，可重复调用）。

    为什么必须移除：`ct-literature` / `ct-registry` / `meta-analysis` 三个技能根下
    都有无 `__init__.py` 的 `workbench/` 目录，Python 3 会把它们当**命名空间包**，
    `import workbench` 的 `__path__` 按 `sys.path` 顺序合并所有同名目录。若把兄弟
    技能根常驻 `sys.path[0]`，`workbench.server` 就会解析到 ct-literature 的
    `server.py`（该文件没有 `app`），导致 `TestClient(srv.app)` 报
    `AttributeError: module 'workbench.server' has no attribute 'app'`。
    """
    for _p in paths:
        try:
            sys.path.remove(_p)
        except ValueError:
            pass  # 已不在 sys.path（重复调用/被外部改动）→ 视为已清理


def _ensure_ct_lit():
    """惰性加载 ct-literature 的 fetch_europepmc / fetch_pubmed 执行器。

    返回 `(fetch_europepmc, fetch_pubmed)` 或 `(None, None)`。
    失败原因只打印一次告警，不抛异常——探针是 best-effort，绝不因跨技能加载
    失败而中断选题流程（调用方回落到 `_fallback_*` 自有执行器）。

    命名空间保护：`from adapters import ...` 依赖 ct-literature 根目录在
    `sys.path` 中且 `adapters` 包未被别的根占用。若 `sys.modules['adapters']`
    已存在（例如先被别的技能导入），或导入到的模块不在候选根下，则视为不可用
    ——绝不顶替已加载的 `adapters` 包（会波及 pdf_fetch 的
    `from adapters.ctsearch_client import ...` 之类的回退 import）。
    """
    global _CT_LIT, _CT_LIT_PROBED
    if _CT_LIT_PROBED:
        return _CT_LIT
    _CT_LIT_PROBED = True

    # 2026-11-20 上移 ct-base：跨技能加载逻辑 + sys.modules['adapters'] 命名空间修复
    # 收敛到单一真源 cross_skill_loader（原约 50 行内联实现删除）。
    try:
        from cross_skill_loader import load_modules
        _b = _bundled_skill_dir("ct-literature")
        _fe, _fp = load_modules(
            "ct-literature", ["fetch_europepmc", "fetch_pubmed"],
            caller_file=__file__, label="文献检索",
            bundled_dirs=[_b] if _b else None)
        if _fe is not None and _fp is not None:
            _CT_LIT = (_fe, _fp)
    except Exception as _e:  # noqa: BLE001 - 加载器不可用 → 走本地兜底
        print("[WARN] cross_skill_loader 不可用，文献检索走本地兜底：%s" % _e)
    return _CT_LIT


def _project_epmc_work(w):
    """ct-literature 的 Europe PMC work schema → 本模块探针 work schema。

    ct-literature `fetch_europepmc._extract()` 是本 schema 的**超集**（多带
    authors / abstract_snippet / mesh / pub_types 等），此处只做字段投影，
    保持既有前端契约（`journal` 在 ct-literature 侧叫 `publication`）。
    """
    return {
        "id": w.get("id"),
        "pmid": w.get("pmid"),
        "doi": w.get("doi"),
        "title": w.get("title"),
        "year": w.get("year"),
        "journal": w.get("publication") or w.get("journal_iso"),
        "pub_types": w.get("pub_types") or [],
        "cited_by_count": w.get("cited_by_count") or 0,
        "url": w.get("url"),
        "is_cochrane": bool(w.get("is_cochrane")),
    }


def _project_pubmed_work(w):
    """ct-literature 的 PubMed work schema → 本模块 `_ncbi_probe` work schema。

    字段与归一前逐字段一致（title/year/url/pmid/source/is_cochrane），
    前端与 `dedup_probe` 的双源渲染逻辑无需改动。
    """
    return {
        "title": w.get("title"),
        "year": w.get("year"),
        "url": w.get("url"),
        "pmid": w.get("pmid"),
        "source": "PubMed",
        "is_cochrane": bool(w.get("is_cochrane")),
    }


def _project_coze_work(w, kind):
    """Coze 节点 work schema → 本模块探针 work schema（复用既有投影，零重复）。

    Coze pubmed / europepmc 节点返回的题录比 ct-literature 的 work 少几个字段
    （url / is_cochrane / publication），其余字段同名。这里先补出缺失字段，再
    交给 ``_project_pubmed_work`` / ``_project_epmc_work`` 投影，避免另写一套
    平行实现（用户红线：两边功能互补就融合，不重复写相同功能代码）。
    """
    v = dict(w or {})
    _j = (v.get("journal") or v.get("journal_iso")
          or v.get("fulljournalname") or "")
    if not v.get("url"):
        if v.get("doi"):
            v["url"] = "https://doi.org/" + str(v["doi"])
        elif v.get("pmid"):
            v["url"] = "https://pubmed.ncbi.nlm.nih.gov/%s/" % v["pmid"]
    if "is_cochrane" not in v:
        v["is_cochrane"] = ("cochrane database of systematic reviews"
                            in str(_j).lower())
    if not v.get("publication") and v.get("journal_iso"):
        v["publication"] = v["journal_iso"]
    return (_project_pubmed_work(v) if kind == "pubmed"
            else _project_epmc_work(v))


def _coze_enabled():
    """S4 探针 Coze 优先开关：默认开启，``META_LIT_PROBE_COZE=0`` 可一键回退。

    可逆开关（大改动必须能关回去）：置 0 后完全退回 P1–P5 的 ct-literature
    本地执行器链路，不改变任何既有行为。
    """
    return os.environ.get("META_LIT_PROBE_COZE", "1") != "0"


def _coze_ncbi_probe(q, strict_q, max_results, timeout=60):
    """Coze ``pubmed`` 节点执行器（S4 接线，设计稿 §6.1）。

    检索式由本模块 ``_ncbi_query`` / ``_ncbi_strict_query`` 构造（含 PICOS、
    日期、pt 过滤），节点只执行、不自行拼子句（§6.3 三层分工）。返回完整
    project_list dict；Coze 不可用 / 节点缺失 / 业务 error 一律返回 None，
    由调用方降级到 ct-literature 本地执行器，绝不中断选题流程。
    """
    if not _coze_enabled():
        return None
    try:
        from ctsearch_client import coze_run
        return coze_run("pubmed", {
            "keyword": q,
            "strict_keyword": strict_q,
            "max_results": max_results,
        }, timeout=timeout)
    except Exception as e:  # noqa: BLE001 - Coze 不可用 → 静默降级
        print("[WARN] Coze PubMed 探针不可用，降级本地：%s" % e)
        return None


def _coze_epmc_probe(q, strict_q, max_results, timeout=60):
    """Coze ``europepmc`` 节点执行器（S4 接线，设计稿 §6.1）。

    ⚠️ 不传 year_from / lit_cochrane_only / lit_pub_type：本模块
    ``_build_query()`` 已把引号策略 / PICOS / 日期 / Cochrane 期刊过滤全部
    构造进检索式，Coze 节点若再追加子句会造成语义漂移（§6.3 红线）。
    严格口径走 ``strict_keyword``（客户端检索式），与本地真值集验证方法一致；
    Cochrane 层 strict_q 为 None，与本地语义一致（该层不再叠加 pt 过滤）。
    """
    if not _coze_enabled():
        return None
    try:
        from ctsearch_client import coze_run
        extra = {"keyword": q, "max_results": max_results}
        if strict_q:
            extra["strict_keyword"] = strict_q
        return coze_run("europepmc", extra, timeout=timeout)
    except Exception as e:  # noqa: BLE001
        print("[WARN] Coze Europe PMC 探针不可用，降级本地：%s" % e)
        return None


def _rich_from_ct_work(w):
    """ct-literature work schema → `_extract_rich` 同构的富记录（manuscript grounding）。

    仅用于 `search_evidence()`（C1 真实文献接地）。字段语义与归一前的
    `_extract_rich()` 对齐：authors 拆成 {family, initials}（复用 `_parse_authors`，
    由 ct-literature 的 fullName 列表拼回 "Surname Initials" 串再解析）、
    abstract 取 `abstract_snippet`、study_type 仍走本模块 `_infer_study_type`
    （保持判读口径不变）、journal_abbr 取 `journal_iso`、is_open_access 由
    `open_access_url` 推导。
    """
    _authors = w.get("authors") or []
    base = _project_epmc_work(w)
    base.update({
        # 2026-12-14：首选通道改为 PubMed 后必须保留来源字段——下游按 source
        # 分组与证据审计都要看它。EPMC 兜底时 w["source"]="EuropePMC" 原样透传。
        "source": w.get("source") or "PubMed",
        "authors": _parse_authors(", ".join(str(a) for a in _authors)),
        "abstract": w.get("abstract_snippet") or "",
        "study_type": _infer_study_type(base.get("pub_types")),
        "journal_abbr": w.get("journal_iso") or "",
        "is_open_access": bool(w.get("open_access_url")),
    })
    return base



# 2026-12-13：EN 界面残留修复——ct_handoff 交付说明双语化（离线直出，不依赖 LLM）。
def _is_en(lang):
    return str(lang or "zh").lower().startswith("en")


def _ct_handoff_note(lang):
    """选题去重探针 → ct-literature 正式检索的交接说明。"""
    if _is_en(lang):
        return ("This probe is only a quick dedup check (live hit counts + a few sample titles), "
                "not a comprehensive literature search. For a full search (anti-hallucination "
                "verification / evidence traceability / merge & dedup / Excel+HTML reports / "
                "PRISMA screening), first use the ct-literature skill: cd into the ct-literature "
                "skill directory, then run the command above.")
    return ("本探针只是选题去重的快速检查（真实命中数 + 前几篇标题），并非全面文献检索。"
            "需要完整检索（反幻觉验证 / 证据溯源 / 合并去重 / Excel+HTML 报告 / PRISMA 筛选）时，"
            "请先使用 ct-literature 技能——先 cd 到 ct-literature 技能目录再执行上面的命令。")


def _ct_handoff_same_filter(lang):
    if _is_en(lang):
        return ("Both skills use the same Europe PMC journal-filter string "
                '`(JOURNAL:"The Cochrane database of systematic reviews")`; '
                "Cochrane-layer counts match exactly, so the handoff is seamless.")
    return ("两技能使用同一 Europe PMC 期刊过滤串 "
            '`(JOURNAL:"The Cochrane database of systematic reviews")`，'
            "Cochrane 层计数完全一致，可无缝衔接。")


def _has_cjk(text):
    """True 若 text 含中日韩（CJK）字符。Europe PMC 索引的是英文摘要，
    纯中文查询串几乎必然 0 命中——调用方必须先翻译或要求提供英文检索词。
    （2026-09-22 补：选题探针此前直接把中文主题送 Europe PMC，导致「该选题无文献」
    的误报；这里用于提前拦截并改用英文检索词。）"""
    if not text:
        return False
    return bool(re.search(r"[\u3400-\u9fff\uf900-\ufaff\uff00-\uffef\u3040-\u30ff]", text))


# 2026-12-11：Europe PMC 在本机实测 12–15s（跨境链路），原 8s 超时必然误判
# 「探针不可用」。改为可配置；后台作业（202+轮询）不受网关 60s 限制。
# 2026-12-12（需求 A）：默认值收紧为 12s / 1 次重试。原 28s×2 在 V2 超时后
# 与本地兜底耗时叠加（实测一次选题评估 133s vs 正常 63s）；正常响应 1.5–2.4s，
# 12s 足够，2 次重试改为 1 次。env 覆盖 META_EPMC_TIMEOUT / META_EPMC_RETRIES
# 保留，只改默认值，不写死。
_EPMC_TIMEOUT = int(os.environ.get("META_EPMC_TIMEOUT", "12") or 12)
_EPMC_RETRIES = int(os.environ.get("META_EPMC_RETRIES", "1") or 1)


def _get_json(url, timeout=None, max_retries=None, backoff=1.0):
    """GET `url`, parse JSON, with unified retry/backoff.

    **末位兜底执行器**（P1 归一后）：主路径已改用 ct-literature 的
    `http_utils.get_json`（见 `_ensure_ct_lit`）；本函数仅在 ct-literature
    不可用时（技能未安装 / 发布沙箱未 bundled）被 `_epmc_local_execute` /
    `_search_once` / `_extract` 调用，保证本地能力不取消（§20.19.7 红线 2）。

    P5（2026-11-03）：实现统一到 `http_fetch.get_json`（消除三份逐字符相同的
    拷贝）；行为与归一前逐项等价——429 尊重 Retry-After、5xx 退避、其他 4xx
    立即抛出、网络异常退避、耗尽 RuntimeError。
    """
    timeout = _EPMC_TIMEOUT if timeout is None else timeout
    max_retries = _EPMC_RETRIES if max_retries is None else max_retries
    return http_fetch.get_json(url, ua=UA, timeout=timeout,
                               max_retries=max_retries, backoff=backoff,
                               what="Europe PMC request")


def _strip_html(s):
    if not s:
        return s
    return re.sub(r"<[^>]+>", "", s)


def _extract(rec):
    """Normalize one Europe PMC record. Field names per fetch_europepmc._extract.

    **末位兜底**（P1 归一后）：主路径改用 ct-literature 的 `_extract` +
    `_project_epmc_work` 投影；本函数仅服务于 `_epmc_local_execute` /
    `_extract_rich`（后者在 `_search_once` 归一后也主要走 `_rich_from_ct_work`）。
    """
    ji = rec.get("journalInfo") or {}
    journal = (ji.get("journal") or {}).get("title")
    pmid = rec.get("pmid")
    doi = rec.get("doi")
    year = None
    if rec.get("pubYear") and str(rec.get("pubYear")).isdigit():
        year = int(rec["pubYear"])
    ftl = rec.get("fullTextUrlList") or {}
    ft_urls = ftl.get("fullTextUrl") or []
    fulltext_url = ft_urls[0].get("url") if ft_urls else None
    title = _strip_html(rec.get("title") or "")
    pub_types = (rec.get("pubTypeList") or {}).get("pubType", []) or []
    cited = rec.get("citedByCount")
    return {
        "id": rec.get("id") or pmid,
        "pmid": pmid,
        "doi": doi,
        "title": title,
        "year": year,
        "journal": journal,
        "pub_types": pub_types,
        "cited_by_count": int(cited) if isinstance(cited, int) else 0,
        "url": fulltext_url or doi or None,
        "is_cochrane": bool(journal and COCHRANE_JOURNAL_MARK in journal.lower()),
    }


# 维度内并列项的识别：显式 or / 或 / 分号 / 顿号，以及括号里的逗号枚举。
_PICOS_OR_SPLIT = re.compile(r"\s+or\s+|\s*或\s*|[;；、]", re.I)


def _split_alternatives(text):
    """把一个 PICOS 维度值拆成「并列候选」列表（维度内 OR）。

    2026-11-19 实测 bug：`I = "SGLT2 inhibitors (dapagliflozin, empagliflozin,
    canagliflozin)"` 被整串按词 AND 进检索式 → `dapagliflozin AND empagliflozin
    AND canagliflozin`，要求同一篇文献同时含三种药，SGLT2i-CKD 的同类 SR/MA
    严格口径被压到 0 篇（真实应有数十篇），可行性维度随之从 3 误判为「范式需自建」。
    正确语义：同一维度内的枚举是「任一即可」（OR），不同维度之间才是 AND。

    例：``SGLT2 inhibitors (dapa, empa)`` → ``["SGLT2 inhibitors", "dapa", "empa"]``；
    ``placebo or standard care`` → ``["placebo", "standard care"]``。
    """
    s = str(text or "").strip()
    if not s:
        return []
    items = []
    m = re.search(r"[（(]([^（()）]+)[)）]", s)
    if m:
        outer = (s[:m.start()] + " " + s[m.end():]).strip(" ,，;；")
        if outer:
            items.append(outer)
        items.extend([x.strip() for x in re.split(r"[,，]", m.group(1)) if x.strip()])
    else:
        items.append(s)
    out = []
    for it in items:
        out.extend([x.strip() for x in _PICOS_OR_SPLIT.split(it) if x.strip()])
    seen, uniq = set(), []
    for x in out:
        k = x.lower()
        if k and k not in seen:
            seen.add(k)
            uniq.append(x)
    return uniq


def _picos_scope(text, scope_fn):
    """维度内并列 → OR；单值 → 与旧行为一致（词间 AND）。

    2026-11-19 F5 关键修复：每个 scope_fn 结果必须**各自加括号**再 OR。
    旧写法 `"(" + " OR ".join(scope_fn(i) ...) + ")"` 会产出
    `(A AND B OR C OR D)`，检索器按优先级解析为 `(A AND B) OR C OR D` ——
    人群限定（A AND B = SGLT2 inhibitors）被 OR 短路，只要提到 dapagliflozin
    就算命中，P 维度形同失效（实测 SGLT2i 命中虚高）。
    """
    items = _split_alternatives(text)
    if len(items) <= 1:
        return scope_fn(text)
    return "(" + " OR ".join(
        "(" + scope_fn(i) + ")" for i in items if i.strip()) + ")"


# 2026-11-20 审计修复：启发式推断出的占位 C（如「（疑似含对照，待确认）」）不是
# 可用检索词。若翻译进检索式会变成必选 AND 的 "control group"，把检索式无意义
# 收窄甚至归零。含以下标记的值一律跳过（不翻译、不进检索式）。
_PICOS_PLACEHOLDER_MARKERS = (
    "待填", "疑似", "待确认", "待定", "tbd",
    "to be confirmed", "to fill", "to be filled",
)


def _picos_en_terms(picos):
    """提取 PICOS 中用于**检索限定**的英文检索词（I/C 维度优先）。

    2026-11-03 用户需求：改 PICOS 后检索文献数量要跟着变。设计：
    - 只用 I（干预）和 C（对照）——这俩是 PICOS 对检索最有价值的维度；
      P（人群）通常已含在主题里，O（结局）自由词检索噪声大，S（设计）已由
      SR/MA 出版类型过滤覆盖。
    - 中文维度自动翻译（复用主题翻译 topic_translate，带磁盘缓存）；
      翻译失败或维度缺失 → 跳过该维度（退回主题检索，不阻断）。
    - 2026-11-20：含「待填/疑似/待确认/to be confirmed/(to fill)」等占位标记的
      维度直接跳过，避免启发式 C 被译成 "control group" 成为必选 AND 词。
    - 返回 list[str]，每项已带括号，可直接 `AND` 进检索式。
    """
    if not isinstance(picos, dict):
        return []
    out = []
    for dim in ("I", "C"):
        v = str(picos.get(dim) or "").strip()
        if not v:
            continue
        _v_low = v.lower()
        if any(_m in _v_low for _m in _PICOS_PLACEHOLDER_MARKERS):
            continue
        if _has_cjk(v):
            try:
                from topic_translate import translate_to_english
                en = (translate_to_english(v) or "").strip()
            except Exception:  # noqa: BLE001 - 翻译不可用则该维度不参与
                en = ""
            if not en:
                continue
            v = en
        out.append("(%s)" % v)
    return out


# Europe PMC 检索式构造（2026-11-03 二次修复）
# ─────────────────────────────────────────────
# 问题：Europe PMC 把**连字符词当 AND 拆词**检索（不是 OR，也不是短语）：
#   实测 `PD-1` = 783748 = `PD AND 1`（完全相等）；`non-small` = 6194457 = `non AND small`。
#   即索引里存的是 `PD` + `1` 两个词，而不是 `PD1`；故 `PD1` 匹配不到 `PD-1`。
#   同理 `systematic review` = 1894132 = `systematic AND review`（AND 拆词）。
# 第一次修复（去连字符）为何失败：
#   把 `PD-1`→`PD1`、`non-small`→`nonsmall` 后召回看似下降（严格 1107→14），
#   但**覆盖率为 0**——以 NCBI 123 篇真值文献（NCBI 严格命中而 EPMC 漏掉的）测，
#   14 篇里没有一篇命中目标文献，反被 10 篇边缘文献（肝癌/鼻咽癌/文献计量学/
#   protocol）占据。Europe PMC 收录率 123/123=100%，差异 100% 来自检索式。
# 二次修复（当前）：**连字符词加引号**，利用 Europe PMC 的短语约束：
#   `non-small` 6194457 → `"non-small"` 311379（降 20 倍）；`"PD-1"` 196550
#   （原样 783748，降 4 倍）。实测严格口径覆盖 0 → 84/123，命中质量高
#   （前 20 篇几乎全为 NSCLC PD-1 SR/MA），且命中 NCBI 交集全部 3 篇。
# 处置：主题与 PICOS 检索词统一走 _epmc_term() → 去停用词 + 连字符词加引号 + AND。
# 注意：NCBI 侧**不做**此转换——PubMed 有 Automatic Term Mapping，长句原样即可精确映射
#   （实测同主题 2202 命中，抽样均为 NSCLC 免疫治疗相关文献），故 NCBI 保持长句。
_EPMC_STOPWORDS = frozenset({
    "of", "in", "the", "and", "or", "for", "with", "to", "a", "an", "versus", "vs",
    "on", "by", "at", "from", "as", "is", "are", "was", "were", "be", "been",
    "being", "have", "has", "had", "do", "does", "did", "will", "would", "could",
    "should", "may", "might", "can", "this", "that", "these", "those", "its",
    "their", "our", "your", "his", "her", "into", "than", "then", "also", "via",
    "use", "used", "using", "between", "among", "during", "after", "before",
    "over", "under", "more", "less", "most", "least", "such", "other", "another",
    "per", "via", "vs",
})


def _epmc_term(text):
    """把一段文本转成 Europe PMC 友好的 AND 连接词串。

    规则：去括号/标点 → 按空白拆词 → 去停用词 → **连字符词加引号** → AND 连接。
    - 连字符词加引号是关键：`PD-1` → `"PD-1"`、`non-small` → `"non-small"`。
      Europe PMC 把连字符词当 AND 拆词（`PD-1` = `PD AND 1`），既不能去连字符
      （`PD1` 匹配不到，覆盖率为 0），也不能原样（退化成 AND 拆词）；加引号可触发
      Europe PMC 的短语约束（实测 `non-small` 6194457 → `"non-small"` 311379）。
    - 中文词原样保留（Europe PMC 支持中文，且调用方已保证主题翻译为英文）。
    - 处理后为空（整串都是停用词）时返回原串，避免检索式塌缩成空。
    """
    t = str(text or "").strip()
    if not t:
        return ""
    if _has_cjk(t):
        return t
    t = re.sub(r"[()]", " ", t)
    t = re.sub(r"[^0-9A-Za-z\s-]", " ", t)
    words = []
    for w in t.split():
        wl = w.lower()
        if wl in _EPMC_STOPWORDS:
            continue
        if len(w) < 2 and not w.isdigit():
            continue
        # 含连字符的词加引号，触发 Europe PMC 短语约束（见上方注释）
        words.append('"%s"' % w if "-" in w else w)
    return " AND ".join(words) if words else str(text).strip()


def boolean_to_pico_terms(expr):
    """把云端给的成品布尔检索式转成**干净 PICO 关键词串**，供 _build_query 标准路径用。

    2026-11-20 修复：候选方向此前用 `query_override` 把布尔式裸送 EPMC 全文检索，
    命中被放大到 1599/84（正常应 ~63/7，差 25 倍）。根因是布尔式含 AND 研究设计词、
    且绕过字段限定。本函数：
      - 拆掉 AND / OR / 括号，只留叶子词；
      - 过滤研究设计词（randomized/controlled/trial/conference/abstract/
        unpublished/real world/study 等——这些由 review_type 过滤覆盖，不进主题词）；
      - 返回空格连接的关键词串，走标准 _build_query（字段限定 + MeSH + review_type）。
    与原题 gap 探针同口径，候选与原题才可比。
    """
    import re as _re
    txt = _re.sub(r"[\(\)]", " ", str(expr or ""))
    txt = _re.sub(r"\b(AND|OR|NOT)\b", " ", txt, flags=_re.I)
    txt = _re.sub(r"[^0-9A-Za-z\s\-/]", " ", txt)
    _design = {
        "randomized", "randomised", "controlled", "trial", "trials", "study",
        "studies", "conference", "abstract", "abstracts", "unpublished", "published",
        "real", "world", "evidence", "supplementary", "data", "meta", "analysis",
        "systematic", "review", "cohort", "observational", "prospective", "retrospective",
        "and", "or", "not", "the", "of", "in", "on", "for", "with", "a", "an",
    }
    out = []
    for _w in txt.split():
        _wl = _w.lower().strip("-/")
        if not _wl or _wl in _design or len(_wl) < 3:
            continue
        if _wl not in [o.lower() for o in out]:
            out.append(_w.strip("-/"))
    return " ".join(out)


# ── 成型布尔检索式 → 通用关键词串（2026-12-10 用户裁定）──────────────────────
# 背景：用户可能直接粘贴 PubMed / Europe PMC 网页导出的成型检索式，例如
#   ((TITLE_ABS:DHA) OR (TITLE_ABS:"fish oil")) AND (TITLE_ABS:depression)
#   AND ("systematic review" OR "meta-analysis") AND (PUB_YEAR:[2021 TO 3000])
# 这类串带字段限定标签（TITLE_ABS:/PUB_YEAR:）和库名前缀，而 A2 检索的基座
# OpenAlex 只支持 search= 关键词串——字段标签原样透传会 0 命中（实测）。
# 本函数把成型串归一化为「各源通用关键词串」：剥离库名前缀/字段标签/综述与
# 研究设计词/年份窗口，保留引号短语与概念词，年份单独提取交给 year_from。
# 归一化结果再由各源 fetch 层翻译成自己的方言（EPMC→TITLE_ABS:、PubMed→[tiab]、
# OpenAlex→search= 空格串），即「OpenAlex 基座 + 自动翻译其他源」。
# 注意：OpenAlex 的 search= 不是布尔引擎，OR 当文本处理会放大到 30 万篇，
# 故 AND/OR/NOT 一律空格化；EPMC 侧靠 _concept_groups 同义词表恢复 DHA/fish oil
# 这类真同义 OR，非同义 OR 展开为空格后按相关性召回（可查准性换可查全性）。
_FIELD_LABEL_RE = re.compile(
    r"\b(?:TITLE_ABS|TITLE|ABSTRACT|PUB_YEAR|PUB_TYPE|TITLE_ABS|KEYWORD|MESH|MAJR|"
    r"JOURNAL|JOURNAL_ISO|AUTH|AUTHOR|DOI|PMID|ISSN)\s*:\s*", re.I)
_DB_PREFIX_RE = re.compile(
    r"^\s*(?:PubMed|Europe\s*PMC|EPMC|OpenAlex|Web\s*of\s*Science|WOS|Cochrane|"
    r"Embase|MEDLINE|Scopus|ISI)\s*[:：]\s*", re.I)
_YEAR_RANGE_RE = re.compile(
    r"\b(?:PUB_YEAR|PUBLICATION_YEAR|YEAR)\s*:\s*\[\s*(\d{4})\s+TO\s+(\d{4})\s*\]"
    r"|\b(\d{4})\s*[:：]\s*(\d{4})\s*\[\s*dp\s*\]"
    r"|\b(\d{4})\s*-\s*(\d{4})\s*\[\s*dp\s*\]", re.I)
# 综述/研究设计整段（含 AND 前缀与括号封装）——文献检索阶段检索原始研究，
# 这类限定词属于「选题查重」口径，不该进入原始研究检索式（且默认 include_reviews=False）。
_REVIEW_DESIGN_RE = re.compile(
    r"\b(?:systematic\s+review|meta-?analysis|meta-?analyses|scoping\s+review|"
    r"umbrella\s+review|narrative\s+review|literature\s+review|review|"
    r"randomi[sz]ed\s+controlled\s+trial|randomi[sz]ed|controlled\s+trial)\b", re.I)
_BOOL_OP_RE = re.compile(r"\b(?:AND|OR|NOT|AND\s+NOT)\b", re.I)
# PubMed 方括号字段后缀：[tiab] / [Title/Abstract] / [dp] / [pt] 等——整段连同方括号剥离。
_PUBMED_FIELD_SUFFIX_RE = re.compile(
    r"\[\s*(?:tiab|ti|ab|ot|dp|pt|mh|nm|tw|au|so|doi|pmid|"
    r"title/abstract|title|abstract|publication type|publication date|mesh terms?)\s*\]", re.I)


def normalize_structured_query(text):
    """成型布尔检索式 → 通用关键词串 + 年份窗口。

    仅在检测到「成型串」特征（字段标签 / 库名前缀 / 年份区间 / 布尔操作符）
    时才归一化；普通关键词串原样返回（changed=False），不破坏既有行为。

    返回 dict:
      query      归一化后的关键词串（保留引号短语）
      year_from  提取到的起始年份；无则 None
      changed    是否发生了归一化
      notes      剥离/展开说明（供 A2 面板审计展示）
    """
    raw = str(text or "").strip()
    # raw 保留原始串，供 PRISMA 检索式快照给出「归一化前 → 归一化后」对照。
    out = {"query": raw, "raw": raw, "year_from": None, "changed": False, "notes": []}
    if not raw:
        return out

    # 0) 引号短语先整段保护：后续正则绝不能改写短语内部。
    #    实测未保护时："fish oil" OR "omega 3" → "fish oil omega 3"（OR 变 AND）；
    #    "systematic review of depression" → "  of depression"（核心词被删）。
    _phrases = []
    _dropped_review_phrases = []
    def _stash_phrase(m):
        phrase = m.group(0)
        inner = phrase.strip('"').strip()
        # 整段就是综述/研究设计词的引号短语 → 整段丢弃；
        # 短语里还有别的核心词（如 "systematic review of depression"）→ 保护，不删一半。
        if inner and _REVIEW_DESIGN_RE.fullmatch(inner):
            _dropped_review_phrases.append(inner)
            return " "
        _phrases.append(phrase)
        return "\x00P%d\x00" % (len(_phrases) - 1)
    s = re.sub(r'"[^"]*"', _stash_phrase, raw)

    structured = bool(_DB_PREFIX_RE.search(s) or _YEAR_RANGE_RE.search(s)
                      or _BOOL_OP_RE.search(s) or _FIELD_LABEL_RE.search(s))
    if not structured:
        return out

    # 1) NOT 排除语义：OpenAlex search= 不支持 NOT，直接空格化会把
    #    "depression NOT bipolar" 变成 "depression bipolar"（排除变必含，语义反转）。
    #    fail-safe：短语外出现 NOT 就整串放弃归一化，保持原样交各源自行处理。
    if re.search(r"\bNOT\b", s, re.I):
        out["notes"].append("检测到 NOT 排除语义，空格化会反转含义，已跳过归一化")
        return out

    notes = []

    # 1) 库名前缀（实测「PubMed：」全角前缀让 EPMC 命中 60 → 2）
    if _DB_PREFIX_RE.search(s):
        s = _DB_PREFIX_RE.sub("", s, count=1).strip()
        notes.append("已剥离库名前缀")

    # 2) 年份窗口 → year_from（取起始年；年份区间从检索串移除，交 year_from 通道）
    m = _YEAR_RANGE_RE.search(s)
    if m:
        groups = [g for g in m.groups() if g]
        if groups:
            out["year_from"] = int(groups[0])
            notes.append("已提取年份窗口 %s → 起始年 %s" % (m.group(0).strip(), groups[0]))
        s = _YEAR_RANGE_RE.sub(" ", s)

    # 3) 综述/研究设计词（文献检索找原始研究，这类词属查重口径且默认排除综述）
    found = _REVIEW_DESIGN_RE.findall(s) + _dropped_review_phrases
    if found:
        s = _REVIEW_DESIGN_RE.sub(" ", s)
        notes.append("已去除综述/研究设计词 %s" % "、".join(sorted(set(
            w.strip() for w in found)))[:80])

    # 4) 字段标签剥离（保留其后值）——冒号式（TITLE_ABS:）+ 方括号式（[tiab]）
    hit_field = bool(_FIELD_LABEL_RE.search(s) or _PUBMED_FIELD_SUFFIX_RE.search(s))
    if hit_field:
        s = _FIELD_LABEL_RE.sub(" ", s)
        s = _PUBMED_FIELD_SUFFIX_RE.sub(" ", s)
        notes.append("已剥离字段限定标签")

    # 5) 布尔操作符 / 括号 / 方括号 → 空格（OpenAlex search= 非布尔引擎）
    s = _BOOL_OP_RE.sub(" ", s)
    s = re.sub(r"[()\[\]{}]", " ", s)
    tokens = [t for t in re.findall(r'"[^"]+"|\S+', s) if t]
    # 去重复词（保序、大小写不敏感），保留引号短语原样
    seen, uniq = set(), []
    for t in tokens:
        k = t.strip('"').lower()
        if k in seen:
            continue
        seen.add(k)
        uniq.append(t)
    q = " ".join(uniq).strip()
    # 回填受保护的引号短语——必须在去重之后，避免占位符干扰词级比较
    for _i, _phrase in enumerate(_phrases):
        q = q.replace("\x00P%d\x00" % _i, _phrase)

    if not q:
        # 纯年份串等：归一化后无剩余关键词 → 保留原串，避免空查询进入检索
        out["notes"] = notes + ["归一化后无剩余关键词，保留原串"]
        return out
    # 2026-12-14 假 0 修复：结构化检索式里的结果短语 / Cochrane 期刊全称
    # 必须在归一化这一步就剔除，否则残留进 topic 后各探针再次 AND → 假 0。
    _before = q
    q = _drop_outcome_phrases(q)
    q = re.sub(r'"The Cochrane database of systematic reviews"', " ", q, flags=re.I)
    q = re.sub(r"\bjour\b", " ", q, flags=re.I)
    q = re.sub(r"\s+", " ", q).strip()
    if q != _before:
        notes.append("已剔除结果短语/期刊限定残留词")
    if q != raw:
        out["query"] = q
        out["changed"] = True
    out["notes"] = notes
    return out


def _drop_outcome_phrases(text):
    """剔除结果短语（O 维度），统一委托本技能内的 query_defuser 副本。

    MASTER: ct-base/adapters/query_defuser.py::drop_outcome_phrases
    实测「SGLT2i + CKD + renal protection + cardiovascular benefits」：
      含结果词 → RCT 0 / CDSR 0；剔除 → RCT 25 / CDSR 3。
    不得在此重写正则——副本由 publish_inject.py 从 MASTER 逐字注入。
    """
    return _qd_drop_outcome_phrases(text)


def _core_topic(text):
    """主题串检索前剔除通用修饰词，只留核心医学词——防止长主题全 AND 命中塌缩。

    2026-12-09 实测回归：中文主题「DHA 鱼油补充对成人抑郁症的疗效」经翻译得
    `DHA fish oil supplementation adult depression efficacy`（7 词），_build_query
    把每个词都当核心词 AND，命中塌到 0（本地直连/V2 两通道一致）：
      7 词+SR+年 = 0；7 词 = 1；5 词(DHA fish oil depression) = 71；
      3 词(fish oil depression) = 284；2 词(omega-3 depression) = 1765。
    其中 adult / efficacy / supplementation 等属通用人群/评价词，不应作必选 AND。

    复用 RCT 探针已有的 `_RCT_PICO_GENERIC_WORDS`（adult/efficacy/effect/treatment/
    patients…），与 RCT 剔除口径一致。护栏：
      - 只剔通用词，不动疾病/干预核心词（实测 PD-1/SGLT2 等主题词数不变）；
      - 剔除后不足 2 个词 → 回退原串（宁可宽也不塌缩/剔空）；
      - 仅用于**主题串**，PICOS 维度由 _picos_en_terms 另行处理，不受影响。
    """
    t = str(text or "").strip()
    if not t or _has_cjk(t):
        return t
    dropped = _drop_outcome_phrases(t)
    words = [w for w in re.split(r"\s+", dropped) if w]
    kept = [w for w in words if w.strip('"').lower() not in _RCT_PICO_GENERIC_WORDS]
    if len(kept) < 2:
        return t
    return " ".join(kept)


# ── 主题串「概念组」归并（2026-12-09）───────────────────────────────────────
# 病根：翻译产出的英文主题常把**同一概念的不同说法**并列成多个词
# （DHA / fish oil / omega-3），旧逻辑逐词 AND，要求标题/摘要/关键词里同时出现
# 全部说法 → 命中塌缩。Europe PMC 字段限定口径实测（DHA 鱼油-抑郁症）：
#   DHA AND fish AND oil AND supplementation AND depression = 41
#   + "systematic review"/"meta-analysis" + 近 5 年            = 3
#   + PUB_TYPE 严格 + 近 5 年                                 = 1
#   (DHA OR (fish AND oil)) AND depression                    = 1234
#   + SR/MA 字样 + 近 5 年                                    = 231
#   + PUB_TYPE 严格 + 近 5 年                                 = 41
# 处置：命中同义词表的词/短语合并为一个 OR 组（组内 OR、组间仍 AND）。
# 未命中任何组时返回 None → 完全退回原行为（逐词 AND），既有选题口径不变。
# 只收「同一物质/同一类别」的真同义，不做泛化扩张；需要时按主题继续追加。
_CONCEPT_SYNONYM_GROUPS = (
    ("dha", "epa", "fish oil", "omega-3", "omega 3", "n-3", "n3",
     "docosahexaenoic acid", "eicosapentaenoic acid"),
    ("vitamin d", "cholecalciferol", "calcitriol", "25-hydroxyvitamin d"),
    ("probiotic", "probiotics", "lactobacillus", "bifidobacterium"),
)


def _concept_groups(text):
    """把英文主题串拆成概念组：同义词/同义短语归一组，其余每词自成一组。

    返回 [["DHA", "fish oil"], ["depression"]] 形式；无同义命中返回 None。
    短语按最长匹配（3-gram → 2-gram → 1-gram）识别，避免 fish / oil 被拆散后
    与「fish oil」这个短语组冲突。
    """
    t = str(text or "").strip()
    if not t or _has_cjk(t):
        return None
    tokens = [w for w in re.split(r"\s+", t) if w]
    low = [w.strip('"').lower() for w in tokens]
    used = [False] * len(tokens)
    buckets = {}   # 组键 -> 命中词形列表
    order = []
    for n in (3, 2, 1):
        i = 0
        while i + n <= len(tokens):
            if any(used[i:i + n]):
                i += 1
                continue
            phrase = " ".join(low[i:i + n])
            gi = None
            for k, g in enumerate(_CONCEPT_SYNONYM_GROUPS):
                if phrase in g:
                    gi = k
                    break
            if gi is None:
                i += 1
                continue
            for j in range(i, i + n):
                used[j] = True
            key = ("g", gi)
            if key not in buckets:
                buckets[key] = []
                order.append(key)
            form = " ".join(tokens[i:i + n])
            if form.lower() not in [x.lower() for x in buckets[key]]:
                buckets[key].append(form)
            i += n
    for idx, w in enumerate(tokens):
        if not used[idx]:
            key = ("w", idx)
            buckets[key] = [w]
            order.append(key)
    groups = [buckets[k] for k in order]
    if not any(len(g) > 1 for g in groups):
        return None
    return groups


def _epmc_phrase_scope(phrase):
    """多词术语用 `TITLE_ABS:"短语"`（EPMC 原生标题+摘要合并字段）。

    2026-12-10 真值集实测（40 篇，PubMed 原文判定真值）：
    | 写法 | 假阳 | 精确率 |
    |---|---|---|
    | `(TITLE:"fish oil" OR ABSTRACT:"fish oil" OR KEYWORDS:"fish oil")` | 8/12 | 25% |
    | `(TITLE:fish…) AND (TITLE:oil…)` 逐词 | 1/5 | 60% |
    | `TITLE_ABS:"fish oil"` | 0/4 | 75–95% |

    假阳全部来自 `KEYWORDS:` 字段（去掉它假阳即归零），与引号无关——12-09 那次
    把 25% 精确率误判成「引号让字段限定失效」是错的。逐词 AND 也不够准：fish 与
    oil 各自出现但不相邻时会被误收，故用短语形式。
    """
    p = str(phrase or "").strip()
    if not p:
        return ""
    return 'TITLE_ABS:"%s"' % p


def _ncbi_phrase_scope(phrase):
    """整短语字段限定（PubMed 多词无引号会 AND 拆词）。

    用 `[tiab]`（标题+摘要）而非 `[ti]+[ab]+[ot]`——`[ot]` 是 MeSH Entry Terms，
    会把只有 MeSH 标引的文献算进来，与 EPMC `TITLE_ABS:` 口径不一致（详见
    `_ncbi_field_scope` 的实测数据）。
    """
    p = '"%s"' % str(phrase or "").strip()
    return "%s[tiab]" % p


def _topic_scope(text, builder, phrase_builder=None, groups=None):
    """主题串 → 字段限定检索式：概念组内 OR、组间 AND。

    组内变体若为短语（如 fish oil），整短语走 `phrase_builder` 加引号检索
    —— 实测 Europe PMC 里 `"fish oil"`（231）比 `fish AND oil`（84）召回更高，
    因为索引把 fish-oil 当单一 token，拆词反而漏。
    `builder` / `phrase_builder` 分别传 EPMC 或 NCBI 版本，保证两源同源。

    groups（2026-12-09）：外部传入的概念组（来自 concept_groups.ensure_groups 的
    LLM 归组结果，dict 列表）。为 None 时回退内置同义词表 `_concept_groups()`。
    外部组未覆盖的词自动补成独立组，保证不因模型漏词而丢掉检索限定。
    两者都无命中时直接 `builder(text)`，与改造前完全一致。
    """
    gl = None
    if groups:
        gl = _external_groups(text, groups)
    if not gl:
        gl = _concept_groups(text)
    if not gl:
        return builder(text)
    pb = phrase_builder or builder
    parts = []
    for g in gl:
        variants = []
        for v in g:
            words = [w for w in str(v).split() if w]
            if not words:
                continue
            variants.append("(" + pb(v) + ")" if len(words) > 1 else builder(v))
        variants = [x for x in variants if x]
        if len(variants) == 1:
            parts.append(variants[0])
        elif variants:
            parts.append("(" + " OR ".join(variants) + ")")
    return " AND ".join(p for p in parts if p) or builder(text)


# 「类别泛词」黑名单（2026-12-09）：这类词表示「某一类药物/疗法/人群」，与具体
# 靶点名不是同义关系，绝不能并进 OR 组——否则等于「该靶点 或 任何该类药」，命中
# 爆炸。实测 LLM 把 "PD-1 inhibitor" 拆成 ["PD-1","inhibitor"] 同组 OR，即此坑。
_GROUP_OR_BLOCKLIST = frozenset({
    "inhibitor", "inhibitors", "antagonist", "antagonists", "agonist", "agonists",
    "agent", "agents", "drug", "drugs", "compound", "compounds",
    "blockade", "blocker", "blockers",
    "therapy", "therapies", "treatment", "treatments", "management",
    "supplement", "supplements", "supplementation", "administration", "intake",
    "intervention", "interventions", "effect", "effects", "efficacy", "effectiveness",
    "adult", "adults", "patients", "patient", "participants", "population",
})


def _external_groups(text, groups):
    """外部概念组 → [[v,...],...]，并补齐主题串里被漏掉的词。

    2026-12-09 三道口径保护：
    ① **越界变体丢弃**：LLM 归组基于完整主题（可能含 supplementation/adult 等
       已被 `_core_topic` 剔除的通用词），而本函数拿到的 text 是剔除后的串。
       变体只要含一个 text 里没有的词就丢弃，否则会把通用词重新塞回 AND 链。
    ② **泛词不入 OR 组**：实测 LLM 会把 "PD-1 inhibitor" 拆成 `["PD-1",
       "inhibitor"]` 放同一组做 OR —— 语义错误，PD-1 是特异靶点、inhibitor 是
       类别泛词，OR 后等于「PD-1 或任何抑制剂」，命中爆炸。凡组内含类别泛词
       （inhibitor/agent/drug/therapy…）的多变体组，一律拆回单变体（= 逐词 AND，
       与改造前一致），只让「同物质/同概念」的真同义进 OR。
    ③ **漏词补齐**：模型少写一个词时按「text 词集 − 已覆盖词集」补成独立组，
       检索口径只增不减，绝不因模型漏词而悄悄放宽。
    """
    allowed = set(w for w in re.split(r"[^0-9A-Za-z]+", str(text or "").lower()) if w)
    if not allowed:
        return None
    gl = []
    covered = set()
    for g in groups or []:
        vs = g.get("variants") if isinstance(g, dict) else g
        keep = []
        for v in (vs or []):
            s = str(v).strip()
            if not s:
                continue
            ws = [w for w in re.split(r"[^0-9A-Za-z]+", s.lower()) if w]
            if not ws or any(w not in allowed for w in ws):
                continue
            if s.lower() not in [k.lower() for k in keep]:
                keep.append(s)
        if not keep:
            continue
        if len(keep) > 1 and any(
                w in _GROUP_OR_BLOCKLIST
                for v in keep for w in re.split(r"[^0-9A-Za-z]+", v.lower()) if w):
            gl.extend([[v] for v in keep])      # 泛词组 → 拆回逐词 AND
        else:
            gl.append(keep)
        covered.update(w for v in keep for w in re.split(r"[^0-9A-Za-z]+", v.lower()) if w)
    if not gl:
        return None
    for w in re.split(r"\s+", str(text or "")):
        wl = w.strip('"').lower()
        if not wl or wl in covered:
            continue
        if re.search(r"[^0-9a-z\-]", wl):
            continue
        gl.append([w.strip('"')])
        covered.add(wl)
    return gl if any(len(g) > 1 for g in gl) else None


def _field_scoped_terms(text):
    """把英文主题拆成核心词，每个词包成字段限定表达式（共用词表规则）。

    2026-11-19 用户裁定：检索一律限定在 TITLE / ABSTRACT / KEYWORDS 三字段，
    杜绝全文自由词假阳性（实测 EPMC 全文 3–14 倍放大、40–90% 假阳性）。
    EPMC 与 NCBI 共用本函数拆词，只在语法映射上各自转换（见 _epmc_field_scope /
    _ncbi_field_scope），保证两源口径一致。
    """
    t = re.sub(r"[()]", " ", str(text or "").strip())
    t = re.sub(r"[^0-9A-Za-z\s-]", " ", t)
    words = []
    for w in t.split():
        wl = w.lower()
        if wl in _EPMC_STOPWORDS:
            continue
        if len(w) < 2 and not w.isdigit():
            continue
        words.append('"%s"' % w if "-" in w else w)
    return words


def _mesh_synonyms(words):
    """对每个核心词取 MeSH 同义词（离线词表 → MeSH exact API → 人工缩写表）。

    2026-11-19 用户裁定：优先 MeSH API 自动扩展，查不到再人工运维；
    离线词表（ct-literature 33 条精选词）作为零网络快速路径。
    失败静默降级——扩展器任何异常都不阻断检索。
    """
    try:
        from mesh_expand import expand_query
        return expand_query(words, enabled=True)
    except Exception:  # noqa: BLE001 - 扩展器不可用 → 原词继续
        return words


def _epmc_field_scope(text):
    """EPMC 字段限定 + MeSH 同义词扩展。

    每词（可能扩展为 OR 组）→ 对每个变体包 `TITLE_ABS:<term>`，组内 OR、
    不同核心词之间 AND。

    2026-12-10 真值集实测（40 篇，PubMed 原文判定标题/摘要是否真含目标词）：

    | 写法 | 假阳 | 精确率 |
    |---|---|---|
    | `(TITLE:x OR ABSTRACT:x OR KEYWORDS:x)`（旧写法） | 2/23 | 87% |
    | `(TITLE:x OR ABSTRACT:x)`（去 KEYWORDS） | 0/21 | 95% |
    | `TITLE_ABS:x`（原生合并字段） | 0/21 | 95% |

    **`KEYWORDS:` 分支会污染 OR 组**（2026-12-10 二次实测定性）：
    · 单字词 `KEYWORDS:DHA` 全局恒 0（记录 keywordList 含该词也查不到）——该字段
      对单字不建索引，分支恒空，加进 OR 组无害也无用；
    · 多词短语 `KEYWORDS:"fish oil"` 会让**整个 OR 组退化为全文匹配**：
      `(TITLE:"fish oil" OR ABSTRACT:"fish oil" OR KEYWORDS:"fish oil")` = 38881，
      与全文 `"fish oil"` 命中数精确相等；两字段 OR 只有 14406（2.7 倍假阳）。
    引号本身无问题：两字段 OR = 14406 与 `TITLE_ABS:"fish oil"` = 14406 完全相等。
    故全部改用 EPMC 原生的 `TITLE_ABS:`（标题+摘要合并索引），语义与 11-19
    用户裁定的「标题/摘要限定」完全一致，且无需三字段 OR。
    """
    words = _field_scoped_terms(text)
    if not words:
        return str(text or "").strip()
    expanded = _mesh_synonyms(words)
    groups = []
    for item in expanded:
        # item 可能是原词 "SGLT2" 或 OR 组 '(SGLT2 OR "sodium...")'
        s = item.strip()
        if s.startswith("(") and s.endswith(")"):
            inner = s[1:-1]
            # 按 OR 拆变体（词组带引号，简单 split(' OR ') 安全）
            variants = [v.strip() for v in inner.split(" OR ") if v.strip()]
        else:
            variants = [s]
        groups.append("(" + " OR ".join(
            "TITLE_ABS:%s" % v for v in variants) + ")")
    return " AND ".join(groups)


def _ncbi_field_scope(text):
    """NCBI 字段限定 + MeSH 同义词扩展（`[tiab]` = 标题+摘要）。

    2026-12-10 口径对齐：从 `[ti] OR [ab] OR [ot]` 改为 `[tiab]`。
    `[ot]`（Other Term）装的是 MeSH 词表的 Entry Terms，**不是作者关键词**，
    等于把「只有 MeSH 标引、标题摘要不含该词」的文献也算进来，口径比 EPMC 的
    `TITLE_ABS:` 宽得多。实测 PD-1/NSCLC（2021-2026，SR/MA）：`[ti]+[ab]+[ot]`
    = 190 篇，`[tiab]` = 76 篇，EPMC `TITLE_ABS` = 61 篇——`[ot]` 贡献了 60%，
    且与用户 2026-11-19 裁定的「限制在 title/abstract」不符。
    """
    words = [w.strip('"') for w in _field_scoped_terms(text)]
    if not words:
        return str(text or "").strip()
    expanded = _mesh_synonyms([w.strip('"') for w in words])
    groups = []
    for item in expanded:
        s = item.strip()
        if s.startswith("(") and s.endswith(")"):
            variants = [v.strip().strip('"') for v in s[1:-1].split(" OR ") if v.strip()]
        else:
            variants = [s.strip('"')]
        # 多词变体加引号（PubMed 多词无引号会 AND 拆词 → 假阳性/语法异常）
        def _q(v):
            return ('"%s"' % v) if (" " in v or "-" in v) else v
        groups.append("(" + " OR ".join(
            "%s[tiab]" % _q(v) for v in variants) + ")")
    return " AND ".join(groups)


def _build_query(topic, review_type, year_from, year_to, cochrane_only, picos=None,
                 groups=None):
    # 2026-11-19 用户裁定：主题与 PICOS 检索词统一走字段限定（TITLE/ABSTRACT/
    # KEYWORDS），替代旧版全文自由词 _epmc_term()——后者实测 3–14 倍放大。
    # 2026-12-09：主题串先剔除通用修饰词（adult/efficacy…），避免长主题全 AND 命中塌到 0。
    parts = [_topic_scope(_core_topic(topic), _epmc_field_scope, _epmc_phrase_scope,
                                    groups=groups)]
    for term in _picos_en_terms(picos):
        inner = term.strip()
        if inner.startswith("(") and inner.endswith(")"):
            inner = inner[1:-1]
        # 维度内枚举 = OR（同一篇不必同时含所有药）；维度之间才 AND
        parts.append(_picos_scope(inner, _epmc_field_scope))
    q = " AND ".join([p for p in parts if p]) or str(topic or "").strip()
    if cochrane_only:
        q += " AND " + COCHRANE_JOURNAL_FILTER
    else:
        if review_type == "meta-analysis":
            q += ' AND "meta-analysis"'
        elif review_type == "systematic-review":
            q += ' AND ("systematic review" OR "meta-analysis")'
        elif review_type == "rct":
            q += ' AND "randomized controlled trial"'
    if year_from or year_to:
        lo = str(year_from) if year_from else "1900"
        hi = str(year_to) if year_to else "3000"
        q += " AND (PUB_YEAR:[%s TO %s])" % (lo, hi)
    return q


def _build_strict_query(topic, year_from, year_to, picos=None, groups=None):
    """Europe PMC **严格口径**检索式：系统评价 / Meta 分析出版类型过滤。

    2026-10-30 双口径：宽松自由词命中（hit_count，词出现在标题/摘要任意位置，
    含普通文献）之外，另给「出版类型过滤」的严格系统评价/Meta 分析数。
    注意只取 Systematic Review + Meta Analysis 两种类型、不含 Review——叙述性
    综述常不含这些字样，加入后严格数会反超宽松数、破坏「子集」语义
    （实测 7513 vs 5956）。

    2026-11-03：主题与 PICOS 同样走 `_epmc_term()`（否则严格口径仍是长句 AND
    拆词，与宽松口径修复后的数字严重不一致）；PICOS 收窄与宽松口径保持一致，
    否则同一面板里两个数一个随 PICOS 变、一个不变，用户会困惑。
    """
    # 2026-11-19 用户裁定：字段限定（与 _build_query 同源）
    # 2026-12-09：主题串同样剔除通用修饰词，与宽松口径同源可比
    parts = [_topic_scope(_core_topic(topic), _epmc_field_scope, _epmc_phrase_scope,
                                    groups=groups)]
    for term in _picos_en_terms(picos):
        inner = term.strip()
        if inner.startswith("(") and inner.endswith(")"):
            inner = inner[1:-1]
        # 维度内枚举 = OR（同一篇不必同时含所有药）；维度之间才 AND
        parts.append(_picos_scope(inner, _epmc_field_scope))
    q = " AND ".join([p for p in parts if p]) or str(topic or "").strip()
    q += (' AND (PUB_TYPE:"Systematic Review" OR PUB_TYPE:"Meta Analysis")')
    if year_from or year_to:
        q += " AND (PUB_YEAR:[%s TO %s])" % (year_from or 1900, year_to or 3000)
    return q


# ── NCBI E-utilities（PubMed）并列对照源 ─────────────────────────────────────
# 2026-11-03：Europe PMC 持续 503（非偶发，实测 www.ebi.ac.uk 返回 HTTP 503），
# 而 NCBI E-utilities 实测可用（PubMed 1.4s / Cochrane 期刊过滤 2.9s）。一个 API
# 同时覆盖 PubMed 与 Cochrane 两层，作为 Europe PMC 的**并列对照源**（用户拍板
# 「双源并列」）：正常时两源数字都在结果区展示，Europe PMC 故障时仍能看到 NCBI 数。
NCBI_BASE = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
NCBI_UA = "meta-analysis-skill/2.1.1"


def _ncbi_get_json(url, timeout=10, max_retries=1, backoff=1.0):
    """GET NCBI E-utilities JSON（带重试）。

    **末位兜底执行器**（P1 归一后）：主路径已改用 ct-literature 的
    `fetch_pubmed`（esearch/efetch/esummary + 模块级节流）；本函数仅在
    ct-literature 不可用时被 `_ncbi_probe_local` 调用。

    P5（2026-11-03）：实现统一到 `http_fetch.get_json`。与 `_get_json` 的差异：
    NCBI 无 key 时限流 3 req/s，故 backoff 从 1.5s 起、只对 429/500/502/503
    重试（其他状态码立即记为失败并最终抛 RuntimeError，与原实现一致）。
    """
    return http_fetch.get_json(url, ua=NCBI_UA, timeout=timeout,
                               max_retries=max_retries, backoff=backoff,
                               retry_codes=(429, 500, 502, 503),
                               non_retryable="break",
                               what="NCBI E-utilities request")


def _ncbi_query(topic, review_type, year_from, year_to, cochrane_only, picos=None,
                groups=None):
    """构建 NCBI PubMed 检索式（2026-11-19 字段限定版）。

    用户裁定「一起改」：与 EPMC 统一为 TITLE/ABSTRACT/KEYWORDS 三字段限定。
    PubMed 映射 [ti]/[ab]/[ot]。实测无召回损失（缩写字段限定反而多 1 篇，
    因 PubMed 标引把缩写写进 ti/ab），且 NCBI 本来就没有全文放大问题。
    """
    # 2026-12-09：主题串剔除通用修饰词，与 EPMC 两口径一致（避免长主题全 AND 塌缩）
    q = _topic_scope(_core_topic(topic), _ncbi_field_scope, _ncbi_phrase_scope,
                                  groups=groups)
    for term in _picos_en_terms(picos):
        inner = term.strip()
        if inner.startswith("(") and inner.endswith(")"):
            inner = inner[1:-1]
        q += " AND " + _picos_scope(inner, _ncbi_field_scope)
    if cochrane_only:
        # 2026-12-14：PubMed 中 CDSR 规范刊名为 Cochrane Database Syst Rev；
        # 全称 [jour] 在部分查询下 0 命中，缩写稳定。
        q += ' AND "Cochrane Database Syst Rev"[jour]'
    else:
        if review_type == "meta-analysis":
            q += " AND meta-analysis"
        elif review_type == "systematic-review":
            q += " AND (systematic review OR meta-analysis)"
        elif review_type == "rct":
            q += " AND randomized controlled trial"
    if year_from or year_to:
        q += " AND %s:%s[dp]" % (year_from or 1900, year_to or 3000)
    return q


def _ncbi_strict_query(topic, year_from, year_to, picos=None, groups=None):
    """NCBI 严格口径：系统评价 / Meta 分析（出版类型 pt 过滤 + 字段限定）。"""
    # 2026-12-09：主题串剔除通用修饰词，与 EPMC 同源可比
    q = _topic_scope(_core_topic(topic), _ncbi_field_scope, _ncbi_phrase_scope,
                                  groups=groups)
    for term in _picos_en_terms(picos):
        inner = term.strip()
        if inner.startswith("(") and inner.endswith(")"):
            inner = inner[1:-1]
        q += " AND " + _picos_scope(inner, _ncbi_field_scope)
    q += " AND (systematic review[pt] OR meta-analysis[pt])"
    if year_from or year_to:
        q += " AND %s:%s[dp]" % (year_from or 1900, year_to or 3000)
    return q


def _ncbi_probe(topic, layer, year_from, year_to, max_results, topic_en, picos,
                groups=None):
    """`_ncbi_probe_uncached` 的**请求级缓存包装**（2026-12-11 用户批准）。

    背景：后端 V2 统一接口一次只能查「一个源 + 一个口径」（契约 body.source 是单值），
    无法把 Cochrane / PubMed / Europe PMC 合成一个请求 —— 所以「合并请求」落地为
    **同口径不重复出站**：同一 (层 / 主题 / 年限 / 上限 / PICOS-I,C / groups) 在
    `_PROBE_CACHE_TTL`（6 小时）内直接复用上次结果。

    效果：用户连点评估、或同一选题反复评估时，从第 2 次起**零出站**，不再消耗
    每日匿名额度（实测额度 1000/日、每次评估 4–5 次请求，连点极易打满）。

    只缓存**成功**结果（error 为 None）：失败/降级不缓存，下次仍会真跑重试——
    避免把一次偶发失败固化成 6 小时的「稳定错误」。
    """
    _q_topic = (topic_en or "").strip() or topic
    try:
        _ck = ("ncbi_probe_v2", str(layer), _q_topic,
               year_from, year_to, int(max_results or 0),
               tuple(sorted((k, str(v)) for k, v in (picos or {}).items()
                            if k in ("I", "C") and v)),
               tuple(groups or ())[:6])
    except Exception:  # noqa: BLE001 指纹算不出就不缓存（不影响主流程）
        _ck = None
    if _ck is not None:
        _hit = _probe_cache_get(_ck)
        if _hit is not None:
            return _hit
    out = _ncbi_probe_uncached(topic, layer, year_from, year_to, max_results,
                               topic_en, picos, groups)
    if _ck is not None and isinstance(out, dict) and not out.get("error"):
        _probe_cache_put(_ck, out)
    return out


def _ncbi_probe_uncached(topic, layer, year_from, year_to, max_results, topic_en, picos,
                         groups=None):
    """Probe one layer against NCBI PubMed（esearch 取命中数 + esummary 取标题）。

    返回结构与 probe() 对齐（layer/query/hit_count/strict_hit_count/works/error），
    便于前端用同一套渲染逻辑展示两源对照。

    三级降级链（S4，2026-11-04）：
      ① Coze ``pubmed`` 节点（统一限速/缓存/计费/审计）
      ② ct-literature ``fetch_pubmed.fetch(raw_query=...)``（P1 归一，跨技能复用）
      ③ ``_ncbi_probe_local`` 末位兜底（R1 豁免，§20.19.7 红线 2 不取消本地引擎）
    检索式始终由本模块构造（`_ncbi_query` / `_ncbi_strict_query`，含 PICOS 扩展），
    任何一级只做执行器。Coze 不可用时静默降级，绝不中断选题流程。
    """
    cochrane_only = (layer == "cochrane")
    q_topic = (topic_en or "").strip() or topic
    q = _ncbi_query(q_topic, "systematic-review", year_from, year_to,
                    cochrane_only, picos=picos, groups=groups)
    strict_q = (_ncbi_strict_query(q_topic, year_from, year_to, picos=picos,
                                   groups=groups)
                if layer == "pubmed" else None)

    # ① Coze pubmed 节点
    _coze = _coze_ncbi_probe(q, strict_q, max_results)
    if _coze is not None:
        try:
            works = [_project_coze_work(w, "pubmed")
                     for w in (_coze.get("projects") or [])]
            return {"layer": layer, "query": _coze.get("query") or q,
                    "hit_count": _coze.get("hit_count"),
                    "strict_hit_count": _coze.get("strict_hit_count"),
                    "strict_query": _coze.get("strict_query") or strict_q,
                    "works": works, "error": None,
                    # 2026-12-12：engine 原硬编码 "coze"，但 2026-12-07 起该链实际
                    # 默认走 V2 后端（coze_run 内部 V2 优先、且 V2 失败是 fail-closed
                    # 不降级旧 Coze）。用真实通道标，避免把 V2 延迟误判为 Coze。
                    "engine": (_coze.get("channel") or "coze"),
                    # 2026-12-08：V2 后端归属（backend=v2），诊断用
                    "provenance": _coze.get("provenance")}
        except Exception as e:  # noqa: BLE001 - 投影失败不阻断，回落下一级
            print("[WARN] Coze PubMed 结果投影失败，降级本地：%s" % e)

    # ② ct-literature 本地执行器 / ③ 末位本地兜底
    _ct = _ensure_ct_lit()
    if _ct is not None:
        try:
            payload = _ct[1].fetch(topic=None, review_type="all",
                                   max_results=max_results, run=True,
                                   raw_query=q, strict_raw_query=strict_q)
            hit_count = payload.get("hit_count")
            strict_hit = payload.get("strict_hit_count")
            works = [_project_pubmed_work(w) for w in (payload.get("works") or [])]
            return {"layer": layer, "query": q, "hit_count": hit_count,
                    "strict_hit_count": strict_hit,
                    "strict_query": strict_q if hit_count is not None else None,
                    "works": works, "error": None, "engine": "ct-literature"}
        except Exception as e:  # noqa: BLE001 - 归一执行器故障 → 回落本地执行器
            print("[WARN] ct-literature PubMed 执行失败，回落本地执行器：%s" % e)
    return _ncbi_probe_local(topic, layer, year_from, year_to, max_results,
                             topic_en, picos, groups=groups)


def _ncbi_probe_local(topic, layer, year_from, year_to, max_results,
                      topic_en, picos, groups=None):
    """NCBI PubMed 检索的**末位兜底**执行器（R1 豁免，设计稿 §11.6 R4）。

    仅当 ct-literature 执行器不可用或归一执行抛异常时才走这里；逻辑与归一前
    逐行等价（esearch → esummary，严格层单请求取 count）。
    """
    cochrane_only = (layer == "cochrane")
    q_topic = (topic_en or "").strip() or topic
    q = _ncbi_query(q_topic, "systematic-review", year_from, year_to,
                    cochrane_only, picos=picos, groups=groups)
    try:
        sp = {"db": "pubmed", "term": q, "retmode": "json",
              "retmax": max_results, "retstart": 0}
        j = _ncbi_get_json(NCBI_BASE + "/esearch.fcgi?" + urllib.parse.urlencode(sp))
        er = j.get("esearchresult") or {}
        count = er.get("count")
        ids = er.get("idlist") or []
        hit_count = int(count) if count is not None else None

        works = []
        if ids:
            time.sleep(0.4)   # NCBI 无 key 限流 3 req/s
            up = {"db": "pubmed", "id": ",".join(ids[:max_results]),
                  "retmode": "json"}
            j2 = _ncbi_get_json(NCBI_BASE + "/esummary.fcgi?" + urllib.parse.urlencode(up))
            res = j2.get("result") or {}
            for uid in res.get("uids") or []:
                rec = res.get(uid) or {}
                title = _strip_html(rec.get("title") or "")
                pubdate = rec.get("pubdate") or ""
                year = pubdate[:4] if pubdate[:4].isdigit() else None
                jname = (rec.get("fulljournalname") or rec.get("source") or "").lower()
                works.append({
                    "title": title,
                    "year": year,
                    "url": "https://pubmed.ncbi.nlm.nih.gov/%s/" % uid,
                    "pmid": uid,
                    "source": "PubMed",
                    "is_cochrane": "cochrane database of systematic reviews" in jname,
                })

        # 严格口径（仅 pubmed 层）：系统评价/Meta（pt 过滤）
        strict_hit = None
        strict_q = None
        if layer == "pubmed" and hit_count is not None:
            time.sleep(0.4)
            strict_q = _ncbi_strict_query(q_topic, year_from, year_to, picos=picos,
                                          groups=groups)
            sp2 = {"db": "pubmed", "term": strict_q, "retmode": "json", "retmax": 1}
            j3 = _ncbi_get_json(NCBI_BASE + "/esearch.fcgi?" + urllib.parse.urlencode(sp2))
            sc = (j3.get("esearchresult") or {}).get("count")
            strict_hit = int(sc) if sc is not None else None

        return {"layer": layer, "query": q, "hit_count": hit_count,
                "strict_hit_count": strict_hit, "strict_query": strict_q,
                "works": works, "error": None, "engine": "local"}
    except Exception as e:  # noqa: BLE001 - 备用源故障不阻断主流程
        return {"layer": layer, "query": q, "hit_count": None,
                "strict_hit_count": None, "strict_query": None,
                "works": [], "error": str(e), "engine": "local"}


def _build_ct_handoff(topic, layer, year_from=None, year_to=None, lang="zh"):
    """Build the ct-literature command that reproduces this probe's search
    with full retrieval machinery (verify / evidence_log / merge / Excel /
    HTML / PRISMA). This is the seamless handoff from meta-analysis topic
    selection -> comprehensive literature retrieval.

    Both skills use the SAME Europe PMC journal-filter string for Cochrane,
    so the Cochrane hit counts match exactly; the only difference is depth
    (quick dedup count here vs. full records + anti-hallucination there).
    """
    _q = json.dumps(topic, ensure_ascii=False)  # double-quoted, shell-safe
    if layer == "cochrane":
        cmd = ("python scripts/ct_literature.py --topic %s --cochrane "
               "--with-europepmc --run --out-dir ./cochrane_out" % _q)
    else:
        yf = year_from if year_from else (datetime.date.today().year - 5)
        cmd = ("python scripts/ct_literature.py --topic %s --review-type "
               "systematic-review --year-from %s --with-europepmc --run "
               "--out-dir ./pubmed_out" % (_q, yf))
    return {
        "action": "run ct-literature for full retrieval",
        "command": cmd,
        "note": _ct_handoff_note(lang),
        "same_filter": _ct_handoff_same_filter(lang),
    }


# ── Europe PMC 熔断器（2026-12-09）──────────────────────────────────────────
# 实测 EPMC 会连续吐 502/503，或单请求 20–50s（裸 curl 复现，与我们的代码无关）。
# 此时每次探针要白等 V2 10s + 本地 45s×2 ≈ 100s 才拿到「失败」，而同一时刻
# NCBI 稳定在 1.5–2.4s。熔断：连续 2 层失败即开闸 10 分钟，期间 EPMC 两层直接
# 返回 unavailable，交给 NCBI 兜底（取数链 `_novelty_counts` / `_extract_dedup_counts`
# 2026-12-10 主口径切为 NCBI 后，EPMC 熔断不再影响评分取数（只影响交叉校验展示）。
# 只作用于探针路径；用户主动发起的 ct-literature 正式检索不受影响。
_EPMC_BREAKER = {"fails": 0, "until": 0.0}
_EPMC_BREAKER_THRESHOLD = 2
_EPMC_BREAKER_COOLDOWN = 600.0


def _epmc_breaker_open():
    return time.time() < _EPMC_BREAKER["until"]


def _epmc_breaker_note(ok):
    """记录一次 EPMC 探针结果：成功清零，连续失败达阈值则开闸冷却。"""
    if ok:
        _EPMC_BREAKER["fails"] = 0
        _EPMC_BREAKER["until"] = 0.0
        return
    _EPMC_BREAKER["fails"] += 1
    if _EPMC_BREAKER["fails"] >= _EPMC_BREAKER_THRESHOLD:
        _EPMC_BREAKER["until"] = time.time() + _EPMC_BREAKER_COOLDOWN


def probe(topic, layer="pubmed", review_type="systematic-review",
          year_from=None, year_to=None, max_results=10, topic_en=None,
          picos=None, query_override=None, groups=None, llm_config=None, lang="zh"):
    """Probe one dedup layer against Europe PMC.

    Args:
        topic: free-text PICO-derived query (e.g. "PD-1 inhibitors NSCLC 2nd line").
               作为面向用户的展示主题；实际检索串优先用 `topic_en`。
        layer: "cochrane" (Cochrane Library via Europe PMC) or "pubmed"
               (published SR/MA on PubMed/MEDLINE).
        review_type: for pubmed layer — meta-analysis | systematic-review | rct.
        year_from / year_to: inclusive publication-year bounds (None = open).
        max_results: cap on returned work records (hit_count is always the
                     full API total, not capped).
        topic_en: 英文检索词（可选）。提供时用于构建 Europe PMC 查询串——
           Europe PMC 索引英文摘要，中文主题直送几乎必 0 命中，故英文优先。
        picos: 人工确认的 PICOS（可选）。提供时其 I/C 维度（英文，中文自动翻译）
           以 AND 收窄检索式——2026-11-03 用户需求「改 PICOS 后检索数量要变」。
        query_override: 成品布尔检索式（可选）。提供时跳过 _build_query 的字段限定
           与 review_type 过滤，直送原式（仅追加年份窗口）；用于云端重建给出的
           候选方向 query 已是完整检索式的场景。普通调用不要传。

    Returns:
        dict with keys: layer, query, hit_count (int|None), cochrane_count (int),
        works (list), error (str|None), ct_handoff (dict). On request failure,
        hit_count=None and error is set — callers degrade gracefully (do NOT
        crash the workflow).
    """
    cochrane_only = (layer == "cochrane")
    # 2026-12-09 熔断开闸：EPMC 近期连续失败 → 本层直接不可用，交给 NCBI 兜底，
    # 不再每次白等 V2 10s + 本地 45s×2（合计约 100s）才拿到失败。
    if _epmc_breaker_open():
        # 2026-12-11 修复（用户反馈「选题评估中原先会生成的检索式怎么没有了」）：
        # 熔断只决定「要不要联网取命中数」，不能吞掉检索式本身。原实现此处
        # query=None → ct_handoff.cochrane_query/pubmed_query 全空 → 前端「可复用
        # 检索式」面板整块消失。此处按与正常路径完全相同的规则构造并返回 q，
        # 保证 EPMC 故障 / 熔断期间用户仍能看到并复制检索式。
        _q_topic = (topic_en or "").strip() or topic
        if query_override:
            _bq = str(query_override).strip()
            if year_from or year_to:
                _bq += " AND (PUB_YEAR:[%s TO %s])" % (year_from or 1900, year_to or 3000)
        else:
            _bq = _build_query(_q_topic, review_type, year_from, year_to,
                               cochrane_only, picos=picos, groups=groups)
        return {
            "layer": layer, "query": _bq, "hit_count": None, "cochrane_count": 0,
            "strict_hit_count": None, "strict_query": None, "works": [],
            "error": ("Europe PMC 熔断中（近期连续失败，约 %d 秒后重试）；"
                      "本层数字请以 NCBI 对照源为准"
                      % max(0, int(_EPMC_BREAKER["until"] - time.time()))),
            "breaker": True, "provenance": None, "engine": "breaker",
            "ct_handoff": _build_ct_handoff(topic, layer, year_from, year_to, lang=lang),
        }
    # 英文检索词优先；缺失则退回原始主题（中文主题会命中极低，由调用方警示）
    q_topic = (topic_en or "").strip() or topic
    if query_override:
        # 2026-11-20：候选方向由云端给出**成品布尔检索式**（含 AND/OR/括号 +
        # 自带 RCT/SR 限定）。此类 query 不能再经 _build_query 的字段限定与
        # review_type 过滤二次加工（会条件叠加、命中被压到 0/1）。直送原式，
        # 仅保留全局年份窗口（与其它探针口径一致）；picos 也不再叠加，因为
        # 成品式已含 PICO 语义。严格口径 = 原式 + 出版类型过滤。
        q = str(query_override).strip()
        if year_from or year_to:
            q += " AND (PUB_YEAR:[%s TO %s])" % (year_from or 1900, year_to or 3000)
        strict_q = None
        if layer == "pubmed":
            strict_q = str(query_override).strip()
            strict_q += ' AND (PUB_TYPE:"Systematic Review" OR PUB_TYPE:"Meta Analysis")'
            if year_from or year_to:
                strict_q += " AND (PUB_YEAR:[%s TO %s])" % (year_from or 1900, year_to or 3000)
    else:
        q = _build_query(q_topic, review_type, year_from, year_to, cochrane_only,
                         picos=picos, groups=groups)
        # 严格口径只在 pubmed 层取（Cochrane 层本身已是期刊过滤，无需再叠加 pt）。
        strict_q = (_build_strict_query(q_topic, year_from, year_to, picos=picos,
                                        groups=groups)
                    if layer == "pubmed" else None)

    engine = "local"
    prov = None  # 2026-12-08：V2 后端归属（backend=v2），从 coze_run 结果透传
    hit_count = None
    strict_hit = None
    strict_error = None
    collected = []
    error = None

    # ── 三级降级链（S4，2026-11-04）──
    # ① Coze europepmc 节点（2026-12-07 起底层走 V2 ct-literature@python）
    # ② ct-literature 本地执行器（P1 归一）③ _epmc_local_execute 末位兜底
    _coze = _coze_epmc_probe(q, strict_q, max_results)
    # 2026-12-12（需求 B · 落点 A）：V2/Coze 失败即记账，早开 EPMC 熔断。
    # 原实现把记账放在整条链末尾（旧 L1534），失败要先白等完整降级链
    # （V2 10s + 本地 28s×2 或 alltime 45s×2）才记一次，连续 2 次≈200s 才开闸。
    # 前移后：4 路并发共享模块级 _EPMC_BREAKER，第 1 路 V2 超时 fails=1、
    # 第 2 路 fails=2 开闸，第 3/4 路进 probe() 时在闸口（L1422）直接短路，
    # 跳过本地重试。注意：不得改为 per-request 局部变量。
    # 本地兜底拿到数不清零——V2 超时已说明同一 EPMC 上游链路不稳，
    # 恢复只靠 600s 冷却到期或一次真正的 V2 成功（链尾 note(True)）。
    if _coze is None:
        _epmc_breaker_note(False)
    if _coze is not None:
        try:
            hit_count = _coze.get("hit_count")
            strict_hit = _coze.get("strict_hit_count")
            collected = [_project_coze_work(w, "epmc")
                         for w in (_coze.get("projects") or [])]
            engine = "coze"
            prov = _coze.get("provenance")  # V2 时 backend=v2，旧 coze 时 None
        except Exception as e:  # noqa: BLE001 - 投影失败不阻断，回落下一级
            print("[WARN] Coze Europe PMC 结果投影失败，降级本地：%s" % e)
            hit_count, strict_hit, collected, prov = None, None, [], None

    if engine != "coze":
        _ct = _ensure_ct_lit()
        if _ct is not None:
            engine = "ct-literature"
            try:
                # 检索式（含引号策略 / PICOS / 日期 / Cochrane 过滤）由本模块构造，
                # 经 raw_query 交给 ct-literature 执行；strict_raw_query 只取命中数。
                payload = _ct[0].fetch(topic=None, review_type="all",
                                       max_results=max_results, run=True,
                                       raw_query=q, strict_raw_query=strict_q)
                hit_count = payload.get("hit_count")
                strict_hit = payload.get("strict_hit_count")
                collected = [_project_epmc_work(w) for w in (payload.get("works") or [])]
            except Exception as e:  # noqa: BLE001 - 归一执行器故障 → 回落本地执行器
                print("[WARN] ct-literature Europe PMC 执行失败，回落本地执行器：%s" % e)
                engine = "local"
                hit_count, strict_hit, collected, error, strict_error = \
                    _epmc_local_execute(q, strict_q, max_results)
        else:
            hit_count, strict_hit, collected, error, strict_error = \
                _epmc_local_execute(q, strict_q, max_results)

    # For the pubmed layer, also count any Cochrane reviews that surfaced
    # (post-filter, robust against query-term variance).
    cochrane_count = sum(1 for w in collected if w.get("is_cochrane"))

    # 2026-12-11 修复（第 4 次复发根因）：ct-literature 的 fetch_europepmc.fetch()
    # 在 EPMC 上游 503/超时时只 print("[WARN] ...") 然后 break，把 payload 以
    # hit_count=None 且**不带 error** 的形式返回；本函数此前直接透传该组合，
    # 于是前端 pmText 走「hit_count 为 None 且 error 为空 → 探针不可用」分支，
    # 把「上游故障」误报成「探针没跑」。这是 2026-12-09 熔断 / 12-10 换主源 /
    # 12-11 加超时之后仍反复坏的真正根因：错误在归一执行层被吞，止于此函数。
    # 铁律：拿不到命中数就必须有 error 说明（0 命中是合法值，不受影响）。
    if hit_count is None and error is None:
        error = ("Europe PMC 上游未返回命中数（服务暂不可用 / 限流 / 超时）；"
                 "本层数字请以 NCBI 对照源为准")
        if strict_hit is None and not strict_error:
            strict_error = error
    # 2026-12-12（需求 B）：链尾只记「真正的 V2 成功」用于清零熔断计数。
    # 失败记账已前移到 `_coze is None` 处，此处不再对失败重复 note(False)，
    # 也不让本地兜底/ct-literature 拿到数把刚开的闸清零（语义见前移点注释）。
    # 仅当 V2 路径（engine=="coze"）成功拿到命中数且无 error 时 note(True)。
    if engine == "coze" and hit_count is not None and not error:
        _epmc_breaker_note(True)

    return {
        "layer": layer,
        "query": q,
        "hit_count": hit_count,
        "cochrane_count": cochrane_count,
        "strict_hit_count": strict_hit,
        # strict_query 只在严格层确实跑过（主请求成功且拿到 hitCount）时回显，
        # 与归一前语义一致（失败时前端不显示一个「没跑过」的检索式）。
        "strict_query": strict_q if (error is None and hit_count is not None) else None,
        "strict_error": strict_error,
        "works": collected[:max_results],
        "error": error,
        # 执行层来源（ct-literature | local）——供探针面板诊断「归一是否生效」，
        # 不影响既有字段契约。
        "engine": engine,
        # 2026-12-08：真实后端归属。coze_run 走 V2 时为 {backend:v2,skill,op}，
        # 降级到本地执行器时为 None。与 engine 旧标签并存，仅供诊断，不改既有字段。
        "provenance": prov,
        "ct_handoff": _build_ct_handoff(q_topic, layer, year_from, year_to, lang=lang),
    }


def _epmc_local_execute(q, strict_q, max_results):
    """Europe PMC 检索的**末位兜底**执行器（R1 豁免，设计稿 §11.6 R4 / §8 R6）。

    仅当 ct-literature 执行器不可用（技能未安装 / 发布沙箱未 bundled）或归一
    执行抛异常时才走这里。逻辑与归一前逐行等价（分页取题录 + idlist 取严格
    口径命中数），保证「不取消本地引擎」（§20.19.7 红线 2）。

    返回 (hit_count, strict_hit_count, works, error, strict_error)。
    """
    collected = []
    hit_count = None
    page = 1
    per = 25
    while len(collected) < max_results:
        params = {
            "query": q,
            "format": "json",
            "resultType": "core",
            "pageSize": min(per, max_results - len(collected)),
            "page": page,
        }
        try:
            j = _get_json(BASE + "?" + urllib.parse.urlencode(params))
        except Exception as e:  # noqa: BLE001 - degrade, don't abort workflow
            return None, None, [], str(e), None
        if hit_count is None:
            hit_count = j.get("hitCount")
        results = (j.get("resultList") or {}).get("result", [])
        if not results:
            break
        for rec in results:
            collected.append(_extract(rec))
        if len(results) < per:
            break
        page += 1
        time.sleep(0.3)

    strict_hit = None
    strict_error = None
    if strict_q and hit_count is not None:
        try:
            _sj = _get_json(BASE + "?" + urllib.parse.urlencode({
                "query": strict_q, "format": "json",
                "resultType": "idlist", "pageSize": 1, "page": 1}))
            strict_hit = _sj.get("hitCount")
        except Exception as e:  # noqa: BLE001 - strict layer degrades silently
            strict_error = str(e)
    return hit_count, strict_hit, collected[:max_results], None, strict_error


# ── 探针结果缓存（2026-11-06 选题速览 504 止血③）─────────────────────────────
# 按「已解析英文检索词 + 年份 + PICOS + max_results」命中，避免「重新评估」重复打外网。
# 缓存的是 dedup_probe / rct_probe 的**网络结果**（真实命中数 + 前几篇题录），
# 本地启发式 a1_topic_selection 不在缓存内 —— 每次仍本地重算，保证评分随 PICOS 变化。
_PROBE_CACHE = {}
_PROBE_CACHE_TTL = 6 * 3600          # 6 小时
_PROBE_CACHE_LOCK = threading.Lock()


def _hashable_key(key):
    """缓存键兜底（2026-12-11）：key 里可能含 dict（groups/PICOS），tuple 不可哈希。"""
    try:
        hash(key)
        return key
    except TypeError:
        return json.dumps(key, sort_keys=True, ensure_ascii=False, default=str)


def probe_primary(topic, layer, review_type="systematic-review", year_from=None,
                  year_to=None, max_results=1, topic_en=None, picos=None,
                  groups=None, log=None):
    """按 `META_PROBE_PRIMARY` 选源的统一探针入口（2026-12-12）。

    背景：`probe()` 只打 Europe PMC 单层；`META_PROBE_PRIMARY` 原先只在
    `dedup_probe`（选题快检）内部生效，导致**候选方向补数**（block_a 的
    `_enrich_candidate_landscape` 直接调 `probe`）仍走 EPMC，无法享受换源。
    本函数把「源选择 + 失败回退」收敛为一处，供所有非 dedup_probe 的调用点复用。

    行为：
      · PRIMARY=ncbi（**2026-12-14 起为默认**）：先走 NCBI 同口径探针；若 hit_count
        为 None 或报错，**自动回退 EPMC**（NCBI 通道偶发返回 0，硬切会误判）；
      · PRIMARY=auto：直接走 EPMC（2026-12 前的旧默认，保留以兼容显式设置）。
    """
    prim = (os.environ.get("META_PROBE_PRIMARY") or "ncbi").strip().lower()
    if prim == "ncbi":
        # 2026-12-12（用户裁定）：**固定优先 NCBI**，NCBI 失败才用备选 EPMC。
        # 与 auto 的区别只在「优先谁」：auto 是 EPMC 优先（EPMC 时好时坏 → 同一题
        # 两次评估可能一次用 EPMC 数、一次用 NCBI 数 → 波动）；ncbi 模式把常态锁定
        # 在 NCBI（稳定 1.5–2.4s），只有 NCBI 失败才降级到 EPMC，且降级会打标可辨。
        # 注：此处「优先 + 备选」用串行而非并行——NCBI 正常时约 2s 即返回，若并行
        # 等 EPMC 反而被其 16–32s 拖住；失败时才付 EPMC 的代价，属少见路径。
        try:
            _nc = _ncbi_probe(topic, layer, year_from, year_to, max_results,
                              topic_en or topic, picos, groups=groups)
            if isinstance(_nc, dict) and _nc.get("hit_count") is not None \
                    and not _nc.get("error"):
                return _nc
            if log is not None:
                log.warning("[probe_primary] NCBI %s 无果(hit=%s err=%s) → 降级 EPMC 备选",
                            layer, (dict(_nc).get("hit_count") if isinstance(_nc, dict) else None),
                            (dict(_nc).get("error") if isinstance(_nc, dict) else None))
        except Exception as e:  # noqa: BLE001 — 换源失败一律降级备选，不中断
            if log is not None:
                log.warning("[probe_primary] NCBI %s 异常 → 降级 EPMC 备选：%s", layer, e)
    # auto（默认）：保持 2026-11 起的原行为，EPMC 优先
    return probe(topic, layer=layer, review_type=review_type, year_from=year_from,
                 year_to=year_to, max_results=max_results, topic_en=topic_en,
                 picos=picos, groups=groups)


def _probe_cache_get(key):
    key = _hashable_key(key)
    with _PROBE_CACHE_LOCK:
        v = _PROBE_CACHE.get(key)
        if v is None:
            return None
        if v[0] > time.time():
            return v[1]
        _PROBE_CACHE.pop(key, None)
    return None


def _probe_cache_put(key, value, ttl=_PROBE_CACHE_TTL):
    key = _hashable_key(key)
    with _PROBE_CACHE_LOCK:
        _PROBE_CACHE[key] = (time.time() + ttl, value)
        # 简单裁剪：超 200 项时清掉已过期项，避免常驻内存膨胀
        if len(_PROBE_CACHE) > 200:
            _now = time.time()
            for _k in [k for k, (e, _) in _PROBE_CACHE.items() if e <= _now]:
                _PROBE_CACHE.pop(_k, None)


def _dedup_cache_key(topic_en, year_from, year_to, max_results,
                     cochrane_window_years, picos, lang="zh"):
    # 2026-11-20 审计修复：SR/MA 检索式只用 I/C（见 _picos_en_terms），P/O/S
    # 从不进检索串。故缓存指纹只纳入 I/C——P/O/S 改动不再触发无意义缓存失效。
    _picos = frozenset((k, str(v)) for k, v in (picos or {}).items()
                       if k in ("I", "C") and v)
    # v3（2026-11-20）：指纹从「全部五维」收窄为「仅 I/C」，语义变化必须升版本，
    # 否则会命中 v2 按五维缓存的旧结果。
    # v2（2026-11-19 F5）：_picos_scope 给每个 OR 项补括号（修 `A AND B OR C` 的
    # 优先级错误），检索式变了但 topic/picos 没变 → 必须升版本，否则命中旧缓存。
    # v4（2026-12-10）：字段限定从「三字段 OR」改为 EPMC 原生 `TITLE_ABS:`，
    # 命中数整体下移（DHA 严格 41→15），不升版本会命中旧口径缓存。
    # v5（2026-12-10）：NCBI 侧 `[ti]+[ab]+[ot]` → `[tiab]`，命中数下移
    # （PD-1 190→76），不升版本会命中旧口径缓存。
    # v6（2026-12-10）：主口径由 Europe PMC 切为 NCBI（用户裁定 A），
    # primary_source 语义与取数源同时变更，必须升版本。
    # v7（2026-12-13）：纳入界面语言。_out.sources.caliber / ct_handoff.note 由
    # _source_map(lang) 源头双语化后写入缓存；旧 key 不含 lang → ZH 快评命中 EN
    # 请求写入的缓存后 caliber 原样带成英文（E2E 16:44「误伤」）。升版本 + 纳入
    # lang 让 EN/ZH 各存各的 caliber，杜绝串味；testing 6 参数调用默认 zh 不受影响。
    _lang_key = "en" if str(lang or "zh").lower().startswith("en") else "zh"
    return ("dedup-v8", (topic_en or "").strip().lower(), year_from, year_to,
            max_results, cochrane_window_years, _picos, _lang_key)


def _rct_cache_key(q_topic, year_from, year_to, max_results):
    # v5（2026-11-19）：窄口径主路径改走 PICOS 的 P AND I，传入的 q_topic 已是
    # 实际检索式；版本号必须升，否则会命中 v4 按题名缓存的旧结果（104 篇那批）。
    # v4 曾增加 total_broad（宽窄双口径）；v3 改为 TITLE/ABSTRACT/KEYWORDS 字段限定。
    # v7（2026-12-10）：同上，RCT 窄口径改 `TITLE_ABS:`。
    # v9（2026-12-10 裁定 A 补漏）：RCT 主口径由 Europe PMC 切为 NCBI PubMed
    #   `[pt]` + `[tiab]`，旧缓存的 total 是 EPMC 数，口径已失效，必须整体淘汰。
    return ("rct-v10", (q_topic or "").strip().lower(), year_from, year_to, max_results)


def _ncbi_rct_query(q_topic, picos=None):
    """NCBI RCT 严格口径检索式（2026-12-10 裁定 A 补漏）。

    与 `_ncbi_query` 的 SR/MA 字段限定同源：主题与 PICOS 走 `[tiab]`
    （标题+摘要），设计维度用 PubMed 出版类型标签
    `"Randomized Controlled Trial"[pt]`（NLM 人工标引，比自由词稳定）。

    PICOS 仍用 P AND I，与主源口径一致（`_rct_pico_query` +
    `_ncbi_field_scope`）；无可用 P/I 时回退题名字段限定裸串。
    返回 (query, dims)。
    """
    _pico_q, _dims = _rct_pico_query(picos, scope_fn=_ncbi_field_scope)
    # 2026-12-14 假 0 修复：裸串路径也要剔除结果导向词（protection/benefits 等），
    # 否则同一主题填了 PICOS 出 30 篇、没填 PICOS 就假 0（口径不一致）。
    core = _pico_q or _ncbi_field_scope(_pico_core_text(q_topic))
    if not core:
        return "", _dims
    return core + ' AND "Randomized Controlled Trial"[pt]', _dims


def _ncbi_rct_count(query, max_results=8):
    """NCBI esearch 取 RCT 命中数 + esummary 取题录（主口径取数器）。

    返回 (works, hits, error)；works 与 `_ncbi_probe_local` 同构精简题录，
    hits 为 int/None。esummary 失败不影响 hits（esearch 已取到计数）。
    """
    if not query:
        return [], None, "NCBI RCT 检索式为空"
    sp = {"db": "pubmed", "term": query, "retmode": "json",
          "retmax": max(1, min(max_results, 20)), "retstart": 0}
    try:
        j = _ncbi_get_json(NCBI_BASE + "/esearch.fcgi?" + urllib.parse.urlencode(sp))
        er = j.get("esearchresult") or {}
        _c = er.get("count")
        hits = int(_c) if _c is not None else None
        ids = er.get("idlist") or []
    except Exception as e:  # noqa: BLE001 - 优雅降级，交给 EPMC 交叉校验源
        return [], None, "NCBI RCT esearch 失败: %s" % e
    works = []
    if ids:
        try:
            time.sleep(0.4)  # NCBI 无 key 限流 3 req/s
            up = {"db": "pubmed", "id": ",".join(ids), "retmode": "json"}
            j2 = _ncbi_get_json(NCBI_BASE + "/esummary.fcgi?" + urllib.parse.urlencode(up))
            res = (j2.get("result") or {})
            for uid in res.get("uids") or []:
                rec = res.get(uid) or {}
                _pub = str(rec.get("pubdate") or "")
                works.append({
                    "title": _strip_html(rec.get("title") or ""),
                    "year": _pub[:4] if _pub[:4].isdigit() else None,
                    "url": "https://pubmed.ncbi.nlm.nih.gov/%s/" % uid,
                    "pmid": uid,
                    "source": "PubMed",
                    "is_cochrane": False,
                })
        except Exception:
            pass  # 题录失败只影响 sample，不影响计数主结果
    return works, hits, None


_ALLTIME_CACHE_TTL = 30 * 24 * 3600   # 全年份 SR 数按主题缓存 30 天（用户裁定 2026-11-19）


def _alltime_sr_probe(topic_en, picos=None, groups=None):
    """查 **NCBI `[pt]` 严格口径** SR/MA 的**全年份**命中数（N2 趋势信号的分母）。

    用户裁定（2026-11-19）：实现 A 方案——额外跑一路全年份检索，但按主题缓存
    30 天，避免每次评估都打外网。

    2026-12-10 用户裁定 A：源由 Europe PMC 改为 **NCBI**。理由：近 5 年 broad_n
    已取 NCBI 严格数，若全年份分母仍走 EPMC，同一报告的分子分母不同源，
    「近 5 年占全年份比例」这个趋势信号会失真。两源口径已统一为「标题+摘要」，
    切换不影响可比性。不加年份过滤。失败返回 None，绝不阻断主流程。
    """
    q_topic = (topic_en or "").strip()
    if not q_topic or _has_cjk(q_topic):
        return None
    # 2026-11-20：与 _dedup_cache_key 同口径——全年份 SR 检索也只用 I/C，
    # 指纹只纳入实际参与检索的 I/C（P/O/S 改动不该让 30 天缓存失效）。
    key = ("alltime-sr-v6", q_topic.lower(),
           tuple(sorted((k, str(v)) for k, v in (picos or {}).items()
                        if k in ("I", "C") and v)))
    hit = _probe_cache_get(key)
    if hit is not None:
        return hit
    try:
        q = _ncbi_strict_query(q_topic, None, None, picos=picos,
                               groups=groups)  # 无年份 → 全年份
        sp = {"db": "pubmed", "term": q, "retmode": "json", "retmax": 0}
        # 2026-12-12（需求 A）：alltime 探针 45s×2 → 12s×1（需求文档指定，
        # 与 EPMC 主链兜底是两处独立改动；NCBI 直连正常 1.5–2.4s）。
        j = _ncbi_get_json(NCBI_BASE + "/esearch.fcgi?" + urllib.parse.urlencode(sp),
                           timeout=12, max_retries=1)
        n = (j.get("esearchresult") or {}).get("count") if isinstance(j, dict) else None
        n = int(n) if n is not None else None
        if n is not None:
            _probe_cache_put(key, n, ttl=_ALLTIME_CACHE_TTL)
        return n
    except Exception:
        return None


def _strict_n(layer_dict):
    """取严格口径命中数（兼容 int 与 {"hit_count": int} 两种历史形态）。"""
    v = (layer_dict or {}).get("strict_hit_count")
    if isinstance(v, dict):
        v = v.get("hit_count")
    return v if isinstance(v, int) else None


def _relax_groups(groups):
    """L2 放宽策略：移除**一个非锚点**概念组，返回新组列表（无法放宽返回 None）。

    2026-12-09：为什么只删非锚点——纯统计剪枝会优先删疾病/人群词（删掉
    depression 后命中暴涨），检索立刻跑偏到「鱼油的一切文献」。锚点组
    （condition / population）永不移除，只牺牲 other / outcome / intervention。
    优先级：other → outcome → intervention（越不承担主题语义的越先删）。
    """
    if not groups or len(groups) < 2:
        return None
    rank = {"other": 0, "outcome": 1, "intervention": 2}
    cands = []
    for i, g in enumerate(groups):
        role = (g.get("role") or "other") if isinstance(g, dict) else "other"
        if role in ("condition", "population"):
            continue
        cands.append((rank.get(role, 3), i))
    if not cands:
        return None
    cands.sort()
    drop = cands[0][1]
    out = [g for i, g in enumerate(groups) if i != drop]
    return out or None


def dedup_probe(topic, year_from=None, year_to=None, max_results=8,
                cochrane_window_years=0, topic_en=None, picos=None,
                concept_groups=None, llm_config=None, lang="zh"):
    """Run the self-contained two-layer dedup probe (Cochrane + PubMed SR/MA).

    This is the DEFAULT Stage-4 evidence source for topic selection — it runs
    live and returns real hit counts, so the novelty ranking (R7) is grounded
    in actual literature, not templates.

    Args:
        topic: PICO-derived query string.
        year_from / year_to: bounds for the PubMed layer (default: last 5 years
                             if both None).
        max_results: top titles to return per layer.
        cochrane_window_years: if >0, restrict Cochrane layer to the last N
                              years (default 0 = no year bound on Cochrane).
        picos: 人工确认的 PICOS（可选）。I/C 维度参与检索式（中文自动翻译），
               使检索数量随 PICOS 变化（2026-11-03 用户需求）。
        concept_groups: 概念组（可选，[{role, variants}, ...]）。来自前端确认或
               concept_groups.ensure_groups() 的自动归组；为空时本函数自行取
               （缓存 → LLM → 自学习对 → 内置同义词表）。

    Returns:
        dict: topic, layers {cochrane, pubmed_meta}, summary (human-readable
        dedup signal), any_error (bool).
    """
    if year_from is None and year_to is None:
        year_from = datetime.date.today().year - 5
    # 2026-11-19 用户裁定方案 B：SR/MA 两层统一时间窗——Cochrane 层与 PubMed 层
    # 都用同一个 year_from（默认近5年），消除「PubMed 近5年 / Cochrane 全年份」
    # 混两个时间尺度的口径不一致。
    # cochrane_window_years 仍兼容：显式传 >0 时用它覆盖（可自定义 Cochrane 专属窗）。
    if cochrane_window_years and cochrane_window_years > 0:
        c_year_from = datetime.date.today().year - cochrane_window_years
    else:
        c_year_from = year_from

    # 中文主题 + 无英文检索词 → 自动翻译（2026-09-22 用户纠正）。
    # 技能（Agent）上下文里 LLM 在场、翻译是天然能力；网页端服务是独立进程、
    # Agent 不在回路里，此前只能让用户手填英文题名——等于把机器该干的活推给用户。
    # 现补上 `topic_translate`（复用 WorkBuddy 本机 OpenAI 兼容端点），网页端与
    # 技能上下文行为一致；只有**自动翻译也不可用**时才回退到索要英文检索词。
    _en = (topic_en or "").strip()
    auto_translated = False
    trans_error = None
    if not _en and _has_cjk(topic):
        _tr_reason = {}
        try:
            from topic_translate import translate_to_english
            _en = (translate_to_english(topic, reason_out=_tr_reason,
                                       llm_config=llm_config) or "").strip()
        except Exception as e:  # noqa: BLE001 - 翻译不可用不能中断探针
            trans_error = "%s: %s" % (type(e).__name__, e)
        else:
            # 失败原因带出（2026-10-20）：区分「端点全挂 / 主题超长 / 输出不合规」，
            # 让 notice 给出可操作诊断而不是一句笼统的「未能自动翻译」。
            if not _en and _tr_reason.get("reason"):
                trans_error = _tr_reason["reason"]
        auto_translated = bool(_en)
    if _en:
        topic_en = _en

    # 自动翻译仍拿不到英文 → 拦下并显式索要（跑下去只会得到误导性的
    # 「Cochrane 0 篇 = 新颖选题」假信号，还白费一次请求与限流额度）。
    # 2026-12-13 澄清：本字段只表示「中文研究主题没能翻成英文检索词」，
    # 与"结果译文/报告是否残留中文"完全无关（后者由 report_i18n 负责）。
    # 勿把它当作 EN 界面 CJK 残留指标——EN 结果里它恒为 False 是正确行为。
    cjk_untranslated = _has_cjk(topic) and not (topic_en or "").strip()
    if cjk_untranslated:
        _why = (("Auto-translation unavailable: %s" % trans_error) if trans_error
                else "no valid English search terms could be generated") if _is_en(lang) else (
                   ("自动翻译不可用：%s" % trans_error) if trans_error else "未能自动翻译出合规的英文检索词")
        notice = (("⚠ The research topic is in Chinese, but Europe PMC indexes English abstracts; %s, "
                   "so no English search was run — a direct Chinese query would almost certainly return "
                   "0 hits (not a true absence of literature).\n"
                   "Action: enter an English expression of this topic in the \"English search terms\" box "
                   "above (e.g. \"SGLT2 inhibitors chronic kidney disease renal protection "
                   "cardiovascular outcomes\"), then click \"Help me select a topic\" again to see real hits."
                   % _why) if _is_en(lang) else
                  ("⚠ 研究主题为中文，但 Europe PMC 索引的是英文摘要；%s，"
                   "故未能以英文检索，中文直检几乎必然 0 命中（并非真无文献）。\n"
                   "处理：在上方「英文检索词」框填入本主题的英文表达（如 "
                   "“SGLT2 inhibitors chronic kidney disease renal protection cardiovascular outcomes”）"
                   "后重新点「先帮我选题」即可看到真实命中。" % _why))
        _blocked = lambda layer, yf, yt: {
            "layer": layer, "query": None, "hit_count": None,
            "cochrane_count": 0, "works": [], "error": None,
            "untranslated": True,
            "ct_handoff": _build_ct_handoff(topic, layer, yf, yt, lang=lang),
        }
        return {
            "topic": topic,
            "topic_en": None,
            "cjk_untranslated": True,
            "auto_translated": False,
            "trans_error": trans_error,
            "notice": notice,
            "layers": {
                "cochrane": _blocked("cochrane", c_year_from, year_to),
                "pubmed_meta": _blocked("pubmed", year_from, year_to),
                # 2026-11-03：NCBI 并列源同样拦下（中文未翻译时检索无意义）
                "ncbi_cochrane": _blocked("ncbi_cochrane", c_year_from, year_to),
                "ncbi_pubmed": _blocked("ncbi_pubmed", year_from, year_to),
            },
            "summary": ("The Chinese topic could not be auto-translated to English and no English "
                        "search terms were provided; the probe was skipped (to avoid false 0-hit "
                        "results from a Chinese query).") if _is_en(lang) else (
                        "中文主题未能自动翻译为英文且未提供英文检索词，探针已跳过执行"
                        "（避免以中文字符误检为 0 命中）。"),
            "any_error": False,
            "ct_handoff": {
                "note": _ct_handoff_note(lang),
                "same_filter": _ct_handoff_same_filter(lang),
                "cochrane": _build_ct_handoff(topic, "cochrane", c_year_from, year_to, lang=lang),
                "pubmed": _build_ct_handoff(topic, "pubmed", year_from, year_to, lang=lang),
                "cochrane_query": None,
                "pubmed_query": None,
            },
        }

    # 2026-11-06 止血③：按「已解析英文 + 年份 + PICOS」命中缓存，重新评估不再打外网
    _ck = _dedup_cache_key(topic_en, year_from, year_to, max_results,
                           cochrane_window_years, picos, lang=lang)
    _cached = _probe_cache_get(_ck)
    if _cached is not None:
        return copy.deepcopy(_cached)

    # 2026-12-09：概念组归组（L1 LLM → L3 缓存 → L4 自学习对 → 内置词表兜底）。
    # 放在缓存查询之后：命中缓存时无需再付一次归组成本。
    _groups, _groups_src = concept_groups, ("user" if concept_groups else None)
    if not _groups:
        try:
            from concept_groups import ensure_groups
            _ent = ensure_groups(topic_zh=topic, topic_en=topic_en)
            if _ent:
                _groups, _groups_src = _ent.get("groups"), _ent.get("source")
        except Exception as e:  # noqa: BLE001 - 归组失败不能阻断检索
            print("[concept_groups] 归组不可用，回退内置词表：%s" % e, flush=True)

    # 2026-11-06 止血②：四个子探针并发而非串行，墙钟缩到一批的最慢者而非累加。
    # NCBI 两路合并到一个线程内串行（无 key 限流 3 req/s），再与 Europe PMC 两路并发。
    def _run_cochrane():
        return probe(topic, layer="cochrane", year_from=c_year_from,
                     llm_config=llm_config,
                     year_to=year_to, max_results=max_results, topic_en=topic_en,
                     picos=picos, groups=_groups, lang=lang)
    def _run_pubmed():
        return probe(topic, layer="pubmed", review_type="systematic-review",
                     llm_config=llm_config,
                     year_from=year_from, year_to=year_to, max_results=max_results,
                     topic_en=topic_en, picos=picos, groups=_groups, lang=lang)
    def _run_ncbi_pair():
        # 2026-12-12（实测 30.9s → 16.9s，提速 1.83x）：
        # `_ncbi_probe` 主路径实际走 ① Coze 云端通道（engine="coze"），**不经过**
        # 本地 NCBI 的 3 req/s 限流，故两路无需串行；原实现固定 `sleep(0.4)` +
        # 串行，等于白等多一层的整段耗时。
        # 仅当 Coze/ct-literature 均不可用、回退 ③ 本地直连 NCBI 时，才需要串行
        # 规避限流 → 用 META_NCBI_PAIR_PARALLEL=0 强制旧行为。
        _par = (os.environ.get("META_NCBI_PAIR_PARALLEL", "1") or "1").strip() != "0"
        if _par:
            from concurrent.futures import ThreadPoolExecutor as _TPE
            with _TPE(max_workers=2) as _ex2:
                _f1 = _ex2.submit(_ncbi_probe, topic, "cochrane", c_year_from, year_to,
                                  max_results, topic_en, picos, _groups)
                _f2 = _ex2.submit(_ncbi_probe, topic, "pubmed", year_from, year_to,
                                  max_results, topic_en, picos, _groups)
                return _f1.result(), _f2.result()
        # 串行旧径（本地直连兜底专用）：NCBI 无 key 限流 3 req/s
        _nc = _ncbi_probe(topic, "cochrane", c_year_from, year_to,
                          max_results, topic_en, picos, groups=_groups)
        time.sleep(0.4)
        _np = _ncbi_probe(topic, "pubmed", year_from, year_to,
                          max_results, topic_en, picos, groups=_groups)
        return _nc, _np

    def _run_alltime():
        # N2：全年份 SR 数（30 天缓存；失败返回 None 不阻断）
        return _alltime_sr_probe(topic_en, picos, groups=_groups)

    # 显式换源开关（META_PROBE_PRIMARY=ncbi|auto）。
    #   ncbi —— 跳过 Europe PMC 两路，直接把 NCBI 结果映射到主层（服务器直连可用时最快）；
    #   auto —— 旧行为（EPMC 优先，失败/熔断由 NCBI 兜底）。
    # **2026-12-14 默认由 auto 改为 ncbi**（用户裁定 EPMC 降为备用源）：当天实测
    # EPMC 同一主题单请求 10–41s、TTFB 10.2→18.0→28.5s 递增、间歇 503；NCBI 同口径
    # 0.3–1.5s 全部成功（总命中 4804 / CDSR 1 / RCT 86）。原注释「本机 NCBI 直连
    # 不可达」的前提已不成立（.env 配了 NCBI_API_KEY，实测直连可用）。
    # Cochrane 层不因跳过 EPMC 而丢失——NCBI 通道自带 `_ncbi_probe(topic, "cochrane", …)`。
    _primary = (os.environ.get("META_PROBE_PRIMARY") or "ncbi").strip().lower()
    _run_epmc = _primary != "ncbi"

    _ex = ThreadPoolExecutor(max_workers=4)
    try:
        f_c = _ex.submit(_run_cochrane) if _run_epmc else None
        f_p = _ex.submit(_run_pubmed) if _run_epmc else None
        f_n = _ex.submit(_run_ncbi_pair)
        f_a = _ex.submit(_run_alltime)
        cochrane = f_c.result() if f_c else {"layer": "cochrane", "hit_count": None,
                                             "works": [], "error": "skipped(primary=ncbi)",
                                             "engine": "skipped"}
        pubmed = f_p.result() if f_p else {"layer": "pubmed", "hit_count": None,
                                           "strict_hit_count": None, "works": [],
                                           "error": "skipped(primary=ncbi)",
                                           "engine": "skipped"}
        ncbi_cochrane, ncbi_pubmed = f_n.result()
        alltime_sr = f_a.result()
    finally:
        _ex.shutdown(wait=False)

    if not _run_epmc:
        # 主层直接用 NCBI 的数字（同口径：Cochrane 期刊过滤 / SR-MA [pt] 严格）
        if ncbi_cochrane.get("hit_count") is not None:
            cochrane = dict(ncbi_cochrane, layer="cochrane", source="ncbi")
        if ncbi_pubmed.get("hit_count") is not None:
            pubmed = dict(ncbi_pubmed, layer="pubmed", source="ncbi")

    # 2026-12-09 L2：命中自适应放宽。EPMC 严格口径 < 5 时自动移除一个非锚点概念组
    # 重跑 PubMed 层一次（疾病/人群锚点永不移除）；命中反而变小则保留原结果。
    # 只跑一次，不做循环——宁可少放宽，也不能把检索式抖成不可复现。
    _relaxed_applied = False
    _strict0 = _strict_n(pubmed)
    if _groups and _strict0 is not None and _strict0 < 5:
        _rg = _relax_groups(_groups)
        if _rg:
            try:
                _p2 = probe(topic, layer="pubmed", review_type="systematic-review",
                            llm_config=llm_config,
                            year_from=year_from, year_to=year_to,
                            max_results=max_results, topic_en=topic_en,
                            picos=picos, groups=_rg, lang=lang)
                _s2 = _strict_n(_p2)
                if _s2 is not None and _s2 > _strict0:
                    pubmed, _relaxed_applied, _groups = _p2, True, _rg
            except Exception:  # noqa: BLE001 - 放宽失败就用原结果
                pass

    parts = []
    # ── 主口径（2026-12-10 用户裁定 A）────────────────────────────────────
    # 主口径 = NCBI `[pt]`（NLM 人工标引）+ `[tiab]`（标题+摘要）。
    # 依据（七主题 + 八次连续实测，详见 references/topic_report_dialog.md §2.15）：
    #   · 同口径命中 7/7 主题 NCBI ≥ EPMC（16/467/76/43/8/95/7 vs 15/444/61/37/7/87/7）
    #   · 延迟 P50 0.9s vs EPMC 5.9s（最坏 2.2s vs 13.1s）
    #   · 语法可靠性：EPMC 两个月内踩两个解析器坑（KEYWORDS 短语让 OR 组退化为全文）
    #   · Cochrane 层两源实测完全一致（1/3/1/5），切换不影响数值
    # Europe PMC 降为交叉校验：不再参与评分取数，只作人工核对与宽松层展示。
    _nc = ncbi_cochrane.get("hit_count")
    _np = ncbi_pubmed.get("hit_count")
    _nps = ncbi_pubmed.get("strict_hit_count")
    _ep_strict = (pubmed.get("strict_hit_count") or {}).get("hit_count") if isinstance(pubmed.get("strict_hit_count"), dict) else pubmed.get("strict_hit_count")
    # 主口径可用性只看 PubMed 严格层（broad_n 的实际来源），不能因 Cochrane 成功就算。
    _nc_ok = _nps is not None
    _ep_ok = _ep_strict is not None
    if _nc_ok:
        parts.append("NCBI PubMed (primary): Cochrane %s / PubMed SR-MA strict %s"
                     % (_nc if _nc is not None else "unavailable", _nps))
    else:
        parts.append("NCBI PubMed (primary): Cochrane %s / PubMed SR-MA strict unavailable%s"
                     % (_nc if _nc is not None else "unavailable",
                        "（已改用 Europe PMC 交叉校验源，口径同为「标题+摘要」，"
                        "实测交集 78–94%，不影响判定）" if _ep_ok else ""))
    if _ep_ok or pubmed.get("hit_count") is not None:
        parts.append("Europe PMC (cross-check): Cochrane %s / PubMed SR-MA strict %s"
                     % (cochrane.get("hit_count") if cochrane.get("hit_count") is not None else "unavailable",
                        _ep_strict if _ep_strict is not None else "unavailable"))
    else:
        parts.append("Europe PMC (cross-check): probe unavailable")
    if pubmed.get("hit_count") is not None:
        # 2026-10-30 口径标注：PubMed 层是自由词宽松匹配（词出现在标题/摘要任意位置
        # 即计入，含普通文献），非严格 SR 出版类型统计——有意宁高勿低作去重威胁估计。
        parts.append("Europe PMC PubMed loose (any mention of 'systematic review/meta-analysis', last %s y): %s" % (
            (datetime.date.today().year - (year_from or datetime.date.today().year)),
            pubmed["hit_count"]))
    summary = "; ".join(parts)

    # 2026-11-03：PICOS 限定是否生效（供前端提示「检索式已按 PICOS 收窄」）。
    # 复用 _build_query 里已翻译的结果（内存缓存命中，不会重复翻译）。
    _picos_terms = _picos_en_terms(picos)

    _en_final = (topic_en or "").strip() or None
    _notice = None
    if auto_translated:
        _notice = ("ℹ 主题为中文，已自动翻译为英文检索式（主口径 NCBI PubMed）："
                   "「%s」。如需更正，可在下方修订后重查。" % _en_final)
    _out = {
        "topic": topic,
        "topic_en": _en_final,
        "topic_en_source": "auto" if auto_translated else ("user" if _en_final else None),
        "auto_translated": auto_translated,
        "trans_error": trans_error,
        "cjk_untranslated": False,
        "notice": _notice,
        "layers": {"cochrane": cochrane, "pubmed_meta": pubmed,
                   # 2026-11-03：NCBI E-utilities 并列对照源（Europe PMC 故障时仍可用）
                   "ncbi_cochrane": ncbi_cochrane, "ncbi_pubmed": ncbi_pubmed},
        "summary": summary,
        # 2026-12-11：逐指标数据源（前端/报告统一取这里，避免各自猜源）
        "sources": _source_map(cochrane, pubmed, ncbi_cochrane, ncbi_pubmed, lang=lang),
        # 2026-11-19 N2：全年份严格口径 SR 数（30 天缓存），供 novelty 趋势信号用
        "alltime_sr_count": alltime_sr,
        "any_error": bool(cochrane.get("error") or pubmed.get("error")),
        # 2026-11-03：PICOS 是否参与检索式（I/C 限定），供前端提示。
        "picos_applied": bool(_picos_terms),
        "picos_terms": _picos_terms,
        # 2026-12-09：概念组归组结果与来源（llm / cache / learned / user），
        # 供前端展示与复盘；relaxed=True 表示 L2 已自动放宽过一个非锚点组。
        "concept_groups": _groups,
        "concept_groups_source": _groups_src,
        "concept_groups_relaxed": _relaxed_applied,
        # 2026-12-10 用户裁定 A：主口径 = NCBI（`[pt]` 人工标引 + `[tiab]`）。
        # 评分链路直接取 NCBI 严格数，本字段标注实际来源，供前端与复盘核对。
        "primary_source": ("ncbi" if _nc_ok else ("europepmc" if _ep_ok else None)),
        "ct_handoff": {
            "note": _ct_handoff_note(lang),
            "same_filter": _ct_handoff_same_filter(lang),
            "cochrane": _build_ct_handoff(topic, "cochrane", c_year_from, year_to, lang=lang),
            "pubmed": _build_ct_handoff(topic, "pubmed", year_from, year_to, lang=lang),
            "cochrane_query": cochrane.get("query"),
            "pubmed_query": pubmed.get("query"),
        },
    }
    # 2026-12-09 L3/L4：回写命中数 + 累计同义对（缓存自维护，人工零介入）。
    try:
        from concept_groups import record_hits
        record_hits(topic_en, _groups, {
            "epmc_cochrane": cochrane.get("hit_count"),
            "epmc_pubmed_strict": _ep_strict,
            "epmc_pubmed_loose": pubmed.get("hit_count"),
            "ncbi_pubmed_strict": _nps,
        }, filter_text=_core_topic(topic_en))
    except Exception:  # noqa: BLE001 - 统计失败不影响检索结果
        pass
    # 2026-12-09：**降级结果不进 6 小时缓存**。EPMC 挂掉时拿到的 NCBI 数字系统性
    # 偏低（实测 DHA 主题：NCBI strict 17 vs EPMC 41、NCBI Cochrane 1 vs EPMC 5），
    # 若按常规 6h 缓存，EPMC 恢复后用户仍会一直看到低估的数字，且毫无察觉。
    # 降级结果只做 60 秒短缓存（挡住同一请求内的重复打网），下次评估会重新试 EPMC。
    # 2026-12-10：主口径改为 NCBI 后，「降级」= 主口径缺失（只剩 EPMC 交叉校验）或任一层报错。
    _degraded = (_out.get("primary_source") != "ncbi") or bool(_out.get("any_error"))
    _probe_cache_put(_ck, _out, ttl=60 if _degraded else _PROBE_CACHE_TTL)
    return _out


def _parse_authors(author_string):
    """Split Europe PMC `authorString` ("Mocking RJ, Harmsen I, Assies J.") into
    block_c._author_label-compatible records: [{"family": "Mocking"}, ...].

    Only the surname is taken (initials dropped) because in-text citations and
    reference lists of the manuscript use `Surname (Year)`.
    """
    if not isinstance(author_string, str) or not author_string.strip():
        return []
    out = []
    for chunk in author_string.split(","):
        chunk = chunk.strip().rstrip(".")
        if not chunk:
            continue
        # "Mocking RJ" -> family "Mocking", initials "RJ"
        parts = chunk.split()
        fam = parts[0] if parts else chunk
        ini = "".join(parts[1:])[:8]
        rec = {"family": fam}
        if ini:
            rec["initials"] = ini
        out.append(rec)
    return out


def _infer_study_type(pub_types):
    """Map Europe PMC pubType list -> short design label used by block_c._plur()."""
    pt = " ".join(str(x).lower() for x in (pub_types or []))
    if "meta-analysis" in pt:
        return "meta-analysis"
    if "systematic review" in pt:
        return "systematic review"
    if "randomized controlled trial" in pt:
        return "randomized controlled trial"
    if "clinical trial" in pt:
        return "clinical trial"
    if "review" in pt:
        return "review"
    if "observational" in pt or "cohort" in pt:
        return "observational study"
    return "study"


def _extract_rich(rec):
    """Normalize one Europe PMC record with manuscript-grounding fields.

    Superset of `_extract`: additionally keeps authors (parsed from authorString),
    abstract and study_type, which is what block_c needs to (i) build in-text
    citations, (ii) render the included-study table, (iii) write a grounded
    Background/Discussion. No numeric outcome is invented — only bibliographic
    facts returned by the API are kept.
    """
    base = _extract(rec)
    ji = rec.get("journalInfo") or {}
    base.update({
        "authors": _parse_authors(rec.get("authorString")),
        "abstract": _strip_html(rec.get("abstractText") or ""),
        "study_type": _infer_study_type(base.get("pub_types")),
        "journal_abbr": (ji.get("journal") or {}).get("medlineAbbreviation") or "",
        "is_open_access": bool(rec.get("isOpenAccess")),
    })
    return base


# Grounding-layer publication-type filters.
#
# Verified live against Europe PMC (2026-09-22):
#   - `PUBLICATION_TYPE:"..."` returns 0 hits (wrong field name).
#   - `PUB_TYPE:"Randomized Controlled Trial"` works (901 hits on the omega-3 /
#     depression probe) and the returned records really are RCTs.
#
# Deliberately NOT reusing `_build_query` (which appends free-text
# "AND randomized controlled trial") — that mixes reviews into the top results;
# and deliberately NOT passing `sort=CITED desc`: citation sorting overpowers
# relevance and returns unrelated mega-review papers (e.g. "Heart Disease and
# Stroke Statistics" annual reports on an omega-3 query). Default relevance
# ordering is kept, and `dedup_probe` behaviour is left untouched.
_GROUNDING_PUBTYPE = {
    "rct": ' AND (PUB_TYPE:"Randomized Controlled Trial")',
    # NOTE: `PUB_TYPE:"Meta-Analysis"` is NOT a valid Europe PMC value — the API
    # answers with an error (hitCount None) rather than 0 hits. The synthesis
    # layer therefore uses "Systematic Review", which is valid and semantically
    # right for "what syntheses already exist on this question".
    "systematic-review": ' AND (PUB_TYPE:"Systematic Review")',
}

# 2026-12-14：PubMed 版（首选通道）。NCBI 用 [pt] 人工标引而非 EPMC 的 PUB_TYPE，
# 年份用 [dp] 而非 PUB_YEAR:[a TO b]——两者语法互不通用，直接复用 EPMC 检索式
# 会让 PubMed 返回 0 命中（并被误读成"该主题没文献"）。
_GROUNDING_PUBTYPE_PUBMED = {
    "rct": " AND randomized controlled trial[pt]",
    "systematic-review": " AND (systematic review[pt] OR meta-analysis[pt])",
}


def _build_grounding_query(topic, review_type, year_from=None, year_to=None,
                           engine="pubmed"):
    """Query for the manuscript-grounding layer (field-restricted pub types).

    2026-12-14：`engine` 决定方言——"pubmed"（默认，首选）走 [pt]/[dp]；
    "europepmc"（兜底）走 PUB_TYPE / PUB_YEAR。两版语义对齐，计数口径可比。
    """
    q = (topic or "").strip()
    if engine == "pubmed":
        q += _GROUNDING_PUBTYPE_PUBMED.get(review_type, "")
        if year_from or year_to:
            lo = str(year_from) if year_from else "1900"
            hi = str(year_to) if year_to else "3000"
            q += " AND (%s:%s[dp])" % (lo, hi)
        return q
    q += _GROUNDING_PUBTYPE.get(review_type, "")
    if year_from or year_to:
        lo = str(year_from) if year_from else "1900"
        hi = str(year_to) if year_to else "3000"
        q += " AND (PUB_YEAR:[%s TO %s])" % (lo, hi)
    return q


def _search_once(topic, review_type, max_results, year_from=None, year_to=None):
    """One grounding layer, rich records. Returns (works, query, hit_count, error).

    2026-12-14 换源：首选 **PubMed**（ct-literature `fetch_pubmed.fetch`，NCBI
    E-utilities 独立基础设施，实测 0.3–1.5s），EPMC 降为兜底。此前只走 EPMC：
    全文匹配导致命中虚高 3.7 倍，端点 10–41s 且间歇 503，初稿接地经常拖慢整条
    draft 通道，且文献口径与 A2 文献集（题录匹配）不一致。

    降级链：① PubMed → ② EPMC（ct-literature 执行器）→ ③ 本模块自有 EPMC 执行器。
    任一失败都只在 stderr 留一行 WARN，不抛给上游（best-effort 接地层）。
    """
    want = min(50, max(1, max_results))
    _ct = _ensure_ct_lit()
    if _ct is not None:
        # ① PubMed（首选）
        q_pubmed = _build_grounding_query(topic, review_type, year_from, year_to,
                                          engine="pubmed")
        try:
            payload = _ct[1].fetch(topic=None, review_type="all",
                                   max_results=want, run=True, raw_query=q_pubmed)
            works = [_rich_from_ct_work(w) for w in (payload.get("works") or [])]
            return works[:max_results], q_pubmed, payload.get("hit_count"), None
        except Exception as e:  # noqa: BLE001 - 首选失败 → 走兜底
            print("[WARN] ct-literature PubMed grounding 检索失败，回落 Europe PMC：%s" % e)
        # ② EPMC（兜底，ct-literature 执行器）
        q = _build_grounding_query(topic, review_type, year_from, year_to,
                                   engine="europepmc")
        try:
            payload = _ct[0].fetch(topic=None, review_type="all",
                                   max_results=want, run=True, raw_query=q)
            works = [_rich_from_ct_work(w) for w in (payload.get("works") or [])]
            return works[:max_results], q, payload.get("hit_count"), None
        except Exception as e:  # noqa: BLE001 - 归一执行器故障 → 回落本地执行器
            print("[WARN] ct-literature EPMC grounding 检索失败，回落本地执行器：%s" % e)
    # ③ 本模块自有 EPMC 执行器（末位兜底）
    q = _build_grounding_query(topic, review_type, year_from, year_to,
                               engine="europepmc")
    params = {
        "query": q,
        "format": "json",
        "resultType": "core",
        "pageSize": want,
        "page": 1,
    }
    url = BASE + "?" + urllib.parse.urlencode(params)
    try:
        j = _get_json(url)
    except Exception as e:  # noqa: BLE001 - degrade, never crash the workflow
        return [], q, None, str(e)
    hits = j.get("hitCount")
    results = (j.get("resultList") or {}).get("result", []) or []
    return [_extract_rich(r) for r in results[:max_results]], q, hits, None


def to_search_query(topic):
    """Turn a manuscript title into a tight Europe PMC query string.

    WHY: feeding the full title in as the query is actively harmful — the
    subtitle ("...: a systematic review and meta-analysis of randomized
    controlled trials") adds noise words that narrow the result set
    (138 hits -> 6 hits in testing) and shifts which papers come back.
    Keep the main title and drop stopwords; content words carry the search.

    2026-11-03（二次修复）：改为委托 _epmc_term()——原实现只去停用词、仍以空格
    （= Europe PMC 的 AND 拆词）连接，且不去连字符。现在统一走 _epmc_term()：
    去主标题 + 去停用词 + 连字符词加引号 + AND 连接。
    """
    if not topic:
        return ""
    main = str(topic).split(":")[0].strip()
    return _epmc_term(main) or main


def search_evidence(topic, n_primary=12, n_synthesis=5, year_from=None):
    """Live PubMed search (EPMC fallback) used to GROUND the C1 manuscript in real papers.

    Two layers, because a manuscript needs both:
      - `primary`: RCTs / clinical trials -> candidate included studies
        (in-text citations, characteristics table, reference list).
      - `synthesis`: existing meta-analyses / systematic reviews -> the
        "what is already known" backbone of Background and the comparison
        target of Discussion.

    Returns:
        {
          "ok": bool, "error": str|None,
          "query": {"primary": str, "synthesis": str},
          "hit_count": {"primary": int|None, "synthesis": int|None},
          "primary": [rec...], "synthesis": [rec...],
          "database": "PubMed (MEDLINE) [EPMC fallback]",
          "searched_on": "YYYY-MM-DD",
        }
    Callers MUST degrade gracefully on ok=False (network blocked, topic too
    narrow, etc.) — this is a best-effort grounding layer, never a hard gate.
    """
    if not (topic or "").strip():
        return {"ok": False, "error": "empty topic", "primary": [], "synthesis": [],
                "query": {}, "hit_count": {}, "searched_on": _today()}

    topic = to_search_query(topic)

    # Ask for a wide shortlist and let _rank prune: the relevance filter
    # typically keeps ~1/3, so a narrow page would leave too few citations.
    prim, q1, h1, e1 = _search_once(topic, "rct", max(25, n_primary * 3), year_from)
    time.sleep(1.0)  # Europe PMC 对连续查询敏感：间隔过短第二次会返回错误响应
    synth, q2, h2, e2 = _search_once(topic, "systematic-review",
                                     max(25, n_synthesis * 3), year_from)
    if h2 is None and not e2:
        # 静默失败（拿到响应但无 hitCount）= 被限流；等一拍重试一次。
        time.sleep(2.0)
        synth, q2, h2, e2 = _search_once(topic, "systematic-review",
                                         max(25, n_synthesis * 3), year_from)
    # Fallback: if the RCT filter is too narrow, retry with systematic reviews
    # so the manuscript is never left without any grounding citation.
    if not prim and e1 is None:
        prim, q1, h1, e1 = _search_once(topic, "systematic-review", n_primary, year_from)

    # 严格化 primary 层：PUB_TYPE 过滤后仍会混入 review（Europe PMC 的 pubType
    # 是多值的）。若候选里存在**真正的 RCT**，就只用真 RCT 建表 —— 否则
    # "randomized controlled trial" 这一列会出现 review，属于事实错误。
    # ⚠️ 必须在 _rank **之前**做：_rank 在结果太少时会放宽相关性门槛，若先放宽
    # 再按类型过滤，会把放宽进来的 review 又剔除掉，只剩寥寥几条（实测 10→3）。
    _rct = [w for w in prim
            if "randomized controlled trial" in (w.get("study_type") or "").lower()]
    if _rct:
        prim = _rct

    terms = _query_terms(topic)
    prim = _rank(prim, terms, n_primary)
    synth = _rank(synth, terms, n_synthesis)

    # 跨层去重：同一篇可能同时出现在两层（典型如 Cochrane 综述）。参考文献列表
    # 里出现重复条目是硬伤。
    def _key(w):
        return ((w.get("doi") or "").lower()
                or (w.get("title") or "").strip().lower()[:90])

    prim = _dedup(prim)
    _seen = {_key(w) for w in prim}
    synth = _dedup([w for w in synth if _key(w) not in _seen])

    err = e1 or e2
    return {
        "ok": bool(prim or synth),
        "error": err,
        "query": {"primary": q1, "synthesis": q2},
        "hit_count": {"primary": h1, "synthesis": h2},
        "primary": prim,
        "synthesis": synth,
        "database": "PubMed (MEDLINE) [EPMC fallback]",
        "searched_on": _today(),
    }


# 2026-11-19 P1 修复 C7（第二次裁定：字段限定）：RCT 检索式必须限定在
# TITLE/ABSTRACT/KEYWORDS 字段，**不能用全文自由词**。
# 用户裁定原话：「可用文献的检索应该限制在 title keywords abstract 这些范围内，
# 否则必然假阳性很高」。实测佐证（布洛芬/紧张型头痛）：
#   · 全文自由词 ibuprofen AND "tension-type" AND headache → 53 篇，前 12 篇摘要仅 2 篇真含 ibuprofen；
#   · TITLE/ABSTRACT 字段限定 → 13 篇，前 12 篇 12/12 真含药且含主题（与 NCBI RCT[pt] 15 篇互相印证）。
# 因此本探针的每个核心词都包成字段限定表达式。
# 2026-12-10 修订：字段限定改为 EPMC 原生 `TITLE_ABS:`（标题+摘要合并索引）。
# 真值集实测三字段 OR 的假阳性全部来自 `KEYWORDS:` 字段（对英文作者关键词几乎
# 无内容却会引入假阳），详见 references/topic_report_dialog.md §2.14。
_REGISTRATION_RE = re.compile(
    r"\b(?:NCT\d{8}|ISRCTN\d{8}|ChiCTR\w+|EudraCT\d{10}|"
    r"clinicaltrials\.gov|registered|registration)\b", re.I)


def _project_rct_sample(works):
    """把 RCT 富记录投影成评分所需精简元数据（2026-11-19）。

    只保留：年份 / OA 状态 / 注册信号 / DOI / 标题（截断），供 reproducibility
    的注册率+OA率、clinical 的临床关注度代理使用。绝不发明字段——注册信号
    来自摘要/全文的关键词匹配，标注为弱信号。
    """
    out = []
    for w in (works or [])[:12]:
        if not isinstance(w, dict):
            continue
        abstract = str(w.get("abstract") or "")
        out.append({
            "year": w.get("year"),
            "is_open_access": bool(w.get("is_open_access")),
            "registered_hint": bool(_REGISTRATION_RE.search(abstract)),
            "doi": w.get("doi") or "",
            "title": str(w.get("title") or "")[:90],
        })
    return out


_RCT_DESIGN_WORDS = frozenset({
    # 研究设计词：已由 PUB_TYPE:"Randomized Controlled Trial" 过滤覆盖，不进自由词
    "randomized", "randomised", "random", "controlled", "control", "trial", "trials",
    "study", "studies", "double", "blind", "blinded", "comparison", "compare",
    # 人群/评价泛化词：字段限定下作为独立必选词会把召回压到 0（实测 adults+
    # analgesia 同时必选 → 0 篇），且表达不统一（adult / adults / adult patients）。
    "adults", "adult", "patients", "patient", "participants", "participant",
    "analgesia", "analgesic", "efficacy", "effect", "effects",
    "novel", "new", "different", "various",
})

# 2026-11-19 修：chronic / disease / inhibitors / outcome / treatment / therapy
# 曾被误列入上面这张「泛化词」表。它们是 P（人群）与 I（干预）的**限定语**，
# 剔掉等于丢掉维度限定——「SGLT2 inhibitors chronic kidney disease」会塌缩成
# 「SGLT2 AND kidney」，把心衰、透析、肾移植等非 CKD 试验一起数进来；反之题名
# 多写一个词又会骤降（实测同一题目 2 词 104 篇 / 3 词 42 篇 / 4 词 22 篇）。
# 现在主路径改走 PICO（见 _rct_pico_query），这几个词在裸串兜底时保留；
# 宽口径（全文自由词）仍按旧口径剔除，避免两个口径同时变动、无法归因。
_BROAD_FILLER_WORDS = frozenset({
    "chronic", "disease", "inhibitors", "inhibitor", "outcome", "outcomes",
    "treatment", "therapy",
})



def _rct_topic_terms(text):
    """把英文主题转成「字段限定」的 Europe PMC 检索式（供 rct_probe 使用）。

    规则（2026-11-19 用户裁定，2026-12-10 字段写法修订）：
      1. 每个核心词 → `TITLE_ABS:x`（EPMC 原生标题+摘要合并字段），杜绝全文假阳性；
         旧写法 `(TITLE:x OR ABSTRACT:x OR KEYWORDS:x)` 的假阳全部来自 KEYWORDS，
         见 §2.14 真值集实测；
      2. 连字符词用引号（`TITLE_ABS:"tension-type"`），避免 AND 拆词；
      3. 只剔除研究设计词（PUB_TYPE 已覆盖）+ 通用停用词；
         **保留** P/O 维度词（adults/analgesia 等）——字段限定下它们不会造成全文假阳性，
         且是 PICOS 的有意义检索维度（topic-selection.md:193）。
      4. 相邻核心词若可组成短语（如 tension + headache），保留各自独立限定即可，
         实测字段限定下召回已足够（12/12 真相关）。

    返回可直接 AND 进 PUB_TYPE 过滤的检索式字符串。
    """
    t = str(text or "").strip()
    # 2026-12-14 假 0 修复补漏：结果短语（renal protection / cardiovascular
    # benefits 等）是 O 维度，作 TITLE_ABS 必选词会把 EPMC 交叉校验压到 0。
    # 主口径 NCBI 已修，此路仅在 NCBI 失败回退时生效，但口径必须一致。
    _clean = _drop_outcome_phrases(t)
    if _clean.strip():
        t = _clean
    t = re.sub(r"[()]", " ", t)
    t = re.sub(r"[^0-9A-Za-z\s-]", " ", t)
    terms = []
    for w in t.split():
        wl = w.lower().strip('"')
        if wl in _EPMC_STOPWORDS or wl in _RCT_DESIGN_WORDS:
            continue
        if len(w) < 2 and not w.isdigit():
            continue
        token = ('"%s"' % w) if "-" in w else w
        terms.append("TITLE_ABS:%s" % token)
    if not terms:
        return str(text or "").strip()
    return " AND ".join(terms)


def _dim_en(value):
    """PICOS 某维度转英文（中文维度走翻译缓存；失败返回空串，该维度不参与）。"""
    v = str(value or "").strip()
    if not v:
        return ""
    if not _has_cjk(v):
        return v
    try:
        from topic_translate import translate_to_english
        return (translate_to_english(v) or "").strip()
    except Exception:  # noqa: BLE001 - 翻译不可用则该维度不参与限定
        return ""


# 2026-11-19 F5：PICOS 维度里的**通用人群/评价词**不得作为字段限定必选词。
# 实测（布洛芬 - 紧张型头痛）：P = "adults with tension-type headache" 走字段限定
# 后变成 `adults AND "tension-type" AND headache AND ibuprofen`（PUB_TYPE:RCT），
# 命中只有 1 篇；把 adults 剔掉后同一检索式命中 15 篇（且 15 篇全是 RCT）。
# 原因：这类词在题名/摘要里表达极不统一（adult / adults / adult patients / 直接省略），
# 作为 AND 的独立必选维度会把召回压到近乎 0，进而把「数据不足」误判成方法学缺陷，
# 甚至触发 veto:heterogeneity（k<2）。它们不是 PICO 的限定语，而是默认人群。
# 注意：chronic / disease / inhibitors 等**真限定语**不在此表（见 _BROAD_FILLER_WORDS
# 的反向说明），剔掉会丢掉人群/干预边界。
_RCT_PICO_GENERIC_WORDS = frozenset({
    "adults", "adult", "patients", "patient", "participants", "participant",
    "subjects", "subject", "people", "persons", "humans", "human",
    "individuals", "individual", "population", "populations",
    "men", "women", "male", "female", "elderly", "older",
    "efficacy", "effectiveness", "effect", "effects", "analgesia", "analgesic",
    "management", "treatment", "therapy",
    # 2026-12-09：给药/补充方式类。实测「DHA 鱼油-抑郁症」主题带 supplementation
    # 时字段限定命中 231 → 13（压掉 94%），而摘要把「补充」写成 supplementation /
    # intake / administration / 直接省略 极不统一，与 adult/efficacy 同属
    # 「表达极不统一的默认修饰词」，不该作必选 AND。
    "supplementation", "supplement", "supplements", "supplemented",
    "administration", "administered", "intake",
    # 2026-12-14 假 0 修复：结果/获益导向词是 O 维度，不是 P/I 限定语。
    # 实测「SGLT2i + CKD + renal protection + cardiovascular benefits」主题把
    # protection/benefits 当必选 AND 词 → RCT 命中 0；剔除后 31 篇（真实 RCT 存在）。
    "protection", "protective", "benefit", "benefits", "beneficial",
    "outcome", "outcomes", "safety", "efficacy",
})


def _pico_core_text(text):
    """剔除 PICOS 维度里的通用人群/评价词，只留真正的检索限定语。

    返回剔除后的串；若剔除后无实质内容（整维都是通用词，如 P="adults"），返回原串
    —— 宁可少剔，也不能把维度剔空导致该维度失效。
    """
    t = _drop_outcome_phrases(str(text or "").strip())
    if not t:
        return ""
    # 括号枚举先按项处理，避免 "adults or children" 剔完变成 " or " 残渣
    items = _split_alternatives(t)
    kept = []
    for it in items:
        words = [w for w in re.split(r"[\s,;/]+", it.strip()) if w]
        core = [w for w in words if w.strip('"').lower() not in _RCT_PICO_GENERIC_WORDS]
        if core:
            kept.append(" ".join(core))
    return " or ".join(kept) if kept else t


def _rct_pico_query(picos, scope_fn=None):
    """RCT 探针检索式：P AND I（维度内 OR、维度间 AND），与 SR 探针同源。

    WHY（2026-11-19 用户裁定）：原口径只吃英文题名裸串，且 `_RCT_DESIGN_WORDS`
    曾把 chronic / disease / inhibitors 等限定词当泛化词剔除，检索式塌缩成
    「SGLT2 AND kidney」。后果是**同一道题只因英文题名写得长短不同**，命中在
    22 / 42 / 104 之间跳（2 词 104、3 词 42、4 词 22），评分随之可能在阈值
    边界跳档——这不是网络抖动，是口径不可复现。

    现改为从 PICOS 的 P（人群）与 I（干预）生成：维度内枚举用 OR（三种 SGLT2i
    不是三种药同时必选），维度间 AND；字段限定与 MeSH 同源扩展沿用
    `_epmc_field_scope`，与 dedup/SR 探针完全一致。

    scope_fn：限定函数。窄口径传 None（默认 `_epmc_field_scope`，字段限定）；
    宽口径传 `_epmc_term`（全文自由词），使宽/窄两个数字**同源可比**——旧实现
    宽口径用题名裸串、窄口径用 PICOS，两个数字不同源，比值没有意义。

    返回 (query, dims)；picos 无可用 P/I 时返回 (None, "")，由调用方回退裸串。
    """
    if not isinstance(picos, dict):
        return None, ""
    # 必须先有人群（P）维度：只有 I（如「SGLT2 inhibitors」）时检索式等于不限
    # 人群，实测 SGLT2i 单 I 维度全文命中 2242 篇，会把 data 维度直接顶到满分。
    # 此时回退题名裸串（已保留 chronic/disease/inhibitors 等限定语）反而更准。
    if not _dim_en(picos.get("P")):
        return None, ""
    _scope = scope_fn or _epmc_field_scope
    parts, used = [], []
    for dim in ("P", "I"):
        v = _dim_en(picos.get(dim))
        if not v:
            continue
        # 通用人群/评价词（adults / patients / treatment …）不进 AND：它们不是
        # PICO 限定语而是默认人群，作为必选词会把召回压到 0-1 篇（见上方
        # _RCT_PICO_GENERIC_WORDS 的实测说明）。
        v = _pico_core_text(v)
        scoped = _picos_scope(v, _scope)
        if not scoped:
            continue
        parts.append(scoped)
        used.append(dim)
    if not parts:
        return None, ""
    return " AND ".join(parts), "+".join(used)


def _rct_sample_relevant(works, topic, picos=None, need_ratio=0.6):
    """样本核对（2026-12-11）：EPMC 多出来的 RCT 是否仍属本主题。

    只在「NCBI 显著少算、准备改用 EPMC 保守口径」时调用。要求抽样标题中
    ≥60% 至少命中一个 P/I 或主题词，避免把宽泛检索带进来的无关文献当成
    「被 NCBI 漏掉的研究」。
    """
    if not works:
        return False
    terms = set()
    if isinstance(picos, dict):
        for k in ("P", "I"):
            v = picos.get(k)
            if isinstance(v, str):
                terms |= {t for t in re.split(r"[^A-Za-z0-9\-]+", v) if len(t) >= 3}
    terms |= {t for t in re.split(r"[^A-Za-z0-9\-]+", str(topic or "")) if len(t) >= 4}
    terms = {t.lower() for t in terms if t.lower() not in _STOP}
    if not terms:
        return True
    n = ok = 0
    for w in works[:10]:
        title = (w.get("title") or "").lower()
        if not title:
            continue
        n += 1
        if any(t in title for t in terms):
            ok += 1
    return n > 0 and ok / float(n) >= need_ratio


def _source_map(cochrane, pubmed, ncbi_cochrane, ncbi_pubmed, lang="zh"):
    """把「每个数字到底来自哪个源」结构化（2026-12-11）。

    规则与 `_novelty_counts` 完全一致：NCBI 优先；NCBI 为 0 而 EPMC 有正数
    视为取数异常 → 采用 EPMC。返回 {metric: {value, source, fallback, caliber}}，
    供前端与报告逐项标注，避免「数字对、来源错」。
    """
    def _i(v):
        try:
            return int(v) if v is not None else None
        except (TypeError, ValueError):
            return None

    def _pick(nc_v, ep_v):
        nc_i, ep_i = _i(nc_v), _i(ep_v)
        if nc_i is not None and not (nc_i == 0 and (ep_i or 0) > 0):
            return nc_i, "NCBI PubMed", False
        if ep_i is not None:
            return ep_i, "Europe PMC", True
        if nc_i is not None:
            return nc_i, "NCBI PubMed", False
        return None, None, False

    co_v, co_s, co_f = _pick(ncbi_cochrane.get("hit_count"), cochrane.get("hit_count"))
    st_v, st_s, st_f = _pick(ncbi_pubmed.get("strict_hit_count"),
                             pubmed.get("strict_hit_count"))
    # 2026-12-11 修复（第 4 次复发）：宽松口径行此前是**唯一没有兜底**的一行
    # （Cochrane / 严格口径都走 _pick 双源）。EPMC 一旦 503/熔断，宽松口径就显示
    # 「探针不可用」，而同一时刻 NCBI 的宽松数明明有。NCBI 的 hit_count 即其宽松
    # 口径（标题/摘要 + 自由词 SR/MA，未加 [pt] 严格过滤），与 EPMC 宽松层语义一致。
    # 注意方向：本行标签是「Europe PMC 宽松口径」，故 **EPMC 优先**，仅在 EPMC
    # 拿不到数时才用 NCBI 兜底（与 Cochrane/strict 的 NCBI 优先相反，勿套用 _pick）。
    loose_v = _i(pubmed.get("hit_count"))
    if loose_v is not None:
        loose_s, loose_f = "Europe PMC", False
    else:
        _nc_loose = _i(ncbi_pubmed.get("hit_count"))
        if _nc_loose is not None:
            loose_v, loose_s, loose_f = _nc_loose, "NCBI PubMed", True
        else:
            loose_s, loose_f = None, False
    # 2026-12-13：口径串按界面语言从源头双语化（15:35 E2E §三 caliber 3 处残留）。
    # 此前只在 server 端靠离线词表兜底，但 ①server 英译曾因解包 bug 静默失效
    # ②「期刊过滤/任意提及」等词不在词表——故改在源头按 lang 出串，彻底清零。
    _cal_en = str(lang or "zh").lower().startswith("en")
    return {
        "cochrane": {"value": co_v, "source": co_s, "fallback": co_f,
                     "caliber": ("Cochrane journal filter (CDSR)"
                                 if _cal_en else "Cochrane 期刊过滤（CDSR）")},
        "pubmed_strict": {"value": st_v, "source": st_s, "fallback": st_f,
                          "caliber": ("Publication type [pt]=SR/Meta strict · last 5 years"
                                      if _cal_en else "出版类型 [pt]=SR/Meta 严格口径 · 近 5 年")},
        "pubmed_loose": {"value": loose_v, "source": loose_s, "fallback": loose_f,
                         "caliber": ("Title/abstract mention only (reference, not scored)"
                                     if _cal_en else "标题/摘要任意提及（仅参考，不计分）")},
    }


def rct_probe(topic, topic_en=None, max_results=1, year_from=None, year_to=None,
              picos=None, skip_epmc=False):
    """查「已发表 RCT 原始研究」数（Europe PMC PUB_TYPE:"Randomized Controlled Trial"）。

    WHY（2026-10-30 修复）：选题评估此前用 ClinicalTrials.gov 注册库计数充当
    「预期可纳入原始研究数 k」。但注册库记录的是试验方案 / 进行中 / 已完成未必然
    发表的研究，≠ 可纳入 Meta 的已发表原始 RCT。SGLT2-CKD 这类成熟方向已有
    CREDENCE / DAPA-CKD / EMPA-KIDNEY 等多篇已发表大型 RCT，注册库短语检索却因
    检索词过窄只命中 2 项，导致误判「数据不足以支撑 meta」。已发表 RCT 文献数才是
    k 的更可靠代理。本探针即补上这一路。

    返回 dict（与 registry_probe 同构，便于 block_a / topic_assess 直接消费）：
        {status, total, note, query, sample}
      - status: "ok" | "error" | "partial"
      - total : 已发表 RCT 的 hit_count（可为 0，0 也是有效信号）
      - note  : 人类可读说明（标注数据源为「已发表 RCT」）
      - query : 实际生效检索式（便于用户核对口径）
      - sample: []（本探针只取计数，不取记录，减小响应体）
    优雅降级：网络/解析失败 → status="error", total=None，绝不中断选题流程。
    """
    q_topic = (topic_en or "").strip() or (topic or "").strip()
    if not q_topic or _has_cjk(q_topic):
        return {"status": "error", "total": None,
                "note": "无英文检索词（或仍为中文），无法查已发表 RCT；"
                        "请在「英文题名」填写英文表达后重试。",
                "query": None, "sample": []}
    # 2026-11-19 用户裁定：RCT 原始研究**不设时间窗**——时间窗仅用于 SR/MA 综述
    # 检索（dedup_probe）。原始研究是 meta 的纳入对象，经典 RCT 常发表于 5 年前，
    # 限窗会严重漏检（实测布洛芬近5年 1 篇 vs 全年份 15 篇 → 误判 veto:data）。
    # 此处强制清空年份，无论调用方传什么都不生效（签名保留仅为向后兼容）。
    year_from = year_to = None
    # 2026-11-19：主路径改用 PICO 的 P AND I，消除「英文题名写得长短不同 → 命中
    # 22/42/104 跳变」的口径不可复现问题。PICO 不可用时回退题名裸串。
    _pico_q, _pico_dims = _rct_pico_query(picos)
    # 2026-11-06 止血③：按「解析后的检索式 + 年份」命中缓存，重新评估不再打外网。
    # 缓存键必须含实际检索式指纹，否则改 PICOS 后会命中旧题名的结果。
    _rck = _rct_cache_key(_pico_q or q_topic, year_from, year_to, max_results)
    _rcached = _probe_cache_get(_rck)
    if _rcached is not None:
        return copy.deepcopy(_rcached)
    # 2026-12-10 裁定 A 补漏：RCT 主口径切 NCBI PubMed（[tiab] + [pt]），
    # 与 SR/MA 探针同源。EPMC 降为交叉校验 + sample 来源——esummary 无摘要，
    # 注册率/OA率信号仍需 EPMC 富记录，故两路并存、各取所长。
    q_ncbi, _ncbi_dims = _ncbi_rct_query(q_topic, picos=picos)
    _want = max(6, min(12, max_results)) if max_results and max_results > 1 else 8
    # EPMC 交叉校验 + sample（富记录含摘要，供 registered_hint / is_open_access）
    q_narrow = (_pico_q or _rct_topic_terms(q_topic)
                or to_search_query(q_topic) or q_topic)
    if skip_epmc:
        # 2026-12-12（用户批准「先出后补」）：此分支只出 NCBI 结果，EPMC 交叉校验与
        # 富记录题录交由后台补（server._run_topic_help 的 _backfill_epmc）。
        # 安全性：ep_hits=None → hits 取 _nc_hits（主口径仍是 NCBI）；works=[] →
        # 下方 `if not works: works = _nc_works` 用 NCBI 题录兜底，评分不受影响，
        # 仅 sample 摘要变薄，待后台补齐。
        works, query, ep_hits, err = [], q_narrow, None, ""
        _nc_works, _nc_hits, _nc_err = _ncbi_rct_count(q_ncbi, _want)
    else:
        # 2026-12-12（提速）：NCBI 与 EPMC 此前**串行**（NCBI 先、EPMC 后），EPMC 常态
        # 16–32s 直接叠在 NCBI 之上，是 rct_probe 约 25s 的主因。两路无数据依赖
        # （ep_hits 仅在 NCBI 失败时兜底；works 仅在为空时才被 NCBI 题录替代），
        # 故改为并行：墙钟 = max(NCBI, EPMC) 而非两者之和。**结果与串行完全一致**。
        from concurrent.futures import ThreadPoolExecutor as _TPE
        with _TPE(max_workers=2) as _tpe:
            _f_nc = _tpe.submit(_ncbi_rct_count, q_ncbi, _want)
            _f_ep = _tpe.submit(_search_once, q_narrow, "rct", _want,
                                year_from, year_to)
            _nc_works, _nc_hits, _nc_err = _f_nc.result()
            try:
                works, query, ep_hits, err = _f_ep.result()
            except Exception as e:  # noqa: BLE001 - 降级，不中断选题
                works, query, ep_hits, err = [], q_narrow, None, str(e)

    # 主口径取 NCBI；NCBI 失败/未返回时才回退 EPMC（并如实标注降级）
    hits = _nc_hits if _nc_hits is not None else ep_hits
    primary = "ncbi" if _nc_hits is not None else "europepmc"
    _degraded = _nc_hits is None
    # 2026-12-11（用户确认）：NCBI 显著少算（< EPMC 一半）且 EPMC ≥5、抽样标题
    # 核对未引入无关文献 → 采用 EPMC 保守口径，避免把「17 篇 RCT」算成 3 篇、
    # 进而把数据可得性压到 1/5 触发一票否决。
    _under_note = ""
    if (ep_hits is not None and ep_hits >= 5
            and (_nc_hits is None or _nc_hits * 2 < ep_hits)):
        if _rct_sample_relevant(works, topic_en or topic, picos=picos):
            _under_note = ("NCBI 口径显著少算（%s 篇 vs Europe PMC %s 篇），"
                           "经抽样标题核对未发现无关文献，已采用 Europe PMC 保守口径"
                           % (_nc_hits if _nc_hits is not None else "N/A", ep_hits))
            hits, primary, _degraded = ep_hits, "europepmc", True
    if hits is None:
        _why = _nc_err or err or "两源均未返回计数"
        return {"status": "partial", "total": None, "total_broad": None,
                "note": "已发表 RCT 探针未返回计数（%s）。" % _why,
                "query": q_ncbi or query, "query_broad": None, "sample": [],
                "primary_source": primary, "crosscheck_total": ep_hits}
    if not works:  # NCBI 题录也用于 sample（无摘要），EPMC 富记录优先
        works = _nc_works

    # 宽口径：全文自由词（不加字段限定）——独立一路，失败不影响窄结果
    # 2026-11-19：改用**同一 PICOS**（P AND I）去字段限定的版本，与窄口径同源，
    # 两个数字才可比。旧实现宽口径取题名裸串、窄口径取 PICOS，比值（如 1164/35）
    # 反映的是两套口径的差别而非题目本身的宽窄，护栏据此判「失真」并不成立。
    # PICOS 不可用时回退旧题名裸串逻辑（剔除泛化词），保持行为不变。
    broad_hits, query_broad = None, None
    try:
        _pico_broad, _ = _rct_pico_query(picos, scope_fn=_epmc_term)
        if _pico_broad:
            _q_broad = _pico_broad
        else:
            _skip = _RCT_DESIGN_WORDS | _BROAD_FILLER_WORDS
            _words = [w for w in q_topic.split()
                      if w.lower().strip('"') not in _EPMC_STOPWORDS
                      and w.lower().strip('"') not in _skip
                      and (len(w) >= 2 or w.isdigit())]
            _q_broad = (" AND ".join('"%s"' % w if "-" in w else w for w in _words)
                        or q_topic)
        _, query_broad, broad_hits, _ = _search_once(
            _q_broad, "rct", max_results, year_from, year_to)
    except Exception:
        pass  # 宽口径只是展示辅助，失败静默

    # 2026-11-19 护栏：宽口径是同一 PICOS 去掉字段限定（全文自由词），必然混入
    # 大量非本 PICO 的文献（实测 SGLT2-CKD 窄 35 / 宽 334，9.5 倍）。该数只作
    # 展示辅助，一旦失真就**不展示**——否则锚点出现「宽口径 334 篇」，读者会
    # 据此高估可纳入研究量。
    _broad_suspect = (isinstance(broad_hits, int) and isinstance(hits, int)
                      and hits > 0 and broad_hits / hits > 5)
    if _broad_suspect:
        broad_hits = None
    _wide_note = ("（宽口径全文 %s 篇，仅供核对；评级以 PICOS 限定窄口径为准，"
                  "窄口径可能因缩写/同义词未覆盖而偏严）"
                  % (broad_hits if broad_hits is not None else "N/A")) if not _broad_suspect \
        else "（宽口径全文命中含大量非本 PICO 文献，差异过大，已不展示，请勿引用）"
    _src_label = ("NCBI PubMed [pt]" if primary == "ncbi" else
                  ("Europe PMC（NCBI 少算，保守口径兜底）" if _under_note
                   else "Europe PMC（NCBI 暂不可用，交叉校验源兜底）"))
    _dim_label = ("PICOS 的 %s 维度限定" % (_pico_dims or _ncbi_dims)) \
        if (_pico_q or _ncbi_dims) else "主题字段限定"
    note = "已发表 RCT（%s，%s）%d 篇%s。" % (
        _src_label, _dim_label, hits, _wide_note)
    if _under_note:
        note += "。" + _under_note
    elif primary == "ncbi" and ep_hits is not None and ep_hits != hits:
        note += "（Europe PMC 交叉校验 %d 篇，口径不同仅供核对）" % ep_hits
    _sample = _project_rct_sample(works)
    _rout = {"status": "ok", "total": hits, "total_broad": broad_hits,
             # 2026-11-20：宽口径被护栏隐藏时带标志，评分端可据此给出
             # 「可纳入数不确定」提示（此前只有数值比，隐藏后该提示永远不触发）
             "broad_suspect": bool(_broad_suspect),
             # 2026-12-10 裁定 A 补漏：主口径来源 + 交叉校验数，供前端展示
             "primary_source": primary, "crosscheck_total": ep_hits,
             "degraded": _degraded,
             "note": note,
             # query 给主口径实际检索式（NCBI），query_epmc 保留 EPMC 交叉校验式
             "query": q_ncbi or query, "query_epmc": query,
             "query_broad": query_broad,
             "query_dims": _pico_dims or _ncbi_dims,
             "sample": _sample}
    _probe_cache_put(_rck, _rout)
    return _rout


_STOP = {"the", "and", "for", "with", "of", "in", "on", "a", "an", "to", "vs",
         "versus", "randomized", "controlled", "trial", "trials", "study",
         "studies", "analysis", "meta", "systematic", "review", "adults",
         "patients", "participants", "using", "based", "among"}


def _dedup(works):
    """Drop repeated records (same DOI, else same title) keeping first occurrence.

    跨层后去重（`search_evidence` 的 primary / synthesis 两层之间），**不是**
    HTTP 层重复——ct-literature 的 `fetch` 只在本源内按 DOI 去重，跨层同篇
    （典型如 Cochrane 综述同时出现在两层）仍需此处收口，故保留。
    """
    seen = set()
    out = []
    for w in works:
        k = ((w.get("doi") or "").lower()
             or (w.get("title") or "").strip().lower()[:90])
        if not k or k in seen:
            continue
        seen.add(k)
        out.append(w)
    return out


def _query_terms(topic):
    """Content words of the query, used only for a relevance sanity filter."""
    if not topic:
        return []
    # CJK queries have no whitespace tokens — skip filtering rather than
    # guessing (their hit set is usually empty anyway).
    if not any(" " in str(topic) for t in [topic]):
        return []
    out = []
    for w in re.split(r"[^\w\-]+", str(topic).lower()):
        w = w.strip("-")
        if len(w) >= 3 and w not in _STOP and w not in out:
            out.append(w)
    return out


def _rank(works, terms, n, min_score=None):
    """Drop off-topic hits and order by how many query terms they actually match.

    Rationale: Europe PMC relevance ordering alone surfaced clearly unrelated
    RCTs (krill oil, blueberry supplementation) on an omega-3/depression query.
    A hit must match at least 2 distinct content words (when >=3 are available).

    If that leaves too few hits (narrow topics), the bar is relaxed to 1 term -
    a smaller but still on-topic citation set beats a naked manuscript.
    """
    if not works:
        return []
    need = 2 if len(terms) >= 3 else 1
    if min_score is not None:
        need = min_score

    def _keep(sc):
        return not terms or sc >= need

    scored = []
    for w in works:
        blob = ("%s %s" % (w.get("title") or "", w.get("abstract") or "")).lower()
        sc = sum(1 for t in terms if t in blob)
        w["relevance"] = sc
        if _keep(sc):
            scored.append(w)
    if len(scored) < max(3, n // 2) and min_score is None and need > 1:
        return _rank(works, terms, n, min_score=1)
    scored.sort(key=lambda x: -x.get("relevance", 0))
    return scored[:n]


def _today():
    return datetime.date.today().isoformat()


def main():
    ap = argparse.ArgumentParser(
        description="In-skill Europe PMC dedup probe (self-contained, no other skill needed).")
    ap.add_argument("--topic", required=True, help="PICO-derived query string")
    ap.add_argument("--layer", choices=["cochrane", "pubmed", "both"], default="both")
    ap.add_argument("--review-type", default="systematic-review",
                    choices=["meta-analysis", "systematic-review", "rct"])
    ap.add_argument("--year-from", type=int)
    ap.add_argument("--year-to", type=int)
    ap.add_argument("--max", type=int, default=8)
    ap.add_argument("--out")
    args = ap.parse_args()

    if args.layer == "both":
        res = dedup_probe(args.topic, args.year_from, args.year_to, args.max)
    elif args.layer == "cochrane":
        res = probe(args.topic, layer="cochrane", year_from=args.year_from,
                    year_to=args.year_to, max_results=args.max)
    else:
        res = probe(args.topic, layer="pubmed", review_type=args.review_type,
                    year_from=args.year_from, year_to=args.year_to, max_results=args.max)

    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(res, f, ensure_ascii=False, indent=2)
        print("[OK] wrote probe result -> %s" % args.out)
    else:
        print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
