#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
scripts/llm_verify.py — 抽取表 study 标签 LLM 复核门禁（2026-12-08）

目的：解决 pdf_extractor 的 study 标签误抓（组名/亚组/终点名被当独立研究名）。
实测依据：_pdf_benchmark/REPORT.md §8 —— 保守二分类提示词 30/30，precision 100%
（小样本合成用例，非金标准）；真实 PDF 表格 7 行配对与原文逐字一致。

设计红线（与 MA 零猜测口径一致）：
  1. **LLM 不碰数值**。只判定 study 标签是否为可独立标识的研究名，不产出/修改任何
     效应量、CI、样本量。数值仍由 pdf_extractor 从原文逐字定位。
  2. **宁可少、准确率高**。REJECT 行从主表移到独立 .llm_rejected.csv（可逆、可审计），
     不进合并；只有 STUDY 放行。
  3. **不静默放行**。LLM 通道全失败时：默认将行标 `llm_unavailable` 并保留在主表、
     在 provenance 显著警告（人工必须确认）；--strict 时按 REJECT 处理。
  4. **不替代人工闸**。本脚本不设 verified_by_human，输出表仍需 extract_assist stamp --confirm。
  5. **不动现有文件**。新增独立脚本；不改 pdf_extractor.py / features.py /
     extraction_guard.py 的既有逻辑（另一个任务刚改完，避免冲突）。

用法：
  python llm_verify.py --csv <table.csv> [--out <out.csv>] [--rejected <rej.csv>]
                       [--dry-run] [--strict] [--timeout 25]
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
from collections import Counter

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.normpath(os.path.join(HERE, ".."))
ADAPTERS = os.path.join(ROOT, "adapters")
for p in (HERE, ADAPTERS):
    if p not in sys.path:
        sys.path.insert(0, p)

# 保守门禁提示词：PoC 30/30，消除边界误判（全大写 PLACEBO / 嵌套试验名短语）
# v1（2026-12-08）：二分类，放行逻辑不变（precision 100%，禁止改动放行条件）。
# v2（2026-12-15，双轨原则）：在保持同一放行门槛的前提下，追加中性类别与置信度，
#   让被 REJECT 的行也带"它是什么"进入交付层——规则层仍保守，交付层可全量呈现由人裁决。
SYSTEM_PROMPT = """你是临床试验文献数据审核员，执行严格门禁。只有你能百分之百确定这是"独立研究/文献的唯一标识"时才放行。
放行（STUDY）的充分条件：
  1) 作者姓氏 + 4位年份，如 "Smith 2020"、"Kadowaki 2021"；或
  2) 公认的随机对照试验专名，且是完整试验名，如 "EMPA-REG OUTCOME"、"DAPA-CKD trial"、"FOURIER trial"。
一律拒绝（REJECT）：
  - 任何组别/亚组/终点/统计量名（placebo、Male、≤65 yr、HHF、Risk ratio…）
  - 任何"in the X trial / during the X study"这类嵌套在句子里的短语——即使含试验名也不要放行
  - 任何页码、题录、描述性短语、位置标记（HR (p3)）
  - 任何你有一点犹豫的标签

在无条件输出 label 之外，再给出中性类别（仅作交付标注，不改变放行门槛）：
  category ∈ {author_year, named_trial, group_label, subgroup, outcome,
              nested_trial_phrase, statistic, citation, locator, descriptor, other}
  confidence ∈ {high, medium, low}  —— 你对 category 判断的把握，不影响 label 的保守门槛。
只输出 JSON：{"label":"STUDY|REJECT","category":"<上述之一>","confidence":"high|medium|low","reason":"不超过10字"}。不要输出其他内容。"""
PROMPT_VERSION = "conservative-v2-dualtrack"

# 旧版提示词：回归/对照用，放行条件与新版完全相同，仅无类别字段
SYSTEM_PROMPT_V1 = """你是临床试验文献数据审核员，执行严格门禁。只有你能百分之百确定这是"独立研究/文献的唯一标识"时才放行。
放行（STUDY）的充分条件：
  1) 作者姓氏 + 4位年份，如 "Smith 2020"、"Kadowaki 2021"；或
  2) 公认的随机对照试验专名，且是完整试验名，如 "EMPA-REG OUTCOME"、"DAPA-CKD trial"、"FOURIER trial"。
一律拒绝（REJECT）：
  - 任何组别/亚组/终点/统计量名（placebo、Male、≤65 yr、HHF、Risk ratio…）
  - 任何"in the X trial / during the X study"这类嵌套在句子里的短语——即使含试验名也不要放行
  - 任何页码、题录、描述性短语、位置标记（HR (p3)）
  - 任何你有一点犹豫的标签
只输出 JSON：{"label":"STUDY|REJECT","reason":"不超过10字"}。不要输出其他内容。"""

