# Topic Selection Assessment Framework（选题评估框架）

> Reference design inspired by the public `meta-analysis-topic-selector` skill
> (ClawHub @wenhan9739) and adapted to this skill's local-first, R-engine
> architecture. Registered as a ct-update competitor (2026-08-15).
> Grounding: PRISMA 2020 (Page MJ et al., BMJ 2021;372:n71), AMSTAR-2
> (Shea BJ et al., BMJ 2017;358:j4008), Cochrane Handbook v6.x, GRADE.
> ⚠️ Any claim without a source here → `⚠️ official verify` + ask user.

## Purpose

Turn "I want to do a meta-analysis but have no topic" (or a candidate topic)
into an **auditable, output-driven decision**: should this topic be done, and
in which meta-analysis type — **before** any R analysis runs.

This module is the **upstream gate** of the skill. It does NOT compute pooled
estimates; it decides whether a topic deserves a full analysis, and pre-checks
methodological compliance.

## When to trigger

- "我想做 Meta 分析但没选题" / "I want a meta-analysis but have no topic"
- User offers a direction and asks whether it is feasible
- Reviewer rejected a topic as "duplicate / no increment" — need re-evaluation
- Before PROSPERO registration — methodological pre-audit
- User asks for a structured topic-selection report

**Not applicable**: user is already at data-extraction / pooling stage →
route to the normal analysis pipeline (Core Functions in SKILL.md).

## Topic Gating (选题门控) — A dedup_probe / B ct-search

> **First action on the topic track (before any probe).** The topic track must
> NOT silently run a probe. It must first run the deterministic gate
> `python scripts/topic_gate.py --topic "<topic>"` and route on its decision.
> The gate is **zero-LLM, zero-network**: it only checks whether ct-literature
> is installed (informational only) and assembles both command paths. **Neither
> path requires any install.** It returns `ask_user=true` with a two-option
> choice (A full retrieval / B simple probe), presented by the agent via
> AskUserQuestion. (Updated 2026-11-20: A path no longer requires ct-literature;
> it now runs the in-skill `dedup_probe`, the exact same retrieval code the Web
> workbench calls.)

### Decision tree

```
python scripts/topic_gate.py --topic "<topic>" [--topic-en ...] [--picos '<json>']
        │
        └─ ask_user = true → 先 AskUserQuestion 二选一：
              A) 完整检索 / B) 简化探针
        │
        ├─ 选 A) 完整检索（dedup_probe，无需安装任何技能）
        │     ▸ 跑 dedup_command（in-skill，与 Web 工作台同一份取数逻辑）：
        │         python scripts/run_topic_assessment.py --topic "<topic>" \
        │           [--topic-en "<topic_en>"] [--picos '<json>'] --year-from <y-5>
        │     ▸ 底层执行层已归一到 ct-literature 的 fetch_europepmc / fetch_pubmed
        │       （安装时经 cross_skill_loader 自动复用）；未安装时走 http_fetch 兜底
        │       —— 因此装不装 ct-literature，A 路径取数代码完全相同。
        │     ▸ 参数口径：topic 原文 + topic_en（已确认英文检索关键字）；A2 手改优先。
        │       PICOS 只参与评分，不进入检索式（2026-12-10 裁定）。
        │     ▸ 若已装 ct-literature 且用户额外要「本地 PRISMA + Excel/HTML 交付」，
        │       gate 另给 optional_ct_literature_command 作为增强项（非必需）。
        │
        └─ 选 B) 简化探针（no install）
              ▸ 直接调用 ct-search 远端服务（ct_search_command）：
                  python adapters/ctsearch_client.py search \
                    --source ncbi --keyword "<topic>" --year-from <y-5>
                  （NCBI 为主口径；EPMC 仅交叉校验 / Cochrane 专项。search 子命令不接受 --run）
              ▸ 用真实命中数 + 标题作为 Stage-4 去重证据。
              ▸ Absolute fallback (ct-search unreachable even in branch B):
                走 A 路径 in-skill `adapters/literature_probe.py`（内置 http_fetch 兜底）。
                Never leave topic selection without a real-hit-count probe.
```

### Why this path
- **A 与 Web 工作台同源**：`dedup_probe` 是两处共用的唯一检索实现，参数口径已对齐（topic + topic_en + picos），底层取数函数完全相同；装 ct-literature 时复用其 fetcher、不装时走兜底，能力不降级。
- **B 是速度优先的轻量分支**：ct-search 云端（与 ct-literature 共用后端、无需安装），只要命中数 + 标题，供快速筛选选题。
- **ct-literature 本地全编排是可选增强**：6 源 + PRISMA + anti-hallucination + Excel/HTML 交付，仅在用户明确需要交付物时作为 `optional_ct_literature_command` 提供，不再是完整检索的前置条件。

⛔ **Red line preserved**: regardless of which path supplied them, candidate ranking MUST be grounded in the probe's real `hit_count` + the 6-dim score card (R7). The LLM never free-forms "which direction is good".

## Dual path entry（双路径入口）

| User signal | Path | Output |
|---|---|---|
| "5 分钟告诉我能不能做" / "quick feasibility" | **Quick Assessment** | 1-page decision card: rough 6-dim scores + verdict + **live real-gap evidence** (Cochrane/PubMed probe + broad-direction ratio) + top risks (≤30 min) |
| "给我一份选题报告" / "PROSPERO 预审计" | **Full Assessment** | 5-stage workflow → 3-part / 15-section report (`generate_topic_report.py`) |
| "被拒为重复了" | **Dedup re-review** | Increment re-review report (subset of Full: Stage 4 only + verdict) |

