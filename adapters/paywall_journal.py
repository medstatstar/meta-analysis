#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""paywall_journal.py — 付费期刊识别 + 预印本优先快速路径（2026-12-13）。

【ct-base 共享母本 · 2026-12-13 上收】
    母本：ct-base/adapters/paywall_journal.py + paywall_journals.json
    注入副本：ct-literature/adapters/、meta-analysis/adapters/（须逐字一致，
    由 shared_sync_check 守护）。数据文件与 py 同目录，_DATA_PATH 相对自身定位，
    注入后天然成立。

    上收依据（§16.24）：期刊级付费判定是家族共享需求——ct-literature 用它走
    「付费期刊→预印本优先快路径」，meta-analysis 用它做下载前的付费/OA 判定
    （诊断+审计，不跳过其服务端预印本补充链）。此前仅 literature 私有，现单一
    真源按需注入。**本模块只做判定、零下载逻辑**，各技能自行决定如何使用结论。

诉求：常见医学期刊是否付费是确定的，无须逐篇撞付费墙。命中已知付费期刊、
且该篇无任何 OA 信号时，直接跳到预印本检索并入库，跳过慢速出版商路径。

设计红线（保守，宁可不抄近路也不错判）：
  1. **期刊级判定**，不用 publisher 级 DOI 前缀（Elsevier 10.1016 / Nature 10.1038
     等大社多为混合出版，按前缀整段跳过会误伤合法 OA 文章）。仅用期刊专属前缀 +
     期刊名别名。
  2. **OA 覆盖优先**：命中 oa_overrides（MDPI / PLOS / Frontiers / BMC / eLife /
     Nature Communications / JAMA Network Open / preprint 服务器等）→ 永不抄近路。
  3. **OA 信号闸门**：work 带 is_oa / open_access_url / pmcid / _oa_openalex /
     oa_status∈oa 任一信号 → 永不抄近路（这些走原有直链下载，更快也更合法）。
  4. **仅做判定，不下载**：本模块只回答「可否走预印本快速路径」，实际检索/下载/
     入库仍由 pdf_download.PdfDownloader 复用现成通道完成，零重复建设。

