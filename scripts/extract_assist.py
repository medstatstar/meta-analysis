#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
scripts/extract_assist.py — 数据提取助手（LLM 草稿 + 人工核验闸）

定位（对齐 review_workflow.md §3 与 §0.2）：
  - 引擎/coze 不存提取表；本脚本只负责「结构化 + 校验 + 护栏」，不做任何数值计算。
  - 真正的抽取由 agent/LLM 在对话中读全文（OA 或用户上传 PDF→md）后提出草稿行；
    本脚本把这些草稿固化成可直接喂 run_meta.py 的 Type 1/2/3 CSV，并强制人工核验。

三种子命令：
  scaffold  生成空白抽取表（仅含 Type 列，可直接喂 run_meta --data），并写一份
            <csv>.provenance.json 同伴文件，verified_by_human=NO。
            --studies-file 可接收 Stage3 人工确认的最终纳入清单（json/txt/csv），
            自动预填 study 列（与 --studies 合并去重），来源记入 provenance 溯源。
  validate  校验已填 CSV：列名/数值合理性/NR 缺失标记；并检查同伴 provenance 的
            verified_by_human 标记（未核验 → 警告，不强行阻断，由 run_meta 守卫拦截）。
  stamp     在人工确认后把 provenance 的 verified_by_human 置 YES（必须带 --confirm）。

关键约定：
  - 抽取 CSV 只含 Type 数据列（与 data_templates.md 一一对应），不含溯源列，
    以便 run_meta.py --data 直接消费，不干扰 build_request 的列检测。
  - 溯源信息（来源文件 / 页码表号）存在同伴 .provenance.json 的 per-study 列表里，
    不污染数据列。
  - 任何无法从原文定位的数值 → 填 "NR"（not reported），绝不可臆造。