> Quick Assessment must NOT give a final go/no-go — it is a screen.
> If Quick returns ⚠️ or ❌ on any dimension → recommend Full Assessment.
>
> **Quick 卡必须携带真实缺口证据（2026-09-08 融合）**：仅给六维评分而不给缺口依据，会让"新颖性"变成空中楼阁（旧版曾因缺失此层被质疑）。Quick 路径须**实时跑探针**两次——① 窄方向主题，② 其宽泛父方向（如「PD-1 NSCLC 二线」→「NSCLC 免疫治疗」），用 `literature_probe.py` 取 `cochrane.hit_count` / `pubmed_meta.hit_count`，算 `ratio = 窄.PubMed / 宽.PubMed` 作为**展示佐证**（不参与判定），落到 `gap` 字段并渲染进卡片（见 Output contract）。探针不可用时 `verdict="unverified"`，卡片显示"未验证"，**不得**用模板数字硬填。可用 `adapters/build_gap_probe.py` 一键跑窄方向（`--broad` 可选父方向）探针并产出 `gap` 字段（`--out gap.json` 单独输出，或 `--merge-into input.json` 合并进选题 input 直接喂给 `generate_topic_report.py`）。**能给出真实父方向检索词就必须真跑**（如「PD-1 NSCLC 二线」→「NSCLC 免疫治疗」）；**给不出则整个 `broad` 与 `ratio_narrow_over_broad` 缺省，渲染层整行不显示（不留「—」）**——禁止用窄方向命中数推算。**verdict 由 `topic_assess.judge_gap()` 统一判定（见下方唯一判定标准），脚本不再自行按 ratio 判。**
>
> **⚠️ 唯一判定标准（2026-11-18 统一判定逻辑；2026-12-10 裁定 A 把主口径源改为 NCBI，见 `topic_report_dialog.md` §2.15）**：缺口 Verdict **只由 `topic_assess.judge_gap()` 判定**，依据是**同类 SR/MA 的严格口径绝对数**（NCBI `[pt]`=SR/Meta 过滤 + Cochrane，非全文宽匹配），阈值 **≥200 高度饱和 · ≥100 饱和 · ≥20 需谨慎 · ≥5 真实缺口 · <5 近空白**。
> - **禁止**在任何路径另用 `ratio < 0.3` / `Cochrane < 10` 等旧阈值自行判定——那是已废弃的窄/宽比值机制。
> - `ratio = 窄.PubMed / 宽.PubMed` **仅作展示佐证**（`gap.ratio_narrow_over_broad` 字段），**不参与 verdict 判定**；`build_gap_probe.py` 已改为调用 `judge_gap()` 统一判定。
> - Web 工作台走 `topic_assess.assess()` → `judge_gap()`；对话 Quick 报告走 `build_gap_probe.py` → `judge_gap()`；两路径同一主题必须给出**完全相同的 verdict / label / 依据**。
> - **判定平台（2026-12-10 裁定 A）**：同类 SR/MA 严格口径**主口径为 NCBI PubMed**（`[pt]` 人工标引 + `[tiab]` 标题摘要，不含原始研究）；**Europe PMC 为交叉校验**（`PUB_TYPE` 过滤），NCBI 拿不到时才回退。切换理由：七主题实测 NCBI 恒 ≥ EPMC（16/467/76/43/8/95/7 vs 15/444/61/37/7/87/7）、延迟 P50 0.9s vs 5.9s、EPMC 解析器两个月踩两坑。报告 §4 标签写明**实际用到的平台**（`gap.broad_source`），`PUB_TYPE`/`[pt]` 这类内部检索语法只作表注人话解释，**不得出现在标签里**（2026-11-18 用户反馈费解）。
> - Verdict 与六维“新颖性”互校：新颖性给 4–5 但缺口判定 `saturated` 时，触发 R3 复核。

## Six-dimension scoring model（六维评估模型）

Each dimension scored 0–5 with a **mandatory anchor reason** ("should be 4"
alone is NOT acceptable). Total 0–30.

| Dimension | 0–1 (fatal gap) | 2–3 (weak) | 4–5 (strong) |
|---|---|---|---|
| **临床价值 Clinical Value** | No clinical question / already answered | Marginal relevance | Answers a real decision (drug, dose, population) |
| **方法学可行性 Methodological Feasibility** | No estimable effect measure / impossible design | Loose PICO, few comparisons | Clean PICO, standard effect measures, feasible design |
| **数据可得性 Data Availability** | No realistic data source | Partial data, heavy reconstruction | Published summary data or IPD obtainable |
| **新颖性 Novelty** | Known duplicate | Incremental only | Fills a genuine evidence gap (verified by dedup search) |
| **异质性可控性 Heterogeneity Controllability** | High heterogeneity with no stratification path | Limited k / coarse PICOS | Pre-specified subgroups + random-effects; k sufficient |
| **偏倚与可重复性 Bias & Reproducibility** | High grey-literature risk / no pre-registration | Partial risk | PROSPERO registered / protocol pre-published |

### 数据可取得性对象级台账（2026-11-26，A4）

