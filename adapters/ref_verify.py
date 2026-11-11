#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ref_verify.py — 参考文献真实核验（CrossRef + PubMed E-utilities）。

对每篇参考文献用 CrossRef API（DOI 解析）和/或 PubMed E-utilities（PMID 解析）做
**存在性 + 元数据** 真实查证，防止 AI 虚构参考文献（JAMA 2026-08 红线）。

API 端点（公共，无需密钥；CrossRef 有速率限制但 generous，适合小批量校验）：
  - CrossRef:  https://api.crossref.org/works/<DOI>  → title/authors/journal/year/DOI/type
  - PubMed esummary: https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi?db=pubmed&id=<PMID>&retmode=json
  - PubMed efetch (retraction): 检查 PublicationType 含 RetractionNotice / RetractedArticle

用法：
  # 单条校验
  r = verify_reference(doi="10.1016/j.jclinepi.2024.01.001")
  r = verify_reference(pmid="38268826")
  r = verify_reference(doi="10.xxx", pmid="12345678")  # 双侧校验

  # 批量校验（自动去重、限速）
  results = verify_references([{"doi": "10.xxx", "title": "..."}, ...])

返回 dict：
  {
    "status": "ok" | "not_found" | "mismatch" | "retracted" | "unverified_offline" | "error",
    "doi": "...", "pmid": "...",
    "verified_title": "...",        # 来自 API 的真实标题（小写归一化后比较）
    "verified_first_author": "...", # 第一作者姓
    "year": 2024,
    "journal": "...",
    "type": "journal-article" | "retracted-article" | ...,
    "is_retracted": False,
    "source": "crossref" | "pubmed" | "both",
    "message": "...",
  }

零第三方依赖（纯 urllib + json）。网络失败时 status="error"/"unverified_offline"，不阻塞主流程。

状态语义（重要，防止红线误杀）：
  - not_found           = API 明确未收录（HTTP 404）→ 才可怀疑虚构引用
  - unverified_offline  = 网络/接口不可达 → **不得**判虚构，须联网重试
  - retracted           = API 判定，或上游/人工 is_retracted 标注

执行层归一（P4，2026-11-03）：
  检索**执行**层优先复用 ct-literature 的 ``adapters/verify_citations.py``——
  该模块已反向移植本文件的两个独有能力（① CrossRef/PubMed 撤稿检测；
  ② DOI+PMID 双侧交叉验证），并保留了本文件没有的 OpenAlex 通道与标题相似度，
  是更完整的单一实现（设计稿 §10.1 / §11.4）。本模块自有实现（``_get_json`` /
  ``_crossref_verify`` / ``_pubmed_verify`` / ``verify_reference_local``）全部保留
  为**末位兜底执行器**（§20.19.7 红线 2：不取消本地引擎；发布沙箱未 bundled
  ct-literature）。返回项新增 ``engine`` 字段（``ct-literature`` | ``local``）。
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
import urllib.error

# ---------------------------------------------------------------------------
# 内部 HTTP
# ---------------------------------------------------------------------------
_UA = "meta-analysis-ref-verify/1.0 (mailto:meta-analysis@example.com)"  # CrossRef 要求的 polite pool


def _get(url: str, timeout: int = 20) -> dict | None:
    """兼容包装：GET JSON dict，任何失败返回 None（不区分失败原因）。

    内部统一走 `_get2`；需要区分「明确未收录(404)」与「网络不可达」时请直接用 `_get2`
    （`_get` 无法区分，误用会把断网当成文献不存在）。
    """
    return _get2(url, timeout)[0]


