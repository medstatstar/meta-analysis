#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""concept_groups.py — 检索主题「概念组」自动归组与自维护缓存（2026-12-09）。

WHY THIS EXISTS
---------------
Europe PMC / PubMed 检索式把主题串逐词 AND。但中文主题翻译后常把**同一概念的
不同说法**并列成多个词（DHA / fish oil / omega-3），逐词 AND 会要求标题摘要里
同时出现全部说法 → 命中塌缩。实测「DHA 鱼油-抑郁症」字段限定口径：
    逐词 AND 4 词 = 41；+年份 = 9；+SR = 3；+PUB_TYPE 严格 = 1
    概念组 OR（(DHA OR "fish oil") AND depression）= 1234；+SR+年份 = 231；严格 = 41

归组**不能靠人工词表**（新领域必然退化）。本模块做四级自动化：
  L1  LLM 归组      —— 给一句英文主题，让模型按语义分概念组（带硬校验防幻觉）
  L2  命中自适应     —— 在 literature_probe.dedup_probe 里按命中数放宽/收紧（本模块提供策略）
  L3  JSON 自沉淀    —— 每次成功归组写盘，命中直接复用（可复现、零延迟）
  L4  自学习同义对   —— 统计缓存里反复同组的词对，LLM 不可用时作为兜底归组依据

设计约束：零第三方依赖（标准库）；任何异常都不阻断检索（返回 None 由调用方
回退规则归组）；缓存文件原子写 + 进程内锁（dedup_probe 多线程并发）。

