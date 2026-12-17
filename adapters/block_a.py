# -*- coding: utf-8 -*-
"""Phase 1 · Block A 本地优先管线驱动器（方向确定与文献/数据准备）。

设计约束（对齐 contracts/pipeline_stage/v1.0.0/SPEC.md §9 / roadmap Phase 1）：

- **不依赖 coze 部署**：本模块完全本地运行，不调用 run_stage/run_meta，因此不会触发
  出站鉴权（AuthRequiredError）。A2 检索委派走本地 ct-literature（tool_card →
  execute_tool_cards 本地 subprocess），A4 红线闸本地强执。
- A1/初筛的「AI 生成大脑」在 coze 侧（尚未部署），此处提供**本地启发式兜底 + 合规信封**，
  coze 部署后可由 run_stage 无缝接管（seam 见 run_block_a 的 `use_coze` 占位）。
- 阶段序列（SPEC §9；用户裁定 2026-09-10 起 A2/A3 合并）：
    A1.topic_selection    选题闸门
    A2.literature_search  文献集 = 检索委派 ct-literature（tool_card）+ 同节点内去重/规则初筛
    A4.data_extraction    提取 AI 草稿 + 🔴 extraction_review 人工核验闸
- 返回结构与 run_pipeline 同构：{done, await_human, gate, final, stages[], attachments[],
  tool_card_outputs[]}，便于上层统一消费。

依赖：coze_client（提供 CONTRACT_VERSION / STAGE_SCHEMA_ID / execute_tool_cards /
_REDLINE_GATES）。所有网络动作在 execute_tool_cards 内部，测试可 monkeypatch。
"""

import hashlib
import json
import logging
import os
import re
import shutil
import sys
import threading
import time
import uuid

import coze_client as cc
import features  # 网页功能开关（2026-09-17：A4 数据提取可隐藏，仅保留下载）

# 2026-09-24：本地选题评估增强（registry 探针 + 确定性评分器）
import registry_probe as _registry_probe
import topic_assess
import prospero_probe as _prospero_probe
import literature_probe as _literature_probe

# ── 付费期刊判定（ct-base 共享母本，2026-12-13 上收）────────────────────
# 复用与 ct-literature 同一份期刊清单（66 订阅期刊 + OA override），下载前判定
# 「本篇是否已知付费期刊 / 有无 OA 信号」，作为诊断+审计字段随 fetch_log / per_doc
# 透出。**不据此跳过下载**：meta 的 coze publisher_pdf 补充链内置
# Unpaywall → PPR(bioRxiv/medRxiv) → arXiv 预印本检索，跳过它等于砍掉付费期刊文献
# 唯一的合法获取通道。判定只用于可解释性（为何慢/为何需上传）与后续路由优化数据。
_PAYWALL_MOD = {"mod": None, "tried": False}


def _paywall_diagnose(study):
    """返回付费期刊诊断 dict（可为空）；判定模块不可用/异常一律静默返回 {}。

    输出字段：paywall_journal(期刊名|None) / paywall_tier / paywall_matched_by /
    oa_signal(bool) / oa_override(bool)。不改下载行为，仅随结果透出供审计。
    """
    if _PAYWALL_MOD["tried"] and _PAYWALL_MOD["mod"] is None:
        return {}
    try:
        if not _PAYWALL_MOD["tried"]:
            _PAYWALL_MOD["tried"] = True
            try:
                import paywall_journal as _pj  # 注入副本（同目录）
            except Exception:  # noqa: BLE001
                _pj = None
            _PAYWALL_MOD["mod"] = _pj
        pj = _PAYWALL_MOD["mod"]
        if pj is None or not isinstance(study, dict):
            return {}
        info = pj.classify(study)
        out = {}
        if info.get("paywall"):
            out["paywall_journal"] = info.get("name")
            out["paywall_tier"] = info.get("tier")
            out["paywall_matched_by"] = info.get("matched_by")
        if info.get("oa_override"):
            out["oa_override"] = True
        out["oa_signal"] = bool(pj.has_oa_signal(study))
        return out
    except Exception:  # noqa: BLE001
        return {}


# ── 付费门控 + 撞墙期刊登记（2026-12-14 用户裁定）────────────────────────
# 原 `paywall_journal.classify` 只做审计（"不据此跳过下载"），现按用户新决策升级为
# 硬门控：命中已知付费期刊（静态清单 ∪ MySQL 撞墙登记表）且无 OA 信号 → 不下载。
# OA 覆盖 / OA 信号一律优先放行；连不上库时退化为仅静态清单，不阻断主流程。
_MA_STORE = {"mod": None, "tried": False}


