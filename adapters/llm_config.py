#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ct-base · 后台大模型配置解析器（V2 后端 env 唯一真相源 · 2026-12-07）
=====================================================================
发布为应用的工作台若需调用后台 LLM，**禁止在代码/配置里写死模型名**。
统一通过本模块取配置：

    from llm_config import resolve_llm_config, resolve_chat_url
    llm = resolve_llm_config(cfg, skill="ct-samplesize")  # 默认快速档；全面档传 tier="comprehensive"
    api_key = load_llm_key(env_name=llm["apiKeyEnv"], key_path=llm.get("apiKeyFile"))
    req = urllib.request.Request(resolve_chat_url(llm["baseUrl"]), ...
                                 json.dumps({"model": llm["model"], ...}))

双档位模型（2026-11-24 起）：
  · 快速档 fast（默认）：Hy4 Flash（hy4-flash / tokenhub.tencentmaas.com，OpenAI 兼容）
  · 全面档 comprehensive（显式切换）：LongCat-2.5（api.longcat.chat）
**默认一律快速档**；代码里不因调用失败自动换档。只有「明确指明」才切全面档：
  ① 调用 `resolve_llm_config(..., tier="comprehensive")`（或 "fast"）
  ② env `CT_LLM_TIER=comprehensive`（后端部署根 `.env`，支持热重载）
  ③ env `CT_LLM_TIER@<skill>=comprehensive` —— 单技能覆盖，只影响该技能（等价旧表 `@<skill>` 语义）
  ④ 配置显式写 `model=LongCat-2.5` / `model=hy4-flash` 时自动识别对应档位
返回 dict 含 `tier` 字段与所选档位的 model/baseUrl/apiKeyEnv，**不再内嵌 fallback**。

取值优先级（高 → 低，逐键覆盖，不是整块替换）：
  1. 显式 `tier` 参数
  2. 进程 env —— `CT_LLM_*@<skill>`（技能级）> `CT_LLM_*`（全局）；运维在 `<ct-py-backend 部署根>/.env`
     配置，`settings.maybe_reload()` 按 mtime 热重载，改完保存即生效
  3. workbench.config.json 的 backend.llm —— 打包快照（离线兜底）
  4. 本模块内置快速档兜底 —— 最后防线

历史（2026-12-16 收口，勿回退）：
  · 飞书共享 configtbl 已于 2026-12-07 退役，本模块不再内置任何默认端点；
    旧端点即便可用也不再保留，避免与 V2 后端端点混淆。
  · 唯一真相源是服务端 env（含 `@<skill>` 覆盖）；`use_table` 默认 False，
    仅在调用方显式传 endpoint / 设置 CT_LLM_CONFIG_ENDPOINT 时才兼容读表。

注意：env 有值时以 env 为准。要让快速档生效，运维须在 `.env` 写
CT_LLM_TIER=fast（+ CT_LLM_MODEL=hy4-flash、CT_LLM_BASE_URL=https://tokenhub.tencentmaas.com/v1、
CT_LLM_API_KEY_ENV=HY4_API_KEY），否则可能仍走打包快照的旧值。

设计红线：
  · 密钥永不进表、永不进本模块；仍由 llm_loader.load_llm_key() 按 env > 混淆 .py 读取。
  · 端点不可达 / 超时 / 旧 schema / 脏值 → 一律降级，**绝不阻断主流程**。
  · 绝不把 token、完整响应体或任何凭据写进日志/异常。
  · 零第三方依赖（仅标准库）；与家族「发布包零外部依赖」一致。
  · 端点尚未部署 configtbl 补丁时返回 schema="searchlog" + 空 key/value，
    本模块识别为失败并走快照，功能不中断（但不会动态更新）。
  · **本模块是「系统默认」LLM 配置层**：用户若在系统选项页提供自定义配置
    （§29.13 / §29.13.2 的 wb.<skill>.llmConfig），其优先级**高于**本层——
    由路由层 `adapters/user_llm.py::user_override_config()` 判定（用户合法配置优先，否则回落本层）。

