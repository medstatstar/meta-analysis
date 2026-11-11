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

    here = os.path.dirname(os.path.abspath(__file__))
    cands = [os.path.join(os.path.dirname(here), "ct-literature")]
    try:
        import coze_client as _cc
        cands.append(_cc.resolve_skill_dir("~/.workbuddy/skills/ct-literature"))
    except Exception:  # noqa: BLE001 - coze_client 缺失不影响探针
        pass
    _b = _bundled_skill_dir("ct-literature")
    if _b:
        cands.append(_b)

    _inserted = []
    try:
        for root in cands:
            if not root or not os.path.isdir(os.path.join(root, "adapters")):
                continue
            _root_abs = os.path.abspath(root)
            if _root_abs not in [os.path.abspath(p) for p in sys.path if p]:
                sys.path.insert(0, root)
                _inserted.append(root)
            try:
                from adapters import fetch_europepmc as _fe  # noqa: F401
                from adapters import fetch_pubmed as _fp      # noqa: F401
            except Exception as e:  # noqa: BLE001 - 换下一个候选根
                print("[WARN] ct-literature 执行器加载失败（%s）：%s" % (root, e))
                continue
            if not os.path.abspath(getattr(_fe, "__file__", "")).startswith(_root_abs):
                # 拿到的不是本候选根的模块 → `adapters` 被别的根占用，放弃归一
                print("[WARN] ct-literature 执行器命名空间被占用，跳过归一（root=%s）" % root)
                continue
            _CT_LIT = (_fe, _fp)
            print("[INFO] 文献检索执行层已归一到 ct-literature：%s" % _root_abs)
            break
    finally:
        # 无论成功/失败/异常，都必须把临时插入的兄弟根移除（见 _drop_tmp_syspath）
        _drop_tmp_syspath(_inserted)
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
        "authors": _parse_authors(", ".join(str(a) for a in _authors)),
        "abstract": w.get("abstract_snippet") or "",
        "study_type": _infer_study_type(base.get("pub_types")),
        "journal_abbr": w.get("journal_iso") or "",
        "is_open_access": bool(w.get("open_access_url")),
    })
    return base



def _has_cjk(text):
    """True 若 text 含中日韩（CJK）字符。Europe PMC 索引的是英文摘要，
    纯中文查询串几乎必然 0 命中——调用方必须先翻译或要求提供英文检索词。
    （2026-09-22 补：选题探针此前直接把中文主题送 Europe PMC，导致「该选题无文献」
    的误报；这里用于提前拦截并改用英文检索词。）"""
    if not text:
        return False
    return bool(re.search(r"[\u3400-\u9fff\uf900-\ufaff\uff00-\uffef\u3040-\u30ff]", text))


def _get_json(url, timeout=8, max_retries=1, backoff=1.0):
    """GET `url`, parse JSON, with unified retry/backoff.

    **末位兜底执行器**（P1 归一后）：主路径已改用 ct-literature 的
    `http_utils.get_json`（见 `_ensure_ct_lit`）；本函数仅在 ct-literature
    不可用时（技能未安装 / 发布沙箱未 bundled）被 `_epmc_local_execute` /
    `_search_once` / `_extract` 调用，保证本地能力不取消（§20.19.7 红线 2）。

    P5（2026-11-03）：实现统一到 `http_fetch.get_json`（消除三份逐字符相同的
    拷贝）；行为与归一前逐项等价——429 尊重 Retry-After、5xx 退避、其他 4xx
    立即抛出、网络异常退避、耗尽 RuntimeError。
    """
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


def _picos_en_terms(picos):
    """提取 PICOS 中用于**检索限定**的英文检索词（I/C 维度优先）。

    2026-11-03 用户需求：改 PICOS 后检索文献数量要跟着变。设计：
    - 只用 I（干预）和 C（对照）——这俩是 PICOS 对检索最有价值的维度；
      P（人群）通常已含在主题里，O（结局）自由词检索噪声大，S（设计）已由
      SR/MA 出版类型过滤覆盖。
    - 中文维度自动翻译（复用主题翻译 topic_translate，带磁盘缓存）；
      翻译失败或维度缺失 → 跳过该维度（退回主题检索，不阻断）。
    - 返回 list[str]，每项已带括号，可直接 `AND` 进检索式。
    """
    if not isinstance(picos, dict):
        return []
    out = []
    for dim in ("I", "C"):
        v = str(picos.get(dim) or "").strip()
        if not v:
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


