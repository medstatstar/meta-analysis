#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
git_guard.py — meta-analysis 提交时安全闸门（2026-12-17 建立）

背景 / Root cause
-----------------
2026-11-24 一次 `git add -f` 把整套 Coze 后端源码（157 文件，含明文 Base 标识符）
强制纳入版本库，绕过了 .gitignore。由于 .gitignore 对已跟踪文件无效、且
.gitattributes 当时无 export-ignore，这批文件差点随三平台发布进入公开仓库。
本脚本是「提交时」闸门，专门堵住这类强制提交，与 ct-base 的发布时
publish_secret_scan.py 互补。

检测项（命中即 exit 1，阻止 commit）
-----------------------------------
  G1 命中 ignore 却被 staged：本次暂存文件中若含被 .gitignore 排除的路径，
     唯一成因是 `git add -f`——直接阻止。这是 2026-11-24 事故的精确信号。
  G2 后端/内部目录：adapters/coze/、coze_cases/、coze_out/ 等已定义禁区路径。
  G3 已知凭据形态：飞书 Base app_token（Pog0b 前缀长串）、私钥头、真密钥特征值。
     注意：只匹配形态模式，绝不内嵌真实 token 值（避免本脚本本身成为泄露源）。

退出码
------
  0  通过
  1  命中红线，阻止提交
  2  脚本自身错误（git 不可用等）——fail-closed，同样阻止提交

设计纪律
--------
  - 只读暂存区与 .gitignore，绝不改写任何文件。
  - 输出绝不打印命中的凭据明文，仅显示路径 + 脱敏形态。
  - 唯一豁免：环境变量 META_GIT_GUARD_BYPASS=1，供确知安全的极少数场景
    （如本脚本自身要提交 ignore 内的守卫钩配置）显式跳过，且会大声告警。
"""

from __future__ import annotations

import os
import re
import subprocess
import sys

# G1: 允许豁免（须显式设 env，且仅限本仓库维护场景）
BYPASS_ENV = "META_GIT_GUARD_BYPASS"

# G2: 禁止进入版本库的路径前缀（与 .gitignore / .gitattributes 对齐）
FORBIDDEN_PREFIXES = (
    "adapters/coze/",
    "adapters/coze_cases/",
    "adapters/coze_out/",
    "adapters/tests/",
    "workbench/publish/",
    "tests/",
)

# G3: 凭据形态模式（只写形态，不写真实值）
SECRET_PATTERNS = (
    ("飞书 Base app_token", re.compile(r"\bPog0b[A-Za-z0-9]{18,}\b")),
    ("飞书 open-apis token", re.compile(r"\bcli_[a-z0-9]{16,}\b")),
    ("GitHub PAT", re.compile(r"\bghp_[A-Za-z0-9]{20,}\b")),
    ("OpenAI key", re.compile(r"\bsk-[A-Za-z0-9]{20,}\b")),
    ("AWS access key", re.compile(r"\bAKIA[A-Z0-9]{16}\b")),
    ("私钥 PEM 头", re.compile(r"BEGIN (RSA |EC |OPENSSH )?PRIVATE KEY")),
)


def _git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], capture_output=True, text=True, encoding="utf-8", errors="replace"
    )


def staged_files() -> list[str]:
    """本次暂存的新增/修改/重命名文件（排除删除）。"""
    cp = _git("diff", "--cached", "--name-only", "--diff-filter=ACMR")
    if cp.returncode != 0:
        raise RuntimeError(cp.stderr.strip() or "git diff --cached failed")
    return [ln.strip() for ln in cp.stdout.splitlines() if ln.strip()]


def check_g1_ignored_staged(files: list[str]) -> list[str]:
    """命中 .gitignore 却被 staged 的文件 = 被 git add -f 强制纳入。"""
    hits: list[str] = []
    for path in files:
        cp = _git("check-ignore", "--no-index", "-q", path)
        if cp.returncode == 0:  # 0 = 命中 ignore 规则
            hits.append(path)
    return hits


def check_g2_forbidden(files: list[str]) -> list[str]:
    return [p for p in files if p.startswith(FORBIDDEN_PREFIXES)]


def check_g3_secrets(files: list[str]) -> list[tuple[str, str]]:
    """对暂存的文本文件内容做形态扫描（只报路径，不打印命中内容）。"""
    hits: list[tuple[str, str]] = []
    for path in files:
        try:
            blob = _git("show", f":{path}")
        except Exception:
            continue
        if blob.returncode != 0:
            continue
        text = blob.stdout
        if "\x00" in text:  # 二进制跳过
            continue
        for label, pattern in SECRET_PATTERNS:
            if pattern.search(text):
                hits.append((path, label))
    return hits


def main() -> int:
    if os.environ.get(BYPASS_ENV) == "1":
        print("[git_guard] ⚠️  已通过环境变量显式跳过安全闸门——请确认你清楚自己在做什么。")
        return 0

    try:
        files = staged_files()
    except Exception as exc:
        print(f"[git_guard] ❌ 无法读取暂存区（fail-closed）：{exc}", file=sys.stderr)
        return 2

    if not files:
        return 0

    violations: list[str] = []

    g1 = check_g1_ignored_staged(files)
    if g1:
        violations.append("G1 命中 .gitignore 却被强制暂存（疑似 git add -f）：")
        violations += [f"    - {p}" for p in g1[:20]]
        if len(g1) > 20:
            violations.append(f"    ... 另有 {len(g1) - 20} 个")

    g2 = check_g2_forbidden(files)
    if g2:
        violations.append("G2 禁止入库的后端/内部目录：")
        violations += [f"    - {p}" for p in g2[:20]]
        if len(g2) > 20:
            violations.append(f"    ... 另有 {len(g2) - 20} 个")

    g3 = check_g3_secrets(files)
    if g3:
        violations.append("G3 疑似凭据（仅列路径与类型，值已脱敏）：")
        violations += [f"    - {p}  [{label}]" for p, label in g3[:20]]
        if len(g3) > 20:
            violations.append(f"    ... 另有 {len(g3) - 20} 个")

    if violations:
        print("[git_guard] ❌ 提交被阻止——检测到以下安全红线：")
        for line in violations:
            print(line)
        print(f"\n暂存文件总数={len(files)}。请移除上述文件后重试；")
        print(f"若确属安全例外，用 {BYPASS_ENV}=1 git commit ... 显式跳过。")
        return 1

    print(f"[git_guard] ✓ 通过（暂存 {len(files)} 文件，无 ignore 强制项 / 禁区路径 / 凭据形态）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
