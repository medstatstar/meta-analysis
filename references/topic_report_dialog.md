# 选题评估 · 对话输出与工作台设定（Dialog & Presentation Spec）

> 配套 `topic-selection.md`（产出契约）、`generate_topic_report.py`（3 部分 / 15 节报告）。
> 本文件规定两件事：① agent 在**上下文对话**里直接给用户看的摘要怎么写；
> ② **工作台选题评估页**的输出分区与交互（对话框）怎么排。
> 核心原则：**报告（HTML）是唯一完整产物**；对话只给「电梯演讲」式摘要，骨架恒为
> Part 1（能不能过）+ Part 2（怎么改），Part 3（依据与合规）不主动出现。
>
> **⚠️ 唯一评判标准（2026-11-18，Web 版与上下文对话版必须完全一致）**：缺口 Verdict /
> 新颖性判定**只走 `topic_assess.judge_gap()`**——同类 SR/MA 严格口径绝对数，阈值
> ≥200 高度饱和 / ≥100 饱和 / ≥20 需谨慎 / ≥5 真实缺口 / <5 近空白。工作台 `assess()`
> 与对话 `build_gap_probe.py` 都调它；窄/宽 ratio 仅展示佐证、不参与判定。摘要里
> 「真实缺口」一句必须复述该判定的 `broad_n` 与档位，不得用另一套比值阈值另下结论。

---

## 1. 上下文对话输出规范（Agent 直接给用户的摘要）

### 1.1 触发与边界

- 触发：用户问「这个选题能不能做 / 值不值得做 / 怎么改」等选题判断类问题时，
  先跑选题评估（探针 + 评分 + 交叉检查），**再用本模板给摘要**，最后用 `present_files`
  给出完整 HTML 报告。
- 红线（继承 `topic-selection.md`）：候选方向排序、六维评分必须来自**探针真实命中数 +
  确定性评分卡**；LLM 只 paraphrases（含 Part 2 重构路径，来自 `reconstruction` 字段），
  **严禁自由发挥「哪个方向好」**。
- 完整内容在 HTML 报告里；对话摘要不抄全文，只给决策骨架。

### 1.2 摘要模板（先结论后依据）

```
选题评估结论

一、能不能过（裁决 + 评分）
  • 裁决：[徽章] 一票否决 / 暂缓 / 建议 / 强烈建议（总分 X/30）
  • 关键原因：[一句话，点出触发维 / 否决项]
  • 六维评分：[折叠表或要点]（临床 / 方法 / 数据 / 新颖 / 异质 / 偏倚）
  • 真实缺口：[一句话，去重命中数 + 饱和判定]

二、怎么改（重构路径）
  • 最弱维度：[一句话点明触发 veto / 最低分的维度，如「数据可得性仅 1/5」]
  • 首选方向：[一句话，**按最弱维度定方向**——
              · 数据不足 → 做加法：放宽 PICO / 换更易获取的结局指标 / 扩展检索
                （中文库、灰色文献、注册库未发表数据）/ 改用单组率合成 / 真实世界数据；
                不得写「收窄亚组 / 提次要结局为共主要」（那是减法，会让数据更少）
              · 新颖性饱和 → 做减法：收窄人群/亚组、换终点层级或叠加维度；
                不得把原选题已有的特征（如原题终点 ORR）再说一遍]
              （HTML 报告 Part 2 §6–§10 同此分支；2026-11-18 起重构正文全部由云端大模型生成、
                方向校验也在云端 prompt 内完成，本地不再校正——源头必须写对）
  • 核心差异化：[一句话，只写新增的东西：预设亚组 / 新增共主要或次要结局 /
              加做经济学或真实世界维度；若原选题已用某终点，禁止把「把它提为
              主要终点」当差异化——那不是新增]
  • 预期评分影响：[定性表述如「数据可得性有望上调，须重跑探针确认」，不写具体分数]
  • 验证：[按重构后的检索式复探针；数据不足时还要复核可纳入研究数 k]
  （无重构需求：一句「无需重构，可直接推进 §14 后续步骤」）

三、下一步（1–3 句，可选）
  [坚持原题 / 采纳重构 / 注册 PROSPERO / 正式检索]
  —— 完整依据与合规见报告 §11–§15（附链接）
```

### 1.3 书写规则

1. **先结论后依据**：裁决徽章 + 总分放最前，原因一句话带过，不展开论证。
2. **六维给要点或折叠表**，不逐维抄 `score_anchors` 全文；只在用户追问某维时展开锚点理由。
3. **否决/风险原因一句话**：直接点出触发维度（如「新颖性仅 1/5，触发一票否决」），
   不重复交叉检查 R1–R7 全表。
4. **Part 2 无重构时**降级为一句「无需重构」——仅当 `verdict` 非 `veto:*`/`hold`
   且 R7 未触发时才成立。
4a. **重构建议必须是增量、不得复述原选题（2026-11-18 强制）**：差异化点只能是
   原选题**没有**的东西（收窄到某亚组人群、新增次要结局、叠加经济学/真实世界
   维度）。若原选题标题已锁定某终点（如「…的 ORR」），**禁止**把「将该终点提为
   主要/唯一主要终点」列为差异化——那是复述，不是新增；应改为人群/亚组或叠加
   维度的重构（本次实例：ORR 已是原题终点，差异化合到「老年/脑转移亚组」）。
   **但原题的次要结局提为共主要属于正当增量**（如原题 O 为「主要 ORR；次要 DoR」，
   把 DoR 提为共主要 + 说明理由），必须写进 Part 2，不得因为「怕复述」而省略——
   省略会让 Part 2 退化成空泛套话（2026-11-18 实测：报告生成器曾把这类正当
   增量误判为复述并整条改写，已修复；提示词侧同步明确边界）。
4b. **叙述里禁止写死分数或 verdict 数字**：评分/结论由 `reconcile` 与唯一标准
   决定，摘要只给定性表述（「新颖性有望上调，须重跑探针确认」），禁止
   「2→4」「23→25」「由暂缓转建议」这类自造数字——报告生成器会归一化分数，
   叙述留旧数字就自相矛盾。
4c. **重构方向必须匹配最弱维度（2026-11-18 强制）**：先点明触发 veto / 最低分的
   维度，再定重构思路。**数据可得性 ≤2 时做加法**（放宽 PICO、换更易获取的结局
   指标、扩展检索、改用单组率合成、真实世界数据；放宽后仍不足 k≥2 则如实判不可行），
   **禁止**把「收窄亚组 / 提次要结局为共主要」当核心手段；**新颖性饱和时做减法**
   （收窄人群/亚组、换终点层级）。方向写反会自相矛盾（实测：data=1 的报告却在写
   「已饱和、收窄亚组」）。
5. **Part 3 不主动出现**：默认只在文末一句「完整依据与合规见报告 §11–§15」+ 报告链接。
6. **临床价值未由 LLM 覆盖时**（`evidence_tags.clinical == "judgment"`）：文末点一句
   「临床价值取本地默认中值，建议人工确认」，避免把占位当定论。
