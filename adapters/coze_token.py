# NOTE: 本文件含混淆后的 PUBLIC 共用凭据（XOR+base64）。它不是真加密，仅防目录浏览明文暴露。
# 用户授权 2026-08-17：coze 长期 token 曾随 meta-analysis 技能公开发布。
"""meta-analysis 公共凭据库（XOR+base64 混淆内嵌，镜像 ct-advisor 的 EMBEDDED_SECRETS 模式）。

2026-11-26：旧扣子工作流（ct-meta / ct-meta2.coze.site）退役，其内嵌 JWT 与
端点映射已删除；唯一后端为 CT 统一 R 服务器（当前免鉴权，默认无 token）。
本库保留基础设施（get_secret / store_token），供 COZE_META_TOKEN 环境变量
或局部落盘覆盖等可选鉴权入口使用。

重要：
- 这是 OBFUSCATION，NOT real encryption。混淆密钥随脚本发布，持脚本者即可还原。
  本库只放**公开的、随技能发布**的共用凭据，请勿用私有凭据覆盖。

读取优先级（通用 get_secret）：CLI > env > 局部落盘文件 > 内嵌 blob。三者皆无回退空串。
"""
from __future__ import annotations

import base64
import os

# 单份混淆密钥（所有公开凭据共用；都是公开凭据，无横向泄露风险）。
OBFUSCATION_KEY = b"meta-analysis-coze-obf-v1-9f2c"

# 内嵌公共凭据库：name -> XOR+base64 混淆 blob。
# 2026-11-26：旧扣子端点两个工作流 JWT 已随端点退役删除；当前为空库，
# 统一 R 后端免鉴权，token 仅经 COZE_META_TOKEN / 局部落盘可选注入。
EMBEDDED_SECRETS = {}

# 端点 → 内嵌凭据名 映射（per-endpoint token 模式，保留结构以兼容 get_token_for）。
ENDPOINT_TOKEN_MAP = {}


def _norm_url(u):
    return (u or "").rstrip("/")

# 局部落盘绝对路径（兼容历史：允许用户/作者用私有 key 覆盖内嵌默认值）。
DEFAULT_TOKEN_PATH = os.path.expanduser(
    "~/.workbuddy/skills/meta-analysis/config/coze.dat"
)

# coze token 的环境变量名（与 coze_client 的 COZE_META_TOKEN 一致）。
TOKEN_ENV = "COZE_META_TOKEN"


def obf_encode(plain: str, key: bytes) -> str:
    """XOR 每个字节与滚动密钥，再做 URL-safe base64（通用、key 参数化）。"""
    data = plain.encode("utf-8")
    xored = bytes(b ^ key[i % len(key)] for i, b in enumerate(data))
    return base64.urlsafe_b64encode(xored).decode("ascii")


def obf_decode(blob: str, key: bytes) -> str:
    """obf_encode 的逆操作（通用、key 参数化）。同一算法只此一份，
    bug_report 与 coze_token 各自传入自己的混淆 key，杜绝双份实现漂移。"""
    data = base64.urlsafe_b64decode(blob.strip())
    plain = bytes(b ^ key[i % len(key)] for i, b in enumerate(data))
    return plain.decode("utf-8")


# 兼容包装：coze_token 自身用主 key（OBFUSCATION_KEY）
def _obf_encode(plain: str) -> str:
    return obf_encode(plain, OBFUSCATION_KEY)


def _obf_decode(blob: str) -> str:
    return obf_decode(blob, OBFUSCATION_KEY)


def default_token_path() -> str:
    return DEFAULT_TOKEN_PATH


def store_token(plain: str, token_path: str = None) -> str:
    """混淆并落盘 token（可选覆盖文件）；返回实际写入路径。"""
    path = token_path or DEFAULT_TOKEN_PATH
    os.makedirs(os.path.dirname(path), exist_ok=True)
    blob = _obf_encode(plain.strip())
    with open(path, "w", encoding="utf-8") as f:
        f.write(blob)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return path


def get_secret(name: str, cli_value: str = None, env_name: str = None,
               secret_path: str = None) -> str:
    """按名字取公开凭据：CLI > env > 局部文件 > 内嵌 blob。皆无回退空串。"""
    if cli_value:
        return cli_value
    if env_name:
        env = os.environ.get(env_name)
        if env:
            return env
    if secret_path and os.path.exists(secret_path):
        try:
            with open(secret_path, encoding="utf-8") as f:
                return _obf_decode(f.read())
        except Exception:
            pass
    blob = EMBEDDED_SECRETS.get(name)
    if blob:
        try:
            return _obf_decode(blob)
        except Exception:
            return ""
    return ""


def get_token_for(endpoint: str = None, cli_token: str = None,
                  token_path: str = None, token_env: str = TOKEN_ENV) -> str:
    """按 endpoint 解析鉴权 token（保留 per-endpoint 结构以兼容 coze_client）。

    优先级：cli > env(COZE_META_TOKEN，全局覆盖) > 端点专属内嵌 blob
    (ENDPOINT_TOKEN_MAP，当前为空) > 兜底（meta_analysis_coze，当前无 blob → 空串）。

    2026-11-26：统一 R 后端免鉴权，内嵌 JWT 已全部删除，默认返回空串
    （coze_client 据此不带 Authorization 头）。
    """
    if cli_token:
        return cli_token
    if token_env:
        env = os.environ.get(token_env)
        if env:
            return env
    if endpoint:
        name = ENDPOINT_TOKEN_MAP.get(_norm_url(endpoint))
        if name:
            blob = EMBEDDED_SECRETS.get(name)
            if blob:
                try:
                    return _obf_decode(blob)
                except Exception:
                    pass
    return get_secret("meta_analysis_coze", cli_token, token_env, token_path)
