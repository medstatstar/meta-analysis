#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
prospero_probe.py — PROSPERO 注册库选题查重探针（**Coze 唯一执行路径 · 薄客户端**）。

架构（2026-11-18 终态，用户明确要求：不允许 Coze 与本地回退两套重复建设）：
  · **执行层** = ct-registry Coze 工作流的 ``prospero`` 节点（HTTP POST / 鉴权头 /
    重试 / 错误信封识别 / 字段映射 / hitCount 提取）。本文件**不做**任何直接 HTTP。
  · **本文件只做** = 检索式构造（``_clean_words`` / ``_strict_term``：全部核心词显式 AND）+ 调用 ``ctsearch_client.coze_run`` +
    判读（fail-closed、0 命中如实报告、manual_url 手动核查链接）。

为什么只剩一条路径：
  旧实现有「归一 ct-literature fetch → 本地 HTTP → SPA 兜底」多级回退。线上静态站点
  没有本地技能树，归一拿到服务端预装的**旧版** fetch（不认 raw_query）→ TypeError
  被报成「暂不可用（上游接口异常）」。Coze 节点与本地执行器是同一语义、实测命中数
  完全一致（985/985、2806/2806），故彻底删除本地执行层，只留 Coze 一条路。

检索语义（实测，PROSPERO 公开 API）：
  · 空格分隔 = 短语精确匹配，长主题原样丢进去必 0 命中 → 多概念必须显式 ``AND``。
  · 不支持字段/类型限定（``TITLE:`` 报错、``[Title]`` 当字面词命中 0），
    无法像 PubMed ``[pt]`` / Cochrane ``[jour]`` 那样结构化严格化 → 统一用全部
    核心词 AND 的全文命中数（含跨癌种方案，不可与 Cochrane 期刊数直接比较）。
  · 0 命中就是 0，**不替用户放宽检索式**（用户 2026-11-18 裁定）。

返回 dict：status / hit_count / sample / query_used / error / source / engine /
          manual_url / note。Coze 失败 fail-closed（不伪装 0 命中、不降级本地）。
