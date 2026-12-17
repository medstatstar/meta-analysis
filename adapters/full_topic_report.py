# -*- coding: utf-8 -*-
"""工作台「深入评估」分支：生成 3 部分 / 15 节完整选题报告。

设计纪律（2026-12-09）：
  * 复用云端 topic_reconstruction_node 的 system/user prompt（单一真源，只读取），
    但把调用层从 Coze LLMClient 换成用户系统选项里配置的大模型（user_llm）。
  * 探针 / 六维评分数据由 block_a.a1_topic_selection 现成产出，本模块不重跑网络。
  * 报告渲染复用 scripts/generate_topic_report.py（build_html / build_markdown），
    输出契约与对话态完全一致；reconstruction 解析失败 → 不渲染 Part Two，不降级本地模板。
  * 模型配置只经内存传入，绝不写盘 / 不进缓存 / 不进日志。
"""
import json
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SCRIPTS = os.path.join(_ROOT, "scripts")
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

import user_llm  # noqa: E402  （同目录 adapters/）
import generate_topic_report as _gtr  # noqa: E402  （scripts/）

try:
    from jinja2 import Template
except ImportError:  # 极端环境兜底：模板渲染用最简占位替换
    Template = None

_CFG_PATH = os.path.join(_ROOT, "adapters", "coze", "config",
                         "topic_reconstruction_cfg.json")

_DIM_ZH = {
    "clinical": "临床价值", "feasibility": "方法可行性", "data": "数据可得性",
    "novelty": "新颖性", "heterogeneity": "异质性可控", "reproducibility": "可重复性",
}
_REQUIRED = ("why", "primary_outcome", "secondary_outcome", "subgroups",
             "analysis", "score_impact", "caveats")


def _parse_llm_json(text):
    """从模型响应抽 reconstruction JSON（容忍 ```json 围栏），失败返回 None。"""
    if not text:
        return None
    s = str(text).strip()
    a, b = s.find("{"), s.rfind("}")
    if a >= 0 and b > a:
        s = s[a:b + 1]
    for attempt in (s, s.replace("```json", "").replace("```", "").strip()):
        try:
            obj = json.loads(attempt, strict=False)
            if isinstance(obj, dict):
                return obj
        except Exception:  # noqa: BLE001
            pass
    return None


def _valid(obj):
    if not isinstance(obj, dict):
        return False
    for k in _REQUIRED:
        v = obj.get(k)
        if v is None or v == "" or v == []:
            if not (k == "subgroups" and isinstance(v, list)):
                return False
    return True


def _inner_assess(analysis):
    """取真正的 assessment dict，兼容三种结构（2026-12-09 修复评分全 0）：

      ① server 传入的 analysis 本身已是 assessment（scores 在顶层）—— 最常见，
         直接返回；旧实现强制剥一层 topic_analysis 会返回 {} → scores 全 0。
      ② analysis 是 a1 report，嵌套 topic_analysis = assessment（scores 在内层）。
      ③ 旧前端契约再嵌一层 topic_analysis.topic_analysis。
    """
    if not isinstance(analysis, dict):
        return {}
    ta = analysis
    # 只在顶层确无 scores 时才下钻一层（避免把已是 assessment 的入参清零）
    if "scores" not in ta and isinstance(analysis.get("topic_analysis"), dict):
        ta = analysis["topic_analysis"]
        inner = ta.get("topic_analysis")
        if "scores" not in ta and isinstance(inner, dict) and inner:
            ta = inner
    return ta


def _weakest_and_direction(scores):
    sc = {k: v for k, v in (scores or {}).items()
          if isinstance(v, (int, float))}
    if not sc:
        return "", "other"
    weakest = min(sc, key=lambda k: sc[k])
    # 与云端 direction 判定同口径：数据/可行性短板 → 做加法；新颖性饱和 → 做减法。
    if weakest in ("data", "feasibility", "clinical") and sc[weakest] <= 2:
        direction = "add"
    elif weakest == "novelty" and sc[weakest] <= 2:
        direction = "subtract"
    else:
        direction = "other"
    return weakest, direction


def _gap_fields(ta, analysis):
    gap = (ta or {}).get("gap") or (analysis or {}).get("gap") or {}
    if not isinstance(gap, dict):
        gap = {}
    verdict = gap.get("verdict")
    if not verdict:
        judge = (ta or {}).get("gap_verdict")
        verdict = judge if isinstance(judge, str) else ""
    broad = gap.get("broad_n")
    if broad is None:
        broad = gap.get("precise_n")
    return gap, verdict, broad


