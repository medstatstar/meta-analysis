# AGENTS.md — meta-analysis v2.36.0 (R-based Meta-Analysis Skill)

> ⚠️ **INTERNAL DEVELOPMENT LOG — NOT A CAPABILITY SOURCE (2026-12-16)**: everything below is a chronological engineering record, including retired endpoints, disabled menus, internal QA scripts and superseded rulings. **Current user-facing capabilities are defined only by `SKILL.md`, `README.md` / `README_zh-CN.md` and `workbench/workbench.config.json`.** Scripts mentioned in this log that are absent from the publish whitelist are internal tools, not offered to users.
>
> This skill is a published skill (A-tier equivalent). Its AGENTS.md is **English-only** (SKILL.md body + references + AGENTS.md are English-only for published skills). Compute is delegated to a coze workflow (coze-only); no local R engine is shipped or advertised.

## Overview / 技能概述

`meta-analysis`: A conversation-driven Meta-Analysis skill for WorkBuddy. Covers 100% of RevMan 5.x functionality, Stata `metareg`/`mvmeta` equivalents, effect-size conversions (`esc`), cluster-robust variance estimation (`clubSandwich`/`robumeta`), Bayesian NMA (Stan/JAGS), survival meta, TSA, single-group meta, diagnostic meta, and systematic-review workflow.

**Execution backend**: **coze workflow is the sole compute path**. All R computation (metafor/meta/netmeta + dispatcher `run_task.R`) runs in the coze meta-analysis workflow (`src/r_engine/` + `src/graphs/nodes/meta_analysis.py`); the skill delegates via `adapters/run_analysis.py` (→ `coze_client.run_stage`, per-stage envelope) → coze `/run`. There is **no local-R fallback** — if coze is unreachable or unauthorized, `run_analysis` returns a structured error (`{status:"error", ...}`) instead of silently computing locally. End users need no R install.
Numeric judgment is always R-computed on the coze side, never read by the LLM.

---

## Core Rules / 核心规则

### 1. Environment Detection / 环境检测
- **Coze endpoint (sole path)**: confirm via `COZE_META_ENDPOINT` + `coze_client.health()`. This is the only compute path.
- **Python**: Anaconda (`C:\Tools\anaconda3\python.exe`); used for `adapters/run_analysis.py` (unified front door), `coze_client.py`, and helper scripts. Never for meta-analysis computation directly.
- Never hardcode paths.

### 2. Code Execution / 代码执行规范
- **Default: AUTO-EXECUTE**. Once the user describes an analysis request, call the unified front door `adapters/run_analysis.run_analysis(task, data, params, figure)` and return results — no preview-confirm gate. Before the **first outbound call each session**, give a one-time spoken disclosure of what is sent and to which endpoint (ct-base §5), then execute automatically.
- **Execution (coze only)**: `run_analysis` calls coze. On coze failure / unauthorized it returns a structured error (`{status:"error", ...}`) — no local fallback. The successful result carries `_source="coze"`.
  - Successful result shape: `{status, stats, figures[].svg, warnings, notes, _source}`.

### 3. Language Detection / 语言检测
- Default: English.
- Auto-switch to Chinese when OS locale contains `zh`/`CN` (via `scripts/i18n.py` → `is_chinese_os()`).
- Code output (R / Python) always English; not affected by language policy.
- User-facing runtime prompts use `i18n.t(key)`.

### 4. Security Red Line / 安全红线
- **Default compute = coze (only path)**: by default all R computation runs in the coze meta-analysis workflow; only the analysis request (task/data/params/figure) is sent to the configured coze endpoint — **no IPD or raw datasets are uploaded** (summary statistics are the common case). There is no local-R fallback: coze unreachable / unauthorized returns a structured error.
- **Numeric judgment stays in R**: the R-computed numbers (pooled estimate, I², P-scores, etc.) are produced by the coze-side R engine and returned as structured JSON; the LLM agent only parses structure, never reads or rewrites numeric conclusions.
- **No auto-install**: R packages are NOT auto-installed by this skill. The coze side installs its own.
- **Network only on explicit opt-in**: PDF full-text download from DOI/PMID requires explicit user confirmation.
- `permissions` block declared in SKILL.md top-level.

### 5. Reuse Shared Assets / 复用底座
- Copy shared assets from `ct-base/scripts/` and `ct-base/references/`:
  - `scripts/i18n.py`: bilingual strings single source of truth.
  - `references/language_policy.md`: bilingual policy detailed companion.
  - `references/report_template.md`: report skeleton reference.
- **Outbound calls**: `adapters/` is the skill's compute exit layer:
  - `adapters/run_analysis.py` — unified front door (coze only; → `coze_client.run_stage` per-stage envelope).
  - `adapters/coze_client.py` — coze `/run` client (sole path; `run_stage` per-stage + `run_meta` legacy fallback).
  - `adapters/literature_probe.py` — **in-skill literature dedup probe** (Europe PMC REST, `https://www.ebi.ac.uk/europepmc/webservices/rest/search`). This is a *literature-retrieval* adapter for the topic-selection Stage-4 dedup (Cochrane + PubMed layers), NOT numerical computation. **P1 归一（2026-11-03）**：检索**执行**层（HTTP/重试/限速/解析/hitCount）复用 ct-literature 的 `fetch_europepmc` / `fetch_pubmed`（经 `raw_query` 传入本模块构造的检索式）；本模块只保留**检索式构造**（`_epmc_term` 引号策略 / `_picos_en_terms` / `_build_query` / `_ncbi_query`）与**判读**（评分/告警/双源主次口径）。ct-literature 不可用时自动回落本模块的 `_epmc_local_execute` / `_ncbi_probe_local`（R1 豁免，§20.19.7 红线 2：不取消本地引擎）。Third-party deps: none (stdlib only).
  - `adapters/prospero_probe.py` — **PROSPERO registry probe** (international prospective register of systematic reviews; POST `https://www.crd.york.ac.uk/PROSPERO/api/search`). Feeds the topic-selection duplication/novelty judgment. **P2 归一（2026-11-03）**：检索**执行**层复用 ct-literature 的 `fetch_prospero`（公开检索路径 POST + 自造 `prospero-auth-token` 头，由本模块反向移植过去并实测：PD-1 主题 1479 条）；本模块只保留**检索式构造**（`_candidate_terms` / `_clean_words` / PICOS 前置 / 中文翻译）与**判读**（探活 / 错误信封 / SPA 兜底 / 降级口径）。不可用时回落本模块 `_search`（R1 豁免，§20.19.7 红线 2）。返回新增 `engine` 字段（`ct-literature` | `local`）。Third-party deps: none (stdlib only).
  - `adapters/topic_landscape_probe.py` — **topic evidence-landscape CLI probe** (offline research tool; `PRESETS` + `--ids`). **P2 归一（2026-11-03）**：`epmc()` 执行层改用 ct-literature 的 `fetch_europepmc`（复用 P1 加载器），并经 `_project_epmc_native()` 投影回 Europe PMC 原生形状（`journalInfo.journal.title` / `pubYear` / `abstractText`），展示层 `journal_of` / `show_hits` / `show_ids` 契约不变。不可用时回落 `_epmc_local`（R1 豁免）。
  - `adapters/registry_probe.py` — **ClinicalTrials.gov registry probe** (public unauthenticated v2 REST API, `https://clinicaltrials.gov/api/v2/studies`). Feeds the topic-selection crowding dimension (registered-trial counts). **P3 归一（2026-11-03）**：检索**执行**层（HTTP/重试/解析/totalCount）复用 ct-registry 的 `search_ctgov.search()`（经 `query=` 传入本模块构造的检索式）；本模块只保留**检索式构造**（`_normalize_ctgov_term` 的停用词表 + 核心词 AND 归一化）与**判读**（`status` / `note` / 拥挤度口径）。不可用时回落 `_registry_local_execute`（R1 豁免，§20.19.7 红线 2）。返回新增 `engine` 字段（`ct-registry` | `local`）。**反向移植**：ct-registry 的 `_fetch_page_urllib` / `_fetch_page_session` 已补 `timeout` / `max_retries` / `backoff`（默认值保持原行为不变），避免归一后丢失 429/5xx 退避重试能力。Third-party deps: none (stdlib only).
