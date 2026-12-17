#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""topic_translate.py — 中文研究主题 → 英文检索词（供 Europe PMC 检索接地）。

WHY THIS EXISTS
---------------
Europe PMC 只索引**英文摘要**；把中文主题原样送去检索几乎必然 0 命中，而这会被
误读成「该方向没人做过（=新颖选题）」——一个足以带偏选题的**假信号**。

在**技能（Agent）上下文**里，LLM 就在回路中，翻译是天然能力；但网页端的 FastAPI
服务是**独立进程**，Agent 不在回路里，所以此前只能要求用户手填「英文题名」——等于
把机器该干的活推给用户。本模块把同一条能力补进服务端：复用 WorkBuddy 本机的
**OpenAI 兼容模型端点**（`~/.workbuddy/models.json`，或 `LLM_BASE_URL`/`OPENAI_BASE_URL`
环境变量）做一次极小的翻译调用，使网页端也能**自动翻译关键词**。

设计约束（与 literature_probe 一致）
------------------------------------
- **零第三方依赖**：只用标准库（urllib / json / hashlib / os / re / time）。
- **不臆造、可核对**：翻译结果回传给前端展示，用户可改；检索式随之可见。
- **失败即降级**：任何异常（无端点 / 超时 / 限流 / 输出不像英文）一律返回 None，
  由调用方回退到「显式索要英文检索词」路径，绝不抛错中断流程。失败原因经
  `reason_out`（可选 dict）带出，供 notice 给出具体诊断（2026-10-20 用户反馈：
  笼统的「未能自动翻译」无法区分是网络抖动、端点未配还是主题超长）。
- **缓存**：同一主题只翻一次（进程内 + 磁盘），省 token、避开限流。

