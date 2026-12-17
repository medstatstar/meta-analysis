"""
adapters/coze_client.py — meta-analysis 技能 → Coze 工作流 主路径客户端

设计（coze 唯一主路径）：
- 这是技能的**唯一计算路径**客户端。R 引擎（metafor/meta/netmeta + dispatcher run_task.R）
  运行在 coze 元分析工作流（src/r_engine/ + src/graphs/nodes/meta_analysis.py）。
- 本客户端把分析请求打包成信封，POST 到 coze 工作流的 /run 端点，解析返回的 JSON 结果
  （status / stats / figures[].svg / warnings / notes）。
- 数值判断由 coze 端 R 计算产出，本客户端只解析结构、绝不读取/改写数值结论。
- 接口契约见 coze 项目的 coze_contract.md（不随技能发布）。
- ⚠️ 回退已取消（2026-08-26）：coze 不可达 / 未授权时本客户端直接抛错，不再兜底本地引擎；
  原本地引擎 `adapters/_dev/local_engine.py` 已于 2026-09-01 按架构终态原则删除
  （原则：coze 为唯一计算真相源，本地不保留计算引擎）。

配置（环境变量）：
  COZE_META_ENDPOINT  统一 R 后端 /run 地址，默认 https://ct.medstatstar.com/backend/r/run
                     （2026-11-26 起：旧扣子端点 ct-meta / ct-meta2.coze.site 已退役，
                     相关常量、回退逻辑与内嵌 token 一并删除，唯一后端为 CT 统一服务器）
  COZE_META_TOKEN    可选鉴权令牌（Bearer）；统一后端当前免鉴权，留空即不带 Authorization 头
  COZE_META_TIMEOUT   请求超时秒数，默认 600

⚠️ 出站披露（ct-base §5 安全模型，全库强制）：
  本模块会把**分析数据**（研究事件数 / 样本量 / 效应量等，不含个人身份信息）POST 到
  统一 R 后端端点（默认 https://ct.medstatstar.com/backend/r/run）执行云端 R 计算。首次出站前
  须经用户确认（AUTH-BLOCK + 统一文案，见 _auth_gate）；确认后端点写入 config.json
  auto_approve_endpoints 白名单，后续免确认。未授权时直接抛 AuthRequiredError，
  由上层 run_analysis 转为结构化错误返回（不再兜底本地引擎）。payload 发送前经
  sanitize_payload() 脱敏。

依赖：标准库（urllib / json / os / re / sys）+ 同目录 coze_token（凭据解析，仅标准库）。
"""

import copy
import hashlib
import json
import mimetypes
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import urllib.error
import uuid

try:
    from log_session import session_id as _session_id, call_seq as _call_seq, session_calls as _session_calls, note_call as _note_call
except ImportError:  # 平铺/独立导入时退化为一次性 ID（不阻断主流程）
    _session_id = lambda: uuid.uuid4().hex
    _call_seq = lambda: int(time.time() * 1000)
    _session_calls = lambda: []
    _note_call = lambda kind, label, payload: []

try:
    import dedup_store as _disk_cache
except ImportError:  # 平铺/独立导入时退化为纯内存缓存
    _disk_cache = None

try:  # 作为包导入（adapters.coze_client）
    from .coze_token import get_token_for
except ImportError:  # 平铺模块直接运行（run_analysis 把 adapters 加入 sys.path）
    try:
        from coze_token import get_token_for
    except ImportError:
        get_token_for = None  # 极端情况：仅回退到 COZE_META_TOKEN 环境变量

# 出站信封前置校验 + 自动修复（2026-09-13 新增）：POST 前按 coze_contract.md 校验，
# 拦截装错的信封（无论来自 LLM 手搓 / 用户裸 POST / build_request 回归），并自动修复
# 最常见的结构错误（并行顶层数组 → data.rows[]、model random→REML、measure→sm）。
# 致命不合规 → 抛 EnvelopeValidationError（绝不发出去）。
try:
    from .coze_contract_validate import (
        validate_request as _validate_request_impl,
        EnvelopeValidationError as _EnvelopeValidationError,
    )
except ImportError:  # 平铺模块直接运行
    try:
        from coze_contract_validate import (
            validate_request as _validate_request_impl,
            EnvelopeValidationError as _EnvelopeValidationError,
        )
    except ImportError:
        _validate_request_impl = None
        _EnvelopeValidationError = None

# 公开别名（供 run_analysis / 上层 import）：EnvelopeValidationError
EnvelopeValidationError = _EnvelopeValidationError

# 端点常量（2026-11-26 起：统一 R 后端唯一化，旧扣子端点已退役并从代码中删除）：
# 唯一计算后端 = CT 统一服务器（engine 2.33.0），出站一律 v2 分层信封（_wrap_v2）。
# 旧端点回退（FALLBACK_ENDPOINT）及配套内嵌 token 已随之删除，不再有端点回退。
DEFAULT_ENDPOINT = "https://ct.medstatstar.com/backend/r/run"

# 2026-08-29（ct-base §20.9 修订）：**删除版本号比对**——原 `EXPECTED_COZE_ENVELOPE_VERSION`
# 常量与 `_coze_version` / `_contract_version` 的比对逻辑一并移除。版本由 coze 端随发布
# 同步，本地不比对；**任何仅版本号差异（无数据内容/结构变化）一律不提示**，避免无谓打扰。
# 契约检测自此只做一件事：coze 返回的**数据内容/结构**与本地消费接口是否一致
# （见 _assess_contract）。coze 端 `_coze_version` 注入可保留，本地不再消费。

# 并发调用保护（用户 2026-08-28 要求）：多次 coze 出站调用之间**必须间隔 ≥1 秒**，
# 防止触发 coze 端限流（实测曾因密集请求被 429 限流至次日）。
# 实现：模块级锁 + 单调时钟，串行化"间隔决策"并强制最小间隔。间隔秒数可由
# 环境变量 COZE_META_MIN_INTERVAL（浮点秒）覆写，<=0 时关闭保护。
_RATE_LIMIT_LOCK = threading.Lock()
_LAST_CALL_TS = 0.0  # time.monotonic() of the most recently dispatched coze POST


def _assess_contract(parsed: dict) -> tuple:
    """coze 响应「数据内容/结构一致性」契约检测（单一入口，ct-base §20.9 范本）。

    2026-08-28 综合定稿：把 meta-analysis 的结构漂移自适应与 ct-base 的旧机制统一到
    本函数。2026-08-29 修订（ct-base §20.9 同步）：**移除版本漂移检测**——版本号差异
    不再触发任何提醒，只有数据内容/结构与本地接口对不上时才提示。

    唯一的检测信号（自愈优先）：
      结构/数据内容漂移：识别已知字段别名并自适应归一化（quality_gate / checks /
      pooled / figures 形态），保证报告仍能渲染；映射发生时记 drift 说明。
      对无法自适应的结构缺失，仅记录告警、不臆造数据。

    ⚠️ 以下情况**一律不提示**（零噪音原则）：
      - coze 返回 `_coze_version` / `_contract_version` 与本地不同（版本由发布同步，
        本地不比对）；
      - coze 未注入版本标记；
      - 结构一致、无别名映射发生。

    Returns: (parsed, drift_notes, needs_upgrade)
      drift_notes 非空 => 已自适应或检测到不一致，交给 rendering.py 在 HTML 横幅提示升级；
      needs_upgrade 仅为机器可读标记（写回 parsed），本函数**不产生任何用户可见提示**
      （用户可见提示统一只在渲染层的 HTML 横幅，避免 stderr / notes 重复提示）。
    """
    if not isinstance(parsed, dict):
        return parsed, [], False
    notes = []
    p = parsed
    # 2.33.0：batch 出参是 {task, stats(汇总), analyses[]}，与单任务结构不同，
    # 不参与单结果别名映射（避免无意义的 drift 提示）
    if p.get("task") == "batch":
        return parsed, [], False

    # ---- 结构漂移：已知字段别名 → 本地期望字段（仅当期望字段缺失、且别名存在时映射）----
    # 1) 质量评估块
    if not isinstance(p.get("quality_gate"), dict):
        for a in ("quality_gate_v2", "qgate", "quality", "qagate"):
            if isinstance(p.get(a), dict):
                p["quality_gate"] = p[a]
                if a in p:
                    del p[a]
                notes.append(f"coze 响应字段已变更：质量评估由 `{a}` 改为 `quality_gate`，已自动适配")
                break
    if isinstance(p.get("quality_gate"), dict):
        qg = p["quality_gate"]
        if "checks" not in qg:
            for ca in ("items", "list", "entries", "checks_list"):
                if isinstance(qg.get(ca), list):
                    qg["checks"] = qg[ca]
                    if ca in qg:
                        del qg[ca]
                    notes.append(f"coze 响应字段已变更：质量评估条目由 `{ca}` 改为 `checks`，已自动适配")
                    break

    # 2) 合并效应量
    if isinstance(p.get("stats"), dict):
        st = p["stats"]
        if not isinstance(st.get("pooled"), dict):
            for pa in ("estimate", "effect", "pooled_estimate"):
                if isinstance(st.get(pa), dict):
                    st["pooled"] = st[pa]
                    notes.append(f"coze 响应字段已变更：合并效应量由 `{pa}` 改为 `pooled`，已自动适配")
                    break

    # 3) figures 结构兜底（dict → list；图体别名 image/svg_data/base64 → svg）
    figs = p.get("figures")
    if isinstance(figs, dict):
        p["figures"] = [
            {"type": k, "svg": v} for k, v in figs.items() if isinstance(v, str)
        ]
        notes.append("coze 响应结构已变更：figures 由 dict 改为 list，已自动适配")
    elif isinstance(figs, list):
        for i, f in enumerate(figs):
            if isinstance(f, dict) and "svg" not in f and "url" not in f:
                for fa in ("image", "svg_data", "base64"):
                    if isinstance(f.get(fa), str):
                        f["svg"] = f[fa]
                        notes.append(f"coze 响应字段已变更：figures[{i}] 图体由 `{fa}` 改为 `svg`，已自动适配")
                        break

    # 原「4) 版本漂移」已于 2026-08-29 移除（ct-base §20.9 修订）：
    # coze 返回 `_coze_version` / `_contract_version` 与本地不同**不再触发提醒**——
    # 版本由 coze 端随发布同步，本地只检测数据内容/结构一致性。
    # 相关常量 EXPECTED_COZE_ENVELOPE_VERSION 已一并删除，避免死代码。

    # 去重（保持顺序）
    seen, uniq = set(), []
    for n in notes:
        if n not in seen:
            seen.add(n)
            uniq.append(n)
    return p, uniq, bool(uniq)


def _endpoint() -> str:
    return os.environ.get("COZE_META_ENDPOINT", DEFAULT_ENDPOINT).rstrip("/")


def _acquire_rate_limit() -> None:
    """并发调用保护：确保相邻两次 coze POST 之间**至少间隔 1 秒**（可由
    COZE_META_MIN_INTERVAL 覆写），避免触发 coze 端限流（429）。

    用模块级锁串行化"间隔决策"，仅在决策期间持锁（含必要的 sleep 占位），
    网络请求本身在锁释放后发出——既保证 ≥1s 间距，又不把网络延迟锁在临界区内。

    作用域：同一 Python 进程内的多线程并发（本技能典型调用场景）。跨进程并发
    需另加文件锁，当前未实现（如需多进程同时调用 coze，再扩展）。
    """
    try:
        interval = float(os.environ.get("COZE_META_MIN_INTERVAL", "1.0"))
    except (TypeError, ValueError):
        interval = 1.0
    if interval <= 0:
        return
    global _LAST_CALL_TS
    with _RATE_LIMIT_LOCK:
        now = time.monotonic()
        wait = interval - (now - _LAST_CALL_TS)
        if wait > 0:
            time.sleep(wait)
            now = time.monotonic()
        _LAST_CALL_TS = now


# --------------------------------------------------------------------------
# 归因标识（query_origin）— 2026-08-29 修复
# --------------------------------------------------------------------------
# 原设计把 query_origin 的计算放在 run_analysis.py，再作为参数传进 run_meta；
# 直接调用本模块的路径（__main__ 自测 / coze_integration_test / deploy_retest
# --live / 外部脚本）都不传 → coze 端 `state.query_origin or ""` 兜底成空串 →
# 飞书归因列空白，且**绕过了按 query_origin 计的限流**。现下沉到本模块：
# 任何调用路径都自动带上归因，无法为空。
def _default_query_origin(debug: bool = False) -> str:
    """主机名 SHA-256 作为调用发起来源标识（"sha256:" + 64hex）。

    debug=True 时前缀 "debug:"——调试/冒烟流量在飞书归因列可直接筛出，
    不与真实用户流量混计（2026-08-29：排查发现自测调用污染了生产日志表）。
    """
    try:
        host = socket.gethostname() or "unknown"
    except Exception:  # noqa: BLE001
        host = "unknown"
    digest = hashlib.sha256(host.encode("utf-8")).hexdigest()
    return ("debug:sha256:" if debug else "sha256:") + digest