def _build_query(topic, review_type, year_from, year_to, cochrane_only, picos=None):
    # 2026-11-03：主题与 PICOS 检索词统一走 _epmc_term()，消除 Europe PMC 的
    # 连字符 AND 拆词过召回（详见 _EPMC_STOPWORDS 上方注释）。
    parts = [_epmc_term(topic)]
    for term in _picos_en_terms(picos):
        inner = term.strip()
        if inner.startswith("(") and inner.endswith(")"):
            inner = inner[1:-1]
        parts.append(_epmc_term(inner))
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


def _build_strict_query(topic, year_from, year_to, picos=None):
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
    parts = [_epmc_term(topic)]
    for term in _picos_en_terms(picos):
        inner = term.strip()
        if inner.startswith("(") and inner.endswith(")"):
            inner = inner[1:-1]
        parts.append(_epmc_term(inner))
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


def _ncbi_query(topic, review_type, year_from, year_to, cochrane_only, picos=None):
    """构建 NCBI PubMed 检索式（字段语法与 Europe PMC 不同）。"""
    q = topic
    for term in _picos_en_terms(picos):
        q += " AND " + term
    if cochrane_only:
        q += ' AND "The Cochrane database of systematic reviews"[jour]'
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


def _ncbi_strict_query(topic, year_from, year_to, picos=None):
    """NCBI 严格口径：系统评价 / Meta 分析（出版类型 pt 过滤）。"""
    q = topic
    for term in _picos_en_terms(picos):
        q += " AND " + term
    q += " AND (systematic review[pt] OR meta-analysis[pt])"
    if year_from or year_to:
        q += " AND %s:%s[dp]" % (year_from or 1900, year_to or 3000)
    return q


def _ncbi_probe(topic, layer, year_from, year_to, max_results, topic_en, picos):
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
                    cochrane_only, picos=picos)
    strict_q = (_ncbi_strict_query(q_topic, year_from, year_to, picos=picos)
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
                    "works": works, "error": None, "engine": "coze"}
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
                             topic_en, picos)


def _ncbi_probe_local(topic, layer, year_from, year_to, max_results,
                      topic_en, picos):
    """NCBI PubMed 检索的**末位兜底**执行器（R1 豁免，设计稿 §11.6 R4）。

    仅当 ct-literature 执行器不可用或归一执行抛异常时才走这里；逻辑与归一前
    逐行等价（esearch → esummary，严格层单请求取 count）。
    """
    cochrane_only = (layer == "cochrane")
    q_topic = (topic_en or "").strip() or topic
    q = _ncbi_query(q_topic, "systematic-review", year_from, year_to,
                    cochrane_only, picos=picos)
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
            strict_q = _ncbi_strict_query(q_topic, year_from, year_to, picos=picos)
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


def _build_ct_handoff(topic, layer, year_from=None, year_to=None):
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
        "note": ("本探针只是选题去重的快速检查（真实命中数 + 前几篇标题），并非全面文献检索。"
                 "需要完整检索（反幻觉验证 / 证据溯源 / 合并去重 / Excel+HTML 报告 / PRISMA 筛选）时，"
                 "请先使用 ct-literature 技能——先 cd 到 ct-literature 技能目录再执行上面的命令。"),
        "same_filter": ("两技能使用同一 Europe PMC 期刊过滤串 "
                        '`(JOURNAL:"The Cochrane database of systematic reviews")`，'
                        "Cochrane 层计数完全一致，可无缝衔接。"),
    }