- **R engine (single source of truth)**: the canonical R engine + `run_task.R` dispatcher lives in the coze project (`src/r_engine/`) and is mirrored at `adapters/coze/src/r_engine/` (maintenance/dev-reference only; NOT a runtime fallback, NOT published). Developer R-engine maintenance commands live in `adapters/coze/DEV.md` (git/clawhub-ignored, not published). There is no local-R reference code: the historical `adapters/_dev/local_engine.py` was deleted on 2026-09-01 per the architecture end-state principle (coze is the sole compute source of truth).
- **Directory layout**: `scripts/` = pure-local Python; `adapters/` = compute exit layer; `adapters/coze/src/r_engine/` = coze-project R engine mirror (maintenance/dev-reference only; git/clawhub-ignored); `adapters/_dev/` = dev-only reference code (git/clawhub-ignored, not published).

### 6. Published Application (WorkBuddy Sites)

The workbench is published as a WorkBuddy online app. **When re-publishing, always reuse the existing `appId` to keep the share link stable — never create a new app.**

| Item | Value |
|---|---|
| Share link | `https://meta.app.workbuddy.link/` (alias: `https://meta.app.workbuddy.host/`) |
| domainPrefix | `meta` |
| appId | `wbapp_hNZl928SI6wByvJt2COtcC` |
| sandboxId | `a3c70e48be8f45019845b76383334bfc` |
| Runtime | Python (`pip install -r requirements.txt` + `python main.py`) |
| Deploy directory | `meta-workbench-app/` (23 files: `main.py` + `adapters/` + `requirements.txt`) |

### 7. Interactive Menu / Navigation / 交互菜单
- **Triage**: classify user's first message as Simple / Complex / Vague.
  - **Simple**: single, specific intent (e.g., "pool OR from these 5 studies", "convert d to logOR") → skip menu, go directly to analysis.
  - **Complex**: multi-decision / multi-parameter (e.g., "design a network meta with 3 interventions, subgroup by region, check inconsistency") → present level-1 menu with "need more explanation" entry.
  - **Vague**: unclear what user wants (e.g., "I need meta-analysis help") → grill-me style branch questions, 1–3 per round.
- Menu structure mirrors level-1 (7 categories) → level-2 (sub-menus) from SKILL.md.
- Non-exclusive menu entries per the global interaction-guidance rules.
- **Framework alignment & pruning (2026-10-27)**: menu categories mirror the published workbench's five modules; entries without engine backing (ROBINS-I, RoB traffic-light plot, inconsistency heatmap, AI screening, PDF batch download, figure digitization, missing-data imputation) are removed — never offer them in chat (R engine returns `unknown_task`). **Manuscript/writing module (Block C + writing-advisor) is DISABLED in conversation** — workbench surface only; do not invoke `writing_advisor` (no `advise=True`). Detail → `references/interactive_menu.md` §2 banners.

### 7. Traceability (Grounding) / 溯源硬规则
- All factual/assertive claims must cite source: specific `ref-*.md` section or official guideline.
- If a claim has no verifiable source → mark `⚠️ official verify` and ask user to confirm against official text.
- Applies to: RevMan feature descriptions, Stata↔R mapping claims, statistical method recommendations.

---

## Dependencies / 依赖

### R packages (coze-side; optional for local dev/maintenance only)
```
# Core 15 (2026-08-19 baseline + 2026-08-30 metagear re-introduced for plot_PRISMA; esc/gridExtra/gemtc/rjags/multinma still removed)
metafor meta netmeta bayesmeta dosresmeta mada robumeta clubSandwich metagear
ggplot2 svglite forestploter jsonlite dplyr scales
# Optional 2 (guarded; missing → warning only)
ggrepel robvis
```
- **coze-side**: installed in the coze meta-analysis workflow (NOT by this skill). `bayesian_nma` (gemtc/JAGS) is a known env limitation on coze (no root); `esc` task is self-implemented (`.esc_convert`).

### Python (this skill)
```
# adapters/coze_client.py + scripts/i18n.py + scripts/generate_topic_report.py
# coze_client.py depends only on stdlib (urllib/json/os); no third-party packages.
# cairosvg: OPTIONAL, only when PNG output is requested (adapters/rendering.svg_to_png).
#           Default SVG output needs nothing. `pip install cairosvg` to enable PNG.
```

---

## Output Convention / 输出约定

Each analysis produces:
- `analysis_complete.R` — fully reproducible R script
- Forest plot (`.svg` + `.png`)
- Funnel plot, standard + contour-enhanced (`.svg` + `.png`)
- `results_summary.md` — structured results (effect, CI, I², τ², p-values)
- CSV data backup
- Optional: R Markdown / HTML report

SVG editing guide → `references/svg_editing.md`.

---

## Directory Structure / 目录结构

