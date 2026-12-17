# GRADE 证据概要表与证据轮廓（Summary of Findings & Evidence Profile · 2026-12-05）

> **定位**：`grade` 任务（`adapters/coze/src/r_engine/advanced_functions.R::run_grade`，输出 `start` / `downgrades` / `upgrades` / `grade`）给出的是**单结局的等级判定**；本文件补上 GRADE 交付的**标准载体**——**Summary of Findings（SoF，证据概要表）**与**Evidence Profile（证据轮廓）**，即系统评价报告里真正要落笔的两张表。
> **边界**：本文件只规定**表结构、口径与措辞纪律**，不重写降级/升级规则（规则真源是 `run_grade` 与 GRADE 手册），也不替代 `rob2-plot.md` / `funnel-plot.md` / `component_nma.md`（网络 Meta 用 **CINeMA**，不套普通 GRADE）。
> **来源**：GRADE Working Group（gradepro.org）、GRADE handbook（gdt.gradepro.org）、Cochrane Handbook v6.x；方法部件迁移自外部调研（AERS `systematic-review-guide` / `systematic-reviewer`），按 ct-base §13 改写。
> **纪律**：**certainty ≠ 研究质量**；低确定性不等于"研究做得差"；不得把 GRADE 等级当作效应量的替代品。

---

## 1. 两张表的分工

| 表 | 回答 | 粒度 | 何时必须 |
|---|---|---|---|
| **Evidence Profile（证据轮廓）** | 每个降级/升级域**为什么**这么判（逐条理由） | 每结局 × 5 域 | 只要有 GRADE 判定就应附 |
| **Summary of Findings（SoF，证据概要表）** | **对谁、比较什么、效应多大、确定性几级**（给读者看的结论表） | 每结局（通常 ≤7 个，优先主要结局 + 关键次要结局） | 系统评价/指南推荐的核心交付 |

> 常见错误：只写一句"GRADE 中等确定性"。SoF 表要求把**比较、效应量与 CI、参与者规模、确定性符号与理由**放在同一行，读者才可能据此决策。

---

## 2. Summary of Findings 表（SoF）标准列

| 列 | 要求 |
|---|---|
| **Outcome（结局）** | 用 PICOS 的 O，含**测量时点**与**量表/定义**（如"12 周 HbA1c 变化，mmol/mol"） |
| **№ of studies / participants** | 研究数与**分析集**人数（注明是 ITT / 全分析集；NMA 另注网络研究数） |
| **Effect (95% CI)** | 点估计 + 95% CI + **效应指标**（RR/OR/MD/SMD/HR）；方向须写明（有利于谁） |
| **Certainty (GRADE)** | ⊕⊕⊕⊕ 高 / ⊕⊕⊕◯ 中 / ⊕⊕◯◯ 低 / ⊕◯◯◯ 极低 |
| **Plain language summary** | 一句话患者可读结论，与确定性措辞匹配 |
| **Footnotes** | 降级/升级理由编号，回指 Evidence Profile |

**确定性符号**（报告渲染用，禁止自创第四种花样）：
- ⊕⊕⊕⊕ High｜⊕⊕⊕◯ Moderate｜⊕⊕◯◯ Low｜⊕◯◯◯ Very low

---

## 3. Evidence Profile（证据轮廓）五域

| 域 | 起始（RCT） | 降级幅度 | 典型理由 |
|---|---|---|---|
| Study limitations（偏倚风险） | 高 | −1 serious / −2 very serious | 多数研究高偏倚风险（RoB 2 / ROBINS-I 判定） |
| Inconsistency（不一致性） | 高 | −1 / −2 | I² 高、效应方向/量级跨研究差异大且未解释 |
| Indirectness（间接性） | 高 | −1 / −2 | 人群/干预/对照/结局（替代终点）与 PICO 不一致 |
| Imprecision（不精确性） | 高 | −1 / −2 | CI 跨临床决策阈值，或事件数/样本不足（如 <300 事件） |
| Publication bias（发表偏倚） | 高 | −1 | 漏斗图不对称 + Egger/剪补法提示；小研究效应 |

