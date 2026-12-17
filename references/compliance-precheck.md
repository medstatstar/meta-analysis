# PRISMA 2020 / AMSTAR-2 Compliance Pre-check（合规预检）

> Grounding: PRISMA 2020 — Page MJ et al., BMJ 2021;372:n71 (checklist of 27
> items); AMSTAR-2 — Shea BJ et al., BMJ 2017;358:j4008 (16-item critical
> appraisal tool, 7 critical domains). GRADE — Guyatt GH et al., J Clin
> Epidemiol 2011. ⚠️ Claims without source → `⚠️ official verify`.

## Purpose

Identify methodological risks **at topic-selection stage** — before time and
money are spent — so the final review is publishable/registerable.

## PRISMA 2020 — key items pre-check（选题期重点条目）

Full checklist has 27 items; at topic stage we pre-check the 11 that depend on
upfront design (status: ✅ ok / ⚠️ plan needed / ❌ gap).

| # | Item | Topic-stage question | Typical status at topic stage |
|---|---|---|---|
| 1 | Title | Title identifies it as a systematic review | ✅ decide at report |
| 2 | Abstract | Structured abstract plan | ✅ |
| 3 | Rationale | Existing evidence summarized (incl. dedup findings) | ⚠️ needs dedup layer |
| 4 | Objectives | PICO-objectives aligned | ✅ after Gate 2 |
| 5 | Eligibility | Inclusion/exclusion pre-specified | ⚠️ draft at topic stage |
| 6 | Information sources | Databases listed (PubMed/Embase/Cochrane/…non-English) | ⚠️ depends on scope |
| 7 | Search strategy | Full strategy reported (PRISMA-S) | ⚠️ draft search blocks |
| 8 | Selection process | Duplicate screening + AI/LLM-assisted screening declared | ⚠️ declare if used |
| 9 | Data collection | Extraction form + pilot | ❌ gap at topic stage → plan |
| 10 | Risk of bias | RoB 2 / ROBINS-I / QUADAS-2 / NOS / **PEDro**（非药物干预 RCT）chosen per design | ✅ choose with meta type |
| 11 | Effect measures | Effect measure per outcome (RR/OR/HR/MD/SMD) | ✅ after Gate 2 (R5 guard) |
| 16 | Equity (PROGRESS-Plus) | Consideration of equity-relevant dimensions | ⚠️ consider at topic stage |
| 19 | Synthesis methods | Heterogeneity threshold + subgroup plan pre-specified | ⚠️ pre-set I² trigger |

> Items 12–15, 17–18, 20–27 (results/risk of bias across studies, certainty,
> discussion, registration) are confirmed at write-up — not topic-stage gates.

### 质量工具选择补充（2026-11-26，PEDro）

#10 的工具选择须按研究设计选，不可一律 RoB 2：

| 研究设计 | 推荐工具 |
|---|---|
| 药物/一般干预 RCT | RoB 2 |
| 非随机干预（队列/病例对照） | ROBINS-I |
| 诊断准确性 | QUADAS-2 |
| 观察性研究（预后/病因） | NOS |
| **物理治疗/康复/营养等非药物干预 RCT** | **PEDro**（11 项，0–10 分；项目 1 外部效度不计分） |

> 领域适配提醒：PEDro 的“受试者盲法 / 治疗师盲法”在饮食/运动干预 RCT 中普遍不可行而失分，这是领域特点，不必然等于研究质量差；评估者盲法（项目 7）通常可实现，应重点看。

### 质量分级合并门禁（2026-11-26，P0）

以质量工具评分对纳入研究分级，作为**合并输入的前置门禁**（与 DOI 归属门禁并列，两者都过才算合格）：

| 分级（以 PEDro 为例，其余工具按可比阈值换算） | 处理 |
|---|---|
| 差（PEDro 0–3） | **排除出系统评价与定量合并** |
| 一般（PEDro 4–5） | 仅纳入定性综合，排除出定量合并 |
| 良好（PEDro 6–8） | 纳入 Meta 分析 |
| 优秀（PEDro 9–10） | 纳入 Meta 分析，作为高质量证据参考 |

**执行点**：Stage 4 数据提取后、Stage 5 合并前，逐研究登记质量工具与分数；差/一般级不进入效应量合并。分级须记录工具名、评分人、评分日期与逐项依据（可回溯到原文页码/表格）。**此门禁只看方法学质量，不替代 claim_audit 的来源支持判定，也不替代注册门。**

