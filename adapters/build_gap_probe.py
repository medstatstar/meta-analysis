#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
build_gap_probe.py — 一键产出 meta-analysis 选题「真实缺口」gap 字段。

封装 literature_probe.py 的双探针逻辑：
  1) 窄方向（narrow）：跑 Cochrane + PubMed SR/MA 两次探针，取真实 hit_count；
  2) 宽泛父方向（broad）：**可选**——提供 `--broad` 时跑 PubMed SR/MA 探针取真实
     hit_count；未提供则整个 `broad` 与 ratio 缺省（渲染层整行不显示，**不写「—」**）；
  3) **缺口判定统一调用 topic_assess.judge_gap()**（2026-11-18 全技能唯一标准：
     EPMC PUB_TYPE 严格口径 + Cochrane 绝对数，阈值 ≥5/20/100/200）；
  4) ratio = 窄.PubMed / 宽.PubMed **仅作展示佐证，不参与判定**。

  ⚠️ 工作台（Web）与对话报告必须给出完全一致的 verdict —— 都走 judge_gap()。

产出严格对齐 scripts/generate_topic_report.py::build_quick_card 消费的 `gap`
字段结构，可直接：
  - `--out gap.json`        单独输出 gap 字段；
  - `--merge-into input.json` 把 gap 合并进选题 input.json 顶层（喂给报告生成器）。

依赖：仅标准库 + 同目录 literature_probe.py（零第三方依赖，可离线判定）。

用法：
  # 完整双方向（推荐：父方向检索词由 LLM/人工给出后真跑探针）
  python adapters/build_gap_probe.py \
      --narrow "PD-1 inhibitors NSCLC second line" \
      --broad "NSCLC immunotherapy" \
      --out gap.json
  # 只跑窄方向（不展示宽方向行，不写「—」占位）
  python adapters/build_gap_probe.py -n "PD-1 inhibitors NSCLC second line" -o gap.json
  # 一键合并进现有选题 input.json：
  python adapters/build_gap_probe.py -n "..." -b "..." --merge-into topic_input.json
  # 带 PICOS（I/C 参与检索式，与工作台一致）：
  python adapters/build_gap_probe.py -n "..." --picos '{"I":"SGLT2 inhibitors","C":"placebo"}' -o gap.json