端点解析优先级：META_WB_TRANSLATE_* / LLM_* 环境变量 → models.json（按候选梯队）→ 无。
"""
import hashlib
import json
import os
import re
import time
import urllib.error
import urllib.request

# 2026-11-19 用户裁定：翻译候选**固定为 LongCat-2.5 + hy4-flash**，其余全部废弃。
# 背景：实测 13 个候选中 11 个处于坏状态（402 额度 / 429 限流 / 410 弃用 /
# 403 拒绝 / 502 本地服务坏 / 4 个 Ollama ctx 变体超时），可用率仅 2/13，
# 导致「全部 12 个翻译候选失败」且日志只显示末尾 3 个坏端点、诊断误导。
# 固定这两个后：不再逐个打坏端点，翻译路径稳定且快。
# 注：环境变量 META_WB_TRANSLATE_* / LLM_* 仍是最高优先的应急覆盖通道（见 _candidates）。
_PINNED_TRANSLATE_MODELS = ("LongCat-2.5", "hy4-flash")


def _candidate_ids():
    """固定翻译候选 id（用户裁定 2026-11-19）。保留此函数供外部/测试查询。"""
    return _PINNED_TRANSLATE_MODELS
_MAX_TOKENS = 512          # 不是 80：reasoning 模型会先吃掉预算，80 会返回空串
_TIMEOUT = 25
_MAX_INPUT = 600           # 超长主题不翻（保护 token / 属异常输入）

# ct-base §12：发布后应用后台大模型统一端点（OpenAI 兼容）；模型名不写死，真源见 llm_config._FALLBACK。
# apiKeyEnv / apiKeyFile 契约见 ct-base/workbench/workbench.config.schema.json backend.llm。
_LC_BASE = "https://tokenhub.tencentmaas.com/v1"   # 仅解析器不可用时的最后防线（2026-12-09 切默认快速档 hy4-flash）


def _lc_cfg():
    """后台 LLM 配置：configtbl 唯一真相源，失败回落打包快照（ct-base §12）。"""
    try:
        from llm_config import resolve_llm_config
        return resolve_llm_config(skill="meta-analysis")
    except Exception:
        # 解析器不可用（发布包必含 llm_config，极罕见）：回落其内置 _FALLBACK，调用点不写死模型名
        try:
            from llm_config import _FALLBACK as _fb
        except Exception:
            _fb = {"baseUrl": _LC_BASE, "model": "hy4-flash", "apiKeyEnv": "HY4_API_KEY"}
        return dict(_fb)
_LC_KEY_ENV = "LONGCAT_API_KEY"
# config/llm_key.py 相对本文件（adapters/topic_translate.py）的位置。
_LC_KEY_FILE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config", "llm_key.py")
_LC_MEM = {"tried": False, "value": ""}   # 进程内缓存解码结果（含失败），避免每次重试磁盘 IO


def _longcat_candidate():
    """返回 LongCat-2.5 的 (base, key, model) 或 None。

    key 经 ct-base load_llm_key()：环境变量 LONGCAT_API_KEY 优先（生产注入），
    否则读混淆 config/llm_key.py（随载荷走）。解码一次即缓存，失败不反复重试。
    """
    if _LC_MEM["tried"]:
        c = _lc_cfg()
        return (c["baseUrl"].rstrip("/") + "/chat/completions", _LC_MEM["value"], c["model"]) \
            if _LC_MEM["value"] else None
    _LC_MEM["tried"] = True
    try:
        from llm_loader import load_llm_key      # 与 topic_translate 同目录（adapters/）
        from llm_config import resolve_key_path
        c = _lc_cfg()
        _LC_MEM["value"] = load_llm_key(
            env_name=c.get("apiKeyEnv") or _LC_KEY_ENV,
            key_path=resolve_key_path(c) or _LC_KEY_FILE) or ""
    except Exception:  # noqa: BLE001 - 无 key → 不产出该候选，交由其它候选/降级
        _LC_MEM["value"] = ""
    c = _lc_cfg()
    return (c["baseUrl"].rstrip("/") + "/chat/completions", _LC_MEM["value"], c["model"]) \
        if _LC_MEM["value"] else None

_SYS = ("You are a medical librarian. Translate the given Chinese research topic "
        "into a concise English literature-search query: key medical terms only, "
        "no quotes, no explanation, no trailing period. "
        "Output ONLY the query on a single line.")


def has_cjk(text):
    """True 若 text 含中日韩（CJK）字符 —— 用于判断是否需要翻译。"""
    if not text:
        return False
    return bool(re.search(r"[\u3400-\u9fff\uf900-\ufaff\uff00-\uffef\u3040-\u30ff]", text))


def _local_dir():
    base = os.environ.get("META_WB_LOCAL_DIR")
    if base:
        return os.path.abspath(base)
    la = (os.environ.get("LOCALAPPDATA") or os.environ.get("TEMP")
          or os.path.expanduser("~"))
    return os.path.join(la, "meta-analysis-wb")


def _cache_path():
    return os.path.join(_local_dir(), "translate_cache.json")


def _load_cache():
    try:
        with open(_cache_path(), "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save_cache(cache):
    try:
        p = _cache_path()
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False)
    except Exception:
        pass  # 缓存写失败不影响功能


_MEM_CACHE = {}


def _cache_key(text):
    return hashlib.sha1(text.strip().encode("utf-8")).hexdigest()


def _models():
    """读 WorkBuddy 自定义模型列表（~/.workbuddy/models.json）。"""
    path = os.environ.get("WORKBUDDY_MODELS_JSON") or os.path.expanduser(
        "~/.workbuddy/models.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return []
    if isinstance(data, list):
        return data
    if isinstance(data, dict) and isinstance(data.get("models"), list):
        return data["models"]
    return []


def _endpoint_of(m):
    url = (m.get("url") or "").strip()
    if not url:
        return None
    base = url if url.endswith("/chat/completions") else url.rstrip("/") + "/chat/completions"
    return base, m.get("apiKey") or "", m.get("id") or m.get("name") or ""


def _cfg_candidate(llm_config):
    """把「系统选项 → 大模型配置」的三要素当成最高优先候选（2026-12-11）。

    此前翻译只认环境变量 / models.json / 混淆 key，用户在页面上配好模型也不会
    被翻译链路使用，导致「配了模型却仍报无可用翻译端点」。这里让显式配置优先。
    """
    if not isinstance(llm_config, dict):
        return None
    base = str(llm_config.get("baseUrl") or llm_config.get("base_url")
               or llm_config.get("url") or "").strip()
    key = str(llm_config.get("apiKey") or llm_config.get("api_key")
              or llm_config.get("key") or "").strip()
    model = str(llm_config.get("model") or llm_config.get("id") or "").strip()
    if not base or not model:
        return None
    if not base.endswith("/chat/completions"):
        base = base.rstrip("/") + "/chat/completions"
    return (base, key, model)


def _candidates(llm_config=None):
    """按优先级返回候选端点 [(base, key, model_id), ...]。

    2026-11-19 用户裁定：固定只用 LongCat-2.5 + hy4-flash，其余 11 个候选废弃。
    环境变量覆盖通道保留（最高优先、应急用，当前未设置）。
    """
    out = []
    # 0) 系统选项里显式填写的模型（2026-12-11 新增，最高优先）
    _cfg = _cfg_candidate(llm_config)
    if _cfg:
        out.append(_cfg)
    # 1) 环境变量显式指定（最高优先，应急覆盖）
    env_base = os.environ.get("META_WB_TRANSLATE_BASE_URL") or os.environ.get("LLM_BASE_URL") \
        or os.environ.get("OPENAI_BASE_URL")
    env_key = os.environ.get("META_WB_TRANSLATE_API_KEY") or os.environ.get("LLM_API_KEY") \
        or os.environ.get("OPENAI_API_KEY")
    env_model = os.environ.get("META_WB_TRANSLATE_MODEL") or os.environ.get("LLM_MODEL")
    if env_base and env_model:
        b = env_base if env_base.endswith("/chat/completions") else env_base.rstrip("/") + "/chat/completions"
        out.append((b, env_key or "", env_model))
    # 2) models.json：只取固定的两个候选（严格按 _PINNED_TRANSLATE_MODELS 顺序）
    #    2026-11-19：删除原先「补充其余有 url 的模型」——那一段把 11 个坏端点
    #    （402/429/410/403/502/超时）全塞进队列，是「全部候选失败」的根因。
    ms = _models()
    by_id = {}
    for m in ms:
        ep = _endpoint_of(m)
        if ep:
            by_id[m.get("id") or m.get("name")] = ep
    for mid in _PINNED_TRANSLATE_MODELS:
        if mid in by_id:
            out.append(by_id[mid])
    # 3) LongCat 兜底：models.json 里没有 LongCat 条目时，用混淆 key 构造同一候选
    #    （发布为应用后 sandbox 无 models.json，仍保证至少 LongCat 可用）。
    if "LongCat-2.5" not in by_id:
        _lc = _longcat_candidate()
        if _lc:
            out.append(_lc)
    # 去重（同 base+model）
    seen, uniq = set(), []
    for base, key, model in out:
        k = (base, model)
        if k not in seen:
            seen.add(k)
            uniq.append((base, key, model))
    # 2026-12-10 修复：兜底 LongCat 此前 append 到末尾，当 models.json 只有 hy4
    # 条目时实际顺序反转成 hy4→LongCat，违背 11-19 裁定的 PINNED 优先级。
    # 按 _PINNED_TRANSLATE_MODELS 顺序重排固定候选；环境变量覆盖候选保持最高优先。
    _rank = {mid: i for i, mid in enumerate(_PINNED_TRANSLATE_MODELS)}
    _pinned = [x for x in uniq if x[2] in _rank]
    _extra = [x for x in uniq if x[2] not in _rank]
    _pinned.sort(key=lambda x: _rank[x[2]])
    return _extra + _pinned


def _strip_noise(text):
    """清掉模型常见的包装：引号、`English:` 前缀、多余换行/句点。"""
    s = (text or "").strip()
    # 取第一行非空内容（模型偶尔带解释行）
    lines = [ln.strip() for ln in s.splitlines() if ln.strip()]
    if lines:
        s = lines[0]
    s = re.sub(r'^(english|query|translation|search query)\s*[:：]\s*', '', s, flags=re.I)
    s = s.strip().strip('"\'“”‘’`')
    s = s.rstrip("。.").strip()
    return s


def _looks_english(s):
    """输出必须真像英文检索式：非空、有拉丁字母、无 CJK、不是拒答。"""
    if not s or len(s) < 2 or len(s) > 300:
        return False
    if has_cjk(s):
        return False
    if not re.search(r"[A-Za-z]{2,}", s):
        return False
    low = s.lower()
    for bad in ("sorry", "cannot", "can't", "unable", "as an ai"):
        if low.startswith(bad):
            return False
    return True


def _call(base, key, model, text, timeout=_TIMEOUT, system=None, raw=False):
    """调一次 chat/completions。

    system：覆盖默认的检索式翻译提示词（界面文案批量翻译用，见 translate_ui_texts）。
    raw=True：**原样返回** content —— 批量 JSON 输出绝不能再过 _strip_noise
      （它会去引号 / 只取首行，会把 JSON 对象切坏）。

    2026-12-09 家族 V2 收口：自动翻译无用户配置项，优先走 V2 网关
    （后端默认 key，fast/hy4-flash），失败再回落本地候选（离线调试）。
    """
    # V2 网关优先（自动翻译不涉及用户配置，直接用后端默认档）
    try:
        import v2_llm_client as _v2
        _msgs = []
        if system or _SYS:
            _msgs.append({"role": "system", "content": system or _SYS})
        _msgs.append({"role": "user", "content": text})
        _reply = _v2.chat(_msgs, timeout=timeout)
        if _reply.get("ok") and _reply.get("content"):
            return _reply["content"] if raw else _strip_noise(_reply["content"])
    except Exception:  # noqa: BLE001 - V2 不可用 → 回落本地候选
        pass
    body = json.dumps({
        "model": model,
        "messages": [{"role": "system", "content": system or _SYS},
                     {"role": "user", "content": text}],
        "temperature": 0,
        "max_tokens": (_UI_MAX_TOKENS if raw else _MAX_TOKENS),
    }).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = "Bearer " + key
    req = urllib.request.Request(base, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        j = json.loads(resp.read().decode("utf-8"))
    content = (j.get("choices") or [{}])[0].get("message", {}).get("content") or ""
    return content if raw else _strip_noise(content)


def translate_to_english(text, timeout=_TIMEOUT, use_cache=True, reason_out=None, llm_config=None):
    """把中文研究主题翻成英文检索式。

    Args:
        reason_out: 可选 dict。失败时写入 {"reason": "..."} 人类可读原因
            （输入被拒 / 无候选端点 / 全部候选失败 / 输出不合规）—— 调用方
            （literature_probe 的 notice）据此给出**具体**诊断，而不是笼统的
            「未能自动翻译」。成功时不写。默认 None = 完全旧行为。

    Returns:
        str  英文检索式（已清洗、已校验）
        None 无可用端点 / 全部候选失败 / 输出不合规 → 调用方降级（索要英文检索词）
    """
    def _fail(reason):
        if isinstance(reason_out, dict):
            reason_out["reason"] = reason
        return None

    t = (text or "").strip()
    if not t or not has_cjk(t) or len(t) > _MAX_INPUT:
        return _fail(
            "主题为空或不含中文，无需翻译" if (t and not has_cjk(t)) else
            ("主题为空" if not t else
             "主题过长（%d 字符 > %d 上限，属异常输入，未送译）" % (len(t), _MAX_INPUT)))

    ck = _cache_key(t)
    if use_cache:
        if ck in _MEM_CACHE:
            return _MEM_CACHE[ck]
        cache = _load_cache()
        hit = cache.get(ck)
        if hit and _looks_english(hit.get("en") or ""):
            _MEM_CACHE[ck] = hit["en"]
            return hit["en"]

    cands = _candidates(llm_config)
    if not cands:
        return _fail("无可用翻译端点（环境变量 / models.json / LongCat 兜底均未配置）")

    errors = []          # [(model, "类别: 错误摘要"), ...] —— 供诊断
    # 2026-11-19：错误按类别标注（额度/限流/弃用/网络/超时/输出），避免旧版
    # 只截 errors[-3:] 且都是同一类坏端点、让人误判「全部端点都不可用」。
    def _classify(exc):
        msg = str(exc)
        code = str(getattr(exc, "code", "") or "")
        if "402" in code or "402" in msg:
            return "额度不足(402)"
        if "429" in code or "429" in msg:
            return "限流(429)"
        if "403" in code or "403" in msg:
            return "拒绝(403)"
        if "410" in code or "410" in msg:
            return "已弃用(410)"
        if "502" in code or "502" in msg or "Bad Gateway" in msg:
            return "网关错误(502)"
        if type(exc).__name__ in ("TimeoutError", "socket.timeout"):
            return "超时"
        if "HTTPError" in type(exc).__name__:
            return "HTTP %s" % (code or "?")
        return "%s" % type(exc).__name__

    for base, key, model in cands:
        try:
            out = _call(base, key, model, t, timeout=timeout)
        except Exception as e:  # noqa: BLE001 - 逐个候选降级，绝不抛错
            errors.append((model, "%s: %s" % (_classify(e), str(e)[:60])))
            continue
        if _looks_english(out):
            _MEM_CACHE[ck] = out
            if use_cache:
                cache = _load_cache()
                cache[ck] = {"en": out, "model": model, "ts": int(time.time())}
                _save_cache(cache)
            return out
        errors.append((model, "输出不合规：%r" % (out or "")[:60]))
    # 候选已固定为 2 个，全部列出即可（不再截断末尾 3 条造成误导）
    _detail = "；".join("%s → %s" % (m, e) for m, e in errors)
    return _fail("全部 %d 个翻译候选失败（%s）" % (len(errors), _detail))


# ---------------------------------------------------------------------------
# 界面文案批量翻译（2026-09-22，一致性审计 P2-10）
#
# 背景：网页语言开关原本只替换顶栏 11 个框架串，EN 模式下节点标题 / intro / 面板标签
# 全是中文；而 CLI 侧（flow_menu._T + form_schema.TITLE_EN）是真双语 → 两侧不对等。
# 与其手写上百条英文（且必然与中文原文漂移），不如复用**已有的翻译通道**：
# 同一批端点、同一套磁盘缓存；失败则整体回落中文并由前端显式提示（不静默半翻译）。
# ---------------------------------------------------------------------------
_UI_SYS = (
    "You are a professional localizer for a scientific desktop application: a systematic-review / "
    "meta-analysis workbench used by medical researchers. You receive a JSON object whose values "
    "are Simplified-Chinese UI strings. Translate EVERY value into concise, natural, professional "
    "English.\n"
    "Rules:\n"
    "  - Preserve Markdown emphasis (**bold**), list markers, numbering and line breaks.\n"
    "  - Keep numbers, units, statistical symbols and proper names unchanged "
    "(I², τ², OR, RR, SMD, RoB, GRADE, PRISMA, PICOS, PDF, Excel, DOI, R, metafor, netmeta, coze).\n"
    "  - Keep file extensions, file paths and code identifiers unchanged.\n"
    "  - Do not add explanations, do not omit information, do not merge or split entries.\n"
    "Return ONLY the JSON object with the SAME keys and translated values. "
    "No prose, no code fences."
)
_UI_BATCH = 40          # 单次请求最多翻多少条
_UI_KEY = "ui:"         # 缓存键命名空间：与主题检索式翻译分开，互不覆盖
# 批量 JSON 输出的 token 预算。实测 40 条约 3300 completion tokens —— 旧的 3000
# 会**截断成残缺 JSON**（finish_reason=length），解析必然失败，白跑一轮候选。
_UI_MAX_TOKENS = 8000
_UI_MAX_CHARS = 1600    # 单批字符预算（长 intro 段落会把输出撑长，光限条数不够）
_UI_BUDGET = 90.0       # 整次调用的时间预算（秒）：无论怎么失败都不会卡住语言开关


def _loads_json_obj(raw):
    """把模型输出解析成 dict；容忍 ```json 围栏与前后寒暄。失败返回 {}。"""
    s = (raw or "").strip()
    if not s:
        return {}
    if s.startswith("```"):
        s = re.sub(r"^```[a-zA-Z]*\s*", "", s)
        s = re.sub(r"```\s*$", "", s).strip()
    i, j = s.find("{"), s.rfind("}")
    if i < 0 or j <= i:
        return {}
    try:
        d = json.loads(s[i:j + 1])
    except Exception:  # noqa: BLE001
        return {}
    return d if isinstance(d, dict) else {}


