#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""search_cache_core.py — 检索结果缓存内核（TTL + 原子写 + 容量淘汰）。

为什么有这个模块（2026-12-10 · §16.24 收口）
============================================
`ct-literature/adapters/search_cache.py`（239 行）与
`meta-analysis/adapters/search_cache.py`（155 行）曾各自实现同一套 load/save
内核——原子写（tmp + os.replace）、TTL 判定、容量淘汰、损坏缓存重建逐字相同，
后者 docstring 甚至自认「参考 ct-literature/adapters/search_cache.py」。
这就是 §16.24 明令禁止的第二套缓存内核。

真正有差异的只有三件事：**缓存键字段**、**环境变量名**、**默认落盘路径**。
故内核上收本模块，两个技能端只保留这三件事的薄适配层。

不变量（与两版逐字等价，禁止「优化」语义）
==========================================
- 只缓存**成功** payload：`error` 非空一律拒写拒读。
- `require_works=True` 时还要求 `works` 非空（meta-analysis 口径；ct-literature
  允许空 works，那是它自己的检索语义，故默认 False）。
- 原子写：同目录 `mkstemp` + `os.replace`，避免并发读到半截 JSON。
- 容量兜底：条目数超 `MAX_ENTRIES` 时先清过期，再按 `cached_at` 淘汰最旧。
- 任何异常静默降级——缓存永不致命，绝不阻断主检索链路。
- 读出的 payload 是深拷贝（json 往返），调用方可放心原地改。
"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
import time

DEFAULT_TTL = 24 * 3600
MAX_ENTRIES = 200

_lock = threading.Lock()

# 纯功能词（无损归一专用）：删除它们不改变检索语义。
# ⚠️ 刻意**不**包含任何实义词（如 "fatty acids" / "adults"）——语义同义判断
# 必须交给 LLM/人，自动合并会让临床检索命中错误缓存、返回错误文献集。
_QUERY_STOPWORDS = frozenset(
    "for in of the and a an on with to by from".split())


def ttl_of(ttl=None, ttl_env: str = "") -> int:
    """生效 TTL：显式参数 > 环境变量 > 默认 24h。非法值回退默认。"""
    if ttl is not None:
        try:
            if int(ttl) > 0:
                return int(ttl)
        except (TypeError, ValueError):
            pass
    if ttl_env:
        try:
            return max(1, int(os.environ.get(ttl_env, "") or DEFAULT_TTL))
        except (TypeError, ValueError):
            return DEFAULT_TTL
    return DEFAULT_TTL


def is_disabled(no_cache_env: str = "") -> bool:
    """环境变量置 1/true/yes/on 时返回 True（本次运行不读不写）。"""
    if not no_cache_env:
        return False
    return os.environ.get(no_cache_env, "").strip().lower() in ("1", "true", "yes", "on")


def normalize_topic(s: str) -> str:
    """保守无损归一：大小写 / Unicode 连字符 / 标点 / 空白 / 纯功能词。

    **不做**词干提取、模糊匹配、语义同义合并（临床数据保真红线）。
    """
    import re
    s = (s or "").strip().lower()
    s = s.replace("－", "-").replace("–", "-").replace("—", "-")
    s = re.sub(r"[^\w\s-]+", " ", s)
    s = re.sub(r"\s*-\s*", " ", s)
    return " ".join(t for t in s.split() if t and t not in _QUERY_STOPWORDS)


