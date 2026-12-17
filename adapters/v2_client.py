#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""meta-analysis V2 统一后端出站客户端（2026-12-13 V2 检索出口上收）。

唯一云端出口：https://ct.medstatstar.com/backend/py/run
  * op=search  → body:{source, query:{keyword,...}, max_pages}（B 方言）
  * op=analyze → body:{action, data:<payload>, params?:{...}}

协议实现（信封 / 鉴权 / 429 重试 / 端点白名单 / 解包）全部复用 ct-base 注入副本
`v2shared_meta.py`（母本 ct-base/adapters/v2shared.py，全家族单一真源）。
本文件只声明技能差异配置（skill / env / op / timeout）与 B 方言 body 形状，不重写协议。

纪律（ct-base §6.2.1 / §13 / §16.24）：
  - 不拼 V1/Coze 信封、不读 Coze token 作云端检索出口；
  - V2 不可用 → 抛 V2BackendError，由调用方决定降级本地 fetch（fail-closed）；
  - meta 专属：PROSPERO / 注册库 / publisher_pdf 等 V2 未覆盖 source 走 ctsearch_client
    的专用路径，不进本薄壳。
"""
from __future__ import annotations

import json
import os
import sys as _sys
import urllib.error
import urllib.request
from pathlib import Path as _Path

_HERE = _Path(__file__).resolve().parent
if str(_HERE) not in _sys.path:
    _sys.path.insert(0, str(_HERE))

import v2shared_meta as _shared  # noqa: E402

_CLOUD = _shared.CLOUD_ENDPOINT
_SEARCH_CFG = _shared.V2ClientConfig(
    skill="ct-literature", env_name="CT_PY_BACKEND_ENDPOINT",
    backend="python", op="search", timeout=60,
    default_endpoint=_CLOUD,
)
_ANALYZE_CFG = _shared.V2ClientConfig(
    skill="ct-literature", env_name="CT_PY_BACKEND_ENDPOINT",
    backend="python", op="analyze", timeout=120,
    default_endpoint=_CLOUD,
)

V2BackendError = _shared.V2BackendError
CONTRACT_VERSION = _shared.CONTRACT_VERSION
CLOUD_ENDPOINT = _shared.CLOUD_ENDPOINT
CONFIG = _SEARCH_CFG

_SKILL_VERSION_FALLBACK = "2.1.1"


def skill_version() -> str:
    import re
    try:
        head = (_HERE.parent / "SKILL.md").read_text(encoding="utf-8")[:4000]
        m = re.search(r"^version:\s*([0-9][\w.\-]*)", head, re.M)
        if m:
            return m.group(1)
    except OSError:
        pass
    return _SKILL_VERSION_FALLBACK


def endpoint():
    return _shared.endpoint(_SEARCH_CFG)


def _post_body(cfg, action: str, body: dict, timeout_sec=None, entry_point="workbench") -> dict:
    """复用共享层信封/鉴权/解包，仅把 body 换成 B 方言原生形状。"""
    ep = _shared.endpoint(cfg)
    _shared._loopback_only(cfg, ep)
    envelope = _shared._build_envelope(cfg, action, body, skill_version(), None, entry_point)
    envelope["body"] = body
    req = urllib.request.Request(
        ep, data=json.dumps(envelope, ensure_ascii=False).encode("utf-8"),
        headers=_shared._headers(cfg), method="POST")
    wait = cfg.timeout if timeout_sec is None else max(1, int(timeout_sec))
    attempt = 0
    while True:
        try:
            with urllib.request.urlopen(req, timeout=wait) as r:
                payload = json.loads(r.read().decode("utf-8"))
            break
        except urllib.error.HTTPError as e:
            if _shared.is_retryable(e) and attempt < _shared.MAX_RETRIES:
                try:
                    e.read()
                except Exception:
                    pass
                import time as _time
                _time.sleep(_shared.retry_wait(e, attempt))
                attempt += 1
                continue
            detail = ""
            try:
                d = json.loads(e.read().decode("utf-8"))
                detail = str(d.get("error_code") or d.get("error_message") or d.get("error") or "")
            except Exception:
                pass
            raise V2BackendError("v2 backend http %d: %s" % (e.code, detail), detail) from None
        except (urllib.error.URLError, TimeoutError, OSError):
            raise V2BackendError("v2 backend unreachable", "E_UNREACHABLE") from None
    return _shared._unpack_payload(payload)


def run_search(source: str, keyword: str, *, max_results: int = 50,
               strict_keyword: str = "", timeout_sec: float | None = None) -> dict:
    """一次 V2 search 调用，返回后端 data（含 projects/total_count/source）。

    对应原 ctsearch_client._v2_lit_run 的主检索语义，协议层改走共享真源。
    Raises V2BackendError：调用方 fail-closed，不伪造结果。
    """
    query = {"keyword": keyword, "multi_keywords": []}
    if strict_keyword:
        query["strict_keyword"] = strict_keyword
    # meta 沿用历史分页策略：每页 25 条（与原 ctsearch_client._v2_lit_run 一致），
    # 不是 literature 的每页 50。此处是 meta 专属参数化层，不属协议真源。
    max_pages = max(1, min(10, int(max_results or 10) // 25 + 1))
    ep = (os.environ.get("CT_ENTRY_POINT") or "").strip()
    ep = ep if ep in ("skill", "workbench", "api") else "workbench"
    return _post_body(_SEARCH_CFG, "", {"source": source, "query": query,
                                        "max_pages": max_pages}, timeout_sec,
                      entry_point=ep)


def run_analyze(action: str, payload, *, params: dict | None = None,
                timeout_sec: float | None = None) -> dict:
    """一次 V2 analyze 调用（lit_norm_core / 其它 analyze 算子）。"""
    body = {"action": action, "data": payload}
    if params:
        body["params"] = params
    ep = (os.environ.get("CT_ENTRY_POINT") or "").strip()
    ep = ep if ep in ("skill", "workbench", "api") else "workbench"
    return _post_body(_ANALYZE_CFG, action, body, timeout_sec, entry_point=ep)


__all__ = [
    "CONFIG", "V2BackendError", "CLOUD_ENDPOINT", "CONTRACT_VERSION",
    "endpoint", "skill_version", "run_search", "run_analyze",
]
