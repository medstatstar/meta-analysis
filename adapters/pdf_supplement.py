#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""pdf_supplement.py — PDF 预印本补充链统一母本（CTBase 家族共享规范，2026-12-13 上收）。

## 规范（统一思路，§16.24 共享件）

所有 ct- 技能的「非 OA 文献 → 可下载开放副本」补充链，统一为三层，顺序固定：

  L1  Unpaywall OA 直链（按 DOI 定位，身份确定，**不需同篇校验**）
  L2  PPR(bioRxiv/medRxiv) + arXiv 候选（按标题检索，身份不确定）
  L3  作者级同篇校验（**宁可缺漏不能弄错**；候选需经校验通过才可用）

L2 候选必须过 L3 校验；无原文作者 / 校验服务不可用 / 校验拒绝 → 一律不下载。
L1 走 OA 身份确定通道，跳过 L3。补充链未命中时，交还调用方走各自的更高层兜底
（literature = coze 慢路径；meta = coze publisher_pdf 服务端浏览器 + 补充链）。

## 上收边界

本模块只承载**编排契约**（分层顺序 + 宁可缺漏策略 + 返回形状）。所有带副作用的
I/O（Unpaywall 查询、PPR/arXiv 检索、同篇校验服务）以回调注入——各技能保留自己的
熔断器、缓存、超时、降级策略与实例状态，行为零变化。真源组件位置：

  - Unpaywall 查询：literature PdfDownloader._upw_look / meta pdf_fetch.doi_to_pdf
  - PPR/arXiv 检索：literature preprint_fallback._epmc_preprint_search / _arxiv_search
  - 同篇校验：ct-py-backend lit_preprint_check_node（薄壳 literature _coze_strategy /
    meta v2_client.run_analyze）

## API

    find_open_copy(*, doi, title, work, unpaywall_lookup, preprint_candidates,
                   author_check, log=print, skip_check=False, note_key="pdf_download_note")

返回 ``(kind, url)`` 或 None；kind ∈ {"oa", "preprint"}，与 literature
``_find_earlier_preprint`` 契约一致，调用点零改动。
"""

# 宽松 PDF URL 判定（与 literature pdf_download._looks_like_pdf_url 一致）
def looks_like_pdf_url(u: str) -> bool:
    u = (u or "").strip().lower()
    return bool(u) and (u.endswith(".pdf") or "pdf" in u)


def find_open_copy(*, doi, title, work, unpaywall_lookup, preprint_candidates,
                   author_check, log=print, skip_check=False,
                   note_key="pdf_download_note", author_probe=None):
    """统一补充链：Unpaywall OA → PPR/arXiv 候选 → 同篇校验。

    Args:
        doi, title, work: 文献标识与原文 work dict（authors 用于同篇校验）
        unpaywall_lookup: fn(doi) -> dict|None；dict 需含 is_oa + best_oa_location。
                          None = 查询失败（熔断/超时），按「未知」保守处理→继续 L2。
        preprint_candidates: fn(title) -> list[dict]；每项含 pdf_url + authors。
                             约定：调用方已聚合 biorxiv/medrxiv/arxiv。
        author_check: fn(checks, log_fn) -> dict|None；checks 为
                      [{"title":..., "candidate":{"url":...,"authors":[...]},
                        "authors":[...]}]；返回 {"projects":[{"passed":bool,
                        "url":..., "reason":...}]}，失败返回 None。
                      调用方负责把后端结果适配成此形状（literature/meta 各自薄壳）。
        log: 日志回调
        skip_check: True = 不调用同篇校验服务（离线/无作者场景），任何 L2 候选都不下载。
        note_key: 写入 work 的诊断字段名
        author_probe: fn(work) -> bool；可选，覆盖默认「work.authors 非空」判定。
                      literature 传入归一化姓氏判定（_lastnames_from_authors），
                      与各技能原有「宁可缺漏」口径一致。
    Returns:
        ("oa", url) / ("preprint", url) / None
    """
    # ---- L1: Unpaywall OA 直链（DOI 定位，身份确定）----
    if doi:
        try:
            d = unpaywall_lookup(doi)
        except Exception as e:  # noqa: BLE001
            d = None
            log(f"[supplement] unpaywall 异常: {type(e).__name__}: {e}")
        if isinstance(d, dict) and d.get("is_oa"):
            loc = d.get("best_oa_location") or {}
            u = loc.get("url_for_pdf") or loc.get("pdf_url")
            if u and looks_like_pdf_url(u):
                return ("oa", u)

    # ---- L2 + L3: PPR/arXiv 候选 + 作者级同篇校验 ----
    if not title or skip_check:
        return None
    try:
        cands = preprint_candidates(title) or []
    except Exception as e:  # noqa: BLE001
        log(f"[supplement] 预印本检索异常: {type(e).__name__}: {e}")
        return None
    if not cands:
        return None

    checks = []
    for c in cands:
        cu = c.get("pdf_url") or c.get("url")
        if cu and looks_like_pdf_url(cu):
            checks.append({
                "title": title,
                "candidate": {"url": cu, "authors": c.get("authors") or []},
                "authors": (work or {}).get("authors") or [],
            })
    if not checks:
        return None

    # 宁可缺漏：无原文作者 → 不送校验、不下载任何候选
    has_authors = author_probe(work) if author_probe else bool((work or {}).get("authors"))
    if not has_authors:
        if work is not None:
            work[note_key] = ("preprint candidate(s) found but skipped: missing_author_info "
                              "(author-level check, 宁可缺漏不能弄错)")
        return None

    try:
        final = author_check(checks, log)
    except Exception as e:  # noqa: BLE001
        log(f"[supplement] 同篇校验异常: {type(e).__name__}: {e}")
        final = None
    if not isinstance(final, dict):
        if work is not None:
            work[note_key] = ("preprint candidate(s) found but author check unavailable; skipped")
        return None
    for r in (final.get("projects") or []):
        if r.get("passed"):
            return ("preprint", r.get("url"))
        log(f"[supplement] author-check REJECT ({r.get('reason')}): {r.get('url')}")
    if work is not None:
        work[note_key] = "preprint candidate(s) rejected by author check"
    return None


__all__ = ["looks_like_pdf_url", "find_open_copy"]