def _get2(url: str, timeout: int = 20):
    """GET 并区分状态：返回 (data|None, state)，state ∈ "ok" | "not_found" | "error"。

    区分「API 明确未收录（HTTP 404）」与「网络/接口不可达」——只有前者才可怀疑虚构；
    后者必须降级为「未能核验」，否则断网时真实文献会被误判为虚构（C3 红线误杀）。
    """
    try:
        req = urllib.request.Request(url, headers={
            "User-Agent": _UA,
            "Accept": "application/json",
        })
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8")), "ok"
    except urllib.error.HTTPError as e:
        if getattr(e, "code", None) == 404:
            return None, "not_found"
        return None, "error"            # 429/5xx 等可重试错误
    except (urllib.error.URLError, TimeoutError, OSError,
            json.JSONDecodeError, UnicodeDecodeError):
        return None, "error"
    except Exception:
        return None, "error"


# ---------------------------------------------------------------------------
# 文本归一化（用于标题/作者比较）
# ---------------------------------------------------------------------------
def _norm(s: str | None) -> str:
    """小写 + 去标点/空格，供模糊比较。"""
    if not s:
        return ""
    s = s.lower().strip()
    s = re.sub(r"[^\w]+", "", s)  # 仅保留字母数字
    return s


def _first_author_lastname(author_str: str | None) -> str | None:
    """从作者字符串提取第一作者姓（简单启发式）。"""
    if not author_str:
        return None
    # "Smith J" / "Smith, John" / "John Smith"
    author_str = author_str.strip()
    if "," in author_str:
        return author_str.split(",")[0].strip().lower()
    parts = author_str.split()
    return parts[-1].lower() if parts else None


# ---------------------------------------------------------------------------
# CrossRef API
# ---------------------------------------------------------------------------
def _crossref_verify(doi: str):
    """CrossRef API 解析 DOI。返回 (payload|None, state)；state ∈ ok|not_found|error。"""
    bare = doi.split("doi.org/")[-1] if "doi.org/" in doi else doi
    url = f"https://api.crossref.org/works/{urllib.parse.quote(bare, safe='/:')}"
    data, state = _get2(url)
    if state != "ok" or not data:
        return None, state
    msg = data.get("message") or {}
    if not msg:
        return None, "not_found"

    title_list = msg.get("title") or []
    verified_title = title_list[0] if title_list else None

    authors = msg.get("author") or []
    first_author = None
    if authors:
        a = authors[0]
        first_author = (a.get("family") or a.get("name") or "").strip()

    # 期刊: container-title 优先，短名次之
    container = msg.get("container-title") or []
    short = msg.get("short-container-title") or []
    journal = (container[0] if container else (short[0] if short else None))

    # 年份: published-print → published-online → created
    year = None
    for k in ("published-print", "published-online", "published", "created"):
        v = msg.get(k)
        if v and "date-parts" in v and v["date-parts"]:
            dp = v["date-parts"][0]
            if dp and dp[0]:
                year = dp[0]
                break

    # 类型 + 撤稿检查（P4 修复：原 "retraction" 子串匹配对 "RETRACTED:" 前缀漏检——
    # "retracted" 不含 "retraction"。CrossRef 实际有多种标记：type / title 前缀 /
    # relation.is-retraction-of / updated-by[].type（retraction-watch 源）/
    # update-to[].type（publisher 撤稿标记，2026-11-05 补））
    rtype = msg.get("type") or ""
    title0 = (msg.get("title") or [""])[0] or ""
    is_retracted = (
        "retract" in rtype.lower()
        or title0.lower().startswith(("retracted", "withdrawn"))
    )
    if not is_retracted:
        for ri in (msg.get("relation") or {}).get("is-retraction-of", []):
            if ri:
                is_retracted = True
                break
    if not is_retracted:
        # updated-by（retraction-watch 源）+ update-to（publisher 撤稿，如 Surgisphere 2020）
        # 与 ct-literature verify_citations._crossref_retracted 保持同源
        for key in ("updated-by", "update-to"):
            for item in (msg.get(key) or []):
                if "retract" in str((item or {}).get("type") or "").lower():
                    is_retracted = True
                    break
            if is_retracted:
                break

    return {
        "verified_title": verified_title,
        "verified_first_author": first_author.lower() if first_author else None,
        "year": year,
        "journal": journal,
        "type": rtype,
        "is_retracted": is_retracted,
    }, "ok"