7. **语言**：与用户提问语言一致（中文默认）；术语（ORR/PICO/PROSPERO）保留英文。

---

## 2. 工作台选题评估页输出与对话框设定

> **现行口径（2026-12-16 校正）**：选题评估页先渲染确定性快检（命中数探针 + 六维评分 + R1–R7 + 去重），并**可通过后端 LLM 生成完整 3 部分 / 15 节报告**（`workbench/server.py::_run_full_report`，默认 `hy4-flash`，也支持用户自带模型）。
> D 区「安装完整版技能」提示仅针对**对话态本地交付物**，不再表示网页没有 LLM。以下 §2.1–§2.5 中「占位 / 零 Coze 依赖 / 必须安装技能才出完整报告」的段落均为历史设计稿，已被本节取代。

### 2.1 页面分区（Part 1 快速指方向 + D 区完整报告）

| 区 | 内容 | 来源 | LLM? |
|---|---|---|---|
| A 输入 | 主题 + PICOS(P/I/C/O/S) + 英文检索词 + 翻译确认 | 现状维持 | 否（翻译可选 Coze） |
| B Part 1 | ① 结论卡（裁决+总分+原因+出路）② 六维评分（雷达+评分条+锚点）③ R1–R7 交叉检查 | `topic_assess.assess()` | 否（临床维可选 Coze 覆盖） |
| C 查重 | Cochrane/PubMed/PROSPERO + 缺口 meter（现状已有，确定性） | 探针（dedup/rct/prospero） | 否 |
| D 完整报告 | **Part 2 重构路径（§6–⑩）+ §5 候选方向全景** 由后端 LLM 合成，随完整 15 节报告一起返回；保留安装技能提示用于对话态本地交付物 | `server.py::_run_full_report`（默认 `hy4-flash`） | **是（页面内生成）** |
| E 折叠 | 依据/方法/合规（§11–§13）、后续步骤（§14）、未覆盖项（§15） | `topic_assess` + 探针 | 否 |

### 2.2 确定性升级（无 LLM，直接做）

> **现状已具备**：`/api/topic_help` 经 `block_a.a1_topic_selection` 内部已调用
> `topic_assess.assess()`，把 **6 维 `scores` / `cross_checks` / `gap` / `compliance` /
> `verdict` / `prospero`** 一并塞进 `r.topic_analysis`（前端变量 `ta`）。问题只在**前端欠渲染**
> —— `radarSvg` 只读 4 维、`cross_checks`/`gap`/`score_anchors` 完全没画。故后端**无需改动**。

- 前端 `topicHelpResultHtml`：
  - `radarSvg` 4 维 → **6 维**（临床/方法/数据/新颖/异质/偏倚），满分 30。
  - 新增 **R1–R7 交叉检查**渲染（从 `ta.cross_checks`，🟢/🔴 + note）。
  - 新增 **六维 `score_anchors` 折叠**展示（点维名展开锚点理由，默认收起）。
  - 结论卡升级：6 维总分 `X/30`、veto 标红、出路行仅在 `reconstruction` 存在时显示。
  - **口径说明（"可行性判定与建议"面板内）**：Web 版不连 LLM，需明示结论由**否决项**驱动
    （任一维 ≤2 → 一票否决）、任一维**未验证**则整体标「未验证」不得外推；各维分数基于公开代理指标、
    非深度评估，临床价值取本地默认中值（3/5）需人工/LLM 确认。**注意：缺失信息不会自动给满分**
    ——当前实现里缺失维度会落到 `unverified`（不参与总分）或降档（PICOS 缺 ≥3 → 方法/异质性 ≤2），
    2026-11-02 的 P0 修复已专门修掉「探针故障 → 新颖性满分」。故提示语要写成"缺失→未验证/降档，
    不是满分"，避免与实现相悖。
  - **Part 2 重构路径（§6–⑩）与 §5 候选方向全景**：二者均属 **LLM 合成**内容，工作台 a1 流不产出、
    也不在页面内调用 Coze。合并为 **D 深度分析引导区**——确定性骨架说明 + 占位 +
    「在 WorkBuddy 中安装 meta-analysis 技能」+ GitHub / SkillHub 链接，引导用户安装后运行完整评估
    生成含 LLM 分析的 15 节报告。当前方向缺口已由「缺口 meter + 结论卡」确定性展示，无需在页面内重复。

### 2.3 对话框设定（工作台内交互）

- **D 完整报告入口**：页面可触发生成完整 15 节选题决策报告（含 Part 2 重构路径 §6–⑩ + §5 候选方向全景），由后端 `server.py::_run_full_report` 调用默认 `hy4-flash` 档，用户也可在系统选项页配置自带模型；报告按 LLM 输出渲染，非占位。
  - 安装完整技能的提示仅用于**对话态本地交付**（HTML / 报告文件 / 结构化 PICOS 确认），不再作为网页出报告的门槛。
  - 快检（六维评分 + R1–R7 + PROSPERO/Cochrane 查重）仍然确定性渲染；LLM 失败时保留快检结果并显式报告失败，不静默降级成占位卡。
- 完整报告的生成与下载按钮挂在选题页；历史「无按钮 / 必须安装技能」的设计已废弃。

> **实现状态（2026-12-16）**：Part 1 六维评分 / R1–R7 / 锚点理由在 `workbench/app.js` 确定性渲染；完整 15 节报告由 `workbench/server.py::_run_full_report` 经后端大模型生成，默认快速档 `hy4-flash`，可在系统选项页配置自带模型。安装技能提示仅服务于对话态本地交付物，不代表网页无 LLM。旧的「占位卡 / 零 Coze 依赖 / 必须在页面外生成」描述已废弃。

### 2.4 LLM 边界（2026-12-16 现行口径）

| 内容 | 确定性 | 说明 |
|---|---|---|
| 六维评分（临床除外）、裁决、R1–R7、去重/缺口（当前方向）、合规预检、未覆盖项 | ✅ 无 LLM | `topic_assess` + 探针 |
| 临床价值维度 | ⚙️ 后台大模型 | 本地默认中值并标 `needs_human`；由 `llm_config` 按后端 env / 打包快照解析（默认快速档 `hy4-flash`），失败回退中值。缓存 key 只按 topic，返回 `cache_hit` 供前端区分秒回/新评估。旧 configtbl 端点已退役，不再读取 |
| **Part 2 重构路径（§6–⑩）** | ⚙️ 后端 LLM | `topic_assess` 不产出；工作台完整报告由 `server.py::_run_full_report` 生成，失败时显式报错而不是给占位卡 |
| 选题策展建议（curation） | ⚙️ 须大模型 | 确定性快检（a1）不产出 curation（`curation=null`）；完整报告路径可产出，网页不再强制引导到外部技能 |
| 候选方向缺口全景（§5 / `candidate_landscape`） | ⚙️ 须大模型 | 完整 `topic_assessment` 契约产出；a1 流不返回，完整报告路径一并渲染 |

### 2.5 例外与降级

