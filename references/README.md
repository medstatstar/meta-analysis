# references/ · 目录说明

本目录有两类文件，**性质不同、发布去向也不同**：

| 类型 | 数量 | 用途 | 进站点载荷（publish/） |
|---|---|---|---|
| `*.md` 方法学文档 | 84 篇 | 给 AI Agent 读的选题口径、统计方法、报告模板、字段契约（`legacy` 探针已归档，不计入） | **否** |
| `*.json` 数据表（源码目录） | 2 个 | 源码内仍在维护的运行时数据 | **是** |
| `*.json` 数据表（ct-base 注入） | 3 个 | 由 ct-base 单一真源注入，仅存在于载荷 | **是** |

构建脚本 `workbench/publish-kit/build_publish.py` 的白名单 + ct-base 注入集共同决定
`publish/references/`：本 README + 5 个 JSON，共 6 个文件——这是**设计如此**，不是部署残缺。

## 为什么 md 不进载荷

站点载荷是**网页应用**（入口 `main.py` → `workbench/server.py`），
运行时零引用这些 md（已核验：无任何代码 `open()` 它们）。
同步进去只会让 8.2M 的部署包涨到 9.5M，没有功能收益。
需要完整文档请用 **meta-analysis 技能包**（本目录）或 SkillHub / ClawHub 技能发布包。

## 为什么 JSON 必须进载荷

载荷内运行时可用的数据表共 5 个：

| 文件 | 来源 | 运行时调用方 | 缺失后果 |
|---|---|---|---|
| `mesh_terms_mapping.json` | ct-base 注入（仅载荷） | `adapters/mesh_expand.py` | 检索词不做同义词扩展，命中数偏低 |
| `term_map.json` | ct-base 注入（仅载荷） | `scripts/generate_topic_report.py` | 术语中英映射缺失，报告用词退化 |
| `drug_name_map.json` | ct-base 注入（仅载荷） | `scripts/drug_name_resolver.py` | 药名规范化失效 |
| `cdisc_zh_terms.json` | 源码目录 | `scripts/i18n.py` | CDISC 中文术语翻译缺失 |
| `field_templates.json` | 源码目录 | `adapters/writing_advisor.py`（模块当前关闭，仍随包保留） | 写作模块如未来开放会缺模板 |

注入文件由 `ct-base/scripts/publish_inject.py` 从 ct-base 单一真源提供
（见技能根 `.ctbase_injected.json`），**必须随包**；源码目录已删除的三个 JSON
不应按旧记录补回，也不要据此判定部署残缺。

## 关于 SKILL.md 里那 23 处 `references/xxx.md` 引用

站点载荷顶层的 `SKILL.md` **保留**——它不是给人读的文档，而是**运行时依赖**：
`adapters/bug_report.py::_read_skill_meta()` 会 `open(SKILL.md)` 逐行解析
`name:` / `version:` 取技能版本号（用于错误报告信封）。

因此 SKILL.md 内部指向的 md 在载荷中不存在，属**预期**：
它是技能身份元数据的载体，不是可点击的文档索引。请勿据此判定部署包残缺。

## 维护规则

- 新增/修改源码目录的 2 个 JSON → 跑 `python workbench/publish-kit/build_publish.py`
  （白名单已含，会自动同步 + 哈希 + 自检），**不要手工 cp**。
- 新增 `references/*.md` → **不要**加进白名单，也不要手工同步到 publish。
- 校验：`diff -r references workbench/publish/references` 应只报 md 缺失 + 3 个注入 JSON 仅在载荷侧，其余 3 个文件全等。
