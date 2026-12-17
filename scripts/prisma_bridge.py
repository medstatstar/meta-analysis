#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
prisma_bridge.py — ct-literature (.merged.json) → meta-analysis `prisma_flow` params.

This is the *only* sanctioned glue between the two skills' PRISMA representations.
It reads the machine PRISMA screen block that `ct-literature`'s `screen_prisma.py`
writes into `.merged.json`, then produces a request envelope that the
meta-analysis `prisma_flow` task (metagear::plot_PRISMA) can consume directly.

Field mapping (see review_workflow.md §1.x for the full rationale):

  AUTO-FILLED (derivable from ct-literature output, no human judgement):
    screened        <- identified_records   (post-dedup total, all title/abstract screened)
    excluded_title  <- excluded_records      (title/abstract rule-excluded)
    records         <- identified_records + duplicates_removed  (raw pre-dedup DB total)
    duplicates      <- duplicates_removed    (item-1 count; REQUIRES_MANUAL if absent)

  REQUIRES MANUAL (cannot be automated — full-text / eligibility / final inclusion):
    other_sources   hand-search, citation chasing, etc.
    assessed        full-text articles assessed for eligibility
    excluded_elig    full-text exclusions (with reasons)
    included         studies FINALLY included in the meta-analysis
    reports          reports of included studies (optional; only if != included)