"""
import argparse
import json
import os
import sys

# 让脚本在任意 cwd 下都能 import 同目录的 literature_probe
_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

try:
    from literature_probe import probe
except ImportError as _e:  # 致命：缺依赖探针
    sys.stderr.write("[FATAL] 无法加载 literature_probe.py：%s\n" % _e)
    sys.exit(2)

def _judge(broad_topic, narrow_cochrane, narrow_pubmed, broad_pubmed,
           narrow_topic="", picos=None):
    """缺口判定 —— **唯一标准 = topic_assess.judge_gap()**（2026-11-18）。

    不再本地用 ratio 阈值判定；ratio 只作展示佐证返回。
    judge_gap 吃 dedup.layers，故把双探针结果包装成同构 dict：
      · pubmed_meta = narrow_pubmed（含 strict_hit_count 严格口径）
      · cochrane   = narrow_cochrane
      · ncbi_*     = None（无 NCBI 并列源时 judge_gap 回退 EPMC 严格口径）

    ⚠️ 2026-11-18 修正：`narrow_cochrane` 契约是**探针结果 dict**（与
    `narrow_pubmed` 一致），旧版 `main()` 误传命中数 int，导致 `judge_gap`
    在 Cochrane 有命中时抛 `AttributeError`（探针为 0/None 时才侥幸不崩）。
    这里做防御性归一：dict 原样使用，int/None 包成 `{"hit_count": ...}`。
    """
    try:
        from topic_assess import judge_gap
    except ImportError as e:  # 致命：判定标准必须统一，不允许本地兜底
        sys.stderr.write("[FATAL] 无法加载 topic_assess.judge_gap（唯一判定标准）：%s\n" % e)
        sys.exit(2)

    if not isinstance(narrow_cochrane, dict):
        narrow_cochrane = {"hit_count": narrow_cochrane}
    if not isinstance(narrow_pubmed, dict):
        narrow_pubmed = {"hit_count": narrow_pubmed}
    dedup = {"layers": {
        "pubmed_meta": narrow_pubmed or {},
        "cochrane": narrow_cochrane or {},
        "ncbi_cochrane": {},
        "ncbi_pubmed": {},
    }}
    # 2026-11-18：与工作台**完全同源**——工作台 assess() 会自动跑 PROSPERO 并把
    # 其命中当精确下限上调严重度；对话路径若缺这一项会给出不同 verdict。
    # 故这里同样跑 PROSPERO 探针，保证两条路径输入一致 → 结果必然一致。
    prospero = None
    try:
        import prospero_probe
        # 2026-11-20：与工作台口径一致——prospero_probe 只认英文 I/C，
        # 中文值需先翻译（翻译不可用则保留原值，由探针优雅降级跳过）。
        prospero_picos = dict(picos or {})
        if isinstance(picos, dict) and any(
                any("\u4e00" <= ch <= "\u9fff" for ch in str(picos.get(k) or ""))
                for k in ("I", "C")):
            try:
                from topic_translate import translate_picos
                _en = translate_picos(picos)
                for _k in ("I", "C"):
                    if isinstance(_en.get(_k), str) and _en[_k].strip():
                        prospero_picos[_k] = _en[_k]
            except Exception:
                pass
        prospero = prospero_probe.probe(narrow_topic, picos=prospero_picos)
    except Exception:
        prospero = None
    # 2026-11-20：云端评分信封需 topic（E31_SCORING_TOPIC），把窄方向选题透传下去
    gap = judge_gap(dedup, prospero, topic=narrow_topic)

    # ratio 仅展示：宽泛父方向存在时算，否则 None
    np_hit = (narrow_pubmed or {}).get("hit_count")
    ratio = None
    if np_hit is not None and broad_pubmed and broad_pubmed > 0:
        ratio = np_hit / float(broad_pubmed)
    return gap, ratio


def _ratio_human(ratio):
    if ratio is None:
        return "—"
    if ratio >= 1:
        return "%.2fx" % ratio
    return "1/%d" % max(1, round(1.0 / ratio))


def main():
    ap = argparse.ArgumentParser(
        description="一键产出 meta-analysis 选题真实缺口 gap 字段（窄方向+宽泛父方向双探针）")
    ap.add_argument("-n", "--narrow", required=True, help="窄方向查询（PICO 派生，如 'PD-1 inhibitors NSCLC second line'）")
    ap.add_argument("-b", "--broad", default=None,
                    help="宽泛父方向查询（可选，如 'NSCLC immunotherapy'）。"
                         "提供则真跑 PubMed 父方向探针并展示窄/宽比；"
                         "不提供则 broad / ratio 整块缺省（渲染层不显示，不留「—」）")
    ap.add_argument("--review-type", default="systematic-review",
                    choices=["meta-analysis", "systematic-review", "rct"])
    ap.add_argument("--year-from", type=int, help="PubMed 层起始年（默认近 5 年）")
    ap.add_argument("--year-to", type=int, help="PubMed 层截止年")
    # 2026-11-20 审计修复：CLI 与工作台口径对齐——透传 PICOS，使 I/C 真正参与
    # 检索式（探针与 judge_gap 内的 PROSPERO 都消费它）。无参数时 picos=None，
    # 行为与旧版完全一致。
    ap.add_argument("--picos", default=None,
                    help='PICOS JSON，如 \'{"I":"SGLT2 inhibitors","C":"placebo"}\'。'
                         '缺省则不传，检索式不按 PICOS 收窄（保持旧行为）')
    ap.add_argument("-o", "--out", help="输出 gap JSON 路径（仅 gap 字段）")
    ap.add_argument("--merge-into", help="把 gap 合并进该选题 input.json（顶层 gap 键）")
    args = ap.parse_args()

    # 2026-11-20：--picos JSON → dict；无参数时 None（旧行为不变）。
    picos = None
    if args.picos:
        try:
            picos = json.loads(args.picos)
        except (TypeError, ValueError) as e:
            sys.stderr.write("[FATAL] --picos 不是合法 JSON：%s\n" % e)
            sys.exit(2)
        if not isinstance(picos, dict):
            sys.stderr.write("[FATAL] --picos 必须是 JSON 对象\n")
            sys.exit(2)

    sys.stderr.write("[probe] narrow: %s\n" % args.narrow)
    if args.broad:
        sys.stderr.write("[probe] broad : %s\n" % args.broad)
    else:
        sys.stderr.write("[probe] broad : 未提供 → 跳过父方向探针，"
                         "broad / ratio 整块缺省（渲染层不显示，不写「—」）\n")

    # 2026-11-20：三次探针彼此无依赖，并行执行——串行实测约 76s（Cochrane 23s +
    # 窄 PubMed 17s + 宽 PubMed 36s），并行后取最慢者 ≈36s。probe() 的
    # _PROBE_CACHE_LOCK / threading 已保证线程安全（literature_probe.py:1053）。
    from concurrent.futures import ThreadPoolExecutor

    probe_jobs = {
        "narrow_cochrane": lambda: probe(args.narrow, layer="cochrane",
                                        year_from=args.year_from, year_to=args.year_to,
                                        max_results=1, picos=picos),
        "narrow_pubmed": lambda: probe(args.narrow, layer="pubmed",
                                      review_type=args.review_type,
                                      year_from=args.year_from, year_to=args.year_to,
                                      max_results=1, picos=picos),
    }
    if args.broad:
        probe_jobs["broad_pubmed"] = lambda: probe(args.broad, layer="pubmed",
                                                  review_type=args.review_type,
                                                  year_from=args.year_from,
                                                  year_to=args.year_to,
                                                  max_results=1, picos=picos)

    with ThreadPoolExecutor(max_workers=len(probe_jobs)) as _ex:
        _futures = {k: _ex.submit(fn) for k, fn in probe_jobs.items()}
        narrow_cochrane = _futures["narrow_cochrane"].result()
        narrow_pubmed = _futures["narrow_pubmed"].result()
        broad_pubmed = _futures["broad_pubmed"].result() if args.broad else None

    nc = narrow_cochrane.get("hit_count")
    np_ = narrow_pubmed.get("hit_count")
    bp = (broad_pubmed or {}).get("hit_count")

    # 唯一判定入口：judge_gap（与工作台同一标准）；ratio 仅展示
    # ⚠️ 前两个参数须传探针结果 dict（_judge 内做防御性归一，但按契约传 dict）
    gap, ratio = _judge(args.broad or "", narrow_cochrane, narrow_pubmed, bp,
                        narrow_topic=args.narrow, picos=picos)
    label = gap["label"]
    # 补上报告/地形探针消费的展示字段（窄/宽命中数 + ratio）
    gap["narrow"] = {"cochrane": nc, "pubmed": np_}
    if bp is not None:
        gap["broad"] = {"topic": args.broad, "pubmed": bp}
    # 2026-11-18：保留 6 位小数。旧版 round(...,4) 会把 75/9450 存成 0.0079，
    # 渲染层按 1/r 反推得 1/127（真值 1/126）——展示数须与命中数自洽。
    # 未提供父方向探针时 ratio 为 None → 渲染层整行不显示（不留「—」）。
    gap["ratio_narrow_over_broad"] = (round(ratio, 6) if ratio is not None else None)

    sys.stderr.write("[result] %s | ratio=%s(仅展示) | Cochrane(narrow)=%s PubMed(narrow)=%s PubMed(broad)=%s | broad_n=%s\n"
                     % (label, _ratio_human(ratio), nc, np_, bp, gap.get("broad_n")))

    payload = json.dumps(gap, ensure_ascii=False, indent=2)

    if args.merge_into:
        with open(args.merge_into, "r", encoding="utf-8") as f:
            data = json.load(f)
        data["gap"] = gap
        with open(args.merge_into, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        sys.stderr.write("[OK] merged gap into %s\n" % args.merge_into)
    elif args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(payload)
        sys.stderr.write("[OK] wrote gap -> %s\n" % args.out)

    # stdout 始终输出 gap（便于管道 / 复制）
    print(payload)


if __name__ == "__main__":
    main()
