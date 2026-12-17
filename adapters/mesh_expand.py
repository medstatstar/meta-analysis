#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""MeSH 同义词自动扩展（字段限定检索的召回补偿）。

背景（2026-11-19）：检索改 TITLE/ABSTRACT/KEYWORDS 字段限定后，缩写词会漏检——
实测 SGLT2i 的 EPMC Cochrane 层 28→0，因目标综述标题写全称
`sodium-glucose co-transporter protein 2`、缩写 SGLT2 只在全文里。
用户裁定：优先 MeSH API 自动扩展，查不到再人工运维。

策略（逐级回退，全部带缓存）：
  1. 离线词表（后端 MeSH 术语索引 `kw_localize.load_lexicon("mesh")`）——
     命中即返回等价 entry_terms，零网络、最快；但该表非完整 MeSH。
  2. NLM MeSH Lookup API（https://id.nlm.nih.gov/mesh/lookup/descriptor）——
     精确 label 查询，返回规范 descriptor label + 部分 entry term。
  3. 缩写兜底：若 label 查不到，按「核心词前缀 + 空格」再查一次
     （SGLT2 → sodium-glucose 片段 → Sodium-Glucose Transporter 2）。
  4. 全失败 → 返回原词（不阻断检索，仅少一层扩展）。

设计约束：
  - 零第三方依赖（仅标准库）。
  - 进程内缓存 + 磁盘缓存（与 topic_translate 同目录的 mesh_cache.json），
    避免每次检索都打 API（NLM 无限流但重复请求浪费）。
  - 每个词最多扩展 3 个同义词，防止检索式爆炸。
  - 全部失败静默降级，绝不抛异常中断选题流程。