> 来源：rw-research-data 的「可取得性四态」。上面六维评分的 `data` 是**选题级打分**；本台账是**对象级登记表**——打分回答「值不值得做」，台账回答「数据具体能不能拿到、怎么拿到、失败怎么办」。两者互补，打分须能回溯到台账对象。

对关键数据对象（如 IPD、个体患者数据、某注册库原始记录、补充材料数据集）逐对象登记：

| 字段 | 要求 |
|---|---|
| 对象 ID | 稳定 ID（数据集/注册号/DOI），**不得用论文 DOI 代替持久标识符** |
| 可取得性四态 | `公开` / `可取得` / `可互操作` / `可复用`——分别核验，不可混为一谈（公开≠可复用） |
| 持有人 / 版本 | 数据持有人或托管方；数据集版本号与获取日期 |
| 实际访问路径 | URL / 申请流程 / API 端点；「有这个数据集」不等于「拿得到」 |
| 审批人 / 预计时间 | 需审批时写明审批方与预计周期，纳入项目排期 |
| 失败回退 | 拿不到时的替代方案（聚合数据 / 文献摘要数据 / 缩小 PICO） |
| 最小访问测试 | 正式依赖前做一次最小访问尝试，记录**日期 + 结果**（成功/失败/待批） |
| 数据类型 | 原始数据 / 处理后 / 派生 / 合成 / 示例——分标，合成数据不得当真实数据合并 |

**红线**：`data` 维评 4–5 分前，至少有一个关键数据对象完成「最小访问测试」且结果非「失败」；仅凭「文献里有 SR 做过」只能作为存在性代理，不等于 IPD 可取得。台账随 topic_report 一并产出，不臆造访问路径。

> **数据可得性的代理优先级（2026-11-18 用户裁定）**：可纳入研究数**只取文献源**——
> ① 已发表 RCT 文献 → ② 严格口径同类 SR/MA 数（**存在性证据**：有 SR 发表即证明原始研究够做 Meta，
> 否则别人做不出来）→ ③ PubMed 文献代理 → ④ 无文献证据则 `unverified`。
> **CT.gov 注册试验数已从选题链路彻底移除**：它只登记临床试验，注册≠发表，
> 与「可纳入 Meta 的原始研究」不是一回事，报告里不得出现 CT.gov / 注册试验字样或数字。
> Cochrane 命中数已并入严格口径同类 SR/MA（`strict_sr`），不单列为数据可得性代理。
> 「是否拥挤/近重复」是 novelty 维度的事，不在 data 维度重复判。

### Score rules
- 总分 ≥25 → 强烈建议（strongly recommend）
- ≥21 → 建议（recommend）
- ≥15 → 暂缓（hold, fix gaps first）
- <15 → 不建议（not recommended at this time）
- **任一维 ≤2 → 一票否决（veto）**：无论总分多少，先解决该维缺陷再谈选题。
  - **条件性降级（2026-11-20 用户裁定 A+C）**：仅当 `novelty=2` 由同类 SR 饱和（`saturated`，非 `oversaturated`）触发，且 `feasibility≥5`、`data≥5`、原始研究命中数 ≥ 同类 SR 严格口径数时，裁决降为 `reconstruct:<dim>`（用户可见「须重构」）——原题须按 §7/§8 收窄或换结局后重评，**不表示该方向不能做**。信号缺失/条件不满足时保持硬否决。所有用户可见文案统一写「原题须修正/重构后再推进」，不得写成「本方向不可做」。

### 方法学可行性量化门槛（2026-11-26 新增）

六维评分是定性档位；以下 k 值门槛给 `feasibility` / `data` 两维一个**可核验的量化锚**，防止「感觉够做」式打分。k = 可纳入的独立研究数（按 `study_report_model.md` 双层 ID 判重后的研究数，不是报告数）。

| 关卡 | 门槛 | 处理 |
|---|---|---|
| 主效应合并 | k ≥ 10 | k < 10 统计功效不足 → `feasibility` 不得评 4–5；谨慎推进或改定性综合 |
| 亚组分析 | 每个预设亚组 k ≥ 5 | 不足则该亚组只做描述，不出合并估计 |
| 元回归 | 每 10 项研究最多 1 个调节变量 | 超出 → 过拟合风险，削减协变量 |
| 可行体量 | 粗估 k 10–80 较理想 | <10 功效不足；>80 可能选题过宽，考虑收窄 PICO |

**数据可得性预判**（评分前粗检阶段执行）：

1. 在 1–2 个数据库用宽泛词粗检，记录命中 k 粗估值（仅作数量级判断，不进正式 PRISMA 计数）。
2. 抽看若干代表研究的摘要/全文：若多数只报 p 值或方向、无均值/SD 或事件数 → 效应量不可提取，`data` 维不得评 4–5，选题标注「编码困难」。
3. 若效应量可由 t/F/β 等统计量转换 → 可行，但在数据提取表标注**转换来源与公式**（见 `forest-continuous.md` SD 推导纪律）。
4. 竞争性查重（已有同主题 SR/MA）：已有 → 评估「是否可更新（距上次检索有新研究）/ 角度不同（新调节变量/亚组/人群）」；完全重复且无增量 → 建议调整选题角度。查重来源 Cochrane / PROSPERO / Google Scholar。

## Cross-check rules R1–R7（交叉检查规则）

Run after scoring; any rule **triggered** → force re-review of the flagged
dimension(s), output must state which rule fired and what was re-examined.

