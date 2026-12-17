# PROSPERO Registration Field Mapping（PROSPERO 注册字段映射）

> Grounding: PROSPERO (NIHR) registration form fields (crd.york.ac.uk/prospero,
> standard registration page, 2026 revision). Map report sections → form
> fields so the 3-part / 15-section topic report feeds directly into registration.
> ⚠️ Field wording may vary slightly by registry revision — verify against the
> live form before submitting.
>
> 🔴 **排障必读**：本文件末尾「特别注意事项 · PROSPERO 自动检索反复故障」记录了
> 该接口历史上多次复发的根因、铁律与诊断步骤。遇到「暂不可用（上游接口异常）」
> 先读该节，不要直接改上游地址或重试。

## Purpose

If the verdict is recommend/proceed and the user intends to register, the
topic report must map 1:1 to the PROSPERO form, minimizing re-typing and
consistency errors.

## Field mapping table

| PROSPERO form field (section) | Source in topic report | Notes |
|---|---|---|
| Title | Report title | Must state "systematic review" / "meta-analysis" |
| Review question(s) | §11 PICO table (P + I + C + O) | Re-state as a single question sentence |
| Searches (sources + dates) | §11 search strategy | List DBs, dates, grey-lit sources |
| URL to search strategy | §11 (if archived) | Optional but recommended |
| Condition / population | §11 P (Population) | Map to MeSH/controlled vocab |
| Intervention(s) / exposure | §11 I (Intervention) | Enumerate agents; class → drug list |
| Comparator(s) / control | §11 C (Comparator) | Name explicitly (placebo/SOC/active) |
| Types of study to be included | §4 dedup + §13 compliance | RCT / observational; design filters |
| Context | §11 background | Clinical setting, line of therapy |
| Main outcome(s) | §12 outcomes + effect measures | List primary outcomes (pre-specify 1–2 primary) |
| Additional outcome(s) | §12 outcomes (secondary) | Optional |
| Data extraction | §12 sensitivity / §13 PRISMA #9 | Extraction form + pilot plan |
| Risk of bias (quality) assessment | §13 AMSTAR-2 #5 | RoB 2 / ROBINS-I / QUADAS-2 / NOS |
| Strategy for data synthesis | §12 subgroups + sensitivity | Heterogeneity threshold, model (FE/RE), NMA if applicable |
| Analysis of subgroups / subsets | §12 subgroups | Pre-specified ≥3 |
| Type and method of review | §11 meta type | Pairwise / NMA / IPD / DTA / single-group… |
| Anticipated or actual start date | §14 next actions | Registration date |
| Organisation (affiliation) | — | User provides |
| Named contact | — | User provides |
| Review team members | — | User provides |
| Funding sources | — | User provides |
| Conflicts of interest | — | User provides |
| Protocol / previous registration | §4 dedup | Prior protocol link if updating |

## Pre-submission checklist（注册前检查）

