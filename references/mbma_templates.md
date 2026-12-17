# MBMA 模板库（Emax 剂量-效应 + 纵向疾病进展）

> 建档：2026-11-27。定位：CODEX 九模块映射中的 **E 模块（MBMA 模板）** 补缺。
> 纪律：**只借公开模型结构，不抄任何商业产品的参数估计值**；不含 该工具厂商 CODEX 数据、不冒充其 UI。
> 与既有能力的关系：`advanced_analysis.md` §6 已有 `dosresmeta` 剂量反应封装（run_dose_resp），本文件补的是"模型模板 + 适用边界 + 输出契约"，不重复实现引擎。

---

## 1. 什么是 MBMA（基于模型的 Meta 分析）

MBMA = 在多个研究层面数据（剂量、随访时间、人群特征）上，用**显式药理/疾病模型**同时描述剂量-效应与疾病进展，而非逐研究独立估计效应量再合并。

| 维度 | 传统剂量反应 Meta | MBMA |
|---|---|---|
| 单位 | 研究层效应量 | 剂量 × 时间 × 协变量的结构化模型 |
| 模型 | 线性/二次/样条 | Emax（Hill）、纵向混合效应 |
| 外推 | 弱 | 可外推剂量/时间点（须标注不确定性） |
| 数据需求 | 各剂量组效应量 | 各剂量组效应量 + 剂量 + 时间 + 基线特征 |
| 已有封装 | `dosresmeta::run_dose_resp`（§6） | 本模板库（待实现层） |

## 2. 模板 A：Emax 剂量-效应（结构，非参数）

```
E(d) = E0 + (Emax * d^h) / (ED50^h + d^h)

参数含义（仅结构定义，不给数值）：
  E0    — 基线效应（placebo / d=0）
  Emax  — 最大效应幅度
  ED50  — 达 50% Emax 的剂量
  h     — Hill 系数（陡峭度）
```

**实现映射（brms / nlmixr2，均为开源）**：
- `brms`：非线性公式 `bf(effect ~ E0 + Emax * dose^h / (ED50^h + dose^h))`，`nl = TRUE`，按研究设随机效应。
- `nlmixr2`：适合有患者级纵向数据时建非线性混合效应模型。
- 与 `dosresmeta` 的关系：当 h=1（简化 Emax）时可交叉验证，不互相替代。

**适用边界**：剂量组 ≥3 且含 placebo/零剂量；效应量须同尺度（比值类取对数）；外推超出观测剂量范围时必须显式标注"extrapolation"。

## 3. 模板 B：纵向疾病进展（结构，非参数）

```
Y_ij(t) = baseline_i + slope_i * t + drug_effect(dose_i) * t + ε_ij

结构要素：
  baseline_i — 研究/个体基线
  slope_i    — 自然进展斜率（可随机效应）
  drug_effect(dose_i) — 剂量依赖的治疗效应（可套 Emax）
  t          — 随访时间
```

**实现映射**：
- `brms`：`bf(y ~ base + slope * time + emax_term(dose) * time + (1 + time | study))`
- 缺失时间点不插补；各研究随访时点不一致时按"可用时点"建模，不做隐式对齐。

**适用边界**：需 ≥2 个随访时间点；不同研究的终点定义不一致时禁止合并（与 CT 的 gate_semantics 一致）。

## 4. 输出契约（与 CT 既有交付对齐）

| 产物 | 格式 | 纪律 |
|---|---|---|
| 模型参数估计 | CSV（estimate / SE / 95% CrI / 来源） | 不输出商业产品基准数值 |
| 剂量-效应曲线 | SVG（ggplot2） | 外推区间虚线 + 观测范围标注 |
| 拟合诊断 | JSON（收敛 / 残差 / 敏感性） | 贝叶斯须收敛诊断，不通过则标注而非静默 |
| 可重跑代码 | R 脚本 | 与 meta-analysis "所有分析提供 R 代码"一致 |
| 数据来源声明 | 文本 | 公开来源 + 未使用专有数据库的显式声明 |

## 5. 明确不做

- 不接 CODEX 13,500 研究或任何患者级策展数据。
- 不把 MBMA 外推结果当"已观察证据"；报告须区分 observed vs extrapolated。
- 不在无剂量信息的研究上强行套 Emax（返回"不适用"，不伪造参数）。
- 不复制任何商业产品的参数估计值、图表版式或模板文件。

## 6. 落地顺序

1. 本模板库作为参考文档先行（本文件）。
2. 云端 R 增加 `mbma_emax` / `mbma_longitudinal` 任务（复用 brms，不新增依赖），受显式参数守卫，既有行为不变。
3. 工作台 B1 面板按需加 MBMA 模板选择（已在 form_schema 提示中配置）。

## 来源

- CODEX 九模块映射 E 模块（`ct-update/references/intel/meta_analysis_nma_vs_codex.md` §2）
- 本轮竞品深挖 `.workbuddy/deepdive/codex.md` §2/§4
- `meta-analysis/references/advanced_analysis.md` §6（dosresmeta 既有封装）
- Emax / Hill 方程为公开药理学模型结构（教科书级，无专有性）