| Rule | Check | Trigger example |
|---|---|---|
| **R1** | Clinical value says high but PICO is coarse ("实体瘤患者" + "PD-1 抑制剂" whole class) | Score ≥4 clinical but PICO not decomposable to a drug/dose |
| **R2** | ≥3 interventions compared but meta type chosen is pairwise, not NMA | Multi-arm design + "pairwise" in report |
| **R3** | Novelty ≥4 but no dedup search evidence recorded | High novelty without PROSPERO/Cochrane/PubMed hits logged |
| **R4** | Methodological feasibility ≥4 but no pre-specified heterogeneity threshold / subgroup plan | Feasibility high, I² trigger (e.g. >50%) not pre-set |
| **R5** | Data availability ≥4 but effect measure inconsistent with outcome type (e.g. survival outcome → OR) | Availability high + mismatched effect measure |
| **R6** | Full assessment claims "recommend/proceed" but PROSPERO registration not mentioned | Verdict proceed + no PROSPERO step in next actions |
| **R7** | Candidate directions ranked by meta *type* (pairwise/NMA/regression) or by raw feasibility, **without** a real dedup screen — and a saturated/generic direction is listed as the top pick | Top candidate is "SGLT2i vs placebo on CKD composite endpoints" (a direction already covered by ≥5–6 large meta-analyses in 2024) with no evidence-gap justification |

## Meta type decision tree（Meta 类型决策树）

```
Compare interventions (≥3 arms, same outcome)?
 ├─ yes → NMA (netmeta / gemtc；multinma 可选)
 ├─ no → individual patient data available?
 │    ├─ yes → IPD meta (one-stage / two-stage)
 │    └─ no → dose-response relationship in scope?
 │         ├─ yes → dose-response meta (dosresmeta)
 │         └─ no → diagnostic accuracy question?
 │              ├─ yes → DTA meta (mada bivariate + SROC)
 │              └─ no → outcome type:
 │                   ├─ binary / continuous / survival / rate → standard pairwise
 │                   ├─ single proportion / prevalence → single-group meta
 │                   └─ genetic association / multivariate → specialized (esc / mvmeta)
```

Mapping to this skill's engines: see `advanced_analysis.md` (IPD /
multilevel / dose-resp / power), `bayesian_nma.md` (Stan/JAGS),
`diagnosis_meta.md` (mada), `single_group_meta.md` (metaprop et al.).

## Five-stage full workflow（完整评估 5 阶段）

Each stage has a **decision gate**; do NOT pass to the next stage until the
gate is cleared.

### Stage 1 — Research interest clarification
Ask: core interest, meta goal (thesis / journal / grant / learning), method
capability boundary, resource constraints.
- **Gate 1**: output 1–3 candidate directions. 0 → ask another round;
  ≥4 → ask user to shortlist 3.

### Stage 1B — 证伪条件与替代解释（2026-11-26 新增）

> **来源**：`ozrwayne/rw-research-skill` 的 `rw-research-question` / `rw-research-novelty`（Apache-2.0）。与六维评分互补：六维答「值不值得做」，本节答「什么结果会推翻它」。

每个候选方向在 Stage 2 之前补齐三个字段（Full 模式必填，Quick 模式提示）：

| 字段 | 要求 |
|---|---|
| `falsification_conditions` | 至少 1 条会削弱主要解释的观察结果（写不出 → 该问题不可证伪，退回 Stage 1） |
| `alternative_explanations` | 至少 2 条替代解释，指明具体机制 / 混杂路径，不写「可能存在混杂」 |
| `counterexample` | 至少 1 条反例（已有研究或临床情形） |

**评分联动（不新增分数）**：
- 缺 `falsification_conditions` → 「临床价值」或「可重复性」维不得给 4–5 分；
- `alternative_explanations < 2` → 「新颖性」维判定时须降级一档或标注 `needs_verification`；
- 贡献分维记录（理论 / 方法 / 数据 / 情境扩展 / 复现实施），**不用一个总分遮盖短板**；只更换人群 / 地区 / 变量名称不自动构成创新。

**红线**：文献「没搜到」不等于「没有研究」，新颖性在检索与领域核验完成前只标候选。

### Stage 2 — PICO/PECO operational decomposition
See `pico-guide.md`. Every element must be expressible as a search term.

> **Collect PICOS early, as structured dimensions (2026-10-25, aligned with the published workbench):**
> - Solicit **P / I / C / O / S** as **five separate dimensions** up front — ideally already while clarifying candidate directions in Stage 1, otherwise here — each with a **concrete example** so the user knows the expected granularity, e.g.
>   `P: 成人抑郁症患者，≥18 岁` · `I: DHA/EPA 鱼油补充 ≥8 周` · `C: 安慰剂` · `O: 抑郁量表评分 (HAMD/PHQ-9)` · `S: 随机对照试验`.
> - Do **not** accept a "P:… I:… C:… O:…" free-text sentence as the PICOS input — the `P:`/`I:` markers are dimension *labels*, not part of the value. (The workbench topic box no longer parses them either; see the 2026-10-25 fix.)
> - These confirmed dimensions feed the six-dimension scoring and clinical-value judgement. **They are NOT the search query** (2026-12-16): the retrieval keyword comes from the confirmed English search keywords / `topic_en`, with A2 manual override taking precedence.
- **Gate 2**: self-check list all pass → Stage 3.

### Stage 3 — Four-dimension scoring + meta type selection
Score with anchors, run R1–R7, choose meta type via decision tree.
- **Gate 3**: total + veto rules applied; type chosen → Stage 4.

