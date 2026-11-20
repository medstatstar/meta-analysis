---
name: meta-analysis
cn_name: 医学Meta分析
slug: meta-analysis
displayName: Meta Analysis / 医学Meta分析
version: 2.34.0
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
5. **Call-count invariant**: compute track ≤1 call before fire (only `build_request`), ≤1 call after fire (only `present_files`); topic track ≤2; no retry loops. Cross-turn `--data-json` refill is input construction and does not count.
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
> **Menu = workbench framework alignment (2026-10-27)**: menu categories mirror the published workbench's five modules (Topic Assessment / Literature Prep / Meta Analysis / Sample Size (in dev) / Manuscript). Entries with **no engine backing** (ROBINS-I, RoB traffic-light plot, inconsistency heatmap, AI screening, PDF batch download, figure digitization, missing-data imputation) are **removed** — do NOT offer them in chat and do NOT attempt the call (R engine returns `unknown_task`). **⛔ Manuscript/writing module DISABLED in conversation (2026-10-27, user-decided)**: Block C (C1 draft / C2 AI review / C3 ref verification / C4 evidence QA) and the local writing-advisor are workbench-surface only for now. Do NOT offer manuscript drafting / submission advice in chat; do NOT invoke `writing_advisor` (no `advise=True`). **本地已内化外部技能能力（2026-11-16，未发布）**：Block C 已接入 claim drift 五类扫描 / hedging 三级校准 / 证据分级标注 / 逐条修订 tracker，并修复四项过渡缺口（参考回填死代码、PMID 丢弃、叙述扩写超时无上限、章节缺摘要）→ `references/manuscript_quality.md`；解冻步骤与 7 条触发词 → `references/manuscript_unfreeze.md`。**本轮改动仅在本地技能目录，未发布工作台 / 仓库。** Unfreeze = restore the triggers + remove this banner. **Other formats?** Install `@skill:statdata-transfer` for 50+ format conversion.

