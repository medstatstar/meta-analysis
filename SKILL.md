---
name: meta-analysis
cn_name: 医学Meta分析
slug: meta-analysis
displayName: Meta Analysis / 医学Meta分析
version: 2.36.0
license: MIT
summary: 系统评价与 Meta 分析全流程技能：从选题评估、样本量计算、文献检索与 PDF 下载、meta分析、统计合并到报告成稿；meta分析方面全面覆盖 RVE + 贝叶斯 NMA + 生存 Meta + TSA + 单组率 Meta + 诊断 Meta等方法，输出森林图、漏斗图、网络 Meta 等 23 种图形。所有分析均提供 R 代码供审稿评阅使用。
description: "End-to-end systematic-review and meta-analysis skill: topic assessment, sample-size calculation, literature retrieval and PDF download, meta-analysis, statistical pooling, and report drafting. The meta-analysis engine covers RVE + Bayesian NMA + survival meta + TSA + single-group meta + diagnostic meta and more, producing 23 analysis figures including forest plots, funnel plots, and network meta. All analyses ship with R code for peer review. / 系统评价与 Meta 分析全流程技能：从选题评估、样本量计算、文献检索与 PDF 下载、meta分析、统计合并到报告成稿；meta分析方面全面覆盖 RVE + 贝叶斯 NMA + 生存 Meta + TSA + 单组率 Meta + 诊断 Meta等方法，输出森林图、漏斗图、网络 Meta 等 23 种图形。所有分析均提供 R 代码供审稿评阅使用。"

required_commands: [python]
invocable: true

triggers: [
  "meta分析", "meta analysis", "meta-analysis",
  "系统评价", "systematic review",
  "森林图", "forest plot",
  "漏斗图", "funnel plot",
  "异质性", "heterogeneity",
  "发表偏倚", "publication bias",
  "元回归", "meta-regression",
  "网状meta", "network meta",
  "贝叶斯meta", "bayesian meta",
  "效应量转换", "effect size conversion",
  "试验序贯分析", "TSA",
  "诊断meta", "diagnostic meta",
  "全流程meta分析", "full meta pipeline" ]
permissions:
  scope: "user-space-only"
  network: required
  network_note: "All numerical computation runs on the coze cloud R engine; analysis params/summary stats are POSTed to coze. No local-R fallback (paid-only feature); IPD only if the user explicitly opts in. The cloud-engine credential is bundled in-package — no user-side API key configuration is ever required."
  filesystem: "writes only to the current working directory (meta_analysis/ and output/ report artifacts: generated .R scripts, .svg/.png figures, .csv tables); otherwise read-only"
metadata:
  {
    "openclaw": { "emoji": "📊", "icon": "assets/icon.svg" },
    "authors": ["medstatstar", "phoe-zip"],
    "homepage": "https://github.com/medstatstar/meta-analysis",
    "workbench_url": "https://meta.app.workbuddy.host/",
    "workbench_url_alias": "https://meta.app.workbuddy.link/",
    "workbench_domain_prefix": "meta",
    "workbench_domain_note": "Registered exception to the ct-base iron rule (2026-09-16): simplified prefix 'meta' instead of the skill name. Whitelisted, do not extend.",
    "workbench_app_id": "wbapp_hNZl928SI6wByvJt2COtcC",
    "workbench_owner_workspace": "2026-09-17-09-54-01",
    "workbench_sandbox": "a3c70e48be8f45019845b76383334bfc",
    "tags": ["meta-analysis", "systematic-review", "clinical-trials", "R", "biostatistics", "evidence-based-medicine", "forest-plot", "network-meta-analysis", "bayesian", "metafor", "meta", "netmeta", "gemtc", "revman", "robumeta", "clubSandwich", "esc", "dosresmeta", "mada", "metagear", "forestploter"],
  }
---
<!-- AUTO_UPGRADE_INDEX_POINTER -->
> **自动升级资产索引**：`references/INDEX.md` 登记了本技能由每日情报→自动改进流水线落盘的本地资产（方法学参考、核查清单、竞品基准）。处理相关任务时，**先按 INDEX.md 的「触发场景」列匹配并按需加载资产**，但**只加载 `影响判定 ≠ legacy` 的条目**：`legacy` 是「待核查项、非已实施」的历史探针，不是现行能力，不得据此向用户承诺功能。索引由 `ct-update/scripts/asset_index.py sync` 维护；本指针一次性写入，不随落盘改动。

