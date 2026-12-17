#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""mysql_credentials.py — ct- 技能族 MySQL (ctdb) 凭据解析**单一真相源**

母本：ct-base/adapters/mysql_credentials.py
注入副本：各消费技能的 adapters/mysql_credentials.py（由 publish_inject 的
          PER_SKILL_ASSETS 灌入，禁止手抄）

为什么上收到 ct-base（2026-12-10 用户裁定）：
    此前凭据解析只存在于 ct-protocol（`ct-protocol/adapters/mysql_credentials.py`），
    而 `ct-base/adapters/mysql_pdf_store.py` 声明自己是共享 PDF 库母本、却只能读
    env —— 实测母本 `connect()` 直接抛 "MySQL 密码未配置"。共享基座的模块必须靠
    下游技能才能工作，依赖方向是反的。ctdb 是**同一个库**，凭据本该只有一份。

本模块与旧 ct-protocol 副本的关系：
    · API 完全对齐（get_secret / get_mysql_config / get_mysql_host|port|user|
      password|database / default_cred_path / store_secret），旧调用方零改造；
    · **唯一实质差异**：读取路径由「硬编码单个 mysql.dat」改为**配置发现**——
      依次探测候选路径，凭据放在哪个技能目录下都能被找到。凭据文件已于
      2026-12-10 迁至 `ct-base/config/mysql.dat`（sha256 与 ct-protocol 原件一致），
      旧路径仍作为兼容来源读取，不破坏既有部署。

读取优先级：
    CLI 入参 > env（CT_MYSQL_*）> 配置发现（mysql.dat）> 内嵌 blob > 代码默认值

⚠️ 凭据治理（沿用既有约定，不放宽）：
    · 这是 OBFUSCATION，NOT encryption。混淆密钥随脚本发布，仅防明文扫描/误读。
    · password 属敏感凭据：**不随技能发布**，发布包只留空占位 + 说明。
    · 填入 EMBEDDED_SECRETS 等于「随技能发布」，比 env / 本地文件更敏感，
      须用户明确授权。
