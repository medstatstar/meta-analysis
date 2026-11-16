# 稿件措辞质量能力（外部技能内化）/ Manuscript Wording Quality

> **状态**：本地已更新（2026-11-16），**未发布**（未改 `workbench/publish/`、未部署工作台）。
> **实现**：`adapters/manuscript_quality.py` + `adapters/block_c.py` 的 C2/C4 调用点。
> **适用面**：仅 Block C（C1 初稿 → C2 AI 审稿 → C3 参考核验 → C4 证据 QA）内部，**提示性检查**，不拦截、不改写。

## 1. 定位与边界（先读）

- **只内化可机械判定的检查项**：不引入外部技能包本体（避免双份维护与版本漂移）。
- **所有产出均为提示**：命中项给 `snippet`（原文片段）+ `note`（理由），可回溯、不空断言；是否采纳由人决定。
- **不改写正文、不改数字**：meta-analysis 铁律——数字逐字引用，不做四舍五入/转换。本模块**只读**稿件文本，不写回。
- **不替代人工判断**：`stat_direction` 等粗粒度检查一律标 `low`，交人工核对（效应量定义不同，方向词含义不同）。

## 2. 来源与许可证核实（2026-11-16 逐条联网核实）

| 文章技能名 | 仓库 / 实现 | 许可证 | 核实方式 |
|---|---|---|---|
| Nature Polishing | `Yuan1z0825/nature-skills` 的 `nature-polishing`（Stable） | **Apache-2.0** | 读仓库 `LICENSE` 原文核实 |
| Norman Paper Reading | `N-tongxue/norman-skill` 的 `norman-paper-reading` v1.4.0 | **未核实**（仓库根未取到 LICENSE） | 读 README 核实版本与定位 |
| Nature Writing | `Yuan1z0825/nature-skills` 的 `nature-writing`（Draft） | Apache-2.0（同上仓库） | 读 README 技能索引核实 |
| Nature Review Studio | 公开同名技能 `nature-response`（**多仓库实现**，未锁定单一版本） | **未核实** | 读多个公开副本说明核实规则形态 |
| Academic Research Skills（ARS） | `Imbad0202/academic-research-skills` | **未核实** | 读公开榜单条目核实定位 |
| Vivid Illustration Skill | `yjz211/vivid-illustration-skill` | **未核实** | 读仓库 SKILL.md 核实定位 |
| Paper Search MCP | 未核实 | — | 未引入（见 §7） |

> **核实纪律**：许可证未核实的三项，本文档**不作许可证声明**；若后续要声明，须先取到 LICENSE 原文并记录读取日期。

## 3. 能力一：claim drift 五类扫描

**来源**：`nature-polishing` 的 claiming-drift 扫描规则（引用式改写，非原文照搬）。
**实现**：`manuscript_quality.detect_claim_drift(text, stats=None)`。
**调用点**：`block_c.c2_ai_review` → 返回 `claim_drift` / `n_claim_drift`，命中项并回 `hits`（`source="claim_drift"`）。

| # | category | severity | 触发（正则摘要） | 提示 |
|---|---|---|---|---|
| 1 | `stronger_verb` | high | prove / proven / definitively / conclusively / unequivocally | 使用了证明级动词；合并性证据通常不足以支撑「证明」 |
| 2 | `causal_language` | high | cause / leads to / results in / due to / therefore / thus / hence | 因果措辞；无因果设计时应降级为关联性表述 |
| 3 | `unsupported_novelty` | medium | first / unprecedented / groundbreaking / breakthrough / paradigm shift | 无支撑的新颖性声明；需检索证据支撑「首次」 |
| 4 | `scope_expansion` | medium | all patients / universally / always / never / in every case | 范围扩张；合并估计受纳入研究与异质性限制 |
| 5 | `stat_direction` | low | 方向词与 `TE_random` 符号相反（**需 stats**） | 方向措辞与效应量符号可能不一致，请核对效应量定义 |