# Meta-Analysis

> R-based comprehensive meta-analysis. Every module ships reproducible R code.

## Language

- **English guide** → [README.md](https://github.com/medstatstar/meta-analysis/blob/main/README.md) · **中文指南** → [README_zh-CN.md](https://github.com/medstatstar/meta-analysis/blob/main/README_zh-CN.md)
- Bilingual auto-switch: the answer language follows the user's question language (English question → English answer, Chinese question → Chinese answer).

## 0. Execution discipline (speed-first)

> 🚀 **Top-level red line — higher priority than any "thinking/polishing" impulse. Violation = wasting the user's time.** Full boundaries/exceptions/anti-patterns in `references/speed-discipline.md`.

### Two-track gating (code-driven routing, no LLM decision)
The first message goes through `python scripts/classify.py` for **deterministic triage** (zero LLM decision):
- **Compute track (compute)**: clear Simple / Complex → describe and immediately run `run_meta.py --query --data`; three steps to completion, fully bound by this discipline.
- **Topic track (topic)**: vague / topic selection / feasibility → **first run `scripts/topic_gate.py`** to assemble both command paths, then **always AskUserQuestion A) full retrieval (ct-literature; install first if absent — absent ≠ cannot run) / B) simple probe (ct-search remote `adapters/ctsearch_client.py search`)** regardless of install status (2026-11-20: the gate no longer auto-skips the question when installed), then `generate_topic_report.py`; code-grounded, zero free-form improvisation.
- Both tracks forbid reading source via Read/Grep/Bash to "confirm how to tune / which task to use" — that is `classify.py`'s job.

### Agent operation card
The compute-track one-shot command card lives in `references/agent_operation_card.md` — copy it verbatim (no variations); do NOT use it for the topic track. SKILL.md itself stays CLI-free per ct-base `docs/01-spec-scaffold.md` §4 (migrated 2026-10-20, audit P2-1).

### Six iron rules
1. **Execute, don't think**: when running the skill, only perform the workflow; no reasoning/trade-off/review/self-explanation; if a field is missing, ask only about that field.
2. **Zero number rewriting**: cite `stats`/`pooled`/`heterogeneity`/`bias` verbatim; no rounding/conversion/re-formatting.
3. **HTML report is the sole presentation surface**: `out['html_report']` is the final deliverable; no further processing; inline `show_widget` is deprecated, figures only appear in the HTML.
4. **Coze is the sole source of truth for computation**: all numerical analysis/computation runs on the coze R engine; the local side keeps only orchestration + send/receive and retains no compute engine. If coze is unreachable/unauthorized, raise a structured error per §6 — never fall back to local. (Consequence: without coze authorization the skill cannot compute — this is intended, as it supports paid-only features.)
5. **Call-count invariant**: compute track ≤1 call before fire (only `build_request`), ≤1 call after fire (only `present_files`); **topic track ≤3** (raised from 2 on 2026-12-10 for skill-side LLM externalisation — see §2.2.1); no retry loops. Cross-turn `--data-json` refill is input construction and does not count.
6. **No duplicate fire**: once `run_meta.py` is in-flight (the Bash call has been issued), **wait for the result** — do NOT re-issue the same or equivalent command. If `META_STATUS=error`, follow the structured guidance; do NOT silently retry. If `META_HTML_REPORT=...`, pass to `present_files` — done. One command, one wait, one result.
7. **Session-level log aggregation (5.3.12)**: one user task may legitimately fire several *different* analyses (multiple outcomes / datasets / sensitivity runs). They share one `session_id` (`adapters/log_session.py`, TTL 300 s; override via `META_SESSION_ID` / `META_SESSION_TTL`, force a new task boundary with `log_session.reset_session()`). The coze endpoint upserts them into **one** searchlog row and keeps every sub-call digest in `resultstr.session_calls`; literature/PDF sub-calls use the `-cs` key so the two endpoints never overwrite each other's `querystr`/`resultstr`. Do not disable this to "clean up" the table. Old clients, a missing `request_id` column, or lookup errors all degrade to the original one-row-per-call behaviour — no log is ever dropped.
8. **Multiple outcomes → ONE batch call (2.33.0)**: when a task needs several outcomes / datasets / model variants, **do not fire `run_meta.py` once per outcome**. Put them all in one `--batch` request instead: `python scripts/run_meta.py --batch <spec.json> --out-dir <workspace>`, where `spec.json` is either an array or `{analyses:[{name,task,data:{rows:[...]},params?}], params?, figure?}`. The R engine loops `dispatch()` inside a **single Rscript process** (one cold start instead of N), and the client makes one `/run` (one ≥1 s throttle instead of N). Output: `META_HTML_REPORT` (summary index) + `META_BATCH_REPORTS` (one full HTML per analysis) + `META_BATCH_SUMMARY`. Prerequisite: the coze endpoint must be on **5.3.13+ / R engine 2.33.0+**; on an older endpoint `task=batch` is rejected by the envelope validator, so fall back to the single-task track. Identical requests are also short-circuited across processes by `adapters/dedup_store.py` (60 s window) — a repeated identical command no longer reaches coze at all.