缓存位置：优先 `<skill>/config/concept_groups.json`；技能目录不可写时回落
`_local_dir()/concept_groups.json`（与 translate_cache.json 同处）。
"""
import hashlib
import json
import os
import re
import threading
import time

_SCHEMA_VERSION = 2   # 2：泛词不入 OR 组（旧缓存的错误归组自动失效）
_CACHE_NAME = "concept_groups.json"

_ROLES = ("intervention", "condition", "population", "outcome", "other")
# 锚点角色：疾病/人群。L2 放宽时**永不**移除这些组——纯统计剪枝会先删它们
# （删掉 depression 后命中暴涨），检索直接跑偏。这是本模块与「覆盖率 N-1」的分水岭。
ANCHOR_ROLES = ("condition", "population")

_MAX_GROUPS = 4
_MAX_PER_GROUP = 4
_MAX_VARIANTS = 8
_LLM_TIMEOUT = 30

_LOCK = threading.Lock()
_MEM = {}            # 进程内缓存 {cache_key: entry}

_SYS = (
    "You are a medical librarian preparing an English literature search. "
    "You receive ONE English topic string and must split its words into CONCEPT GROUPS.\n"
    "Put words that denote the SAME concept into ONE group: synonyms, abbreviations, "
    "component vs. source (e.g. 'DHA' and 'fish oil'), brand vs. generic name.\n"
    "Different concepts (intervention / condition / population / outcome) go into SEPARATE groups.\n"
    "Hard rules:\n"
    "1. Use ONLY words that appear verbatim in the input. NEVER invent or add terms.\n"
    "2. role MUST be one of: intervention, condition, population, outcome, other.\n"
    "3. 1 to 4 groups; at most 4 variants per group; at most 8 variants in total.\n"
    "4. Every input word must be assigned to exactly one group; do not drop words.\n"
    "5. Output ONLY a JSON object, no prose, no code fences:\n"
    '{"groups":[{"role":"intervention","variants":["DHA","fish oil"]},'
    '{"role":"condition","variants":["depression"]}]}'
)


# ── 路径与读写 ──────────────────────────────────────────────────────────────
def _skill_root():
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _local_dir():
    base = os.environ.get("META_WB_LOCAL_DIR")
    if base:
        return os.path.abspath(base)
    la = (os.environ.get("LOCALAPPDATA") or os.environ.get("TEMP")
          or os.path.expanduser("~"))
    return os.path.join(la, "meta-analysis-wb")


def _cache_paths():
    return [os.path.join(_skill_root(), "config", _CACHE_NAME),
            os.path.join(_local_dir(), _CACHE_NAME)]


def _empty():
    return {"schema": _SCHEMA_VERSION, "entries": {}, "synonym_pairs": {}}


def _load():
    for p in _cache_paths():
        try:
            with open(p, "r", encoding="utf-8") as f:
                d = json.load(f)
            if not isinstance(d, dict) or not isinstance(d.get("entries"), dict):
                continue
            if d.get("schema") != _SCHEMA_VERSION:
                continue      # 旧版归组可能含已知错误（如泛词进 OR 组）→ 整份失效
            d.setdefault("synonym_pairs", {})
            return d
        except Exception:  # noqa: BLE001 - 缺文件/坏 JSON 都当空缓存
            continue
    return _empty()


def _save(d):
    """原子写：先写临时文件再 replace，避免并发读到半截 JSON。"""
    body = json.dumps(d, ensure_ascii=False, indent=1)
    for p in _cache_paths():
        try:
            os.makedirs(os.path.dirname(p), exist_ok=True)
            tmp = p + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(body)
            os.replace(tmp, p)
            return True
        except Exception:  # noqa: BLE001 - 只读目录 → 试下一个位置
            continue
    return False


# ── 工具 ────────────────────────────────────────────────────────────────────
def _norm_key(topic_en):
    t = re.sub(r"\s+", " ", str(topic_en or "").strip().lower())
    return hashlib.sha1(t.encode("utf-8")).hexdigest()


def _words(text):
    """小写词集（连字符视作分隔，与检索拆词口径一致）。"""
    return [w for w in re.split(r"[^0-9a-z]+", str(text or "").lower()) if w]


def _word_set(text):
    return set(_words(text))


def groups_to_lists(groups):
    """统一成 [[v1, v2], [v3]] 形式；容忍 dict 或 list 两种输入。"""
    out = []
    for g in groups or []:
        if isinstance(g, dict):
            vs = g.get("variants") or g.get("terms") or []
        elif isinstance(g, (list, tuple)):
            vs = list(g)
        else:
            vs = [g]
        vs = [str(v).strip() for v in vs if str(v).strip()]
        if vs:
            out.append(vs)
    return out


def roles_of(groups):
    """与 groups_to_lists 对齐的角色列表（无 role 时给 other）。"""
    out = []
    for g in groups or []:
        out.append(str(g.get("role") or "other").lower() if isinstance(g, dict) else "other")
    return out


# ── 校验（防幻觉）────────────────────────────────────────────────────────────
def validate(groups, topic_en):
    """硬校验 LLM 归组结果。不通过返回 None（调用方回退规则归组）。

    规则：1–4 组；每组 1–4 个变体；总变体 ≤8；role 合法；**每个变体的每个词
    都必须能在 topic_en 里找到**（防模型凭空造词）；至少一组含 ≥2 变体
    （全单变体等于没归组，无意义）。
    """
    if not isinstance(groups, list) or not groups:
        return None
    allowed = _word_set(topic_en)
    if not allowed:
        return None
    clean, total = [], 0
    for g in groups[:_MAX_GROUPS]:
        if not isinstance(g, dict):
            return None
        role = str(g.get("role") or "").strip().lower()
        if role not in _ROLES:
            return None
        vs = g.get("variants")
        if not isinstance(vs, list):
            return None
        keep = []
        for v in vs[:_MAX_PER_GROUP]:
            s = str(v or "").strip()
            if not s:
                continue
            ws = _words(s)
            if not ws or any(w not in allowed for w in ws):
                return None          # 出现输入里没有的词 → 判定为幻觉，整份作废
            if s.lower() not in [k.lower() for k in keep]:
                keep.append(s)
        if not keep:
            continue
        total += len(keep)
        clean.append({"role": role, "variants": keep})
    if not clean or total > _MAX_VARIANTS:
        return None
    if not any(len(g["variants"]) > 1 for g in clean):
        return None
    return clean


# ── L1：LLM 归组 ────────────────────────────────────────────────────────────
def _llm_groups(topic_en, timeout=_LLM_TIMEOUT):
    """让模型归组。不可用/超时/输出不合规一律返回 None。"""
    try:
        from topic_translate import _candidates, _call
        from topic_translate import _loads_json_obj
    except Exception:  # noqa: BLE001
        return None, None
    for base, key, model in _candidates():
        try:
            raw = _call(base, key, model, str(topic_en), timeout=timeout,
                        system=_SYS, raw=True)
        except Exception:  # noqa: BLE001 - 逐个候选降级
            continue
        obj = _loads_json_obj(raw)
        ok = validate(obj.get("groups"), topic_en) if obj else None
        if ok:
            return ok, model
    return None, None


# ── L4：自学习同义对 ────────────────────────────────────────────────────────
def _learned_groups(topic_en, cache=None):
    """用历史「反复同组」的词对拼兜底组（LLM 不可用时）。"""
    d = cache if cache is not None else _load()
    pairs = d.get("synonym_pairs") or {}
    allowed = _word_set(topic_en)
    parent = {}

    def find(x):
        while parent.get(x, x) != x:
            parent[x] = parent.get(parent[x], parent[x])
            x = parent[x]
        return x

    hit = False
    for key, meta in pairs.items():
        try:
            a, b = key.split("|", 1)
        except ValueError:
            continue
        wa, wb = _word_set(a), _word_set(b)
        if not wa or not wb or not wa <= allowed or not wb <= allowed:
            continue
        if int((meta or {}).get("count") or 0) < 2:
            continue
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra
        hit = True
    if not hit:
        return None
    buckets = {}
    for k in list(parent):
        buckets.setdefault(find(k), []).append(k)
    groups = [{"role": "other", "variants": sorted(v)} for v in buckets.values() if len(v) > 1]
    return validate(groups, topic_en)


def _record_pairs(gl):
    """把同组变体两两计进 synonym_pairs（只增不改，供 L4 学习）。"""
    out = {}
    for g in gl or []:
        for i in range(len(g)):
            for j in range(i + 1, len(g)):
                a, b = sorted([g[i].lower().strip(), g[j].lower().strip()])
                if a and b and a != b:
                    out["%s|%s" % (a, b)] = 1
    return out


# ── 对外主入口 ──────────────────────────────────────────────────────────────
def ensure_groups(topic_zh=None, topic_en=None, timeout=_LLM_TIMEOUT, use_cache=True):
    """取（或生成）该主题的概念组。

    Returns:
        dict: {"groups":[{role,variants}], "source":"cache|llm|learned", "topic_en":...}
        None: 无法归组（调用方回退到规则词表 / 逐词 AND）
    """
    en = str(topic_en or "").strip()
    if not en:
        return None
    ck = _norm_key(en)
    if use_cache:
        if ck in _MEM:
            return dict(_MEM[ck])
        d = _load()
        hit = (d.get("entries") or {}).get(ck)
        if hit and validate(hit.get("groups"), en):
            entry = {"groups": hit["groups"], "source": "cache",
                     "topic_en": hit.get("topic_en") or en}
            _MEM[ck] = entry
            return dict(entry)

    groups, model = _llm_groups(en, timeout=timeout)
    source = "llm"
    if not groups:
        groups, source = _learned_groups(en), "learned"
    if not groups:
        return None

    entry = {"groups": groups, "source": source, "topic_en": en}
    _MEM[ck] = entry
    try:
        with _LOCK:
            d = _load()
            d.setdefault("entries", {})[ck] = {
                "topic_en": en,
                "topic_zh": (topic_zh or "").strip()[:200],
                "groups": groups,
                "source": source,
                "model": model,
                "ts": int(time.time()),
                "hits": (d.get("entries", {}).get(ck) or {}).get("hits") or {},
            }
            _save(d)
    except Exception:  # noqa: BLE001 - 缓存写失败不影响本次检索
        pass
    return dict(entry)


def record_hits(topic_en, groups, hits, filter_text=None, cache=None):
    """回写本次命中数 + 累计同义对（L3 复盘 + L4 学习）。

    filter_text（可选）：只保留其词集内的变体再统计同义对。传 `_core_topic(topic_en)`
    即可避免把 supplementation / adult / efficacy 这类**已剔除的通用词**当成
    同义词学进 L4（实测会产出 `dha|supplementation` 这种脏对）。
    """
    en = str(topic_en or "").strip()
    if not en or not groups:
        return
    gl = groups_to_lists(groups)
    if filter_text:
        allowed = _word_set(filter_text)
        gl = [[v for v in g if all(w in allowed for w in _words(v))] for g in gl]
        gl = [g for g in gl if g]
    if not gl:
        return
    ck = _norm_key(en)
    try:
        with _LOCK:
            d = cache if cache is not None else _load()
            e = (d.setdefault("entries", {})).setdefault(ck, {"topic_en": en})
            e["topic_en"] = en
            # 只在缓存尚无归组时写入：record_hits 拿到的可能是 L2 放宽后的子集，
            # 覆写会让下次读缓存丢掉被放宽掉的组（归组应始终保留 LLM 原始结果）。
            if not e.get("groups"):
                e["groups"] = groups
            e["last_verified"] = int(time.time())
            if isinstance(hits, dict):
                e["hits"] = {str(k): v for k, v in hits.items() if v is not None}
            pairs = d.setdefault("synonym_pairs", {})
            for k in _record_pairs(gl):
                m = pairs.setdefault(k, {"count": 0})
                m["count"] = int(m.get("count") or 0) + 1
                m["last"] = int(time.time())
            _save(d)
    except Exception:  # noqa: BLE001
        pass


def stats():
    """缓存概况（供回归/自检查看，不参与检索）。"""
    d = _load()
    e = d.get("entries") or {}
    by_src = {}
    for v in e.values():
        s = (v or {}).get("source") or "?"
        by_src[s] = by_src.get(s, 0) + 1
    pairs = d.get("synonym_pairs") or {}
    learned = [k for k, v in pairs.items() if int((v or {}).get("count") or 0) >= 2]
    return {"entries": len(e), "by_source": by_src,
            "pairs": len(pairs), "pairs_learnable": len(learned)}


if __name__ == "__main__":
    import sys
    print(json.dumps(stats(), ensure_ascii=False, indent=1))
    if len(sys.argv) > 1:
        print(json.dumps(ensure_groups(topic_en=sys.argv[1]),
                         ensure_ascii=False, indent=1))