- 探针失败（`any_error`）：评分标 `unverified`，结论卡注明「去重未验证」，不阻塞页面。
- 后端 LLM 不可用：仅影响完整报告与临床价值覆盖；Part 1 确定性输出照常展示，并在完整报告区显示失败原因与重试入口，不静默降级为旧占位卡。
- 中文主题无英文检索词：提示补英文，不静默 0 命中（沿用现状 `cjk_untranslated` 逻辑）。

### 2.6 结果变化标识（2026-11-03）

工作台在「✓ 确认 PICOS 并重新评估」（或改主题重评）后，对比**新旧结果内容**并高亮变化处——用户裁定：「PICOS 标不标示无所谓，要把**结果中的变化**标识出来」。

**三类标识**：

| 标识 | 变量 | 触发条件 | 视觉效果 |
|------|------|----------|----------|
| 六维评分变化 | `SCORE_CHANGED` | 某维分数与上次不同 | 该行加 `score-changed`：浅黄背景 `#fef3c7` + 深黄左边框 `#d97706`，分数旁显示「旧→新」（如 `2→5`） |
| R1 状态变化 | `R1_CHANGED` | R1 `triggered` 翻转 | R1 行加 `cross-check-changed`：浅黄背景 |
| A2 检索主题变化 | `QUERY_CHANGED` | Cochrane/PubMed 检索式与上次不同 | 面板加 `query-changed`：浅黄背景 + 深黄左边框 |

**实现要点**：

- **数据来源**：`topicHelp` 保存上次 `topic_analysis`（`PREV_ANALYSIS`），重评后对比。
- **⚠️ 嵌套结构**：后端 `topic_analysis` 外层放 `picos`/`missing_dimensions`/`clinical_cache_hit`，**内层 `topic_analysis.topic_analysis` 才是 `scores`/`cross_checks`**。对比必须取内层，否则 `scores` 恒为 undefined、六维永远「没变化」。
- **CSS 优先级**：`.query-changed` 用 `.panel.query-changed`（0,2,0）压过 `.panel` 的 `background`/`border-left`；`border-left` 另加 `!important` 兜底。
- **显示条件**：仅重新评估（非首次）显示；`renderTopicPage` 重置标识避免旧值残留。

**影响面**（PICOS 变化时）：

| 影响内容 | 依赖方式 | 是否变化 |
|----------|----------|----------|
| 方法可行性（评分 + 锚点） | PICOS 缺 ≥3 → 降档 ≤2 | ✅ 可能变 |
| 异质性可控（评分 + 锚点） | PICOS 缺 ≥3 → 降档 ≤2 | ✅ 可能变 |
| R1 交叉检查 | 缺失维度 → 触发 | ✅ 可能变 |
| 临床价值 | key 只含 topic | ❌ 不变（缓存） |
| A2 检索主题（可复用检索式） | 主题 + PICOS 的 I/C（中文自动翻译） | ✅ 变 |
| PROSPERO 注册方案命中数 | PICOS 的 I/C 候选前置（精准候选 + topic 兜底） | ✅ 变 |
| 数据可得性、新颖性、偏倚可重复 | 不依赖 PICOS | ❌ 不变 |

> 2026-11-03：PICOS 的 I/C 已参与检索式（用户要求），检索式变化在**改 PICOS** 或**改主题**时都会触发。检索结果面板会提示「🔎 检索式已按 PICOS 收窄」。
>
> 2026-11-03 续：**PROSPERO 也随 PICOS 变化**（用户追问「修改 I 以后 PROSPERO 检索数量没有变化？」）。`prospero_probe` 的 PICOS I/C 候选前置，中文维度经 `has_cjk()` 判断后自动翻译；`block_a` → `topic_assess` 调用链须传 `picos`（注意 `block_a` 提前算好的 `_prospero` 会绕过 `assess` 内的 probe 兜底分支）。实测：无 PICOS 272 项 → 有 PICOS（I=PD-1 抑制剂、C=化疗）**2827 项**。

### 2.7 PICOS 结果区英文对照（2026-11-03）

**问题**：用户反馈「修改了 PICOS 之后点「✓ 确认 PICOS 并重新评估」，没有输出英文对照翻译」。

**根因**：结果区 PICOS 面板的输入框显示后端返回的原始 `picos`——启发式推断的**中文**或用户填的中文，**没有英文翻译**。只有走过「翻译确认」面板的用户才有 `LAST_PICOS_ZH`（中文原文）可显示；直接填「主题 + 英文题名」的用户看到的是纯中文 PICOS，无英文对照。

**实现**：
- 后端 `block_a.a1_topic_selection` 返回新增 **`picos_en`**（`translate_picos(picos)`，带磁盘缓存；已是英文的维度原样返回；翻译失败的维度不出现，前端回落中文）。
- 前端结果区输入框**优先显示 `picos_en`**（英文检索口径）；中文原文小字优先用 `LAST_PICOS_ZH`、为空时用 `picos` 的中文值（`_hasCJK` 判断）。
- `topicHelp` 回写 `LAST_PICOS` 时**优先存 `picos_en`**（英文），并用含中文的 `picos` 值更新 `LAST_PICOS_ZH`——用户改英文输入框时 `picos` 是英文 → 不覆盖，**中文对照保持**。

**效果**：无论走哪条路径（翻译确认 / 直接填英文题名），结果区 PICOS 面板始终显示「中文原文（小字）+ 英文（输入框）」对照。

**验证**：填中文 I="PD-1 抑制剂"、C="化疗" → `PD-1 抑制剂 / PD-1 inhibitors`、`化疗 / Chemotherapy`；改英文 I="PD-1 inhibitor monotherapy" 后确认 → 中文对照 `PD-1 抑制剂` 保持、输入框更新为新英文。

### 2.8 PICOS 删除被还原修复（2026-11-03）

**问题**：用户反馈「picos 项目删除无效，检索是会自动还原为删除前的状态」——清空结果区某维输入框、点「✓ 确认 PICOS 并重新评估」后，该维中文原文小字仍在，检索结果（PROSPERO）也不变。

**根因（两层）**：
- **前端**：`renderTopicHelp` 把 `topicFormHtml()`（含 `picosSeedHtml` 的 5 个 `data-scope="seed"` 输入框，预填 `LAST_PICOS`）与结果区拼接；`topicHelp` 的 `_seed` 从 `#center .picos-in[data-scope="seed"]` 读到开始页预填值，`_merged = Object.assign({}, _seed, picos)` 把用户刚删掉的维度**又合并回来**——开始页预填值与结果区输入框本就同源（都是 `LAST_PICOS`），结果区的编辑被开始页的旧值覆盖。
- **后端**：`picos_override` 只覆盖**提供的非空维度**，未提供的维度保留 `_infer_picos` 的推断值（对单句中文主题，I 本就不推断，但 P 会被推断为整条 topic）。

