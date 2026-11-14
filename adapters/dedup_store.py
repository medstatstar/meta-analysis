#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""跨进程短窗结果缓存（meta-analysis 2.33.0）。

背景：`coze_client._DEDUP_CACHE` 是**进程内字典**（源码注释自己写着"跨进程需文件锁，
暂未实现"），而前台每次 `python scripts/run_meta.py` 都是新进程 → 60s 窗口形同虚设。
线上实证：1404 个分析调用里 167 组是同一份数据 + 完全相同参数的纯重跑，最大一组
26 次。本模块把缓存落到技能目录，命中即复用上次结果、**不再 POST**，把这类调用降到 0。

安全与边界：
  · 只存 JSON 结果（含 figures SVG / S3 签名 URL），TTL 默认 60s（与 S3 URL 有效期
    相比很短，避免复用已过期的预签名链接）；
  · 单条 / 全文件都有字符上限，超限跳过，绝不把磁盘撑爆；
  · 原子 replace 写入，跨进程并发最坏情况是丢一次缓存（不影响正确性）；
  · 任何读写异常静默退化，绝不阻断主流程。
"""
from __future__ import annotations

import json
import os
import threading
import time
from typing import Any, Dict, Optional

_SKILL_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CACHE_PATH = os.path.join(_SKILL_DIR, "config", ".meta_dedup_cache.json")
MAX_ENTRIES = 32
MAX_ITEM_CHARS = 800_000      # 单条结果（含多张 SVG）上限
MAX_FILE_CHARS = 8_000_000    # 整个缓存文件上限
_LOCK = threading.Lock()


def _read() -> Dict[str, Any]:
    try:
        with open(CACHE_PATH, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:  # noqa: BLE001 - 不存在/损坏/权限 → 空缓存
        return {}


def _write(d: Dict[str, Any]) -> None:
    try:
        os.makedirs(os.path.dirname(CACHE_PATH), exist_ok=True)
        tmp = CACHE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
        os.replace(tmp, CACHE_PATH)
    except Exception:  # noqa: BLE001 - 只读技能目录时静默退化为进程内缓存
        pass


def get(fp: str, ttl: float) -> Optional[dict]:
    """窗口内命中返回深拷贝，否则 None（并顺手清理过期项）。"""
    if ttl <= 0:
        return None
    with _LOCK:
        d = _read()
        item = d.get(fp)
        if not isinstance(item, dict):
            return None
        ts = item.get("ts") or 0
        if time.time() - ts > ttl:
            d.pop(fp, None)
            _write(d)
            return None
        result = item.get("result")
        return json.loads(json.dumps(result, ensure_ascii=False)) if isinstance(result, dict) else None


def put(fp: str, result: dict, ttl: float) -> None:
    """写入一条成功结果；失败/超限/关闭时静默跳过。"""
    if ttl <= 0 or not isinstance(result, dict):
        return
    try:
        blob = json.dumps(result, ensure_ascii=False)
    except (TypeError, ValueError):
        return
    if len(blob) > MAX_ITEM_CHARS:
        return
    with _LOCK:
        d = _read()
        now = time.time()
        # 清理过期 + LRU 裁剪
        d = {k: v for k, v in d.items()
             if isinstance(v, dict) and now - (v.get("ts") or 0) <= ttl}
        d[fp] = {"ts": now, "result": json.loads(blob)}
        if len(d) > MAX_ENTRIES:
            oldest = sorted(d.items(), key=lambda kv: kv[1].get("ts") or 0)[:len(d) - MAX_ENTRIES]
            for k, _ in oldest:
                d.pop(k, None)
        if len(json.dumps(d, ensure_ascii=False)) > MAX_FILE_CHARS:
            return
        _write(d)


def clear() -> None:
    with _LOCK:
        _write({})


__all__ = ["get", "put", "clear", "CACHE_PATH"]