契约详见 ct-base/references/coze_io_contract.md §7；规范见 workbench_ui.md §12。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import socket
import threading
import time
import urllib.error
import urllib.request

__all__ = ["resolve_llm_config", "resolve_chat_url", "get_llm_profile",
           "resolve_key_path", "clear_cache", "last_status",
           "CONFIG_TABLE_ID", "LLM_TIERS",
           "REASONING_POLICY_VERSION", "CUSTOM_MODEL_REASONING_BUDGET",
           "REASONING_ALLOW_ENV", "reasoning_params", "is_default_model",
           "allow_reasoning_enabled"]

logger = logging.getLogger("ct-base.llm_config")

# ── 配置表（已退役；仅在显式指定端点时兼容读取，无内置默认端点）──
CONFIG_TABLE_ID = "tbldL4vpgE1xj3P4"
CONFIG_KEY_PREFIX = "CT_LLM_"
DEFAULT_TTL_SEC = 86400        # 成功缓存 24 小时（首次读取后每 24h 回源一次，避免频繁读表）
FAIL_TTL_SEC = 60              # 失败负面缓存 1 分钟，避免每次 LLM 调用都打端点
DEFAULT_HTTP_TIMEOUT_SEC = 3.0

# ── 双档位配置（2026-11-24 起；默认快速档，全面档仅显式切换，不做失败换档）──
# baseUrl 带 /v1（OpenAI SDK 约定）；调用方拼 /chat/completions 时用 resolve_chat_url() 避免重复 /v1。
_TIER_FAST = "fast"
_TIER_COMPREHENSIVE = "comprehensive"
_TIER_ALIASES = {
    "fast": _TIER_FAST, "flash": _TIER_FAST, "hy4": _TIER_FAST, "quick": _TIER_FAST,
    "comprehensive": _TIER_COMPREHENSIVE, "full": _TIER_COMPREHENSIVE,
    "longcat": _TIER_COMPREHENSIVE, "thorough": _TIER_COMPREHENSIVE,
}
LLM_TIERS = (_TIER_FAST, _TIER_COMPREHENSIVE)

# 两档完整配置：档位决定 model + baseUrl + apiKeyEnv + 预算/超时，避免只换 model 造成凭据错配。
_PROFILES = {
    _TIER_FAST: {
        "provider": "hy4",
        "baseUrl": "https://tokenhub.tencentmaas.com/v1",
        "model": "hy4-flash",
        "apiKeyEnv": "HY4_API_KEY",
        "apiKeyFile": "config/llm_key.py",
        "maxTokens": 4096,
        "timeoutSec": 60,
    },
    _TIER_COMPREHENSIVE: {
        "provider": "longcat",
        "baseUrl": "https://api.longcat.chat/openai",
        "model": "LongCat-2.5",
        "apiKeyEnv": "LONGCAT_API_KEY",
        "apiKeyFile": "config/llm_key.py",
        "maxTokens": 2048,
        "timeoutSec": 45,
    },
}
_FALLBACK = _PROFILES[_TIER_FAST]  # 兼容旧引用；新代码请用 get_llm_profile()

# ── 2026-12-01 家族统一准则：推理默认关闭（reasoning policy）─────────────
# 用户裁定：CT 系列所有技能调用大模型时，默认提供的模型（hy4-flash / LongCat-2.5）
# 一律关闭推理；仅当用户显式允许推理时，也只能开最低一档，以保运行速度。
# 自定义模型（用户自带端点）可能自带推理能力，为其预留 1M token 推理预算，
# 避免推理吃光输出预算导致正文为空（hy4-flash 曾实测 reasoning 占满 16384）。
REASONING_POLICY_VERSION = "reasoning-policy-2026-12-01"
CUSTOM_MODEL_REASONING_BUDGET = 1_000_000     # 自定义模型推理预算备用（1M）
REASONING_ALLOW_ENV = "CT_LLM_ALLOW_REASONING"  # env / 系统选项页开关键


