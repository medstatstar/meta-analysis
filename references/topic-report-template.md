# Topic Report Template（选题报告模板 · 3 部分 / 15 节 + 附录 A）

> Filled automatically by `scripts/generate_topic_report.py` (Mode A) or by
> hand (Mode B). Placeholders in `{{DOUBLE_BRACES}}`. Grounding per
> `topic-selection.md`; every factual claim carries its source.
>
> 结构（2026-11-02 精简）：
> Part 1 能不能过：裁决与评分 §1–§5 ·
> Part 2 怎么改：重构路径 §6–§10（无重构需求时仅 §6 说明）·
> Part 3 依据与合规 §11–§15 + 附录 A。
>
> §11–§13 均针对「原选题」（优化前状态），与 Part 2 的重构后方案明确区分。
> 原先 6 部分 / 22 节中重复的内容（结局、亚组、风险、合规在正文与治理块各写
> 一遍）已合并；治理块只保留「未覆盖项」。

# {{title}}

**Slug**: `{{slug}}` | **Date**: {{date}} | **Path**: {{path}}
**Verdict**: **{{verdict}}** (total {{scores.total}}/{{scores.total_max}})

---

## Part 1 · 能不能过：裁决与评分（Verdict & Scores）

### 1. 结论摘要（Executive Summary）

**裁决 Verdict**: **{{verdict}}** — 总分 **{{scores.total}}/{{scores.total_max}}**
**原因 Reason**: {{verdict_note}}
**缺口证据 Gap evidence**: {{gap.summary}}
**出路 Path forward**: 按 Part 2（§6–§10）重构路径调整；首选方向见 §5。

### 2. 六维评分（Six-Dimension Scores）

| Dimension | Score /5 | Anchor reason |
|---|---|---|
| Clinical value | {{scores.clinical}} | {{score_anchors.clinical}} |
| Methodological feasibility | {{scores.feasibility}} | {{score_anchors.feasibility}} |
| Data availability | {{scores.data}} | {{score_anchors.data}} |
| Novelty | {{scores.novelty}} | {{score_anchors.novelty}} |
| Heterogeneity controllability | {{scores.heterogeneity}} | {{score_anchors.heterogeneity}} |
| Bias & reproducibility | {{scores.reproducibility}} | {{score_anchors.reproducibility}} |
| **Total** | **{{scores.total}}/{{scores.total_max}}** | 评分规则: ≥25 强烈建议 / ≥21 建议 / ≥15 暂缓 / <15 不建议; 任一维 ≤2 一票否决 |

### 3. 交叉检查（Cross-Check Rules R1–R7）

{{cross_checks}}
*List each rule that fired and what was re-examined.*

### 4. 查重与真实缺口证据（Dedup & Real-Gap Evidence）

| Layer | Result |
|---|---|
| PROSPERO | {{dedup.prospero}} |
| Cochrane | {{dedup.cochrane}} |
| PubMed (5y) | {{dedup.pubmed}} |
| Non-English | {{dedup.non_english}} |

Near-duplicate judgment: **{{dedup.near_duplicate}}**

**Increment statement**: {{dedup.increment}}
*Required verbatim — reviewers reject reviews without a documented increment.*

{{gap}}
*Real-gap evidence from the live probe (Cochrane / PubMed); `unverified` when the probe is unavailable.*
*宽/窄方向行与窄/宽比行**只在真跑父方向探针拿到真实值时**才渲染；未跑则整行不出现（不留「—」）。*

### 5. 候选方向缺口全景（Candidate Landscape）

{{candidate_landscape}}
*Candidate directions ranked by real gap (同类 SR/MA 严格口径数), R7 guard.*
*原题方向 = 窄方向本身：其窄 PubMed 与窄/宽比由 §4 真跑值回填，无需另行提供。*

---

## Part 2 · 怎么改：重构路径（Reconstruction Pathway）

> 仅当 verdict 为 `veto:*` / `hold` 且云端大模型返回 `reconstruction` 时渲染 §6–§10。
> **2026-11-18 用户裁定**：Part Two 全部文字判断内容由云端大模型生成（方向校验也在云端
> prompt 内完成）；**云端不可用则整块不渲染 Part Two**，不降级本地模板、不给「无需重构」占位。
>
> **⚠️ 重构方向按「最弱维度」定**（云端 prompt 强制两步法）：
> 数据可得性 ≤2 → 「做加法」（放宽 PICO / 换更易获取的结局指标 / 扩展检索 /
> 单组率合成 / 真实世界数据）；新颖性饱和 → 「做减法」（收窄人群/亚组、换终点
> 层级）。方向不得写反——本地已无校正安全网，源头必须写对。

