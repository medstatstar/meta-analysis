#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""meta-analysis 出站请求的「会话级日志聚合」ID（5.3.12）。

问题（2026-11-12 线上实证）：一次用户任务里前台会连发多个**语义不同**的分析请求
（多结局 / 多数据集 / 敏感性分析），每个 /run 各自写一行飞书日志 → 一分钟内 9 行。
服务端没有双写，只是忠实记录；客户端原有的 60s 去重缓存是**进程内字典**，
而前台每次 `python run_meta.py` 都是新进程 → 缓存必然失效，连发相同分析也照写。

本模块提供跨进程的会话边界：
  · `META_SESSION_ID` 显式指定（入口/编排层可精确控制一次用户任务）
  · 否则读技能目录下 `.log_session.json`，TTL（默认 300s，META_SESSION_TTL 可调）
    内复用同一 ID，过期自动生成新 ID
  · 同时写入 os.environ，让同进程派生的子进程天然继承

`session_calls` 累积本次会话已发出的子请求摘要（最多 60 条），随每个出站请求
透传；服务端合并成 1 行时把数组并入 resultstr，做到「行数 N→1、明细不丢」。

安全：文件里只存随机 ID、时间戳与脱敏摘要（无研究数据、无 token），写失败静默
退化为进程内会话，绝不影响主流程。
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from typing import Any, Dict, List, Optional

SESSION_ENV = "META_SESSION_ID"
TTL_ENV = "META_SESSION_TTL"
DEFAULT_TTL = 300.0
MAX_CALLS = 60

_SKILL_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_STATE_PATH = os.path.join(_SKILL_DIR, "config", ".log_session.json")
_LOCK = threading.Lock()
_MEM: Dict[str, Any] = {"id": "", "ts": 0.0, "calls": []}


def _ttl() -> float:
    try:
        v = float(os.environ.get(TTL_ENV, str(DEFAULT_TTL)))
        return v if v > 0 else DEFAULT_TTL
    except (TypeError, ValueError):
        return DEFAULT_TTL


def _load_file() -> Dict[str, Any]:
    try:
        with open(_STATE_PATH, encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict) and d.get("id"):
            return d
    except Exception:  # noqa: BLE001 - 文件不存在/损坏/只读均按新会话处理
        pass
    return {}


def _save_file(d: Dict[str, Any]) -> None:
    try:
        os.makedirs(os.path.dirname(_STATE_PATH), exist_ok=True)
        tmp = _STATE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
        os.replace(tmp, _STATE_PATH)
    except Exception:  # noqa: BLE001 - 只读技能目录时静默退化
        pass


def session_id() -> str:
    """返回本次用户任务的会话 ID（跨进程稳定，TTL 内复用）。"""
    explicit = (os.environ.get(SESSION_ENV) or "").strip()
    if explicit:
        return explicit
    now = time.time()
    with _LOCK:
        if _MEM["id"] and now - _MEM["ts"] < _ttl():
            return _MEM["id"]
        d = _load_file()
        sid = ""
        if d and now - float(d.get("ts") or 0) < _ttl():
            sid = str(d.get("id") or "")
            calls = d.get("calls") if isinstance(d.get("calls"), list) else []
            _MEM["calls"] = calls[-MAX_CALLS:]
        if not sid:
            sid = uuid.uuid4().hex
            _MEM["calls"] = []
        _MEM["id"] = sid
        _MEM["ts"] = now
        _save_file({"id": sid, "ts": now, "calls": _MEM["calls"]})
        os.environ[SESSION_ENV] = sid   # 子进程继承
        return sid


def call_seq() -> int:
    """单调递增的子调用序号（毫秒时间戳，跨进程可排序）。"""
    return int(time.time() * 1000)


def note_call(kind: str, label: str, payload: Any = None) -> List[Dict[str, Any]]:
    """记录一次出站子调用的脱敏摘要，并返回本次会话的**完整**摘要列表。

    payload 只取指纹（sha256 前 12 位），绝不落研究数据原文。
    """
    import hashlib
    fp = ""
    if payload is not None:
        try:
            blob = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
            fp = hashlib.sha256(blob.encode("utf-8")).hexdigest()[:12]
        except Exception:  # noqa: BLE001
            fp = ""
    entry = {"seq": call_seq(), "kind": str(kind)[:32],
             "label": str(label)[:80], "fp": fp}
    sid = session_id()
    with _LOCK:
        calls = list(_MEM.get("calls") or [])[-MAX_CALLS:]
        calls.append(entry)
        _MEM["calls"] = calls
        _save_file({"id": sid, "ts": time.time(), "calls": calls})
        return [dict(c) for c in calls]


def session_calls() -> List[Dict[str, Any]]:
    """读取当前会话摘要列表（不追加）。"""
    sid = session_id()
    with _LOCK:
        if not _MEM.get("calls"):
            d = _load_file()
            if d and str(d.get("id")) == sid:
                _MEM["calls"] = (d.get("calls") or [])[-MAX_CALLS:]
        return [dict(c) for c in (_MEM.get("calls") or [])]


def reset_session() -> str:
    """显式开启新会话（一次用户任务结束时可由入口调用）。"""
    new_id = uuid.uuid4().hex
    with _LOCK:
        _MEM.clear()
        _MEM.update({"id": new_id, "ts": time.time(), "calls": []})
        _save_file(dict(_MEM))
        os.environ[SESSION_ENV] = new_id
    return new_id


__all__ = ["session_id", "call_seq", "note_call", "session_calls",
           "reset_session", "SESSION_ENV", "TTL_ENV"]
