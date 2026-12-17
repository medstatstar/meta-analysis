# -*- coding: utf-8 -*-
"""meta-analysis → CT V2 后端 LLM 网关（ct-llm 方言 L）统一客户端。

2026-12-09 家族收口：站点不再持有家族共享 key，也不读 config/llm_key.py 混淆 blob。
所有后台大模型调用统一走本模块：
  · 用户在系统选项填齐 base_url / api_key / model → 直连用户端点（engine=user-llm）；
  · 未配置/不全 → 走 V2 网关 ct-llm（后端 .env 的默认 key，fast/hy4-flash 混元4 Flash，
    engine=v2-default）；
  · 用户端点与 V2 网关都失败 → 明确结构化失败，不伪造内容。

密钥纪律：
  · 用户 key 只在内存态构造、直连时用，不落盘、不进日志/缓存；
  · V2 网关侧密钥由后端进程 env 持有，客户端不接触、不回显（probe 只报 has_key 布尔）。

参考实现：ct-samplesize/workbench/nl_llm.py（v2_chat_detail / 熔断 / origin 口径），
保持同家族契约（§8.6 query_origin、§27 系统选项）。

公开接口：
  chat(messages, *, llm_config=None, temperature=None, timeout=120, max_tokens=None) -> dict
      返回 {ok, content, engine, model, tier, reason, detail}；engine ∈ user-llm/v2-default/none。
  probe(timeout=15) -> dict：只读探测 V2 底座（不计费、不回显 key）。
"""
from __future__ import annotations

import json
import os
import socket
import sys
import time
import urllib.request

# V2 后端端点（与 ctsearch_client / coze_client 同家族口径）
_ENDPOINT_ENV = "CT_PY_BACKEND_ENDPOINT"
_ENDPOINT_DEFAULT = "https://ct.medstatstar.com/backend/py/run"
_TOKEN_ENV = "CT_PY_BEARER_TOKEN"
_SKILL = "ct-llm"

# 进程内熔断：V2 不可达/degraded 后 60s 内不再打后端，避免每请求白等一个往返
_FAIL = {"until": 0.0}
_COOLDOWN_SEC = 60
_ORIGIN_MEM = {"value": ""}
# 强制本地模式（离线调试）：META_LLM_BACKEND=local 时跳过 V2，直接报未配置
_BACKEND_ENV = "META_LLM_BACKEND"


def endpoint() -> str:
    return (os.environ.get(_ENDPOINT_ENV, "") or _ENDPOINT_DEFAULT).strip().rstrip("/")


def _origin() -> str:
    """§8.6 query_origin：本机 hostname 的 sha256 指纹（与 coze_client 同口径）。"""
    if _ORIGIN_MEM["value"]:
        return _ORIGIN_MEM["value"]
    val = ""
    try:
        from coze_client import _compute_query_origin
        val = _compute_query_origin()
    except Exception:  # noqa: BLE001 - 兜底自算
        import hashlib
        host = socket.gethostname() or "unknown"
        val = "sha256:" + hashlib.sha256(host.encode("utf-8", "replace")).hexdigest()
    _ORIGIN_MEM["value"] = val
    return val


def _v2_enabled() -> bool:
    return (os.environ.get(_BACKEND_ENV, "") or "v2").strip().lower() not in (
        "local", "off", "0", "false")


def _payload(messages, temperature, max_tokens, request_id=""):
    body = {"action": "chat", "messages": messages}
    if temperature is not None:
        body["temperature"] = temperature
    if max_tokens is not None:
        body["max_tokens"] = max_tokens
    rid = request_id or ("ctma-nl-" + str(abs(
        hash(json.dumps(messages, ensure_ascii=False))) % 10 ** 16))
    return {
        "v": 2, "skill": _SKILL, "op": "analyze",
        "meta": {"query_origin": _origin(), "request_id": rid,
                 "entry_point": "workbench-meta"},
        "body": body,
    }


def _post(payload, timeout):
    req = urllib.request.Request(
        endpoint(),
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json; charset=utf-8",
                 "User-Agent": "ct-meta-analysis-v2llm/1"},
        method="POST",
    )
    bearer = (os.environ.get(_TOKEN_ENV, "") or "").strip()
    if bearer:
        req.add_header("Authorization", "Bearer %s" % bearer)
    try:
        # 不走系统代理（Windows 残代理坑，与 ct-samplesize 同口径）
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "replace")), ""
    except Exception as e:  # noqa: BLE001
        return None, str(e)[:200]