> **第五类为何是 low**：OR/HR/MD 的方向含义不同（OR>1 未必是「增加」），故只做粗粒度提示，绝不自动判定。

## 4. 能力二：hedging 三级校准

**来源**：`nature-polishing` 的 hedging-calibration 规则。
**实现**：`scan_hedging(text)` / `hedging_summary(text)`。
**调用点**：`block_c.c4_evidence_qa` → QA 项「hedging 措辞已校准（提示项，不拦截）」。

| tier | 语义 | 例词 |
|---|---|---|
| `demonstrate` | 实验性直接证据 | demonstrate / show / establish / reveal / confirm / prove |
| `suggest` | 一致性解释 | suggest / indicate / support / imply / are consistent with |
| `may_reflect` | 假设 / 外推 | may reflect / may / could / might / possibly / probably / appear / seem / potential |

> **Meta 分析的合并不确定性通常只支持到 `suggest` / `may_reflect`**；摘要与结论中出现 `demonstrate` 级动词即应复核。

## 5. 能力三：证据分级标注

**来源**：`norman-paper-reading` v1.4.0「批判性证据审查：区分事实、解释与推断」的原则。
**实现**：`label_evidence(text, allow_speculation=False)` / `build_claim_evidence_map(claims)`。
**四级**：`EVIDENCE_LEVELS = ["原文", "推导", "读数观察", "推测"]`。

- **启发式、只对显式声明的句子分级**：不做全文自动判级（避免误标）。
- **「推测」默认关闭**：`allow_speculation=False` 时，推测类句子降级标为「推导」；打开需显式要求。
- **claim-evidence map**：缺 `evidence` 的条目强制 `needs_evidence`，不允许「无证据的主张」静默通过。

> 四级标签是本技能侧对源仓库「事实 / 解释 / 推断」原则的**操作化**，非源仓库原文。

## 6. 能力四：逐条修订 tracker

**来源**：`nature-response`（文章常称 *Nature Review Studio*）的返修纪律——按人拆、逐条编号、状态可核验、不指责。
**实现**：`build_revision_tracker(items)` / `tracker_from_review_hits(hits, source="C2")`。
**调用点**：`block_c.c4_evidence_qa` → `revision_tracker`（把 C2 全部命中转为待办条目）。

- 状态集：`TRACKER_STATUSES = ["pending", "in_progress", "done", "wont_fix"]`。
- **阻塞推导**：`blocking` 缺省由状态推导——`pending` / `in_progress` 视为阻塞（未闭环即不可提交）。
- 汇总：`{items, n_total, n_blocking, n_open, ready}`；`ready = (n_total > 0 and n_blocking == 0)`。

## 7. 未引入项与理由（避免重复造轮子）

| 技能 | 处理 | 理由 |
|---|---|---|
| Paper Search MCP | ❌ 不引入 | MCP 连接器形态，与 `ct-literature` 检索链路重叠；本技能检索已归一（`references/dedup-search.md`） |
| Vivid Illustration Skill | 🔴 低优先 | 本技能图表走 coze R 引擎 + SVG（`references/svg_editing.md`），不引入第三方绘图栈 |
| ARS | 🟡 只抽纪律 | 其检查点/诚信关卡已由 Block C 的 C2/C3/C4 三线覆盖，不整体引入 |

## 8. 相关但不属本模块的修复（G1/G2/G3/G6）

以下四项是 Block C **过渡就绪度**修复，实现细节见 `references/manuscript_unfreeze.md` §3：

- **G1** C3 参考列表回填死代码（占位符文案不匹配）→ `_swap_reference_list()` + 锚点。
- **G2** 仅 PMID 的文献被静默丢弃（原实现只取 DOI）。
- **G3** 叙述扩写 LLM 最坏 1440 s 无上限 → 三个环境变量收敛。
- **G6** 章节清单缺「摘要」（Abstract）。

> 环境变量（G3）：`META_BC_NARRATIVE_MAX_ENDPOINTS=2` / `META_BC_NARRATIVE_TIMEOUT=90` / `META_BC_NARRATIVE_BUDGET=120`。