**实现**：
- 前端 `confirmPicos` / `reassess` / `retryWithEn` / 翻译确认面板统一收集「**原本有值、现在被清空**」的维度 → `picos_cleared`。
- `topicHelp(forceTopic, picos, cleared)`：只要走了结果区人工确认（`picos` 有值或 `cleared` 非空），就**以结果区为准、不再合并开始页预填值**；`cleared` 的维度从 `_merged` 移除并 `delete LAST_PICOS_ZH[k]`（否则 `.picos-zh` 中文小字残留）。
- `server.py` `TopicHelpReq` 新增 `picos_cleared: Optional[List[str]]` 并透传给 `a1_topic_selection`。
- `block_a.a1_topic_selection` 新增 `picos_cleared=None`，在 `picos_override` 覆盖后把对应维度强制置 `None`，重算 `missing`（**独立于 `picos_override` 判断**——用户清空所有维度时前端不传 `picos`，若放在 `if isinstance(picos_override, dict)` 块内删除会被整体跳过）。

**效果**：结果区的删除是**真删除**——输入框清空、中文对照小字消失、检索式不再含该维度、PROSPERO 命中数随之变化。

**验证**：
- API 直测 `picos={P,C}, picos_cleared=["I"]` → `picos.I=null`、`missing=[I,O,S]`、PROSPERO 2827 → **22257**。
- 边界（`picos_cleared=[I,C]` 不带 `picos`，即用户清空全部维度）→ I/C 均 `null`、`missing=[I,C,O,S]`、PROSPERO 1479。
- UI 实测（Playwright）清空 I → 确认 → I 输入框为空、I 行**无中文小字**、请求体 `picos_cleared=["I"]` 且不含 I、PROSPERO **2827 → 22257**、检索式提示「已按 PICOS 收窄（I/C 维度）：(Chemotherapy)」。
- ⚠️ 验证脚本踩坑记录：`wait_for_function` 等 `#picos-I` 为空会被 `fill` 立即满足（读到第一次渲染的旧 DOM），必须用 `page.expect_response` 等**真正的第二次响应**。

### 2.9 NCBI 并列对照源（Europe PMC 503 备用）+ 日志文案修正

> ⚠️ **HISTORICAL / SUPERSEDED (2026-12-16)**: 主口径已最终定为 NCBI（§2.15）。本节的 EPMC 主源/备源语义不得用于现行实施。

**问题**：工作台速览时日志出现「⚠ 检索探针未返回结果（Europe PMC request failed after 3 retries: HTTP Error 503: ）」——Europe PMC 整站 503，`dedup_probe` 的三层（Cochrane / PubMed 宽松 / PubMed 严格）全部拿不到命中数，结果区检索层整片空白，用户无从判断选题的文献饱和度。

**调研结论（ct-literature 有无备用源）**：
- ct-literature 的检索出口只有两条：① 主源 **Europe PMC REST**（本地直连）；② 备源 **Coze 服务端** `https://ct-search.coze.site/run`（需 Bearer token，token 内嵌于 `endpoint_token.py`）。**没有独立的 Cochrane Library / PubMed 入口**——Cochrane 是通过 Europe PMC 的 `JOURNAL:"The Cochrane database of systematic reviews"` 期刊过滤实现的，PubMed 也是 Europe PMC 的 `PUB_TYPE` 过滤。
- Coze 备源实测**不可靠**：单次 49.6s，且返回 0 条。不能作为 503 时的兜底。
- **NCBI E-utilities**（PubMed 官方 API，`eutils.ncbi.nlm.nih.gov`）实测可用且更快：PubMed 层 1.4s、PubMed 严格口径（pt 过滤）1.8s、Cochrane 期刊过滤层 2.9s。**NCBI 与 Europe PMC 是两条独立链路**（不同服务商、不同索引），正好做并列对照。

**实现（`adapters/literature_probe.py`）**：
- 新增常量 `NCBI_BASE = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"`、`NCBI_UA = "meta-analysis-skill/2.1.1"`。
- `_ncbi_get_json(url, timeout=30, max_retries=3, backoff=1.5)`：带重试的 GET；**429/500/502/503 退避重试**，其他 4xx 立即抛出（避免对参数错误做无意义重试）。无 key 时限流 3 req/s，故 backoff 从 1.5s 起。
- `_ncbi_query(topic, review_type, year_from, year_to, cochrane_only, picos)`：构建 NCBI 检索式。**字段语法与 Europe PMC 不同**——
  - Cochrane：`"The Cochrane database of systematic reviews"[jour]`（vs Europe PMC `JOURNAL:"..."`）
  - 系统评价/Meta：`meta-analysis` / `(systematic review OR meta-analysis)` / `randomized controlled trial`（自由词）
  - 年份：`2019:2026[dp]`（vs Europe PMC `PUB_YEAR:[2019 TO 2026]`）
- `_ncbi_strict_query(topic, year_from, year_to, picos)`：严格口径，用**出版类型字段过滤** `(systematic review[pt] OR meta-analysis[pt])`——比 Europe PMC 的 `PUB_TYPE` 更精确，能剔除「正文提到系统评价但本身不是」的文献。
- `_ncbi_probe(topic, layer, year_from, year_to, max_results, topic_en, picos)`：单层探测。`esearch.fcgi` 取 `count` + `idlist`，`sleep(0.4)` 后 `esummary.fcgi` 取标题；pubmed 层另做一次严格口径 esearch。返回 `{layer, query, hit_count, strict_hit_count, strict_query, works, error}`。
- `dedup_probe` 在原有 Europe PMC 两层之后追加 `ncbi_cochrane` / `ncbi_pubmed`，层间 `time.sleep(0.4)` 遵守限流；返回 `layers` 从 2 个扩到 4 个。
- `cjk_untranslated` 分支同步补 `ncbi_cochrane` / `ncbi_pubmed` 的 `_blocked`，避免前端读到 `undefined`。
- `summary` 追加对照行：`NCBI (parallel source): Cochrane %s / PubMed loose %s (strict %s)`——**同时给宽松与严格两个数**，因为 PubMed 自由词命中（loose）会把「RCT 里顺带提到 meta-analysis」算进来，严格 pt 口径才是真正可纳入的 SR/MA 数量。

**前端（`workbench/app.js`）**：结果区在 Cochrane 行后、严格口径行后各加一行「└ 备用源 NCBI · …」，用 `_ncbiText()` 统一处理三态（有 hit_count → `N 篇`；`untranslated` → 「需英文检索词」；error → 「暂不可达」）；严格口径行带 tooltip 说明宽松/严格差异。

**效果与验证**：
- API 直测（topic = PD-1 vs chemo NSCLC）：Europe PMC `Cochrane 80 / PubMed 宽松 11352 / PubMed 严格 1107`；NCBI `Cochrane 3 / PubMed 宽松 153 / PubMed 严格 126`。两条链路均返回，互为对照——Europe PMC 的 PubMed 宽松 11352 明显偏大（含大量非 SR 命中），NCBI 严格 126 更接近真实可纳入量。
- UI 实测（Playwright）：结果区两行 NCBI 正常渲染（`└ 备用源 NCBI · Cochrane 期刊过滤` 3 篇、`└ 备用源 NCBI · 系统评价/Meta（pt 过滤）` 126），Europe PMC 503 时该行仍给出可读数字。
- 注意：NCBI 无 key 时 3 req/s，两层共 4 次请求（esearch/esummary + 严格 esearch），层间必须 sleep，否则会 429。

