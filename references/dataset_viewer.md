<!-- ct-base 共享参考 · CDISC 数据集只读查看语义层 -->
# CDISC 数据集只读查看语义层（dataset_viewer）

> 单一真源脚本：`scripts/dataset_viewer.py`（随发布注入各 `ct-` 技能）。
> 参考评估登记：`paper_evaluations.md` 2026-12-06 条（只读查看语义层吸收，不引入外部代码）。
> 适用范围：ct-datacheck / ct-sdtm / ct-adam / ct-sas2r 的数据核对环节。

## 一、为什么需要它

CT 数据核对的高频动作很固定：打开数据集 → 对照 **变量名 + Label + Format** 看取值 →
按受试者/参数/访视筛选 → 看缺失值与格式化显示值。此前各技能只能靠 R 脚本或原始
pandas 读取，口径分叉（Label 丢失、日期显示错误、缺失码混淆），且 ct-datacheck U1
声称支持 `sas7bdat/xpt` 却无真实二进制读取能力（已补齐）。

## 二、六条语义纪律（必须遵守）

| # | 纪律 | 落地要求 |
|---|---|---|
| 1 | **三行表头**：变量名 / Label / SAS Format 同屏 | 核对视图必须同时给出三者；不得只显变量名 |
| 2 | **SAS 数值缺失码分开计数**：`._ < . < .A < … < .Z < 非缺失` | 缺失统计按码分列，不得合并成一个「缺失数」 |
| 3 | **值标签 ↔ 数值切换**（SPSS 式） | 默认显示**值标签**（格式化层）；取消勾选显示**原始数值**；**单行显示**，不做上下双轨 |
| 4 | **WHERE 子集 fail-closed** | 语法错/未知列**直接报错**，不给「看着像对」的结果；对齐 §6.3 HARD GATE 与反幻觉 |
| 5 | **Format Catalog 仅显示层** | 筛选/排序/统计/导出依据**原始值**（对齐 §6.9 format 不改存储值） |
| 6 | **编码自动识别** | 默认先试 UTF-8，失败回退 GB18030；Header 常误标 Latin1/ASCII |

## 三、调用方式

```python
from dataset_viewer import inspect_dataset, load_dataset, where_subset, export_csv

info = inspect_dataset("dm.xpt")            # 规模/列元数据/编码，不载数据
df, cols, meta = load_dataset("lb.xpt", row_limit=1000)   # pandas DataFrame + 列元数据
sub = where_subset(df, "PARAMCD IN ('ALT','AST') AND AVAL > 40")
export_csv(sub, cols, "./out")              # 每列附 <COL>__sas_missing 文本列
```

CLI：

```bash
python scripts/dataset_viewer.py inspect --input dm.xpt
python scripts/dataset_viewer.py preview --input lb.xpt --where "LBTESTCD='ALB' AND LBSTRESN>40" --cols USUBJID,LBSTRESN,VISIT
python scripts/dataset_viewer.py export --input dm.xpt --out ./out --where "ARMCD='Pbo'"
python scripts/dataset_viewer.py --self-test
```

## 四、边界（诚实声明）

- **只读**，不写回源文件；不替代 SAS 运行环境。
- **不做官方 CORE 校验**：通过 ≠ 已通过 CDISC CORE / Pinnacle 21。
- **大文件整表载入内存**，不承诺任意大小流式处理；先用 `inspect_dataset()` 看规模。
- **SAS 缺失码亚型**：默认统一为 NaN；需区分 `._`/`.A–.Z` 须 `user_missing=True`。
- **二进制 `.sas7bcat`** 复杂格式（PICTURE/MULTILABEL/嵌套/NOTSORTED）可能无法完整复现，以 SAS 侧输出为准。
- 依赖 `pandas` + `pyreadstat`（base 已装）；缺库抛 ImportError，不静默兜底。

## 五、各技能接入点

| 技能 | 接入位置 | 状态 |
|---|---|---|
| ct-datacheck | `t1_sdtm_adam_read_validate.read_binary_dataset()`（U1 真实文件能力） | ✅ 已接入 |
| ct-sdtm / ct-adam | 输出核对环节引用本层语义 | 见各技能 `references/` 对应条目 |

## 六、外部端（Web）契约（2026-12-06 落地）

技能核心使用方式是 **Web 端**：核对视图必须外部端可用，不能只在本地 CLI 生效。

**内存入口（不落盘）**：各工作台 POST base64 原始字节，服务端内存直读，禁止把受试者级
数据落盘到共享目录。统一入参：

```json
{"files": [{"name": "dm.xpt", "b64": "<base64>"}],
 "where": "ARMCD='Pbo'", "cols": "USUBJID,ARM,RFICDTC", "limit": 20,
 "raw_values": false, "encoding": "auto"}
```