def reasoning_params(model: str = "", allow_reasoning: bool = False,
                     is_custom: bool = False) -> dict:
    """按统一准则返回应注入请求体的推理控制参数（OpenAI 兼容风格）。

    准则（用户 2026-12-01 裁定）：
      · 默认（allow_reasoning=False）：一律关推理 → {"type": "disabled"}；
        实测 hy4-flash 有效（reasoning_tokens=0），LongCat 同类 OpenAI 兼容参数。
      · 显式允许（True）：推理**仅开最低档** → {"type": "enabled"} + reasoning_effort="low"。
      · 仅注入 OpenAI 风格参数；Anthropic 原生格式由调用层自行适配（见 user_llm）。
    返回 {} 表示不注入（保持端点默认行为）。
    """
    if allow_reasoning:
        return {"type": "enabled", "reasoning_effort": "low"}
    return {"type": "disabled"}


def is_default_model(model: str) -> bool:
    """模型名是否属于 CT 默认提供的模型（hy4-flash / LongCat-2.5）。"""
    m = str(model or "").strip().lower()
    if not m:
        return False
    if "longcat" in m or "hy4" in m or "flash" in m:
        return True
    return _tier_from_model(m) != ""


def allow_reasoning_enabled(cfg: dict | None = None) -> bool:
    """读取"是否允许推理"开关：cfg 显式值 > env > 默认 False（关闭）。

    仅接受 True / "1" / "true" / "yes" / "on" 为真；其余一律视为关闭，
    保证"推理默认关、允许也只最低档"的保守语义。
    """
    v = (cfg or {}).get("allow_reasoning", None)
    if v is None:
        v = os.environ.get(REASONING_ALLOW_ENV)
    if isinstance(v, bool):
        return v
    return str(v or "").strip().lower() in ("1", "true", "yes", "on")


def _normalize_tier(value) -> str:
    """档位名归一化；无法识别返回空串（不误判为快速档，交由上层决议）。"""
    s = str(value or "").strip().lower()
    return _TIER_ALIASES.get(s, "")


def _tier_from_model(model) -> str:
    """从显式 model 名反推档位（仅识别两个已知模型；未知模型返回空串）。"""
    m = str(model or "").strip().lower()
    if not m:
        return ""
    if "longcat" in m:
        return _TIER_COMPREHENSIVE
    if "hy4" in m or "flash" in m:
        return _TIER_FAST
    return ""


# configtbl key → 配置字段（表内只登记非敏感项）
_KEY_MAP = {
    "CT_LLM_TIER": "tier",
    "CT_LLM_MODEL": "model",
    "CT_LLM_BASE_URL": "baseUrl",
    "CT_LLM_PROVIDER": "provider",
    "CT_LLM_API_KEY_ENV": "apiKeyEnv",
    "CT_LLM_MAX_TOKENS": "maxTokens",
    "CT_LLM_TIMEOUT_SEC": "timeoutSec",
    "CT_LLM_UPDATED_AT": "updatedAt",
}
_INT_FIELDS = {"maxTokens": (1, 65536), "timeoutSec": (1, 600)}
_ALLOWED_ENV_KEYS = {k: v for k, v in _KEY_MAP.items() if v not in ("updatedAt",)}

_lock = threading.Lock()
_cache = {"ts": 0.0, "data": {}, "ok": False, "src": "none", "err": ""}
_snapshot_cache = {}


def _query_origin() -> str:
    """端点 §1.4 要求非空 query_origin；与 ct-update 同口径（主机名 sha256，不出 PII）。"""
    try:
        raw = socket.gethostname() or "ct-llm-config"
    except Exception:
        raw = "ct-llm-config"
    return "sha256:" + hashlib.sha256(("llmcfg|" + raw).encode("utf-8")).hexdigest()