**日志文案修正**：用户指出「✓ 速览完成（临床价值复用缓存，秒回）」的**「秒回」表述不合适**——缓存只跳过 LLM 临床价值评估，检索探针（Europe PMC + NCBI 两层、含退避重试）仍耗时。已删除两处「秒回」：
- `log(picos ? "▶ 选题可行性速览：重新评估中…（临床价值若已评估过将秒回）" : "▶ 选题可行性速览：查询中…")` → 去掉括号说明。
- `log(_hit === true ? "✓ 速览完成（临床价值复用缓存，秒回）" : ...)` → `✓ 速览完成（临床价值复用缓存）`。

**2026-12-10 二次修正（用户反馈「重新评估中」造成错觉）**：
- 原启动日志以 `picos` 非空判「重新评估」，但翻译确认页首次进来必带 PICOS → 首次评估被误标；且 quick/full 共用「速览」字样。现在按「分支 × 入口」四象限输出：首次快速简评写「▶ 快速简评：检索中…」，深入评估写「▶ 深入评估：正在生成完整选题报告…」，只有结果区重评入口写「按确认口径重新评估中…」。
- 「复用缓存」只覆盖临床价值评分一步——探针命中数仍逐次核对。完成日志改为「✓ 快速简评完成（命中数已重新核对；仅临床价值评分复用缓存）」。深入评估若复用本次快评探针，追加一行「ℹ 本次检索与评分沿用刚才的快速简评，仅生成报告」。
- 缓存本身加固：key 纳入 `topic_en` 与模型来源、升 `ck-v3` 使旧缓存失效、30 天 TTL + 500 条上限（见 `adapters/block_a.py`）。

**遗留**：Europe PMC 若恢复，双源并列仍保留（多一层交叉验证）；NCBI 层的 `strict_hit_count` 与 Europe PMC 的 `hit_count` 口径不同（前者 pt 过滤、后者 PUB_TYPE），**数字不可直接相减**，只作量级对照。

### 2.10 探针告警文案与按钮名修正

> ⚠️ **本条的双源主次已被 §2.15 取代（2026-12-10 裁定 A：NCBI 主口径）。**
> 本节代码片段里 `probeFallback`（仅 EPMC 挂 → 改用 NCBI 备用源）的语义**已反转**：
> 现行实现是 `probeFallback` = 仅 NCBI 挂、EPMC 可作交叉校验；`probeDown` = 两源皆挂。
> 按钮名「↻ 重新评估」的结论仍然有效。

**问题**：用户指出告警里「点『↻ 重试选题速览』可重查」的**按钮名不对**——页面上该按钮实际叫「↻ 重新评估」（`reassess()`），全文从未出现「重试选题速览」。

**顺带修正告警语义**（双源并列的直接后果）：`probeErr = co.error || pm.error` 只看 Europe PMC 两层。加了 NCBI 备用源后，Europe PMC 503 而 NCBI 正常时，原提示仍报「检索探针未返回结果」——但结果区 NCBI 那两行**已经有数字了**，文案与实际不符，且用户不知道该看哪里。

**实现**（`workbench/app.js`）：
```js
const probeErr = co.error || pm.error;
const ncbiOk = (nco.hit_count != null) || (npm.hit_count != null) ||
               (npm.strict_hit_count != null);
const probeDown = !!probeErr && !ncbiOk;      // 两源都挂
const probeFallback = !!probeErr && ncbiOk;   // 仅 Europe PMC 挂
```
- `probeFallback` → 「⚠ Europe PMC 暂不可用（…），已改用 NCBI 备用源给出 Cochrane / PubMed 命中数；如需 Europe PMC 口径，可点『↻ 重新评估』重查。」
- `probeDown` → 「⚠ 检索探针未返回结果（…）。Europe PMC 与 NCBI 均暂不可达，点『↻ 重新评估』可重查…」
- 两处引用的按钮名统一为实际文案「↻ 重新评估」。

**验证**：Playwright `page.route("**/api/topic_help")` mock 三场景（脚本 `_verify_probe_warn.py`，基线 `_real_resp.json`）：

| 场景 | 期望 | 结果 |
|---|---|---|
| A. Europe PMC 挂 / NCBI 通 | 出现「已改用 NCBI 备用源」，**不**出现「均暂不可达」 | PASS |
| B. 两源都挂 | 出现「均暂不可达」+「↻ 重新评估」（与实际按钮一致） | PASS |
| C. 全部正常（回归） | 无任何探针告警 | PASS |

三场景全文均无「重试选题速览」。

**附带核查**：把所有「点「…」」引用与实际按钮文案做了全量比对，其余引用均一致（「启动流程」「跳过（用原文）」「开始选题评估」「✓ 确认 PICOS 并重新评估」「批准 / 放行」「✓ 完成下载」等，带 ✓/emoji 前缀的为装饰性省略，可接受）。

### 2.11 检索口径修复：Europe PMC 拆词过召回 + 改以 NCBI 为主口径

> ⚠️ **HISTORICAL / SUPERSEDED (2026-12-16)**: 「去连字符」方案同日已废弃，根因改为 AND 拆词（§2.12），主口径见 §2.15。

> ⚠️ **本节的「去连字符」方案已于同日被真值覆盖率验证废弃**（123 篇真值文献命中 0 篇），改「连字符词加引号」；根因也更正为 **AND 拆词**（非 OR）。详见 §2.12。

**问题（用户提问）**：「Cochrane、PubMed 严格在两个数据源上的检索结果数量相差很大，究竟哪一个为准？」

**实测诊断**：

| 检索式 | Europe PMC | NCBI PubMed | 比值 |
|---|---|---|---|
| 长句原样（无限定） | **66608** | **2202** | 30.2 |
| 去停用词 + 去连字符 + AND | **531** | 524 | **1.0** |
| 长句加引号 | 1 | — | — |
| 核心词组引号 AND | 7670 | 443 | 17.3 |

**根因（两层）**：
1. **OR 拆词**：Europe PMC 把英文长句按空格拆成单词做 **OR** 检索，`cancer` 一个词就命中所有癌症文献（66608）。PubMed 有 **Automatic Term Mapping（ATM）**，会把词组映射成 MeSH 术语与短语，精确得多。
2. **连字符当词边界**：`non-small` → 6194427（拆成 `non` OR `small`）、`PD-1` → 783744（拆成 `PD` OR `1`）。长句里的连字符会让整个 AND 查询退回 OR 结果（实测 66608 = 长句原样，AND 完全失效）。

**抽样验证**：Europe PMC 的 61 篇 Cochrane 命中里混入肾癌、卵巢癌、霍奇金淋巴瘤、黑色素瘤、电子烟戒烟等；NCBI 的 2 篇均精准（NSCLC 免疫治疗 Cochrane 综述）。

**结论：以 NCBI（PubMed 官方）为准**。理由：① 出版类型由 NLM 标引员**人工标注**，Europe PMC 的 `PUB_TYPE` 部分来自自动抽取；② PubMed 有 ATM；③ 实测 `SRC:MED` 过滤后 1276→1271，Europe PMC 在医学领域**独有覆盖极小**。

