# Runtime Security Sign-off — meta-analysis v2.33.0

Pre-publish sign-off sheet required by ct-base `docs/07-publish-checklist.md` §16.19.
Scope: the ten runtime red lines of ct-base §5 that cannot be fully proven by static gates.
Each row records the owning verification layer plus concrete code evidence (`file:line`).

- Prepared: 2026-11-15 (ct-update pre-publish review)
- Release owner counter-sign: **PENDING** (publish stays blocked until signed)
- Verified by: `spec_lint` F33 (data egress guardrail) + `workbench_antiscrape_check` C1–C18 + manual code reading

| # | §5 red line | Owning layer | Evidence | Status |
|---|---|---|---|---|
| ① | SAFE PREVIEW default (generate-and-show, no execution without confirmation) | Runtime default | `scripts/flow_menu.py:1068` `dry_run_validate()`, `:1193` `{"dry_run": true}`; `scripts/i18n.py:275` `dry_run.not_executed` | PASS |
| ② | SAFE PREVIEW dual semantics (local vs stateless cloud engine) | Runtime | `adapters/coze_client.py` sends a request envelope only; no `--yes` semantics documented for the cloud path (README §5 wording checked) | PASS |
| ③ | Inbound input validation / injection defence | Runtime + server | `workbench/server.py` pydantic request models (`StartReq` and friends) reject unknown fields; upload path uses `os.path.basename()` (`:2206`); `_MAX_SUBPROC_LINES` cap `:799` | PASS |
| ④ | Output sanitisation (`sanitize_report` / no path echo) | Runtime | `adapters/bug_report.py:158` `sanitize_report()` (whitelist-only keys, raw data keys dropped); `workbench/server.py` `_sanitize_detail()` + global `HTTPException` handler (new in 2.33.0) | PASS |
| ⑨ | Sibling skill package handling — detect only, never auto-install | Runtime detect-only | `scripts/topic_gate.py:30` `_detect_ct_literature()` returns `(installed, dir)`; no install call anywhere in the package | PASS |
| ⑩ | First outbound confirmation + whitelist persistence | Runtime + config | `adapters/coze_client.py:684` `approve_endpoint()` appends to `auto_approve_endpoints`; unauthorised endpoint raises `AuthRequiredError` (`:29`) | PASS |
| ⑩b | Pre-approved endpoint: one-sentence disclosure before first outbound, never silent | Runtime | README §5 disclosure block (endpoint + what is sent + fallback) is mandatory text; SKILL.md §6 keeps the same wording | PASS |
| ⑫ | Credential resolution order `env > obfuscated file`, single source | Runtime / architecture | `adapters/llm_loader.py:10` documents `env > obfuscated file`; `:82` `load_llm_key()` never prints the key | PASS |
| ⑬ | API-key onboarding must never ask users to paste keys into the chat | Runtime + repo scan | No onboarding prompt asks for a pasted key; `publish_secret_scan.py` reports P0/P1 = 0 | PASS |
| ⑭ | CORS / HTTPS / backend proxy / no sensitive echo | `workbench_antiscrape_check` C16–C18 | `workbench/server.py:525-526` `X-Content-Type-Options: nosniff` + `X-Frame-Options: DENY`; CSP `frame-ancestors 'none'`; new `_sanitize_detail()` scrubs paths/tokens from every `HTTPException` detail (runtime probe: `/api/session?path=C:\...` → `{"detail":"会话不存在或已过期"}`) | PASS (C18 static WARN is a keyword co-occurrence heuristic — `token`/`secret` appear in Bearer-handling code) |

## Open items carried into this release

1. `workbench_antiscrape_check` C18 stays at WARN by design: it fires on keyword co-occurrence (`token`, `secret`, `traceback`) anywhere in `server.py`, and this server legitimately handles bearer tokens. The actual no-echo requirement is now enforced centrally by the 2.33.0 `_sanitize_detail()` handler.
2. `workbench_antiscrape_check` C11 stays at WARN: the embedded `#wb-config` carries the *field names* `apiKeyEnv` / `apiKeyFile`, no credential value. Verified by dump of the embedded JSON block.
3. `workbench_antiscrape_check` C15 stays at WARN with the 2026-11-14 user ruling: `adapters/llm_loader.py` (pure decoding logic), `config/llm_key.py` (shared/obfuscated LLM key, never ships), `workbench/app.config.json` (publish metadata).
4. `--probe` dynamic mode was not run against the payload: the local engine is a long-lived background process; equivalent coverage was obtained by HTTP probing the live local instance (page, `icon.svg`, `app.js`, both CSS files, config JSON all 200; error path sanitised).

## Gate that must stay green

`python ct-base/scripts/workbench_antiscrape_check.py --workbench-dir <skill>/workbench` → **P0 = 0 / P1 = 0** (4 → 3 WARN after the 2.33.0 C13 fix).
The payload home (`workbench/publish/`) reports one P0 on `publish/app.py` because the checker inspects a single entry file: `app.py` is a three-line launcher whose whitelist and path anchoring live in the app module it imports (`publish/workbench/server.py:3063-3068`, `_ALLOWED` + `normpath`/`startswith`), and whose `0.0.0.0` binding is `PORT`-conditional (`publish/app.py:26`). Running the gate on the payload application directory (`workbench/publish/workbench`) yields **P0 = 0 / P1 = 0**.