### Already automated / anti-patterns
Subgroup columns auto-pass-through, column-name aliases auto-matched, artifact completeness guaranteed by `run_analysis` — the agent must not read source to verify, must not hand-assemble subgroup into request.json, must not declare "missing Q_between" each round.

**❌ Impatient duplicate fire (2026-09-17 field incident):** re-issuing `run_meta.py` before the previous call returns wastes coze compute and burns rate limits. Full anti-pattern list → `references/speed-discipline.md`.

## 1. Triage — First step: classify the user's intent

> **Routing is already done in code (§0 two-track gating)**: track / task judgment is delegated to `build_request.py` (which calls `classify.py`); the LLM no longer makes routing decisions and does not hand-write request.json. The table below is for understanding only — the LLM calls `run_analysis` directly from the generated `request.json` and `present_files(html)`.

| Classification | Condition | Action |
|---|---|---|
| **Simple** | Single, specific intent (e.g., "pool OR from these 5 studies") | Reply directly, no menu |
| **Complex** | Multi-decision / multi-parameter (e.g., "network meta with 3 interventions, subgroup, check inconsistency") | Present level-1 routing menu incl. "③ Can't decide? → explain the differences"; full menu → `references/interactive_menu.md` |
| **Vague** | Unclear what user wants (e.g., "I need meta-analysis help") | Grill-me branch questions, 1–3 per round; "no topic / feasibility" → **Topic Selection** (§2.2) |

If unsure between Simple and Complex → give short reply + optional expansion hint.

## 2. Conversation guide

### 2.1 Interactive menu
Vague → Level 1 menu (7 categories). Select → Level 2 with data-format hints. Sufficient info → skip menu, run directly. Full menu tree + data formats → `references/interactive_menu.md`.
> **Menu = workbench framework alignment (2026-12-16 corrected)**: menu categories mirror the published workbench's modules (Topic Assessment / Literature Prep / Meta Analysis / Sample Size — all available in the web app). Entries with **no engine backing** (ROBINS-I, RoB traffic-light plot, inconsistency heatmap, AI screening, batch PDF download, figure digitization, missing-data imputation) are **removed** — do NOT offer them in chat and do NOT attempt the call (R engine returns `unknown_task`). **Manuscript/writing module is CLOSED in both chat and web** — do not offer drafting / AI review / reference verification / pre-submission QA or claim a workbench entry. This matches both README files. **Other formats?** Install `@skill:statdata-transfer` for 50+ format conversion.