def _probe_counts(analysis, ta):
    layers = (analysis or {}).get("dedup_layers") or (ta or {}).get("dedup_layers") or {}
    if not isinstance(layers, dict):
        layers = {}
    def hit(*names):
        for n in names:
            v = layers.get(n)
            if isinstance(v, dict) and v.get("hit_count") is not None:
                return v["hit_count"]
        return None
    rct_probe = (analysis or {}).get("rct_probe") or {}
    if not isinstance(rct_probe, dict):
        rct_probe = {}
    reviews = []
    for name in ("cochrane", "ncbi_cochrane", "pubmed_meta", "ncbi_pubmed"):
        v = layers.get(name)
        if isinstance(v, dict):
            for w in (v.get("works") or [])[:4]:
                if not isinstance(w, dict):
                    continue
                title = w.get("title")
                if not isinstance(title, str) or not title.strip():
                    continue
                # 2026-12-10 修复：prompt 模板以 {{ r.title }} / {{ r.year }} 访问，
                # 必须是 dict。原先 append 纯字符串 → Jinja2 在字符串上取 .title
                # 拿到绑定方法对象，渲染成 "<built-in method title of str object at 0x…>"
                # 喂给大模型，模型照抄进「点名对标」句（用户实测两篇都如此）。
                year = w.get("year")
                if isinstance(year, bool):
                    year = ""
                elif isinstance(year, (int, float)):
                    year = str(int(year))
                elif not isinstance(year, str):
                    year = ""
                reviews.append({"title": " ".join(title.split())[:160],
                                "year": year.strip()})
    return {
        "cochrane_n": hit("cochrane", "ncbi_cochrane"),
        "prospero_n": (ta or {}).get("prospero_n"),
        "rct_narrow": rct_probe.get("total"),
        "rct_broad": rct_probe.get("broad_total"),
        "existing_reviews": reviews[:8],
    }


_SOURCE_LABELS = {
    "cochrane": ("Cochrane 系统评价", "Cochrane SRs"),
    "pubmed_strict": ("PubMed 系统评价 / Meta（严格口径 · 近 5 年）",
                      "PubMed SR/MA (strict, 5y)"),
    "pubmed_loose": ("Europe PMC 宽松口径（仅参考，不计分）", "Europe PMC loose"),
    "rct": ("已发表原始 RCT", "Published RCTs"),
    "prospero": ("PROSPERO 注册方案", "PROSPERO protocols"),
}


def _sources_for_prompt(sources, lang="zh"):
    """把后端 sources 归一成 prompt / 渲染层共用的列表（2026-12-11）。

    每个元素：{metric,label,value,source,fallback,caliber}。条款只做展示与
    约束引用，不参与任何计算；value 为 None 的渠道保留（模型须写「未取到」
    而不是「0」），source 为 None 时同样显式说明。
    """
    if not isinstance(sources, dict):
        return []
    out = []
    for key, (zh_label, en_label) in _SOURCE_LABELS.items():
        m = sources.get(key)
        if not isinstance(m, dict):
            continue
        val = m.get("value")
        src = m.get("source")
        if val is None and not src:
            continue
        out.append({
            "metric": key,
            "label": en_label if lang == "en" else zh_label,
            "value": val,
            "source": src or "",
            "fallback": bool(m.get("fallback")),
            "caliber": str(m.get("caliber") or ""),
        })
    return out


