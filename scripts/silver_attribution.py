#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""silver_attribution.py — 银标准批量差异归因（P1+）

输入 silver_pipeline.harvest 产出的目录（每篇 XML 快照 TSV + manifest），
对每篇含四格表的 Meta 做自动归因，产出统一差异归因 CSV + 批量裁决表数据 JS。

归因类型（延续 P0 定义）：
  A 我方规则错    —— 用 pdf_extractor 跑表格结构，检测 positional 误映射/多结局混淆
  B Meta 自身矛盾 —— 同一 XML 内表格数字 vs 摘要/脚注总数不一致
  C 口径不同      —— 四格列含义歧义（未标结局/单位/时间点/臂向）

重要：本脚本是**评测集生成**，绝不写入 verified_by_human，不绕过人工核验闸。
所有 A 类都是"候选规则缺陷"，须人工裁决后才驱动规则修改。

依赖：仅标准库 + 同目录 pdf_extractor（可选；缺失时降级为纯结构规则）。
"""
import argparse
import csv
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SKILL_ROOT = os.path.dirname(HERE)
ADAPTERS = os.path.join(SKILL_ROOT, "adapters")
sys.path.insert(0, ADAPTERS)

FRAC_RE = re.compile(r"^\s*(\d[\d,]*)\s*[/／]\s*(\d[\d,]*)\s*$")
INT_RE = re.compile(r"^\d[\d,]*$")


def _load_extractor():
    try:
        import pdf_extractor as px
        return px
    except Exception as e:
        print("[attr] pdf_extractor 不可用，降级为纯结构规则:", e)
        return None


def load_manifest(indir):
    mp = os.path.join(indir, "manifest.json")
    if not os.path.exists(mp):
        return []
    return json.load(open(mp, encoding="utf-8"))


def read_snapshot(tsv_path):
    rows = list(csv.DictReader(open(tsv_path, encoding="utf-8"), delimiter="\t"))
    return rows


def group_by_table(snap_rows):
    out = {}
    for r in snap_rows:
        out.setdefault(r["table_label"], []).append(r)
    return out


def cells_of(tsv_row):
    return [c.strip() for c in tsv_row["cells"].split("|")]


def analyze_table(label, header_cells, body_rows, px=None):
    """对一张候选四格表做 A 类检测，返回 (差异列表, 表格结构摘要)。"""
    diffs = []
    table = [header_cells] + [cells_of(r) for r in body_rows]
    hdr = header_cells
    hdr_joined = " ".join(hdr).lower()
    frac_cols = []
    int_cols = []
    for ci in range(len(hdr)):
        vals = [r[ci] for r in table[1:] if ci < len(r) and r[ci]]
        if not vals:
            continue
        nf = sum(1 for v in vals if FRAC_RE.match(v))
        ni = sum(1 for v in vals if INT_RE.match(v))
        if nf >= max(2, len(vals) * 0.4):
            frac_cols.append(ci)
        if ni >= max(2, len(vals) * 0.7):
            int_cols.append(ci)
    # 整数四格列：表头含 pos/neg 且对应列为整数
    cell_cols = []
    for ci, h in enumerate(hdr):
        hn = re.sub(r"[^a-z0-9]+", "", h.lower())
        if any(k in hn for k in ("tpos", "tneg", "cpos", "cneg", "positive", "negative", "case", "event", "death")) and ci in int_cols:
            if ci not in cell_cols:
                cell_cols.append(ci)
    # --- A 类：用真实提取器复核 ---
    if px is not None:
        try:
            d = px.t_dichot(table, page_no=1)
            m = px.t_multi_endpoint(table, page_no=1)
        except Exception as e:
            d, m = [], []
        # 多结局表被正确拒绝 → 若旧逻辑会 positional 误判则记为 A 类已修复
        if len(m) > 0 and len(d) == 0:
            diffs.append({
                "type": "A", "sub": "多结局列（已修复规则识别）",
                "detail": f"{label}: 检出 {len(m)} 个结局级记录；t_dichot=0（新规则已拒绝 positional 误映射）；列={frac_cols}",
                "evidence": " | ".join(hdr[:8]),
                "iterable": "是（已修复）",
            })
        elif len(d) > 0:
            # 检查输出是否疑似自身对照
            self_ctrl = 0
            for r in d:
                a, b = r.get("ai"), r.get("ci")
                if a and b and a == b:
                    self_ctrl += 1
            if self_ctrl:
                diffs.append({
                    "type": "A", "sub": "疑似自身对照四格",
                    "detail": f"{label}: t_dichot 产出 {len(d)} 行，其中 {self_ctrl} 行两臂数字相同（自身对照）；列={frac_cols}",
                    "evidence": " | ".join(hdr[:8]), "iterable": "是（待复核）",
                })
    # --- C 类：列语义歧义 ---
    if len(frac_cols) >= 2:
        has_endpoint = any(k in hdr_joined for k in
                           ("lesion", "lung", "lymph", "site", "organ", "culture", "level", "visit", "week", "month", "结局", "病变", "部位"))
        has_arm = any(k in hdr_joined for k in
                      ("control", "placebo", "experimental", "vaccine", "treatment", "arm", "group", "对照", "实验", "治疗"))
        if not has_endpoint and not has_arm:
            diffs.append({
                "type": "C", "sub": "列语义未标注",
                "detail": f"{label}: 有 {len(frac_cols)} 个分数列，但表头既无结局词也无臂词，无法判定是'多结局'还是'多臂'",
                "evidence": " | ".join(hdr[:8]), "iterable": "否（需补口径）",
            })
        elif has_endpoint and not has_arm:
            diffs.append({
                "type": "C", "sub": "结局列 vs 臂列歧义",
                "detail": f"{label}: 表头含结局词但无臂词；{len(frac_cols)} 个分数列可能是同一组多部位/多时点",
                "evidence": " | ".join(hdr[:8]), "iterable": "否（需补口径）",
            })
    # 整数四格表：Tpos/Tneg/Cpos/Cneg 类，检查是否标注结局口径
    if len(cell_cols) >= 2:
        has_endpoint = any(k in hdr_joined for k in
                           ("lesion", "lung", "lymph", "site", "organ", "culture", "infection",
                            "mortality", "death", "relapse", "结局", "病变", "感染", "死亡"))
        # 检查表 caption/列名是否说明结局
        if not has_endpoint:
            diffs.append({
                "type": "C", "sub": "四格数缺结局口径标注",
                "detail": f"{label}: 检出 {len(cell_cols)} 个四格列（索引 {cell_cols}），但表头无结局定义（病变/培养/死亡等），无法判断事件口径——对齐原文时须补 outcome 字段",
                "evidence": " | ".join(hdr[:10]), "iterable": "否（需补口径）",
            })
    return diffs, {"label": label, "frac_cols": frac_cols, "cell_cols": cell_cols, "headers": hdr[:10]}


def analyze_b_meta(xml_text, pmcid):
    """B 类：Meta 表格数字 vs 摘要/脚注总数矛盾（轻量正则检测）。"""
    diffs = []
    # 抽摘要里的总数："X participants" / "n = X"
    abst = re.search(r"<abstract[^>]*>(.*?)</abstract>", xml_text, re.S)
    abst_txt = re.sub(r"<[^>]+>", " ", abst.group(1)) if abst else ""
    nums = [int(x.replace(",", "")) for x in re.findall(r"\b(\d{2,6})\b", abst_txt)]
    # 表格里所有四格数之和
    root_xml = xml_text
    table_nums = []
    for m in re.finditer(r"<table-wrap.*?</table-wrap>", root_xml, re.S):
        tbl = m.group(0)
        if any(k in tbl[:400].lower() for k in ("tpos", "cpos", "event", "case")):
            vals = re.findall(r">\s*(\d{1,5})\s*<", tbl)
            table_nums += [int(v) for v in vals]
    # 简单启发：若摘要有明确 "N participants" 但表格四格和差很大，标 B 候选（人工复核）
    # 为避免误报，仅在比值差异 > 20% 且摘要数 > 100 时提示
    mpart = re.search(r"(\d[\d,]{2,})\s+(?:participants|subjects|animals|patients|individuals)", abst_txt, re.I)
    if mpart and table_nums:
        declared = int(mpart.group(1).replace(",", ""))
        tbl_sum = sum(table_nums)
        if declared > 100 and tbl_sum > 0 and abs(tbl_sum - declared) / declared > 0.2:
            diffs.append({
                "type": "B", "sub": "摘要总数 vs 表格四格和差异（候选）",
                "detail": f"摘要称 {declared}，表格抽取数字和 {tbl_sum}（差 {abs(tbl_sum-declared)/declared:.0%}）——可能是口径/重复计数，需人工核实",
                "evidence": f"摘要: {abst_txt[:160]}", "iterable": "否（B类候选，人工核实）",
            })
    return diffs


def cmd_run(args):
    px = _load_extractor()
    man = load_manifest(args.indir)
    man_qualified = [m for m in man if m.get("four_cell_tables")]
    all_diffs = []
    cases = []
    for m in man_qualified:
        pmcid = m["pmcid"]
        tsv = os.path.join(args.indir, pmcid + "_tables.tsv")
        if not os.path.exists(tsv):
            continue
        groups = group_by_table(read_snapshot(tsv))
        xml_path = os.path.join(args.indir, pmcid + ".xml")
        xml_text = open(xml_path, encoding="utf-8").read() if os.path.exists(xml_path) else ""
        # 表头从 manifest 取（TSV 的 row_idx 0 是数据行，非表头）
        hdr_map = {}
        for t in m.get("all_tables", []):
            hdr_map[t["label"]] = t.get("headers", [])
        for label, rows in groups.items():
            # 只分析被标记 four_cell 的表
            if not any(r["four_cell"] == "True" for r in rows):
                continue
            header = hdr_map.get(label) or []
            if not header:
                continue
            body = rows  # 所有 TSV 行均为数据行
            diffs, summ = analyze_table(label, header, body, px)
            for d in diffs:
                d["pmcid"] = pmcid
                all_diffs.append(d)
            if diffs:
                cases.append({"pmcid": pmcid, "table": label, "summary": summ,
                              "n_diffs": len(diffs), "types": sorted(set(d["type"] for d in diffs))})
        # B 类
        for d in analyze_b_meta(xml_text, pmcid):
            d["pmcid"] = pmcid
            all_diffs.append(d)
            cases.append({"pmcid": pmcid, "table": "摘要/脚注", "summary": {},
                          "n_diffs": 1, "types": ["B"]})
        print(f"[attr] {pmcid}: {len([d for d in all_diffs if d['pmcid']==pmcid])} diffs")

    # 写归因 CSV
    out_csv = os.path.join(args.indir, "batch_attribution.csv")
    cols = ["pmcid", "type", "sub", "detail", "evidence", "iterable"]
    with open(out_csv, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for d in all_diffs:
            w.writerow(d)
    # 写裁决表数据 JS
    out_js = os.path.join(args.indir, "batch_cases.json")
    json.dump({"cases": cases, "diffs": all_diffs},
              open(out_js, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    print(f"[attr] total diffs={len(all_diffs)} cases={len(cases)}")
    print(f"[attr] -> {out_csv}")
    print(f"[attr] -> {out_js}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--indir", default="silver_batch")
    r.set_defaults(func=cmd_run)
    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
