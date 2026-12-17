#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ct-base · 后台大模型 key 安全加载器（共用）
==========================================
发布为应用后，后台若需调用大模型，一律通过本模块取 key，
**禁止在代码或配置里硬编码明文 key（sk- / ak_ 前缀）**。

双档位 key（env_name 决定读哪个常量，由 llm_config.resolve_llm_config()["apiKeyEnv"] 指定）：
  - HY4_API_KEY      → config/llm_key.py 的 HY4_API_KEY_BLOB（快速档，默认）
  - LONGCAT_API_KEY  → config/llm_key.py 的 LLM_API_KEY_BLOB（全面档，显式切换时用）
两把 key 独立，**不跨档静默回退**：要哪档就读哪把，缺失即明确报错，
避免用 A 档凭据去请求 B 档模型（必然 401 且掩盖真实配置问题）。

加载优先级（env > 混淆文件）：
  1. 环境变量（按 env_name，如 HY4_API_KEY / LONGCAT_API_KEY）—— 最高优先，部署时注入，明文不落盘
  2. 混淆 .py 文件（默认 config/llm_key.py）—— XOR+base64 混淆 blob，
     防目录扫描/明文命中（非加密，等同 coze.dat 公用凭据）

⚠️ 发布安全规则：发布平台（GitHub / SkillHub / ClawHub）拒绝 .dat 文件，
   故家族凭据**一律用 .py 承载**，禁止落 .dat。

安全约束：
  - 本模块**绝不**把 key 明文打印到日志/异常/回显；异常只报「缺失/格式错误」，不泄露内容。

用法：
  from llm_loader import load_llm_key
  llm = resolve_llm_config(...)                 # 档位/模型由配置层决定（默认快速档）
  key = load_llm_key(env_name=llm["apiKeyEnv"]) # 按配置指定读对应档位的 key
  key = load_llm_key(env_name="LONGCAT_API_KEY")  # 仅显式切全面档时才读这把
