# 自动升级资产索引 · meta-analysis

> 本索引由 `ct-update/scripts/asset_index.py sync` 自动生成，请勿手工编辑。
> SKILL.md 登记一次性指针后，处理任务时按「触发场景」匹配并按需加载下列资产；
> 指针状态由 `asset_index.py --verify` 核验。

生成日期：2026-12-17 ｜ 资产数：9

| 触发场景 | 资产文件 | 来源 | 影响判定 | 落盘日期 |
|---|---|---|---|---|
| meta-analysis / multilevel-models 分析模块 (AlterLab-IEU/AlterLab-Academic-Skills) 的 239 技能学术库中的 Social-Science Workflow 线：m… | `references/auto_improve_20261129_meta-analysis_F.md` | 竞品扫描 | compatible | 20261129 |
| 在 ct-meta 增补 ITC 桥接方法参考：IPD 与 AgD 融合时的 balancing weights/TMLE 估计流程、人群重加权与 estimand 一致性检查清单，供网状/间接比较 Meta 分析参考。 | `references/auto_improve_20261210_meta-analysis_IMP-1204-03.md` | 情报建议 | compatible | 20261210 |
| 在 references/comparator_stratified_synthesis.md 新增合并规范（Preprints 2026 PTSD 345 RCT）：①合并效应按对照类别×治疗模态分别报告，不输出单一文献级合并值（wait… | `references/auto_improve_20261212_meta-analysis_IMP-1212-05.md` | 情报建议 | compatible | 20261212 |
| auto_improve_20261214_meta-analysis_A.md | `references/auto_improve_20261214_meta-analysis_A.md` | 情报参考 | reference | 20261214 |
| auto_improve_20261214_meta-analysis_IMP-1128-06.md | `references/auto_improve_20261214_meta-analysis_IMP-1128-06.md` | 情报参考 | reference | 20261214 |
| meta-analysis / multilevel-models 分析模块 (AlterLab-IEU/AlterLab-Academic-Skills) 的 239 技能学术库中的 Social-Science Workflow 线：m… | `references/auto_improve_20261215_meta-analysis_I.md` | 竞品扫描 | compatible | 20261215 |
| 补 references/rob_stratified_pooling.md：主分析仅合并低偏倚风险研究（RoB 2 低组），同时报告全研究合并结果与两组间差异检验 P 值（示例 RR 0.74 vs 0.95，P=0.003），避免高偏倚… | `references/auto_improve_20261215_meta-analysis_IMP-1215-02.md` | 情报建议 | compatible | 20261215 |
| 新增 references/ai_evidence_synthesis_requirements.md：①八项要求逐项自查——透明度、预规划、增益性（additionality）、可信性、伦理、问责、合规、评价；②六步实施——考虑是否使用 … | `references/auto_improve_20261217_meta-analysis_IMP-1217-06.md` | 情报建议 | compatible | 20261217 |
| | meta-analysis | ITC/NMA 中若用 ML 做异质性建模/协变量调整，参考 DML 交叉拟合思路降低 nuisance 偏差（与 IMP-1204-03 TMLE 桥接互补）。 | S1 | | `references/intel_20261208_meta-analysis.md` | 情报参考 | reference | 20261208 |

## 使用纪律

0. 只加载本索引登记的**技能专属件**（`auto_improve_*` / `intel_<date>_<本技能名>.md`）；`references/intel_<date>_<slug>.md` 是历史共享注入的母本副本、不在索引内，不要重复加载。
1. 本索引中的资产是**本地未发布资产**，只作方法学参考/核查清单，不是已生效的确定性规则。
2. 涉及关键结论前须核对一手来源；资产中的竞品实现描述不代表本技能已具备该能力。
3. 新资产由每日流水线自动落盘并同步本索引；本文件不手工维护条目。
