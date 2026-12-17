#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
scripts/extraction_guard.py — 数据提取「人工核验闸」守卫

对齐 prisma_bridge.py 的 [MANUAL] 哲学：凡是「自动化产出、但必须经人工确认」的数据，
在进入计算轨之前都要被显式核验。

判定逻辑（check_verified）：
  - 仅对 .csv 数据文件生效（--data-json 内联数据属对话内可信构造，不拦）；
  - 查找同伴文件 <csv>.provenance.json（由 extract_assist.py 生成）：
      * 存在且 verified_by_human == True  → 再过 DOI 归属 / 质量分级门禁 → 放行
      * 存在且 verified_by_human == False → 拦截 (status="unverified_extraction")
      * 不存在                            → 放行但提示（视为人工手搓 CSV，信任）
  - 2026-11-26 两道合并门禁（即使已 stamp 也硬拦截）：
      * doi_ownership ∈ {NOT_THIS_RECORD, IS_CONTAINER} 且在表中 → doi_ownership_blocked
      * quality_gate.grades[study].grade == "poor" 且在表中 → quality_gate_blocked
  - trust=True 时一律放行（run_meta --trust-data 兜底，供用户明确负责的存量/手搓数据）。

返回 (ok, reason, status)：
  ok=False 时 status 用于 run_meta 的 META_STATUS 输出。