# ---------------------------------------------------------------------------
# PubMed E-utilities API
# ---------------------------------------------------------------------------
def _pubmed_verify(pmid: str):
    """PubMed esummary 解析 PMID。返回 (payload|None, state)；state ∈ ok|not_found|error。"""
    if not pmid or not re.match(r"^\d+$", str(pmid).strip()):
        return None, "not_found"        # PMID 格式非法 → 该库不可能收录
    pmid = str(pmid).strip()

    # 1) esummary — 基础元数据
    url = ("https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi"
           f"?db=pubmed&id={pmid}&retmode=json")
    data, state = _get2(url)
    if state != "ok" or not data or "result" not in data:
        return None, state

    rec = (data["result"].get(pmid) or {})
    if not rec or rec.get("error"):
        return None, "not_found"

    # 标题
    verified_title = rec.get("title")

    # 作者
    authors = rec.get("authors") or []
    first_author = None
    if authors:
        # esummary 返回 name 字段（"Smith J" 或 "Smith JA"）
        name = authors[0].get("name") or ""
        first_author = name.split()[0].lower() if name else None

    # 期刊 + 年份
    journal = rec.get("fulljournalname") or rec.get("source")
    pubdate = rec.get("pubdate") or rec.get("sortpubdate") or ""
    year = None
    m = re.search(r"\b(19|20)\d{2}\b", pubdate)
    if m:
        year = int(m.group(0))

    # 撤稿检查（P4 修复：NCBI 实际返回 "Retracted Publication"，不含 "retraction"）
    pubtypes = rec.get("pubtype") or []
    is_retracted = any("retract" in str(p).lower() for p in pubtypes)

    # DOI（PubMed 记录的 DOI）
    articleids = rec.get("articleids") or []
    pmid_doi = None
    for aid in articleids:
        if str(aid.get("idtype")).lower() == "doi":
            pmid_doi = aid.get("value")
            break

    return {
        "verified_title": verified_title,
        "verified_first_author": first_author,
        "year": year,
        "journal": journal,
        "type": ",".join(pubtypes) if pubtypes else None,
        "is_retracted": is_retracted,
        "doi_from_pubmed": pmid_doi,
    }, "ok"


