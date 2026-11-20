#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""picos_confirm_gate.py — 对话态「PICOS 确认 / 补充 + 英文确认」前置门。

背景（2026-11-20 用户核查）
--------------------------
SKILL.md / references/topic-selection.md 早已要求「Stage 2 收集五维 PICOS、
Stage 4 前翻译确认」，工作台也有 A1.topic_selection 确认面板（workbench/form_schema.py）；
但**对话上下文**里 CCM 菜单已禁用（SKILL.md §2.4），没有任何脚本产出确认菜单，
实际执行时容易跳过确认直接跑探针 —— 用户填了 PICOS 却没被确认，检索词也可能
用的原始主题句。本脚本把这一步做成确定性的、可复现的前置门。

设计原则（与 scripts/topic_gate.py 一致）
----------------------------------------
零 LLM 决策、不在脚本内提问；脚本只产出：
  · 推断/合并后的五维 PICOS + 缺失维度
  · 英文主题 + 英文 PICOS（可 --no-translate 跳过）
  · 确认后真正送检索的派生检索主题（block_a.picos_dict_to_query，与工作台同源）
  · 供 Agent 直接调用 AskUserQuestion 的 menu 载荷
Agent 负责把 menu 呈现给用户，用户确认后带 --confirmed 再跑一次，
把确认后的中文 picos 作为 picos_override 传给 A1/探针，并把决策载荷作为 gate_decision= 传给 A1；picos_en / derived_query 仅用于向用户核对检索词，不是函数参数。未确认前 ready=False。

用法
----
  python scripts/picos_confirm_gate.py --topic "布洛芬治疗紧张型头痛" \
      [--picos '{"P":"...","I":"..."}'] [--picos-en '{"P":"..."}'] \
      [--no-translate] [--human]

  # 用户确认后（或用 --skip-picos 明确放弃结构化 PICOS）
  python scripts/picos_confirm_gate.py --topic ... --picos-en '<确认后的英文>' --confirmed