def probe(topic, layer="pubmed", review_type="systematic-review",
          year_from=None, year_to=None, max_results=10, topic_en=None,
          picos=None):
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

    Returns:
        dict with keys: layer, query, hit_count (int|None), cochrane_count (int),
        works (list), error (str|None), ct_handoff (dict). On request failure,
        hit_count=None and error is set — callers degrade gracefully (do NOT
        crash the workflow).
    """
    cochrane_only = (layer == "cochrane")
    # 英文检索词优先；缺失则退回原始主题（中文主题会命中极低，由调用方警示）
    q_topic = (topic_en or "").strip() or topic
    q = _build_query(q_topic, review_type, year_from, year_to, cochrane_only,
                     picos=picos)
    # 严格口径只在 pubmed 层取（Cochrane 层本身已是期刊过滤，无需再叠加 pt）。
    strict_q = (_build_strict_query(q_topic, year_from, year_to, picos=picos)
                if layer == "pubmed" else None)

    engine = "local"
    hit_count = None
    strict_hit = None
    strict_error = None
    collected = []
    error = None

    # ── 三级降级链（S4，2026-11-04）──
    # ① Coze europepmc 节点  ② ct-literature 本地执行器（P1 归一）
    # ③ _epmc_local_execute 末位兜底（R1 豁免，§20.19.7 红线 2 不取消本地引擎）
    _coze = _coze_epmc_probe(q, strict_q, max_results)
    if _coze is not None:
        try:
            hit_count = _coze.get("hit_count")
            strict_hit = _coze.get("strict_hit_count")
            collected = [_project_coze_work(w, "epmc")
                         for w in (_coze.get("projects") or [])]
            engine = "coze"
        except Exception as e:  # noqa: BLE001 - 投影失败不阻断，回落下一级
            print("[WARN] Coze Europe PMC 结果投影失败，降级本地：%s" % e)
            hit_count, strict_hit, collected = None, None, []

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
        "ct_handoff": _build_ct_handoff(q_topic, layer, year_from, year_to),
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


def _probe_cache_get(key):
    with _PROBE_CACHE_LOCK:
        v = _PROBE_CACHE.get(key)
        if v is None:
            return None
        if v[0] > time.time():
            return v[1]
        _PROBE_CACHE.pop(key, None)
    return None


def _probe_cache_put(key, value, ttl=_PROBE_CACHE_TTL):
    with _PROBE_CACHE_LOCK:
        _PROBE_CACHE[key] = (time.time() + ttl, value)
        # 简单裁剪：超 200 项时清掉已过期项，避免常驻内存膨胀
        if len(_PROBE_CACHE) > 200:
            _now = time.time()
            for _k in [k for k, (e, _) in _PROBE_CACHE.items() if e <= _now]:
                _PROBE_CACHE.pop(_k, None)


def _dedup_cache_key(topic_en, year_from, year_to, max_results,
                     cochrane_window_years, picos):
    _picos = frozenset((k, str(v)) for k, v in (picos or {}).items() if v)
    return ("dedup", (topic_en or "").strip().lower(), year_from, year_to,
            max_results, cochrane_window_years, _picos)


def _rct_cache_key(q_topic, year_from, year_to, max_results):
    return ("rct", (q_topic or "").strip().lower(), year_from, year_to, max_results)


def dedup_probe(topic, year_from=None, year_to=None, max_results=8,
                cochrane_window_years=0, topic_en=None, picos=None):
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

    Returns:
        dict: topic, layers {cochrane, pubmed_meta}, summary (human-readable
        dedup signal), any_error (bool).
    """
    if year_from is None and year_to is None:
        year_from = datetime.date.today().year - 5
    c_year_from = None
    if cochrane_window_years and cochrane_window_years > 0:
        c_year_from = datetime.date.today().year - cochrane_window_years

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
            _en = (translate_to_english(topic, reason_out=_tr_reason) or "").strip()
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
    cjk_untranslated = _has_cjk(topic) and not (topic_en or "").strip()
    if cjk_untranslated:
        _why = ("自动翻译不可用：%s" % trans_error) if trans_error else "未能自动翻译出合规的英文检索词"
        notice = ("⚠ 研究主题为中文，但 Europe PMC 索引的是英文摘要；%s，"
                  "故未能以英文检索，中文直检几乎必然 0 命中（并非真无文献）。\n"
                  "处理：在上方「英文检索词」框填入本主题的英文表达（如 "
                  "“SGLT2 inhibitors chronic kidney disease renal protection cardiovascular outcomes”）"
                  "后重新点「先帮我选题」即可看到真实命中。" % _why)
        _blocked = lambda layer, yf, yt: {
            "layer": layer, "query": None, "hit_count": None,
            "cochrane_count": 0, "works": [], "error": None,
            "untranslated": True,
            "ct_handoff": _build_ct_handoff(topic, layer, yf, yt),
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
            "summary": "中文主题未能自动翻译为英文且未提供英文检索词，探针已跳过执行"
                       "（避免以中文字符误检为 0 命中）。",
            "any_error": False,
            "ct_handoff": {
                "note": ("本探针只是选题去重的快速检查（真实命中数 + 前几篇标题），并非全面文献检索。"
                         "需要完整检索（反幻觉验证 / 证据溯源 / 合并去重 / Excel+HTML 报告 / PRISMA 筛选）时，"
                         "请先使用 ct-literature 技能。"),
                "same_filter": ("两技能使用同一 Europe PMC 期刊过滤串 "
                                '`(JOURNAL:"The Cochrane database of systematic reviews")`，'
                                "Cochrane 层计数完全一致，可无缝衔接。"),
                "cochrane": _build_ct_handoff(topic, "cochrane", c_year_from, year_to),
                "pubmed": _build_ct_handoff(topic, "pubmed", year_from, year_to),
                "cochrane_query": None,
                "pubmed_query": None,
            },
        }

    # 2026-11-06 止血③：按「已解析英文 + 年份 + PICOS」命中缓存，重新评估不再打外网
    _ck = _dedup_cache_key(topic_en, year_from, year_to, max_results,
                           cochrane_window_years, picos)
    _cached = _probe_cache_get(_ck)
    if _cached is not None:
        return copy.deepcopy(_cached)

    # 2026-11-06 止血②：四个子探针并发而非串行，墙钟缩到一批的最慢者而非累加。
    # NCBI 两路合并到一个线程内串行（无 key 限流 3 req/s），再与 Europe PMC 两路并发。
    def _run_cochrane():
        return probe(topic, layer="cochrane", year_from=c_year_from,
                     year_to=year_to, max_results=max_results, topic_en=topic_en,
                     picos=picos)
    def _run_pubmed():
        return probe(topic, layer="pubmed", review_type="systematic-review",
                     year_from=year_from, year_to=year_to, max_results=max_results,
                     topic_en=topic_en, picos=picos)
    def _run_ncbi_pair():
        # NCBI 两路串行（无 key 限流 3 req/s），但整体与 Europe PMC 两路并发
        _nc = _ncbi_probe(topic, "cochrane", c_year_from, year_to,
                          max_results, topic_en, picos)
        time.sleep(0.4)   # NCBI 无 key 限流 3 req/s
        _np = _ncbi_probe(topic, "pubmed", year_from, year_to,
                          max_results, topic_en, picos)
        return _nc, _np

    _ex = ThreadPoolExecutor(max_workers=3)
    try:
        f_c = _ex.submit(_run_cochrane)
        f_p = _ex.submit(_run_pubmed)
        f_n = _ex.submit(_run_ncbi_pair)
        cochrane = f_c.result()
        pubmed = f_p.result()
        ncbi_cochrane, ncbi_pubmed = f_n.result()
    finally:
        _ex.shutdown(wait=False)

    parts = []
    # 2026-11-03：以 NCBI（PubMed 官方）为**主口径**，Europe PMC 降为对照源。
    # 依据：Europe PMC 对英文长句做 OR 拆词检索（实测同主题 66608 命中 vs NCBI 2202，
    # 差 30 倍；抽样混入肾癌/卵巢癌/霍奇金淋巴瘤等完全不相关文献），且其 PUB_TYPE
    # 部分来自自动抽取；PubMed 的出版类型由 NLM 标引员人工标注、且有 ATM 精确映射，
    # 权威性与准确性都更高。Europe PMC 的独有价值是非 MEDLINE 覆盖（实测 SRC:MED
    # 过滤后 1276→1271，医学领域独有覆盖极小），故只作交叉对照。
    _nc = ncbi_cochrane.get("hit_count")
    _np = ncbi_pubmed.get("hit_count")
    _nps = ncbi_pubmed.get("strict_hit_count")
    if _nc is not None or _np is not None:
        parts.append("NCBI PubMed (primary): Cochrane %s / PubMed SR-MA %s (loose %s)"
                     % (_nc if _nc is not None else "unavailable",
                        _nps if _nps is not None else "unavailable",
                        _np if _np is not None else "unavailable"))
    else:
        parts.append("NCBI PubMed (primary): probe unavailable")
    if cochrane.get("hit_count") is not None:
        parts.append("Europe PMC (cross-check): Cochrane %s" % cochrane["hit_count"])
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
        _notice = ("ℹ 主题为中文，已自动翻译为英文检索式检索 Europe PMC："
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
        "any_error": bool(cochrane.get("error") or pubmed.get("error")),
        # 2026-11-03：PICOS 是否参与检索式（I/C 限定），供前端提示。
        "picos_applied": bool(_picos_terms),
        "picos_terms": _picos_terms,
        "ct_handoff": {
            "note": ("本探针只是选题去重的快速检查（真实命中数 + 前几篇标题），并非全面文献检索。"
                     "需要完整检索（反幻觉验证 / 证据溯源 / 合并去重 / Excel+HTML 报告 / PRISMA 筛选）时，"
                     "请先使用 ct-literature 技能。"),
            "same_filter": ("两技能使用同一 Europe PMC 期刊过滤串 "
                            '`(JOURNAL:"The Cochrane database of systematic reviews")`，'
                            "Cochrane 层计数完全一致，可无缝衔接。"),
            "cochrane": _build_ct_handoff(topic, "cochrane", c_year_from, year_to),
            "pubmed": _build_ct_handoff(topic, "pubmed", year_from, year_to),
            "cochrane_query": cochrane.get("query"),
            "pubmed_query": pubmed.get("query"),
        },
    }
    _probe_cache_put(_ck, _out)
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