# ---------------------------------------------------------------------------
# 单条核验
# ---------------------------------------------------------------------------
def verify_reference_local(doi: str | None = None, pmid: str | None = None,
                           title: str | None = None,
                           first_author: str | None = None,
                           year: int | None = None,
                           journal: str | None = None) -> dict:
    """单条参考文献核验（**末位兜底执行器**，P4 归一后）。

    原实现完整保留：ct-literature 不可用时（发布沙箱未 bundled）由
    ``verify_references`` 回落调用。至少提供 doi 或 pmid 其一。

    双侧都有时，两侧都查，交叉验证 DOI/PMID 对应同一实体（防拼接幻觉）。
    """
    result = {
        "status": "ok",
        "doi": doi,
        "pmid": pmid,
        "verified_title": None,
        "verified_first_author": None,
        "year": None,
        "journal": None,
        "type": None,
        "is_retracted": False,
        "source": None,
        "message": "",
    }

    if not doi and not pmid:
        result["status"] = "error"
        result["message"] = "无 DOI 且无 PMID，无法真实核验"
        return result

    crossref = None
    pubmed = None
    states = []

    if doi:
        crossref, cs = _crossref_verify(doi)
        states.append(cs)
    if pmid:
        pubmed, ps = _pubmed_verify(pmid)
        states.append(ps)

    # 双侧交叉验证
    if crossref and pubmed:
        result["source"] = "both"
        # PubMed 返回的 DOI 与传入 DOI 交叉核对
        if doi and pubmed.get("doi_from_pubmed"):
            pdoi = pubmed["doi_from_pubmed"].lower().strip()
            if pdoi != doi.lower().strip() and not doi.lower().startswith(pdoi):
                result["status"] = "mismatch"
                result["message"] = (
                    f"DOI 交叉不一致：传入 {doi}，PubMed 记录 {pdoi}")
        # 标题交叉核对
        ct = _norm(crossref.get("verified_title"))
        pt = _norm(pubmed.get("verified_title"))
        if ct and pt and ct != pt:
            # 不完全相等，检查子串包含
            if ct not in pt and pt not in ct:
                result["status"] = "mismatch"
                result["message"] += ("；标题交叉不一致：CrossRef=" +
                                      str(crossref.get("verified_title")) +
                                      " PubMed=" +
                                      str(pubmed.get("verified_title")))
        # 取更全的字段
        result["verified_title"] = (crossref.get("verified_title")
                                     or pubmed.get("verified_title"))
        result["verified_first_author"] = (
            crossref.get("verified_first_author")
            or pubmed.get("verified_first_author"))
        result["year"] = crossref.get("year") or pubmed.get("year")
        result["journal"] = crossref.get("journal") or pubmed.get("journal")
        result["type"] = crossref.get("type") or pubmed.get("type")
        result["is_retracted"] = crossref.get("is_retracted", False) or pubmed.get("is_retracted", False)

    elif crossref:
        result["source"] = "crossref"
        result["verified_title"] = crossref.get("verified_title")
        result["verified_first_author"] = crossref.get("verified_first_author")
        result["year"] = crossref.get("year")
        result["journal"] = crossref.get("journal")
        result["type"] = crossref.get("type")
        result["is_retracted"] = crossref.get("is_retracted", False)

    elif pubmed:
        result["source"] = "pubmed"
        result["verified_title"] = pubmed.get("verified_title")
        result["verified_first_author"] = pubmed.get("verified_first_author")
        result["year"] = pubmed.get("year")
        result["journal"] = pubmed.get("journal")
        result["type"] = pubmed.get("type")
        result["is_retracted"] = pubmed.get("is_retracted", False)
        if pubmed.get("doi_from_pubmed"):
            result["doi"] = pubmed["doi_from_pubmed"]

    else:
        if states and all(s == "error" for s in states):
            # 网络/接口不可达：不得判「疑似虚构」，降级为「未能核验」
            result["status"] = "unverified_offline"
            result["message"] = "网络/接口不可达，未能核验（请联网重试；非缺失证据）"
        else:
            result["status"] = "not_found"
            result["message"] = "CrossRef / PubMed 均未查到该记录"
        return result

    # 标题/作者交叉比较（传入值 vs 真实值）
    if title and result.get("verified_title"):
        nt = _norm(title)
        vt = _norm(result["verified_title"])
        if nt and vt and nt != vt and nt not in vt and vt not in nt:
            # 不立即标 mismatch（中文标题常见差异），仅加警告
            if result["status"] == "ok":
                result["message"] += ("；标题略有差异（传入：" +
                                      str(title)[:60] + "，API：" +
                                      str(result["verified_title"])[:60] + "）")

    # P4 防御：authors 可能是 list[dict]（OpenAlex/CrossRef 风格），调用方可能把
    # dict 直接传进来；统一规范化为 family 字符串，避免 .lower() 崩掉整个兜底路径。
    if first_author and not isinstance(first_author, str):
        first_author = (first_author.get("family") or first_author.get("name")
                        if isinstance(first_author, dict) else str(first_author))
        first_author = (first_author or "").strip() or None

    if first_author and result.get("verified_first_author"):
        fa = first_author.lower().strip()
        vfa = result["verified_first_author"].lower().strip()
        if fa and vfa and fa != vfa and fa not in vfa and vfa not in fa:
            result["status"] = "mismatch"
            result["message"] += (f"；第一作者不一致（传入 {first_author}，"
                                  f"API {result['verified_first_author']}）")

    # 撤稿最终确认
    if result.get("is_retracted"):
        result["status"] = "retracted"
        result["message"] = "⚠️ 该文献已被标记为撤稿/撤回：" + result["message"]

    if result["status"] == "ok" and not result["message"]:
        result["message"] = "CrossRef/PubMed 真实查到，元数据一致"

    return result


