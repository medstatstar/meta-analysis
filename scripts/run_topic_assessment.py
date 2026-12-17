#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
run_topic_assessment.py — 本地选题评估全流程（无需 coze / 无需 LLM 也能出真实结果）。

把两个真实/确定性环节串起来，产出一份完整的选题评价：
  1. literature_probe.dedup_probe  → 真实文献命中数（Europe PMC / NCBI：Cochrane / PubMed SR-MA）
     + literature_probe.rct_probe  → 已发表 RCT 数（全年份，与 Web 工作台 _safe_rct 同参）
  2. block_a.a1_topic_selection    → 与 Web 工作台选题速览**同一条评分链**
     （内部含云端 topic_assess.assess + LLM 临床覆盖 _llm_clinical_fallback +
      方向判定 + 可行性面板；2026-11-20 声明4 对齐）

⚠️ 2026-11-19 P0 修复 C1：ClinicalTrials.gov 注册试验探针已从选题链路移除——
   注册≠发表，与「可纳入 Meta 的原始研究」不是一回事（references/topic-selection.md:115-116）。

⚠️ 2026-11-20 双侧对齐：本脚本原直接调 topic_assess.assess（临床取默认中值 3），
   而 Web 走 a1_topic_selection（额外做一次 LLM 临床覆盖），导致同主题两侧评分不同
   （实测 clinical 3 vs 2）。现改为两侧都走 a1_topic_selection → 结果完全一致。

临床价值维度属判断项：a1_topic_selection 内部默认走 _llm_clinical_fallback
（models.json 快源 / LongCat-2.5），失败回退中值并标注「需人工/LLM 确认」；
本脚本不再单独处理。

用法：
  python scripts/run_topic_assessment.py --topic "SGLT2 inhibitors heart failure reduced ejection fraction" \
      --topic-en "SGLT2 inhibitors heart failure reduced ejection fraction" \
      --out-json out/assess.json --out-md out/assess.md