def v2_chat(messages, *, temperature=None, max_tokens=None, timeout=120):
    """仅走 V2 网关，返回 {ok, content, model, tier, reason, detail}。"""
    if time.time() < _FAIL["until"]:
        return {"ok": False, "content": "", "reason": "cooldown",
                "detail": "上次调用失败，冷却中（%ds）" % _COOLDOWN_SEC}
    if not _v2_enabled():
        return {"ok": False, "content": "", "reason": "local-mode",
                "detail": "META_LLM_BACKEND=local，V2 网关已禁用"}
    data, err = _post(_payload(messages, temperature, max_tokens), timeout)
    if data is None:
        _FAIL["until"] = time.time() + _COOLDOWN_SEC
        return {"ok": False, "content": "", "reason": "unreachable", "detail": err}
    if not isinstance(data, dict):
        _FAIL["until"] = time.time() + _COOLDOWN_SEC
        return {"ok": False, "content": "", "reason": "bad_response",
                "detail": "响应不是 JSON 对象"}
    blk = data.get("data") or {}
    status = str(data.get("status") or "")
    if status != "ok":
        _FAIL["until"] = time.time() + _COOLDOWN_SEC
        return {"ok": False, "content": "",
                "reason": "degraded:" + str(blk.get("reason") or status or "unknown"),
                "detail": str(blk.get("detail") or "")[:300],
                "model": blk.get("model") or "", "tier": blk.get("tier") or ""}
    content = blk.get("content")
    if not (isinstance(content, str) and content.strip()):
        _FAIL["until"] = time.time() + _COOLDOWN_SEC
        return {"ok": False, "content": "", "reason": "empty_content",
                "detail": str(blk.get("detail") or "")[:300],
                "model": blk.get("model") or "", "tier": blk.get("tier") or ""}
    _FAIL["until"] = 0.0
    return {"ok": True, "content": content, "model": blk.get("model") or "",
            "tier": blk.get("tier") or "", "usage": blk.get("usage") or {},
            "elapsed_ms": blk.get("elapsed_ms"), "reason": "", "detail": ""}


def probe(timeout=15):
    """只读探测 V2 底座：tier / model / base_url / has_key（不计费、不回显 key）。"""
    payload = {"v": 2, "skill": _SKILL, "op": "probe",
               "meta": {"query_origin": _origin(), "entry_point": "workbench-meta"},
               "body": {}}
    data, err = _post(payload, timeout)
    if data is None:
        return {"ok": False, "reason": "unreachable", "detail": err}
    blk = data.get("data") or {}
    return {"ok": str(data.get("status") or "") == "ok",
            "tier": blk.get("tier") or "", "model": blk.get("model") or "",
            "base_url": blk.get("base_url") or "", "has_key": bool(blk.get("has_key")),
            "api_format": blk.get("api_format") or ""}


def chat(messages, *, llm_config=None, temperature=None, timeout=120, max_tokens=None):
    """统一入口：用户配置优先直连；未配置走 V2 网关默认混元4 Flash。

    返回 {ok, content, engine, model, tier, reason, detail}：
      engine=user-llm     用户系统选项配置生效；
      engine=v2-default   V2 网关默认档（hy4-flash / 混元4 Flash）；
      engine=none         两条路都失败（reason 给出具体原因）。
    """
    # ① 用户配置优先（§29.13.2「配置即生效」）：在内存构造，直连用户端点
    try:
        import user_llm as _ul
        cfg = _ul.user_override_config(llm_config)
        if cfg:
            text = _ul.call_chat(cfg, messages, temperature=temperature, timeout=timeout)
            if text and str(text).strip():
                return {"ok": True, "content": text, "engine": "user-llm",
                        "model": cfg.get("model") or "", "tier": "", 
                        "reason": "", "detail": ""}
            return {"ok": False, "content": "", "engine": "none",
                    "model": cfg.get("model") or "", "tier": "",
                    "reason": "empty_content",
                    "detail": "用户端点返回空正文；未回落 V2（配置即生效，避免静默换模型）"}
    except Exception as e:  # noqa: BLE001 - 用户配置异常 → 结构化失败，不静默换模型
        return {"ok": False, "content": "", "engine": "none", "model": "", "tier": "",
                "reason": "user_llm_error", "detail": str(e)[:300]}

    # ② 未配置 → V2 网关（后端默认 key，零密钥站点）
    r = v2_chat(messages, temperature=temperature, max_tokens=max_tokens, timeout=timeout)
    r["engine"] = "v2-default" if r.get("ok") else "none"
    return r


__all__ = ["chat", "v2_chat", "probe", "endpoint"]