# ---------------------------------------------------------------------------
# 执行层归一：ct-literature verify_citations（P4，2026-11-03）
# ---------------------------------------------------------------------------
_CT_LIT_VERIFY = None
_CT_LIT_VERIFY_PROBED = False


def _bundled_skill_dir(skill_name):
    """返回发布载荷内 bundled/<skill> 目录（若存在），否则 None。"""
    here = os.path.dirname(os.path.abspath(__file__))
    cand = os.path.join(os.path.dirname(here), "bundled", skill_name)
    return cand if os.path.isdir(cand) else None


def _ensure_ct_lit_verify():
    """加载 ct-literature 的 ``verify_citations`` 执行器（P4 归一）。

    与 P1（``literature_probe``）/ P2（``prospero_probe``）/ P3（``registry_probe``）
    同构：把 ct-literature 根目录插入 ``sys.path`` 后 import；命名空间守护防止拿到
    meta 自己的 ``adapters`` 包（两者的 ``adapters`` 同名）。
    """
    global _CT_LIT_VERIFY, _CT_LIT_VERIFY_PROBED
    if _CT_LIT_VERIFY_PROBED:
        return _CT_LIT_VERIFY
    _CT_LIT_VERIFY_PROBED = True
    roots = []
    _b = _bundled_skill_dir("ct-literature")
    if _b:
        roots.append(_b)
    roots.append(os.path.join(os.path.expanduser("~"), ".workbuddy", "skills", "ct-literature"))
    try:
        import coze_client as _cc
        roots.append(_cc.resolve_skill_dir("~/.workbuddy/skills/ct-literature"))
    except Exception:
        pass
    _inserted = []
    try:
        for root in roots:
            if not root or not os.path.isdir(root):
                continue
            _root_abs = os.path.abspath(root)
            if _root_abs not in [os.path.abspath(p) for p in sys.path if p]:
                sys.path.insert(0, root)
                _inserted.append(root)
            try:
                from adapters import verify_citations as _vc
            except Exception:
                continue
            if not os.path.abspath(getattr(_vc, "__file__", "")).startswith(_root_abs):
                print("[WARN] ct-literature 引文核验执行器命名空间被占用，跳过归一（root=%s）" % root)
                continue
            _CT_LIT_VERIFY = _vc
            break
    finally:
        # 临时插入的兄弟技能根必须移除，否则 `workbench` 命名空间包会被污染
        # （见 literature_probe._drop_tmp_syspath 的说明）
        try:
            from literature_probe import _drop_tmp_syspath as _drop_sp
            _drop_sp(_inserted)
        except Exception:  # noqa: BLE001 - 兜底：内联移除，绝不因清理失败影响主流程
            for _p in _inserted:
                try:
                    sys.path.remove(_p)
                except ValueError:
                    pass
    return _CT_LIT_VERIFY


#: lit status → meta status（P4 投影层）。
#: ``not_found`` 与 ``unresolved`` 的区分是 C3 红线防误杀的关键（见 lit 侧 docstring）。
_LIT_TO_META_STATUS = {
    "verified": "ok",
    "bot_blocked": "ok",            # DOI 存在性已由 doi.org 重定向确认
    "retracted": "retracted",
    "mismatch": "mismatch",
    "suspicious": "not_found",       # DOI 畸形 → 该库不可能收录
    "not_found": "not_found",
    "unresolved": "unverified_offline",   # 网络/接口不可达 → 不得判虚构
    "no_identifier": "error",
}