### 2.2 Topic Selection (upstream gate, self-contained)
Trigger: no topic / feasibility check / "rejected as duplicate" / pre-PROSPERO audit → `references/topic-selection.md`. Two paths:
- **Quick** (≤30 min): 1-page decision card — 6-dim scores (clinical/feasibility/data/novelty/heterogeneity/reproducibility, 0–5, any ≤2 = veto) + screen verdict.
- **Full** (5 stages + gates): PICO (`pico-guide.md`) → scoring + cross-checks R1–R7 → dedup (`dedup-search.md`) → PRISMA 2020/AMSTAR-2 (`compliance-precheck.md`) → 3-part / 15-section report via `python scripts/generate_topic_report.py input.json output.md|html` (templates → `topic-report-template.md` / `prospero-mapping.md`).
- **Conversation output & workbench spec** (how the agent narrates the result + how the web app's topic-assessment page renders it): `references/topic_report_dialog.md` — digest is Part 1 (whether it passes) + Part 2 (how to revise) only; Part 3 stays in the HTML; the workbench renders Part 1 deterministically (six-dimension scores + R1–R7 + PROSPERO/Cochrane dedup) as a fast direction-giver, while all LLM deep analysis (Part 2 reconstruction + section 5 candidate landscape) is shown as a placeholder + a CTA to install the full skill — no in-page cloud LLM call.
- **Dedup source is gate-driven (see Topic Gating in `topic-selection.md`)**: first run `scripts/topic_gate.py --topic "<topic>" [--topic-en ...] [--picos '<json>']`, then AskUserQuestion between two paths — **neither requires any install**: (A) full retrieval = in-skill `dedup_probe` via `scripts/run_topic_assessment.py` (Cochrane + PubMed SR/MA); (B) simple probe = ct-search remote (`adapters/ctsearch_client.py search --source europepmc`). **A path is the exact same retrieval code the Web workbench calls** (`server.py:1456`), with aligned parameters (topic text + `topic_en` + `picos`); it now also runs `rct_probe` and delegates scoring to the same `block_a.a1_topic_selection` chain as Web — so both the retrieval AND the six-dimension scores / verdict are **identical** between web quick-look and chat quick mode (2026-11-20 声明4 对齐). Its execution layer is unified to ct-literature's `fetch_europepmc`/`fetch_pubmed` when installed, falling back to `http_fetch` otherwise — so retrieval code is identical regardless of ct-literature install status. Local ct-literature full orchestration (6-source + PRISMA + Excel/HTML) is offered only as `optional_ct_literature_command` when the user explicitly needs deliverables, never a prerequisite. All paths return real `hit_count` + titles; novelty ranking grounded in actual literature.
  - ⛔ **Topic-track red line**: candidate ranking **must** be based on the probe's real hit counts + 6-dim score card; the LLM only paraphrases, strictly no free-form "which direction is good". Quick is ranked by the probe card; Full is reported by `generate_topic_report.py`, the LLM does not rewrite.
- **Web vs chat PICOS gate (2026-11-20)**: Web quick-look uses the seed form + result-area manual confirm (`app.js:1602-1616`) and intentionally has **no** hard gate; only the chat path must run `picos_confirm_gate.py` and pass `gate_decision=`. Do not describe the Web path as enforcing the chat confirmation gate.
- **Report contract (2026-11-20)**: Full output is 3 parts / 15 sections + Appendix A. §7 evaluates 11 Meta types (NMA, IPD, dose-response, umbrella, diagnostic, single-arm, multivariate/multiple-outcome, narrative, living, time-to-event, pairwise) and contrasts the original vs reconstructed type; §8 adds minimum analysis items for non-pairwise types. Verdicts include `reconstruct:novelty` (conditional downgrade from hard veto when a saturated topic still has sufficient primary studies — user-visible as 须重构, meaning the question must be narrowed, not that the field is infeasible). §9 expected score impact is a **locally derived six-dimension table** (current score + expected direction + trigger from §7), not a new measured score.
- **Retrieval pre-gate consistency (2026-10-25, aligned with the workbench)**: the topic track must (a) collect P/I/C/O/S as **five separate structured dimensions** with concrete examples up front (not a "P:… I:…" free-text sentence — the dimension letters are labels, not part of the value), (b) **translate the Chinese topic + PICOS to English and confirm** with the user before any probe/search (meta retrieval is based on English databases; Europe PMC / Cochrane / PROSPERO index English only), and (c) build the dedup probe keyword / report `search_strategy` from the **confirmed PICOS-derived English query** (values only, drop the `P:/I:` dimension letters) — not the raw topic alone. Detail → `topic-selection.md` "retrieval pre-gate".
  - **Part Two switch (2026-11-20 audit note)**: `adapters/block_a.py::_try_coze_reconstruction` is off by default (`META_TOPIC_RECONSTRUCTION` unset = no cloud call). If unavailable, Part Two is omitted entirely and never replaced with a local template. A chat full 15-section report requires `META_TOPIC_RECONSTRUCTION=1`; if the switch is off or the cloud call fails, state explicitly that Part Two was not generated — never present an incomplete report as complete.
  - ⛔ **Chat PICOS confirmation gate (2026-11-20 user audit; the workbench already has the A1 panel, chat previously had documentation only)**: after the user gives a topic, the **first action** must be `python scripts/picos_confirm_gate.py --topic "<topic>"` (add `--picos '<json>'` for partially filled dimensions). Present `menu.questions` via AskUserQuestion (five PICOS dimensions + English query confirmation); rerun with `--confirmed` (or `--skip-picos` to explicitly drop structured PICOS). Pass the confirmed Chinese `picos` as `picos_override` to A1 and both probes, and pass the gate decision as `gate_decision=` to `a1_topic_selection` (hard stop at function entry if unconfirmed). `picos_en` / `derived_query` are for displaying and verifying the derived query only — the skill re-derives them internally and they are NOT function parameters. `ready=False` forbids all probes and report generation; call `picos_confirm_gate.require_ready(decision)` before any probe. This is an explicit exception to AGENTS.md AUTO-EXECUTE / few-questions: never skip this step to save a turn. The CCM menu remains disabled in chat (§2.4); this gate uses prose questions, not `flow_menu.py`.

### 2.3 Upstream orchestration (retrieval → screening → extraction → analysis)

> **Repositioning (2026-08-30):** meta-analysis evolved from "pooling effect sizes only" into a "full-chain Meta orchestrator". The upstream three stages reuse existing modules and `ct-literature`; the only new capability is the **data-extraction assistant** (LLM draft + human-verification gate).

Full-chain orchestration, command list, seam pitfalls (incl. `included_records` ≠ `included`), and guard semantics → `references/upstream_orchestration.md`. Evidence-upload (④″) and detailed A-stage contract / type-confirmation model → `references/chat_orchestration.md`. ~~Writing-advisor (④′)~~ → **DISABLED in conversation** (see §2.1 banner, 2026-10-27；本地已内化写作质量能力，未发布).

- ⛔ **Automatic PDF value extraction is SUSPENDED (2026-09-27, user-decided)**: `features.a4_extraction=False` gates off A4 auto 2×2 extraction; three backend bypasses (`/api/upload_pdf`, `/api/upload_pdf_auto`, fastpath `data_mode="pdf"`) return 409. Do NOT offer "auto-extract numbers from PDFs" as an available capability in chat. Unfreeze = set `a4_extraction: True` in `adapters/features.py`.

> ⚠️ **The human-verification gate is a red line:** any CSV from `extract_assist.py` not `stamp --confirm`ed is blocked by `run_meta.py` (`META_STATUS=unverified_extraction`).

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

## 10. Standard QA

Migrated to the CT-family unified `ctqa` framework (W0 static + P3 prompt-fidelity). Config: `ctqa.config.json`; run: `python -m ctqa run --skill meta-analysis`. Details → `AGENTS.md` "Standard QA" · ct-base `references/workbench_ui.md` §23.