纯 stdlib，无第三方依赖（对齐 scripts/ 约定）。
"""
import argparse
import csv
import json
import os
import re
import sys

# ---------------------------------------------------------------------------
# Type schema（与 references/data_templates.md 严格对应）
# kind: str | int | float | opt(int/float 可选)
# ---------------------------------------------------------------------------
SCHEMA = {
    "binary": {
        "cols": [
            ("study", "str"), ("n_exp", "int"), ("event_exp", "int"),
            ("n_ctrl", "int"), ("event_ctrl", "int"), ("year", "opt"), ("arm", "opt"),
        ],
        "measure_hint": "OR / RR / RD",
    },
    "continuous": {
        "cols": [
            ("study", "str"), ("n_exp", "int"), ("mean_exp", "float"), ("sd_exp", "float"),
            ("n_ctrl", "int"), ("mean_ctrl", "float"), ("sd_ctrl", "float"), ("year", "opt"),
        ],
        "measure_hint": "MD / SMD",
    },
    "precomputed": {
        "cols": [
            ("study", "str"), ("effect_type", "str"), ("effect_size", "float"),
            ("lower95", "float"), ("upper95", "float"), ("year", "opt"),
        ],
        "measure_hint": "lnOR / SMD / ROM / ZCOR / logHR（已取对数）",
    },
    "rate": {
        "cols": [
            ("study", "str"), ("a", "int"), ("b", "float"),
            ("c", "int"), ("d", "float"), ("year", "opt"),
        ],
        "measure_hint": "IRR（a/c=事件数, b/d=人时）",
    },
    "correlation": {
        "cols": [("study", "str"), ("r", "float"), ("n", "int"), ("year", "opt")],
        "measure_hint": "Pearson r",
    },
    "single_proportion": {
        "cols": [("study", "str"), ("events", "int"), ("n", "int"), ("year", "opt")],
        # 2026-09-01 统一：coze 主路径 single_group_meta 走 meta::metaprop(sm="PLOGIT")，
        # 故提示对齐为 PLOGIT / PRAW / PASF（与 references/single_group_meta.md 一致）。
        # 本地 core（meta_analysis_core.R single_proportion）用 metafor::escalc(measure="PLO")，
        # PLO 即 meta 包的 PLOGIT，同为 logit 变换、功能等价，仅所属 R 包不同。
        "measure_hint": "PLOGIT / PRAW / PASF",
    },
    "single_mean": {
        "cols": [("study", "str"), ("mean", "float"), ("sd", "float"), ("n", "int"), ("year", "opt")],
        "measure_hint": "MN",
    },
}

NR_VALUES = {"", "nr", "na", "nan", "none", "n/a", "not reported", "未报道", "未报告"}

# 效应量 → 零效应值（null），用于 CI 一致性交叉校验（2026-12-08 吸收 MLDE
# statistical_conventions.md §2.2，按本技能 precomputed Type 尺度改造）。
# 只登记尺度明确者：对数尺度 null=0（lnOR/logHR/lnRR）、原始比率 null=1（OR/RR/HR）、
# 差值尺度 null=0（SMD/MD/RD）。ROM/ZCOR 尺度依实现而定，不登记 → 不做跨 null 判定。
EFFECT_NULL = {
    "lnor": 0.0, "logor": 0.0, "loghr": 0.0, "lnhr": 0.0, "lnrr": 0.0, "logrr": 0.0,
    "or": 1.0, "rr": 1.0, "hr": 1.0,
    "smd": 0.0, "md": 0.0, "rd": 0.0,
}

# ---------------------------------------------------------------------------
# 语义标注 Schema（2026-12-08，从 medical-literature-data-extraction 吸收）
#
# 定位：语义是「审阅元数据」，不与计算列混装 —— 存在 provenance.semantic_annotations
#       下（按 study 索引），因此不会干扰 run_meta.py 的列检测与数值校验。
# 来源：MLDE references/statistical_conventions.md §1/§2/§3 + extraction_schema.md §3.8。
# 改造：MLDE 面向幻灯解读（允许"从图估算"）；MA 面向合并计算 —— figure_estimated
#       仅作标记，禁止作为合并数值来源（对齐 format_router 零猜测红线）。
# ---------------------------------------------------------------------------
# ct-base 单一真源注入（2026-12-08 上收，§16.24 总纲）：合法值 / 领域映射
# 一律从 statistical_semantics.py 导入，禁止本技能自持副本漂移。
# 发布包由 publish_inject 注入；未注入的开发环境回退到 ct-base 真源路径。
try:
    from statistical_semantics import (
        SEMANTIC_FIELDS, DOMAIN_BASELINE_COVARIATES, DOMAIN_ALIASES,
    )
except ImportError:  # pragma: no cover - 仅在未注入且无 shim 的开发环境触发
    _CB = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", "ct-base", "scripts"))
    if _CB not in sys.path:
        sys.path.insert(0, _CB)
    from statistical_semantics import (
        SEMANTIC_FIELDS, DOMAIN_BASELINE_COVARIATES, DOMAIN_ALIASES,
    )


def _is_nr(v):
    return str(v).strip().lower() in NR_VALUES


def _to_num(v):
    """返回 (ok, value). NR / 空 → (False, None) 表示缺失而非错误。"""
    s = str(v).strip()
    if _is_nr(s):
        return False, None
    try:
        return True, float(s)
    except ValueError:
        return None, None  # 非数字且非 NR → 真错误


def provenance_path(csv_path):
    return csv_path + ".provenance.json"


def load_provenance(csv_path):
    p = provenance_path(csv_path)
    if not os.path.exists(p):
        return None
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def write_provenance(csv_path, data):
    with open(provenance_path(csv_path), "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def read_studies_file(path):
    """从「最终纳入清单」文件读取研究名列表（供 scaffold --studies-file 自动预填）。

    支持：
      - .json：顶层数组 of str，或 {"included":[...]} / {"studies":[...]} / {"study_list":[...]}
      - .txt ：每行一个（跳过空行与 # 注释）
      - .csv ：取 'study' 列或第一列（首行若是表头则跳过）
    返回去空、去重、保序的研究名列表。
    """
    if not os.path.exists(path):
        print("[ERROR] 找不到纳入清单文件 %s" % path)
        sys.exit(2)
    ext = os.path.splitext(path)[1].lower()
    names = []
    if ext == ".json":
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            names = [str(x).strip() for x in data]
        elif isinstance(data, dict):
            for key in ("included", "studies", "study_list"):
                if key in data and isinstance(data[key], list):
                    names = [str(x).strip() for x in data[key]]
                    break
            if not names:
                print("[ERROR] JSON 清单未找到 included/studies/study_list 键：%s" % list(data.keys()))
                sys.exit(2)
        else:
            print("[ERROR] JSON 清单格式不支持（需为数组或含 included/studies 的对象）")
            sys.exit(2)
    else:
        with open(path, encoding="utf-8") as f:
            lines = [ln.strip() for ln in f if ln.strip() and not ln.strip().startswith("#")]
        if ext == ".csv":
            rows = list(csv.reader(lines))
            header = [c.lower() for c in rows[0]] if rows else []
            if header and "study" in header:
                idx = header.index("study")
                names = [r[idx] for r in rows[1:] if r and r[idx].strip()]
            else:
                names = [r[0] for r in rows if r and r[0].strip()]
        else:
            names = lines
    seen, out = set(), []
    for n in names:
        n = n.strip()
        if n and n not in seen:
            seen.add(n)
            out.append(n)
    return out


# ---------------------------------------------------------------------------
# subcommand: scaffold
# ---------------------------------------------------------------------------
# 协变量列默认类型映射：数值型协变量（latitude/age/mean_followup 等）→ float 校验；
# 分类协变量（allocation/vaccine_type/strain/region 等）→ 字符串透传，仅查非空。
# 用户可通过 --covariates-json 精细指定类型，未指定则按此表 + 启发式。
NUMERIC_COVARIATE_HINTS = {
    "latitude", "lat", "longitude", "lon", "age", "age_mean", "mean_age",
    "followup", "followup_years", "followup_months", "mean_followup",
    "dose", "bacillus_count", "cfu", "bacille", "year",
}
# 明确的分类型协变量（不在数值表且常见为字符串者，可放宽启发式命中）
CATEGORICAL_COVARIATE_HINTS = {
    "allocation", "allocation_method", "alloc_method", "randomization",
    "vaccine", "vaccine_type", "strain", "bcg_strain", "manufacturer",
    "region", "country", "continent", "route", "age_group", "population",
}


def _covariate_kind(col, numeric_override=None):
    """决定协变量列的校验类型：'int'|'float'|'str'。
    优先级：--covariates-json 显式 > NUMERIC_COVARIATE_HINTS 数值提示 > CATEGORICAL 字符串提示
    > 启发式（列名含 age/lat/follow/dose 数字语义 → float，否则 str）。
    """
    if numeric_override and col in numeric_override:
        return "float"
    base = col.lower().replace("_", "")
    if col in NUMERIC_COVARIATE_HINTS or base in {x.replace("_", "") for x in NUMERIC_COVARIATE_HINTS}:
        return "float"
    if col in CATEGORICAL_COVARIATE_HINTS:
        return "str"
    # 启发式：含常见数值语义子串 → float
    if any(tok in base for tok in ("lat", "lon", "age", "follow", "dose", "year", "count", "num")):
        return "float"
    return "str"


def cmd_scaffold(args):
    if args.type not in SCHEMA:
        print("[ERROR] 未知 type=%s；支持: %s" % (args.type, ", ".join(SCHEMA)))
        sys.exit(2)
    # 协变量列：--covariates 逗号分隔（如 "latitude,allocation,vaccine_type"）动态追加。
    # 这是 P0 修复（BCG 案例打脸）：原 binary 模板只有主结局列，纬度/分配方法等在提取
    # 阶段即被丢弃，亚组/元回归做不了。现在协变量与主列同表固化，provenance 记录。
    cov_cols = [c.strip() for c in (args.covariates or "").split(",") if c.strip()]
    cov_types = {}
    if args.covariates_json:
        cov_types = json.loads(args.covariates_json) if isinstance(args.covariates_json, str) else args.covariates_json
    cols = [c for c, _ in SCHEMA[args.type]["cols"]]
    cols += cov_cols  # 追加协变量列（位于 year 之后，保持主列位置不变）
    # 纳入清单自动预填：--studies-file（最终纳入清单文件）与 --studies（逗号串）合并去重
    file_studies = read_studies_file(args.studies_file) if args.studies_file else []
    comma_studies = [s.strip() for s in (args.studies or "").split(",") if s.strip()]
    seen, studies = set(), []
    for s in file_studies + comma_studies:
        if s and s not in seen:
            seen.add(s)
            studies.append(s)
    rows = [{"study": s} for s in studies] if studies else []

    out = args.out
    with open(out, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        for r in rows:
            w.writerow({c: r.get(c, "") for c in cols})

    prov = {
        "schema_type": args.type,
        "measure_hint": SCHEMA[args.type]["measure_hint"],
        "verified_by_human": False,
        "generated_by": "extract_assist.py scaffold",
        "included_list_source": args.studies_file or "",  # 最终纳入清单来源（自动预填溯源）
        "covariates": {c: _covariate_kind(c, cov_types) for c in cov_cols},  # 协变量列 + 校验类型
        "source_manifest": [],   # agent 填写：[{study, source_file, source_loc}]
        # 质量分级合并门禁（2026-11-26，P0-2；compliance-precheck.md 单一真源）：
        # 逐研究评分 = {study: {"tool": "PEDro", "score": 7, "grade": "good"}}
        # grade: poor(0-3) → 排除定量合并 / fair(4-5) → 仅定性 / good(6-8) / excellent(9-10)
        "quality_gate": {
            "tool": "", "scale": "", "threshold_source": "compliance-precheck.md",
            "grades": {},  # study -> {tool, score, grade}
        },
        # DOI 归属门禁（2026-11-26，P0-1；ct-base claim_audit.md §2B 单一真源）：
        # study -> "MATCH" | "NOT_THIS_RECORD" | "IS_CONTAINER" | "UNRESOLVED"
        # 由 ct-literature verify_dois.py 产出；NOT_THIS_RECORD/IS_CONTAINER 禁止合并。
        "doi_ownership": {},
        # 语义标注（2026-12-08；源自 medical-literature-data-extraction，改造为 MA 口径）：
        # study -> {endpoint_tier, multiplicity, hypothesis_type, ni_margin, population,
        #           p_value_precision, uncertainty_flags}
        # 纯审阅元数据：不进 CSV 数据列、不干扰 build_request；由 agent 读全文后逐研究填写。
        # 取值/合法组合见 references/semantic_annotations.md；合法值见 SEMANTIC_FIELDS。
        "semantic_annotations": {},
        "note": "抽取草稿表。数值须能追溯到原文页码/表号；无法定位填 NR。人工核验后运行 stamp --confirm。",
    }
    write_provenance(out, prov)
    print("[OK] 空白抽取表 -> %s" % out)
    print("[OK] 溯源同伴文件 -> %s" % provenance_path(out))
    print("     类型=%s | 必填列=%s" % (args.type, ", ".join(cols)))
    if cov_cols:
        print("     协变量列=%s（%s）" % (", ".join(cov_cols),
              ", ".join("%s:%s" % (c, _covariate_kind(c, cov_types)) for c in cov_cols)))
    if args.studies_file:
        print("     纳入清单来源=%s（自动预填 %d 个研究）" % (args.studies_file, len(file_studies)))
    print("     verified_by_human=NO —— 未经人工核验，run_meta 守卫会拦截。")


# ---------------------------------------------------------------------------
# subcommand: validate
# ---------------------------------------------------------------------------
def cmd_validate(args):
    csv_path = args.csv
    if not os.path.exists(csv_path):
        print("[ERROR] 找不到 %s" % csv_path)
        sys.exit(2)

    with open(csv_path, encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        header = reader.fieldnames or []
        rows = list(reader)

    # 推断 type：匹配【必填】列集合（仅非 opt 列）。
    # 选填列（year/arm 等）存在与否不影响推断——对齐 data_templates.md（year/arm 标「选填」）。
    # 旧逻辑误将 opt 列当必填做 issubset 判定，导致用户按文档必填列填表（不含 arm）时被判
    # 「无法推断 Type」。例如 binary 必填={study,n_exp,event_exp,n_ctrl,event_ctrl}，
    # 用户填这 5 列 + study 即应匹配，year/arm 可选。
    stype = None
    for t, spec in SCHEMA.items():
        req = {c for c, k in spec["cols"] if k != "opt"}
        if req.issubset(set(header)) and "study" in header:
            stype = t
            break
    if stype is None:
        print("[ERROR] 无法从列名推断 Type（%s）。请与 data_templates.md 对齐。"
              " 必填列示例见 data_templates.md（选填列 year/arm 可省略）。" % ", ".join(header))
        sys.exit(2)

    spec = SCHEMA[stype]
    errors = []
    warnings = []
    nr_studies = []
    zero_event_cells = []   # P0-3：零事件单元记录
    double_zero_rows = []   # P0-3：双零单元行（RR 完全无信息，须阻断/剔除）
    ci_null_rows = []       # 2026-12-08：CI 跨 null 的研究（advisory，不阻断）

    # 协变量列信息：优先取 provenance.covariates（scaffold 写入），
    # 否则从表头中「非 schema 主列」的列推断（存量表兼容）。
    prov = load_provenance(csv_path)
    prov_cov = (prov or {}).get("covariates") or {}
    schema_cols = {c for c, _ in spec["cols"]}
    header_set = set(header)
    extra_cols = [c for c in header if c not in schema_cols and c != "study"]
    cov_meta = {}  # col -> kind
    for c in extra_cols:
        if isinstance(prov_cov, dict) and c in prov_cov:
            cov_meta[c] = prov_cov[c]      # scaffold 记录的类型优先
        else:
            cov_meta[c] = _covariate_kind(c)  # 存量表/无记录 → 启发式推断

    for i, row in enumerate(rows, start=2):  # 行号从 2 起（含表头）
        study = row.get("study", "").strip() or "<row %d>" % i
        for col, kind in spec["cols"]:
            if col == "study":
                if not row.get("study", "").strip():
                    errors.append("行%d: study 为空" % i)
                continue
            if kind == "opt":
                continue
            if kind == "str":
                # 字符串列（如 precomputed 的 effect_type）透传，不做数值校验；
                # 旧逻辑对它调 _to_num 会误报「非数值且非 NR」，导致 precomputed 轨无法通过校验。
                continue
            raw = row.get(col, "")
            ok, val = _to_num(raw)
            if ok is None:
                errors.append("行%d [%s] %s=%r 非数值且非 NR" % (i, study, col, raw))
            elif ok is False:
                # 缺失（NR/空）
                nr_studies.append((study, col))
                if col in ("n_exp", "event_exp", "n_ctrl", "event_ctrl") and _is_nr(raw):
                    warnings.append("行%d [%s] %s=NR（缺失将被剔除或敏感性分析处理）" % (i, study, col))
            else:
                # 数值合理性
                if kind == "int" and abs(val - round(val)) > 1e-9:
                    errors.append("行%d [%s] %s=%s 应为整数" % (i, study, col, raw))
                if col in ("n_exp", "n_ctrl") and val <= 0:
                    errors.append("行%d [%s] %s=%s 必须 >0" % (i, study, col, raw))
                if col in ("event_exp", "event_ctrl") and (val < 0 or val > (row.get("n_" + col.split("_")[1] + "_", 1e9) if False else 1e9)):
                    # 占位：下方单独做 event<=n 检查
                    pass
        # event <= n 检查（仅 binary）
        if stype == "binary":
            for exp in (("event_exp", "n_exp"), ("event_ctrl", "n_ctrl")):
                ec, nc = row.get(exp[0], ""), row.get(exp[1], "")
                ok_e, ve = _to_num(ec)
                ok_n, vn = _to_num(nc)
                if ok_e and ok_n and ve > vn:
                    errors.append("行%d [%s] %s=%s > %s=%s" % (i, study, exp[0], ve, exp[1], vn))
                # P0-3 零事件单元：event=0 记录（供 RR/OR 连续性校正判定）
                if ok_e and ve == 0:
                    zero_event_cells.append((i, study, exp[0]))
            # 双零单元检测：event_exp=0 且 event_ctrl=0 → RR/OR 完全无信息，
            # metafor::escalc 会抛 "invalid 'pos' value"，必须剔除或用 RD/OR 替代。
            ok_ee, v_ee = _to_num(row.get("event_exp", ""))
            ok_ec, v_ec = _to_num(row.get("event_ctrl", ""))
            if ok_ee and ok_ec and v_ee == 0 and v_ec == 0:
                double_zero_rows.append((i, study))
        # P0-3 协变量列校验：数值型做类型/范围检查，分类型仅查非 NR 空值
        for c, kind in cov_meta.items():
            raw = row.get(c, "")
            if _is_nr(raw):
                continue  # NR 协变量：不阻断，标注缺失（可被 metareg 剔除）
            if kind == "str":
                continue  # 分类协变量字符串透传
            ok_c, vc = _to_num(raw)
            if ok_c is None:
                errors.append("行%d [%s] 协变量 %s=%r 非数值（需 %s）" % (i, study, c, raw, kind))
            elif kind == "int" and ok_c and abs(vc - round(vc)) > 1e-9:
                errors.append("行%d [%s] 协变量 %s=%s 应为整数" % (i, study, c, raw))
        # CI 一致性检查（precomputed）
        # 来源：MLDE statistical_conventions.md §2.2「效应量与 CI 一致性验证」。
        # 分级：① lower>upper、② 点估计出界 = 录入/换算错误 → 硬错误；
        #       ③ CI 跨 null = 研究本身不显著（合法，仍可合并）→ 警告，不阻断。
        if stype == "precomputed":
            ok_l, vl = _to_num(row.get("lower95", ""))
            ok_u, vu = _to_num(row.get("upper95", ""))
            ok_e, ve = _to_num(row.get("effect_size", ""))
            if ok_l and ok_u and vl > vu:
                errors.append("行%d [%s] lower95(%s) > upper95(%s)" % (i, study, vl, vu))
            if ok_e and ok_l and ok_u and vl <= vu and not (vl <= ve <= vu):
                errors.append(
                    "行%d [%s] effect_size=%s 不在 95%%CI [%s, %s] 内（点估计须落在其 CI 内，"
                    "检查对数换算或录入错误）" % (i, study, ve, vl, vu))
            etype = str(row.get("effect_type", "")).strip().lower()
            null = EFFECT_NULL.get(etype)
            if null is not None and ok_l and ok_u and vl <= vu and vl <= null <= vu:
                ci_null_rows.append((i, study, etype, vl, vu, null))
        # r 范围
        if stype == "correlation":
            ok_r, vr = _to_num(row.get("r", ""))
            if ok_r and not (-1.0 - 1e-9 <= vr <= 1.0 + 1e-9):
                errors.append("行%d [%s] r=%s 超出 [-1,1]" % (i, study, vr))

    # P0-2 多臂/多对照独立性检测：同一 study 出现多行 → 每行是同一试验的一个臂/对照比较，
    # 直接全部纳入会破坏独立性假设（同一试验样本被重复使用，SE 低估、I² 失真）。
    # 不强行阻断（多臂 metareg/稳健方差估计是合法分析），但必须显式提示。
    if stype in ("binary", "continuous"):
        study_counts = {}
        for row in rows:
            s = (row.get("study") or "").strip()
            if s:
                study_counts[s] = study_counts.get(s, 0) + 1
        multi = {s: n for s, n in study_counts.items() if n > 1}
        if multi:
            arms_note = (" 检测到同一研究多行（多臂/多对照）：%s。"
                         " 多行=同一试验的多个臂/对照比较，直接全纳会破坏独立性假设、低估 SE。"
                         " 请确认每行 arm 列已正确标识臂，并考虑多臂稳健方差估计（RVE）或按臂拆分为独立比较。"
                         % "; ".join("%s×%d" % kv for kv in list(multi.items())[:8]))
            warnings.append(arms_note)

    # P1 自身对照语义闸（2026-12-14，P0 实证 A3）：
    #   pdf_extractor 的 positional 兜底曾把「同一分组的两个结局列」误当实验/对照两臂，
    #   产出如 Non-vaccinated 17/17 vs 16/17 的「自己比自己」四格；原校验全过。
    #   判据（保守，仅 binary）：study 名含对照词(control/naive/placebo/对照/安慰剂/未接种)
    #   且两臂 n 完全相等、events 相等或相差≤1 → 高度疑似把结局列当臂 → 硬错误。
    #   配对设计两臂 n 相等是合法的，但「对照组」自身产出两臂且 events 近乎相等不合理。
    if stype == "binary":
        _ctrl_words = ("control", "naive", "placebo", "unvaccinated",
                       "non-vaccinated", "nonvaccinated", "unimmunised", "unimmunized",
                       "对照", "安慰剂", "未接种")
        self_control_rows = []
        for i, row in enumerate(rows, start=2):
            study_l = (row.get("study") or "").strip().lower()
            if not any(w in study_l for w in _ctrl_words):
                continue
            ok_ne, vne = _to_num(row.get("n_exp", ""))
            ok_nc, vnc = _to_num(row.get("n_ctrl", ""))
            ok_ee, vee = _to_num(row.get("event_exp", ""))
            ok_ec, vec = _to_num(row.get("event_ctrl", ""))
            if not (ok_ne and ok_nc and ok_ee and ok_ec):
                continue
            if vne == vnc and abs(vee - vec) <= 1:
                self_control_rows.append((i, row.get("study", ""), int(vne), int(vee), int(vec)))
        if self_control_rows:
            det = "; ".join("行%d [%s] n=%d 两臂events=%d/%d" % r for r in self_control_rows[:6])
            errors.append(
                "自身对照语义闸：%d 行疑似把「同一分组的不同结局列」误当实验组/对照组"
                "（对照组自身产出近乎相同的两臂四格）：%s。"
                "请回原文确认这两列是否为两个结局/部位（如淋巴结 vs 肺）而非两臂；"
                "若是多结局表应走拆分输出（T_MULTI_ENDPOINT），禁止当二臂四格合并。"
                % (len(self_control_rows), det))

    # P0-3 零事件单元（仅 binary 有 2×2 结构）：
    #   - 单零（exp 或 ctrl 一方为 0）→ 告警：RR/OR 无定义，引擎自动连续性校正（+0.5）可算；
    #   - 双零（两者皆 0）→ 硬错误：该研究 RR/OR 完全无信息，metafor::escalc 抛
    #     "invalid 'pos' value"，须剔除该研究或改用 risk difference（RD）。
    if stype == "binary" and zero_event_cells:
        cell_keys = sorted({c for _, _, c in zero_event_cells})
        if double_zero_rows:
            dz = "; ".join("行%d [%s]" % (i, s) for i, s in double_zero_rows)
            errors.append(
                "检测到 %d 个双零事件单元研究（%s）：两组事件均为 0，RR/OR 完全无信息，"
                "RR 合并会触发引擎 'invalid pos' 错误。请剔除这些研究，或改用 risk difference（--measure RD）。"
                % (len(double_zero_rows), dz)
            )
        warnings.append(
            "检测到 %d 个零事件单元（%s），RR/OR 在这些单元无定义；"
            "引擎将自动做连续性校正（+0.5），如需 risk difference 请用 --measure RD 重跑。"
            % (len(zero_event_cells), ", ".join(sorted(set(cell_keys))))
        )
        for i, study, c in zero_event_cells[:8]:
            print("  [ZERO] 行%d [%s] %s=0" % (i, study, c))

    # CI 跨 null 汇总（仅 advisory：研究本身不显著，仍可参与合并）
    if ci_null_rows:
        warnings.append(
            "CI 一致性提示：%d 项效应量 95%%CI 跨越零效应值（%s）——这些研究本身未达统计学"
            "显著，但属于合法结果，可参与合并；勿将其误标为显著或从分析中剔除。"
            % (len(ci_null_rows),
               "; ".join("行%d [%s] %s CI[%s,%s] 跨 %s" % r for r in ci_null_rows[:6])))

    # 同伴 provenance 校验
    prov = load_provenance(csv_path)
    verified = bool(prov.get("verified_by_human")) if prov else False
    if prov is None:
        warnings.append("无同伴 .provenance.json：run_meta 会按「人工可信 CSV」放行（不拦截）。"
                        " 若本表由 extract_assist 生成，请先 stamp --confirm。")
    elif not verified:
        warnings.append("verified_by_human=NO：run_meta 守卫将拦截（返回 META_STATUS=unverified_extraction）。"
                        " 人工核验后运行 stamp --confirm。")

    # 质量分级合并门禁（2026-11-26，P0-2）
    # 规则：poor(0-3) 必须排除出定量合并；fair(4-5) 仅定性综合。逐研究评分写在
    # provenance.quality_gate.grades。无评分 → 警告（存量表兼容）；评分含 poor/fair
    # 却未标记 excluded_from_pool → 硬错误，禁止进入合并。
    qg = (prov or {}).get("quality_gate") or {}
    grades = qg.get("grades") or {}
    if not grades:
        warnings.append("quality_gate.grades 为空：未登记逐研究质量评分（P0-2 质量门禁）。"
                        " poor/fair 级研究不得进入定量合并；请在 provenance 补评分后再 stamp。")
    else:
        study_names = {r.get("study", "").strip() for r in rows}
        for study, g in grades.items():
            if not isinstance(g, dict):
                errors.append("quality_gate.grades[%s] must be an object" % study)
                continue
            grade = str(g.get("grade", "")).casefold()
            if grade not in {"poor", "fair", "good", "excellent", "excluded_from_pool"}:
                errors.append("quality_gate.grades[%s].grade invalid: %s" % (study, grade))
                continue
            in_table = study in study_names
            if grade == "poor" and in_table:
                errors.append("质量门禁：研究 [%s] 为 poor(0-3)，不得进入定量合并；"
                              "请从抽取表移除或在 grades 标 excluded_from_pool。" % study)
            if grade == "fair" and in_table and not g.get("qualitative_only"):
                warnings.append("质量门禁：研究 [%s] 为 fair(4-5)，仅可定性综合；"
                                "确认未纳入定量合并（如需请标 qualitative_only=true）。" % study)
            if grade not in {"poor", "excluded_from_pool"} and not str(g.get("tool", "")).strip():
                warnings.append("质量门禁：研究 [%s] 未登记评分工具名。" % study)
        print("quality_gate: tool=%s | 已评分 %d 项 | poor=%d fair=%d" % (
            qg.get("tool") or "(未填)",
            len(grades),
            sum(1 for g in grades.values() if isinstance(g, dict) and g.get("grade") == "poor"),
            sum(1 for g in grades.values() if isinstance(g, dict) and g.get("grade") == "fair"),
        ))

    # DOI 归属门禁（2026-11-26，P0-1）
    doi_own = (prov or {}).get("doi_ownership") or {}
    valid_ownership = {"MATCH", "NOT_THIS_RECORD", "IS_CONTAINER", "UNRESOLVED"}
    if not doi_own:
        warnings.append("doi_ownership 为空：未登记 DOI 归属判定（P0-1）。"
                        "若数据提取表由文献清单补 DOI 生成，须先跑 ct-literature "
                        "verify_dois.py 并回填 MATCH 才能合并。")
    else:
        study_names = {r.get("study", "").strip() for r in rows}
        for study, verdict in doi_own.items():
            if verdict not in valid_ownership:
                errors.append("doi_ownership[%s] invalid: %s" % (study, verdict))
                continue
            if verdict in {"NOT_THIS_RECORD", "IS_CONTAINER"} and study in study_names:
                errors.append("DOI 归属门禁：研究 [%s] 的 DOI 归属为 %s，"
                              "禁止进入效应量合并；须修正 DOI 或换来源后重验。" % (study, verdict))
            if verdict == "UNRESOLVED" and study in study_names:
                warnings.append("DOI 归属门禁：研究 [%s] 为 UNRESOLVED，待人工核验。" % study)
        print("doi_ownership: 已登记 %d 项 | MATCH=%d BLOCK=%d" % (
            len(doi_own),
            sum(1 for v in doi_own.values() if v == "MATCH"),
            sum(1 for v in doi_own.values() if v in {"NOT_THIS_RECORD", "IS_CONTAINER"}),
        ))

    # 语义标注校验（2026-12-08；合法值 + 跨研究口径一致性 + 高危组合）
    sem = (prov or {}).get("semantic_annotations") or {}
    if sem:
        pops = {}
        for study, ann in sem.items():
            if not isinstance(ann, dict):
                errors.append("semantic_annotations[%s] 必须为对象" % study)
                continue
            for field, spec in SEMANTIC_FIELDS.items():
                if field not in ann:
                    continue
                val = ann[field]
                if spec.get("multi"):
                    if isinstance(val, str):
                        val = [x.strip() for x in re.split(r"[;,]", val) if x.strip()]
                    if not isinstance(val, (list, tuple)):
                        errors.append("semantic_annotations[%s].%s 须为列表" % (study, field))
                        continue
                    bad = [x for x in val if x not in spec["allowed"]]
                    if bad:
                        errors.append("semantic_annotations[%s].%s 非法取值 %s（允许 %s）"
                                      % (study, field, bad, spec["allowed"]))
                    continue
                if "allowed" in spec and val not in spec["allowed"]:
                    errors.append("semantic_annotations[%s].%s=%r 非法（允许 %s）"
                                  % (study, field, val, spec["allowed"]))
            # 高危组合：仅警告，不阻断（语义标注为 advisory，见 semantic_annotations.md）
            htier = ann.get("endpoint_tier")
            if htier in ("post_hoc", "exploratory"):
                warnings.append("语义提示：研究 [%s] 效应量为 %s，不得当预设主要终点解读；"
                                "若已进主分析请人工确认。" % (study, htier))
            hyp = ann.get("hypothesis_type")
            if hyp in ("non_inferiority", "equivalence") and _is_nr(ann.get("ni_margin", "")):
                warnings.append("语义提示：研究 [%s] 为 %s，但未提供 ni_margin(δ)，"
                                "无法判断非劣效/等效是否成立。" % (study, hyp))
            flags = ann.get("uncertainty_flags") or []
            if isinstance(flags, str):
                flags = [x.strip() for x in re.split(r"[;,]", flags) if x.strip()]
            if "figure_estimated" in flags:
                warnings.append("语义提示：研究 [%s] 标记 figure_estimated —— "
                                "该值仅供审阅，禁止作为合并数值来源（零猜测红线）。" % study)
            pop = ann.get("population")
            if pop and pop != "unknown":
                pops.setdefault(pop, []).append(study)
        if len(pops) > 1:
            warnings.append("语义提示：人群口径跨研究不一致（%s）；"
                            "合并前须确认口径可比。" % "; ".join(
                                "%s=%s" % (p, ",".join(v)) for p, v in pops.items()))
        print("semantic_annotations: 已登记 %d 项 | 字段=%s" % (
            len(sem), ", ".join(sorted(SEMANTIC_FIELDS))))
    else:
        warnings.append("semantic_annotations 为空：未登记终点层级/假设类型/人群口径等语义标注"
                        "（advisory，不阻断；见 references/semantic_annotations.md）。")

    # 报告
    print("=== 抽取表校验 / extraction validation ===")
    print("file: %s" % csv_path)
    print("inferred type: %s" % stype)
    print("rows: %d | NR/缺失单元格: %d" % (len(rows), len(nr_studies)))
    if nr_studies:
        print("  NR 明细(前10): " + "; ".join("%s.%s" % x for x in nr_studies[:10]))
    if cov_meta:
        print("协变量列: " + ", ".join("%s(%s)" % (c, k) for c, k in cov_meta.items()))
    print("verified_by_human: %s" % verified)
    print("-" * 60)
    for w in warnings:
        print("[WARN] " + w)
    for e in errors:
        print("[ERROR] " + e)
    print("-" * 60)
    if errors:
        print("[RESULT] 校验不通过：%d 个硬错误，须修正后才能 stamp/计算。" % len(errors))
        sys.exit(1)
    if not verified:
        print("[RESULT] 结构通过，但未人工核验；run_meta 守卫会拦截。请核验后 stamp --confirm。")
        sys.exit(0)
    print("[RESULT] 校验通过且已人工核验 ✅ 可直接喂 run_meta.py --data %s" % csv_path)


# ---------------------------------------------------------------------------
# subcommand: stamp
# ---------------------------------------------------------------------------
def cmd_stamp(args):
    csv_path = args.csv
    prov = load_provenance(csv_path)
    if prov is None:
        print("[ERROR] 无同伴 .provenance.json，无法 stamp。请先用 scaffold 生成。")
        sys.exit(2)
    if not args.confirm:
        print("[DRY-RUN] 将把 verified_by_human 置 YES。确认人工已逐行核验（含来源页码/表号）后加 --confirm。")
        sys.exit(0)
    prov["verified_by_human"] = True
    write_provenance(csv_path, prov)
    print("[OK] verified_by_human=YES -> %s" % provenance_path(csv_path))
    print("     现在 run_meta.py --data %s 将通过守卫。" % csv_path)


# ---------------------------------------------------------------------------
# subcommand: types
# ---------------------------------------------------------------------------
def cmd_types(args):
    print("支持的 Type（与 data_templates.md 对应）：")
    for t, spec in SCHEMA.items():
        cols = ", ".join(c for c, _ in spec["cols"])
        print("  %-18s %s" % (t, cols))
        print("  %-18s  效应量提示: %s" % ("", spec["measure_hint"]))


# subcommand: semantics — 语义标注字段清单（2026-12-08）
def cmd_semantics(args):
    print("语义标注字段（写入 provenance.semantic_annotations；不进 CSV 数据列）：")
    for field, spec in SEMANTIC_FIELDS.items():
        allowed = spec.get("allowed")
        line = "  %-20s %s" % (field, spec["desc"])
        print(line)
        if allowed:
            print("  %-20s 允许值: %s%s" % ("", ", ".join(allowed),
                  "（可多值，逗号/分号分隔）" if spec.get("multi") else ""))
        else:
            print("  %-20s 类型: %s" % ("", spec.get("kind", "str")))
    print("\n  提示: 完整口径见 references/semantic_annotations.md；advisory，不阻断计算。")


# subcommand: covariates — 疾病领域基线协变量建议（2026-12-08）
def cmd_covariates(args):
    key = (args.domain or "").strip().lower()
    domain = DOMAIN_ALIASES.get(key)
    if not domain:
        print("[ERROR] 未知领域 %r；支持: %s" % (
            args.domain, ", ".join(sorted(set(DOMAIN_ALIASES.values())))))
        sys.exit(2)
    cols = DOMAIN_BASELINE_COVARIATES[domain]
    print("[DOMAIN] %s -> %s" % (domain, ", ".join(cols)))
    print("[USE] scaffold --type <type> --covariates \"%s\" ..." % ",".join(cols))
    print("       （协变量仅作元回归/亚组提示；无法定位填 NR，不阻断）")


# subcommand: route — 可选格式路由（2026-11-27 P1-1）
def cmd_route(args):
    """异构原文格式 → 公开公式推导 → 规范 TE/SE CSV + 可重跑 derivation.R。

    默认不改写原 CSV（输出新文件），不触碰 provenance.verified_by_human；
    仍须人工核验（stamp --confirm）才进计算轨。
    """
    import csv as _csv
    import json as _json
    from format_router import route_and_derive

    with open(args.csv, encoding='utf-8-sig', newline='') as f:
        rows = list(_csv.DictReader(f))
    if not rows:
        print('[ERROR] 空 CSV：' + args.csv); return
    out_dir = args.out_dir or (args.csv + '.routed')
    res = route_and_derive(rows, output_dir=out_dir)
    out_csv = args.out or (args.csv.rsplit('.', 1)[0] + '_routed.csv')
    fields = ['study', 'source_format', 'te', 'se', 'derivation_formula']
    for r in res['rows']:
        for k in r:
            if k not in fields: fields.append(k)
    with open(out_csv, 'w', encoding='utf-8-sig', newline='') as f:
        w = _csv.DictWriter(f, fieldnames=fields, extrasaction='ignore')
        w.writeheader(); w.writerows(res['rows'])
    import os
    with open(os.path.join(out_dir, 'route_report.json'), 'w', encoding='utf8') as f:
        _json.dump({'unresolved': res['unresolved'], 'note': res['note'],
                    'n_rows': len(res['rows'])}, f, ensure_ascii=False, indent=2)
    print('[ROUTE] csv=%s derivation=%s unresolved=%d' % (
        out_csv, os.path.join(out_dir, 'derivation.R'), len(res['unresolved'])))
    if res['unresolved']:
        print('[ROUTE] 以下行保留 NR/未识别，不猜测：' + ', '.join(res['unresolved'][:8]))
    print('[ROUTE] 本层不替代人工核验闸；请核验后对输出 CSV 执行 stamp --confirm。')


def main():
    ap = argparse.ArgumentParser(description="meta-analysis 数据提取助手（草稿+人工核验闸）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_sc = sub.add_parser("scaffold", help="生成空白抽取表 + provenance 同伴文件")
    p_sc.add_argument("--type", required=True, help="binary/continuous/precomputed/rate/correlation/single_proportion/single_mean")
    p_sc.add_argument("--out", required=True, help="输出 CSV 路径")
    p_sc.add_argument("--studies", default="", help="逗号分隔的研究名，预填 study 列（可选）")
    p_sc.add_argument("--studies-file", default="", help="最终纳入清单文件（json/txt/csv），自动预填 study 列；与 --studies 合并去重。建议由 Stage3 人工确认后持久化")
    p_sc.add_argument("--covariates", default="", help="协变量列（逗号分隔，如 'latitude,allocation,vaccine_type'），追加到 binary/continuous 表；BCG 等需元回归/亚组分析时必填")
    p_sc.add_argument("--covariates-json", default=None, help="协变量类型覆盖 JSON（{列: 'int'|'float'|'str'}），未指定列自动按列名启发式判定")
    p_sc.set_defaults(func=cmd_scaffold)

    p_va = sub.add_parser("validate", help="校验已填 CSV 结构与数值合理性")
    p_va.add_argument("--csv", required=True, help="待校验 CSV")
    p_va.set_defaults(func=cmd_validate)

    p_st = sub.add_parser("stamp", help="人工核验通过后标记 verified_by_human=YES")
    p_st.add_argument("--csv", required=True, help="抽取 CSV")
    p_st.add_argument("--confirm", action="store_true", help="确认人工已核验（无此旗为 dry-run）")
    p_st.set_defaults(func=cmd_stamp)

    p_rt = sub.add_parser('route', help='可选：异构原文格式路由 + 公开公式推导（输出新 CSV，不替代核验闸）')
    p_rt.add_argument('--csv', required=True, help='已抽取的 CSV（含 study 与原文报告字段）')
    p_rt.add_argument('--out', default=None, help='输出归一化 CSV（默认 <原名>_routed.csv）')
    p_rt.add_argument('--out-dir', default=None, help='derivation.R / route_report.json 输出目录')
    p_rt.set_defaults(func=cmd_route)

    p_ty = sub.add_parser("types", help="列出支持的 Type 与列")
    p_ty.set_defaults(func=cmd_types)

    p_sem = sub.add_parser("semantics", help="列出语义标注字段与合法值")
    p_sem.set_defaults(func=cmd_semantics)

    p_cov = sub.add_parser("covariates", help="按疾病领域输出推荐基线协变量")
    p_cov.add_argument("--domain", required=True, help="疾病领域（如 t2dm/肿瘤/心血管/呼吸）")
    p_cov.set_defaults(func=cmd_covariates)

    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