def _project_lit_work(w):
    """把 lit 的 work（已 attach citation_* 字段）投影回 meta 的 ref_verify 契约。"""
    st = w.get("citation_verify_status") or "unresolved"
    meta_st = _LIT_TO_META_STATUS.get(st, "error")
    return {
        "status": meta_st,
        "doi": w.get("doi"),
        "pmid": w.get("pmid"),
        "verified_title": w.get("verified_title") or w.get("title"),
        # 优先采纳 lit 回写的 API 真实值（P4），回退输入首作者（lit 已验证 consistent）。
        "verified_first_author": w.get("verified_first_author") or w.get("first_author"),
        "first_author": w.get("first_author"),
        "year": w.get("year"),
        "journal": w.get("journal"),
        "type": w.get("type"),
        "is_retracted": (st == "retracted"),
        "source": ("crossref" if w.get("doi") else ("pubmed" if w.get("pmid") else None)),
        "message": w.get("citation_verify_note") or "",
        # 诊断字段（供人工参考，不影响 block_c 判读）
        "lit_status": st,
        "citation_consistency": w.get("citation_consistency"),
        "citation_title_ratio": w.get("citation_title_ratio"),
    }


def _prepare_lit_works(refs):
    """meta references → ct-literature / Coze 共用的 works（含回写锚点）。

    去重口径：DOI+PMID；无标识条目按下标唯一化，避免被静默丢弃。
    2026-11-04 #59：从 ``_ct_lit_verify_references`` 抽出，供 Coze 批量核验
    复用，避免两套平行的输入构造逻辑（红线：不重复写相同功能代码）。
    """
    seen = set()
    deduped = []
    for idx, r in enumerate(refs):
        if not isinstance(r, dict):
            continue
        doi = r.get("doi")
        pmid = r.get("pmid")
        if doi or pmid:
            key = "%s|%s" % (doi or "", pmid or "")
            if key in seen:
                continue
            seen.add(key)
        else:
            key = "no-id#%d" % idx
        deduped.append((idx, key, r))

    works = []
    for idx, key, r in deduped:
        # lit 的 authors 期望字符串列表（_first_author_tokens 对 list[dict] 不友好）
        authors = r.get("authors")
        if isinstance(authors, list):
            auth_list = [a.get("family") if isinstance(a, dict) else str(a)
                         for a in authors]
        elif isinstance(authors, str):
            auth_list = [authors]
        else:
            auth_list = []
        if not auth_list and r.get("first_author"):
            auth_list = [r["first_author"]]
        w = {
            "doi": r.get("doi"),
            "pmid": r.get("pmid"),
            "id": r.get("openalex_id") or r.get("id"),
            "title": r.get("title"),
            "authors": auth_list,
            # 输入侧元数据：lit 只验证 title/author，year/journal/type 原样透传，
            # 保证归一后 meta 的 format_references 不丢字段（本地引擎原本从 API 取值）。
            "year": r.get("year"),
            "journal": r.get("journal"),
            "type": r.get("type"),
            "first_author": (auth_list[0] if auth_list else None),
            "_key": key,
            "_idx": idx,
            "_is_retracted_hint": bool(r.get("is_retracted")),
        }
        works.append(w)
    return works


def _ct_lit_verify_references(refs, vc):
    """归一执行：调 ct-literature 的 verify_works + 投影回 meta 契约。"""
    works = _prepare_lit_works(refs)
    verified, _summary = vc.verify_works(works, run=True, timeout=15,
                                         check_retraction=True, cross_check=True)
    out = []
    for w in verified:
        proj = _project_lit_work(w)
        # 采纳上游/人工标注的撤稿提示：无 DOI/PMID 时 API 无法判定，必须以此兜底，
        # 否则已知撤稿文献会绕过 C3 reference_verification 红线。
        if w.get("_is_retracted_hint") and proj["status"] != "retracted":
            proj["is_retracted"] = True
            proj["status"] = "retracted"
            proj["message"] = ("⚠️ 该文献已被标记为撤稿/撤回（依据上游/人工标注）"
                               + ("：" + proj["message"] if proj["message"] else ""))
        proj["key"] = w.get("_key")
        proj["input_index"] = w.get("_idx")
        proj["engine"] = "ct-literature"
        out.append(proj)
    return out