"""
import argparse
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "adapters"))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import block_a  # noqa: E402

_DIMS = ("P", "I", "C", "O", "S")
_PLACEHOLDERS = ("（待填）", "(to fill)", "(to be filled)", "（疑似含对照，待确认）")


def _clean_picos(value):
    if not isinstance(value, dict):
        return {}
    out = {}
    for k in _DIMS:
        v = value.get(k)
        if isinstance(v, str):
            v = v.strip()
            if v and v not in _PLACEHOLDERS:
                out[k] = v
    return out


def _merge(inferred, override):
    """用户确认的非空维度覆盖推断值；推断里的占位符不进最终 PICOS。"""
    p = dict(inferred or {})
    for k in _DIMS:
        v = p.get(k)
        if not isinstance(v, str) or v.strip() in _PLACEHOLDERS:
            p[k] = None
    for k, v in _clean_picos(override).items():
        p[k] = v
    return p


def _translate(topic, picos, picos_en_override, do_translate):
    """返回 (topic_en, picos_en, status)。翻译失败不静默吞：status 明示。"""
    topic_en = ""
    picos_en = _clean_picos(picos_en_override)
    status = "skipped" if not do_translate else "ok"
    if do_translate:
        try:
            import topic_translate as tt
            if not topic_en:
                topic_en = (tt.translate_to_english(topic) or "").strip()
            missing = {k: v for k, v in picos.items()
                       if k not in picos_en and isinstance(v, str) and v.strip()}
            if missing:
                got = tt.translate_picos(missing, use_cache=True) or {}
                for k, v in got.items():
                    if isinstance(v, str) and v.strip():
                        picos_en[k] = v.strip()
            if not topic_en or (picos and len(picos_en) < len(picos)):
                status = "partial"
        except Exception as e:                                    # noqa: BLE001
            status = "failed: %s" % (type(e).__name__,)
    if not topic_en:
        topic_en = topic or ""
    return topic_en, picos_en, status


def build(topic, picos_override=None, picos_en_override=None,
          do_translate=True, confirmed=False, skip_picos=False):
    inferred, _ = block_a._infer_picos(topic)
    # _infer_picos 只按「;」切分；用户直接给一句话时它会把整句塞进 P，
    # 菜单就会显示一个假 populated 的 P，用户以为系统已从主题抽出了人群。
    # 这里明确撤掉这种「伪推断」，五维全留空让用户确认/补充。
    if (inferred.get("P") or "").strip() == (topic or "").strip() and ";" not in (topic or ""):
        inferred = {k: None for k in _DIMS}
    if skip_picos:
        picos = {k: None for k in _DIMS}
    else:
        picos = _merge(inferred, picos_override)
    topic_en, picos_en, trans_status = _translate(
        topic, picos, picos_en_override, do_translate)

    # 派生检索主题：与工作台 A1 确认后进入 A2 的路径同源（只取值，丢维度字母）。
    # 英文值优先；某维英文没拿到时回落中文值并在 note 里提醒（不静默半翻）。
    merged_for_query = dict(picos)
    for k, v in picos_en.items():
        if v:
            merged_for_query[k] = v
    derived = block_a.picos_dict_to_query(merged_for_query)
    derived_from = "picos" if derived else "topic"
    query = derived or topic_en

    # 用户直接给了英文 PICOS（没有中文值）时，英文值本身就是确认后的维度值，
    # 回填到 picos 供展示/下游使用，避免菜单出现「（缺）→ adults with …」的错位。
    if not skip_picos:
        for k, v in picos_en.items():
            if v and not picos.get(k):
                picos[k] = v
    missing = [k for k in _DIMS if not picos.get(k)]
    fallback = [k for k in _DIMS if picos.get(k) and not picos_en.get(k)]

    menu = {
        "title": "选题 PICOS 确认 / 补充（跑检索前必做）",
        "questions": [
            {
                "header": "PICOS 五维",
                "question": ("已从主题推断出下列 PICOS（见 picos 字段）。"
                             "缺维度：%s。是否确认后用于检索？"
                             % ("、".join(missing) if missing else "无")),
                "options": [
                    {"label": "按推断值确认", "description": "使用上面列出的五维值继续；缺维度留空"},
                    {"label": "补充缺失维度", "description": "我来给出 P/I/C/O/S 的具体取值再继续"},
                    {"label": "逐维重写", "description": "五维全部由我重新给出"},
                    {"label": "不填 PICOS", "description": "直接用主题句检索；报告标注「未提供结构化 PICOS」"},
                ],
            },
            {
                "header": "英文检索词",
                "question": ("英文主题：%s；英文 PICOS：%s。确认后才会送 Europe PMC / Cochrane / PROSPERO。"
                             % (topic_en, json.dumps(picos_en, ensure_ascii=False))),
                "options": [
                    {"label": "用上面的英文", "description": "按自动翻译结果检索"},
                    {"label": "我来给英文", "description": "我改写英文主题与 PICOS 后继续"},
                    {"label": "用中文原文", "description": "不推荐：英文库索引中文极少，会明显漏检"},
                ],
            },
        ],
        "hint": "用户回答后，带 --confirmed（或明确弃用 PICOS 时带 --skip-picos）重跑本脚本，"
                "把确认后的 picos 作为 picos_override 传入探针，把决策载荷作为 gate_decision= 传入 A1；picos_en/derived_query 仅用于核对检索词。",
    }
    return {
        "topic": topic,
        "topic_en": topic_en,
        "picos_inferred": inferred,
        "picos": picos,
        "picos_en": picos_en,
        "missing_dimensions": missing,
        "translation_status": trans_status,
        "translation_fallback_dims": fallback,
        "derived_query": query,
        "derived_from": derived_from,
        "ready": bool(confirmed or skip_picos),
        "gate_note": ("已确认，可以进入 Stage 4 探针" if (confirmed or skip_picos)
                      else "⛔ 未确认：不得跑任何探针 / 生成报告 search_strategy"),
        "menu": menu,
    }


def main():
    ap = argparse.ArgumentParser(description="PICOS 确认 / 补充前置门（产出菜单载荷）")
    ap.add_argument("--topic", required=True, help="原始检索主题")
    ap.add_argument("--picos", default=None, help='JSON 字符串：{"P":...,"I":...}')
    ap.add_argument("--picos-en", default=None, help="JSON 字符串：用户确认后的英文 PICOS")
    ap.add_argument("--no-translate", action="store_true", help="跳过自动翻译（离线/测试用）")
    ap.add_argument("--confirmed", action="store_true", help="用户已确认菜单中的选择")
    ap.add_argument("--skip-picos", action="store_true", help="用户明确选择不提供结构化 PICOS")
    ap.add_argument("--human", action="store_true", help="人类可读摘要")
    args = ap.parse_args()

    def _load(s):
        if not s:
            return None
        if s.strip().startswith("{"):
            return json.loads(s)
        if os.path.isfile(s):
            return json.load(open(s, encoding="utf-8"))
        raise ValueError("--picos / --picos-en 需为 JSON 字符串或文件路径: %s" % s[:60])

    out = build(args.topic, _load(args.picos), _load(args.picos_en),
                not args.no_translate, args.confirmed, args.skip_picos)
    if args.human:
        print("== PICOS 确认前置门 ==")
        print("状态                : %s" % out["gate_note"])
        print("英文主题            : %s" % out["topic_en"])
        for k in _DIMS:
            print("  %s  %s → %s" % (k, out["picos"].get(k) or "（缺）",
                                     out["picos_en"].get(k) or "—"))
        print("缺失维度            : %s" % ("、".join(out["missing_dimensions"]) or "无"))
        print("确认后检索主题      : %s" % out["derived_query"])
        print("来源                : %s" % out["derived_from"])
        print("翻译状态            : %s" % out["translation_status"])
        print("菜单标题            : %s" % out["menu"]["title"])
    else:
        print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()


class GateNotConfirmed(RuntimeError):
    """用户在 PICOS 确认门里尚未确认，禁止进入检索/评分。"""


def require_ready(decision):
    """进入探针前的强制断言；Agent 应在调用任何检索前执行。

    `scripts/topic_gate.py` 只产出决策载荷由 Agent 交互，本门同理；
    `ready` 标志本身不会自动拦住流程，必须由调用点显式断言（2026-11-20 审计）。
    """
    if not isinstance(decision, dict) or not decision.get("ready"):
        note = str((decision or {}).get("gate_note") or "PICOS 未确认")
        raise GateNotConfirmed(note)
    return True