CRITICAL SEMANTIC GUARD
-----------------------
ct-literature's `included_records` is the count that *passed the machine
title/abstract screen* — it is NOT the number of studies finally included in the
review. Under no circumstance is it mapped to `included`. It MAY be surfaced as a
*suggestion* for `assessed` (records proceeding to full-text) but must be
confirmed by human review before use. Mapping it directly to `included` would
silently produce a methodologically wrong PRISMA diagram.
"""
import argparse
import json
import os
import sys

# Manual fields the bridge never auto-fills (full-text / eligibility / final).
MANUAL_FIELDS = ("other_sources", "assessed", "excluded_elig", "included", "reports")
# Auto fields derived from the ct-literature prisma block.
AUTO_FROM_STAGE = {
    "screened": "identified_records",
    "excluded_title": "excluded_records",
}

# 2026-12-12 单语化：所有面向用户的文案按语言取，不再中英并列。
def _lang(code=None):
    s = str(code or "").lower()
    if s.startswith("zh"):
        return "zh"
    if s.startswith("en"):
        return "en"
    return "zh"


_T = {
    "zh": {
        "disclaimer": (
            "⚠️ 机器初筛，非人工终审。\n"
            "   ct-literature 的筛选为规则初筛（无 LLM），其 included_records 仅代表「通过标题/摘要\n"
            "   机器初筛的记录数」，而非「最终纳入 Meta 分析的研究数」。\n"
            "   - 标 [MANUAL] 的字段必须由人工补全后方可出图；\n"
            "   - assessed 的参考值来自机器初筛通过数，须人工确认全文评估数后再用；\n"
            "   - included 绝对不可由机器初筛数直接映射（否则产出方法学错误的流程图）。\n"
            "   本流程图仅随人工录入的全文评估 / 资格判定数有效。"
        ),
        "err_no_prisma": (
            "[ERROR] %s 不含 `prisma` 块。请先用 ct-literature 的 screen_prisma.py "
            "生成 PRISMA 初筛结果（或加 --prisma 重跑 ct_literature）。"),
        "report_title": "=== PRISMA 字段桥接报告 ===",
        "ref_assessed": (
            "参考：机器初筛通过数(included_records)=%d，可作为 assessed 初值，"
            "须人工确认全文评估数。"),
        "dup_missing": "ct-literature 未报告 duplicates_removed；请人工补填",
        "records_no_dup": "identified_records（缺 duplicates，尚未加回去，请人工核对 raw 总数）",
        "manual_provided": "用户显式提供 (--manual/--set)",
        "manual_assessed": "需人工填入全文评估数；参考值(机器初筛通过)=%d，须确认",
        "manual_generic": "需人工补全（全文/其他来源/最终纳入）",
        "warn_bad_set": "[WARN] 忽略非法 --set: %s",
        "ok_written": "[OK] 请求信封已写出 -> %s",
        "action_blank": "[ACTION] 以下字段仍为 0（需人工补全后才能出图）: %s",
    },
    "en": {
        "disclaimer": (
            "⚠️ MACHINE SCREEN — NOT A SUBSTITUTE FOR HUMAN FINAL REVIEW.\n"
            "   ct-literature screening is rule-based (no LLM); its included_records means only "
            "the number of records passing the title/abstract\n"
            "   machine screen — NOT the number of studies finally included in the Meta-analysis.\n"
            "   - Fields marked [MANUAL] must be completed by a human before the diagram is drawn;\n"
            "   - the suggested value for assessed comes from the machine screen pass count; "
            "confirm the full-text assessment count before use;\n"
            "   - included must never be mapped directly from the machine screen count "
            "(that would produce a methodologically wrong flow diagram).\n"
            "   This diagram is only as valid as the human-entered full-text / eligibility counts."
        ),
        "err_no_prisma": (
            "[ERROR] %s has no `prisma` block. First run ct-literature's screen_prisma.py "
            "to generate PRISMA screening results (or re-run ct_literature with --prisma)."),
        "report_title": "=== PRISMA field bridge report ===",
        "ref_assessed": (
            "Reference: machine-screen pass count (included_records)=%d; can seed assessed, "
            "but the full-text assessment count must be confirmed by a human."),
        "dup_missing": "ct-literature did not report duplicates_removed; please supply it manually",
        "records_no_dup": (
            "identified_records (duplicates missing, not added back; verify the raw total manually)"),
        "manual_provided": "explicitly supplied by user (--manual/--set)",
        "manual_assessed": (
            "full-text assessment count must be entered manually; reference (machine screen pass)=%d, "
            "confirm before use"),
        "manual_generic": "must be completed manually (full text / other sources / final inclusion)",
        "warn_bad_set": "[WARN] ignoring invalid --set: %s",
        "ok_written": "[OK] request envelope written -> %s",
        "action_blank": "[ACTION] the following fields are still 0 (complete manually before drawing): %s",
    },
}

# 向后兼容：模块级 T / DISCLAIMER 为默认语言（zh）；各入口按显式 lang 取 _T[_lang(lang)]。
T = _T["zh"]
DISCLAIMER = T["disclaimer"]


def _load_prisma(merged_path, lang="zh"):
    with open(merged_path, encoding="utf-8") as f:
        data = json.load(f)
    prisma = data.get("prisma")
    if not isinstance(prisma, dict):
        raise SystemExit(_T[_lang(lang)]["err_no_prisma"] % merged_path)
    return prisma


def _stage_count(prisma, stage_name):
    for s in prisma.get("stages", []):
        if s.get("stage") == stage_name:
            return int(s.get("count", 0))
    return None


def build_params(merged_path, manual=None, design="cinnamonMint", lang="zh"):
    """Return (params, mapping_report) for the meta-analysis prisma_flow task.

    `manual` is a dict of override values for MANUAL_FIELDS (or any field).
    """
    t = _T[_lang(lang)]
    manual = dict(manual or {})
    prisma = _load_prisma(merged_path, lang)

    identified = _stage_count(prisma, "identified_records") or 0
    excluded = _stage_count(prisma, "excluded_records") or 0
    included_machine = _stage_count(prisma, "included_records") or 0
    duplicates = prisma.get("duplicates_removed")

    params = {}
    mapping = {}

    # --- AUTO: derived without human judgement ---
    params["screened"] = identified
    mapping["screened"] = ("AUTO", "ct-literature identified_records (post-dedup total)")

    params["excluded_title"] = excluded
    mapping["excluded_title"] = ("AUTO", "ct-literature excluded_records (title/abstract)")

    if duplicates is not None:
        params["duplicates"] = int(duplicates)
        mapping["duplicates"] = ("AUTO", "ct-literature duplicates_removed (item-1 count)")
        params["records"] = identified + int(duplicates)
        mapping["records"] = ("AUTO", "identified_records + duplicates_removed (raw pre-dedup DB total)")
    else:
        params["duplicates"] = 0
        mapping["duplicates"] = ("MANUAL", t["dup_missing"])
        params["records"] = identified
        mapping["records"] = ("AUTO", t["records_no_dup"])

    # --- MANUAL: must be supplied by human review ---
    suggested_assessed = included_machine  # machine screen pass → entering full-text
    for fld in MANUAL_FIELDS:
        if fld in manual:
            params[fld] = int(manual[fld])
            mapping[fld] = ("MANUAL", t["manual_provided"])
        else:
            params[fld] = 0
            if fld == "assessed":
                mapping[fld] = ("MANUAL", t["manual_assessed"] % suggested_assessed)
            else:
                mapping[fld] = ("MANUAL", t["manual_generic"])

    params["design"] = design
    return params, mapping, suggested_assessed


def render_report(params, mapping, suggested_assessed, merged_path, lang="zh"):
    t = _T[_lang(lang)]
    lines = []
    lines.append(t["report_title"])
    lines.append("source: %s" % merged_path)
    lines.append("")
    lines.append("%-14s %-7s %-9s %s" % ("FIELD", "VALUE", "SOURCE", "NOTE"))
    lines.append("-" * 78)
    order = ["records", "other_sources", "duplicates", "screened", "excluded_title",
             "assessed", "excluded_elig", "included", "reports"]
    for fld in order:
        src, note = mapping.get(fld, ("?", ""))
        lines.append("%-14s %-7s %-9s %s" % (fld, params.get(fld, 0), src, note))
    lines.append("")
    if suggested_assessed:
        lines.append(t["ref_assessed"] % suggested_assessed)
    lines.append("")
    lines.append(t["disclaimer"])
    return "\n".join(lines)


def main():
    # CLI help 也按语言：先从 argv 预读 --lang，再构造 parser。
    _pre = "zh"
    for _i, _a in enumerate(sys.argv):
        if _a == "--lang" and _i + 1 < len(sys.argv):
            _pre = sys.argv[_i + 1]
    _en = (_lang(_pre) == "en")
    ap = argparse.ArgumentParser(description=(
        "ct-literature .merged.json → meta-analysis prisma_flow 参数桥接" if not _en else
        "Bridge ct-literature .merged.json → meta-analysis prisma_flow params."))
    ap.add_argument("--lang", default="zh", choices=("zh", "en"),
                    help="output language (zh/en)" if _en else "输出语言（zh/en）")
    ap.add_argument("--merged", required=True,
                    help="path to the ct-literature .merged.json" if _en
                    else "ct-literature .merged.json 路径")
    ap.add_argument("--manual",
                    help="manual-field JSON file, e.g. {\"assessed\":890,\"included\":42}" if _en
                    else "手动字段 JSON 文件，如 {\"assessed\":890,\"included\":42}")
    ap.add_argument("--set", action="append", default=[], metavar="field=value",
                    help="inline override, repeatable, e.g. --set assessed=890" if _en
                    else "内联覆盖，可重复，如 --set assessed=890")
    ap.add_argument("--design", default="cinnamonMint",
                    help="prisma_flow colour scheme" if _en else "prisma_flow 配色方案")
    ap.add_argument("--out", default="prisma_flow_request.json",
                    help="request-envelope JSON (for the endpoint / local engine)" if _en
                    else "输出请求信封 JSON（供引擎消费）")
    args = ap.parse_args()
    t = _T[_lang(args.lang)]

    manual = {}
    if args.manual:
        with open(args.manual, encoding="utf-8") as f:
            manual.update(json.load(f))
    for kv in args.set:
        if "=" not in kv:
            print(t["warn_bad_set"] % kv); continue
        k, v = kv.split("=", 1)
        try:
            manual[k.strip()] = int(v.strip())
        except ValueError:
            manual[k.strip()] = v.strip()

    params, mapping, suggested = build_params(args.merged, manual=manual,
                                              design=args.design, lang=args.lang)
    envelope = {
        "task": "prisma_flow",
        "data": {},
        "params": params,
        "_bridge": {
            "source": "ct-literature .merged.json",
            "disclaimer": t["disclaimer"],
            "mapping": {k: v[0] for k, v in mapping.items()},
            "suggested_assessed_from_machine_screen": suggested,
        },
    }
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(envelope, f, ensure_ascii=False, indent=2)

    print(render_report(params, mapping, suggested, args.merged, lang=args.lang))
    print("\n" + t["ok_written"] % args.out)
    # 若有 MANUAL 字段仍为空(0 且未显式提供)，提示用户
    blank = [k for k in MANUAL_FIELDS if params.get(k, 0) == 0 and k not in manual]
    if blank:
        print(t["action_blank"] % ", ".join(blank))


if __name__ == "__main__":
    main()