def _coze_verify_references(refs):
    """Coze ``citation_verify`` 节点批量核验（#59，2026-11-04）。

    与 ``_ct_lit_verify_references`` 共用 ``_prepare_lit_works`` 与
    ``_project_lit_work``（零重复）；Coze 节点融合了两边的核验能力（存在性 +
    元数据 + 标题一致性 + 撤稿检测 + DOI/PMID 交叉验证），8 项 status。

    ``META_CITATION_COZE=0`` 可一键回退到 ct-literature 本地链路。
    Coze 不可用 / 结果条数不齐 / 单项异常 → 返回 None，由调用方降级，
    绝不中断 C3 reference_verification 红线判读流程。
    """
    if os.environ.get("META_CITATION_COZE", "1") == "0":
        return None
    works = _prepare_lit_works(refs)
    if not works:
        return None
    try:
        from ctsearch_client import coze_run
        pl = coze_run("citation_verify", {
            "works": json.dumps(works, ensure_ascii=False),
            "verify_max_workers": 4,
        }, timeout=90)
    except Exception as e:  # noqa: BLE001 - Coze 不可用 → 静默降级
        print("[WARN] Coze 引文核验不可用，降级本地：%s" % e)
        return None
    if not isinstance(pl, dict) or not isinstance(pl.get("results"), list):
        return None
    results = pl["results"]
    if len(results) != len(works):
        # 结果条数不齐 → 不猜测、不补位，整体降级（防 C3 误杀）
        print("[WARN] Coze 引文核验结果条数不齐（%d vs %d），降级本地"
              % (len(results), len(works)))
        return None

    out = []
    for i, (w, res) in enumerate(zip(works, results)):
        if not isinstance(res, dict):
            return None
        if res.get("index") is not None and res.get("index") != i:
            return None
        merged = dict(res)
        # Coze _base_result 把 year/journal/type 置 None；用输入侧原值回填，
        # 与 ct-literature 归一路径一致（format_references 不丢字段）。
        for _k in ("year", "journal", "type", "title", "first_author"):
            if merged.get(_k) is None and w.get(_k) is not None:
                merged[_k] = w[_k]
        proj = _project_lit_work(merged)
        if w.get("_is_retracted_hint") and proj["status"] != "retracted":
            proj["is_retracted"] = True
            proj["status"] = "retracted"
            proj["message"] = ("⚠️ 该文献已被标记为撤稿/撤回（依据上游/人工标注）"
                               + ("：" + proj["message"] if proj["message"] else ""))
        proj["key"] = w.get("_key")
        proj["input_index"] = w.get("_idx")
        proj["engine"] = "coze"
        out.append(proj)
    return out


# ---------------------------------------------------------------------------
# 批量核验
# ---------------------------------------------------------------------------
def verify_references(references: list, delay: float = 0.25) -> list:
    """逐条核验引用列表，返回 [{...}, ...]（P4 归一 + #59 Coze 优先，2026-11-04）。

    三级降级链：
      ① Coze ``citation_verify`` 节点（融合两边核验能力，统一限速 / 审计）
      ② ct-literature ``verify_citations``（P4 归一，跨技能复用）
      ③ ``_verify_references_local`` 末位兜底（R1 豁免，§20.19.7 红线 2）
    返回项 ``engine`` 字段：``coze`` | ``ct-literature`` | ``local``。
    ``delay`` 保留签名但归一 / Coze 路径不生效（各自带 per-host 限速）。
    任何一级失败静默降级，绝不中断 C3 reference_verification 红线判读。
    """
    refs = references or []
    # ① Coze citation_verify（S6）
    _coze = _coze_verify_references(refs)
    if _coze is not None:
        return _coze
    # ② ct-literature 本地执行器 / ③ 末位本地兜底
    _ct = _ensure_ct_lit_verify()
    if _ct is not None:
        try:
            return _ct_lit_verify_references(refs, _ct)
        except Exception as e:
            print("[WARN] ct-literature 引文核验失败，回落本地执行器：%s" % e)
    return _verify_references_local(refs, delay)


