#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""review_board.py — 数据提取差异归因人工裁决表生成器（调试工具）

把一批 A/B/C 差异归因记录渲染成单文件 HTML 裁决表：每条挂原文逐字引文、
表格图/PDF 页、源链接，人工逐条裁决"归因正确/错误/存疑 + 是否作为迭代信号 +
理由"，本地保存（localStorage），支持筛选与导出 JSON/CSV。

这是 P0/P1 验证过的裁决工具通用化版本（P2 加入技能）。纯前端、可逆、不发布。

输入三选一：
  --data-js FILE   现成 JS 数据块（定义 const EVIDENCE/DATA/KEY；见 cases/p0_board_data.js）
  --data-json FILE 结构化 JSON（见下方 schema；推荐程序化生成）
  --csv FILE       差异归因 CSV（列含 id,type,sub,detail,evidence,iterable 等；自动包装）

JSON schema:
{
  "key": "my_review_v1",                  # localStorage key（换批次用不同 key 避免串数据）
  "title": "批次标题",
  "subtitle": "说明（可含 <b> 等 HTML）",
  "evidence": {                            # 可复用的证据块，按 key 引用
    "src_x": {"src": "出处HTML(可含<a>)", "blocks": [
       {"t":"quote","v":"逐字原文"},
       {"t":"table","html":"<table class='orig'>...</table>"},
       {"t":"img","src":"evidence/x.png","cap":"点击放大"},
       {"t":"note","v":"提醒文字"}
    ]}
  },
  "records": [                             # 每条裁决记录
    {"id":"A1","cls":"A","case":"简述","meta":"我方值","source":"原文值",
     "attr":"归因","driver":"依据","iterable":"是/否","ev":["src_x"]}
  ]
}

用法：
  python review_board.py --data-js ../cases/p0_board_data.js --out board.html
  python review_board.py --data-json inputs.json --out board.html --key batch2_v1
  python review_board.py --csv silver_batch/batch_attribution.csv --out board.html

注意：
  - 图片用相对路径（相对输出 HTML 所在目录），生成器会校验存在性并提示。
  - --key 决定浏览器本地裁决存储；同 key = 继承裁决，不同 key = 新批次。
"""
import argparse
import csv
import html as html_mod
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SKILL_ROOT = os.path.dirname(HERE)
TPL = os.path.join(SKILL_ROOT, "references", "review_board_template.html")


def _esc(s):
    return html_mod.escape(str(s or ""), quote=True)


def _wrap_csv(path):
    """把归因 CSV 包成 JSON schema（每条记录一条，证据取 detail/evidence 文本）。"""
    rows = list(csv.DictReader(open(path, encoding="utf-8-sig")))
    if not rows:
        raise ValueError("CSV 无数据行")
    evidence = {}
    records = []
    for i, r in enumerate(rows, 1):
        key = f"row{i}"
        blocks = []
        if r.get("evidence"):
            blocks.append({"t": "quote", "v": r["evidence"]})
        if r.get("detail"):
            blocks.append({"t": "note", "v": r["detail"]})
        if not blocks:
            blocks.append({"t": "note", "v": "（无证据文本）"})
        evidence[key] = {"src": f"归因记录 {i}（来自 {os.path.basename(path)}）", "blocks": blocks}
        cls = (r.get("type") or "A")[:1].upper()
        if cls not in ("A", "B", "C"):
            cls = "A"
        records.append({
            "id": r.get("id") or f"R{i}", "cls": cls,
            "case": r.get("sub") or r.get("case") or "",
            "meta": r.get("meta") or "", "source": r.get("source") or "",
            "attr": r.get("sub") or r.get("attribution") or "",
            "driver": r.get("detail") or "",
            "iterable": r.get("iterable") or "否", "ev": [key],
        })
    return {"key": "board_" + re.sub(r"\W", "_", os.path.basename(path))[:40],
            "title": "差异归因裁决表", "subtitle": f"由 {_esc(os.path.basename(path))} 生成 · 逐条裁决，本地保存",
            "evidence": evidence, "records": records}


def _json_to_js(data, key_override=None):
    """把 JSON schema 转成模板需要的 JS 数据块。"""
    key = key_override or data.get("key") or "review_board_v1"
    ev = data.get("evidence", {})
    recs = data.get("records", [])
    if not recs:
        raise ValueError("JSON 无 records")
    parts = []
    parts.append("const EVIDENCE = " + json.dumps(ev, ensure_ascii=False, indent=2) + ";")
    parts.append("const DATA = " + json.dumps(recs, ensure_ascii=False, indent=2) + ";")
    parts.append("const KEY=" + json.dumps(key, ensure_ascii=False) + ";")
    return "\n".join(parts), len(recs)


def _check_images(js, out_path):
    """校验证据块引用的图片路径存在（相对输出 HTML）。"""
    base = os.path.dirname(os.path.abspath(out_path))
    imgs = re.findall(r'"src"\s*:\s*"(evidence/[^"]+)"', js)
    missing = [i for i in imgs if not os.path.exists(os.path.join(base, i))]
    return imgs, missing


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--data-js", help="现成 JS 数据块（EVIDENCE/DATA/KEY）")
    src.add_argument("--data-json", help="结构化 JSON")
    src.add_argument("--csv", help="差异归因 CSV（自动包装）")
    ap.add_argument("--out", required=True, help="输出 HTML 路径")
    ap.add_argument("--key", help="覆盖 localStorage key（继承裁决用同 key，新批次用新 key）")
    ap.add_argument("--title", help="覆盖标题")
    ap.add_argument("--subtitle", help="覆盖副标题")
    args = ap.parse_args(argv)

    if not os.path.exists(TPL):
        print(f"模板缺失: {TPL}", file=sys.stderr)
        return 2
    tpl = open(TPL, encoding="utf-8").read()

    if args.data_js:
        js = open(args.data_js, encoding="utf-8").read()
        n = len(re.findall(r'\{id:"[ABC]\d"', js)) or len(re.findall(r'"id"\s*:', js))
        title = args.title or "差异归因裁决表"
        subtitle = args.subtitle or "逐条裁决，本地保存，可导出"
    else:
        if args.data_json:
            data = json.load(open(args.data_json, encoding="utf-8"))
        else:
            data = _wrap_csv(args.csv)
        js, n = _json_to_js(data, args.key)
        title = args.title or data.get("title") or "差异归因裁决表"
        subtitle = args.subtitle or data.get("subtitle") or "逐条裁决，本地保存，可导出"

    # --key 覆盖 JS 里的 KEY（示例 JS 批次也需要能改 key）
    if args.key and args.data_js:
        js = re.sub(r"const KEY\s*=\s*['\"][^'\"]*['\"]\s*;",
                    "const KEY=" + json.dumps(args.key) + ";", js)

    out = tpl.replace("/*__BOARD_DATA_JS__*/", js)
    out = out.replace("__BOARD_TITLE__", _esc(title))
    out = out.replace("__BOARD_SUBTITLE__", subtitle)  # 允许 HTML

    # 图片路径校验（只提示，不阻断——图可能在别处）
    imgs, missing = _check_images(js, args.out)
    os.makedirs(os.path.dirname(os.path.abspath(args.out)) or ".", exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        f.write(out)
    print(f"[review_board] 生成 {args.out}（{n} 条记录，{len(out)} 字节）")
    if imgs:
        print(f"[review_board] 图片引用 {len(imgs)} 处" +
              (f"，缺失 {len(missing)}: {missing}" if missing else "，全部存在"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