VALID_CATEGORIES = {"author_year", "named_trial", "group_label", "subgroup", "outcome",
                    "nested_trial_phrase", "statistic", "citation", "locator", "descriptor", "other"}

NR_VALUES = {"", "nr", "na", "nan", "none", "n/a", "not reported", "未报道", "未报告"}


def _call_llm(label, timeout=25, system=None):
    """调 LLM 判定单个标签。

    返回 (verdict, reason, status, category, confidence)。
    status ∈ ok/parse_fail/unavailable；category/confidence 为 v2 新增的中性标注，
    旧格式 JSON（无这两个字段）返回 ('other','low')，放行 verdict 逻辑与 v1 完全一致。
    """
    system = system or SYSTEM_PROMPT
    try:
        from llm_client import expand
    except ImportError:
        return None, "llm_client unavailable", "unavailable", "other", "low"
    try:
        reply = expand("标签：%s" % label, timeout=timeout, system=system)
    except Exception as e:  # noqa: BLE001 - LLM 通道任何异常都不得中断抽取
        return None, "llm error: %s" % type(e).__name__, "unavailable", "other", "low"
    if not reply:
        return None, "no reply", "unavailable", "other", "low"
    m = re.search(r"\{[^{}]*\}", reply)
    if not m:
        return None, "bad format", "parse_fail", "other", "low"
    try:
        d = json.loads(m.group(0))
    except Exception:  # noqa: BLE001
        return None, "bad json", "parse_fail", "other", "low"
    v = str(d.get("label", "")).strip().upper()
    if v not in {"STUDY", "REJECT"}:
        return None, "unknown label: %s" % v[:20], "parse_fail", "other", "low"
    # v2 中性标注：只接受受控词表内的 category，置信度限三档；不合法回落默认值
    cat = str(d.get("category", "")).strip().lower()
    if cat not in VALID_CATEGORIES:
        cat = "other"
    conf = str(d.get("confidence", "")).strip().lower()
    if conf not in {"high", "medium", "low"}:
        conf = "low"
    return v, str(d.get("reason", ""))[:40], "ok", cat, conf


def _prov_path(csv_path):
    return csv_path + ".provenance.json"