依赖：仅标准库 + 同仓 adapters/（literature_probe / block_a / topic_assess）。
"""
import argparse
import datetime
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ADAPTERS = os.path.join(os.path.dirname(HERE), "adapters")
sys.path.insert(0, ADAPTERS)

import literature_probe  # noqa: E402
import topic_assess      # noqa: E402
import block_a           # noqa: E402  （2026-11-20：与 Web 共用评分链）
from llm_prefill import LLMNeedRequired as _LLMNeedRequired  # noqa: E402


def _resolve_user_llm(args):
    """组装用户自带大模型配置（技能端无系统选项页的等价入口）。

    优先级：命令行显式参数 > 环境变量（`CT_LLM_*` / `CT_LLM_*@meta-analysis`）> 无。
    三者齐备才返回 dict；任一缺失返回 None（回落默认档，**不静默换模型**）。

    安全：不提供 `--llm-api-key` 直传参数——密钥走命令行会留在 shell history 与
    进程列表里。要么用 `--llm-api-key-env` 指定变量名，要么用 `CT_LLM_API_KEY`。
    """
    try:
        import user_llm as _ul
    except Exception:  # noqa: BLE001 - 模块缺失按未配置处理
        return None
    try:
        cfg = dict(_ul.config_from_env("meta-analysis") or {})
    except Exception:  # noqa: BLE001
        cfg = {}
    if args.llm_base_url:
        cfg["base_url"] = args.llm_base_url.strip()
    if args.llm_model:
        cfg["model"] = args.llm_model.strip()
    if args.llm_api_format:
        cfg["api_format"] = args.llm_api_format
    if args.llm_api_key_env:
        # 显式指定密钥来源变量；变量为空则视为未配置，避免拿旧 env 蒙对
        cfg["api_key"] = (os.environ.get(args.llm_api_key_env.strip()) or "").strip()
    return cfg if _ul.is_valid(cfg) else None


def render_md(topic, a):
    s = a["scores"]
    v = a.get("verdict_raw", a.get("verdict", "n/a"))
    vt = a.get("verdict_note", "")
    et = a.get("evidence_tags", {})

    def _tag_zh(t):
        """证据来源标签按「操作性质」表述（ct-base §6），不暴露内部端点名。"""
        return {"llm": "大模型判断", "cloud": "云端判断", "probe": "真实探针",
                "judgment": "本地计算（需人工确认）", "unverified": "未验证"}.get(
                    t, t or "—")
    lines = [
        "# 选题评估（本地确定性 + 真实探针）",
        "",
        "**主题**：%s  " % topic,
        "**评估日期**：%s  " % a.get("assessed_on", ""),
        "**裁决**：**%s** —— %s" % (v, vt),
        "",
        "## 六维评分（各 0–5，总分 %d/%d）" % (s["total"], s.get("total_max", 30)),
        "",
        "| 维度 | 得分 | 证据来源 | 锚点理由 |",
        "| --- | --- | --- | --- |",
        "| 临床价值 | %s | %s | %s |" % (s.get("clinical", "—"), _tag_zh(et.get("clinical")),
                                          a["score_anchors"].get("clinical", "")),
        "| 方法可行性 | %s | %s | %s |" % (s.get("feasibility", "—"), _tag_zh(et.get("feasibility")),
                                            a["score_anchors"].get("feasibility", "")),
        "| 数据可得性 | %s | %s | %s |" % (s.get("data", "—"), _tag_zh(et.get("data")),
                                          a["score_anchors"].get("data", "")),
        "| 新颖性 | %s | %s | %s |" % (s.get("novelty", "—"), _tag_zh(et.get("novelty")),
                                       a["score_anchors"].get("novelty", "")),
        "| 异质性可控性 | %s | %s | %s |" % (s.get("heterogeneity", "—"), _tag_zh(et.get("heterogeneity")),
                                            a["score_anchors"].get("heterogeneity", "")),
        "| 偏倚与可重复性 | %s | %s | %s |" % (s.get("reproducibility", "—"), _tag_zh(et.get("reproducibility")),
                                              a["score_anchors"].get("reproducibility", "")),
        "",
        "## 真实探针证据",
        "",
        "- Cochrane 系统评价：%s" % a["dedup"].get("cochrane", "未探针"),
        "- PubMed SR/MA（近 5 年）：%s" % a["dedup"].get("pubmed", "未探针"),
        "- 预期可纳入研究：%s" % a.get("expected_studies", "未探针"),
        "- 真实缺口判定：%s" % a["gap"].get("label", "—"),
        "",
        "## 交叉核查 R1–R7",
        "",
    ]
    for c in a.get("cross_checks", []):
        flag = "⚠ 触发" if c.get("triggered") else "✓ 通过"
        lines.append("- **%s** %s：%s" % (c["rule"], flag, c.get("note", "")))
    lines += [
        "",
        "## 去重段落",
        "",
        "- 近重复风险：%s" % a["dedup"].get("near_duplicate", ""),
        "- 增量说明：%s" % a["dedup"].get("increment", ""),
        "- PROSPERO：%s" % a["dedup"].get("prospero", ""),
        "",
        "## 合规预检（PRISMA 2020 / AMSTAR-2）",
        "",
        "- 总体风险：%s" % a.get("compliance", {}).get("overall_risk", "—"),
        "- 说明：%s" % a.get("compliance", {}).get("note", ""),
        "",
        "> 本地确定性评估：数据/新颖性/方法可行性由真实文献探针（Europe PMC / NCBI）驱动；"
        "临床价值属判断项，默认中值并标注需人工/LLM 确认（可用 --clinical 覆盖）。",
    ]
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser(description="本地选题评估（真实探针 + 确定性 6 维评分）")
    ap.add_argument("--topic", required=True, help="选题（可中文，自动翻译为英文检索词）")
    ap.add_argument("--topic-en", default=None, help="已确认的英文检索词（与 PICOS 一并窄化检索式）")
    ap.add_argument("--picos", default=None,
                    help="已确认的 PICOS JSON（如 '{\"P\":\"CKD\",\"I\":\"SGLT2\"}'）；"
                         "透传给 dedup_probe 窄化检索式，与 Web 工作台口径一致")
    ap.add_argument("--broad", default=None,
                    help="父方向（宽泛）检索词标签；提供则在输出标注 broad_topic。"
                         "注意：与 Web 评分链对齐后，本脚本不再自动跑父方向 PubMed 探针"
                         "（不参与评分判定）；若需 gap.broad + ratio 展示证据，"
                         "请用 adapters/build_gap_probe.py --broad 单独产出并合并")
    ap.add_argument("--year-from", type=int, default=None, help="起始年份（PubMed 层）")
    ap.add_argument("--max", type=int, default=8, help="每层返回样本数上限")
    ap.add_argument("--clinical", type=int, default=None,
                    help="[兼容保留] 现由 a1_topic_selection 内部的 LLM 临床覆盖处理；"
                         "此参数不再直接影响评分（与 Web 工作台保持一致）")
    ap.add_argument("--out-json", default=None, help="输出评估 JSON 路径")
    ap.add_argument("--out-md", default=None, help="输出评估 Markdown 报告路径")
    ap.add_argument("--llm-mode", choices=["agent", "http"], default="agent",
                    help="LLM 环节执行方式（2026-12-10）："
                         "agent（默认）= 技能端外化，翻译与临床价值交给宿主模型，"
                         "缺件时输出待办清单并以 exit 3 结束；"
                         "http = 脚本自己发请求（工作台语义，一般无需在技能端使用）")
    # 用户自带大模型（ct-base §23.8.7 R16.10）：技能端没有系统选项页，改用参数/环境变量。
    # 三要素齐备即生效，并自动关掉外化（用户指定了模型就不代劳，见 §29.13「配置即生效」）。
    ap.add_argument("--llm-base-url", default=None,
                    help="自定义模型端点（如 https://api.deepseek.com/v1）；"
                         "等价于环境变量 CT_LLM_BASE_URL")
    ap.add_argument("--llm-model", default=None,
                    help="自定义模型 id（如 deepseek-chat）；等价于 CT_LLM_MODEL")
    ap.add_argument("--llm-api-key-env", default=None,
                    help="存放密钥的环境变量名（推荐，密钥不进命令行历史）；"
                         "等价于 CT_LLM_API_KEY_ENV")
    ap.add_argument("--llm-api-format", choices=["openai", "anthropic"], default=None,
                    help="端点 API 格式；缺省按端点关键词自动识别（openai / anthropic）")
    args = ap.parse_args()

    picos = None
    if args.picos:
        try:
            picos = json.loads(args.picos)
        except json.JSONDecodeError as e:
            sys.exit("✗ --picos 不是合法 JSON：%s" % e)

    # 用户自带大模型（ct-base §23.8.7 R16.10 / §29.13）：
    # 技能端没有系统选项页，三要素改由参数或环境变量承载。齐备即生效，
    # 并**自动关掉外化**——用户指定了模型就直连他的端点，不必再让宿主代劳。
    _llm_cfg = _resolve_user_llm(args)
    if _llm_cfg:
        print("[llm] 使用自定义模型：%s @ %s（外化已关闭）"
              % (_llm_cfg.get("model"), _llm_cfg.get("base_url")), file=sys.stderr)
    _use_agent = (args.llm_mode == "agent" and not _llm_cfg)

    # 2026-12-10 技能端外化：翻译缺件必须在联网探针之前拦下。
    # 否则会白跑一轮 PubMed/Europe PMC，且带着中文 PICOS 得到的计数偏低，
    # 缺口判定会被误读成「这个方向没人做过」——假信号比慢更糟。
    if _use_agent:
        _p_for_pre = picos
        if not _p_for_pre:
            try:
                _p_for_pre, _ = block_a._infer_picos(args.topic)
            except Exception:  # noqa: BLE001 - 推断失败就用空 PICOS，待办照发
                _p_for_pre = {}
        _fp, _task = block_a.agent_picos_en_task(_p_for_pre)
        if _task is not None:
            import llm_prefill as _lp
            _lp.emit_need([_task], _fp, extra={
                "skill_entry": "run_topic_assessment.py",
                "resume": ("Agent 完成 out_file 写入后，用完全相同的命令重跑；"
                           "本脚本会读到预填结果继续。"),
            })
            print("[need_llm] 缺少 PICOS 英文翻译，已输出待办清单，未发起任何检索。",
                  file=sys.stderr)
            sys.exit(3)

    # 2026-11-20 声明4 对齐：两侧走完全相同的评分链。
    # Web 工作台 server.py:1456 调用链 = dedup_probe + rct_probe → a1_topic_selection。
    # 主题传原文，topic_en + picos 一并透传窄化检索式；rct_probe 全年份不设时间窗。
    print("[1/3] 文献去重探针（Europe PMC / NCBI）...", file=sys.stderr)
    dedup = literature_probe.dedup_probe(
        args.topic, year_from=args.year_from, max_results=args.max,
        topic_en=args.topic_en, picos=picos)
    print("[2/3] 已发表 RCT 探针（全年份，与 Web _safe_rct 同参）...", file=sys.stderr)
    try:
        rct = literature_probe.rct_probe(args.topic, args.topic_en, picos=picos)
    except Exception as _re:  # noqa: BLE001 - 优雅降级，与 Web _safe_rct 一致
        rct = {"status": "error", "total": None,
               "note": "已发表 RCT 探针失败: %s" % _re, "query": None, "sample": []}
    # 用户配了模型 → 显式按 http 语义跑（直连用户端点），不再走外化待办
    _mode_eff = "agent" if _use_agent else "http"
    print("[3/3] 选题评分链（%s 模式%s，与 Web 共用 a1_topic_selection）..."
          % (_mode_eff, "，用户自定义模型" if _llm_cfg else ""), file=sys.stderr)
    try:
        report, _ = block_a.a1_topic_selection(
            args.topic, dedup_probe=dedup, rct_probe=rct,
            topic_en=args.topic_en, picos_override=picos, lang="zh",
            llm_config=_llm_cfg, llm_mode=_mode_eff)
    except _LLMNeedRequired as _need:
        # 临床价值缺件：探针已跑完（结果有磁盘缓存，重跑近乎免费），此处只补待办。
        import llm_prefill as _lp
        _lp.emit_need(_need.tasks, _need.fingerprint, extra={
            "skill_entry": "run_topic_assessment.py",
            "resume": ("Agent 完成 out_file 写入后，用完全相同的命令重跑；"
                       "探针结果已缓存，不会重复请求文献库。"),
        })
        print("[need_llm] 缺少临床价值判断，已输出待办清单。", file=sys.stderr)
        sys.exit(3)
    # a1_topic_selection 内部已含云端 assess + 临床覆盖 + 方向判定，
    # 其输出 topic_analysis 即 Web 工作台拿到的同一份 assessment。
    a = dict(report.get("topic_analysis") or {})
    if a.get("error"):
        sys.exit("✗ 评分失败：%s" % a["error"])
    a["probes"] = {
        "cochrane_hits": (dedup.get("layers", {}).get("cochrane", {}) or {}).get("hit_count"),
        "pubmed_hits": (dedup.get("layers", {}).get("pubmed_meta", {}) or {}).get("hit_count"),
        "rct_total": rct.get("total"),
        "cjk_untranslated": dedup.get("cjk_untranslated", False),
    }
    # --broad 对话侧可选标签（Web 无此参数）：只标注父方向检索词，不自动跑探针。
    # gap.broad / ratio 是展示佐证（不参与判定），需要时用 build_gap_probe.py 产出。
    if args.broad:
        a["broad_topic"] = args.broad

    if args.out_json:
        with open(args.out_json, "w", encoding="utf-8") as f:
            json.dump(a, f, ensure_ascii=False, indent=2)
        print("wrote %s" % args.out_json, file=sys.stderr)
    if args.out_md:
        with open(args.out_md, "w", encoding="utf-8") as f:
            f.write(render_md(args.topic, a))
        print("wrote %s" % args.out_md, file=sys.stderr)

    print(json.dumps({
        "topic": args.topic,
        "scores": a["scores"],
        "verdict": a.get("verdict_raw", a.get("verdict")),
        "verdict_note": a.get("verdict_note"),
        "cochrane_hits": a["probes"]["cochrane_hits"],
        "pubmed_hits": a["probes"]["pubmed_hits"],
        "rct_total": a["probes"]["rct_total"],
        "direction": a.get("direction"),
        "gap": a["gap"].get("label"),
        # 溯源：本次用的是什么模型（2026-12-10 §23.8.7 R16.10 要求可解释）
        "llm_engine": ("user-llm" if _llm_cfg
                       else ("agent" if _use_agent else "v2-default")),
        "llm_model": (_llm_cfg or {}).get("model") or None,
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
