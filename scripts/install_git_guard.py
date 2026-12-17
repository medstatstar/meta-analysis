#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
install_git_guard.py — 安装 / 复原 meta-analysis 的 pre-commit 安全闸门（2026-12-17）

用途
----
.git/hooks/ 不随 git 分发，新机器 clone 后钩子不存在。本脚本把
scripts/git_guard_hook.sh 复制到 .git/hooks/pre-commit 并置可执行位，
使提交时安全闸门在任何 clone 上都能一键恢复。

用法
----
    python scripts/install_git_guard.py          # 安装
    python scripts/install_git_guard.py --check  # 仅检查是否已安装且一致

设计：只读仓库脚本 + 只写 .git/hooks/pre-commit（本地钩子，非源码），
      绝不修改任何技能源码或凭据文件。
"""

from __future__ import annotations

import argparse
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path


def repo_root() -> Path:
    cp = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    if cp.returncode != 0:
        raise RuntimeError("不在 git 仓库中")
    return Path(cp.stdout.strip())


def main() -> int:
    ap = argparse.ArgumentParser(description="安装 meta-analysis 提交时安全闸门")
    ap.add_argument("--check", action="store_true", help="仅检查是否已安装且内容一致")
    args = ap.parse_args()

    root = repo_root()
    src = root / "scripts" / "git_guard_hook.sh"
    dst = root / ".git" / "hooks" / "pre-commit"

    if not src.exists():
        print(f"[install_git_guard] ❌ 缺少钩子源：{src}", file=sys.stderr)
        return 2

    src_bytes = src.read_bytes()
    installed = dst.exists() and dst.read_bytes() == src_bytes

    if args.check:
        if installed:
            print(f"[install_git_guard] ✓ 已安装且一致：{dst}")
            return 0
        print(f"[install_git_guard] ❌ 未安装或内容不一致：{dst}")
        return 1

    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dst)
    dst.chmod(dst.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    print(f"[install_git_guard] ✓ 已安装 pre-commit 闸门：{dst}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