"""
import json
import re
import urllib.parse

# 检索式构造时丢弃的通用词（方法学术语会把 AND 检索拉得过宽）
_STOP = {
    "the", "a", "an", "of", "and", "or", "in", "on", "for", "to", "with", "by",
    "vs", "versus", "among", "between", "after", "before",
    "study", "studies", "trial", "trials", "review", "reviews",
    "systematic", "meta", "analysis", "meta-analysis",
    "randomized", "randomised", "controlled", "rct", "patients", "adults",
}

def manual_url(topic):
    """构造 PROSPERO 高级检索一键深链（手动核查用）。"""
    return "https://www.crd.york.ac.uk/prospero/#searchadvanced?search=" + urllib.parse.quote(topic)


def _clean_words(text):
    """把文本清洗成 PROSPERO 可用的英文检索词列表（去标点/停用词/纯数字/非英文）。"""
    raw = re.sub(r"[^\w\s\-]+", " ", (text or "").lower())
    words = [w for w in raw.split() if w and w not in _STOP and not w.isdigit()]
    # PROSPERO 索引英文。文本里夹带的中文词会让整条 AND 恒 0 命中，进而触发降级、
    # 给出虚高命中数（实测中英混排会严重失真）。故直接剔除。
    return [w for w in words if re.fullmatch(r"[a-z0-9\-]+", w)]


def _strict_term(topic):
    """构造 PROSPERO 严口径检索式 = **全部核心词 AND**（API 直接返回准确命中数）。

    宽口径用前 4 个核心词（如 `pd-1 AND pd-l1 AND inhibitors AND monotherapy` → 985），
    漏掉末尾疾病词，导致摘要提及即命中、大幅高估。严口径把全部核心词都 AND 起来
    （`... AND nsclc` → 229），让服务端直接给出同 PICO 的准确数——不再用样本外推。

    实测：
      PD-1 NSCLC     宽 985 → 严 229（5 词）
      SGLT2 心衰      宽 1518 → 严 1518（4 词，无更多限定词）
      omega-3 抑郁    宽 55 → 严 55（4 词）
    核心词越多越严；词已用尽时宽严相同（诚实反映「无从进一步收窄」）。
    """
    words = _clean_words(topic)
    if not words:
        return None
    return " AND ".join(words)


def _coze_prospero_search(term, timeout=60, max_sample=5):
    """经 ct-search Coze 端点的 ``prospero`` 节点检索（**唯一执行路径**）。

    2026-11-18：PROSPERO 收敛到 Coze 唯一路径，取消本地 HTTP / ct-literature
    按路径加载 / SPA 兜底。理由：

    - 线上静态站点没有本地 ct-literature 技能，旧「归一→本地 fetch」链路在
      线上必然拿到服务端预装的旧版 fetch（不认 raw_query）→ 报「上游接口异常」。
    - ct-registry 的 coze 工作流已有 ``prospero`` 节点（纯执行器，POST 公开检索），
      与本地执行器同语义；实测两端对同一检索式命中数完全一致
      （PD-1: coze 985 / local 985；宽检索式 2806/2806）。

    调用契约（prospero_node.py 硬边界）：``keyword`` 必须是 JSON 字符串
    ``{"raw_query": <已构造好的最终检索式>, "max_results": N}``，节点不改检索式。
    检索式由 ``_strict_term`` 用显式 AND 构造（PROSPERO 空格=短语精确匹配，
    裸空格多词必 0 命中）——不得在这里重新拼词。

    返回 ``(hit_count, sample, norm, err)``；err 非 None 表示 fail-closed。
    """
    try:
        from ctsearch_client import coze_run
    except Exception as e:  # noqa: BLE001
        return None, [], None, RuntimeError("Coze 检索客户端不可用: %s" % e)
    kw = json.dumps({"raw_query": term, "max_results": max_sample}, ensure_ascii=False)
    pl = coze_run("prospero", {"keyword": kw, "max_results": max_sample},
                  timeout=max(60, int(timeout or 60)),
                  # 2026-12-10：声明式契约——本探针判读必须有真实 hit_count，
                  # 缺字段即视为通道不可用（见 ctsearch_client 硬门禁）
                  require_fields=("hit_count",))
    if not isinstance(pl, dict):
        return None, [], None, RuntimeError("PROSPERO Coze 端点无有效响应")
    st = pl.get("status")
    if st == "error" or pl.get("error"):
        return None, [], None, RuntimeError("PROSPERO Coze error: %s"
                                            % (pl.get("error") or st))
    cnt = pl.get("hit_count")
    # 2026-12-10 加固：hit_count 必须是真实整数（bool 也不接受）。
    # 历史上 V2 通道只回当页题录、缺此字段 → cnt=None → 下游崩在 `cnt > 0`
    # 并被 UI 误报成「上游接口异常」。此处就地判契约，带 contract: 前缀，
    # 便于日志/诊断把它和真正的上游故障区分开。
    if not isinstance(cnt, int) or isinstance(cnt, bool):
        return None, [], None, RuntimeError(
            "contract: 响应缺有效 hit_count（当前通道无法提供 PROSPERO 真实注册总数）")
    sample = []
    for w in (pl.get("projects") or []):
        _w = w if isinstance(w, dict) else {}
        rid = _w.get("id")
        title = re.sub(r"<[^>]+>", "", str(_w.get("title") or "")).strip()
        if rid or title:
            sample.append({"id": rid, "title": title, "year": _w.get("year")})
    sample.sort(key=lambda x: (x.get("year") or 0), reverse=True)
    return cnt, sample[:max(1, int(max_sample))], (pl.get("query") or term), None


def probe(topic, timeout=20, max_sample=5, picos=None, lang="zh"):
    """自动检索 PROSPERO 是否已注册同类系统评价。

    Args:
        topic: 主题（英文优先；中文且无英文时降级）。
        picos: 人工确认的 PICOS（可选）。I/C 维度参与检索式（中文自动翻译），
                2026-11-03 用户需求「改 PICOS 后 PROSPERO 数量也要变」。

    Returns dict:
        status      : "available" | "unavailable"
        hit_count   : int | None
        sample      : [{"id":..., "title":...}, ...]
        error       : str | None   （上游原因，便于透明展示）
        source      : str | None   （"api" / "web" / None）
        query_used  : str | None   （实际生效的检索式，便于用户核对命中口径）
        engine      : "ct-literature" | "local" | None（执行层归一诊断，P2）
        manual_url  : 一键手动核查深链
        note        : 说明
    """
    _en = str(lang or "zh").lower().startswith("en")  # 2026-12-13 EN 界面 note 双语化
    out = {
        "status": "unavailable",
        "hit_count": None,
        "sample": [],
        "error": None,
        "source": None,
        "query_used": None,
        "engine": None,
        "manual_url": manual_url(topic),
        "picos_added": [],   # 2026-11-19 P1/C3：I/C 实际追加的英文核心词
        "note": "",
    }
    if not topic or not topic.strip():
        out["error"] = "empty topic"
        out["note"] = ("The topic is blank; PROSPERO could not be searched."
                       if _en else "主题为空白，无法检索 PROSPERO。")
        return out
    # PROSPERO 是英文注册库：纯中文主题不硬查（否则恒 0，会被误读成「无同类注册」）
    if not re.search(r"[A-Za-z]", topic):
        out["error"] = "no english query"
        out["note"] = ("PROSPERO indexes English records; the current topic has no English search terms "
                       "(fill in the \"English title\" and retry); you can also check manually via manual_url."
                       if _en else
                       "PROSPERO 为英文注册库，当前主题无英文检索词（建议填「英文题名」后重试）；"
                       "可点 manual_url 手动核查。")
        return out

    # 2026-11-18：**唯一执行路径 = ct-search Coze 端点的 prospero 节点**。
    # 本地 HTTP / ct-literature 按路径加载 / SPA 兜底全部取消——那些链路在
    # 线上静态站点会拿到服务端预装的旧版 fetch（raw_query 不兼容），是
    # 「暂不可用（上游接口异常）」的反复根因。Coze 失败即 fail-closed，
    # 不伪装成 0 命中，也不偷偷降级到本地（本地与线上口径必须一致）。
    #
    # **只用全部核心词 AND 一个口径**（用户 2026-11-18 裁定）：
    # 宽口径（前4词人为截断）会漏掉疾病词、把摘要提及当命中（985 里大量跨癌种
    # 无关方案），结果没意义。PROSPERO 公开 API 又不支持字段/类型限定，无法
    # 做 PubMed [pt] 那种结构化严格化——故统一用全部核心词 AND 的准确数。
    # 2026-11-18：**0 命中就是 0**，不再替用户逐级放宽候选词兜底（会让人误以为
    # 命中数代表更宽口径）。唯一的检索式就是上面 _strict_term 构造的全核心词 AND。
    term = _strict_term(topic)
    if not term:
        out["error"] = "no english query"
        out["note"] = ("Could not construct an English search query; PROSPERO could not be searched."
                       if _en else "构造不出英文检索式，无法检索 PROSPERO。")
        return out

    # 2026-11-19 P1 修复 C3（用户裁定：修复实现，让 I/C 参与检索）：
    # 签名与 docstring 自 2026-11-03 起承诺「改 PICOS 后 PROSPERO 数量随之变化」，
    # 但函数体从未使用 picos。现把人工确认的 I/C 英文核心词 AND 进检索式。
    # 中文 I/C 值不可直接送英文库（会恒 0），此处仅追加已是英文的词；调用方
    # （block_a）传的是已翻译的 picos_en，正常情况下即为英文。
    _picos_added = []
    if isinstance(picos, dict):
        for _k in ("I", "C"):
            _v = picos.get(_k)
            if not isinstance(_v, str) or not _v.strip():
                continue
            if not re.search(r"[A-Za-z]", _v):
                continue  # 中文维度跳过（调用方应先翻译）
            _words = _clean_words(_v)
            for _w in _words:
                if _w not in term:  # 去重：主题已含的词不重复 AND
                    term += " AND " + _w
                    _picos_added.append(_w)

    cnt, sample, norm, err = _coze_prospero_search(
        term, timeout=timeout, max_sample=max_sample)
    if err is not None:
        _contract = "contract:" in str(err)
        # contract: 前缀保留原样，不再套一层 coze: —— 诊断时一眼区分
        # 「执行层路由/契约错配」与「真正的上游接口故障」。
        out["error"] = str(err) if _contract else ("coze: %s" % err)
        out["note"] = (
            (("PROSPERO search channel returned a non-conforming format (%s): the required true "
              "registration count (hit_count) is missing — usually the execution layer was misrouted "
              "(e.g. the V2 literature channel returned only the current page of records), not an "
              "upstream PROSPERO failure. Check the prospero channel configuration, or verify manually "
              "via manual_url." % err) if _en else
             ("PROSPERO 检索通道返回格式不符合契约（%s）：本接口要求的真实注册总数 "
              "hit_count 缺失，通常是执行层被错误路由（如 V2 文献通道只回当页题录），"
              "并非 PROSPERO 上游故障。请检查 prospero 的通道配置；"
              "或点 manual_url 手动核查。" % err))
            if _contract else
            (("PROSPERO search via the Coze endpoint failed (%s); please retry later, or verify "
              "manually via manual_url." % err) if _en else
             ("PROSPERO 经 Coze 检索端点调用失败（%s）；请稍后重试，"
              "或使用 manual_url 手动核查。" % err)))
        return out
    if cnt is None:
        # 2026-12-10 加固：上游被误路由（如 V2 ct-literature/search 只返回当页题录、
        # 无 hit_count）时，必须 fail-closed 报 unavailable，不能让下方 note 的
        # `cnt > 0` 抛 TypeError 把「上游异常」变成一次崩溃。
        out["error"] = "contract: missing hit_count"
        out["note"] = (("PROSPERO search channel returned no valid hit count (missing hit_count); "
                        "this is usually an execution-layer routing error rather than an upstream "
                        "failure — check whether prospero was routed into the V2 literature channel, "
                        "or verify manually via manual_url.")
                       if _en else
                       "PROSPERO 检索通道未返回有效命中数（缺 hit_count）；"
                       "这通常是执行层路由错误而非上游故障，请检查 prospero 是否"
                       "被接入 V2 文献通道；或点 manual_url 手动核查。")
        return out
    out["query_used"] = norm
    out["picos_added"] = _picos_added  # 2026-11-19：I/C 实际追加的词，便于核对命中口径
    out.update(status="available", hit_count=cnt, sample=sample,
               source="coze", error=None, engine="coze",
               note=((("PROSPERO live search (Coze, all core terms AND%s) → %d registered protocols%s."
                       % ((", incl. PICOS I/C" if _picos_added else ""), cnt,
                          "" if cnt > 0 else "; 0 hits is reported as-is, no query relaxation"))
                      if _en else
                      ("PROSPERO 实时检索（Coze，全部核心词 AND%s）→ %d 条注册方案%s。"
                       % (("，含 PICOS I/C" if _picos_added else ""), cnt,
                          "" if cnt > 0 else "；0 命中即如实报告，未放宽检索式")))))
    return out


if __name__ == "__main__":
    import sys
    _t = sys.argv[1] if len(sys.argv) > 1 else "omega-3 AND depression"
    print(json.dumps(probe(_t), ensure_ascii=False, indent=2))