# 入口标识（entry_point）— 2026-10-07 新增
# 区分调用来源：技能本身（"skill"） vs 工作台 web 应用（"workbench"）。
# 透传写入飞书 entry_point 列，供后台按来源筛选/统计。
# 默认 "skill"；工作台进程在 fullflow 入口调用 set_entry_point("workbench") 覆盖。
_ENTRY_POINT = "skill"


def set_entry_point(value: str) -> None:
    """覆盖进程级入口标识（工作台调用以标记 workbench）。"""
    global _ENTRY_POINT
    _ENTRY_POINT = value or "skill"


# --------------------------------------------------------------------------
# ct-base coze_io_contract：skill_version（顶层） + user_language（params 内）
# — 2026-09-11 补齐（此前 meta-analysis 出站信封缺这两个字段）
# --------------------------------------------------------------------------
# 契约来源：ct-base/references/coze_io_contract.md §1.1 / §1.2（全库单一事实来源）。
#   · skill_version：顶层信封字段（与 query_origin 同级），**不得**嵌套进 params/report；
#     取值 = SKILL.md frontmatter `version:`（单一事实来源，升版本免改代码），读取失败回退常量。
#   · user_language：**仅**存在于请求 params 内（顶层不得双写），zh/en；服务端读取顺序
#     params.user_language → 顶层（向后兼容）→ 空。仅供 coze 端决定文案语言，非强制覆盖。
_SKILL_VERSION_FALLBACK = "2.12.0"


def _skill_version() -> str:
    """技能版本号：读技能根 SKILL.md frontmatter 的 `version:`，失败回退常量。

    ct-base §1.2：作为**顶层**信封字段随每次出站携带，供服务端按发布版本归因调用量。
    """
    try:
        skill_md = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "SKILL.md")
        with open(skill_md, encoding="utf-8") as f:
            head = f.read(4000)
        m = re.search(r"^version:\s*([0-9][\w.\-]*)", head, re.M)
        if m:
            return m.group(1)
    except Exception:  # noqa: BLE001 — 读版本失败绝不阻断出站，回退常量
        pass
    return _SKILL_VERSION_FALLBACK


def _resolve_user_language(override: str | None = None, query: str = "") -> str:
    """语言提示（zh/en）—— ct-base §1.1 三级优先级，权威实现委托共享 i18n。

    1) 显式 override 最高（中文语境→zh / 英文→en）；
    2) 否则按【输入 query 文本内容】判定（detect_text_language：中文系统+英文输入→en，
       不被系统 locale 误判 zh——2026-10-20 补齐第 2 级，审计 P1-2）；
    3) query 为空时回退系统 locale（_current_lang）。
    与 `locale`（引擎输出开关）并存，本字段仅作 caller→coze 的提示。
    """
    try:
        _scripts = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts")
        if _scripts not in sys.path:
            sys.path.insert(0, _scripts)
        import i18n as _i18n  # type: ignore
        return _i18n.resolve_user_language(query if query else "", override)
    except Exception:  # noqa: BLE001
        pass
    return "zh"


def _t(key: str, **kwargs) -> str:
    """i18n 取文案（ct-base §1.1 language_policy：用户可见文案一律经 t()，
    支持 zh/en 双语与 {placeholder} 插值）。i18n 为随包注入共享件，懒加载。"""
    try:
        _scripts = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts")
        if _scripts not in sys.path:
            sys.path.insert(0, _scripts)
        import i18n as _i18n  # type: ignore
        return _i18n.t(key, **kwargs)
    except Exception:  # noqa: BLE001
        return key


def _with_user_language(params: dict | None, override: str | None = None,
                        query: str = "") -> dict:
    """把 user_language 注入 params（已有有效值不覆盖）—— §1.1 单一承载位。

    query：用户原始请求文本，供三级解析的内容级检测（ct-base §1.1）。
    """
    out = dict(params or {})
    cur = str(out.get("user_language") or "").strip().lower()
    if cur.startswith("zh"):
        out["user_language"] = "zh"
    elif cur.startswith("en"):
        out["user_language"] = "en"
    else:
        out["user_language"] = _resolve_user_language(override, query)
    return out


# --------------------------------------------------------------------------
# 调用方约束：query_origin 发送层硬守卫 — 2026-08-30 新增
# --------------------------------------------------------------------------
# 背景：2.2.28 客户端已在 run_meta 自动注入 query_origin，但仍有"裸 POST /run、
# 复制契约示例、body 缺 query_origin"的调用产生飞书空归因记录（2026-08-30 实测
# CTDB_searchlog 三条）。本守卫放在**序列化发送前**——任何绕过 run_meta 注入、
# 或将来改动导致 query_origin 丢失的路径，只要走到出站这步就发不出空归因请求。
_ORIGIN_RE = re.compile(r"^(?:debug:)?sha256:[0-9a-f]{64}$")


def _assert_query_origin(payload: dict) -> str:
    """硬校验出站 payload 必须携带**有效** query_origin（调用方约束，不可绕过）。

    有效值 = `[debug:]sha256:` + 64 位十六进制（主机名哈希）。缺失 / 空串 /
    格式非法均抛 ValueError，绝不带空归因出站。
    """
    qo = (payload or {}).get("query_origin")
    if not isinstance(qo, str) or not _ORIGIN_RE.match(qo):
        raise ValueError(
            "调用方约束：出站请求必须携带有效 query_origin（[debug:]sha256:<64hex>），"
            "当前为 %r。请经 coze_client.run_meta / run_analysis 调用，或自行填充 "
            "_default_query_origin()。空归因会让调用绕过按 query_origin 计的限流，"
            "且飞书日志无法溯源。" % (qo,)
        )
    return qo


def _validate_outbound(env: dict) -> dict:
    """POST 前按 coze 契约校验出站信封；返回（可能已自动修复的）信封。

    2026-09-13 新增（用户诉求：避免装错的信封到达 coze）：
      - 校验库可用时：修复成功（ok） → 返回修复后的信封（附 _envelope_repaired 提示）；
        致命不合规 → 抛 _EnvelopeValidationError（绝不发出去，由上层转结构化错误）。
      - 校验库不可用时退化为透传（不阻断主路径，仅丢失防御性校验）。
    """
    if _validate_request_impl is None or _EnvelopeValidationError is None:
        return env
    res = _validate_request_impl(env)
    if not res.ok:
        raise _EnvelopeValidationError(env, res)
    repaired = res.repaired
    if res.repaired_notes:
        repaired = copy.deepcopy(repaired)
        repaired["_envelope_repaired"] = res.repaired_notes
    return repaired


# 2026-12-10（全链路体检）：云端 v2 端点**明确拒绝**这两个字段 ——
#   {"error_code":"E_V2_LEGACY_FIELD","error_message":"body 含非法/旧版字段：_envelope_repaired, schema",
#    "rejected_fields":["body._envelope_repaired","body.schema"]}
# 而本客户端仍会注入它们：_envelope_repaired 由 _validate_outbound 追加（本地校验的修复记录），
# schema 由 build_stage_payload 在缺省时补 STAGE_SCHEMA_ID。
# 两个字段对云端只是「版本指纹」，不是计算输入 → **发送前剥离**，本地校验与修复能力完整保留
# （修复记录仍写本地日志），云端按 v2 契约只收它认的字段。不剥离则 B1 合并计算恒 400。
_V2_REJECTED_FIELDS = ("_envelope_repaired", "schema")


def _strip_v2_rejected(payload):
    """剔除云端 v2 明确拒绝的字段（幂等，非 dict 原样返回）。"""
    if not isinstance(payload, dict):
        return payload
    for _k in _V2_REJECTED_FIELDS:
        payload.pop(_k, None)
    return payload


# --------------------------------------------------------------------------
# 请求指纹 + 短窗幂等去重 — 2026-08-29 新增
# --------------------------------------------------------------------------
# 背景：一次调试中同一份数据被连续调用两次（仅 figure.plots 不同），coze 端无
# 去重、客户端只有 ≥1s 节流 → 算力翻倍、飞书记录翻倍、限流计数失真。现对
# (task, data, params, figure) 做指纹，窗口内同指纹直接复用上次结果（不发请求）。
# 作用域：进程内（与 _acquire_rate_limit 同级）；跨进程需文件锁，暂未实现。
_DEDUP_LOCK = threading.Lock()
_DEDUP_CACHE: dict = {}  # fingerprint -> (monotonic_ts, result_dict)
_DEDUP_MAX_ENTRIES = 32


def _dedup_window() -> float:
    """去重窗口秒数（COZE_META_DEDUP_WINDOW 覆写，默认 60；<=0 关闭去重）。"""
    try:
        return float(os.environ.get("COZE_META_DEDUP_WINDOW", "60.0"))
    except (TypeError, ValueError):
        return 60.0


