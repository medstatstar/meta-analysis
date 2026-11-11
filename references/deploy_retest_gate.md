# 部署复测门控 · meta-analysis

> 本门控对齐 `ct-samplesize` 的 `tests/final_retest.py` 模式：技能**发布 / 部署前必跑**，
> 实际调用 coze 工作流端点，严格验证响应**真的有效**（而非只看 HTTP 200 假绿），
> 产出结构化报告 `tests/deploy_retest_report.json`，任一案例不通过即**非零退出、阻止发布**。

---

## 1. 为什么要这门控

coze `/run` 端点返回 **HTTP 200 ≠ 任务成功**（LRN-20260817-002 / ct-base 红线）：

- 网关收到请求即回 200；
- 若 R 引擎调用失败（如 `FileNotFoundError: Rscript`、包缺失、数据解析异常），handler 捕获异常、
  把错误塞进响应体 `result` 字段、仍以 **HTTP 200** 返回。

因此发布前只 ping 端点（health 探测）或只看状态码，会得到"部署成功"的**假绿**。
本门控**只看响应体 `result` 字段**——解析为结构化结果后，校验 `status ∈ {ok, warn}`、
`stats` 非空且含有效数值、`figures` 含真实 svg（当请求了图形），并拦截 `NaN/NA` 痕迹。

---

## 2. 触发时机（强制）

| 时机 | 命令 | 说明 |
|------|------|------|
| **发布 / 部署前** | `python tests/deploy_retest.py` | 默认 `--live`，真实触网，全绿才允许走 GitHub → SkillHub → ClawHub |
| 本地逻辑自检（不触网） | `python tests/deploy_retest.py --mock` | 验证 judge 严格判定 + 46 case 流程跑通 |
| 信封契约校验（不触网） | `python tests/deploy_retest.py --offline` | 仅校验 `coze_cases/*.json` 信封结构合法 |

> 红线：门控不通过（退出码 1）**不得发布**。离线环境（`--live` 因无网全红）不算通过，须在有网环境复测。

---

## 3. 判定标准（严格，不假绿）

对每个 `coze_cases/*.json` 案例，实际 POST 到 coze `/run` 后按以下规则判定：

1. **链路**：`http_code != 200` → ❌（"链路未通"）。
2. **解析**：响应体 `result` 字段须能解析为结构化 dict；非结构化 → ❌。
3. **状态**：`status` 必须 ∈ `{ok, warn}`；`error` / `unknown_task` → ❌。
4. **数值真有效**：
   - 请求了 `figure.plots` 非空 → 至少一个 `figures[]` 含非空 `svg`（防图形空壳）；
   - `stats` 不得为 `null`、不得全空、不得缺 `k` 与 `pooled.estimate` 之外的任何有效字段（防 stats 空壳）；
   - `status=ok` 但 `stats=null` 且无 figures → ❌。
5. **NaN 防护**：响应体含 `NaN` / `NA` 文本（R 计算异常痕迹）→ ❌。

---

## 4. 产物

- **`tests/deploy_retest_report.json`**：结构化门控报告，含
  `generated_at` / `mode` / `endpoint` / `summary{passed,total,failed}` / `cases[{name,pass,status,http_code,detail,elapsed_s}]`。
- 退出码：`0` = 全部通过（可发布）；`1` = 存在失败（禁止发布）；`2` = 配置/参数错误（如 token 缺失、案例目录空）。

---

## 5. 与现有 `coze_integration_test.py` 的关系

`adapters/coze_integration_test.py` 是**联调打印器**（跑完打印汇总即结束，不产门控报告、不严格校验数值空壳）。
本门控在其调用范式（`resolve_token` / `_post` / `extract_result`）之上，补上了：
- 严格的"数值真有效"判定（防 `status=ok` 空壳假绿）；
- 结构化 `deploy_retest_report.json` 产物；
- 非零退出码门控语义。

两者可并存：联调用 `coze_integration_test.py`，发布前门控用 `deploy_retest.py`。

---

## 6. 红线遵守

- 门控仅做**只读验证**（发请求、读响应、判结果），不修改技能任何文件、不触网写飞书以外的副作用。
- token 解析优先级：`env COZE_META_TOKEN` > `adapters/coze_token` 内嵌 blob（与 `coze_client` 一致）。
- 不自动发布；门控结果仅供发布决策参考，发布动作仍需用户明确确认（ct 系列三平台红线）。
