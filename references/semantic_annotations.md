# 语义标注规范 / Semantic annotations

> 2026-12-08 新增。来源：从 `medical-literature-data-extraction`（MLDE）的
> `references/statistical_conventions.md` 与 `extraction_schema.md` §3.8 吸收，
> 按本技能「数值可追溯 + 零猜测」红线改造。**仅审阅元数据，不进 CSV 数据列。**
> **字段合法值以 ct-base 单一真源 `ct-base/scripts/statistical_semantics.py` 为准**
> （2026-12-08 上收，§16.24 总纲；MA 的 `scripts/statistical_semantics.py` 为 publish_inject
> 注入副本，与真源逐字一致）。`extract_assist.py` 的 `SEMANTIC_FIELDS` 为 import 引用，不再自持定义。

## 0. 定位与边界（先读）

MLDE 面向**单篇幻灯叙事**，允许「从图中估算」「P 值当最高优先级字段」等解读型操作；
本技能面向**多篇可合并证据**，数字必须能追溯到原文报告值。因此吸收范围严格限定为：

| 从 MLDE 吸收 | 改造方式 |
|---|---|
| 终点层级归属（主要/次要/亚组交互/事后） | 字段 `endpoint_tier`；post_hoc/exploratory 只警告，不自动剔除 |
| 多重性校正识别 | 字段 `multiplicity`；none 且多终点 → 警告 I 类错误膨胀 |
| 研究假设类型 + 非劣效界值 δ | 字段 `hypothesis_type` / `ni_margin`；缺 δ → 警告 |
| 人群口径（ITT/Safety/PP） | 字段 `population`；跨研究不一致 → 警告 |
| P 值精度层级 | 字段 `p_value_precision`；不参与合并（合并靠效应量+CI） |
| 疾病领域基线指标映射 | `scripts/extract_assist.py covariates --domain` 输出建议协变量列 |
| 不确定性四级标记 | 字段 `uncertainty_flags`；**figure_estimated 升级为硬拦截** |

**明确不吸收**：`⚠️ 从图中估算 HR≈0.75` 直接进合并（违反 `format_router.py` 零猜测红线）；
P 值作为合并主输入；MLDE 的 PPT 桥接 JSON（下游不同）。

## 1. 存储位置

语义写在 `<csv>.provenance.json` 的 `semantic_annotations` 对象，按 study 索引：

```json
{
  "verified_by_human": true,
  "semantic_annotations": {
    "Zhang2020": {
      "endpoint_tier": "primary",
      "multiplicity": "bonferroni",
      "hypothesis_type": "superiority",
      "population": "itt",
      "p_value_precision": "exact",
      "uncertainty_flags": []
    },
    "Wang2019": {
      "endpoint_tier": "primary",
      "hypothesis_type": "non_inferiority",
      "ni_margin": 0.10,
      "population": "per_protocol",
      "p_value_precision": "threshold",
      "uncertainty_flags": ["not_reported"]
    }
  }
}
```

**为什么不进 CSV 数据列**：`run_meta.py --data` 的列检测按 Type schema 推断，附加列会干扰
`build_request`；provenance 同伴文件是既有的溯源通道（quality_gate / doi_ownership /
field_review 都在此），语义同属审阅元数据，沿用同一模式。

## 2. 字段定义

| 字段 | 允许值 | 作用 | 校验强度 |
|---|---|---|---|
| `endpoint_tier` | primary / secondary / subgroup_interaction / post_hoc / exploratory / unknown | 效应量所属终点层级 | 非法值硬拦；post_hoc/exploratory 警告 |
| `multiplicity` | none / bonferroni / gatekeeping_hierarchical / alpha_split / hochberg / unknown | 多重性校正策略 | 非法值硬拦；none 多终点警告 |
| `hypothesis_type` | superiority / non_inferiority / equivalence / unknown | 研究假设类型 | 非法值硬拦；非优效缺 δ 警告 |
| `ni_margin` | 浮点数或 NR | 非劣效界值 δ（原始尺度，与效应量同单位） | 类型提示 |
| `population` | randomized / itt / mitt / per_protocol / safety / unknown | 数值所属分析人群 | 非法值硬拦；跨研究不一致警告 |
| `p_value_precision` | exact / threshold / ns / not_reported / unknown | P 值精度层级 | 非法值硬拦；不参与合并 |
| `uncertainty_flags` | not_reported / ambiguous / abstract_only / figure_estimated（多值） | 不确定性标记 | 非法值硬拦；figure_estimated **硬拦截** |

### 2.1 P 值精度层级（源自 MLDE §1.1，仅作标注）

`exact`（P=0.032）> `threshold`（P<0.001）> `ns`（未达显著）> `not_reported` > `unknown`。
合并计算用效应量 + 95%CI，P 值只用于解读与 GRADE 理由，不作为输入数据。

### 2.2 终点层级陷阱表（源自 MLDE §1.2）

| 原文表述 | 正确归属 |
|---|---|
| "The primary endpoint was met (P=0.02)" | primary |
| "Key secondary endpoint: HR 0.80, P=0.03" | secondary |
| "Subgroup analysis … (P for interaction=0.12)" | subgroup_interaction（交互 P，非各组 P） |
| "In a post-hoc analysis …" | post_hoc（标记后禁止当预设主要终点解读） |

### 2.3 人群口径（源自 MLDE §3.1）

区分 Randomized N / ITT N / Safety N / Per-Protocol N。同一合并表内混用不同口径会导致
分母不可比；`validate` 检测跨研究不一致并警告，是否合并由人工裁定。

## 3. 疾病领域协变量建议（源自 MLDE §3.8）