### 检索前置门 — 英文检索关键字确认（Stage 4 之前必做，2026-12-16 修正）

Meta 选题检索与查重走英文库（PubMed/NCBI 为主口径，Europe PMC 仅作交叉校验与 Cochrane 专项；PROSPERO 亦为英文注册库），中文主题直接送检索会明显漏检。**在跑任何探针（Stage 4）或生成报告 `search_strategy` 之前**，必须先完成两步：

1. **英文关键字翻译 + 确认**：把用户中文主题翻成英文检索关键字（可借 `adapters/topic_translate.py`；无密钥时走本地对照表 + 在线兜底），把「英文主题 / 英文检索关键字」**完整呈现给用户确认 / 可编辑**后再使用。结构化 PICOS 仍单独收集，但只用于评分，不是检索词来源。
2. **检索式优先级**：A2 页面手改 > 已确认的 `topic_en` / 英文检索关键字 > 中文 topic（仅无英文时）。`adapters/fullflow.py` 已明确 **PICOS 退出检索链路**，不再按 `picos_dict_to_query` 拼接；网页 A1 字段为「检索关键字 / 关键字英文翻译」，格式化检索式经 `LAST_HANDOFF_QUERY` 承接。

- **Gate（检索前置）**：英文检索关键字已确认（或用户明确跳过翻译）→ 才能进入 Stage 4 跑探针；探针 keyword 用上述已确认关键字，保证缺口证据 / 新颖性评分反映用户**真实的**研究问题，而非一句模糊的中文方向。
- **Part Two 依赖显式开关**：云端重构节点由 `META_TOPIC_RECONSTRUCTION=1` 打开，默认关闭；未开或云端不可用时整块 Part Two 不渲染（不降级本地模板）。对话态交付完整报告前须确认该开关已开、云端节点已部署，否则如实告知用户缺 Part Two。
- **落地方式（对话态）**：先跑 `python scripts/picos_confirm_gate.py --topic "<主题>" [--picos '<json>']`，脚本零决策地产出推断五维、缺失维度、英文主题 / 英文检索关键字与 `menu.questions`；Agent 用 AskUserQuestion 呈现菜单，用户确认后带 `--confirmed`（弃用结构化 PICOS 用 `--skip-picos`）重跑，`ready=True` 才允许进 Stage 4。`derived_query` 仅用于展示核对，不是函数参数。网页侧已无 PICOS seed 表单，改为「检索关键字 / 关键字英文翻译」输入 + `LAST_HANDOFF_QUERY` 承接，不要求网页执行 chat 的 PICOS 硬门。