def _ma_store():
    """按路径加载 workbench/vendor/ma_store.py（共享连接层），不可用返回 None。"""
    if _MA_STORE["tried"]:
        return _MA_STORE["mod"]
    _MA_STORE["tried"] = True
    try:
        import importlib.util
        here = os.path.dirname(os.path.abspath(__file__))
        path = os.path.join(here, os.pardir, "workbench", "vendor", "ma_store.py")
        path = os.path.abspath(path)
        if not os.path.exists(path):
            path = os.path.expanduser(
                "~/.workbuddy/skills/meta-analysis/workbench/vendor/ma_store.py")
        if not os.path.exists(path):
            return None
        spec = importlib.util.spec_from_file_location("_ma_store_shared", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _MA_STORE["mod"] = mod
        return mod
    except Exception:
        return None


def _is_paid_journal(study):
    """返回 (is_paid, info)。info 含 journal/tier/source/oa_override/oa_signal。

    判定顺序：静态清单（paywall_journal.classify）→ MySQL 撞墙登记表。
    OA 覆盖 / OA 信号 → 一律 False（与 paywall_journal 共享设计红线一致）。
    """
    info = {"journal": None, "tier": None, "source": None,
            "oa_override": False, "oa_signal": False}
    try:
        diag = _paywall_diagnose(study)
        info.update({k: diag.get(k) for k in ("oa_override", "oa_signal")})
        if info["oa_override"] or info["oa_signal"]:
            return False, info
        if diag.get("paywall_journal"):
            info.update(journal=diag["paywall_journal"],
                        tier=diag.get("paywall_tier"),
                        source=diag.get("paywall_matched_by") or "静态清单")
            return True, info
    except Exception:
        pass
    # 静态未命中 → 查 MySQL 撞墙登记（按 dedup_key 精确匹配本篇）
    try:
        mod = _ma_store()
        if mod is None:
            return False, info
        import pdf_fetch_cache as pfc
        key = pfc.cache_key_for((study or {}).get("doi"),
                                (study or {}).get("pmid"),
                                (study or {}).get("title"))
        if not key:
            return False, info
        hits = mod.lookup_paywall_journals([study])
        hit = hits.get(key)
        if hit:
            info.update(journal=hit.get("journal"), tier=hit.get("tier"),
                        source=hit.get("source") or "撞墙登记")
            return True, info
    except Exception:
        pass
    return False, info


def _register_paywall(study, reason=""):
    """撞墙期刊入库；任何异常静默（不影响下载主流程）。"""
    try:
        mod = _ma_store()
        if mod is None:
            return False
        # 只登记明确付费墙；网络/查不到不登记（classify_failure 的口径）
        import pdf_fetch_cache as pfc
        if pfc.classify_failure(reason) != pfc.ST_PAYWALLED:
            return False
        # OA 覆盖 / OA 信号的文献绝不登记（防误伤合法 OA）
        diag = _paywall_diagnose(study)
        if diag.get("oa_override") or diag.get("oa_signal"):
            return False
        return bool(mod.register_paywall(study, reason=reason or "paywalled"))
    except Exception:
        return False

# ── PDF 预印本补充链统一母本接入（ct-base 共享规范，2026-12-13 上收）──────
# 与 ct-literature 共用同一份编排契约（pdf_supplement.find_open_copy）：
#   L1 Unpaywall OA 直链 → L2 PPR(bioRxiv/medRxiv)+arXiv 候选 → L3 作者级同篇校验
# 在调昂贵 coze publisher_pdf 之前先跑这条链——命中直接下载（省一次云端浏览器
# 抓取），未命中仍走 coze（保住服务端补充链 + 浏览器兜底，能力不倒退）。
# 所有 I/O（Unpaywall 查询 / 预印本检索 / 同篇校验）复用 meta 现成实现，仅做形状适配。
_SUPP_MOD = {"mod": None, "tried": False}


def _pdf_supplement_rescue(doi, title, study, out_path, log=None):
    """补充链救援：命中可下载开放副本并落盘到 out_path → True；否则 False。

    纯诊断式救援——任何异常/不可用一律 False（交还调用方走 coze），不抛、不阻断。
    """
    log = log or (lambda m: None)
    if not (doi or title):
        return False
    try:
        if not _SUPP_MOD["tried"]:
            _SUPP_MOD["tried"] = True
            import pdf_supplement as _m
            _SUPP_MOD["mod"] = _m
        supp = _SUPP_MOD["mod"]
        if supp is None:
            return False
        import pdf_fetch as _pf
        import v2_client as _v2

        # L1 回调：Unpaywall → 母本期望的 dict（is_oa + best_oa_location）
        def _upw(d):
            if not d:
                return None
            try:
                u = ("https://api.unpaywall.org/v2/%s?email=%s"
                     % (urllib.parse.quote(d),
                        urllib.parse.quote(getattr(_pf, "DEFAULT_EMAIL", "research@local"))))
                return json.loads(_pf._get(u).decode("utf-8"))
            except Exception:  # noqa: BLE001
                return None

        # L2 回调：聚合 PPR + arXiv 候选（两者返回均含 pdf_url + authors）
        def _cands(t):
            out = []
            try:
                out.extend(_pf._epmc_preprint_search(t) or [])
            except Exception:  # noqa: BLE001
                pass
            try:
                out.extend(_pf._arxiv_search(t) or [])
            except Exception:  # noqa: BLE001
                pass
            return out

        # L3 回调：V2 lit_preprint_check → 归一成 {projects:[{passed,url,reason}]}
        # literature_ops 返回 match 嵌套且无 url；graph 真源返回顶层 passed/url。
        # 两种形状都兼容：从 checks 里按 url 回填，保证命中有下载地址。
        def _check(checks, log_fn):
            try:
                final = _v2.run_analyze("lit_preprint_check", checks)
            except Exception as e:  # noqa: BLE001
                log_fn(f"[supplement] 同篇校验不可用: {type(e).__name__}: {e}")
                return None
            if not isinstance(final, dict):
                return None
            projs = final.get("projects")
            if not isinstance(projs, list):
                data = final.get("data")
                projs = (data or {}).get("projects") if isinstance(data, dict) else None
            if not isinstance(projs, list):
                return None
            norm = []
            for i, r in enumerate(projs):
                if not isinstance(r, dict):
                    continue
                m = r.get("match") if isinstance(r.get("match"), dict) else r
                url = m.get("url") or r.get("url")
                if not url and i < len(checks):
                    url = ((checks[i].get("candidate") or {}).get("url"))
                norm.append({"passed": bool(m.get("passed")),
                             "url": url, "reason": m.get("reason")})
            return {"projects": norm}

        hit = supp.find_open_copy(
            doi=(doi or ""), title=(title or ""), work=study or {},
            unpaywall_lookup=_upw, preprint_candidates=_cands,
            author_check=_check, log=log)
        if not hit:
            return False
        kind, url = hit
        log(f"[supplement] 补充链命中({kind}): {url}")
        return bool(url and _pf.download(url, out_path) and _is_pdf(out_path))
    except Exception as e:  # noqa: BLE001
        log(f"[supplement] 救援异常（交还 coze）: {type(e).__name__}: {e}")
        return False

# 0.3.99 归一内核统一：标题归一 `_norm_title` 直接复用 lit_norm_core 单一真源
# （本模块原 `_norm_title` 与 lit_norm_core 的 ASCII 分支逐字节一致；meta-analysis
# 无 cn_ref_normalizer，CJK 升级在此自然降级为 ASCII，行为不变）。
# 注意：`_norm_doi` / `_canon_source` / `_SOURCE_CANON` 为 meta 域专属实现（不同 DOI 后缀
# 正则、不同来源宇宙 AVAILABLE_SOURCES），**故意保留本地版**，非漂移——改动需 meta 回归。
from lit_norm_core import _norm_title

# A2 检索式翻译关联 ct-base 权威 kw_localize（ct-base 规范 bilingual_retrieval.md）：
# 本模块不重复实现翻译，仅在首次需要时把「ct-base/scripts → ct-literature/scripts
# → 载荷 bundled/ct-literature/scripts」中首个可用者加入 sys.path 后复用。
# ⚠️ 2026-09-17 修复：原实现硬编码本机技能树路径，**发布沙箱里该路径不存在**，
#   import 必然失败 → 翻译静默降级（中文检索式原样送国际库），且 fully_translated
#   仍报 True（谎报）。现由 _kw_localize_scripts_dir() 逐级回落，见其实现。
_CT_BASE_SCRIPTS = os.path.expanduser("~/.workbuddy/skills/ct-base/scripts")

# ---- Block A 阶段 ID（SPEC §9，严格匹配 coze 端编排对齐） ----
# 用户裁定（2026-09-10）：A2 检索 与 A3 初筛 **合并为单节点 A2**（「文献集」）。
# 检索完成后**同节点内**立刻跑去重 + 规则初筛，只软停一次、只产出**一张**合并表
# （检索结果 + 裁决/理由/文献类型确认列）。A3 不再作为独立阶段出现在块序列里，
# 但常量保留：screening 相关函数与旧会话（含 A3 阶段）的兼容回读都要用它。
A1 = "A1.topic_selection"
A2 = "A2.literature_search"
# 用户裁定（2026-09-17）：A3 恢复为**独立节点 = PDF 全文下载**（从 A4 拆出）；
# A4（数据获取）自 2026-12-16 起为正式阶段编码（挂 review tab，见 form_schema）；
# 但 fullflow 自动抽取执行仍受 features.a4_extraction 控制并保持 False（走 tab 人工路径）。
# ⚠️ A3 有两代含义，务必区分：
#   A3_LEGACY = "A3.screening"     —— 旧「初筛」阶段（2026-09-10 已并入 A2）；
#                                     仅用于**旧会话兼容回读**，不得用于新编排。
#   A3        = "A3.pdf_download"  —— 新「PDF 全文下载」独立阶段。
A3_LEGACY = "A3.screening"  # 旧会话兼容专用（并入 A2 前的历史快照仍停在它上面）
A3 = "A3.pdf_download"      # PDF 全文下载（2026-09-17 从 A4 拆出的独立节点）
A4 = "A4.data_extraction"   # 数据获取（2026-12-16 起为正式阶段编码，挂 review tab；
                            # 本常量的 fullflow 自动抽取执行仍受 features.a4_extraction 闸门控制，
                            # 该闸门保持 False，执行走 review tab 人工路径，避免重复抽取）
BLOCK_A_SEQUENCE = [A1, A2, A3, A4]
BLOCK_A_TOTAL = len(BLOCK_A_SEQUENCE)


# ---------------------------------------------------------------------------
# 信封构造（本地「prompt → 合法入参」层；与 SPEC §2/§3 一致）
# ---------------------------------------------------------------------------
def build_block_a_env(topic, max_results=50, year_from=None,
                      pipeline_id=None, query_origin=None):
    """构造 Block A 初始 stage 信封（请求侧）。

    补齐 contract_version / schema / pipeline(block='A') / stage(A1) / stage_context。
    仅结构化必填校验，无领域判断。topic 经 params.topic 透传，下游 A2 复用。
    """
    env = {
        "contract_version": cc.CONTRACT_VERSION,
        "schema": cc.STAGE_SCHEMA_ID,
        "pipeline_id": pipeline_id or f"blkA-{uuid.uuid4().hex[:8]}",
        "pipeline": {"name": "block_a", "block": "A", "cfg": {}},
        "request_id": str(uuid.uuid4()),
        "task": "topic_selection",
        "params": {"topic": topic, "max": max_results},
        "stage": {
            "id": A1, "index": 0, "total": BLOCK_A_TOTAL,
            "intent": "run", "prev_stage_id": None,
        },
        "stage_context": {"human_decisions": [], "tool_card_outputs": [], "artifacts": []},
    }
    if year_from is not None:
        env["params"]["year_from"] = year_from
    if query_origin:
        env["query_origin"] = query_origin
    return env


# ---------------------------------------------------------------------------
# 阶段响应构造（与 parse_stage_response 输出同构，便于统一消费）
# ---------------------------------------------------------------------------
def _mk_stage(sid, index, status, stage_result, nha, tool_cards=None):
    nha = nha or {}
    return {
        "mode": "stage",
        "stage": {"id": sid, "index": index, "total": BLOCK_A_TOTAL, "status": status,
                  "prev_stage_id": BLOCK_A_SEQUENCE[index - 1] if index > 0 else None},
        "stage_result": stage_result,
        "next_human_action": nha,
        "tool_cards": tool_cards or [],
        "_gate_blocked": bool(
            nha.get("gate") in cc._REDLINE_GATES and nha.get("required")
        ),
    }


# ---------------------------------------------------------------------------
# A1 选题闸门（本地启发式兜底；coze 部署后由其接管双库评分 + PROSPERO 查重）
# ---------------------------------------------------------------------------
def _infer_picos(topic):
    """极简 PICOS 启发式：按常见分隔符/关键词切分，标注缺失维度。
    仅离线兜底用，精度有限，结果须人工确认。"""
    t = (topic or "").strip()
    parts = [p.strip() for p in t.replace("；", ";").replace("；", ";").split(";") if p.strip()]
    picos = {"P": None, "I": None, "C": None, "O": None, "S": None}
    for i, p in enumerate(parts[:4]):
        picos[list(picos.keys())[i]] = p
    # 关键词兜底：含「vs/对照/安慰剂」→ 推断 C
    if picos["C"] is None and any(k in t.lower() for k in ("vs", "对照", "placebo", "安慰剂")):
        picos["C"] = "（疑似含对照，待确认）"
    missing = [k for k, v in picos.items() if v is None]
    return picos, missing


def _try_coze_topic_assessment(topic, picos, missing, assess_draft, registry_probe, dedup_probe, prospero, rct_probe=None):
    """P1 结构：调用 coze topic_assessment 节点取临床价值判断 + 选题策展。

    默认关闭（META_TOPIC_COZE 未置 1）。待 coze 侧 topic_assessment 节点就绪（P2/P3）
    后将环境变量置 1 启用。复用 ct-meta 端点（已在 auto_approve_endpoints 白名单），
    不新增鉴权。任何异常/未授权/节点缺/返回缺字段 -> 返回 None，本地默认中值降级，
    绝不阻断选题流程。
    """
    if not os.environ.get("META_TOPIC_COZE"):
        return None
    try:
        cochrane_hits, pubmed_hits = topic_assess._extract_dedup_counts(dedup_probe)
        data = {
            "topic": topic,
            "picos": picos,
            "missing_picos": missing,
            "evidence": {
                "dedup": {"cochrane_hits": cochrane_hits, "pubmed_sr_ma_hits": pubmed_hits},
                # CT.gov 注册试验已从选题链路移除（用户裁定：只登记临床试验，与 Meta 选题无关）
                "prospero": {"status": (prospero or {}).get("status"),
                             "error": (prospero or {}).get("error")},
                # 已发表 RCT 计数（Europe PMC）——可纳入原始研究数的主要文献源。
                "rct": {"status": (rct_probe or {}).get("status"),
                        "total": (rct_probe or {}).get("total")},
            },
            "deterministic_scores": {
                "method": assess_draft.get("scores", {}).get("feasibility"),
                "data": assess_draft.get("scores", {}).get("data"),
                "novelty": assess_draft.get("scores", {}).get("novelty"),
            },
            "rules": {
                "cross_checks": assess_draft.get("cross_checks"),
                "compliance": assess_draft.get("compliance"),
            },
        }
        # ct-base §1.1：user_language 走共享 i18n 三级解析（显式 > 内容级 > 系统
        # locale），不再硬编码 zh——英文选题请求应得英文评估（2026-10-20，审计 P1-2）。
        res = cc.run_meta("topic_assessment", data=data, timeout=45,
                          query="%s %s" % (topic or "", picos or ""))
        if not isinstance(res, dict) or res.get("status") != "ok":
            return None
        clin = res.get("clinical") or {}
        if "score" not in clin:
            return None
        # 2026-11-20 审计修复：云端偶发返回 -1/9/"high" 等非法分数。原实现只检查
        # 键存在就当 override 注入，污染 total / verdict / direction。范围校验不过
        # 则丢弃整个 override，让后续 fallback（默认中值 / LLM 评估）接管。
        try:
            _score = int(clin.get("score"))
        except (TypeError, ValueError):
            return None
        if not 0 <= _score <= 5:
            return None
        out = {"clinical": {"score": _score, "rationale": clin.get("rationale")}}
        if isinstance(res.get("curation"), dict):
            out["curation"] = res["curation"]
        return out
    except Exception:  # noqa: BLE001 -- coze 不可达/未授权/节点缺 -> 降级
        return None


_lg = logging.getLogger("meta.landscape")


def _enrich_candidate_landscape(semantic, topic_en=None, picos=None, lang="zh"):
    """把 Coze 给的候选**语义**补成完整 candidate_landscape（2026-11-20）。

    职责边界：label/query/disposition 只来自云端 LLM；本函数只做两件事——
      1. 用 literature_probe 真跑 Cochrane + PubMed SR/MA 取命中数；
      2. 判定（verdict / broad_n）统一走 topic_assess.judge_gap()（云端单一真源）。
    不写任何自造分数/命中数；探针拿不到数则该字段留空（渲染层不显示）。

    2026-11-20 提速：候选之间、每候选的两路探针之间均并行（ThreadPoolExecutor）。
    串行时 3 候选 × 2 探针 ≈ 3×40s；并行后取最慢一路 ≈ 40s。probe() 的
    _PROBE_CACHE_LOCK 保证线程安全，judge_gap 为无共享状态的云端调用。
    """
    if not isinstance(semantic, list) or not semantic:
        return []
    from concurrent.futures import ThreadPoolExecutor

    def _one(c):
        if not isinstance(c, dict):
            return None
        query = str(c.get("query") or "").strip()
        if not query:
            return None
        # 2026-11-20 修复：云端 candidate.query 是成品布尔式（含 AND RCT 等），
        # 裸送 EPMC 全文检索命中被放大 25 倍（1599/84 vs 正常 63/7）。
        # 正解：转成干净 PICO 关键词串，走标准 _build_query（字段限定+MeSH+
        # review_type 过滤），与原题 gap 探针同口径，候选与原题才可比。
        pico_terms = _literature_probe.boolean_to_pico_terms(query)
        if not pico_terms:
            _lg.info("[landscape] skip: 无法从 query 提取 PICO 词 terms=%r", query[:60])
            return None

        # 2026-12-12（用户第 2 次反馈「候选方向表仍全 —」）：原实现把探针失败与
        # 云端判定失败一并 `except: return None` **静默吞掉**，且判定不可用就丢弃整个
        # 候选 → 上层回退语义候选 → 表格四列全「—」，服务器侧也无从诊断。
        # 现改为：① 逐步记录失败原因；② 判定不可用时**仍返回候选**并带上探针拿到的
        # 命中数（只给原始数字，不自造 verdict），让表格至少有数可看、可定位。
        co = pm = None
        gap = None
        _err = ""
        _t0 = time.time()
        try:
            # 两路探针彼此无依赖，并行
            with ThreadPoolExecutor(max_workers=2) as _ex:
                # 走统一源选择入口：META_PROBE_PRIMARY=ncbi 时与快检同源（NCBI），
                # 无果自动回退 EPMC。默认 auto 下行为与原先完全一致。
                f_co = _ex.submit(_literature_probe.probe_primary, pico_terms,
                                  layer="cochrane", max_results=1,
                                  topic_en=pico_terms, picos=picos, log=_lg)
                f_pm = _ex.submit(_literature_probe.probe_primary, pico_terms,
                                  layer="pubmed", review_type="meta-analysis",
                                  max_results=1, topic_en=pico_terms, picos=picos,
                                  log=_lg)
                co, pm = f_co.result(), f_pm.result()
            dedup_like = {"layers": {"cochrane": co, "pubmed_meta": pm}}
            gap = topic_assess.judge_gap(dedup_like, None, topic=query)
        except Exception as e:  # noqa: BLE001 - 单候选失败不阻断其它候选
            _err = "%s: %s" % (type(e).__name__, str(e)[:120])
            _lg.warning("[landscape] 候选处理失败（%.1fs）query=%r err=%s",
                        time.time() - _t0, query[:60], _err)

        _co_n = (co or {}).get("hit_count")
        _pm_n = (pm or {}).get("hit_count")
        _verdict = gap.get("verdict") if isinstance(gap, dict) else None
        _ok = isinstance(gap, dict) and _verdict not in (None, "unverified")

        if not _ok:
            # 判定不可用（云端失败 / unverified）：保留候选，仅给探针原始命中数。
            # 渲染层见到 verdict 为空即按「仅命中数」展示，不会当成判定结论。
            _lg.info("[landscape] 判定不可用，降级为原始命中数 query=%r co=%s pm=%s",
                     query[:50], _co_n, _pm_n)
            return {
                "label": str(c.get("label") or query)[:80],
                "broad_n": _pm_n,
                "narrow_pubmed": _pm_n,
                "ratio": None,
                "cochrane": _co_n,
                "verdict": None,
                "disposition": str(c.get("disposition") or "")[:80],
                "_degraded": True,
                "_probe_error": _err or ("versus=%s" % _verdict),
            }

        _n = gap.get("narrow") or {}
        _lg.info("[landscape] ok（%.1fs）query=%r verdict=%s broad=%s",
                 time.time() - _t0, query[:50], _verdict, gap.get("broad_n"))
        return {
            "label": str(c.get("label") or query)[:80],
            "broad_n": gap.get("broad_n"),
            "narrow_pubmed": _n.get("pubmed"),
            "ratio": gap.get("ratio_narrow_over_broad"),
            # 2026-11-20 修复：旧版取 gap["cochrane_hits"]（那是 Cochrane+PROSPERO
            # 折算的「精确下限总数」，常为 None），导致 Cochrane 列恒空。纯 Cochrane
            # 探针数在 gap["narrow"]["cochrane"]，取它（真实 0 也要显示，不空）。
            "cochrane": _n.get("cochrane"),
            "verdict": gap.get("verdict"),
            "disposition": str(c.get("disposition") or "")[:80],
        }

    cands = [c for c in semantic[:3] if isinstance(c, dict) and str(c.get("query") or "").strip()]
    out = []
    if cands:
        with ThreadPoolExecutor(max_workers=len(cands)) as _ex:
            for _r in _ex.map(_one, cands):
                if _r is not None:
                    out.append(_r)
        if out:
            _n_deg = sum(1 for r in out if r.get("_degraded"))
            _lg.info("[landscape] 汇总：%d 候选，其中 %d 个为降级（仅命中数）",
                     len(out), _n_deg)
    out.sort(key=lambda r: (r.get("broad_n") if isinstance(r.get("broad_n"), int) else 10**9))
    return out


def meta_type_hint_and_candidates(picos=None, gap_broad_n=None, rct_n=None,
                                  outcome=None, topic=None):
    """按 PICOS 与证据面推「原题 Meta 类型」+「需 LLM 逐一评判的候选类型」。

    2026-11-20 用户核查：Part Two 提示词此前完全没有 Meta 类型判断，只按 pairwise
    写分析，网络 Meta / IPD / 剂量反应 / umbrella 等优化方向从未进入 LLM 视野。
    本函数只做确定性的候选提示（不给结论），最终类型由云端 LLM 在全部候选里选择
    并说明排除理由。
    """
    p = {k: str(v or "") for k, v in (picos or {}).items() if k in ("P", "I", "C", "O", "S")}
    iv, ctrl = p.get("I", ""), p.get("C", "")
    txt = " ".join((p.get("O", ""), str(outcome or ""), str(topic or ""))).lower()
    arms = [x for x in _literature_probe._split_alternatives(iv) if x.strip()]
    # 2026-11-20 审计：I="SGLT2 inhibitors (dapagliflozin, empagliflozin, canagliflozin)"
    # 会被拆成「类目名 + 3 个单药」共 4 项；真正可比的单药是括号里的 3 个。
    # 有括号枚举时只数括号内成员，避免把「1 类药 + 3 个例子」记成 4 个独立干预臂。
    _m = re.search(r"\(([^)]*[,，][^)]*)\)", iv)
    if _m:
        _inner = [x.strip() for x in _m.group(1).replace("，", ",").split(",") if x.strip()]
        if len(_inner) >= 2:
            arms = _inner
    if len(arms) >= 3:
        hint = "pairwise 或 NMA（I 维度含 %d 个干预/单药，存在间接比较需求）" % len(arms)
    elif ctrl:
        hint = "pairwise（单一干预 vs 对照）"
    else:
        hint = "pairwise / 单臂率合并（未给出对照）"

    cands = []
    if len(arms) >= 3:
        cands.append("NMA 网络 Meta（间接比较、一致性检验 node-splitting / design-by-treatment、"
                     "排序 SUCRA/P-score、多臂研究处理）")
    cands.append("pairwise 二臂直接比较（保持 ≤2 干预臂约束）")
    if any(k in txt for k in ("剂量", "dose", "mg/", "mg ", "剂量反应")):
        cands.append("剂量-反应 Meta（以剂量梯度为自变量拟合趋势）")
    if not ctrl:
        cands.append("单臂率/患病率合并（无对照或对照不可得时使用）")
    if any(k in txt for k in ("诊断", "diagnos", "sensitivity", "specificity", "sroc")):
        cands.append("诊断准确性 Meta（SROC/HSROC、合并敏感度/特异度）")
    if any(k in txt for k in ("死亡", "生存", "mortality", "survival", "death",
                              "事件", "进展", "复发", "time-to-event")):
        cands.append("时间-事件/预后 Meta（HR；注意比例风险假设）")
    try:
        if rct_n is not None and int(rct_n) < 2:
            cands.append("定性/叙事综合（k<2，不得强行合并效应量）")
    except (TypeError, ValueError):
        pass
    try:
        if gap_broad_n is not None and int(gap_broad_n) >= 20:
            cands.append("Umbrella review / overview of reviews（同类 SR 已多，"
                         "改为对已有综述的再评价而非再做一次 pairwise）")
    except (TypeError, ValueError):
        pass
    cands += ["IPD-MA / 两阶段 Meta（需个体患者数据，可做个体水平亚组）",
              "多变量/多结局 Meta（相关结局联合建模，避免多重比较）",
              "Living review / 动态更新（证据快速累积时维持结论时效）"]
    return hint, cands


def _try_coze_reconstruction(assess, topic, outcome=None, lang="zh",
                             dedup_probe=None, rct_probe=None, picos=None):
    """调用云端 LLM 节点生成报告 Part Two 重构路径全部文字内容。

    2026-11-18 用户裁定：Part Two 改进方向等文字判断评估内容**全部上移**云端大模型，
    方向校验也在云端 prompt 内完成；本地不做模板改写、不做方向纠偏。

    2026-11-19（用户反馈 §6/§7 空泛）：额外透传证据面——原题 PICOS、可比题录、
    Cochrane/PROSPERO/RCT 计数。没有这些数字，模型只能写「已饱和、得分低」，
    写了也等于没写。

    开关：`META_TOPIC_RECONSTRUCTION=1`（默认关闭，未配置 Python 后端端点时不影响现有流程）。
    2026-11-26 起走 Python 后端 `ct-meta` 独立技能（方言 M）；端点/鉴权由
    `CT_PY_BACKEND_ENDPOINT` / `CT_PY_BEARER_TOKEN` 环境变量注入，代码不内嵌密钥。
    失败策略（用户裁定）：返回 None → 本地 `reconstruction` 不注入 → 报告整块不渲染 Part Two，
    **不降级本地模板**。
    """
    if not os.environ.get("META_TOPIC_RECONSTRUCTION"):
        return None
    # 2026-12-13：下方 picos_gap_hint 英译需要界面语言布尔；此前误用未定义的 _en，
    # 触发 NameError 被本函数 try 吞掉 → 整个 Part Two 云端重构在 EN 下静默失效。
    _en = str(lang or "zh").lower().startswith("en")
    try:
        scores = (assess or {}).get("scores") or {}
        anchors = (assess or {}).get("score_anchors") or {}
        # 2026-11-19 P0：方向判定收敛到唯一源 topic_assess.assess_direction()。
        # 此前此处用 clinical-first 的 dims + min()，与文档 data-first 优先级相反，
        # 且与 generate_topic_report._weakest_dimension 各算一遍（并列时给出相反方向）。
        # assess() 已把 direction 挂到顶层；缺失时（旧调用/手填输入）现场补算。
        _dir = (assess or {}).get("direction")
        if not isinstance(_dir, dict):
            _dir = topic_assess.assess_direction(scores)
        weak = _dir.get("weakest_dimension")
        direction = _dir.get("direction") or "other"

        # ---- 证据面：题录 + 各库计数（全部来自本次探针，不新增请求）----
        _gap = (assess or {}).get("gap") or {}
        _reviews = []
        _layers = ((dedup_probe or {}).get("layers") or {}) if isinstance(dedup_probe, dict) else {}
        for _ln in ("pubmed_meta", "cochrane", "pubmed", "ncbi_pubmed"):
            for _w in (((_layers.get(_ln) or {}).get("works")) or []):
                if isinstance(_w, dict) and _w.get("title"):
                    # 按词边界截断：硬切会切出「a meta-analysis of r」这种半截词，
                    # Part Two 的 ② 覆盖缺口 / 差异定位会照着抄进报告（2026-11-19 实测）
                    _t = " ".join(str(_w["title"]).split())
                    if len(_t) > 120:
                        _cut = _t[:120].rfind(" ")
                        _t = (_t[:_cut] if _cut > 72 else _t[:120]).rstrip(" ,;:.") + "…"
                    _reviews.append({"title": _t,
                                     "year": str(_w.get("year") or "")})
            if len(_reviews) >= 5:
                break
        _rct_n = _rct_b = None
        if isinstance(rct_probe, dict):
            _rct_n = rct_probe.get("total")
            _rct_b = rct_probe.get("total_broad")
        if _rct_n is None:
            # 探针结构不在手边时，从「约 N 项已发表 RCT」里回收（同一数字，不另算）
            import re as _re
            _m = _re.search(r"(\d+)\s*项", str((assess or {}).get("expected_studies") or ""))
            if _m:
                _rct_n = int(_m.group(1))

        data = {
            "topic": topic or "",
            "outcome": outcome or "",
            "scores": scores,
            "score_anchors": anchors,
            "gap_label": _gap.get("label") or "",
            "gap_broad_n": _gap.get("broad_n"),
            "weakest_dimension": weak or "",
            "direction": direction,
            # 2026-11-19：缺项压分时，把补 PICOS 的指令透传给 Part Two prompt
            # 2026-12-13 EN 界面：云端引擎返回的 hint 里维度名是中文标签，EN 下就地英译
            # （只替换维度名，不动引擎判定的英文句式与数值）。
            "picos_gap_hint": _localize_gap_hint(_dir.get("picos_gap_hint") or "", _en),
            "missing_picos": _dir.get("missing_picos") or [],
            # 2026-11-20 修复：assess() 的返回结构里**没有 picos 字段**（见
            # scoring_engine.assess 的 assessment dict），旧版从这里取值恒为 {}，
            # Part Two prompt 一直显示「（未提供）」。PICOS 必须由调用方（A1 已合并
            # picos_override 的本地值）显式传入。
            "picos": picos or {},
            "cochrane_n": _gap.get("cochrane_hits"),
            # 2026-11-20 审计修复：gap 的 PROSPERO 命中键是 `pros_pero_hits`（双 p），
            # 旧写 `prospero_hits` 恒为 None → prompt 的「PROSPERO 已注册方案」
            # 永远显示「未取到」，模型据此写过「未检索到」，是假证据。
            "prospero_n": _gap.get("pros_pero_hits"),
            "rct_narrow": _rct_n,
            "rct_broad": _rct_b,
            "existing_reviews": _reviews[:5],
        }
        # 2026-11-20：Meta 类型必须进入 LLM 评判范围（网络 Meta / IPD / 剂量反应 /
        # umbrella / 单臂率 / 诊断 / 预后 / 多结局 / living / 定性综合）。
        # 这里只给确定性的「原题类型 + 候选清单」，选型与排除理由由云端的 meta_type 字段输出。
        _mt_hint, _mt_cands = meta_type_hint_and_candidates(
            picos=picos or {}, gap_broad_n=_gap.get("broad_n"),
            rct_n=_rct_n, outcome=outcome, topic=topic)
        data["meta_type_hint"] = _mt_hint
        data["meta_type_candidates"] = _mt_cands
        # 2026-11-20 修复：prompt 里的「系统给出的增量切口」此前没有任何调用方赋值，
        # 恒定为空 → 模型只能凭空想增量。用与 §5 相同的三类切口（人群/结局/设计），
        # 由已确认的 PICOS 拼出，供模型采纳或反驳（不得编造文献）。
        _pa = data["picos"]
        _inc = []
        if str(_pa.get("P") or "").strip():
            _inc.append("人群：在「%s」内找已有综述未单列的亚组"
                        % str(_pa["P"]).strip())
        if str(_pa.get("O") or "").strip():
            _inc.append("结局：在「%s」之外补入已有综述未合并的结局"
                        % str(_pa["O"]).strip())
        if str(_pa.get("I") or "").strip():
            _inc.append("设计/干预：限定更严格的设计或特定剂量/给药方案（%s）"
                        % str(_pa["I"]).strip())
        if str(_pa.get("S") or "").strip():
            _inc.append("设计：以「%s」为基线，核对是否有更合适的研究设计"
                        % str(_pa["S"]).strip())
        data["increment_angles"] = _inc
        # 2026-11-26：改为调用 Python 后端 ct-meta（独立技能，方言 M）。
        # 原 R 后端 skill=meta / task=topic_reconstruction 的 doubao 节点已清除，
        # R 引擎只做数值计算，不再承载 LLM 文字判断。
        res = cc.run_meta_llm(
            "topic_reconstruction", data=data,
            params={"user_language": lang}, timeout=60,
            query_origin=None,  # 客户端自动生成，保证归因非空
        )
        if not isinstance(res, dict):
            return None
        # ct-meta 直接返回算子结果 dict（reconstruction/engine/direction/error），
        # 不再是 R 侧 result JSON 字符串封装。
        rec = res.get("reconstruction")
        return rec if isinstance(rec, dict) else None
    except Exception:  # noqa: BLE001 -- 云端不可用 → 不注入 → 整块不渲染
        return None


_CLINICAL_CACHE_TTL = 30 * 24 * 3600   # 30 天：超期条目视为未命中，重新评估
_CLINICAL_CACHE_MAX = 500              # 条目上限：写入时按 ts 淘汰最旧条目


def _clinical_cache_key(topic, picos=None, scores=None, topic_en=None, model_id=None, lang="zh"):
    """临床价值评估磁盘缓存 key（2026-11-20 审计修复；2026-12-10 加固；2026-12-13 i18n）。

    2026-12-10：原 key 不含英文检索口径与模型来源——只改英文题名、或系统默认模型
    切换后仍会复用旧 rationale。现纳入 topic_en 与 model_id，并升版本前缀 ck-v3
    使历史缓存自然失效（宁可多评一次，不可套错口径）。同时取消无 picos 场景的
    legacy fallback：旧 key 同样缺口径/模型维度，命中即错。

    2026-12-13：key 纳入界面语言 lang，并升 ck-v4——否则英文界面会命中此前中文
    界面写入的缓存，拿到中文 rationale（用户实测反馈）。中英两份依据按语言隔离。

    Returns: (key, [])。不再提供 fallback_keys，调用方保持原契约即可。
    """
    _topic = "%s" % (topic,)
    _en = str(topic_en or "").strip().lower()
    _model = str(model_id or "default").strip().lower()
    _nonempty = {}
    for _k, _v in (picos or {}).items():
        _s = str(_v or "").strip()
        if _s:
            _nonempty[str(_k)] = _s
    _scores = scores or {}
    _fp = json.dumps({
        "method": _scores.get("feasibility"),
        "data": _scores.get("data"),
        "novelty": _scores.get("novelty"),
    }, sort_keys=True, ensure_ascii=False, default=str)
    _lang = "en" if str(lang or "zh").lower().startswith("en") else "zh"
    _key = hashlib.sha1(("ck-v4|%s|%s|%s|%s|%s|%s" % (
        _topic, _en, json.dumps(_nonempty, sort_keys=True, ensure_ascii=False),
        _fp, _model, _lang
    )).encode("utf-8")).hexdigest()
    return _key, []


def _clinical_prompt(topic, picos, missing, draft, lang="zh"):
    """临床价值评估提示词的唯一来源（2026-12-10 技能端外化）。

    返回 (system_prompt, user_json)。

    http 模式（工作台 / 技能端未外化时）由 `_llm_clinical_fallback` 发出去；
    agent 模式（技能端外化）把同一份内容交给宿主模型执行。**必须同源**：
    提示词一旦分叉，同一选题在技能端与工作台会得到不同的临床分，进而污染
    六维总分与方向判定（2026-11-20 曾因两侧链路不同实测 clinical 3 vs 2）。

    2026-12-13（用户反馈「英文界面 rationale 仍是中文」）：rationale 语言随
    lang 走——英文界面要求一句英文依据。分数判定规则不变，只改依据的产出语言。
    """
    sc = (draft or {}).get("scores") or {}
    _en = str(lang or "zh").lower().startswith("en")
    _role = ("You are an expert in clinical trial methodology and clinical-value assessment. "
             "For the given systematic review / meta-analysis topic, assess the **clinical value** "
             "dimension (0–5: does it address a real clinical decision need — drug, dose, population, "
             "outcome affecting practice; is it already well answered). "
             "Weigh the topic, PICOS, and the deterministic score evidence. ") if _en else (
        "你是临床试验方法学与临床价值评估专家。对给定的系统综述/Meta 分析选题，"
        "评估其**临床价值**维度（0-5 分：是否回应真实临床决策需求——药物、剂量、"
        "人群、结局是否影响实践；是否已被充分回答）。"
        "综合提供的选题、PICOS 与确定性评分佐证信息。")
    _fmt = ('Output one JSON object only: {"score": <integer 0-5>, '
            '"rationale": "<one-sentence rationale in English, under 80 words>"}'
            ) if _en else (
        '只输出一个 JSON 对象：{"score": <0-5 整数>, "rationale": "<一句话中文依据，不超过80字>"}')
    sys_prompt = _role + _fmt + "，不要解释、不要代码围栏。" if not _en else (
        _role + _fmt + " Do not explain; no code fences.")
    user = json.dumps({
        "topic": topic, "picos": picos, "missing_picos": missing,
        "deterministic_scores": {"method": sc.get("feasibility"),
                                 "data": sc.get("data"),
                                 "novelty": sc.get("novelty")},
    }, ensure_ascii=False)
    return sys_prompt, user


def _llm_clinical_fallback(topic, picos, missing, draft, llm_config=None, topic_en=None, lang="zh"):
    """临床价值维度的后台大模型评估（ct-base §12；2026-09-25 用户指令）。

    2026-12-09：ct-base §29.13「配置即生效」——用户在系统选项填齐 base_url /
    api_key / model 后，临床价值评分**直接调用该模型**（支持 OpenAI 兼容与
    Anthropic 双格式），不再只走固定端点梯队。用户模型不可用时仍按原梯队降级。

    磁盘缓存 key 见 _clinical_cache_key：topic + 英文检索口径 + 非空 picos + 评分指纹 + 模型来源。
    用户模型与系统默认模型的缓存互相隔离；30 天 TTL、500 条上限。
    返回值带 cache_hit 标记供前端区分「复用评分」与「本次新评估」。
    """
    import time as _time
    try:
        import topic_translate as _tt
        try:
            import user_llm as _ul
            _uc = _ul.user_override_config(llm_config)
        except Exception:  # noqa: BLE001
            _ul, _uc = None, None
        sc = draft.get("scores") or {}
        # 2026-12-10：模型来源并入 key（用户模型=base_url|model，系统默认=v2-default），
        # 不再靠事后加后缀；英文检索口径也进 key，改题名不再复用旧 rationale。
        _model_id = ("%s|%s" % (_uc.get("base_url"), _uc.get("model"))) if _uc else "v2-default"
        key, fallback_keys = _clinical_cache_key(topic, picos, sc,
                                                  topic_en=topic_en, model_id=_model_id,
                                                  lang=lang)
        cache_p = os.path.join(_tt._local_dir(), "clinical_cache.json")
        try:
            with open(cache_p, "r", encoding="utf-8") as f:
                cache = json.load(f)
            if not isinstance(cache, dict):
                cache = {}
        except Exception:
            cache = {}
        # 2026-12-10：TTL + 容量上限。旧条目（无 ts / 超 30 天）一律视为未命中，
        # 宁可多评一次，也不拿过期证据状态的结论套当前选题。
        def _fresh(_h):
            if not (isinstance(_h, dict) and isinstance(_h.get("score"), int)):
                return False
            try:
                return int(_h.get("ts") or 0) > _time.time() - _CLINICAL_CACHE_TTL
            except (TypeError, ValueError):
                return False

        hit = cache.get(key) if _fresh(cache.get(key)) else None
        for _fk in fallback_keys:   # 当前 _clinical_cache_key 不返回 fallback，保留扩展位
            if hit is None and _fresh(cache.get(_fk)):
                hit = cache.get(_fk)
        if hit is not None:
            return {"score": hit["score"], "rationale": hit.get("rationale") or None,
                    "cache_hit": True}
        # 2026-12-10：提示词改由 _clinical_prompt() 单一提供，技能端 agent 模式
        # 复用同一份内容（外化只换执行者，不换提示词，避免两侧评分分叉）。
        sys_prompt, user = _clinical_prompt(topic, picos, missing, draft, lang=lang)

        def _accept(raw, model):
            got = _tt._loads_json_obj(raw)
            try:
                score = int(got.get("score"))
            except (TypeError, ValueError):
                return None
            if not 0 <= score <= 5:
                return None
            rationale = str(got.get("rationale") or "").strip()[:200] or None
            cache[key] = {"score": score, "rationale": rationale,
                          "model": model, "ts": int(_time.time())}
            # 淘汰过期条目 + 超限时按 ts 丢最旧的，避免缓存文件无限增长。
            for _k in [k for k in list(cache) if not _fresh(cache.get(k))]:
                cache.pop(_k, None)
            while len(cache) > _CLINICAL_CACHE_MAX:
                _oldest = min(cache, key=lambda k: int(cache[k].get("ts") or 0))
                cache.pop(_oldest, None)
            try:
                os.makedirs(os.path.dirname(cache_p), exist_ok=True)
                with open(cache_p, "w", encoding="utf-8") as f:
                    json.dump(cache, f, ensure_ascii=False)
            except Exception:
                pass  # 缓存写失败不阻断
            return {"score": score, "rationale": rationale, "cache_hit": False}

        # ① 统一入口（2026-12-09 家族 V2 收口）：用户配置优先直连；未配置走 V2 网关
        try:
            import v2_llm_client as _v2
            reply = _v2.chat([
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": user},
            ], llm_config=llm_config, timeout=35)
            if reply.get("ok") and reply.get("content"):
                got = _accept(reply["content"], reply.get("model") or _v2.endpoint())
                if got:
                    return got
        except Exception:  # noqa: BLE001 - V2 不可用 → 走本地候选兜底
            pass
        # ② 本地候选兜底（离线调试 / V2 不可达）
        for base, k, model in _tt._candidates():
            try:
                raw = _tt._call(base, k, model, user, timeout=35,
                                system=sys_prompt, raw=True)
            except Exception:  # noqa: BLE001 - 逐候选降级
                continue
            got = _accept(raw, model)
            if got:
                return got
        return None
    except Exception:  # noqa: BLE001 - 兜底评估失败维持中值
        return None


def agent_picos_en_task(picos):
    """agent 模式：PICOS 翻译待办（返回 (fingerprint, task|None)）。

    task 为 None 表示宿主 Agent 已回填且校验通过，无需再做。

    单独抽出来的理由：翻译是整条链的第一步（探针与评分都以英文口径为前提），
    入口脚本必须在**联网跑探针之前**就能判断缺不缺件。若等到 a1_topic_selection
    内部才发现，会白跑一轮 PubMed/Europe PMC 探针，而这些请求对同一主题完全
    可以避免。
    """
    from llm_prefill import (fingerprint as _fp, read_result as _rd,
                             make_task as _mk)
    fp = _fp("picos_en", picos)
    if _rd("picos_en", fp) is not None:
        return fp, None
    from topic_translate import picos_translate_prompt as _ptp
    task = _mk(
        "picos_en",
        system=_ptp(),
        user=json.dumps({k: v for k, v in (picos or {}).items()
                         if isinstance(v, str) and v.strip()}, ensure_ascii=False),
        schema={"P": "英文", "I": "英文", "C": "英文", "O": "英文", "S": "英文"},
        note=("只返回有值的维度；已是英文的原样返回；不得含中日韩字符；"
              "保留数字/单位/药名/缩写（RCT、OR、SMD、I² 等）；不要解释、不要代码围栏"),
    )
    return fp, task


# 2026-12-13：EN 模式下云端评分引擎返回的 picos_gap_hint 里维度名是中文标签，
# 只替换维度名/固定短语，不动引擎判定的句式、缩写与数值（fail-safe：未知串原样保留）。
_GAP_HINT_EN = {
    "干预(I)": "Intervention (I)", "对照(C)": "Comparator (C)",
    "结局(O)": "Outcome (O)", "研究设计(S)": "Study design (S)",
    "人群(P)": "Population (P)", "干预": "Intervention", "对照": "Comparator",
    "结局": "Outcome", "研究设计": "Study design", "人群": "Population",
    "、": ", ",  # 中文顿号 → 英文逗号（仅在此 hint 内替换，不碰用户文本）
    "维缺失，须显式补出": " missing; specify explicitly",
    "缺失维度": "missing dimensions", "须显式补出": "specify explicitly",
}


def _localize_gap_hint(text, en):
    """EN 下英译 gap hint 里的中文维度名；ZH 或未命中原样返回。"""
    if not en or not text or not isinstance(text, str):
        return text
    out = text
    for zh, en_v in _GAP_HINT_EN.items():
        if zh in out:
            out = out.replace(zh, en_v)
    return out


def a1_topic_selection(topic, registry_probe=None, dedup_probe=None, run_local_assessment=True, topic_en=None, picos_override=None, lang="zh", rct_probe=None, picos_cleared=None, gate_decision=None, llm_config=None, llm_mode="http"):
    """选题评估主链。

    llm_mode（2026-12-10 技能端外化）：
      "http"（默认）—— 脚本自己发 LLM 请求。**工作台恒用此值**，行为与本参数
                       引入前逐字节一致，不引入任何新文件依赖。
      "agent"       —— 技能端（发布包）用。翻译与临床价值两处不调模型，改读
                       宿主 Agent 回填的结果文件（见 adapters/llm_prefill.py）；
                       缺件时抛 LLMNeedRequired，由入口输出待办清单并以 exit 3
                       结束，Agent 完成后重跑即可。

    六维评分**不在**外化范围：判定规则是核心 IP（.clawhubignore 排除
    adapters/coze/），本地 fail-closed 转发云端，两种模式一致。
    """
    # 2026-11-20 上下文提示词交互审计：对话态确认门的 ready 断言需要落点。
    # 工作台不传 gate_decision（已有 A1 人工确认面板），保持原行为；
    # 对话态传 picos_confirm_gate 的决策载荷后，未确认即在此处硬停。
    if gate_decision is not None:
        if not isinstance(gate_decision, dict) or not gate_decision.get("ready"):
            raise RuntimeError("PICOS 未确认：禁止跑探针或生成报告（gate_decision.ready=False）")
    # 2026-12-10（ct-base §23.8.7 R16.10）：用户显式配置了自己的大模型 → 按 §29.13
    # 「配置即生效」优先直连，**不再外化**。外化的收益是「宿主模型顺手做掉、少一次
    # 出站」；用户指定模型时出站目标已是他自己的端点，既非泄密、也无需代劳。
    # 判定放在函数入口一次算完，避免两个分支各判一次出现不一致。
    try:
        import user_llm as _ul_mode
        _user_llm_valid = _ul_mode.is_valid(llm_config)
    except Exception:  # noqa: BLE001 - 模块缺失/异常一律按「未配置」处理
        _user_llm_valid = False
    _agent_active = (llm_mode == "agent" and not _user_llm_valid)
    _en = str(lang or "zh").lower().startswith("en")
    # 2026-12-13：_en 在下方 PROSPERO 循环里被复用为「维度英译字符串」，会污染
    # 函数尾部的界面语言判断（nha.prompt）。此处固化一份界面语言布尔专供尾段使用。
    _en_ui = _en

    def _tr(zh, en):
        return en if _en else zh
    picos, missing = _infer_picos(topic)
    # 2026-10-25：人工确认的 PICOS 覆盖启发式推断（工作台「PICOS 推断」面板可编辑后回传）。
    # 只接受非空字符串；未提供/空白的维度保留推断值，缺失维度按合并结果重算。
    # 这解决「界面提示须人工补全、却没有入口」——补全后的值真正进入六维评分与 A2 检索主题。
    if isinstance(picos_override, dict):
        for _k in ("P", "I", "C", "O", "S"):
            _v = picos_override.get(_k)
            if isinstance(_v, str):
                _v = _v.strip()
                if _v and _v not in ("（待填）", "(to fill)", "(to be filled)"):
                    picos[_k] = _v
    # 2026-11-03：用户在工作台结果区显式清空的维度 → 强制置空，不被启发式推断还原。
    # 此前只覆盖「提供的非空维度」，未提供的维度保留 _infer_picos 的推断值；
    # 加上前端 seed 预填值污染（见 app.js topicHelp），用户删掉的维度会被还原，
    # 表现为「删除无效、检索自动回到删除前的状态」（用户反馈实测）。
    # ⚠️ 独立于 picos_override 判断：用户清空**所有**维度时前端不传 picos（非 dict），
    #    若放在 if 块内删除会被整体跳过（2026-11-03 边界修复）。
    for _k in (picos_cleared or []):
        if _k in picos:
            picos[_k] = None
    if isinstance(picos_override, dict) or picos_cleared:
        missing = [k for k, v in picos.items() if not v]
    # 范围预警：过短/过长或缺失维度过多 → 提示收窄
    # 2026-12-13：EN 界面固定文案双语化（用函数入口已有的 _tr），避免快评结果残留中文。
    scope_warning = None
    if len(topic or "") < 6:
        scope_warning = _tr("选题过短，可能检索噪声过大，建议补充 P/I/C/O 维度。",
                            "Topic is too short and may yield noisy search results; "
                            "please specify the P/I/C/O dimensions.")
    elif missing and len(missing) >= 3:
        scope_warning = (
            "PICOS 缺失维度过多（%s），建议先明确研究问题。" % ', '.join(missing)
        ) if not _en else (
            "Too many missing PICOS dimensions (%s); clarify the research question first."
            % ', '.join(missing)
        )
    report = {
        "topic": topic,
        "picos": picos,
        # 2026-11-03：PICOS 英文检索口径（结果区面板「中文原文 + 英文」双语显示）。
        # 用户反馈：填中文 PICOS 点「确认并重新评估」后，结果区只显示中文、无英文翻译。
        "picos_en": {},
        "missing_dimensions": missing,
        "scope_warning": scope_warning,
        "coze_ready": False,
        "note": _tr(
            "本地启发式兜底；双库（Cochrane/PubMed）探针评分与 PROSPERO 查重需 coze 或 ct-registry 支持。",
            "Local heuristic fallback; dual-database (Cochrane/PubMed) probe scoring and "
            "PROSPERO deduplication require Coze or ct-registry."),
        # 新增：选题可行性评估（拥挤度 / 证据量 / 方向稀缺度）
        "feasibility": {"crowding": "unknown", "expected_studies": None, "risk_alert": None},
        # 2026-11-03：临床价值 LLM 评估的缓存命中标记（True=复用缓存秒回，False=本次新评估，
        # None=未走 LLM 评估）。前端据此区分「秒回」与「首次评估约 1–2 分钟」。
        "clinical_cache_hit": None,
    }
    # 2026-11-20 审计修复：把 PICOS 英文翻译提前。PROSPERO 是英文注册库，
    # prospero_probe.probe 会跳过非 ASCII 的 I/C 值——此前传原始中文 picos
    # 导致中文 I/C 完全失效。先翻译一次（磁盘缓存，重复调用不额外花钱），
    # 结果同时供 report.picos_en 回显与 PROSPERO 检索式使用。
    if _agent_active:
        # 2026-12-10 技能端外化：翻译改由宿主 Agent 完成，脚本不发任何请求。
        # 翻译在探针之前（PROSPERO 只认英文 I/C），缺件必须立刻停——若带着中文
        # PICOS 继续跑，探针计数会偏低，缺口判定被误读成「没人做过」。
        from llm_prefill import read_result as _lread, LLMNeedRequired as _LNeed
        _pfp, _ptask = agent_picos_en_task(picos)
        if _ptask is not None:
            raise _LNeed([_ptask], _pfp)
        report["picos_en"] = _lread("picos_en", _pfp) or {}
        report["llm_engine_picos_en"] = "agent"
    else:
        try:
            from topic_translate import translate_picos as _translate_picos
            report["picos_en"] = _translate_picos(picos)
        except Exception as _pte:  # noqa: BLE001 - 翻译不可用 → 回落中文，PROSPERO 优雅降级
            report["picos_en"] = {}
    _picos_for_prospero = dict(picos or {})
    for _k in ("I", "C"):
        _en = (report.get("picos_en") or {}).get(_k)
        if isinstance(_en, str) and _en.strip():
            _picos_for_prospero[_k] = _en
    # 2026-11-18：CT.gov 注册试验探针已从选题链路移除——它只登记临床试验，
    # 与「可纳入 Meta 的原始研究可得性」不是一回事（用户明确要求报告不再出现）。
    # 参数 registry_probe 保留仅为兼容旧调用，不再触发任何检索。
    registry_probe = None
    # 2026-09-24：PROSPERO 自动检索探针（真实尝试 + 优雅降级，上游故障时标 unavailable）
    # 2026-09-25：优先用英文检索词（PROSPERO 是英文注册库，中文 topic 检索≈0 命中）
    try:
        # 2026-11-03：传入 picos（含用户确认的 I/C），使 PROSPERO 检索数量随 PICOS 变化。
        # 2026-11-20：改传英文 PICOS（_picos_for_prospero）——prospero_probe 只认英文
        # I/C，原始中文值会被其 _clean_words 直接丢弃，中文 I/C 完全失效。
        # ⚠️ 此处的 _prospero 会作为 prospero= 传给 topic_assess.assess，故 assess 内
        #    的 probe 兜底分支不会执行——PICOS 参数必须加在这里（2026-11-03 实测修复）。
        _prospero = _prospero_probe.probe(topic_en or topic, picos=_picos_for_prospero,
                                          lang=lang)
    except Exception as _pe:  # noqa: BLE001
        _prospero = {"status": "unavailable", "hit_count": None, "sample": [],
                     "error": (("PROSPERO probe failed: %s" % _pe) if _en
                               else ("PROSPERO 探针失败: %s" % _pe)),
                     "manual_url": None, "note": ""}
    # 2026-10-30：rct_probe 为 None 时本地直连 Europe PMC 取已发表 RCT 数
    # 2026-11-19：必须传 picos——窄口径按 PICOS 的 P AND I 生成检索式，否则
    # 只吃题名裸串，同一题目会因英文写得长短而命中 22/42/104 跳变。
    if rct_probe is None:
        try:
            rct_probe = _literature_probe.rct_probe(
                topic_en or topic, picos=picos)
        except Exception as _re:  # noqa: BLE001
            rct_probe = {"status": "error", "total": None, "note": "本地 rct 探针失败: %s" % _re}
    # 2026-10-30：统一「可纳入原始研究数」代理——已发表 RCT 文献数优先，交叉
    # ClinicalTrials.gov 注册数；两者都不可用则 unknown。注册数仅作辅助展示。
    _rt = (rct_probe or {}).get("total")
    try:
        _rt = int(_rt) if _rt is not None else None
    except (TypeError, ValueError):
        _rt = None
    # 2026-11-18：CT.gov 注册数已从选题链路移除，primary_total 只用文献源
    # （已发表 RCT 数；无 RCT 时为 None，由 assess 内部按 SR/PubMed 文献派生）。
    if _rt is not None:
        primary_total, primary_src = _rt, _tr("已发表 RCT", "published RCT")
    else:
        primary_total, primary_src = None, None
    if registry_probe:
        report["registry_probe"] = registry_probe
    # 拥挤度/风险预警改用 primary_total（已发表 RCT 优先）
    try:
        _co_n, _pm_n = topic_assess._extract_dedup_counts(dedup_probe)
    except Exception:  # noqa: BLE001
        _co_n, _pm_n = None, None
    # 2026-11-19 方案 B：拥挤度/风险预警判定（含 0/5/20/200 阈值）已上移云端评分
    # 节点（scoring_engine._feasibility_panel），随 adapters/coze/ 被发布排除。
    # 本地不再保留任何阈值——只在 assess() 返回后读取 feasibility_panel 展示。
    _co_n = _pm_n = None  # 保留变量以兼容下方潜在引用（判定逻辑已云化）

    # 2026-09-24：本地确定性选题评分（6 维 + R1-R7 + PRISMA/AMSTAR-2 预检 + real-gap）
    if run_local_assessment:
        try:
            _assess = topic_assess.assess(
                topic=topic, picos=picos, missing=missing,
                dedup=dedup_probe, registry=registry_probe, prospero=_prospero,
                rct=rct_probe, topic_en=topic_en, lang=lang,
            )
            # 2026-11-19 方案 B：拥挤度/风险预警从云端 feasibility_panel 读取（本地无阈值）
            _panel = (_assess or {}).get("feasibility_panel") or {}
            if _panel:
                report["feasibility"].update({
                    "crowding": _panel.get("crowding", "unknown"),
                    "expected_studies": _panel.get("expected_studies"),
                    "risk_alert": _panel.get("risk_alert"),
                })
                if _panel.get("scope_warning"):
                    report["scope_warning"] = (
                        report.get("scope_warning") or "") + _panel["scope_warning"]
            # 2026-09-24：coze 临床价值判断 + 选题策展（P1 结构就位，默认关；
            # META_TOPIC_COZE=1 且 coze 节点就绪后启用；失败自动降级默认中值）
            _coze = _try_coze_topic_assessment(
                topic, picos, missing, _assess, registry_probe, dedup_probe, _prospero,
                rct_probe=rct_probe)
            # 2026-09-25：coze 不可用时，走后台大模型（LongCat-2.5 等）评估临床价值，
            # 不再静默取默认中值。任何失败仍回退中值（_llm_clinical_fallback 返回 None）。
            _clinical = None
            _curation = None
            if _coze:
                _clinical = _coze.get("clinical")
                _curation = _coze.get("curation")
            # 2026-11-20：云端 topic_scoring 已上移临床 LLM 判断（coze v149，engine=cloud+llm），
            # assess 返回的 evidence_tags.clinical="llm" 即表示云端已用 LLM 判过分。
            # 此时**跳过本地 _llm_clinical_fallback**，避免二次覆盖云端结果（双重 LLM 调用
            # 且本地分会盖掉云端分，导致 v149 白部署）。旧云端仍标 "judgment"，保持原覆盖行为。
            _cloud_clinical = ((_assess or {}).get("evidence_tags") or {}).get("clinical") == "llm"
            # 2026-12-09 §29.13.2：系统选项里填齐用户大模型 → 用户模型优先于云端默认 LLM，
            # 用户端点不可用才回落到云端已评的分；未配置则完全保持原行为。
            _user_llm_on = bool(llm_config and llm_config.get("base_url")
                                and llm_config.get("api_key") and llm_config.get("model"))
            # 2026-12-10 技能端外化：临床价值分改由宿主 Agent 给出。
            # 云端 topic_scoring 已自带 LLM 临床判断时（evidence_tags.clinical=="llm"）
            # 直接沿用云端结果，不再多问 Agent 一次——同一维度两套口径会互相覆盖。
            if _agent_active and not _cloud_clinical and not _clinical:
                from llm_prefill import (fingerprint as _cfp, read_result as _cread,
                                         make_task as _cmk, LLMNeedRequired as _CNeed)
                _cf = _cfp("clinical", topic, picos, missing,
                           (_assess or {}).get("scores"))
                _cl = _cread("clinical", _cf, required_keys=("score",))
                _cscore = None
                if _cl is not None:
                    try:
                        _cscore = int(_cl.get("score"))
                    except (TypeError, ValueError):
                        _cscore = None
                    if _cscore is not None and not 0 <= _cscore <= 5:
                        _cscore = None       # 越界分数不可信，当作没给
                if _cscore is None:
                    _csys, _cuser = _clinical_prompt(topic, picos, missing, _assess, lang=lang)
                    # 已存在但非法 → 只降级不重抛，否则 Agent 写错一次就死循环。
                    if _cl is None:
                        raise _CNeed([_cmk(
                            "clinical",
                            system=_csys,
                            user=_cuser,
                            schema={"score": "0-5 整数",
                                    "rationale": "一句话依据，不超过 80 字"},
                            note=("score 必须是 0-5 的整数；rationale 必填；"
                                  "不要解释、不要代码围栏"),
                        )], _cf)
                    report["clinical_engine"] = "agent-invalid"
                    report["clinical_note"] = "Agent 回填的临床分越界或非整数，已忽略"
                else:
                    _clinical = {"score": _cscore,
                                 "rationale": (str(_cl.get("rationale") or "").strip()
                                               or None)}
                    report["clinical_engine"] = "agent"
                    report["clinical_model"] = "host-agent"
            if _user_llm_on or not _cloud_clinical:
                if not _clinical:
                    _clinical = _llm_clinical_fallback(topic, picos, missing, _assess,
                                                       llm_config=llm_config,
                                                       topic_en=topic_en, lang=lang)
                    if _clinical:
                        report["clinical_cache_hit"] = _clinical.get("cache_hit")
            elif _cloud_clinical:
                report["clinical_engine"] = "cloud+llm"   # 溯源：临床分来自云端 LLM
            if _clinical and (_user_llm_on or not _cloud_clinical):
                _assess = topic_assess.assess(
                    topic=topic, picos=picos, missing=missing,
                    dedup=dedup_probe, registry=registry_probe, prospero=_prospero,
                    clinical_override=_clinical, curation=_curation, lang=lang,
                    rct=rct_probe, topic_en=topic_en,
                )
                if _user_llm_on and _clinical:
                    report["clinical_engine"] = "user-llm"
                    report["clinical_model"] = llm_config.get("model")
            # 2026-11-18：Part Two 重构路径**全部上移云端大模型**（方向校验在云上完成）。
            # 云端不可用/未启用 → 不注入 → 渲染层整块不渲染 Part Two（不降级本地模板）。
            # 2026-11-20 修复：outcome 此前恒为 None → prompt 永远写「原题主要结局（未指定）」，
            # 与 §12 表格「第一个 O 作主要结局」矛盾；picos 此前来自 assess()（不存在该键）
            # → 恒为空。两者都改为从 A1 已确认的本地 picos 传入。
            _primary_o = ""
            _o_raw = str((picos or {}).get("O") or "").strip()
            if _o_raw:
                _parts = [x.strip() for x in _literature_probe._split_alternatives(_o_raw) if x.strip()]
                _primary_o = _parts[0] if _parts else _o_raw
            _recon = _try_coze_reconstruction(
                _assess, topic, outcome=_primary_o, lang=lang,
                dedup_probe=dedup_probe, rct_probe=rct_probe, picos=picos)
            if _recon:
                _assess["reconstruction"] = _recon
                report["reconstruction_engine"] = "llm_cloud"
                # 2026-11-20：§5 候选方向全景——语义（label/query/disposition）由
                # Coze 重构节点给；命中数由**真实探针**取，缺口判定统一走云端
                # judge_gap()（单一真源）。本地只编排，不算分、不自己判缺口。
                # 云端未部署 v18（无该字段）时整块跳过，不回退、不臆造。
                try:
                    _cl = _enrich_candidate_landscape(
                        _recon.get("candidate_landscape"), topic_en=topic_en,
                        picos=picos, lang=lang)
                    if _cl:
                        _assess["candidate_landscape"] = _cl
                except Exception as _ce:  # noqa: BLE001 - 探针失败不阻断报告
                    report["candidate_landscape_error"] = str(_ce)[:200]
            report["topic_analysis"] = _assess
        except Exception as _ae:  # noqa: BLE001
            # 2026-12-10：agent 模式的「缺件待办」不是错误，必须穿透到入口，
            # 否则会被这里当成评分失败、包装成 topic_analysis.error，Agent 永远
            # 看不到待办清单（实测表现：exit 1 + 「评分失败：need_llm: clinical」）。
            # 注意这段在 **http 模式**同样会执行（任何评分异常都走这里），所以
            # import 必须容错：模块缺失时不能让 ImportError 盖掉真正的评分错误。
            try:
                from llm_prefill import LLMNeedRequired as _NeedPass
            except ImportError:
                _NeedPass = None
            if _NeedPass is not None and isinstance(_ae, _NeedPass):
                raise
            report["topic_analysis"] = {"error": f"评分服务不可用: {_ae}"}

    # 供工作台 A1 面板「PICOS 报告」文本框预填（editable_payload.report 的源）
    # —— 对齐 EDITABLE_KEYS["A1.topic_selection"]=["report"]，避免文本框空白。
    # 2026-09-19（用户需求）：该报告经 _picos_report_to_query 变成 A2 检索主题，
    # 预填**只保留 PICOS 五维表格**（缺失=（待填），解析时自动跳过），保证
    # 「原始主题（输入）」干净。缺失维度/拥挤度/注册库探针/后续步骤等系统信号
    # 改由 A1 只读面板（系统检查 / 可行性信号）展示，不再混进可编辑文本。
    _rep_en = str(lang or "zh").lower().startswith("en")
    _rep = [("| Dimension | Content |" if _rep_en else "| 维度 | 内容 |"), "| --- | --- |"]
    # 五维全空 → P 行放原始主题（用户仍能看到自己的选题，其余行待填）；否则按推断值。
    _to_fill = "(to be filled)" if _rep_en else "（待填）"
    _p_val = picos.get("P") or (topic if not any(picos.values()) else _to_fill)
    _rep.append(f"| P | {_p_val} |")
    for _k in ("I", "C", "O", "S"):
        _rep.append(f"| {_k} | {picos.get(_k) or _to_fill} |")
    report["report"] = "\n".join(_rep)
    # 2026-11-20：picos_en 已在函数前段提前生成（供 PROSPERO 用英文检索），
    # 此处不再重复翻译（避免二次 LLM 调用 / 缓存覆盖）。
    # 2026-11-19 用户实测：报告 §11 的 PICOS 表四格全空、§5「已有覆盖」无题录。
    # 根因是 topic_analysis（assess 输出）只有评分侧字段，没有原选题侧字段。
    # 此处把 PICOS / 英文检索词 / 探针题录并入，供生成器渲染，不参与任何评分。
    _ta_dict = report.get("topic_analysis")
    if isinstance(_ta_dict, dict) and not _ta_dict.get("error"):
        _ta_dict.setdefault("picos", picos)
        if report.get("picos_en"):
            _ta_dict.setdefault("picos_en", report["picos_en"])
        _layers = (dedup_probe or {}).get("layers") if isinstance(dedup_probe, dict) else None
        if isinstance(_layers, dict):
            _ta_dict.setdefault("dedup_layers", {
                _k: {"hit_count": (_v or {}).get("hit_count"),
                     "works": (_v or {}).get("works") or []}
                for _k, _v in _layers.items() if isinstance(_v, dict)})
    # 2026-11-20 审计修复：把真实探针结果显式挂到 report 顶层，供渲染层回显
    # 实际生效的检索式（query）而不是模板文案——此前 rct_probe / dedup_layers
    # 只散落在 topic_analysis 内，报告 §5/§11 拿不到真实 query。
    report["rct_probe"] = rct_probe
    if "dedup_layers" not in report:
        _layers = (dedup_probe or {}).get("layers") if isinstance(dedup_probe, dict) else None
        report["dedup_layers"] = dict(_layers) if isinstance(_layers, dict) else {}
    nha = {
        "type": "confirm",
        "prompt": (f"A1 gate (local heuristic){' + ct-registry dedup' if registry_probe else ''}: {topic}. "
                   f"{scope_warning or 'Dimensions largely complete; please confirm direction.'}"
                   if _en_ui else
                   f"选题闸门（本地启发式）{'+ ct-registry 查重' if registry_probe else ''}：{topic}。"
                   f"{scope_warning or '维度基本完整，请确认方向。'}"),
        "required": True,
        "gate": "none",
    }
    return report, nha


# ---------------------------------------------------------------------------
# A1 查重探针：真实调 ct-registry（选题闸门补充，非阻塞）
# ---------------------------------------------------------------------------
def _read_registry_xlsx(xlsx_path, limit=5):
    """从 ct-registry 落盘的 report.xlsx「试验总表」抽取样本（登记号/标题/状态/国家/注册日期）。

    ct-registry 跑完会清理中间 json、仅保留 ./out/report.xlsx，故读 xlsx。表头为中文，按子串匹配列。
    """
    import openpyxl
    import warnings
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        wb = openpyxl.load_workbook(xlsx_path, read_only=True)
    target = "试验总表" if "试验总表" in wb.sheetnames else (wb.sheetnames[1] if len(wb.sheetnames) > 1 else None)
    if not target:
        return []
    ws = wb[target]
    rows = list(ws.iter_rows(values_only=True))
    if not rows:
        return []
    header = [str(c or "").strip() for c in rows[0]]
    col = {}
    for i, h in enumerate(header):
        for key, name in (("id", "登记号"), ("title", "标题"), ("status", "状态"),
                          ("country", "国家"), ("date", "注册日期")):
            if name in h and key not in col:
                col[key] = i
    sample = []
    for r in rows[1:]:
        if not any(r):
            continue
        rec = {k: (str(r[i]).strip() if i < len(r) and r[i] is not None else None) for k, i in col.items()}
        if rec.get("title") or rec.get("id"):
            sample.append(rec)
        if len(sample) >= limit:
            break
    return sample


def a1_registry_check(topic, max_results=10, workdir=None):
    """真实调 ct-registry 做选题查重探针。

    ct-registry 特性（须适配）：① 必须带 --run 才发网络（fixed_flags 已加）；② 忽略 --out-dir、
    把结果写相对 ./out 且仅保留 report.xlsx（中间 json 被清理）。故在临时 cwd 跑，再从
    <workdir>/out/report.xlsx 读样本；同时解析 stdout 日志的 `[ctgov] total=N returned=M` 取总数。
    返回 {status, total, returned, sample[], note}。失败/缺依赖优雅降级，不阻断 A1。
    """
    import os
    import re
    import tempfile
    if workdir is None:
        workdir = tempfile.mkdtemp(prefix="a1reg_")
    card = {
        "card_ref": "A1-ct-registry",
        "need_tool": "ct-registry",
        "params": {"condition": topic, "max": max_results},
        "sync": "blocking",
        "timeout_sec": 180,
    }
    outs = cc.execute_tool_cards([card], out_dir=workdir, cwd=workdir)
    probe = {"status": "error", "total": None, "returned": None, "sample": [], "note": ""}
    if not outs:
        probe["note"] = "ct-registry 无返回（映射缺失？）"
        return probe
    o = outs[0]
    probe["status"] = o.get("status")
    log = o.get("result") or ""
    if isinstance(log, str):
        m = re.search(r"\[ctgov\]\s*total=(\d+)\s*returned=(\d+)", log)
        if m:
            probe["total"] = int(m.group(1))
            probe["returned"] = int(m.group(2))
    xlsx = os.path.join(workdir, "out", "report.xlsx")
    if os.path.isfile(xlsx):
        try:
            probe["sample"] = _read_registry_xlsx(xlsx)
        except Exception as e:  # noqa: BLE001
            probe["note"] = f"xlsx 解析失败: {type(e).__name__}: {e}"
    else:
        probe["note"] = (probe["note"] or "") + " report.xlsx 未生成（可能检索无结果或 skill 异常）。"
    return probe


# ---------------------------------------------------------------------------
# A2 检索委派 ct-literature（真实本地执行，不经 coze）
# ---------------------------------------------------------------------------
_VALID_STUDY_DESIGNS = frozenset((
    "all", "systematic-review", "scoping-review", "meta-analysis",
    "rct", "case-report", "cohort", "case-control",
))


def normalize_study_design(value):
    """研究设计值归一为逗号串（ct-literature --review-type 的取值）。

    2026-12-10 用户裁定研究设计可复选：前端传 "rct,cohort" 或列表，
    这里校验后透传给 ct-literature 拼 OR。非法值回落 "all"，保持旧行为；
    单值原样返回，零回归。
    """
    if not value:
        return "all"
    if isinstance(value, (list, tuple)):
        items = [str(x).strip().lower() for x in value if str(x).strip()]
    else:
        s = str(value).strip().lower()
        if "," not in s:
            return s if s in _VALID_STUDY_DESIGNS else "all"
        items = [x.strip() for x in s.split(",") if x.strip()]
    if "all" in items:
        return "all"
    items = [x for x in dict.fromkeys(items) if x in _VALID_STUDY_DESIGNS]
    return ",".join(items) if items else "all"


def a2_build_tool_card(topic, max_results=50, year_from=None, out_dir=".",
                       include_reviews=False, sources=None,
                       verify_mode="top", verify_top_n=15,
                       include_preprint_fallback=False,
                       year_to=None, study_design="all"):
    """Build the ct-literature tool card for A2 retrieval.

    include_reviews (default False): when False, review-type publications are
    excluded at the source (Europe PMC + OpenAlex both filter them out), so the
    retrieval quota is spent on original studies rather than reviews that would
    be excluded by A3 review-guard anyway. Set True for umbrella-review or
    scoping-review scenarios where reviews are the target evidence.
    sources: 检索数据源子集（规范名见 AVAILABLE_SOURCES）。2026-12-09 用户裁定
    Meta 分析核心源固定为 OpenAlex + EuropePMC；**2026-12-14 改为 OpenAlex + PubMed**
    （用户裁定 EPMC 端点过载治理：实测同一主题 EPMC 单请求 10–41s、间歇 503，
    而 PubMed 同口径 0.3–1.5s；EPMC 降为补位源，由 ct-literature 的
    --europepmc-backup 在 PubMed 0 命中时补位）。未显式指定时即用这两源，不再
    跟随 ct-literature 默认全量（含预印本/SemanticScholar 等延伸源）。前端勾选的
    源经 cfg["sources"] 显式传入时以传入值为准（如加 Cochrane 或 EuropePMC）。
    """
    # 引文验证档位（2026-12-09 用户裁定）：默认 top15 而非 ct-literature 的 all。
    # 实测 200 篇全量验证 ~57s（占管线 88%），top15 只验前 15 篇 ~5s，其余标
    # unverified_sampled；反幻觉红线（ct-base §17.1）仍满足——none 不可选。
    # 预印本回退：默认关（提速）。ct-literature 侧 2026-12-17 起也改为默认关（opt-in）：
    # --preprint-fallback 才开启。coze_client 对 include_preprint_fallback 现按正向语义处理
    # （True→追加 --preprint-fallback，False→不加即默认关，见 coze_client.execute_tool_cards）。
    # 其余 include-* 布尔仍走旧约定（默认 True、False 加 --no-）。已从 fixed_flags
    # 移除硬关闭开关，改为前端勾选控制。
    params = {"topic": topic, "max": max_results, "out_dir": out_dir,
              "include_reviews": include_reviews,
              "verify": verify_mode, "verify_top_n": verify_top_n,
              "include_preprint_fallback": bool(include_preprint_fallback)}
    if year_from is not None:
        params["year_from"] = year_from
    # 2026-12-10：截止年 + 研究设计限定 → ct-literature --year-to / --review-type。
    # arg_map（tool_mapping_meta.json）必须同步登记这两个键，否则会被 coze_client 丢弃。
    if year_to is not None:
        params["year_to"] = year_to
    # 2026-12-10：研究设计可复选，归一后透传（ct-literature 侧按方言拼 OR）。
    params["review_type"] = normalize_study_design(study_design)
    # execute_tool_cards 对 arg_map 值做 str(val)；列表会被序列化成 "['A', 'B']"，
    # ct-literature 的 --sources 无法解析。故此处归一为逗号分隔串。
    # 2026-12-14：A2 UI 已把 bioRxiv/medRxiv 合并为单一 "Preprints" 复选框，
    # ct-literature --sources 只认 biorxiv/medrxiv → 此处展开（云端路径同口径）。
    _src = sources if sources else ("OpenAlex", "PubMed")
    _src = _expand_preprints(_src)
    params["sources"] = (_src if isinstance(_src, str)
                         else ",".join(str(s) for s in _src))
    return {
        "card_ref": "A2-ct-literature",
        "need_tool": "ct-literature",
        "params": params,
        "sync": "blocking",
        # 2026-10-29 修「检索状态误报 error」：实测 ct-literature 全库检索 ~110s，
        # 逼近旧上限 120s —— 网络稍慢 / 勾选库多 / max_results 大即 TimeoutExpired →
        # status="error"（云端回退再失败时用户看到检索状态 error）。放宽到 300s。
        # 工作台检索走 /api/start_stream 后台线程 + SSE 心跳，不受网关 60s 线约束。
        "timeout_sec": 300,
    }


def _extract_studies(res):
    """从 ct-literature 输出中尽力抽取文献列表（兼容多种返回形态）。"""
    if isinstance(res, list):
        return res
    if isinstance(res, dict):
        for k in ("studies", "papers", "results", "records", "items", "data"):
            v = res.get(k)
            if isinstance(v, list):
                return v
        # 嵌套 data 再探一层
        d = res.get("data")
        if isinstance(d, dict):
            for k in ("studies", "papers", "results", "records", "items"):
                if isinstance(d.get(k), list):
                    return d[k]
    return []


def _normalize_works(works):
    """把 ct-literature 本地 --out-dir 文件 或 云端 ct-search search_literature()
    返回的 works[] 统一归一化为 studies[]（字段对齐 A2/A3 下游消费）。
    journal 兼容三种来源：本地 publication / 本地 journal / 云端 journal_iso；
    abstract 回退到 abstract_snippet。按 doi/title 去重。
    """
    studies = []
    seen = set()
    for w in works:
        if not isinstance(w, dict):
            continue
        key = str(w.get("doi") or w.get("title") or "").strip().lower()
        if not key or key in seen:
            continue
        seen.add(key)
        studies.append({
            "title": w.get("title"),
            "year": w.get("year") or w.get("publication_year"),
            "doi": w.get("doi"),
            "source": w.get("source"),
            "pmid": w.get("pmid"),
            "is_retracted": bool(w.get("is_retracted")),
            "url": w.get("url") or w.get("open_access_url"),
            # 检索阶段已抓回的摘要片段，透传到 A3 筛选 / 下载前相关性判断
            "abstract_snippet": w.get("abstract_snippet") or w.get("abstract"),
            # ---- 人工裁决所需元数据（A3 逐条决策要凭刊名/作者/设计等判断相关性）----
            # 这些字段 ct-literature 的 work 里本来就有，此前归一化时被丢弃，
            # 导致 A3 界面只能看到标题。此处按需捞回，缺值一律 None（不臆造）。
            "journal": w.get("journal") or w.get("publication") or w.get("journal_iso"),
            "authors": w.get("authors") if isinstance(w.get("authors"), list) else None,
            "publication_date": w.get("publication_date"),
            "volume": w.get("volume"),
            "issue": w.get("issue"),
            "page": w.get("page"),
            "study_type": w.get("study_type"),
            "type": w.get("type"),
            "cited_by_count": w.get("cited_by_count"),
            "keywords": w.get("keywords") if isinstance(w.get("keywords"), list) else None,
            "relevance_score": w.get("relevance_score"),
            # 2026-12-13：相关性打分依据（title=..,abs=..）此前在归一化时被丢弃，
            # 导致导出的「相关性依据」列整列空。ct-literature 原始 work 里已有此值，
            # 此处捞回，缺值一律 None（不臆造）。与 relevance_score 同源同批。
            "relevance_basis": w.get("relevance_basis"),
            "language": w.get("language"),
            "is_safety": bool(w.get("is_safety")),
        })
    _enrich_openalex_journals(studies)  # 2026-12-11：补云端 OpenAlex 空刊名
    return studies


# 2026-12-11：云端 ct-search 的 OpenAlex work 只回传空 journal_iso（实测 ''），
# 真实刊名在 OpenAlex 原始 work 的 primary_location.source.display_name。
# A3 裁决表「刊名」因此整列空。此处按 DOI 批量补齐：只补 source=openalex 且
# journal 为空的条目，失败静默不臆造，进程内缓存避免重复出站。
_OA_JOURNAL_CACHE = {}


def _enrich_openalex_journals(studies, batch=25, timeout=20):
    """按 DOI 从 OpenAlex 公开 API 批量补回真实刊名（只填空，不改已有值）。"""
    try:
        targets = []
        for s in studies or []:
            if not isinstance(s, dict):
                continue
            if str(s.get("source") or "").lower() not in ("openalex", "open alex"):
                continue
            if str(s.get("journal") or "").strip():
                continue
            doi = str(s.get("doi") or "").strip().lower()
            doi = re.sub(r"^https?://(dx\.)?doi\.org/", "", doi)
            if doi and doi not in _OA_JOURNAL_CACHE:
                targets.append(doi)
        if not targets:
            return studies
        import urllib.parse
        import urllib.request
        for i in range(0, len(targets), batch):
            chunk = targets[i:i + batch]
            filt = "doi:" + "|".join("https://doi.org/" + d for d in chunk)
            url = "https://api.openalex.org/works?" + urllib.parse.urlencode({
                "filter": filt, "per-page": batch,
                "select": "doi,primary_location",
            })
            try:
                req = urllib.request.Request(
                    url, headers={"User-Agent": "meta-analysis-skill/2.1.1"})
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                for w in (data.get("results") or []):
                    wd = re.sub(r"^https?://(dx\.)?doi\.org/", "",
                                str(w.get("doi") or "").strip().lower())
                    src = (w.get("primary_location") or {}).get("source") or {}
                    name = str(src.get("display_name") or "").strip()
                    if wd and name:
                        _OA_JOURNAL_CACHE[wd] = name
            except Exception:
                continue
        for s in studies or []:
            if not isinstance(s, dict) or str(s.get("journal") or "").strip():
                continue
            if str(s.get("source") or "").lower() not in ("openalex", "open alex"):
                continue
            doi = re.sub(r"^https?://(dx\.)?doi\.org/", "",
                         str(s.get("doi") or "").strip().lower())
            if doi and _OA_JOURNAL_CACHE.get(doi):
                s["journal"] = _OA_JOURNAL_CACHE[doi]
        return studies
    except Exception:
        return studies


# 云端 ct-search（search_literature）支持的 source 列表（与 ct_literature 共用 Coze 端点）
_CLOUD_SOURCE_ALIASES = {
    "openalex": "openalex", "OpenAlex": "openalex",
    "europepmc": "europepmc", "EuropePMC": "europepmc", "europe pmc": "europepmc",
    # 2026-12-14：PubMed 不再归并到 europepmc。云端 ct-search 已有独立 pubmed 节点
    # （见 ctsearch_client 的 source 白名单），归并会让 A2 的核心源在云端回退路径上
    # 又绕回 EPMC 节点——而 EPMC 正是本次要降级的那个端点。
    "pubmed": "pubmed", "PubMed": "pubmed",
    # 2026-12-14：A2 web 页把 bioRxiv / medRxiv 两个复选框合并为一路
    # "Preprints"（与 ct-literature 的 fetch_both 合并同口径）。云端 ct-search
    # 白名单无合并源名，故在此把一个 UI 源展开为两个云端源。
    # 旧别名 bioRxiv / medRxiv 保留：兼容历史 cfg / A2 指纹缓存 / 手工 sources 参数。
    "preprints": "_PREPRINTS", "Preprints": "_PREPRINTS",
    "biorxiv": "biorxiv", "bioRxiv": "biorxiv",
    "medrxiv": "medrxiv", "medRxiv": "medrxiv",
    "semantic_scholar": "semantic_scholar", "arxiv": "arxiv",
}

_PREPRINT_CLOUD_SOURCES = ["biorxiv", "medrxiv"]


def _expand_preprints(sources):
    """把 UI 合并源 "Preprints" 展开为 ct-literature --sources 认的两个源名。

    本地 CLI 与云端 ct-search 两条路径共用：云端白名单无合并源名，本地
    --sources 也只认 biorxiv / medrxiv。UI 层已合并为单一复选框，展开在此收口。
    旧别名 bioRxiv / medRxiv 原样保留（兼容历史 cfg / A2 指纹缓存）。
    """
    out = []
    for s in (sources if isinstance(sources, (list, tuple)) else [sources]):
        if s is None:
            continue
        s = str(s)
        if _src_key(s) == "preprints":
            for _p in ("biorxiv", "medrxiv"):
                if _p not in out:
                    out.append(_p)
        elif s not in out:
            out.append(s)
    return out


def _map_sources_to_cloud(sources):
    """把 A2 的 sources 子集（如 ["OpenAlex","PubMed"]）映射为云端支持的 source 列表。
    None/空 → 默认 [pubmed, openalex]（2026-12-14 起 PubMed 为主力，EPMC 降为补位）。
    """
    if not sources:
        return ["pubmed", "openalex"]
    out = []
    for s in (sources if isinstance(sources, list) else [sources]):
        key = _CLOUD_SOURCE_ALIASES.get(s if isinstance(s, str) else str(s))
        if key == "_PREPRINTS":
            # 一个 UI 源 → 两个云端源（去重按 key）
            for _p in _PREPRINT_CLOUD_SOURCES:
                if _p not in out:
                    out.append(_p)
        elif key and key not in out:
            out.append(key)
    return out or ["pubmed"]


def _cloud_literature_search(topic, max_results=50, year_from=None, sources=None,
                             on_line=None):
    """云端 ct-search 回退检索（与 a2_build_tool_card 本地 subprocess 路径互斥）。

    当本地 ct-literature 技能不可用（沙箱/未安装场景）时启用：
    直接调用 ctsearch_client.search_literature()——纯 urllib，走公开 token，
    无需在沙箱里安装 ct-literature 技能。返回归一化 studies[]。

    2026-12-12：新增 on_line 进度回调。云端多源检索单源可达 45s，旧实现
    除开头「本地脚本未部署」一行外全程静默，前端后台输出直到检索完成才有
    更新。现在逐源上报「启动 / 单源完成（条数+耗时）/ 汇总完成」。
    """
    def _say(msg, level=""):
        if not on_line:
            return
        # [WARN]/[ERR] 必须留在开头供 SSE 分级；[A2] 供前端顶部进度条识别阶段。
        if level:
            on_line("[%s] [A2] %s" % (level, msg))
        else:
            on_line("[A2] %s" % msg)

    # 2026-12-12 S5：云端检索子步骤耗时埋点（复用 fullflow 的 timing logger）。
    _tlog = logging.getLogger("meta.fullflow.timing")
    _t0 = time.time()
    try:
        from ctsearch_client import search_literature
    except Exception:
        _say("云端检索模块不可用，已跳过", "WARN")
        return []
    srcs = _map_sources_to_cloud(sources)
    if not srcs:
        _say("未配置可检索的数据源，已跳过", "WARN")
        return []
    _say("云端检索启动：%d 个数据源（%s），单源超时 45s"
         % (len(srcs), "、".join(srcs)))
    collected = []
    seen_keys = set()

    def _one(src):
        _s0 = time.time()
        try:
            res = search_literature(
                keyword=topic, source=src, max_results=max_results,
                year_from=year_from, timeout=45)
            _ok = bool(res and not res.get("error"))
            _n = len((res or {}).get("works") or []) if _ok else 0
            _cached = bool(res and (res.get("from_cache") or res.get("from_long_cache")))
            _tlog.info("session=cloud_sub stage=A2.literature_search event=cloud_search"
                       " source=%s elapsed_ms=%d status=%s works=%d",
                       src, (time.time() - _s0) * 1000,
                       "ok" if _ok else "error", _n)
            _say("数据源 %s 完成：%d 篇（%.1fs%s）"
                 % (src, _n, time.time() - _s0,
                    "，缓存命中" if _cached else ""),
                 "" if _ok else "WARN")
            return res
        except Exception as e:
            _tlog.info("session=cloud_sub stage=A2.literature_search event=cloud_search"
                       " source=%s elapsed_ms=%d status=error err_type=%s",
                       src, (time.time() - _s0) * 1000, type(e).__name__)
            _say("数据源 %s 检索失败（%s），已跳过该源" % (src, type(e).__name__), "WARN")
            return None

    if len(srcs) == 1:
        _results = [_one(srcs[0])]
    else:
        # 多源并发：总耗时 ≈ 最慢单源。as_completed 逐源上报，不被慢源阻塞；
        # 结果按 srcs 原序回填，保证下游去重顺序稳定。
        from concurrent.futures import ThreadPoolExecutor, as_completed
        _slots = [None] * len(srcs)
        with ThreadPoolExecutor(max_workers=min(8, len(srcs))) as _ex:
            _futures = {_ex.submit(_one, src): i for i, src in enumerate(srcs)}
            for _f in as_completed(_futures):
                _slots[_futures[_f]] = _f.result()
        _results = _slots
    for res in _results:
        if not isinstance(res, dict):
            continue
        if res.get("error") or not res.get("works"):
            continue
        for s in _normalize_works(res["works"]):
            k = str(s.get("doi") or s.get("title") or "").strip().lower()
            if k and k not in seen_keys:
                seen_keys.add(k)
                collected.append(s)
    _tlog.info("session=cloud_sub stage=A2.literature_search event=cloud_search_all"
               " sources=%d works=%d elapsed_ms=%d status=ok",
               len(srcs), len(collected), (time.time() - _t0) * 1000)
    _say("云端检索完成：%d 源去重后 %d 篇%s"
         % (len(srcs), len(collected),
            "" if collected else "（未命中可用文献，请检查主题或数据源）"),
         "" if collected else "WARN")
    return collected


def _read_literature_dir(out_dir):
    """真实 ct-literature 把数据写入 --out-dir 文件（.merged.json 的 works[]，
    或各源 openalex.json/europepmc.json 的 works[]），stdout 仅日志。
    此处回退读取并归一化为 studies[]，去重。
    """
    import glob
    import os
    out_dir = os.path.abspath(out_dir)
    if not os.path.isdir(out_dir):
        return []
    merged = os.path.join(out_dir, ".merged.json")
    files = [merged] if os.path.isfile(merged) else sorted(glob.glob(os.path.join(out_dir, "*.json")))
    works = []
    for p in files:
        try:
            data = json.load(open(p, encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        w = data.get("works") if isinstance(data, dict) else (data if isinstance(data, list) else [])
        if isinstance(w, list):
            works.extend(w)
    return _normalize_works(works)


def a2_search_fingerprint(translated_query, max_results, year_from,
                          include_reviews, sources, include_preprint_fallback=False,
                          year_to=None, study_design="all"):
    """A2 检索指纹（2026-09-20）：本次检索输入的确定性摘要，用于回退时判断能否复用上次结果。

    覆盖**全部会改变检索结果的输入**：优化翻译后的检索式、结果上限、年限、是否纳入综述、
    数据源子集。任一改动 → 指纹变化 → 自动回到真实联网检索，不会静默给旧结果。
    不含 topic/原始检索式：翻译前后同义的输入应视为同一检索（翻译结果已进指纹）。

    用途：打回/回退到 A 块时，`rewind()` 保留上一轮信封作为复用源；`run_block_a` 用它
    比对指纹，一致就跳过 A1 查重探针（≤180s 超时）与 A2 全库检索（代码注释实测约 2 分钟），
    只重跑规则初筛并在 A2 闸重新停下等人工确认。
    """
    payload = json.dumps({
        "q": str(translated_query or "").strip(),
        "max_results": max_results,
        "year_from": year_from,
        # 2026-12-10：截止年与研究设计会改变结果集，必须入指纹，否则勾选后仍复用旧结果。
        "year_to": year_to,
        "study_design": study_design,
        "include_reviews": bool(include_reviews),
        "sources": sorted(str(s) for s in (sources or [])),
        # 2026-12-09：预印本回退开关会改变检索结果集（非 OA 篇目的预印本替代），
        # 必须入指纹，否则勾选后指纹不变 → 复用上次无预印本的结果，勾选无效。
        "include_preprint_fallback": bool(include_preprint_fallback),
    }, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _ct_literature_script_ready():
    """本地 ct-literature CLI 脚本是否已部署（2026-12-12 S2 快速探测）。

    与 coze_client.execute_tool_cards 用的 tool_mapping 同一路径
    （`{skill_dir}/scripts/ct_literature.py`，skill_dir 经 resolve_skill_dir 解析）。
    脚本不存在时 A2 不必发起注定失败的本地子进程，直接云端回退即可——
    省掉每次 ~110s 的本地超时白试。仅当**确实不存在**时跳过；脚本存在
    仍优先本地（§20.19.7 红线 2：不取消本地引擎能力）。
    """
    try:
        skill_dir = cc.resolve_skill_dir("~/.workbuddy/skills/ct-literature")
        script = os.path.join(skill_dir, "scripts", "ct_literature.py")
        return os.path.isfile(script) and os.path.getsize(script) > 0
    except Exception:  # noqa: BLE001 — 探测失败按「存在」处理，保持旧行为不误伤
        return True


def a2_literature_search(topic, max_results=50, year_from=None, out_dir=".",
                         on_line=None, include_reviews=False, sources=None,
                         include_preprint_fallback=False,
                         year_to=None, study_design="all"):
    """构建 ct-literature tool_card → execute_tool_cards 本地执行 → 解析文献列表。

    include_reviews：是否允许综述类文献进入检索结果。默认 False（源头排除），
    节省检索配额；仅在伞评/范围综述等需要综述作为证据时设为 True。
    sources：要检索的数据库子集（如 ["OpenAlex","EuropePMC","PubMed"]）。None = 用
    ct-literature 默认全量；非空则作为 scope 写入 tool_card params，供 ct-literature
    按选定库检索（其支持时生效；不支持时该字段作为声明性 scope 保留，便于审计）。

    2026-12-12：本地/云端两条检索路径都通过 on_line 上报阶段进度，避免长检索期
    后台输出空白（云端回退此前只有一行「脚本未部署」后即静默）。
    """
    def _emit(msg):
        if on_line:
            on_line(msg)

    _src_names = [str(s) for s in (sources or DEFAULT_SOURCES)]
    _emit("[A2] 开始检索文献：上限 %d 篇，数据源 %s"
          % (max_results, "、".join(_src_names)))
    card = a2_build_tool_card(topic, max_results, year_from, out_dir=out_dir,
                              include_reviews=include_reviews, sources=sources,
                              include_preprint_fallback=include_preprint_fallback,
                              year_to=year_to, study_design=study_design)
    # 2026-12-12 S2：脚本确实未部署 → 不发注定失败的本地子进程，直接云端回退。
    # 构造与 execute_tool_cards 同形态的 out（status=error + 明确 marker），
    # 供下游 _a2_coverage_nha 的 cli_note 区分「未部署」与「检索异常」。
    _local_skipped = not _ct_literature_script_ready()
    if _local_skipped:
        _emit("[A2] 本地 ct-literature 脚本未部署 → 跳过本地尝试，直接走云端检索")
        outs = [{"card_ref": card.get("card_ref"), "need_tool": "ct-literature",
                 "status": "error",
                 "result": {"local_script_missing": True,
                            "error": "本地脚本未部署（ct_literature.py 不存在），已跳过本地执行"}}]
    else:
        _emit("[A2] 本地检索脚本已就绪 → 启动本地多库检索")
        outs = cc.execute_tool_cards([card], out_dir=out_dir, on_line=on_line)
    studies = []
    if outs:
        o = outs[0]
        if o.get("status") == "ok":
            studies = _extract_studies(o.get("result") or {})
        if not studies:  # 真实 ct-literature：读 --out-dir 文件
            studies = _read_literature_dir(out_dir)
        if o.get("status") == "ok":
            _emit("[A2] 本地检索返回 %d 篇（归一化前）" % len(studies))
    # 云端 ct-search 回退：本地 ct-literature 技能不可用（沙箱/未安装）时，
    # 直接走 ctsearch_client.search_literature() 云端检索，无需嵌入兄弟技能。
    if not studies:
        if not _local_skipped:
            _emit("[A2] 本地未取得可用结果 → 启用云端检索回退")
        studies = _cloud_literature_search(topic, max_results, year_from, sources,
                                           on_line=on_line)
    _emit("[A2] 文献检索结束：%d 篇进入规则初筛" % len(studies))
    return studies, outs, card


# ---------------------------------------------------------------------------
# A3 筛选（本地启发式：去重 + 简单纳入标记；coze 部署后由其接管 AI 筛选）
# ---------------------------------------------------------------------------
def _heuristic_include(study, inclusion_hints=None, exclusion_terms=None):
    """极简纳入启发式（离线兜底）：排除关键词命中则剔除；若提供纳入关键词，
    则要求标题或摘要片段命中至少一项才纳入，否则标为待人工核验。
    摘要 abstract_snippet 现已透传进 study，故此判断已具备摘要级依据。
    2026-12-10：exclusion_terms 为用户在文献准备页填的额外排除词（初筛阶段生效，
    不进数据库检索式）；支持中英文逗号/分号分隔。"""
    text = " ".join(str(v) for v in (study or {}).values() if isinstance(v, (str, int)))
    text = text.lower()
    exclude = ["retracted", "撤稿", "abstract only", "protocol", "letter"]
    if any(k in text for k in exclude):
        return False, "命中排除关键词（离线启发式）"
    _extra = [str(x).strip().lower() for x in (exclusion_terms or []) if str(x).strip()]
    if _extra and any(k in text for k in _extra):
        return False, "命中用户额外排除词"
    hints = [str(h).lower() for h in (inclusion_hints or []) if h]
    if hints:
        if any(h in text for h in hints):
            return True, "标题/摘要命中纳入关键词（离线启发式）"
        return False, "未命中纳入关键词，待人工核验相关性"
    return True, "默认纳入（离线启发式，待人工确认）"


# ---------------------------------------------------------------------------
# A3 review-guard：综述/二次研究检测（零幻觉、纯关键词；*警告*信号，不覆盖人工裁决）
# 目的：综述/meta 本身无原始 2×2 表，送进 A4 抽取只会 0 行、浪费配额。在 A3 打标 +
# A4 抽取前软警告，让人先判断是否排除，而非静默抽空。
# ---------------------------------------------------------------------------
_REVIEW_STRONG = re.compile(
    r"systematic review|meta[- ]?analysis|scoping review|umbrella review|"
    r"overview of (the )?(literature|studies|reviews)|rapid review|narrative review|"
    r"literature review|pooled analysis|quantitative synthesis|"
    r"系统综述|荟萃分析|meta\s*分析|范围综述|伞状综述|综述", re.I)
# 规律 R1 回流（2026-09-09 15 篇实证：9/15 为指南/共识/声明，同样无原始 2×2）：
# 指南/共识/声明与综述同级默认排除（人工裁决优先，不覆盖翻纳入）
_GUIDELINE_STRONG = re.compile(
    r"clinical practice guideline|practice guideline|guidelines? (for|on|the)\b|"
    r"consensus (statement|conference|report|on)|position statement|"
    r"presidential advisory|expert (consensus|panel|recommendations?)|"
    r"recommendations? (for|of|on) (the )?(management|diagnosis|treatment|prevention)|"
    r"临床指南|专家共识|诊疗指南|指南|共识声明", re.I)
_REVIEW_WEAK = re.compile(r"\b(review|综述)\b", re.I)
_REVIEW_WEAK_EXCLUDE = re.compile(r"(peer|under|in)\s+review\b", re.I)


def is_likely_review(study):
    """标题/摘要级综述·指南检测。返回 (bool, reason_or_None)。

    - ★B1 (2026-09-04) 优先采信 API 权威 pubType 字段：study["pub_types"]
      （Europe PMC pubTypeList / OpenAlex / Crossref type 经 literature_probe 归一化入），
      含 "review" 变体即 100% 判综述——这是出版商自标 "Review" 标签的元数据等价物，
      比关键词可靠；API 未标注的综述仍由下方关键词兜底（不误判、不漏判）。
    - 强短语（systematic review / meta-analysis / 系统综述 / 荟萃分析 …）直接判综述；
    - 规律 R1：指南/共识/声明强短语同判（guideline / consensus / position statement /
      专家共识…）——同样无原始 2×2 数据，实证占抽取失败的 9/15；
    - 弱信号（裸 review/综述）接受，但排除「peer/under/in review」误伤；
    - 纯*警告*：绝不把 include 翻成 exclude，人工裁决优先。
    """
    if not isinstance(study, dict):
        return False, None
    # ★B1：pubType 硬信号优先（有则采信，零误判）
    _pts = study.get("pub_types")
    if isinstance(_pts, list):
        for _pt in _pts:
            if isinstance(_pt, str) and re.search(r"review", _pt, re.I):
                return True, f"pubType 标注综述：{_pt.strip()}"
            if isinstance(_pt, str) and re.search(r"guideline|consensus|practice guideline",
                                                  _pt, re.I):
                return True, f"pubType 标注指南/共识：{_pt.strip()}"
    title = str(study.get("title") or "")
    abstract = str(study.get("abstract_snippet") or study.get("abstract") or "")
    text = (title + " " + abstract).lower()
    m = _REVIEW_STRONG.search(text)
    if m:
        return True, f"命中综述特征：{m.group(0).strip()}"
    m = _GUIDELINE_STRONG.search(text)
    if m:
        return True, f"命中指南/共识特征：{m.group(0).strip()}（无原始 2×2）"
    if _REVIEW_WEAK.search(text) and not _REVIEW_WEAK_EXCLUDE.search(text):
        return True, "标题/摘要含 review/综述（弱信号）"
    return False, None


# ---------------------------------------------------------------------------
# 文献类型：规则预填 → 人工在 A3 裁决表确认 → A4 只读（不再判定）
# ---------------------------------------------------------------------------
# 单一词表，三处同源（meta 此处 / ct-literature doc_type_filter.classify_record /
# meta pdf_extractor.classify_pdf），不自造第二套：
#   original | review | guideline | protocol | unknown
DOC_TYPE_ORIGINAL = "original"
DOC_TYPE_REVIEW = "review"
DOC_TYPE_GUIDELINE = "guideline"
DOC_TYPE_PROTOCOL = "protocol"
DOC_TYPE_UNKNOWN = "unknown"
DOC_TYPE_ORDER = (DOC_TYPE_ORIGINAL, DOC_TYPE_REVIEW, DOC_TYPE_GUIDELINE,
                  DOC_TYPE_PROTOCOL, DOC_TYPE_UNKNOWN)
# 无原始 2×2 数据的类型：仅用于提示文案与徽标，**不再构成任何排除判定**
DOC_TYPE_NO_PRIMARY = (DOC_TYPE_REVIEW, DOC_TYPE_GUIDELINE, DOC_TYPE_PROTOCOL)
# 导出表下拉显示标签（人工可读；回传经 _norm_doc_type 归一为 internal 值）
DOC_TYPE_LABELS = {
    DOC_TYPE_ORIGINAL: "原创研究",
    DOC_TYPE_REVIEW: "综述/Meta",
    DOC_TYPE_GUIDELINE: "指南/共识",
    DOC_TYPE_PROTOCOL: "研究方案",
    DOC_TYPE_UNKNOWN: "不确定",
}
DOC_TYPE_LABELS_EN = {
    DOC_TYPE_ORIGINAL: "Original research",
    DOC_TYPE_REVIEW: "Review/Meta",
    DOC_TYPE_GUIDELINE: "Guideline",
    DOC_TYPE_PROTOCOL: "Protocol",
    DOC_TYPE_UNKNOWN: "Uncertain",
}
# 回传归一（键一律小写去空格；中文别名一并接受）
_DOC_TYPE_ALIAS = {
    "原创研究": DOC_TYPE_ORIGINAL, "原创": DOC_TYPE_ORIGINAL,
    "original": DOC_TYPE_ORIGINAL, "research": DOC_TYPE_ORIGINAL,
    "rct": DOC_TYPE_ORIGINAL, "trial": DOC_TYPE_ORIGINAL,
    "综述": DOC_TYPE_REVIEW, "综述/meta": DOC_TYPE_REVIEW,
    "meta": DOC_TYPE_REVIEW, "meta-analysis": DOC_TYPE_REVIEW,
    "review": DOC_TYPE_REVIEW, "systematic review": DOC_TYPE_REVIEW,
    "指南": DOC_TYPE_GUIDELINE, "指南/共识": DOC_TYPE_GUIDELINE,
    "共识": DOC_TYPE_GUIDELINE, "guideline": DOC_TYPE_GUIDELINE,
    "consensus": DOC_TYPE_GUIDELINE,
    "研究方案": DOC_TYPE_PROTOCOL, "protocol": DOC_TYPE_PROTOCOL,
    "不确定": DOC_TYPE_UNKNOWN, "待确认": DOC_TYPE_UNKNOWN,
    "unknown": DOC_TYPE_UNKNOWN, "uncertain": DOC_TYPE_UNKNOWN,
}


def _norm_doc_type(v):
    """Excel 单元格 → internal 类型值。空值/无法识别返回 None（空值不覆盖规则预填）。"""
    if v is None:
        return None
    return _DOC_TYPE_ALIAS.get(str(v).strip().lower().replace(" ", ""))


def _bundled_skill_dir(skill_name):
    """载荷内置技能子集目录（发布沙箱运行时）；本机技能树布局下返回 None。

    发布载荷把跨技能运行时依赖放在 `<payload>/bundled/<skill>/`（见 workbench-dir
    `publish-kit/build_publish.py` 的 bundled 白名单）；`block_a.py` 位于
    `<payload>/adapters/`，故候选根为「adapters 的父目录」与「adapters 自身」。
    本机开发时该目录不在 adapters/ 同级 → 返回 None，调用方回落技能树真实路径。
    """
    here = os.path.dirname(os.path.abspath(__file__))
    for root in (os.path.dirname(here), here):
        cand = os.path.join(root, "bundled", skill_name)
        if os.path.isdir(cand):
            return cand
    return None


def _ct_scripts_dir():
    """ct-literature/scripts 绝对路径（跨技能懒加载；兼容 SkillHub 安装命名）。

    2026-12-11：载荷 bundled 子集优先（仅当其中真有 export_xlsx.py）。独立站
    服务器没有 ct-literature 技能树；即使账号下误装了残缺副本，也优先用随载荷
    自带的完整模板，避免 A3「下载裁决表」再因 No module named export_xlsx 报 400。
    开发机没有 bundled 目录 → 行为不变，仍走技能树权威版。
    """
    b = _bundled_skill_dir("ct-literature")
    bs = os.path.join(b, "scripts") if b else None
    if bs and os.path.isfile(os.path.join(bs, "export_xlsx.py")):
        return bs
    d = cc.resolve_skill_dir("~/.workbuddy/skills/ct-literature")
    if os.path.isdir(os.path.join(d, "scripts")):
        return os.path.join(d, "scripts")
    if bs:
        return bs
    return os.path.join(d, "scripts")


def _kw_localize_scripts_dir():
    """kw_localize.py 所在目录：ct-base 权威 → ct-literature 同源副本 → 载荷 bundled。

    单一真源是 ct-base（ct-base 规范 bilingual_retrieval.md）；本机取权威版，沙箱
    回落到载荷已 bundled 的 ct-literature 副本（API 同源：localize_with_fallback /
    detect_lang 等 7 个公开函数一致，term_map 250 条 vs ct-base 254 条）。
    """
    cands = [_CT_BASE_SCRIPTS,
             os.path.join(cc.resolve_skill_dir("~/.workbuddy/skills/ct-base"), "scripts"),
             _ct_scripts_dir()]
    b = _bundled_skill_dir("ct-base")   # 若日后单独 bundled ct-base，自动优先于副本
    if b:
        cands.insert(2, os.path.join(b, "scripts"))
    for d in cands:
        if os.path.isfile(os.path.join(d, "kw_localize.py")):
            return d
    return cands[0]


def rule_doc_type(study):
    """规则预填文献类型（确定性、只读既有信号；**不引入第二套判定规则**）。

    单一真源：ct-literature 的 doc_type_filter.classify_record
    （pubType 元数据 + 声明短语 + head 词典三通道打分，平票降 unknown）。
    该模块不可用时回退到本技能既有的 is_likely_review()（pubType 硬信号 + 强短语），
    语义同族、不新增规则。

    返回 (doc_type, source)。source ∈ {"classify_record", "is_likely_review", "default"}，
    供导出表与审计追溯「这个预填值是怎么来的」。unknown 表示规则无从判 → 明确交人工。
    """
    s = study if isinstance(study, dict) else {}
    try:
        _d = _ct_scripts_dir()
        if _d not in sys.path:
            sys.path.insert(0, _d)
        import doc_type_filter as _dtf  # 懒加载；import 失败走回退
        cls = _dtf.classify_record(
            str(s.get("title") or ""),
            str(s.get("abstract_snippet") or s.get("abstract") or ""),
            s.get("pub_types")) or {}
        t = cls.get("type")
        if t in DOC_TYPE_ORDER:
            return t, "classify_record"
    except Exception:  # noqa: BLE001 — 跨技能模块不可用绝不阻断预填
        pass
    is_rev, rev_reason = is_likely_review(s)
    if is_rev:
        rs = str(rev_reason or "")
        if "指南" in rs or "共识" in rs:
            return DOC_TYPE_GUIDELINE, "is_likely_review"
        return DOC_TYPE_REVIEW, "is_likely_review"
    # 无标题/摘要可判 → 不猜，交人工确认
    if not (s.get("title") or s.get("abstract_snippet") or s.get("abstract")):
        return DOC_TYPE_UNKNOWN, "default"
    return DOC_TYPE_ORIGINAL, "default"


# ---------------------------------------------------------------------------
# A3 决策三态（include / exclude / uncertain）
# 后台原本只有 bool include，「低置信」靠 reason 里含「待人工」隐式表达，
# 前台无法按三态筛选。此处显式化，同时保留 include 布尔以兼容下游
# （A4 用 sc.get("include", True) 判定 → uncertain 一律 include=True，
#   维持「低置信宽松默认纳入、待人工确认」的既有语义，下游行为零变化）。
DECISION_INCLUDE = "include"
DECISION_EXCLUDE = "exclude"
DECISION_UNCERTAIN = "uncertain"


def decision_of(entry):
    """从一条 screened 记录推导三态决策（人工显式 decision 优先，否则按
    include + reason 推导）。返回 include/exclude/uncertain 之一。

    2026-11-27 纪律（Rayyan 模式）：`relevance_score` / `ai_relevance` /
    `ai_relevance_suggestion` 是**建议字段，绝不参与本函数判定**——
    AI 相关性只排序、只提示，纳入/排除由人裁决。本函数签名与三态输出不变，
    PRISMA 计数、include 布尔、Excel 导出等所有下游行为零变化。
    """
    if not isinstance(entry, dict):
        return DECISION_UNCERTAIN
    d = entry.get("decision")
    if d in (DECISION_INCLUDE, DECISION_EXCLUDE, DECISION_UNCERTAIN):
        return d
    reason = entry.get("reason") or ""
    if "待人工" in reason:          # 未命中纳入关键词 / 默认纳入待确认
        return DECISION_UNCERTAIN
    return DECISION_INCLUDE if entry.get("include") else DECISION_EXCLUDE


def screening_conflict(entry):
    """Covidence 模式：双人独立裁决是否分歧（2026-11-27）。

    独立函数，**不改写 decision_of 三态**——冲突标记是并行的审阅状态，
    不影响 PRISMA 计数与下游 include 布尔。

    契约：
      - 第二人字段 `decision_reviewer2` 未填（None/""）→ 未启用双审，返回 False；
      - 两人裁决不同 → True（冲突，须人工消解）；
      - 消解后写 `conflict_resolved_by` / `conflict_resolution_reason` → 返回 False
        （历史分歧留痕仍在字段里，不删除）。
      - 不等同于单人 `uncertain`（犹豫态）：uncertain 是"一人拿不准"，conflict 是
        "两人判定相反"，两者语义不可混用。
    """
    if not isinstance(entry, dict):
        return False
    d2 = entry.get("decision_reviewer2")
    if d2 is None or (isinstance(d2, str) and not d2.strip()):
        return False
    if entry.get("conflict_resolved_by"):
        return False
    d1 = decision_of(entry)
    return d2 != d1


def _backend_score_relevance(studies, topic, log_fn=None):
    """2026-12-13：相关性分数**统一调用后端公用算子** lit_score_relevance。

    算法真源在 ct-py-backend/src/handlers/relevance_ops.py（ct-literature 亦调同一
    action），本地不重造轮子。后端不可用 → 原样返回 studies + 显式告警，不伪造分数。
    """
    if not studies:
        return studies
    try:
        import v2_client as _v2
        payload = {"works": list(studies), "topic": topic or ""}
        final = _v2.run_analyze("lit_score_relevance", payload, timeout_sec=180)
        # 2026-12-14 修复：run_analyze() 返回的是后端解包后的 data 本体
        # （{"works":[...], "count":N}），不含 "data" 键。此前多套一层
        # .get("data") 使 scored 恒为 None → 裁决表「相关性」列恒空。
        # 兼容两种形状：直接 works（现行契约）+ 嵌套 data.works（旧/网关形状）。
        scored = None
        if isinstance(final, dict):
            scored = final.get("works")
            if not isinstance(scored, list):
                _nested = final.get("data")
                scored = (_nested or {}).get("works") if isinstance(_nested, dict) else None
        if isinstance(scored, list) and len(scored) == len(studies):
            if log_fn:
                log_fn("[A2] 相关性打分完成（后端 lit_score_relevance，%d 篇）" % len(scored))
            return scored
    except Exception as exc:  # noqa: BLE001
        if log_fn:
            log_fn("[A2][WARN] 相关性打分服务不可用，本次未打分（%s: %s）"
                   % (type(exc).__name__, str(exc)[:100]))
        return studies
    if log_fn:
        log_fn("[A2][WARN] 相关性打分服务未返回有效结果，本次未打分")
    return studies


def ai_relevance_suggestion(entry):
    """Rayyan 模式：AI/启发式相关性建议值（只读呈现，不参与裁决）。

    优先取显式 `ai_relevance_suggestion`，否则回落 ct-literature 已产出的
    `relevance_score`（标题 0.6 + 摘要 0.4 的确定性打分）。
    返回值仅用于前台排序/提示；调用方禁止把它写进 decision/include。
    """
    if not isinstance(entry, dict):
        return None
    v = entry.get("ai_relevance_suggestion")
    if v is None:
        v = entry.get("relevance_score")
    try:
        f = float(v)
        return round(f, 4) if 0 <= f <= 1 else None
    except (TypeError, ValueError):
        return None


# A3 逐条决策要展示的元数据字段（全部来自 ct-literature work，缺值为 None）。
# 集中定义，供 a3_screening / _a3_nha_from_screened 复用，避免两处漂移。
_A3_META_KEYS = ("journal", "authors", "publication_date", "volume", "issue",
                 "page", "study_type", "type", "cited_by_count", "keywords",
                 "relevance_score", "relevance_basis", "language", "is_safety", "pmid",
                 "abstract_snippet", "year", "doi", "source", "url",
                 "is_retracted")

# 字段别名：studies 有两条来源（coze result 直返 / _read_literature_dir 读文件），
# 同一含义的键名可能不同（如刊名 work 里叫 publication，归一化后叫 journal）。
# 按顺序取第一个非空值，保证两条路径展示一致，不会出现「有的行有刊名、有的没有」。
_A3_META_ALIASES = {
    "journal": ("journal", "publication", "venue", "journal_name"),
    "page": ("page", "pages"),
    "year": ("year", "publication_year"),
}


def _a3_meta(s):
    """从一条 study / screened 记录抽取 A3 决策所需元数据（含别名归一）。"""
    if not isinstance(s, dict):
        return {}
    out = {}
    for k in _A3_META_KEYS:
        for name in _A3_META_ALIASES.get(k, (k,)):
            v = s.get(name)
            # 2026-12-10（刊名列为空排查）：原判据是 `v is not None` —— 一旦上游把
            # `journal` 写成**空字符串**（旧版本归一化会这么留），这里取到 "" 就 break，
            # 别名 publication / venue / journal_name 里明明有值也不再尝试 → 表格整列空。
            # 现把「空字符串 / 纯空白」视同缺失，继续往下一个别名找。
            if v is not None and str(v).strip():
                out[k] = v
                break
    return out


def _a3_decision_row(s):
    """screened 记录 → 前台「逐条决策」一行（三态 + 元数据）。"""
    d = decision_of(s)
    # review-guard：优先用已存标记；Excel 回写重建的 screened 可能无该字段，
    # 此时从条目本身（标题/摘要）回退重算，保证徽标一致。
    is_rev = bool(s.get("is_review"))
    rev_reason = s.get("review_reason")
    if not is_rev and (s.get("title") or s.get("abstract_snippet")):
        is_rev, rev_reason = is_likely_review(s)
    row = {
        "title": s.get("title"),
        "decision": d,
        # 兼容字段：uncertain 视为宽松纳入（与既有下游语义一致）
        "include": d != DECISION_EXCLUDE,
        "reason": s.get("reason"),
        # review-guard：标记疑似综述/meta，供前台打黄标提醒人工复核
        "is_review": is_rev,
        "review_reason": rev_reason,
        # 文献类型（权威值）：Excel 回传重建的 screened 可能无该字段 → 规则回退预填，
        # 保证前台/导出/A4 三处读到同一值，绝不出现"有的行有类型、有的没有"。
        "doc_type": s.get("doc_type") or rule_doc_type(s)[0],
        "doc_type_source": s.get("doc_type_source") or "rule",
    }
    row.update(_a3_meta(s))
    # 2026-11-27（Rayyan + Covidence 模式）：建议值与冲突标记均为**附加字段**，
    # 只在有值时才写入，既有行形状不变（decision/include/reason 全部保持原语义）。
    _sug = ai_relevance_suggestion(s)
    if _sug is not None:
        row["ai_relevance"] = _sug
    # 2026-12-13：打分依据一并透传到前台（导出「相关性依据」列同源），缺值不写
    _basis = s.get("relevance_basis")
    if _basis is not None:
        row["relevance_basis"] = _basis
    _d2 = s.get("decision_reviewer2")
    if _d2 is not None and str(_d2).strip():
        row["decision_reviewer2"] = _d2
        row["reason_reviewer2"] = s.get("reason_reviewer2")
        row["screening_conflict"] = screening_conflict(s)
        if s.get("conflict_resolved_by"):
            row["conflict_resolved_by"] = s["conflict_resolved_by"]
            row["conflict_resolution_reason"] = s.get("conflict_resolution_reason")
    return row


def _split_exclusion_terms(text):
    """用户排除词输入归一：中英文逗号/分号/换行分隔 → 去空去重小写列表。"""
    if not text:
        return []
    if isinstance(text, (list, tuple, set)):
        raw = [str(x) for x in text]
    else:
        raw = re.split(r"[,，;；\n]+", str(text))
    out, seen = [], set()
    for x in raw:
        v = x.strip().lower()
        if v and v not in seen:
            seen.add(v)
            out.append(v)
    return out


def a3_screening(studies, inclusion_hints=None, exclusion_terms=None):
    _extra_excl = _split_exclusion_terms(exclusion_terms)
    seen = set()
    screened = []
    for s in studies:
        if not isinstance(s, dict):
            continue
        key = (str(s.get("doi") or s.get("title") or "").strip().lower())
        if not key or key in seen:
            continue
        seen.add(key)
        inc, reason = _heuristic_include(s, inclusion_hints, _extra_excl)
        is_rev, rev_reason = is_likely_review(s)
        if is_rev and inc:
            # review-guard：命中综述特征 → 默认排除（从源头不送 A4 抽取，综述本无原始 2×2）。
            # 只降不升：已被启发式剔除的保持其更严的排除理由；人工可在裁决下拉翻回「纳入」
            # （decision_of 显式 decision 优先，翻回即生效），故这是"默认排除"而非硬锁。
            inc = False
            reason = f"review-guard 默认排除：{rev_reason}（如确需此综述请在裁决中翻为纳入）"
        # 文献类型：规则预填（确定性，单一真源见 rule_doc_type），人工在裁决表确认后
        # 该字段成为权威值；A4 只读，不再自行判定类型。
        dt, dt_src = rule_doc_type(s)
        entry = {
            "title": s.get("title"),
            "year": s.get("year"),
            "doi": s.get("doi"),
            "include": inc,
            "reason": reason,
            # review-guard：疑似综述标记（供前台黄徽标 + 默认排除依据，人工裁决优先）
            "is_review": is_rev,
            "review_reason": rev_reason,
            # 规则预填的文献类型（original|review|guideline|protocol|unknown）
            "doc_type": dt,
            "doc_type_source": dt_src,
            # 透传摘要片段，供人工/下载决策判断"是否真相关"
            "abstract_snippet": s.get("abstract_snippet"),
        }
        # 人工裁决所需元数据：刊名/作者/卷期页/研究类型等一并留存
        # （_a3_meta 统一处理两条数据来源的键名差异，见其注释）
        entry.update(_a3_meta(s))
        screened.append(entry)
    return screened, _a3_nha_from_screened(screened)


def _a3_nha_from_screened(screened):
    """从（人工修订后的）screened 列表重建 A3 的 next_human_action 载荷，
    供 override_screened 路径复用（不重跑启发式，避免覆盖人工裁决）。

    三态口径：include / exclude / uncertain，逐条由 decision_of() 推导
    （人工显式 decision 优先）。uncertain = 待人工核验相关性。
    """
    screened = [s for s in (screened or []) if isinstance(s, dict)]
    decs = [decision_of(s) for s in screened]
    n_inc = decs.count(DECISION_INCLUDE)
    n_exc = decs.count(DECISION_EXCLUDE)
    n_uncertain = decs.count(DECISION_UNCERTAIN)
    # review-guard：命中综述特征且被默认排除的篇数（供提示语说明"为何自动剔除"）
    n_rev_excl = sum(1 for s in screened
                     if s.get("is_review") and decision_of(s) == DECISION_EXCLUDE)
    # 文献类型分布（权威值 = 人工确认值优先，缺席则规则预填）——供菜单展示与审计
    ty_dist = {}
    for s in screened:
        t = s.get("doc_type") or rule_doc_type(s)[0]
        ty_dist[t] = ty_dist.get(t, 0) + 1
    n_type_unconfirmed = sum(1 for s in screened
                             if (s.get("doc_type_source") or "rule") == "rule")
    rev_note = (f"其中 {n_rev_excl} 篇疑似综述（review/meta）已被默认排除——综述无原始 2×2 数据，"
                f"如确需保留请在对应行翻为「纳入」；"
                if n_rev_excl else "")
    return {
        "type": "review",
        "prompt": (f"初筛裁决（软停）：去重后 {len(screened)} 篇，"
                   f"纳入 {n_inc} / 剔除 {n_exc} / 低置信 {n_uncertain}。"
                   f"{rev_note}"
                   f"低置信需人工定夺（默认随纳入走，但请复核）。"
                   f"请逐条确认或翻转，重点复核剔除项以防误剔关键研究。"),
        "required": True,
        "gate": "none",
        "summary": {"n_total": len(screened), "n_include": n_inc,
                    "n_exclude": n_exc, "n_uncertain": n_uncertain,
                    "n_review_excluded": n_rev_excl,
                    # 文献类型分布（权威值）+ 未在裁决表确认的篇数（空白单元格）
                    "doc_type_dist": ty_dist,
                    "n_type_unconfirmed": n_type_unconfirmed},
        "decisions": [_a3_decision_row(s) for s in screened],
    }


# ---------------------------------------------------------------------------
# A3 裁决表 Excel 导入/导出（复用 ct-literature 既有模板，不重造）
# ---------------------------------------------------------------------------
def _match_key(doi, title):
    """归一化匹配键（单键）：DOI 优先，缺则回退归一化标题。与 ct-literature
    export_xlsx._norm_doi/_norm_title 口径一致。供导出侧单键 attach 用。"""
    if doi:
        return ("doi", str(doi).strip().lower())
    if title:
        return ("title", " ".join(str(title).strip().lower().split()))
    return None


def _match_keys(doi, title):
    """归一化匹配键（多键列表）：DOI 与标题各自独立成键。

    上传解析时 works 表可能只暴露「标题」（早期模板无 DOI 列），而基线
    decisions 带 DOI —— 两套键空间若不相交会 matched=0。改为任一键命中即
    匹配，彻底消除该问题。
    """
    keys = []
    if doi:
        keys.append(("doi", str(doi).strip().lower()))
    if title:
        keys.append(("title", " ".join(str(title).strip().lower().split())))
    return keys


_DECISION_ALIAS = {
    "纳入": "include", "包含": "include", "in": "include", "include": "include",
    "剔除": "exclude", "排除": "exclude", "ex": "exclude", "exclude": "exclude",
    "低置信": "uncertain", "不确定": "uncertain", "un": "uncertain",
    "uncertain": "uncertain",
}

# 导出显示标签（2026-12-14）：下拉只给当前界面语言的三项，预填值同步转成同一
# 语言的标签，避免英文 internal 值在中文三项下拉中触发校验红标。
# 回读端 _norm_decision 中英别名都认，故不影响裁决准确性与上传解析。
_DECISION_LABEL_ZH = {"include": "纳入", "exclude": "排除", "uncertain": "低置信"}
_DECISION_LABEL_EN = {"include": "include", "exclude": "exclude", "uncertain": "uncertain"}


def _decision_display(v, labels):
    """导出单元格显示值：canonical → 当前语言标签；未识别值原样保留。"""
    if v is None:
        return ""
    d = _norm_decision(v)
    return labels.get(d, v) if d else v


def _norm_decision(v):
    """把 Excel 单元格里的裁决值归一为 include/exclude/uncertain，无法识别返回 None。"""
    if v is None:
        return None
    return _DECISION_ALIAS.get(str(v).strip())


def _hdr_idx(idx, names):
    for n in names:
        if n in idx:
            return idx[n]
    return None


def _load_merged_works(session_dir):
    """递归找 .merged.json，返回其 works[]（ct-literature 全字段底表）。"""
    session_dir = os.path.abspath(session_dir)
    import glob
    candidates = [os.path.join(session_dir, ".merged.json")]
    candidates += sorted(glob.glob(os.path.join(session_dir, "**", ".merged.json"),
                                   recursive=True))
    for p in candidates:
        if os.path.isfile(p):
            try:
                d = json.load(open(p, encoding="utf-8"))
                ws = d.get("works") or []
                if ws:
                    return ws
            except Exception:  # noqa: BLE001
                continue
    return []


def _doc_type_cell_for_export(work, decision, lang="zh"):
    """导出表「文献类型确认」列的预填单元格值（显示标签，人工可读）。

    优先级：work 全字段过规则（含 pub_types，信号最全）→ decision 已存 doc_type
    （A3 阶段算好的）→ 规则回退。unknown 照实写「不确定」，明确交人工定夺——
    预填空着等于让用户从零填，规则就白跑了。
    """
    src = work if isinstance(work, dict) else {}
    d = decision if isinstance(decision, dict) else {}
    dt = rule_doc_type(src)[0] if src else DOC_TYPE_UNKNOWN
    if dt == DOC_TYPE_UNKNOWN:
        _dt_d = d.get("doc_type")
        if _dt_d in DOC_TYPE_ORDER and _dt_d != DOC_TYPE_UNKNOWN:
            dt = _dt_d
    labels = DOC_TYPE_LABELS_EN if str(lang).startswith("en") else DOC_TYPE_LABELS
    return labels.get(dt) or labels[DOC_TYPE_UNKNOWN]


def export_screening_xlsx(session_path, out_path, lang="zh"):
    """导出**合并节点（A2「文献集」）**为一张 xlsx：检索结果 + 裁决/理由/文献类型确认列。

    用户裁定（2026-09-10）：A2 检索 与 A3 初筛合并 → **单节点、单表**。底表取 A2
    `stage_result.studies`（**本会话当次检索结果**，权威），**不读**共享的
    `.merged.json`（同目录多会话共用、会被后跑覆盖，易张冠李戴）；叠加本节点
    `nha.decisions` 的「裁决/理由」与规则预填的「文献类型确认」列。

    复用 ct-literature/scripts/export_xlsx（用户指定的「原先设计好的 excel」），
    不重造模板。返回 (out_path, n_works)。
    """
    from fullflow import FullflowSession
    _labels = _DECISION_LABEL_ZH if not str(lang).startswith("en") else _DECISION_LABEL_EN
    sess = FullflowSession.load(session_path)
    st = _a2_stage_of(sess)
    sr = (st or {}).get("stage_result") or {}
    nha = (st or {}).get("next_human_action") or {}
    decisions = nha.get("decisions") or []
    if not decisions:
        # 兼容旧会话（A2/A3 尚未合并）：decisions 仍挂在 A3 阶段的 await 载荷上
        await_blk = ((sess.data.get("last_view") or {}).get("fullflow") or {}).get("await") or {}
        if await_blk.get("stage_id") == A3_LEGACY:
            decisions = (await_blk.get("nha") or {}).get("decisions") or []
    if not decisions:
        raise ValueError("当前会话无裁决数据（decisions 为空），无法导出合并表")
    # 底表 works = 本会话 A2 检索结果（含摘要/作者/刊名等全字段），按 doi/title 匹配 decisions
    works = sr.get("studies") or []
    if not works:
        await_blk = ((sess.data.get("last_view") or {}).get("fullflow") or {}).get("await") or {}
        works = ((await_blk.get("stage_result") or {}).get("studies")) or []
    dec_by_key = {}
    for d in decisions:
        k = _match_key(d.get("doi"), d.get("title"))
        if k:
            dec_by_key[k] = d
    ct_decisions = []
    used = set()
    for w in works:
        k = _match_key(w.get("doi"), w.get("title"))
        if k and k in dec_by_key and k not in used:
            used.add(k)
            d = dec_by_key[k]
            ct_decisions.append({
                "title": w.get("title"),
                "doi": w.get("doi"),
                "decision": _decision_display(d.get("decision") or decision_of(d), _labels),
                "reason": d.get("reason") or "",
                # 文献类型预填：以底层 work 全字段（含 pub_types）过规则；规则无从判
                # （unknown）而 A3 已有值时沿用 A3 值，绝不留空让人重填。
                "doc_type": _doc_type_cell_for_export(w, d, lang),
            })
    # 兜底：底表为空或匹配不到时，直接以 decisions 为 works（至少能导出裁决）
    if not ct_decisions:
        ct_decisions = [{"title": d.get("title"), "doi": d.get("doi"),
                         "decision": _decision_display(d.get("decision") or decision_of(d), _labels),
                         "reason": d.get("reason") or "",
                         "doc_type": _doc_type_cell_for_export(None, d, lang)}
                        for d in decisions]
        # 2026-12-13：兜底路径此前只重建 title/doi，把裁决行里已有的相关性分数与
        # 依据丢了 → 导出的「相关性 / 相关性依据」两列恒空。按用户裁定「改调用而非
        # 删列」，此处从 decisions 回填这两个字段（值本来就在，不能丢）。
        works = [{"title": d.get("title"), "doi": d.get("doi"),
                  "relevance_score": ai_relevance_suggestion(d),
                  "relevance_basis": d.get("relevance_basis")}
                 for d in decisions]
    # 懒加载 ct-literature 导出模块（不硬依赖，跨技能复用）
    # 兼容 SkillHub 安装命名（ct-literature__skillhub）：经 cc.resolve_skill_dir 解析。
    _ct = _ct_scripts_dir()
    if _ct not in sys.path:
        sys.path.insert(0, _ct)
    import export_xlsx as ex  # noqa: F401  (懒加载；import 失败即抛，由端点捕获)
    cov = nha.get("coverage") or sr.get("coverage") or {}
    meta = {"topic": sess.data.get("topic", ""), "total": len(works),
            "query": cov.get("translated_query") or cov.get("query"),
            "by_source": cov.get("by_source"),
            "search_status": cov.get("search_status"),
            "max_results": cov.get("max_results"),
            "year_from": cov.get("year_from"),
            "stage": A2}
    # 裁决列下拉：只给当前界面语言的三项（2026-12-14，用户裁定不再混列六项）。
    # 预填值已由 _decision_display 转成同一语言标签；回读端 _norm_decision 中英
    # 别名都认，切换语言/人工改填都不会影响裁决归一结果。
    decision_options = list(_labels.values())
    # 附加列「文献类型确认」（D17-A）：规则预填 → 人工在此列确认/改判 → 回传成
    # 权威 doc_type，A4 只读。扩展位在 ct-literature export_xlsx 侧（通用、向后兼容）。
    doc_type_options = (list(DOC_TYPE_LABELS.values())
                        + list(DOC_TYPE_LABELS_EN.values())
                        + list(DOC_TYPE_ORDER))
    decision_extra = [{
        "key": "doc_type",
        "label": "col.doc_type_confirmed",
        "width": 16,
        "options": doc_type_options,
        "error_message": "请从下拉选择文献类型：原创研究 / 综述·Meta / 指南·共识 / 研究方案 / 不确定",
    }]
    _dec_err = ("请从下拉选择：纳入 / 排除 / 低置信" if _labels is _DECISION_LABEL_ZH
                else "Select one: include / exclude / uncertain")
    ex.export_workbook({"count": len(works), "works": works, "meta": meta},
                       out_path, lang=lang, decisions=ct_decisions,
                       decision_options=decision_options,
                       decision_extra=decision_extra,
                       decision_error_message=_dec_err)
    return out_path, len(works)


def _a2_stage_of(sess):
    """取 A 块信封里的 A2 stage 条目（无则 None）。"""
    env = ((sess.data.get("blocks") or {}).get("A") or {}).get("envelope") or {}
    for st in env.get("stages") or []:
        if (st.get("stage") or {}).get("id") == A2:
            return st
    return None


def _a2_payload_of(sess):
    """返回 (studies, coverage)：A2 的检索结果与覆盖信息。"""
    st = _a2_stage_of(sess)
    if not st:
        return [], {}
    sr = st.get("stage_result") or {}
    nha = st.get("next_human_action") or {}
    return (sr.get("studies") or []), (nha.get("coverage") or sr.get("coverage") or {})


def _a3_legacy_guard(sess):
    """旧会话兼容：A2/A3 合并前，A3 阶段的 await 载荷仍可能持有 screened/decisions。"""
    await_blk = ((sess.data.get("last_view") or {}).get("fullflow") or {}).get("await") or {}
    return await_blk if await_blk.get("stage_id") == A3_LEGACY else {}


def parse_screening_xlsx(xlsx_path, current_decisions):
    """解析上传的裁决表（ct-literature 模板，含裁决/理由/文献类型确认列）。

    以 current_decisions 为基线（保留元数据），按 DOI/标题匹配覆盖「裁决/理由/
    文献类型」。类型列非空即视为**人工确认值**（权威），并留下 doc_type_rule
    作规则预填的对照，供审计「人工改判了几篇」；列空则沿用基线规则预填。
    非法类型值（既非下拉标签也非 internal 值）→ 直接报错，不前进。

    返回 (screened, stats)。stats: {matched, updated, unmatched, total,
    type_confirmed, type_changed, type_blank}。
    screened 为完整决策行列表（含元数据 + include 派生），可直接喂 override_screened。
    """
    import openpyxl
    wb = openpyxl.load_workbook(xlsx_path, read_only=True, data_only=True)
    # 优先找含「裁决」表头的 sheet
    target = None
    for ws in wb.worksheets:
        rows = ws.iter_rows(values_only=True)
        try:
            hdr = next(rows)
        except StopIteration:
            continue
        if hdr and any(isinstance(h, str) and "裁决" in h for h in hdr):
            target = (hdr, rows)
            break
    if target is None and wb.worksheets:
        ws = wb.worksheets[0]
        rows = ws.iter_rows(values_only=True)
        hdr = next(rows)
        target = (hdr, rows)
    if target is None:
        raise ValueError("上传的 xlsx 无工作表")
    hdr, rows = target
    idx = {str(h).strip(): i for i, h in enumerate(hdr) if h is not None}
    i_doi = _hdr_idx(idx, ["doi", "DOI", "DOI/PMID"])
    i_title = _hdr_idx(idx, ["标题", "title", "Title"])
    i_dec = _hdr_idx(idx, ["裁决", "决策", "decision", "Decision"])
    i_reason = _hdr_idx(idx, ["理由", "reason", "Reason"])
    # 文献类型确认列（D17-A）：旧版模板可能没有 → 缺席即视为"未确认"，
    # 沿用基线规则预填，不报错（向后兼容旧导出表）。
    i_dtype = _hdr_idx(idx, ["文献类型确认", "类型确认", "Confirmed type",
                             "doc_type", "doc type"])
    # 上传表：每个单元格行按 DOI/标题各生成一个匹配键（多键）→ (decision, reason)
    # 用 _match_keys 而非 _match_key：早期模板若无 DOI 列、仅标题，仍能与带 DOI
    # 的基线 decisions 命中，杜绝「两套键空间不相交 → matched=0」。
    upload_by_key = {}
    bad_types = []
    for r in rows:
        if r is None:
            continue
        doi = r[i_doi] if (i_doi is not None and i_doi < len(r)) else None
        title = r[i_title] if (i_title is not None and i_title < len(r)) else None
        dec_raw = r[i_dec] if (i_dec is not None and i_dec < len(r)) else None
        reason = r[i_reason] if (i_reason is not None and i_reason < len(r)) else None
        dt_raw = r[i_dtype] if (i_dtype is not None and i_dtype < len(r)) else None
        dt_txt = "" if dt_raw is None else str(dt_raw).strip()
        dt_val = _norm_doc_type(dt_raw)
        # 非空但认不出 → 记下（含行定位），最终一次性报错，不静默当"未填"
        if dt_txt and dt_val is None:
            bad_types.append({
                "title": ("" if title is None else str(title))[:60],
                "doi": "" if doi is None else str(doi),
                "value": dt_txt})
        val = {"decision": _norm_decision(dec_raw),
               "reason": "" if reason is None else str(reason).strip(),
               # None = 单元格空 → 未确认（沿用基线）；否则为人工确认值
               "doc_type": dt_val,
               "doc_type_raw": dt_txt}
        for k in _match_keys(doi, title):
            upload_by_key[k] = val
    if bad_types:
        _ex = "；".join(f"第{i + 1}处「{b['title']}」= {b['value']}"
                        for i, b in enumerate(bad_types[:5]))
        raise ValueError(
            "文献类型列存在无法识别的取值（%d 处）：%s。"
            "请从下拉选择：原创研究 / 综述·Meta / 指南·共识 / 研究方案 / 不确定"
            "（或留空＝沿用规则预填）" % (len(bad_types), _ex))
    # 合并：基线（保留元数据）+ 上传覆盖裁决/理由；基线任一匹配键命中即视为匹配
    screened = []
    n_matched = n_updated = 0
    n_type_confirmed = n_type_changed = n_type_blank = 0
    base_keys = set()
    for d in current_decisions:
        base_keys.update(_match_keys(d.get("doi"), d.get("title")))
    for d in current_decisions:
        entry = dict(d)
        hit = None
        for k in _match_keys(d.get("doi"), d.get("title")):
            if k in upload_by_key:
                hit = upload_by_key[k]
                break
        if hit is not None:
            n_matched += 1
            if hit["decision"] and hit["decision"] != entry.get("decision"):
                entry["decision"] = hit["decision"]
                n_updated += 1
            if hit["reason"]:
                entry["reason"] = hit["reason"]
            # 文献类型：表内非空 = 人工确认值（权威）。留 doc_type_rule 作规则预填
            # 的对照 → 可审计「人工改判了几篇」，也便于回溯规则是否偏了。
            rule_val = entry.get("doc_type") or rule_doc_type(entry)[0]
            entry["doc_type_rule"] = rule_val
            if hit.get("doc_type"):
                entry["doc_type"] = hit["doc_type"]
                entry["doc_type_source"] = "human"
                entry["doc_type_confirmed"] = True
                n_type_confirmed += 1
                if hit["doc_type"] != rule_val:
                    entry["doc_type_changed"] = True
                    n_type_changed += 1
            else:
                # 单元格留空 = 未确认 → 沿用规则预填（不拦流程，但要看得见）
                entry["doc_type"] = rule_val
                entry["doc_type_source"] = "rule"
                entry["doc_type_confirmed"] = False
                n_type_blank += 1
        else:
            # 上传表未覆盖到的基线行：类型保持规则预填，标记未确认
            entry["doc_type"] = entry.get("doc_type") or rule_doc_type(entry)[0]
            entry["doc_type_source"] = entry.get("doc_type_source") or "rule"
            entry["doc_type_confirmed"] = False
        screened.append(entry)
    # 规整：补 include 派生字段（下游语义：uncertain/exclude 均按需）
    for s in screened:
        s["include"] = decision_of(s) != DECISION_EXCLUDE
    unmatched = sum(1 for k in upload_by_key if k not in base_keys)
    # 整表零匹配 = 上传的不是本会话的裁决表，或标题/DOI 列被改动导致键空间不相交。
    # 报错不前进：静默 matched=0 会让用户以为"改完了、已生效"，实际一条都没回写。
    if screened and n_matched == 0:
        raise ValueError(
            "上传表与当前裁决清单无任何匹配（0/%d）：可能上传了其他会话的裁决表，"
            "或「标题 / DOI」列被改动。请确认后重新上传。" % len(screened))
    stats = {"matched": n_matched, "updated": n_updated,
             "unmatched": unmatched, "total": len(screened),
             "type_confirmed": n_type_confirmed, "type_changed": n_type_changed,
             "type_blank": n_type_blank,
             # DOI 列是否存在（旧模板无此列时回退标题匹配，可见性优于猜测）
             "doi_column": i_doi is not None}
    return screened, stats


def parse_screening_to_studies(xlsx_path):
    """把裁决表 xlsx 直接解析成 studies 清单（数据获取「从裁决表开始」用）。

    与 parse_screening_xlsx 的区别（不要混用）：
      - 那个函数必须**已有会话基线 decisions**，按 DOI/标题把人工改判覆盖回去，
        且整表零匹配会报错——服务于「回写本会话裁决」。
      - 本函数**无基线**：用户手里只有一张裁决表（可能来自别的会话/别的工具），
        要凭它列出的文献去 MySQL 共享 PDF 库捞全文，故逐行读成 study，
        只做「排除 → 丢弃，其余 → 纳入候选」的过滤，零匹配也不报错（由端点判空）。

    列名兼容 ct-literature 裁决表模板（中英双语）与常见简表：
      DOI / DOI/PMID / PMID / 标题 / title / 作者 / Authors / 年份 / Year /
      期刊 / Journal / 裁决 / Decision / 理由 / Reason / 文献类型确认。
    DOI/PMID 同列时按值判别：纯数字视为 PMID，否则视为 DOI。

    返回 (studies, stats)：
      studies: [{doi, pmid, title, authors, year, journal, decision, reason,
                 doc_type, source:"screening_upload"}, ...]
      stats: {total, included, excluded, with_doi, with_pmid, with_title}
    """
    import openpyxl
    wb = openpyxl.load_workbook(xlsx_path, read_only=True, data_only=True)
    target = None
    for ws in wb.worksheets:
        rows = ws.iter_rows(values_only=True)
        try:
            hdr = next(rows)
        except StopIteration:
            continue
        if hdr and any(isinstance(h, str) and "裁决" in h for h in hdr):
            target = (hdr, rows)
            break
    if target is None and wb.worksheets:
        rows = wb.worksheets[0].iter_rows(values_only=True)
        try:
            target = (next(rows), rows)
        except StopIteration:
            target = None
    if target is None:
        raise ValueError("上传的 xlsx 无工作表或表头")

    hdr, rows = target
    idx = {str(h).strip(): i for i, h in enumerate(hdr) if h is not None}
    i_doi = _hdr_idx(idx, ["DOI/PMID", "DOI", "doi", "DOI(PMID)"])
    i_pmid = _hdr_idx(idx, ["PMID", "pmid"])
    i_title = _hdr_idx(idx, ["标题", "title", "Title", "题名"])
    i_auth = _hdr_idx(idx, ["作者", "Authors", "authors"])
    i_year = _hdr_idx(idx, ["年份", "Year", "year"])
    i_journal = _hdr_idx(idx, ["期刊", "Journal", "publication", "Publication"])
    i_dec = _hdr_idx(idx, ["裁决", "决策", "decision", "Decision"])
    i_reason = _hdr_idx(idx, ["理由", "reason", "Reason"])
    i_dtype = _hdr_idx(idx, ["文献类型确认", "类型确认", "Confirmed type", "doc_type"])

    def cell(r, i):
        return r[i] if (i is not None and i < len(r)) else None

    def text(v):
        return "" if v is None else str(v).strip()

    studies = []
    stats = {"total": 0, "included": 0, "excluded": 0,
             "with_doi": 0, "with_pmid": 0, "with_title": 0}
    for r in rows:
        if r is None or not any(x is not None and str(x).strip() for x in r):
            continue
        stats["total"] += 1
        dec = _norm_decision(cell(r, i_dec))
        if dec == DECISION_EXCLUDE:
            stats["excluded"] += 1
            continue
        stats["included"] += 1
        doi = text(cell(r, i_doi))
        pmid = text(cell(r, i_pmid))
        if doi and not pmid and doi.isdigit():
            pmid, doi = doi, ""
        title = text(cell(r, i_title))
        if doi:
            stats["with_doi"] += 1
        if pmid:
            stats["with_pmid"] += 1
        if title:
            stats["with_title"] += 1
        if not (doi or pmid or title):
            continue
        studies.append({
            "doi": doi, "pmid": pmid, "title": title,
            "authors": text(cell(r, i_auth)),
            "year": text(cell(r, i_year)),
            "journal": text(cell(r, i_journal)),
            "decision": dec or DECISION_INCLUDE,
            "reason": text(cell(r, i_reason)),
            "doc_type": _norm_doc_type(cell(r, i_dtype)) or "",
            "source": "screening_upload",
        })
    return studies, stats


def apply_screening_upload(session_path, screened):
    """把上传解析后的裁决应用到当前会话（合并节点 A2「文献集」）：
    1) 更新该节点软停快照的 decisions（对话菜单 / 前端立即可见）；
    2) 记录一条 revised 决策（sticky：后续 approved 经 override_screened 生效）。
    不前进流程，回到该节点软停供复核。返回更新后的 FullflowSession。

    兼容旧会话：A2/A3 合并前快照可能停在 A3.screening —— 此时按 A3 处理。
    """
    from fullflow import FullflowSession
    sess = FullflowSession.load(session_path)
    # 工作台读取的 canonical 位置是 last_view.fullflow.await（与 build_state 同源）；
    # data["await"] 作为兼容位置一并更新，避免两处漂移。
    lv_await = (((sess.data.get("last_view") or {}).get("fullflow") or {}).get("await") or {})
    legacy_await = sess.data.get("await") or {}
    sid = lv_await.get("stage_id") or legacy_await.get("stage_id")
    if sid not in (A2, A3_LEGACY):
        raise ValueError("当前不在文献集节点（A2），无法应用 Excel 上传（stage_id=%s）" % sid)
    base_nha = lv_await.get("nha") or legacy_await.get("nha") or {}
    if sid == A2:
        # 合并节点：只替换裁决段，保留原检索覆盖段（coverage / search_strategy）
        _sn = _a3_nha_from_screened(screened)
        new_nha = {**base_nha, "summary": _sn.get("summary") or {},
                   "decisions": _sn.get("decisions") or []}
    else:
        new_nha = _a3_nha_from_screened(screened)
    # 与 export_screening_xlsx / build_state 同源：nha 是 await 的顶层键（与 stage_result 并列）
    if lv_await:
        lv_await["nha"] = new_nha
        sess.data["last_view"]["fullflow"]["await"] = lv_await
    if legacy_await:
        legacy_await["nha"] = new_nha
        sess.data["await"] = legacy_await
    # 同步写回阶段快照的 screened，保证下游 A4 与 Excel 导出读到同一份裁决
    env = ((sess.data.get("blocks") or {}).get("A") or {}).get("envelope") or {}
    for st in env.get("stages") or []:
        if (st.get("stage") or {}).get("id") == sid:
            sr = st.setdefault("stage_result", {})
            sr["screened"] = screened
            sr["n_screened"] = len(screened)
    sess.record_decision({
        "stage_id": sid, "action": "revised",
        "revision": {"screened": screened},
        "note": "Excel 上传更新裁决", "decided_by": "workbench",
    })
    sess.save()
    return sess


# ---------------------------------------------------------------------------
# A4 提取 + 🔴 extraction_review 红线闸（本地强执）
# ---------------------------------------------------------------------------
def _parse_extraction(extraction_table):
    if isinstance(extraction_table, list):
        return extraction_table
    if isinstance(extraction_table, str) and extraction_table.strip():
        try:
            return json.loads(extraction_table)
        except json.JSONDecodeError:
            # 退化：按行拆分，标记待结构化
            return [{"raw": ln} for ln in extraction_table.strip().splitlines() if ln.strip()]
    return []


# ---------------------------------------------------------------------------
# 工作台「我已备好原始数据」快速通道：CSV / Excel → extracted_rows
# ---------------------------------------------------------------------------
def parse_raw_csv(path, text=None):
    """解析用户自备的原始数据表（CSV / .xlsx / .xls，或直接粘贴的 text）为 Block B 可直接消费的
    extracted_rows（规范化字段 ai/bi/ci/di 或 te/sete + study）。

    支持中英文列名，兼容两种 2×2 布局：
      - 事件/非事件布局：ai=实验组事件, bi=实验组非事件, ci=对照组事件, di=对照组非事件
        （与 pdf_extractor / _norm_b1_rows 一致：n_exp = ai+bi）
      - 事件/总数布局：ai=实验组事件, bi=实验组总数（含事件）… 此时自动换算 bi = 总数 - ai
    亦支持预计算效应量列 te / sete（效力量直接进 B1 合并）。
    无 pandas 时退化到标准库 csv（仅支持 .csv）。返回 list[dict]。
    """
    low = str(path).lower()
    df = None
    try:
        import pandas as pd  # 懒加载：仅 fast-path 用，缺失不影响主流程
        if text is not None:
            import io as _io
            df = pd.read_csv(_io.StringIO(text), sep=None, engine="python")
        elif low.endswith((".xlsx", ".xls")):
            df = pd.read_excel(path)
        else:
            df = pd.read_csv(path)
    except Exception:
        import csv as _csv, io as _io
        if text is not None:
            df = list(_csv.DictReader(_io.StringIO(text)))
        else:
            with open(path, "r", encoding="utf-8-sig", errors="replace") as f:
                df = list(_csv.DictReader(f))
    if df is None:
        return []

    # 列名标准化（小写、去空格）映射
    if isinstance(df, list):
        cols = {str(c).strip().lower(): c for c in (df[0].keys() if df else [])}
        rows_in = df
    else:
        cols = {str(c).strip().lower(): c for c in df.columns}
        rows_in = df.to_dict(orient="records")

    def _pick(*names):
        for n in names:
            if n in cols:
                return cols[n]
        return None

    study_c = _pick("study", "stid", "slab", "label", "study_id", "研究", "研究名称", "文献", "标题")
    # 试验组 / 实验组 两种写法都兼容（临床试验常用「试验组」，实验学科常用「实验组」）
    ai_c = _pick("ai", "a_e", "event_e", "trt_event", "events_exp",
                 "试验组事件", "事件_试验", "实验组事件", "事件_实验")
    bi_c = _pick("bi", "b_e", "nonevent_e", "n_e", "sample_e", "total_e", "trt_n", "n_exp",
                 "试验组样本", "试验组总数", "试验组样本量", "样本_试验", "试验组非事件", "非事件_试验",
                 "实验组样本", "实验组总数", "实验组样本量", "样本_实验",
                 "实验组非事件", "非事件_实验")
    ci_c = _pick("ci", "c_e", "event_c", "ctrl_event", "事件_对照", "对照组事件")
    di_c = _pick("di", "d_e", "nonevent_c", "n_c", "sample_c", "total_c", "ctrl_n", "n_ctrl",
                 "对照组样本", "样本_对照", "对照组总数", "对照组样本量",
                 "对照组非事件", "非事件_对照")
    te_c = _pick("te", "yi", "effect", "效应量", "对数效应量")
    se_c = _pick("sete", "sei", "se", "标准误", "标准误se")
    # ---- 连续结局（MD / SMD）：契约默认列 mean_exp/sd_exp/n_exp/mean_ctrl/sd_ctrl/n_ctrl ----
    # 2026-09-17 新增：此前只支持 2×2 与 te/sete，用户按 MD/SMD 自备「均值±标准差」表时
    # 无法解析（首页示例也就无从随效应量变化）。此处按名字归一，值原样产出交给 R 引擎
    # （escalc/metacont，sm=MD/SMD）—— block_b._norm_b1_rows 对未知列原样透传。
    import math as _m
    me_c = _pick("mean_exp", "mean_e", "meane", "mean1", "group1_mean",
                 "试验组均值", "实验组均值", "均值_试验", "均值_实验")
    sd1_c = _pick("sd_exp", "sd_e", "sde", "sd1", "group1_sd",
                  "试验组标准差", "实验组标准差", "标准差_试验", "标准差_实验")
    ne_c = _pick("n_exp", "n_e", "n1", "group1_n",
                 "试验组样本量", "实验组样本量", "样本量_试验", "样本量_实验")
    mc_c = _pick("mean_ctrl", "mean_c", "meanc", "mean2", "group2_mean", "对照组均值", "均值_对照")
    sd2_c = _pick("sd_ctrl", "sd_c", "sdc", "sd2", "group2_sd", "对照组标准差", "标准差_对照")
    nc_c = _pick("n_ctrl", "n_c", "n2", "group2_n", "对照组样本量", "样本量_对照")
    # ---- 生存结局（HR）：hr +（se | ci_low/ci_high）→ 换算为对数尺度 te/sete ----
    hr_c = _pick("hr", "hazard_ratio", "hr值", "风险比", "adj_hr", "hr_adj", "调整hr")
    loghr_c = _pick("loghr", "log_hr", "lnhr", "对数风险比")
    lo_c = _pick("ci_low", "ci_lower", "lower", "lower95", "ll", "lcl",
                 "下限", "ci下限", "95ci_low", "ci_low95", "ci_low_95")
    hi_c = _pick("ci_high", "ci_upper", "upper", "upper95", "ul", "ucl",
                 "上限", "ci上限", "95ci_high", "ci_high95", "ci_high_95")

    # bi/di 是否为「总数」而非「非事件」：列名含 total/n/样本/总数 → 总数布局
    def _is_total(colname):
        if not colname:
            return False
        return any(k in colname for k in ("total", "n_", "样本", "总数", "sample"))
    bi_is_total = _is_total(bi_c)
    di_is_total = _is_total(di_c)

    def _num(v):
        if v is None:
            return None
        if isinstance(v, (int, float)):
            return float(v) if v == v else None
        s = str(v).strip().replace(",", "")
        if s == "":
            return None
        try:
            return float(s)
        except ValueError:
            return None

    out = []
    for i, r in enumerate(rows_in):
        study = str(r.get(study_c, "") or f"S{i + 1}").strip() or f"S{i + 1}"
        ai, ci = _num(r.get(ai_c)) if ai_c else None, _num(r.get(ci_c)) if ci_c else None
        bi, di = _num(r.get(bi_c)) if bi_c else None, _num(r.get(di_c)) if di_c else None
        te, se = _num(r.get(te_c)) if te_c else None, _num(r.get(se_c)) if se_c else None
        row = {"study": study}
        if ai is not None and ci is not None and bi is not None and di is not None:
            if bi_is_total:
                bi = bi - ai
            if di_is_total:
                di = di - ci
            if bi < 0 or di < 0:
                continue
            row.update({"ai": ai, "bi": bi, "ci": ci, "di": di})
            out.append(row)
        elif (me_c and sd1_c and ne_c and mc_c and sd2_c and nc_c
              and all(_num(r.get(c)) is not None
                      for c in (me_c, sd1_c, ne_c, mc_c, sd2_c, nc_c))):
            # 连续结局（MD / SMD）：按契约默认列名产出，交给 R 引擎
            row.update({
                "mean_exp": _num(r.get(me_c)), "sd_exp": _num(r.get(sd1_c)),
                "n_exp": _num(r.get(ne_c)),
                "mean_ctrl": _num(r.get(mc_c)), "sd_ctrl": _num(r.get(sd2_c)),
                "n_ctrl": _num(r.get(nc_c)),
            })
            out.append(row)
        elif hr_c and _num(r.get(hr_c)) and _num(r.get(hr_c)) > 0:
            # 生存结局（HR）：换算到对数尺度 TE=ln(HR)；SE 优先用显式 se/sete，
            # 否则由 95% CI 反推（SE = (ln UL − ln LL) / 2·1.96）。
            hr_v = _num(r.get(hr_c))
            se_v = _num(r.get(se_c)) if se_c else None
            lo_v = _num(r.get(lo_c)) if lo_c else None
            hi_v = _num(r.get(hi_c)) if hi_c else None
            if se_v is None and lo_v and hi_v and lo_v > 0 and hi_v > lo_v:
                se_v = (_m.log(hi_v) - _m.log(lo_v)) / (2 * 1.959964)
            if se_v and se_v > 0:
                row.update({"te": _m.log(hr_v), "sete": se_v, "hr": hr_v})
                out.append(row)
        elif (loghr_c and _num(r.get(loghr_c)) is not None
              and se_c and _num(r.get(se_c)) is not None):
            # 已给「对数 HR + 标准误」的表格：直接透传
            row.update({"te": _num(r.get(loghr_c)), "sete": _num(r.get(se_c))})
            out.append(row)
        elif te is not None and se is not None:
            row.update({"te": te, "sete": se})
            out.append(row)
    return out


def a4_seed_from_pdfs(pdf_paths, pdf_dir=None, effect_type=None, studies=None,
                      skip_keys=None):
    """从用户上传的若干 PDF 直接抽取 2×2 表，构造 A4 结果（含逐篇 per_doc）。

    effect_type（2026-12-10）：数据提取 tab 传入本批统一效应量类型时，抽取走
    coarse 模式并把全量候选一并带给审核表；不传则维持 fine（只出严格抽取行）。
    studies（2026-12-14）：与 pdf_paths 等长的 study 列表（含真实 DOI/PMID），
    用于抽取结果写 MySQL 主表时算 dedup_key；无 studies 时按文件content-derived key 入库。
    skip_keys（2026-12-14）：命中 MySQL 抽取结果主表的篇目 index 集合 → 跳过真抽取
    （保留 PDF 占位、status=extracted 由调用方回填库内结果），避免重复抓取。

    供工作台「我已备好全文 PDF」快速通道：把上传的 PDF 落盘到 A4 缓存目录后，
    用与 a4_stream 相同的 pdf_extractor 抽取，返回与 a4_stream 同构的 a4_result
    （extracted_rows / per_doc / 计数）。缺 pdf_extractor 时优雅降级：PDF 仍落盘、
    per_doc 标 needs_upload 待人工补抽取。
    """
    try:
        import pdf_extractor  # noqa: F401
    except Exception:  # noqa: BLE001
        pdf_extractor = None
    if pdf_dir is None:
        pdf_dir = A4_PDF_CACHE_DIR
    os.makedirs(pdf_dir, exist_ok=True)

    per_doc, extracted_rows, review_rows, fetch_log = [], [], [], []
    total = len(pdf_paths)
    n_ext = 0
    for i, src in enumerate(pdf_paths):
        src = str(src)
        _study = (studies[i] if studies and i < len(studies) and isinstance(studies[i], dict)
                  else {})
        title = _study.get("title") or (os.path.splitext(os.path.basename(src))[0] or f"doc{i + 1}")
        stem = "up_%d_%s" % (i + 1, re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "_", title)[:40].strip("_") or f"doc{i + 1}")
        dst = os.path.join(pdf_dir, stem + ".pdf")
        try:
            shutil.copyfile(src, dst)
        except Exception:  # noqa: BLE001
            dst = src  # 复制失败则直接用原路径（仍在本地）
        status, rows, reason, err, cands = "needs_upload", [], None, None, []
        doc_info = None
        if skip_keys and i in skip_keys:
            # MySQL 主表命中：不调用 pdf_extractor（不真正抓取），结果由调用方回填
            status = "extracted"
            reason = "MySQL 主表已有结果（待回填）"
        elif pdf_extractor is not None:
            rows, tworows, n_cand, err, cands, doc_info = _extract_pdf_pooled(
                dst, pdf_extractor, effect_type)
            # 类型一律不作门（2026-09-10）：人工已确认文献类型，此处只抽取 + 标注。
            # doc_info.type_notice 是给 🔴 闸位的**提示**，不是排除依据。
            tworows = [r for r in rows if all(r.get(k) is not None for k in ("ai", "bi", "ci", "di"))]
            eff_rows = [dict(r, TE=r.get("te"), seTE=r.get("sete")) for r in rows
                        if r.get("te") is not None and r.get("sete") is not None
                        and str(r.get("anchor") or "").startswith("p")
                        and "table#" in str(r.get("anchor") or "")]
            extracted_rows.extend(tworows)
            extracted_rows.extend(eff_rows)
            review_rows.extend(rows)
            n_ext += len(tworows) + len(eff_rows)
            if err:
                reason = "PDF 抽取失败：%s" % err
            else:
                # 无错误时，把类型提示当 reason 透出（供闸位提示，非排除）
                reason = (doc_info or {}).get("type_notice") or None
            status = "extracted"
            fetch_log.append({"title": title, "pdf": dst, "n_rows": len(rows),
                              "n_tworows": len(tworows),
                              "doc_type": (doc_info or {}).get("type"),
                              "gate": "pass_uploaded"})
        else:
            reason = "pdf_extractor 不可用（缺 fitz/pdfplumber），PDF 已落盘待补抽取"
        per_doc.append({
            "index": i, "title": title, "doi": _study.get("doi"), "status": status,
            "reason": reason, "pdf": dst, "rows": rows, "candidates": cands,
            "n_rows": len(rows), "n_tworows": len([r for r in rows
                if all(r.get(k) is not None for k in ("ai", "bi", "ci", "di"))]),
            # 人工直传 PDF 路径无 A3 记录可读 → 只能给抽取层探测值，并**明确标注
            # 来源为 detected**（提示词）。A4 不做类型判断，也不据此排除任何文献。
            "doc_type": (doc_info or {}).get("type"),
            "doc_type_detected": (doc_info or {}).get("type"),
            "doc_type_confirmed": None,
            "doc_type_source": "detected",
            # 类型不再产生任何排除：是否真正纳入由 A3 裁决表决定
            "included": True,
            "is_review": bool((doc_info or {}).get("type") in DOC_TYPE_NO_PRIMARY),
        })
    result_payload = {
        "extracted_rows": extracted_rows,
        "extracted_rows_review": review_rows,
        "fetch_log": fetch_log,
        "per_doc": per_doc,
        "n_screened": total,
        "n_passed": total,
        "n_downloaded": total,
        "n_extracted": n_ext,
        "needs_user_upload": [],
        "_dep_note": (None if pdf_extractor is not None
                      else "pdf_extractor 不可用（缺 fitz/pdfplumber）：PDF 已落盘，待人工补抽取"),
        "note": "已从上传的 PDF 直接抽取 2×2 表（A4 红线 · 须人工核验放行）",
    }


    # 2026-12-14：抽取结果写 MySQL 正式主表（永久存储）。每篇独立入库，
    # dedup_key：有 study 用 doi>pmid>title；纯上传文件按文件名归一兜底。
    # 写库失败静默（MySQL 不可用时抽取本身不受影响）。
    try:
        mod = _ma_store()
        if mod is not None:
            import pdf_fetch_cache as _pfc
            et = str(effect_type or "").strip().upper()[:16]
            for _d in per_doc:
                if _d.get("status") != "extracted":
                    continue
                if skip_keys and _d.get("index") in skip_keys:
                    continue   # 命中库内结果的篇目不回写空结果，保护已存记录
                _s = (studies[_d["index"]] if studies and _d["index"] < len(studies)
                      and isinstance(studies[_d["index"]], dict) else {}) or {}
                _key = (_pfc.cache_key_for(_s.get("doi"), _s.get("pmid"), _d.get("title"))
                        if (_s.get("doi") or _s.get("pmid"))
                        else "file:" + hashlib.sha1(
                            str(_d.get("title") or "").encode("utf-8")).hexdigest()[:16])
                if not _key:
                    continue
                mod.save_extraction(
                    _key,
                    {"per_doc": [_d], "extracted_rows_review": _d.get("rows") or [],
                     "candidates": _d.get("candidates") or [], "review_decisions": {}},
                    title=_d.get("title") or "", doi=_s.get("doi") or "",
                    journal=_s.get("journal") or "", year=str(_s.get("year") or ""),
                    effect_type=et, engine_version="coarse_v1" if et else "fine_v1",
                    license_tag="extract_only")
    except Exception:
        pass
    return result_payload


# ---------------------------------------------------------------------------
# A4 自动闭环辅助：A3 摘要门控 → 自动落盘 OA PDF → pdf_extractor 抽取 2×2 表
# ---------------------------------------------------------------------------
# ⚠️ 懒加载约束：pdf_extractor 依赖 fitz/pdfplumber（仅 anaconda 等含 PDF 依赖的
#    Python 有）。block_a 是共享模块，被 fullflow/run_case_human 在 managed Python 下
#    导入时不应因缺 PDF 库而整体 import 失败，故仅在此函数内局部 import。
def _pick_candidate(study):
    """返回 (kind, ident) 或 None。优先级：直链 PDF > pmid(PMC) > doi(Unpaywall) > doi(PMC-OA)。"""
    u = (study.get("url") or study.get("open_access_url") or "").strip()
    if u.lower().endswith(".pdf") or "europepmc" in u.lower() or u.rstrip("/").endswith("/pdf"):
        return ("url", u)
    if study.get("pmid"):
        return ("pmid", str(study["pmid"]))
    if study.get("doi"):
        return ("doi", str(study["doi"]))
    return None


def _resolve_pdf_url(cand, email):
    import pdf_fetch
    kind, ident = cand
    if kind == "url":
        return ident
    if kind == "pmid":
        return pdf_fetch.pmid_to_pdf(ident)
    if kind == "doi":
        return pdf_fetch.doi_to_pdf(ident, email) or pdf_fetch.doi_to_pmc_pdf(ident)
    return None


def _is_pdf(path):
    try:
        with open(path, "rb") as f:
            return f.read(5).startswith(b"%PDF")
    except Exception:  # noqa: BLE001
        return False


def _a4_fetch_one_legal_copy_only(study, out_path, pdf_extractor):
    """付费文献专用：只找**合法开放副本**（Unpaywall OA / PPR / arXiv），
    绝不请求出版商付费直链、也不走 coze 服务端浏览器救援（那是撞付费墙）。

    保留原 `pdf_supplement.find_open_copy` 三层链（L1 Unpaywall 身份确定、
    L2 PPR/arXiv 候选 + L3 作者级同篇校验，宁可缺漏不能弄错）。这是付费期刊
    在版权策略下唯一被允许的自动获取通道；命中即抽取，未命中交还用户上传。

    返回 (out, events)，形状与 `_a4_fetch_one` 一致。
    """
    evs = []
    doi = (study or {}).get("doi")
    title = (study or {}).get("title") or ""
    hit = _pdf_supplement_rescue(doi, title, study, out_path,
                                 log=lambda m: evs.append({"event": "supplement", "msg": m}))
    if not hit or not _is_pdf(out_path):
        return ({"event": "failed", "status": "needs_upload", "gate": "paywall_no_legal_copy",
                 "reason": "付费期刊：未找到开放获取副本（OA/预印本）；按版权策略不下载出版商版，请上传 PDF",
                 "pdf": None, "rows": [], "n_rows": 0, "n_tworows": 0}, evs)
    evs.append({"event": "supplement_rescue", "doi": doi, "title": title[:80],
                "gate_from": "paywall_legal_copy", "legal": True})
    if pdf_extractor is None:
        return ({"event": "downloaded_no_extract", "status": "downloaded_no_extract",
                 "gate": "pass_legal_copy", "reason": "开放副本已落盘，待补抽取",
                 "pdf": out_path, "rows": [], "n_rows": 0, "n_tworows": 0}, evs)
    evs.append({"event": "extracting", "pdf": out_path})
    rows, tworows, n_cand, err, cands, doc_info = _extract_pdf_pooled(out_path, pdf_extractor)
    if err:
        return ({"event": "failed", "status": "needs_upload", "gate": "extract_fail",
                 "reason": "开放副本已下载但抽取失败：%s" % err,
                 "pdf": out_path, "rows": [], "n_rows": 0, "n_tworows": 0}, evs)
    return ({"event": "extracted", "status": "extracted", "gate": "pass_legal_copy",
             "reason": None, "pdf": out_path, "rows": rows, "candidates": cands,
             "n_rows": len(rows), "n_tworows": len(tworows), "n_candidates": n_cand,
             "legal_copy": True, "doc_type": (doc_info or {}).get("type")}, evs)


def _cand_is_preprint(cand):
    """候选入口是否指向预印本（bioRxiv / medRxiv / arXiv / EuropePMC PPR）。

    2026-12-10：付费墙缓存不能拦预印本入口 —— 同一篇文献上一轮判「付费墙」，
    本轮若检索层（用户勾了「预印本替代」）给了预印本直链，说明**有新的可取路径**，
    直接跳过会漏掉本来能拿到的全文。用户原话：「如果用户也没有要求取预印本，
    则直接结束」——反过来说，要求取预印本时就不该被旧结论挡住。
    """
    try:
        kind, ident = (cand or (None, None))[0], (cand or (None, None))[1]
    except Exception:
        return False
    if kind != "url" or not ident:
        return False
    u = str(ident).lower()
    if any(d in u for d in ("biorxiv", "medrxiv", "arxiv.org", "preprint")):
        return True
    # Europe PMC 预印本源路径形如 /articles/PPR123/pdf（PPR 后直接跟数字），
    # 不是 /ppr/ 目录式路径 —— 必须用正则匹配 /ppr 紧跟 / 或数字。
    return bool(re.search(r"/ppr[/\d]", u))


def _derive_inclusion_hints(topic):
    """从自由文本主题派生纳入门控词（去停用词）。ANY 命中即纳入（宽松 OR 语义）。

    仅作离线启发式兜底；用户可显式传 inclusion_hints 覆盖。派生为空时返回 None
    （A3 退化为「默认全纳入 + 记录摘要」）。
    """
    import re
    stop = {"the", "a", "an", "of", "for", "in", "on", "with", "and", "or", "vs",
            "versus", "to", "from", "patients", "patient", "study", "meta",
            "analysis", "randomized", "randomised", "trial", "effect", "outcome",
            "comparison", "group", "using", "type", "adult", "adults"}
    toks = re.findall(r"[a-z0-9][a-z0-9\-]{2,}", (topic or "").lower())
    hints = sorted({t for t in toks if t not in stop})
    return hints or None


# ── A4 PDF 统一缓存目录（绝对路径，不依赖启动 cwd；a4_stream / seam_test / 工作台上传
#    端点全部共享此目录，避免「adapters/pdfs 与 workbench/pdfs 双目录并存」「从不同 cwd
#    启动落到不同目录」「docN 覆盖式命名」导致的互相覆盖与重复下载）。
A4_PDF_CACHE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "pdf_cache")


# ── 下载结论缓存（2026-12-10 用户要求）──────────────────────────────────
# 目的：每次批量下载前先查一次远端库（MySQL ctdb / pdf_fetch_cache），
#   已有结论的直接给结论（PDF 路径 或 明确的无法下载原因），
#   只对新增文献真下载 —— 压制对收费下载端的反复无效请求。
# 纪律：缓存层任何异常都不得中断下载（下载才是主业务），一律静默退化为无缓存。
_SHARED_PDF_STORE = {"mod": None, "tried": False}


def _shared_pdf_store():
    """加载 ct-base 的共享 PDF 库（`mysql_pdf_store`），不可用返回 None。

    路径优先级（发布态 / 开发态都成立）：
      1. **同目录同名文件** —— 发布包由 ct-base 的 publish_inject（PER_SKILL_ASSETS）
         注入到此；
      2. `~/.workbuddy/skills/ct-base/adapters/mysql_pdf_store.py` —— 开发态直连真源。
    不做普通跨技能 import：技能是独立发布单元，未装 ct-base 的机器不应因此报错；
    取不到就走「真实下载」的正常路径。
    """
    if _SHARED_PDF_STORE["tried"]:
        return _SHARED_PDF_STORE["mod"]
    _SHARED_PDF_STORE["tried"] = True
    try:
        import importlib.util
        here = os.path.dirname(os.path.abspath(__file__))
        cands = [os.path.join(here, "mysql_pdf_store.py"),
                 os.path.expanduser(
                     "~/.workbuddy/skills/ct-base/adapters/mysql_pdf_store.py")]
        for p in cands:
            if not os.path.exists(p):
                continue
            spec = importlib.util.spec_from_file_location("_ct_base_pdf_store", p)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            _SHARED_PDF_STORE["mod"] = mod
            return mod
        return None
    except Exception:
        return None


def _cache_lookup_map(studies_list):
    """批量查结论缓存 → ({key: 结论}, conn)。连不上就返回 ({}, None)。"""
    try:
        import pdf_fetch_cache as pfc
        if not pfc.enabled():
            return {}, None
        conn = pfc.connect()
        if conn is None or not pfc.ensure_table(conn):
            return {}, None
        keys = [_study_cache_key(s, pfc) for s in studies_list]
        return pfc.bulk_lookup(conn, keys), conn
    except Exception:
        return {}, None


def _study_cache_key(study, pfc=None):
    try:
        mod = pfc
        if mod is None:
            import pdf_fetch_cache as mod
        s = study or {}
        return mod.cache_key_for(s.get("doi"), s.get("pmid"), s.get("title"))
    except Exception:
        return ""


def _restore_pdf_from_cache(study, pdf_dir, entry):
    """按缓存结论把 PDF 恢复到本地 pdf_dir，返回本地路径（失败 None）。

    两条来源：① 结论里记的 pdf_local（同机上一轮落盘）；
             ② 共享库 reflib_refs 的本体（别的技能上传过的同一篇）。
    """
    try:
        p = str((entry or {}).get("pdf_local") or "")
        if p and os.path.exists(p) and os.path.getsize(p) > 2048:
            return p
        ref_id = str((entry or {}).get("pdf_ref_id") or "")
        if not ref_id:
            return None
        store = _shared_pdf_store()
        if store is None:
            return None
        conn = store.connect()
        if conn is None:
            return None
        try:
            got = store.fetch(conn, ref_id)
        finally:
            try:
                conn.close()
            except Exception:
                pass
        body = (got or {}).get("body")
        if not body or len(body) < 2048:
            return None
        out = os.path.join(pdf_dir, _pdf_stem(study) + ".pdf")
        with open(out, "wb") as f:
            f.write(body)
        return out
    except Exception:
        return None


def _restore_pdf_from_mysql_store(study, pdf_dir):
    """按 DOI/PMID 直查 MySQL 共享 PDF 库并还原到 pdf_dir（2026-12-14）。

    与 `_restore_pdf_from_cache` 的区别：不依赖 pdf_fetch_cache 的既有结论，
    即使该文献从未跑过本技能也能命中（别的技能/用户上传过的同一篇）。
    返回本地路径或 None；任何异常静默。
    """
    try:
        store = _shared_pdf_store()
        if store is None:
            return None
        s = study or {}
        if not (s.get("doi") or s.get("pmid")):
            return None
        conn = store.connect()
        if conn is None:
            return None
        try:
            hits = store.lookup(conn, [{"doi": s.get("doi"),
                                        "pmid": s.get("pmid"),
                                        "title": s.get("title")}])
            hit = (hits or [None])[0] or {}
            rec = hit.get("record")
            if not rec or not (hit.get("found") or rec.get("has_body")):
                return None
            got = store.fetch(conn, rec.get("ref_id") or rec.get("dedup_key"))
        finally:
            try:
                conn.close()
            except Exception:
                pass
        body = (got or {}).get("body")
        if not body or len(body) < 2048:
            return None
        out = os.path.join(pdf_dir, _pdf_stem(s) + ".pdf")
        if os.path.isfile(out) and os.path.getsize(out) > 2048 and _is_pdf(out):
            return out       # 本地已有有效 PDF，不重复写
        with open(out, "wb") as f:
            f.write(body)
        return out if _is_pdf(out) else None
    except Exception:
        return None


def _publish_pdf_to_shared(study, path, sha256_fallback=False,
                           license_tag=None, note=None):
    """把已下载/上传的 PDF 写进共享库，返回 ref_id（失败 None）。

    这样「本技能下载过的」也能被其它 ct- 技能直接取用，反之亦然。
    sha256_fallback=True：无 DOI/PMID 时用文件 SHA256 作去重键（2026-12-13 上传件兜底入库）。
    2026-12-14：license_tag/note 用于标记用途（extract_only = 仅服务端抽取复用、
    不提供下载端点）；跨用户复用范围不做限制，owner_uid 仅溯源不控权。
    """
    try:
        store = _shared_pdf_store()
        if store is None or not path or not os.path.exists(path):
            return None
        size = os.path.getsize(path)
        if size < 2048 or size > store.MAX_FILE_BYTES:
            return None
        s = study or {}
        _sha = None
        if sha256_fallback:
            try:
                import hashlib
                with open(path, "rb") as fh:
                    _sha = hashlib.sha256(fh.read()).hexdigest()
            except Exception:
                _sha = None
        key = store.dedup_key_for(doi=s.get("doi"), pmid=s.get("pmid"), sha256=_sha)
        if not key:
            return None
        with open(path, "rb") as f:
            body = f.read()
        conn = store.connect()
        if conn is None:
            return None
        try:
            out = store.upsert(conn, {
                "dedup_key": key,
                "title": s.get("title") or "",
                "source": "meta-analysis",
                "ext_id": str(s.get("doi") or s.get("pmid") or ""),
                "year": s.get("year"),
                "journal": s.get("journal") or "",
                "file_name": os.path.basename(path),
                "origin": store.ORIGIN,
                "skill_version": "meta-analysis",
                "license": license_tag or "",
                "note": note or "",
            }, body=body)
        finally:
            try:
                conn.close()
            except Exception:
                pass
        if (out or {}).get("status") in ("ok", "duplicate"):
            return out.get("ref_id")
    except Exception:
        return None
    return None


def _cache_flush(conn, writes):
    """批量写回本轮结论（一次连接、逐条 upsert；失败静默）。"""
    if conn is None or not writes:
        return 0
    try:
        import pdf_fetch_cache as pfc
        n = 0
        for w in writes:
            if pfc.record(conn, w["key"], w["status"], title=w.get("title"),
                          doi=w.get("doi"), reason=w.get("reason"),
                          gate=w.get("gate"), source=w.get("source"),
                          pdf_ref_id=w.get("pdf_ref_id"),
                          pdf_local=w.get("pdf_local"),
                          skill_version="meta-analysis"):
                n += 1
        return n
    except Exception:
        return 0



def _pdf_stem(study):
    """A4 PDF 落盘的稳定文件基名（同一文献跨轮次恒定）。

    优先用 DOI（文件名可读），无 DOI 时用标题 md5 前 10 位。稳定命名是
    「重跑不重复下载」的基础：同名文件存在且确为真 PDF 即直接复用。
    """
    import hashlib
    doi = str((study or {}).get("doi") or "").strip().lower()
    if doi:
        slug = re.sub(r"[^a-z0-9]+", "_", doi).strip("_")[:90]
        if slug:
            return "doi_" + slug
    title = str((study or {}).get("title") or "").strip().lower()
    return "t_" + (hashlib.md5(title.encode("utf-8")).hexdigest()[:10] if title else "notitle")


def _a4_cached_pdf(study, pdf_dir, cache_map=None):
    """查该文献已落盘的 PDF（跨轮次复用，避免重复下载）。

    三级查找：① cache_map（调用方由上一轮 A4 结果 per_doc 建立，可兼容旧的
    docN.pdf 命名）；② 当前稳定命名文件；③ 裸 DOI 命名（兼容旧版 /a4_stream
    未带协议前缀时落盘的 doi_<裸doi>.pdf）。命中且确为真 PDF 才复用。
    """
    key = str((study or {}).get("doi") or (study or {}).get("title") or "").strip().lower()
    if key and cache_map:
        p = cache_map.get(key)
        if p and os.path.isabs(p) and os.path.exists(p) and _is_pdf(p):
            return p
    p = os.path.join(pdf_dir, _pdf_stem(study) + ".pdf")
    if os.path.exists(p) and _is_pdf(p):
        return p
    # ③ 裸 DOI 兼容：旧版把 PDF 存为 doi_<去掉 https://doi.org/ 的裸 doi stem>
    doi = str((study or {}).get("doi") or "").strip().lower()
    if doi:
        bare = re.sub(r"^https?://(dx\.)?doi\.org/", "", doi).strip("/")
        if bare:
            slug = re.sub(r"[^a-z0-9]+", "_", bare).strip("_")[:90]
            lp = os.path.join(pdf_dir, "doi_" + slug + ".pdf")
            if os.path.exists(lp) and _is_pdf(lp):
                return lp
    return None


def _a4_extract_pdf(pdf_path, pdf_extractor, effect_type=None):
    """对已落盘 PDF 抽取 2x2 表。返回 (rows, tworows, n_candidates, err, candidates, doc_info)。

    n_candidates：真实可抽取信号数 = 结构化行(to_a4_rows) + 正文计数候选
    （事件/总数 提及，含 p 值）。之前只数 p 值候选，会误导"抽了但没用"。
    candidates：透传给工作台逐篇面板，展示"正文计数提及（需人工判断）"。
    doc_info：{type, confidence, excluded, signals, type_notice}。
    **excluded 恒为 False**（2026-09-10 规则变更）：人工在 A3 已确认文献类型，下层一律
    不再做类型判断，类型只作**标注/提示**（type_notice），绝不作为抽取门。
    （历史：v0.3–2026-09-09 曾由 extract() 内置规律 R1 强制甄别门把综述/指南判为
    excluded=True，消费点标 excluded_review——该机制已移除。）
    """
    # 功能开关（2026-09-17）：网页只提供「PDF 下载」时不抽取 —— 直接复用
    # 「pdf_extractor 不可用」这条既有降级路径：PDF 照常落盘，逐篇状态记为
    # 已下载/未抽取，extracted_rows 为空（故 Block B 无数据可算，流程到下载为止）。
    if not (features.a4_extraction_enabled() or features.review_tab_enabled()):
        return [], [], 0, None, [], None
    if pdf_extractor is None:
        return [], [], 0, None, [], None
    try:
        # 数据提取 tab 带 effect_type 时走 coarse（严格抽取 + 全量候选池），候选交
        # 人工裁决、不进合并主表；未带则维持 fine（只出严格抽取行）。
        if effect_type:
            res = pdf_extractor.extract(pdf_path, mode="coarse", effect_type=effect_type)
            cands = res.get("coarse_candidates") or []
        else:
            res = pdf_extractor.extract(pdf_path, mode="fine")
            cands = res.get("candidates") or []
        n_cand_all = len(cands)
        # 候选池可能上千条：会话 JSON 与 DOM 都吃不下，截留前 80 条；总数如实回传。
        cands = cands[:80]
        rows = pdf_extractor.to_a4_rows(res) or []
        n_cand = len(rows) + n_cand_all
        _rs = res.get("review_summary") or {}
        doc_info = {"type": res.get("doc_type"),
                    "confidence": res.get("doc_type_confidence"),
                    # 键位保留以兼容旧消费点，但恒 False —— 类型不再构成排除依据。
                    "excluded": False,
                    "signals": _rs.get("signals") or [],
                    "type_notice": _rs.get("type_notice")}
    except Exception as e:  # noqa: BLE001
        return [], [], 0, f"{type(e).__name__}: {e}", [], None
    tworows = [r for r in rows if all(r.get(k) is not None for k in ("ai", "bi", "ci", "di"))]
    return rows, tworows, n_cand, None, cands, doc_info


# ===========================================================================
# PDF 解析并行：统一走池 A（workbench/extract_pool.py）
#
# 2026-12-12（用户裁定 + 服务器立项）：本模块曾自带一个 ProcessPoolExecutor
# 全局池，与 workbench/extract_pool.py 的常驻池重复。池 A 已有明确设计优势
# （常驻免 spawn 冷启动、OCR 预热复用、worker 卡死可单杀、大 PDF 分片），
# 故本模块**不再自建进程池**，改为由 server 侧注入池 A 的工厂：
#
#     block_a.set_extract_pool(lambda: get_pool())      # server.py 启动时注入
#
# 未注入 / 池异常时，自动回退为本地直调（与旧行为一致，绝不中断整批）。
# ===========================================================================
_EXTRACT_POOL_FACTORY = None
_JOB_SEQ = [0]
_JOB_LOCK = threading.Lock()


def set_extract_pool(factory):
    """注入池 A 的获取函数（callable，惰性，返回带 run_one 的池对象）。

    用工厂而非池对象：避免服务启动即 spawn 子进程，保持"首次用到才建池"。
    """
    global _EXTRACT_POOL_FACTORY
    _EXTRACT_POOL_FACTORY = factory


def _next_job_id():
    with _JOB_LOCK:
        _JOB_SEQ[0] += 1
        return _JOB_SEQ[0]


def _extract_pdf_pooled(pdf_path, pdf_extractor=None, effect_type=None, timeout=1800):
    """PDF 解析统一入口：优先走注入的池 A，不可用则回退本地直调。

    与 `_a4_extract_pdf` 的放行判定保持一致（依赖不可用时直接返回空）。
    池 A 的 worker 以 kind="a4" 走 A4 语义，返回与直调**完全相同**的六元组。
    """
    if pdf_extractor is None:
        return _a4_extract_pdf(pdf_path, pdf_extractor, effect_type)
    factory = _EXTRACT_POOL_FACTORY
    if factory is None:
        return _a4_extract_pdf(pdf_path, pdf_extractor, effect_type)
    try:
        pool = factory()
        if pool is None:
            return _a4_extract_pdf(pdf_path, pdf_extractor, effect_type)
        _p = str(pdf_path)
        job = (_next_job_id(), 0, _p, os.path.basename(_p), effect_type, None, None, "a4")
        return pool.run_one(job, timeout=timeout)
    except Exception:  # noqa: BLE001 — 池异常/超时一律回退直调，不中断整批
        return _a4_extract_pdf(pdf_path, pdf_extractor, effect_type)



def _a4_extract_section_texts(studies, pdf_dir, max_per_pdf=6000):
    """对已下载的 PDF 抽取章节文本，返回 {study_key: {title, doi, sections}}。

    用于下游 C 档写作参考。只处理已落盘（缓存命中）的 PDF，不重新下载。
    study_key 优先 doi、退其次 title（与 _a4_cached_pdf 同构）。
    """
    from pdf_extractor import extract_sections
    out = {}
    if not pdf_dir or not os.path.isdir(pdf_dir):
        return out
    for s in studies or []:
        cached = _a4_cached_pdf(s, pdf_dir)
        if not cached or not os.path.isfile(cached):
            continue
        secs = extract_sections(cached, max_chars_per_section=max_per_pdf)
        secs = {k: v for k, v in secs.items() if v and v.strip()}
        if secs:
            key = str(s.get("doi") or s.get("title") or "").strip().lower()
            if key:
                out[key] = {"title": s.get("title"), "doi": s.get("doi"), "sections": secs}
    return out


def _a4_fetch_one(cand, out_path, email, pdf_extractor, study=None):
    """单篇「解析直链 → 下载 → 抽取」（纯 IO/CPU、无共享状态 → 可并行）。

    **不做下载前类型甄别**（2026-09-10 起）：A3 裁决表即权威清单，A4 按清单逐篇下载，
    不再按类型剔除人工已纳入的综述/指南。类型仅在抽取后作为标注（见 a4_stream 的
    is_review / review_note），不再作为门。抽取层自身的类型甄别（pdf_extractor 的
    review_summary.excluded）不在本函数职责内。

    本地直链下载失败时，若 study 含 DOI，自动委托 coze publisher_pdf_batch
    （服务端真实浏览器 + 补充链）救援反爬/付费墙出版商 PDF，落盘到同一缓存目录
    后走统一抽取。coze 不可用时静默降级为 needs_upload（与旧行为一致）。

    返回 (out, events)：out 为该篇最终状态，events 为过程事件（downloading /
    extracting），由主循环按 index 顺序统一 emit。
    """
    import pdf_fetch
    evs = []
    # ── 直接下载：不做下载前类型甄别 ──
    # 设计变更（2026-09-10）：A3 已由人工在裁决表上定稿，「裁决表即权威清单」。
    # A4 只负责「下载 → 抽取」，不再按类型（综述/指南/方案）重新筛掉人工已纳入的篇目
    # —— 否则与人工裁决打架，且需要 _skip_page_screen 之类的豁免补丁来对齐。
    # 类型信息仍在抽取后以 is_review / review_note 形式**标注**（见 a4_stream），仅供人工参考。
    url = _resolve_pdf_url(cand, email)
    doi = (study or {}).get("doi")
    title = (study or {}).get("title") or ""
    # §16.24 统一补充链（ct-base pdf_supplement 母本）：无 OA 直链（付费期刊主场景）
    # 时先跑本地 Unpaywall→PPR/arXiv→同篇校验，命中直接落地并跳过后续直链下载。
    supp_ok = False
    if not url:
        supp_ok = _pdf_supplement_rescue(doi, title, study, out_path,
                                         log=lambda m: evs.append({"event": "supplement", "msg": m}))
        if supp_ok:
            evs.append({"event": "supplement_rescue", "doi": doi, "title": title[:80],
                        "gate_from": "pass_no_oa"})
        else:
            return ({"event": "failed", "status": "needs_upload", "gate": "pass_no_oa",
                     "reason": "付费文献，补充链未命中，需用户上传 PDF",
                     "pdf": None, "rows": [], "n_rows": 0, "n_tworows": 0}, evs)
    if not supp_ok:
        evs.append({"event": "downloading", "url": url})
        if not pdf_fetch.download(url, out_path) or not _is_pdf(out_path):
            # ① 统一补充链：直链下载失败后再试一次（本地检索，比 coze 快）
            supp_ok = _pdf_supplement_rescue(doi, title, study, out_path,
                                             log=lambda m: evs.append({"event": "supplement", "msg": m}))
            if supp_ok:
                evs.append({"event": "supplement_rescue", "doi": doi, "title": title[:80]})
            # ② 补充链未命中 → 仍委托 coze 服务端真实浏览器救援（反爬/付费墙出版商
            #    内置 Unpaywall→PPR→arXiv 补充链），能力不倒退。
            coze_ok = supp_ok
            if not coze_ok and doi:
                evs.append({"event": "coze_rescue", "doi": doi})
                try:
                    from pdf_fetch import _coze_pdf_download
                    info = _coze_pdf_download(doi, out_path)
                    coze_ok = bool(info) and _is_pdf(out_path)
                except Exception:
                    coze_ok = False
            if not coze_ok:
                return ({"event": "failed", "status": "needs_upload", "gate": "pass_download_fail",
                         "reason": "下载失败/非真 PDF，需用户上传 PDF",
                         "pdf": None, "rows": [], "n_rows": 0, "n_tworows": 0}, evs)
    if pdf_extractor is None:
        return ({"event": "downloaded_no_extract", "status": "downloaded_no_extract",
                 "gate": "pass_downloaded", "reason": "PDF 已下载，待补抽取",
                 "pdf": out_path, "rows": [], "n_rows": 0, "n_tworows": 0}, evs)
    evs.append({"event": "extracting", "pdf": out_path})
    # _a4_extract_pdf 自 v0.3 起返回 **6 元组**（末位 doc_info）。此处曾漏改，仍是 5 元组解包
    # → 每次下载成功都抛 ValueError，被 a4_stream 的 except 兜成 gate=worker_error /
    # status=needs_upload，表现为「首轮全篇补传、重跑（走缓存分支）却正常」。
    # 2026-09-10 修正为 6 元组，与 :1013 / :1420 两个调用点对齐。
    rows, tworows, n_cand, err, cands, doc_info = _extract_pdf_pooled(out_path, pdf_extractor)
    if err:
        return ({"event": "failed", "status": "needs_upload", "gate": "extract_fail",
                 "reason": f"PDF 下载成功但抽取失败：{err}",
                 "pdf": out_path, "rows": [], "n_rows": 0, "n_tworows": 0}, evs)
    # 类型仅作标注（doc_type），不作为门——与「A3 裁决表即权威清单」一致。
    return ({"event": "extracted", "status": "extracted", "gate": "pass_downloaded",
             "reason": None, "pdf": out_path, "rows": rows, "candidates": cands,
             "n_rows": len(rows), "n_tworows": len(tworows), "n_candidates": n_cand,
             "doc_type": (doc_info or {}).get("type")}, evs)


# ── PDF 下载用户中断（2026-12-14 用户要求：下载慢时允许中断退出，保留已下载 PDF）──
# 工作台单进程、同一时刻只有一条下载流在跑（_stream_blocking 丢 executor + 前端
# _SSE_ACTIVE 串行），故用「当前活跃下载」单例记录取消标志即可，无需透传 session_path
# 穿过 fullflow→run_block_a→a3_pdf_download→a4_stream 五层签名。
# 语义：协作式取消——不强杀正在下载的线程（强杀会留下半截 PDF / 破坏落盘原子性），
# 而是在 a4_stream 的入队与产出两处检查标志，停止提交**新**下载；已落盘的 PDF 保留，
# 未下载的篇目标 deferred，重跑时靠 _a4_cached_pdf / 远端结论缓存自动续下。
_DOWNLOAD_CTRL = {"event": None, "session": None}   # event: threading.Event | None
_DOWNLOAD_CTRL_LOCK = threading.Lock()


def begin_download(session_path=None):
    """开始一轮下载：登记当前流的取消 Event（覆盖上一轮残留）。返回该 Event。"""
    ev = threading.Event()
    with _DOWNLOAD_CTRL_LOCK:
        _DOWNLOAD_CTRL["event"] = ev
        _DOWNLOAD_CTRL["session"] = session_path
    return ev


def request_download_cancel():
    """用户点「中断下载」：置位当前下载流的取消标志。无活跃下载返回 False。"""
    with _DOWNLOAD_CTRL_LOCK:
        ev = _DOWNLOAD_CTRL.get("event")
        if ev is None:
            return False
        ev.set()
        return True


def end_download():
    """下载流收尾：清掉当前标志，避免影响下一轮。"""
    with _DOWNLOAD_CTRL_LOCK:
        _DOWNLOAD_CTRL["event"] = None
        _DOWNLOAD_CTRL["session"] = None


def _is_download_cancelled(ev=None):
    """本轮是否被用户中断。ev 为 a4_stream 开头持有的本轮 Event（防串轮）。"""
    if ev is not None:
        return bool(ev.is_set())
    with _DOWNLOAD_CTRL_LOCK:
        cur = _DOWNLOAD_CTRL.get("event")
        return bool(cur and cur.is_set())


def _ordered_parallel(items, workers, fn, cancel_ev=None, on_cancel=None):
    """按提交顺序产出 fn 结果，内部以 workers 大小的滑动窗口并行执行。

    保证：① 并发度不超过 workers；② 输出顺序与 items 一致（前端按 index 定位
    行，乱序会让进度行跳动）。fn 须自行兜住异常，此处仅兜底跳过异常项。

    2026-12-14 用户中断：cancel_ev 置位后**立即**收尾退出——
      · 等待单个任务改用 0.2s 短轮询，取消置位最多 0.2s 即响应，不再在
        fut.result() 上死等一个可能跑几分钟的慢下载（这是"点了取消仍卡住"的根因）；
      · 已完成的按 seq 顺序产出（PDF 已落盘，保留）；
      · 未完成的任务 fut.cancel()（未开始的取消掉，已开始的在后台自然跑完落盘，
        但不等待）；连同未提交的全部交给 on_cancel(item) 产出 deferred；
      · 退出时 shutdown(wait=False)，绝不阻塞主线程，SSE 立刻产出 done。
    """
    from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
    _cancelled = lambda: bool(cancel_ev is not None and cancel_ev.is_set())
    ex = ThreadPoolExecutor(max_workers=workers)
    try:
        it = iter(items)
        pending = {}                 # seq -> (future, item)
        nxt_seq = seq = 0
        exhausted = False
        for _ in range(workers):
            if _cancelled():
                break
            try:
                item = next(it)
            except StopIteration:
                exhausted = True
                break
            pending[nxt_seq] = (ex.submit(fn, item), item)
            nxt_seq += 1

        while pending:
            if _cancelled():
                break
            fut, item = pending.pop(seq)
            # 支持取消时短轮询：置位后最多 0.2s 响应，而非死等慢下载完成
            while cancel_ev is not None and not fut.done():
                if _cancelled():
                    break
                wait([fut], timeout=0.2, return_when=FIRST_COMPLETED)
            if fut.done():
                try:
                    res = fut.result()
                except Exception:  # noqa: BLE001
                    res = None
                if res is not None:
                    yield res
            else:
                pending[seq] = (fut, item)   # 取消打断，交收尾统一处理
            if _cancelled():
                break
            if not exhausted:
                try:
                    nxt = next(it)
                except StopIteration:
                    exhausted = True
                else:
                    pending[nxt_seq] = (ex.submit(fn, nxt), nxt)
                    nxt_seq += 1
            seq += 1

        if _cancelled():
            # 取消收尾：不等待任何在跑的慢任务
            for s_key in sorted(k for k, (f, _) in pending.items() if f.done()):
                fut, item = pending.pop(s_key)
                try:
                    res = fut.result()
                except Exception:  # noqa: BLE001
                    res = None
                if res is not None:
                    yield res
            for s_key in sorted(pending.keys()):
                fut, item = pending[s_key]
                fut.cancel()         # 未开始的取消；已开始的后台自然落盘
                if on_cancel:
                    r = on_cancel(item)
                    if r is not None:
                        yield r
            for rest in it:          # 尚未提交的任务
                if on_cancel:
                    r = on_cancel(rest)
                    if r is not None:
                        yield r
    finally:
        # 取消时 wait=False：不阻塞，后台任务自然完成（已下载 PDF 保留）
        ex.shutdown(wait=not _cancelled())


def _read_doc_type(sc, study):
    """只读文献类型（A4 侧唯一的取值入口，**不做任何判定**）。

    权威值来自 A3 裁决表（人工确认优先，其次规则预填）；study 自带字段兜底。
    返回 (doc_type_or_None, source_or_None)。
    """
    sc = sc if isinstance(sc, dict) else {}
    s = study if isinstance(study, dict) else {}
    dt = sc.get("doc_type") or s.get("doc_type") or None
    src = sc.get("doc_type_source") or ("a3" if sc.get("doc_type") else None)
    return dt, src


def a4_stream(studies, screened, pdf_dir=None, max_attempts=20,
              inclusion_hints=None, email=None, workers=6, pdf_cache_map=None,
              cached_only=False, include_preprint_fallback=False):
    """生成器：逐篇研究执行 A4 下载+抽取，实时 yield 进度事件（供工作台实时预览）。

    每次 yield 一个事件 dict，关键字段：
      event: start | cached | skip | failed | deferred | downloading |
             extracting | extracted | downloaded_no_extract | done | error |
             terminal_batch（2026-12-17：阶段 1 终态篇目一次成批，items=[事件...]）
      index / total / title / doi / gate / reason / url / pdf / n_rows / n_tworows
    失败不中断（继续处理下一篇）。末次 yield 为
      {"event": "done", "result": {<完整 a4_auto_fetch_and_extract dict>}}。

    workers：下载/抽取并发度（默认 4）。事件仍按 index 顺序产出，前端观感与串行
    一致，整体耗时近似降为 1/workers。
    pdf_cache_map：{文献 key(doi|title 小写) → 已落盘 PDF 绝对路径}；命中即跳过
    下载、直接抽取（emit cached），实现「重跑不重复下载」。
    同步封装 a4_auto_fetch_and_extract 与原行为一致（消费至 done 取 result）。
    """
    import pdf_fetch
    if email is None:
        email = pdf_fetch.DEFAULT_EMAIL
    if pdf_dir is None:
        pdf_dir = A4_PDF_CACHE_DIR
    os.makedirs(pdf_dir, exist_ok=True)

    # 2026-12-14：登记本轮下载为「当前活跃下载」，供 /api/download_cancel 置中断位。
    # finally 里 end_download 清理；用 ev 局部持有防止串轮（下一轮 begin 会换 Event）。
    ev = begin_download()

    # study→screened 按 doi/title 对齐（二者顺序一致亦可 zip）
    def _key(s):
        return str((s or {}).get("doi") or (s or {}).get("title") or "").strip().lower()
    scr_by_key = {_key(s): s for s in screened if isinstance(s, dict)}

    # pdf_extractor 懒加载（缺 PDF 库时优雅降级：仅落盘不抽取）
    try:
        import pdf_extractor  # noqa: F401
    except Exception as e:  # noqa: BLE001
        pdf_extractor = None
        _dep_note = f"pdf_extractor 不可用（缺 fitz/pdfplumber）：{type(e).__name__}: {e}"
    else:
        _dep_note = None

    studies_list = [s for s in studies if isinstance(s, dict)]
    total = len(studies_list)

    def _emit(ev):
        ev.setdefault("total", total)
        return ev

    extracted_rows = []        # 仅 2x2 结局表（ai/bi/ci/di 齐全）→ 供下游 B1 合并
    review_rows = []           # 全量抽取行（含连续量/描述性）→ 供 A4 人工核验
    fetch_log = []
    needs_upload = []
    per_doc = [None] * total   # 逐篇分组（按 index 定位，供工作台 A4 逐篇展示）
    n_passed = n_dl = n_ext = n_fetch = 0

    # ── 阶段 0：远端结论缓存预检（2026-12-10 用户要求）────────────────────
    # 一次批量查询（单次往返）拿回全部已结论文献：成功类直接还原 PDF 进本地、
    # 失败类直接给原因，两者都不消耗本轮下载配额、不发任何下载请求。
    cache_map, cache_conn = _cache_lookup_map(studies_list)
    cache_writes = []        # 本轮新增/更新的结论，阶段 2 结束统一写回
    n_cache_hit = 0          # 本轮被缓存挡下的篇数（= 省掉的下载请求数）
    if cache_map:
        _succ = sum(1 for v in cache_map.values()
                    if v.get("valid") and v.get("status") in
                    ("downloaded", "uploaded", "preprint", "extract_failed"))
        _fail = sum(1 for v in cache_map.values()
                    if v.get("valid") and v.get("status") in
                    ("paywalled", "not_found", "failed"))
        yield _emit({"event": "cache_precheck", "total": total,
                     "known": len(cache_map), "reusable": _succ,
                     "blocked": _fail,
                     "note": "远端结论缓存命中 %d 篇：可复用本体 %d 篇、已知不可下载 %d 篇（本轮不再请求）"
                             % (len(cache_map), _succ, _fail)})

    # ── 阶段 1：纯本地判定（零网络）。逐篇处理，将「需下载」与「可复用缓存」篇目
    #    按 index 顺序放入 work 队列。
    # 2026-12-17（用户要求）：终态篇目（skip/paywall_skip/no_candidate/cached_blocked/deferred）
    #    的数据在阶段 0 批量查询时已全部拿到，不必逐篇 yield 让前端一条条跳。这里先收集，
    #    阶段 1 结束后一次 yield `terminal_batch`，前端一次渲染多行；真实下载篇目（start →
    #    阶段 2 downloading/extracted）仍逐条 yield 保持实时反馈。
    terminal_batch = []
    work = []
    for i, s in enumerate(studies_list):
        sc = scr_by_key.get(_key(s)) or {}
        title = s.get("title") or ""
        doi = s.get("doi")
        meta = {"index": i, "total": total, "title": title, "doi": doi}
        # 类型只读（A3 确认值）——占位分支（skip/needs_upload/deferred）同样带上，
        # 保证 A4 逐篇面板三处读到同一值，不出现"有的行有类型、有的没有"。
        _dt, _dt_src = _read_doc_type(sc, s)
        _dt_anno = {"doc_type": _dt, "doc_type_source": _dt_src,
                    "is_review": bool(_dt in DOC_TYPE_NO_PRIMARY)}

        # 门控以 decision_of() 为准（人工显式 decision 优先于 include 布尔）：
        # review-guard 默认排除的综述，人工在裁决下拉翻为「纳入」后此处即放行。
        if sc and decision_of(sc) == DECISION_EXCLUDE:
            r = {"title": title, "doi": doi, "gate": "relevance_skip",
                 "reason": sc.get("reason", "未通过摘要相关性门控")}
            fetch_log.append(r)
            per_doc[i] = {"index": i, "title": title, "doi": doi, "status": "skip",
                          "reason": r["reason"], "pdf": None, "rows": [],
                          "n_tworows": 0, **_dt_anno}
            # 仅抽本地已下载模式下，跳过的篇目不进实时抽取列表（与待上传篇目一致）；
            # 其状态仍记入 per_doc(status=skip)，供 A4 逐篇文档面板展示，且不进 needs_upload。
            if not cached_only:
                terminal_batch.append(_emit({"event": "skip", **meta, **r}))
            continue
        n_passed += 1

        cand = _pick_candidate(s)
        cached = _a4_cached_pdf(s, pdf_dir, pdf_cache_map)
        _local_cached_only = bool(cached)   # 本地命中（含 pdf_cache_map/上传件），补记入库用

        # 2026-12-10：远端结论缓存（阶段 0 单次预检的结果）。
        # 成功类 → 先把本体还原到本地（同机上一轮落盘的路径 / 共享库 reflib_refs 本体），
        # 还原成功即按「已缓存」处理：不消耗配额、不联网。
        _ck = _study_cache_key(s)
        _cd = cache_map.get(_ck) if _ck else None
        _cd_valid = bool(_cd and _cd.get("valid"))
        _cd_status = (_cd or {}).get("status")
        _restored_from_shared = False   # 还原自共享库本体（已有 ref_id，无需再入库）
        _hit_now = False               # 本篇是否走了缓存命中/还原（本地判断，非全局计数）
        if cached is None and _cd_valid and _cd_status in (
                "downloaded", "uploaded", "preprint", "extract_failed"):
            _restored = _restore_pdf_from_cache(s, pdf_dir, _cd)
            if _restored:
                cached = _restored
                _hit_now = True
                n_cache_hit += 1
                # 结论只有 pdf_local（同机落盘）而共享库尚无本体 → 标记待补入库。
                # 若结论已带 pdf_ref_id，说明本体已在共享库，不重复写。
                _restored_from_shared = bool(
                    (_cd or {}).get("pdf_ref_id") and
                    str(_cd.get("pdf_ref_id")) not in ("", "None"))

        # 2026-12-14：直查 MySQL 共享 PDF 库（不依赖既有结论），别的技能/用户
        # 上传过的同一篇直接还原 → 视为已有缓存，免下载、免上传。
        if cached is None:
            _restored = _restore_pdf_from_mysql_store(s, pdf_dir)
            if _restored:
                cached = _restored
                _hit_now = True
                n_cache_hit += 1
                _restored_from_shared = True   # 本体来自共享库

        # 2026-12-14 修复：缓存命中/还原的 PDF 也要确保本体进共享库。
        # 之前的入库动作只挂在「本轮真实下载」分支（阶段 3 的 cache_writes），
        # 缓存命中的篇目在上方 continue 前短路、从不入库 → 共享库始终缺这批本体。
        # 这里补记一条成功结论，复用阶段 3 的入库 + 结论写回逻辑；已是共享库来源
        # 的跳过（避免对同一本体反复 upsert）。
        if cached and (_hit_now or _local_cached_only) and not _restored_from_shared:
            _ck_hit = _study_cache_key(s)
            if _ck_hit:
                cache_writes.append({
                    "key": _ck_hit, "title": s.get("title") or "",
                    "doi": s.get("doi"), "status": "downloaded",
                    "source": "cache_restore", "pdf_local": cached,
                })

        # ── 2026-12-14 付费硬门控（合法副本例外）───────────────────────
        # 已知付费期刊（静态清单 ∪ MySQL 撞墙登记表）且无 OA 信号 → **不下载出版商版**。
        # ⚠️ 不直接 continue：付费期刊仍走它唯一合法的自动获取通道——开放副本链
        # （Unpaywall OA / bioRxiv / medRxiv / arXiv，含同篇校验）。只有该链也未命中
        # 时才 needs_upload。已有本地/MySQL 缓存的付费文献照常抽取。
        # 这与用户 2026-12-14 口径一致：MySQL 预扫命中即跳开；付费跳出版商下载，
        # 仅保留预印本/OA 副本；OA 文献的下载照常。
        _paid, _pw = _is_paid_journal(s)
        _preprint_only = False
        _pw_skip_default = False
        if _paid and cached is None:
            _pw_name = _pw.get("journal") or "已知付费期刊"
            _pw_src = _pw.get("source") or ""
            if include_preprint_fallback:
                # 用户显式勾选了「全文获取：预印本替代」→ 仅检索开放副本
                _preprint_only = True
                if not cached_only:
                    yield _emit({"event": "paywall_legal_copy", "gate": "paywall_legal_copy", **meta,
                                 "paywall_journal": _pw_name, "paywall_source": _pw_src,
                                 "reason": "付费文献，仅检索开放副本（OA/预印本）"})
            else:
                # 默认（未勾选）→ 付费文献完全跳过下载，不检索预印本，也不发任何请求
                _pw_skip_default = True
                if not cached_only:
                    yield _emit({"event": "paywall_skip", "gate": "paywall_skip", **meta,
                                 "paywall_journal": _pw_name, "paywall_source": _pw_src,
                                 "reason": "付费文献，补充链未命中，需用户上传 PDF"})

        # 未勾选预印本替代的付费文献：完全跳过（不发任何请求、不占配额）
        if _pw_skip_default and cached is None:
            _pw_name = _pw.get("journal") or "已知付费期刊"
            r = {"title": title, "doi": doi, "gate": "paywall_skip",
                 "reason": "付费文献，补充链未命中，需用户上传 PDF",
                 "paywall_journal": _pw_name, "paywall_source": _pw.get("source") or ""}
            fetch_log.append(r); needs_upload.append(r)
            per_doc[i] = {"index": i, "title": title, "doi": doi,
                          "status": "needs_upload", "reason": r["reason"],
                          "pdf": None, "rows": [], "n_tworows": 0,
                          "paywall_skip": True, **r, **_dt_anno}
            if _ck:
                cache_writes.append({"key": _ck, "title": title, "doi": doi,
                                     "status": "paywalled", "gate": "paywall_skip",
                                     "reason": r["reason"], "source": "journal_rule"})
            n_cache_hit += 1
            continue

        # 仅抽本地已下载：无 PDF 的篇目不排队、不进入实时抽取列表；
        # 仍记入 per_doc(status=needs_upload) 与 needs_upload，供 done 后「待上传」面板展示与补传。
        if cached_only and cached is None:
            r = {"title": title, "doi": doi, "gate": "no_local_pdf",
                 "reason": "本地无 PDF，需上传后重跑"}
            fetch_log.append(r); needs_upload.append(r)
            per_doc[i] = {"index": i, "title": title, "doi": doi, "status": "needs_upload",
                          "reason": r["reason"], "pdf": None, "rows": [],
                          "n_tworows": 0, **_dt_anno}
            continue  # 不 yield 任何事件 → 不出现在实时抽取列表

        yield _emit({"event": "start", **meta})

        if not cand:
            r = {"title": title, "doi": doi, "gate": "no_candidate",
                 "reason": "无下载入口，需用户上传 PDF"}
            fetch_log.append(r); needs_upload.append(r)
            per_doc[i] = {"index": i, "title": title, "doi": doi, "status": "needs_upload",
                          "reason": r["reason"], "pdf": None, "rows": [],
                          "n_tworows": 0, **_dt_anno}
            terminal_batch.append(_emit({"event": "failed", **meta, **r}))
            continue

        if cached is None:
            # 2026-12-10：已知不可下载（付费墙 / 查不到 / 其它失败）且结论未过期 →
            # 直接给结论，**不发请求、不消耗配额**。这是「减少反复无效请求」的核心：
            # 上一轮已判定付费墙的文献，本轮连一次 HTTP 都不发。
            # ⚠️ 例外：候选已是预印本入口（用户开了「预印本替代」）时必须放行 ——
            #   旧结论是「正式版付费墙」，而预印本是完全不同的一条获取路径。
            _bypass_cache = (_cd_status == "paywalled"
                             and _cand_is_preprint(cand))
            if _cd_valid and _cd_status in ("paywalled", "not_found", "failed") \
                    and not _bypass_cache:
                r = {"title": title, "doi": doi,
                     "gate": "cache_" + str(_cd_status),
                     "reason": ("付费文献，补充链未命中，需用户上传 PDF" if _cd_status == "paywalled"
                               else "下载失败/非真 PDF，需用户上传 PDF"),
                     "cache_hit": True}
                fetch_log.append(r); needs_upload.append(r)
                per_doc[i] = {"index": i, "title": title, "doi": doi,
                              "status": "needs_upload", "reason": r["reason"],
                              "pdf": None, "rows": [], "n_tworows": 0,
                              "cache_hit": True, **_dt_anno}
                n_cache_hit += 1
                terminal_batch.append(_emit({"event": "cached_blocked", **meta, **r}))
                continue
            # 配额按「实际发起下载数」计（缓存复用不消耗；付费墙/网络失败不消耗），
            # 确保可下载的 OA 论文不被饿死
            if n_fetch >= max_attempts:
                # 2026-12-10（用户裁定）：单轮上限 12 → 20。理由：单轮请求过多会被
                # 出版商侧限流甚至封 IP，反而拖慢整体；配合结论缓存后，被挡下的篇目
                # 下一轮可直接复用结论，不会重复打收费端。上限只计「真实发起下载」，
                # 缓存复用 / 已知不可下载 / 付费墙失败都不占额度。
                r = {"title": title, "doi": doi, "gate": "quota_deferred",
                     "reason": "已达单轮下载上限；重跑即自动续下，无需重新检索"}
                fetch_log.append(r)
                per_doc[i] = {"index": i, "title": title, "doi": doi, "status": "deferred",
                              "reason": r["reason"], "pdf": None, "rows": [],
                              "n_tworows": 0, **_dt_anno}
                terminal_batch.append(_emit({"event": "deferred", **meta, **r}))
                continue
            n_fetch += 1
            work.append((i, s, cand, os.path.join(pdf_dir, _pdf_stem(s) + ".pdf"),
                         None, _preprint_only))
        else:
            work.append((i, s, cand, cached, cached, False))

    # 2026-12-17：终态篇目一次成批下发，前端一次渲染多行（不再逐条跳）。
    # 数据都在阶段 0 批量查询时已拿到，此处只是集中 emit。
    if terminal_batch:
        yield _emit({"event": "terminal_batch", "items": terminal_batch,
                     "count": len(terminal_batch)})

    # ── 阶段 2：下载 + 抽取（并发执行，按 index 顺序产出事件与结果）
    def _cancel_item(item):
        """用户中断后未提交下载的篇目：产出 deferred 结果，不消耗配额、不发请求。

        已缓存/已落盘的 PDF 仍透出（pdf=cached），用户可直接取走；无 PDF 的篇目
        标 deferred，重跑时靠缓存续下（不重复下载已完成的）。
        """
        i, s, cand, out_path, cached = item[:5]
        title, doi = s.get("title") or "", s.get("doi")
        reason = "已中断下载；重跑即自动续下"
        out = {"event": "deferred", "status": "deferred", "gate": "user_cancelled",
               "reason": reason, "pdf": cached, "rows": [], "n_rows": 0, "n_tworows": 0}
        return i, out, []

    def _run(item):
        i, s, cand, out_path, cached = item[:5]
        _preprint_only = bool(item[5]) if len(item) > 5 else False
        title, doi = s.get("title") or "", s.get("doi")
        base = {"index": i, "total": total, "title": title, "doi": doi}
        try:
            if _preprint_only and not cached:
                # 付费期刊：只找开放副本（OA/预印本），不碰出版商直链与 coze 救援
                out, evs = _a4_fetch_one_legal_copy_only(s, out_path, pdf_extractor)
                evs = [{**e, **base} for e in evs]
            elif cached:
                evs = [{"event": "cached", "pdf": cached, **base}]
                if pdf_extractor is not None:
                    evs.append({"event": "extracting", "pdf": cached, **base})
                rows, tworows, n_cand, err, cands, doc_info = _extract_pdf_pooled(cached, pdf_extractor)
                if pdf_extractor is None:
                    out = {"event": "downloaded_no_extract", "status": "downloaded_no_extract",
                           "gate": "pass_downloaded", "reason": "PDF 已下载，待补抽取",
                           "pdf": cached, "rows": [], "n_rows": 0, "n_tworows": 0}
                elif err:
                    out = {"event": "failed", "status": "needs_upload", "gate": "extract_fail",
                           "reason": "PDF 抽取失败，需人工复核",
                           "pdf": cached, "rows": [], "n_rows": 0, "n_tworows": 0}
                # 类型不再构成排除分支（2026-09-10 规则）：缓存分支与下载路径行为一致，
                # 同一篇 PDF 首轮/重跑结论相同。类型只经 doc_type 标注透出。
                else:
                    out = {"event": "extracted", "status": "extracted", "gate": "pass_downloaded",
                           "reason": None, "pdf": cached, "rows": rows, "candidates": cands,
                           "n_rows": len(rows), "n_tworows": len(tworows),
                           "n_candidates": n_cand, "cached": True,
                           "doc_type": (doc_info or {}).get("type")}
            else:
                out, evs = _a4_fetch_one(cand, out_path, email, pdf_extractor, study=s)
                evs = [{**e, **base} for e in evs]
        except Exception as e:  # noqa: BLE001 — 单篇异常不得拖垮整批
            out = {"event": "failed", "status": "needs_upload", "gate": "worker_error",
                   "reason": "处理异常，需用户上传 PDF",
                   "pdf": None, "rows": [], "n_rows": 0, "n_tworows": 0}
            evs = []
        # 付费期刊诊断（ct-base 共享判定）：随结果透出供审计，不改 gate/status。
        try:
            _pw = _paywall_diagnose(s)
            if _pw:
                out["_paywall"] = _pw
        except Exception:  # noqa: BLE001
            pass
        return i, out, evs

    nw = max(1, int(workers or 1))
    # 2026-12-14：串行/并发两路都接中断。并发用滑动窗口 + cancel_ev 停止提交新任务；
    # 串行用生成器逐项检查（中断后剩余篇目走 _cancel_item，不再实际下载）。
    if nw == 1:
        def _serial_results():
            for it in work:
                if _is_download_cancelled(ev):
                    yield _cancel_item(it)
                else:
                    yield _run(it)
        results = _serial_results()
    else:
        results = _ordered_parallel(work, nw, _run, cancel_ev=ev, on_cancel=_cancel_item)
    for i, out, evs in results:
        s = studies_list[i]
        sc = scr_by_key.get(_key(s)) or {}
        title, doi = s.get("title") or "", s.get("doi")
        # 付费期刊诊断字段（ct-base 共享判定）：随 fetch_log / per_doc / 事件透出，
        # 供审计与「为何走慢路径/为何需上传」的可解释性，不参与任何下载/门控决策。
        _pw = out.pop("_paywall", None) or {}
        pw_field = ({"paywall_journal": _pw.get("paywall_journal"),
                     "paywall_tier": _pw.get("paywall_tier"),
                     "paywall_matched_by": _pw.get("paywall_matched_by")}
                    if _pw.get("paywall_journal") else {})
        if _pw.get("oa_override"):
            pw_field["oa_override"] = True
        if _pw.get("oa_signal"):
            pw_field["oa_signal"] = True
        # 文献类型：**只读 A3 裁决表的权威值**（人工确认优先，其次规则预填）。
        # A4 不再自行判定类型；抽取层自己探测到的类型只作提示词（detected），
        # 与确认值不一致时显式提示，绝不改变裁决。
        dt_confirmed, dt_src = _read_doc_type(sc, s)
        dt_detected = out.get("doc_type") or None
        dt_effective = dt_confirmed or dt_detected
        is_review_eff = dt_effective in DOC_TYPE_NO_PRIMARY
        for e in evs:
            yield _emit(dict(e))
        pdf = out.get("pdf")
        rows = out.get("rows") or []
        n_tworows = out.get("n_tworows") or 0
        if out["status"] == "extracted":
            tworows = [r for r in rows if all(r.get(k) is not None for k in ("ai", "bi", "ci", "di"))]
            # 可计算效应量行（te/sete 齐全且来自表格模板，anchor 含 'table#'）：
            # 表格行 = 原文结构化报告（作者自算 HR/OR/RR 或 m±SD），可安全进 B 合并；
            # 叙述行（anchor 含 'text:'）多为综述正文对他引结果的转述，非本篇原始数据 → 不收。
            eff_rows = [dict(r, TE=r.get("te"), seTE=r.get("sete"))
                        for r in rows
                        if r.get("te") is not None and r.get("sete") is not None
                        and str(r.get("anchor") or "").startswith("p") and "table#" in str(r.get("anchor") or "")]
            n_dl += 1
            n_ext += len(tworows) + len(eff_rows)
            extracted_rows.extend(tworows)
            extracted_rows.extend(eff_rows)
            review_rows.extend(rows)
            fetch_log.append({"title": title, "doi": doi, "gate": "pass_downloaded",
                              "pdf": pdf, "n_rows": len(rows), "n_tworows": len(tworows),
                              "n_candidates": out.get("n_candidates", 0),
                              **({"cached": True} if out.get("cached") else {}),
                              **pw_field})
        elif out["status"] == "downloaded_no_extract":
            n_dl += 1
            fetch_log.append({"title": title, "doi": doi, "gate": "pass_downloaded", "pdf": pdf,
                              "n_rows": 0, "n_tworows": 0, "n_candidates": 0,
                              "note": "PDF 已落盘，但缺 PDF 抽取库，待人工/环境补抽取",
                              **pw_field})
        elif out["status"] == "deferred" and out.get("gate") == "user_cancelled":
            # 2026-12-14 用户中断：未下载的篇目记为 deferred（等待续下），不是
            # "需用户上传"，不进 needs_upload；已缓存/已落盘的 PDF 仍透出供取走。
            r = {"title": title, "doi": doi, "gate": "user_cancelled",
                 "reason": out.get("reason"), **({"pdf": pdf} if pdf else {}),
                 **pw_field}
            fetch_log.append(r)
        else:
            # 无 excluded_review 分支（2026-09-10 起）：类型不再产生排除状态，
            # 走到这里的只有"下载/抽取失败 → 需补传"。
            r = {"title": title, "doi": doi, "gate": out.get("gate", "failed"),
                 "reason": out.get("reason"), **({"pdf": pdf} if pdf else {}),
                 **pw_field}
            fetch_log.append(r); needs_upload.append(r)
        per_doc[i] = {"index": i, "title": title, "doi": doi, "status": out["status"],
                      "reason": out.get("reason"), "pdf": pdf, "rows": rows,
                      "candidates": out.get("candidates") or [],
                      "n_rows": len(rows), "n_tworows": n_tworows,
                      # doc_type = A3 裁决表确认值（权威，只读）；detected = 抽取层
                      # 自己的探测（提示词，仅在与确认值不一致时提示）
                      "doc_type": dt_effective,
                      "doc_type_confirmed": dt_confirmed,
                      "doc_type_source": dt_src or ("detected" if dt_detected else None),
                      "doc_type_detected": dt_detected,
                      # 类型仅作标注（提示位）：不参与任何排除判定
                      "is_review": is_review_eff,
                      # 是否真正纳入由 A3 裁决表决定，A4 不再据此排除
                      "included": True,
                      **({"cached": True} if out.get("cached") else {}),
                      **({"legal_copy": True} if out.get("legal_copy") else {}),
                      **({"paywall_skip": True}
                         if out.get("gate") == "paywall_no_legal_copy" else {}),
                      **pw_field}
        # 抽取层与 A3 确认值不一致 → 提示词（不改裁决，不回写类型）
        if dt_confirmed and dt_detected and dt_detected != dt_confirmed:
            per_doc[i]["doc_type_notice"] = (
                "ℹ 抽取层探测为「%s」，与 A3 确认的「%s」不一致——以 A3 确认为准；"
                "如需改判请回到 ③ 初筛（裁决表类型列）" %
                (DOC_TYPE_LABELS.get(dt_detected, dt_detected),
                 DOC_TYPE_LABELS.get(dt_confirmed, dt_confirmed)))
        # 类型为无原始数据的类别却抽出 0 行 → 提示属正常，避免误判"抽取失败"
        if is_review_eff and out["status"] == "extracted" and len(rows) == 0:
            per_doc[i]["review_note"] = ("⚠ A3 确认的文献类型为「%s」，本类文献通常无原始 2×2 表，"
                "抽取为 0 行属正常；如需原始数据请打回到 ③ 初筛重新确认类型或裁决"
                % DOC_TYPE_LABELS.get(dt_effective, dt_effective))
        yield _emit({"event": out["event"], "index": i, "total": total, "title": title,
                     "doi": doi, "gate": out.get("gate"), "reason": out.get("reason"),
                     "pdf": pdf, "n_rows": len(rows), "n_tworows": n_tworows,
                     **({"cached": True} if out.get("cached") else {}),
                     **pw_field})

        # 2026-12-10：收集本轮结论 → 阶段 2 结束批量写回远端缓存。
        # 只记「有实质结论」的篇目；本轮被缓存挡下的篇目已 continue，不进这里。
        _wck = _study_cache_key(s)
        if _wck:
            def _fail_status(_o):
                import pdf_fetch_cache as _p
                return _p.classify_failure(_o.get("reason"), _o.get("gate"))

            _st = out.get("status")
            if _st in ("extracted", "downloaded_no_extract"):
                # 来源判定（决定 status 与失效策略）：
                #   preprint = 经预印本入口取到（成功类，永久有效）
                #   upload   = 本地已存在（上一轮下载过 / 用户补传 / 共享库还原）
                #   oa       = 本轮真实下载
                # 注意 record() 是 upsert：本地已有 PDF 而库里还停在 paywalled 时，
                # 这里会把它覆盖成成功类 —— 即「用户补传/别的技能上传后自动改写结论」。
                # 2026-12-14：付费文献的开放副本是补充链现找的，原始候选
                # （('doi', ...)）不是预印本 URL → 必须看 legal_copy 标记，
                # 否则会被误标成 downloaded/oa，掩盖真实来源。
                _is_pp = (not out.get("cached")) and (
                    bool(out.get("legal_copy"))
                    or _cand_is_preprint(_pick_candidate(s)))
                cache_writes.append({
                    "key": _wck, "title": title, "doi": doi,
                    "status": "preprint" if _is_pp else "downloaded",
                    "gate": out.get("gate"),
                    "source": "preprint" if _is_pp
                              else ("upload" if out.get("cached") else "oa"),
                    "pdf_local": pdf,
                })
            elif _st == "needs_upload" and out.get("gate") == "extract_fail":
                cache_writes.append({
                    "key": _wck, "title": title, "doi": doi,
                    "status": "extract_failed", "gate": "extract_fail",
                    "reason": out.get("reason"), "pdf_local": pdf,
                })
            elif _st == "needs_upload":
                cache_writes.append({
                    "key": _wck, "title": title, "doi": doi,
                    "status": _fail_status(out), "gate": out.get("gate"),
                    "reason": out.get("reason"),
                })

    # ── 阶段 3：批量写回结论缓存（2026-12-10）────────────────────────────
    # 真实下载成功的篇目：先把本体推共享库（让其它 ct- 技能也能直接取用，反之亦然），
    # 拿到 ref_id 后连同结论一起入库；失败/抽取失败的只记结论，不推本体。
    # 整段静默容错 —— 缓存写失败绝不能影响下载结果本身。
    if cache_conn is not None and cache_writes:
        try:
            for w in cache_writes:
                # 2026-12-14 修复：所有「成功且有本地 PDF」的结论都要推本体入库，
                # 不止 status=="downloaded"——预印本（preprint）也是合法开放本体，
                # 之前因状态字符串不匹配被永久漏入库。
                if (w.get("status") in ("downloaded", "preprint", "uploaded")
                        and w.get("pdf_local")):
                    w["pdf_ref_id"] = _publish_pdf_to_shared(
                        {"doi": w.get("doi"), "title": w.get("title"),
                         "pmid": None, "year": None, "journal": None},
                        w["pdf_local"])
            _cache_flush(cache_conn, cache_writes)
        except Exception:
            pass

    # 2026-12-14：真实撞墙的文献 → 期刊入库（清单外期刊首次撞墙即登记）。
    # 只对 classify_failure == paywalled 的结论生效；OA 覆盖/OA 信号由
    # _register_paywall 内部二次拦截。整段静默，不影响本轮结果。
    try:
        if cache_writes:
            studies_by_key = {_study_cache_key(s): s for s in studies_list}
            for w in cache_writes:
                if w.get("status") != "paywalled":
                    continue
                _register_paywall(studies_by_key.get(w.get("key")) or {},
                                  reason=w.get("reason") or "paywalled")
    except Exception:
        pass

    result = {
        "extracted_rows": extracted_rows,
        "extracted_rows_review": review_rows,
        "fetch_log": fetch_log,
        "per_doc": per_doc,
        "n_screened": total,
        "n_passed": n_passed,
        "n_downloaded": n_dl,
        "n_extracted": n_ext,
        "needs_user_upload": needs_upload,
        # 下载结果统计（2026-09-17）：A4 降级为「PDF 下载」后，「下载概览」直接读这两个
        # 计数，不必前端再遍历 per_doc。failed = 抓取失败、需人工处理；needs_upload = 需补传。
        "n_failed": sum(1 for d in per_doc if d.get("status") == "failed"),
        "n_needs_upload": len(needs_upload),
        # 2026-12-11：裁决后过滤篇目（status=skip）。此前概览只列下载去向，
        # 漏掉这部分导致各项之和小于 n_screened（实测 2+0+20+23=45，差 18）。
        "n_skipped": sum(1 for d in per_doc if d and d.get("status") == "skip"),
        # 2026-12-09：达配额未下载篇目（status=deferred）。此前概览只有前 4 项，
        # 用户看到 58 待下载却只报 12 篇结果，实为 deferred 未计入 → 数字对不上。
        "n_deferred": sum(1 for d in per_doc if d.get("status") == "deferred"),
        # 2026-12-10：结论缓存命中统计 + 单轮上限（前端「下载概览」据此解释流量控制）
        "n_cache_hit": n_cache_hit,
        "max_attempts": max_attempts,
        "cache_enabled": cache_conn is not None,
        "_dep_note": _dep_note,
        # 2026-12-14：本轮是否被用户中断（前端据此提示"已保留已下载 PDF，可续下"）
        "interrupted": _is_download_cancelled(ev),
    }
    yield _emit({"event": "done", "result": result, "interrupted": result["interrupted"]})
    # 流结束即注销当前下载标志，避免影响下一轮（下一轮 begin 也会覆盖，双保险）
    end_download()


def a4_auto_fetch_and_extract(studies, screened, pdf_dir=None, max_attempts=20,
                              inclusion_hints=None, email=None, on_a4_event=None,
                              workers=4, pdf_cache_map=None,
                              include_preprint_fallback=False):
    """A3 摘要门控 → 自动落盘 OA 全文 PDF → pdf_extractor 抽取 2×2 表（同步封装）。

    消费 a4_stream 至 done，返回完整结果 dict（与原实现行为一致）。
    on_a4_event：可选回调 f(ev)，实时转发 a4_stream 的逐篇进度事件
    （start/cached/downloading/extracting/extracted/failed/...），供工作台续跑路径实时上屏。
    workers / pdf_cache_map：透传给 a4_stream（并发度 / 已落盘 PDF 复用映射）。
    """
    last = None
    for ev in a4_stream(studies, screened, pdf_dir=pdf_dir, max_attempts=max_attempts,
                        inclusion_hints=inclusion_hints, email=email, workers=workers,
                        pdf_cache_map=pdf_cache_map,
                        include_preprint_fallback=include_preprint_fallback):
        if on_a4_event:
            try:
                on_a4_event(ev)
            except Exception:  # noqa: BLE001 — 回调异常不得拖垮抽取
                pass
        if ev.get("event") == "done":
            last = ev["result"]
    return last


def a4_persist_result(session_path, result):
    """把 A4 预览结果（含 per_doc 逐篇分组、pdf 绝对路径、页码锚点）落盘到会话。

    供工作台「逐篇文档展示」直接读取（STATE.await.a4_result），并支持上传 PDF 后
    就地回写单篇状态。同时兼容 legacy data[\"await\"]。

    注意：必须用引用链（setdefault 原地修改），不要写 ``x = (d or {}).setdefault(...)``
    这类会把空字典替换成字面量、从而断开与 sess.data 引用的写法。
    """
    from fullflow import FullflowSession
    sess = FullflowSession.load(session_path)
    lv = sess.data.get("last_view")
    if not isinstance(lv, dict):
        lv = {}
        sess.data["last_view"] = lv
    ff = lv.setdefault("fullflow", {})
    aw = ff.setdefault("await", {})
    aw["a4_result"] = result
    legacy = sess.data.get("await")
    if isinstance(legacy, dict):
        legacy["a4_result"] = result
        sess.data["await"] = legacy
    sess.save()
    return result


def a4_get_result(session_path):
    """读取已落盘的 A4 结果（无则返回 None）。"""
    from fullflow import FullflowSession
    sess = FullflowSession.load(session_path)
    ff = (sess.data.get("last_view") or {}).get("fullflow") or {}
    return (ff.get("await") or {}).get("a4_result")


def a4_rows_for_commit(result, effect_type=None):
    """把审核后的 A4 结果组装成 Block B 可用的 extracted_rows（2026-12-10）。

    数据提取 tab 提交时的唯一口径：只取 included != False 的篇目；每篇的 rows 里
    2×2 完整的行直接进（TE/seTE 齐全时一并带上），否则退回仅有 TE/seTE 的行。
    前端单元格可能回传字符串，这里统一转数值；转不动的按缺失处理（该行降级或丢弃）。
    返回 [] 表示审核后没有任何可用数据，调用方应提示用户而不是推进流程。
    """
    def _num(v, cast):
        if v is None or v == "":
            return None
        try:
            return cast(float(v))
        except (TypeError, ValueError):
            return None

    rows = []
    for d in (result or {}).get("per_doc") or []:
        if not isinstance(d, dict) or d.get("included") is False:
            continue
        title = (d.get("title") or "").strip()
        for r in (d.get("rows") or []):
            if not isinstance(r, dict):
                continue
            ai, bi = _num(r.get("ai"), int), _num(r.get("bi"), int)
            ci, di = _num(r.get("ci"), int), _num(r.get("di"), int)
            te, sete = _num(r.get("te"), float), _num(r.get("sete"), float)
            nm = r.get("study") or title or "未命名研究"
            if None not in (ai, bi, ci, di):
                nr = {"study": nm, "ai": ai, "bi": bi, "ci": ci, "di": di}
                if te is not None and sete is not None:
                    nr["TE"], nr["seTE"] = te, sete
                if r.get("measure"):
                    nr["measure"] = r["measure"]
                rows.append(nr)
            elif te is not None and sete is not None:
                rows.append({"study": nm, "TE": te, "seTE": sete,
                             "measure": r.get("measure") or (effect_type or "")})
    return rows


# ===========================================================================
# A4「批量上传真实 PDF → 按 PDF 内部文章全名自动匹配到文章列表」
# （2026-09-09 重做：原实现是「粘贴 DOI/PMID/标题 文本清单做元数据比对」，
#   与用户预期不符；改为上传已下载的 PDF 文件、读 PDF 内标题/DOI、模糊匹配列表文章）
# ===========================================================================
def _clean_title(t):
    if not t:
        return ""
    t = re.sub(r"\s+", " ", str(t)).strip()
    return t.strip(" .;:-\t")[:300]


# _norm_title 已改由 lit_norm_core 导入（见上方 import），本模块不再重复定义。


def _norm_doi(d):
    # NOTE: meta 域专属 DOI 归一——故意与 lit_norm_core._norm_doi 不同步。
    # 区别：后缀正则允许 [-._;()/:]，尾部仅剥 .;)，无匹配时返回 ""（非 None）。
    # 改动需 meta 全回归（dedupe 键口径）。
    """抽取并归一化 DOI（忽略 https://doi.org/ 前缀）。"""
    if not d:
        return ""
    d = str(d).strip().lower()
    m = re.search(r"10\.\d{4,9}/[-._;()/:a-z0-9]+", d)
    if m:
        return m.group(0).rstrip(".;)")
    return d


def _title_score(a, b):
    """标题相似度：0.5×序列比 + 0.5×token F 值（对长短差异更鲁棒）。"""
    import difflib
    na, nb = _norm_title(a), _norm_title(b)
    if not na or not nb:
        return 0.0
    seq = difflib.SequenceMatcher(None, na, nb).ratio()
    A, B = set(na.split()), set(nb.split())
    inter = len(A & B)
    if not inter:
        return seq * 0.5
    prec = inter / len(A)
    rec = inter / len(B)
    f = 2 * prec * rec / (prec + rec) if (prec + rec) else 0.0
    return 0.5 * seq + 0.5 * f


def _extract_pdf_title(path, max_pages=2):
    """从 PDF 内抽取文章标题：优先元数据 /Title，否则首页上半页最大字号文本块。"""
    try:
        import fitz
    except Exception:
        return ""
    try:
        doc = fitz.open(path)
    except Exception:
        return ""
    try:
        meta = (doc.metadata or {}).get("title") or ""
        if meta and len(meta.strip()) > 8:
            return _clean_title(meta)
        best = ""
        for pi in range(min(max_pages, doc.page_count)):
            page = doc[pi]
            try:
                d = page.get_text("dict")
            except Exception:
                d = None
            if not d:
                continue
            H = page.rect.height or 800
            spans = []
            for blk in d.get("blocks", []):
                if blk.get("type") != 0:
                    continue
                for line in blk.get("lines", []):
                    for span in line.get("spans", []):
                        txt = (span.get("text") or "").strip()
                        if not txt or len(txt) < 4:
                            continue
                        y0 = span.get("bbox", [0, 0, 0, 0])[1]
                        if y0 > H * 0.55:   # 只取上半页（标题通常在顶部）
                            continue
                        spans.append((span.get("size", 0), txt))
            if not spans:
                continue
            spans.sort(key=lambda x: -x[0])
            # 合并最大字号附近、连续相似字号的 span 作为标题（1～3 行）
            title_lines, cur_size = [], None
            for size, txt in spans:
                if cur_size is None or abs(size - cur_size) < 2.0:
                    if title_lines and abs(size - cur_size) < 2.0:
                        title_lines[-1] = title_lines[-1] + " " + txt
                    else:
                        title_lines.append(txt)
                    cur_size = size
                else:
                    break
                if len(title_lines) >= 3:
                    break
            cand = " ".join(title_lines).strip()
            # 排除明显的作者/机构行
            if re.search(r"et al|@|\buniversity\b|\bdepartment\b|\bhospital\b|\binstitute\b", cand, re.I):
                cand = ""
            if len(cand) > len(best):
                best = cand
        if best:
            return _clean_title(best)
        # 兜底：首页纯文本首行
        try:
            txt = doc[0].get_text("text") or ""
            lines = [l.strip() for l in txt.splitlines() if l.strip()]
            if lines:
                return _clean_title(lines[0][:200])
        except Exception:
            pass
        return ""
    finally:
        try:
            doc.close()
        except Exception:
            pass


def _extract_pdf_doi(path, max_pages=2):
    """从 PDF 首页文本抽取 DOI（强匹配信号）。"""
    try:
        import fitz
    except Exception:
        return ""
    try:
        doc = fitz.open(path)
    except Exception:
        return ""
    try:
        for pi in range(min(max_pages, doc.page_count)):
            txt = doc[pi].get_text("text") or ""
            m = re.search(r"10\.\d{4,9}/[-._;()/:A-Za-z0-9]+", txt)
            if m:
                return m.group(0).rstrip(".;)")
    finally:
        try:
            doc.close()
        except Exception:
            pass
    return ""


def _build_match_candidates(sess):
    """汇总「文章列表」候选：A2 检索结果 + A3 初筛 + 已有 per_doc，按归一标题去重。"""
    cands = []
    def add(title, doi=None, pmid=None, year=None, source=None, journal=None, origin=""):
        t = (title or "").strip()
        if not t:
            return
        cands.append({"title": t, "doi": doi, "pmid": pmid, "year": year,
                      "source": source, "journal": journal, "origin": origin})
    A = (sess.data.get("blocks", {}).get("A", {}).get("envelope") or {})
    for st in A.get("stages", []):
        sid = (st.get("stage") or {}).get("id")
        sr = st.get("stage_result") or {}
        if sid == "A2.literature_search":
            for s in (sr.get("studies") or []):
                add(s.get("title"), s.get("doi"), s.get("pmid"), s.get("year"),
                    s.get("source"), None, "A2")
        elif sid == "A3.screening":
            for s in (sr.get("screened") or []):
                add(s.get("title"), s.get("doi"), s.get("pmid"), s.get("year"),
                    s.get("source"), None, "A3")
    res = a4_get_result(sess.path) if getattr(sess, "path", None) else None
    if res:
        for d in (res.get("per_doc") or []):
            add(d.get("title"), d.get("doi"), d.get("pmid"), d.get("year"),
                None, d.get("journal"), "per_doc")
    seen, uniq = set(), []
    for c in cands:
        k = _norm_title(c["title"])
        if k in seen:
            continue
        seen.add(k)
        uniq.append(c)
    return uniq


def _match_candidates(title, doi, candidates, weak=0.4, strong=0.6):
    """把单个 PDF（title/doi）匹配到候选文章列表，返回 (best_idx, score, top3)。"""
    # DOI 强匹配（归一后相等即 100%）
    nd = _norm_doi(doi)
    if nd:
        for idx, c in enumerate(candidates):
            if _norm_doi(c.get("doi")) == nd:
                return idx, 1.0, [{"index": idx, "title": c.get("title"), "score": 1.0}]
    scored = [(idx, _title_score(title, c.get("title") or ""))
              for idx, c in enumerate(candidates)]
    scored.sort(key=lambda x: -x[1])
    top = [{"index": i, "title": candidates[i].get("title"), "score": round(s, 3)}
           for i, s in scored[:3]]
    if not scored or scored[0][1] < weak:
        return None, (scored[0][1] if scored else None), top
    return scored[0][0], scored[0][1], top


def a4_match_pdfs(session_path, pdf_paths, a4_cache_dir=None):
    """上传多份已下载 PDF → 抽标题/DOI → 模糊匹配文章列表 → 返回映射结构。
    上传的 PDF 直接落盘到 A4 缓存目录（up_<i>_<名>.pdf），供随后关联抽取复用。
    """
    from fullflow import FullflowSession
    if a4_cache_dir is None:
        a4_cache_dir = A4_PDF_CACHE_DIR
    os.makedirs(a4_cache_dir, exist_ok=True)
    sess = FullflowSession.load(session_path)
    candidates = _build_match_candidates(sess)
    matches = []
    for i, src in enumerate(pdf_paths):
        src = str(src)
        base = os.path.splitext(os.path.basename(src))[0] or ("pdf%d" % (i + 1))
        stem = "up_%d_%s" % (i + 1, re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "_", base)[:50].strip("_") or ("pdf%d" % (i + 1)))
        dst = os.path.join(a4_cache_dir, stem + ".pdf")
        try:
            shutil.copyfile(src, dst)
        except Exception:
            dst = src
        title = _extract_pdf_title(dst)
        doi = _extract_pdf_doi(dst)
        best_idx, score, top = _match_candidates(title, doi, candidates)
        matches.append({
            "pdf_name": os.path.basename(src),
            "pdf_path": dst,
            "pdf_title": title,
            "pdf_doi": doi,
            "matched_index": best_idx,
            "score": round(score, 3) if score is not None else None,
            "candidates": top,
        })
    return {"matches": matches, "candidates": candidates,
            "n_candidates": len(candidates)}


def a4_link_matches(session_path, mappings):
    """按前端确认的映射，把 PDF 关联到对应文章（写入 per_doc）。
    mappings: [{pdf_path, pdf_title, matched_index(int|null)}]；
    matched_index 非 null → 关联到候选文章（已存在则补 pdf 路径，否则新建 per_doc 条目）；
    为 null → 作为未匹配/新建篇目（needs_upload）保留，等待人工处理。
    """
    from fullflow import FullflowSession
    sess = FullflowSession.load(session_path)
    candidates = _build_match_candidates(sess)
    res = a4_get_result(session_path) or {}
    pds = res.get("per_doc") or []
    by_title, by_doi = {}, {}
    for d in pds:
        t = _norm_title(d.get("title") or "")
        if t:
            by_title[t] = d
        dd = _norm_doi(d.get("doi"))
        if dd:
            by_doi[dd] = d
    linked = 0
    for m in (mappings or []):
        pdf_path = m.get("pdf_path") or m.get("pdf_name") or ""
        title = (m.get("pdf_title") or "").strip()
        if not pdf_path or not os.path.exists(pdf_path):
            continue
        idx = m.get("matched_index")
        if isinstance(idx, int) and 0 <= idx < len(candidates):
            cand = candidates[idx]
            key_t = _norm_title(cand.get("title") or "")
            key_d = _norm_doi(cand.get("doi"))
            target = by_title.get(key_t) or (by_doi.get(key_d) if key_d else None)
            if target is None:
                target = {"index": len(pds), "title": cand.get("title"),
                          "doi": cand.get("doi"), "pmid": cand.get("pmid"),
                          "year": cand.get("year"), "journal": cand.get("journal"),
                          "status": "uploaded", "rows": [], "n_rows": 0,
                          "n_tworows": 0, "included": True, "is_review": False}
                pds.append(target)
                if key_t:
                    by_title[key_t] = target
                if key_d:
                    by_doi[key_d] = target
            target["pdf"] = pdf_path
            target["status"] = "uploaded"
            if not target.get("title"):
                target["title"] = title
            linked += 1
        else:
            target = {"index": len(pds), "title": title, "doi": None,
                      "status": "needs_upload", "rows": [], "n_rows": 0,
                      "n_tworows": 0, "included": True, "is_review": False,
                      "pdf": pdf_path}
            pds.append(target)
            linked += 1
    res["per_doc"] = pds
    a4_persist_result(session_path, res)
    return {"linked": linked, "n_per_doc": len(pds)}



#: 演示用原始数据（2026-09-17 用户要求）：用户在工作台首页选「我已备好原始数据 → 直接进 B」
#: 却**未提供任何数据**时，按此示例继续流程，作为合并计算的演示。
#: **按效应量分套** —— 二分类给 2×2 四格、连续给 mean/sd/n 两组、生存给 HR+CI，
#: 与首页「合并效应量尺度」下拉联动（见 workbench.html 的 DEMO_BY_EM，两处需同步改）。
DEMO_RAW_CSV_BY_EM = {
    "OR": "study,ai,bi,ci,di\nStudy A,30,70,15,85\nStudy B,22,78,18,82\n",
    "RR": "study,ai,bi,ci,di\nStudy A,30,70,15,85\nStudy B,22,78,18,82\n",
    "MD": ("study,mean_exp,sd_exp,n_exp,mean_ctrl,sd_ctrl,n_ctrl\n"
           "Study A,12.4,3.1,50,15.2,3.6,48\n"
           "Study B,9.8,2.7,42,11.5,3.0,45\n"),
    "SMD": ("study,mean_exp,sd_exp,n_exp,mean_ctrl,sd_ctrl,n_ctrl\n"
            "Study A,24.5,6.2,60,20.1,5.9,58\n"
            "Study B,18.7,5.4,45,21.3,5.7,47\n"),
    "HR": ("study,hr,ci_low,ci_high\n"
           "Study A,0.72,0.58,0.89\n"
           "Study B,0.81,0.66,0.99\n"),
}
DEMO_RAW_CSV = DEMO_RAW_CSV_BY_EM["OR"]   # 向后兼容（旧引用/默认 OR）


def demo_raw_csv(effect_measure="OR"):
    """按效应量取演示 CSV 文本（未知效应量回退 OR）。"""
    return DEMO_RAW_CSV_BY_EM.get(str(effect_measure or "OR").upper()) or DEMO_RAW_CSV


def demo_raw_rows(effect_measure="OR"):
    """解析对应效应量的内置演示数据为 extracted_rows。解析失败返回 []。"""
    try:
        return parse_raw_csv("demo.csv", text=demo_raw_csv(effect_measure)) or []
    except Exception:  # noqa: BLE001 — 演示数据异常不得抛出，由调用方决定兜底
        return []


def a3_pdf_download(studies, screened_studies, pdf_dir=None, max_attempts=20,
                    inclusion_hints=None, pdf_email=None, on_a4_event=None,
                    workers=6, pdf_cache_map=None,
                    include_preprint_fallback=False):
    """A3 — PDF 全文下载（独立阶段；2026-09-17 用户裁定从 A4 拆出）。

    只按 A2 裁决清单逐篇下载开放获取（OA）全文，**不做任何数据抽取**。
    实现上直接复用 `a4_auto_fetch_and_extract`：features.a4_extraction 关闭时其抽取路径
    已在 `_a4_extract_pdf` 短路，因此同一实现天然「只下载」（extracted_rows 恒为空）。
    A4（数据提取）启用时再由 A4 阶段对已落盘 PDF 抽取（pdf_cache_map 命中 → 不重复下载）。

    返回 (stage_result, nha)；stage_result 与 a4_auto_fetch_and_extract 同构，便于前端复用。
    """
    nha = {
        "type": "confirm",
        "prompt": ("PDF 全文下载完成。核对下方逐篇下载清单（PDF 路径可点开预览）；"
                   "如需继续做合并分析，可在本节点上传你整理好的数据直接跳到 B 部分。"),
        "required": True,
        "gate": "none",
        "options": ["approved", "rejected"],
    }
    try:
        af = a4_auto_fetch_and_extract(
            studies, screened_studies, pdf_dir=pdf_dir,
            max_attempts=max_attempts, inclusion_hints=inclusion_hints,
            email=pdf_email, on_a4_event=on_a4_event,
            workers=workers, pdf_cache_map=pdf_cache_map,
            include_preprint_fallback=include_preprint_fallback,
        )
    except Exception as e:  # noqa: BLE001 — 下载整段失败不得拖垮 Block A
        result = {
            "extracted_rows": [], "per_doc": [], "fetch_log": [],
            "n_screened": len(screened_studies or []), "n_passed": 0,
            "n_downloaded": 0, "n_extracted": 0,
            "needs_user_upload": [], "n_failed": 0, "n_needs_upload": 0,
            "coze_ready": False,
            "note": f"A3 自动下载异常，降级为空结果：{type(e).__name__}: {e}",
        }
        return result, nha
    result = dict(af)
    result["note"] = ("PDF 全文下载完成（本节点不提供数据提取；"
                      "如需数据提取请开启 features.a4_extraction）")
    return result, nha


def _a3_result_of(sess):
    """取本会话 A3（PDF 下载）阶段结果（含 per_doc）。

    兼容两种落点：① Block A 信封里 A3 阶段（新）；② `last_view.await` 的
    `a4_result`（旧会话该节点曾是 A4，下载结果挂在那里）。取不到则返回 {}。
    """
    env = ((sess.data.get("blocks") or {}).get("A") or {}).get("envelope") or {}
    for st in (env.get("stages") or []):
        sid = (st.get("stage") or {}).get("id")
        if sid in (A3, A4):
            sr = st.get("stage_result") or {}
            if sr.get("per_doc"):
                return sr
    lv = ((sess.data.get("last_view") or {}).get("fullflow") or {}).get("await") or {}
    for key in ("a4_result", "stage_result"):
        sr = lv.get(key) or {}
        if sr.get("per_doc"):
            return sr
    return {}


def _downloadable_docs(result):
    """从 A3 结果筛出「可交付」篇目：已下载（有真实 PDF 文件）的排在前面。

    返回 [(doc, pdf_path_or_None)]；跳过 status == "skip"（筛选阶段已排除）。
    """
    out = []
    for d in (result.get("per_doc") or []):
        if not isinstance(d, dict) or d.get("status") == "skip":
            continue
        p = d.get("pdf")
        if p and not os.path.isfile(p):
            p = None          # 记录里写了路径但文件已不在（被清理）→ 按未获取处理
        out.append((d, p))
    out.sort(key=lambda t: (t[1] is None, t[0].get("index") or 0))
    return out


def _safe_filename(name, maxlen=60):
    """清洗为可用作文件名的字符串（去路径分隔与非法字符，限长）。"""
    s = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", str(name or "")).strip(" ._")
    return (s[:maxlen] or "document")


def _file_uri(path):
    """本地绝对路径 → Excel 可点的 file:/// URI（中文 / 空格按 URL 百分号编码）。

    用途：A3 确认清单里「PDF 文件」列做成超链接，用户下完清单直接点文件名即可打开本地 PDF。
    """
    from urllib.parse import quote
    drive, rest = os.path.splitdrive(os.path.abspath(str(path)))
    p = drive.replace("\\", "/") + rest.replace("\\", "/")   # C:\a\b → C:/a/b
    # safe="/:" —— 盘符冒号必须保留字面量，编码成 %3A 后 Excel 打不开；
    # 中文 / 空格仍需百分号编码。
    return "file:///" + quote(p, safe="/:")


def export_a3_download_list_xlsx(session_path, out_path):
    """导出 A3「PDF 全文下载」确认清单为 xlsx（人工可读、可归档）。

    列：序号 / 标题 / DOI / 年 / 刊名 / 状态 / PDF 文件名 / 说明（失败原因等）。
    依赖 openpyxl；缺失时抛出明确错误（由调用方转成 400 提示）。
    返回 (out_path, n_docs, n_downloaded)。
    """
    from fullflow import FullflowSession
    sess = FullflowSession.load(session_path)
    res = _a3_result_of(sess)
    docs = _downloadable_docs(res)
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font, Alignment
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"缺少 openpyxl，无法生成 xlsx：{e}")

    STATUS_ZH = {
        "extracted": "已下载", "downloaded_no_extract": "已下载",
        "uploaded": "已下载", "needs_upload": "未获取到",
        "failed": "下载失败", "downloading": "下载中",
        "start": "排队中", "deferred": "延后",
    }
    wb = Workbook()
    ws = wb.active
    ws.title = "PDF 下载清单"
    head = ["#（篇目序号）", "标题", "DOI", "年", "刊名", "状态", "PDF 文件", "说明"]
    ws.append(head)
    for c in ws[1]:
        c.font = Font(bold=True)
    n_dl = 0
    for d, pdf in docs:
        st = STATUS_ZH.get(d.get("status"), d.get("status") or "—")
        if pdf:
            n_dl += 1
        ws.append([
            (d.get("index") or 0) + 1,
            d.get("title") or "",
            d.get("doi") or "",
            d.get("year") or d.get("publication_date") or "",
            d.get("journal") or "",
            st,
            os.path.basename(pdf) if pdf else "",
            (d.get("reason") or d.get("review_note") or "") if not pdf else "",
        ])
        # 清单内的「PDF 文件」与「DOI」做成**可点链接**（2026-09-20 用户要求：
        # 清单需要能直接操作，文件名即入口）——PDF 指向本地绝对路径，DOI 指向 doi.org。
        _row = ws.max_row
        if pdf:
            ws.cell(row=_row, column=7).hyperlink = _file_uri(pdf)
        _doi = str(d.get("doi") or "").strip()
        if _doi:
            # 有的来源存的是完整 URL（https://doi.org/10.xxxx）→ 先剥前缀，避免
            # 拼成 https://doi.org/https://doi.org/10.xxxx（实测踩到，2026-09-20）。
            _bare = re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", _doi, flags=re.I)
            ws.cell(row=_row, column=3).hyperlink = "https://doi.org/" + _bare
    for col, w in zip("ABCDEFGH", (5, 60, 28, 8, 26, 10, 30, 34)):
        ws.column_dimensions[col].width = w
    _hlink = Font(color="0563C1", underline="single")
    for row in ws.iter_rows(min_row=2):
        for c in row:
            c.alignment = Alignment(vertical="top", wrap_text=(c.column_letter in ("B", "H")))
            if c.hyperlink is not None:
                c.font = _hlink          # 蓝字下划线，一眼看出可点
    ws.freeze_panes = "A2"
    wb.save(out_path)
    return out_path, len(docs), n_dl


