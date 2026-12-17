# -*- coding: utf-8 -*-
"""Phase 2 · Block B 管线驱动器（分析结果产出；本地只做编排 + 收发，计算上 coze）。

设计约束（对齐 contracts/pipeline_stage/v1.0.0/SPEC.md §9 / 架构终态原则 2026-09-01）：

- **coze = 唯一计算真相源**：B1 计算经 coze_client.run_stage 发往 ct-meta R 引擎（23 图/NMA/TSA）。
  本地不保留独立计算引擎；coze 未授权/失败 → 返回结构化错误，绝不回退本地（ct-base §5 授权门控）。
- **本地仅编排 + 收发**：本模块构造信封、调用 run_stage、消费返回 stats、驱动 B1→B2→B3→B4 阶段
  序列与 HITL 软停靠/红线闸。B1 的 pairwise 由 coze 产出，stats 经 _coze_stats_to_pairwise 映射为
  本地 pairwise 形状（对数尺度同构），供 B2/B3/B4 原样消费（零行为变更）。
- **b1_pairwise_python 仅回归/调试 oracle**（engine="local"），非运行路径，不进入发布计算。
- **NMA 暂本地 R**（b1_nma_r，待迁 coze）；B2 GRADE / B3 过度声明 / B4 质量门为本地启发式，
  同为待迁 coze 的计算大脑（见 contracts/migration）。
- B3 过度声明检测为**单点实现**，被 B4（质量门）与 C2（AI 评审，Phase 3）复用。
- 阶段序列（SPEC §9）：
    B1.meta_analysis      双范式 meta 分析（pairwise + NMA）
    B2.grade              半自动 GRADE
    B3.overclaim          过度声明检测（12 模式）
    B4.quality_gate       质量门三重（GRADE + 过度声明 + 人工闸），🔴 final_inclusion 红线
- 返回结构与 run_pipeline / run_block_a 同构：{done, await_human, gate, final, stages[],
  attachments[], tool_card_outputs[]}，便于上层统一消费。

依赖：coze_client（CONTRACT_VERSION / STAGE_SCHEMA_ID / _REDLINE_GATES / run_stage / AuthRequiredError）。
网络/R 动作在 b1_nma_r（本地 R）与 coze_client.run_stage（coze R）内部，测试可 monkeypatch。
"""

import json
import math
import os
import re
import subprocess
import tempfile
import uuid

import numpy as np

import coze_client as cc
import interpretation
from interpretation import interpret_result

# 输出语言（2026-10-29）：只影响 B2/B3/B4 的**叙述文案**，不影响任何统计口径。
# 用 contextvar：工作台在线程池里并发跑请求，模块级变量会串语言。
import contextvars as _ctxvars

_LANG = _ctxvars.ContextVar("block_b_lang", default="zh")


def _is_en() -> bool:
    return str(_LANG.get() or "zh").lower().startswith("en")


def _t(zh, en):
    """按当前语言取文案。"""
    return en if _is_en() else zh

# 本机唯一正确的 R（见用户内存 LRN：C:/Tools/R-4.6.1/bin/Rscript.exe）
R_BIN = "C:/Tools/R-4.6.1/bin/Rscript.exe"

# ---- Block B 阶段 ID（SPEC §9，严格匹配 coze 端编排对齐） ----
B1 = "B1.meta_analysis"
B2 = "B2.grade"
B3 = "B3.overclaim"
B4 = "B4.quality_gate"
BLOCK_B_SEQUENCE = [B1, B2, B3, B4]
BLOCK_B_TOTAL = len(BLOCK_B_SEQUENCE)

# 效应量零值（用于 CI 是否跨零判断）：OR/HR/RR 类零值=1，MD/SMD 类零值=0
_EFFECT_NULL = {"OR": 1.0, "HR": 1.0, "RR": 1.0, "MD": 0.0, "SMD": 0.0, "RD": 0.0}


# ---------------------------------------------------------------------------
# 信封构造（本地「prompt → 合法入参」层）
# ---------------------------------------------------------------------------
def build_block_b_env(extracted_data=None, effect_measure="OR",
                      pipeline_id=None, query_origin=None):
    env = {
        "contract_version": cc.CONTRACT_VERSION,
        "schema": cc.STAGE_SCHEMA_ID,
        "pipeline_id": pipeline_id or f"blkB-{uuid.uuid4().hex[:8]}",
        "pipeline": {"name": "block_b", "block": "B", "cfg": {}},
        "request_id": str(uuid.uuid4()),
        "task": "meta_analysis",
        "params": {"effect_measure": effect_measure},
        "stage": {"id": B1, "index": 0, "total": BLOCK_B_TOTAL,
                  "intent": "run", "prev_stage_id": None},
        "stage_context": {"human_decisions": [], "tool_card_outputs": [], "artifacts": []},
    }
    if extracted_data is not None:
        env["params"]["extracted_data"] = extracted_data
    if query_origin:
        env["query_origin"] = query_origin
    return env


# ---------------------------------------------------------------------------
# 阶段响应构造（与 parse_stage_response 输出同构）
# ---------------------------------------------------------------------------
def _mk_stage(sid, index, status, stage_result, nha, tool_cards=None):
    nha = nha or {}
    return {
        "mode": "stage",
        "stage": {"id": sid, "index": index, "total": BLOCK_B_TOTAL, "status": status,
                  "prev_stage_id": BLOCK_B_SEQUENCE[index - 1] if index > 0 else None},
        "stage_result": stage_result,
        "next_human_action": nha,
        "tool_cards": tool_cards or [],
        "_gate_blocked": bool(
            nha.get("gate") in cc._REDLINE_GATES and nha.get("required")
        ),
    }


# ---------------------------------------------------------------------------
# B1 meta 分析：pairwise（纯 Python 主引擎）+ NMA（本地 R netmeta，优雅降级）
# ---------------------------------------------------------------------------
def _study_to_te_set(study, effect_measure):
    """把单条研究归一为 (TE, seTE)。支持 2x2（事件/样本）或预计算 (TE, seTE)。"""
    if "TE" in study and "seTE" in study:
        return float(study["TE"]), float(study["seTE"])
    # 2x2 表：ai=试验组事件, bi=试验组样本, ci=对照组事件, di=对照组样本
    a = float(study.get("ai", study.get("event_e", 0)))
    b = float(study.get("bi", study.get("n_e", 0)))
    c = float(study.get("ci", study.get("event_c", 0)))
    d = float(study.get("di", study.get("n_c", 0)))
    if b <= 0 or d <= 0:
        return None
    # Haldane-Anscombe 0.5 校正避免 0 单元格
    a, c = a + 0.5, c + 0.5
    b, d = b + 0.5, d + 0.5
    if effect_measure in ("OR", "HR", "RR"):
        TE = math.log((a * d) / (b * c))
        se = math.sqrt(1.0 / a + 1.0 / b + 1.0 / c + 1.0 / d)
    else:  # 连续型 MD
        m1 = float(study.get("mean_e", 0)); m2 = float(study.get("mean_c", 0))
        s1 = float(study.get("sd_e", 0)); s2 = float(study.get("sd_c", 0))
        n1 = b; n2 = d
        TE = m1 - m2
        se = math.sqrt(s1 ** 2 / n1 + s2 ** 2 / n2)
    return TE, se


#: 比值类效应量（报告尺度 = exp(分析尺度)）。与 interpretation._RATIO_SM 同源 ——
#: 这里只作**兜底常量**，正常路径直接引用 interpretation 的那一份，避免第三份清单。
try:  # pragma: no cover - 正常总能导入
    from interpretation import _RATIO_SM as _RATIO_SM
except Exception:  # noqa: BLE001
    _RATIO_SM = frozenset({"OR", "RR", "HR", "PLO", "PLOGIT", "IRR", "RRR"})


def _stats_from_pairwise(pw, effect_measure):
    """本地 pairwise 结果 → interpretation / quality_advice 期望的 coze stats 形状。

    ⚠️ **尺度**（历史踩过的坑）：pairwise 的 TE / CI 是**对数尺度**（见 b1_pairwise_python
    docstring），而 interpretation 优先读 `pooled.estimate_exp / ci_low_exp / ci_high_exp`
    （**报告尺度**）。若不补 `_exp` 变体，比值类效应量会把 log OR 当 OR 打印
    （例如 0.481 → 印成 “合并 OR = 0.48” 而真实是 1.62）。非比值类（MD/SMD）无 exp 概念，
    原值即报告尺度，直接复用。

    返回 None 表示「不足以解读」（无 k）—— 调用方据此不下发解读卡。
    """
    if not isinstance(pw, dict) or not pw.get("k"):
        return None
    em = str(pw.get("effect_measure") or effect_measure or "").upper()
    ratio = em in _RATIO_SM

    def _exp(x):
        try:
            return math.exp(float(x))
        except Exception:  # noqa: BLE001
            return None

    te = pw.get("TE_random")
    ci = pw.get("ci_random")
    ci = list(ci) if isinstance(ci, (list, tuple)) and len(ci) == 2 else None
    pooled = {"estimate": te, "p": pw.get("p_random")}
    if te is not None:
        pooled["estimate_exp"] = _exp(te) if ratio else te
    if ci:
        pooled["ci_low"], pooled["ci_high"] = ci[0], ci[1]
        if ratio:
            pooled["ci_low_exp"], pooled["ci_high_exp"] = _exp(ci[0]), _exp(ci[1])
    return {
        "k": pw.get("k"), "sm": em, "model": "random",
        "pooled": pooled,
        "heterogeneity": {"I2": pw.get("I2"), "tau2": pw.get("tau2"), "Q": pw.get("Q")},
        "bias": {},
    }


def _interp_quality_from_stats(stats, task="pairwise_meta", params=None):
    """stats → (interpretation, quality_advice)。任一失败对应的值返回 None。

    **统一出口**（2026-09-22）：原先这段逻辑内联在 b1_meta_analysis 的 coze 成功分支里，
    local / demo 两条路径完全没有 → 工作台 B1 解读卡在那些路径恒为空。抽成一处后
    三条路径口径一致（coze 用真实 stats；local / demo 用 _stats_from_pairwise 桥接）。
    解读/评估失败**不影响主结果**（B1 数值照常返回）。
    """
    interp, qa = None, None
    try:
        _i = interpret_result(stats or {}, task, params or {})
        if _i and any(_i.values()):
            interp = _i
    except Exception:  # noqa: BLE001
        pass
    try:
        from quality_advice import evaluate_quality  # 延迟导入：规避与 block_b 的循环依赖
        _q = evaluate_quality(stats or {}, task)
        if _q and any(_q.values()):
            qa = _q
    except Exception:  # noqa: BLE001
        pass
    return interp, qa