```bash
python scripts/extract_assist.py covariates --domain 肿瘤
# [DOMAIN] oncology -> age, sex_male_pct, ecog_ps, prior_lines, pdl1_tps, met_sites
# [USE] scaffold --type <type> --covariates "age,sex_male_pct,..." ...
```

支持领域：`t2dm` / `cardiovascular` / `oncology` / `respiratory` / `autoimmune` / `infection`
（含中文别名）。输出仅作 `--covariates` 的建议列表；协变量列用于元回归/亚组分析，
无法定位填 `NR`（不阻断）。默认表：

| 领域 | 推荐基线协变量 |
|---|---|
| t2dm | age, sex_male_pct, hba1c, fpg, bmi, disease_duration |
| cardiovascular | age, sex_male_pct, lvef, nt_probnp, prior_mi, prior_cabg |
| oncology | age, sex_male_pct, ecog_ps, prior_lines, pdl1_tps, met_sites |
| respiratory | age, sex_male_pct, fev1_pct_pred, exacerbation_history, ics_laba_use |
| autoimmune | age, sex_male_pct, crp, das28, pasi |
| infection | age, sex_male_pct, viral_load, cd4_count |

## 4. 校验与门禁行为

`scripts/extract_assist.py validate --csv <file>`：

- 语义字段合法值检查 → 非法值 **硬错误**（exit 1，阻断 stamp/计算）
- 高危组合（post_hoc / 缺 δ / 人群口径不一致 / figure_estimated）→ **警告**，不阻断
- 无 `semantic_annotations` → 警告「未登记」，存量表兼容

`scripts/extraction_guard.py check_verified()`（run_meta 入口闸）：

- 仅一条语义硬红线：`uncertainty_flags` 含 `figure_estimated` 的研究在表中 → `figure_estimated_blocked`
- 其余语义 advisory 不阻断；`--trust-data` 可显式担责放行
- 无 `semantic_annotations` → 完全跳过，存量行为不变

## 5. 工作流接线

```bash
# 1) scaffold（provenance 自动含空 semantic_annotations）
python scripts/extract_assist.py scaffold --type binary --out extracted.csv \
    --studies-file included_studies.json

# 2) agent 读全文，填 CSV 数值 + 在 provenance.semantic_annotations 逐研究填语义

# 3) 校验（数值 + 语义）
python scripts/extract_assist.py validate --csv extracted.csv

# 4) 人工核验 + 打章
python scripts/extract_assist.py stamp --csv extracted.csv --confirm

# 5) 计算（guard 自动检查，figure_estimated 会被拦截）
python scripts/run_meta.py --query "..." --data extracted.csv --out-dir <工作区>
```

## 6. LLM study 标签复核（可选，2026-12-08）

### 6.1 解决什么

`pdf_extractor.py` 的 study 字段存在系统性误抓：组名（`placebo group`）、亚组（`Male`、
`≤65 yr`）、终点名（`HHF`）、统计量标记（`HR (p3)`）、题录碎片被当成独立研究名。
基准去重样本中此类标签占 152/1277（11.9%）。**亚组被当独立研究合并是 Meta 分析最致命的
错误类型**——同一研究的多个亚组会被重复计入，且语义层标注无法自动修复它。

### 6.2 定位（不越界）

LLM 只做**标签语义判定**，不做抽取：

| 交给 LLM | 不交给 LLM |
|---|---|
| study 标签是否可独立标识一项研究 | 任何效应量/CI/样本量数值 |
| 组名 / 亚组 / 终点名的识别 | 数值换算或勾稽（仍由 check_te_sete 负责） |

理由：叙述句数值 99.8% 可在原文逐字回溯，是引擎的核心资产；LLM 产出数值会引入幻觉。
判定任务（"这个字符串是不是研究名"）才是 LLM 擅长的语义分类。

### 6.3 用法

```bash
# 复核（默认：REJECT 移出主表；LLM 不可用 → KEEP + 警告）
python scripts/llm_verify.py --csv extracted.csv

# 只看报告不写文件
python scripts/llm_verify.py --csv extracted.csv --dry-run

# 严格模式：LLM 不可用/解析失败也按 REJECT（宁可少到极致）
python scripts/llm_verify.py --csv extracted.csv --strict
```

输出：
- `<name>.llm_verified.csv` — 复核后主表（只含 STUDY 行）
- `<name>.llm_rejected.csv` — 被拒行 + `_llm_reject_reason`（**可逆**，可人工捞回）
- `<name>.llm_verified.csv.provenance.json` — 审计块 `llm_verification`
  （逐标签判定 + 理由 + 状态计数）；若源表已 stamp，复核后**自动撤销**
  `verified_by_human`，必须重新人工核验。

### 6.4 准确率证据与边界

| 测试 | 结果 |
|---|---|
| 20 个真实问题标签 | 20/20 REJECT 正确 |
| 三分类 28 例 | ACC 92.9%，precision 90.9% |
| **保守二分类 30 例** | **30/30，precision 100%** |
| 真实 PDF 表格 7 行配对 | 7/7 与原文逐字一致 |

⚠️ 上述为**小样本合成用例，不是金标准**；真正 precision/recall 需人工标注集。
LLM 救不了 41% 零行文献（无文本层/无表格结构）；也不构成双人独立抽取，方法学红线不变。
OCR 路径已冻结：除非有极大正确率提升证据，否则不引入（扫描页仅 8 页，占比极小）。

### 6.5 接线位置

建议在 **A4 抽取产出 CSV 之后、人工核验 stamp 之前**运行本脚本：

```
pdf_extractor → extract_assist scaffold → llm_verify（标签门禁） → 人工逐行核验 → stamp → run_meta
```

脚本为独立文件，不改 `pdf_extractor.py` / `features.py` / `extraction_guard.py` 的既有逻辑。