def a3_pdf_zip(session_path, out_path):
    """把 A3 已下载的 PDF 打包为 zip（便于一次性取走全文）。

    归档名 = `NN_标题.pdf`（NN 为篇目序号，标题清洗限长），同名自动加序号避免覆盖。
    返回 (out_path, n_files)；无任何可打包 PDF 时抛出 ValueError。
    """
    import zipfile
    from fullflow import FullflowSession
    sess = FullflowSession.load(session_path)
    res = _a3_result_of(sess)
    docs = _downloadable_docs(res)
    used, n = set(), 0
    with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as z:
        for d, pdf in docs:
            if not pdf:
                continue
            base = "%02d_%s" % ((d.get("index") or 0) + 1,
                                _safe_filename(d.get("title") or "document", 70))
            arc, k = base + ".pdf", 1
            while arc.lower() in used:
                k += 1
                arc = "%s(%d).pdf" % (base, k)
            used.add(arc.lower())
            z.write(pdf, arcname=arc)
            n += 1
        # 附一份清单，便于对照（即使 Excel 没下也能看）
        try:
            import csv
            import io as _io
            buf = _io.StringIO()
            w = csv.writer(buf)
            w.writerow(["#", "title", "doi", "status", "pdf_file", "note"])
            for d, pdf in docs:
                w.writerow([(d.get("index") or 0) + 1, d.get("title") or "", d.get("doi") or "",
                            d.get("status") or "", os.path.basename(pdf) if pdf else "",
                            (d.get("reason") or "") if not pdf else ""])
            z.writestr("下载清单.csv", "\ufeff" + buf.getvalue())   # BOM：Excel 直开不乱码
        except Exception:  # noqa: BLE001
            pass
    if not n:
        raise ValueError("本会话没有已下载成功的 PDF 可打包（可能全部未获取到或文件已被清理）")
    return out_path, n