def make_key(parts) -> str:
    """由调用方给出的字段列表构造稳定缓存键（JSON 序列化 + sha256 前 24 位）。"""
    raw = json.dumps(list(parts), ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _usable(payload, require_works: bool) -> bool:
    if not isinstance(payload, dict) or payload.get("error"):
        return False
    if require_works and not payload.get("works"):
        return False
    return True


def load(cache_file: str, key: str, ttl=None, *,
         ttl_env: str = "", no_cache_env: str = "",
         require_works: bool = False, schema: str = ""):
    """读缓存。命中且未过期返回 payload 深拷贝；否则 None（停用/损坏/过期/不适用）。"""
    if is_disabled(no_cache_env):
        return None
    try:
        if not cache_file or not os.path.exists(cache_file):
            return None
        with open(cache_file, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return None
        if schema and schema != data.get("schema"):
            return None
        entry = (data.get("entries") or {}).get(key)
        if not isinstance(entry, dict):
            return None
        if time.time() - float(entry.get("cached_at", 0)) > ttl_of(ttl, ttl_env):
            return None
        p = entry.get("payload")
        if not _usable(p, require_works):
            return None
        return json.loads(json.dumps(p, ensure_ascii=False))
    except Exception:  # noqa: BLE001 - 缓存永不致命
        return None


def save(cache_file: str, key: str, payload, ttl=None, *,
         ttl_env: str = "", no_cache_env: str = "",
         require_works: bool = False, schema: str = "") -> bool:
    """写缓存。不适用 payload / 停用 / 写失败一律返回 False（静默）。"""
    if is_disabled(no_cache_env):
        return False
    if not _usable(payload, require_works) or not cache_file:
        return False
    try:
        with _lock:
            data = {"schema": schema, "entries": {}}
            if os.path.exists(cache_file):
                try:
                    with open(cache_file, "r", encoding="utf-8") as f:
                        loaded = json.load(f)
                    if isinstance(loaded, dict) and isinstance(loaded.get("entries"), dict):
                        data = loaded
                        if schema:
                            data.setdefault("schema", schema)
                except Exception:
                    pass  # 损坏缓存 → 重建
            entries = data["entries"]
            if len(entries) >= MAX_ENTRIES:
                now = time.time()
                t = ttl_of(ttl, ttl_env)
                entries = {k: v for k, v in entries.items()
                           if isinstance(v, dict)
                           and now - float(v.get("cached_at", 0)) <= t}
                if len(entries) >= MAX_ENTRIES:
                    keep = sorted(entries.items(),
                                  key=lambda kv: float(kv[1].get("cached_at", 0)),
                                  reverse=True)[:MAX_ENTRIES - 1]
                    entries = dict(keep)
                data["entries"] = entries
            entries[key] = {"cached_at": time.time(), "payload": payload}
            d = os.path.dirname(os.path.abspath(cache_file))
            os.makedirs(d, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=d, suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(data, f, ensure_ascii=False)
                os.replace(tmp, cache_file)
            except Exception:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        return True
    except Exception:  # noqa: BLE001 - 缓存永不致命
        return False


if __name__ == "__main__":
    import sys
    f = os.path.join(tempfile.gettempdir(), "_cache_core_selftest.json")
    if os.path.exists(f):
        os.unlink(f)
    k = make_key(["v1", "openalex", "osimertinib nsclc"])
    pl = {"source": "openalex", "works": [{"title": "t"}], "count": 1}
    assert save(f, k, pl, schema="v1") is True
    assert load(f, k, schema="v1") == pl, "TTL 内应命中"
    assert load(f, "no-such-key", schema="v1") is None, "未知键不命中"
    assert save(f, "k2", {"error": "boom"}, schema="v1") is False, "error payload 不写"
    assert save(f, "k3", {"works": []}, schema="v1") is True, "空 works 默认允许"
    assert save(f, "k3", {"works": []}, schema="v1", require_works=True) is False, \
        "require_works=True 时空 works 拒写"
    assert load(f, k, schema="v2") is None, "schema 不符不命中"
    os.environ["_CORE_TEST_NO_CACHE"] = "1"
    assert load(f, k, no_cache_env="_CORE_TEST_NO_CACHE") is None, "停用后不读"
    assert save(f, k, pl, no_cache_env="_CORE_TEST_NO_CACHE") is False, "停用后不写"
    del os.environ["_CORE_TEST_NO_CACHE"]
    assert load(f, k, schema="v1") == pl, "恢复后命中"
    assert normalize_topic("Statins for Primary Prevention") == \
        normalize_topic("statins primary prevention"), "无损归一应合并写法变体"
    assert normalize_topic("omega-3 depression adults") != \
        normalize_topic("omega-3 fatty acids depression adults"), \
        "语义同义不得自动合并"
    os.unlink(f)
    print("search_cache_core selftest: ALL PASSED")
    sys.exit(0)
