# meta-analysis

- **English guide** → [README.md](https://github.com/medstatstar/meta-analysis/blob/main/README.md) · **中文指南** → [README_zh-CN.md](https://github.com/medstatstar/meta-analysis/blob/main/README_zh-CN.md)

<div align="center">
  <img src="assets/icon.svg" width="240" height="240" alt="meta-analysis logo"/>
</div>

> **Meta-analysis for clinical researchers** — no coding, no commands. Describe your analysis in plain language in a chat and the skill runs the whole workflow (pooling, figures, report) for you; results follow your system language (Chinese or English). You can request the full reproducible R code at any time. Installation is optional — the web workbench offers the same analysis engine without setup.

<p align="center">
  <img src="assets/screenshots/en/01-home.jpg" width="100%" alt="meta-analysis Workbench home page (English UI)">
</p>

## Who This Is For

Whether you are pooling evidence, running a systematic review, or learning evidence-based methods, this skill fits — especially for:

- **Anyone who needs to pool and compare study evidence** — medical, statistical, or regulatory roles at pharmaceutical companies and CROs;
- **Clinicians and nurses** conducting clinical research who need meta-analysis / systematic-review support;
- **Students and researchers in evidence-based medicine** who want a structured way to do meta-analysis.

Two ways to use it:

- **Chat (install the skill)** — describe an analysis in natural language; the assistant runs it and returns results and figures.
- **Web workbench (no install)** — visit **https://meta.medstatstar.com/** for the interactive workflow: topic assessment, literature retrieval, screening, PDF download, data acquisition, and pooling.

---

## 1. What You Can Do — Scenario Index

Each row is a typical clinical scenario with a line you can copy verbatim. The index is the full capability list; the case collection below shows a few representative examples in detail. Interactive, stateful page tools are marked 🌐 **web workbench only** — they are not available in the installed chat skill.

> **📌 Alignment with the five workbench modules**: **Topic Assessment**, **Literature Prep** (retrieval / screening / PDF download / data acquisition — 🌐 web only), **Meta Analysis** (all pooling below, through the analysis engine), **Sample Size**, **Manuscript** (currently not offered).

### ① Systematic Review Workflow

| Scenario | Try saying in chat | 🌐 Web workbench — how to |
|:---|:---|:---|
| Topic feasibility check | "Judge my topic: efficacy of ×××" (real hit counts + 6-dimension verdict) | **Topic Assessment** → enter the topic → Assess topic → quick look (real hit counts + 6-dimension scoring) |
| Full topic report | "Produce the full topic-assessment report" (3-part / 15-section report) | **Topic Assessment** → enter the topic → run the full report; the complete 3-part / 15-section report is generated for you |
| Literature retrieval | — (web only; not available in chat) | **Literature Prep** → enter the topic → choose data sources (OpenAlex + PubMed, preprints / Cochrane optional) → Start flow → cross-database search + dedup + report |
| Title/abstract screening (PRISMA) | — (web only; not available in chat) | **Literature Prep** → after search, open the screening step → machine pre-screen → give a verdict on each record → PRISMA counts are produced automatically |
| PRISMA flow / checklist | "Generate a PRISMA flow diagram" / "Generate the PRISMA 2020 checklist" | — (available in chat) |
| Data extraction assistant | "Give me an extraction sheet to fill from the papers" (blank sheet → draft → **line-by-line human verification** → release) | **Data Acquisition** → upload PDFs → on-site extraction → review each row → submit to B1 |
| Automated data acquisition | — (web only; not available in chat) | **Data Acquisition** → upload a screening-verdict sheet or PDFs → title / DOI auto-recognition → reviewer → data confirmation → B1 (details in "Automated Data Acquisition" below) |
| Quality gate before pooling | "Run the quality gate" (k count / I² / missing bias check — red cards block) | — (available in chat) |
| Overclaim check | "Check whether the conclusions overclaim" | — (available in chat) |
| PDF batch download | — (web only; not available in chat) | **Literature Prep** → after search, open the PDF-download step → download in bulk → on the result page, export the PDF bundle, per-item checklist, and PRISMA search log |

### ② Pairwise Meta-Analysis

| Scenario | Try saying in chat |
|:---|:---|
| Binary (OR/RR/RD) | "Combine the OR across these 5 binary studies" |
| Continuous (SMD/MD) | "Pool the SMD of these 6 continuous studies" |
| Pre-computed effect sizes | "I have effect sizes and standard errors for 5 studies — pool them" |
| Survival (HR) | "Pool the HR across these studies" |
| Correlation (r→Zr) | "Convert these correlations via Fisher z then pool" |
| Single-group rate / mean | "Pool the incidence rates across these studies" |

### ③ Heterogeneity & Bias

| Scenario | Try saying in chat |
|:---|:---|
| Heterogeneity assessment | "I² is very high — help me assess heterogeneity" |
| Subgroup analysis | "Run subgroup analysis by region" |
| Meta-regression | "Run meta-regression on publication year and sample size" |
| Egger / Begg / trim-and-fill | "Check publication bias, run Egger's test and trim-and-fill" |
| Sensitivity / cumulative meta | "Run leave-one-out sensitivity" / "Run cumulative meta by year" |
| GOSH / Baujat / Drapery plot | "Plot a GOSH / Baujat / Drapery graph" |

### ④ Advanced Models

| Scenario | Try saying in chat |
|:---|:---|
| Frequentist NMA | "Run network meta with 4 interventions" |
| Bayesian NMA | "Run Bayesian network meta" (locally only — needs extra software) |
| Multilevel / multivariate meta | "Run a 3-level meta" / "Pool multiple correlated outcomes" |
| IPD meta | "I have individual patient data — run IPD meta" |
| Dose-response | "Run dose-response meta" |
| Survival meta | "Pool survival HR" |
| Trial sequential analysis | "Run TSA — see how many more studies are needed" |
| Component NMA / NMA ranking | "Run component network meta" / "Rank interventions: SUCRA and P-scores" |
| Diagnostic accuracy / incidence-rate meta | "Run diagnostic-accuracy meta" / "Run incidence-rate meta" |

### ⑤ Effect Size & Conversion

| Scenario | Try saying in chat |
|:---|:---|
| Mean/SD→d, t/F→d | "Convert mean and SD to Cohen's d" / "Convert a t value to d" |
| r→Fisher z, d↔logOR, OR↔logOR | "Convert a correlation to Fisher z" / "Convert OR to logOR" |
| Batch convert / NNT | "Batch convert SMD to logOR" / "Calculate NNT" |

### ⑥ Visualization

| Scenario | Try saying in chat |
|:---|:---|
| Forest / funnel plot | "Draw a forest plot, lancet theme" / "Draw a funnel plot with contour" |
| Bubble / GOSH / network plot | "Draw a meta-regression bubble plot" / "Draw the network graph" |
| League table / power curve | "Draw the NMA league table" / "Draw a power curve" |

### ⑦ Study Quality

| Scenario | Try saying in chat |
|:---|:---|
| RoB 2.0 / RoB 1.0 | "Assess risk of bias with RoB 2.0" (narrative assessment) |
| GRADE / CINeMA | "Do a GRADE assessment" / "Assess the NMA with CINeMA" |

### ⑧ Sample Size & Power

| Scenario | Try saying in chat |
|:---|:---|
| Required number of studies (K) | "How many studies for 80% power?" (🌐 **web only**: Sample Size module, leave K blank to solve) |
| Power back-solve / heterogeneity sensitivity | "Fix 8 studies — what's the power?" / "Scan I² from 0% to 90%" |
| All effect types / cluster design | "OR=1.5, 60 per study — how many studies?" / "Cluster-random, ICC=0.05 — how many clusters?" |

## 1.1 Supported Figures

The analysis engine renders **22 figures**. Pass the plot type in your request. `prisma_flow`/`prisma` and `rob`/`rob2` resolve to the same figure. RoB traffic-light (`rob`/`rob2`) is **currently unavailable** (no engine task); RoB 2.0 / RoB 1.0 are narrative assessments only.

| Figure | 中文名 | Purpose |
|:---|:---|:---|
| `forest` | 森林图 | Pooled effect-size summary |
| `funnel` | 漏斗图 | Publication-bias visual |
| `prisma_flow` | PRISMA 流程图 | Four-stage screening flow |
| `cumulative` | 累积 Meta 图 | Accumulated by study order |
| `baujat` | Baujat 图 | Heterogeneity contributor |
| `labbe` | L'Abbe 图 | Effect-consistency check |
| `radial` | Radial 图 | Radial heterogeneity view |
| `sucra` | SUCRA 排名图 | Intervention rank probability |
| `egger` | Egger 回归散点图 | Quantitative bias test |
| `contribution` | NMA 贡献图 | Design / comparison contribution |
| `loo` | 留一法影响图 | Sensitivity analysis |
| `gosh` | GOSH 图 | Heterogeneity pattern clusters |
| `bubble` | 气泡图 | Covariate–effect relationship |
| `netgraph` | 网络关系图 | Evidence-network structure |
| `dose_resp` | 剂量反应图 | Dose–effect relationship |
| `drapery` | Drapery 图 | α robustness |
| `sroc` | SROC 曲线 | Diagnostic accuracy |
| `tsa` | 试验序贯分析图 | Evidence sufficiency / required N |
| `power` | 功效曲线 | Statistical power |
| `influence` | 影响诊断图 | Single-study omission impact |
| `nodesplit` | 节点拆分图 | Local inconsistency |
| `trimfill` | 剪补法漏斗图 | Bias-corrected funnel |

## 1.2 Automated Data Acquisition — 🌐 Web Workbench Only

> 🌐 tools below live **only in the online workbench** at **https://meta.medstatstar.com/**. They are interactive, stateful page tools (PDF pool, reviewer, confirmation pages), not part of the installed chat skill. In chat you can request an extraction sheet and a human-verified draft, but not the interactive pool, reviewer, or confirmation pages.

| Capability | What it does |
|:---|:---|
| **PDF pool** | Upload a screening-verdict sheet or PDFs to build a reusable per-session pool; each item shows **file name + recognized title** on one row |
| **Auto title / DOI recognition** | From each PDF: read DOI **from the PDF content** → look up the title in the reference database by DOI → fall back to parsing the PDF text → file name stays visible as the last resort |
| **Clear PDF pool** | "Clear pool" removes all cached PDFs (irreversible); **new projects do NOT auto-clear** — existing PDFs stay reusable until you explicitly clear them |
| **Reviewer (screening sheet)** | Machine pre-screen + per-record human verdict; decided rows grey out; the per-study dropdown shows **DOI · recognized title**, recovered from the PDF even without a study list |
| **Reviewer data-capture fields** | Enter effect data as 2×2 cells **or** standard CMA names (`event_exp/n_exp/event_ctrl/n_ctrl`, two-arm `mean/sd/n`); both conventions are kept **as-is**, never silently converted |
| **Data-confirmation page** | Extracted rows are shown in **original scale** (e.g. HR 0.54 [0.40–0.75], matching the paper) for checking, while pooling uses the log scale; manually edited original values are written back internally. Empty spare columns are hidden and key columns widened |
| **Auto-derive effect from raw cells** | If a row has 2×2 cells or two-arm raw data but no effect/SE, the page derives them automatically (log for OR/RR/HR; native scale for MD/SMD), keeping the raw fields |
| **B1 pooled-result gate** | After confirming data, the flow **stops at the pooled-result page** for review before advancing to GRADE |
| **Upload reliability** | 2 MB per-PDF cap; gateway errors shown as clear HTTP status instead of a JSON parse error; uploads stay on the data-acquisition page |
| **Data downloads / result exports** | One-click downloads: **PDF bundle (with checklist)**, **per-item status checklist**, **PRISMA search log**, and **screening-verdict sheet**; the confirmation page also exports the checked rows as CSV |

> The human gate is unchanged — nothing enters pooling unverified.

---

## 2. Case Collection

> Cases are graded ★ basic / ★★ advanced / ★★★ professional. Each has **"You say"**, **"Assistant replies"** (numbers below are real engine outputs) and **"🖥️ Workbench"**. Values depend on your data. Representative cases only — the full capability list is in the Scenario Index above.

### ★ Basic

#### Case 1 · Binary meta (OR)

**You say:**

> Combine the OR across these 5 binary studies:
> A 30/100 vs 20/100; B 45/120 vs 30/120; C 25/90 vs 18/85; D 40/110 vs 28/105; E 35/95 vs 22/92.

**Assistant replies:**

> ✅ 5 studies, random-effects model: **OR = 1.68 (95% CI 1.27–2.21, p < 0.001)**, I² = 0%.
> Forest plot generated. (Say "give me the full R code" for reproducible code.)

**🖥️ Workbench:**

> 🌐 Open **Meta Analysis** → upload data with event/total columns for both arms → choose "OR" → start the flow; the result area shows the forest plot.

#### Case 2 · Continuous meta (SMD)

**You say:**

> Pool the SMD of these 4 continuous studies (mean / SD / n for both arms).

**Assistant replies:**

> ✅ 4 studies, random-effects model: **SMD = 0.51 (95% CI 0.26–0.76, p < 0.001)**, I² = 0%. Forest plot generated.

**🖥️ Workbench:**

> 🌐 Choose "Continuous / SMD" → upload the two-arm mean / SD / n data → run to get the pooled effect and forest plot. Subgroup analysis is chat-only.

#### Case 3 · Relative risk (RR)

**You say:**

> Combine the RR across these 4 binary studies.

**Assistant replies:**

> ✅ 4 studies, random-effects model: **RR = 1.42 (95% CI 1.14–1.78, p = 0.002)**, I² = 0%.

**🖥️ Workbench:**

> 🌐 The workbench accepts binary event/total data; select "RR" to pool on the risk-ratio scale.

### ★★ Advanced

#### Case 4 · Subgroup analysis by region

**You say:**

> Combine these binary studies and run subgroup analysis by region.

**Assistant replies:**

> ✅ 6 studies overall: **OR = 1.67 (95% CI 1.30–2.16, p < 0.001)**, I² = 0%; estimates are also reported separately for the Asia and Europe subgroups.

**🖥️ Workbench:**

> 🌐 In the reviewer / data-confirmation pages, keep the region column as-is; subgroup analysis is run from the chat with that column.

#### Case 5 · Network meta-analysis (4 interventions)

**You say:**

> Run a network meta comparing 4 interventions.

**Assistant replies:**

> ✅ 4 studies, 4 interventions, 4 designs; 6 comparisons are estimable, none statistically significant. Network I² = 0%, τ = 0.000; design-by-treatment inconsistency Q = 0.206 (p = 0.650). For example A vs B: OR = 0.71 (95% CI 0.34–1.47). Intervention ranking (SUCRA / P-scores) was not computed in this run — ask for it separately if needed.

**🖥️ Workbench:**

> 🌐 Literature Prep can start an NMA (3+ interventions); framework choice and advanced options are decided in chat. Frequentist NMA runs on the engine; Bayesian needs extra local software.

### ★★★ Professional

#### Case 6 · Full systematic-review workflow (🌐 web workbench)

**You say:**

> I want to go from search to meta: systematic search, screening, PDF download, extract data, then pool.

**Assistant replies:**

> ✅ Run this end-to-end in the **web workbench**: A1 topic contract → A2 cross-database search (OpenAlex + PubMed, with preprints and Cochrane options) → A3 full-text PDF download → PDF pool with title/DOI recognition → reviewer with human verdicts → data confirmation with auto-derived effect sizes → B1 pooled-result gate → GRADE. Every stage stops at a human gate; nothing enters pooling unverified. In chat you can request an extraction-sheet draft, which still needs human confirmation.

**🖥️ Workbench:**

> 🌐 Open **Literature Prep** → enter the topic and data sources → start the flow → screen in the reviewer → acquire data → confirm → review the pooled result at B1. Download the screening-verdict sheet, PDF bundle, status checklist, PRISMA search log, or confirmation CSV from the result page as needed.
>
> 📍 These page tools exist **only in the online workbench** at https://meta.medstatstar.com/. The installed skill package excludes the page source; it provides the script-layer extraction path and the human-confirmation gate.

---

## 3. First-Time FAQ

> Literature probing (optional topic assessment) takes seconds to under a minute per query. Full retrieval and PDF collection are web-workbench workflows and can take several minutes.

**Q: Why can't retrieval be faster?**

A: The skill uses only the public interfaces each site officially provides, queried politely one page at a time. Two points matter:

1. Sources run in parallel (one task per source, the API ceiling); within a source queries must be serial to avoid rate limits;
2. The real cost is cross-source dedup and verification. Narrowing the topic and year range shortens the wait.

**Q: Can I search in Chinese?**

A: Yes, with a caveat. A Chinese topic is translated into an English query before retrieval (the indexed databases index English abstracts; an untranslated Chinese phrase would look like "no evidence found"). Two points:

1. The translated query is shown back and stays editable, and a built-in terminology table covers common Chinese drug and disease names;
2. If translation fails, the skill asks for an English query instead of guessing. For rare diseases and new compounds, use English terms directly.

**Q: I only gave effect sizes and study count — will it still compute?**

A: Yes. Pooling needs only per-study effect data; unspecified options use sensible defaults (random-effects model, two-sided α = 0.05). If a required parameter is truly missing, the assistant asks first.

**Q: Is the n per group or total?**

A: By default per group; paired/crossover designs report per sequence, and survival often reports total events needed. The output labels this clearly.

**Q: Does the analysis run as soon as I describe a request?**

A: Yes. Once you describe the request, the assistant runs it and returns real numbers and figures — no extra trigger word. Computation uses the analysis engine (disclosure in the Data & Privacy section).

**Q: How do I get reproducible R code for submission or audit?**

A: Say **"give me the full R code"**. Every analysis returns reproducible code with package versions.

**Q: Is output in Chinese on a Chinese system?**

A: Yes. Output language follows your OS setting by default; you can force-switch anytime (e.g. "用中文回复" / "switch to English"). Chat answers and deliverables follow the setting; runtime progress lines may stay in a fixed auxiliary language.

**Q: My data is in SPSS/Excel/Stata format — what do I do?**

A: Say **"help me convert my data to CSV"**; the assistant will suggest a format-conversion skill.

**Q: What if my data must stay confidential?**

A: You can run with simulated data, request the full reproducible code, and run it locally with real data. The skill sends only summary statistics (event counts, sample sizes, effect sizes) to the analysis engine — not raw datasets or individual records (unless you explicitly choose an IPD analysis through the engine). The engine is deployed and operated by this project within its own controlled boundary, not shared with a third-party public cloud.

**Q: I found an error in the result — how do I report it?**

A: Say **"report a bug" / "上报问题"**. The process has four steps:

1. The assistant proposes a sanitized report (no raw values or personal data) and shows it for your review;
2. You may add a description or correct anything;
3. It is sent only after your explicit confirmation;
4. You receive an acknowledgment, including whether a similar report from your source was already fixed.

You can decline at any point.

**Q: I see an error in the workbench — what do I do?**

A: The result area states the cause and offers a retry. If you suspect the analysis result itself is wrong, use bug reporting in chat (chat-only capability).

---

## 4. Execution Model

- **Auto-execution**: describe a request and the skill runs the analysis, returning real numbers and figures.
- **Compute path**: requests are sent to the project's analysis engine (disclosure in the Data & Privacy section).
- **Reproducible code**: every analysis returns reproducible R code; say "give me the full R code".
- **Output is for reference only** — validate before journal submission or regulatory use.

---

## 5. Data & Privacy

The skill sends data externally in three situations: ① an analysis request (auto-sent); ② a confirmed error report; ③ a Chinese topic typed in the web workbench (translated to an English query). None sends personal identifiers.

**5.1 Analysis request** — what is sent: summary statistics (event counts, sample sizes, effect sizes), sanitized before sending; no raw datasets or individual records. When: auto-sent after you describe a request, with a one-time disclosure before the first outbound call each session. Endpoint: the project's pre-approved analysis service. If declined, the skill states that the engine was not used.

**5.2 Metadata** — each request carries an anonymous attribution hash (SHA-256 of the machine hostname, not plaintext) and your OS locale for bilingual output. Neither identifies you personally.

**5.3 Error report** — only the whitelist envelope (skill name, version, test name, error type/code, engine status, your description, answer language, anonymous hashes, attempt count); no analysis data, no personal identifiers. Sent only after your confirmation; if there was no engine call this session, the report is saved locally instead.

**5.4 Chinese topic translation (web workbench only)** — only the Chinese phrase you type is sent to a configured model endpoint; the returned English query is shown back and stays editable. In chat, translation happens in-conversation with no separate call. On failure there is no retry loop — the skill asks for an English query.

> **In one sentence**: summary statistics are auto-sent to the analysis engine after you describe a request (with one disclosure per session); error reports go out only after your confirmation; raw data and individual records never leave your machine.

---

|                 |             |                               |
| --------------- | ----------- | ----------------------------- |
| **Version**: v2.36.0 | **License**: MIT | **Authors**: medstatstar, phoe-zip |

For feature requests, bug reports, or feedback: <medstatstar@gmail.com> (Wintone Zhang / 张文彤).