### 6. Why Reconstruct（重构动因）

{{reconstruction.why}}

### 7. Reconstructed Question & Outcomes（重构后的研究问题与结局）

**主要结局 Primary outcomes**: {{reconstruction.primary_outcome}}

**次要结局 Secondary outcomes**: {{reconstruction.secondary_outcome}}

<!-- 守卫：§7 主要结局只认 primary_outcome 字段，不得在此追加固定效应量建议
     （曾硬编码「连续变量取代复合硬终点」，与正文按主题填的主要结局矛盾）。 -->

### 8. Differentiation Design & Analysis（差异化设计与分析策略）

**预设亚组（增量核心）Pre-specified subgroups**: {{reconstruction.subgroups}}

**分析要点 Analysis considerations**: {{reconstruction.analysis}}

### 9. Expected Score Impact（预期评分影响）

{{reconstruction.score_impact}}
*建议按此重新检索缺口即可。*

### 10. Caveats & Risks（风险与注意事项）

{{reconstruction.caveats}}

---

## Part 3 · 依据与合规（Evidence & Compliance）

> §11–§13 描述**原选题**（优化前）的依据与合规；优化后的方案见 Part 2。

### 11. 原选题：研究问题与分析类型（Research Question & Meta Type）

{{background}}

| Element | Definition | Search terms |
|---|---|---|
| P | {{pico.P}} | {{pico.search_terms.P}} |
| I/E | {{pico.I}} | {{pico.search_terms.I}} |
| C | {{pico.C}} | {{pico.search_terms.C}} |
| O | {{pico.O}} | {{pico.search_terms.O}} |

Filters: {{pico.search_terms.filters}}
*Decomposition must be operationally searchable — see `pico-guide.md` self-check (Gate 2).*

**Type**: {{meta_type}}

{{meta_type_rationale}}

**选型决策树 Decision tree**: pairwise（2 臂，OR/RR/MD）→ NMA（≥3 臂，排序与间接比较）
→ IPD-MA（需个体数据，时间-to-事件分层）。R2 守卫：≥3 干预臂不得选 pairwise。

**检索策略 Search strategy**: {{search_strategy}}

Expected studies: {{expected_studies}}

### 12. 原选题：方法学预案（Methodological Plan）

**主要结局与效应量 Outcomes & effect measures**: {{outcomes}}
*Each outcome must map to an effect measure (R5 guard): OS→HR, ORR→RR, MD/SMD for continuous.*

**预设亚组与敏感性 Subgroups & sensitivity**:

Subgroups: {{subgroups}}
Sensitivity: {{sensitivity}}
*Heterogeneity threshold pre-set (e.g. I²>50% → subgroup/regression).*

**潜在风险与对策 Risks & mitigations**: {{risks}}

### 13. 原选题：合规预检（PRISMA 2020 / AMSTAR-2 Pre-check）

**PRISMA 2020 key items** (topic-stage 11 items):

| Item | Status | Note |
|---|---|---|
{{prisma_rows}}

**AMSTAR-2 critical domains**:

| Domain | Status | Note |
|---|---|---|
{{amstar2_rows}}

**Overall compliance risk**: {{compliance.overall_risk}} — {{compliance.note}}

### 14. 建议后续步骤（Recommended Next Actions）

{{next_actions}}
*If verdict is recommend/proceed → PROSPERO registration must be first action (R6 guard).*

### 15. 未覆盖项（Uncovered Items）

{{uncovered_items}}
*Uncovered items are the default failure mode; silent pass is forbidden.*

---

### A. PROSPERO Registration Mapping（PROSPERO 注册对照）

Ready: {{prospero.ready}} | Missing: {{prospero.missing}}

{{prospero.mapping_note}}

---

*Generated by meta-analysis skill — topic selection module
(`references/topic-selection.md`). Sources: PRISMA 2020 (BMJ 2021;372:n71),
AMSTAR-2 (BMJ 2017;358:j4008), Cochrane Handbook v6.x.*