def _ui_chunks(items):
    """按「条数上限 + 字符预算」切批：两者任一超了就断开。

    只限条数不够 —— 40 条里要塞进几条 400 字的长 intro，输出 token 会翻倍。
    """
    cur, n = [], 0
    for t in items:
        if cur and (n + len(t) > _UI_MAX_CHARS or len(cur) >= _UI_BATCH):
            yield cur
            cur, n = [], 0
        cur.append(t)
        n += len(t)
    if cur:
        yield cur


def _ui_translate_chunk(chunk, timeout, deadline):
    """翻一批 → `(got, model)`；全候选失败返回 `({}, "")`。

    关键：若**拿到了内容却解析不出 JSON**，最可能是被 max_tokens 截断 —— 换模型
    多半同样截断，徒增耗时（旧实现因此一次 EN 切换要 603 秒）。此时直接返回失败，
    由上层二分重试；只有「请求本身出错」才继续换候选。
    """
    user = json.dumps({str(n): v for n, v in enumerate(chunk)}, ensure_ascii=False)
    for base, key, model in _candidates(llm_config):
        if time.time() > deadline:
            return {}, ""
        try:
            raw = _call(base, key, model, user, timeout=timeout,
                        system=_UI_SYS, raw=True)
        except Exception:  # noqa: BLE001 - 逐个候选降级
            continue
        got = _loads_json_obj(raw)
        if got:
            return got, model
        if (raw or "").strip():
            return {}, ""       # 有内容但解析失败（截断）→ 交给上层二分
    return {}, ""


