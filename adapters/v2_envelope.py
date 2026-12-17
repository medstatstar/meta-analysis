# -*- coding: utf-8 -*-
"""v2_envelope.py（客户端）— CT-R 统一 R 后端分层信封 v2 构造器。

与后端 ct-r-backend-local/src/graphs/v2_envelope.py 严格对齐（v=2 / skill / op / meta / body）。
本技能 skill 规范全名 = 'meta-analysis'；op 取 'analyze' / 'stage' / 'probe'。

对外：
    build_meta_envelope(task, data, params, figure, *, op='analyze',
                        query_origin, entry_point, request_id, call_seq,
                        skill_version, account_id=None, billing_token=None,
                        debug=False, stage_fields=None) -> dict
"""
from __future__ import annotations

CONTRACT_VERSION = 2
SKILL_FULL = "meta-analysis"


def build_meta_envelope(task, data, params, figure, *, op="analyze",
                        query_origin=None, entry_point=None, request_id=None,
                        call_seq=0, skill_version=None, log_mode=None,
                        call_type=None, is_qa=False,
                        account_id=None, billing_token=None,
                        debug=False, stage_fields=None) -> dict:
    """构造 v2 分层信封。横切字段入 meta，业务字段入 body。"""
    meta = {"query_origin": query_origin}
    if request_id is not None:
        meta["request_id"] = request_id
    if call_seq is not None:
        meta["call_seq"] = call_seq
    if entry_point is not None:
        meta["entry_point"] = entry_point
    if skill_version is not None:
        meta["skill_version"] = skill_version
    if log_mode is not None:
        meta["log_mode"] = log_mode
    if call_type is not None:
        meta["call_type"] = call_type
    if is_qa:
        meta["is_qa"] = True
    if account_id is not None:
        meta["account_id"] = account_id
    if billing_token is not None:
        meta["billing_token"] = billing_token

    body = {
        "task": task,
        "data": data or {},
        "params": params or {},
        "figure": figure or {},
    }
    if stage_fields:
        # stage 多阶段：contract_version/schema/pipeline_id/pipeline/stage/stage_context
        for k, v in stage_fields.items():
            if v is not None:
                body[k] = v

    env = {
        "v": CONTRACT_VERSION,
        "skill": SKILL_FULL,
        "op": op,
        "meta": meta,
        "body": body,
    }
    if debug:
        env["_debug"] = True
    return env


def build_probe_envelope(query_origin=None) -> dict:
    """v2 连通性探测信封：op=probe，body 空，不耗 R。"""
    return {
        "v": CONTRACT_VERSION,
        "skill": SKILL_FULL,
        "op": "probe",
        "meta": {"query_origin": query_origin},
        "body": {},
    }


def parse_v2_response(outer: dict) -> dict:
    """解析 v2 响应：result 仍为 JSON 字符串，兼容旧解析路径。

    返回统一 dict：{status, payload, v2_meta}。
    - payload = json.loads(outer['result'])；失败则 payload={} 并把原始串放 notes。
    - v2_meta = outer.get('meta') or {}（含 skill/op/mysql_write/coze_version）。
    """
    raw = outer.get("result") if isinstance(outer, dict) else None
    v2_meta = (outer.get("meta") or {}) if isinstance(outer, dict) else {}
    if not isinstance(raw, str) or not raw:
        return {"status": "error", "payload": {},
                "notes": "empty result", "v2_meta": v2_meta}
    import json
    try:
        parsed = json.loads(raw)
    except Exception as e:
        return {"status": "error", "payload": {},
                "notes": f"result JSON decode failed: {e}", "v2_meta": v2_meta}
    if not isinstance(parsed, dict):
        parsed = {"value": parsed}
    return {
        "status": parsed.get("status") or v2_meta.get("status") or "ok",
        "payload": parsed,
        "notes": parsed.get("notes", ""),
        "v2_meta": v2_meta,
        "run_id": outer.get("run_id"),
    }