**升级（仅观察性）**：大效应（+1/+2）、剂量-反应梯度（+1）、残余混杂使效应更保守（+1）。**RCT 起始为 High，观察性起始为 Low**（与 `run_grade` 的 `level_start` 一致）。

**口径**：
- 每域判定须写 **serious / not serious / unknown**，`unknown` 不得当作"无问题"。
- 与 `run_grade` 的输出对齐：`downgrades` / `upgrades` 的每一项应在 Evidence Profile 里可找到对应理由；`grade` 的最终等级 = `start` + Σ降级 + Σ升级。
- **亚组/敏感性分析**不单独改 GRADE 等级；如需说明，写"SoF 基于主分析，敏感性分析确定性不变/下降"。

---

## 4. 网络 Meta：用 CINeMA，不用普通 GRADE

网络 Meta 的间接性/不一致性结构与 pairwise 不同，普通 GRADE 五域**不适用**（缺网络层面核心域）。按 `references/component_nma.md` §CINeMA 六域（within-study bias / reporting bias / indirectness / imprecision / heterogeneity / incoherence）评定，输出格式与 SoF 表**同构**（结论表 + 理由），但域名与判定规则以 CINeMA 为准。任一域数据不足写 `unclear`，**不得静默当作"无顾虑"**。

---

## 5. 输出契约（建议字段）

```json
{
  "sof": [
    {"outcome": "…", "timepoint": "…", "n_studies": 6, "n_participants": 1240,
     "effect": {"measure": "RR", "estimate": 0.72, "ci": [0.58, 0.89], "favours": "干预组"},
     "certainty": "moderate", "certainty_symbol": "⊕⊕⊕◯",
     "plain_language": "…", "footnotes": ["a", "b"]}
  ],
  "evidence_profile": [
    {"domain": "risk_of_bias", "rating": "serious", "downgrade": -1, "reason": "…"},
    {"domain": "inconsistency", "rating": "not serious", "downgrade": 0, "reason": "I²=32%"},
    {"domain": "indirectness", "rating": "not serious", "downgrade": 0, "reason": "…"},
    {"domain": "imprecision", "rating": "serious", "downgrade": -1, "reason": "事件数 214 < 300"},
    {"domain": "publication_bias", "rating": "not serious", "downgrade": 0, "reason": "…"}
  ],
  "network_note": "NMA → CINeMA（见 component_nma.md）"
}
```

---

## 6. 措辞纪律（与既有规范一致）

- 写 **"low certainty of evidence"**，不写 "low quality evidence"——后者暗示研究执行差，二者不同。
- 确定性等级**不能**用来替代效应量：极低确定性仍可报告效应估计与 CI。
- 只对**预先指定的结局**（主要 + 关键次要）做 SoF；不得事后挑结局凑等级。
- SoF 表须与 `grade` 任务输出、与正文叙述**逐条同源**，不得出现表内 Moderate、正文 High 的不一致。

---

## 7. 反模式

| 反模式 | 纠正 |
|---|---|
| 只写"GRADE 中等确定性"，无表 | 出 SoF 表 + Evidence Profile |
| SoF 表混入**所有**次要结局 | 限主要 + 预先指定的关键次要（≤7） |
| 网络 Meta 套普通 GRADE 五域 | 用 CINeMA 六域 |
| 把 `unknown` 域当作"无问题" | 明确写 unclear 并说明缺什么数据 |
| 用确定性等级替代效应量叙述 | 两者并列，缺一不可 |
| 表内等级与 `grade` 任务输出不一致 | 以 `run_grade` 输出为单一真源，逐条对齐 |
| 观察性研究未标注起始 Low | 起始等级写明 |

---

## 8. 变更记录

- **2026-12-05（v2.35.0）**：初版。补 `grade` 任务之外的 SoF 表 / Evidence Profile 结构、CINeMA 分工、输出契约与措辞纪律；与 `references/revman_complete.md` §X、`references/component_nma.md` §CINeMA、`references/funnel-plot.md` 衔接，不复制其正文。