def b1_pairwise_python(studies, effect_measure="OR"):
    """逆方差加权 pairwise meta 分析（固定+随机效应，DerSimonian-Laird）。

    ⚠️ **仅回归 / 调试 oracle（engine="local"），非运行路径**：架构终态原则（2026-09-01）规定
    coze 为唯一计算真相源，运行路径 B1 走 coze R 引擎、绝不回退本地。本函数保留作离线确定性
    回归基线 / deploy_retest 对照，不进入发布计算。

    返回 {k, TE_fixed, se_fixed, ci_fixed, p_fixed, TE_random, se_random, ci_random,
    p_random, tau2, I2, Q, forest[]}。纯 numpy，确定性、可离线测。CI 为对数尺度（TE=log OR/RR）。
    """
    pairs = []
    for s in studies:
        if not isinstance(s, dict):
            continue
        r = _study_to_te_set(s, effect_measure)
        if r is None:
            continue
        pairs.append(r)
    k = len(pairs)
    if k == 0:
        return {"k": 0, "error": "无可计算研究"}
    TE = np.array([p[0] for p in pairs], dtype=float)
    se = np.array([p[1] for p in pairs], dtype=float)
    w = 1.0 / (se ** 2)  # 固定效应权重
    # 固定效应
    TE_fe = float(np.sum(w * TE) / np.sum(w))
    se_fe = float(1.0 / math.sqrt(np.sum(w)))
    # Q 统计量与 DL 随机效应
    Q = float(np.sum(w * (TE - TE_fe) ** 2))
    df = max(k - 1, 1)
    C = float(np.sum(w) - np.sum(w ** 2) / np.sum(w))
    tau2 = max(0.0, (Q - df) / C) if C > 0 else 0.0
    w_re = 1.0 / (se ** 2 + tau2)  # 随机效应权重
    TE_re = float(np.sum(w_re * TE) / np.sum(w_re))
    se_re = float(1.0 / math.sqrt(np.sum(w_re)))
    # ⚠️ 单位：与 coze 契约一致，I2 恒为**百分数（0–100）**，不是比例。
    # （coze_contract.md §4：`stats.heterogeneity.I2` 恒为百分数；netmeta/netcomb 原生
    #   比例已在 R 引擎侧 ×100。本 oracle 必须与 _coze_stats_to_pairwise 同构 —— 二者
    #   L345 明文声明「同构」，若此处留比例会导致 B2/B3/B4 判据（I2>=75/50/25）全部假阴性。
    #   消费端（block_c / interpretation / quality_advice / writing_advisor）一律按百分数
    #   渲染，**不得二次 ×100**（否则 34.5% 会印成 3450%）。）
    I2 = max(0.0, (Q - df) / Q) * 100.0 if Q > 0 else 0.0
    z_re = TE_re / se_re
    p_re = 2 * (1 - _norm_cdf(abs(z_re)))
    z_fe = TE_fe / se_fe
    p_fe = 2 * (1 - _norm_cdf(abs(z_fe)))
    ci_re = (TE_re - 1.96 * se_re, TE_re + 1.96 * se_re)
    ci_fe = (TE_fe - 1.96 * se_fe, TE_fe + 1.96 * se_fe)
    forest = [{"TE": float(t), "seTE": float(s), "w_fixed": float(wi), "w_random": float(wri)}
              for t, s, wi, wri in zip(TE, se, w, w_re)]
    return {
        "k": k, "effect_measure": effect_measure, "engine": "python",
        "TE_fixed": TE_fe, "se_fixed": se_fe,
        "ci_fixed": [ci_fe[0], ci_fe[1]], "p_fixed": p_fe,
        "TE_random": TE_re, "se_random": se_re,
        "ci_random": [ci_re[0], ci_re[1]], "p_random": p_re,
        "tau2": tau2, "I2": I2, "Q": Q, "Q_p": _chi2_sf(Q, df), "df": df, "forest": forest,
        # 与 _coze_stats_to_pairwise 同构（L345 契约）：补模型名与临床尺度展示键
        "model": _t("DL(随机)+IV(固定)", "DL (random-effects) + IV (fixed-effect)"),
        **_exp_display_fields(effect_measure, TE_re, ci_re),
    }


