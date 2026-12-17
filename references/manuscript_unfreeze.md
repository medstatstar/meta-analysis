> ⚠️ CLOSED / INTERNAL ONLY (2026-12-16): 论文撰写模块在对话态与网页均未开放。本文件是历史设计稿，不得作为用户可见能力或调用入口。

# Block C 解冻清单 / Manuscript Module Unfreeze Runbook

> **状态**：本地已具备解冻条件（2026-11-16），**未发布**。
> **一句话结论**：Block C **代码层已就绪**（`adapters/fullflow.py:653` 与 `workbench/server.py:2813` 均已调用 `block_c.run_block_c`）——2026-10-27 的「禁用」**只是 SKILL.md 的路由指令**，不是代码不可达。因此解冻 = **路由层改动**，无需改引擎。

## 1. 禁用与解冻的准确含义

| 项 | 2026-10-27 现状 | 解冻后 |
|---|---|---|
| 触发词 | 7 条写作触发词被移除 | 恢复（§2 清单） |
| SKILL.md §2.1 横幅 | ⛔ 明令不提供写作能力 | 删除横幅 |
| SKILL.md §2.3 | `~~Writing-advisor (④′)~~ → DISABLED` | 恢复为正常入口 |
| 代码 | `block_c` / `writing_advisor` 已接入 fullflow | **不变** |
| 工作台 | 已上线可用 | **不变**（本轮不动工作台） |

> 另：`上下文菜单 / 对话菜单 / 全流程菜单 / flow menu` 四条属 **CCM 菜单**（2026-09-27 单独禁用，见 §2.4），**不在**本解冻范围。

## 2. 恢复清单

### 2.1 触发词（7 条，逐字）

在 SKILL.md frontmatter `triggers:` 中恢复以下 7 条（中英混排，原样）：

```
  - "论文撰写"
  - "写稿"
  - "初稿"
  - "投稿建议"
  - "发表建议"
  - "writing advisor"
  - "manuscript"
```

> 依据：`git show 6b24244` 中被删除的触发词块（2026-10-27 提交）。

### 2.2 SKILL.md 正文

- **§2.1**：删除 `⛔ Manuscript/writing module DISABLED in conversation (2026-10-27, user-decided)` 整段横幅。
- **§2.3**：把 `~~Writing-advisor (④′)~~ → **DISABLED in conversation** (see §2.1 banner, 2026-10-27)` 改回 `Writing-advisor (④′) → references/publication_advisor_design.md`。

### 2.3 不做的事（红线）

- **不改** `workbench/publish/`、**不改**工作台前端、**不部署**、**不推仓库**（用户 2026-11-16 明确）。
- 若将来要连同工作台一起开放，另开任务并走 §16 发布检查。

### 2.4 易混淆：CCM 菜单四条不在本清单

`上下文菜单 / 对话菜单 / 全流程菜单 / flow menu` 是 CCM（Conversation Context Menu）的触发词，2026-09-27 已裁定 **CCM 对 agent 禁用**（§2.4）。解冻 Block C **不得**顺带恢复这四条。

## 3. 前置条件（本轮已修，解冻前必须确认）

| # | 缺口 | 修复 | 验证 |
|---|---|---|---|
| G1 | C3 参考列表回填是**死代码**（占位符文案恒不匹配） | 新增 `_swap_reference_list()` + 锚点 `<!--BC_REF_LIST-->` | `TestReferenceBackfill` 5 用例 |
| G2 | 仅 PMID 的文献被静默丢弃（原实现只取 DOI） | 参考提取改为 doi/pmid/title 三选一 | `test_pmid_only_reference_reaches_c3` |
| G3 | 叙述扩写 LLM 最坏 12 端点 × 120 s = 1440 s 无上限 | 新增三环境变量收敛 | 离线复现脚本 16/16 PASS |
| G6 | 章节清单缺「摘要」→ Abstract 恒报缺章 | `_SECTION_PAIRS` 增加 `("摘要","Abstract")` | 既有缺章用例 |

回归基线：`tests/test_block_c.py + tests/test_writing_advisor.py` → **96 passed**（2026-11-16，anaconda py3 + pytest 8.4.2）。

## 4. 解冻后的对话态路由

代码路径已存在，解冻后 agent 应按以下顺序执行：

1. **取上游**：Block C 输入 = B 阶段结果（`b_env`）+ `studies_list` + `references`；由 fullflow 会话透传（`_extract_c_grounding`）。
2. **文献接地优先级**：① 作者自备文献（Excel 清单 / PDF）→ ② 上游 A2 文献集 → ③ Europe PMC 兜底检索（仅当前两者皆空时）。
3. **跑 C1→C4**：`block_c.run_block_c(...)`，按 `human_decision` 在 C3/C4 处暂停等人工批准。
4. **红线**：C3 `reference_verification`、C4 `manuscript_approval` 为终闸；未过闸不得声称「可投稿」。

## 5. 回退步骤（如解冻后需撤回）

1. 从 `triggers:` 移除 §2.1 的 7 条。
2. 恢复 §2.1 横幅与 §2.3 划线句（原文见 §2.2）。
3. **不改代码**——`fullflow` 调用保留即可（禁用是路由层行为）。
4. 记录回退原因与日期。

## 6. 本轮本地更新记录（2026-11-16，未发布）

- 新增 `adapters/manuscript_quality.py`（claim drift 五类 / hedging 三级 / 证据分级 / 修订 tracker），来源与许可证核实见 `references/manuscript_quality.md`。
- `adapters/block_c.py`：修复 G1/G2/G3/G6；C2 暴露 claim drift；C4 新增 `revision_tracker` 与两项 QA。
- `adapters/tests/test_block_c.py`：新增 8 用例（`TestReferenceBackfill` 5 + `TestClaimDriftAndTracker` 3）。
- 新增本文档与 `references/manuscript_quality.md`。

> **未发布声明**：以上改动**仅在本地技能目录**，`workbench/publish/` 与线上工作台**均未变更**。
