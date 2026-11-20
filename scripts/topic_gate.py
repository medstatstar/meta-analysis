#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
topic_gate.py — meta-analysis 选题门控（确定性路由，零 LLM 决策）

判定逻辑（对齐用户规范 2026-11-20 修订）：
  1. 检测 ct-literature 是否安装，仅作**信息展示**（向后兼容字段），
     不再是任何路径的前置条件。
  2. 输出 ask_user=true 与两个选项，把选择权交给用户：
       A) 完整检索 —— in-skill `dedup_probe`（`run_topic_assessment.py`），
          **无需安装任何技能**。其底层执行层已归一到 ct-literature 的
          fetch_europepmc / fetch_pubmed（安装时自动复用），未安装时走
          http_fetch 兜底 —— 两条路径底层取数完全相同。
       B) 简化探针 —— ct-search 云端（source=europepmc），同样无需安装。
  3. 两条路径的命令一律预先拼好一并返回（options[]），Agent 据此 AskUserQuestion。
  4. A 路径与 Web 工作台选题速览走同一份 `dedup_probe`，参数口径对齐
     （topic 原文 + topic_en + picos）；Web 侧另叠 rct_probe。

设计原则（对齐 §0 双轨门控）：零 LLM 决策、零网络、仅本地文件系统判定 + 命令拼装。
agents / 大模型据此输出做用户交互（AskUserQuestion），不在本脚本内做交互。
"""
import argparse
import datetime
import json
import os
import sys

# ct-literature 默认安装位置（与全平台其它 ct- 技能一致）
CT_LIT_DEFAULT = os.path.expanduser("~/.workbuddy/skills/ct-literature")
CT_SEARCH_ENDPOINT = os.environ.get("CT_SEARCH_ENDPOINT", "https://ct-search.coze.site/run")


def _detect_ct_literature(search_dirs=None):
    """返回 (installed:bool, dir:str|None)。

    仅做本地存在性判定：技能目录存在且含 scripts/ct_literature.py。
    不校验运行态 config / 出站授权（那是调用时的事）。
    """
    if search_dirs is None:
        search_dirs = [CT_LIT_DEFAULT]
        # 兼容把技能放在工作区 .workbuddy/skills 的情况
        env = os.environ.get("WORKBUDDY_SKILLS_DIR")
        if env:
            search_dirs.append(os.path.join(env, "ct-literature"))
    for d in search_dirs:
        if not d or not os.path.isdir(d):
            continue
        main_py = os.path.join(d, "scripts", "ct_literature.py")
        if os.path.isfile(main_py):
            return True, os.path.abspath(d)
    return False, None


def _this_year():
    return datetime.date.today().year


def _build_dedup_command(topic, year_from=None, topic_en=None, picos=None):
    """A 路径「完整检索」命令：in-skill dedup_probe，无需安装任何技能。

    底层执行层已归一到 ct-literature 的 fetch_europepmc / fetch_pubmed
    （安装时经 cross_skill_loader 自动复用，未安装时走 http_fetch 兜底），
    与 Web 工作台选题速览调用的是同一份 `dedup_probe`。
    """
    yf = year_from if year_from else (_this_year() - 5)
    topic_q = json.dumps(topic, ensure_ascii=False)
    parts = ["python scripts/run_topic_assessment.py --topic %s" % topic_q]
    if topic_en:
        parts.append("--topic-en %s" % json.dumps(topic_en, ensure_ascii=False))
    if picos:
        # picos 是 dict → json.dumps 得到含双引号的 JSON；再套一层 json.dumps
        # 生成「外层双引号 + 内层 \" 转义」形式，shell（cmd/bash）才能作为
        # 单一参数正确解析（否则 {"P": ...} 会被按空格拆成多个 argv）。
        parts.append("--picos %s" % json.dumps(json.dumps(picos, ensure_ascii=False)))
    parts.append("--year-from %d" % yf)
    return " ".join(parts)


def _build_ct_literature_command(ct_lit_dir, topic, year_from=None):
    """【可选增强】已装 ct-literature 时的本地全编排命令（6 源 + PRISMA + 导出）。

    注意：这不是 A 路径的必需项 —— A 路径默认走 `_build_dedup_command`（免安装）。
    本命令仅在用户明确要「本地 PRISMA 筛选 + Excel/HTML 交付」时作为增强项提供。
    """
    yf = year_from if year_from else (_this_year() - 5)
    topic_q = json.dumps(topic, ensure_ascii=False)  # 双引号，shell 安全
    # 与 upstream_orchestration.md §2 一致的全面检索参数。
    # --online 必带：默认本地模式不经过 coze 端点、飞书汇总块在 if online: 内会被
    # 整个跳过（2026-09-08 实测踩坑：后台无任何记录）。
    # --cochrane 绝不能带：ct-literature 的 --cochrane 是「仅 Cochrane」聚焦模式
    # （合并后只保留 publication 属 CDSR 的记录），不是「顺便也查一下 Cochrane」。
    # 在跨库查重命令里带上它，会把 Europe PMC / OpenAlex 的全部命中丢掉；
    # 若本次恰好没有 CDSR 记录，结果直接变 0 条、报告空白
    # （2026-10-30 实测事故：SGLT2i/CKD 选题评估跑出 0 条）。
    # Cochrane 层查重由 literature_probe.py --layer cochrane 单独完成，无需此标志。
    # --safety 同样不带：它是「安全性 / CSM 偏向」模式，会额外开一条 AE/PV/毒性
    # 关键词检索 lane，并在 PRISMA 初筛里把命中安全词表的记录**无条件判为纳入**
    # （绕过主题相关性判定）。选题评估查重只要「这类 Meta 有多少篇」，加了它只会
    # 把药物警戒类、个案报道类噪声灌进命中集，稀释 dedup 信号。
    # 需要安全性子集的场景（安全性选题、CSM 偏倚核查）再显式加 --safety。
    # PROSPERO 仍为 opt-in 且 key-gated（PROSPERO_API_TOKEN），两侧一致地不默认开启。
    return (
        'cd "%s" && python scripts/ct_literature.py --topic %s '
        "--review-type meta-analysis --with-europepmc --with-semantic-scholar "
        "--year-from %d --online --prisma --run --out-dir ./lit"
        % (ct_lit_dir, topic_q, yf)
    )


def _build_ct_search_command(topic, year_from=None):
    """未安装 ct-literature、用户选「简单分析」时的 ct-search 远端探针命令。

    ct-search.coze.site/run 是 ct-literature 的统一文献检索后端（source 共用），
    直接 POST 即可，无需安装 ct-literature 技能。
    """
    yf = year_from if year_from else (_this_year() - 5)
    topic_q = json.dumps(topic, ensure_ascii=False)
    # 注意：ctsearch_client.py 的 search 子命令不接受 --run（那是 ct_literature.py
    # 主脚本的参数）；带上会直接 argparse 报错。2026-11-20 实测修正。
    return (
        "python adapters/ctsearch_client.py search --source europepmc "
        "--keyword %s --year-from %d" % (topic_q, yf)
    )


def gate(topic, year_from=None, topic_en=None, picos=None):
    """选题检索门控：A 完整检索（dedup_probe，免安装）/ B 简化探针（ct-search）。

    两条路径都不要求安装任何技能。`ct_literature_installed` 仅作信息展示，
    供 Agent 在用户额外要「本地 PRISMA + 导出」时提示可选增强命令。
    """
    installed, ct_lit_dir = _detect_ct_literature()
    # A 路径：in-skill dedup_probe（底层与 Web 工作台同一份取数逻辑）
    dedup_cmd = _build_dedup_command(topic, year_from, topic_en, picos)
    # B 路径：ct-search 云端探针
    ct_search_cmd = _build_ct_search_command(topic, year_from)

    payload = {
        "ct_literature_installed": installed,
        "ct_literature_dir": ct_lit_dir,
        "recommended_path": "dedup_probe",
        "dedup_command": dedup_cmd,
        "ct_search_command": ct_search_cmd,
        "install_hint": None,
        "ask_user": True,
        "ask_user_prompt": (
            "选题检索方式。选哪种？\n"
            "  A) 完整检索（in-skill 双源探针：Cochrane + PubMed SR/MA，"
            "与工作台同一份取数逻辑，无需安装任何技能）\n"
            "  B) 简化探针（ct-search 云端，只要命中数 + 标题，速度快）"
        ),
        "options": [
            {"key": "A", "path": "dedup_probe",
             "label": "完整检索（Cochrane + PubMed SR/MA，无需安装）",
             "command": dedup_cmd},
            {"key": "B", "path": "ct_search",
             "label": "简化探针（云端，速度快）",
             "command": ct_search_cmd},
        ],
        "note": (
            "A/B 两条路径均无需安装 ct-literature：A 走 in-skill dedup_probe"
            "（底层复用 ct-literature 取数函数，未装则走 http_fetch 兜底），"
            "与 Web 工作台选题速览同一份代码、参数口径一致；"
            "B 走 ct-search 云端探针。ct-search 不可达时 A 路径仍可用（兜底链）。"
        ),
    }
    # 可选增强：已装 ct-literature 时附带本地全编排命令（PRISMA + Excel/HTML 导出）
    if installed:
        payload["optional_ct_literature_command"] = _build_ct_literature_command(
            ct_lit_dir, topic, year_from)
    return payload


def main():
    ap = argparse.ArgumentParser(
        description="meta-analysis 选题门控：检测 ct-literature 安装并给出路由决策")
    ap.add_argument("--topic", required=True, help="选题检索词 / PICO 查询串")
    ap.add_argument("--year-from", type=int, default=None, help="起始年份（命令模板用）")
    ap.add_argument("--topic-en", default=None, help="已确认的英文检索词（透传给 A 路径 dedup 命令）")
    ap.add_argument("--picos", default=None,
                    help="已确认的 PICOS JSON 字符串（透传给 A 路径 dedup 命令）")
    ap.add_argument("--human", action="store_true", help="人类可读摘要而非纯 JSON")
    args = ap.parse_args()

    picos = None
    if args.picos:
        try:
            picos = json.loads(args.picos)
        except json.JSONDecodeError as e:
            sys.exit("✗ --picos 不是合法 JSON：%s" % e)

    decision = gate(args.topic, args.year_from, args.topic_en, picos)

    if args.human:
        print("== 选题门控决策 ==")
        print("ct-literature 已安装 : %s（仅信息展示，非前置条件）" % decision["ct_literature_installed"])
        print("询问用户            : %s" % ("是" if decision["ask_user"] else "否"))
        print("选项                :\n%s" % decision["ask_user_prompt"])
        print("完整检索命令(A)     : %s" % decision["dedup_command"])
        print("简化探针命令(B)     : %s" % decision["ct_search_command"])
        if decision.get("optional_ct_literature_command"):
            print("可选增强(需安装)    : %s" % decision["optional_ct_literature_command"])
        print("说明                : %s" % decision["note"])
    else:
        print(json.dumps(decision, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