- [ ] Title contains "systematic review"
- [ ] Search strategy includes ≥2 databases + dates (AMSTAR-2 critical #2)
- [ ] Primary outcome(s) ≤2 and pre-specified
- [ ] Effect measure per outcome stated (R5 guard)
- [ ] Heterogeneity threshold + subgroup plan pre-set (#19/#9 guards)
- [ ] RoB tool chosen and named (#10 guard)
- [ ] Registration planned **before** data extraction (AMSTAR-2 critical #1)
- [ ] Dedup/increment statement attached (§4) — avoids "duplicate" rejection

## Output (JSON `prospero`)

```json
"prospero": {
  "ready": true,
  "missing": ["affiliation", "named contact", "team members", "funding"],
  "mapping_note": "All report sections map to PROSPERO fields; 4 user-provided fields pending"
}
```

---

## 🔴 特别注意事项 · PROSPERO 自动检索反复故障（必读）

> 本节记录「PROSPERO 自动检索 → 暂不可用（上游接口异常）·手动核查」这一报错
> **反复出现三四次**的完整根因。它不是 PROSPERO 上游故障，绝大多数情况是
> **执行层被错误路由**。改上游地址、换 token、反复重试都治标不治本。

### 1. 故障表现

工作台选题评估页的 PROSPERO 行显示「暂不可用（上游接口异常）」，点手动核查
能正常打开网站；同一检索式在 Coze 专用节点上能返回真实命中数（实测 PD-1
主题 149 条）。即：**上游是好的，本地执行路径是坏的**。

### 2. 反复故障时间线

| 时间 | 事件 | 根因 |
|---|---|---|
| 2026-11-18 之前 | 首次反复报错 | `prospero_probe` 在「ct-literature 按路径加载 → 本地 HTTP → SPA 兜底」之间降级；线上静态站点拿不到本地 ct-literature，回退读到服务端预装旧版 `fetch`（不认 `raw_query`）→ TypeError 被 UI 报成「上游接口异常」 |
| 2026-11-18 | 第一次收敛 | 取消全部本地/SPA 链路，只走 Coze 专用 `prospero` 节点；加 `tests/test_prospero_namespace.py` 5 项回归测试 |
| 2026-12-07 | V2 迁移引入新链路 | `ctsearch_client.coze_run()` 加「V2 优先通道」，只按 source 名单排除浏览器类 source，**漏了 `prospero`** → 又被接管 |
| 2026-12-08 | 错误的安全结论 | 巡检记录「V2 `_PURE_SOURCES` 含 prospero，支持无缺口」——只验证「后端认这个源」，**没验证返回契约含 `hit_count`** |
| 2026-12-10 | 再次复发并修复 | V2 只回当页题录（`total_count=50` 是分页截断），无 `hit_count` → `cnt=None` 崩在 `cnt > 0` → UI 又报「上游接口异常」；加硬门禁 + 契约校验 + 3 项防回归测试 |

### 3. 为什么会反复（结构性根因）

1. **「唯一执行路径」只是注释约定，不是代码强制。** 11-18 把契约写在
   `prospero_probe.py` 的注释里，12-07 迁移者没读到就开了新链路。
2. **回归测试打错了层。** 11-18 的测试把整个 `coze_run` stub 掉，只验证
   「调用方传对参数」，从不验证 `coze_run` 内部把请求发给谁。改内部路由
   时测试全绿，等于没有护栏。
3. **路由靠 source 名单，不靠契约。** 每新增/切换通道，名单就要重新维护一次；
   漏一个 source 就复发。而真正的约束是**返回字段契约**（必须有 `hit_count`）。
4. **错误分类被抹平。** 路由错配、契约缺失、上游真故障，UI 一律显示
   「上游接口异常」，导致每次都往错误方向排查。
5. **多副本漂移。** 同一份代码有技能源、publish 裸名、publish hash、独立站
   部署包四份；只改一份，不同入口行为不一致，下次在另一个入口又「复发」。

### 4. 两条铁律（改动前先念一遍）

- **铁律一 · 唯一执行路径**：`prospero_probe` 只走 Coze 专用 `prospero` 节点，
  禁止接任何「通用文献检索通道」（含 V2 `ct-literature/search`、本地 HTTP、
  SPA 兜底、ct-literature 按路径加载）。Coze 失败即 fail-closed，不伪装 0 命中。
- **铁律二 · 真实总数契约**：PROSPERO 判读依赖 `hit_count`（全部核心词 AND 的
  真实注册总数）。任何只回当页题录 / `total_count`（分页截断）的通道都不合格。
  **「后端支持 prospero 源」≠「返回契约满足探针」**——12-08 就栽在这句话上。

### 5. 代码里的三道防线（2026-12-10 加固后）

| 防线 | 位置 | 作用 |
|---|---|---|
| ① 硬门禁 | `ctsearch_client.py` 模块级 `_V2_REQUIRES_HITCOUNT = frozenset({"prospero"})` | 契约要求 `hit_count` 的 source 硬绕开 V2，**不受 `coze_run` 内 source 名单增删影响** |
| ② 声明式契约校验 | `coze_run(..., require_fields=("hit_count",))` | V2 返回缺必需字段时落到旧 Coze 路径自愈，不把错配当成功 |
| ③ 就地类型校验 + 错误分类 | `prospero_probe._coze_prospero_search()` / `probe()` | `hit_count` 非 int 立即返回 `contract:` 错误；note 明示「并非上游故障」，不再崩在 `cnt > 0` |

### 6. 诊断步骤（看到「上游接口异常」按顺序查）

1. **先看 `error` 前缀**：
   - `contract: ...` → 执行层路由 / 契约错配，**不是上游故障**，跳到第 3 步。
   - `coze: ...` → 真·Coze 调用失败，才考虑上游 / token / 网络。
2. **强制旧路径对照**：`META_LIT_V2=0` 跑一次 `prospero_probe.probe()`。
   旧路径通、默认路径挂 → 一定是 V2 通道误接管，不要动上游。
3. **查硬门禁还在不在**：
   `grep -n "_V2_REQUIRES_HITCOUNT" adapters/ctsearch_client.py`
   并确认 `prospero` 在集合内；再确认 `coze_run` 的 V2 分支判断里含
   `source not in _V2_REQUIRES_HITCOUNT`。
4. **查所有副本**：技能源 / publish 裸名 / publish hash / 独立站部署包四份
   `ctsearch_client.py` 与 `prospero_probe.py` 的哈希必须一致（部署包若另有
   版本差异须有明确记录）。只改一份等于没改。
5. **跑防回归测试**：
   `python tests/test_prospero_namespace.py`（须 **8/8** 通过）。
   其中 `test_coze_run_hard_gate_prospero_never_v2` 直接验证执行层路由，
   是 11-18 那套测试缺失的关键一层。

### 7. 禁止事项（血泪教训）

- ❌ 禁止把 `prospero` 加回任何「通用文献检索」通道的 source 白名单。
- ❌ 禁止以「V2 后端认识 prospero 源」为由判定「支持无缺口」——必须验证
  返回体含真实 `hit_count`。
- ❌ 禁止在 `prospero_probe` 里恢复本地 HTTP / ct-literature 按路径加载 /
  SPA 兜底等任何「多链路降级」。
- ❌ 禁止把 `0 命中` 当作检索失败的兜底结果（0 就是 0，如实报告）。
- ❌ 禁止只改一处副本就宣布修复完成。
- ❌ 禁止用「上游接口异常」这一笼统文案覆盖契约错配（诊断前缀必须保留）。

### 8. 修改本链路时的同步清单

任何涉及 `prospero_probe.py` / `ctsearch_client.py` 的改动，必须同步：

1. `adapters/prospero_probe.py`、`adapters/ctsearch_client.py`（技能源）
2. `workbench/publish/adapters/` 下同名两份（publish 副本）
3. `meta独立站点服务器前端包_<日期>/01_工作台部署面/站点布局_按IIS路径/adapters/`
   下同名两份（独立站部署包）
4. 部署包 `checksums.sha256` 对应条目（LF 归一后 `sha256sum -c` 全包通过）
5. `tests/test_prospero_namespace.py`（新增防回归用例）
6. 本文件「时间线 / 防线 / 诊断步骤」按实际情况更新

> 发布前复核：`python tests/test_prospero_namespace.py` → 真实 `probe()` 命中
> 非 0 → 六份 `py_compile` 通过 → 部署包全包校验 OK。