def a4_data_extraction(screened_studies, extraction_table=None, studies=None,
                       auto_fetch=False, auto_fetch_dir=None, max_attempts=20,
                       inclusion_hints=None, pdf_email=None, on_a4_event=None,
                       workers=6, pdf_cache_map=None):
    # 🔴 红线闸：效应量/事件数等关键字段须人工核验放行方可进 Block B
    nha = {
        "type": "approve",
        "prompt": "请人工核验提取数据（TE/seTE/事件数等关键字段），批准后方可进入 Block B 计算。",
        "required": True,
        "gate": "extraction_review",
    }

    # 路径 A：用户提供提取表（演示/数据路径）→ 解析即用，绝不联网
    if extraction_table is not None:
        rows = _parse_extraction(extraction_table)
        result = {
            "extracted_rows": rows,
            "n_screened": len(screened_studies),
            "n_extracted": len(rows) if isinstance(rows, list) else 0,
            "coze_ready": False,
            "note": "提取表由用户提供（手动/演示数据），待本闸人工核验。",
        }
        return result, nha

    # 路径 B：无提取表 + 有文献 + 开启 auto_fetch → A3 门控 → 自动落盘+抽取（草稿）
    if auto_fetch and studies:
        try:
            af = a4_auto_fetch_and_extract(
                studies, screened_studies, pdf_dir=auto_fetch_dir,
                max_attempts=max_attempts, inclusion_hints=inclusion_hints,
                email=pdf_email, on_a4_event=on_a4_event,
                workers=workers, pdf_cache_map=pdf_cache_map,
            )
        except Exception as e:  # noqa: BLE001
            # 自动抓取整段失败不得拖垮 Block A；降级回离线占位并如实说明
            result = {
                "extracted_rows": [],
                "n_screened": len(screened_studies),
                "n_extracted": 0,
                "coze_ready": False,
                "note": f"A4 自动抓取异常，降级为离线占位：{type(e).__name__}: {e}",
            }
            return result, nha

        dep = af.get("_dep_note")
        result = {
            "extracted_rows": af["extracted_rows"],
            "extracted_rows_review": af["extracted_rows_review"],
            "n_screened": af["n_screened"],
            "n_passed": af["n_passed"],
            "n_skipped": af.get("n_skipped", 0),
            "n_downloaded": af["n_downloaded"],
            "n_extracted": af["n_extracted"],
            "needs_user_upload": af["needs_user_upload"],
            "fetch_log": af["fetch_log"],
            "coze_ready": False,
            "note": ("已由 A3 摘要门控自动下载 OA 全文并抽取 2×2 表（草稿），须经本闸人工核验放行；"
                     "付费墙/无 OA 篇目已记录待用户上传 PDF。"
                     + (f" ⚠️ {dep}" if dep else "")),
        }
        return result, nha

    # 路径 C：无提取表也未开启 auto_fetch → 离线占位（旧行为，保持兼容）
    rows = []
    result = {
        "extracted_rows": rows,
        "n_screened": len(screened_studies),
        "n_extracted": 0,
        "coze_ready": False,
        "note": "提取草稿为离线占位；coze 部署后由 AI 生成提取表并经本闸人工核验。",
    }
    return result, nha