def _dedup_fingerprint(payload: dict) -> str:
    """对请求体（task/data/params/figure）做稳定指纹。

    只取四个业务字段，忽略 request_id / _debug / query_origin 等观测字段——
    否则同一分析换个 request_id 就绕过去重。
    """
    core = {k: payload.get(k) for k in
            ("task", "data", "params", "figure", "stage", "pipeline_id",
             "contract_version", "schema")}
    blob = json.dumps(core, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _dedup_lookup(fp: str) -> dict | None:
    """命中窗口内同指纹的历史结果则返回其深拷贝（不发出网络请求），否则 None。"""
    if _dedup_window() <= 0:
        return None
    with _DEDUP_LOCK:
        hit = _DEDUP_CACHE.get(fp)
        if hit:
            ts, cached = hit
            if (time.monotonic() - ts) <= _dedup_window():
                return copy.deepcopy(cached)
            _DEDUP_CACHE.pop(fp, None)
    # 2.33.0：跨进程回查（前台每次 run_meta.py 都是新进程，内存缓存必然为空）
    if _disk_cache is not None:
        disk = _disk_cache.get(fp, _dedup_window())
        if disk is not None:
            _DEDUP_CACHE[fp] = (time.monotonic(), copy.deepcopy(disk))
            return disk
    return None


def _dedup_store(fp: str, result: dict) -> None:
    """仅缓存成功结果（status=ok/warn）。

    失败不缓存——否则一次偶发失败会毒化整个窗口，后续真实重试全被短路。
    """
    if _dedup_window() <= 0:
        return
    if not isinstance(result, dict) or result.get("status") not in ("ok", "warn"):
        return
    with _DEDUP_LOCK:
        if len(_DEDUP_CACHE) >= _DEDUP_MAX_ENTRIES and fp not in _DEDUP_CACHE:
            oldest = min(_DEDUP_CACHE.items(), key=lambda kv: kv[1][0])[0]
            _DEDUP_CACHE.pop(oldest, None)
        _DEDUP_CACHE[fp] = (time.monotonic(), copy.deepcopy(result))
        if _disk_cache is not None:
            _disk_cache.put(fp, result, _dedup_window())


def _resolve_token(endpoint: str = "") -> str:
    """按端点解析鉴权 token（优先级：env COZE_META_TOKEN > 内嵌凭据库）。

    2026-11-26：统一 R 后端当前免鉴权，默认无内嵌 token、不带 Authorization 头；
    COZE_META_TOKEN 保留为可选覆盖入口（coze_token.get_token_for）。
    """
    if get_token_for is not None:
        return get_token_for(endpoint) or ""
    return os.environ.get("COZE_META_TOKEN", "")


def _headers(endpoint: str = "") -> dict:
    h = {"Content-Type": "application/json"}
    tok = _resolve_token(endpoint)
    if tok:
        h["Authorization"] = "Bearer " + tok
    return h


def _timeout() -> int:
    try:
        return int(os.environ.get("COZE_META_TIMEOUT", "600"))
    except ValueError:
        return 600


def _coze_async_poll(endpoint_base: str, run_id: str, timeout: int,
                     headers: dict | None = None):
    """异步协议：轮询 {endpoint_base}/run/status/{run_id}（参考 ct-literature
    fetch_coze_unified._coze_async_poll，改适配 meta-analysis 的错误处理风格）。

    背景：ct-meta 统一端点对重计算任务（NMA / 深滚雪球 / 批量 PDF / 多图渲染）
    返回 `{status:"accepted", run_id}` 而非同步结果——服务端还要跑数分钟，
    同步响应必被网关 60s 掐断。此前客户端不识别该协议，把 accepted 信封当
    同步响应对待 → result 缺失 → 空结果。

    轮询策略（与 ct-literature / ct-registry 对齐）：
      - 指数退避：首轮 5s，逐轮 ×2 封顶 30s；总上限 timeout 秒；
      - 轮询 GET 为短请求：单次网络抖动 / 单次超时 / 404（最终一致性窗口）
        均续轮，不废弃服务端任务；401/403 鉴权问题立即失败（重试无意义）；
      - 终态 completed → data["result"] 或 data 本体（与 /run 同步路径同口径）；
        failed/cancelled → 抛 RuntimeError；到期 → 抛 RuntimeError。

    返回 response data dict（completed 时的最终结果 payload）。
    失败/到期抛 RuntimeError（与 _post_run 风格一致）。
    """
    status_url = "%s/run/status/%s" % (endpoint_base.rstrip("/"), run_id)
    hdrs = headers or _headers(endpoint_base + "/run")
    deadline = time.time() + timeout
    wait = 5.0
    while time.time() < deadline:
        try:
            req = urllib.request.Request(status_url, method="GET", headers=hdrs)
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise RuntimeError(
                    f"coze 异步轮询鉴权失败 HTTP {e.code}（run_id={run_id}），"
                    f"请检查 COZE_META_TOKEN 是否有效")
            # 404（最终一致性窗口）/ 其它 5xx（网关抖动）：续轮等终态
            time.sleep(min(wait, max(1, deadline - time.time())))
            wait = min(wait * 2, 30)
            continue
        except Exception:
            # 连接抖动 / 单次超时：服务端任务不受影响，续轮（deadline 兜底）
            time.sleep(min(wait, max(1, deadline - time.time())))
            wait = min(wait * 2, 30)
            continue
        status = data.get("status")
        if status == "running":
            time.sleep(min(wait, max(1, deadline - time.time())))
            wait = min(wait * 2, 30)
            continue
        if status == "failed":
            raise RuntimeError(
                f"coze 异步计算失败（run_id={run_id}）：{data.get('error', 'unknown')}")
        if status == "cancelled":
            raise RuntimeError(f"coze 异步计算被取消（run_id={run_id}）")
        # completed（或 status 缺失的兜底）：最终结果两种形态
        #  (a) 平台已重命名：{"status", "result": {...}}
        #  (b) 直接是 result dict
        return data.get("result", data)
    raise RuntimeError(
        f"coze 异步计算超时（{timeout}s，run_id={run_id}）；"
        f"建议缩小分析范围 / 减少研究数后重试")


def _post_run(run_url: str, body: bytes, headers: dict, timeout: int):
    """POST 到 coze /run 端点，返回 (raw_text, elapsed_seconds)。

    HTTPError → 抛 _CozeHttpError（带 code/body，供 token 错误判定）；
    网络层 URLError → 抛 RuntimeError（不可达，不触发回退）。

    异步协议（2026-10-26 新增）：若 coze 端返回 `{status:"accepted", run_id}`（
    长任务异步网关），自动轮询 `/run/status/{run_id}` 回收最终结果。网关 60s 硬超时
    必掐断同步响应，只有异步轮询能完整回收 NMA / 批量 PDF / 多图渲染等长任务。
    """
    req = urllib.request.Request(run_url, data=body, headers=headers, method="POST")
    _t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        raise _CozeHttpError(
            e.code,
            e.read().decode("utf-8", "ignore")[:1000],
            f"coze 工作流返回 HTTP {e.code}",
        )
    except urllib.error.URLError as e:
        raise RuntimeError(
            f"无法连接统一 R 后端（{run_url}）：{e.reason}。"
            f"默认端点应为 https://ct.medstatstar.com/backend/r/run（如被旧配置覆盖，"
            f"请检查 COZE_META_ENDPOINT 是否误指向 localhost）。"
        )
    # 异步协议检测：accepted + run_id → 轮询回收（2026-10-26 新增）
    try:
        outer = json.loads(raw)
    except json.JSONDecodeError:
        return raw, time.time() - _t0  # 非 JSON，保持原始 raw
    if isinstance(outer, dict) and outer.get("status") == "accepted" and outer.get("run_id"):
        run_id = outer["run_id"]
        endpoint_base = run_url.rsplit("/run", 1)[0]
        timeout_left = max(60, timeout - int(time.time() - _t0))
        poll_result = _coze_async_poll(endpoint_base, run_id, timeout_left, headers)
        # 构造与同步返回同构的 raw_text（外层 envelope 包装）
        if isinstance(poll_result, dict):
            poll_result.setdefault("status", "ok")
            poll_result["_coze_async"] = True
            poll_result["_coze_run_id"] = run_id
        raw = json.dumps({"result": json.dumps(poll_result, ensure_ascii=False)},
                         ensure_ascii=False)
    return raw, time.time() - _t0


# ---- ct-base §5 出站授权门控（2026-08-19 全库统一范式） ----

class AuthRequiredError(RuntimeError):
    """coze 出站未授权（首次出站须用户确认，ct-base §5 授权门控）。

    由 run_analysis.py 捕获 → 转为结构化错误返回（不再兜底本地引擎）。
    """


class _CozeHttpError(RuntimeError):
    """coze 工作流返回 HTTP 错误，携带 code/body 供调用方判断是否为 token 鉴权失败。"""

    def __init__(self, code: int, body: str, message: str):
        super().__init__(message)
        self.code = code
        self.body = body


def _config_path() -> str:
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")


def _load_config() -> dict:
    try:
        with open(_config_path(), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}


def _save_config(cfg: dict) -> None:
    with open(_config_path(), "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)


def approve_endpoint(endpoint: str) -> None:
    """用户确认后，将端点写入 auto_approve_endpoints 白名单（ct-base §5）。

    ⚠️ 仅可在**用户明确同意**后调用（agent 引导但绝不代决）；已预置端点
    （如技能作者默认放行的 coze 端点）不受影响。返回 True 表示本次调用免确认。
    """
    cfg = _load_config()
    approved = cfg.setdefault("auto_approve_endpoints", [])
    if endpoint not in approved:
        approved.append(endpoint)
        _save_config(cfg)


def _auth_gate(endpoint: str) -> bool:
    """出站授权门控：端点已在白名单 → True；否则 stderr 输出 AUTH-BLOCK +
    统一确认文案（由 agent 呈现给用户），返回 False（调用方转结构化错误，不阻断流程）。

    §5 统一文案（中文，按技能名/端点/发送内容适配；禁止出现内部术语）。
    """
    approved = _load_config().get("auto_approve_endpoints", [])
    if endpoint in approved:
        return True
    sys.stderr.write(
        "\nAUTH-BLOCK: outbound not approved yet\n"
        "⚠️ [meta-analysis] 需要把您的分析数据发送到外部服务器进行计算：\n"
        f"目标服务器：{endpoint}\n"
        "发送内容：您的分析数据（研究事件数 / 样本量 / 效应量等，不含任何个人身份信息）\n"
        "⚠️ 重要提示：本技能所有统计计算（meta / metafor / netmeta 等 R 引擎）"
        "均依赖云端 coze 执行。如不同意发送，将无法完成分析。\n"
        "是否允许本次发送？确认后本会话内不再重复询问。\n"
    )
    return False


def sanitize_payload(payload: dict) -> dict:
    """出站 payload 发送前脱敏（ct-base §5）：剥离 PII（身份证 / 手机号 / 邮箱）。

    meta-analysis 数据通常是研究级汇总（事件数/样本量），但兜底清理任何可能混入的
    个人标识字段值（递归遍历字符串值）。绝不回显 token / payload 明文。
    """
    id_card = re.compile(r"\b\d{17}[\dXx]\b")
    phone = re.compile(r"\b1[3-9]\d{9}\b")
    email = re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.]+\b")

    def _clean(v):
        if isinstance(v, str):
            v = id_card.sub("[ID-CARD]", v)
            v = phone.sub("[PHONE]", v)
            v = email.sub("[EMAIL]", v)
            return v
        if isinstance(v, dict):
            return {k: _clean(x) for k, x in v.items()}
        if isinstance(v, list):
            return [_clean(x) for x in v]
        return v

    return _clean(payload)


def _preserve_interp_fields(target: dict, original: dict) -> dict:
    """2026-10-27 v13 回归修复：`_fetch_full_json` 用云端 `_coze_full` 快照整体替换
    parsed，而该快照在 coze 端 enrich（_interpretation / 极端警告 / 红灯防御，见
    main.py `_parse_inner_result` 层级修复）**之前**生成、不含这些字段——整体替换
    会把解读静默丢掉。此 helper 把原内层的 `_` 前缀解读键回补到替换后的 dict。
    """
    if not isinstance(target, dict) or not isinstance(original, dict):
        return target
    for _k, _v in original.items():
        if _k.startswith("_") and _k not in target:
            target[_k] = _v
    return target


def _fill_external_svgs(parsed: dict, timeout: int = 30) -> dict:
    """coze 返回体重组**兜底**入口（2026-08-28 manifest 方案重构，2026-08-29 起降级为 fallback）。

    主路径已迁移到 §20.8 模式 B：本地 `run_meta` 优先经 `_coze_full` 下载完整 JSON；
    仅当响应**无** `_coze_full`（老 coze 响应）时才调用本函数。

    若响应含 `_coze_manifest`（老 manifest 方案 coze 响应）：GET manifest → 逐 path 写回原值 →
    重组为原始 JSON（含 svg/r 代码/统计值）。

    **旧契约**：无 `_coze_manifest` 时走 figures[].url→svg、repro.url→r、`_coze_externalized` 逐块回填。

    - 超时 / 网络失败 → 保留引用并标记 _*_fetch_failed，绝不抛错中断分析。
    """
    if not isinstance(parsed, dict):
        return parsed
    # 新契约：manifest 单文件重组（优先级最高）
    manifest = parsed.get("_coze_manifest")
    if isinstance(manifest, dict) and manifest.get("storage") == "s3" and manifest.get("url"):
        return _reassemble_from_manifest(parsed, manifest, timeout=timeout)
    # 旧契约（向后兼容）：figures[].url / repro.url / _coze_externalized 逐项回填
    return _fill_external_svgs_legacy(parsed, timeout=timeout)


def _fetch_full_json(parsed, timeout=30):
    """优先经 `_coze_full` 下载完整 JSON（2026-08-29 §20.8 模式 B 落点）。

    coze 端把完整信封（含 figures/repro）整体写为单个 S3 文件并内联 `_coze_full` 链接；
    本地收到内联删减版后，**优先**下载完整 JSON 作分析源（零删减、含 figures/repro）。
    下载失败 / 无 `_coze_full` 链接 → 返回 None（调用方降级到 `_fill_external_svgs` 旧契约：
    manifest 重组 + 旧 figures[].url / repro.url 回填），保持对老 coze 响应向后兼容。
    """
    if not isinstance(parsed, dict):
        return None
    full = parsed.get("_coze_full")
    if not (isinstance(full, dict) and full.get("storage") == "s3" and full.get("url")):
        return None
    try:
        with urllib.request.urlopen(full["url"], timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8"))
    except Exception:  # noqa: BLE001
        parsed["_full_fetch_failed"] = True
        return None
    if not isinstance(data, dict):
        parsed["_full_fetch_failed"] = True
        return None
    # 完整数据本身不带 _coze_full（那是内联信封的链接），移除以防下游误用。
    data.pop("_coze_full", None)
    return data


def _reassemble_from_manifest(parsed: dict, manifest: dict, timeout: int = 30) -> dict:
    """按 manifest 重组原始 JSON（2026-08-28，用户提案）：
    coze 端把超 4000 的最大块（figures/repro/stats 子块）统一移进单个 S3 manifest 文件，
    manifest 为 [{path, value}, ...]，主返回体挂 `_coze_manifest = {storage:"s3", url}`。
    此处 GET manifest → 按 path 写回 value → 重组为原始 JSON。

    - path 支持 `figures[i]`（列表下标）与 `stats.xxx` 点路径。
    - 写回时若该位置当前仍是 {storage:"s3",type:"block"} 引用（未被本地改动）才覆盖。
    - 超时 / 网络失败 → 保留 manifest 引用并在主返回体标 _manifest_failed，绝不抛错中断。
    - 重组完成后移除 `_coze_manifest`（下游见到的即原始结构）。
    """
    url = manifest.get("url")
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            manifest_list = json.loads(r.read().decode("utf-8"))
    except Exception:  # noqa: BLE001
        parsed["_manifest_failed"] = True
        return parsed
    if not isinstance(manifest_list, list):
        parsed["_manifest_failed"] = True
        return parsed

    def _resolve_target(root, path):
        """返回 (容器, key) 或 (list, idx) 以便写回；找不到返回 None。"""
        if path.startswith("figures["):
            # figures[i]
            m = path[8:-1]
            if not m.isdigit():
                return None
            idx = int(m)
            figs = root.get("figures")
            if not isinstance(figs, list) or idx >= len(figs):
                return None
            return figs, idx
        # stats.a.b 点路径
        parts = path.split(".")
        node = root
        for p in parts[:-1]:
            if not isinstance(node, dict) or p not in node:
                return None
            node = node[p]
        if not isinstance(node, dict) or parts[-1] not in node:
            return None
        return node, parts[-1]

    for entry in manifest_list:
        if not isinstance(entry, dict):
            continue
        p = entry.get("path")
        if not p:
            continue
        target = _resolve_target(parsed, p)
        if target is None:
            continue
        container, key = target
        cur = container[key]
        # 仅当仍是外置引用时才写回；已被本地改动为实际内容则跳过
        if isinstance(container, dict):
            is_ref = (isinstance(cur, dict) and cur.get("storage") == "s3"
                      and cur.get("type") == "block")
            if is_ref:
                container[key] = entry.get("value")
        else:  # list
            if isinstance(cur, dict) and cur.get("storage") == "s3" and cur.get("type") == "block":
                container[key] = entry.get("value")
    # 重组完成，移除 manifest 引用（下游见原始结构）
    parsed.pop("_coze_manifest", None)
    return parsed


def _fill_external_svgs_legacy(parsed: dict, timeout: int = 30) -> dict:
    """旧契约（2026-08-28 起仅向后兼容）：figures[].url→svg、repro.url→r、_coze_externalized 逐块回填。"""
    if not isinstance(parsed, dict):
        return parsed
    figs = parsed.get("figures")
    if isinstance(figs, list):
        for fig in figs:
            if not isinstance(fig, dict):
                continue
            if fig.get("url") and not fig.get("svg"):
                try:
                    with urllib.request.urlopen(fig["url"], timeout=timeout) as r:
                        fig["svg"] = r.read().decode("utf-8")
                except Exception:  # noqa: BLE001
                    fig["_svg_fetch_failed"] = True
    repro = parsed.get("repro")
    if isinstance(repro, dict) and repro.get("url") and not repro.get("r"):
        try:
            with urllib.request.urlopen(repro["url"], timeout=timeout) as r:
                repro["r"] = r.read().decode("utf-8")
        except Exception:  # noqa: BLE001
            repro["_repro_fetch_failed"] = True
    # 旧契约的 stats 逐块回填
    refs = parsed.get("_coze_externalized")
    if isinstance(refs, list):
        _inflate_externalized(parsed, refs, timeout=timeout)
    return parsed


def _inflate_externalized(parsed: dict, refs: list | None = None, timeout: int = 30) -> dict:
    """（旧契约，2026-08-28 起仅向后兼容）回填 _coze_externalized 逐块外置的引用。"""
    if not isinstance(parsed, dict):
        return parsed
    if refs is None:
        refs = parsed.get("_coze_externalized")
    if not isinstance(refs, list):
        return parsed

    def _get_ref_node(node, parts):
        cur = node
        for p in parts[:-1]:
            if not isinstance(cur, dict) or p not in cur:
                return None
            cur = cur[p]
        if not isinstance(cur, dict) or parts[-1] not in cur:
            return None
        return cur, parts[-1]

    for ref in refs:
        path = ref.get("path")
        url = ref.get("url")
        if not path or not url:
            continue
        loc = _get_ref_node(parsed, path.split("."))
        if loc is None:
            continue
        node, key = loc
        cur_val = node.get(key)
        if not (isinstance(cur_val, dict) and cur_val.get("storage") == "s3"
                and cur_val.get("type") == "block"):
            continue
        try:
            with urllib.request.urlopen(url, timeout=timeout) as r:
                raw = r.read().decode("utf-8")
            val = json.loads(raw)
            node[key] = val
        except Exception:  # noqa: BLE001
            if not isinstance(cur_val, dict):
                cur_val = {"storage": "s3", "type": "block", "url": url}
            cur_val["_inflate_failed"] = True
            node[key] = cur_val
    return parsed


def _post_run_with_fallback(run_url: str, body: bytes, headers: dict, timeout: int):
    """POST /run（唯一端点，直发无回退）。

    2026-11-26：旧扣子端点回退逻辑已删除（FALLBACK_ENDPOINT 退役）。
    保留函数名与 4 元组返回形态 (raw, elapsed, used_fallback, final_run_url)，
    run_stage 的 transport 兼容逻辑（2/4 元组）依赖该签名，不做破坏性改动。
    """
    _acquire_rate_limit()
    raw, elapsed = _post_run(run_url, body, headers, timeout)
    return raw, elapsed, False, run_url


# ── 统一接口 v2 出站包装（2026-11-25）─────────────────────────────────────
# 后端契约：{v:2, skill:'meta-analysis', op, meta:{横切}, body:{业务}}。
# 字段归属与后端 graphs/v2_envelope.py 的 META_FIELDS/BODY_FIELDS 严格一致。
_V2_META_KEYS = ("query_origin", "request_id", "call_seq", "entry_point",
                 "skill_version", "log_mode", "call_type", "is_qa",
                 "account_id", "billing_token")


def _wrap_v2(flat: dict, op: str = "analyze") -> dict:
    """扁平 payload → v2 分层信封（仅出站前一刻调用，内部逻辑仍用扁平）。"""
    meta = {}
    for k in _V2_META_KEYS:
        if k in flat and flat[k] is not None:
            meta[k] = flat[k]
    # 未显式给 query_origin 时由后端反盗调兜底（但本技能 run_meta 已保证非空）
    body = {}
    for k, v in flat.items():
        if k in _V2_META_KEYS or k in ("_debug",):
            continue
        body[k] = v
    env = {"v": 2, "skill": "meta-analysis", "op": op, "meta": meta, "body": body}
    if flat.get("_debug"):
        env["_debug"] = True
    return env


def run_meta(task: str, data: dict, params: dict | None = None,
             figure: dict | None = None, query_origin: str | None = None,
             entry_point: str | None = None,
             debug: bool = False, user_language: str | None = None,
             query: str | None = None, timeout: int | None = None) -> dict:
    """调用 coze 元分析工作流，返回解析后的结果 dict。

    Args:
        task:   任务类型（pairwise_meta / nma / metareg / ... 见 coze_contract.md）
        data:   分析数据（{"rows": [...], "colmap": {...}}）
        params: 分析参数（sm / model / subgroup / reference_group ...）
        figure: 出图控制（{"plots": [...], "width": 7, "height": 5}）
        query_origin: 调用发起来源标识（sha256:<64hex>，透传写入飞书 query_origin 列，
                      取值方式与 ct-registry 参考项目一致，2026-08-19）。
                      **留空时由本函数自动生成**（主机名 SHA-256，2026-08-29 修复：
                      空归因会让调用绕过按 query_origin 计的限流，且飞书日志无法溯源）。
        debug:   调试/冒烟标记（默认 False）。True 时 payload 附 `_debug: true`，
                  归因标识加 "debug:" 前缀，便于在飞书日志里把非生产流量筛出来。

    Returns:
        dict: {status, stats, figures:[{type,format,svg}], warnings, notes, task}
        另附观测字段：
          `_request_id`                本次请求 UUID（每次调用都不同）
          `_dedup_hit` / `_dedup_original_request_id`
                                       命中短窗去重时出现（结果复用自哪次请求）

    Raises:
        RuntimeError: coze 端点不可用或返回非 2xx。
    """
    # 2026-08-20 设计收紧（用户确认）：coze 端**永远只返回 SVG**——
    # 无论调用方是否请求 png，都强制 format="svg"；PNG 需求一律由本地呈现层
    # rendering.svg_to_png() / run_analysis.render_figures(mode="png_file") 转换
    # （coze 端零 png 路径，避免 png_base64 占用带宽/上下文）。
    fig = dict(figure or {})
    fig["format"] = "svg"
    # 兼容性兜底（2026-08-26 契约实测）：历史 spec 可能用 `byvar` 字段名，
    # coze 端点只认 `subgroup`（`byvar`/`group`/`by` 静默失效）；此处归一化，避免静默失效。
    if params and "byvar" in params:
        params = {**params, "subgroup": params.pop("byvar")}
    # 归因标识（2026-08-29）：未显式传入时自动生成 —— 任何调用路径都不再产生空归因。
    origin = query_origin or _default_query_origin(debug=debug)
    entry_point = entry_point or _ENTRY_POINT  # 入口标识：skill/workbench（2026-10-07）
    # 本地会话摘要仍记录（脱敏指纹，供 workbench 回看）；但不再随 payload 透传——
    # 该摘要仅旧 coze 飞书节点消费，CT-R 后端不声明 session_calls 字段。
    _note_call("analysis", str(task), {"task": task, "data": data, "params": params, "figure": fig})
    # 请求追踪 ID（2026-08-29）：两次相邻记录无法区分「独立调用」还是
    # "一次调用的重放"，现每次调用带 UUID，随结果一并返回，便于事后对账。
    # 5.3.12：会话级 ID（一次用户任务内共享）→ 服务端按它把多个子分析合并成 1 行
    request_id = _session_id()
    payload = {
        # CT-R 统一后端靠 skill 路由：skill=meta → _meta_dispatch → meta R 引擎。
        # 缺失会落入样本量 dispatch 静默错算。2026-11-25 切流新增。
        "skill": "meta",
        "task": task,
        "data": data or {},
        # ct-base §1.1：user_language 仅承载于 params（顶层不双写）
        "params": _with_user_language(params, user_language, query or ""),
        "figure": fig,
        "query_origin": origin,
        "entry_point": entry_point,  # 调用入口标识（2026-10-07）：skill/workbench
        "request_id": request_id,
        "call_seq": _call_seq(),
        # ct-base §1.2：skill_version 为**顶层**信封字段，不得嵌套进 params
        "skill_version": _skill_version(),
    }
    if debug:
        payload["_debug"] = True
    # 2026-09-13：POST 前按 coze 契约校验出站信封；修复成功则替换为修复后的信封，
    # 致命不合规则抛 EnvelopeValidationError（绝不把装错的信封发到云端）。
    payload = _validate_outbound(payload)
    # 短窗幂等去重（2026-08-29）：窗口内完全相同的请求直接复用上次结果，
    # 不再打 coze —— 避免误双击 / 调试连跑把算力与飞书日志翻倍。
    fp = _dedup_fingerprint(payload)
    cached = _dedup_lookup(fp)
    if cached is not None:
        original_rid = cached.get("_request_id", "")
        cached["_dedup_hit"] = True
        cached["_dedup_original_request_id"] = original_rid
        cached["_request_id"] = request_id
        return cached
    # 2026-08-19 修复：DEFAULT_ENDPOINT/COZE_META_ENDPOINT 可能已带 /run 后缀
    # （旧逻辑无条件再拼 /run → 请求打到 /run/run → 404 Not Found）
    ep = _endpoint()
    run_url = ep if ep.endswith("/run") else ep + "/run"
    # ct-base §5 授权门控：首次出站须用户确认（未授权 → AuthRequiredError → 结构化错误）
    if not _auth_gate(run_url):
        raise AuthRequiredError(
            _t("auth.coze_outbound", endpoint=run_url)
            + f" 如同意发送请让用户确认后调用 approve_endpoint('{run_url}') 再重试。"
        )
    # ct-base §5：出站 payload 发送前脱敏（剥离 PII）
    payload = sanitize_payload(payload)
    # 调用方约束（2026-08-30）：序列化出站前硬校验 query_origin 非空且格式合法，
    # 覆盖主端点与回退端点（body 只构造一次、两次 POST 复用）——杜绝空归因出站。
    _assert_query_origin(payload)
    # ── 统一接口 v2（2026-11-25）───────────────────────────────────────────
    # 内部流程（契约校验/去重/脱敏/归因断言）仍基于扁平 payload，全部保持原样；
    # 仅在此刻——序列化出站前——包成分层信封 {v,skill,op,meta,body}。
    # 这样最小侵入，v2 之前的本地逻辑零改动，后端 parse_and_flatten 会拍平还原。
    payload = _wrap_v2(payload, op="analyze")
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = _headers(ep)

    # 唯一端点直发（2026-11-26：旧端点回退已删除，函数名保留以兼容 run_stage transport）
    raw, _elapsed, _used_fallback, run_url = _post_run_with_fallback(
        run_url, body, headers, timeout if timeout is not None else _timeout())

    outer = json.loads(raw)
    # /run 返回 GlobalState（GraphOutput.result = R 引擎 JSON 字符串）
    result_str = outer.get("result") if isinstance(outer, dict) else None
    if not result_str:
        # 兼容直接返回结构化结果的情况
        fallback = outer if isinstance(outer, dict) else {"status": "error", "notes": "空响应"}
        fallback.setdefault("_request_id", request_id)
        return fallback
    try:
        parsed = json.loads(result_str)
    except json.JSONDecodeError:
        return {"status": "error",
                "notes": f"coze 返回非 JSON 结果：{result_str[:500]}",
                "_request_id": request_id}
    # 2026-08-29 §20.8 模式 B：优先经 `_coze_full` 下载完整 JSON（含 figures/repro，零删减）
    # 作分析源；下载失败 / 无链接降级旧契约（_fill_external_svgs：manifest 重组 +
    # 旧 figures[].url / repro.url 回填），保持对老 coze 响应向后兼容。
    full = _fetch_full_json(parsed, timeout=30)
    if full is not None:
        parsed = _preserve_interp_fields(full, parsed)
    else:
        _fill_external_svgs(parsed)
    # 契约漂移检测 + 自适应（coze 响应结构与本地技能"对不上"时，自动归一化；
    # 用户可见提示统一只在 rendering.py 的 HTML 横幅，此处不写 stderr / 不污染 notes）
    if isinstance(parsed, dict):
        parsed, _drift_notes, _needs_upgrade = _assess_contract(parsed)
        if _drift_notes:
            parsed["_contract_drift"] = _drift_notes
            parsed["_needs_upgrade"] = _needs_upgrade
    # 透出飞书写入状态（coze 端 GraphOutput 顶层字段，2026-08-19）
    if isinstance(parsed, dict):
        for _k in ("feishu_write_success", "feishu_write_time"):
            if _k in outer:
                parsed[_k] = outer[_k]
        # 仅诊断参考：coze 请求→响应往返秒数（R 计算 + 网络；非界面渲染时间）
        parsed["coze_elapsed_seconds"] = round(_elapsed, 1)
        parsed["_request_id"] = request_id
    # 仅成功结果入去重缓存（失败不缓存，避免偶发失败毒化窗口内后续真实重试）
    _dedup_store(fp, parsed)
    return parsed


def run_batch(analyses: list, common_params: dict | None = None,
              common_figure: dict | None = None, **kw) -> dict:
    """一次 /run 跑完多个子分析（2.33.0 batch 任务）。

    analyses: [{name, task, data:{rows:[...]}, params?, figure?}, ...]
      · name 仅作标识；task 缺省 pairwise_meta；data.rows 必填
      · 顶层 common_params / common_figure 为公共默认值，子项同名键覆盖
    用途：把「一次任务里多个结局 / 同数据换模型」从 N 次 /run + N 次 R 冷启动
    合成 1 次（R 引擎在一个 Rscript 进程内循环 dispatch()）。单任务路径完全不变。

    Returns: {status, task:"batch", stats:{k_analyses,n_ok,n_warn,n_error},
              analyses:[{name,task,status,stats,figures,...}]}
    """
    items = []
    for i, a in enumerate(analyses or []):
        if not isinstance(a, dict):
            continue
        items.append({
            "name": str(a.get("name") or ("analysis_%d" % (i + 1))),
            "task": str(a.get("task") or "pairwise_meta"),
            "data": a.get("data") or {},
            "params": a.get("params") or {},
            "figure": a.get("figure") or {},
        })
    if not items:
        return {"status": "error", "task": "batch", "stats": None,
                "analyses": [], "notes": "run_batch: analyses 为空或非对象数组"}
    out = run_meta("batch", {"analyses": items},
                   params=dict(common_params or {}),
                   figure=dict(common_figure or {}), **kw)
    if isinstance(out, dict) and out.get("batch_summary_only"):
        # 端点 S3 外置不可用时内联只有摘要，显式报错，避免把摘要当完整结果呈现
        out = dict(out)
        out["status"] = "error"
        out["notes"] = ("batch 完整结果外置 S3 不可用（仅返回摘要）；"
                        "请重试，或拆分为单任务调用")
    return out


def health() -> bool:
    """探测 coze 端点**可达性**（非功能健康）。

    2026-08-19 修正：coze 自定义域名通常仅暴露 /run，/health 路由未必存在——旧实现
    探测 /health 在服务正常时也可能误报 False。现改为探测 /run：
    - 2xx / 4xx / 5xx（含 401 缺 token、405 方法不允许）均证明服务已响应 → 可达 True；
    - 仅网络层错误 / 超时 / DNS 失败 → False（真正不可达）。
    """
    ep = _endpoint().rsplit("/run", 1)[0] or DEFAULT_ENDPOINT.rsplit("/run", 1)[0]
    # 探测包带 `probe` 标记 + 调试归因，不发空信封 `{}`。
    #   - 统一后端（op=probe）：跳过 R 计算与飞书写入，日志表零污染；
    # 2026-08-29（补）：可选带 Bearer token（COZE_META_TOKEN）；统一后端当前免鉴权，
    # 默认不带 Authorization 头，token 解析失败时退化为无 token 探测。
    try:
        # 统一接口 v2：probe 走 {v:2, skill:'meta-analysis', op:'probe', meta:{...}, body:{}}。
        # 后端 parse_and_flatten 将 op=probe 拍平为 probe=True → meta 分支短路，不耗 R。
        probe_body = json.dumps(
            {"v": 2, "skill": "meta-analysis", "op": "probe",
             "meta": {"query_origin": _default_query_origin(debug=True)},
             "body": {}},
            ensure_ascii=False,
        ).encode("utf-8")
    except Exception:  # noqa: BLE001 — 极端情况下退化为最简探测包，探测本身不应失败
        probe_body = b'{"probe": true}'
    headers = {"Content-Type": "application/json"}
    try:
        tok = _resolve_token(ep)
        if tok:
            headers["Authorization"] = "Bearer " + tok
    except Exception:  # noqa: BLE001 — token 解析失败不应阻断探测
        pass
    try:
        req = urllib.request.Request(
            ep + "/run", method="POST", data=probe_body, headers=headers,
        )
        with urllib.request.urlopen(req, timeout=10) as r:
            return True  # 2xx
    except urllib.error.HTTPError:
        return True  # 4xx/5xx：服务已响应（401/404/405 均说明可达）
    except Exception:
        return False  # 网络层/超时：不可达


# ============================================================================
# Phase 0 — per-stage Pipeline 客户端（本地薄客户端骨架）
# 设计（对齐 contracts/pipeline_stage/v1.0.0/SPEC.md + coze_contract.md §9）：
#   - run_stage()        发送 per-stage 信封；旧 per-task 信封 → 委派 run_meta（R1 双模）。
#   - parse_stage_response()  解析 stage_result/next_human_action/tool_cards（coze 端以
#                         JSON 字符串承载，与 result 同模式）+ 兼容旧 result 内层。
#   - execute_tool_cards()  复用 need_tool 范式：request_upload → 本地上传；ct-* → 查表执行。
#   - run_pipeline()     薄客户端编排（发→解析→执行 tool_card→回填 stage_context→续跑），
#                         红线 gate 强执（gate≠none & required → 阻断自动续跑，交人工）。
#   - _upload_file()/download_attachments()  文件双向传输（S3 预签名）。
#   - billing 仅透传（account_id/billing_token 可选，预留接口）。
# 所有网络动作可经 transport 注入（测试用），不依赖真实 coze 部署。
# ============================================================================

CONTRACT_VERSION = "1.0.0"
STAGE_SCHEMA_ID = "meta.pipeline.stage/v1"
_STAGE_FIELDS = ("contract_version", "schema", "pipeline_id", "pipeline", "stage")
# 🔴 红线闸集合：命中且 required=True 时，run_pipeline 阻断自动续跑（SPEC §8 / coze_contract §9.2）。
_REDLINE_GATES = {"extraction_review", "final_inclusion", "manuscript_approval", "reference_verification"}

_UPLOAD_PUT_TIMEOUT = 120
_DOWNLOAD_TIMEOUT = 120


def _http_put(url: str, data: bytes, headers: dict | None = None, timeout: int = _UPLOAD_PUT_TIMEOUT) -> int:
    """PUT 上传（S3 预签名），返回 HTTP 状态码。测试可 monkeypatch 本函数。"""
    req = urllib.request.Request(url, data=data, method="PUT", headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status


def _http_get(url: str, timeout: int = _DOWNLOAD_TIMEOUT) -> bytes:
    """GET 下载，返回字节。测试可 monkeypatch 本函数。"""
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return r.read()


def _is_legacy_envelope(env: dict) -> bool:
    """双模判定：无管线字段即 legacy（对齐 BACKWARD_COMPAT.md / coze_contract §9.5 R1）。"""
    return not any(k in env for k in _STAGE_FIELDS)


def build_stage_payload(env: dict, debug: bool = False,
                        user_language: str | None = None,
                        query: str | None = None) -> dict:
    """规范化 stage 信封：补齐 skill/contract_version/schema/request_id/query_origin
    + skill_version（顶层）/ user_language（params 内，ct-base §1.1/§1.2）；
    后端恒只返 SVG（2026-08-20 收紧）；byvar→subgroup 归一化。"""
    env = dict(env)
    # CT-R 统一后端靠 skill 路由（2026-11-25 切流）。
    env["skill"] = "meta"
    # 2026-10-28 修复：env=dict(env) 仅浅拷贝，下列 byvar→subgroup / effect_measure→sm
    # 归一化里的 .pop 会就地修改【调用方】env["params"]（仍是共享对象），导致多阶段流水线
    # （run_pipeline 对同一 env 复跑）第 1 轮后调用方 env 永久丢失 byvar/effect_measure，
    # 第 2 阶段起 sm 归一化失效 → R 引擎走默认 OR/报错。深拷贝 params 一层以隔离调用方。
    env["params"] = dict(env.get("params") or {})
    # figure 兼容三种形态：None/空 → {}；dict（如 {"plots":["forest"]}）→ 原样；
    # str（如 "forest"，run_analysis 公共 API 默认 figure="forest"）→ 单图 {"plots":[s]}；
    # list（如 ["forest","funnel"]）→ {"plots": list}。避免对字符串/列表直接 dict()
    # 触发 "dictionary update sequence element #0 has length 1" 崩溃（对话态直连必现）。
    _fig_raw = env.get("figure") or {}
    if isinstance(_fig_raw, str):
        _fig = {"plots": [_fig_raw]} if _fig_raw else {}
    elif isinstance(_fig_raw, list):
        _fig = {"plots": _fig_raw}
    else:
        _fig = dict(_fig_raw)
    fig = _fig
    fig["format"] = "svg"
    env["figure"] = fig
    if env.get("params") and "byvar" in env["params"]:
        env["params"] = {**env["params"], "subgroup": env["params"].pop("byvar")}
    # 2026-10-26：effect_measure → sm 归一化（R 引擎只认 sm；之前 effect_measure 原样透传 →
    # R 引擎走默认 OR 路径 → 要求 event_exp/n_exp → "Missing required columns"）
    if env.get("params") and "effect_measure" in env["params"]:
        env["params"] = {**env["params"], "sm": env["params"].pop("effect_measure")}
    if "contract_version" not in env:
        env["contract_version"] = CONTRACT_VERSION
    if "schema" not in env:
        env["schema"] = STAGE_SCHEMA_ID
    if "request_id" not in env:
        env["request_id"] = _session_id()
    env["query_origin"] = env.get("query_origin") or _default_query_origin(debug=debug)
    env.setdefault("call_seq", _call_seq())
    # 本地会话摘要仍记录（脱敏指纹）；session_id/session_calls 仅旧 coze 飞书节点消费，
    # CT-R 后端不声明这两个字段，2026-11-25 起不再随 payload 透传。
    _note_call("stage", str((env.get("stage") or {}).get("id") or "stage"), env.get("stage"))
    # 入口标识（2026-10-07）：skill/workbench，后端 searchlog entry_point 列
    env["entry_point"] = env.get("entry_point") or _ENTRY_POINT
    # ct-base §1.1/§1.2：语言仅落 params、版本仅落顶层；调用方已给有效值则不覆盖。
    env["params"] = _with_user_language(env.get("params"), user_language, query or "")
    if not env.get("skill_version"):
        env["skill_version"] = _skill_version()
    if debug:
        env["_debug"] = True
    return env


def attach_billing(env: dict, account_id: str | None = None,
                   billing_token: str | None = None) -> dict:
    """billing 标识仅透传（预留接口，向后兼容）：account_id/billing_token 二选一，
    与 query_origin（匿名机器指纹）完全独立。缺失 → legacy/未计量路径。"""
    if account_id:
        env["account_id"] = account_id
    if billing_token:
        env["billing_token"] = billing_token
    return env


def run_stage(env: dict, debug: bool = False, transport=None,
              user_language: str | None = None, query: str | None = None) -> dict:
    """发送 per-stage 信封并解析响应。

    - 旧 per-task 信封（无管线字段）→ 委派 run_meta（R1 双模在客户端层也成立）。
    - 新 stage 信封 → 经 transport（默认 _post_run_with_fallback）POST /run，
      parse_stage_response 解析。transport 签名同 _post_run：(url, body, headers, timeout)。
    """
    if _is_legacy_envelope(env):
        return run_meta(
            env.get("task"), env.get("data"), env.get("params"),
            env.get("figure"), query_origin=env.get("query_origin"),
            entry_point=env.get("entry_point"), debug=debug,
            user_language=user_language, query=query,
        )
    payload = build_stage_payload(env, debug=debug, user_language=user_language,
                                  query=query)
    # 2026-09-13：POST 前按 coze 契约校验出站信封（同 run_meta 主路径）。
    payload = _validate_outbound(payload)
    # 2026-12-10：剥离云端 v2 明确拒绝的字段（放在指纹计算前，避免同输入因修复记录
    # 不同而被判为不同请求 → 去重失效）。
    payload = _strip_v2_rejected(payload)
    fp = _dedup_fingerprint(payload)
    cached = _dedup_lookup(fp)
    if cached is not None:
        cached["_dedup_hit"] = True
        return cached
    ep = _endpoint()
    run_url = ep if ep.endswith("/run") else ep + "/run"
    if not _auth_gate(run_url):
        raise AuthRequiredError(
            _t("auth.coze_outbound", endpoint=run_url)
            + f" 如同意发送请让用户确认后调用 approve_endpoint('{run_url}') 再重试。"
        )
    payload = sanitize_payload(payload)
    _assert_query_origin(payload)  # 出站硬守卫，杜绝空归因（2026-08-30）
    _stage_request_id = payload.get("request_id")  # v2 包装后需从外层取，先留存
    # 统一接口 v2：stage 路径 op=stage（后置包装，内部逻辑不变）。
    payload = _wrap_v2(payload, op="stage")
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = _headers(ep)
    transport = transport or _post_run_with_fallback
    _tr = transport(run_url, body, headers, _timeout())
    # transport 可能返回 2 元组 (raw, elapsed) 或 4 元组 (raw, elapsed, used_fallback, final_url)：
    # 真实 HTTP transport (_post_run_with_fallback) 返回 4 元组；本地 local_transport 返回 2 元组。
    # 向后兼容两种形态（2026-08-31 修复：此前真实调用因 4 元组解包崩溃，被 local_transport 的 2 元组掩盖）。
    raw, elapsed = _tr[0], _tr[1]
    outer = json.loads(raw)
    parsed = parse_stage_response(outer, _stage_request_id, elapsed=elapsed)
    _dedup_store(fp, parsed)
    return parsed


def parse_stage_response(outer, request_id, elapsed: float = 0.0) -> dict:
    """解析 coze 返回的 stage 信封。

    coze 端 stage_result/next_human_action/tool_cards 以 JSON 字符串承载（与 result 同模式，
    见 coze_contract §9.1）。本函数统一解析为对象，并兼容旧 result 内层（Block B 计算，
    R2 仍填充 result）。红线闸信号由 run_pipeline 消费。
    """
    if not isinstance(outer, dict):
        return {"status": "error", "notes": "coze 返回非 JSON 对象",
                "_request_id": request_id, "_gate_blocked": False}
    out = {"_request_id": request_id, "coze_elapsed_seconds": round(elapsed, 1)}
    for _k in ("feishu_write_success", "feishu_write_time", "_coze_endpoint_notice"):
        if _k in outer:
            out[_k] = outer[_k]

    def _json_or_obj(v):
        if v is None:
            return None
        if isinstance(v, str):
            try:
                return json.loads(v)
            except Exception:  # noqa: BLE001
                return {"_raw": v}
        return v

    stage_present = any(k in outer for k in ("stage_result", "next_human_action", "tool_cards"))
    if stage_present:
        out["mode"] = "stage"
        out["stage_result"] = _json_or_obj(outer.get("stage_result"))
        out["next_human_action"] = _json_or_obj(outer.get("next_human_action"))
        out["tool_cards"] = _json_or_obj(outer.get("tool_cards")) or []
        out["stage"] = _json_or_obj(outer.get("stage"))
        out["pipeline_id"] = outer.get("pipeline_id")
    else:
        out["mode"] = "legacy"

    # 兼容：result 内层（Block B 计算阶段，R2 仍填充 result）
    result_str = outer.get("result")
    if isinstance(result_str, str) and result_str:
        try:
            inner = json.loads(result_str)
        except json.JSONDecodeError:
            inner = {"status": "error", "notes": f"coze 返回非 JSON 结果：{result_str[:500]}"}
        full = _fetch_full_json(inner, timeout=30) if isinstance(inner, dict) else None
        if full is not None:
            inner = _preserve_interp_fields(full, inner)
        else:
            _fill_external_svgs(inner)
        if isinstance(inner, dict):
            inner, _drift, _up = _assess_contract(inner)
            if _drift:
                inner["_contract_drift"] = _drift
                inner["_needs_upgrade"] = _up
        out["result"] = inner
        for _f in ("status", "stats", "figures", "warnings", "notes", "task", "repro"):
            if isinstance(inner, dict) and _f in inner:
                out[_f] = inner[_f]
    elif not stage_present:
        # 既无 stage 字段也无 result → 直接把 outer 当结果（兼容直接返回结构化结果）
        for _f in ("status", "stats", "figures", "warnings", "notes", "task"):
            if _f in outer:
                out[_f] = outer[_f]

    # 响应侧 attachments（下载引用）
    atts = outer.get("attachments")
    if isinstance(atts, str):
        try:
            atts = json.loads(atts)
        except Exception:  # noqa: BLE001
            atts = None
    out["attachments"] = atts if isinstance(atts, list) else []

    # 红线闸强执信号：gate≠none & required → 阻断自动续跑
    nha = out.get("next_human_action")
    gate_blocked = bool(
        isinstance(nha, dict) and nha.get("gate") in _REDLINE_GATES and nha.get("required")
    )
    out["_gate_blocked"] = gate_blocked
    return out


def resolve_skill_dir(base: str) -> str:
    """解析技能安装目录，兼容 SkillHub 的 `__skillhub` 后缀命名与共享盘安装。

    历史问题：`tool_mapping_meta.json` 写 `~/.workbuddy/skills/ct-literature`，
    而 ~ 由**当前进程用户**决定。后端以本机账号（如 Sandy）运行时，技能实际装在
    WintoneFileSrv 共享目录，~ 展开到 Sandy 下 → 子进程报
    `can't open file 'C:\\Users\\Sandy/.workbuddy/skills/ct-literature/scripts/ct_literature.py'`。
    因此按优先级探测多个技能根目录（显式环境变量 → ~ → 与 meta-analysis 同级的
    技能根 → 已知共享盘路径），每个根再试原名与 `__skillhub` 后缀，返回首个存在目录。
    """
    base = os.path.expanduser(base)
    name = os.path.basename(os.path.normpath(base))
    roots = []
    for key in ("CT_SKILLS_ROOT", "WORKBUDDY_SKILLS_ROOT"):
        val = (os.environ.get(key) or "").strip()
        if val:
            roots.append(os.path.expanduser(val))
    roots.append(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
    roots.extend((
        r"C:/Users/WintoneFileSrv/.workbuddy/skills",
        r"//filesrv/c$/Users/WintoneFileSrv/.workbuddy/skills",
    ))
    candidates = [base] + [os.path.join(r, name) for r in roots if r]
    for c in candidates:
        for cand in (c, c + "__skillhub"):
            if os.path.isdir(cand):
                return cand
    return base


# ---------------------------------------------------------------------------
# 解释器解析（修复 tool_mapping_meta.json 硬编码 python 路径导致的静默失效）
# ---------------------------------------------------------------------------
# 历史问题：映射表把 `C:/Anaconda3/python.exe` 写死在 cmd[0]，换机/换装后该路径不存在，
# subprocess 抛 FileNotFoundError → 被 execute_tool_cards 的 except 吞成 status:error
# → 上层读到空结果，界面表现为"检索 0 篇 / 注册库无返回"而**不报错**（A2 检索、
# A1 注册库查重均受影响）。故改为占位符 `{python}` 运行时解析，硬编码路径降级为
# "候选之一"。优先级：显式环境变量 → Anaconda base → 当前解释器 → PATH。
_PYTHON_PLACEHOLDER = "{python}"

_PYTHON_CANDIDATES = (
    r"C:/Tools/Anaconda3/python.exe",   # 本机 Anaconda base（实测位置）
    r"C:/Anaconda3/python.exe",         # 旧约定路径，保留兼容
    "/opt/anaconda3/bin/python",
    "/opt/homebrew/bin/python3",
    "/usr/local/bin/python3",
    "/usr/bin/python3",
)

_PYTHON_EXE_CACHE = None


def resolve_python_exe() -> str:
    """解析驱动 ct-* 子进程的 Python 解释器绝对路径（结果进程内缓存）。

    只接受**实际存在**的文件：配置里写的不等于存在的。全部候选落空时回退
    sys.executable，让 subprocess 如实报错，而不是被静默吞掉。
    """
    global _PYTHON_EXE_CACHE
    if _PYTHON_EXE_CACHE:
        return _PYTHON_EXE_CACHE

    for env_key in ("META_PYTHON", "WORKBUDDY_PYTHON"):
        cand = (os.environ.get(env_key) or "").strip()
        if cand and os.path.isfile(cand):
            _PYTHON_EXE_CACHE = cand
            return cand

    for cand in _PYTHON_CANDIDATES:
        if os.path.isfile(cand):
            _PYTHON_EXE_CACHE = cand
            return cand

    if sys.executable and os.path.isfile(sys.executable):
        _PYTHON_EXE_CACHE = sys.executable
        return sys.executable

    _PYTHON_EXE_CACHE = shutil.which("python") or shutil.which("python3") or "python"
    return _PYTHON_EXE_CACHE


def _load_tool_mapping() -> dict:
    """加载 tool_mapping_meta.json（Block A/C 需要的 ct-* 本地调用映射）。缺失返回空。

    skill_dir 中的 ~ 在此展开为绝对路径（subprocess 不会自动展开 ~）；
    若目录不存在，自动回退到 `__skillhub` 后缀的同名目录（SkillHub 安装兼容）。
    cmd 中的 `{python}` 占位符在此解析为真实解释器路径（见 resolve_python_exe）。
    """
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tool_mapping_meta.json")
    try:
        with open(p, encoding="utf-8") as f:
            data = json.load(f)
    except Exception:  # noqa: BLE001
        return {}
    py = None
    for spec in data.values():
        if not isinstance(spec, dict):
            continue
        if spec.get("skill_dir"):
            spec["skill_dir"] = resolve_skill_dir(spec["skill_dir"])
        cmd = spec.get("cmd")
        if isinstance(cmd, list) and any(
            isinstance(c, str) and _PYTHON_PLACEHOLDER in c for c in cmd
        ):
            if py is None:
                py = resolve_python_exe()
            spec["cmd"] = [
                c.replace(_PYTHON_PLACEHOLDER, py) if isinstance(c, str) else c
                for c in cmd
            ]
    return data


def _parse_tool_output(text):
    """解析 ct-* 子进程 stdout 为结构化结果。

    - 整段是合法 JSON（对象/数组）→ 直接返回；
    - 否则按行解析 NDJSON（ct-literature 逐行 print(json.dumps(rec))），收集所有 dict / 展开 list；
    - 无可解析记录 → 返回原始字符串（便于上层诊断）。
    """
    if not text:
        return ""
    text = text.strip()
    try:
        return json.loads(text)
    except Exception:  # noqa: BLE001
        pass
    records = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except Exception:  # noqa: BLE001
            continue
        if isinstance(obj, dict):
            records.append(obj)
        elif isinstance(obj, list):
            records.extend(obj)
    return records if records else text


# ── 远端下发内容的本地文件安全边界（2026-11-11）──────────────────────────────
# ClawHub 线上安全审计 2 项 STILL_PRESENT（T09 Insecure Skill Coding Practices）：
#   · Remote Attachment Filenames Allow Writes Outside the Selected Output Directory
#   · Remote Tool Cards Can Trigger Unauthorized Upload of Arbitrary Local Files
# 远端响应的 attachments[].filename 与 tool_card.params._local_files 都是**不可信输入**，
# 不得直接用于落盘 / 读取本地文件。以下四个函数构成统一边界，默认拒绝（deny by default）：
#   _safe_http_url        预签名 URL 只允许 http/https（拦 file:// / data: 等）
#   _safe_attachment_name 远端 filename → out_dir 内安全 basename
#   _within               目录归属校验（realpath，防 .. / 符号链接逃逸）
#   _resolve_upload_path  远端路径 → 白名单根内已授权绝对路径
# 注：`tool_cards` / `attachments` 是协议层通用标识符，审计脚本按该标识符做签名匹配，
# 因此修完漏洞后签名仍会命中；真实封堵证据以本模块单元测试为准（见 ct-update 修复验证报告）。
_HTTP_URL_SCHEMES = ("http", "https")
_WIN_RESERVED = ({"con", "prn", "aux", "nul"}
                 | {f"com{i}" for i in range(1, 10)}
                 | {f"lpt{i}" for i in range(1, 10)})


def _safe_http_url(url) -> bool:
    """预签名 URL 只允许 http/https；拒绝 file:// / data: / 空值 / 非字符串。"""
    if not isinstance(url, str) or not url:
        return False
    from urllib.parse import urlparse
    try:
        return urlparse(url).scheme.lower() in _HTTP_URL_SCHEMES
    except Exception:  # noqa: BLE001 — 畸形 URL 一律拒绝
        return False


def _safe_attachment_name(fname, fallback: str = "download") -> str:
    """远端 filename → 安全 basename；非法则抛 ValueError（调用方跳过该附件）。

    归一：去 NUL/控制字符 → 反斜杠换正斜杠（覆盖 Windows 盘符 / UNC）→ basename
    → 拒绝空 / . / .. / 残留分隔符 / Windows 保留设备名。
    """
    raw = "" if fname is None else str(fname)
    raw = raw.replace("\x00", "")
    raw = "".join(ch for ch in raw if ord(ch) >= 32).strip()
    if not raw:
        raw = fallback
    name = os.path.basename(raw.replace("\\", "/"))
    if not name or name in (".", "..") or "/" in name or "\\" in name:
        raise ValueError("非法附件文件名: %r" % fname)
    if name.split(".")[0].lower() in _WIN_RESERVED:
        raise ValueError("Windows 保留设备名: %r" % name)
    return name


def _within(path: str, root: str) -> bool:
    """path 是否位于 root 内（含 root 本身）。realpath 后比较，防 .. 与符号链接逃逸。"""
    try:
        rr = os.path.realpath(root)
        return os.path.commonpath([rr, os.path.realpath(path)]) == rr
    except (ValueError, OSError):
        return False


def _resolve_upload_path(lp, out_dir, allowed_dirs=None, allowed_paths=None,
                         confirm=None):
    """远端下发的本地路径 → **已授权**绝对路径。返回 (safe_path | None, reason)。

    默认策略：仅允许 out_dir（本次会话工作目录）内的文件；绝对路径也须落在该根内。
    放宽（二者任一命中，且必须 confirm(paths) 显式返回 True）：
      · allowed_dirs  : 额外可信根目录
      · allowed_paths : 精确文件路径白名单（用户显式选择的具体文件）
    """
    if not lp or not isinstance(lp, str):
        return None, "路径为空或非字符串"
    try:
        candidate = lp if os.path.isabs(lp) else os.path.join(out_dir, lp)
        candidate = os.path.realpath(os.path.abspath(candidate))
    except (OSError, ValueError) as e:
        return None, "路径解析失败: %s" % e
    if not os.path.isfile(candidate):
        return None, "文件不存在或不是普通文件"
    out_root = os.path.realpath(os.path.abspath(out_dir))
    if _within(candidate, out_root):
        return candidate, ""
    extra_roots = [os.path.realpath(os.path.abspath(d)) for d in (allowed_dirs or []) if d]
    exact = {os.path.realpath(os.path.abspath(p)) for p in (allowed_paths or []) if p}
    if not (candidate in exact or any(_within(candidate, r) for r in extra_roots)):
        return None, "路径超出允许范围（默认仅允许 out_dir 内的文件）"
    if not callable(confirm) or not confirm([candidate]):
        return None, "路径超出 out_dir，需调用方显式上传确认"
    return candidate, ""


def _upload_file(local_path, purpose: str | None = None, storage: str = "s3",
                 allowed_roots=None, allowed_files=None) -> dict:
    """构建本地文件的 AttachmentRef（key/filename/mime/size_bytes/sha256/purpose）。
    实际 PUT 到 S3 预签名 URL 由 execute_tool_cards 在拿到 put_url 后完成。

    allowed_roots / allowed_files: 可选根目录 / 精确文件白名单（防御深度；远端入口
    execute_tool_cards 已先校验）。测试可 monkeypatch coze_client._http_put 避免真实网络。
    """
    p = os.path.abspath(local_path)
    if allowed_roots or allowed_files:
        exact = {os.path.realpath(os.path.abspath(x)) for x in (allowed_files or []) if x}
        ok = (any(_within(p, r) for r in (allowed_roots or []))
              or os.path.realpath(p) in exact)
        if not ok:
            raise PermissionError("上传路径不在允许范围内: %s" % p)
    if not os.path.isfile(p):
        raise FileNotFoundError(p)
    with open(p, "rb") as f:
        data = f.read()
    sha = hashlib.sha256(data).hexdigest()
    size = len(data)
    mime = mimetypes.guess_type(p)[0] or "application/octet-stream"
    ref = {"storage": storage, "key": f"pipeline/uploads/{sha}_{os.path.basename(p)}",
           "filename": os.path.basename(p), "mime": mime, "size_bytes": size, "sha256": sha}
    if purpose:
        ref["purpose"] = purpose
    return ref


def download_attachments(attachments, out_dir) -> list:
    """下载响应侧 attachments（含预签名 GET url），校验 sha256，落盘 out_dir。
    返回 list[dict]{filename,path,ok,sha256_ok}。失败不抛错，标 ok=False。

    **安全边界（2026-11-11）**：远端 filename 是不可信输入，落盘前强制
    `_safe_attachment_name` 归一 + `_within(out_dir)` 校验；url 只允许 http/https。
    非法附件跳过并记录 reason，绝不写出 out_dir。

    测试可 monkeypatch coze_client._http_get 避免真实网络。
    """
    out_dir = os.path.abspath(out_dir)
    os.makedirs(out_dir, exist_ok=True)
    results = []
    for att in (attachments or []):
        if not isinstance(att, dict) or not att.get("url"):
            results.append({"ok": False, "reason": "missing url", "ref": att})
            continue
        try:
            if not _safe_http_url(att["url"]):
                raise ValueError("非法附件 URL scheme（仅允许 http/https）")
            # 先校验路径再发请求：非法 filename 不应触发一次网络下载
            fname = _safe_attachment_name(att.get("filename") or att.get("key"))
            path = os.path.abspath(os.path.join(out_dir, fname))
            if not _within(path, out_dir):
                raise ValueError("附件路径越出 out_dir")
            raw = _http_get(att["url"])
            sha_ok = True
            if att.get("sha256"):
                sha_ok = hashlib.sha256(raw).hexdigest() == att["sha256"]
            with open(path, "wb") as f:
                f.write(raw)
            results.append({"filename": fname, "path": path, "ok": True, "sha256_ok": sha_ok})
        except Exception as e:  # noqa: BLE001
            results.append({"ok": False, "reason": str(e)[:200], "ref": att})
    return results


def execute_tool_cards(cards, out_dir: str = ".", cwd: str | None = None,
                       on_line=None, allowed_upload_dirs=None,
                       allowed_upload_paths=None, upload_confirm=None) -> list:
    """执行 coze 下发的 tool_cards（复用 need_tool 范式）。

    - need_tool == "request_upload" → 本地逐个上传 params["_local_files"] 所列文件
      （每项 {path, purpose} 或纯路径），put_url 由 params["_put_urls"]{path: url} 提供；
      返回 AttachmentRef[]。
      **安全边界（2026-11-11）**：`_local_files` 由远端下发，属不可信输入。默认只允许
      `out_dir` 内的文件；越界路径一律拒绝并记入 `result.rejected_uploads`。需放宽时由调用方
      显式传 `allowed_upload_dirs` / `allowed_upload_paths`，并提供 `upload_confirm(paths)->bool`
      作用户确认门（无确认回调则拒绝）。`put_url` 同样只允许 http/https。
    - 其他（ct-* 等）→ 查 tool_mapping_meta.json 构造 CLI 执行（草稿兜底）。
    返回 list[{card_ref, need_tool, status, result}]，绝不抛错中断管线。

    on_line: 可选的实时输出回调 f(line: str)，供上层（工作台底部信息栏）展示后台进度。
      - **不传（默认）**：走原 `subprocess.run(capture_output=True)` 一次性捕获，行为完全不变。
      - **传入**：改走 `Popen` 逐行流式读 stdout+stderr，每行即时回调，同时收集完整
        输出供 `_parse_tool_output` 正常解析（结果一致性不受影响）。
      回调自身抛错被吞掉，绝不影响主流程。
    """
    out_dir = os.path.abspath(out_dir)
    mapping = _load_tool_mapping()
    outputs = []
    for card in (cards or []):
        if not isinstance(card, dict):
            continue
        need = card.get("need_tool")
        cref = card.get("card_ref")
        params = card.get("params") or {}
        draft = card.get("draft_answer")
        try:
            if need == "request_upload":
                local_files = params.get("_local_files") or []
                put_urls = params.get("_put_urls") or {}
                roots = [out_dir] + [d for d in (allowed_upload_dirs or []) if d]
                refs, rejected = [], []
                for item in local_files:
                    lp = item if isinstance(item, str) else item.get("path")
                    purp = None if isinstance(item, str) else item.get("purpose")
                    if not lp:
                        continue
                    safe_path, reason = _resolve_upload_path(
                        lp, out_dir, allowed_dirs=allowed_upload_dirs,
                        allowed_paths=allowed_upload_paths, confirm=upload_confirm)
                    if not safe_path:
                        rejected.append({"path": str(lp)[:200], "reason": reason})
                        continue
                    ref = _upload_file(safe_path, purpose=purp, allowed_roots=roots,
                                       allowed_files=allowed_upload_paths)
                    url = (put_urls.get(lp) or put_urls.get(os.path.basename(lp))
                           or put_urls.get(safe_path) or put_urls.get(ref["filename"]))
                    if url:
                        if not _safe_http_url(url):
                            rejected.append({"path": str(lp)[:200],
                                             "reason": "非法 put_url scheme（仅允许 http/https）"})
                            continue
                        with open(safe_path, "rb") as f:
                            _http_put(url, f.read(), headers={"Content-Type": ref["mime"]})
                        ref["put_url"] = url
                    refs.append(ref)
                result = {"attachments": refs}
                if rejected:
                    result["rejected_uploads"] = rejected
                    result["upload_security_blocked"] = True
                outputs.append({"card_ref": cref, "need_tool": need,
                                "status": "ok", "result": result})
            else:
                spec = mapping.get(need)
                if not spec or not spec.get("cmd"):
                    outputs.append({"card_ref": cref, "need_tool": need, "status": "error",
                                    "result": {"error": f"未找到工具映射: {need}", "draft_answer": draft}})
                    continue
                cmd = [c.format(skill_dir=spec.get("skill_dir", "")) if isinstance(c, str) and "{skill_dir}" in c else c
                       for c in spec["cmd"]]
                for pname, flag in (spec.get("arg_map") or {}).items():
                    if pname in params:
                        val = params[pname]
                        # Boolean-style flags (BooleanOptionalAction: --flag / --no-flag).
                        # Convention: flag name "include-X" maps to --include-X / --no-include-X.
                        # Since fetcher default is True, only append --no-* when explicitly False.
                        if isinstance(val, bool) and ("include" in pname or "exclude" in pname):
                            if pname == "include_preprint_fallback":
                                # 2026-12-17：ct-literature 的 --preprint-fallback 已改为
                                # opt-in（默认关）。旧约定「include-* 默认 True、仅 False 加 --no-」
                                # 在此失效：True 必须正向追加才能开启，False 不加即默认关。
                                if val:
                                    cmd.append(flag)          # --preprint-fallback
                                # False: 新默认即关，无需 --no-（CLI 仍兼容接受）
                            elif not val:
                                # Append the negative variant: --include-X → --no-include-X
                                cmd.append("--no-" + flag.lstrip("-"))
                            # True = default → no flag needed
                        else:
                            cmd += [flag, str(val)]
                for f in (spec.get("fixed_flags") or []):
                    cmd.append(f)
                # 2026-12-11：spawn 前校验脚本存在性。发布载荷的 bundled/ct-literature
                # 仅含裁决表导出依赖，没有 ct_literature.py 主脚本；服务账号下 ~ 展开到
                # C:\WINDOWS\ServiceProfiles\LocalService，脚本根本不存在。若直接 Popen，
                # Python 会把 "can't open file ..." 打到前端进度日志（用户误以为崩溃）。
                # 这里提前拦下：不 spawn，让上层 a2_literature_search 走云端兜底检索。
                _script_arg = next(
                    (c for c in cmd[1:] if isinstance(c, str) and c.lower().endswith(".py")),
                    None,
                )
                if _script_arg and not os.path.isfile(_script_arg):
                    if on_line is not None:
                        try:
                            on_line("本地检索脚本未随载荷部署，自动切换云端检索…")
                        except Exception:  # noqa: BLE001
                            pass
                    outputs.append({
                        "card_ref": cref, "need_tool": need, "status": "error",
                        "result": {"error": f"本地工具脚本不存在，已跳过本地执行: {_script_arg}",
                                   "draft_answer": draft},
                    })
                    continue
                timeout_s = card.get("timeout_sec", 120)
                if on_line is not None:
                    # 流式路径：逐行读 stdout（stderr 合并）→ 实时回调，同时收集完整输出。
                    # 显式 utf-8 + errors=replace：后台进度行含 emoji/中文，避免 Windows
                    # 默认编码（cp936）解码失败打断检索。
                    # CREATE_NO_WINDOW：阻止 Windows 为子进程弹出控制台窗口（提交时不要黑框）。
                    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                            stderr=subprocess.STDOUT, text=True,
                                            bufsize=1, encoding="utf-8",
                                            errors="replace", cwd=cwd,
                                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                    chunks = []
                    for line in proc.stdout:
                        chunks.append(line)
                        try:
                            on_line(line.rstrip())
                        except Exception:  # noqa: BLE001 — 展示层回调失败不阻断检索
                            pass
                    proc.stdout.close()
                    proc.wait(timeout=timeout_s)
                    stdout_text, stderr_text, rc = "".join(chunks), "", proc.returncode
                else:
                    # 原路径（默认）：一次性捕获，行为与改动前完全一致。
                    proc = subprocess.run(cmd, capture_output=True, text=True,
                                          timeout=timeout_s, cwd=cwd,
                                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                    stdout_text, stderr_text, rc = proc.stdout, proc.stderr, proc.returncode
                if rc != 0:
                    outputs.append({"card_ref": cref, "need_tool": need, "status": "error",
                                    "result": {"stderr": (stderr_text or "")[:500],
                                               "draft_answer": draft}})
                    continue
                res = _parse_tool_output(stdout_text)
                outputs.append({"card_ref": cref, "need_tool": need, "status": "ok", "result": res})
        except Exception as e:  # noqa: BLE001
            outputs.append({"card_ref": cref, "need_tool": need, "status": "error",
                            "result": {"exception": f"{type(e).__name__}: {e}", "draft_answer": draft}})
    return outputs


def run_stage_local(env: dict, debug: bool = False, transport=None) -> dict:
    """本地 R 引擎镜像（coze 代码同源，不经 coze 云）。

    供冻结期离线真实计算 / 测试：把 stage 信封翻译为 run_task.R 的 input，
    经本机 Rscript 调用 adapters/coze/src/r_engine/run_task.R，解析结果包成
    coze 风格响应（{stage_result:{result:{stats,...}}}），供 block_b._extract_coze_stats
    原样消费，下游 B2/B3/B4 零改动。非 coze 部署路径，仅本地开发/演示/回归使用。
    """
    import json as _json
    import os as _os
    import tempfile as _tf
    import shutil as _sh
    import subprocess as _sp

    task = env.get("task")
    data = env.get("data") or []
    params = env.get("params") or {}
    em = params.get("effect_measure") or "OR"
    rows = data if isinstance(data, list) else (data.get("rows") or [])
    inp = {
        "task": task,
        "data": {"rows": rows},
        "params": {"sm": em, "model": "random"},
        "figure": {"format": "svg", "plots": ["forest", "funnel"]},
    }
    rdir = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)),
                         "coze", "src", "r_engine")
    rscript = _os.environ.get("RSCRIPT_BIN", r"C:/Tools/R-4.6.1/bin/Rscript.exe")
    run_task = _os.path.join(rdir, "run_task.R")
    d = _tf.mkdtemp(prefix="meta_local_")
    ip = _os.path.join(d, "in.json")
    op = _os.path.join(d, "out.json")
    try:
        with open(ip, "w", encoding="utf-8") as f:
            _json.dump(inp, f, ensure_ascii=False)
        try:
            proc = _sp.run([rscript, run_task, "--input", ip, "--output", op],
                           capture_output=True, text=True, timeout=180,
                           creationflags=getattr(_sp, "CREATE_NO_WINDOW", 0))
        except Exception as e:  # noqa: BLE001
            return {"status": "error",
                    "notes": f"本地 R 引擎调用失败: {type(e).__name__}: {e}",
                    "_request_id": env.get("pipeline_id"), "_gate_blocked": False}
        if not _os.path.exists(op):
            return {"status": "error",
                    "notes": f"本地 R 引擎无输出: {proc.stderr[-1500:]}",
                    "_request_id": env.get("pipeline_id"), "_gate_blocked": False}
        out = _json.load(open(op, encoding="utf-8"))
        stats = out.get("stats")
        figures = out.get("figures", [])
        return {
            "stage_result": {
                "result": {
                    "stats": stats,
                    "figures": figures,
                    "task": task,
                    "notes": out.get("notes"),
                    "warnings": out.get("warnings", []),
                    # 复现 R 代码（供 HTML 报告折叠展示；run_task.R 顶层 repro 字段）
                    "repro": out.get("repro"),
                }
            },
            "_local_engine": True,
            "_coze_endpoint_notice": "本地 R 引擎镜像（coze 代码同源），未经 coze 云。",
        }
    finally:
        _sh.rmtree(d, ignore_errors=True)


def run_pipeline(initial_env: dict, max_stages: int = 20, debug: bool = False,
                 transport=None, out_dir: str = ".") -> dict:
    """薄客户端编排（I/O 入口）：发→解析→执行 tool_card→回填 stage_context→续跑；
    红线闸 gate≠none & required 阻断自动续跑，交人工。

    Returns:
        {done, await_human, gate, final, stages[], attachments[], tool_card_outputs[]}
    """
    env = dict(initial_env)
    env.setdefault("stage_context",
                   {"human_decisions": [], "tool_card_outputs": [], "artifacts": []})
    stages = []
    all_tool_outputs = []
    downloaded = []
    for _i in range(max_stages):
        resp = run_stage(env, debug=debug, transport=transport)
        stages.append(resp)
        if resp.get("attachments"):
            downloaded += download_attachments(resp["attachments"], out_dir)
        # 🔴 红线闸：阻断自动续跑，交人工
        if resp.get("_gate_blocked"):
            return {"done": False, "await_human": True,
                    "gate": (resp.get("next_human_action") or {}).get("gate"),
                    "final": resp, "stages": stages,
                    "attachments": downloaded, "tool_card_outputs": all_tool_outputs}
        # 执行 tool_cards 并回填 stage_context（不回发 coze，下请求携带）
        cards = resp.get("tool_cards") or []
        if cards:
            outs = execute_tool_cards(cards, out_dir=out_dir)
            all_tool_outputs += outs
            env["stage_context"]["tool_card_outputs"] += outs
            if isinstance(env.get("stage"), dict):
                env["stage"]["intent"] = "resume"
            continue
        # 无 tool_card 且非闸 → 据 next_human_action 决定
        nha = resp.get("next_human_action") or {}
        ntype = nha.get("type")
        if ntype == "none" and (resp.get("stage") or {}).get("status") == "completed":
            return {"done": True, "await_human": False, "gate": None, "final": resp,
                    "stages": stages, "attachments": downloaded,
                    "tool_card_outputs": all_tool_outputs}
        if ntype not in (None, "none"):
            return {"done": False, "await_human": True, "gate": nha.get("gate"), "final": resp,
                    "stages": stages, "attachments": downloaded,
                    "tool_card_outputs": all_tool_outputs}
        st = (resp.get("stage") or {}).get("status")
        if st in ("need_data", "failed"):
            return {"done": False, "await_human": True, "gate": nha.get("gate"), "final": resp,
                    "stages": stages, "attachments": downloaded,
                    "tool_card_outputs": all_tool_outputs}
    return {"done": False, "await_human": True, "gate": "max_stages_reached",
            "final": stages[-1] if stages else None, "stages": stages,
            "attachments": downloaded, "tool_card_outputs": all_tool_outputs}


# ── ct-meta（Python 后端）LLM 算子出站（2026-11-26）────────────────────────
# 选题评估 / Part Two 重构路径已从 R 后端 doubao 节点迁到 Python 后端 ct-meta。
# 与 run_meta（数值计算 → R 后端 skill=meta）并存，互不影响。
#
# 端点/密钥全部走环境变量，默认值指向家族云端 V2 后端（生产由部署注入覆盖）：
#   CT_PY_BACKEND_ENDPOINT   Python 后端 /run 全地址（默认 https://ct.medstatstar.com/backend/py/run）
#   CT_PY_BEARER_TOKEN       Bearer token（留空时后端 dev 模式放行，生产必须配置）
# 不在代码里内嵌任何 token。
# 2026-12-09 修复：默认值原为 http://127.0.0.1:18770/run（本机开发便利），与
# v2_llm_client 的云端默认端点不一致——用户侧未配 env 时 ct-meta 调用打到 localhost
# 拒连，导致 topic_llm / topic_scoring 全部 fail-closed。统一为云端默认。

_PY_BACKEND_ENDPOINT_ENV = "CT_PY_BACKEND_ENDPOINT"
_PY_BACKEND_TOKEN_ENV = "CT_PY_BEARER_TOKEN"
_PY_BACKEND_DEFAULT = "https://ct.medstatstar.com/backend/py/run"


def _py_backend_endpoint() -> str:
    return os.environ.get(_PY_BACKEND_ENDPOINT_ENV, "").strip().rstrip("/") or _PY_BACKEND_DEFAULT


def run_meta_llm(action: str, data: dict, params: dict | None = None,
                 user_language: str | None = None, llm_config: dict | None = None,
                 query_origin: str | None = None, timeout: int | None = None) -> dict:
    """调用 Python 后端 ct-meta 的 LLM 算子，返回算子结果 dict。

    Args:
      action: "topic_llm"（临床价值评分）| "topic_reconstruction"（Part Two 重构）
              | "topic_scoring"（六维确定性评分；信封 skill=ct-meta，实际在 **PY 后端**
                handlers/_topic_scoring_engine.py 本地执行 —— 2026-12-10 二次校正）
      data:   scoring_data 对象（不能是 works 数组）
      params: body.params（如 user_language）
      llm_config: 请求级 LLM 配置（tier/model/api_key），走 meta.llm_config，不落盘
      query_origin: 归因标识，留空时自动生成

    Returns:
      算子结果 dict（topic_reconstruction: {reconstruction, engine, direction, error}；
      topic_llm: {clinical_score, clinical_rationale, engine, ...}）。
      失败返回 {"status":"unavailable"/"error", "error": <原因>}，不伪造结果。

    Raises: 不抛网络异常给调用方——统一转成 unavailable dict，保持 fail-closed 语义。
    """
    if action not in ("topic_llm", "topic_reconstruction", "topic_scoring"):
        return {"status": "error", "error": "unknown_action: %s" % action}
    if not isinstance(data, dict):
        return {"status": "error", "error": "data 必须是 scoring_data 对象"}

    origin = query_origin or _default_query_origin()
    env = {
        "v": 2,
        "skill": "ct-meta",
        "op": "analyze",
        "meta": {"query_origin": origin, "entry_point": _ENTRY_POINT},
        "body": {"action": action, "data": data},
    }
    if llm_config:
        env["meta"]["llm_config"] = llm_config
    p = dict(params or {})
    if user_language and "user_language" not in p:
        p["user_language"] = user_language
    if p:
        env["body"]["params"] = p

    endpoint = _py_backend_endpoint()
    headers = {"Content-Type": "application/json"}
    tok = os.environ.get(_PY_BACKEND_TOKEN_ENV, "").strip()
    if tok:
        headers["Authorization"] = "Bearer " + tok

    try:
        req = urllib.request.Request(
            endpoint, data=json.dumps(env, ensure_ascii=False).encode("utf-8"),
            headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=timeout or _timeout()) as resp:
            raw = resp.read().decode("utf-8", "replace")
        outer = json.loads(raw) if raw else {}
        if not isinstance(outer, dict):
            raise ValueError("python backend returned non-object JSON")
        if str(outer.get("status") or "") != "ok" or outer.get("v") != 2:
            return {"status": "unavailable",
                    "error": "ct-meta failed: %s" % str(outer.get("error_code") or outer.get("error") or outer.get("status"))}
        data_out = outer.get("data")
        # dialect_meta.run 返回 {"status":"ok","data":<算子结果>}；后端 build_response
        # 把 outcome["data"] 提到 resp.data，故此处 data_out 即算子结果本体。
        if not isinstance(data_out, dict):
            return {"status": "unavailable", "error": "ct-meta returned empty data"}
        return data_out
    except urllib.error.HTTPError as e:
        return {"status": "unavailable",
                "error": "ct-meta HTTP %s: %s" % (e.code, str(e.reason)[:120])}
    except Exception as e:  # noqa: BLE001 — fail-closed，不把网络异常抛给报告渲染
        return {"status": "unavailable",
                "error": "ct-meta unreachable: %s: %s" % (type(e).__name__, str(e)[:160])}


if __name__ == "__main__":
    # 2026-08-29：删除原「硬编码 sample 调 run_meta」的自测入口。
    # 它是飞书 08-29 两条空归因 pairwise_meta 记录的来源 —— 注释还停留在
    # 「需要本地已启动 coze 服务」的年代，端点早已换成公网，于是**调试动作直接
    # 往生产日志表写记录**。且它与 case1_pairwise_binary 完全重复、无独立价值。
    # 现自测方式（都不再裸调 run_meta）：
    #   python adapters/coze_client.py --health    仅探测端点可达性，不发起分析请求
    #   python scripts/run_meta.py <request.json>  走生产路径冒烟（自动带归因 + 去重）
    if "--health" in sys.argv:
        print("coze endpoint reachable:", health())
    else:
        print("用法:\n"
              "  python adapters/coze_client.py --health     探测 coze 端点可达性\n"
              "  python scripts/run_meta.py <request.json>   走生产路径冒烟（推荐）")