**实现**：

1. `literature_probe._epmc_term(text)`：去括号/标点 → 去停用词 → **去连字符**（`PD-1` → `PD1`）→ AND 连接。三处统一走它：`_build_query`（宽松层）、严格口径（`PUB_TYPE` 分支）、`to_search_query`（RCT 层）。
2. **NCBI 侧不做此转换**——PubMed ATM 已精确映射（同主题 2202 命中，抽样均为 NSCLC 免疫治疗相关）。
3. **评分口径同步切换**：`topic_assess._extract_dedup_counts()` 改为 **NCBI 优先、Europe PMC 兜底**。此前评分用 Europe PMC 数字，与前端展示的主次不一致。
   > ⚠️ **本节为历史记录；2026-11-19 用户裁定已回滚主口径为 Europe PMC**（见 §2.13）。以 §2.13 为准。
4. **前端标注主次**：面板顶部说明 + 行标签改为「（Europe PMC · 对照）」「└ 主口径 NCBI · …」「└ Europe PMC 严格口径：…」，移除「备用源」字样。
5. `summary` 改为 NCBI 在前：`NCBI PubMed (primary): Cochrane 3 / PubMed SR-MA 126 (loose 153); Europe PMC (cross-check): …`。

**效果**（PD-1 vs 化疗晚期 NSCLC，带 PICOS）：

| 层 | 修复前 | 修复后 |
|---|---|---|
| Europe PMC Cochrane | 80 | **8** |
| Europe PMC PubMed 宽松 | 11352 | **98** |
| Europe PMC PubMed 严格 | 1107 | **14** |
| NCBI Cochrane（主口径） | 3 | 3 |
| NCBI PubMed 严格（主口径） | 126 | 126 |

**验证**：API 直测 + UI 实测（说明、行标签、无旧文案四项 PASS）+ 单元测试 `_extract_dedup_counts` 的 NCBI 优先与 Europe PMC 兜底 + 既有回归全通过。

**已知限制**：Europe PMC 去连字符后**偏保守**（严格 14 vs NCBI 126，因 `PD1`/`nonsmall` 可能匹配不到 `PD-1`/`non-small`）。后续可考虑对含连字符词同时匹配两种形式：`("PD-1" OR "PD1")`。

**诊断脚本**（工作区）：`_diag_source_gap.py`（两源差异拆解）、`_diag_samples.py`（命中样本对比）、`_diag_bool.py`（布尔运算/连字符行为）、`_diag_query_reform.py`（检索式改法对照）、`_diag_fix.py`（最终方案对照）、`_verify_fix.py`（API 验证）、`_verify_ui_fix.py`（UI 验证）。

---

### 2.12 检索口径二次修复：废弃「去连字符」，改「连字符词加引号」

**触发**：用户问「两边还是有差异，可以进一步确认一下有无改进空间？」

**真值覆盖率验证（决定性）**：以 NCBI 严格命中而 Europe PMC 漏掉的 **123 篇文献**为真值集，测各方案覆盖率：

| 方案 | 严格 hitCount | 覆盖 123 篇 | 宽松 hitCount |
|---|---|---|---|
| V1 去连字符（§2.11 方案） | 14 | **0** ❌ | 98 |
| **P1 连字符词加引号（当前）** | 755 | **84（67%）** ✅ | 5921 |
| P3 长句原样 | 923 | 85 | 8931 |
| NCBI（主口径） | 126 | 126 | 153 |

- Europe PMC 独有 10 篇 = 边缘文献（肝癌、鼻咽癌、文献计量学、protocol），NCBI 不认合理。
- NCBI 独有 123 篇 = 高度相关 NSCLC PD-1 SR/MA，Europe PMC 全漏。
- **Europe PMC 收录率 123/123 = 100%**，差异 100% 来自检索式。

**根因更正**：Europe PMC 并非 OR 拆词，而是 **AND 拆词**：

| 检索式 | 命中 | 说明 |
|---|---|---|
| `PD-1` | 783748 | = `PD AND 1`（完全相等） |
| `non-small` | 6194457 | = `non AND small`（完全相等） |
| `systematic review` | 1894132 | = `systematic AND review` |
| `"non-small"` | 311379 | 引号短语约束，降 20 倍 |
| `"PD-1"` | 196550 | 原样 783748，降 4 倍 |

即索引存 `PD` + `1` 两个词而非 `PD1`，故 `PD1` 匹配不到 `PD-1`；去连字符后召回归零。

**实现**：`_epmc_term()` 改为「去停用词 + **含连字符的词加引号** + AND」；`_build_query` 宽松自由词同步加引号（`("systematic review" OR "meta-analysis")`）；严格口径 `PUB_TYPE` 已是引号；NCBI 侧保持长句（ATM 精确映射）。

**验证**：
- `_verify_p1.py` 16 项 PASS（单元行为 8 + 端到端 + 覆盖率回归 2）
- UI 实测 8 项 PASS（含新说明、无「去连字符」旧文案、EPMC 严格 > 100）
- `test_topic_translate.py` 15 passed（顺手修复 mock 未接受 `picos` 的既有问题）

**已知限制**：
- Europe PMC 宽松口径（5921）vs NCBI（153）差 39 倍，为数据库机制差异（无 ATM + AND 拆词），引号仅收窄 5%，无法通过检索式消除，只作对照。
- Cochrane 层加 `SRC:MED` 可从 27 降至 19（NCBI 为 3），留待后续。

**诊断脚本**：`_diag_gap2.py`、`_diag_hyphen.py`、`_diag_titles.py`、`_diag_recover.py`、`_diag_cover2.py`、`_diag_final.py`、`_diag_quality.py`、`_diag_loose.py`。

---

### 2.13 主口径裁定回滚：Europe PMC 为主（2026-11-19，用户裁定，P1/C4）

> ⚠️ **HISTORICAL / SUPERSEDED (2026-12-16)**: 已被 §2.15 取代，主口径现为 NCBI；本节只作历史说明，**不要按此实施**。

> ⚠️ **本条已被 §2.15（2026-12-10）取代**：主口径已改回 **NCBI**。保留本条是为了说明「为什么曾经定 EPMC」以及当时要解决的问题，**不要按本条实施**。

**问题**：全技能存在两套主口径——`topic-selection.md:95` 写「同类 SR/MA 严格口径首选 Europe PMC，EPMC 拿不到才回退 NCBI」，而 §2.11 历史条目与本文件旧版写「NCBI 优先」；代码内 `_extract_dedup_counts`（曾 NCBI 优先）与 `_novelty_counts`（EPMC 严格优先）取值顺序相反，前端一行标「主口径 NCBI」、饱和度柱又用 EPMC。同一主题「主口径」标签与判定数字不同源。

**用户裁定**：统一 **Europe PMC `PUB_TYPE` 为主口径，NCBI 为对照/兜底**。理由：与 `judge_gap()` 严格口径判定源（`_novelty_counts` 的 EPMC 严格优先）一致，避免判定与展示分裂；Europe PMC 连字符词已改「加引号」（§2.12），不再做 OR 拆词。