```
meta-analysis/
├── SKILL.md                       # Frontmatter + English body (published skill)
├── AGENTS.md                      # This file (self-improvement + agent rules, English)
├── README.md                      # English (top switch to README_zh-CN.md)
├── README_zh-CN.md                # Chinese (top switch to README.md)
├── LICENSE                        # MIT
├── requirements.txt               # Dependency manifest (default: zero deps; cairosvg optional for PNG)
├── assets/
│   └── icon.svg                   # Skill logo
├── scripts/
│   ├── i18n.py                    # ct-base shared: bilingual helper
│   ├── generate_topic_report.py   # Topic-selection report generator (pure Python)
│   ├── extract_assist.py          # Data-extraction assistant: scaffold/validate/stamp (human-in-the-loop)
│   └── extraction_guard.py        # Extraction verify gate, called by run_meta.py (blocks unverified CSV)
├── adapters/                      # Compute exit layer (§16.9): coze-only
│   ├── run_analysis.py            # Unified front door (coze only)
│   ├── coze_client.py             # Coze /run client (sole path)
│   ├── pdf_extractor.py           # PDF data extraction (v0.4.1, table + narrative templates)
│   ├── literature_probe.py        # In-skill Europe PMC dedup probe (zero deps)
│   ├── _dev/                      # Dev-only reference dir (git/clawhub-ignored, not published)
│   └── README.md                  # Adapter docs
├── adapters/coze/          # Coze project R engine mirror (maintenance/dev-reference only; not published)
│   ├── run_task.R                 # Dispatcher (task → stats + SVG), single source with coze
│   ├── meta_analysis_core.R
│   ├── advanced_functions.R
│   ├── effect_size_conversions.R
│   ├── network_meta_analysis.R
│   ├── stata_equivalents.R
│   └── setup_packages.R
├── references/
│   ├── language_policy.md         # ct-base shared: bilingual policy detail
│   ├── report_template.md         # ct-base shared: report skeleton
│   ├── interactive_menu.md
│   ├── data_templates.md
│   ├── revman_complete.md
│   ├── stata_to_r_mapping.md
│   ├── advanced_analysis.md
│   ├── single_group_meta.md
│   ├── survival_meta.md
│   ├── tsa_diagnostics.md
│   ├── diagnosis_meta.md
│   ├── bayesian_nma.md
│   ├── esc_robust_meta.md
│   ├── review_workflow.md
│   ├── r_packages.md
│   ├── citations.md
│   ├── references.md
│   ├── advanced_api.md
│   ├── svg_editing.md
│   └── purpose_zh.md
```

---

## Decision Records / 决策记录

### DR-2026-08-28 · Figure transport: keep per-file return, do NOT bundle into one archive
- **Decision**: coze returns figures as **separate S3 objects** (`figures[].url`, one GET each, downloaded + backfilled by `coze_client._fill_external_svgs`); **do NOT** switch to "bundle all figures into one file, split locally".
- **Why rejected (bundling)**: ① 4000-char truncation was already solved by S3 externalization — unrelated to 1-vs-N files; ② figures are tiny SVGs (~14KB forest, ~112KB for 8) so the saved round-trips are negligible vs. the cost of introducing unpack coupling + single-point failure + contract alignment; ③ bundling breaks the existing "fail-one-keep-rest" robustness (`run_task.R` `.safe_fig` + `_fill_external_svgs` which only marks `_svg_fetch_failed` on a per-figure download error, never aborts).
- **Only worthwhile optimization**: parallelize `_fill_external_svgs` downloads via `concurrent.futures` (keeps isolation, collapses RTT) — local-only, no coze-side change.
- **Scope limit**: applies to small text assets (SVG/JSON < tens of KB). Re-evaluate if figures become hi-res PNG / multi-MB, or if coze S3 enforces strict billing/rate limits.
- **Canonical record**: ct-base `docs/10-coze-engine.md` §20.7.

## 8. Upstream Orchestration & Extraction Guard / 上游编排与抽取守卫

- **Positioning (2026-08-30)**: meta-analysis is now an *orchestrator* covering the full Meta pipeline, not just the compute track. Upstream stages reuse existing modules and delegate retrieval to `ct-literature`:
  - ① Topic-direction judgment → `references/topic-selection.md` + `adapters/literature_probe.py` (in-skill Europe PMC probe); comprehensive retrieval delegated to **ct-literature**.
  - ② Literature retrieval/dedup → **ct-literature** (`ct_literature.py`, 6-source merge+dedup); meta-analysis only orchestrates.
  - ③ Screening/cleaning → `ct-literature` `screen_prisma.py` (machine) + agent-layer title/abstract judgment (`review_workflow.md §2`); PRISMA via `scripts/prisma_bridge.py`.
  - ④ **Data extraction (new)** → `scripts/extract_assist.py` (scaffold/validate/stamp) + `scripts/extraction_guard.py` + `adapters/pdf_extractor.py` (table + narrative templates, v0.4.1).
  - ⑤ Compute → existing `scripts/run_meta.py` (coze-only).
- **Extraction assistant (human-in-the-loop, never auto-feed)**: `extract_assist.py` writes a clean Type 1/2/3 CSV plus a sidecar `<csv>.provenance.json` with `verified_by_human=NO`. The agent/LLM reads full texts (OA or user-uploaded PDF→md) and proposes rows; `validate` checks schema/numeric sanity/NR markers; `stamp --confirm` sets `verified_by_human=YES` only after human review (source page/table recorded). Any unreported value → `NR`, never fabricated.
- **Extraction guard (red line)**: `extraction_guard.check_verified(data_path)` is called at the top of `run_meta.py` (before `build`). If a companion `.provenance.json` exists with `verified_by_human=False` → blocks with `META_STATUS=unverified_extraction` (exit 3). No companion → treated as a trusted hand-made CSV (allowed, with a note). `run_meta --trust-data` bypasses the guard (explicit user responsibility, only for confirmed-valid legacy/curated CSVs).
- **Seam trap (do not automate)**: `ct-literature`'s `included_records` (machine screen pass) ≠ `included` (human final). `prisma_bridge.py` forces `included`/`assessed`/`excluded_elig` as `[MANUAL]`; never map machine screen counts directly into the compute track.
- **PDF data extraction** (`adapters/pdf_extractor.py` v0.4.1, 2026-09-14): table + narrative templates for extracting meta-analysis data from PDFs. Templates: T_DICHOT, T_CONTINUOUS, T_EFFECT_TABLE, T_CONT_TABLE, T_FOREST_TABLE, T_META_TABLE, T_POOLED_EFFECT, T_SUBGROUP_EFFECT, T_OR_CI, T_HR_CI, T_RR_CI. Benchmarked on 78 real PDFs from `adapters/pdf_cache`. Human-in-the-loop review gate via `extract_assist.py`.
- **Discrepancy adjudication board (debugging tool, P2 2026-12-14)**: `scripts/review_board.py` renders A/B/C discrepancy records into a single-file HTML board with **verbatim source quotes + original table images + source links** per record, so a human can adjudicate "attribution correct / wrong / unsure + should-drive-iteration + reason". Verdicts persist in browser localStorage (key = batch id), filterable, exportable JSON/CSV. Three input modes: `--data-js cases/p0_board_data.js` (the validated P0 board, 12 records), `--data-json <file>` (structured schema), `--csv <file>` (auto-wrap an attribution CSV). Template: `references/review_board_template.html`; `--key` controls whether verdicts are inherited (same key) or fresh (new key). Local-only, reversible, never published. **Use it whenever iteration needs human adjudication of attribution quality** — the board is the audit surface, not a data source; its verdicts never write `verified_by_human`.
- **Full-flow mode entry (`@skill` trigger)**: when the user invokes meta-analysis with a full-flow intent (`系统综述全流程` / `systematic review workflow` / `从检索到meta分析` / etc., see SKILL.md `triggers`), follow `references/systematic_review_fullflow.md` — a 5-stage playbook (Stage 0 launch gate → ① topic → ② ct-literature retrieval → ③ screening+PRISMA → ④ extraction → ⑤ compute) with two non-skippable human gates (Stage 3 final `included` count, Stage 4 `stamp --confirm`). It does NOT add a new `classify.py` task class; it sequences the existing topic + compute tracks.