"""
import json
import os
import re
import sys  # check_semantics() 开发态回退 ct-base/scripts 需要


def provenance_path(data_path):
    return data_path + ".provenance.json"


def check_verified(data_path, trust=False):
    """Return (ok, reason, status)."""
    if trust:
        return True, "trust-data override: 跳过抽取核验闸", "ok"

    if not data_path or not data_path.lower().endswith(".csv"):
        # 非 CSV（如 .json 内联/文件）→ 不归本守卫管
        return True, "non-csv data, guard skipped", "ok"

    p = provenance_path(data_path)
    if not os.path.exists(p):
        return (True,
                "no companion .provenance.json: 视为人工手搓 CSV，按可信放行（如本表由 extract_assist 生成，请先 stamp --confirm）",
                "ok_trusted_legacy")

    try:
        with open(p, encoding="utf-8") as f:
            prov = json.load(f)
    except Exception as e:
        return False, "provenance 文件解析失败: %s" % e, "provenance_error"

    verified = bool(prov.get("verified_by_human"))
    if verified:
        # 2026-11-26 P0-1/P0-2：人工核验之外，还须过 DOI 归属与质量分级门禁。
        # 两门禁在 provenance 登记，violations 一律硬拦截（即使已 stamp）。
        import csv as _csv
        doi_own = prov.get("doi_ownership") or {}
        blocked = {s for s, v in doi_own.items()
                   if v in {"NOT_THIS_RECORD", "IS_CONTAINER"}}
        qg = prov.get("quality_gate") or {}
        grades = qg.get("grades") or {}
        try:
            with open(data_path, encoding="utf-8-sig", newline="") as f:
                table_studies = {r.get("study", "").strip() for r in _csv.DictReader(f)}
        except OSError:
            table_studies = set()
        poor_in_table = {s for s, g in grades.items()
                         if isinstance(g, dict) and g.get("grade") == "poor"
                         and s in table_studies}
        if blocked and (blocked & table_studies):
            return False, ("DOI 归属门禁阻断：研究 %s 的 DOI 归属为 NOT_THIS_RECORD/IS_CONTAINER，"
                           "禁止进入合并（见 ct-base claim_audit.md §2B）。" % sorted(blocked)), "doi_ownership_blocked"
        if poor_in_table:
            return False, ("质量分级门禁阻断：研究 %s 为 poor(0-3)，"
                           "不得进入定量合并（见 compliance-precheck.md）。" % sorted(poor_in_table)), "quality_gate_blocked"
        # 语义门禁（2026-12-08）：advisory 语义层不阻断计算，但有一条硬红线——
        # uncertainty_flags 含 figure_estimated（从图估算）的研究禁止进入合并：
        # MLDE 允许"从图估算"供幻灯叙事，MA 的 format_router 红线是零猜测，两者冲突时以 MA 为准。
        sem_ok, sem_reason, sem_status = check_semantics(data_path, table_studies=table_studies)
        if not sem_ok:
            return False, sem_reason, sem_status

        schema_type = prov.get("schema_type", "?")
        return True, ("verified_by_human=YES (type=%s); doi/quality/semantic gates clear — %s"
                      % (schema_type, sem_reason)), "ok"

    # 存在但未核验 → 拦截
    note = prov.get("note", "")
    return (False,
            "数据提取未经人工核验 (verified_by_human=NO)。"
            " 该 CSV 由 extract_assist 生成但尚末 stamp --confirm ——"
            " 抽取精度属医学关键，禁止无人值守直灌计算轨。"
            " 请人工逐行核验（来源页码/表号）后运行："
            " extract_assist.py stamp --csv %s --confirm"
            " （或 run_meta 加 --trust-data 显式担责）。\n  provenance note: %s" % (data_path, note),
            "unverified_extraction")


def check_semantics(data_path, trust=False, table_studies=None):
    """语义标注门禁（2026-12-08，源自 MLDE 语义规范，按 MA 零猜测红线改造）。

    默认 advisory：终点层级 / 假设类型 / 人群口径 / 多重性校正等语义只作警告，
    由 extract_assist.validate 输出、人工判断，不在本闸阻断（存量表兼容）。
    唯一硬红线：uncertainty_flags 含 figure_estimated 的研究在抽取表中 → 拦截，
    因为"从图估算"是幻灯叙事可接受的近似，但违反 MA 的零猜测合并红线。

    返回 (ok, reason, status)。table_studies 可选：复用调用方已读的表内研究名。
    """
    if trust or not data_path or not data_path.lower().endswith(".csv"):
        return True, "semantic gate skipped (trust or non-csv)", "ok"
    p = provenance_path(data_path)
    if not os.path.exists(p):
        return True, "no provenance: semantic gate skipped", "ok"
    try:
        prov = json.load(open(p, encoding="utf-8"))
    except Exception as e:
        return False, "provenance parse failed: %s" % e, "provenance_error"
    sem = prov.get("semantic_annotations") or {}
    if not isinstance(sem, dict) or not sem:
        return True, "no semantic_annotations: semantic gate skipped", "ok"

    if table_studies is None:
        try:
            import csv as _csv
            with open(data_path, encoding="utf-8-sig", newline="") as f:
                table_studies = {r.get("study", "").strip() for r in _csv.DictReader(f)}
        except OSError:
            table_studies = set()

    # 合法值判定复用 ct-base 单一真源（§16.24）；本闸只保留 MA 独有的硬红线。
    try:
        from statistical_semantics import validate_semantic_annotations
    except ImportError:  # pragma: no cover - 开发态回退
        _CB = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", "ct-base", "scripts"))
        if _CB not in sys.path:
            sys.path.insert(0, _CB)
        from statistical_semantics import validate_semantic_annotations
    _errs, _warns, _pops = validate_semantic_annotations(sem)

    figure_estimated = []
    for study, ann in sem.items():
        if study not in table_studies or not isinstance(ann, dict):
            continue
        flags = ann.get("uncertainty_flags") or []
        if isinstance(flags, str):
            flags = [x.strip() for x in re.split(r"[;,]", flags) if x.strip()]
        if "figure_estimated" in flags:
            figure_estimated.append(study)
    if figure_estimated:
        return False, (
            "语义门禁阻断：研究 %s 标记 uncertainty_flags=figure_estimated（从图估算）。"
            " MA 合并要求数值可追溯到原文报告值，图示近似只供幻灯叙事；"
            " 请回原文核对精确值后改标记，或确认该研究不进定量合并。"
            " 如确需放行可用 --trust-data 显式担责。" % sorted(figure_estimated)
        ), "figure_estimated_blocked"
    return True, ("semantic advisory clear (%d studies annotated)" % len(sem)), "ok"


def check_field_review_states(data_path, trust=False):
    """逐字段审阅状态门禁（2026-11-27 P1-2，对齐 DistillerSR 人审闸门字段）。

    设计：
      - provenance.json 可选含 `field_review` 映射：{study: {field: {review_state, decision_source, anchor}}}
      - review_state ∈ {suggested, human_confirmed, human_edited}
      - decision_source ∈ {human, ai}（人审闸门默认；ai 须已被 human_confirmed/edited 覆盖）
      - 只要 field_review 存在且任一带 review_state 的字段仍为 suggested → 硬拦截
      - 无 field_review（存量/手搓数据）→ 放行（向后兼容，不重复造轮子）
      - suggested 永远不得升级为 verified；本函数不写任何状态，只判定。
    返回 (ok, reason, status)。
    """
    if trust or not data_path or not data_path.lower().endswith(".csv"):
        return True, "field review gate skipped (trust or non-csv)", "ok"
    p = provenance_path(data_path)
    if not os.path.exists(p):
        return True, "no provenance: field review gate skipped", "ok"
    try:
        with open(p, encoding="utf-8") as f:
            prov = json.load(f)
    except Exception as e:
        return False, "provenance 解析失败: %s" % e, "provenance_error"
    fr = prov.get("field_review")
    if not isinstance(fr, dict) or not fr:
        return True, "no field_review map: field review gate skipped (legacy)", "ok"
    allowed = {"suggested", "human_confirmed", "human_edited"}
    bad_suggested, invalid_state = [], []
    for study, fields in fr.items():
        if not isinstance(fields, dict):
            continue
        for field, meta in fields.items():
            if not isinstance(meta, dict) or "review_state" not in meta:
                continue
            st = meta["review_state"]
            if st not in allowed:
                invalid_state.append("%s.%s=%s" % (study, field, st))
            elif st == "suggested":
                bad_suggested.append("%s.%s" % (study, field))
    if invalid_state:
        return False, ("审阅状态取值非法（仅允许 suggested/human_confirmed/human_edited）：%s"
                       % invalid_state[:8]), "invalid_review_state"
    if bad_suggested:
        return False, ("以下抽取字段仍为 AI 建议（suggested），未获人工确认，禁止进入合并计算：%s。"
                       "请逐条人工确认或改写后回写 provenance.field_review；"
                       "suggested 不自动升级为 verified。" % bad_suggested[:8]), "unreviewed_field"
    return True, "field review gate clear (all fields human_confirmed/edited)", "ok"


def main():
    import argparse
    ap = argparse.ArgumentParser(description="检查抽取数据是否通过人工核验闸")
    ap.add_argument("--data", required=True, help="CSV 数据文件路径")
    ap.add_argument("--trust", action="store_true", help="信任兜底（等同 run_meta --trust-data）")
    a = ap.parse_args()
    ok, reason, status = check_verified(a.data, trust=a.trust)
    print("META_STATUS=%s | %s" % (status, reason))
    sys.exit(0) if ok else sys.exit(3)


if __name__ == "__main__":
    import sys
    main()