# ---------------------------------------------------------------------------
# 人工决策判定（红线闸放行）
# ---------------------------------------------------------------------------
def _decision_approves(decision, stage_id):
    if not isinstance(decision, dict):
        return False
    return (decision.get("stage_id") == stage_id
            and str(decision.get("action", "")).lower() in ("approved", "approve"))


def _any_approve(decisions, stage_id):
    """human_decision 兼容单 dict / list（fullflow 累积凭据）；任一 approved 即 True。"""
    if isinstance(decisions, dict):
        decisions = [decisions]
    return any(_decision_approves(d, stage_id) for d in (decisions or []))


def _soft_stop(env, pid, stages, tool_card_outputs, stage, sid, pause_at, decisions):
    """P3 软停靠（fullflow HITL，spec contracts/fullflow/v0.1.0）。

    pause_at 含 sid 且未持对应 approved 凭据 → 提前软停返回
    （done=False / await_human=True / gate=None / pause=True，区别于红线闸）。
    """
    if not (pause_at and sid in pause_at) or _any_approve(decisions, sid):
        return None
    return {"pipeline_id": pid, "pipeline": env["pipeline"], "stages": stages,
            "attachments": [], "tool_card_outputs": tool_card_outputs or [],
            "done": False, "await_human": True, "gate": None, "final": stage,
            "pause": True, "human_decisions": []}