## Deploy Retest Gate (mandatory before publish / deploy)

**Freeze check FIRST**: before any publish attempt to GitHub → SkillHub → ClawHub, run `python adapters/publish_guard.py` — exit code 2 means a dev-period publish freeze is active (`adapters/DEV_POLICY.json`) and publishing is blocked; do NOT proceed and do NOT bypass it. This check is part of the gate, not optional advice.

**Mandatory before publishing / deploying** to GitHub → SkillHub → ClawHub: run `python tests/deploy_retest.py` (`--live` to actually hit the network; publish allowed only on all-green). This gate strictly verifies that the coze response is **genuinely valid** (HTTP 200 ≠ success; it rejects `status=ok` empty shells / `NaN` / no-figure (svg/url) false greens — coze externalizes SVG to S3 `url`, so a present+reachable `url` counts as a valid figure), writes `tests/deploy_retest_report.json`, and exits non-zero on any failure to block publishing. Use `--mock` for local logic self-check (no network) and `--offline` for envelope-contract validation. Full rules and red lines → `references/deploy_retest_gate.md` (moved into the published package on 2026-11-11; the former `outputs/` copy was ignored and therefore a dead link after install).

## Workbench UI Detail Self-Check (mandatory before publish; aligns ct-base §21)

> The topic-assessment UI has repeatedly shown detail defects even after multiple automated checks (copy drifting from backend logic, a seemingly redundant button silently dropping PICOS, ambiguous toggle names, missing-dimension placeholders with no guidance). The unified spec and machine-check list live in ct-base `references/workbench_ui.md` §21. After every change to this skill's workbench, in addition to the coze regression gate (SKILL.md §8.5), run the following UI detail audit:

1. **Copy vs. code**: if a topic-box / PICOS hint claims "what the system will do" (e.g. "you can write `P:…` directly"), grep the backend logic (`adapters/block_a.py:_infer_picos` etc.) and verify live — meta-analysis `_infer_picos` only splits on semicolons and does **not** parse `P:/I:` labels, so the topic-box hint must not invite users to write labels (the structured entry point is each page's "PICOS enhancement" collapsible block).
2. **Similar controls → read the handler**: the result-page "✓ Confirm PICOS and re-assess" (`confirmPicos`) and "↻ Re-assess" (`reassess`) must each be checked against the DOM range they read — the former reads `result`, and the latter must also read `result` (an old `↻` silently dropped `result` edits; already fixed); before declaring one redundant, disprove it with real input.
3. **Self-explanatory labels**: the PICOS bilingual toggle is named "显示中英文对照" (not the vague "中英对照").
4. **Placeholders give examples**: missing-dimension placeholders use the `PICOS_EG_ZH/EN` examples ("e.g. …"), never a bare "to be filled".
5. **Dynamic-DOM live browser test**: all of the above must be asserted on real values after a full Playwright interaction path (missing-dimension placeholder = example, red-border class present, still correct after switching language); never rely on static grep or jsdom alone.

Full methodology + machine-check list (red lines / delivery gates / acceptance) → ct-base `references/workbench_ui.md` §21.

### Automated detail-check gate (executable; aligns §21 machine-check catalog)

> The main purpose of §21 is **automated bug checking**, not human review alone. The machine-check engine is the **ct-family shared engine**: `ct-base/scripts/wb_detail_check.py` (zero leaf hard-coding, single source of truth). It is delivered into this skill **by `ct-base/scripts/publish_inject.py`** at publish time — injected from the ct-base single source, **not hand-vendored** (see ct-base `SHARED_ASSETS`), so there is exactly one copy to maintain and no drift. This skill keeps only its **leaf-specific `scripts/wb_detail_check.rules.json`** (config injection; not part of the engine). Any FAIL = delivery forbidden.

- **Run (local dev, ct-base co-located)**: `python ../ct-base/scripts/wb_detail_check.py --root .` (run from the `meta-analysis` skill root; auto-locates this skill's `scripts/wb_detail_check.rules.json`; or `--html <path>` / `--rules <path>`). At publish, `publish_inject.py` injects the engine into `scripts/` so the published package is self-contained; `--clean` removes it afterward. Note this is a **different script** from the §18.3 structural gate `wb_ui_check.py` (C1–C7, with `--set-version`) — do not confuse or overwrite one with the other.
- **Implemented checks (§21.3.1)**: `C-detail-label` (vague name → FAIL), `C-detail-placeholder` (generic placeholder → FAIL / empty-state generic word → WARN), `C-detail-claim` (input-syntax promise WARN→FAIL), `C-detail-i18n-ph` (single-language static placeholder → WARN), `C-detail-scope` (form-state scope coverage → FAIL, rules-driven).
- **Rule-driven, reusable with zero engine change**: the engine knows none of meta's classes; `scope.selectors=[".picos-in"]`, `scope.values=["seed","result"]` etc. live in `wb_detail_check.rules.json`, enabled item by item. `C-detail-dupctl` (incl. `concepts` MC-overlap detection) **and** `C-detail-dupdst` are **enabled** for this skill (2026-11-01); `dupctl.concepts`/`dupdst` are rules-driven and need no engine change.
- **Layered word lists**: family-level default word lists are built into the engine's top constants; meta-specific additions go through rules.json `*_add` / `i18n_whitelist_force`.
- **Regression defense**: temporarily re-inject the "中英对照" label + a "待填" placeholder → 2 FAIL + 1 WARN block (exit 1); real `workbench.html` → 0 FAIL / 0 WARN (incl. scope, exit 0).
- **Live-test fallback** (items the script does not cover): dynamic DOM / similar controls silently dropping data / empty-state guidance — these "no-signal failures" still require the §8.6 item 5 Playwright live-browser assertion.

## Standard QA

> ⚠️ **Migrated to the unified test framework** (2026-10-29): meta-analysis's `tests/qa/` directory has been cleaned up. Testing is now handled by the CT-family unified `ctqa` framework (at `ct-base/testing/ctqa/`), configured in `ctqa.config.json`, entry point `python -m ctqa run --skill meta-analysis`. Implemented layers: **W0** (static analysis, incl. `wb_detail_check.rules.json` rule-driven checks) and **P3** (prompt fidelity, incl. `build_stage_payload` shallow-copy guard, outbound-envelope redaction, parameterized `sample_builder` sampling). Full spec → ct-base `references/workbench_ui.md` §23.

meta-analysis uses the ctqa framework's W0 + P3 two-layer automated tests as the **standard regression gate before publish / after refactor**:

- **W0 static layer**: `wb_detail_check.py` engine + `wb_detail_check.rules.json` rule-driven — covers UI details (label names / placeholder text / input-syntax promises / scope coverage, etc.).
- **P3 prompt-fidelity layer**: offline replica of the outbound pipeline, covering placeholder/literal leakage, literature truncation, k self-consistency, i18n structure, and `build_stage_payload` not mutating the caller's env (a real-bug sentinel; coze_client fixed 2026-10-28).

> Historical value: P3 caught and located a real bug — `coze_client.build_stage_payload` shallow copy + `.pop` (the multi-stage pipeline lost `sm` normalization from stage 2 on, so the R engine fell back to default OR / errored) — fixed 2026-10-28.

### Dual-path extraction & full measure coverage (2026-12-14, user directives)

Three user rulings implemented in `adapters/pdf_extractor.py` + `scripts/dual_path_fusion.py`:

1. **Narrative extraction + table-first arbitration** — `_N_DICHOT` now matches both `12/14 (86%)` and reversed `86% (12/14)` (the latter was a whole-class miss in PLOS/ASM papers). Narrative counts surface as **single-arm candidates** (no arm-direction guessing). `arbitrate_table_over_narrative()` implements the ruling "table wins on conflict": same-page table 2×2 vs narrative count mismatch → table value retained, conflict recorded in `_review.conflict`, narrative candidate marked `superseded_by_table`. Never changes numbers, never raises confidence, never bypasses the human gate.
2. **Full effect-measure coverage** — `EXTRACTION_TEMPLATES` adds ARR / RD / SMD alongside HR/OR/RR/MD; `_effect_from_match` now uses an **explicit ratio whitelist** {HR,OR,RR} for `ln` transform (linear measures ARR/RD/SMD/MD keep raw `te`, `sete=(hi-lo)/3.92`). NNT/NNH added to coarse candidates only (no CI → cannot enter the te/sete track). Regression R3 guards correct transform per measure.
3. **Dual-path fusion** (`scripts/dual_path_fusion.py`) — Rule path is the ONLY numeric source (verbatim location, 2×2 checks, table-first arbitration). LLM path does **semantic-only** judgments: independent-study label (reusing `llm_verify` conservative prompt) and ambiguous-header attribution (ARM_COMPARISON / MULTI_ENDPOINT / STUDY_CHARACTERISTICS / UNKNOWN), emitting no numbers. Fusion: rule-verified rows pass without LLM; needs_review rows get LLM semantic assist; **disagreement or LLM-unavailable → human arbitration** (never silent pass). Emits `agreement_rate / llm_assisted / human_arbitration` metrics. Never writes `verified_by_human`; `extract_assist stamp --confirm` remains mandatory.

### Two-track conservatism vs. full-delivery (2026-12-15, user clarification — MANDATORY)

> User explicitly separated two directions that must NOT be conflated. This resolves prior over-filtering at delivery time.

- **Track A — rule optimization / debugging (be conservative)**: while *designing/refining extraction rules*, prefer precision. A suspicious extraction must be **rejected rather than mis-constructed** (e.g. `_frac` anchoring, outcome-word gates, baseline gates, `allow_backinfer=False` by default in main `extract()`). This is where "宁可拒绝，不误造" applies. Regression gates (R1–R23) protect this track.
- **Track B — formal delivery to user (push everything)**: when *presenting results to the user*, push **ALL available information** — including low-confidence, single-arm, n(%) candidates, 0%, subgroup, timepoint, baseline, cross-study summary rows — with neutral **category + confidence + source** labels, and let the **user decide include/reference/exclude**. NEVER pre-emptively drop a table here just because a conservative rule would reject it. The user's words: "把所有可用的信息全部都推送到用户面前，让他来加以筛选确认".
- The two tracks are **independent**: conservative rules govern *what the machine asserts*; full-delivery governs *what the human sees*. Do not use a Track-A rejection as a Track-B filter. Where a table was rejected by rules, surface its raw source + all harvestable candidates and mark the reason, so the user can overrule.
- Implementation pattern: rule path stays conservative & unchanged; add a **separate delivery view** (wide scan, no outcome-word gate, neutral category labels, four-way user verdict). Example: `p0_silver_standard/build_full_delivery.py` → `d_full_delivery.html` (all 12 D-item tables surfaced; earlier "skipped/no_4way/baseline" tables now show their n(%) candidates with include/reference/exclude/pending verdicts). `signed_by` stays empty — never fabricate a human signature.
- **Audit-layer landing (2026-12-15)**: `scripts/audit_extraction.py` adds a read-only `delivery_view` per table (verbatim rows + loose n(%)/n-N candidates + neutral category + needs_human) for rejected/quarantined tables, **without changing any status/reason** (626 tables, status_counts identical before/after → zero rule regression; 250 full delivery views). `p0_silver_standard/build_audit_delivery_html.py` → `audit_delivery_board.html` surfaces all 250 with four-way human verdicts. Report: `p0_silver_standard/audit_delivery_report.md`.
- **Prompt-layer landing (2026-12-15)**: the two audit prompts were upgraded to v2 **without loosening any pass gate** — `llm_verify.SYSTEM_PROMPT` (conservative-v2-dualtrack) emits neutral `category` (11-term vocabulary) + `confidence` alongside STUDY/REJECT, and both kept *and* rejected rows carry `_llm_category/_llm_confidence` into the recoverable CSV; `dual_path_fusion.HEADER_SYSTEM_PROMPT` (header-v2-dualtrack) emits `confidence` and states "classify structure only, never decide include/exclude", with `fuse()` adding `delivery_label={kind,confidence,needs_human}`. Both keep v1 prompts as对照; old JSON (no new fields) falls back to `other/low`. Regression R24/R25 (33/33 total). See `p0_silver_standard/rule_prompt_optimization_report.md`.

### Extraction-rule regression gate (mandatory after any extraction change)

> Added 2026-12-14 (P2, user-adjudicated A1/A2/A3). Any edit to `adapters/pdf_extractor.py` or `scripts/extract_assist.py` **must** run this gate before publish / before the data enters the compute track. Exit code 1 = fail-closed (never bypass with `--yes`; this gate has no human-override path by design).

- **Run**: `python scripts/extraction_regression.py` (`--json` for machine-readable, `--list` to enumerate). Exit 0 = all pass, 1 = regression. 19 cases (as of 2026-12-14): A1/A2/A2b/A3/A6/A7 (adjudicated structural defects) + REG-K/REG-P (no-degeneration) + R1 (reversed narrative fraction **+ arm-label evidence**) / R2 (table-first conflict) / R3 (all effect measures + transform) / R4 (dual-path fusion) / R5 (silver detector recognizes n/N (pct) fractions) / R6 (ARD/RD negative estimate + negative CI extracted once, linear raw te) / R7 (count-type event/non-event two-arm table restored, no false construction) / R8 (n(%) two-arm outcome table: complementary layers + aggregate-column exclusion + explicit-n denominator only) / R9 (header `n=` accepts full-width parentheses and `＝`) / R10 (header `n = 63` without parentheses, `groupn = 60` run-together) / R11 (estimate+CI like `0·8 (0·6–0·9)` must NOT be read as n(pct)) / R12 (subgroup-stratified tables tagged `subgroup` + `needs_review`, never merged as independent studies). **36 cases total** (R21 pct backinfer unique / R22 context-n priority+conflict / R23 backinfer-off-by-default / R24 dual-track prompt v2 structure / R25 fusion delivery_label / R26 audit loose candidates 8 forms + confidence layering + hits backward-compat / R27 loose-candidate `disp` formatted by kind — never concatenate `2(3.3)`→`23.3` or `5.58±2.12`→`5.582.12` / R28 loose-candidate column location: every candidate carries col_idx/col_header/arm_role, header-in-first-data-row recognized). (R20 = t_pct_two_arm arm-prefix grouping: same-n multi cols = grade subcolumns -> pick common Any-grade or reject; different-n = stratum×arm -> first stratum's 2 cols; >2 groups = multi-arm -> reject)
### Measure-type validation & silver-detector fraction fix (2026-12-14, user directive)

- User asked to validate/train extraction by measure type (OR / RR / ARR): find one Meta per type, harvest its source RCTs, evaluate. New tool `scripts/measure_validation.py` runs real JATS RCT full texts through `pdf_extractor` templates, quantifies table-structure precision (correct_hit/correct_skip/FP/FN) and effect-measure transform correctness (ratio→ln, linear→raw), and emits `validation_metrics.json` + a `review_board.py`-ready `board_data.json` (eval-set only; never writes `verified_by_human`). Discovery tool `p0_silver_standard/probe_measure_rcts.py` (outside the skill, working dir) harvests candidates.
- **Real defect found + fixed**: silver detector `silver_pipeline.FRAC_RE` required a bare `n/N`, so true 2x2 cells written as `212/270 (78.5)` were silently skipped as non-data tables — while `t_dichot` extracted them correctly (ai=212/ci=120; same row also carries RR/OR/RD). `FRAC_RE` relaxed to allow an optional trailing parenthetical pct/CI. New regression **R5** guards this. Injecting the old regex flips R5 to FAIL with exit 1 (fail-closed verified).
- **ARR/RD negative-effect defect FIXED (2026-12-14, user-adjudicated)**: narrative ARD/RD such as `The overall ARD ... was estimated to be -0.18 (95% CI: -0.210, -0.15)` was missed (0/17). Dual root cause: (1) generic `_effect_re` gap≤6 chars / no negatives / forced `95% CI` adjacency; (2) `_effect_from_match` hard `lo>0` + log-based sete rejected negative CIs even if matched. Fix: dedicated `_rd_effect_re(label_alt)` with ≤70-char description (no period, no cross-sentence), negative values, bracket CI, ARD abbreviation, `per 1000` tails; ARR vs RD labels made **mutually exclusive** to avoid double-capture. `_effect_from_match` now splits ratio {HR,OR,RR}=ln vs linear {ARR,RD,MD,SMD}=raw te + `(hi-lo)/3.92` and allows negative CIs for linear measures. Real paper PMC11251938: 0 → 6 effects (negative values preserved); regex 8/8 positives, 0/8 false positives. New regression **R6**; injecting the bug flips R6 to FAIL with exit 1. Verdict record `PMC11251938_ARR_GAP` marked fixed.
- **Count-type two-arm tables FIXED (2026-12-14, second round)**: Path correction — prior probe searched *articles mentioning* OR/RR (mostly reviews, 14/15 no 2×2). Correct path: lock real `PUB_TYPE:"Meta-Analysis"` → parse its `<ref>` for `ext-link/pmid|pmcid` (RR/ARR style) or `pub-id/pub-id-type` (OR style, both JATS flavors) → harvest included RCTs with PMCID → validate extractor on RCT full text. New `t_count_two_arm()` handles tables giving **plain integer counts** per arm (Gandhi 2024 PMC11075141 Table 3: `FRI present|0|2`, `FRI absent|44|42`, `Total|44|44`), which `t_dichot` rejects (no `n/N`). It requires an explicit event-word row + non-event/Total row for denominators and refuses tables lacking event words (baseline demographics / stratified continuous → 0 false constructions). Restores `0/44 vs 2/44` exactly and marks `needs_review` (arm order unverified). `detect_four_cell` gained row-level count detection so the silver detector agrees. New regression **R7** (15 cases total). **Deliberately NOT done**: auto-pairing narrative two arms (zero-hallucination red line — only `payload.arm_hint` evidence is attached, pairing stays human/LLM); auto-restoring timepoint×stratum tables (needs clinical judgment on primary endpoint → high false-construction risk).
- Known limitation (recorded, not fixed): many RCTs report binary outcomes as `n (%)` strata (e.g. `0.8 to 1.1 | 5 | 18.5% | 1 | 5.0%`) or bare percentages rather than `n/N` or event/non-event rows. Restoring these needs endpoint/stratum selection — out of scope by design (prefer miss over error).
- **n(%) two-arm outcome tables FIXED (2026-12-14, third round)**: `t_pct_two_arm()` handles cells like `43 (66.1)` with a header carrying explicit `(n = 65)`. Three gates keep it honest: (1) **outcome-word gate** — table must mention infection/SSI/bleeding/complication/mortality/blister/etc.; baseline tables (sex/age/comorbidities, ≥2 baseline hits with no outcome word in header) are rejected (verified: Acosta-Olivo Table 1 Female/Male → 0 rows); (2) **explicit-n denominator only** — `a/pct` back-calculation is NOT trusted (`2 (3.3)` implies 61 but true n=65; rounding + small-n amplification), so a missing header n downgrades to a single-arm candidate instead of guessing; (3) **aggregate-column exclusion, two paths** — header word (all/total/overall/combined) and n-equals-sum-of-others (Gillespie 2021 `All (n=2035)` correctly skipped → `75/1017 vs 99/1018`). Complementary layers (`<30 mL` + `>=30 mL` ≈ n) restore a full 2×2; single-layer with header n derives non-events as `n - events` (deterministic, not a guess). Real results: 43/65 vs 41/64 and 75/1017 vs 99/1018 and 40/996 vs 23/983. New regression **R8** (16 cases total); removing the header-word exclusion flips R8 to FAIL with exit 1 (discrimination verified). **Still NOT done**: timepoint×stratum sequences (PMC10522254 POi/PO7/PO90) need primary-endpoint judgment; vaccine trial outcomes usually live in text/forest plots, not tables (3 RSV RCTs had 0–2 baseline-only tables).
- **5 consecutive rounds (2026-12-14, rounds 1–5)**: Four real gaps found and closed from fresh harvests, plus one methodology correction.
  - **R1 full-width headers**: `（n=65）`, `(n＝65)`, `干预组（n=65）` missed → table downgraded to single-arm. `_HDR_N` now accepts full-width parens/equals. **R9**.
  - **R2 bracket-less headers**: real DVT outcome table (PMC13105928) wrote `Early group n = 63` and `Late groupn = 60` (run-together, no parens) → 0 rows. Parens now optional while `n`+`=` stays mandatory. Restores `11/63 vs 23/60` (self-consistent: 11/63=17.46≈17.5, 23/60=38.33≈38.3). Outcome-word list also gained `dvt/vte/pe/pulmonary embol/deep vein/thromboembol/anticoagul/haemorrhag/stroke/血栓/栓塞`. **R10**.
  - **R3 study-design classification (methodology fix)**: title-keyword filtering (`randomi|trial|placebo`) harvested reviews and cohorts as "RCTs". PMC13105928 has real 2×2 data but its abstract says *retrospective cohort study* — reporting it as RCT validation would be false. New `scripts/study_design.py`: pubTypeList `Randomized Controlled Trial` (authoritative) → rct; else abstract cues (`randomly assigned` → rct; `retrospective cohort|case-control|cross-sectional` → observational; `systematic review|meta-analysis` → review); else unknown. Verified on 10 samples (8 rct / 1 observational / unknown rest). **Always label the design of every validation sample.**
  - **R4 estimate+CI is not n(pct)**: GBD-style `0·8 (0·6–0·9)` / `1600 (300–7800)` must never be read as event count, even when the header has `(n=1000)`. Gate: the parenthetical must be a single percentage ≤100, not a `lo–hi` range. 4 variants verified rejected; true `n(%)` control still parsed. **R11**.
  - **R5 stratified re-validation** (24 samples / 60 tables / 115 effects): complete 2×2 = 4 from **rct**, 1 from **observational**, 0 from unknown. Stratifying by design is what keeps the "RCT validation" claim honest.
  - New reusable tools: `scripts/study_design.py` (design classifier) and `scripts/round_pipeline.py` (search → fetch Meta → parse included refs → fetch RCTs → failure-mode stats).
- **Subgroup tables must not be merged as independent studies (2026-12-14, post-batch finding)**: PMC3704267 (smoking-cessation RCT) Table 4 reports abstinence **by subgroup** — `Men (%) | 265/659(40.2) | 28/601 (4.7)`, then `Women`, age bands `40~/50~/60~`, income/education `High/Middle/Low`, `Yes/No` for alcohol/comorbidity. Extraction numbers are correct (265/659=40.2% self-consistent) but the 31 rows **share the same participants**; merging them as separate studies would multiply-count and artificially inflate precision. `t_dichot` now tags such tables `analysis_type="subgroup"` + `confidence="needs_review"` using two conservative cues (mutually exclusive label pairs Yes/No, High/Middle/Low, Male/Female; or ≥3 numeric range groups). No numbers changed, no confidence raised. Effect on the 32-sample pool: independent 2×2 stays **5**, with **31** subgroup rows quarantined instead of being merged. Regression **R12** (20 cases total) includes a negative control (true outcome table Infection/Bleeding must NOT be tagged).

- **Covered adjudicated defects**: A1 multi-endpoint columns (LN/Lung) must NOT be mapped as experimental/control (`t_dichot` returns 0 rows); A2 `_arm_columns` marks `colmap=rejected_multi_endpoint`; A2b `t_multi_endpoint` splits into one row per group×endpoint with endpoint labels; A3 self-control semantic gate present in `validate`; A6 per-animal score table (Thom 2012) must be skipped, not mis-mined into 2×2; A7 transposed endpoint table (Ameni 2010, rows=groups / cols=endpoints / cells `n (%)`) must be skipped rather than mis-mined; plus REG-K / REG-P no-degeneration checks for legal 2-arm and positional-fallback tables.
- **Fixtures**: Parlane 2014 Table 2 verbatim structure (PLOS ONE official table image verified) + Thom 2012 Table 1 per-animal structure (PMC3416081) + Ameni 2010 Table 2 transposed structure (PMC2953002) + two legal control tables. Real-data grounded, not synthetic.
- **Known sentinel**: injecting `return False` into `_looks_like_multi_endpoint` flips A1/A2/A2b to FAIL with exit 1 (verified 2026-12-14) — proves fail-closed works.

## Changelog Sync / 变更日志同步

Version history is kept in the in-package `CHANGELOG.md` **and** the published release notes (SkillHub / ClawHub / GitHub). The in-package file was restored on 2026-11-20 to satisfy ct-base F11/F13 hard gates; the earlier "3 MB unpacked limit" note was a working-tree-only rationale with no traceable gate or spec in this repo, and is therefore superseded. All version bumps must still bump `SKILL.md::version`; security-related fixes are mandatory release-note entries.

- **Fetch strategy upgraded + coverage 7.9% -> 100% (2026-12-15)**: `scripts/fetch_batch.py` — NCBI efetch **multi-ID batch** (10 IDs in 1.9 s vs EPMC fullTextXML 17 s/article), `prescreen()` (EPMC batch metadata -> trial/review/other), exponential backoff (429/500/503 -> 2/4/8 s, single-thread — concurrent 6 hit 429), fallback chain efetch batch -> single efetch -> EPMC fullTextXML, `fetch_log.json`. Constraint: `allow_skip_review` defaults **False** (production must fetch every item; skipping reviews only in internal iteration). Two pitfalls fixed: efetch `<article-id pub-id-type="pmcid">` (not `pmc`); `_frac` must also accept `2.45 (35/1430)` (`%(n/N)`) form. Result: 57 items backfilled in 13.4 s, coverage 5/63 (7.9%) -> 63/63 (100%), samples 32 -> 89. Dual-channel equivalence verified on 5 articles: table count 5/5 MATCH, extracted 2×2 5/5 identical.
- **4 defects exposed by coverage-100% audit, all fixed (R13)**: (1) `_frac` matched `1707/64.7 ± 12.5` (N/mean±SD) as `(1707,64)` — false 2×2 (PMC10125930 T1); now anchored, rejects ±/mean/sd and `events > total` (`29/21` PMC3872300). (2) `t_pct_two_arm` took `Absent 34/40` as the event (true event Present 6/40, PMC11416178) — complement-layer direction now follows label (Absent/No/Negative -> swap). (3) `episodes /100` (incidence; numerator is episodes not persons, PMC7299433) — t_dichot rejects. (4) `t_count_two_arm` lacked an outcome-word gate: `Present`/`Yes` rows in a demographics table produced `10/11 vs 23/32` (PMC10997718 T1) — now requires an explicit outcome word in the table (FRI added). Post-fix: 32 independent 2×2 from 15 articles (T_DICHOT 16, T_PCT_TWO_ARM 14, T_COUNT_TWO_ARM 2), 169 real effects (OR 85 / RR 60 / HR 11 / ARR 11 / SMD 2). Remaining known gaps: `study` labels mostly empty (fragment_rejected), PMC7299433 12 rows are timepoint sub-analyses not flagged subgroup, PMC12670925 age strata not flagged, multi Yes/No pairs in one table only first pair extracted, all 32 still need human sign-off.

- **Sign-off burden cut (2026-12-15)**: 32 independent 2×2 records live in only **18 tables** (16 single-row + 2 multi-row: PMC7299433 T4=12 rows / PMC12670925 T3=4). New `scripts/review_sheet.py` groups by (PMC, table) and tiers on `_meta.verify` evidence: **A** = strong evidence + single-row table (16 tables, candidate for 20% sampling, ~3 sampled); **B** = strong evidence but multi-row (1 table, ONE primary-endpoint/timepoint adjudication); **C** = weak/conflicting evidence (1 table, PMC12670925 — pct conflict exposed: 93/192=48.4% vs reported 51.8, 14/36=38.9% vs 39.9). This is a table-level decision list, not manual sign-off of 32 individual records; `verified_by_human` is still required for any human signature and human can override. Outputs: `review_sheet.md` / `review_sheet.json` / `signoff.json` (templates). All 32 records still carry `needs_review`; no record is `verified_by_human` — tiers only say what needs checking.

- **Four leftovers fixed (2026-12-15)**: (1) `narrative_effects(pages, article_label=None)` — when fragment guard rejects a study label, fall back to article-level label from `measure_validation.article_label(xml)` ("Surname Year", e.g. `Zarghami 2019`, `Acosta-Olivo 2024`); non-P effects now all carry a study name. (2) `t_dichot` marks `analysis_type="timepoint_series"` when row labels repeat (PMC7299433 T4: `Day 0 to 90, % (n/N)` ×3 …) — same participants, not independent. (3) age-strata subgroup detection (`≤6 months olda` — footnote letters, no `\b` trailing) → PMC12670925 T3 flagged `subgroup`. (4) `t_count_two_arm` rewritten to scan all Yes/No pairs with block headings as study names — PMC10997718 T4 goes 1→3 records (Complications 4/11 vs 4/32, Adherence 10/11 vs 31/32, Recurrence 2/11 vs 0/32), PMC11075141 unchanged. Audit now shows `extracted_4way` 16 + `extracted_quarantined` 3; review_sheet 18 records/16 tables → A15/B1/C0; signoff merged (15 carried, PMC10997718 partial-sampled). **Incident**: an over-broad slice (`index('def t_dichot_split')`) deleted ~1500 lines; restored from `/tmp/pe12.bak` + re-applied 3 `t_pct_two_arm` patches (R13 direction + verify/reported_pct); regression 23/23 confirms. Lesson: slice with short anchors, not next-def name.

- **10-round autonomous iteration (2026-12-15)**: R1 `_flatten_thead` expands multi-row thead with colspan/rowspan (74/70/58 of 329 tables affected; headers now like `RSVPreF3-Mat (n = 113) | n`). R2 new `t_sep_pct_two_arm` for per-arm separate n/%/CI columns. R3 `t_pct_two_arm` takes denominators from a `Total …` data row and accepts group-only headers (still pct-verified). R4 outcome-word list extended (sepsis/jaundice/hypoglycemia/respiratory distress/nicu/…). R5 `t_pct_two_arm` returns all single-layer outcome rows (complement pairs grouped). R6 `_GLAB` extended (standard/npwt/…). R7 time-block tables (POD/day/week headings with different block N) restricted to first block + `timepoint_series`, `Total` labels skipped, duplicate labels marked; category headings (Primary outcomes / Serious AEs) NOT treated as time blocks. R8 duplicate-label marking in `t_sep_pct_two_arm`. R9 narrative 169/169 non-P effects have study. Result: extracted_4way 16→17 (composition: +PMC11231799 T3 / +PMC11840647 T1 / +PMC5498990 T3; −PMC11416178 T3 / −PMC7856105 T2 to quarantine), review_sheet 86 records / 17 tables (A2/B15, all needs_review), quarantined 9 tables/153 rows, single_arm 9, pct_no_hdrn 3. Regression 23→25 PASS. Human-decision items consolidated in `p0_silver_standard/adjudication_table.md` (observational sources A1–A4: PMC11840647, PMC11231799, PMC10997718, PMC13105928; quarantined picks; multi-outcome selection; no-denominator policy; re-sign after table-set change). Report `iter10_report.md`.

- **Measure-balanced cycle (2026-12-15 Cycle-2)**: inventory over 109 articles (89 old + 13 SMD + 7 HR): narrative OR 85 / RR 64 / HR 38 / ARR 11 / RD 2 / SMD 2 / MD 1 / P 640. Fetched new samples: SMD meta PMC13766658 (insomnia digital, 29 trial refs -> 13 fetched) and HR meta PMC13748157 (7 fetched) into `p0_silver_standard/measure_round/{smd_rcts,hr_rcts}` via `fetch_batch`. Finding: HR trials report HR only in text (no table HR cols); continuous outcomes live in tables (narrative_continuous = 0 on SMD sample — no "mean difference…95% CI" phrasing in text). M2 fixed `t_continuous` baseline gate (Characteristic table with body 'outcome/change' wording produced false continuous records; now header-baseline-word & no header-outcome-word -> reject; row labels age/sex/bmi skipped) — R18 added, regression 25→26. Continuous templates produce 136 records on the new 20 (t_continuous 88 / t_cont_columns 42 / t_cont_table 6) but remain needs_review; old-89 t_continuous 242 noisy. Report `measure_balance_report.md`; adjudication F1–F4 added (new samples accept?, continuous 136 needs_review, HR narrative-only acceptable, old 242 discard).

- **Cycle-3 (2026-12-15)**: audit DIRS now include `measure_round/{smd_rcts,hr_rcts}` → 109 articles; extracted_4way 17→21 (new from HR sample: PMC10102835 T2/T3, PMC10925021 T1, PMC9459345 T3), quarantined 9→13, review_sheet 86→110 records /21 tables (A2/B19). Found & fixed R19: `t_sep_pct_two_arm` lacked an outcome-word gate → PMC12069742 TABLE 1 `Characteristic | WL (n=32) | %/N/Mean/SD` fabricated 14 records; gate rejects characteristic/baseline/demographic in header and requires outcome word (AE/SAE/MAE included; 12959198 keeps 52). Continuous completeness on new 20: t_continuous 88 se_ok, t_cont_columns 42 all sete=None (no n in header), t_cont_table 6 (4 ok/2 none) → se_ok 92 / se_None 44, all still needs_review. Report `cycle3_report.md`.

- **Cycle-4 (2026-12-15, material accumulation)**: fetched 4 measure metas' PMC refs (OR PMC13848451 16 / RD PMC13749457 37 / SMD2 PMC13844095 37 / HR2 PMC13774252 23) → 217 articles total. Narrative measure coverage now HR 123 / OR 108 / RR 85 / SMD 7 / ARR 11 / RD 2 / P 1169. New 4way 3 tables → 2 were false (grade-subcolumn tables PMC10305087 T3, PMC12522107 T3 picking two grades of same arm; 3-arm PMC6721896 T2) → R20 added: `t_pct_two_arm` groups columns by "|" prefix; same-n multi columns are grade subcolumns (pick common any grade/all/overall/total or reject); different-n columns are stratum×arm (take first stratum's 2 cols, keeps PMC10102835 T2/T3); >2 groups without same-n = multi-arm reject. Also fixed [1,1] normal 2-arm headers being rejected. Result: 4way 22, quarantined 13, review_sheet 142 records/22 tables, regression 28/28. Report `cycle4_report.md`, adjudication F5 added.
