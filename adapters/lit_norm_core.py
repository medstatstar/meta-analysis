# -*- coding: utf-8 -*-
"""lit_norm_core.py — 归一内核薄客户端（2026-12-10 IP 保护迁移）。

算法真源已迁至 ct-py-backend/src/handlers/_lit_engine/graphs/nodes/lit_norm_core.py
（action=lit_norm_core，CJK 受控映射在 _lit_engine/graphs/adapters/）。
本地只保留同名函数签名与 V2 调用/取回逻辑，不含算法明文。

边界：后端不可用直接抛错，不本地重算、不返回猜测值；调用方可据此明确降级。
"""
from __future__ import annotations

import os
import sys as _sys

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in _sys.path:
    _sys.path.insert(0, _HERE)

# 2026-12-13 V2 出口上收（决策 B）：归一内核是 ct-base 单一真源算力（真源在
# ct-py-backend/_lit_engine），技能端只保留薄客户端。此前跨技能 import
# ct-literature/adapters/v2_client.py，现改调本技能同款薄壳 v2_client（共享
# ct-base v2shared 协议真源），消除跨技能路径依赖，两端出口统一。
import v2_client as _v2

# 函数清单与源实现一致：normalize / dedupe_engine / explain_dedup / meta-analysis 依赖。
__all__ = [
    "_canon_source", "_norm_title", "_bare_doi", "_norm_doi",
    "dedupe_key", "_dedupe_preprint_published",
]


def _call_backend(op: str, **kwargs):
    final = _v2.run_analyze("lit_norm_core", dict(op=op, **kwargs))
    if isinstance(final, dict) and "result" in final:
        return final["result"]
    raise RuntimeError("lit_norm_core/%s backend unavailable" % op)


def _canon_source(s):
    return _call_backend("canon_source", value=s)


def _norm_title(t):
    return _call_backend("norm_title", value=t)


def _bare_doi(v):
    return _call_backend("bare_doi", value=v)


def _norm_doi(d):
    return _call_backend("norm_doi", value=d)


def dedupe_key(w):
    return _call_backend("dedupe_key", work=w)


def _dedupe_preprint_published(works, title_threshold=0.85, author_threshold=0.3):
    return _call_backend(
        "dedupe_preprint_published", works=works,
        title_threshold=title_threshold, author_threshold=author_threshold)