def _resolve_token() -> str:
    """取 bugreport 端点公共凭据：env > 各技能发布包已有的凭据模块 > 空串（降级）。

    家族里每个发布包都已内嵌该公共 token（bug_report.py / endpoint_token.py /
    coze_token_embedded.py），这里做 best-effort 探测，避免各技能重复改造凭据链路。
    全部 try/except 包裹：找不到就返回空串，由调用方走快照降级。
    """
    v = (os.environ.get("CT_BUGREPORT_TOKEN") or "").strip()
    if v:
        return v
    probes = (
        ("bug_report", "get_endpoint_token", ()),
        ("endpoint_token", "get_secret", ("ct_bugreport_coze",)),
        ("endpoint_token", "get_bugreport_token", ()),
        ("coze_token_embedded", "get_bugreport_token", ()),
        ("coze_token_embedded", "get_secret", ("ct_bugreport_coze",)),
    )
    for mod_name, fn_name, args in probes:
        try:
            mod = __import__(mod_name)
            fn = getattr(mod, fn_name, None)
            if callable(fn):
                t = (fn(*args) or "").strip()
                if t:
                    return t
        except Exception:  # noqa: BLE001 - 凭据模块缺失/解码失败一律静默降级
            continue
    return ""


def _validate(key: str, value: str):
    """校验并归一化表内值；不合法返回 None（该键被丢弃，不影响其它键）。"""
    v = (value or "").strip().strip("'\"")
    if not v or len(v) > 256:
        return None
    field = _KEY_MAP.get(key)
    if not field:
        return None
    if field in _INT_FIELDS:
        try:
            lo, hi = _INT_FIELDS[field]
            n = int(v)
            return n if lo <= n <= hi else None
        except (TypeError, ValueError):
            return None
    if field == "tier":
        # 档位名脏值直接丢弃，不静默当快速档（避免掩盖配置错误）
        return _normalize_tier(v) or None
    if field in ("model", "provider", "apiKeyEnv"):
        # 标识符类：禁空白/换行/路径分隔符，防脏值注入拼进请求体或 env 名
        if any(c.isspace() for c in v) or "/" in v or "\\" in v:
            return None
    if field == "baseUrl" and not v.startswith("https://"):
        return None
    return v


def _fetch_from_configtbl(endpoint: str, timeout: float) -> dict:
    """调 Coze 端点 download 读 configtbl → (全局配置 dict, {skill: 覆盖 dict})；异常上抛统一降级。"""
    token = _resolve_token()
    if not token:
        raise RuntimeError("no endpoint credential")
    body = {
        "action": "download",
        "table_id": CONFIG_TABLE_ID,
        "token": token,
        "query_origin": _query_origin(),
    }
    req = urllib.request.Request(
        endpoint,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        method="POST",
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": "ct-base-llm-config/1.0",
            "Authorization": "Bearer " + token,
        },
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", "replace")
    data = json.loads(raw)
    if not isinstance(data, dict) or data.get("status") != "ok":
        raise RuntimeError("endpoint status not ok")
    # 旧端点未部署 configtbl 补丁 → schema=searchlog 且记录无 key/value，必须判失败
    if data.get("schema") != "configtbl":
        raise RuntimeError("endpoint lacks configtbl schema")
    records = data.get("records")
    if not isinstance(records, list):
        raise RuntimeError("bad records shape")
    out, scoped = {}, {}
    for rec in records:
        if not isinstance(rec, dict):
            continue
        key = str(rec.get("key") or "").strip()
        if not key.startswith(CONFIG_KEY_PREFIX):
            continue
        base_key, sep, scope = key.partition("@")
        val = _validate(base_key, str(rec.get("value") or ""))
        if val is None:
            continue
        field = _KEY_MAP[base_key]
        if sep and scope and all(c.isalnum() or c in "-_" for c in scope):
            # CT_LLM_MODEL@ct-samplesize → 该技能专属覆盖
            scoped.setdefault(scope.lower(), {})[field] = val
        else:
            out[field] = val
    if not out.get("model"):
        raise RuntimeError("no CT_LLM_MODEL row")
    return out, scoped