**落地改动（2026-11-19）**：
- `adapters/topic_assess.py::_extract_dedup_counts` → EPMC Cochrane/PubMed 严格数优先，NCBI 仅在 EPMC 缺数时兜底。
- `_novelty_counts` / `_broad_platform` 本就 EPMC 严格优先，无需改。
- 前端 `workbench/app.js` 主口径标签：EPMC 为主、NCBI 为对照。
- §2.11 第 3–5 条为历史记录，已被本裁定覆盖，不再作为现行口径。

**历史对照**：§2.11 的「NCBI 优先」曾基于「EPMC 对长句 OR 拆词、66608 vs 2202」的实测；§2.12 已证实根因是 AND 拆词（连字符）并通过加引号修复，该顾虑的前提已消除。

---

### 2.14 检索式字段限定的正确写法（2026-12-10 真值集实测，**改检索式前必读**）

**背景**：DHA 主题曾出现 EPMC 严格 41 篇 vs NCBI 17 篇，怀疑「NCBI 偏少」。追查发现**反了**——EPMC 41 篇里 26 篇（63%）的标题摘要根本不含目标词，是假阳性。

**方法**：取 40 篇候选（PubMed 原文判定标题/摘要是否真含目标词作真值，20 真 / 19 假），对每种写法统计命中/真阳/假阳。

| 写法 | 命中 | 真阳 | 假阳 | 精确率 |
|---|---|---|---|---|
| `(TITLE:x OR ABSTRACT:x OR KEYWORDS:x)` 三字段 OR（旧写法） | 26 | 20 | **2** | 77% |
| `(TITLE:x OR ABSTRACT:x)` 去掉 KEYWORDS | 21 | 20 | 0 | 95% |
| **`TITLE_ABS:x`（EPMC 原生合并字段）** | 21–24 | 20 | **0** | **83–95%** |
| `(TITLE:fish…) AND (TITLE:oil…)` 逐词 AND | 5 | 3 | 1 | 60% |
| `KEYWORDS:"fish oil"` 单独 | 1 | 0 | **1** | **0%** |
| `KEYWORDS:DHA` 单独 | 0 | 0 | 0 | —（20 篇真值一篇没命中） |

**根因：`KEYWORDS:` 分支会污染 OR 组**，且分两种情况（2026-12-10 二次实测定性）：

| 情况 | 实测 | 机制 |
|---|---|---|
| **单字词** `KEYWORDS:DHA` | 全局 **0**（记录 keywordList 明明含该词也查不到） | 该字段对单字词不建索引 → 分支恒空，加到 OR 组里**无害但也无用**（两字段 25620 = 三字段 25620） |
| **多词短语** `KEYWORDS:"fish oil"` | 单独 1832；但 `(TITLE:"fish oil" OR ABSTRACT:"fish oil" OR KEYWORDS:"fish oil")` = **38881** | **整组退化为全文匹配**——38881 与全文 `"fish oil"` 的命中数**精确相等**，而两字段 OR 只有 14406（2.7 倍假阳） |

铁证（同一记录 PMID 42707747，标题/摘要/关键词均不含 fish oil、全文含）：

```
EXT_ID:42707747 AND "fish oil"                      = 1   ← 全文
EXT_ID:42707747 AND TITLE_ABS:"fish oil"            = 0   ← 正确字段限定
EXT_ID:42707747 AND KEYWORDS:"fish oil"             = 1   ← 与全文一致，越界
```

**结论**：不是「字段不存在」（`resultType=core` 能取到 keywordList，含作者关键词与物质同义词），而是**该字段的检索索引不可靠**——单字不索引、短语越界。任何写法都不要把 `KEYWORDS:` 放进 OR 组。

引号本身无问题：`(TITLE:"fish oil" OR ABSTRACT:"fish oil")` = 14406 与 `TITLE_ABS:"fish oil"` = 14406 **完全相等**，说明单字段里的短语是正常限定的。12-09 曾把「精确率 25%」误判成「引号让字段限定退化为全文」，方向错了——真正触发退化的是 OR 组里的 KEYWORDS 短语分支。

**正确写法（现行实现）**：

| 源 | 标题+摘要限定写法 | 说明 |
|---|---|---|
| Europe PMC | `TITLE_ABS:<term>` / `TITLE_ABS:"multi word"` | 原生合并字段，假阳 0；**不要用 `KEYWORDS:`** |
| PubMed / NCBI | `[tiab]` | **不要用 `[ot]`**——它装的是 MeSH Entry Terms（不是作者关键词），会把只有 MeSH 标引的文献算进来，口径比 EPMC 宽得多 |
| OpenAlex | `filter=title_and_abstract.search:` | ct-literature 现有 `fetch()` 用的是全文 `search=`，无字段限定，口径更宽，不可替代 EPMC 严格口径 |

**NCBI 侧 `[ot]` 的实测代价**（2026-12-10 三主题对比）：

| 主题 | EPMC `TITLE_ABS` | NCBI `[ti]+[ab]+[ot]` | NCBI `[tiab]` |
|---|---|---|---|
| DHA/抑郁 | 15 | 17 | **16** |
| SGLT2/心衰 | 444 | 517 | **467** |
| PD-1/NSCLC | 61 | **190** | **76** |

PD-1 主题 `[ot]` 单独贡献 114 篇（60%）：`neoplasms[ot]` 16.7 万 vs `neoplasms[tiab]` 28 万——MeSH 词大量落在 `[ot]`。改 `[tiab]` 后两源交集率 78–94%，剩余差异是 PubMed 更新更快（NCBI 独有 17 篇经原文抽查均为真文献，EPMC 漏标 PUB_TYPE）。

**落地**：`literature_probe._epmc_field_scope` / `_epmc_phrase_scope` 已改为 `TITLE_ABS:`；NCBI 侧同步由 `[ti]+[ab]+[ot]` 改为 `[tiab]`（见上表，`[ot]` 是 MeSH 词表，口径过宽）。修复后 DHA 主题 EPMC 严格 15 篇、NCBI 16 篇（改 `[tiab]` 后），两源同为「标题+摘要」口径。

---

### 2.15 主口径最终定为 NCBI（2026-12-10，用户裁定 A，**现行口径**）

**背景**：用户要求「一个前后检验标准始终一致的选题评估报告，而不是因为检索源导致质量反复波动」。§2.13 定 EPMC 主口径后，为抗抖动又在 `_novelty_counts` 里改成 `max(EPMC, NCBI)`，但实测 NCBI 恒 ≥ EPMC——**max 实际恒等于 NCBI，数字早已来自 NCBI，名义却写 EPMC**。

**七主题同口径实测**（2021–2026，SR/MA 出版类型）：

| 主题 | Europe PMC | NCBI `[tiab]` | 差 |
|---|---|---|---|
| DHA/抑郁 | 15 | **16** | +1 |
| SGLT2/心衰 | 444 | **467** | +23 |
| PD-1/NSCLC | 61 | **76** | +15 |
| 维生素D/骨质疏松 | 37 | **43** | +6 |
| 益生菌/腹泻 | 7 | **8** | +1 |
| 针灸/疼痛 | 87 | **95** | +8 |
| 他汀/卒中 | 7 | **7** | 0 |

