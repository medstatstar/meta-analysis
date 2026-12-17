#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""按钮语义类登记闸门（全流程 UI 标准化 P2-2）。

对照 CT-Base §30.1 / §21.5 的语义分级，登记 meta-analysis 工作台允许使用的
按钮语义类。发现未登记的新语义类（可能是随手造的补丁类）即告警，防止本轮
标准化成果被后续零散改动重新碎片化。

用法：
    python scripts/ui_class_guard.py            # 检查，退出码 0=通过 1=发现未登记类
    python scripts/ui_class_guard.py --verbose  # 打印完整统计
"""
import argparse
import re
import sys
from pathlib import Path

# 允许的按钮语义类（§30.1 语义分级 + §21.5 动作族）
# 说明：violet 存量档用本档等价类名，不触发 B 档 :not(.wb-btn-ghost) 陷阱（见 notes）
ALLOWED_BUTTON_CLASSES = {
    "btn-ghost",        # 次级（§30.1）≈ 规范 .wb-btn-ghost
    "btn-approve",      # 审批门主操作（§21.5 批准=放行）
    "btn-revise",       # 审批门次操作（§21.5 修订）
    "btn-rewind",       # 回退重跑动作族（§21.5 打回/回退）
    "btn-mini",         # 紧凑工具按钮（表内行操作，形态类）
    "btn-stop-dl",      # 中断下载（破坏性，§30.1 danger 语义）
    "btn-skip",         # 跳过（次要动作）
}

# 纯标记/id 钩子类：出现在 class 属性里但不承载样式语义，不纳入登记约束
MARKER_CLASSES = {
    "btn-a", "btn-b", "btn-c",              # 分支选择标记
    "btn-cancel-dl", "btn-cancel-review",   # 中断按钮的 JS id 钩子
    "btn-help", "btn-new", "btn-row",       # 结构/钩子类
    "btn-run", "btn-start",                 # 启动按钮钩子
    "btn-submit-revise",                    # 提交修订钩子
    "btn-a3jump", "btn-a4prev",             # 阶段跳转钩子
    "btn-a4add", "btn-a4match-go",          # A4 操作钩子
    "btn-a4pdf-go", "btn-b1upload",         # PDF/上传操作钩子
}

WORKSPACE = Path(__file__).resolve().parent.parent / "workbench"


def scan(verbose=False):
    app_js = (WORKSPACE / "app.js").read_text(encoding="utf-8")
    css = (WORKSPACE / "workbench.css").read_text(encoding="utf-8")

    used = set(re.findall(r"\bbtn-[a-z][a-z0-9-]*", app_js))
    defined = set(re.findall(r"\.btn-[a-z][a-z0-9-]*", css))
    defined = {d.lstrip(".") for d in defined}

    unknown = sorted(used - ALLOWED_BUTTON_CLASSES - MARKER_CLASSES)
    undefined_styles = sorted((used & ALLOWED_BUTTON_CLASSES) - defined)

    if verbose:
        print("按钮语义类登记检查")
        print("  app.js 使用的 btn-* 类:", ", ".join(sorted(used)))
        print("  已登记:", ", ".join(sorted(ALLOWED_BUTTON_CLASSES)))
        print("  标记类（豁免）:", ", ".join(sorted(MARKER_CLASSES)))

    ok = True
    if unknown:
        ok = False
        print("[FAIL] 发现未登记的按钮语义类（疑似新增补丁类，需评审后登记）：")
        for c in unknown:
            print("   -", c)
    else:
        print("[OK] 无未登记的按钮语义类")

    if undefined_styles:
        ok = False
        print("[FAIL] 登记的语义类缺少 CSS 定义：")
        for c in undefined_styles:
            print("   -", c)
    else:
        print("[OK] 全部登记类均有 CSS 定义")

    return 0 if ok else 1


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args()
    sys.exit(scan(args.verbose))