零第三方依赖（标准库）；数据文件 adapters/paywall_journals.json。
"""
from __future__ import annotations

import json
import os
import re
import threading
from typing import Any, Dict, List, Optional, Tuple

_DATA_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "paywall_journals.json")
_lock = threading.RLock()
_data: Optional[dict] = None

# OA 状态字段中代表「开放」的取值（OpenAlex / Unpaywall / EuropePMC 口径）
_OA_STATUS_OPEN = frozenset(
    ("oa", "gold", "green", "hybrid", "bronze", "diamond", "open", "full"))

# 期刊名归一化：小写、去标点、合并空白、去常见噪音词
_NOISE = ("the ", "journal of ", "j ", "annals of ", "ann ", "am j ", "american journal of ")
_norm_punct = re.compile(r"[^a-z0-9\u4e00-\u9fff]+")


def _norm_name(s: str) -> str:
    s = (s or "").strip().lower()
    s = s.replace("&", " and ")
    s = _norm_punct.sub(" ", s)
    toks = [t for t in s.split() if t]
    # 保留原始字符串（去噪仅用于别名宽松匹配的兜底，主匹配用全名）
    return " ".join(toks)


def _bare_doi(s: str) -> str:
    s = (s or "").strip().lower()
    for p in ("https://doi.org/", "http://doi.org/", "https://dx.doi.org/",
              "http://dx.doi.org/", "doi.org/", "doi:"):
        if s.startswith(p):
            s = s[len(p):]
            break
    return s.strip().rstrip("/")


def _load() -> dict:
    global _data
    with _lock:
        if _data is not None:
            return _data
        data: dict = {}
        try:
            with open(_DATA_PATH, encoding="utf-8") as f:
                data = json.load(f) or {}
        except Exception:
            data = {}
        # 预编译索引，避免每次全表扫描
        ov = data.get("oa_overrides") or {}
        data["_oa_names"] = set(_norm_name(x) for x in (ov.get("journals") or []))
        data["_oa_prefixes"] = tuple(
            str(x).strip().lower() for x in (ov.get("doi_prefixes") or []) if x)
        names: Dict[str, dict] = {}
        prefixes: List[Tuple[str, dict]] = []
        for entry in (data.get("journals") or []):
            if not isinstance(entry, dict):
                continue
            canon = _norm_name(entry.get("name") or "")
            if canon:
                names.setdefault(canon, entry)
            for alias in (entry.get("aliases") or []):
                a = _norm_name(alias)
                if a:
                    names.setdefault(a, entry)
            for pref in (entry.get("doi_prefixes") or []):
                p = str(pref).strip().lower()
                if p:
                    prefixes.append((p, entry))
        data["_names"] = names
        # 长前缀优先，避免 10.1038/n 抢先命中 10.1038/nm
        data["_prefixes"] = sorted(prefixes, key=lambda t: -len(t[0]))
        _data = data
        return data


def _journal_names(work: Dict[str, Any]) -> List[str]:
    out = []
    for k in ("journal", "publication", "journal_iso", "venue",
              "container_title", "container-title", "source_title"):
        v = work.get(k)
        if isinstance(v, str) and v.strip():
            out.append(v.strip())
        elif isinstance(v, dict):
            for kk in ("title", "name"):
                if isinstance(v.get(kk), str) and v[kk].strip():
                    out.append(v[kk].strip())
    return out


def has_oa_signal(work: Dict[str, Any]) -> bool:
    """work 是否带任何 OA 信号 —— 有则绝不抄近路。"""
    if not isinstance(work, dict):
        return True  # 非 dict 保守视为有信号
    if work.get("is_oa") or work.get("open_access_url") or work.get("pmcid"):
        return True
    if work.get("_oa_openalex"):
        return True
    if str(work.get("oa_status") or work.get("oa_status_v2") or "").lower() in _OA_STATUS_OPEN:
        return True
    if isinstance(work.get("oa_locations"), list) and work.get("oa_locations"):
        return True
    if work.get("preprint"):
        return True
    return False


def classify(work: Dict[str, Any]) -> Dict[str, Any]:
    """判定 work 期刊是否属于已知付费期刊。

    返回 dict：
      {"paywall": bool, "oa_override": bool, "name": str|None,
       "tier": "subscription"|"hybrid"|None, "matched_by": "journal"|"doi"|None,
       "doi": str, "journal": str|None}
    """
    d = _load()
    doi = _bare_doi(work.get("doi") if isinstance(work, dict) else "")
    names = _journal_names(work) if isinstance(work, dict) else []

    result = {"paywall": False, "oa_override": False, "name": None,
              "tier": None, "matched_by": None, "doi": doi,
              "journal": names[0] if names else None}

    # 1) OA 覆盖优先（期刊名 / DOI 前缀）——命中立刻否决快速路径
    for j in names:
        if _norm_name(j) in d.get("_oa_names", set()):
            result["oa_override"] = True
            return result
    for pref in d.get("_oa_prefixes", ()):
        if doi.startswith(pref):
            result["oa_override"] = True
            return result

    # 2) 期刊名别名精确匹配（归一化后整串相等，不做子串，避免 Nature 命中 Nature Medicine）
    for j in names:
        ent = d.get("_names", {}).get(_norm_name(j))
        if ent:
            result.update(paywall=True, name=ent.get("name"),
                          tier=ent.get("tier"), matched_by="journal")
            return result

    # 3) 期刊专属 DOI 前缀（长前缀优先）
    for pref, ent in d.get("_prefixes", ()):
        if doi.startswith(pref):
            result.update(paywall=True, name=ent.get("name"),
                          tier=ent.get("tier"), matched_by="doi")
            return result
    return result


def should_use_preprint_fastpath(work: Dict[str, Any]) -> Tuple[bool, Dict[str, Any]]:
    """是否可对 work 走「付费期刊 → 预印本优先」快速路径。

    全部条件满足才 True：
      · 命中已知付费期刊；
      · 未命中 OA 覆盖；
      · 无任何 OA 信号；
      · 有 DOI 或 title（DOI 用于共享库命中/入库，title 用于预印本检索）。
    """
    info = classify(work)
    if not info.get("paywall") or info.get("oa_override"):
        return False, info
    if has_oa_signal(work):
        info["blocked_by"] = "oa_signal"
        return False, info
    if not isinstance(work, dict):
        return False, info
    if not (info.get("doi") or (work.get("title") or "").strip()):
        info["blocked_by"] = "no_id"
        return False, info
    return True, info


def stats() -> Dict[str, Any]:
    """清单规模统计（供审计 / 文档）。"""
    d = _load()
    return {"version": d.get("version"), "updated": d.get("updated"),
            "paywall_journals": len(d.get("journals") or []),
            "oa_override_journals": len((d.get("oa_overrides") or {}).get("journals") or []),
            "oa_override_prefixes": len((d.get("oa_overrides") or {}).get("doi_prefixes") or [])}


__all__ = ["classify", "has_oa_signal", "should_use_preprint_fastpath", "stats"]