"""
import hashlib
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

_LOOKUP = "https://id.nlm.nih.gov/mesh/lookup/descriptor"
_MAX_SYNS = 3
_TIMEOUT = 12
# 2026-11-19 实测：MeSH Lookup 的 match=contains 会返回大量噪声同义词
# （chronic → "Acute-On-Chronic Liver Failure"、disease → "Abducens Nerve Diseases"），
# 污染检索式；改用 match=exact。但 exact 对缩写无能为力（SGLT2 精确查不到），
# 故对高频缩写补一张人工映射表（用户裁定：MeSH 做不到时人工运维兜底）。
_MANUAL_ABBREV = {
    "sglt2": ["sodium-glucose co-transporter 2", "sodium-glucose transporter 2",
              "sodium glucose cotransporter 2"],
    "nsclc": ["non-small cell lung cancer", "non-small-cell lung carcinoma"],
    "ckd": ["chronic kidney disease"],
    "hcc": ["hepatocellular carcinoma", "liver cancer"],
    "t2dm": ["type 2 diabetes mellitus", "type 2 diabetes"],
    "copd": ["chronic obstructive pulmonary disease"],
    "mace": ["major adverse cardiovascular events"],
}
_MEM = {}                      # {word_lower: [synonyms]}
_CACHE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "..", "config", "mesh_cache.json")
_TABLE_MEM = None
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _load_table():
    """加载离线 MeSH 词表（精选词），返回 {lower_term: [synonyms]}。

    2026-12-10 · R15.1 词典上收：数据源改为后端
    `kw_localize.load_lexicon("mesh")`，技能端不再携带
    `references/mesh_terms_mapping.json` 明文。后端不可用 → 空表，
    第 3 级兜底自动退化为「原词」，检索仍可用（本模块第 1/2 级不依赖词表）。
    """
    global _TABLE_MEM
    if _TABLE_MEM is not None:
        return _TABLE_MEM
    out = {}
    try:
        _scripts = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts")
        if _scripts not in sys.path:
            sys.path.insert(0, _scripts)
        import kw_localize as _kwl
        d = _kwl.load_lexicon("mesh")
        terms = (d or {}).get("terms") or {}
        for mesh_name, meta in terms.items():
            ents = [str(x) for x in (meta.get("entry_terms") or [])]
            syns = [mesh_name] + ents
            for s in syns:
                out.setdefault(s.lower(), [])
                for t in syns:
                    if t.lower() != s.lower() and t not in out[s.lower()]:
                        out[s.lower()].append(t)
    except Exception:  # noqa: BLE001 - 词表不可得 → 空表降级，不阻断检索
        pass
    _TABLE_MEM = out
    return out


def _load_disk_cache():
    try:
        return json.load(open(_CACHE_FILE, encoding="utf-8"))
    except Exception:
        return {}


def _save_disk_cache(cache):
    try:
        os.makedirs(os.path.dirname(_CACHE_FILE), exist_ok=True)
        json.dump(cache, open(_CACHE_FILE, "w", encoding="utf-8"), ensure_ascii=False)
    except Exception:
        pass


def _lookup(label):
    """查 NLM Lookup API，返回 descriptor label 列表（最多 _MAX_SYNS 个）。"""
    # exact 精确匹配（contains 实测返回大量噪声同义词，见 _MANUAL_ABBREV 注释）
    url = _LOOKUP + "?" + urllib.parse.urlencode(
        {"label": label, "match": "exact", "limit": 10})
    try:
        with _OPENER.open(url, timeout=_TIMEOUT) as r:
            items = json.loads(r.read().decode("utf-8", "replace"))
        out = []
        for it in items if isinstance(items, list) else []:
            lab = str(it.get("label") or "").strip()
            if lab and lab.lower() != label.lower() and lab not in out:
                out.append(lab)
            if len(out) >= _MAX_SYNS:
                break
        return out
    except Exception:
        return []


def _expand_one(word):
    """扩展单个词，返回 [同义词]（不含原词）。查不到返回 []。"""
    w = word.strip().strip('"')
    low = w.lower()
    if low in _MEM:
        return _MEM[low]
    # 2026-11-19 用户裁定：MeSH API 优先级**高于**离线词表
    # （离线表仅 33 条精选词，API 覆盖完整 MeSH）。
    # 顺序：① 人工缩写（API 对缩写无能为力）→ ② MeSH API → ③ 离线词表 → ④ 原词。
    # 1) 人工缩写映射（SGLT2 在 MeSH exact/contains 都查不到，必须人工兜底）
    syns = list(_MANUAL_ABBREV.get(low, []))[:_MAX_SYNS]
    # 2) NLM MeSH Lookup API（exact 精确匹配，优先于离线词表）
    #    exact 仍可能返回「不同疾病」而非同义词（headache → Cluster Headache），
    #    故只采纳与原词**词形一致**的结果（大小写/空格/连字符/单复数差异）。
    if not syns:
        raw = _lookup(w)
        base = re.sub(r"[^a-z0-9]", "", low)
        syns = [s for s in raw
                if re.sub(r"[^a-z0-9]", "", s.lower()) == base
                or re.sub(r"[^a-z0-9]", "", s.lower()) == base + "s"]
    # 3) 离线词表（33 条精选词，API 查不到时兜底，零网络）
    if not syns:
        syns = list(_load_table().get(low, []))[:_MAX_SYNS]
    syns = syns[:_MAX_SYNS]
    _MEM[low] = syns
    if syns:
        cache = _load_disk_cache()
        cache[low] = syns
        _save_disk_cache(cache)
    return syns


def expand_query(words, enabled=True):
    """把核心词列表扩展成「原词 + MeSH 同义词」的词组列表。

    Args:
        words: list[str]，每个是已清洗的核心词（可能带引号）。
        enabled: False 时不做扩展（保留原词），供降级/测试用。
    Returns:
        list[str]，长度 >= len(words)；每个元素是字符串（原词或
        `(原词 OR syn1 OR syn2)` 的 OR 组），供上层拼字段限定表达式。
    """
    out = []
    for w in words:
        if not enabled:
            out.append(w)
            continue
        plain = w.strip().strip('"')
        low = plain.lower()
        # 磁盘缓存预检（进程内没有时）
        if low not in _MEM:
            hit = _load_disk_cache().get(low)
            if isinstance(hit, list):
                _MEM[low] = hit
        syns = _expand_one(w)
        if syns:
            # 带引号词（连字符）扩展时也保留引号
            parts = [w] + ['"%s"' % s if " " in s or "-" in s else s for s in syns]
            out.append("(" + " OR ".join(parts) + ")")
        else:
            out.append(w)
    return out


if __name__ == "__main__":
    import sys
    for w in sys.argv[1:] or ["SGLT2", "ibuprofen", "tension-type", "headache"]:
        print("%-22s -> %s" % (w, expand_query([w])))