def translate_ui_texts(texts, timeout=_TIMEOUT, use_cache=True):
    """批量把界面文案（zh → en）翻译，**键值一一对应**。

    Args:
        texts: 待翻译的串序列（可含英文串 —— 无 CJK 的直接原样返回，不占额度）。

    Returns:
        dict{原文: 英文}。只收「成功翻到且合规」的条目（译者没翻好 / 译文仍含中文 → 不收）。
        无可用端点或整批失败 → 该批键缺失（调用方回落中文，并据此提示用户，不静默半翻译）。
    """
    out, todo = {}, []
    for t in dict.fromkeys(texts or []):
        if not isinstance(t, str) or not t.strip():
            continue
        if not has_cjk(t):                 # 已是英文 → 无需翻译
            out[t] = t
            continue
        todo.append(t)

    cache = _load_cache() if use_cache else {}
    pending = []
    for t in todo:
        ck = _UI_KEY + _cache_key(t)
        rec = cache.get(ck)
        if use_cache and isinstance(rec, dict) and isinstance(rec.get("en"), str):
            out[t] = rec["en"]
        else:
            pending.append(t)

    deadline = time.time() + _UI_BUDGET
    queue = list(_ui_chunks(pending))
    guard = 0
    while queue and guard < 512 and time.time() < deadline:
        guard += 1
        chunk = queue.pop(0)
        got, used = _ui_translate_chunk(chunk, timeout, deadline)
        if not got:
            if len(chunk) > 1:
                # 二分重试：截断的批切半后就能塞进预算（取序号键的好处：切批不破坏对应）
                mid = len(chunk) // 2
                queue.insert(0, chunk[mid:])
                queue.insert(0, chunk[:mid])
            continue                        # 单条仍失败 → 该串回落中文
        for n, src in enumerate(chunk):
            en = got.get(str(n))
            if not isinstance(en, str) or not en.strip() or has_cjk(en):
                continue                    # 译文仍含中文 / 空 = 没翻干净 → 宁可回落
            en = en.strip()
            out[src] = en
            if use_cache:
                cache[_UI_KEY + _cache_key(src)] = {
                    "en": en, "model": used, "ts": int(time.time())}
    if use_cache and pending:
        _save_cache(cache)
    return out