"""
from __future__ import annotations

import base64
import json
import os

# 单份混淆密钥（同一份 blob 必须能被同一密钥解码，故全家族一致）。
OBFUSCATION_KEY = b"ct-protocol-mysql-obf-v1-3f9c"

# 内嵌凭据库：name -> XOR+base64 混淆 blob。
# 当前为空占位 → get_* 返回默认值或空串（适配器据此明确报错，不静默、不猜测）。
EMBEDDED_SECRETS = {
    "mysql_host": "",
    "mysql_port": "",
    "mysql_user": "",
    "mysql_password": "",
    "mysql_database": "",
}

# 环境变量名。
HOST_ENV = "CT_MYSQL_HOST"
PORT_ENV = "CT_MYSQL_PORT"
USER_ENV = "CT_MYSQL_USER"
PASSWORD_ENV = "CT_MYSQL_PASSWORD"
DATABASE_ENV = "CT_MYSQL_DATABASE"
#: 显式指定凭据文件路径（可选，优先级高于配置发现）
CRED_PATH_ENV = "CT_MYSQL_CRED_PATH"

# 默认值（2026-12-17 安全加固：全部去除硬编码基础设施信息）。
# 历史版本在此硬编码公网 DB 地址 / 用户名，虽无明文密码（凭据恒在 mysql.dat /
# env），但地址本身属内部基础设施信息，不应随公开技能包外泄。
# 现统一从 env 读取；未配置且无 mysql.dat 时 get_* 返回空串 → 调用方 fail-closed。
# 本机实际凭据来自 ct-base/config/mysql.dat（混淆 blob，已被 .gitignore 排除），
# 不依赖下列默认值，故此改动对已配置环境零影响。
DEFAULT_HOST = os.environ.get(HOST_ENV, "")
DEFAULT_PORT = os.environ.get(PORT_ENV, "3306")  # 端口非敏感，保留通用默认
DEFAULT_USER = os.environ.get(USER_ENV, "")
DEFAULT_DATABASE = os.environ.get(DATABASE_ENV, "")


# ── 路径发现 ────────────────────────────────────────────────────────────
def _skills_root() -> str:
    """技能库根目录（含 ct-base/ 的那一层）。

    2026-12-17 修：旧版固定「向上两级」只在母本 <skills>/ct-base/adapters/ 成立；
    注入副本可能落在 <skills>/meta-analysis/workbench/publish/adapters/（四级），
    固定两级会推成 <skill>/workbench，导致 discover_cred_paths 找不到
    ct-base/config/mysql.dat → MySQL 密码读不到、共享库静默降级。
    改为向上逐级搜索：命中「该目录下同时有 ct-base/ 子目录」即为 skills 根；
    找不到时回退旧的两级推导（兼容独立部署）。
    """
    here = os.path.dirname(os.path.abspath(__file__))
    cur = here
    for _ in range(8):
        if os.path.isdir(os.path.join(cur, "ct-base")):
            return cur
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return os.path.dirname(os.path.dirname(here))


def discover_cred_paths() -> list:
    """候选凭据文件路径（按优先级）。**配置发现取代硬编码单路径**。

    顺序：
      1. env CT_MYSQL_CRED_PATH（显式指定，最高）
      2. <skills>/ct-base/config/mysql.dat          ← 2026-12-10 起的家
      3. <skills>/ct-protocol/config/mysql.dat      ← 迁移期兼容（旧家）
      4. <skills>/<任意技能>/config/mysql.dat       ← 通配兜底（用户可能放别处）
    只返回**存在**的文件，保持原始优先级。
    """
    out = []
    explicit = os.environ.get(CRED_PATH_ENV, "").strip()
    if explicit:
        out.append(os.path.expanduser(explicit))
    root = _skills_root()
    out.append(os.path.join(root, "ct-base", "config", "mysql.dat"))
    out.append(os.path.join(root, "ct-protocol", "config", "mysql.dat"))
    try:
        for name in sorted(os.listdir(root)):
            p = os.path.join(root, name, "config", "mysql.dat")
            if p not in out:
                out.append(p)
    except Exception:
        pass
    seen, exist = set(), []
    for p in out:
        if p in seen:
            continue
        seen.add(p)
        if os.path.exists(p):
            exist.append(p)
    return exist


def default_cred_path() -> str:
    """当前生效的首选凭据路径（不存在时返回 ct-base 的目标位置，供写入用）。"""
    found = discover_cred_paths()
    if found:
        return found[0]
    return os.path.join(_skills_root(), "ct-base", "config", "mysql.dat")


#: 首选凭据文件（**模块级变量，可被 mock.patch 覆盖**）。
#: 由发现逻辑在 import 时求值一次：ct-base/config 优先 → ct-protocol/config 兼容 →
#: 任意技能目录兜底。get_* 全部把它作为 secret_path 传入，故 patch 本变量即可
#: 完全隔离外部凭据（ct-protocol 既有测试正是这么做的）。
DEFAULT_CRED_PATH = default_cred_path()


# ── 混淆编解码 ──────────────────────────────────────────────────────────
def _obf_encode(plain: str) -> str:
    """XOR 每个字节与滚动密钥，再做 URL-safe base64。"""
    data = plain.encode("utf-8")
    key = OBFUSCATION_KEY
    xored = bytes(b ^ key[i % len(key)] for i, b in enumerate(data))
    return base64.urlsafe_b64encode(xored).decode("ascii")


def _obf_decode(blob: str) -> str:
    """_obf_encode 的逆操作。"""
    data = base64.urlsafe_b64decode(blob.strip())
    key = OBFUSCATION_KEY
    plain = bytes(b ^ key[i % len(key)] for i, b in enumerate(data))
    return plain.decode("utf-8")


# ── 读取 ────────────────────────────────────────────────────────────────
def _read_store(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            obj = json.load(f)
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def get_secret(name: str, cli_value: str = None, env_name: str = None,
               secret_path: str = None) -> str:
    """按名字取凭据：CLI > env > 配置发现（可多路径）> 内嵌 blob。皆无回退空串。

    - secret_path：显式指定单个文件时，只查该文件（兼容旧调用契约）；
      未指定则走 discover_cred_paths() 的候选列表，先命中先用。
    - 文件损坏 / 非法 base64 / 编码错误 → 跳过该来源，继续下一个。
    - 绝不向上抛：契约是「解析不到就返回空串」。
    """
    if cli_value:
        return cli_value
    if env_name:
        env = os.environ.get(env_name)
        if env:
            return env
    paths = [secret_path] if secret_path else discover_cred_paths()
    for p in paths:
        if not p or not os.path.exists(p):
            continue
        blob = _read_store(p).get(name)
        if not blob:
            continue
        try:
            val = _obf_decode(blob)
        except Exception:
            continue
        if val:
            return val
    blob = EMBEDDED_SECRETS.get(name) or ""
    if blob:
        try:
            return _obf_decode(blob)
        except Exception:
            return ""
    return ""


def get_mysql_host(cli_value: str = None) -> str:
    """MySQL 主机地址。优先级：CLI > env > 配置发现 > 内嵌 blob > 默认。"""
    return get_secret("mysql_host", cli_value, HOST_ENV, DEFAULT_CRED_PATH) or DEFAULT_HOST


def get_mysql_port(cli_value: str = None) -> int:
    """MySQL 端口。优先级：CLI > env > 配置发现 > 内嵌 blob > 默认。"""
    raw = get_secret("mysql_port", cli_value, PORT_ENV, DEFAULT_CRED_PATH) or DEFAULT_PORT
    try:
        return int(raw)
    except (TypeError, ValueError):
        return int(DEFAULT_PORT)


def get_mysql_user(cli_value: str = None) -> str:
    """MySQL 用户名。优先级：CLI > env > 配置发现 > 内嵌 blob > 默认。"""
    return get_secret("mysql_user", cli_value, USER_ENV, DEFAULT_CRED_PATH) or DEFAULT_USER


def get_mysql_password(cli_value: str = None) -> str:
    """MySQL 密码。优先级：CLI > env > 配置发现 > 内嵌 blob。

    ⚠️ 无默认值：未配置返回空串，适配器据此明确报错（绝不猜测）。
    """
    return get_secret("mysql_password", cli_value, PASSWORD_ENV, DEFAULT_CRED_PATH)


def get_mysql_database(cli_value: str = None) -> str:
    """MySQL 数据库名。优先级：CLI > env > 配置发现 > 内嵌 blob > 默认。"""
    return get_secret("mysql_database", cli_value, DATABASE_ENV, DEFAULT_CRED_PATH) or DEFAULT_DATABASE


def get_mysql_config(cli_password: str = None, cli_host: str = None,
                     cli_port: str = None, cli_user: str = None,
                     cli_database: str = None) -> dict:
    """一次性返回完整连接配置 dict（供适配器使用）。"""
    port_raw = cli_port
    try:
        port = int(port_raw) if port_raw else get_mysql_port()
    except (TypeError, ValueError):
        port = int(DEFAULT_PORT)
    return {
        "host": get_mysql_host(cli_host),
        "port": port,
        "user": get_mysql_user(cli_user),
        "password": get_mysql_password(cli_password),
        "database": get_mysql_database(cli_database),
    }


def has_password() -> bool:
    """是否已配置密码（供适配器决定「启用 / 明确关闭」，不静默）。"""
    return bool((get_mysql_password() or "").strip())


# ── 写入 ────────────────────────────────────────────────────────────────
def store_secret(name: str, plain: str, cred_path: str = None) -> str:
    """混淆并落盘凭据（JSON，键为凭据名，值为混淆 blob）；返回实际写入路径。

    默认写入 default_cred_path()（即 ct-base/config/mysql.dat，不存在则创建）。
    """
    path = os.path.expanduser(cred_path) if cred_path else default_cred_path()
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    store = _read_store(path)
    store[name] = _obf_encode(str(plain))
    with open(path, "w", encoding="utf-8") as f:
        json.dump(store, f, ensure_ascii=False, indent=2)
    try:
        os.chmod(path, 0o600)
    except Exception:
        pass
    return path


__all__ = [
    "OBFUSCATION_KEY", "EMBEDDED_SECRETS",
    "HOST_ENV", "PORT_ENV", "USER_ENV", "PASSWORD_ENV", "DATABASE_ENV",
    "CRED_PATH_ENV", "DEFAULT_HOST", "DEFAULT_PORT", "DEFAULT_USER",
    "DEFAULT_DATABASE", "DEFAULT_CRED_PATH",
    "discover_cred_paths", "default_cred_path",
    "get_secret", "get_mysql_host", "get_mysql_port", "get_mysql_user",
    "get_mysql_password", "get_mysql_database", "get_mysql_config",
    "has_password", "store_secret",
]