def verify_reference(doi: str | None = None, pmid: str | None = None,
                     title: str | None = None,
                     first_author: str | None = None,
                     year: int | None = None,
                     journal: str | None = None) -> dict:
    """单条参考文献核验（归一入口，P4）。内部走 ``verify_references``。"""
    out = verify_references([{
        "doi": doi, "pmid": pmid, "title": title,
        "first_author": first_author, "year": year, "journal": journal,
    }])
    if not out:
        return {"status": "error", "message": "核验无结果", "engine": "local"}
    return out[0]


def _verify_references_local(references: list, delay: float = 0.25) -> list:
    """**末位兜底执行器**（P4 归一后）：原 verify_references 实现完整保留。

    ct-literature 不可用时（发布沙箱未 bundled）由 ``verify_references`` 回落调用。
    delay 控制速率（CrossRef polite pool）。
    """
    results = []
    seen_keys = set()
    for idx, r in enumerate(references or []):
        if not isinstance(r, dict):
            results.append({"status": "error", "message": "非法引用格式",
                            "engine": "local"})
            continue
        doi = r.get("doi")
        pmid = r.get("pmid")
        # 去重只对「有标识」条目按 DOI+PMID 生效；无标识条目用下标唯一化，
        # 避免多条无 DOI/PMID 的参考被静默丢弃（同一 key "|" 全被去重跳过）。
        if doi or pmid:
            key = f"{doi or ''}|{pmid or ''}"
            if key in seen_keys:
                continue
            seen_keys.add(key)
        else:
            key = f"no-id#{idx}"

        # P4 修复：authors 为 list[dict] 时取 family，避免把 dict 传进
        # verify_reference_local 触发 .lower() AttributeError（本地兜底因此不可用）。
        _fa = r.get("first_author")
        if not _fa:
            _auth = r.get("authors")
            if isinstance(_auth, list) and _auth:
                _a0 = _auth[0]
                _fa = (_a0.get("family") or _a0.get("name")) if isinstance(_a0, dict) else _a0
                _fa = str(_fa).strip() if _fa else None
        vr = verify_reference_local(
            doi=doi, pmid=pmid,
            title=r.get("title"),
            first_author=_fa,
            year=r.get("year"),
            journal=r.get("journal"),
        )
        # 采纳上游/人工标注的撤稿提示：无 DOI/PMID 时 API 无法判定，必须以此兜底，
        # 否则已知撤稿文献会绕过 C3 reference_verification 红线。
        if r.get("is_retracted") and vr.get("status") != "retracted":
            vr["is_retracted"] = True
            vr["status"] = "retracted"
            _base = vr.get("message") or ""
            vr["message"] = ("⚠️ 该文献已被标记为撤稿/撤回（依据上游/人工标注）"
                             + ("：" + _base if _base else ""))
        vr["key"] = key
        vr["input_index"] = idx
        vr["engine"] = "local"
        results.append(vr)
        if delay and (doi or pmid):
            time.sleep(delay)  # polite rate-limit
    return results


# ---------------------------------------------------------------------------
# CLI（调试用）
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    import argparse
    import sys
    ap = argparse.ArgumentParser(description="参考文献真实核验（CrossRef/PubMed）")
    ap.add_argument("--doi", help="DOI")
    ap.add_argument("--pmid", help="PMID")
    ap.add_argument("--title", help="标题（用于交叉核对）")
    args = ap.parse_args()
    r = verify_reference(doi=args.doi, pmid=args.pmid, title=args.title)
    print(json.dumps(r, ensure_ascii=False, indent=2))