def run(csv_path, out_path=None, rejected_path=None, dry_run=False,
        strict=False, timeout=25):
    if not os.path.exists(csv_path):
        print("[ERROR] 找不到 %s" % csv_path)
        return 2

    with open(csv_path, encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        fields = list(reader.fieldnames or [])
        rows = list(reader)
    if "study" not in fields:
        print("[ERROR] CSV 缺 study 列，无法复核")
        return 2

    out_path = out_path or csv_path.replace(".csv", ".llm_verified.csv")
    rejected_path = rejected_path or csv_path.replace(".csv", ".llm_rejected.csv")

    # 按唯一标签判定，避免同一研究重复调用 LLM
    labels = []
    seen = set()
    for r in rows:
        s = (r.get("study") or "").strip()
        if s.lower() in NR_VALUES or s in seen:
            continue
        seen.add(s)
        labels.append(s)

    print("[INFO] 待复核唯一标签 %d 个（表内 %d 行）；dry_run=%s strict=%s"
          % (len(labels), len(rows), dry_run, strict))

    verdicts = {}
    for i, s in enumerate(labels, 1):
        v, why, status, cat, conf = _call_llm(s, timeout=timeout)
        if status == "ok":
            verdicts[s] = {"label": v, "reason": why, "status": "ok",
                           "category": cat, "confidence": conf}
        elif status == "parse_fail":
            # 格式异常：重试一次；仍失败按 unavailable 处理（不静默当作 REJECT）
            v2, why2, st2, cat2, conf2 = _call_llm(s, timeout=timeout)
            if st2 == "ok":
                verdicts[s] = {"label": v2, "reason": why2, "status": "ok",
                               "category": cat2, "confidence": conf2}
            else:
                verdicts[s] = {"label": "REJECT" if strict else "KEEP",
                               "reason": "parse_fail: %s" % why2, "status": "parse_fail",
                               "category": "other", "confidence": "low"}
        else:
            verdicts[s] = {"label": "REJECT" if strict else "KEEP",
                           "reason": "llm unavailable: %s" % why, "status": "unavailable",
                           "category": "other", "confidence": "low"}
        print("  [%d/%d] %-40s -> %s (%s) [%s/%s]" % (i, len(labels), s[:40],
                                                verdicts[s]["label"], verdicts[s]["reason"],
                                                verdicts[s]["category"], verdicts[s]["confidence"]))

    kept, rejected = [], []
    for r in rows:
        s = (r.get("study") or "").strip()
        v = verdicts.get(s)
        if v and v["label"] == "REJECT":
            # 双轨：REJECT 不丢信息——保留行 + 中性类别/置信度/理由，交交付层全量呈现由人裁决
            r2 = dict(r)
            r2["_llm_reject_reason"] = v["reason"]
            r2["_llm_category"] = v.get("category", "other")
            r2["_llm_confidence"] = v.get("confidence", "low")
            rejected.append(r2)
        else:
            r2 = dict(r)
            if v:
                r2["_llm_category"] = v.get("category", "other")
                r2["_llm_confidence"] = v.get("confidence", "low")
            kept.append(r2)

    counts = Counter(v["label"] for v in verdicts.values())
    statuses = Counter(v["status"] for v in verdicts.values())
    print("\n[RESULT] 标签判定：STUDY=%d REJECT=%d KEEP(LLM不可用)=%d"
          % (counts["STUDY"], counts["REJECT"], counts["KEEP"]))
    print("[RESULT] 行：保留 %d / 移出 %d（主表 -> %s）" % (len(kept), len(rejected), rejected_path))
    if statuses["unavailable"] or statuses["parse_fail"]:
        print("[WARN] LLM 异常 %d 项（unavailable=%d, parse_fail=%d）：%s"
              % (statuses["unavailable"] + statuses["parse_fail"],
                 statuses["unavailable"], statuses["parse_fail"],
                 "已按 REJECT 处理" if strict else "已保留但必须人工确认"))

    if dry_run:
        print("[DRY-RUN] 未写文件")
        return 0

    def _write(path, data, cols):
        with open(path, "w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
            w.writeheader()
            w.writerows(data)

    _write(out_path, kept, fields + ["_llm_category", "_llm_confidence"])
    if rejected:
        _write(rejected_path, rejected,
               fields + ["_llm_reject_reason", "_llm_category", "_llm_confidence"])

    # provenance 同伴文件：复制原 prov（若存在），追加 llm_verification 审计块
    src_prov = _prov_path(csv_path)
    prov = {}
    if os.path.exists(src_prov):
        try:
            prov = json.load(open(src_prov, encoding="utf-8"))
        except Exception as e:  # noqa: BLE001
            print("[WARN] 原 provenance 解析失败（%s），新建审计块" % e)
            prov = {}
    prov["llm_verification"] = {
        "enabled": True,
        "prompt_version": PROMPT_VERSION,
        "model_source": "adapters/llm_client.py",
        "policy": "规则层保守(仅 STUDY 放行)；双轨交付：REJECT->独立可逆文件 + 中性"
                  "category/confidence/理由，交付层全量呈现由人裁决；"
                  "LLM unavailable->KEEP+warn (or REJECT with --strict)",
        "summary": {"unique_labels": len(labels), "rows_in": len(rows),
                    "rows_kept": len(kept), "rows_rejected": len(rejected),
                    "verdict_study": counts["STUDY"], "verdict_reject": counts["REJECT"],
                    "verdict_keep": counts["KEEP"],
                    "status_unavailable": statuses["unavailable"],
                    "status_parse_fail": statuses["parse_fail"]},
        "per_label": verdicts,
        "out_csv": out_path,
        "rejected_csv": rejected_path if rejected else "",
        "note": "LLM 只判定 study 标签，不碰数值。本脚本不设 verified_by_human；"
                "输出表仍须 extract_assist stamp --confirm 方可进合并。",
    }
    # 关键：若源表已 stamp，复核后的新表必须撤销该标记（行集变了）
    if prov.get("verified_by_human"):
        prov["verified_by_human"] = False
        prov["note"] = (prov.get("note", "") +
                        " | llm_verify 变更后行集改变，已撤销 verified_by_human，需重新核验。")
    with open(_prov_path(out_path), "w", encoding="utf-8") as f:
        json.dump(prov, f, ensure_ascii=False, indent=2)

    print("[OK] 复核后主表 -> %s" % out_path)
    print("[OK] 审计 provenance -> %s" % _prov_path(out_path))
    if rejected:
        print("[OK] 被拒行（可逆）-> %s" % rejected_path)
    return 0


def main():
    ap = argparse.ArgumentParser(description="study 标签 LLM 保守复核（宁可少、准确率高）")
    ap.add_argument("--csv", required=True, help="待复核抽取表")
    ap.add_argument("--out", help="复核后主表（默认 <name>.llm_verified.csv）")
    ap.add_argument("--rejected", help="被拒行文件（默认 <name>.llm_rejected.csv）")
    ap.add_argument("--dry-run", action="store_true", help="只报告不写文件")
    ap.add_argument("--strict", action="store_true",
                    help="LLM 不可用/解析失败时按 REJECT 处理（默认 KEEP+警告）")
    ap.add_argument("--timeout", type=int, default=25, help="单次 LLM 超时秒数")
    a = ap.parse_args()
    sys.exit(run(a.csv, a.out, a.rejected, a.dry_run, a.strict, a.timeout))


if __name__ == "__main__":
    main()