出参统一为 `{"status":"ok","views":[{"name":..., "payload": <dataset_payload>}], "summary":{...}}`；
单文件失败以 `errors[]` 如实回错，不伪造结果。

| 技能 | 端点 | 实现 |
|---|---|---|
| ct-datacheck | `POST /api/dataset-preview` | 本地引擎 `dc_engine_api::dataset_preview`（server.py 直调） |
| ct-sdtm | `POST /api/dataset-preview` | V2 优先（action=`dataset_preview`），旧后端回落本地引擎 |
| ct-adam | `POST /api/dataset-preview` | 本地引擎优先（同目录树部署），否则回退 V2（action=`adam_dataset_preview`） |
| ct-sas2r | `POST /api/dataset-view` | server.py 直调共享件 `dataset_viewer`（与 R schema 预览并存） |

**Web 侧渲染共享件**：`workbench/wb_dataset_view.js`（`WBDatasetView`）与本层同口径，
真源登记于 `workbench/wb_shared_manifest.json`（`runtime_assets`），随技能包注入各工作台
（五份 sha 一致）；负责三行表头、缺失码 chip、双轨、WHERE/截断提示与文件读取。二进制默认**不做文本脱敏**（脱敏引擎按 CSV 解析），UI 必须明示由上传者
自担合规。

**V2 后端场景**：`native_engines.load_native` 加载引擎后会恢复 `sys.path`，引擎函数内
`import dataset_viewer` 会 ImportError。各引擎须用 `_import_dataset_viewer()`（临时挂入自身
`scripts/` 并在 import 后恢复）加载共享件；后端 `requirements.txt` 需 `pyreadstat`。

| ct-sas2r | 等价性核对的格式化值/原始值、缺失码保真要点 | 见 `ct-sas2r` 侧 |

## 七、Web 展示统一规范（2026-12-06 定，ct 系列适用）

**唯一展示入口**：任何 ct-* 工作台展示数据集结构与取值时，统一用核对视图面板
（`workbench/wb_dataset_view.js` + 本技能端点），走六条语义。禁止在同一工作台再渲染
第二套「结构 + 前几行」预览表。

**后台接口分工**：`/api/dataset-meta`（R haven）退为**后台服务**，只负责
① 敏感列登记、② 生成 SAS 读入模板、③ 一行「已识别 N 行 × M 列」摘要；
**不再**直接渲染预览卡片。展示一律交给核对视图面板。

**多视图工作台**（如 ct-sas2r 的迁移工作台 / LLM 工作流）：
- 各视图**共用同一个面板组件**，切视图即注入（常驻，不依赖「上传后才出现」的懒注入）。
- 迁移工作台（console）上传数据集后**自动核对一次**（默认 `limit=20`），并保留一行
  已识别摘要；LLM 工作流按需点「核对视图」（其还要生成读入模板，不自动跑）。
- 未上传时面板显示引导提示，不显示空表。

**默认行数**：预览行数默认 **20**，上限 **500**（`min=1`、`max=500`）。
面板数字框初始 `value="20"`，提交时 `parseInt(...) || 20` 兜底；用户可改，但不得为 0/负/超上限。
不得默认展示全量或数百行，避免大表首屏卡顿。

**控件统一 class 与美化**：面板控件统一用 `wb-dsv-form`（flex 换行容器）、`wb-dsv-btn`
（核对视图按钮）、`wb-dsv-sel`（数据集下拉）、`wb-dsv-where`（WHERE 输入）、`wb-dsv-limit`
（行数数字框）、`wb-dsv-chk`（原始值双轨复选）、`wb-dsv-note`（口径提示）七个 class，
样式全部写在 `wb_dataset_view.js` 的 `CSS` 常量内（圆角 6px、hover 加深、focus 2px 描边、
复选 `accent-color:#3b6ea5`），**不依赖各工作台 `tokens.css`**。新增/调整控件样式只改真源
`wb_dataset_view.js`，随包注入五份保持一致。

**缺失码统计口径**：列头的缺失码 chip 计数基于**当前 WHERE 子集的全量行**，
**不受预览行数（limit）限制**；面板在缺失码出现时给出一行提示
「缺失码计数基于当前子集 N 行（不受预览行数限制）」。统计实现见
`dataset_viewer._missing_counts()`（在 `dataset_payload` 中于 where 之后、limit 之前调用）。

**显示层切换（SPSS 式）**：面板「值标签」复选框默认**勾选** → 显示值标签（格式化层 `rows`）；
**取消勾选** → 显示原始数值（`raw_rows`）。单元格**单行渲染**，不再做「值标签 + 数值」上下双轨
（更紧凑）。`raw_values` 语义随之约定：勾选「值标签」= `false`（只要 `rows`），
取消 = `true`（要 `raw_rows`）；后端 `raw_values=true` 仍同构回 `rows` + `raw_rows`，前端只取 `raw_rows`。