# ---------------------------------------------------------------------------
# 编排：A1 → A2（检索+初筛合并节点「文献集」）→ A4（本地优先；use_coze 占位待 coze 部署后启用）
# ---------------------------------------------------------------------------
def _picos_report_to_query(text):
    """A1 人工编辑版 PICOS 报告 → A2 检索主题串（用户需求 2026-09-19）。

    提取 P/I/C/O/S 表格行中可检索的值（跳过「待填」「疑似含对照」等占位），
    并附加表格外非空说明行（用户补充的自由文字）。抽不到任何值 → 整段原文。
    只做文本拼接，不做翻译 —— 后续统一走 _translate_topic_authoritative。

    清理规则（2026-09-19 二次需求）：说明行去掉「补充：/注：/备注：/说明：」等
    前缀标签与结尾标点（。；;，,），自由行内去掉**加粗/链接等 markdown 修饰**，
    保证「原始主题（输入）」面板只显示真正参与检索的内容。
    """
    if not isinstance(text, str) or not text.strip():
        return None
    vals, free_lines = [], []
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        m = re.match(r"\|\s*([PIOSC])\s*\|\s*([^|\n]+?)\s*\|?\s*$", s)
        if m:
            v = m.group(2).strip()
            if v and "待填" not in v and "疑似" not in v and "待确认" not in v:
                vals.append(v)
        elif not s.startswith(("|", "#", "---", "—")):
            free_lines.append(s)

    def _clean(seg):
        # 去说明性前缀（补充：/注：/备注：/说明：/另外：等元标签；不动「随访：」这类有语义前缀）
        seg = re.sub(r"^(?:补充说明|补充|备注|说明|注意|另外|其他|重复|注|note)\s*[:：]\s*",
                     "", seg, flags=re.I)
        # 去 markdown 修饰（**加粗**、*斜体*、[文本](链接)→文本、`代码`）
        seg = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", seg)
        seg = seg.replace("**", "").replace("`", "")
        seg = re.sub(r"(?<!\w)\*(?!\s)", "", seg).replace("*", "")
        seg = re.sub(r"[。；;，,、\s]+$", "", seg)   # 去结尾标点
        return seg.strip()

    parts = [v for v in (_clean(x) for x in vals) if v]
    parts += [f for f in (_clean(x) for x in free_lines) if f]
    # 去重（保序）：PICOS 行与补充行可能重复同一概念
    seen, uniq = set(), []
    for p in parts:
        if p not in seen:
            seen.add(p)
            uniq.append(p)
    parts = uniq
    if not parts:
        return None
    return " ".join(parts)[:400]