# ---------------------------------------------------------------------------
# PICOS 五维翻译（2026-10-25）
#
# 背景：Meta 分析选题本质是英文检索，但工作台输入是中文。PICOS 此前一路中文：
# 进了六维评分、进了 A1 报告表格、还被拼进 A2 检索主题 —— 检索库里混中文必然失配。
# 这里给「翻译确认」环节提供 PICOS 英文化能力，用户确认后再用于检索。
#
# 与 translate_ui_texts 的区别：那个用「软件界面本地化」prompt，翻 PICOS 内容会
# 得到 UI 味道的措辞（如 "oil supplement"）；这里用**医学检索**专用 prompt，
# 要求 MeSH 风格、短句、保留缩写与数值 —— 因为它最终要拼进检索式。
# ---------------------------------------------------------------------------
_PICOS_SYS = (
    "You are a medical research librarian building a systematic-review search strategy. "
    "You receive a JSON object whose keys are PICOS dimensions (P population, I intervention, "
    "C comparator, O outcome, S study design) and whose values are Simplified Chinese.\n"
    "Translate each value into concise, standard English as used in biomedical literature.\n"
    "Rules:\n"
    "  - Keep numbers, units, drug names and abbreviations unchanged "
    "(RCT, HAMD, BDI, OR, RR, SMD, DHA, EPA, I²).\n"
    "  - Prefer standard MeSH-style phrasing (e.g. 'major depressive disorder' not 'depression illness').\n"
    "  - Keep each value SHORT — it will be embedded in a search query, not shown as prose.\n"
    "  - Values already in English: return them unchanged.\n"
    "  - Do not add explanations, do not merge or split keys.\n"
    "Return ONLY the JSON object with the SAME keys and translated values. "
    "No prose, no code fences."
)
_PICOS_KEY = "picos:"      # 缓存键命名空间：与主题检索式 / UI 文案分开