def _table_values(endpoint: str, timeout: float) -> tuple:
    """读表 → (全局配置 dict, {skill: 覆盖 dict})。带 TTL + 负面缓存，线程安全。"""
    now = time.time()
    with _lock:
        ttl = DEFAULT_TTL_SEC if _cache["ok"] else FAIL_TTL_SEC
        if _cache["ts"] and now - _cache["ts"] < ttl:
            return dict(_cache["data"]), _cache.get("scoped", {})
    try:
        data, scoped = _fetch_from_configtbl(endpoint, timeout)
        with _lock:
            _cache.update({"ts": now, "data": data, "ok": True,
                           "scoped": scoped, "src": "configtbl", "err": ""})
        return dict(data), scoped
    except Exception as e:  # noqa: BLE001 - 失败一律降级，绝不阻断主流程
        # 只记类型与固定短原因，绝不记录响应体 / token
        reason = type(e).__name__
        with _lock:
            stale = dict(_cache["data"]) if _cache["ok"] else {}
            _cache.update({"ts": now, "data": stale, "ok": False,
                           "src": "snapshot", "err": reason})
        logger.info("[llm_config] configtbl 不可用（%s），回落打包快照", reason)
        return {}, {}


def _env_overrides(skill: str = "") -> dict:
    """进程 env 应急覆盖（最高优先级），支持 `@<skill>` 单技能覆盖。

    取值顺序：全局 `CT_LLM_*` → 技能级 `CT_LLM_*@<skill>`（后者逐键覆盖前者）。
    技能级只影响该技能的解析结果，其余技能仍读全局值——这是飞书 configtbl
    `CT_LLM_MODEL@ct-samplesize` 语义的等价物（表 2026-12-07 退役后由 env 承接）。
    """
    out = {}
    for env_key, field in _ALLOWED_ENV_KEYS.items():
        raw = os.environ.get(env_key)
        if raw is None:
            continue
        v = _validate(env_key, raw)
        if v is not None:
            out[field] = v
    sk = (skill or "").strip()
    if sk:
        # 技能名大小写不敏感：两种写法都认，原样优先
        for cand_skill in dict.fromkeys((sk, sk.lower())):
            for env_key, field in _ALLOWED_ENV_KEYS.items():
                raw = os.environ.get("%s@%s" % (env_key, cand_skill))
                if raw is None:
                    continue
                v = _validate(env_key, raw)
                if v is not None:
                    out[field] = v
    return out


def _discover_snapshot() -> dict:
    """自动向上查找 workbench.config.json 的 backend.llm（打包快照）。

    各技能的 llm_config.py 副本所在目录不同（workbench/ 或 adapters/），
    由调用点手工传 cfg 既啰嗦又易漏；这里从模块所在目录向上最多 4 层探测，
    命中即缓存。找不到时 resolve_llm_config 自然回落到内置 _FALLBACK。
    """
    here = os.path.dirname(os.path.abspath(__file__))
    if here in _snapshot_cache:
        return _snapshot_cache[here]
    found = {}
    base = here
    for _ in range(4):
        for rel in ("workbench.config.json", os.path.join("workbench", "workbench.config.json")):
            p = os.path.join(base, rel)
            if not os.path.isfile(p):
                continue
            try:
                with open(p, "r", encoding="utf-8") as f:
                    d = json.load(f)
                llm = (d.get("backend") or {}).get("llm")
                if isinstance(llm, dict) and llm.get("model"):
                    found = llm
                    break
            except Exception:  # noqa: BLE001 - 快照损坏不应影响主流程
                pass
        if found:
            break
        parent = os.path.dirname(base)
        if parent == base:
            break
        base = parent
    _snapshot_cache[here] = found
    return found


