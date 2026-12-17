> ⚠️ CLOSED / INTERNAL ONLY (2026-12-16): 论文撰写模块在对话态与网页均未开放。本文件是历史设计稿，不得作为用户可见能力或调用入口。

# 发表建议引擎（Publication Advisor）设计备忘

> 状态：P2 备档（未实现，待后续排期）
> 创建：2026-09-13

## 目标

基于分析结果 + 领域，给出论文撰写和投稿的实用建议，包括：
- 论文结构模板（IMRaD 各段怎么写）
- 限制段要点
- 目标期刊推荐
- 审稿人可能问的问题（扩展版）
- 投稿前检查清单

## 输入

```python
{
    "stats": {...},          # coze 返回的 stats
    "task": "pairwise_meta",
    "params": {"sm": "OR"},
    "topic": "EGFR-TKI 一线治疗 NSCLC",  # 研究主题
    "field": "oncology",                  # 领域（从 topic 推断或用户指定）
    "grade": "Moderate",                  # GRADE 等级（来自 quality_advice）
    "interpretation": {...},              # 来自 interpretation.py
}
```

## 输出

```python
publication_advice = {
    "reporting_checklist": "PRISMA 2020: 需报告检索策略、筛选流程、偏倚风险评估、GRADE。",
    "strengths": ["多中心研究合并", "低异质性", "发表偏倚不显著"],
    "limitations": ["纳入研究数较少（k=5）", "高异质性未解释", "仅中文文献"],
    "discussion_template": "本研究发现 XX 与 YY 显著相关（OR=2.15, 95%CI 1.38-3.35）。然而，高异质性（I²=78%）提示...",
    "reviewer_likely_questions": [
        "是否评估了纳入研究的偏倚风险（Cochrane RoB 2.0 / NOS）？",
        "是否探索了异质性来源？",
        "是否考虑了发表偏倚对结果的影响？",
    ],
    "journal_fit": "建议投稿方向：流行病学 / 公共卫生 / 对应专科期刊（IF 2-5 档）。",
    "prisma_checklist": ["检索策略", "筛选流程", "偏倚风险评估", "GRADE"],
    "data_availability": "建议公开分析代码与数据。",
    "revision_tracker": {
        "items": [
            {"id": "C2-1", "source": "claim_drift", "comment": "摘要出现 prove 级动词",
             "action": "降级为 suggest 级表述", "status": "pending",
             "blocking": True, "location": "摘要 第2句"}
        ],
        "n_total": 1, "n_blocking": 1, "n_open": 1, "ready": False
    },
}
```

## 返修 tracker 结构（实现时参考 nature-response / Nature Review Studio）

> **来源**：本技能 `references/manuscript_quality.md` §4（家族统一真源）；
> **可复用实现**：`adapters/manuscript_quality.py` 的 `build_revision_tracker()` /
> `tracker_from_review_hits()`（2026-11-16 已内化，Block C 的 C4 在用）。
> **参考对象**：公开技能 `nature-response`（文章常称 *Nature Review Studio*）的返修纪律。

`publication_advisor` 实现时**不得另起一套 tracker**，直接复用上述实现与字段：

| 字段 | 说明 |
|---|---|
| `id` | 稳定编号（`C2-1` / `R1.1` / `E.1`） |
| `source` | 来源（`claim_drift` / `hedging` / 评审人编号 / persona） |
| `comment` | 问题描述（引原文片段，不评价人） |
| `action` | **可执行动作**（改什么 / 补什么 / 写到哪） |
| `status` | `pending` / `in_progress` / `done` / `wont_fix` |
| `blocking` | 是否阻塞提交；缺省由 `status` 推导（`pending` / `in_progress` 为阻塞） |
| `location` | 稿件位置（章节 / 图表 / 段落锚点） |

**四条纪律**（与 C4 一致）：

1. **按来源拆条**：不同评审人 / 不同检查层各自成条，互盲。
2. **状态可核验**：`wont_fix` 必须附理由；`pending` 不得长期悬挂。
3. **未闭环即阻塞**：`ready = (n_total > 0 and n_blocking == 0)`，不得声称可投稿。
4. **不指责**：只陈述事实与动作，意见分歧先承认关注点再给理由。

## 实现方案

### 文件：`adapters/publication_advisor.py`

```python
def advise_publication(stats, task, params, topic="", field=""):
    """基于分析结果生成发表建议。"""
    # 1. 调用 interpretation + quality_advice 获取基础解读
    # 2. 基于 field 选择领域模板（oncology / cardiology / psychology ...）
    # 3. 生成 discussion_template（填空式）
    # 4. 推荐期刊（基于 field + 研究类型 + IF 档位）
    # 5. 返回结构化建议
```

### 领域知识库：`references/field_templates.json`

```json
{
  "oncology": {
    "journal_tiers": [
      {"name": "Lancet Oncology", "if": 50, "tier": "top"},
      {"name": "JCO", "if": 40, "tier": "top"},
      {"name": "Annals of Oncology", "if": 30, "tier": "high"},
      {"name": "European Journal of Cancer", "if": 8, "tier": "mid"},
    ],
    "reporting_guideline": "PRISMA + CONSORT (RCT) / STROBE (观察性)",
    "common_limitations": ["仅英文文献", "未注册 protocol", "回顾性设计"]
  },
  "cardiology": { "..." : "..." }
}
```

## 依赖

- `interpretation.py`（P0 已就绪）
- `quality_advice.py`（P1 已就绪）
- `references/field_templates.json`（需新建，按领域积累）

## 测试策略

- 单测：各领域模板渲染、期刊推荐逻辑
- 集成：run_analysis 中可选启用（`advise=True`）

## 落地优先级

P2 — 待 P0+P1 稳定后（≥2 周无 P0/P1 bug）再启动。