**值标签数值兼容**：值标签（value label）既服务字符变量也服务**数值变量**。
命中顺序为 `labels.get(v)` → `labels.get(str(v))` → 整型浮点再 `labels.get(str(int(v)))`；
格式化判定用 `isinstance(v, numbers.Number)`（覆盖 numpy 数值），避免数值列查字符串键不命中、
格式化失效。

**CSS 自包含**：面板样式由 `wb_dataset_view.js` 自带（`#wb-dsv-style`），不依赖各工作台
`tokens.css`；宽表统一 `overflow-x:auto` 横向滚动。

**文本数据集（CSV/TSV/TXT）核对视图（HARD · 2026-12-08 纳入统一契约）**：面板入参 `files[]` 允许 `{name,b64}`（二进制 `.xpt/.v8xpt/.sas7bdat`）与 `{name,csv}`（文本，前端已解码的字符串）**混传**；后端 `dataset_preview` 必须双模接受——b64 走原通道，csv 文本按 UTF-8 编成内存字节后交**同一个** `dataset_payload()`，WHERE / 缺失码 / 三行表头 / `raw_rows` 口径与二进制完全一致。🔴 禁止为文本项另起一套简化预览，也禁止只因无 `b64` 就报「缺少 b64 载荷」——那是前端契约与后端实现的漂移，不是用户错误。CSV 无类型元数据，读取须 `dtype=str` 保留原始文本，仅当整列均为规范数值文本（正则 `-?(0|[1-9]\d*)(\.\d+)?`，无前导零）才转数值；否则 `USUBJID='01'` 会被推断成 `1`，属数据失真。判据：上传含 `01` 的 `sdtm_dm_death.csv` 点核对视图 → 输出保留 `01`、缺失码 `.` 计数正确、0 报错。


### Web 核对视图面板 UI 契约（2026-12-08）

**执行形态（HARD · 2026-12-08 用户裁定）**：正式 Web 版**没有 Python 服务**，核对视图必须在浏览器内完成——`wb_dataset_view.js` 直接解析宿主 FILES 里的 CSV 文本（`{name,csv}`），复刻 `dataset_payload()` 同构载荷（三行表头 / SAS 缺失码分列 / WHERE 子集 / limit 截断 / 值标签层），**禁止发起 `/api/dataset-preview` 或任何网络请求**。`run()` 的 endpoint 参数仅为旧签名兼容，必须忽略。二进制 XPT/SAS7BDAT 需 pyreadstat C 扩展，浏览器无等价解析器，选中时**明确报错提示改传 CSV**，不得静默跳过或空白。判据：`file://` 静态打开页面，上传 CSV 点核对视图出结果，Network 面板零 `/api/*` 请求、0 console error。

面板与结果区样式由 `wb_dataset_view.js` 自带 `#wb-dsv-style` 提供，不依赖外部 tokens.css，但**必须取用设计令牌并带回退**：

- 主按钮「核对视图」用品牌实心（`--wb-brand` / `--wb-on-brand` / `--wb-brand-deep` hover），带表格图标，圆角 `--wb-radius-sm`，min-height 34px；禁止灰底半透明的「裸按钮」观感。
- 输入控件用 `--wb-field-line` 作边界（`--wb-line` 只适用于分隔线，WCAG 1.4.11 对比度不足）、`--wb-panel` 白底、focus 时品牌描边 + `--wb-brand-tint` 光环。
- 结果区为卡片容器：数据集名 + 行×列 / format / source **徽章化**（`--wb-brand-soft` 头、`--wb-radius-pill` 徽章）；表头 `--wb-brand-tint`、斑马纹 `--wb-row-alt`、hover `--wb-row-hover`；文字色一律 `--wb-ink` / `--wb-sub`，禁止硬编码 `rgba(0,0,0,.55)`（暗色主题不可读）。
- 请求中显示 spinner + 「读取中…」并禁用按钮，响应后恢复；不得让重复点击叠加请求。
- **数据集下拉（HARD · 2026-12-08）**：`<select>` 不得只在点击「核对视图」时才填充——初次进入、上传/粘贴/删除文件后都必须立即反映当前文件列表。`wb_dataset_view.js` 的 `panelHtml()` 按传入 files 预渲染选项；`bind()` 用文件列表签名轮询（250ms，仅签名变化才写 DOM）+ `pointerdown`/`focus` 懒同步，宿主零改动即可全家族生效；空态显示禁用占位项「（无数据集，请先上传）」，不得留空白下拉误导。判据：上传 2 文件后下拉立即出现 2 项，粘贴后追加第 3 项，删除后减为 2 项，全程 0 console error。
- 判据：`RENDER_SEC` < 0.5s（V2 探测走缓存）、0 console error、中英主题下按钮/徽章对比度正常。