def _build_prompt_context(topic, analysis, lang="zh", sources=None):
    ta = _inner_assess(analysis)
    scores = ta.get("scores") or {}
    anchors = ta.get("score_anchors") or {}
    gap, verdict, broad = _gap_fields(ta, analysis)
    weakest, direction = _weakest_and_direction(scores)
    picos = (analysis or {}).get("picos") or ta.get("picos") or {}
    picos_en = (analysis or {}).get("picos_en") or ta.get("picos_en") or {}
    if not isinstance(picos, dict):
        picos = {}
    if not isinstance(picos_en, dict):
        picos_en = {}
    counts = _probe_counts(analysis, ta)
    # 兜底：prompt 模板按 dict 访问 r.title / r.year。任何漏进来的字符串元素
    # 都会让 Jinja2 取到 str.title 方法对象 → 报告出现 "<built-in method …>"。
    # 缓存命中的旧 analysis 可能带旧形状，这里统一归一，并挡住方法对象本身。
    _reviews = []
    for _r in (counts.get("existing_reviews") or []):
        if isinstance(_r, dict):
            _t, _y = _r.get("title"), _r.get("year")
        elif isinstance(_r, str):
            _t, _y = _r, ""
        else:
            continue
        if callable(_t) or not isinstance(_t, str) or not _t.strip():
            continue
        if callable(_y) or not isinstance(_y, (str, int, float)):
            _y = ""
        _reviews.append({"title": " ".join(_t.split())[:160],
                         "year": str(_y).strip()})
    counts["existing_reviews"] = _reviews
    _src_list = _sources_for_prompt(
        sources if sources is not None else ((analysis or {}).get("sources")
                                             or ta.get("sources")), lang)
    return {
        "topic": topic,
        "outcome": str(picos.get("O") or ""),
        "scores": scores,
        "anchors": anchors,
        "gap_label": str(verdict or ""),
        "gap_broad_n": broad,
        "weakest_dimension": _DIM_ZH.get(weakest, weakest),
        "direction": direction,
        "picos_gap_hint": "；".join(
            "%s 维缺失，须显式补出" % k
            for k in ((analysis or {}).get("missing_dimensions") or [])
            if str(k).strip())[:300],
        "missing_picos": (analysis or {}).get("missing_dimensions") or [],
        "user_language": lang,
        "picos": picos,
        "picos_en": picos_en,
        "cochrane_n": counts["cochrane_n"],
        # 2026-12-11：与「判定依据（Cochrane + PubMed strict）」区分，避免模型把两者混为 0
        "pubmed_strict_n": next((x["value"] for x in _src_list
                                 if x["metric"] == "pubmed_strict"), None),
        "prospero_n": counts["prospero_n"],
        "rct_narrow": counts["rct_narrow"],
        "rct_broad": counts["rct_broad"],
        "existing_reviews": counts["existing_reviews"],
        # 2026-12-11：逐指标数据源，供模板要求模型在引用数字时标注出处
        "sources": _src_list,
        "increment_angles": [],
        "meta_type_hint": str(ta.get("meta_type") or ""),
        "meta_type_candidates": [],
    }


