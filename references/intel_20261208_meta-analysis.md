# meta-analysis · ITC/NMA 中用 DML 降低 nuisance 偏差

> 派生自：`ct-reference/base/benchmark/intel_20261208_dml_causal_inference.md`（单一真源，不手改母本）
> 派生日期：2026-12-10 ｜ 归口：本技能 references/ ｜ 接入 asset_index 闭环
> 本件按「触发场景」加载；关键结论须回到母本的一手来源核验。

## 建议内容

| meta-analysis | ITC/NMA 中若用 ML 做异质性建模/协变量调整，参考 DML 交叉拟合思路降低 nuisance 偏差（与 IMP-1204-03 TMLE 桥接互补）。 | S1 |

### 2.2 两类偏差与交叉拟合（DML 的核心机制）

直接「先估 nuisance → 再估目标参数」会引入两类偏差：

| 偏差 | 来源 | DML 的缓解 |
|---|---|---|
| 正则化偏差（regularization bias） | 为控制过拟合而对 nuisance 施加的惩罚/复杂度约束 | 用影响函数（influence function）构造「去偏」校正项 |
| 过拟合偏差（overfitting bias） | nuisance 与目标估计共用同一数据导致估计量相关 | **样本分割 / 交叉拟合（cross-fitting）**：估计 nuisance 与估计目标参数使用不同数据折，消除相关性 |

交叉拟合并不要求 nuisance 估计本身无偏，只要求其收敛速度满足一定条件（如 o(n^-1/4)），因此允许使用灵活的 ML 方法。

## 来源清单（母本全文）

### 1. 来源清单

| # | 文献 | 来源 | 标识 | 层级 |
|---|---|---|---|---|
| S1 | An Introduction to Double/Debiased Machine Learning（Ahrens, Chernozhukov, Hansen, Kozbur, Schaffer, Wiemann） | Journal of Economic Literature 2026;64(4):1263-1313 | DOI 10.1257/jel.20261758 | 同行评议（权威综述） |
| — | 复现包 Replication Package | Harvard Dataverse | DOI 10.7910/DVN/T81OHQ | 复现材料 |
| — | Supplemental Appendix | AEA | https://www.aeaweb.org/articles/materials/26486 | 补充材料 |

> 说明：本文为方法学参考，不替代任何技能 SKILL.md 行为，仅作 references 层依据。

---

## 局限与采用边界（母本全文）

### 4. 局限

- 综述性文献，不含原始实证数据；具体实现依赖复现包（R 生态为主）。
- 交叉拟合对样本量与折数选择敏感；nuisance 收敛速度条件在有限样本下可能不满足。
- DML 假设目标参数可用影响函数线性表示；对强非线性/非光滑 estimand 需额外处理。
- 本文不改变任何技能 SKILL.md 行为，仅作 references 层方法学依据。