"""
import os
import json
import base64
import importlib.util

# 固定混淆密钥：公用凭据场景（非机器绑定），仅防目录浏览与扫描命中明文
_LLM_XOR_KEY = b"ct-base-llm-shared-v1"


def _xor_decode(blob: str) -> str:
    raw = base64.b64decode(blob.strip())
    return bytes(
        c ^ _LLM_XOR_KEY[i % len(_LLM_XOR_KEY)] for i, c in enumerate(raw)
    ).decode("utf-8")


def _xor_encode(plain: str) -> str:
    b = plain.encode("utf-8")
    x = bytes(c ^ _LLM_XOR_KEY[i % len(_LLM_XOR_KEY)] for i, c in enumerate(b))
    return base64.b64encode(x).decode("ascii")


# env 名 → .py 内 blob 常量名（2026-11-24 快速档 Hy4 / 全面档 LongCat 双 key）
_ENV_TO_BLOB = {
    "HY4_API_KEY": "HY4_API_KEY_BLOB",
    "LONGCAT_API_KEY": "LLM_API_KEY_BLOB",
}


def _blob_const_for(env_name: str) -> str:
    """按 apiKeyEnv 选择 blob 常量；未登记的 env 一律取默认 LLM_API_KEY_BLOB（向后兼容）。"""
    return _ENV_TO_BLOB.get((env_name or "").strip().upper(), "LLM_API_KEY_BLOB")


def _read_blob_from_py(py_path: str, blob_const: str = "LLM_API_KEY_BLOB") -> str:
    """动态加载 .py 模块，取指定 blob 常量（默认 LLM_API_KEY_BLOB；不回显 key 明文）。"""
    try:
        spec = importlib.util.spec_from_file_location("_ct_llm_key", py_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return getattr(mod, blob_const, "") or ""
    except Exception:
        raise RuntimeError(
            "加载 %s 失败：请确认其为本模块生成的混淆 .py（含 %s 常量）" % (py_path, blob_const)
        )


def _key_from_workbuddy_models():
    """ct-base §5 家族统一标准（v1.4.19）：从 WorkBuddy 自定义模型配置读 LongCat key。

    路径 ~/.workbuddy/models.json，取 id/name 含 longcat（不区分大小写）条目的 apiKey。
    读失败/无条目返回空串；绝不打印 key 明文。models.json 属用户本机资产，不进发布包。
    """
    try:
        p = os.path.join(os.path.expanduser("~"), ".workbuddy", "models.json")
        with open(p, "r", encoding="utf-8") as f:
            d = json.load(f)
        items = d if isinstance(d, list) else (d.get("models") or d.get("customModels") or [])
        for m in items:
            if not isinstance(m, dict):
                continue
            ident = (str(m.get("id", "")) + " " + str(m.get("name", ""))).lower()
            if "longcat" in ident and m.get("apiKey"):
                return str(m["apiKey"])
    except Exception:
        pass
    return ""


def _key_file_candidates(path: str | None = None):
    """列出 llm_key.py 的候选路径（2026-12-11）。

    背景：原实现用相对路径 "config/llm_key.py"，解析结果取决于进程 CWD——
    服务从 workbench/ 启动时找不到技能根的 config，直接报「未找到 key」，
    而 ct-base 里明明有共享凭据。现按「显式路径 → 技能根 → ct-base 共享资产」
    依次尝试，实现共同资产自动复用（ct-base §workbench_ui 凭据契约）。
    """
    here = os.path.dirname(os.path.abspath(__file__))
    skill_root = os.path.dirname(here)             # adapters/.. = 技能根
    base = os.path.dirname(os.path.dirname(skill_root))  # skills/
    cands = []
    if path:
        cands.append(path)
        if not os.path.isabs(path):
            cands.append(os.path.join(skill_root, path))
    cands.append(os.path.join(skill_root, "config", "llm_key.py"))
    cands.append(os.path.join(base, "ct-base", "config", "llm_key.py"))
    cands.append("config/llm_key.py")              # 最后才用 CWD 相对（旧行为）
    seen, out = set(), []
    for c in cands:
        a = os.path.abspath(c)
        if a not in seen:
            seen.add(a)
            out.append(a)
    return out


def load_llm_key(env_name: str = "HY4_API_KEY", key_path: str | None = None,
                 dat_path: str | None = None) -> str:
    """按 env > .py 混淆文件 优先级返回指定档位的大模型 key。缺失时抛 RuntimeError（不含明文）。

    双档位 key：HY4_API_KEY → HY4_API_KEY_BLOB（快速档，默认）；
    LONGCAT_API_KEY → LLM_API_KEY_BLOB（全面档，显式切换时用）。
    **不跨档回退**：请求档位的 blob 缺失即报错，绝不拿另一档的 key 顶替。
    调用方应传 `resolve_llm_config()["apiKeyEnv"]`，不要写死档位。
    """
    v = (os.environ.get(env_name) or "").strip()
    if v:
        return v
    path = key_path or dat_path or "config/llm_key.py"
    if path.endswith(".py"):
        blob_const = _blob_const_for(env_name)
        tried = []
        for cand in _key_file_candidates(key_path or dat_path):
            tried.append(cand)
            try:
                blob = _read_blob_from_py(cand, blob_const)
            except Exception:
                blob = ""
            if blob:
                return _xor_decode(blob)
        # WorkBuddy 自定义模型配置兜底只适用于全面档（models.json 里存的是 LongCat key）。
        if env_name.strip().upper() == "LONGCAT_API_KEY":
            wb = _key_from_workbuddy_models()
            if wb:
                return wb
        raise RuntimeError(
            "未找到 %s 常量（档位 %s）；已尝试 %s；请用 `python llm_loader.py gen <key>` 生成"
            % (blob_const, env_name, "、".join(tried))
        )
    # 兼容 legacy .dat 文本读取（不推荐：发布平台会拒绝 .dat）
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return _xor_decode(f.read())
        except Exception:
            raise RuntimeError("llm key 文件解码失败：请检查 %s 是否为本模块生成的 XOR+base64 blob" % path)
    raise RuntimeError(
        "未找到后台大模型 key：请设置环境变量 %s，或在 %s 放置本模块生成的混淆 .py 文件"
        % (env_name, path)
    )


def encode_to_blob(plain: str) -> str:
    """将明文 key 生成为可写入 llm_key.py 的混淆 blob（CLI/本地一次性生成用，勿提交明文）。"""
    if not (plain.startswith("ak_") or plain.startswith("sk-")):
        raise ValueError("key 前缀异常（Hy4/DeepSeek 为 sk-；LongCat 为 ak_）")
    return _xor_encode(plain)


if __name__ == "__main__":
    # 仅用于本地生成/校验 llm_key.py，不参与运行时
    import sys
    if len(sys.argv) > 1 and sys.argv[1] == "gen":
        if len(sys.argv) < 3:
            print("用法: python llm_loader.py gen <明文key>  -> 输出混淆 blob（请写入 config/llm_key.py 的 LLM_API_KEY_BLOB）")
        else:
            print(encode_to_blob(sys.argv[2]))
    else:
        print("llm_loader: 运行时请用 load_llm_key()。本地生成 blob 用 `python llm_loader.py gen <key>`")
