# Workbench — published app & local launch

> Extracted from SKILL.md §2.5. Last sync: v2.36.0 (2026-12-16 口径核对)。本文件只保留发布常量与本地启动命令；能力描述以 `SKILL.md` §2.5 与 `workbench/workbench.config.json` 为单一真源。

## 2.5 Workbench — the HTML interactive frontend for full-flow

> **Positioning:** `workbench/` holds the full workbench frontend (`workbench.html`, three-column layout) + backend (`server.py`) + launcher (`launch_workbench.py`).
> **Trigger:** the user mentions "工作台" / "workbench" / "meta 全流程" etc.

**Published application (WorkBuddy Sites):** The workbench is published as a WorkBuddy online app. **When re-publishing, always reuse the existing `appId` to keep the share link stable — never create a new app.**

> 🔴 **Registered exception to the ct-base iron rule** (2026-09-16, user-decided): every other skill publishes to
> `https://<skill-name>.app.workbuddy.host/`, but this skill's link is the **simplified** `https://meta.app.workbuddy.host/`
> (`domainPrefix = meta`, not the skill name). User's words: "但名称是简化的，**这个是特例**". This is the **only**
> whitelisted exception — see ct-base `references/workbench_ui.md` §13.0.1.

| Item | Value |
|---|---|
| Share link | `https://meta.app.workbuddy.host/` (same-host alias: `https://meta.app.workbuddy.link/`) |
| domainPrefix | `meta` — **simplified, whitelisted exception** (iron rule would say `meta-analysis`) |
| appId | `wbapp_hNZl928SI6wByvJt2COtcC` |
| sandboxId | `a3c70e48be8f45019845b76383334bfc` |
| Owner workspace | `2026-09-17-09-54-01` — holds `.wbapp_hNZl928SI6wByvJt2COtcC.genie` |
| Metadata record | `workbench/app.config.json` (ct-base §16.12.1; excluded from the published package) |
| Runtime | Python (`pip install -r requirements.txt` + `python main.py`) |
| Deploy directory | `meta-workbench-app/` (staging payload: `main.py` + `adapters/` + `scripts/` + `requirements.txt`) |
| Publish toolchain | `workbench/publish-kit/` — `build_publish.py` (rebuilds the payload), `install_genie.py` (mints/installs `.wbapp_<appId>.genie` + the `applications.yaml` entry so re-publishing keeps the same share link), `check_py311.py`, `smoke_e2e.py`. **Infrastructure, not a deploy source** — excluded from every outbound artifact. |
| ⛔ Deleted 2026-09-22 | `publish/` · `publish-backup/` · `publish-backup.rar` · `publish-preclean-20260917/` — frozen historical snapshots of the skill tree (~72 MB, untracked, **zero code references**). They predated `topic_translate.py` / `evidence_upload.py` / `reasons_en`, so they *looked* deployable but would have shipped the old version. Removed after the 2026-09-22 consistency audit (P2-12). Rebuild the payload any time with `python workbench/publish-kit/build_publish.py`. |

> ⚠️ **appId 认领地**: the deploy tool only accepts an `appId` whose `.wbapp_<id>.genie` marker exists in the **current**
> workspace. This app is registered in **`2026-09-17-09-54-01`** (verified 2026-09-22: `.wbapp_hNZl928SI6wByvJt2COtcC.genie`
> lives there). The previously documented workspace `2026-09-14-14-30-18` **no longer exists** — re-publishing from any
> workspace without the marker is rejected and would force `createNewApp` → a **suffixed** domain (e.g. `meta-02857`),
> which is a deviation, not an option. If the marker workspace changes again, locate it with:
> `ls -d ~/WorkBuddy/*/ | xargs -I{} sh -c 'ls {}/.wbapp_hNZl928SI6wByvJt2COtcC.genie 2>/dev/null'`

```bash
# Re-publish (update existing app — link unchanged)
# Must run from workspace 2026-09-17-09-54-01 (where the .wbapp_*.genie marker lives)
# workbuddy_sites_deploy with appId=wbapp_hNZl928SI6wByvJt2COtcC, domainPrefix=meta
```

```bash
# Launch the workbench locally (default 127.0.0.1:8765, auto-opens the browser)
python workbench/launch_workbench.py

# Or start the backend manually (uses the skill's own Anaconda Python, not the removed coze/.venv)
python workbench/server.py
```

After launch, open the workbench in the preview panel with `present_files(["http://127.0.0.1:8765"])`.

## 历史能力表（2026-09-22，已废弃）

> ⚠️ 下表原描述 C1「初稿证据来源」上传与 CLI 菜单 `flow_menu.py ... probe`，二者均已停用（论文撰写模块关闭、对话态 CCM 禁用）。保留此处仅为解释历史代码，不代表现行能力；不要再据此配置页面或对话菜单。现行能力见 `SKILL.md` §2 与 `workbench/workbench.config.json`。
