# -*- coding: utf-8 -*-
"""llm_client.py — 叙事扩写 LLM 调用基础设施（LongCat-2.5 兜底）。

契约对齐 ct-base §12（model API router）：候选梯队优先级：
  1. META_WB_LLM_BASE_URL / META_WB_LLM_API_KEY / META_WB_LLM_MODEL 环境变量
  2. ~/.workbuddy/skills/meta-workbench-app/models.json 本地快源（如存在）
  3. LongCat-2.5 兜底（api.longcat.chat/openai + 混淆 key）

所有候选走 OpenAI-compatible `/v1/chat/completions` 接口。
失败自动降级到下一候选；全失败返回 None，上层保持 scaffold 不破坏流程。
"""

from __future__ import annotations

import json
import os
import urllib.request
import urllib.error

# 后台 LLM 配置：飞书 configtbl 唯一真相源（ct-base §12 / coze_io_contract §7）。
# 下方兜底值只在「解析器不可用」时生效，正常路径不读它们。
def _llm_cfg():
    try:
        from llm_config import resolve_llm_config
        return resolve_llm_config(skill="meta-analysis")
    except Exception:
        # 解析器不可用（发布包必含 llm_config，极罕见）：回落其内置 _FALLBACK，调用点不写死模型名
        try:
            from llm_config import _FALLBACK as _fb
        except Exception:
            _fb = {"baseUrl": "https://tokenhub.tencentmaas.com/v1", "model": "hy4-flash"}
        return dict(_fb)


def _read_models_json() -> list[dict]:
    """读取本地 models.json 快源（如存在）。"""
    path = os.path.expanduser("~/.workbuddy/skills/meta-workbench-app/models.json")
    if not os.path.isfile(path):
        return []
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _candidates() -> list[tuple[str, str, str]]:
    """返回 LLM 候选配置列表 [(base_url, api_key, model), ...]，按优先级排序。"""
    cands = []

    # 1) 环境变量
    base = os.environ.get("META_WB_LLM_BASE_URL", "").strip()
    key = os.environ.get("META_WB_LLM_API_KEY", "").strip()
    model = os.environ.get("META_WB_LLM_MODEL", "").strip()
    if base and key:
        cands.append((base, key, model or "gpt-4o-mini"))

    # 2) models.json 本地快源
    for entry in _read_models_json():
        if not isinstance(entry, dict):
            continue
        b = (entry.get("base_url") or entry.get("base") or "").strip()
        k = (entry.get("api_key") or entry.get("key") or "").strip()
        m = (entry.get("model") or entry.get("model_name") or "gpt-4o").strip()
        if b and k:
            cands.append((b, k, m))

    # 3) 后台大模型兜底（端点 / 模型来自 configtbl，失败回落打包快照）
    cfg = _llm_cfg()
    base, model = cfg["baseUrl"], cfg["model"]
    key_env = cfg.get("apiKeyEnv") or "LONGCAT_API_KEY"
    longcat_key = os.environ.get(key_env, "")
    if not longcat_key:
        # env 未注入时回落发布包内混淆 .py（家族 §12 凭据优先级）
        try:
            from llm_loader import load_llm_key
            from llm_config import resolve_key_path
            longcat_key = load_llm_key(env_name=key_env,
                                       key_path=resolve_key_path(cfg)) or ""
        except Exception:
            longcat_key = ""
    if longcat_key:
        cands.append((base, longcat_key, model))
    else:
        # 无 key 时仍尝试（部分部署无需 key）
        cands.append((base, "placeholder", model))

    return cands


def _call(base: str, key: str, model: str, prompt: str,
          timeout: int = 120, system: str | None = None,
          raw: bool = False) -> str | dict | None:
    """调用 LLM，返回生成文本（raw=False）或原始响应 dict（raw=True）。失败返回 None。"""
    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})

    # 2026-12-09：默认档切 hy4-flash（baseUrl 自带 /v1），统一走 resolve_chat_url 避免拼出 /v1/v1。
    try:
        from llm_config import resolve_chat_url
        url = resolve_chat_url(base)
    except Exception:  # 极小概率解析器缺失：本地兜底，逻辑与 resolve_chat_url 一致
        _b = base.rstrip("/")
        if "/chat/completions" in _b:
            url = _b
        elif _b.endswith("/v1"):
            url = _b + "/chat/completions"
        else:
            url = _b + "/v1/chat/completions"
    payload = json.dumps({
        "model": model,
        "messages": messages,
        "temperature": 0.4,
        "max_tokens": 4096,
        "stream": False,
    }).encode("utf-8")

    req = urllib.request.Request(url, data=payload, headers={
        "Content-Type": "application/json",
        "Authorization": f"Bearer {key}",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        if raw:
            return data
        choices = data.get("choices") or []
        if choices:
            msg = choices[0].get("message") or {}
            return msg.get("content", "")
        return None
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError,
            json.JSONDecodeError, UnicodeDecodeError, OSError):
        return None


def expand(prompt: str, timeout: int = 120, system: str | None = None,
           llm_config: dict | None = None) -> str | None:
    """用候选梯队调用 LLM，返回生成文本或 None（全失败）。

    2026-12-09 ct-base §29.13.2：系统选项填齐用户大模型时**优先直连用户端点**
    （支持 OpenAI 兼容 / Anthropic 双格式），失败再按原梯队降级。
    """
    msgs = []
    if system:
        msgs.append({"role": "system", "content": system})
    msgs.append({"role": "user", "content": prompt})

    # 统一入口：用户配置优先直连；未配置走 V2 网关（后端默认 key，零密钥站点）
    try:
        import v2_llm_client as _v2
        reply = _v2.chat(msgs, llm_config=llm_config, timeout=timeout)
        if reply.get("ok") and reply.get("content"):
            return reply["content"]
    except Exception:  # noqa: BLE001 - V2 不可用 → 保留本地候选作最后兜底
        pass
    # 最后兜底：本地 models.json / env 候选用例（离线调试场景）
    for base, key, model in _cands():
        result = _call(base, key, model, prompt, timeout=timeout, system=system)
        if result:
            return result
    return None


def _cands():
    """别名（兼容 ct-base 契约命名）。"""
    return _candidates()


# 兼容性格名
_call_fn = _call
_candidates_fn = _candidates