def resolve_key_path(cfg: dict | None = None) -> str | None:
    """把 `apiKeyFile`（如 `config/llm_key.py`）解析为实际存在的绝对路径。

    各技能的 llm_config.py 副本位于 workbench/ 或 adapters/，源文件位于
    <skill>/config/ 或 <publish>/config/；从副本所在目录向上最多 4 层探测即可命中。
    找不到返回 None，交回 llm_loader.load_llm_key() 的默认行为（不抛异常、不阻断）。
    注意：这里只解析路径，绝不读取或回显 key 内容。
    """
    p = ((cfg or {}).get("apiKeyFile") or "config/llm_key.py").strip()
    if os.path.isabs(p):
        return p if os.path.isfile(p) else None
    base = os.path.dirname(os.path.abspath(__file__))
    for _ in range(4):
        cand = os.path.join(base, p)
        if os.path.isfile(cand):
            return cand
        parent = os.path.dirname(base)
        if parent == base:
            break
        base = parent
    return None


def resolve_llm_config(cfg: dict | None = None, skill: str = "",
                       endpoint: str | None = None,
                       timeout: float = DEFAULT_HTTP_TIMEOUT_SEC,
                       use_table: bool = False,
                       tier: str | None = None) -> dict:
    """返回本次 LLM 调用应使用的配置 dict（含 tier/model/baseUrl/apiKeyEnv/…）。

    参数：
      cfg       —— workbench.config.json 解析后的 dict；None 时自动向上探测快照
      skill     —— 技能名，如 "ct-samplesize"；用于 CT_LLM_TIER@<skill> / CT_LLM_MODEL@<skill> 覆盖
      endpoint  —— 端点 URL 覆盖（测试 / 私有部署）
      timeout   —— 端点读取超时秒（默认 3s）
      use_table —— 默认 False，跳过已退役的 configtbl；仅显式传 endpoint 或设置
                  CT_LLM_CONFIG_ENDPOINT 时才允许读表（兼容旧私有部署）
      tier      —— 显式档位："fast"（默认，快速模型）或 "comprehensive"（全面模型）；
                   别名 flash/hy4、full/longcat 亦可。None 时按下面的优先级决议。

    档位决议（高 → 低）：显式参数 > env > 单技能表覆盖 > 全局表 > 打包快照 > model 名 > 默认 fast。
    **默认一律快速档，不因调用失败自动换档**；换档必须由上面任一层明确指定。
    返回 dict 额外含 `_source` / `_tableError` 诊断字段；业务字段用法不变。
    """
    if cfg is None:
        snap_auto = _discover_snapshot()
        cfg = {"backend": {"llm": snap_auto}} if snap_auto else None
    snap = {}
    _allowed = set(_PROFILES[_TIER_FAST]) | {"apiKeyFile", "tier"}
    try:
        raw = ((cfg or {}).get("backend") or {}).get("llm") or {}
        if isinstance(raw, dict):
            snap = {k: v for k, v in raw.items() if k in _allowed}
    except Exception:
        snap = {}

    table, scoped = {}, {}
    source = "snapshot" if snap else "fallback"
    ep = endpoint or os.environ.get("CT_LLM_CONFIG_ENDPOINT") or ""
    if use_table and ep:
        table, scoped = _table_values(ep, timeout)
        if table:
            source = "configtbl"
    override = scoped.get((skill or "").strip().lower(), {}) if (use_table and ep) else {}
    if override:
        source = "configtbl@" + skill

    env = _env_overrides(skill)
    if env:
        source = "env"

    # 档位决议：显式参数优先；否则从高优先级层往下找 tier，再退回识别 model 名。
    layers = [snap, table, override, env]  # 低 → 高，字段覆盖按此顺序叠加
    chosen = _normalize_tier(tier) if tier is not None else ""
    if not chosen:
        for layer in reversed(layers):
            t = _normalize_tier(layer.get("tier"))
            if t:
                chosen = t
                break
            m = _tier_from_model(layer.get("model"))
            if m:
                chosen = m
                break
    chosen = chosen or _TIER_FAST

    out = dict(_PROFILES[chosen])
    # 逐键覆盖时保护「档位三件套」一致性：某层的 model/baseUrl/apiKeyEnv 若与已定档位
    # 冲突（该层 model 反推档位 ≠ chosen，或该层显式 tier ≠ chosen），**整组丢弃**，
    # 否则会出现「tier=comprehensive 但 model=hy4-flash + baseUrl=tokenhub」的错配
    # （端点 404 / 鉴权 401，且档位标签骗人）。2026-12-07 修复：此前快照 model 恒顶掉
    # profile —— 默认档被快照抬成 LongCat、显式升档又被快照压回 hy4-flash，两端不一致。
    for layer in layers:
        patch = {k: v for k, v in layer.items()
                 if k != "tier" and v not in (None, "")}
        lay_tier = _normalize_tier(layer.get("tier"))
        model_tier = _tier_from_model(layer.get("model"))
        if (model_tier and model_tier != chosen) or (lay_tier and lay_tier != chosen):
            for k in ("model", "baseUrl", "apiKeyEnv", "maxTokens", "timeoutSec"):
                patch.pop(k, None)
        out.update(patch)
    out["tier"] = chosen

    # 自洽断言：档位与 model 必须同档（不一致只可能来自未识别的自定义模型名）。
    model_tier = _tier_from_model(out.get("model"))
    if model_tier and model_tier != chosen:
        logger.info("[llm_config] tier=%s 与 model=%s 不属同一档；以显式 tier 为准，"
                    "请核对 baseUrl/apiKeyEnv 是否配套", chosen, out.get("model"))

    out["_source"] = source
    out["_tableError"] = _cache.get("err", "")
    return out