def _norm_cdf(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def _gammaincc(a, x):
    """正则化上不完全 Gamma Q(a, x)（纯 stdlib，Numerical Recipes gser/gcf）。

    仅用于本地 oracle 的 Q 检验 p 值（卡方上尾）；精度 ~1e-10，够展示与判定。
    """
    if x <= 0:
        return 1.0
    gln = math.lgamma(a)
    if x < a + 1.0:  # 级数展开求 P，再取补
        ap, s, d = a, 1.0 / a, 1.0 / a
        for _ in range(200):
            ap += 1.0
            d *= x / ap
            s += d
            if abs(d) < abs(s) * 1e-12:
                break
        return 1.0 - s * math.exp(-x + a * math.log(x) - gln)
    # 连分式求 Q
    b = x + 1.0 - a
    c = 1.0 / 1e-300
    d = 1.0 / b
    h = d
    for i in range(1, 200):
        an = -i * (i - a)
        b += 2.0
        d = an * d + b
        if abs(d) < 1e-300:
            d = 1e-300
        c = b + an / c
        if abs(c) < 1e-300:
            c = 1e-300
        d = 1.0 / d
        de = d * c
        h *= de
        if abs(de - 1.0) < 1e-12:
            break
    return math.exp(-x + a * math.log(x) - gln) * h


def _chi2_sf(x, df):
    """卡方分布上尾概率 P(χ²_df > x)（Q 检验 p 值）。"""
    if df is None or df <= 0:
        return None
    try:
        return _gammaincc(df / 2.0, float(x) / 2.0)
    except (TypeError, ValueError):
        return None


# 本地 R netmeta 脚本（NMA）。输入 JSON：{TE[],seTE[],t1[],t2[],studlab[],sm,reference}；输出 JSON。
# 适配 netmeta 3.6-1：参数名 TE/seTE（大写）、reference.group；NMA 结果分 .common(一致) /
# .random(不一致，netmeta 默认) 两套，须显式取其一；res$comparisons 为 "t1:t2" 标签向量。
_NMA_R_SCRIPT = r"""
library(jsonlite); library(netmeta)
# 2026-09-02：与 coze 镜像 run_task.R 一致，强制 UTF-8 locale。本地 R 默认 C locale 下
# 中文干预名（如「安慰剂」）会乱码，导致 netmeta reference.group 匹配失败；
# en_US.UTF-8 在 Windows R 4.2+ 自动映射系统 UTF-8（实测有效）。须在 fromJSON 前设置。
try(Sys.setlocale("LC_CTYPE", "en_US.UTF-8"), silent = TRUE)
try(Sys.setlocale("LC_ALL", "en_US.UTF-8"), silent = TRUE)
a <- fromJSON(commandArgs(trailingOnly=TRUE)[1])
sm <- if (is.null(a$sm)) "OR" else a$sm
ref <- if (is.null(a$reference)) NULL else a$reference
# reference.group 为 NULL 时 netmeta 3.6-1 会在 `== ""` 判定上崩（length zero），
# 故仅在非 NULL 时加入该参数（do.call 条件构造调用）。
nma_args <- list(TE = a$TE, seTE = a$seTE, treat1 = a$t1, treat2 = a$t2,
                 studlab = a$studlab, sm = sm)
if (!is.null(ref)) nma_args$reference.group <- ref
res <- do.call(netmeta, nma_args)
# 优先 random-effects NMA（netmeta 默认），回退 consistent (common)
# 2026-09-02 修复：netmeta 的 res$comparisons 为「唯一干预对」(m_unique)，
# 而 res$TE.nma.random 等按「输入对比」(m_input) 对齐——多研究共享同一对时 m_input>m_unique。
# 旧代码把二者直接 zip → "differing number of rows" 崩溃。正确做法：以输入 treat1/treat2
# (m_input) 为标签基准对齐估计向量，再按唯一干预对去重（网络估计本就是 per-pair）。
te   <- if (!is.null(res$TE.nma.random))  res$TE.nma.random  else res$TE.nma.common
sete <- if (!is.null(res$seTE.nma.random)) res$seTE.nma.random else res$seTE.nma.common
lo   <- if (!is.null(res$lower.nma.random)) res$lower.nma.random else res$lower.nma.common
hi   <- if (!is.null(res$upper.nma.random)) res$upper.nma.random else res$upper.nma.common
pv   <- if (!is.null(res$pval.nma.random)) res$pval.nma.random else res$pval.nma.common
if (length(te) == length(res$treat1)) {        # 估计向量按输入对比对齐（netmeta 3.6.x 实测）
  lbl_t1 <- res$treat1; lbl_t2 <- res$treat2
} else {                                         # 退化：估计向量按唯一对对齐
  pr <- strsplit(as.character(res$comparisons), ":")
  lbl_t1 <- sapply(pr, function(x) x[1]); lbl_t2 <- sapply(pr, function(x) x[2])
}
keep <- !duplicated(paste(lbl_t1, lbl_t2, sep = ":"))   # 唯一干预对只报一次网络估计
t1o <- lbl_t1[keep]; t2o <- lbl_t2[keep]
trx <- if (!is.null(res$trts)) res$trts else sort(unique(c(res$treat1, res$treat2)))
out <- list(
  model = if (!is.null(res$TE.nma.random)) "random" else "common",
  n_treatments = length(trx),
  treatments = trx,
  tau = if (is.null(res$tau)) NA_real_ else res$tau,
  comparisons = data.frame(t1 = t1o, t2 = t2o, TE = te[keep], seTE = sete[keep],
                           ci_low = lo[keep], ci_high = hi[keep], p = pv[keep],
                           stringsAsFactors = FALSE)
)
write_json(out, commandArgs(trailingOnly=TRUE)[2])
"""


def b1_nma_r(network_studies, effect_measure="OR", reference=None):
    """本地 R netmeta 真实 NMA。network_studies = [{t1,t2,TE,seTE,studlab}]。
    失败/缺 R/缺包 → 返回 {status:'error'/'skipped', reason}（不抛）。"""
    if not network_studies:
        return {"status": "skipped", "reason": "无网络数据"}
    try:
        data = {
            "TE": [float(s["TE"]) for s in network_studies],
            "seTE": [float(s["seTE"]) for s in network_studies],
            "t1": [str(s["t1"]) for s in network_studies],
            "t2": [str(s["t2"]) for s in network_studies],
            "studlab": [str(s.get("studlab", f"S{i}")) for i, s in enumerate(network_studies)],
            "sm": effect_measure, "reference": reference,
        }
        with tempfile.TemporaryDirectory() as td:
            inp = os.path.join(td, "nma_in.json")
            outp = os.path.join(td, "nma_out.json")
            with open(inp, "w", encoding="utf-8") as f:
                json.dump(data, f)
            rfile = os.path.join(td, "nma.R")
            with open(rfile, "w", encoding="utf-8") as f:
                f.write(_NMA_R_SCRIPT)
            proc = subprocess.run([R_BIN, rfile, inp, outp], capture_output=True,
                                 text=True, timeout=120,
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if proc.returncode != 0:
                return {"status": "error", "reason": f"R exit {proc.returncode}: {proc.stderr[:300]}"}
            if not os.path.isfile(outp):
                return {"status": "error", "reason": "netmeta 未产出结果文件"}
            with open(outp, encoding="utf-8") as f:
                res = json.load(f)
        return {"status": "ok", "engine": "R_netmeta", "result": res}
    except Exception as e:  # noqa: BLE001
        return {"status": "error", "reason": f"{type(e).__name__}: {e}"}


def _norm_b1_rows(studies, effect_measure="OR"):
    """A4/抽取产出的 ai/bi/ci/di（事件/非事件，pdf_extractor 原生） → R 引擎 metabin 约定
    event_exp/n_exp/event_ctrl/n_ctrl（事件/总数）。

    - 已含 event_exp/n_exp/event_ctrl/n_ctrl 的行原样透传（兼容演示/手动数据路径）。
    - 形如 TE/seTE 的预计算行原样透传（R 引擎单独处理）。
    - 仅含 ai/bi/ci/di 的行做换算：event_exp=ai, n_exp=ai+bi, event_ctrl=ci, n_ctrl=ci+di。
    - 含 mean_exp/sd_exp/n_exp/mean_ctrl/sd_ctrl/n_ctrl 的行（连续结局）：原样透传，R 引擎按效应量类型（MD/SMD）走 metacont。
    幂等：重复调用不会重复换算（一旦已含 event_exp 即透传）。
    """
    out = []
    for s in (studies or []):
        if not isinstance(s, dict):
            out.append(s)
            continue
        if all(k in s for k in ("event_exp", "n_exp", "event_ctrl", "n_ctrl")):
            out.append(s)
            continue
        if all(k in s for k in ("mean_exp", "sd_exp", "n_exp", "mean_ctrl", "sd_ctrl", "n_ctrl")):
            # 连续结局（MD / SMD）：R 引擎直接消费 mean/sd/n，无需换算
            out.append(s)
            continue
        if all(k in s for k in ("ai", "bi", "ci", "di")):
            try:
                ai, bi, ci, di = (float(s["ai"]), float(s["bi"]),
                                  float(s["ci"]), float(s["di"]))
                r = dict(s)
                r["event_exp"] = ai
                r["n_exp"] = ai + bi
                r["event_ctrl"] = ci
                r["n_ctrl"] = ci + di
                out.append(r)
                continue
            except (TypeError, ValueError):
                pass
        out.append(s)
    return out


def _build_b1_coze_env(studies, effect_measure, topic=None):
    """构造 B1.meta_analysis 计算阶段信封（对齐 run_analysis._build_compute_stage_env）。

    studies 经 _norm_b1_rows 归一：A4 抽取的 ai/bi/ci/di（事件/非事件）自动换算为
    R 引擎 metabin 约定的 event_exp/n_exp/event_ctrl/n_ctrl（事件/总数），实现 A4→B1 真正闭环。
    topic（2026-10-27 路线 B 透传）：工作台起始页「研究主题」→ sess.data["topic"] →
    此处随 params 上行，coze 端 LLM 叙述层据此结合主题判定方向利弊（不再兜底
    「结局定义不明」）。仅作上下文，不参与任何计算。
    """
    _params = {"effect_measure": effect_measure}
    if topic:
        _params["topic"] = topic
    return {
        "task": "pairwise_meta",
        # ⚠️ data **必须是对象** {rows:[...]}（契约 §2 / 出站校验 E03_DATA_NOT_OBJECT）：
        # 2026-09-17 修复 —— 此前直接传裸 list，被出站校验拦截（"data 必须是对象"），
        # B1 实际从未成功发出，合并计算静默落空（B 块容错继续，表面看流程照常走到 B4）。
        "data": {"rows": _norm_b1_rows(studies)},
        "params": _params,
        # 2026-10-27 多图默认：figure 传空 {} 时 R 端 plots 为空 → 默认只画 1 张森林图。
        # 改为显式请求 forest + funnel（发表偏倚标配图）；labbe/baujat 等仍按需显式传。
        # R 端非二分类自动跳过 labbe、DTA 自动映射 SROC，多请求不会报错。
        "figure": {"plots": ["forest", "funnel"]},
        "contract_version": cc.CONTRACT_VERSION,
        "schema": cc.STAGE_SCHEMA_ID,
        "pipeline_id": f"blkB-{uuid.uuid4().hex[:8]}",
        "pipeline": {"name": "block_b", "block": "B", "cfg": {}},
        "stage": {"id": B1, "index": 0, "total": BLOCK_B_TOTAL,
                  "intent": "run", "prev_stage_id": None},
        "stage_context": {"human_decisions": [], "tool_card_outputs": [], "artifacts": []},
        "query_origin": cc._default_query_origin(),
    }


def _extract_coze_stats(resp):
    """从 run_stage 返回信封中抽取 coze R 引擎的 stats（兼容顶层 stats 与 stage_result.result.stats）。"""
    if not isinstance(resp, dict):
        return None
    sr = resp.get("stage_result")
    if isinstance(sr, dict):
        inner = sr.get("result")
        if isinstance(inner, dict) and "stats" in inner:
            return inner["stats"]
    if "stats" in resp:
        return resp["stats"]
    return None


def _coze_stats_to_pairwise(stats, effect_measure):
    """coze R 引擎 stats → 本地 pairwise 形状（与 b1_pairwise_python 同构，CI 保持对数尺度），
    供 B2/B3/B4 原样消费，零行为变更。

    coze stats 结构：{k, model, sm, pooled:{estimate,ci_low,ci_high,p,unit,...},
    heterogeneity:{I2,tau2,H2,Q,Q_p}, bias:{...}, quality_gate:{...}}
    """
    if not isinstance(stats, dict):
        return {"k": 0, "error": "coze 未返回有效 stats"}
    pooled = stats.get("pooled") or {}
    het = stats.get("heterogeneity") or {}
    em = stats.get("sm") or effect_measure
    ci_low, ci_high, te, p = (pooled.get("ci_low"), pooled.get("ci_high"),
                              pooled.get("estimate"), pooled.get("p"))
    ci = [ci_low, ci_high] if (ci_low is not None and ci_high is not None) else None
    se = None
    if ci is not None and te is not None:
        half = (ci_high - ci_low) / 2.0
        if half > 0:
            se = half / 1.96
    return {
        "k": int(stats.get("k", 0) or 0),
        "effect_measure": em,
        "engine": "coze",
        "model": stats.get("model"),
        "TE_fixed": te, "se_fixed": se,
        "ci_fixed": list(ci) if ci else None,
        "p_fixed": p,
        "TE_random": te, "se_random": se,
        "ci_random": list(ci) if ci else None,
        "p_random": p,
        "tau2": het.get("tau2"), "I2": het.get("I2"),
        "Q": het.get("Q"), "Q_p": het.get("Q_p"),
        "df": max(int(stats.get("k", 0) or 1) - 1, 1),
        "forest": [],
        **_exp_display_fields(em, te, ci),
    }


def _exp_display_fields(em, te, ci):
    """比值类效应量（OR/RR/HR/IRR/ROM）追加「临床尺度」展示字段（2026-10-27）。

    pairwise 的 TE/CI 恒为对数尺度（消费端契约），但页面上让用户直接读 -0.385 这类
    log 值不友好——补 exp 换算后的展示键（*_exp），页面用单独面板呈现；MD/SMD 为
    原始尺度，不产这些键（面板缺值显示 —）。只加键不改键，下游零影响。
    """
    if em not in ("OR", "RR", "HR", "IRR", "ROM") or te is None:
        return {}
    out = {"scale_note": _t("%s 尺度（已由对数尺度 exp 换算）" % em,
                            "%s scale (exp-transformed from the log scale)" % em)}
    try:
        out["TE_random_exp"] = math.exp(float(te))
        if isinstance(ci, (list, tuple)) and len(ci) == 2 and ci[0] is not None and ci[1] is not None:
            out["ci_random_exp"] = [math.exp(float(ci[0])), math.exp(float(ci[1]))]
    except (TypeError, ValueError, OverflowError):
        return {}
    return out


def _extract_coze_figures(resp):
    """从 coze 响应中提取 SVG 森林图等图形。"""
    if not isinstance(resp, dict):
        return []
    figures = resp.get("figures")
    if not isinstance(figures, list):
        figures = None
    if figures is None:
        sr = resp.get("stage_result")
        if isinstance(sr, dict):
            res = sr.get("result")
            if isinstance(res, dict):
                figures = res.get("figures")
    if not isinstance(figures, list):
        return []
    out = []
    for f in figures:
        if not isinstance(f, dict):
            continue
        svg = f.get("svg") or f.get("content") or f.get("image") or ""
        if not svg:
            continue
        title = f.get("title") or f.get("caption") or _FIGURE_TITLE_MAP.get(f.get("type"), "图形")
        out.append({"title": title, "svg": svg, "type": f.get("type", "")})
    return out


_FIGURE_TITLE_MAP = {
    "forest": "森林图 (Forest Plot)",
    "funnel": "漏斗图 (Funnel Plot)",
    "bubble": "气泡图 (Bubble Plot)",
    "nma_network": "NMA 网络图",
    "sucra": "SUCRA 排名图",
    "radar": "GRADE 雷达图",
    "heatmap": "异质性热力图",
    "galbraith": "Galbraith 图(星状图)",
    "labbe": "L'Abbe 图",
    "influence": "影响分析图",
    "cumulative": "累积 meta 分析图",
    "prediction": "预测区间图",
}


def _extract_error_notes(resp):
    """从 coze 错误响应中提取真实错误信息。"""
    if not isinstance(resp, dict):
        return []
    notes = []
    if resp.get("status") == "error":
        err = resp.get("error") or resp.get("message") or resp.get("detail")
        if isinstance(err, dict):
            notes.append(err.get("message") or err.get("detail") or str(err))
        elif err:
            notes.append(str(err))
        # coze R 引擎常把具体错误放在 notes 字段（如 "Missing required columns: ..."）
        if isinstance(resp.get("notes"), str) and resp["notes"]:
            notes.append(resp["notes"])
        elif isinstance(resp.get("notes"), list):
            notes.extend([n for n in resp["notes"] if n])
    sr = resp.get("stage_result")
    if isinstance(sr, dict):
        if sr.get("status") == "error":
            err = sr.get("error") or sr.get("message")
            if isinstance(err, dict):
                notes.append(err.get("message") or err.get("detail") or str(err))
            elif err:
                notes.append(str(err))
            if isinstance(sr.get("notes"), str) and sr["notes"]:
                notes.append(sr["notes"])
        inner = sr.get("result")
        if isinstance(inner, dict) and inner.get("status") == "error":
            err = inner.get("error") or inner.get("message")
            if isinstance(err, dict):
                notes.append(err.get("message") or err.get("detail") or str(err))
            elif err:
                notes.append(str(err))
            if isinstance(inner.get("notes"), str) and inner["notes"]:
                notes.append(inner["notes"])
    return [n for n in notes if n]


def b1_meta_analysis(studies, effect_measure="OR", engine="coze", nma=False,
                     network_studies=None, nma_reference=None, topic=None):
    """B1 双范式 meta 分析。

    - 默认 engine="coze"：B1 计算经 coze_client.run_stage 发往 ct-meta R 引擎（唯一计算真相源），
      stats 经 _coze_stats_to_pairwise 映射为本地 pairwise 形状，供 B2/B3/B4 原样消费。
      coze 未授权 / 失败 → 返回结构化错误，绝不回退本地（ct-base §5 授权门控；原则：本地不保留计算引擎）。
    - engine="local"（显式、仅回归 / 调试用，非运行路径）：走 b1_pairwise_python 本地 numpy 确定性实现。
    - NMA：nma=True 且提供 network_studies 时暂走本地 R netmeta（待迁 coze，见迁移规格）；否则 skipped。

    返回 {pairwise{...}, nma{...}, effect_measure, notes[], _source}。
    """
    notes = []
    if engine == "local":  # 回归/调试专用，非运行路径
        pairwise = b1_pairwise_python(studies, effect_measure)
        if pairwise.get("k", 0) == 0:
            notes.append("pairwise：无可计算研究（请检查 ai/bi/ci/di 或 TE/seTE 字段）。")
        nma_res = _nma_branch(nma, network_studies, effect_measure, notes, nma_reference)
        # 2026-09-22（一致性审计 P2-13）：local 路径同样产出解读卡 —— 数值是现算的，
        # 解读引擎完全能用，此前只是没人喂它 → 工作台 B1 面板恒「解读引擎未生成内容」。
        _interp, _qa = _interp_quality_from_stats(
            _stats_from_pairwise(pairwise, effect_measure), "pairwise_meta",
            {"sm": effect_measure, **({"topic": topic} if topic else {})})
        return {"effect_measure": effect_measure, "pairwise": pairwise,
                "nma": nma_res, "notes": notes, "_source": "local",
                "_interpretation": _interp, "_quality_advice": _qa}

    # 默认 coze-only（唯一计算真相源）
    try:
        env = _build_b1_coze_env(studies, effect_measure, topic=topic)
        resp = cc.run_stage(env)
        stats = _extract_coze_stats(resp)
        if stats is None:
            error_notes = _extract_error_notes(resp) or ["coze 响应缺 stats"]
            return {"effect_measure": effect_measure,
                    "pairwise": {"k": 0, "error": error_notes[0] if error_notes else "coze 未返回 stats"},
                    "nma": {"status": "skipped", "reason": "B1 coze 无 stats"},
                    "notes": error_notes, "_source": "coze_error",
                    "_figures": [], "_error": error_notes}
        pairwise = _coze_stats_to_pairwise(stats, effect_measure)
        figures = _extract_coze_figures(resp)
        if pairwise.get("k", 0) == 0:
            notes.append("pairwise：coze 返回无可计算研究。")
        nma_res = _nma_branch(nma, network_studies, effect_measure, notes, nma_reference)
        # 2026-09-20：结果解读卡（统计顾问层）——基于 coze stats 生成结构化解读，
        # 供工作台前端像对话模式那样展示「修饰和解读后的结果」。复用 run_analysis.py 同套引擎；
        # 失败不影响主结果。
        # 2026-09-22：改走统一出口 _interp_quality_from_stats（local / demo 同源，见其 docstring）。
        # 2026-10-27 幂等守卫：coze 统一封装后已在服务端回传 _interpretation /
        # _quality_advice / 极端警告 / 红灯警告 —— 直接透传（单一真相源），
        # 仅在 coze 未回传（旧版部署）时本地重算兜底，保证两条路径口径一致。
        # 注意 parse_stage_response 把 coze 富集字段留在 resp["result"] 内层
        # （顶层白名单只拷 status/stats/figures/warnings/notes/task/repro）。
        _inner = resp.get("result") if isinstance(resp, dict) else None
        if not isinstance(_inner, dict):
            _inner = {}
        _interpretation = resp.get("_interpretation") or _inner.get("_interpretation")
        _quality_advice = resp.get("_quality_advice") or _inner.get("_quality_advice")
        if _interpretation is None or _quality_advice is None:
            _li, _lq = _interp_quality_from_stats(
                stats, "pairwise_meta", {"sm": effect_measure})
            if _interpretation is None:
                _interpretation = _li
            if _quality_advice is None:
                _quality_advice = _lq
        _b1_out = {"effect_measure": effect_measure, "pairwise": pairwise,
                   "nma": nma_res, "notes": notes, "_source": "coze",
                   "_interpretation": _interpretation,
                   "_quality_advice": _quality_advice,
                   "_figures": figures, "_error": []}
        for _k in ("_effect_size_extreme_warning", "_quality_gate_red_warning"):
            _v = resp.get(_k) or _inner.get(_k)
            if _v:
                _b1_out[_k] = _v
        return _b1_out
    except cc.AuthRequiredError as e:
        return {"effect_measure": effect_measure, "pairwise": {"k": 0, "error": "auth_blocked"},
                "nma": {"status": "skipped", "reason": "auth_blocked"},
                "notes": [f"未授权出站（ct-base §5 授权门控）：{e}"],
                "_source": "auth_blocked", "_auth_required": True,
                "_figures": [], "_error": [f"未授权：{e}"]}
    except Exception as e:
        err_msg = f"{type(e).__name__}: {e}"
        return {"effect_measure": effect_measure, "pairwise": {"k": 0, "error": f"coze_error: {e}"},
                "nma": {"status": "skipped", "reason": "coze_error"},
                "notes": [f"coze 调用失败：{err_msg}"], "_source": "coze_error",
                "_figures": [], "_error": [err_msg]}


def _nma_branch(nma, network_studies, effect_measure, notes, reference=None):
    """NMA 分支（暂本地 R netmeta，待迁 coze）。返回与旧 nma_res 同构的 dict。"""
    nma_res = {"status": "skipped", "reason": "nma=False 或未提供 network_studies"}
    if nma:
        if network_studies:
            nma_res = b1_nma_r(network_studies, effect_measure, reference=reference)
            if nma_res.get("status") != "ok":
                notes.append(f"NMA 降级：{nma_res.get('reason')}")
        else:
            notes.append("未提供 network_studies，跳过 NMA（仅 pairwise）。")
    return nma_res


# ---------------------------------------------------------------------------
# B2 半自动 GRADE（启发式；κ=0.44 仅半自动，须经人工）
# ---------------------------------------------------------------------------
def b2_grade(pairwise, risk_of_bias="moderate", indirectness="none",
             publication_bias="none"):
    """从 B1 输出 + 领域标记推导 GRADE 草表。起点 HIGH，按 5 域降级。

    降级规则（启发式，须人工确认）：
      - 不一致性：I2 >= 75% → -2（very serious），>=50% → -1（serious），>=25% → -0.5
      - 不精确：k<3 或 CI 跨零 → -1
      - 偏倚风险：high → -1，moderate → -0.5
      - 间接性：serious → -1
      - 发表偏倚：serious → -1
    返回 {grade, reasons[], domain_ratings{}}。
    """
    # 2026-09-14 防御：部分 task 的 stats 不含 pooled（如 diagnostic_meta / dose_resp /
    # bayesian_pairwise 只有 k + notes）→ ci 为 [None, None]，旧实现 `ci[0] < 1.0` 直接抛
    # TypeError，被上层 try/except 吞掉 → 这些任务的质量评估静默失效。缺失一律不参与
    # 判定（而非编造默认值），其余判据照常降级。
    def _n(v, default=None):
        try:
            return float(v)
        except (TypeError, ValueError):
            return default

    I2 = _n(pairwise.get("I2"), 0.0) or 0.0
    k = int(_n(pairwise.get("k"), 0) or 0)
    ci = pairwise.get("ci_random") or pairwise.get("ci_fixed")
    if not isinstance(ci, (list, tuple)) or len(ci) < 2:
        ci = [None, None]
    _lo_c, _hi_c = _n(ci[0]), _n(ci[1])
    _null_c = 1.0 if pairwise.get("effect_measure") in ("OR", "HR", "RR") else 0.0
    crosses_null = (_lo_c is not None and _hi_c is not None
                    and _lo_c < _null_c < _hi_c)

    # reasons 供中文工作台页面用；reasons_en 供英文稿件用（2026-09-22）。
    # 两条列表**同步 append**，任何一侧新增降级理由都必须同时补英文，否则
    # 英文稿件会漏掉该条降级说明（或回退成中文，造成中英混杂）。
    reasons = []
    reasons_en = []
    domain = {}
    down = 0.0

    # 不一致性
    if I2 >= 75:
        down += 2; domain["inconsistency"] = "very serious"
        reasons.append(_t(f"不一致性很严重（I²={I2:.0f}% → -2）",
                          f"very serious inconsistency (I²={I2:.0f}% → −2)"))
        reasons_en.append(f"very serious inconsistency (I²={I2:.0f}% → −2)")
    elif I2 >= 50:
        down += 1; domain["inconsistency"] = "serious"
        reasons.append(_t(f"不一致性严重（I²={I2:.0f}% → -1）",
                          f"serious inconsistency (I²={I2:.0f}% → −1)"))
        reasons_en.append(f"serious inconsistency (I²={I2:.0f}% → −1)")
    elif I2 >= 25:
        down += 0.5; domain["inconsistency"] = "some"
        reasons.append(_t(f"不一致性中等（I²={I2:.0f}% → -0.5）",
                          f"moderate inconsistency (I²={I2:.0f}% → −0.5)"))
        reasons_en.append(f"moderate inconsistency (I²={I2:.0f}% → −0.5)")
    else:
        domain["inconsistency"] = "not serious"

    # 不精确
    if k < 3:
        down += 1; domain["imprecision"] = "serious"
        reasons.append(_t(f"样本研究少（k={k} → -1）", f"few contributing studies (k={k} → −1)"))
        reasons_en.append(f"few contributing studies (k={k} → −1)")
    elif crosses_null:
        down += 1; domain["imprecision"] = "serious"
        reasons.append(_t("效应估计 CI 跨零（不精确 → -1）",
                          "confidence interval crosses the null (imprecision → −1)"))
        reasons_en.append("confidence interval crosses the null (imprecision → −1)")
    else:
        domain["imprecision"] = "not serious"

    # 偏倚风险
    if risk_of_bias == "high":
        down += 1; domain["risk_of_bias"] = "serious"
        reasons.append(_t("偏倚风险高（→ -1）", "high risk of bias (→ −1)"))
        reasons_en.append("high risk of bias (→ −1)")
    elif risk_of_bias == "moderate":
        down += 0.5; domain["risk_of_bias"] = "some"
        reasons.append(_t("偏倚风险中等（→ -0.5）", "moderate risk of bias (→ −0.5)"))
        reasons_en.append("moderate risk of bias (→ −0.5)")
    else:
        domain["risk_of_bias"] = "not serious"

    if indirectness == "serious":
        down += 1; domain["indirectness"] = "serious"
        reasons.append(_t("间接性严重（→ -1）", "serious indirectness (→ −1)"))
        reasons_en.append("serious indirectness (→ −1)")
    else:
        domain["indirectness"] = indirectness

    if publication_bias == "serious":
        down += 1; domain["publication_bias"] = "serious"
        reasons.append(_t("发表偏倚严重（→ -1）", "serious publication bias (→ −1)"))
        reasons_en.append("serious publication bias (→ −1)")
    else:
        domain["publication_bias"] = publication_bias

    # 映射降级档位 → GRADE
    if down == 0:
        grade = "High"
    elif down <= 1:
        grade = "Moderate"
    elif down <= 2:
        grade = "Low"
    else:
        grade = "VeryLow"

    # 2026-10-27：五域明细表（评级 + 降分 + 判据数值 + 升级路径一行一域）。
    # 此前页面只有 grade/reasons/domain_ratings —— 与解读卡信息重复、没有"为什么"和
    # "怎样升回去"。domain_table 用 dicttable 面板渲染（键=域，值=一句话明细）。
    _D = domain  # 评级字典（not serious / some / serious / very serious）
    _d2t = {"not serious": _t("不降级", "no downgrade"), "some": "-0.5",
            "serious": "-1", "very serious": "-2"}
    _r2t = {"none": _t("无证据（不降级）", "no evidence (no downgrade)"),
            "not serious": _t("不严重（不降级）", "not serious (no downgrade)"),
            "some": _t("中等（-0.5）", "some concerns (−0.5)"),
            "serious": _t("严重（-1）", "serious (−1)"),
            "very serious": _t("很严重（-2）", "very serious (−2)")}

    def _lift_inconsistency():
        if _D.get("inconsistency") == "not serious":
            return _t("维持：I² < 25%", "maintained: I² < 25%")
        return _t(
            f"撤销降级：I² 降到 25% 以下（当前 {I2:.0f}%）；或按 ROI/剂量分层后各亚组内 I² 下降",
            f"to lift: bring I² below 25% (currently {I2:.0f}%), or stratify by ROI/dose so within-subgroup I² falls")

    def _lift_imprecision():
        conds = []
        if k < 3:
            conds.append(_t(f"补足研究至 k≥3（当前 k={k}）",
                            f"add studies to reach k≥3 (currently k={k})"))
        if crosses_null:
            conds.append(_t("缩窄 CI 至不跨无效值（增大样本或更精确的效应估计）",
                            "narrow the CI so it no longer crosses the null (larger sample or a more precise estimate)"))
        if conds:
            return _t("；".join(conds), "; ".join(conds))
        return _t("维持：k≥3 且 CI 不跨无效值", "maintained: k≥3 and the CI does not cross the null")

    def _lift_rob():
        if risk_of_bias == "moderate":
            return _t("撤销降级：逐篇 ROB2 复核后总体判为低风险（在本页改判偏倚风险=low）",
                      "to lift: after per-study ROB2 review rate the overall risk as low (set risk of bias = low on this page)")
        if risk_of_bias == "high":
            return _t("撤销降级：排除/降权高危研究后重算，或复核后改判 moderate/low",
                      "to lift: exclude or down-weight high-risk studies and recompute, or re-rate as moderate/low after review")
        return _t("维持：偏倚风险低", "maintained: low risk of bias")

    _RT = _t("评级", "rating")
    _IN = _t("输入", "input")
    _CR = _t("判据", "criteria")
    domain_table = {
        _t("① 偏倚风险", "① Risk of bias"):
            f"{_RT} {_r2t.get(_D.get('risk_of_bias'), _D.get('risk_of_bias','—'))}"
            f" · {_IN}={risk_of_bias} · {_lift_rob()}",
        _t("② 不一致性", "② Inconsistency"):
            f"{_RT} {_r2t.get(_D.get('inconsistency'), _D.get('inconsistency','—'))}"
            f" · {_CR} I²={I2:.0f}%{_t('（阈值 25/50/75）', ' (thresholds 25/50/75)')} · {_lift_inconsistency()}",
        _t("③ 间接性", "③ Indirectness"):
            f"{_RT} {_r2t.get(_D.get('indirectness'), _D.get('indirectness','—'))}"
            f" · {_IN}={indirectness} · "
            + (_t("撤销降级：纳入人群/干预/结局与目标问题一致的直接证据",
                  "to lift: include direct evidence whose population/intervention/outcome matches the target question")
               if indirectness == "serious"
               else _t("维持：无间接性证据", "maintained: no evidence of indirectness")),
        _t("④ 不精确性", "④ Imprecision"):
            f"{_RT} {_r2t.get(_D.get('imprecision'), _D.get('imprecision','—'))}"
            f" · {_CR} k={k}{_t('、CI 跨无效值' if crosses_null else '、CI 不跨无效值', ', CI crosses the null' if crosses_null else ', CI does not cross the null')} · {_lift_imprecision()}",
        _t("⑤ 发表偏倚", "⑤ Publication bias"):
            f"{_RT} {_r2t.get(_D.get('publication_bias'), _D.get('publication_bias','—'))}"
            f" · {_IN}={publication_bias} · "
            + (_t("撤销降级：补检索灰色文献/注册库探针无缺失（漏斗图对称）",
                  "to lift: search grey literature / registry probes show no missing studies (symmetric funnel plot)")
               if publication_bias == "serious"
               else _t("维持：无小样本效应证据", "maintained: no evidence of small-study effects")),
    }
    ladder = (_t("High（起步）", "High (starting point)")
              + (_t(f" → 累计 {down:g} 档 → {grade}", f" → {down:g} level(s) down → {grade}")
                 if down > 0 else _t(" → 无降级", " → no downgrade"))
              + _t("（映射规则：0=High，≤1=Moderate，≤2=Low，>2=VeryLow）",
                   " (mapping: 0=High, ≤1=Moderate, ≤2=Low, >2=VeryLow)"))

    return {"grade": grade, "downgrades": down, "reasons": reasons,
            # 英文版降级理由：C1 英文稿件直接引用（与 reasons 一一对应、同序）。
            "reasons_en": reasons_en,
            "domain_ratings": domain, "coze_ready": False,
            "domain_table": domain_table, "ladder": ladder,
            "note": _t("半自动 GRADE（κ=0.44 仅半自动），须人工确认各域评级。",
                       "Semi-automated GRADE (κ=0.44, semi-automated only) — every domain rating needs human confirmation.")}


# ---------------------------------------------------------------------------
# B3 过度声明检测（12 模式；被 B4 / C2 复用）
# ---------------------------------------------------------------------------
# (pattern_id, label, severity, regex/keyword, 需 CI 跨零辅助判定)
_OVERCLAIM_PATTERNS = [
    ("OC1", "绝对化治愈/根治/革命性措辞", "high",
     r"治愈|根治|完全治愈|cure|revolutionary|breakthrough|革命性|颠覆"),
    ("OC2", "声称显著但 CI 跨零", "high",
     r"显著|显著改善|significant|明显降低|明显减少", "ci_cross"),
    ("OC3", "称无差异但 p<0.05", "high",
     r"无差异|无统计学差异|相当|no difference|equivalent", "p_sig"),
    ("OC4", "称优效但 CI 重叠（跨零）", "medium",
     r"优于|显著优于|superior|胜过", "ci_cross"),
    ("OC5", "亚组结论外推总体", "medium",
     r"亚组|subset|亚人群", "to_all"),
    # 2026-10-27 误报收紧：裸 `first` 在英文摘要几乎必命中（first author / first-iteration /
    # first-line…）。收紧为「首创声明」语感：first-in-class / first study|trial to report /
    # first to demonstrate 等。
    ("OC6", "首个/首创声明（待核实）", "low",
     r"first[- ]in[- ]class|\bfirst (study|trial|report|evidence)\b|first to (report|demonstrate|show|describe)|首个|首例|首创"),
    # 2026-10-27 误报收紧：裸 `100%` 会命中「100% completion（完成率）/ 100% of participants」
    # 这类中性统计描述；`completely` 会命中 completely randomized（方法学）。收紧为
    # 「极端绝对化」语感：100% + 有效/准确/符合类词，completely/entirely + 极端搭配。
    ("OC7", "极端 100%/完全", "medium",
     r"100%\s*(effective|accuracy|sensitive|specific|cure|success|有效|准确|符合|一致|治愈|缓解|成功)|完全(有效|治愈|缓解|消除|根除)|彻底(治愈|根除|消除)|completely (effective|safe|abolish|eliminat\w+|cure\w*)|entirely (safe|effective|accurate)"),
    ("OC8", "以 p 值替代效应量", "low",
     r"p\s*[<≤]\s*0\.0?\d+"),
    ("OC9", "事后亚组作为主要结论", "low",
     r"事后|post[- ]?hoc|探索性亚组"),
    ("OC10", "以非劣效检验不显著推断非劣", "high",
     r"非劣|non-?inferior", "ns"),
    # 2026-10-27 误报收紧：裸 `safe` 会命中 "Safety and efficacy were assessed"（方法学
    # 描述）与 "safety profile was acceptable"（中性陈述）。收紧为「绝对安全」声明语感。
    ("OC11", "绝对安全/无副作用", "medium",
     r"completely safe|absolutely safe|no side effects|without (any )?(adverse|side[- ]effect\w*)|safe and free of|安全无副作用|绝对安全|完全安全|没有任何(不良)?反应|无(任何)?副作用"),
    ("OC12", "自称 meta 分析但证据薄弱", "medium",
     r"meta|荟萃|系统评价", "weak_meta"),
]


# 同一 12 类模式的**英文**标签（2026-09-22）。
# WHY：C1 初稿是英文稿件，把中文 label 直接拼进正文会造成中英混杂；而中文
# label 是中文工作台页面的唯一真源，不能替换。故并行维护一份英文表，随 hit
# 以 `label_en` 下发，中文 label 保持不动。
_OVERCLAIM_LABEL_EN = {
    "OC1": "Absolute cure / revolutionary wording",
    "OC2": "Claims significance while the CI crosses the null",
    "OC3": "Claims no difference while p < 0.05",
    "OC4": "Claims superiority while CIs overlap (cross the null)",
    "OC5": "Subgroup finding extrapolated to the whole population",
    "OC6": "'First / first-in-class' claim (unverified)",
    "OC7": "Extreme '100% / completely' wording",
    "OC8": "p-value reported in place of an effect size",
    "OC9": "Post-hoc subgroup presented as the main conclusion",
    "OC10": "Non-inferiority inferred from a non-significant test",
    "OC11": "Absolute safety / 'no side effects' claim",
    "OC12": "Self-described meta-analysis with weak evidence",
}


# 模式图例 / 统计上下文的中文说法（B3 页面自描述用，2026-09-20）。
# 由 _OVERCLAIM_PATTERNS 的 severity / aux 字段派生，前端不硬编码任何判据文案。
_OC_SEVERITY_ZH = {"high": "高（命中即令 B4 判 critical）", "medium": "中", "low": "低"}
_OC_SEVERITY_EN = {"high": "High (triggers B4 critical)", "medium": "Medium", "low": "Low"}
_OC_GUARD_ZH = {
    None: "无（纯文本命中即计入）",
    "ci_cross": "需 95% CI 跨过无效线才计入",
    "p_sig": "需合并 p<0.05 才计入",
    "ns": "需合并 p≥0.05 才计入",
    "weak_meta": "需 k<2 或 I²≥75% 才计入",
    "to_all": "命中后追加提示（亚组表述外推总体）",
}
_OC_GUARD_EN = {
    None: "None (text match alone counts)",
    "ci_cross": "Counts only if the 95% CI crosses the null",
    "p_sig": "Counts only if pooled p<0.05",
    "ns": "Counts only if pooled p>=0.05",
    "weak_meta": "Counts only if k<2 or I2>=75%",
    "to_all": "Adds a note when hit (subgroup claim extrapolated to the whole population)",
}

# 2026-10-27 新增：每类命中的「建议改写」模板（B3 命中项直接下发，用户可照抄修改）。
# 只给措辞范式、不含具体数字——数字必须来自 B1 真实统计量，由用户按本组数据填入。
_OVERCLAIM_REWRITE_ZH = {
    "OC1": "删去治愈/根治/革命性等绝对化措辞，改为「与对照相比，XX 降低/改善了……（引用合并效应量与 CI）」。",
    "OC2": "若 CI 跨无效值，改「显著」为「提示……趋势，但差异无统计学显著性（95% CI 跨无效值）」，并报告效应量与 CI。",
    "OC3": "若合并 p<0.05，不能写「无差异」；改为「两组差异未达预设的临床意义阈值」或直接报告效应量与 CI，由读者判断。",
    "OC4": "「优于」前先核对 CI 是否与无效线分离；未分离时改为「效应方向倾向于……，但证据尚不足以确立优效」。",
    "OC5": "亚组结论限定范围：「在 XX 亚组中观察到……（探索性，需前瞻性研究验证）」，不要外推至全人群。",
    "OC6": "「首个/首例」须检索核实后保留；无把握时改为「据我们所知……（to our knowledge）」或直接删去。",
    "OC7": "100%/完全 类措辞改为实际数值与 CI；「完全缓解」应替换为「缓解率达 XX%（95% CI XX–XX）」。",
    "OC8": "p 值旁必须同时报告效应量与 95% CI（及 I²）；单独的 p 值不构成证据强度描述。",
    "OC9": "事后/探索性亚组分析须明确标注「探索性、未校正多重性」，不得作为主要结论表述。",
    "OC10": "非劣效结论只能来自**前瞻设计的非劣效检验**（预设 margin）；「P>0.05」只能写「未证明优效」，不能写「非劣效成立」。",
    "OC11": "安全性描述用实际数据：「XX 组不良事件发生率 XX% vs XX%，无治疗相关死亡」；避免「绝对安全/无副作用」。",
    "OC12": "自称 meta 分析须满足：预设方案（PROSPERO 注册）、系统检索、纳入至少 2 项研究并定量合并；证据薄弱时改称「系统综述的初步证据」。",
}
_OVERCLAIM_REWRITE_EN = {
    "OC1": "Remove absolute cure/revolutionary wording; state the pooled effect with CI instead.",
    "OC2": "If the CI crosses the null, replace 'significantly' with 'showed a trend towards ... that did not reach statistical significance (95% CI includes the null)' and report the effect size with CI.",
    "OC3": "With pooled p<0.05, 'no difference' is unacceptable; report the effect estimate and CI, or state the difference did not meet the predefined clinical threshold.",
    "OC4": "Verify the CI excludes the null before claiming superiority; otherwise write 'the effect favoured ... but the evidence was insufficient to establish superiority'.",
    "OC5": "Limit subgroup findings to the subgroup: 'in the XX subgroup (exploratory; requires prospective validation)'.",
    "OC6": "Verify any 'first' claim before keeping it; otherwise use 'to our knowledge' or delete it.",
    "OC7": "Replace 100%/complete wording with actual numbers and CIs (e.g. 'response rate of XX% (95% CI XX-XX)').",
    "OC8": "Report effect size with 95% CI (and I²) alongside any p value; a p value alone does not describe evidence strength.",
    "OC9": "Label post-hoc/exploratory subgroup analyses explicitly ('exploratory, not adjusted for multiplicity'); never present them as the primary conclusion.",
    "OC10": "Non-inferiority can only be concluded from a prospective non-inferiority test with a predefined margin; 'P>0.05' supports only 'superiority not shown'.",
    "OC11": "Describe safety with actual data ('adverse events XX% vs XX%; no treatment-related deaths'); avoid 'completely safe / no side effects'.",
    "OC12": "A self-described meta-analysis requires a registered protocol, systematic search, and quantitative pooling of >=2 studies; otherwise call it 'preliminary evidence from a systematic review'.",
}


def _overclaim_context(stats):
    """把 B1 的 pooled 统计量归一为「模式辅助判定」上下文（单点实现）。

    `detect_overclaims`（判定）与 `overclaim_stats_digest`（B3 页面展示）共用同一份判据，
    避免「判定一套、页面说明另一套」的漂移。
    2026-09-14 防御保留：ci 可能为 None（该 task 无 pooled）或含 None（网络 Meta 向量型 CI
    归一失败）；p / k / I2 亦可能缺或非数值。缺值一律取中性默认（不触发/不放过由各模式自判），
    旧实现直接参与比较会抛 TypeError。CI 是否跨零：OR/HR/RR 零值=1，MD 零值=0。
    """
    stats = stats or {}
    em = stats.get("effect_measure", "OR")
    ci = stats.get("ci_random") or stats.get("ci_fixed")
    p = stats.get("p_random") if stats.get("p_random") is not None else stats.get("p_fixed")

    def _n2(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    null = _EFFECT_NULL.get(em, 1.0)
    _clo, _chi = (None, None)
    if isinstance(ci, (list, tuple)) and len(ci) >= 2:
        _clo, _chi = _n2(ci[0]), _n2(ci[1])
    p = _n2(p)
    k = _n2(stats.get("k", 0)) or 0
    I2 = _n2(stats.get("I2", 0.0)) or 0.0
    has_ci = (_clo is not None and _chi is not None)
    return {
        "effect_measure": em, "null_value": null,
        "ci_lo": _clo, "ci_hi": _chi, "has_ci": has_ci,
        "p": p, "has_p": p is not None, "k": k, "I2": I2,
        "ci_cross": (has_ci and _clo < null < _chi),
        "p_sig": (p is not None and p < 0.05),
        "is_ns": (p is not None and p >= 0.05),
        # meta 证据薄弱：研究少或异质性极大（原 `k >= 2 and I2 < 75` 取反，等价）
        "weak_evidence": (k < 2 or I2 >= 75),
    }


def detect_overclaims(claims_text, stats=None):
    """检测文本中的过度声明（12 模式）。stats 来自 B1：{effect_measure, ci_random/ci_fixed,
    p_random/p_fixed, k, I2}。返回命中列表 [{id,label,severity,evidence,label_en,
    matched,sentence,rewrite,rewrite_en}]（被 B4/C2 复用）。

    2026-10-27 增强：每条命中追加三个可复核字段——
    `matched`（正则实际命中的词，证明不是猜的）、`sentence`（命中词所在句，截断 120 字，
    让复核者不用回原文）、`rewrite`/`rewrite_en`（按模式给出的标准改写建议）。
    """
    ctx = _overclaim_context(stats)
    text = (claims_text or "")
    low = text.lower()
    hits = []
    for pid, label, sev, patt, *aux in _OVERCLAIM_PATTERNS:
        m = re.search(patt, low, re.IGNORECASE)
        if not m:
            continue
        aux_kind = aux[0] if aux else None
        label_en = _OVERCLAIM_LABEL_EN.get(pid, label)
        label_txt = label_en if _is_en() else label
        evidence = label_txt
        if aux_kind == "ci_cross" and not ctx["ci_cross"]:
            continue  # 需 CI 跨零但并未跨零 → 不误报
        if aux_kind == "p_sig" and not ctx["p_sig"]:
            continue
        if aux_kind == "ns" and not ctx["is_ns"]:
            continue
        if aux_kind == "weak_meta" and not ctx["weak_evidence"]:
            continue
        if aux_kind == "to_all" and "总体" not in low and "all" not in low and "整体" not in low:
            evidence += _t("（文中含亚组表述，请确认是否外推总体）",
                           " (text contains a subgroup claim — confirm it is not extrapolated to the whole population)")
        # 命中词所在句：按中英句读切分，取包含命中位的句（截断 120 字）。
        # 句点切界必须「. 后跟空白」——否则 0.001 / p<0.05 里的点会被拆碎（同解读层 guard 教训）。
        sent = ""
        try:
            _sp = re.split(r"(?<=[。；;!?！？\n])|(?<=[.])(?=\s)", text)
            _start = m.start()
            _acc = 0
            for _s in _sp:
                if _acc <= _start < _acc + len(_s):
                    sent = _s.strip()
                    break
                _acc += len(_s)
            if len(sent) > 120:
                # 以命中点为中心截窗
                _rel = max(0, _start - _acc - 40)
                sent = ("…" if _rel > 0 else "") + sent[_rel:_rel + 118] + "…"
        except Exception:  # noqa: BLE001 — 定位失败不影响命中本身
            sent = ""
        hits.append({"id": pid, "label": label_txt, "severity": sev, "evidence": evidence,
                     "label_en": _OVERCLAIM_LABEL_EN.get(pid, label),
                     "matched": m.group(0),
                     "sentence": sent,
                     # 2026-10-29：rewrite 随界面语言（rewrite_en 恒保留供下游/中文回看）
                     "rewrite": (_OVERCLAIM_REWRITE_EN.get(pid, "") if _is_en()
                                 else _OVERCLAIM_REWRITE_ZH.get(pid, "")),
                     "rewrite_en": _OVERCLAIM_REWRITE_EN.get(pid, "")})
    return hits


def overclaim_pattern_legend(hit_ids=None):
    """12 类模式的图例：B3 页面用来说明「到底查了什么」（单一真源 = _OVERCLAIM_PATTERNS）。

    2026-10-27 增强：传入本次命中的 id 集合时，每项加 `hit` 布尔（本次是否命中），
    且命中项排前、其余按 ID 序——复核者先看命中的，再看没命中的。
    """
    hit_set = set(hit_ids or [])
    out = []
    for pid, label, sev, patt, *aux in _OVERCLAIM_PATTERNS:
        aux_kind = aux[0] if aux else None
        out.append({
            "id": pid,
            "label": _OVERCLAIM_LABEL_EN.get(pid, label) if _is_en() else label,
            "severity": sev,
            "severity_zh": (_OC_SEVERITY_EN if _is_en() else _OC_SEVERITY_ZH).get(sev, sev),
            "guard": (_OC_GUARD_EN if _is_en() else _OC_GUARD_ZH).get(aux_kind, aux_kind or "—"),
            "regex": patt,
            "hit": pid in hit_set,
        })
    out.sort(key=lambda p: (not p["hit"], p["id"]))
    return out


def overclaim_stats_digest(stats):
    """B3 页面「本次可用的统计判定条件」：把 _overclaim_context 翻译成可读值。

    目的：让「为什么没命中」可解释 —— 若某条辅助条件缺失（如无 pooled CI），
    依赖它的模式本次**根本无法触发**，页面必须说清楚，不能让人误读成「没风险」。
    """
    ctx = _overclaim_context(stats)
    em, null = ctx["effect_measure"], ctx["null_value"]
    if ctx["has_ci"]:
        ci_txt = "%.4g ~ %.4g" % (ctx["ci_lo"], ctx["ci_hi"])
        cross_txt = (_t("是（跨过 %g → 合并结论不稳健）" % null,
                        "Yes (crosses %g — pooled estimate not robust)" % null)
                     if ctx["ci_cross"] else _t("否", "No"))
    else:
        ci_txt, cross_txt = (_t("—（本次无合并 CI）", "— (no pooled CI this run)"),
                             _t("无法判定（缺 CI，依赖它的模式已跳过）",
                                "Undeterminable (CI missing; patterns depending on it were skipped)"))
    p_txt = ("%.4g" % ctx["p"]) if ctx["has_p"] else _t("—（本次无合并 p 值）", "— (no pooled p value this run)")
    _met, _not = _t("满足", "met"), _t("不满足", "not met")
    guards = []
    guards.append(_t("CI 跨零：", "CI crosses null: ") + (_met if ctx["ci_cross"] else _not))
    guards.append(_t("p<0.05：", "p<0.05: ") + (_met if ctx["p_sig"] else _not))
    guards.append(_t("p≥0.05：", "p>=0.05: ") + (_met if ctx["is_ns"] else _not))
    guards.append(_t("证据薄弱（k<2 或 I²≥75%）：", "Weak evidence (k<2 or I2>=75%): ")
                  + (_met if ctx["weak_evidence"] else _not))
    return {
        "effect_measure": em,
        "null_value": null,
        "ci": ci_txt,
        "ci_cross": cross_txt,
        "p": p_txt,
        "k": ctx["k"],
        "I2": ctx["I2"],
        "guards": "；".join(guards),
    }


# ---------------------------------------------------------------------------
# B4 质量门三重（🔴 final_inclusion 红线，本地强执）
# ---------------------------------------------------------------------------
def b4_quality_gate(grade_report, overclaims):
    """质量门三重：GRADE + 过度声明 + 人工闸。

    始终产出 🔴 final_inclusion 人工闸（required=True）；若存在 high 级过度声明或 GRADE=VeryLow，
    标记 critical=True（必须人工显式批准方可放行，自动续跑被阻断）。
    """
    grade = grade_report.get("grade", "Low")
    high = [h for h in overclaims if h.get("severity") == "high"]
    critical = bool(high) or grade == "VeryLow"
    n_med = len([h for h in overclaims if h.get("severity") == "medium"])
    n_low = len([h for h in overclaims if h.get("severity") == "low"])
    _dr = grade_report.get("domain_ratings") or {}
    # 2026-10-27：critical 必须说清「为什么」——逐条列出触发因子，页面与放行提示共用。
    critical_reasons = []
    if high:
        critical_reasons.append(
            _t("存在 %d 条 high 级过度声明（%s）" % (len(high), "、".join(h["id"] for h in high)),
               "Found %d high-severity overclaim(s) (%s)" % (len(high), ", ".join(h["id"] for h in high))))
    if grade == "VeryLow":
        critical_reasons.append(_t("GRADE 证据等级为 VeryLow", "GRADE certainty is VeryLow"))
    _sep = "; " if _is_en() else "；"
    _crit_text = (_sep.join(critical_reasons) if critical_reasons
                  else _t("无（未触发任何 critical 条件）", "None (no critical condition triggered)"))
    report = {
        "grade": grade,
        "n_overclaim": len(overclaims),
        "n_high": len(high),
        "n_medium": n_med,
        "n_low": n_low,
        "critical": critical,
        "critical_reasons_text": _crit_text,
        "coze_ready": False,
        # note 随 critical 个性化：闸门页第一眼要知道「卡在哪、放行前做什么」。
        "note": (
            (_t("⛔ critical：触发条件 —— %s。请先逐条处理下方命中项（按「建议改写」修改文稿），"
                   "或确认属可接受的表述后再显式批准放行。",
                   "⛔ critical: triggered by —— %s. Address each hit below (revise per 'suggested rewrite'), "
                   "or confirm it is acceptable, then explicitly approve to proceed.")
             % _crit_text)
            if critical else
            _t("质量门三重（GRADE + 过度声明 + 人工闸）未触发 critical：确认各项无误后批准即可进入 Block C 撰写。",
               "Quality gate (GRADE + overclaim + human gate) did not trigger critical: "
               "review and approve to proceed to Block C.")
        ),
        # 2026-09-17 用户要求：「这一步显示的内容最好加以解释」。把 GRADE 的降级理由与五个
        # 维度评级**展开为顶层标量**（前端 object 面板直接可读，不依赖嵌套 path 支持），
        # 避免只显示一句 grade=Low 让人不知依据。
        "grade_downgrades": grade_report.get("downgrades"),
        "grade_reasons_text": ("；".join(grade_report.get("reasons") or []) or "无降级"),
        # 2026-10-27：英文降级理由（C1 英文稿件引用，与 reasons 一一对应）。
        "grade_reasons_en_text": ("; ".join(grade_report.get("reasons_en") or []) or "No downgrading"),
        "domain_risk_of_bias": _dr.get("risk_of_bias"),
        "domain_inconsistency": _dr.get("inconsistency"),
        "domain_indirectness": _dr.get("indirectness"),
        "domain_imprecision": _dr.get("imprecision"),
        "domain_publication_bias": _dr.get("publication_bias"),
        # 明细上限 10 条；超出时 truncated=True（页面须提示，不得静默丢弃）。
        "overclaim_hits": overclaims[:10],
        "overclaim_truncated": len(overclaims) > 10,
    }
    nha = {
        "type": "approve",
        "prompt": _t(
            f"质量门（final_inclusion）：GRADE={grade}，检出过度声明 {len(overclaims)} 条"
            f"（high={len(high)}）。{'存在高危过度声明或极低质量证据，' if critical else ''}"
            f"请人工核验后批准进入 Block C。",
            f"Quality gate (final_inclusion): GRADE={grade}, {len(overclaims)} overclaim(s) detected "
            f"(high={len(high)}).{' High-risk overclaims or very-low-certainty evidence present; ' if critical else ''}"
            f"verify and approve to proceed to Block C."),
        "required": True,
        "gate": "final_inclusion",
    }
    return report, nha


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


def _soft_stop(env, pid, stages, stage, sid, pause_at, decisions):
    """P3 软停靠（fullflow HITL，spec contracts/fullflow/v0.1.0）。

    pause_at 含 sid 且未持对应 approved 凭据 → 提前软停返回
    （done=False / await_human=True / gate=None / pause=True，区别于红线闸）。
    """
    if not (pause_at and sid in pause_at) or _any_approve(decisions, sid):
        return None
    return {"pipeline_id": pid, "pipeline": env["pipeline"], "stages": stages,
            "attachments": [], "tool_card_outputs": [],
            "done": False, "await_human": True, "gate": None, "final": stage,
            "pause": True, "human_decisions": []}


# ---------------------------------------------------------------------------
# 编排：B1 → B2 → B3 → B4（本地优先）
# ---------------------------------------------------------------------------
def run_block_b(studies, effect_measure="OR", nma=False, network_studies=None,
                claims_text=None, grade_inputs=None, debug=False,
                human_decision=None, pause_at=None, claims_meta=None,
                topic=None, lang="zh", on_line=None):
    """Block B 驱动器（coze 计算 + 本地编排）。返回与 run_pipeline 同构的 dict。

    B1 计算上 coze（b1_meta_analysis 默认 engine="coze"）；B2/B3/B4 为本地启发式
    （待迁 coze，见 contracts/migration）。

    - human_decision：B4 红线闸人工放行凭据 {"stage_id": B4, "action": "approved"}
      （兼容单 dict 或 list 累积凭据）。
      未提供且 B4 闸触发 → done=False / await_human=True / gate="final_inclusion"。
    - pause_at：P3 软停靠集合（fullflow HITL）。默认 None = 现状行为（仅 B4 红线闸停）。
    - claims_meta（2026-09-20）：B3 输入的**来源说明**（谁拼的这段被扫文本），由上层
      （fullflow `_build_claims_text`）产出，透传进 B3 stage_result 供页面自证；
      缺省 None 时页面显示「未提供来源说明」，不阻断检测。
    """
    _LANG.set("en" if str(lang or "zh").lower().startswith("en") else "zh")
    interpretation.set_lang(lang)   # 同步叙述层语言（_interpretation 块随界面语言）

    def _say(msg):
        # 2026-12-12 用户反馈「提交后卡死无更新」：B1 coze 合并计算可达数分钟，
        # 此前无任何进度上屏。这里按阶段推「进入 / 完成」，回调可选、失败不影响主流程。
        if on_line:
            try:
                on_line("[B] " + msg)
            except Exception:  # noqa: BLE001 — 展示层回调失败不阻断计算
                pass

    env = build_block_b_env(studies, effect_measure)
    pid = env["pipeline_id"]
    stages = []

    # 2026-09-19：B1 无数据（A3 强制进入 B 但未上传/提取）→ 以「待补数据」停靠，
    # 不调用 coze 合并计算、不级联到 C；前端在 B1 内提供上传/录入入口，上传后就地重算。
    if not studies:
        _say("无可用数据，B1 待补数据（请在下方上传 / 录入 2×2）")
        s1 = _mk_stage(B1, 0, "await_human",
                       {"pairwise": {"k": 0, "effect_measure": effect_measure,
                                     "notes": [_t("B1 合并计算需要数据：请在下方上传/录入 2×2 数据后重算。",
                                                  "B1 pooling requires data: upload or enter 2×2 data below, then re-run.")]},
                        "nma": {"status": "skipped", "reason": _t("无数据", "No data")},
                        "effect_measure": effect_measure},
                       {"type": "review", "required": True, "gate": None,
                        "await_data": True,
                        "prompt": _t("B1 合并计算需要数据：请上传或粘贴 2×2 数据"
                                     "（首行表头 study, ai, bi, ci, di 或 te/sete），提交后就地重算。",
                                     "B1 pooling requires data: upload or paste 2×2 data "
                                     "(header row study, ai, bi, ci, di or te/sete), then re-run.")})
        return {"done": False, "await_human": True, "stages": [s1],
                "attachments": [], "tool_card_outputs": [], "final": s1, "gate": None}

    # B1（coze 计算；engine="coze" 为唯一运行路径，绝不回退本地）
    _say("B1 合并计算开始（%d 篇研究，云端计算，可能耗时数十秒至数分钟）…" % len(studies))
    b1 = b1_meta_analysis(studies, effect_measure, engine="coze", nma=nma,
                          network_studies=network_studies, topic=topic)
    _say("B1 合并计算完成")
    # 2026-10-27：极端效应 / 质量门红灯警告随 B1 stage_result 下发（此前仅对话态
    # run_analysis 有，工作台前端无消费——两条路径呈现不统一）。缺省不产键。
    _b1_sr = {"pairwise": b1["pairwise"], "nma": b1["nma"],
              "effect_measure": effect_measure,
              "_interpretation": b1.get("_interpretation"),
              "_quality_advice": b1.get("_quality_advice"),
              "_figures": b1.get("_figures", []),
              "_error": b1.get("_error", [])}
    for _wk in ("_effect_size_extreme_warning", "_quality_gate_red_warning"):
        if b1.get(_wk):
            _b1_sr[_wk] = b1[_wk]
    s1 = _mk_stage(B1, 0, "completed", _b1_sr,
                   # 2026-09-17：B1 也会软停（DEFAULT_PAUSE_AT 含 B1.meta_analysis）——
                   # 停靠时前端取 nha.prompt 作为提示语，故必须给出（此前为 None → 空提示）。
                   {"type": "review", "required": True, "gate": "none",
                    "prompt": _t("合并计算完成：请核对下方合并效应量、95% CI 与异质性（I² / τ²）。"
                                "确认后点「批准 / 放行」继续进入 GRADE 分级与质量门。",
                                "Pooling complete: verify the pooled effect, 95% CI and heterogeneity (I² / τ²) below. "
                                "Once confirmed, click Approve / Release to continue to GRADE grading and the quality gate.")})
    stages.append(s1)
    _st = _soft_stop(env, pid, stages, s1, B1, pause_at, human_decision)
    if _st:
        return _st

    # B2
    _say("B2 GRADE 分级中…")
    gi = grade_inputs or {}
    grade_rep = b2_grade(b1["pairwise"],
                        risk_of_bias=gi.get("risk_of_bias", "moderate"),
                        indirectness=gi.get("indirectness", "none"),
                        publication_bias=gi.get("publication_bias", "none"))
    s2 = _mk_stage(B2, 1, "completed", grade_rep, None)
    stages.append(s2)
    _st = _soft_stop(env, pid, stages, s2, B2, pause_at, human_decision)
    if _st:
        return _st

    # B3（stats 来自 B1 pairwise）
    _say("[B3] 过度声明检测中…")
    pw = b1["pairwise"]
    stats = {"effect_measure": effect_measure,
             "ci_random": pw.get("ci_random"), "ci_fixed": pw.get("ci_fixed"),
             "p_random": pw.get("p_random"), "p_fixed": pw.get("p_fixed"),
             "k": pw.get("k"), "I2": pw.get("I2")}
    overclaims = detect_overclaims(claims_text or "", stats)
    # 2026-09-20：B3 页面自描述字段（用途 / 原理 / 输入 / 去向）。
    # 由 _OVERCLAIM_PATTERNS + _overclaim_context + claims_meta 派生 → 页面文案与判据同源，
    # 不会出现「说明写一套、判定跑另一套」。旧字段 n_patterns / n_hits / hits 原样保留
    # （B4、C2、保存的旧会话均按原名消费，零行为变更）。
    _by_sev = {"high": 0, "medium": 0, "low": 0}
    for _h in overclaims:
        if _h.get("severity") in _by_sev:
            _by_sev[_h["severity"]] += 1
    _cm = claims_meta if isinstance(claims_meta, dict) else {}
    _n_chars = len(claims_text or "")
    _is_empty = not (claims_text or "").strip()
    _n_stu = _cm.get("n_studies") or 0
    _stu_total = _cm.get("studies_total")
    if _is_empty:
        _cov = _t("本次送检文本为空 —— 12 类文本模式全部无从触发。",
                  "No text submitted for scanning — none of the 12 patterns could be triggered.")
        _note = _t("⚠ 0 命中 ≠ 无风险：上游（A 块检索）没有产出可比对的标题/摘要，不是「扫了没发现」。",
                   "⚠ 0 hits ≠ no risk: the upstream (Block A search) produced no title/abstract to compare; "
                   "this is not 'scanned and found nothing'.")
    else:
        _cov = (_t("选题 + A2 检索结果前 %d 篇的标题/摘要" % _n_stu,
                   "Topic + titles/abstracts of the first %d A2 search results" % _n_stu)
                if _n_stu else _t("未提供篇目构成", "No composition of entries provided"))
        if _stu_total and _stu_total > _n_stu:
            _cov += _t("（A2 共 %d 篇，仅前 %d 篇进入比对）" % (_stu_total, _n_stu),
                       " (A2 returned %d studies; only the first %d were compared)" % (_stu_total, _n_stu))
        _note = _t("已比对 %d 字。" % _n_chars, "Compared %d characters." % _n_chars)
    s3 = _mk_stage(B3, 2, "completed", {
        "n_patterns": len(_OVERCLAIM_PATTERNS),
        "n_hits": len(overclaims),
        "hits": overclaims,
        # 分级计数同时给「嵌套」（供程序消费）与「平铺」（object 面板字段只认平铺键）
        # 两套读法，均由同一个 _by_sev 派生 → 不会漂移。
        "by_severity": _by_sev,
        "n_high": _by_sev["high"], "n_medium": _by_sev["medium"], "n_low": _by_sev["low"],
        "patterns": overclaim_pattern_legend([_h["id"] for _h in overclaims]),
        "scan": {
            "source": _cm.get("source") or _t("（未提供来源说明：直接调用 run_block_b 时无上层元信息）",
                                           "(No source note provided: run_block_b called without upstream metadata)"),
            "coverage": _cov,
            "chars": _n_chars,
            "n_studies": _n_stu,
            "note": _note,
            "preview": (claims_text or "")[:600],
            "truncated": _n_chars > 600,
        },
        "stats_used": overclaim_stats_digest(stats),
        "downstream": _t(
            "命中 high → B4 质量门判 critical（必须人工显式放行，自动续跑被阻断）；"
            "全部命中同时被 C2 AI 评审复用。",
            "A high hit → B4 quality gate marks critical (explicit human approval required; auto-advance blocked); "
            "all hits are also reused by the C2 AI review."),
    }, None)
    stages.append(s3)
    _st = _soft_stop(env, pid, stages, s3, B3, pause_at, human_decision)
    if _st:
        return _st

    # B4 — 🔴 红线闸
    _say("[B4] 质量门判定中…")
    b4_rep, nha4 = b4_quality_gate(grade_rep, overclaims)
    # 2026-09-17 修复「质量报告 null」：前端 B4 面板读 `editable.report`
    # （EDITABLE_KEYS["B4.quality_gate"]=["report"]，_view 从 stage_result 同名键取），
    # 而 b4_quality_gate 返回的是**平铺** dict（grade / n_overclaim / ...）→ 取不到。
    # 此处同时提供平铺键与嵌套 report，两种读法都兼容。
    s4 = _mk_stage(B4, 3, "await_human", {**b4_rep, "report": dict(b4_rep)}, nha4)
    stages.append(s4)

    base = {
        "pipeline_id": pid, "pipeline": env["pipeline"],
        "stages": stages, "attachments": [], "tool_card_outputs": [],
    }

    gate = (s4.get("next_human_action") or {}).get("gate")
    if s4.get("_gate_blocked"):
        if _any_approve(human_decision, B4):
            return {**base, "done": True, "await_human": False, "gate": None,
                    "final": s4, "human_decisions": [human_decision]}
        return {**base, "done": False, "await_human": True, "gate": gate, "final": s4}

    return {**base, "done": True, "await_human": False, "gate": None, "final": s4}


# ---------------------------------------------------------------------------
# 演示用 Block B 信封（2026-09-22 用户要求）
# ---------------------------------------------------------------------------
#: 首页选「已备好 B 信封 → 跳至 C 撰稿」却**未提供任何信封**时，用这份示例继续流程，
#: 作为 Block C（C1 初稿 → C2 AI 评审 → C3 参考核验 → C4 证据 QA）的演示输入。
#:
#: **结果不硬编码**：B1-B4 一律用本模块真实函数现算（b1_pairwise_python / b2_grade /
#: detect_overclaims / b4_quality_gate），保证合并效应量、GRADE、过度声明、质量门
#: 四者互相自洽 —— 改了示例研究，下游摘要跟着一起变，不会出现「OR 显著但 GRADE 说
#: CI 跨零」这类自相矛盾的假数据。与 block_a.DEMO_RAW_CSV 同一思路：演示数据也是真算出来的。
DEMO_B_STUDIES = [
    {"study": "Study A", "ai": 26, "bi": 120, "ci": 48, "di": 118},
    {"study": "Study B", "ai": 20, "bi": 96, "ci": 35, "di": 98},
    {"study": "Study C", "ai": 16, "bi": 74, "ci": 29, "di": 76},
    {"study": "Study D", "ai": 38, "bi": 150, "ci": 58, "di": 148},
    {"study": "Study E", "ai": 11, "bi": 58, "ci": 21, "di": 60},
    {"study": "Study F", "ai": 33, "bi": 90, "ci": 23, "di": 92},
]

#: 演示「被扫描的文本」（B3 的输入）。刻意含一处**会被命中的**措辞（亚组外推总体），
#: 让 B3 有 1 条中危命中 → B4 显示 n_overclaim=1 但 critical=False（不阻断 C 流程），
#: 同时给 C2 AI 评审一条可复用的线索。
DEMO_B_CLAIMS_TEXT = (
    "本系统评价共纳入 6 项随机对照试验（合计 902 名受试者），评估干预对主要结局的影响。"
    "合并结果显示干预组主要结局发生风险低于对照组，各研究效应方向总体一致。"
    "亚组分析提示在基线风险较高的人群中效应更为明显。"
)

#: 演示用**英文**题名（2026-09-22）。
#: WHY：C1 初稿正文是英文，而演示信封的效应量/GRADE 是按下面这个主题（omega-3
#: 补充 vs 成人抑郁症状）现算的。若调用方只传中文主题，英文句子里直接嵌中文会
#: 造成中英混杂，故演示路径配套给一个英文题名。
DEMO_TOPIC_EN = (
    "Efficacy of omega-3 (DHA) supplementation on depressive symptoms in adults: "
    "a systematic review and meta-analysis of randomized controlled trials"
)


def demo_b_env(effect_measure="OR", lang="zh"):
    """构造演示用 Block B 信封（与 run_block_b 同构；done=True / await_human=False）。

    每次返回**新建** dict，调用方可安全改写；构造失败返回 None，由调用方决定兜底
    （演示数据不得抛异常打断启动流程）。
    """
    _LANG.set("en" if str(lang or "zh").lower().startswith("en") else "zh")
    interpretation.set_lang(lang)   # 同步叙述层语言（演示信封 _interpretation 随界面语言）
    try:
        pw = b1_pairwise_python(DEMO_B_STUDIES, effect_measure)
        if not pw.get("k"):
            return None
        grade_rep = b2_grade(pw, risk_of_bias="moderate")
        overclaims = detect_overclaims(DEMO_B_CLAIMS_TEXT, stats=pw)
        b4_rep, _nha4 = b4_quality_gate(grade_rep, overclaims)
        _by_sev = {"high": 0, "medium": 0, "low": 0}
        for _h in overclaims:
            if _h.get("severity") in _by_sev:
                _by_sev[_h["severity"]] += 1
        _n_chars = len(DEMO_B_CLAIMS_TEXT)
    except Exception:  # noqa: BLE001 — 演示数据异常不得抛出，交给调用方兜底
        return None

    # 2026-09-22（一致性审计 P2-13）：演示信封此前不带 _interpretation / _quality_advice，
    # 导致演示模式下 B1「结果解读」面板显示「（解读引擎未生成内容）」—— 而演示的数值是
    # 现算的，解读引擎本可用。现补上，形状与 run_block_b 的 S1 对齐。
    _interp_d, _qa_d = _interp_quality_from_stats(
        _stats_from_pairwise(pw, effect_measure), "pairwise_meta", {"sm": effect_measure})
    s1 = _mk_stage(B1, 0, "completed", {
        "pairwise": pw, "effect_measure": effect_measure,
        "nma": {"status": "skipped", "reason": "demonstration envelope: no network meta-analysis performed"},
        "_interpretation": _interp_d,
        "_quality_advice": _qa_d,
    }, None)
    s2 = _mk_stage(B2, 1, "completed", grade_rep, None)
    s3 = _mk_stage(B3, 2, "completed", {
        "n_patterns": len(_OVERCLAIM_PATTERNS),
        "n_hits": len(overclaims), "hits": overclaims,
        "by_severity": _by_sev,
        "n_high": _by_sev["high"], "n_medium": _by_sev["medium"], "n_low": _by_sev["low"],
        "patterns": overclaim_pattern_legend([_h["id"] for _h in overclaims]),
        "scan": {
            "source": _t("演示信封（内置示例文本，非真实检索结果）",
                        "Demo envelope (built-in sample text, not a real search result)"),
            "coverage": _t("内置示例文本 %d 字" % _n_chars, "%d-character built-in sample text" % _n_chars),
            "chars": _n_chars, "n_studies": len(DEMO_B_STUDIES),
            "note": _t("已比对 %d 字（演示数据）。" % _n_chars, "Compared %d characters (demo data)." % _n_chars),
            "preview": DEMO_B_CLAIMS_TEXT[:600],
            "truncated": _n_chars > 600,
        },
        "stats_used": overclaim_stats_digest(pw),
        "downstream": _t(
            "命中 high → B4 质量门判 critical（必须人工显式放行，自动续跑被阻断）；"
            "全部命中同时被 C2 AI 评审复用。",
            "A high hit → B4 quality gate marks critical (explicit human approval required; auto-advance blocked); "
            "all hits are also reused by the C2 AI review."),
    }, None)
    # 与 run_block_b 一致：B4 同时给平铺键与嵌套 report（前端 B4 面板读 editable.report）
    s4 = _mk_stage(B4, 3, "completed", {**b4_rep, "report": dict(b4_rep)}, None)
    return {
        "pipeline_id": "demo-b-env", "pipeline": "B",
        "stages": [s1, s2, s3, s4],
        "attachments": [], "tool_card_outputs": [],
        "done": True, "await_human": False, "gate": None, "final": s4,
        "_demo": True,
        "note": _t("内置示例 B 信封（演示）：数值由 Block B 本地函数现算，仅用于跑通 Block C 流程。",
                   "Built-in sample B envelope (demo): figures computed locally by Block B functions, "
                   "intended only to exercise the Block C flow."),
    }