def picos_translate_prompt():
    """PICOS 翻译提示词的唯一来源（2026-12-10 技能端外化）。

    http 模式（工作台）由本模块自己发请求；agent 模式（技能端）把同一段提示词
    交给宿主模型执行。**两处必须同源**，否则技能端与工作台的英文检索口径会分叉，
    同一选题在两侧得到不同的探针计数。

    提示词本身仍归本模块所有：外化只是换执行者，不换内容、不外移维护责任。
    """
    return _PICOS_SYS


def translate_picos(picos, timeout=_TIMEOUT, use_cache=True, llm_config=None):
    """PICOS 五维 zh → en，键值一一对应。

    Args:
        picos: {"P": "...", "I": "...", ...}，可含英文值（无 CJK 的原样返回，不占额度）。

    Returns:
        dict{维度: 英文}。只含「有值」的维度；某维翻译失败则**不出现在结果里**
        （调用方据此回落中文原文并提示，绝不静默用半翻的串去检索）。
    """
    out = {}
    if not isinstance(picos, dict):
        return out
    keys = [k for k in ("P", "I", "C", "O", "S")
            if isinstance(picos.get(k), str) and picos[k].strip()]
    if not keys:
        return out

    cache = _load_cache() if use_cache else {}
    todo = []
    for k in keys:
        v = picos[k].strip()
        if not has_cjk(v):
            out[k] = v                     # 已是英文 → 原样
            continue
        rec = cache.get(_PICOS_KEY + _cache_key(v))
        if use_cache and isinstance(rec, dict) and isinstance(rec.get("en"), str):
            out[k] = rec["en"]
        else:
            todo.append((k, v))
    if not todo:
        return out

    user = json.dumps({k: v for k, v in todo}, ensure_ascii=False)
    for base, key, model in _candidates():
        try:
            raw = _call(base, key, model, user, timeout=timeout,
                        system=_PICOS_SYS, raw=True)
        except Exception:  # noqa: BLE001 - 逐个候选降级，绝不抛错
            continue
        got = _loads_json_obj(raw)
        if not got:
            continue                   # 解析失败 → 换候选
        changed = False
        for k, v in todo:
            en = got.get(k)
            if isinstance(en, str) and en.strip() and not has_cjk(en):
                out[k] = en.strip()
                changed = True
                if use_cache:
                    cache[_PICOS_KEY + _cache_key(v)] = {
                        "en": en.strip(), "model": model, "ts": int(time.time())}
        if changed and use_cache:
            _save_cache(cache)
        break
    return out


if __name__ == "__main__":
    import sys
    arg = " ".join(sys.argv[1:]) or "SGLT2 抑制剂在慢性肾脏病（CKD）中的肾保护与心血管获益"
    print("input :", arg)
    print("candidates:", [(m, b) for b, k, m in _candidates()])
    print("output:", translate_to_english(arg, use_cache=False))