### Stage 4 — Dedup search + PRISMA/AMSTAR-2 pre-check
See `dedup-search.md` and `compliance-precheck.md`.
**Which dedup source to use is decided by the Topic Gating (见上文「选题门控」)**; the probe keyword / report `search_strategy` MUST be the **English search keyword confirmed at the 检索前置门** (A2 manual override > `topic_en` > Chinese topic), **never a PICOS-derived query**.
- **Path A (full retrieval, default-recommended, no install needed)** → run the in-skill `dedup_probe` via `python scripts/run_topic_assessment.py --topic "<topic>" [--topic-en ...] [--picos '<json>']`; it probes Cochrane (CDSR) + PubMed/MEDLINE SR-MA live and returns real `hit_count` + top titles. This is the **exact same retrieval code the Web workbench calls** (`server.py:1456`), with identical parameters; execution layer unifies to ct-literature's fetchers when installed, falls back to `http_fetch` otherwise — identical code either way.
- **Path B (simple probe, no install needed)** → ct-search remote `python adapters/ctsearch_client.py search --source ncbi --keyword "<topic>" --year-from <y-5>` (real `total_count` + top titles; NCBI is the primary source; Europe PMC is cross-check / Cochrane-specific only; the `search` subcommand takes no `--run`).
- **Absolute fallback** (both paths' network unreachable) → `dedup_probe`'s built-in `http_fetch` layer (pure stdlib) still returns real hit counts — live, no other skill required.
- **Optional enhancement** (only when user explicitly wants local PRISMA + Excel/HTML deliverables and ct-literature is installed) → `optional_ct_literature_command` from the gate; its `.merged.json` can supplement Stage-4 evidence. Not a prerequisite.

Both paths return real `hit_count` + top titles that directly feed the novelty
dimension and the R7 ranking (the optional ct-literature enhancement does too). PROSPERO is probed live in-skill
(`adapters/prospero_probe.py`, registered-protocol layer); non-English DBs remain
guided manual steps (no clean public API). Templates are only a fallback when the
network is unavailable.
- **Gate 4**: dedup evidence (live `hit_count` from the chosen probe) + compliance risk 🟢/🟡/🔴 recorded → Stage 5. If `any_error` (network down), mark dedup **"unverified"** and state so in the report.

### Stage 5 — Topic report generation
Mode A (recommended): `python scripts/generate_topic_report.py input.json output.md|html`.
> **对话输出与工作台账设定**（agent 摘要怎么写、工作台选题评估页怎么渲染）→ `topic_report_dialog.md`。
> 摘要骨架恒为 Part 1（能不能过）+ Part 2（怎么改），Part 3 不主动出现。
Mode B: fill `references/topic-report-template.md` by hand.
If PROSPERO registration intended → include `prospero-mapping.md`.

## Output contract (JSON for report generator)

```json
{
  "slug": "pd1-nsclc-2ndline",
  "title": "PD-1 inhibitors vs docetaxel in 2nd-line NSCLC",
  "date": "2026-08-15",
  "path": "full",
  "background": "…",
  "pico": {"P": "...", "I": "...", "C": "...", "O": "...", "search_terms": {...}},
  "meta_type": "pairwise",
  "scores": {"clinical": 4, "feasibility": 4, "data": 3, "novelty": 4, "heterogeneity": 4, "reproducibility": 4, "total": 23, "total_max": 30},
  "score_anchors": {"clinical": "…", "feasibility": "…", "data": "…", "novelty": "…", "heterogeneity": "…", "reproducibility": "…"},
  "cross_checks": [{"rule": "R1", "triggered": false, "note": ""}],
  "gap": {"probe_used": true, "precise_n": 6, "broad_n": 8, "cochrane_hits": 4, "pros_pero_hits": 2, "narrow": {"cochrane": 4, "pubmed": 224}, "broad": {"topic": "NSCLC 免疫治疗", "pubmed": 2240}, "ratio_narrow_over_broad": 0.1, "verdict": "real_gap", "label": "真实缺口", "summary": "同类 SR/MA（严格口径）8 篇 → 真实缺口；窄/宽比 1/10 仅作参考"},
  "candidate_landscape": [
    {"label": "候选方向名", "broad_n": 8, "ratio": 0.1, "narrow_pubmed": 224,
     "cochrane": 4, "verdict": "real_gap", "disposition": "首选 / 次选 / 放弃…"}
  ],
  "dedup": {"prospero": "...", "cochrane": "...", "pubmed": "...", "non_english": "...", "near_duplicate": "no", "increment": "..."},
  "search_strategy": "…", "expected_studies": "…",
  "compliance": {"prisma": [{"item": "1", "status": "ok"}], "amstar2": [...], "overall_risk": "green"},
  "outcomes": ["ORR", "PFS", "OS"],
  "subgroups": ["histology", "PD-L1 TPS"],
  "sensitivity": ["leave-one-out", "quality filter"],
  "risks": [{"risk": "…", "mitigation": "…"}],
  "next_actions": ["PROSPERO registration", "…"],
  "reconstruction": {
    "why": "…",
    "primary_outcome": ["…"],
    "secondary_outcome": ["…"],
    "subgroups": ["…"],
    "analysis": ["…"],
    "score_impact": ["…"],
    "validation": ["…"],
    "caveats": ["…"]
  },
  "verdict": "recommend"
}
```

Verdict mapping: `strongly_recommend | recommend | hold | not_recommended`
(+ `veto:<dimension>` suffix when a veto fired — the report header names the
firing dimension, e.g. `一票否决 (veto:novelty · 新颖性维度触发)`).

> **分数与裁决唯一标准（2026-11-18 强制）**：`scores.novelty` / `scores.total`
> / `verdict` **不是手填项**。`novelty` 必须由 `topic_assess.judge_gap()` 的判定
> 反查（`caution→3 / real_gap→4 / saturated→2 / oversaturated→1 / empty→5`），
> `total` = 六维之和，`verdict` 按「任一维≤2 一票否决 → 否则总分 25/21/15 阈值」
> 推导。`generate_topic_report.py` 在渲染前会用 `_reconcile_judgment()` 强制归一
> 化：**手填值与 gap 判定冲突时以 gap 为准覆盖**。
> 因此 `score_anchors.*`（锚点理由）与 `reconstruction.score_impact`（§9）等
> **叙述文字里禁止写死具体分数或 verdict**（如「给 2」「23→25」「判定暂缓」）
> ——否则数字被归一化、叙述却留旧值，报告自相矛盾。叙述只描述理由与方向：
> 写「新颖性落在需谨慎档，须差异化」，不要写「给 2 分」；写「重构后分数与
> 结论有望上调，须重跑探针确认」，不要写「23→25」。同一道理：`candidate_landscape`
> 的 `disposition` 叙述**不得复述 broad_n 数字**（表内已有该列），避免手填的
> 208/17 与表内 217/20 打架；§12 风险里的「同类 SR/MA 严格口径」数量须用
> 判定口径 `broad_n`（含 Cochrane），不要只写单源数（如 45）。
>
> **叙述层自动清洗（2026-11-18）**：`generate_topic_report.py` 渲染前会跑
> `_lint_narratives()`，把上述硬错误**自动剥离/改写并在报告末尾留痕**。因此
> 叙述里即便误写了分数、复述了 broad_n 或原题终点，产物仍自洽——但 LLM 仍应
> 从源头写对，别依赖清洗。为让「复述原题终点」可被检测，**`pico.O` 必须填写**
> （原题锁定的终点，如 ORR）——lint 用它做对照，防止把原题已有的终点又说成
> 「提为唯一主要终点」的差异化。

### `pico.search_terms` field (required → §11 PICO table "Search terms" column)

**必须逐维填写 `P` / `I` / `C` / `O` 四个键**（`pico-guide.md` 的 Output 段给出了
英文检索块示例）。缺失时 §11 的 PICO 表「Search terms 检索词」列会**整列空白**，
读者无从判断是「没做」还是「漏填」——2026-11-18 实测 13/13 报告该列全空，
根因就是输入只填了 `filters`、没填四个维度键。渲染层现已兜底（缺失时用该维定义
顶替并在表下注明），但**源头必须填全**。

### `gap` fields (required → §4 口径对照表 Gap Caliber Breakdown)

§4 会把缺口证据渲染成**一张口径对照表**（精确下限 Cochrane+PROSPERO 及小计、
严格口径同类 SR/MA、宽口径参考、窄/宽 PubMed、窄/宽比），与工作台 meter 对齐。
这些字段**必须来自探针真实结果，禁止手填或估算**；未跑该口径就**整个键缺省**——
渲染层**整行不显示**（不留「—」占位），**不要编 0**。

| 字段 | 含义 | 来源 |
|---|---|---|
| `precise_n` / `broad_n` / `cochrane_hits` / `pros_pero_hits` | 判定计数 | `topic_assess.judge_gap()` 产出，**不要手填** |
| `narrow.cochrane` / `narrow.pubmed` | **窄方向检索式**（原题 PICO 精确式）的 Cochrane / PubMed 命中，**近 5 年** | 窄方向探针两层；`pubmed` 为**全文宽口径**计数（`assess()` 自动派生）。仅参考，不参与判定 |
| `broad.topic` / `broad.pubmed` | **宽方向检索式**（父方向泛化式）的名称及其 PubMed 命中，**时间窗与窄方向一致（近 5 年）** | **必须真跑**：由你给出父方向检索词（如 `NSCLC immunotherapy`），经 `build_gap_probe.py --broad "..."`（或 `assess(broad_topic="...")`）跑 PubMed 探针。**给不出父方向检索词则整个 `broad` 缺省**，渲染层不显示该行 |
| `ratio_narrow_over_broad` | 窄.pubmed / 宽.pubmed | 仅展示佐证，**不参与 verdict 判定**；无 `broad` 时缺省 |

> ⚠️ **禁止伪造宽方向**：不得用「窄方向命中数 ×N」等方式合成宽方向计数
> （2026-11-18 实测踩坑：夹具按窄方向 ×10 造出 28030，被用户识破）。
> 要么给出真实父方向检索词并跑探针，要么整块缺省——**绝不编数**。

> ⚠️ **宽/窄方向 = 检索式的主题范围，不是时间范围**：窄 = 原题 PICO 精确检索式
> （如 `PD-1 inhibitors NSCLC second line`），宽 = 宽泛父方向检索式（如
> `NSCLC immunotherapy`）；两者**时间窗相同**（同一 `year_from`，默认近 5 年）。
> 两行 PubMed 计数都是「全文宽口径」，与「宽方向」字面无关，仅作参考——
> 判定以 `broad_n`（严格口径同类 SR/MA）行为准。

`verdict` / `label` / `summary` 一律由 `judge_gap()` 给出，**不得改写**。

### `candidate_landscape` field (optional → §5 Candidate Landscape 表 + 缺口条形图)

**键名必须逐字为 `candidate_landscape`**（不是 `candidates`、`gap_candidates`）。
`generate_topic_report.py` 只读这一个键：拼错时 §5 的「候选方向缺口全景」段落与条形图
会**静默渲染为空**，且脚本照常 `OK wrote …` 不报错 —— 2026-10-30 实测踩坑。
`broad_n` 为**唯一判定依据**：同类 SR/MA 的严格口径数（NCBI `[pt]` 过滤 + Cochrane，2026-12-10 起），
来自 `literature_probe.py` 的 `strict_hit_count`，由 `topic_assess.judge_gap()` 判定；
**不得**用 `narrow_pubmed`（那是宽口径全文匹配，会造成与工作台矛盾）。缺失 `broad_n`
的候选在条形图标「—（未提供严格数）」，不回退到宽口径。
`verdict` 取值由 `judge_gap()` 给出（`real_gap | caution | saturated | oversaturated | empty`），
决定条形图配色；`ratio = narrow_pubmed / broad_pubmed` **仅作展示附注、不参与判定**，
渲染时 <1 显示为 `1/N`、≥1 显示为 `Nx`；**所有候选都无真实 ratio 时整列不渲染**
（不留一列「—」）。所有数字来自真实探针，不得手填估计值。
**原题方向 = 窄方向本身**：其 `narrow_pubmed` / `ratio` 由渲染层用 §4 的真跑值
（`gap.narrow.pubmed` / `gap.ratio_narrow_over_broad`）**回填**，你无需重复提供——
否则会出现「§4 有真实值、§5 原题行却空着」（2026-11-18 用户实测）。

### `reconstruction` field (optional → Part 2 / §6–§10 Reconstruction Pathway)

**When verdict is `veto:*` or `hold`, this field MUST be supplied — by the cloud
LLM node `topic_reconstruction` (2026-11-18 起全部上移).** The report
generator renders it as Part 2 "怎么改：重构路径（Reconstruction Pathway）"
(§6–§10) — the reconstruction plan must not stay buried inside `next_actions`.
如果云端节点不可用，`reconstruction` 为空，**报告整块不渲染 Part Two**。
All keys optional; values are str or list[str].

> **⚠️ 重构必须针对「最弱维度」——先定维度，再按分支写（2026-11-18 强制，两步）**
>
> **第 1 步 · 定维度**：最弱维度 = 触发 `veto:` 的维度；无 veto 时取六维最低分维
> （并列优先级：data > novelty > feasibility > heterogeneity > reproducibility > clinical）。
> **第 2 步 · 写分支**：**只写该维度分支的手段**，不得跨维度套用。饱和与数据不足
> 方向相反——用错方向会自相矛盾。
>
> | 最弱维度 | 重构思路 | 只允许的手段 | 禁止（方向相反） |
> |---|---|---|---|
> | **data ≤2** | **做加法** | 放宽 PICO（人群/干预/对照不锁死单一亚型）、换更易获取的结局指标（替代终点/连续指标/报告率）、扩展检索（中文库、灰色文献、注册库未发表数据、会议摘要）、改用单组率合成/患病率合并、真实世界数据或间接证据；**放宽后仍不足 k≥2 则如实判不可行** | 收窄亚组、提次要结局为共主要、换终点层级（会进一步减少可纳入研究） |
> | **novelty 饱和** | **做减法** | 收窄人群/干预、原题次要结局提为共主要、预设亚组、换终点层级 | 放宽 PICO、扩展检索（只会摊薄，不制造增量） |
> | feasibility 方法学可行性 | 调整设计 | 配对设计、剂量-反应、IPD-MA、放宽排排标准 | — |
> | heterogeneity 异质性 | 控制异质 | 预设亚组/元回归、统一诊断与测量标准 | — |
> | reproducibility 可重复性 | 规范透明 | 预注册、灰色文献风险管控、报告规范 | — |
> | clinical 临床价值 | 重新定位 | 换人群/结局/对照以提升临床价值 | — |
>
> **反例（实测，禁止重犯）**：`data=1`（检索近 0 命中、原始研究严重不足）却写
> 「已饱和、收窄亚组、提次要结局为共主要」——全是减法，只会让数据更少。
> `data≤2` 时 `why` 必须写「数据不足 / 可纳入研究不足」，**不得写「饱和」**。
>
> **校验位置（2026-11-18 用户裁定改版）**：Part Two 的全部文字判断内容**由云端大模型生成**，
> 「先定最弱维度 → 只写该分支手段 + direction_check 自查」的**方向校验也上移到云端
> prompt**（见 `adapters/coze/config/topic_reconstruction_cfg.json`）。
> 本地渲染层**不再改写、不再前置方向声明块**；云端不可用时 `reconstruction` 为空，
> 报告**整块不渲染 Part Two**（不降级本地模板、不给占位）。
> 源头必须写对——现在没有本地安全网了。

- `why` — 为什么当前方向不可行 / 触发维度，以及重构打开什么空间。**须点明最弱维度**
  （数据不足就写数据不足，不要写「饱和」）
- `primary_outcome` / `secondary_outcome` — the reconstructed outcome set, with
  effect measures stated per endpoint (binary → OR/RR; time-to-event → HR;
  continuous → MD/SMD). The primary endpoint is decided by the topic's real
  differentiation need and MUST match §7's dynamic `primary_outcome` text —
  never inject a fixed "continuous endpoints replace composite hard endpoints"
  conclusion; that phrase contradicted ORR-as-primary reports and was removed.
  **Increment boundary (2026-11-18, keep Part 2 substantive):** promoting an
  endpoint that the original topic lists only as a **secondary** outcome
  (e.g. DoR listed secondary under ORR) to co-primary IS a valid increment and
  MUST be written out with its rationale. What is forbidden is re-promoting the
  original **primary** endpoint (e.g. ORR) as "the/sole primary endpoint" —
  that is restating, not adding. `generate_topic_report.py` only rewrites the
  latter (it compares against the "主要结局：…" segment of `pico.O`).
  **数据不足时**：`primary_outcome` 优先写「更易获取的结局指标」及其口径，
  而不是把原终点换个说法。
- `subgroups` — each subgroup WITH its clinical rationale (≥3, trap #4)。
  **仅在数据足以支撑亚组时作为增量手段**；`data≤2` 时不得作为核心。
- `analysis` — pooling/statistical considerations (definition harmonization,
  transformations, publication-linked searches, GRADE rules)
- `score_impact` — expected per-dimension score change + new verdict, with
  the precondition stated (e.g. "probe must confirm real_gap first"); the report
  appends a one-line "re-probe the gap with this query" note to this section
- `caveats` — methodological risks of the pivot and the fallback direction

## Traps to avoid (13, distilled from reference skill + Cochrane guidance)

1. Never skip the dedup search in a Full assessment.
2. PICO must not be coarse; complex interventions decomposed to the drug/dose.
3. ≥3 interventions → NMA, not pairwise.
4. Pre-specify ≥3 subgroup analyses.
5. Pre-set heterogeneity threshold (e.g. I²>50% → subgroup/regression).
6. No unanchored optimistic scores — every score needs an anchor.
7. Run R1–R7 always in Full mode.
8. PRISMA 2020 item #16 (equity, PROGRESS-Plus) must be considered.
9. Verdict "proceed" must mention PROSPERO registration.
10. Distinguish near-duplicate vs exact duplicate (see `dedup-search.md`).
11. Non-English population → extend non-English DB search.
12. Quick assessment must not give a final verdict.
13. Outcome ↔ effect measure mismatch → block (see R5).
14. Candidate directions must be ranked by **evidence gap + novelty verified by dedup search** (R7), not by meta *type* or raw feasibility. Never list a saturated/generic direction (e.g. a broad "SGLT2i vs placebo on CKD composite endpoints" pairwise meta already covered by ≥5 large 2024 meta-analyses) as the top pick without an evidence-gap justification.