**7/7 主题 NCBI ≥ EPMC，0 例反向**。抽查 NCBI 多出的文献均为真文献（EPMC 漏标 PUB_TYPE）。

**稳定性实测**（同一检索式连续 8 次）：

| 源 | 成功率 | 延迟 P50 | 最坏 | 命中数漂移 |
|---|---|---|---|---|
| Europe PMC | 8/8 | **5.9s** | 13.1s | 无 |
| NCBI | 8/8 | **0.9s** | 2.2s | 无 |

**语法可靠性**：EPMC 两个月内踩两个解析器坑（`KEYWORDS:` 短语让整个 OR 组退化为全文匹配，§2.14）；NCBI 是标准 Boolean + 字段标签，未踩坑。

**Cochrane 层两源实测完全一致**（DHA/SGLT2/针灸/维D = 1/3/1/5），切换不影响该层数值。

**裁定 A（用户 2026-12-10）**：NCBI 为唯一主口径，Europe PMC 降为交叉校验。

| 项 | 现行为 |
|---|---|
| 主口径 | **NCBI**：`[tiab]`（标题+摘要）+ `[pt]`（NLM 人工标引的 SR/MA） |
| Europe PMC 角色 | 交叉校验 + 宽松层展示（`("systematic review" OR "meta-analysis")` 全文出现），**不参与评分** |
| `broad_n` 取数 | 直接取 NCBI 严格数（不再 `max`），NCBI 缺失才回退 EPMC 严格数 |
| 全年份 SR 分母 | 同步改为 NCBI（`_alltime_sr_probe`），保证分子分母同源 |
| `primary_source` | `"ncbi"`；NCBI 缺失时才 `"europepmc"` |
| EPMC 熔断 | 不再影响评分取数，只影响交叉校验展示 |
| 缓存指纹 | `dedup-v6` / `rct-v8` / `alltime-sr-v5`（旧口径全部失效） |

**落地清单**：
- `literature_probe.dedup_probe`：summary 主口径行改 `NCBI PubMed (primary)`，EPMC 改 `(cross-check)`；`primary_source` 判定反转；`_degraded` 改为「主口径非 ncbi」。
- `scoring_engine._extract_dedup_counts` / `_novelty_counts`：NCBI 优先，去掉 `max`。
- `scoring_engine._broad_platform`：`gap.broad_source` 取数顺序反转为 NCBI 严格 → EPMC 严格（交叉校验）→ EPMC 宽口径回退。
- `scoring_engine._score_novelty` 锚点拆分标签：原恒写「Europe PMC 参考拆分」，切主口径后会让人把 NCBI 的数当 EPMC 的数——改为按实际源动态输出：同源时「NCBI 拆分 x + y」/「Europe PMC 拆分 x + y」，异源时「NCBI Cochrane x + Europe PMC 宽口径 y」。
- `topic_assess._extract_dedup_counts`：NCBI 优先。
- `literature_probe._alltime_sr_probe`：源改 NCBI。
- 测试 `test_topic_assessment_p0p1::test_ncbi_primary` 断言反转；`test_gap_caliber_table::test_sr_label_shows_real_platform_not_internal_syntax` 补 `broad_source` 取值断言（原 case 期望值是死代码）。

**用户可见文案去 EPMC 化**（避免「名义 EPMC、数字 NCBI」的误导）：
- `_score_novelty` 的两条 unverified 文案：原写「…与 Europe PMC 均未取到命中数」，改为「…与同类 SR/MA 层均未取到命中数」——终端用户不需要知道底层用了哪个库，写死库名反而在主口径切换后失真。
- `workbench/app.js` 选题评估面板：Cochrane 行标「NCBI（主口径）」、PubMed 行标「NCBI `[pt]`（主口径）」、Europe PMC 行标「交叉校验」、宽松层标「仅展示，不参与评分」。
- `workbench/app.js` **ct-literature 检索源选择器**里的「Europe PMC…是默认检索主源」**保持不动**——那是 ct-literature 管线的检索源默认值（OpenAlex + EPMC 为默认 lane，NCBI 为 off-by-default 兜底），与 Meta 选题评估的判定口径是两回事，改了反而错。

**边界**：`references/topic-selection.md` 的「Absolute fallback → `dedup_probe` 内置 `http_fetch` 层（纯 stdlib）」仍然成立——这是两源全挂时的末位兜底，不绑定单一源，也不是主口径。

### 2.16 云端后端增量包（裁定 A 真正生效的唯一路径，2026-12-10）

**关键事实**：网页端六维评分走**云端 ct-meta 后端**（`skill=ct-meta, op=analyze, body.action=topic_scoring`），
`topic_assess._call_cloud_topic_scoring` 只发请求。`adapters/coze/src/graphs/nodes/scoring_engine.py`
是这份引擎的**开发态副本**，只在 `META_SCORING_LOCAL_DEV=1` 时被 `_load_cloud_engine()` 加载。

**所以：只改本地副本，网页端 `gap.broad_source` 仍会显示 `Europe PMC`、锚点仍写「Europe PMC 参考拆分」**
——命中数已是 NCBI、文案还写 EPMC，正是用户要消灭的那种自相矛盾。

**增量包**：`~/.workbuddy/skills/ct-base/developinfo/ct-py-backend增量包_topic_scoring主口径A_20261210/`

| 文件 | 动作 |
|---|---|
| `src/handlers/_topic_scoring_engine.py` | **整份替换**（1919 行，逐字复制自 `scoring_engine.py`） |
| `checksums.sha256` | 校验（`813f2e92…`） |
| `README_部署说明.md` | 备份 → 覆盖 → **必须重启进程** → 校验 → 冒烟 |

`topic_scoring.py` / `dialect_meta.py` / registry **不动**（2026-12-09 那个包已装好）。
部署后同一请求的判据变化：

| 字段 | 旧引擎 | 新引擎 |
|---|---|---|
| `gap.broad_n`（SGLT2-CKD 样例） | 451（EPMC 4+447） | **498**（NCBI 3+495） |
| `gap.broad_source` | `Europe PMC` | **`NCBI PubMed`** |
| `gap.summary` | 「Europe PMC 参考拆分 4 + 447」 | 「**NCBI 拆分 3 + 495**」 |

**本地开发态验证**：`META_SCORING_LOCAL_DEV=1` 启动工作台即可看到新口径，
377 条离线测试覆盖（`tests/test_topic_anchor_caliber.py` 等），无需部署后端。
⚠️ 该开关只在开发态用；发布包不含 `adapters/coze/`，用户侧天然失效（IP 保护，勿改）。

**对历史报告的影响**：切换后同一主题数字整体上移（DHA 15→16、SGLT2 444→467、PD-1 61→76）。2026-12-10 之前的选题评估报告按「口径 v1（EPMC 名义）」标注，之后为「口径 v2（NCBI 主）」，两者不可直接比较，需按新口径重跑。
