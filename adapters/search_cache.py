#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""search_cache.py — meta-analysis 检索结果本地长期缓存（source+query 维度，24h TTL）

2026-12-10 · §16.24 内核上收：load/save 的原子写、TTL 判定、容量淘汰、损坏重建
统一由 `search_cache_core`（ct-base 单一真源，注入本技能 `scripts/`）提供。
本文件只保留**真正属于本技能的策略**：缓存键字段、环境变量名、默认落盘路径、
以及「空 works 不缓存」这条本技能独有的口径（`require_works=True`）。

WHY / 设计动机：
  meta-analysis 的 search_literature() 走 ct-search.coze.site 端点，每次出站
  耗云端配额。选题阶段同一 topic 会反复跑探针（调参 / 重渲报告 / 候选方向对比），
  短期去重（_dedup_*，300s 窗口）只防 burst 重试，跨运行不生效。本模块按
  (source, keyword, year_from, year_to, max_results) 联合键持久化成功结果，
  TTL 内直接复用（默认 24h），省 Coze 配额 + 提速。

行为约定：
  - 只缓存「无 error 字段 + works 非空」的 payload；失败/空结果一律不缓存
    （与 ct-literature 口径的差异就在此：那边允许空 works，这边不允许）。
  - TTL 默认 24h；环境变量 META_CACHE_TTL（秒）或 CLI --cache-ttl 可覆盖；
    环境变量 META_NO_CACHE=1 整体停用。
  - 跨进程安全：落盘用 tmp + os.replace，读每次重读文件。
  - 容量兜底：条目数超 _MAX_ENTRIES 时先清过期、再按 cached_at 淘汰最旧。
  - 与 _dedup_* 互补：_dedup 防 300s 内 burst 重试（内存+磁盘），本模块防
    跨运行重复检索（磁盘，24h）。两层可叠加，_dedup 命中时不触盘。
"""
import os
import sys

# 内核（ct-base 单一真源）：发布态为注入副本（../scripts），开发态直连 ct-base 真源。
_HERE = os.path.dirname(os.path.abspath(__file__))
for _d in (os.path.join(_HERE, "..", "scripts"),
           os.path.join(_HERE, "..", "..", "ct-base", "scripts")):
    if os.path.isdir(_d) and _d not in sys.path:
        sys.path.insert(0, _d)
import search_cache_core as _core  # noqa: E402

DEFAULT_TTL = _core.DEFAULT_TTL
_SCHEMA = "v1"
_MAX_ENTRIES = _core.MAX_ENTRIES

_TTL_ENV = "META_CACHE_TTL"
_NO_CACHE_ENV = "META_NO_CACHE"

_DEFAULT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".search_cache")
CACHE_DIR = os.environ.get("META_CACHE_DIR", _DEFAULT_DIR)
CACHE_FILE = os.path.join(CACHE_DIR, "entries.json")


def _ttl(ttl=None):
    """生效 TTL：显式参数 > 环境变量 META_CACHE_TTL > 默认 24h。"""
    return _core.ttl_of(ttl, _TTL_ENV)


def disabled():
    return _core.is_disabled(_NO_CACHE_ENV)


def cache_key(source, keyword, year_from=None, year_to=None, max_results=50):
    return _core.make_key([
        _SCHEMA,
        str(source or ""),
        str(keyword or "").strip().lower(),
        "" if year_from is None else str(year_from),
        "" if year_to is None else str(year_to),
        int(max_results or 0),
    ])


def load(cache_file=None, key=None, ttl=None):
    """读缓存。命中且未过期返回 payload 深拷贝；否则 None。空 works 视为未命中。"""
    return _core.load(cache_file or CACHE_FILE, key, ttl, ttl_env=_TTL_ENV,
                      no_cache_env=_NO_CACHE_ENV, require_works=True, schema=_SCHEMA)


def save(cache_file=None, key=None, payload=None):
    """写缓存。error payload / 空 works / 停用 一律拒写；写失败静默。"""
    return _core.save(cache_file or CACHE_FILE, key, payload, ttl_env=_TTL_ENV,
                      no_cache_env=_NO_CACHE_ENV, require_works=True, schema=_SCHEMA)


if __name__ == "__main__":
    import tempfile
    _f = os.path.join(tempfile.gettempdir(), "_meta_cache_selftest.json")
    for p in (_f,):
        if os.path.exists(p):
            os.unlink(p)
    k = cache_key("europepmc", "PD-1 NSCLC", year_from=2020, max_results=10)
    payload = {"source": "europepmc", "works": [{"title": "t"}], "count": 1, "error": None}
    assert save(_f, k, payload) is True
    assert load(_f, k) == payload, "TTL 内应命中"
    assert load(_f, "no-such-key") is None, "未知键不命中"
    assert save(_f, "k2", {"error": "boom"}) is False, "error payload 不写"
    assert save(_f, "k3", {"works": []}) is False, "空 works 不写"
    os.environ["META_NO_CACHE"] = "1"
    assert load(_f, k) is None, "停用后不读"
    assert save(_f, k, payload) is False, "停用后不写"
    os.environ["META_NO_CACHE"] = "0"
    assert load(_f, k) == payload, "恢复后命中"
    os.unlink(_f)
    print("search_cache selftest: ALL PASSED")
