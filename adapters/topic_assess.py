#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本地薄客户端（方案 B · 2026-11-19 IP 保护）。

六维评分的**全部判定规则**（阈值 / 公式 / veto / direction / S1 信号派生）已上移
云端节点 `topic_scoring`（adapters/coze/src/graphs/nodes/scoring_engine.py），
该目录被 .clawhubignore 排除，不随本地技能包发布——竞品拿不到评判标准。

本文件只做三件事：
  1. 保留纯数据结构（EvidenceSignals）与取数辅助（_extract_dedup_counts）——无 IP；
  2. `assess()` 把探针原始计数发给云端 scoring 节点，拿回六维分数；
  3. **fail-closed**：云端不可达/返回异常 → 直接抛错，不降级本地评分，不留后门。

本地开发调试可设 `META_SCORING_LOCAL_DEV=1`（仅当本机存在 adapters/coze/ 时生效），
直接调用云端引擎副本做验证——发布包不含 coze/ 目录，该开关在用户侧天然失效。
"""
import datetime
import json
import os
import re

# 输出语言上下文（仅叙述文案，不影响评分）
import contextvars as _ctxvars

_LANG = _ctxvars.ContextVar("topic_assess_lang", default="zh")
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _tr(zh, en):
    return en if str(_LANG.get() or "zh").lower().startswith("en") else zh


class AssessmentServiceError(RuntimeError):
    """云端评分服务不可用（fail-closed，不降级）。"""


# ---------------------------------------------------------------------------
# 纯数据结构（无判定规则，可随包发布）
# ---------------------------------------------------------------------------
class EvidenceSignals:
    """七路证据信号的数据容器（字段定义在云端引擎，此处仅占位以兼容旧调用）。

    真正的值由云端 scoring 节点派生并随 assessment.evidence_signals 返回；
    本地不实现派生逻辑（那是核心 IP）。
    """
    _FIELDS = (
        "rct_narrow", "rct_broad", "rct_sample", "rct_ratio", "rct_recent_ratio",
        "sr_existence", "broad_n", "precise_n", "source_divergence",
        "cl_n", "pro_n", "alltime_sr", "sr_trend",
        "prospero_status", "prospero_hit", "rct_reg_ratio", "rct_oa_ratio",
    )

    def __init__(self, **kwargs):
        for k in self._FIELDS:
            setattr(self, k, kwargs.get(k))
        for k, v in kwargs.items():
            if k not in self._FIELDS:
                setattr(self, k, v)

    def to_dict(self):
        return {k: getattr(self, k, None) for k in self._FIELDS}

    @classmethod
    def from_probes(cls, dedup=None, rct=None, prospero=None):
        """本地不派生——返回空容器；真实派生在云端 scoring 节点完成。"""
        return cls()


def s1_enabled():
    """S1 信号路径：方案 B 下评分整体在云端，本地恒为 True（仅兼容旧调用）。"""
    return True


def _extract_dedup_counts(dedup):
    """取数辅助（无 IP）：从 dedup 结果取 Cochrane / PubMed 严格命中数。

    2026-12-10 用户裁定 A：**NCBI 为主口径**（`[pt]` 人工标引），Europe PMC 降为
    交叉校验/兜底。此前 EPMC 优先的写法与 `_novelty_counts` 的 `max()` 规则并存，
    而七主题实测 NCBI 恒 ≥ EPMC，max 实际恒等于 NCBI——数字早已来自 NCBI，
    名义却写 EPMC。现统一为 NCBI 单一主口径，两处取数同源、口径确定。
    """
    cochrane = pubmed = None
    if isinstance(dedup, dict):
        layers = dedup.get("layers") or {}
        if layers:
            # 主口径：NCBI
            cochrane = (layers.get("ncbi_cochrane") or {}).get("hit_count")
            npm = layers.get("ncbi_pubmed") or {}
            pubmed = npm.get("strict_hit_count")
            if pubmed is None:
                pubmed = npm.get("hit_count")
            # 交叉校验/兜底：Europe PMC
            if cochrane is None:
                cochrane = (layers.get("cochrane") or {}).get("hit_count")
            if pubmed is None:
                ep_pm = layers.get("pubmed_meta") or {}
                pubmed = (ep_pm.get("strict_hit_count")
                          if isinstance(ep_pm, dict) else None)
                if pubmed is None and isinstance(ep_pm, dict):
                    pubmed = ep_pm.get("hit_count")
        else:
            cochrane = dedup.get("cochrane")
            pubmed = dedup.get("pubmed")
    try:
        cochrane = int(cochrane) if cochrane is not None else None
    except (TypeError, ValueError):
        cochrane = None
    try:
        pubmed = int(pubmed) if pubmed is not None else None
    except (TypeError, ValueError):
        pubmed = None
    return cochrane, pubmed


# ---------------------------------------------------------------------------
# 云端评分调用（fail-closed）
# ---------------------------------------------------------------------------
_ASSESS_KEYS = (
    "topic", "picos", "missing", "dedup", "registry", "rct",
    "clinical_override", "prospero", "curation", "topic_en", "lang",
    "candidates", "heterogeneity_override", "reproducibility_override",
    "heterogeneity_sources", "grey_risk",
    "broad_topic", "broad_review_type", "broad_year_from",
)


_ENGINE_CACHE = {}


def _load_cloud_engine():
    """本地开发通道：META_SCORING_LOCAL_DEV=1 且本机有 coze/ 时加载引擎副本。

    发布包不含 adapters/coze/，用户侧此通道天然失效（找不到文件 → 返回 None），
    因此不会给竞品留下本地精确复现评分的后门。
    """
    flag = os.environ.get("META_SCORING_LOCAL_DEV", "").strip()
    if flag != "1":
        return None
    if flag in _ENGINE_CACHE:
        return _ENGINE_CACHE[flag]
    path = os.path.join(_ROOT, "adapters", "coze", "src", "graphs", "nodes",
                        "scoring_engine.py")
    if not os.path.isfile(path):
        _ENGINE_CACHE[flag] = None
        return None
    import importlib.util
    spec = importlib.util.spec_from_file_location("_scoring_engine_dev", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    _ENGINE_CACHE[flag] = mod
    return mod


def _dev_forward(name, *args, **kwargs):
    """把已上移云端的内部规则函数转发给引擎副本（发布包 fail-closed）。"""
    engine = _load_cloud_engine()
    if engine is None:
        raise AssessmentServiceError("%s 需云端评分服务（fail-closed）" % name)
    return getattr(engine, name)(*args, **kwargs)


def _primary_total(*a, **kw):
    return _dev_forward("_primary_total", *a, **kw)


def _score_data(*a, **kw):
    return _dev_forward("_score_data", *a, **kw)


def _score_heterogeneity(*a, **kw):
    return _dev_forward("_score_heterogeneity", *a, **kw)


def _score_reproducibility(*a, **kw):
    return _dev_forward("_score_reproducibility", *a, **kw)


def _score_feasibility(*a, **kw):
    return _dev_forward("_score_feasibility", *a, **kw)


def _cross_checks(*a, **kw):
    return _dev_forward("_cross_checks", *a, **kw)


def _novelty_counts(*a, **kw):
    return _dev_forward("_novelty_counts", *a, **kw)


def _pub_error(err):
    """面向用户的错误串：剥掉内部平台/端点名（ct-base §6），保留失败语义。

    纯脱敏、不含任何判定阈值，故本地保留一份（与云端 scoring_engine._pub_error
    同源）；发布包同样可用，不做 fail-closed。
    """
    s = str(err or "").strip()
    if not s:
        return ""
    s = re.sub(r"(?i)\bcoze\b", "", s)
    s = s.replace("扣子", "")
    s = re.sub(r"\s+", " ", s).strip(" ：:;；")
    return s or "上游服务故障"


def assess(topic, picos=None, missing=None, dedup=None, registry=None, rct=None,
           clinical_override=None, prospero=None, curation=None, topic_en=None,
           lang="zh", candidates=None,
           heterogeneity_override=None, reproducibility_override=None,
           heterogeneity_sources=None, grey_risk=None,
           broad_topic=None, broad_review_type="systematic-review",
           broad_year_from=None):
    """六维评分（云端）→ 返回与报告 schema 对齐的 assessment dict。

    fail-closed：云端不可达 / 返回异常 → 抛 AssessmentServiceError，
    绝不返回本地近似分（保护评判标准不被本地复现）。
    """
    _LANG.set("en" if str(lang or "zh").lower().startswith("en") else "zh")
    kwargs = dict(topic=topic, picos=picos or {}, missing=missing or [],
                  dedup=dedup, registry=registry, rct=rct,
                  clinical_override=clinical_override, prospero=prospero,
                  curation=curation, topic_en=topic_en, lang=lang,
                  candidates=candidates,
                  heterogeneity_override=heterogeneity_override,
                  reproducibility_override=reproducibility_override,
                  heterogeneity_sources=heterogeneity_sources,
                  grey_risk=grey_risk, broad_topic=broad_topic,
                  broad_review_type=broad_review_type,
                  broad_year_from=broad_year_from)

    # 开发通道（发布包天然失效）
    engine = _load_cloud_engine()
    if engine is not None:
        return engine.assess(**kwargs)

    # 正式路径：云端评分节点（与 judge_gap 等薄封装共用同一云端调用）
    data = {k: v for k, v in kwargs.items() if k in _ASSESS_KEYS and v is not None}
    return _call_cloud_topic_scoring(data, topic)


def _call_cloud_topic_scoring(data, topic=""):
    """调云端 topic_scoring 节点并返回完整 assessment dict（fail-closed）。

    2026-11-20 统一：assess() 与 judge_gap()/assess_direction() 等薄封装共用本入口。
    此前薄封装在本地 dev 引擎缺失时直接 fail-closed，即便云端评分服务可用也不会去调
    ——与 §14.4「能直调 coze 后端就别因本地缺件而卡死」冲突。现改为一律走云端。
    """
    # 2026-12-09 迁移修复：绕开旧路径的 HTTP 400（fail-closed → 六维评分全空）。
    # 旧路径 run_meta("topic_scoring") 打到 R 后端 skill=meta-analysis / op=analyze，
    # V2 网关校验 op=analyze 要求 body.data.rows 非空 → HTTP 400。
    # ⚠️ 2026-12-10 二次校正（推翻同日早前那条「其实仍走 R 后端」的注释）：
    #   run_meta_llm 的端点由 _py_backend_endpoint() 决定，信封写死
    #   skill=ct-meta / op=analyze / body.action=topic_scoring → 请求进 **PY 后端**，
    #   经 dialect_meta（_ACTIONS 含 topic_scoring）→ handlers/topic_scoring.py →
    #   handlers/_topic_scoring_engine.py 的 assess() 本地执行。
    #   证据：① 12-09 部署回执：两槽 probe actions =
    #     ["topic_llm","topic_reconstruction","topic_scoring"]，引擎两槽落地；
    #   ② 12-10 17:20 服务器回执：线上实测 skill=ct-meta, action=topic_scoring
    #     返回 code=200 六维分数，四份引擎同 SHA，R 后端未参与。
    #   R 侧 graphs/nodes/scoring_engine.py 只被 topic_scoring_node 引用，
    #   而 R 后端 graph.py 只注册 samplesize / mysql_save —— R 那条路不可达。
    #   → 改评分口径请改 PY 后端 handlers/_topic_scoring_engine.py（两槽）。
    #   早前「ct-meta 白名单只有两个 action」的判断来自过期的本地源码树
    #   （12-09 迁移三件当时未回写到 ct-py-backend/src/handlers，已补回）。
    # 2026-12-12：冷阻塞缓冲——timeout 60→120 + 一次退避重试。
    # PY 后端 /run 曾在事件循环主线程同步等 MySQL/PubMed（冷窗口 11–39s），
    # 旧预算 60s 且零重试，一次卡顿就 fail-closed 废掉整次评分。这里给一次
    # 恢复窗口；不改变 fail-closed 语义——两次都拿不到可用结果照样抛错，
    # 绝不降级为本地/伪造评分。
    # 2026-12-12 patch2（服务器 19:01 代码审查标注）：
    #   ① run_meta_llm 把 HTTPError 统一转 {"status":"unavailable",
    #      "error":"ct-meta HTTP 400: ..."}，导致 4xx 业务错误也被重试。
    #      现按 error 前缀区分：HTTP 4xx（除 429）不可重试，其余（超时/连接/
    #      5xx/unreachable）才重试。② 删两处已被 _try_call 过滤的死代码。
    import re as _re
    import time as _time
    try:
        import coze_client as cc
    except Exception as e:  # noqa: BLE001
        raise AssessmentServiceError(
            "云端评分服务不可达（fail-closed，不降级本地评分）: %s" % e) from e

    _RE_HTTP_4XX = _re.compile(r"^ct-meta HTTP ([1-4]\d\d):")

    def _try_call():
        # 返回 (res, error_str, retryable)。
        # retryable=False：确定性业务/客户端错误（HTTP 4xx，429 除外），不重试。
        try:
            r = cc.run_meta_llm("topic_scoring", data=data, timeout=120)
        except Exception as e:  # noqa: BLE001 — 网络/超时异常
            return None, str(e), True
        if not isinstance(r, dict):
            return None, "响应非 dict: %s" % str(r)[:120], True
        if str(r.get("status") or "") == "unavailable":
            err = str(r.get("error") or "unavailable")
            m = _RE_HTTP_4XX.match(err)
            # 429 是限流，属可恢复；其它 4xx（400/401/403/404…）为确定性错误。
            retryable = not (m and int(m.group(1)) != 429)
            return None, err, retryable
        return r, "", True

    res, _err, _retryable = _try_call()
    _did_retry = False
    if not res and _retryable:
        # 一次退避重试（1.5s），仅针对可恢复的不可用/异常；第二次仍失败才 fail-closed。
        _time.sleep(1.5)
        _did_retry = True
        res, _err, _retryable = _try_call()
    if not res:
        _suffix = ("，已重试1次" if _did_retry
                   else ("，客户端错误未重试（4xx）" if not _retryable else ""))
        raise AssessmentServiceError(
            f"云端评分服务不可达（fail-closed，不降级本地评分{_suffix}）: {_err}")
    # run_meta_llm 返回算子结果本体 {assessment, engine, error}（后端已摊平 data）。
    # 兼容旧形态：① 顶层 assessment ② result 包裹（JSON 字符串或 dict）。
    payload = res
    if "assessment" not in res and "result" in res:
        payload = res.get("result")
        if isinstance(payload, str):
            try:
                payload = json.loads(payload, strict=False)
            except (TypeError, ValueError) as e:
                raise AssessmentServiceError("云端评分结果解析失败: %s" % e) from e
    # 死代码已删：_try_call 保证 res 是 dict 且 status != unavailable（旧 L296/L309）。
    if not isinstance(payload, dict) or not payload.get("assessment"):
        raise AssessmentServiceError(
            "云端评分不可用（fail-closed）: %s" % str(
                payload.get("error") if isinstance(payload, dict) else payload)[:200])
    return payload["assessment"]


# ---------------------------------------------------------------------------
# 兼容薄封装：外部发布包代码引用的判定函数 → 一律转发云端，本地不含规则
# ---------------------------------------------------------------------------
def assess_direction(scores, gap=None):
    """方向判定在云端完成；本地仅转发——不含阈值/优先级规则。"""
    engine = _load_cloud_engine()
    if engine is not None:
        return engine.assess_direction(scores, gap)
    raise AssessmentServiceError(
        "assess_direction 需云端评分服务（fail-closed）；"
        "请用 assess() 返回的 direction 字段，勿在本地判方向")


def judge_gap(dedup=None, prospero=None, topic=""):
    """缺口判定：与 assess() 共用云端 topic_scoring 节点，取其 assessment.gap。

    2026-11-20 修正：此前本地 dev 引擎缺失即 fail-closed，即便云端评分服务可用也不去调
    （与 §14.4「能直调 coze 后端就别因本地缺件卡死」冲突）。现在一律经云端判定，
    保证 Web / 对话两条路径 verdict 完全一致；云端不可达时仍 fail-closed，不本地近似。

    topic 为该选题文本——云端信封校验 E31_SCORING_TOPIC 要求 topic_scoring 必带 topic，
    调用方（build_gap_probe）会传入窄方向选题；缺省用占位串满足校验。
    """
    engine = _load_cloud_engine()
    if engine is not None:
        return engine.judge_gap(dedup, prospero)
    data = {"topic": topic or "选题缺口判定"}
    if dedup is not None:
        data["dedup"] = dedup
    if prospero is not None:
        data["prospero"] = prospero
    assessment = _call_cloud_topic_scoring(data, topic=topic or "gap probe")
    gap = assessment.get("gap")
    if not isinstance(gap, dict):
        raise AssessmentServiceError(
            "云端评分服务未返回 gap 判定（fail-closed）: %s" % str(assessment)[:200])
    return gap


def _verdict(total, scores, no_veto_dims=None):
    engine = _load_cloud_engine()
    if engine is not None:
        return engine._verdict(total, scores, no_veto_dims)
    raise AssessmentServiceError("_verdict 需云端评分服务（fail-closed）")


def _score_novelty(dedup=None, prospero=None):
    engine = _load_cloud_engine()
    if engine is not None:
        return engine._score_novelty(dedup, prospero)
    raise AssessmentServiceError("_score_novelty 需云端评分服务（fail-closed）")


# 规则已上移云端；发布包不含数值（generate_topic_report 走 assessment 返回的 label）。
# 用模块级 __getattr__ 惰性提供：仅当本地开发通道可用时才从引擎副本取回映射。
# 之所以不写成模块级常量，是因为 import 顺序会决定 env 是否已就绪（pytest 同一
# 会话内多次 import 会复用首个快照），惰性取值可消除该时序依赖。
def __getattr__(name):
    if name in ("_SEV_SCORE", "_SEV_LABEL"):
        engine = _load_cloud_engine()
        value = getattr(engine, name, None) if engine is not None else None
        # 2026-11-20 审计：None 不缓存——若首次访问发生在 dev 开关设置前，
        # 缓存 None 会让后续同一进程永远拿不到引擎映射（测试/dev 通道假失效）。
        if value is not None:
            globals()[name] = value
        return value
    raise AttributeError("module %r has no attribute %r" % (__name__, name))
