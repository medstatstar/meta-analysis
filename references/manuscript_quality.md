> ⚠️ CLOSED / INTERNAL ONLY (2026-12-16): 论文撰写模块在对话态与网页均未开放。本文件是历史设计稿，不得作为用户可见能力或调用入口。

# 稿件措辞质量能力（外部技能内化）/ Manuscript Wording Quality

> **状态**：本地已更新（2026-11-16），**未发布**（未改 `workbench/publish/`、未部署工作台）。
> **实现**：`adapters/manuscript_quality.py` + `adapters/block_c.py` 的 C2/C4 调用点。
> **适用面**：仅 Block C（C1 初稿 → C2 AI 审稿 → C3 参考核验 → C4 证据 QA）内部，**提示性检查**，不拦截、不改写。
> **上游规范（2026-11-26）**：写作功能路由见 `ct-base/references/writing_quality.md` §7；主张—来源支持关系的**可阻断门禁**见 `ct-base/references/claim_audit.md`（引用三查 + locator + PASS/REVIEW/BLOCK），机检实现 `ct-base/scripts/claim_audit_gate.py`（字段层，不判定语义支持）。本文件的措辞检查与门禁互补，不互相替代。Block C3 的 `reference_verification` 为终闸，未过闸不得声称「可投稿」。

## 0. C3 双层分工与调用点（2026-11-26 明确）

C3 参考核验是**两层互补**，不是二选一，顺序固定：

| 层 | 工具 | 职责 | 判定 |
|---|---|---|---|
| ① 外部身份核验 | `adapters/ref_verify.py` | 参考条目是否真实存在（DOI/PMID 可解析、作者/期刊/年份匹配） | 通过才进入②；身份核不过 = 条目本身不可信 |
| ② 内部语义门禁 | `ct-base/scripts/claim_audit_gate.py` | 草稿句与其所引来源的支持关系：引用三查 + `locator` + `source_hash` 留痕；文稿变化 → BLOCK + `stale=true` | PASS=0 / REVIEW=1 / BLOCK=2（`ct-base/references/gate_semantics.md`） |

- **调用点**：C3 中每个已通过①的条目，其支撑句跑②；②的 VERIFIED 必须带三查留痕，缺痕降级 REVIEW。
- **互不替代**：①不判语义支持，②不验来源真实性；两者都绿才记 `reference_verification` 通过。机检结果**提示性留痕**，不冒充人工核验、不改数字。
- 数字照抄铁律不变：`stats`/`pooled`/`heterogeneity` 逐字引用，任何门禁都无权改写。
- **已知问题 DEG-004（2026-11-26 显性化，登记于 `ct-base/references/degradation_registry.json`）**：`ref_verify` 归一到 ct-literature 后，`adapters/tests/test_block_c.py` 有 2 项既有失败（mock 的 `_get2` 不再命中），属代码—测试漂移，**不代表 ref_verify 运行时故障**；修复方向是更新测试 mock 目标，不回滚归一。解读 C3 双层结果时忽略这 2 项既有失败，新增门禁测试不得被其掩盖（CI 中应单独标记）。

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

## 6B. PRISMA 2020 写作期自查（2026-11-26，接住 compliance-precheck 交棒项）

> `compliance-precheck.md` 的 PRISMA 2020 预检只覆盖**选题期 11 项**（1–11/16/19），并明确写「items 12–15, 17–18, 20–27 confirmed at write-up」。本节点补齐**写作期 12–27 项**，两者合起来覆盖 27 项全清单。Grounding: Page MJ et al., BMJ 2021;372:n71。

**调用点**：Block C4 `manuscript_approval` 定稿前逐项勾选；未勾全不得声称「符合 PRISMA 2020 报告规范」。

| # | 写作期项目 | 自查要求 |
|---|---|---|
| 12 | 结局指标定义 | 列出所有结局的定义、测量时间点、优先级（主/次） |
| 13 | 效应量类型 | 每项结局的效应量（MD/SMD/RR/OR/HR）与合成模型明确 |
| 14 | 异质性评估 | 报告 Q / I² / τ²；预设阈值（如 I²>50% 触发亚组/元回归）是否执行 |
| 15 | 敏感性分析 | 报告 leave-one-out 等敏感性分析结果 |
| 17 | 研究筛选流 | PRISMA 流程图：命中数 → 去重 → 初筛 → 全文评估 → 纳入，每步排除数与原因 |
| 18 | 研究特征表 | 第一作者/年份/国家/设计/样本量/干预对照详情/结局齐全 |
| 19 | 偏倚风险结果 | 每项纳入研究的 RoB 评分表（工具名与逐项依据可回溯） |
| 20a | 各研究统计量 | 每项研究的结果数值（均值±SD / 事件数）可定位原文 |
| 20b | 可视化 | 森林图（R 引擎 metafor 直出 SVG），必要时加 funnel/TSA |
| 21 | 综合结果 | 合并效应量 + 95% CI + I² + τ² + k 数 |
| 22 | 发表偏倚 | ≥10 项研究才做 Egger/Harbord/Peters（binary 用 Harbord 避免 logOR-SE 相关偏倚），报统计量与 k；k<10 明确写「未评估（研究数不足）」而非「未发现偏倚」 |
| 23 | 确定性评价 | GRADE（如适用）逐结局等级与理由 |
| 24a | 证据总结 | 主要发现概括，不超出数据支持范围 |
| 24b | 纳入研究局限 | 偏倚风险、不一致性、不精确性、间接性逐项讨论 |
| 24c | 评价过程局限 | 检索不完整、语言限制、仅摘要纳入等坦诚列明 |
| 25 | 解释与实践启示 | 对实践/政策/未来研究的影响，区分因果与相关 |
| 26 | 注册与方案 | PROSPERO 注册号 + URL + 方案获取方式（注册门见 compliance-precheck.md） |
| 27 | 资助与角色 | 资助来源及资助方在评价中的角色（无则写「无」） |

**纪律**：清单查的是**报告透明度**，不证明设计质量或统计正确（与 `claim_audit.md` §9 边界一致）；写作期新发现的缺口回写 `revision_tracker`（§6）作为待办，不静默放过。

### 6B.1 亚组/调节分析的预设纪律（写作期，2026-11-26）

来自 meta-analysis-topic-selection 的 H/RQ 区分，与 `topic-selection.md` 的选题期预设形成前后呼应：

- 写作时区分**验证性假设 H**（看数据前已确定身份的调节变量）与**探索性研究问题 RQ**（看数据后才提出的）。文中须明确标注每个亚组/调节分析属于 H 还是 RQ。
- **调节变量的身份必须在看合并结果之前确定**；事后挑显著分组再讲故事属于数据挖掘（data dredging），审稿人重点。凡写作期新增的分组，一律标 RQ 并降调为「探索性 / 需验证」，不得写成预设结论。
- PROSPERO 方案（#26）中登记的调节变量应与 H 一致；若写作期出现方案外分组，须在局限性（#24c）中披露为方案偏离。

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