### 2.2 Topic Selection (upstream gate, self-contained)
Trigger: no topic / feasibility check / "rejected as duplicate" / pre-PROSPERO audit → `references/topic-selection.md`. Two paths:
- **Quick** (≤30 min): 1-page decision card — 6-dim scores (clinical/feasibility/data/novelty/heterogeneity/reproducibility, 0–5, any ≤2 = veto) + screen verdict.
- **Full** (5 stages + gates): PICO (`pico-guide.md`) → scoring + cross-checks R1–R7 → dedup (`dedup-search.md`) → PRISMA 2020/AMSTAR-2 (`compliance-precheck.md`) → 3-part / 15-section report via `python scripts/generate_topic_report.py input.json output.md|html` (templates → `topic-report-template.md` / `prospero-mapping.md`).
- **Conversation output & workbench spec** (how the agent narrates the result + how the web app's topic-assessment page renders it): `references/topic_report_dialog.md` — digest is Part 1 (whether it passes) + Part 2 (how to revise) only; Part 3 stays in the HTML; the workbench renders Part 1 deterministically as a fast direction-giver, and **can also run the full 15-section report through the cloud LLM** (`workbench/server.py::_run_full_report`, default tier `hy4-flash`, user-supplied model possible). The D-area install-skill CTA remains for the local/chat-only deep workflow, not as a claim that the web page has no LLM.
- **Dedup source is gate-driven (see Topic Gating in `topic-selection.md`)**: first run `scripts/topic_gate.py --topic "<topic>" [--topic-en ...] [--picos '<json>']`, then AskUserQuestion between two paths — **neither requires any install**: (A) full retrieval = in-skill `dedup_probe` via `scripts/run_topic_assessment.py` (Cochrane + PubMed SR/MA); (B) simple probe = ct-search remote (`adapters/ctsearch_client.py search --source ncbi`). **PubMed/NCBI is the primary source (2026-12-10 / 12-14 rulings); Europe PMC is only a cross-check, plus Cochrane-specific lookups.** Core retrieval sources are `OpenAlex + PubMed`; A2 UI merges bioRxiv/medRxiv into a single `Preprints` option. A path runs `rct_probe` and delegates scoring to the same `block_a.a1_topic_selection` chain as Web, so the six-dimension scores / verdict use the same chain; **PICOS is not part of the retrieval query** — `fullflow.py` builds the search string from `topic_en` / Chinese topic with A2 manual override (2026-12-10). Local ct-literature full orchestration (6-source + PRISMA + Excel/HTML) is offered only as `optional_ct_literature_command` when the user explicitly needs deliverables, never a prerequisite. All paths return real `hit_count` + titles; novelty ranking grounded in actual literature.
  - ⛔ **Topic-track red line**: candidate ranking **must** be based on the probe's real hit counts + 6-dim score card; the LLM only paraphrases, strictly no free-form "which direction is good". Quick is ranked by the probe card; Full is reported by `generate_topic_report.py`, the LLM does not rewrite.
- **Web vs chat PICOS gate (2026-12-16 corrected)**: the old PICOS seed form was removed from the web page. Web A1 now asks for **检索关键字 / 关键字英文翻译** plus a research-design selector and carries formatted search strings via `LAST_HANDOFF_QUERY`; it has no hard PICOS confirmation gate. Chat still runs `picos_confirm_gate.py` and passes `gate_decision=` for structured PICOS. Do not describe the Web path as enforcing the chat confirmation gate, and do not cite the deleted seed-form code.
- **Report contract (2026-11-20)**: Full output is 3 parts / 15 sections + Appendix A. §7 evaluates 11 Meta types (NMA, IPD, dose-response, umbrella, diagnostic, single-arm, multivariate/multiple-outcome, narrative, living, time-to-event, pairwise) and contrasts the original vs reconstructed type; §8 adds minimum analysis items for non-pairwise types. Verdicts include `reconstruct:novelty` (conditional downgrade from hard veto when a saturated topic still has sufficient primary studies — user-visible as 须重构, meaning the question must be narrowed, not that the field is infeasible). §9 expected score impact is a **locally derived six-dimension table** (current score + expected direction + trigger from §7), not a new measured score.
- **Retrieval pre-gate consistency (2026-12-16 corrected)**: the topic track must (a) collect P/I/C/O/S as **five separate structured dimensions** with concrete examples up front (the letters are labels, not part of the value), (b) **translate the Chinese topic and the confirmed English search keywords to English and confirm** with the user before any probe/search (English databases index English only), and (c) build the dedup probe keyword / report `search_strategy` from the **confirmed English search keywords** (or `topic_en`, falling back to the Chinese topic), **never from PICOS values**. PICOS is retained only for the six-dimension scoring / clinical-value judgement. Detail → `topic-selection.md` "retrieval pre-gate".
  - **Part Two switch (2026-11-20 audit note)**: `adapters/block_a.py::_try_coze_reconstruction` is off by default (`META_TOPIC_RECONSTRUCTION` unset = no cloud call). If unavailable, Part Two is omitted entirely and never replaced with a local template. A chat full 15-section report requires `META_TOPIC_RECONSTRUCTION=1`; if the switch is off or the cloud call fails, state explicitly that Part Two was not generated — never present an incomplete report as complete.
  - ⛔ **Chat PICOS confirmation gate (2026-11-20 user audit; the workbench already has the A1 panel, chat previously had documentation only)**: after the user gives a topic, the **first action** must be `python scripts/picos_confirm_gate.py --topic "<topic>"` (add `--picos '<json>'` for partially filled dimensions). Present `menu.questions` via AskUserQuestion (five PICOS dimensions + English query confirmation); rerun with `--confirmed` (or `--skip-picos` to explicitly drop structured PICOS). Pass the confirmed Chinese `picos` as `picos_override` to A1 and both probes, and pass the gate decision as `gate_decision=` to `a1_topic_selection` (hard stop at function entry if unconfirmed). `picos_en` / `derived_query` are for displaying and verifying the derived query only — the skill re-derives them internally and they are NOT function parameters. `ready=False` forbids all probes and report generation; call `picos_confirm_gate.require_ready(decision)` before any probe. This is an explicit exception to AGENTS.md AUTO-EXECUTE / few-questions: never skip this step to save a turn. The CCM menu remains disabled in chat (§2.4); this gate uses prose questions, not `flow_menu.py`.

### 2.2.1 Skill-side LLM externalisation (2026-12-10 — agent mode is the default)

> Normative source: **ct-base §23.8.7 · R16「LLM 环节按执行上下文分流，判定靠入口不靠推断」**. This section is the first implementation of that rule; if they ever diverge, ct-base wins.

The published skill **does not call any LLM itself** for the two judgement steps of topic assessment (PICOS translation, clinical-value score). Your model does them, because it is already in the loop. `scripts/run_topic_assessment.py` defaults to `--llm-mode agent`; the workbench stays on `http` and is unaffected.

**How it runs** — the script stops and hands you a to-do list instead of calling a model:

1. **Translation first (zero network).** If the PICOS translation is missing, the script exits `3` immediately with `status: need_llm` and **runs no probe at all**. Never skip this by passing Chinese PICOS onward: PROSPERO only indexes English, so Chinese I/C returns 0 hits and the gap verdict flips to "nobody has done this" — a false novelty signal, which is worse than a slow answer.
2. **Fill the to-do.** Each task carries `prompt.system`, `prompt.user`, `output_schema` and `out_file`. Produce the content, validate against the schema, then write:
   `{"skill":"meta-analysis","task":"<id>","fingerprint":"<unchanged>","result":{...}}`
   Write to `out_file` exactly as given. Never change `fingerprint` — it is derived from the topic + PICOS and is the only guard against reusing one topic's translation for another.
3. **Re-run the identical command.** Probes are disk-cached, so the second pass costs almost nothing. A missing clinical score produces a second `need_llm`; fill it the same way and run once more. Three calls total, hence the topic-track cap of 3.

**What is NOT externalised — do not attempt it.** The six-dimension scoring rules (thresholds / formulas / veto / direction) are core IP: `adapters/coze/` is excluded by `.clawhubignore` and never ships, and `topic_assess.py` in the package is a forwarding shell that raises locally. Scoring stays a cloud call in both modes, fail-closed. Part Two reconstruction (`META_TOPIC_RECONSTRUCTION`) also stays cloud-only and off by default. If you ever find yourself re-implementing a threshold locally to "avoid the network", stop — that is the IP boundary, not an optimisation target.

**Guards.** A clinical score outside 0–5 or a non-integer is ignored (logged as `clinical_engine: agent-invalid`), never retried in a loop. `META_LLM_DIR` relocates the to-do directory (default `./.meta_llm`, self-ignoring via a generated `.gitignore`).

### 2.2.2 用户自带大模型（技能端，无系统选项页）

> Normative source: **ct-base §23.8.7 · R16.10**（技能端用户自定义模型的等价入口）+ §29.13（用户自带大模型覆盖）。

工作台有「系统选项」页填三要素；**发布后的技能端没有页面，但用户自定义模型的能力不得因此丢失**。技能端改由环境变量或命令参数承载同一组三要素，三要素齐备即生效。

**Agent 该怎么做**：当用户说「用自己的模型」「换个模型」「配一下 API」「不想走你们的默认模型」这类话时，**不要自己猜端点**，直接把下面这段配置说明发给用户（内容真源是 `user_llm.describe_env_contract()`，此处是快照，改动须同步）：

```
设置你自己的大模型（技能端无系统选项页，用环境变量）：
  CT_LLM_BASE_URL     API 端点，如 https://api.deepseek.com/v1
  CT_LLM_MODEL        模型 id，如 deepseek-chat
  CT_LLM_API_KEY_ENV  存放密钥的环境变量名（推荐），或直接用 CT_LLM_API_KEY
  CT_LLM_API_FORMAT   可选：openai（默认）/ anthropic
三要素齐备才会生效；缺任一项则用默认模型。本地推理端点可填任意非空密钥占位符。
```

用户配置好后，下次运行自动生效，无需改任何代码。也可以在调用时直接传参（等价、优先级更高）：

```
python scripts/run_topic_assessment.py --topic "…" \
  --llm-base-url https://api.deepseek.com/v1 --llm-model deepseek-chat \
  --llm-api-key-env MY_LLM_KEY
```

**行为约定（三条，不要自行发挥）**：

1. **配置即生效，且自动关闭外化**。用户指定了模型，就直连他的端点，不再把翻译/临床价值交给宿主模型代劳——出站目标已是他自己的服务商，既非泄密也无需代办。脚本会在 stderr 打印 `[llm] 使用自定义模型：<model> @ <base_url>（外化已关闭）`。
2. **缺任一项即回落默认档，绝不静默换模型**。三要素不全时按原路径走（外化或 V2 默认），并保持可解释——输出里带 `llm_engine` / `llm_model` 溯源字段（`user-llm` / `agent` / `v2-default`）。
3. **密钥不进命令行**。不提供 `--llm-api-key` 直传参数（会留在 shell 历史与进程列表）；只接受 `--llm-api-key-env` 指向的变量名，或 `CT_LLM_API_KEY`。**绝不把密钥写进任何文件、绝不回显**——§29.13「密钥不落盘」在无前端场景下的等价形态就是「密钥只经进程环境传入」。

> 本地推理端点（Ollama / vLLM / LM Studio）通常不校验密钥，填任意非空占位符即可通过三要素校验；明文 `http` 仅放行回环地址（127.0.0.1 / localhost），其余必须 `https`。

### 2.3 Upstream orchestration (retrieval → screening → extraction → analysis)

> **Repositioning (2026-08-30):** meta-analysis evolved from "pooling effect sizes only" into a "full-chain Meta orchestrator". The upstream three stages reuse existing modules and `ct-literature`; the only new capability is the **data-extraction assistant** (LLM draft + human-verification gate).

Full-chain orchestration, command list, seam pitfalls (incl. `included_records` ≠ `included`), and guard semantics → `references/upstream_orchestration.md`. Detailed A-stage contract / type-confirmation model → `references/chat_orchestration.md`. Writing-advisor / Block C and its evidence-upload panel are **closed in both surfaces**; do not route to any writing-related reference doc. External source verification stays in `adapters/ref_verify.py`; do not offer C3 claim-source / citation audit in chat.

- ⛔ **A4 independent stage is CLOSED (2026-12-09 ruling)**: `features.a4_extraction=False`; `/api/upload_pdf`, `/api/upload_pdf_auto` and fastpath `data_mode="pdf"` stay blocked. PDF extraction and review instead live in the workbench **「数据获取 / 数据提取」tab** (`features.review_tab=True`): upload → on-site extraction → human review → submit to B1. In chat, `extract_assist.py` can still generate an extraction table, but that is a script-layer draft, **not a restored web A4 channel**. `stamp --confirm` remains a red line before any CSV enters pooling.
  - 📍 **Where is the web workbench?** The Skill package (GitHub / SkillHub / ClawHub) intentionally **excludes** the whole `workbench/` tree (`.clawhubignore` + `.gitattributes export-ignore`) — the page-based capture tools (reviewer, PDF pool, `/api/*` endpoints) are **not inside the installed skill**. To use upload → extract → review → submit to B1, open the online workbench at **https://meta.medstatstar.com**. In the skill itself, only the script-layer draft (`extract_assist.py`) plus the `stamp --confirm` gate are available. This is by design (clean published package, §16.12), not a missing feature.

> ⚠️ **The human-verification gate is a red line:** any CSV from `extract_assist.py` not `stamp --confirm`ed is blocked by `run_meta.py` (`META_STATUS=unverified_extraction`).
>
> **语义标注层（2026-12-08，本地未发布）**：终点层级/多重性/假设类型/人群口径/P 值精度/不确定性标记以审阅元数据写入 provenance `semantic_annotations`（不进 CSV 列）；`validate` 做合法值硬拦 + 高危组合警告，`run_meta` 入口闸对 `figure_estimated`（从图估算）硬拦截（`META_STATUS=figure_estimated_blocked`）——该值在幻灯叙事可接受，但违反本技能零猜测合并红线。规范 `references/semantic_annotations.md`；疾病领域基线协变量建议 `extract_assist.py covariates --domain <领域>`。语义层为 advisory，不改变现有数值门禁。
>
> **LLM study 标签复核（2026-12-08，可选独立脚本；仅脚本层，网页无入口）**：`scripts/llm_verify.py --csv <table.csv>` 用保守提示词把 study 标签判为 STUDY / REJECT，专治「placebo group / Male / HR (p3) 被当独立研究名」——实测 30/30（小样本，非金标准）。REJECT 行移入独立 `.llm_rejected.csv`（可逆），只放行 STUDY；**LLM 不碰任何数值**。遵循「宁可少、准确率高」：LLM 不可用时默认保留并警告，`--strict` 才按 REJECT 处理。复核后必须重新 `stamp --confirm`（行集变更会撤销旧章）。本脚本不替代人工核验闸，也不构成双人独立抽取。规范 `references/semantic_annotations.md` §6；准确率基准 `_pdf_benchmark/REPORT.md`（工作区）。

### 2.4 Systematic-review full-flow mode (@skill entry)

> **Trigger:** "systematic review full flow" / "from retrieval to meta-analysis" / "systematic review workflow" → end-to-end orchestration, not a direct jump to compute track. The agent executes the full playbook → `references/systematic_review_fullflow.md`. CCM (Conversation Context Menu) is **DISABLED** for agent use (2026-09-27) — two execution surfaces remain: ① the **published web app** and  **plain conversation** (agent narrates + asks open questions in prose). Do NOT render `flow_menu.py` menus in chat. Archived CCM details (menu design, A1/A2 sub-menus, pre-flight checks, contract gaps) → `references/chat_orchestration.md`.
### 2.5 Workbench — published app & local launch

> **Trigger:** "workbench" / "meta full flow" (Chinese equivalents also accepted) etc. Published app metadata, share link, appId, publish toolchain, local-launch commands → `references/workbench.md`.

## 3. Initialization & execution backend

**Execution model**: coze-only, absolute. Startup: probe `coze_client.health()`, create `meta_analysis/` + `output/`, read R config from `~/.workbuddy/MEMORY.md`. Details → `references/ADVANCED.md`.

## 4. Core functions & API

Module → R-package/function matrix → `references/advanced_api.md` · `references/ADVANCED.md`.
**Rule (mandatory)**: any analysis MUST call existing functions — never rewrite inline. Unified entry `adapters/run_analysis.py` (default: coze).

## 5. Output specification

**Artifacts**: `analysis_complete.R` + forest/funnel (`.svg`, inlined in HTML) + `results_summary.md` + `last_run.json`. Per-round dataset CSV is an *input* the agent carves; `run_analysis.py` does NOT auto-write `data_backup.csv`.

**Rendering**: `figures[].svg` embedded into single-file HTML report → `present_files`. Inline `show_widget` cancelled. SVG keeps natural width. Quality Gate: R-side `run_quality_gate()` → red (k<3 / I²>75% / missing bias check) **blocks** presentation.

**GRADE deliverable**: the `grade` task yields a per-outcome certainty rating; any GRADE conclusion must also ship a **Summary of Findings table + Evidence Profile** (network meta → CINeMA six domains) with the wording discipline (certainty ≠ study quality). Spec → `references/grade_summary_of_findings.md`.

**Cross-turn continuity (mandatory)**: stateless runtime → echo the "Current analysis settings" block (localized to the answer language) after every analysis; follow-up changes only changed fields; dataset supplied per round (no `data_backup.csv`). Full spec + merge_spec + endpoint capability boundaries → `references/cross_turn.md`.

## 6. Security & scope

**Execution model**: numeric computation via coze. **Data-exfiltration decision belongs to the user**.

**Outbound disclosure**: analysis data (no PII) POSTed to coze, sanitized by `sanitize_payload()`. Default endpoint pre-approved; custom `COZE_META_ENDPOINT` asks AUTH-BLOCK on first call. First outbound notice each session (once, bilingual). Attribution never empty (`query_origin` hostname SHA-256 + `request_id` UUID). Coze failure needs consent before diagnose+retry.

**Other boundaries**: PDF download ONLY on explicit user instruction (`adapters/pdf_fetch.py`). Data-extraction guard (red line): `extract_assist.py` CSV blocked until `stamp --confirm`.

Full security details → `references/ADVANCED.md` · `references/pdf-download-portals.md` · `references/bug_report_endpoint.md`.

## 7. User-uploaded files

1. **Structured data (`.csv`/`.xlsx`/`.xls`)** → Type 4 template (`references/data_templates.md`).
2. **Document/template (`.docx`/`.pptx`/`.pdf`/`.doc`)** → convert to md first: `.docx`/`.pptx` via `scripts/office_to_md.py`; `.pdf` via `workbuddy-pdf` skill.

**🔔 Pre-conversion notice**: `⚠️ All uploaded documents will be converted to md. PPT conversion can lose images/layout/animations/charts.`

Full upload spec → `references/data_templates.md`.

## 8. Bug Reporting

Agent behavior only; implementation → `adapters/bug_report.py`, protocol → `references/bug_report_endpoint.md`. Trigger ≤1 proposal/session. Two-stage confirmation (propose-with-preview → consent → send). 11-key whitelist, never raw data.

## 8.5 Deploy Retest Gate (mandatory before publish / deploy)

Freeze check + deploy retest gate (verifies the coze response is genuinely valid, not just HTTP 200) — mandatory before any GitHub / SkillHub / ClawHub publish. Full rules, commands and red lines → `AGENTS.md` "Deploy Retest Gate" · `references/deploy_retest_gate.md`.

## 8.6 Workbench UI detail self-check (mandatory before publish; aligns ct-base §21)

UI detail audit (5 items) + the executable detail-check gate (`ct-base/scripts/wb_detail_check.py` — injected into `scripts/` at publish — + `wb_detail_check.rules.json`) + full methodology → `AGENTS.md` "Workbench UI Detail Self-Check" · ct-base `references/workbench_ui.md` §21.

## 9. Meta information

**Traceability**: all factual claims cite a `ref-*.md` section or official guideline; unverifiable → mark `⚠️ official verify`.
**References**: full index → `references/references.md`. Key: `interactive_menu.md`, `ADVANCED.md`/`ADVANCED_zh-CN.md`, `advanced_api.md`, `topic-selection.md`, `data_templates.md`, `svg_editing.md`. Units → `references/units.md`.
**Project Files**: `README.md` | `README_zh-CN.md` | `AGENTS.md` | `LICENSE` (MIT © 2025 medstatstar) | `requirements.txt` | `assets/icon.svg`.

<!-- auto-improve:IMP-1215-01-doc -->
### 绝对效应与决策阈值（`scripts/absolute_effect.py`；脚本层可选，网页无入口）

合并出相对效应后，若汇报对象是临床/决策方，扩展为**每千人绝对效应**并按**预注册阈值**判读：

```bash
python scripts/absolute_effect.py --rr 0.74 --ci-low 0.64 --ci-high 0.85 --control-risk 0.015 --threshold-per-1000 1 --certainty moderate --outcome "主终点"
```

纪律：阈值须在看数据前设定；**统计显著性不单独作为结论依据**，结论由「点估计是否越过阈值 + 确定性等级」共同决定；点估计过线但区间跨线时只报「稳健性不足」。
<!-- /auto-improve:IMP-1215-01-doc -->

## 10. Standard QA

Migrated to the CT-family unified `ctqa` framework (W0 static + P3 prompt-fidelity). Config: `ctqa.config.json`; run: `python -m ctqa run --skill meta-analysis`. Details → `AGENTS.md` "Standard QA" · ct-base `references/workbench_ui.md` §23.