## AMSTAR-2 — 7 critical domains（7 个关键弱点规避）

| Critical domain | Topic-stage action |
|---|---|
| 1. Protocol registered (PROSPERO) before data extraction | Register or at least commit to pre-registration in next actions |
| 2. Comprehensive search (≥2 databases + reference lists + grey) | Draft multi-DB plan (dedup layer already covers 3) |
| 3. Duplicate study selection & extraction | Pre-specify dual-review process (or AI-assisted with human audit) |
| 4. Excluded studies justified | Plan a PRISMA flow with reasons |
| 5. Risk of bias assessed & incorporated | Choose RoB tool now (RoB 2 / ROBINS-I / QUADAS-2 / NOS) |
| 6. Meta-analysis methods appropriate (heterogeneity, I²) | Pre-set heterogeneity strategy (I² >50% → subgroup/regression) |
| 7. Publication bias investigated | Pre-plan Egger/Begg/trim-fill (this skill's `analyze_publication_bias`) |

## Registration gate（2026-11-26 · 正式检索前置硬门）

> **来源**：`ozrwayne/rw-research-skill` v0.15.3 的 `rw-review-methods`（Apache-2.0）。把 AMSTAR-2 第 1 条从「承诺注册」升级为**可核验的阻断门**。

**适用范围**：正式系统评价 / Meta 分析的正式检索与题录导入；选题期的快速查重探针（dedup probe）不受此门约束。

| 项 | 要求 |
|---|---|
| 综述类型 | 先选类型（系统评价 / 范围综述 / 其他），再选报告规范；**PRISMA 是报告规范，不是实施方法** |
| 注册平台 | 系统评价用 PROSPERO；**范围综述用 OSF** |
| 核验字段 | 注册 ID + URL + **带时区时间戳** + 协议版本 + 冻结文件 hash |
| 时间顺序 | **正式检索时间早于注册时间 → 阻断**；注册文件 hash 不匹配 → 阻断 |
| 内部协议 | 内部 protocol acceptance **不等于** registration |

**阻断行为**：注册门未通过时，不开始正式检索、不导入题录、不开始批量筛选；只输出缺口清单与下一步。协议偏离事后记录时间、理由与对结论的影响。

**双人筛选门**：两次模型输出**不等于**两位人工独立筛选。缺第二份独立记录时标 `single_reviewer / pending_review`，未裁决冲突不写成「双人完成」；AI 辅助单列，不冒充第二位人工 reviewer。流程计数来自逐条筛选日志，不从最终纳入数倒推。

**outputs**： registration record（id / url / timestamp_tz / version / frozen_hash）+ registration_gate verdict（`PASS` / `REVIEW` / `BLOCK`）+ screening independence status。

## Overall compliance risk

| Risk | Meaning | Topic-stage action |
|---|---|---|
| 🟢 Low | All 11 PRISMA items ✅/⚠️ with plan; 7 AMSTAR-2 domains addressable | Proceed to Stage 5 |
| 🟡 Medium | 1–2 ⚠️/❌ gaps with clear fixes | Fix in report; delay verdict if gate-blocking |
| 🔴 High | Dedup duplicate, PICO not searchable, or effect measure mismatch | **Stop** — rework topic (back to Stage 1/2) |

## Output fields (JSON `compliance`)

```json
"compliance": {
  "prisma": [
    {"item": "1", "status": "ok", "note": "title identifies SR"},
    {"item": "5", "status": "plan", "note": "draft eligibility at topic stage"},
    {"item": "9", "status": "gap", "note": "extraction form to be built"}
  ],
  "amstar2": [
    {"domain": "protocol", "status": "plan", "note": "PROSPERO before extraction"},
    {"domain": "publication_bias", "status": "ok", "note": "Egger/Begg/trim-fill via skill"}
  ],
  "overall_risk": "yellow",
  "note": "2 gaps with clear fixes; re-check at protocol stage"
}
```

## Related skill resources

- RoB tools: `references/rob2-plot.md`, `references/review_workflow.md` (PRISMA flow)
- Publication bias: SKILL.md Core Functions → `analyze_publication_bias`
- GRADE: SKILL.md Core Functions → Quality module
