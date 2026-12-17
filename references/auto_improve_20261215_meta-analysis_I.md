# 自动改进资产：meta-analysis :: I

- 生成日期：2026-12-15
- 优先级：P1
- 来源通道：竞品扫描
- 状态：local_asset（已落盘的本地资产，未发布）
- 技能发布状态：已发布（本执行器只写本地资产，不触碰发布资产）
- 框架影响判定：compatible
- 判定理由：无破坏性信号，明确为增量/改进(引入/新增) → 与原框架无冲突，直接实施

## 建议内容

参考 meta-analysis / multilevel-models 分析模块 (AlterLab-IEU/AlterLab-Academic-Skills) 的 239 技能学术库中的 Social-Science Workflow 线：meta-analysis 与 missing-data 等 11 个分析模块 + 5 道效度门（设计/测量/抽样/反身性/推断）+ 每技能可执行 eval 与确定性引文校验 实现；参考 meta-analysis / multilevel-models 分析模块 (AlterLab-IEU/AlterLab-Academic-Skills) 的 其『阶段门+分析模块』组织方式可作 meta-analysis 流程编排参考 实现；可考虑新增 Python 模块或 API 封装

## 来源与溯源

meta-analysis / multilevel-models 分析模块 (AlterLab-IEU/AlterLab-Academic-Skills) https://github.com/AlterLab-IEU/AlterLab-Academic-Skills

## 具体落点与验证

- 落点理由：具体落点可静态验证 → 自动生成结构化参考资产
- 静态验证：本文件 UTF-8 可读、章节齐备、路径落在技能 references/ 或 scripts/。
- 禁止自动执行：联网、外部凭据、修改 SKILL.md / 版本文件 / 发布资产。
- 发布状态：本文件仅为本地资产，任何发布需另行人工确认。

## 风险与兼容

低（仅作参考，不照抄）