def picos_dict_to_query(picos):
    """PICOS dict → A2 检索主题串（2026-10-25）。

    背景：工作台「选题评估」支持人工确认 PICOS，但「文献准备」从 A2 起步、A1 不跑，
    人工确认的值原本到不了检索环节 —— 填了等于白填。这里把 dict 拼成与
    `_picos_report_to_query` 同格式的 markdown 表格再复用其清理/去重规则，
    保证两条入口（A1 编辑版报告 / 工作台确认的 PICOS）产出一致的检索主题。
    空值、占位符（待填/疑似）由 `_picos_report_to_query` 统一跳过。
    """
    if not isinstance(picos, dict):
        return None
    rows = []
    for _k in ("P", "I", "C", "O", "S"):
        _v = picos.get(_k)
        if isinstance(_v, str) and _v.strip():
            rows.append("| %s | %s |" % (_k, _v.strip().replace("|", "/")))
    if not rows:
        return None
    return _picos_report_to_query("\n".join(rows))


def _translate_topic_authoritative(text):
    """A2 检索式翻译（2026-12-09 修：改为与选题评估同源的自动翻译优先）。

    旧实现只用 ct-base kw_localize（策展对照表 + MyMemory 无密钥在线兜底），
    对完整中文研究主题经常翻不干净 → 残留中文 → 提示用户手填，这正是
    「检索式未完整翻译」告警的根因。用户裁定：应与「选题评估」的自动翻译
    操作方式一致——那里走 topic_translate.translate_to_english（WorkBuddy 本机
    OpenAI 兼容端点，LongCat-2.5 / hy4-flash），实测能翻出干净英文。

    新优先级：
      1. 已是英文/空 → 原样（无 CJK，无需翻译）；
      2. topic_translate 自动翻译（与选题评估同源，首选）→ 干净英文即用；
      3. 失败则回落 ct-base kw_localize（对照表 + 在线兜底）；
      4. 两者都失败 → 如实标注未译残留，提示人工补全（绝不静默送中文去检索）。

    产出干净英文 query 传给 ct-literature —— 其收到纯英文后内部 topic_translator
    原样短路（无双重翻译、前后一致），从而多源（OpenAlex + Europe PMC 等）都能
    命中。strategy dict 供 A2 面板如实展示（含未译残留与翻译来源）。
    """
    strategy = {
        "raw_topic": text,
        "translated_query": text,
        "untranslated": [],
        "fully_translated": True,
        "translation_hits": [],
        "source": "same",
    }
    if not text:
        return strategy

    def _cjk(s):
        return re.findall(r"[\u4e00-\u9fff]+", s or "")

    # 已是英文（无 CJK）→ 无需翻译，直接作为检索式
    if not _cjk(text):
        strategy["source"] = "as-is"
        return strategy

    # ① 首选：topic_translate（与选题评估 topic_help 同源的 LLM 自动翻译）
    try:
        import topic_translate as _tt  # noqa: PLC0415
        _reason = {}
        _en = (_tt.translate_to_english(text, reason_out=_reason) or "").strip()
        if _en and not _cjk(_en):
            strategy["translated_query"] = _en
            strategy["source"] = "auto"
            strategy["translation_hits"] = [
                "自动翻译（topic_translate，与选题评估同源 LLM）→ 干净英文检索式"]
            return strategy
        _tt_reason = str(_reason.get("reason") or "未产出合规英文")
    except Exception as _e:  # noqa: BLE001 - 翻译不可用 → 回落 kw_localize
        _tt_reason = "%s: %s" % (type(_e).__name__, _e)

    # ② 兜底：ct-base kw_localize（策展对照表 + MyMemory 在线兜底）
    _kw_dir = _kw_localize_scripts_dir()
    try:
        if _kw_dir not in sys.path:
            sys.path.insert(0, _kw_dir)
        import kw_localize as _k  # noqa: PLC0415  (ct-base 权威实现)
        en, source = _k.localize_with_fallback(text, "en")
        strategy["translated_query"] = en
        strategy["source"] = source
        residual = _cjk(en)
        if not residual:
            if source == "online":
                strategy["translation_hits"] = [
                    "topic_translate 未成功（%s）；已由 ct-base 在线兜底翻译" % _tt_reason]
            elif source == "term_map":
                strategy["translation_hits"] = [
                    "topic_translate 未成功（%s）；已由本地策展对照表命中" % _tt_reason]
            else:
                strategy["translation_hits"] = ["自动翻译完成（kw_localize）"]
            return strategy
        # kw_localize 也留中文残留
        strategy["untranslated"] = residual
        strategy["fully_translated"] = False
        strategy["translation_hits"] = [
            "自动翻译未译干净（topic_translate：%s；kw_localize 残留 %s）—— "
            "请自行翻译为英文检索词：在下方「优化翻译后检索式」填入英文后重跑检索。"
            % (_tt_reason, "、".join(residual))]
    except Exception as _e:  # noqa: BLE001 - 两者都不可用 → 如实标注
        strategy["untranslated"] = _cjk(text)
        strategy["fully_translated"] = False
        strategy["translation_hits"] = [
            "自动翻译模块均不可用（topic_translate：%s；kw_localize：%s）—— "
            "请自行在「优化翻译后检索式」填入英文后重跑。" % (_tt_reason, _e)]
    return strategy


#: A2 判定口径（用户裁定 2026-09-10）：**只要核心二源均返回数据即视为 ok**。
#: 其余源（bioRxiv / arXiv / Semantic Scholar 无 key 跳过、第三方限流 429 等）缺失
#: 不再把整体降级为 error，也不触发菜单告警——它们的缺位属已知常态噪声。
#: **2026-12-14 随默认源一并改为 OpenAlex + PubMed**：判定口径必须与 DEFAULT_SOURCES
#: 同步，否则默认只跑 PubMed 时会因「EuropePMC 缺失」恒报 search_status != ok。
CORE_SOURCES = ("OpenAlex", "PubMed")

#: 用户未显式指定时的**默认检索集**（2026-10-26 用户裁定：Cochrane 默认不选中）。
#: 与 CORE_SOURCES 的区别：CORE_SOURCES 是 search_status 的判定口径（核心二源齐 → ok），
#: 不随默认值漂移；DEFAULT_SOURCES 只是「没配置时查哪些库」。文献检索默认只查原始研究。
#: **2026-12-14 用户裁定（A 方案）**：默认两源由 OpenAlex + EuropePMC 改为
#: **OpenAlex + PubMed**。依据：① 当天实测同一主题 PubMed 0.3–1.5s / EPMC 10–41s
#: 且间歇 503；② 原注释「PubMed 并入 EuropePMC、非独立可检索源」的前提不成立——
#: NCBI E-utilities 是完全独立的基础设施，自带 MEDLINE 与 CDSR 两条通道；
#: ③ EPMC 与 PubMed 的计数差异来自检索字段（EPMC 默认全文匹配 17,616 vs
#: TITLE_ABS 限定 4,793 vs PubMed 4,804），不是覆盖差异。
#: Europe PMC 降为补位源：ct-literature 的 --europepmc-backup 在 PubMed 无果时补跑；
#: 勾选 Cochrane 时仍自动补入 EuropePMC（见 _normalize_sources_for_search，
#: EPMC 的 CDSR 期刊过滤实测覆盖 5 条 vs PubMed [ta] 1 条，专项场景保留优势）。
#: Cochrane（纯综述库）需用户在「文献准备」首页显式勾选，勾选时自动强制纳入综述类型。
DEFAULT_SOURCES = ("OpenAlex", "PubMed")