def render_messages(ctx):
    """用云端 prompt 真源渲染 system / user 消息。"""
    with open(_CFG_PATH, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    sp = cfg.get("sp") or ""
    up = cfg.get("up") or ""
    if Template is not None:
        up = Template(up).render(**ctx)
    else:  # 无 jinja2 时做最小替换（仅保证不抛错）
        for k, v in ctx.items():
            up = up.replace("{{ %s }}" % k, str(v)).replace("{{%s}}" % k, str(v))
    return [{"role": "system", "content": sp},
            {"role": "user", "content": up}]


def resolve_report_llm_config(user_config):
    """判定深入评估应使用的模型通道（2026-12-09 家族 V2 收口后简化）。

      · 用户在系统选项填齐三要素 → engine=user-llm（直连用户端点）；
      · 未填/不全 → engine=v2-default（V2 网关 ct-llm，后端默认 key，fast/hy4-flash）。

    站点不再持有家族共享 key、不再读 config/llm_key.py 混淆 blob——
    key 由 V2 后端进程 env 持有；实际调用统一走 v2_llm_client.chat()。
    本函数仅保留 engine 标签供调用方/前端展示，不再返回可用配置字典。
    """
    if user_llm.is_valid(user_config):
        return True, "user-llm"
    try:
        import v2_llm_client as _v2
        if _v2._v2_enabled():
            return True, "v2-default"
    except Exception:  # noqa: BLE001
        pass
    return False, "none"


def generate_full_report(topic, analysis, llm_config, lang="zh", topic_en=None,
                         sources=None):
    """生成完整报告。

    返回 {ok, markdown, html, engine, error, part_two}：
      ok=False 仅当报告正文渲染失败；用户模型不可用/解析失败时 ok=True 但
      part_two=False —— 此时 Part Two 整块不渲染（对齐云端 fail-closed 纪律）。
      未配置用户模型时走系统默认快速档（hy4-flash），不再强制要求用户填配置。
    """
    available, engine = resolve_report_llm_config(llm_config)
    if not available:
        return {"ok": False, "markdown": "", "html": "",
                "engine": "none", "part_two": False,
                "error": "V2 后端大模型网关不可用，且系统选项中未填写完整配置（Base URL / API Key / 模型）"}

    # 2026-12-11：prompt 与报告正文必须用同一份计数。上游 dedup/gap 与本轮探针
    # 可能来自不同取数时点，先按 sources 对齐，再喂给模板与渲染层。
    _ana = dict(analysis or {})
    if sources:
        _ana["sources"] = sources
    try:
        import generate_topic_report as _g
        _ana = _g._align_counts_to_sources(_ana)
    except Exception:  # noqa: BLE001 对齐失败不影响主流程
        pass
    ctx = _build_prompt_context(topic, _ana, lang=lang, sources=sources)
    reconstruction = None
    err = None
    try:
        import v2_llm_client as _v2
        reply = _v2.chat(render_messages(ctx), llm_config=llm_config, timeout=180)
        if not reply.get("ok"):
            raise RuntimeError("%s: %s" % (reply.get("reason") or "llm_failed",
                                           reply.get("detail") or ""))
        engine = reply.get("engine") or engine
        raw = reply.get("content") or ""
        parsed = _parse_llm_json(raw)
        obj = parsed.get("reconstruction") if isinstance(parsed, dict) and "reconstruction" in parsed else parsed
        if _valid(obj):
            reconstruction = obj
        else:
            err = "大模型输出缺少必要字段，Part Two 未生成"
    except Exception as e:  # noqa: BLE001 - 用户端点失败不阻断 Part One
        err = "大模型调用失败：%s" % str(e)[:200]

    ta = _inner_assess(_ana)
    d = dict(ta)
    d.setdefault("topic", topic)
    d.setdefault("title", topic or "选题评估报告")
    d.setdefault("picos", ctx["picos"])
    if ctx["picos_en"]:
        d.setdefault("picos_en", ctx["picos_en"])
    d.setdefault("missing_dimensions", ctx["missing_picos"])
    d.setdefault("dedup_layers", (_ana or {}).get("dedup_layers") or {})
    d.setdefault("rct_probe", (_ana or {}).get("rct_probe") or {})
    _src = sources if sources is not None else ((analysis or {}).get("sources") or {})
    if _src:
        d["sources"] = _src
    if (_ana or {}).get("_src_aligned"):
        d["_src_aligned"] = _ana["_src_aligned"]
    if topic_en:
        d.setdefault("topic_en", topic_en)
    if reconstruction:
        d["reconstruction"] = reconstruction
        # 2026-12-12 根治「报告 Part Two 看不到推荐选题方向排序」：
        # 渲染层 build_markdown 读的是 assessment 顶层的 d["candidate_landscape"]
        # （generate_topic_report.py::_candidate_landscape_table），而旧 block_a 路径
        # 会在 _assess 顶层写入该字段；V2 大模型重构路径却只把 candidate_landscape
        # 放在 reconstruction 内部 → 顶层永远缺失 → Part Two 候选排序表整块不渲染，
        # 用户只看到 why 长文本，误以为「没做推荐排序」。这里提升到顶层（ prophylaxis
        # 不覆盖：若上游已在顶层注入更完整的探针富化版本，保留它）。
        _cl = reconstruction.get("candidate_landscape") if isinstance(reconstruction, dict) else None
        if isinstance(_cl, list) and _cl and not d.get("candidate_landscape"):
            # 2026-12-12 根治「候选方向表四列全 —」：LLM 只给候选语义
            # （label/query/disposition），broad_n/verdict/narrow_pubmed/cochrane
            # 必须真跑探针 + judge_gap 补齐。旧 block_a 路径会调
            # _enrich_candidate_landscape 补数，V2 路径此前只搬语义 → 表格与
            # 条形图全空。这里补上同一函数（单一真源，不自造数）；探针失败
            # 则保留原语义候选，至少不丢 label/disposition，不阻断报告。
            try:
                import block_a as _ba
                _picos = (analysis or {}).get("picos") or {}
                if not isinstance(_picos, dict):
                    _picos = {}
                _enriched = _ba._enrich_candidate_landscape(
                    _cl, topic_en=topic_en or topic, picos=_picos, lang=lang)
                d["candidate_landscape"] = _enriched if _enriched else _cl
            except Exception:  # noqa: BLE001 - 富化失败降级为语义候选，不阻断报告
                d["candidate_landscape"] = _cl

    try:
        norm = _gtr._normalize_report_input(d)
        # 2026-12-12：把界面语言透传到渲染层——报告 Part/§标题按 zh/en 取
        # 单语版本（中文版不再列英文标题，英文版用真正的英文骨架）。
        # 2026-12-13：透传用户大模型配置给集中式叙述翻译层（英文报告把采集时
        # 固化的中文 note/rationale 译英）。未配置则 v2_llm_client 走默认档。
        md = _gtr.build_markdown(norm, lang=lang, llm_config=llm_config)
        html = _gtr.build_html(norm, lang=lang, llm_config=llm_config)
        return {"ok": True, "markdown": md, "html": html,
                "engine": (engine if reconstruction else "deterministic"),
                "part_two": bool(reconstruction), "error": err}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "markdown": "", "html": "",
                "engine": "none", "part_two": False,
                "error": "报告渲染失败：%s" % str(e)[:200]}