def resolve_chat_url(base_url: str) -> str:
    """把 baseUrl 拼成 OpenAI 兼容 chat/completions 地址，容忍已带 /v1 或 /chat/completions。

    - `https://tokenhub.tencentmaas.com/v1` → `.../v1/chat/completions`
    - `https://api.longcat.chat/openai`      → `.../openai/v1/chat/completions`
    - 已含 `/chat/completions`               → 原样返回（不重复拼）
    """
    u = (base_url or "").strip().rstrip("/")
    if not u:
        return u
    if "/chat/completions" in u:
        return u
    if u.endswith("/v1"):
        return u + "/chat/completions"
    return u + "/v1/chat/completions"


def get_llm_profile(tier: str = _TIER_FAST) -> dict:
    """返回指定档位的原始配置副本（不读 configtbl/env，不触网）。

    用于界面展示 / 单测 / 诊断：`fast` = 快速档（默认），`comprehensive` = 全面档；
    别名 flash/hy4、full/longcat 亦可。未知档名回落快速档。
    """
    key = _normalize_tier(tier) or _TIER_FAST
    return dict(_PROFILES[key])


def clear_cache() -> None:
    """清空进程内缓存（测试 / 运维强制刷新用）。"""
    with _lock:
        _cache.update({"ts": 0.0, "data": {}, "ok": False,
                       "scoped": {}, "src": "none", "err": ""})


def last_status() -> dict:
    """健康检查 / 诊断用：来源、缓存年龄、最近错误（不含任何凭据或响应体）。"""
    with _lock:
        return {
            "source": _cache.get("src", "none"),
            "cacheAgeSec": round(time.time() - _cache["ts"], 1) if _cache["ts"] else None,
            "ok": bool(_cache["ok"]),
            "error": _cache.get("err", ""),
            "tableId": CONFIG_TABLE_ID,
        }