# A1 选题阶段「检索数据源」可选池（规范化名）。
# 单一真源 = ct-literature `adapters/fetch_coze_unified._SOURCE_DISPLAY`（6 个走 Coze/
# 本地 fetch 的源）；此处保持一致（flow_menu.expected_sources 有同步断言）。
# ⚠️ 历史注释（2026-09-11）：「PubMed 并入 EuropePMC、非独立可检索源」
#   —— **2026-12-14 已推翻**：实测 NCBI E-utilities 与 ebi.ac.uk 是两套完全独立的
#   基础设施，PubMed 自带 MEDLINE + CDSR 双通道，0.3–1.5s 返回；而 EPMC 10–41s、
#   间歇 503。故把 PubMed 补回可选池，并设为默认核心源。
#   Cochrane 仍不是独立库——它是 EPMC 的 journal-filter 子模式（ct-literature
#   `--cochrane`），由勾选联动逻辑单独处理；Web of Science / Scopus 需授权 API，
#   ct-literature 不支持。
# 另有本地专属模式（非 Coze 源，未列入本池）：PROSPERO（`--with-prospero`，token-gated）、
# Guidelines（`--with-guidelines`，需预构建本地语料库）。
AVAILABLE_SOURCES = ("OpenAlex", "PubMed", "EuropePMC", "bioRxiv", "medRxiv",
                     "SemanticScholar", "arXiv")


def _normalize_sources_for_search(sources, include_reviews):
    """Cochrane 约束修正（2026-10-25 用户裁定：Cochrane 是 Meta 分析必备源）。

    Cochrane 在 ct-literature 里**不是独立库**，而是 Europe PMC 的 journal-filter
    子模式（`--cochrane`）：查询串追加 `JOURNAL:"Cochrane Database of Systematic
    Reviews"`，合并后再丢掉非 Cochrane 命中（clean Cochrane-only set）。由此两个
    硬约束，不处理就会「勾了 Cochrane → 0 结果」：

    1) **必须同选 EuropePMC** —— journal filter 作用于 EPMC leg；只勾 Cochrane 而
       未勾 EuropePMC 时该 leg 根本不跑。此处自动补入 EuropePMC。
    2) **必须放开综述** —— Cochrane 库内容 PUBLICATION_TYPE 全是 "Systematic
       Review" / "Meta-Analysis"，与 include_reviews=False 追加的
       `NOT (PUBLICATION_TYPE:"Review" OR "Systematic Review" OR "Meta-Analysis")`
       查询条件直接互斥。勾选 Cochrane 即表明用户要综述证据 → 强制 True。

    返回 (sources_normalized, include_reviews_effective)；sources 原样返回
    （None 保持 None = 默认核心源），仅在含 Cochrane 时改写。
    """
    srcs = [str(s) for s in (sources or []) if str(s).strip()]
    if not any(_src_key(s) == "cochrane" for s in srcs):
        return sources, bool(include_reviews)
    if not any(_src_key(s) in ("europepmc", "pubmed", "medline", "pmc") for s in srcs):
        srcs.append("EuropePMC")
    return srcs, True


def _src_key(name):
    """来源名归一键：忽略大小写与空格 / 连字符 / 下划线差异。"""
    return re.sub(r"[\s\-_]+", "", str(name or "")).lower()


#: 来源名归一表（2026-09-17 修复「核心源误判」）：coze 统一端返回的 `studies.source`
#: 是**小写 raw key**（openalex / europepmc），本地 `fetch_*` 返回规范名
#: （OpenAlex / EuropePMC）。旧实现把 raw key 直接当 by_source 的键，与 CORE_SOURCES
#: 逐字符串比对必然失配 → 核心二源被判「全部缺位」→ search_status 误报 error
#: （实测：by_source={'openalex':13,'europepmc':3} 被判 error，实际检索成功）。
# NOTE: meta 域专属来源归一表——故意与 lit_norm_core._SOURCE_CANON 不同步。
# 来源宇宙来自 AVAILABLE_SOURCES（meta 专用），且空值归 "unknown"；非漂移。
# **2026-12-14 关键修正**：`pubmed` 原先归并为 "EuropePMC"（当时的理由是"PubMed
# 已被 EPMC 覆盖"）。默认源改为 OpenAlex + PubMed 后，若仍把 PubMed 命中合并到
# EuropePMC 桶，`CORE_SOURCES` 里的 "PubMed" 将永远匹配不到 → search_status
# 恒报"缺核心源"。故拆开：MEDLINE（PubMed 子集）→ PubMed，PMC 全文库→ EuropePMC。
_SOURCE_CANON = {_src_key(n): n for n in AVAILABLE_SOURCES}
_SOURCE_CANON.update({
    "europepmc": "EuropePMC", "pubmed": "PubMed",
    "medline": "PubMed", "pmc": "EuropePMC",
    "semanticscholar": "SemanticScholar", "s2": "SemanticScholar",
})


def _canon_source(src):
    """归一来源名；**未知来源原样保留**（不吞信息，出现新源时人工能看见）。"""
    s = str(src or "").strip()
    if not s:
        return "unknown"
    return _SOURCE_CANON.get(_src_key(s), s)


def _collect_source_queries(out_dir, strategy=None, year_from=None, year_to=None,
                            study_design="all"):
    """PRISMA 检索式留痕（2026-12-10）：采集 ct-literature 各源实际执行的查询串。

    ct-literature 把每个源的 query / review_type / 年份窗写进 out_dir 下的
    ``<source>.json``。该文件按目录共享、会被后跑覆盖，故必须在 A2 检索完成后
    立即采集并写入会话 stage_result，导出时只读会话、不再依赖目录文件。
    """
    from datetime import datetime, timedelta, timezone
    _names = ("openalex", "europepmc", "pubmed", "biorxiv", "medrxiv", "arxiv")
    _captured = datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds")
    _st = strategy or {}
    rows = []
    for _n in _names:
        _p = os.path.join(out_dir or ".", _n + ".json")
        if not os.path.isfile(_p):
            continue
        try:
            with open(_p, "r", encoding="utf-8") as _f:
                _d = json.load(_f)
        except Exception:  # noqa: BLE001 —— 单个源输出损坏不影响其它源留痕
            continue
        if not isinstance(_d, dict):
            continue
        rows.append({
            "source": _d.get("source") or _n,
            "query": _d.get("query") or _st.get("translated_query") or "",
            "review_type": _d.get("review_type") or study_design or "all",
            "year_from": _d.get("year_from") if _d.get("year_from") is not None else year_from,
            "year_to": _d.get("year_to") if _d.get("year_to") is not None else year_to,
            "count": _d.get("count") if _d.get("count") is not None else (_d.get("hit_count") or 0),
            "captured_at": _captured,
        })
    return rows


def export_search_log_xlsx(session_path, out_path, lang="zh"):
    """导出 PRISMA 检索式记录（2026-12-10）：每个数据库实际执行的检索串 +
    归一化前后对照 + 检索日期 + 检索设置。数据全部取自会话，不重新联网。

    返回 (out_path, n_sources)。
    """
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font
    from fullflow import FullflowSession

    sess = FullflowSession.load(session_path)
    st = _a2_stage_of(sess) or {}
    sr = st.get("stage_result") or {}
    strategy = sr.get("search_strategy") or {}
    rows = sr.get("search_log") or []
    nha = st.get("next_human_action") or {}
    cov = nha.get("coverage") or {}
    cfg = (sess.data.get("cfg") or {}) if isinstance(sess.data, dict) else {}
    zh = not str(lang).startswith("en")
    wb = Workbook()
    ws = wb.active
    ws.title = zh and "检索式记录" or "Search Log"
    ws.column_dimensions["A"].width = 22
    ws.column_dimensions["B"].width = 90
    ws.column_dimensions["C"].width = 18
    ws.column_dimensions["D"].width = 18
    ws.column_dimensions["E"].width = 14
    ws.column_dimensions["F"].width = 22

    def _section(text):
        r = ws.max_row + 1
        c = ws.cell(r, 1, text)
        c.font = Font(bold=True)
        return r

    def _kv(k, v):
        r = ws.max_row + 1
        ws.cell(r, 1, k)
        ws.cell(r, 2, str(v if v is not None else "")).alignment = Alignment(wrap_text=True)

    _section(zh and "一、会话与检索日期" or "1. Session and search date")
    _kv(zh and "会话 ID" or "Session ID", sess.data.get("pipeline_id") or "")
    _kv(zh and "研究主题" or "Topic", sess.data.get("topic") or "")
    _kv(zh and "创建时间" or "Created", sess.data.get("created_at") or "")
    _kv(zh and "检索日期/采集时间" or "Search date / captured",
        (rows[0].get("captured_at") if rows else sess.data.get("updated_at")) or "")
    _kv(zh and "检索指纹" or "Search fingerprint", sr.get("search_fingerprint") or "")
    _kv(zh and "结果来源" or "Result source",
        (zh and "复用上次检索" or "reused") if sr.get("_search_reused")
        else (zh and "本次联网检索" or "live search"))

    _section(zh and "二、检索式归一化前后对照" or "2. Query normalization")
    _kv(zh and "原始主题" or "Original topic", strategy.get("raw_topic") or "")
    _kv(zh and "提交给各源的通用串" or "Common query sent to sources",
        strategy.get("translated_query") or "")
    _norm = strategy.get("query_normalized") or {}
    if _norm:
        _kv(zh and "归一化前" or "Before normalization", _norm.get("raw") or "")
        _kv(zh and "归一化后" or "After normalization", _norm.get("query") or "")
        _kv(zh and "处理说明" or "Notes", "；".join(_norm.get("notes") or []))
    _kv(zh and "翻译/归一审计" or "Translation audit",
        "；".join(strategy.get("translation_hits") or []))

    _section(zh and "三、各数据库实际检索式" or "3. Actual query per database")
    hdr = [zh and "数据源" or "Source", zh and "实际检索式" or "Actual query",
           zh and "研究设计" or "Study design", zh and "起始年" or "From year",
           zh and "截止年" or "To year", zh and "命中数" or "Hits"]
    ws.append([])
    for i, h in enumerate(hdr, 1):
        c = ws.cell(ws.max_row, i, h)
        c.font = Font(bold=True)
    for row in rows:
        ws.append([row.get("source") or "", row.get("query") or "",
                   row.get("review_type") or "", row.get("year_from") or "",
                   row.get("year_to") or "", row.get("count") or 0])
        ws.cell(ws.max_row, 2).alignment = Alignment(wrap_text=True)
    if not rows:
        ws.append(["", (zh and "无留痕：本次检索未产生各源输出文件"
                        or "No log: no per-source output captured"), "", "", "", ""])

    _section(zh and "四、检索设置" or "4. Search settings")
    _kv(zh and "检索上限" or "Max results", cfg.get("max_results") or "")
    _kv(zh and "起始年 / 截止年" or "From / to year",
        "%s / %s" % (cfg.get("year_from") or "", cfg.get("year_to") or ""))
    _kv(zh and "研究设计" or "Study design", cfg.get("study_design") or "all")
    _kv(zh and "纳入综述" or "Include reviews", cfg.get("include_reviews"))
    _kv(zh and "数据源" or "Sources", ",".join(strategy.get("sources") or cfg.get("sources") or []))
    _kv(zh and "预印本回退" or "Preprint fallback", cfg.get("include_preprint_fallback"))
    _kv(zh and "额外排除词" or "Extra exclusion terms",
        strategy.get("exclusion_terms") or cfg.get("exclusion_terms") or "")
    _kv(zh and "各源命中数" or "Hits by source",
        "；".join("%s=%s" % (k, v) for k, v in sorted((cov.get("by_source") or {}).items())))

    os.makedirs(os.path.dirname(os.path.abspath(out_path)) or ".", exist_ok=True)
    wb.save(out_path)
    return out_path, len(rows)


def _a2_coverage_nha(studies, outs2, card, max_results, year_from, strategy=None):
    """A2 检索策略/覆盖确认 payload（软停）。

    展示各库条数、检索状态、撤稿数、原始主题、优化翻译后的检索式与未译残留，
    供人工闸确认。核心防「沉默漏检」：无 token 静默跳库 / skill 缺失返回空时，
    by_source 缺库 + search_status!=ok 即暴露；检索式展示优化翻译结果而非原始输入。

    判定口径（2026-09-10 用户裁定）：`search_status` 只由 CORE_SOURCES 决定 ——
    核心二源都有数据即 "ok"；核心源缺位才降级（error/partial）。原始 CLI 返回码
    另存 `cli_status` 供审计，不再直接当告警依据，避免 arXiv/无 key 源常态噪声刷屏。
    2026-09-17：来源名先经 `_canon_source` 归一（coze 端返回小写 raw key），否则核心源
    会被逐字符串比对误判为「全部缺位」而误报 error。
    """
    strategy = strategy or {}
    by_source = {}
    raw_by_source = {}   # 归一前的原始键（coze 小写 / 本地规范名），仅作审计留痕
    for s in studies:
        if isinstance(s, dict):
            raw = s.get("source") or "unknown"
            raw_by_source[raw] = raw_by_source.get(raw, 0) + 1
            src = _canon_source(raw)
            by_source[src] = by_source.get(src, 0) + 1
    # 2026-10-25：用户要求「各数据库条数应包含所有（被请求的）源」。
    # 原先 by_source 只统计实际返回了文献的源，0 命中的库不显示 —— 用户无法
    # 区分「没选这个库」与「选了但静默漏检」。此处把本次请求的源（card.params.sources，
    # 逗号分隔串）全部补入 by_source，缺失置 0，让缺库在概览里显性可见。
    _req_sources = []
    try:
        _params = (card or {}).get("params") or {}
        _raw_sources = _params.get("sources")
        if isinstance(_raw_sources, str):
            _req_sources = [x.strip() for x in _raw_sources.split(",") if x.strip()]
        elif isinstance(_raw_sources, (list, tuple)):
            _req_sources = [str(x).strip() for x in _raw_sources if str(x).strip()]
    except Exception:  # noqa: BLE001
        _req_sources = []
    for _s in _req_sources:
        _cs = _canon_source(_s)
        if _cs and _cs != "unknown" and _cs not in by_source:
            by_source[_cs] = 0
    # Cochrane 专项口径（2026-10-25）：Cochrane 是 EuropePMC 的 journal-filter 子模式，
    # 命中记录的 source 字段仍是 EuropePMC / OpenAlex，仅 publication 为 "Cochrane
    # Database of Systematic Reviews"。若只按 source 计数，用户勾了 Cochrane 却在
    # 「各数据库条数」里看不到它。此处按 journal 标记单列 Cochrane 桶；这些命中同时
    # 保留在其 source 桶中（不扣减），保持 total = len(studies) 可对账。
    if any(_src_key(_s) == "cochrane" for _s in _req_sources):
        _coch = sum(1 for _s in studies if isinstance(_s, dict)
                    and "cochrane" in str(_s.get("journal") or "").lower())
        by_source["Cochrane"] = _coch
    status = (outs2[0].get("status") if outs2 and isinstance(outs2[0], dict) else "n/a")
    core_missing = [s for s in CORE_SOURCES if by_source.get(s, 0) <= 0]
    search_ok = (not core_missing) and len(studies) > 0
    # 2026-10-29：本地 CLI 异常（典型 = 检索超时）但结果已由云端回退补齐时，
    # 明示「回退救回」，不再让用户只看到 error 而不知数据从何而来。
    cli_note = ""
    if status != "ok" and search_ok:
        _res = (outs2[0].get("result") or {}) if outs2 and isinstance(outs2[0], dict) else {}
        if _res.get("local_script_missing"):
            # 2026-12-12 S2：脚本未部署（确定场景，已跳过本地子进程）——与真实异常区分。
            cli_note = ("本地 ct-literature 脚本未部署，已跳过本地执行、结果由云端检索补齐；"
                        "如需启用本地引擎请通过运维补装脚本后重试。")
        else:
            _why = (_res.get("exception") or _res.get("stderr")
                    or _res.get("error") or "unknown")
            cli_note = (f"本地检索引擎异常（{_why}），结果已由云端检索回退补齐；"
                        "如需本地复跑请检查网络后重试。")
    retracted = sum(1 for s in studies if isinstance(s, dict) and s.get("is_retracted"))
    params = (card or {}).get("params") or {}
    raw_topic = strategy.get("raw_topic") or params.get("topic")
    translated_query = strategy.get("translated_query") or params.get("topic")
    untranslated = strategy.get("untranslated") or []
    fully = strategy.get("fully_translated", True)
    bits = [f"原始主题={raw_topic!r}", f"优化检索式={translated_query!r}"]
    if year_from is not None:
        bits.append(f"year≥{year_from}")
    bits.append(f"上限={max_results}")
    src_str = "、".join(f"{k}={v}" for k, v in sorted(by_source.items())) or "无来源标注"
    warn = ""
    if core_missing:
        warn = f" ⚠️ 核心源未返回：{'、'.join(core_missing)}，结果可能不完整，请核查检索配置。"
    elif not studies:
        warn = " ⚠️ 本次检索未返回任何结果，请核查检索配置。"
    prompt = (f"检索策略确认（软停）：{'; '.join(bits)} → 合并 {len(studies)} 篇（{src_str}）。"
              + warn
              + (f" ℹ️ {cli_note}" if cli_note else "")
              + (f" 含撤稿 {retracted} 篇。" if retracted else "")
              + ("" if fully else
                 " ⚠️ 检索式未完整翻译为英文（残留：%s）：请自行翻译为英文检索词，"
                 "填入「优化翻译后检索式」后重跑检索 —— 中文词送境外库"
                 "（OpenAlex / EuropePMC）会明显漏检。"
                 % ("、".join(untranslated) or "见「未翻译残留」面板"))
              + " 请确认覆盖充分，或调整查询/库后重跑。")
    coverage = {
        "total": len(studies),
        "by_source": by_source,
        # 归一前的原始键（审计留痕）：可核对「coze 小写 raw key 已被归一」而非被丢弃
        "by_source_raw": raw_by_source,
        # 核心源口径（2026-09-10 裁定）：核心二源齐 → ok；否则 error/partial。
        "search_status": "ok" if search_ok else ("error" if status != "ok" else "partial"),
        # 原始 CLI 返回码与核心源缺位清单（审计用，不参与告警判定）
        "cli_status": status,
        # 2026-10-29：本地引擎异常但已回退救回时的明示说明（search_status=ok 时也有值）
        "cli_note": cli_note,
        "core_sources": list(CORE_SOURCES),
        "core_missing": core_missing,
        "retracted": retracted,
        "raw_topic": raw_topic,
        "query": translated_query,
        "translated_query": translated_query,
        "untranslated": untranslated,
        "fully_translated": fully,
        "translation_hits": strategy.get("translation_hits", []),
        "year_from": year_from,
        "max_results": max_results,
    }
    return {
        "type": "confirm",
        "prompt": prompt,
        "required": True,
        "gate": "none",
        "coverage": coverage,
    }


def _a2_merged_nha(cov_nha, screened, strategy=None):
    """把 A2 检索覆盖载荷 与 原 A3 初筛载荷 合并为**单节点** next_human_action。

    用户裁定（2026-09-10）：A2 检索 与 A3 初筛 **合并为一个节点**「文献集」——
    检索完即在同一节点内去重 + 规则初筛，只软停一次、只产出一张合并表。本函数是
    该节点的唯一真源：对话菜单 / 工作台 / Excel 导出与回传都读这同一份载荷。

    键位刻意保留原名，避免下游漂移：
      coverage  （原 A2）—— 供「沉默漏检」告警与检索行渲染
      summary   （原 A3）—— 三态计数 + 文献类型分布
      decisions （原 A3）—— 逐条裁决行，Excel 导出/回传的匹配锚点
    """
    screen_nha = _a3_nha_from_screened(screened)
    return {
        "type": "review",
        "required": True,
        "gate": "none",
        "prompt": (f"{cov_nha.get('prompt', '')} "
                   f"同一节点内已去重并完成规则初筛：{screen_nha.get('prompt', '')}").strip(),
        "coverage": cov_nha.get("coverage") or {},
        "search_strategy": strategy or {},
        "summary": screen_nha.get("summary") or {},
        "decisions": screen_nha.get("decisions") or [],
    }


def run_block_a(topic, max_results=50, year_from=None, debug=False,
                out_dir=".", extraction_table=None, human_decision=None,
                use_coze=False, pause_at=None,
                inclusion_hints=None, auto_fetch=True, auto_fetch_dir=None,
                max_attempts=20, pdf_email=None,
                override_query=None, a1_report_override=None,
                override_screened=None, on_line=None,
                on_a4_event=None, start_stage=None, cached_envelope=None,
                workers=4, pdf_cache_map=None, include_reviews=False,
                sources=None, pdf_dir=None, topic_en=None,
                include_preprint_fallback=False,
                year_to=None, study_design="all", exclusion_terms=None,
                skip_a1=False):
    """本地优先 Block A 驱动器。返回与 run_pipeline 同构的 dict。

    - use_coze=False（默认）：A1/A3 走本地启发式，A2 走本地 ct-literature，A4 本地强执闸。
    - human_decision：A4 红线闸人工放行凭据 {"stage_id": A4, "action": "approved"}
      （兼容单 dict 或 list 累积凭据）。
      未提供且 A4 闸触发 → done=False / await_human=True / gate="extraction_review"。
    - pause_at：P3 软停靠集合（fullflow HITL）。算完某阶段若 sid ∈ pause_at 且未持
      对应 approved 凭据 → 提前软停（done=False / await_human=True / gate=None /
      pause=True）。默认 None = 现状行为（仅 A4 红线闸停）。
    - on_line：可选回调 f(line)，实时接收 A2 检索（ct-literature 子进程）的进度输出，
      供工作台底部信息栏展示；None = 现状行为（不转发）。
    """
    env = build_block_a_env(topic, max_results, year_from)
    pid = env["pipeline_id"]
    stages = []
    tool_card_outputs = []

    # ---- 续跑优化：start_stage ∈ {A3, A4} 且缓存信封含 A1/A2 → 跳过整块重算，
    # 直接复用已算好的早期阶段，仅跑 A3（下载）/ A4（提取）。典型场景：合并节点
    # （A2 文献集）已批准且无 revise，避免重复全库检索 + 规则初筛的分钟级无谓等待，
    # 并**保住人工在 Excel 上做的复核**（此前只在 A3 已批准时才复用 → 批准 A2 会整块重跑）。----
    # ---- 回退复用（2026-09-20）：`rewind()` 现在保留目标块的信封作为**复用源**
    # （见 FullflowSession.rewind），故 cached_envelope 在回退进 A 之后依然可用。
    # 两条复用路径都免联网：
    #   · start_stage ∈ {A3, A4}（A2 已批准且无修订）→ 直接复用 A1/A2，只跑 A3/A4（原逻辑）；
    #   · start_stage is None（回退进 A 块，A2 的 approved 已被作废）→ 比对**检索指纹**，
    #     一致则复用已检索的 studies 与 A1 查重探针，只重跑规则初筛，并在 A2 闸重新停下。
    # 指纹覆盖检索式/年限/上限/数据源/纳入综述 —— 任一改动即失效，自动回到真实联网检索。
    # 「强制重新联网检索」（前端勾选）由 fullflow 清空该信封实现，此处无需额外分支。
    _cid = ({(s.get("stage") or {}).get("id"): s
             for s in (cached_envelope.get("stages") or [])}
            if cached_envelope else {})
    _reuse_src = None
    if start_stage is None and _cid:
        _c2 = _cid.get(A2) or {}
        _c2sr = _c2.get("stage_result") or {}
        if _c2sr.get("studies") and _cid.get(A1):
            _reuse_src = {"a1": _cid.get(A1), "a2": _c2, "sr": _c2sr}

    # Cochrane 约束修正（2026-10-25）：Cochrane 是 EuropePMC journal-filter 子模式，
    # 勾选时自动补 EuropePMC 并强制纳入综述（详见 _normalize_sources_for_search）。
    # 在此处一次性规范化，保证 A1 记录 / 检索指纹 / 真实检索三者口径一致。
    sources, include_reviews = _normalize_sources_for_search(sources, include_reviews)

    a4_only = False
    if start_stage in ("A3", "A4") and cached_envelope:
        _s1, _s2 = _cid.get(A1), _cid.get(A2)
        if _s2:   # A2 存在即可复用；A1 可能缺失（文献准备从 A2 起步的会话不含 A1）
            _r2 = _s2.get("stage_result") or {}
            _studies = _r2.get("studies") or []
            _screened = _r2.get("screened") or []
            # 旧会话兼容：A2/A3 尚未合并时 screened 挂在独立 A3 阶段
            _s3 = _cid.get(A3)
            if not _screened and _s3:
                _screened = (_s3.get("stage_result") or {}).get("screened") or []
            if _studies or _screened:
                studies, screened = _studies, _screened
                stages = ([_s1] if _s1 else []) + [_s2] + ([_s3] if _s3 else [])
                tool_card_outputs = []
                for _s in stages:
                    tool_card_outputs += (_s.get("tool_cards") or [])
                hints = (inclusion_hints if inclusion_hints is not None
                         else _derive_inclusion_hints(topic))
                a4_only = True

    # 2026-12-16 修「批准 A2 / 中断下载后继续下载 → 倒退回废弃的选题契约 A1 页」：
    #   文献准备从 A2 起步的会话，A1 闸门永远不该出现。两条触发链都会让 A 块从头跑并软停 A1：
    #     ① A2 带 revision（screened 裁决）批准 → start_stage=None；
    #     ② 中断返回 / rewind 作废 A2 凭据后继续下载 → 凭据为空。
    #   fullflow 层据会话历史决策算出 skip_a1（曾处理 A2 且从未处理 A1）并透传；
    #   skip_a1=True 时直接跳过 A1 软停。仍保留旧凭据判据作兜底（兼容未传 skip_a1 的调用）。
    _a2_cred = _any_approve(human_decision, A2)
    if not a4_only and start_stage != "A2" and not _a2_cred and not skip_a1:
        # A1 — 本地启发式选题（2026-11-19 P0 修复 C2：移除 CT.gov 注册库探针）
        # 文献准备从 A2 起步（2026-10-21 用户裁定）：A1 选题闸门仅在「选题评估」内运行，
        # 「文献准备」直接进 A2 检索，跳过 A1 选题启发式与注册库探针。
        # 2026-11-19：ClinicalTrials.gov 注册试验数已从选题链路彻底移除（注册≠发表，
        # 与「可纳入 Meta 的原始研究」不是一回事，references/topic-selection.md:115-116）。
        # 旧版此处跑 a1_registry_check（timeout 180s）后结果被 a1_topic_selection:384
        # 强制置 None 丢弃 —— 纯白跑 + 拖慢回退；现直接不跑，registry_probe 保持 None。
        rep1, nha1 = a1_topic_selection(topic, registry_probe=None, topic_en=topic_en)
        # A1 页面「纳入综述」开关初值 = 本次 A 块配置（A1 revision 可随后覆盖）
        rep1["include_reviews"] = bool(include_reviews)
        # A1 页面「检索数据源」初值 = 本次 A 块配置（A1 revision 可随后增减）。
        # sources 是用户选题阶段选定的「要检索的库」子集；None → 用核心源全量。
        rep1["sources"] = list(sources) if sources else list(DEFAULT_SOURCES)
        s1 = _mk_stage(A1, 0, "await_human", rep1, nha1)
        stages.append(s1)
        _st = _soft_stop(env, pid, stages, tool_card_outputs, s1, A1, pause_at, human_decision)
        if _st:
            # 复用源续存（2026-09-20）：A1 闸停靠时把缓存的 A2 阶段一并带进返回信封
            # （status 改写为 pending，故 build_state 不展示其旧结果；也正因 pending，
            # 回退选择器仍能把它当成可回退节点）。这样「打回 A1 → 未改就批准」之后，
            # A2 依旧能按检索指纹复用，不必再等 ~2 分钟全库检索。
            # 只在**真的停在 A1**时注入——A1 已批准时下面会现算出新的 s2，注入会造成
            # 同一信封出现两个 A2 阶段（重复 stage id）。
            _pending_a2 = (_reuse_src or {}).get("a2")
            if _pending_a2 and isinstance(_pending_a2.get("stage"), dict):
                _p = dict(_pending_a2)
                _p["stage"] = {**_pending_a2["stage"], "status": "pending"}
                _st["stages"] = list(_st.get("stages") or []) + [_p]
            return _st

    if not a4_only:
        # A2（合并节点「文献集」）— 🟡 软停靠：检索覆盖确认 + 同节点内去重/规则初筛。
        # 用户裁定（2026-09-10）：原 A2 检索 与 A3 初筛合并为一个节点，只软停一次、
        # 只产出一张合并表（检索结果 + 裁决/理由/文献类型确认列）。
        # 检索主题优先级（2026-12-10）：A2 手改检索式 > 关键字英文翻译(topic_en) > 原始 topic。
        # PICOS 已从检索链路彻底移除（实测命中腰斩 + 主题偏移），a1_report_override 参数
        # 保留仅为 API 兼容，fullflow 恒传 None —— 不再有 PICOS 拼串进入检索式。
        search_topic = (override_query if override_query is not None
                        else (a1_report_override or topic))
        if on_line:
            on_line("[A2] 正在规范化检索式：%s" % str(search_topic)[:120])
        # 检索式翻译前置（关联 ct-base 权威 kw_localize，对照表 + 外接 API 兜底）：
        # 原始中文/混合主题 → 干净英文检索式，再交给 ct-literature 多库检索。
        # 展示与真实检索都用翻译后的检索式，而非原始输入——避免「部分翻译混合串 →
        # 境外库 0 命中 → 只检索了 OpenAlex」式的沉默漏检。
        strategy = _translate_topic_authoritative(search_topic)
        # 2026-12-10 用户裁定：成型布尔检索式（PubMed/EPMC 网页导出，带
        # TITLE_ABS:/PUB_YEAR: 等字段标签）→ 归一化成各源通用关键词串。
        # OpenAlex 基座 search= 不支持字段标签（整条 EPMC 布尔串 0 命中），
        # 归一化后由各源 fetch 层翻译成自己的方言。年份窗口单独提取；
        # 前端已显式填起始年时以用户值为准，仅在留空时用检索串提取值兜底。
        _norm = _literature_probe.normalize_structured_query(
            strategy["translated_query"])
        if _norm.get("changed"):
            _extracted_year = _norm.get("year_from")
            strategy["translated_query"] = _norm["query"]
            strategy["query_normalized"] = _norm
            _hits = list(strategy.get("translation_hits") or [])
            _hits.append("成型检索式已归一化为通用关键词串：%s" % _norm["query"])
            _hits.extend(_norm.get("notes") or [])
            if _extracted_year:
                if year_from is None:
                    year_from = _extracted_year
                    _hits.append("起始年由检索串提取为 %s（前端未填）" % _extracted_year)
                else:
                    _hits.append("检索串含起始年 %s，前端已填 %s → 以用户填写为准"
                                 % (_extracted_year, year_from))
            strategy["translation_hits"] = _hits
            if on_line:
                on_line("[A2] 成型检索式已归一化 → %s" % _norm["query"])
        elif _norm.get("notes"):
            # fail-safe 分支（NOT 排除语义 / 纯年份串）：未做归一化，
            # 但必须在 A2 面板说明原因，避免用户以为字段限定会自动生效。
            strategy["query_normalized"] = _norm
            _hits = list(strategy.get("translation_hits") or [])
            _hits.extend("检索式提示：" + n for n in _norm["notes"])
            strategy["translation_hits"] = _hits
            if on_line:
                for _n in _norm["notes"]:
                    on_line("[A2] 检索式提示：%s" % _n)
        if on_line:
            on_line("[A2] 检索式已就绪 → %s" % str(strategy["translated_query"])[:160])
        # 2026-12-10：检索时间窗与研究设计随策略落盘，供 A2 面板审计与 PRISMA 检索式快照导出。
        strategy["year_to"] = year_to
        strategy["study_design"] = study_design
        strategy["exclusion_terms"] = exclusion_terms
        # 检索指纹比对：一致 → 复用上次 studies，跳过 ct-literature 全库检索（实测约 2 分钟）。
        # 指纹不同（改了检索式 / 年限 / 上限 / 数据源 / 纳入综述）→ 走真实检索，绝不静默给旧结果。
        _fp = a2_search_fingerprint(strategy["translated_query"], max_results,
                                    year_from, include_reviews, sources,
                                    include_preprint_fallback,
                                    year_to=year_to, study_design=study_design)
        _cached_fp = ((_reuse_src or {}).get("sr") or {}).get("search_fingerprint")
        search_reused = bool(_reuse_src and _cached_fp and _cached_fp == _fp)
        if search_reused:
            studies = _reuse_src["sr"].get("studies") or []
            outs2, _card2 = [], None
            # 检索式快照随复用结果继承，导出时仍能给出原始执行记录。
            search_log = _reuse_src["sr"].get("search_log") or []
            # coverage 载荷：prompt 按复用的 studies 现算（来源计数与实际一致），
            # 再把缓存的 coverage 盖回去，保留 search_status / cli_status 等审计字段。
            cov_nha = _a2_coverage_nha(studies, [], None, max_results, year_from,
                                       strategy=strategy)
            _cov_cached = (_reuse_src["a2"].get("next_human_action") or {}).get("coverage")
            if _cov_cached:
                cov_nha["coverage"] = _cov_cached
            cov_nha["prompt"] = ("♻ 检索输入与上次一致（指纹 %s），已**复用上次检索结果**、"
                                 "未联网重跑；如需刷新请用「强制重新联网检索」重跑本节点。 %s"
                                 % (_fp, cov_nha.get("prompt") or ""))
            if on_line:
                on_line(f"[A2] 检索指纹 {_fp} 未变 → 复用上次检索结果"
                        f"（{len(studies)} 篇，跳过联网检索）")
        else:
            studies, outs2, _card2 = a2_literature_search(
                strategy["translated_query"], max_results, year_from, out_dir,
                on_line=on_line, include_reviews=include_reviews, sources=sources,
                include_preprint_fallback=include_preprint_fallback,
                year_to=year_to, study_design=study_design)
            tool_card_outputs += outs2
            cov_nha = _a2_coverage_nha(studies, outs2, _card2, max_results, year_from,
                                       strategy=strategy)
            # 2026-12-10：各源实际检索串立即落会话，供 PRISMA 检索式快照导出。
            search_log = _collect_source_queries(out_dir, strategy, year_from,
                                                 year_to, study_design)
        # 同节点内立刻初筛（摘要级纳入门控；inclusion_hints None 时由主题自动派生）
        if on_line:
            on_line("[A2] 检索结果已汇总（%d 篇），开始规则初筛…" % len(studies))
        hints = inclusion_hints if inclusion_hints is not None else _derive_inclusion_hints(topic)
        # 2026-12-13：相关性打分统一走后端公用资产 lit_score_relevance（算法真源
        # ct-py-backend/relevance_ops.py，与 ct-literature 同源）——此前 meta 直调
        # ct-search 路径完全跳过打分，裁决表「相关性」列恒空。本地不重造轮子：
        # 后端不可用则不打分并显式告警（fail loud，不伪造 0.5）。
        studies = _backend_score_relevance(studies, topic, on_line)
        if override_screened is not None:
            # Phase 2 真接缝：直接用人工回传的逐条裁决，不重跑启发式（不覆盖人工裁决）
            screened = override_screened
        else:
            screened, _ = a3_screening(studies, inclusion_hints=hints,
                                       exclusion_terms=exclusion_terms)
        if on_line:
            on_line("[A2] 规则初筛完成：纳入 %d / 共 %d 篇"
                    % (len(screened or []), len(studies)))
        nha2 = _a2_merged_nha(cov_nha, screened, strategy)
        s2 = _mk_stage(A2, 1, "await_human",
                       {"studies": studies, "n": len(studies),
                        "coverage": cov_nha.get("coverage"),
                        "search_strategy": strategy,
                        # 2026-12-10：PRISMA 检索式记录（各源实际 query + 归一化前后 + 日期）。
                        "search_log": search_log,
                        "screened": screened, "n_screened": len(screened),
                        # 检索指纹（2026-09-20）：回退复用判据，也是审计依据
                        # （「这次结果是复用还是重跑」可回溯）。
                        "search_fingerprint": _fp,
                        "_search_reused": search_reused},
                       nha2, [_card2])
        stages.append(s2)
        _st = _soft_stop(env, pid, stages, tool_card_outputs, s2, A2, pause_at, human_decision)
        if _st:
            return _st

    # A3 — PDF 全文下载（🟡 软停；2026-09-17 用户裁定：从 A4 拆出为独立节点）
    # 刻意放在 a4_only 块之外：复用 A1/A2 缓存时（start_stage ∈ {A3, A4}）同样要执行下载。
    # 已完成（持 approved 凭据）则跳过，避免「批准 A3 后又重新下载一遍」。
    if not _any_approve(human_decision, A3):
        if on_line:
            on_line("[A3] 开始下载 PDF（候选 %d 篇）…"
                    % len(locals().get("screened") or []))
        rep3, nha3 = a3_pdf_download(
            studies, screened, pdf_dir=(pdf_dir or auto_fetch_dir),
            max_attempts=max_attempts, inclusion_hints=hints, pdf_email=pdf_email,
            on_a4_event=on_a4_event, workers=workers, pdf_cache_map=pdf_cache_map,
            include_preprint_fallback=include_preprint_fallback,
        )
        s3 = _mk_stage(A3, 2, "await_human", rep3, nha3)
        stages.append(s3)
        _st = _soft_stop(env, pid, stages, tool_card_outputs, s3, A3, pause_at, human_decision)
        if _st:
            return _st

    # A4 — 数据提取（🔴 红线闸；**默认隐藏备用**：features.a4_extraction 关闭时整段跳过，
    # 流程在 A3（PDF 下载）之后即可结束，或由用户上传数据跳到 Block B）。
    # pdf_dir（2026-09-11）：A4 菜单首次出现时用户登记的本地 PDF 路径，覆盖默认缓存目录，
    # 使本地已有 PDF 优先被抽取（fullflow 从 A4 修订键 / cfg.pdf_dir 注入）。
    if features.a4_extraction_enabled():
        rep4, nha4 = a4_data_extraction(
            screened, extraction_table=extraction_table, studies=studies,
            auto_fetch=auto_fetch,
            auto_fetch_dir=(pdf_dir or auto_fetch_dir),
            max_attempts=max_attempts, inclusion_hints=hints, pdf_email=pdf_email,
            on_a4_event=on_a4_event, workers=workers, pdf_cache_map=pdf_cache_map,
        )
        s4 = _mk_stage(A4, 3, "await_human", rep4, nha4)
        stages.append(s4)

        base = {
            "pipeline_id": pid, "pipeline": env["pipeline"],
            "stages": stages, "attachments": [], "tool_card_outputs": tool_card_outputs,
        }

        gate = (s4.get("next_human_action") or {}).get("gate")
        if s4.get("_gate_blocked"):
            if _any_approve(human_decision, A4):
                return {**base, "done": True, "await_human": False, "gate": None,
                        "final": s4, "human_decisions": [human_decision]}
            return {**base, "done": False, "await_human": True, "gate": gate, "final": s4}

        return {**base, "done": True, "await_human": False, "gate": None, "final": s4}

    # 未启用 A4：Block A 以最后阶段（A3 下载 / 或缓存放行时的既有阶段）收尾
    base = {
        "pipeline_id": pid, "pipeline": env["pipeline"],
        "stages": stages, "attachments": [], "tool_card_outputs": tool_card_outputs,
    }
    return {**base, "done": True, "await_human": False, "gate": None,
            "final": stages[-1] if stages else None}
