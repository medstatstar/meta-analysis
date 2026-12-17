#!/bin/sh
# meta-analysis pre-commit 安全闸门 wrapper（随仓库分发的唯一真源）
# 由 scripts/install_git_guard.py 复制到 .git/hooks/pre-commit。
# 守卫逻辑本体：scripts/git_guard.py（Python）。
PYTHON="C:/Tools/anaconda3/python.exe"
GUARD="$(git rev-parse --show-toplevel)/scripts/git_guard.py"
if [ -f "$GUARD" ]; then
    "$PYTHON" "$GUARD"
    exit $?
fi
echo "[git_guard] ❌ 守卫脚本缺失：$GUARD —— 拒绝提交（fail-closed）" >&2
exit 1