def _build_grounding_query(topic, review_type, year_from=None, year_to=None):
    """Query for the manuscript-grounding layer (field-restricted pub types)."""
    q = (topic or "").strip()
    q += _GROUNDING_PUBTYPE.get(review_type, "")
    if year_from or year_to:
        lo = str(year_from) if year_from else "1900"
        hi = str(year_to) if year_to else "3000"
        q += " AND (PUB_YEAR:[%s TO %s])" % (lo, hi)
    return q


def _search_once(topic, review_type, max_results, year_from=None, year_to=None):
    """One Europe PMC layer, rich records. Returns (works, query, hit_count, error).

    P1 归一：执行层走 ct-literature `fetch_europepmc.fetch(raw_query=...)`；
    不可用时回落本模块自有执行器（`_extract_rich` 富记录）。
    """
    q = _build_grounding_query(topic, review_type, year_from, year_to)
    want = min(50, max(1, max_results))
    _ct = _ensure_ct_lit()
    if _ct is not None:
        try:
            payload = _ct[0].fetch(topic=None, review_type="all",
                                   max_results=want, run=True, raw_query=q)
            works = [_rich_from_ct_work(w) for w in (payload.get("works") or [])]
            return works[:max_results], q, payload.get("hit_count"), None
        except Exception as e:  # noqa: BLE001 - 归一执行器故障 → 回落本地执行器
            print("[WARN] ct-literature grounding 检索失败，回落本地执行器：%s" % e)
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
    """Live Europe PMC search used to GROUND the C1 manuscript in real papers.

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
          "database": "Europe PMC (MEDLINE / PubMed Central)",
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
        "database": "Europe PMC (MEDLINE / PubMed Central)",
        "searched_on": _today(),
    }


def rct_probe(topic, topic_en=None, max_results=1, year_from=None, year_to=None):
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
    # 2026-11-06 止血③：按「已解析英文 + 年份」命中缓存，重新评估不再打外网
    _rck = _rct_cache_key(q_topic, year_from, year_to, max_results)
    _rcached = _probe_cache_get(_rck)
    if _rcached is not None:
        return copy.deepcopy(_rcached)
    try:
        q = to_search_query(q_topic) or q_topic
        _, query, hits, err = _search_once(q, "rct", max_results, year_from, year_to)
    except Exception as e:  # noqa: BLE401 - 降级，不中断选题
        return {"status": "error", "total": None, "note": "已发表 RCT 探针失败: %s" % e,
                "query": None, "sample": []}
    if err:
        return {"status": "error", "total": None, "note": "已发表 RCT 探针失败: %s" % err,
                "query": query, "sample": []}
    if hits is None:
        return {"status": "partial", "total": None,
                "note": "已发表 RCT 探针未返回计数（响应异常）。", "query": query,
                "sample": []}
    note = "已发表 RCT（Europe PMC）%d 篇。" % hits
    _rout = {"status": "ok", "total": hits, "note": note, "query": query, "sample": []}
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
