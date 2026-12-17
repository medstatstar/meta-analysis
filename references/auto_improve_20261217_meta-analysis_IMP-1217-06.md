# 自动改进资产：meta-analysis :: IMP-1217-06

- 生成日期：2026-12-17
- 优先级：P1
- 来源通道：情报建议
- 状态：local_asset（已落盘的本地资产，未发布）
- 技能发布状态：已发布（本执行器只写本地资产，不触碰发布资产）
- 框架影响判定：compatible
- 判定理由：无破坏性信号，明确为增量/改进(新增) → 与原框架无冲突，直接实施

## 建议内容

新增 references/ai_evidence_synthesis_requirements.md：①八项要求逐项自查——透明度、预规划、增益性（additionality）、可信性、伦理、问责、合规、评价；②六步实施——考虑是否使用 AI→在证据合成方案中规定 AI 用途→评价与批准→逐综述试点测试→实施监督→报告；③在 GIN 原则与 RAISE 框架下坚持人监督（human-supervised）与验证导向（validation-informed），AI 辅助检索/筛选/提取/偏倚评价不得替代人工终审与验证记录；④报告中写明 AI 工具、版本、用途与人工复核比例，并保留可追溯日志。

## 来源与溯源

DOI 10.1007/s00125-026-06912-1；Diabetologia 2026 EASD Guidelines Oversight Committee statement（PMID 43049862）

## 具体落点与验证

- 落点理由：具体落点可静态验证 → 自动生成结构化参考资产
- 静态验证：本文件 UTF-8 可读、章节齐备、路径落在技能 references/ 或 scripts/。
- 禁止自动执行：联网、外部凭据、修改 SKILL.md / 版本文件 / 发布资产。
- 发布状态：本文件仅为本地资产，任何发布需另行人工确认。
