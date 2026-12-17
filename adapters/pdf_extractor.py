# -*- coding: utf-8 -*-
"""pdf_extractor — PDF 数据抓取（文本层 + 有框/无框表格 + 叙述句 + 扫描页 OCR + 一致性校验）。

设计 spec：contracts/pdf_extraction/v0.1.0/SPEC.md（原 P1 范围；v0.6 起扫描件经 OCR 补叙述通道）。
v0.4 (2026-09-14)：基于 78 篇真实 PDF 实证改进。
  - 新增 T_FOREST_TABLE 模板（森林图/效应量汇总表）
  - 新增 T_META_TABLE 模板（meta 分析纳入研究特征表）
  - 新增 T_POOLED_EFFECT 叙述模板（pooled/overall 句式）
  - 新增 T_SUBGROUP_EFFECT 叙述模板（subgroup 句式）
  - 修复 _rebuild_borderless_table 伪表过滤（min_cols 2→3，数值行占比过滤）
  - 列间距阈值 20pt→12pt
v0.4.1：T_META_TABLE 质量硬化（过滤参考文献/编号引用/期刊缩写）。
v0.5 (2026-12-08)：分列结构模板 + 伪表过滤（本地 PDF 缓存 10 篇抽样实证）。
  - 新增 T_SPLIT_CI：估计值列 + 独立 95%CI 列；多组并列固定取最左组（可审计，
    不按配对数选组）；度量无法判定时记 HR/OR/RR + measure_inferred。
  - 新增 T_DICHOT_SPLIT：events/n 分列四格表，强制表头线索 + 整数 + events<=n + n>=10。
  - 新增 _is_junk_table：参考文献/双栏正文伪表过滤，tier_report.junk_tables 留痕；
    研究特征表与含数据信号的表强制放行。
v0.6 (2026-12-08)：跨来源互证 + 分级放行 + 连续结局分列表 + 扫描页 OCR。
  - 表格四格重算 OR/CI 与正文叙述（或外部 reported_summary）三数指纹互证 → verified；
    被印证的正文行仅作证据从 rows 去重，避免同一效应重复合并。
  - 分级放行：表头臂名明确的四格表、表头度量明确的效应量表 → verified；
    positional 列序猜测、measure_inferred、行内 mean±SD 配对仍 needs_review。
  - 叙述正则跨行修复（'odds\\nratio' 等标签允许跨行空白）；新增 T_CONT_COLUMNS
    （n/mean/SD 分列，实验臂/对照臂按表头关键词定位，无臂名不猜测）。
  - 扫描页 OCR：RapidOCR 只补叙述通道，不重建表格；T_META_TABLE 移入
    study_characteristics 独立通道，不再作为 failed 数据行。

流水线（对齐 2026-08-31 设计讨论）：
  ① 版面解析：PyMuPDF 检测文本层，pdfplumber 提取有框表格（vertical_strategy=lines，
     等效 Camelot lattice，不引入新依赖；Camelot 留作后续可选增强）。
  ② 双通道抽取：
     - 表格模板：T_DICHOT（2x2 四格表：events/n × 实验组/对照组）、T_CONTINUOUS
       (n/mean/SD × 两臂)。输出原始计数（ai/bi/ci/di）——供 ③ 勾稽重算。
     - 正文叙述模板：正则候选片段抽取（零幻觉），命中片段带页码锚点。
       P1 覆盖：四格计数 n/N (%)、风险比/均差 + 95%CI。连续结局叙述默认 needs_review。
  ③ 一致性校验（纯代码、零幻觉，正确率的最大杠杆）：
     - 四格表重算 OR/RR 与报告值比对；events ≤ n；跨来源（表格 vs 正文）互证。
     - te/sete 与 95%CI 互推（Woolf / CI 宽度）。
  ④ 置信路由：verified（勾稽全过 + 表头臂名明确/数值互证/同表双源/表头度量明确）
     → 可进 Block B（仍建议抽检）；needs_review（校验不过、来源单一、臂向靠列序猜测、
     度量推断、连续结局叙述）→ 人工审核（附页码锚点）；failed → 人工补录。
  ⑤ 输出直接对接 fullflow A4 闸：rows 形如 b1 可消费的 study 字典 + 审核元数据
     （confidence/checks/anchors）。人工审核通过后走 extraction_guard stamp --confirm。

已知限制（v0.6）：
  - 扫描页 OCR 只补叙述通道，不从 OCR 文本重建表格（列错位风险）；缺 rapidocr 时降级为 scanned；
  - 表头模板基于关键词打分匹配，异形表头需人工在审核台指定列映射；无臂名的分列表不按列序猜测；
  - 行内 mean±SD 配对的连续结局仍 needs_review；跨页表头不继承（无实证支撑，误配风险高于收益）。
"""

import os
import re
import math
import json


def _norm_path(p):
    """路径规范化：把 Git Bash 的 /c/... 转 Windows 风格，并解析为绝对路径。"""
    if p is None:
        return p
    # Git Bash 传 /c/foo 时，先转 C:/foo（normpath 在 Windows 上会误拼）
    if re.match(r"^/[a-zA-Z]/", p):
        p = p[1].upper() + ":" + p[2:]
    p = os.path.normpath(p)
    if not os.path.isabs(p):
        p = os.path.abspath(p)
    return p

# ---------------------------------------------------------------------------
# ① 版面解析
# ---------------------------------------------------------------------------

# ===========================================================================
# ⓪ 文本修复层 + 强制类型甄别（v0.3，回流 2026-09-09 15 篇 PDF 实证规律）
# ===========================================================================
#
# 实证来源：Desktop\pdf 15 篇（3 original / 3 review / 9 guideline）逐篇试错→汇聚：
#   R1 综述/指南未被挡在抽取之前 → KDIGO/ESC 各被抽出 85–104 行垃圾 needs_review，
#      是「抽取成功率低」观感的最大来源 → extract() 强制先甄别再抽取。
#   R2 连字编码损坏静默杀死短语正则（TZD 篇 0 行根因）："ti"→"L"/"7"/"8"
#      （ratio→raLo、national→naLonal）→ parse 前套修复层。
#   R3 甄别靠「声明类型 + 自指语境」，全文裸关键词禁用（综述引用他人 RCT/meta
#      会双向误判）：独立成行 article-type 标签 > 声明短语 > 自指信号。
#   R4 疗效事件数常在叙述句而非表格（FIGARO Table 2 是安全性表）→ occurred-in 模板。
#   R5 观察性 Cox 只有 aHR+CI → aHR 通道 + 比较对象上下文标签。

def _repair_text(s):
    """连字编码修复：把损坏 PDF 的 ToUnicode 缺陷映射还原。

    实证（TZD-痴呆 medRxiv 篇）：
      'ti' 连字 → 'L'（小写词内孤立大写 L）：national→naLonal、ratio→raLo；
      'ti' 连字 → '7'/'8'（小写词内孤立数字）：patients→pa7ents、Abbreviations→Abbrevia8ons。
    仅在小写字母**之间**替换，不碰真实词（'Lewis'、页码、数字统计均不受影响）。
    """
    if not s:
        return s
    s = re.sub(r"(?<=[a-z])L(?=[a-z])", "ti", s)
    s = re.sub(r"(?<=[a-z])[78](?=[a-z])", "ti", s)
    return s


def _drop_edge_text_lines(text, edge_lines, top):
    """按「边缘 words 行」删除 get_text() 中对应的页眉/页脚行。

    PyMuPDF words 把一整条页眉拼成一行（如 "Wang et al. 10.3389/fnut..."），
    而 get_text() 把它拆成多行。因此用词集重叠判定：对文本开头（top=True）
    或结尾（top=False）最多 8 行，若该行词集几乎全部（≥80%）属于某个边缘 words
    行的词集，则判为页眉/页脚行并删除。只看边缘 8 行，不碰正文中段。
    """
    if not text or not edge_lines:
        return text
    lines = text.split("\n")
    _words = lambda s: set(w for w in re.findall(r"[A-Za-z0-9./@-]+", s.lower())
                           if len(w) >= 2)
    edge_sets = [_words(ln) for ln in edge_lines]
    edge_sets = [s for s in edge_sets if s]
    if not edge_sets:
        return text
    idxs = list(range(min(8, len(lines)))) if top else list(range(max(0, len(lines) - 8), len(lines)))
    drop = set()
    for i in idxs:
        raw = lines[i].strip()
        ws = _words(raw)
        # 纯数字行（页码如 02 / 2254）：位于已判定的页眉页脚块内（前/后8行）即删。
        # edge_lines 非空已证明该页确有跨页重复的页眉/页脚，短数字行是其中页码。
        if not ws and re.fullmatch(r"\d{1,5}", raw):
            drop.add(i)
            continue
        if not ws:
            continue
        for es in edge_sets:
            inter = len(ws & es)
            if not inter:
                continue
            # 长标志词（frontiersin.org / frontiers / nutrition / copyright 等）单行即可判定
            _long_hit = any(len(w) >= 8 for w in (ws & es))
            if inter / len(ws) >= 0.8 and (_long_hit or inter / len(es) >= 0.6):
                drop.add(i)
                break
    if not drop:
        return text
    return "\n".join(ln for i, ln in enumerate(lines) if i not in drop)


# ---- 类型甄别信号（对齐 workspace classify_pdf.py v2 实证规则）----
# 独立成行的 article-type 标签（期刊把 "Review" / "Article" 单独成行印在刊名下方，
# 如 enm-2026-3080 的 "Review\nArticle"；标题里的 "Guidelines" 等词不算）
_STANDALONE_TYPE = [
    (r"(?m)^\s*(systematic\s+)?review\s*$", "review"),
    (r"(?m)^\s*meta[- ]?analysis\s*$", "review"),
    (r"(?m)^\s*guideline\s*$", "guideline"),
    (r"(?m)^\s*consensus\s+statement\s*$", "guideline"),
    (r"(?m)^\s*(study|trial)\s+protocol\s*$", "protocol"),
    (r"(?m)^\s*protocol\s*$", "protocol"),
    (r"(?m)^\s*original\s+(article|research)\s*$", "original"),
    (r"(?m)^\s*research\s+article\s*$", "original"),
]
# 声明短语（head 区：前 ~3500 字符）
_DECLARED_TYPE = [
    (r"review article|literature review|systematic review|meta[- ]?analysis|"
     r"umbrella review|scoping review|narrative review", "review"),
    (r"clinical practice guideline|practice guideline|"
     r"consensus (statement|conference|report)|position statement|"
     r"presidential advisory|expert (consensus|panel)|focus on \w+ (guidelines|guidance)",
     "guideline"),
    (r"study protocol|trial protocol|protocol (for a|of the|paper)|"
     r"protocol article|BMJ Open.*protocol", "protocol"),
    (r"original article|original research|research article|target trial emulation|"
     r"randomized(,? double[- ]blind)?[, ]*(controlled )?trial\b", "original"),
]
# 自指信号（全文：论文「本身就是」该类型的强证据，非引用）
_REVIEW_SELF = [
    r"our (systematic )?review", r"this (systematic |narrative )?review",
    r"in this review", r"we (systematically )?(searched|reviewed|screened)",
    r"prisma", r"we included \d+ (studies|trials|articles)",
    r"prospectively registered", r"(studies|trials) (were )?(included|eligible)",
    r"search strategy", r"(medline|pubmed|embase)[^.]{0,60}(searched|queried)",
]
_GUIDELINE_SELF = [
    r"we recommend", r"the (task force|panel|committee|writing group|work group) recommend",
    r"these (guidelines|recommendations)", r"we suggest",
    r"class (i{1,3}|iv)\b.{0,40}level of evidence",
    r"level of evidence|grade of recommendation",
    r"recommendations? (for|are|were|on)\b",
]
_ORIG_SELF = [
    r"we (enrolled|randomly assigned|prospectively (enrolled|assigned)|conducted)",
    r"we (designed|performed|carried out) (a|an|this) (study|trial|analysis)",
    r"patients? (were )?randomly assigned", r"inclusion criteria",
    r"baseline characteristics", r"we analyzed", r"intention[- ]to[- ]treat",
    r"primary (outcome|endpoint) (was|were)",
]

_REVIEW_HEAD = [r"\breview\b", r"systematic review", r"meta[- ]?analysis",
                r"\bsummary\b", r"advances? in", r"progress in", r"update on"]
_GUIDELINE_HEAD = [r"\bguideline", r"recommendation", r"consensus", r"advisory"]
_ORIG_HEAD = [r"effect of", r"efficacy (and safety )?of", r"association of",
              r"trial\b", r"original (article|research)", r"target trial"]


def classify_pdf(pdf_path, head_chars=3500):
    """强制类型甄别：review（综述）/ guideline（指南·共识·声明）/ original（原创）。

    规律 R3：独立成行标签(权重 100) > 声明短语(head, 4/命中) > 标题词(head, 2) >
    自指信号(全文, 2/命中，封顶 6)。全文裸关键词不参与（R3 双向误判实证）。
    返回 {type, confidence, declared, signals, n_pages}。
    """
    import fitz
    pdf_path = _norm_path(pdf_path)
    try:
        with fitz.open(pdf_path) as doc:
            n_pages = len(doc)
            text = "\n".join(doc[i].get_text() or "" for i in range(min(3, n_pages)))
            if n_pages > 3:  # 自指信号扫描扩展到全文（限制页数防超大指南拖慢）
                text += "\n" + "\n".join(
                    doc[i].get_text() or "" for i in range(3, min(n_pages, 40)))
    except Exception as e:  # noqa: BLE001
        return {"type": "unknown", "confidence": 0.0, "declared": "",
                "signals": [f"open-fail: {e}"], "n_pages": 0}
    text = _repair_text(text)
    head = text[:head_chars]
    head_low, text_low = head.lower(), text.lower()
    signals, declared = [], ""

    # 1) 独立成行 article-type 标签（最强，实证 enm 'Review\nArticle'）
    for pat, t in _STANDALONE_TYPE:
        if re.search(pat, head_low):
            declared = t
            signals.append("standalone-label: " + pat)
            break
    # 2) 声明短语
    if not declared:
        for pat, t in _DECLARED_TYPE:
            if re.search(pat, head_low):
                declared = t
                signals.append("declared: " + pat[:40])
                break
    # 3) 计分
    def _hits(pats, s):
        return sum(1 for p in pats if re.search(p, s))

    s_rev = _hits(_REVIEW_HEAD, head_low) * 2 + min(_hits(_REVIEW_SELF, text_low), 3) * 2
    s_gdl = _hits(_GUIDELINE_HEAD, head_low) * 2 + min(_hits(_GUIDELINE_SELF, text_low), 3) * 2
    s_org = _hits(_ORIG_HEAD, head_low) * 2 + min(_hits(_ORIG_SELF, text_low), 3) * 2
    # protocol（研究方案）：标题/头区 protocol 强短语 + 自指（will be recruited 等）
    s_prt = 0
    if re.search(r"study protocol|trial protocol|protocol (for a|of the)|"
                 r"this protocol|will be (recruited|enrolled|randomised|randomized|"
                 r"reported|estimated|compared|analysed|analyzed)|"
                 r"ethics (approval|and dissemination)", text_low):
        s_prt = 4 if re.search(r"protocol", head_low) else 2
    if declared == "review":
        s_rev += 100
    elif declared == "guideline":
        s_gdl += 100
    elif declared == "protocol":
        s_prt += 100
    elif declared == "original":
        s_org += 100
    total = s_rev + s_gdl + s_org + s_prt
    if total == 0:
        return {"type": "unknown", "confidence": 0.0, "declared": "",
                "signals": ["no-signal"], "n_pages": n_pages}
    scores = {"review": s_rev, "guideline": s_gdl, "original": s_org, "protocol": s_prt}
    best = max(scores, key=scores.get)
    conf = round(scores[best] / total, 2)
    return {"type": best, "confidence": conf, "declared": declared,
            "signals": signals[:6], "n_pages": n_pages}


_OCR_ENGINE = None


def _get_ocr_engine():
    """惰性初始化 RapidOCR（模型加载较重，仅扫描页触发，全局单例）。"""
    global _OCR_ENGINE
    if _OCR_ENGINE is None:
        from rapidocr_onnxruntime import RapidOCR
        _OCR_ENGINE = RapidOCR()
    return _OCR_ENGINE


def _ocr_page(pdf_path, page_idx, dpi=200, min_score=0.5):
    """扫描页 OCR：PyMuPDF 渲染 → RapidOCR 识别，只取图上真实文字，零幻觉。

    返回按阅读顺序拼接的文本；失败/缺依赖返回 None（调用方保留 scanned 标记）。
    OCR 只补叙述通道（HR/OR/CI、事件计数句式），不重建表格结构——
    表格版式从 OCR 文本反推会引入列错位风险，故不产出表格行。
    """
    try:
        import fitz
        engine = _get_ocr_engine()
        import io
        import numpy as np
        from PIL import Image
        with fitz.open(pdf_path) as doc:
            if page_idx >= len(doc):
                return None
            pix = doc[page_idx].get_pixmap(dpi=dpi)
            png = pix.tobytes("png")
        # RapidOCR 接受 numpy BGR，不接受 PNG bytes（实测 bytes 输入恒返回 None）
        rgb = Image.open(io.BytesIO(png)).convert("RGB")
        arr = np.array(rgb)[:, :, ::-1]
        result, _ = engine(arr)
        if not result:
            return None
        lines = []
        for item in result:
            if isinstance(item, (list, tuple)) and len(item) >= 2:
                # RapidOCR 的置信度是字符串（如 '0.8734'），须显式转 float
                try:
                    score = float(item[2]) if len(item) >= 3 else 1.0
                except (TypeError, ValueError):
                    score = 0.0
                if score >= min_score and str(item[1]).strip():
                    lines.append(str(item[1]).strip())
        return "\n".join(lines) if lines else None
    except Exception:
        return None


def parse_pdf(pdf_path, ocr=True, max_pages=40, max_ocr_pages=12):
    """解析文本型 PDF，按「通用 → 专用」多级降级提取表格。

    2026-12-12（用户反馈「A4 抽取等待也很长」）：原实现对**每一页**都跑
    pdfplumber.extract_text + 表格检测（纯 Python，慢），且页数无上限、
    扫描页逐页 OCR（每页数秒）。医学论文正文通常 8–15 页，故加两道闸：
      - max_pages=40：只解析前 40 页（覆盖正文+多数附录），其余跳过并标注；
      - max_ocr_pages=12：单篇最多 OCR 12 页（关键数据几乎都在前 12 页）。
    两值可按需上调；跳过页码记入返回值的 truncated_pages 供审计。

    返回 {pages: [{page, kind, text, table_tiers, tables}], n_pages}。
    每页 table_tiers 为按优先级排列的层级结果：
      T1 pdfplumber-lines   有框表（通用，最稳）；
      T2 pymupdf-word-rebuild  PyMuPDF word 坐标重建（无边框表专用精细抓取）。
    首个非空层即该页数据源（tables 字段 = 该层表格，向后兼容）；
    全部层为空 → 普通正文页（table_tiers=[]）。
    扫描页（无文本层）标记 kind="scanned"（P1 不支持 OCR，如实上报）。
    已评估不采用的中间层：pdfplumber text 对齐策略与 PyMuPDF find_tables
    （后者默认 lines 对无框表 0 检出；前者把正文撕成伪表）。
    """
    import fitz
    import pdfplumber

    pdf_path = _norm_path(pdf_path)
    pages = []
    with fitz.open(pdf_path) as doc:
        n_pages = len(doc)
        # 规律 R2：连字编码损坏会静默杀死所有短语正则 → 解析时统一修复
        texts = [_repair_text(p.get_text() or "") for p in doc]
        # 2026-12-12（用户裁定「页眉页脚不会有任何有用信息，抽取时直接跳过」）：
        # 用坐标识别页顶/页底边缘行；跨页重复出现（≥2 页）的即 running header/footer，
        # 从每页文本中剔除，让所有下游（表格重建 / coarse / 主抽取）都不再看到它。
        # 双确认（边缘几何 + 跨页重复）保证只删真页眉页脚，不误伤正文（如首页大标题、
        # 单页出现的段落——它们不会在 ≥2 页同一边缘重复）。
        try:
            from collections import Counter as _Counter
            _top_counter, _bot_counter = _Counter(), _Counter()
            _edges_by_page = []  # [(top_lines, bot_lines), ...]
            for _p in doc:
                _H = _p.rect.height
                _top_rows, _bot_rows = {}, {}
                for _w in _p.get_text("words"):
                    _y0 = _w[1]
                    if _y0 <= 45:
                        _rows, _key = _top_rows, round(_y0 / 4) * 4
                    elif _y0 >= _H - 55:
                        _rows, _key = _bot_rows, round(_y0 / 4) * 4
                    else:
                        continue  # 正文区，忽略
                    _rows.setdefault(_key, []).append(_w)
                def _lines_of(_rows):
                    _out = []
                    for _key in sorted(_rows):
                        _ws = sorted(_rows[_key], key=lambda x: x[0])
                        _line = _repair_text(" ".join(x[4] for x in _ws)).strip()
                        if len(_line) >= 4:
                            # 页码逐页不同 → 数字抹平，便于跨页聚合
                            _n = re.sub(r"\s+", " ", re.sub(r"\d+", "#", _line)).strip().lower()
                            _out.append((_line, _n))
                    return _out
                _top, _bot = _lines_of(_top_rows), _lines_of(_bot_rows)
                for _ln, _n in _top:
                    _top_counter[_n] += 1
                for _ln, _n in _bot:
                    _bot_counter[_n] += 1
                _edges_by_page.append((_top, _bot))
            _rep_top = {k for k, v in _top_counter.items() if v >= 2}
            _rep_bot = {k for k, v in _bot_counter.items() if v >= 2}
            for _i, (_top, _bot) in enumerate(_edges_by_page):
                if _i >= len(texts):
                    break
                _t = texts[_i]
                _drop_top = [_ln for _ln, _n in _top if _n in _rep_top]
                _drop_bot = [_ln for _ln, _n in _bot if _n in _rep_bot]
                _drop_all = _drop_top + _drop_bot
                if _drop_all:
                    # words 的 top/bot 与 get_text 的前/后行序不一定一致
                    # （如 Frontiers 把页脚排在文本流开头），故两端都尝试删除
                    _t = _drop_edge_text_lines(_t, _drop_all, top=True)
                    _t = _drop_edge_text_lines(_t, _drop_all, top=False)
                texts[_i] = _t
        except Exception:
            pass  # 页眉页脚剔除失败不影响主解析

    with pdfplumber.open(pdf_path) as pdf:
        _np = len(pdf.pages)
        _end = min(_np, int(max_pages or _np))
        _ocr_used = 0
        for i, page in enumerate(pdf.pages[:_end]):
            text = texts[i] if i < len(texts) else page.extract_text() or ""
            if not text.strip():
                _can_ocr = ocr and _ocr_used < int(max_ocr_pages or 0)
                if _can_ocr:
                    _ocr_used += 1
                ocr_text = _ocr_page(pdf_path, i) if _can_ocr else None
                if ocr_text:
                    pages.append({"page": i + 1, "kind": "ocr",
                                  "text": _repair_text(ocr_text),
                                  "table_tiers": [], "tables": [], "ocr": True})
                else:
                    pages.append({"page": i + 1, "kind": "scanned", "text": "",
                                  "table_tiers": [], "tables": []})
                continue
            table_tiers = []
            # T1：有框表（lines 策略，通用）——一页多表都会返回
            t1 = []
            try:
                t1 = page.extract_tables({
                    "vertical_strategy": "lines", "horizontal_strategy": "lines",
                    "snap_tolerance": 3, "intersection_tolerance": 3,
                }) or []
            except Exception:
                t1 = []
            t1 = [t for t in t1 if t and len(t) >= 2 and len(t[0]) >= 2]
            if t1:
                table_tiers.append({"tier": 1, "method": "pdfplumber-lines",
                                    "tables": t1})
            # T2：无边框表（PyMuPDF word 坐标按列/行聚类重建，专用精细）
            if not table_tiers:
                rebuilt = _rebuild_borderless_table(pdf_path, i)
                if rebuilt:
                    table_tiers.append({"tier": 2, "method": "pymupdf-word-rebuild",
                                        "tables": [rebuilt]})
            tables = table_tiers[0]["tables"] if table_tiers else []
            pages.append({"page": i + 1, "kind": "table" if tables else "text",
                          "text": text, "table_tiers": table_tiers,
                          "tables": tables})
    _trunc = max(0, _np - _end)
    return {"pages": pages, "n_pages": n_pages,
            "parsed_pages": _end, "truncated_pages": _trunc,
            "ocr_pages_used": _ocr_used}


def _rebuild_borderless_table(pdf_path, page_idx, min_rows=3, min_cols=3):
    """无边框表重建：基于 PyMuPDF 字符级 bbox，按 x0 聚类列、y0 聚类行。

    触发前提（由调用方保证）：该页 lines 策略未检出表格。此处再筛：
    页内存在一行含 ≥2 个数值/± 单元格且整体呈多列对齐 → 视为无边框表。
    返回 list[list[str]]（已对齐），或 None。

    v0.4 改进（2026-09-14，基于 78 篇 PDF 实证）：
      - min_cols 从 2 提至 3：2 列重建 99% 是正文分栏（2 列布局的期刊正文），
        真实数据表几乎都 ≥ 3 列（标签 + ≥ 2 数据列）
      - 列间距阈值从 20pt 降到 12pt：避免 5 列表被压成 2 列
      - 增加数值行占比过滤：数值行 < 50% 视为正文段落，不产出伪表
      - 增加行数下限：数值行 < 3 不产出（避免把零星数字当表）
    """
    import fitz
    _path = _norm_path(pdf_path)
    try:
        with fitz.open(_path) as doc:
            if page_idx >= len(doc):
                return None
            pg = doc[page_idx]
            words = pg.get_text("words")  # (x0,y0,x1,y1,text,block,line,word)
    except Exception:
        return None
    if len(words) < min_rows * min_cols:
        return None

    # 按 block 号（word[5]）聚类；标题锚 = 以 'Table N' 开头的短 block
    # （正文里的 '(Table 1)' 引用不是 block 开头，不会误命中）
    from collections import defaultdict
    by_block = defaultdict(list)
    for w in words:
        by_block[w[5]].append(w)
    title_y = None
    for bno, bwords in sorted(by_block.items()):
        btext = " ".join(w[4] for w in bwords).strip()
        if len(bwords) <= 15 and re.match(r"Table\s+\d+", btext):
            title_y = min(w[1] for w in bwords)
            break
    if title_y is None:
        # 无标题锚：回退到数值词最密的 block 顶部
        best, best_n = None, 0
        for bno, bwords in by_block.items():
            n = sum(1 for w in bwords if re.search(r"\d", w[4]) or "±" in w[4])
            if n > best_n:
                best, best_n = min(w[1] for w in bwords), n
        if best_n < 3:
            return None
        title_y = best
    words = [w for w in words if w[1] >= title_y - 2]

    # 行聚类：按 y0 排序、相邻差 <6pt 归同行；行内保留全部词（标签+数据），
    # 仅过滤整行数字词 < min_cols 的行（纯文本段落 / 脚注）
    ws_sorted = sorted(words, key=lambda w: (w[1], w[0]))
    row_groups = []
    for w in ws_sorted:
        if row_groups and w[1] - row_groups[-1][0] < 6:
            row_groups[-1][1].append(w)
        else:
            row_groups.append([w[1], [w]])
    data_rows = []
    for ybase, ws in row_groups:
        nums = [w for w in ws if re.search(r"\d", w[4])]
        if len(nums) >= min_cols:
            data_rows.append((ybase, sorted(ws, key=lambda x: x[0])))
    if len(data_rows) < min_rows:
        return None

    # v0.4：数值行占比过滤 — 数值行 < 50% 视为正文段落
    total_rows = len(row_groups)
    if total_rows > 0 and len(data_rows) / total_rows < 0.5:
        return None

    # 列聚类：收集所有 x0 中位数，按间隔 > 列阈值切分
    xcenters = sorted(set(round((w[0] + w[2]) / 2) for _, ws in data_rows for w in ws))
    if not xcenters:
        return None
    cols, cur = [], [xcenters[0]]
    for x in xcenters[1:]:
        if x - cur[-1] > 12:  # v0.4：列间距阈值从 20pt 降到 12pt
            cols.append(cur)
            cur = [x]
        else:
            cur.append(x)
    cols.append(cur)
    if len(cols) < min_cols:
        return None
    col_centers = [sum(c) / len(c) for c in cols]

    # 组装：每行按列中心归类词，合并同列词文本
    table = []
    for _, ws in data_rows:
        row = [""] * len(col_centers)
        for w in ws:
            cx = (w[0] + w[2]) / 2
            ci = min(range(len(col_centers)), key=lambda i: abs(col_centers[i] - cx))
            row[ci] = (row[ci] + " " + w[4]).strip() if row[ci] else w[4]
        table.append(row)
    if not table:
        return None
    # 对齐列数（短行补空）
    ncol = max(len(r) for r in table)
    table = [r + [""] * (ncol - len(r)) for r in table]
    # 首列作标签列补一行表头占位（模板靠标签识别，无需真表头）
    return table


# ---------------------------------------------------------------------------
# ②A 表格模板
# ---------------------------------------------------------------------------

def _norm(s):
    return re.sub(r"\s+", " ", _repair_text(str(s or ""))).strip().lower()


def _num(cell):
    """单元格 → float（容忍 '12', '12.0', '1,234', '12 (34%)' 里的首个数）。"""
    if cell is None:
        return None
    m = re.search(r"-?\d[\d,]*\.?\d*", str(cell).replace(",", ""))
    return float(m.group()) if m else None


def _frac(cell):
    """单元格 → (events, total)：匹配 '12/34'、'12 / 34 (35.3%)'。

    2026-12-15 收紧（89 篇样本审计暴露，PMC10125930 Table 1 实测）：
    - 旧实现 `re.search(r"(\\d+)\\s*/\\s*(\\d+)")` 无锚定，会把
      ``1707/64.7 ± 12.5``（N/mean ± SD）截成 ``(1707, 64)`` → **误造四格**。
    - 新规则：`/` 前必须是整数（前接词边界），`/` 后必须是完整整数（后可接
      `(pct)` 或单位尾巴），**不得接小数/±/mean/sd**；且 events ≤ total。
    """
    s = str(cell or "").strip()
    if re.search(r"±|mean|std|sd\b", s, re.I):
        return None
    # 形态 A：`35/1430` 或 `35/1430 (2.45%)`
    # 形态 B：`2.45 (35/1430)` —— JATS 表常用的 `%（n/N）` 写法（PMC7299433 Table 4）。
    m = re.match(r"^\s*(\d[\d,]*)\s*/\s*(\d[\d,]*)\s*(?:[\(（].*)?$", s)
    if not m:
        m = re.match(r"^\s*\d+(?:\.\d+)?\s*%?\s*[\(（]\s*(\d[\d,]*)\s*/\s*(\d[\d,]*)\s*"
                     r"(?:[\(（].*)?[\)）]\s*$", s)
    if not m:
        return None
    a = int(m.group(1).replace(",", ""))
    b = int(m.group(2).replace(",", ""))
    if a > b or b <= 0:
        return None
    return (a, b)


_DICHOT_ARM_HINTS = ("experimental", "treatment", "intervention", "test",
                     "实验", "治疗", "干预", "试验组", "处理")
_CONTROL_HINTS = ("control", "placebo", "standard", "对照", "安慰剂", "常规")
# P1 修复（2026-12-14，P0 实证 A1/A2）：多结局列信号。
# 当两个 n/N 列其实是「同一分组的不同结局/部位」（如淋巴结病变 vs 肺病变、
# LN vs Lung）时，positional 兜底会把结局列误当实验组/对照组，产出「自己比自己」
# 的荒谬四格（Non-vaccinated 17/17 vs 16/17）。此类表必须拒绝 positional 映射。
_OUTCOME_COL_HINTS = ("lesion", "ln", "lung", "site", "organ", "tissue",
                      "culture", "positive", "incidence", "endpoint", "outcome",
                      "病变", "病灶", "部位", "器官", "阳性", "感染", "结局", "淋巴结")


def _looks_like_multi_endpoint(header_rows, frac_cols):
    """判定这些 n/N 列是否为「多结局列」而非「两臂列」。

    触发条件（保守，宁可少拦）：
      - 表头文本中命中 ≥2 个不同的结局信号词；且
      - 表头不含任何臂/对照关键词（有臂关键词时走 keyword 分支，不归本判据）。
    header_rows: 全部表头行（含合并表头的子行），用于覆盖两行表头。
    """
    text = _norm(" ".join(str(c or "") for row in header_rows for c in row))
    if any(k in text for k in _DICHOT_ARM_HINTS) or any(k in text for k in _CONTROL_HINTS):
        return False
    hits = {k for k in _OUTCOME_COL_HINTS if re.search(r"\b" + re.escape(k) + r"\b", text)}
    # CJK 词无词边界，补一次子串命中
    if not hits:
        hits = {k for k in _OUTCOME_COL_HINTS if k in text}
    return len(hits) >= 2


def _arm_columns(header, body, header_rows=None):
    """在表列里定位（实验列, 对照列）与计数列。返回 dict 或 None。

    策略：优先找 'n/N' 型计数列（_frac 可解析且数据行过半可解析）；若无，找事件数+n 列。
    两臂列按表头关键词打分；打分失败但恰两数据列时按左=实验、右=对照约定（并在
    checks 里提示人工确认臂方向——方向错误是四格表最致命错误）。

    P1 修复（2026-12-14）：positional 兜底前加多结局列判别——若两列是不同结局/
    部位（LN vs Lung）而非两臂，拒绝映射，避免产出「自身对照」荒谬四格。
    """
    n_cols = max((len(r) for r in [header] + body), default=0)
    frac_cols, ev_cols = [], []
    for c in range(n_cols):
        col = [r[c] if c < len(r) else None for r in body]
        vals = [v for v in col if v not in (None, "")]
        if not vals:
            continue
        if sum(1 for v in vals if _frac(v)) >= max(1, len(vals) // 2):
            frac_cols.append(c)
        elif sum(1 for v in vals if _num(v) is not None) >= max(1, len(vals) // 2):
            ev_cols.append(c)

    # 表头臂打分
    exp_col = ctrl_col = None
    for c in range(n_cols):
        h = _norm(header[c] if c < len(header) else "")
        if any(k in h for k in _DICHOT_ARM_HINTS):
            exp_col = exp_col if exp_col is not None else c
        elif any(k in h for k in _CONTROL_HINTS):
            ctrl_col = ctrl_col if ctrl_col is not None else c

    if frac_cols:
        if exp_col is not None and ctrl_col is not None:
            return {"exp": exp_col, "ctrl": ctrl_col, "style": "frac",
                    "colmap": "keyword"}
        # 恰两个 n/N 计数列：按列序（P1 修复：排除多结局列误判）
        if len(frac_cols) >= 2:
            if _looks_like_multi_endpoint(header_rows or [header], frac_cols):
                return {"exp": frac_cols[0], "ctrl": frac_cols[1], "style": "frac",
                        "colmap": "rejected_multi_endpoint"}
            return {"exp": frac_cols[0], "ctrl": frac_cols[1], "style": "frac",
                    "colmap": "positional"}
        return None
    return None


def _frac_pct(cell):
    """同 `_frac`，另返回单元格内报告的百分比（无则 None）用于互证。

    两种写法（2026-12-15，PMC7299433 / PMC12670925 实测）：
      A. ``43/65 (66.1%)`` / ``43/65 (66.1)``
      B. ``2.45 (35/1430)`` / ``20/131 (15·3)``（pct 在前，中间点 ``·`` 作小数点）
    """
    ab = _frac(cell)
    if not ab:
        return None
    s = str(cell or "").strip()
    pct = None
    m = re.match(r"^\s*(\d+(?:[.·]\d+)?)\s*%?\s*[\(（]", s)      # 形态 B：pct 在分数前
    if m:
        pct = float(m.group(1).replace("·", "."))
    else:
        m = re.search(r"[\(（]\s*(\d+(?:[.·]\d+)?)\s*%?\s*[\)）]", s)  # 形态 A：pct 在括号内
        if m:
            pct = float(m.group(1).replace("·", "."))
    return ab[0], ab[1], pct


def _pct_matches(a, b, pct, tol=1.0):
    """互证：|a/b*100 − 报告 pct| ≤ 1.0。pct 为 None → None（无法验）。"""
    if pct is None or not b:
        return None
    return abs(a / b * 100.0 - pct) <= tol


# ============================================================================
# D 项（2026-12-15 用户裁定）：pct 反推分母 + 正文样本量佐证
# ----------------------------------------------------------------------------
# 背景：D1「pct 无表头 n」与 D2「单臂候选」此前一律拒绝/隔离。用户裁定改为
#   主动反推，并给出优先级：**正文 n > 反推值**（正文明示的入组/分析样本量
#   优先；反推值仅在正文无 n 或与正文一致时启用）。跨研究综述汇总表跳过。
# 原理：报告 pct 保留 d 位小数 → 真值 a/n*100 ∈ [p-δ, p+δ), δ=0.5*10**(-d)
#       → n ∈ (a*100/(p+δ), a*100/(p-δ)]，取整数且 n>=a、n<=200000。
#   单行常唯一或 2-3 候选；多 n(pct) 行取交集可锁定同一分母。
# ============================================================================
def _infer_denominator(a, pct, max_n=200000):
    """由 a(pct) 枚举所有合法分母 n。pct<=0（如 0%）返回 []（不可反推）。"""
    if a is None or pct is None:
        return []
    pct = float(pct)
    if pct <= 0 or pct >= 100 or a <= 0:
        return []
    d = len(str(pct).split(".")[1]) if "." in str(pct) else 0
    delta = 0.5 * (10 ** (-d))
    lo = a * 100.0 / (pct + delta)
    hi = a * 100.0 / (pct - delta) if pct - delta > 0 else max_n
    out = []
    start = max(a, int(lo) + 1)
    for n in range(start, min(max_n, int(hi)) + 1):
        if round(a / n * 100.0, d) == round(pct, d):
            out.append(n)
    return out


def _infer_denominator_multi(pairs, max_n=200000):
    """多行 (a,pct) 共享同一分母 → 返回交集候选（逐行候选集合求交）。"""
    sets = []
    for a, pct in pairs:
        if pct and float(pct) > 0:
            cand = set(_infer_denominator(a, pct, max_n))
            if cand:
                sets.append(cand)
    if not sets:
        return []
    inter = set.intersection(*sets)
    return sorted(inter)


def _arm_from_context(context_n, side):
    """从外部传入的正文样本量线索取分母。
    context_n 形如 {'A': 78, 'B': 78} 或 [(n1,n2), ...] 或 [n1,n2]。
    返回 int 或 None。
    """
    if context_n is None:
        return None
    key = "A" if side == 0 else "B"
    if isinstance(context_n, dict):
        v = context_n.get(key) or context_n.get(side)
        return int(v) if v else None
    if isinstance(context_n, (list, tuple)):
        if len(context_n) == 2 and all(isinstance(x, (int, float)) for x in context_n):
            return int(context_n[side])
        if context_n and isinstance(context_n[0], (list, tuple)):
            for pair in context_n:
                if len(pair) == 2:
                    return int(pair[side])
    return None


def t_dichot(table, page_no, table_idx=0):
    """四格表模板。输入 pdfplumber 表（list[list]），返回 rows（0 或多条）。

    行选择：数据行须至少两臂列都含 n/N 计数。study 名取行首非空单元格。
    """
    if not table or len(table) < 2:
        return []
    header, body = table[0], [r for r in table[1:] if r and any(r)]
    if not body:
        return []
    # P1 修复：传入全部表头行（合并表头的子行如 LN/Lung 在第 2 行），
    # 供 _arm_columns 判定多结局列，避免结局列被误当两臂。
    cols = _arm_columns(header, body, header_rows=table[:2])
    if not cols or cols.get("colmap") == "rejected_multi_endpoint":
        return []

    rows, skipped = [], []
    for r in body:
        # 标签 = 首列文本（可含数字如 "Death at 30d"；只排除 n/N 计数与纯数值单元格）
        first = str(r[0]).strip() if r and r[0] not in (None, "") else ""
        label = first if (first and _frac(first) is None
                          and not re.fullmatch(r"[\d.,\s()%/-]+", first)
                          and not re.search(r"\bepisodes?\b", first, re.I)
                          and not re.search(r"episodes?\s*/\s*100", first, re.I)) else None
        # 2026-12-15：行标签含 "episodes /100"（RSV 疫苗发病率，episodes 非人数）→ 拒；
        # 分子是 episodes 而不是"发生事件的受试者人数"，不能当 2×2 事件数。
        fe_c = _frac_pct(r[cols["exp"]] if cols["exp"] < len(r) else None)
        fc_c = _frac_pct(r[cols["ctrl"]] if cols["ctrl"] < len(r) else None)
        fe = fe_c[:2] if fe_c else None
        fc = fc_c[:2] if fc_c else None
        if not (fe and fc and label):
            if fe or fc:
                skipped.append(label or "?")
            continue
        # 2026-12-15：pct 互证（与 t_pct_two_arm 同口径）——原文给了 pct 就核
        # |a/n*100 − pct| ≤ 1.0；状态 ok / partial / conflict / absent。
        v1 = _pct_matches(fe[0], fe[1], fe_c[2]) if fe_c else None
        v2 = _pct_matches(fc[0], fc[1], fc_c[2]) if fc_c else None
        if v1 is True and v2 is True:
            pct_state = "ok"
        elif v1 is False or v2 is False:
            pct_state = "conflict"      # 任一臂不匹配即 conflict（优先于 partial）
        elif v1 is True or v2 is True:
            pct_state = "partial"
        else:
            pct_state = "absent"
        rows.append({
            "study": label,
            "ai": fe[0], "bi": fe[1] - fe[0],   # 实验组：事件 / 非事件
            "ci": fc[0], "di": fc[1] - fc[0],   # 对照组：事件 / 非事件
            "_meta": {"source": "table", "page": page_no, "table": table_idx,
                      "template": "T_DICHOT", "colmap": cols["colmap"],
                      "anchor": f"p{page_no} table#{table_idx + 1} row '{label}'",
                      "verify": {"pct": pct_state,
                                 "reported_pct": [fe_c[2] if fe_c else None,
                                                  fc_c[2] if fc_c else None]}},
        })
    # 2026-12-14 补充轮（PMC3704267 Table 4 实测，戒烟 RCT 亚组表）：
    # 亚组分析表与主结局表同为 n/N(%) 形态，数值提取同样正确，但**亚组共享同一批
    # 受试者**——若当独立研究进入合并会重复计数、人为放大精度。
    # 判据（保守，二者取一）：① 表题含 subgroup/stratified/by-sex 等；
    # ② 行标签出现 ≥3 个互斥分类组（Yes/No 对、High/Middle/Low、<30/30~/40~ 区间）。
    # 只加语义标记，不改任何数值、不提置信度。
    if rows:
        _labels = [str(r[0]).strip() for r in body if r and str(r[0]).strip()]
        _EXCL_PAIRS = sum(1 for a in ("yes", "high", "male") for b in ("no", "low", "female")
                          if any(x.lower() == a for x in _labels)
                          and any(x.lower() == b for x in _labels))
        _RANGE = re.compile(r"^(?:[<>≥≤]\s*\d|\d+\s*[~–\-]\s*\d*|\d+\s*~)$")
        _range_groups = sum(1 for x in _labels if _RANGE.match(x))
        # 2026-12-15 遗留修复：
        # ① 年龄分层亚组（PMC12670925 T3: ≤6 months old / ≤3 months old …）→ subgroup
        # 注意：行标签常带脚注字母后缀（'≤6 months olda'），不能用 \b 收尾。
        _AGE_LABEL = re.compile(r"(?:months?|years?|weeks?|days?)\s+old|\baged?\s*\d", re.I)
        _age_groups = sum(1 for x in _labels if _AGE_LABEL.search(x))
        # ② 时间点/多结局重复测量序列（PMC7299433 T4: 'Day 0 to 90, % (n/N)' ×3 …）
        #    → 同一标签在表内重复出现，说明是同一批受试者的重复测量/多结局，不可当独立研究。
        _dup_labels = len(_labels) - len(set(_labels)) >= 1
        is_subgroup = _EXCL_PAIRS >= 1 or _range_groups >= 3 or _age_groups >= 2
        if is_subgroup:
            for rec in rows:
                rec["_meta"]["analysis_type"] = "subgroup"
                rec["_review"] = {
                    "confidence": "needs_review",
                    "reason": "亚组分层数据（共享同一批受试者），不可作独立研究合并",
                }
        elif _dup_labels:
            for rec in rows:
                rec["_meta"]["analysis_type"] = "timepoint_series"
                rec["_review"] = {
                    "confidence": "needs_review",
                    "reason": "时间点/多结局重复测量序列（共享同一批受试者），不可作独立研究合并",
                }
    # pct 互证冲突 → 必标 needs_review（2026-12-15）
    for rec in rows:
        if rec["_meta"].get("verify", {}).get("pct") == "conflict" and not rec.get("_review"):
            rec["_review"] = {"confidence": "needs_review",
                              "reason": "pct 互证不一致（a/n 与原文报告 pct 差 >1.0），须人工核"}
    return rows


def t_count_two_arm(table, page_no, table_idx=0):
    """计数型事件/非事件两臂表（2026-12-14 新增，真实 RCT 缺口修复）。

    真实写法（Gandhi 2024, PMC11075141 Table 3）：
        FRI present | 0  | 2  | 2
        FRI absent  | 44 | 42 | 86
        Total       | 44 | 44 | 88
    逐臂给的是**纯整数计数**（非 n/N 分数），t_dichot 的 _frac 判定直接拒绝 → 0 行。
    本模板要求同时满足：
      ① 存在事件行（label 含 present/event/infection/incidence 等正向结局词或首个整数行）
      ② 存在非事件行（absent/no/without/negative/非）或 Total 行给出两臂分母
      ③ 两臂列全为纯整数，且 事件+非事件 == Total（或 <= Total）
    还原为 ai/bi/ci/di（事件 / 非事件），标 needs_review 交人工确认结局方向与臂序。
    """
    if not table or len(table) < 3:
        return []
    body = [r for r in table if r and any(r)]
    if len(body) < 3:
        return []
    # 找纯整数行 + 定位两臂列（用含事件/非事件词的行的整数列中位数）
    int_rows = []
    for r in body:
        vals = [(i, str(c).strip()) for i, c in enumerate(r[1:], 1) if str(c).strip()]
        if len(vals) >= 2 and all(re.fullmatch(r"\d{1,7}", v) for _, v in vals):
            int_rows.append(r)
    if len(int_rows) < 2:
        return []
    # 事件行 / 非事件行 识别
    _EV = re.compile(r"present|event|infection|infect|incidence|complication|failure|"
                     r"death|mortality|\byes\b|发生|感染|并发症", re.I)
    _NEV = re.compile(r"absent|no\s+event|without|negative|none|\bno\b|未发生|无", re.I)
    _TOT = re.compile(r"^\s*(?:total|totals|overall|n\s*$|sum)\s*$", re.I)
    # 块标题：只有首列非空的行（PMC10997718 T4: Complications / … / Recurrence）
    def _block_label(r):
        c = [str(x).strip() for x in r]
        return c[0] if c and c[0] and not any(c[1:]) else None

    # 2026-12-15：支持同表多对 Yes/No（原实现只取第一对：Complications 4/11 vs 4/32，
    # 丢掉 Adherence 10/31、Recurrence 2/0）。逐对扫描：EV 行 + 紧随的 NEV 行，
    # 块标题作 study 名（无块标题时退回 EV 行标签）。
    pairs = []
    block = None
    i = 0
    while i < len(body):
        r = body[i]
        lab = str(r[0]).strip()
        bl = _block_label(r)
        if bl and not _TOT.match(bl):
            block = bl
        elif _EV.search(lab) and not _TOT.match(lab):
            j, nev = i + 1, None
            while j < len(body):
                l2 = str(body[j][0]).strip()
                if _NEV.search(l2) and l2:
                    nev = body[j]
                    break
                if _EV.search(l2) and not _TOT.match(l2):
                    break
                j += 1
            if nev is not None:
                pairs.append((r, nev, block if block else lab))
                i = j
        i += 1
    if not pairs:
        return []
    tot_row = next((r for r in body if _TOT.match(str(r[0]).strip())), None)

    # 2026-12-15（89 篇样本，PMC10997718 Table 1/4 实测）：仅有 "Present"/"Yes" 行
    # 不够——那是基线特征表通用词（demographic data / Operative Outcome），会被
    # 当结局造出 10/11 vs 23/32。要求表文本出现**明确结局词**才允许还原。
    _OUTCOME = re.compile(r"infection|infect|bleeding|complication|mortality|dea?th|"
                          r"recurrence|failure|occlusion|thrombosis|fistula|leak|"
                          r"conversion|transfusion|readmission|reoperation|"
                          r"\bssi\b|\bssis\b|surgical\s+site|\bae\b|\bsae\b|adverse\s+event|"
                          r"blister|haematoma|hematoma|seroma|dehiscence|"
                          r"\bdvt\b|\bvte\b|\bpe\b|pulmonary\s+embol|deep\s+vein|"
                          r"thromboembol|haemorrhag|hemorrhag|stroke|"
                          r"\bfri\b|\bfris\b|fracture[\s-]related\s+infect|"
                          r"发生|感染|出血|并发症|死亡|复发|不良事件|血栓|栓塞|"
                          r"sepsis|jaundice|hyperbilirubin|hypoglyc|respiratory\s+distress|"
                          r"\bnicu\b|seizure|an(a)?emia|pneumonia|apnea|apnoea|thrombocytopen", re.I)
    _txt = " ".join(" ".join(str(c) for c in r) for r in table)
    if not _OUTCOME.search(_txt):
        return []

    def arm_ints(r):
        return [(i, int(str(c).strip())) for i, c in enumerate(r[1:], 1)
                if re.fullmatch(r"\d{1,7}", str(c).strip())]

    def get_int(r, idx):
        if r is None or idx >= len(r):
            return None
        s2 = str(r[idx]).strip()
        return int(s2) if re.fullmatch(r"\d{1,7}", s2) else None

    rows_out = []
    for ev_row, nev_row, blk in pairs:
        # Total 行全为 0/缺失 → 拒绝该 pair（原逻辑保留）
        if tot_row is not None and nev_row is None:
            tvals = [str(c).strip() for c in tot_row[1:] if str(c).strip()]
            if not any(re.fullmatch(r"[1-9]\d*", v) for v in tvals):
                continue
        ev_ints = arm_ints(ev_row)
        if len(ev_ints) < 2:
            continue
        if len(ev_ints) >= 3:
            vals = [v for _, v in ev_ints]
            if vals[-1] == sum(vals[:-1]):
                ev_ints = ev_ints[:-1]
        if len(ev_ints) != 2:
            continue
        (i1, ev1), (i2, ev2) = ev_ints
        n1 = get_int(tot_row, i1); n2 = get_int(tot_row, i2)
        nev1 = get_int(nev_row, i1); nev2 = get_int(nev_row, i2)
        if n1 is None and nev1 is not None:
            n1 = ev1 + nev1
        if n2 is None and nev2 is not None:
            n2 = ev2 + nev2
        if not (n1 and n2) or ev1 > n1 or ev2 > n2:
            continue
        rows_out.append({
            "study": blk,
            "ai": ev1, "bi": n1 - ev1,      # 实验组：事件 / 非事件
            "ci": ev2, "di": n2 - ev2,      # 对照组：事件 / 非事件
            "_meta": {"source": "table", "page": page_no, "table": table_idx,
                      "template": "T_COUNT_TWO_ARM", "colmap": "count_rows",
                      "verify": {"total_row": "ok"},
                      "anchor": f"p{page_no} table#{table_idx + 1} row '{blk}' "
                                f"(events {ev1}/{n1} vs {ev2}/{n2}; arm order unverified)"},
            "_review": {"confidence": "needs_review",
                        "reason": "计数型事件/非事件表还原四格，臂序与结局方向需人工确认"},
        })
    return rows_out


def t_pct_two_arm(table, page_no, table_idx=0, context_n=None, allow_backinfer=False):
    """n (%) 两臂结局表（2026-12-14 第二轮新增，真实 RCT 高频形态）。

    2026-12-15 D 项（用户裁定）：
      - context_n：外部传入的正文样本量线索（如 {'A':35,'B':36} 或 [(35,36)]）。
        优先级 **正文 n > 反推值**；正文明示且与 pct 冲突时以正文 n 为准。
      - allow_backinfer=True 时，单臂路径不再一律拒绝，而是用 _infer_denominator
        反推分母；仅在候选唯一或正文 n 命中时还原四格，并标 needs_review +
        完整溯源（denominator_source / inferred_candidates）。
      默认 allow_backinfer=False，主 extract() 链路行为完全不变。

    真实写法（Acosta-Olivo 2024, PMC11293790）：
      Table 2  Surgical site infection | Vancomycin group, n (%) | Control group, n (%) | P
               14 days  | 2 (3.3) | 2 (3.5)
               28 days  | 0 (0)   | 1 (1.7)
      Table 3  Outcome | Vancomycin group (n = 65) | Control group (n = 64)
               Bleeding <30 mL | 43 (66.1) | 41 (64.1)
               Bleeding >=30 mL| 22 (33.9) | 23 (35.9)

    单元格形如 `a (pct)`：事件数 a + 百分比。分母来源二选一：
      ① 表头显式 `(n = N)`；② 由 a/pct 反推。两者同时存在必须互证（|a/N*100-pct| ≤ 1.0）。
    仅还原**两层同结局**（事件层 + 非事件层，合计≈分母）成 2×2；
    单层（如 Table 2 的单个时间点）输出为单臂计数候选（needs_review，不猜另一层）。
    硬闸：百分比互证不过 → 拒绝；非结局特征表（Age/mean±SD）无 `a (pct)` 全行 → 自然不命中。
    """
    if not table or len(table) < 2:
        return []
    body = [r for r in table if r and any(str(c).strip() for c in r)]
    if len(body) < 2:
        return []
    _CELL = re.compile(r"^\s*(\d[\d,]*)\s*\(\s*(\d{1,3}\.?\d*)\s*%?\s*\)\s*$")
    # 2026-12-14 第三轮：兼容全角括号/等号（中文期刊与部分排版写作 `（n=65）`、
    # `(n＝65)`）。半角 `(n = 65)` 与大写 `(N=65)` 由 re.I 覆盖。
    # 第四轮补充（PMC13105928 Table 3 实测）：真实表头常写 `Early group n = 63`
    # 或连写 `Late groupn = 60`（无括号）。要求 n/N 与 = 之间可有空白，
    # 括号整体可选；仍强制 `n` 标识 + 等号，避免把普通数字列当分母。
    _HDR_N = re.compile(r"[（(]?\s*n\s*[=＝]\s*(\d[\d,]*)\s*[）)]?", re.I)
    # 表头行：首个同时含两列 a(pct) 或含 n= 的行
    hdr = None
    for i, r in enumerate(body[:3]):
        txt = " ".join(str(c) for c in r)
        if _HDR_N.search(txt) or (txt.lower().count("n (%)") >= 2):
            hdr = r
            break
    if hdr is None:
        # R3 放宽（2026-12-15，PMC12913987 T3 实测）：表头无 n、只写
        # 'Vaccinated group | Unvaccinated group'（分母在 Total 数据行）时，
        # 若表头有两个及以上 group/arm 列，也允许进入（后续必须有显式分母 + pct 互证）。
        _GLAB = re.compile(r"group|arm|组|疫苗|placebo|control|intervention|"
                           r"standard|npwt|treatment|therapy|device|surgery|surgical", re.I)
        for r in body[:3]:
            if sum(1 for c in r if _GLAB.search(str(c or ""))) >= 2:
                hdr = r
                break
    if hdr is None:
        return []
    # 结局词硬闸（防把基线特征表还原成"结局四格"）：
    # 表题/表头/层标签须含结局词，且不得以基线特征词为主（Sex/Age/Comorbidities…）。
    _ALL = " ".join(" ".join(str(c) for c in r) for r in body).lower()
    _OUTCOME = re.compile(r"infection|infect|bleeding|complication|mortality|death|"
                          r"recurrence|failure|occlusion|thrombosis|fistula|leak|"
                          r"conversion|transfusion|readmission|reoperation|"
                          r"\bssi\b|\bssis\b|surgical\s+site|\bae\b|\bsae\b|adverse\s+event|"
                          r"blister|haematoma|hematoma|seroma|dehiscence|"
                          r"\bdvt\b|\bvte\b|\bpe\b|pulmonary\s+embol|deep\s+vein|"
                          r"thromboembol|anticoagul|haemorrhag|hemorrhag|stroke|"
                          r"发生|感染|出血|并发症|死亡|复发|不良事件|血栓|栓塞|"
                          r"sepsis|jaundice|hyperbilirubin|hypoglyc|respiratory\s+distress|"
                          r"\bnicu\b|seizure|an(a)?emia|pneumonia|apnea|apnoea|thrombocytopen", re.I)
    _BASELINE = re.compile(r"\b(?:sex|gender|age|male|female|comorbidit|classification|"
                           r"fracture\s+side|right|left|smok|bmi|weight|height|asa|"
                           r"follow-?up|duration\s+of\s+surgery)\b", re.I)
    if not _OUTCOME.search(_ALL):
        return []
    base_hits = len(_BASELINE.findall(_ALL))
    if base_hits >= 2 and not _OUTCOME.search(" ".join(str(c) for c in hdr)):
        return []
    # 找两臂列：优先表头含 n= 的列；否则取含 a(pct) 的前两列。
    # 2026-12-14 修正（Gillespie 2021 PMC8097312 Table 2 实测）：三列都有 n= 时，
    # 首列可能是 "All (n=2035)" 汇总列——必须排除 all/total/overall 汇总列，
    # 否则拿汇总当实验臂（174/2035 vs 75/1017 全错）。汇总列识别：
    # ①表头含 all/total/overall/combined/合计 ②n 等于其他两列之和。
    _AGG = re.compile(r"\b(?:all|total|overall|combined|pooled)\b|合计|总计", re.I)
    arm_n = {}
    for i, c in enumerate(hdr):
        m = _HDR_N.search(str(c))
        if m:
            arm_n[i] = int(m.group(1).replace(",", ""))
    if len(arm_n) >= 2:
        # 先按表头词排除汇总列
        arm_cand = [i for i in sorted(arm_n) if not _AGG.search(str(hdr[i]))]
        # 再按"n 等于另两列之和"排除汇总列
        if len(arm_cand) >= 3:
            filtered = []
            for i in arm_cand:
                others = [arm_n[j] for j in arm_cand if j != i]
                if arm_n[i] != sum(others):
                    filtered.append(i)
            if len(filtered) >= 2:
                arm_cand = filtered
        # 2026-12-15 Cycle-4（新样本 PMC12522107 / PMC10305087 分级表实测）：
        # 表头 ``NIVO+CABO (n = 320) | Any grade`` / ``… | Grade 3–4``——每臂按
        # grade 拆列时取前两列 = 同臂两 grade 当两臂 → 误造。但 **层×臂** 表
        # （PMC10102835: 'With induction therapy | Pertuzumab… | (n = 74)' vs
        # '… | Trastuzumab… | (n = 69)'；'Without…' 同）是合法的（各列 n 不同）。
        # 判据：按 "|" 前的层/臂前缀分组，看组内列是否**同 n**
        #   组内同 n 且多列 → grade/时点子列：取各臂共有的 any grade/all/overall/total
        #                          子列；无共有 → 拒
        #   组内 n 不同（或单列）→ 是 arm×stratum：取**首个 stratum** 的列（须恰 2 列）
        #   >2 个 stratum 且无同 n 组 → 3+ 臂 → 拒
        _n_of = {}
        for ii in arm_cand:
            mx = _HDR_N.search(str(hdr[ii]) if ii < len(hdr) else "")
            if mx:
                _n_of[ii] = int(mx.group(1).replace(",", ""))
        _pref = {}
        for ii in arm_cand:
            tx = str(hdr[ii]) if ii < len(hdr) else ""
            pre, _, sub = tx.partition("|")
            _pref.setdefault(pre.strip(), []).append((ii, sub.strip()))
        _same_n_groups = [p_ for p_, vs in _pref.items()
                          if len(vs) > 1 and len({_n_of.get(ii) for ii, _ in vs}) == 1]
        if _same_n_groups:
            _keys = list(_pref)
            _common = set(x[1].lower() for x in _pref[_keys[0]])
            for _k in _keys[1:]:
                _common &= set(x[1].lower() for x in _pref[_k])
            _pick = next((c for c in ("any grade", "all grades", "any", "overall",
                                       "total", "all") if c in _common), None)
            if _pick is None:
                return []
            arm_cand = [next(ii for ii, sb in _pref[_k] if sb.lower() == _pick) for _k in _keys]
        elif len(_pref) == 2:
            if [len(v) for v in _pref.values()] == [1, 1]:
                # 正常两臂（无 "|" 子表头）→ 原样两列
                arm_cand = [v[0][0] for v in _pref.values()]
            else:
                _first = list(_pref)[0]
                _cols = [ii for ii, _ in _pref[_first]]
                if len(_cols) != 2:
                    return []
                arm_cand = _cols
        elif len(_pref) > 2:
            return []
        arm_cols = arm_cand[:2]
    else:
        cnt = {}
        for r in body[body.index(hdr) + 1:]:
            for i, c in enumerate(r):
                if _CELL.match(str(c).strip()):
                    cnt[i] = cnt.get(i, 0) + 1
        arm_cols = sorted(k for k, v in cnt.items() if v >= 1)[:2]
    if len(arm_cols) != 2:
        return []
    # 逐行解析 a(pct)
    # 2026-12-15 R7：分块表（时间点/人群块，块头行=仅首列非空）各块分母不同
    # （PMC11416178 T3: POD4 40 / POD7 34 / POD14 30），用表头 n 套所有块会把
    # 0% 行误判通过（0/40==0 恒真）→ 只处理**首块**并标 timepoint_series。
    # 同时排除 Total/合计 等汇总行（不是结局）。
    _TOTLAB = re.compile(r"^\s*(?:total|subtotal|sum|all|合计|总计|小计)\s*$", re.I)
    parsed, pblock, _bh = [], [], []
    _bid = 0
    for r in body[body.index(hdr) + 1:]:
        cells = [str(c).strip() for c in r]
        if cells and cells[0] and not any(cells[1:]):
            _bid += 1
            _bh.append(cells[0])
        lab = str(r[0]).strip() if r else ""
        if _TOTLAB.match(lab):
            continue
        c1 = _CELL.match(str(r[arm_cols[0]]).strip()) if arm_cols[0] < len(r) else None
        c2 = _CELL.match(str(r[arm_cols[1]]).strip()) if arm_cols[1] < len(r) else None
        if not (c1 and c2):
            continue
        a1, p1 = int(c1.group(1).replace(",", "")), float(c1.group(2))
        a2, p2 = int(c2.group(1).replace(",", "")), float(c2.group(2))
        parsed.append((lab, a1, p1, a2, p2))
        pblock.append(_bid)
    if len(parsed) < 1:
        return []
    # 只有**时间线索**的块标题（POD/day/week/month/baseline/follow-up…）才算多时间点块；
    # 结局分类小标题（Primary outcomes / Serious adverse events）不能当时间块（R7 修正）。
    _TIME_BH = re.compile(r"\bPOD\b|post[- ]?op(?:erative)?|\bday\s*\d|\bweek|\bmonth|"
                          r"baseline|follow[- ]?up|preop|intraop|\d+\s*[天周月]|术前|术后|随访", re.I)
    _time_block = any(_TIME_BH.search(x) for x in _bh)
    _multi_block = _time_block and len(set(pblock)) > 1
    if _multi_block:
        _first = min(pblock)
        keep = [k for k, b in enumerate(pblock) if b == _first]
        parsed = [parsed[k] for k in keep]
    # 分母：表头 n，或由 a/pct 反推（pct>0 时）
    # 分母必须来自表头显式 (n = N)——**不用 a/pct 反推**：
    # 2026-12-14 实测教训（Acosta-Olivo Table 2）：2 (3.3) 反推得 61，真实 n=65
    # （百分比四舍五入 + 小分子放大误差）。反推只能做交叉验证，不能当事实。
    n1 = arm_n.get(arm_cols[0])
    n2 = arm_n.get(arm_cols[1])
    if not (n1 and n2):
        # 2026-12-15 R3：分母写在**数据行**（不是表头）的真实写法——
        # PMC12913987 T3:  hdr 'Vaccinated group | Unvaccinated group' 无 n；
        # 行 'Total number after match | 11,265 | 11,265' → 351/11265=3.1% ✓
        _TOTROW = re.compile(r"^\s*(?:total|overall|n\s*total|合计|总计|总数)\b", re.I)
        tot_row = None
        for r in body[body.index(hdr) + 1:]:
            lab = str(r[0]).strip() if r else ""
            if not _TOTROW.match(lab):
                continue
            try:
                v1 = int(str(r[arm_cols[0]]).strip().replace(",", ""))
                v2 = int(str(r[arm_cols[1]]).strip().replace(",", ""))
            except Exception:
                continue
            if v1 > 0 and v2 > 0:
                tot_row = (v1, v2)
                break
        if tot_row:
            n1, n2 = tot_row
    if not (n1 and n2):
        # ── D 项（2026-12-15 用户裁定）：表头无显式 n 的分母解析 ──
        # 优先级：正文 n（context_n）> 反推值；反推仅在 allow_backinfer 时启用。
        # 默认（allow_backinfer=False）保持旧行为：单臂候选，不还原四格。
        back1 = int(round(parsed[0][1] / (parsed[0][2] / 100.0))) if parsed[0][2] > 0 else None
        back2 = int(round(parsed[0][3] / (parsed[0][4] / 100.0))) if parsed[0][4] > 0 else None
        ctx1 = _arm_from_context(context_n, 0)
        ctx2 = _arm_from_context(context_n, 1)
        if allow_backinfer:
            out = []
            for lab, a1_, p1_, a2_, p2_ in parsed:
                # 每行独立求分母：正文 n 优先；反推作候选/兜底
                def pick(a, p, ctx):
                    cand = _infer_denominator(a, p)
                    if ctx:
                        # 正文 n 为准（用户裁定）；pct 对不上也用正文 n，留痕
                        return int(ctx), "context_n", cand
                    if len(cand) == 1:
                        return cand[0], "pct_unique", cand
                    return None, "pct_ambiguous" if cand else "pct_zero", cand
                d1, src1, c1 = pick(a1_, p1_, ctx1)
                d2, src2, c2 = pick(a2_, p2_, ctx2)
                if not (d1 and d2):
                    # 反推歧义/0% 且无正文 n → 该行维持单臂候选
                    out.append({
                        "study": lab, "ai": a1_, "bi": None, "ci": a2_, "di": None,
                        "_meta": {"source": "table", "page": page_no, "table": table_idx,
                                  "template": "T_PCT_TWO_ARM", "colmap": "pct_single_arm",
                                  "anchor": f"p{page_no} table#{table_idx + 1} row '{lab}' "
                                            f"({a1_}({p1_}) vs {a2_}({p2_}); no explicit n; "
                                            f"denom unresolved src={src1}/{src2})"},
                        "_review": {"confidence": "needs_review",
                                    "reason": "分母歧义/0%且正文无 n，未还原四格"},
                    })
                    continue
                # 正文 n 与反推候选冲突 → 以正文为准并留痕（用户裁定）
                conflict1 = bool(c1 and d1 not in c1)
                conflict2 = bool(c2 and d2 not in c2)
                out.append({
                    "study": lab, "ai": a1_, "bi": d1 - a1_,
                    "ci": a2_, "di": d2 - a2_,
                    "_meta": {"source": "table", "page": page_no, "table": table_idx,
                              "template": "T_PCT_TWO_ARM", "colmap": "pct_backinfer",
                              "verify": {"pct": "ok" if not (conflict1 or conflict2) else "n_mismatch",
                                         "reported_pct": [p1_, p2_]},
                              "denominator": {"A": d1, "B": d2,
                                              "source": [src1, src2],
                                              "inferred_candidates": [c1[:8], c2[:8]],
                                              "context_conflict": [conflict1, conflict2]},
                              "anchor": f"p{page_no} table#{table_idx + 1} '{lab}' "
                                        f"({a1_}/{d1} vs {a2_}/{d2}; denom src={src1}/{src2}"
                                        f"{'; CTX-CONFLICT' if conflict1 or conflict2 else ''})"},
                    "_review": {"confidence": "needs_review",
                                "reason": ("正文 n 与 pct 反推不一致，按正文 n 还原（用户裁定）"
                                           if conflict1 or conflict2 else
                                           "无表头 n，由 pct 唯一反推/正文 n 佐证还原四格，臂序需人工确认")},
                })
            return out
        # 旧行为（主链路）：单臂候选，不反推
        return [{
            "study": parsed[0][0], "ai": parsed[0][1], "bi": None,
            "ci": parsed[0][3], "di": None,
            "_meta": {"source": "table", "page": page_no, "table": table_idx,
                      "template": "T_PCT_TWO_ARM", "colmap": "pct_single_arm",
                      "anchor": f"p{page_no} table#{table_idx + 1} row '{parsed[0][0]}' "
                                f"(n(%) {parsed[0][1]} vs {parsed[0][3]}; "
                                f"header has no explicit n; pct-implied ≈ {back1}/{back2} not trusted)"},
            "_review": {"confidence": "needs_review",
                        "reason": "n(%) 单层计数，表头无显式分母；百分比反推不可信，禁止据此还原四格"},
        }]
    # 2026-12-14（Gillespie 2021 Table 2 "All SSI types | 174 (8.6) | 75 (7.4) | 99 (9.7)"）：
    # 表头显式给 n 时，**单层结局**也可确定推导非事件数（n - 事件），不是猜。
    # 仅当同表不存在互补层（避免把两层当单层）时才走此路。
    def pct_ok(a, pct, n):
        return abs(a / n * 100 - pct) <= 1.0

    _NEG_LABEL = re.compile(r"^\s*(?:absent|no\b|negative|without|never|none|"
                            r"未发生|无事件|阴性)", re.I)

    # 2026-12-15 R5：多结局逐行输出（旧实现只取 parsed[0]，多结局表丢行）。
    # ① 先在**任意两行**里找互补对（事件+非事件之和≈n）→ 归并成 1 条两层记录，
    #    方向按标签纠正（Absent/No 在前 → 交换到事件层）。
    # ② 其余行是**单层结局**（每个各是一个独立结局）→ 逐行 pct 互证，各出一条。
    complement = None
    for i_ in range(len(parsed)):
        for j_ in range(i_ + 1, len(parsed)):
            if (abs((parsed[i_][1] + parsed[j_][1]) - n1) <= 1
                    and abs((parsed[i_][3] + parsed[j_][3]) - n2) <= 1):
                complement = (i_, j_)
                break
        if complement:
            break

    out, used = [], set()
    if complement:
        i_, j_ = complement
        used.add(i_); used.add(j_)
        a_, b_ = parsed[i_], parsed[j_]
        if _NEG_LABEL.match(str(a_[0])) and not _NEG_LABEL.match(str(b_[0])):
            ev, nev = b_, a_
        else:
            ev, nev = a_, b_
        if pct_ok(ev[1], ev[2], n1) and pct_ok(ev[3], ev[4], n2):
            out.append({
                "study": ev[0],
                "ai": ev[1], "bi": n1 - ev[1],
                "ci": ev[3], "di": n2 - ev[3],
                "_meta": {"source": "table", "page": page_no, "table": table_idx,
                          "template": "T_PCT_TWO_ARM", "colmap": "pct_two_layer",
                          "verify": {"pct": "ok", "sum": "ok",
                                     "reported_pct": [ev[2], ev[4]]},
                          "anchor": f"p{page_no} table#{table_idx + 1} '{ev[0]}'/{ev[0]} "
                                    f"({ev[1]}/{n1} vs {ev[3]}/{n2}; pct-verified)"},
                "_review": {"confidence": "needs_review",
                            "reason": "n(%) 两层互证还原四格，臂序与层级语义需人工确认"},
            })

    for idx, p_ in enumerate(parsed):
        if idx in used:
            continue
        if not (pct_ok(p_[1], p_[2], n1) and pct_ok(p_[3], p_[4], n2)):
            continue
        out.append({
            "study": p_[0],
            "ai": p_[1], "bi": n1 - p_[1],
            "ci": p_[3], "di": n2 - p_[3],
            "_meta": {"source": "table", "page": page_no, "table": table_idx,
                      "template": "T_PCT_TWO_ARM", "colmap": "pct_single_layer_with_n",
                      "verify": {"pct": "ok", "reported_pct": [p_[2], p_[4]]},
                      "anchor": f"p{page_no} table#{table_idx + 1} '{p_[0]}' "
                                f"({p_[1]}/{n1} vs {p_[3]}/{n2}; non-event = n - events)"},
            "_review": {"confidence": "needs_review",
                        "reason": "n(%) 单层结局 + 表头分母，非事件数由 n-事件确定推导，臂序需人工确认"},
        })
    # R7：重复行标签 / 多块表 → 标 timepoint_series（共享同一批受试者，不可当独立研究）
    _lc = {}
    for rec in out:
        _lc[rec["study"]] = _lc.get(rec["study"], 0) + 1
    if _multi_block or any(v > 1 for v in _lc.values()):
        for rec in out:
            rec["_meta"]["analysis_type"] = "timepoint_series"
            rec["_review"] = {"confidence": "needs_review",
                              "reason": "时间点/分块重复测量（共享同一批受试者），不可作独立研究合并"}
    return out

def t_sep_pct_two_arm(table, page_no, table_idx=0):
    """两臂「计数 / 百分比 / CI 分列」表（2026-12-15 R2 新增）。

    真实写法（PMC12959198 Table 2，Bebia RSVPreF3-Mat 孕妇疫苗 RCT）：
      headers: '' | 'RSVPreF3-Mat (n = 113) | n' | '... | %' | '... | 95% CI'
                   | 'Placebo (n = 56) | n' | '... | %' | '... | 95% CI'
      row:     'Any AEs' | '39' | '34.5' | '25.8–44.0' | '21' | '37.5' | '24.9–51.5'
    单元格不是 a(pct) 同格而是分列 → 旧模板全不认。这里按「组名(含 n=)」聚列，
    再找各组的计数列（子表头 n）与百分比列（%）；逐行 pct 互证 |a/n*100-pct|≤1。
    返回逐行（每个结局一行，单层：非事件 = n - 事件），标 needs_review。
    """
    if not table or len(table) < 3:
        return []
    header = table[0]
    body = [r for r in table[1:] if r and any(str(c).strip() for c in r)]
    if not body:
        return []
    # 2026-12-15 Cycle-3（新样本 PMC12069742 TABLE 1 实测）：本模板首版**没加结局词闸**
    # → 基线特征表 `Characteristic | WL (n=32) | % / N / Mean / SD` 被误造 14 条。
    # 补：表头含 characteristic/baseline/demographic → 拒；表体+表头须有结局词
    #（含 AE/SAE/MAE 缩写；12959198 的 'Any AEs' 靠 \bae(s)?\b 命中）。
    if re.search(r"characteristic|baseline|demographic|人口学|基线", " ".join(str(h) for h in header), re.I):
        return []
    _OUTSET = re.compile(
        r"infection|infect|bleeding|complication|mortality|dea?th|recurrence|failure|"
        r"occlusion|thrombosis|fistula|leak|conversion|transfusion|readmission|reoperation|"
        r"\bssi\b|\bssis\b|surgical\s+site|\bae[s]?\b|\bsaes?\b|\bmaes?\b|adverse\s+event|"
        r"blister|haematoma|hematoma|seroma|dehiscence|\bdvt\b|\bvte\b|"
        r"thromboembol|haemorrhag|hemorrhag|stroke|sepsis|jaundice|hypoglyc|"
        r"respiratory\s+distress|\bnicu\b|pneumonia|an(a)?emia|seizure|preterm|pre-?eclampsia|"
        r"eclampsia|hypertens|hdp|macrosomia|stillbirth|neonatal|pregnan\w*|"
        r"发生|感染|出血|并发症|死亡|复发|不良事件|血栓|栓塞", re.I)
    if not _OUTSET.search(" ".join(" ".join(str(c) for c in r) for r in table).lower()):
        return []
    _HDR_N = re.compile(r"[（(]?\s*n\s*[=＝]\s*(\d[\d,]*)\s*[）)]?", re.I)
    # 1) 每列所属臂（用表头前缀 -> n）
    groups, order = {}, []
    for i, c in enumerate(header):
        txt = str(c or "").strip()
        m = _HDR_N.search(txt)
        if not m:
            continue
        nval = int(m.group(1).replace(",", ""))
        pre = re.split(r"[|｜]", txt)[0].strip()
        sub = (re.split(r"[|｜]", txt)[-1].strip() if re.search(r"[|｜]", txt) else "")
        key = (pre, nval)
        if key not in groups:
            groups[key] = []; order.append(key)
        groups[key].append((i, sub.lower()))
    # 需要恰好 2 个臂，每臂有 n 列和 % 列
    if len(order) != 2:
        return []
    arms = []
    for key in order:
        cols = groups[key]
        cnt_col = pct_col = None
        for i, sub in cols:
            if cnt_col is None and (sub in ("n", "no", "no.", "number", "count") or re.match(r"^n\b", sub)):
                cnt_col = i
            if pct_col is None and ("%" in sub or "percent" in sub or sub == "prop"):
                pct_col = i
        if cnt_col is None or pct_col is None:
            return []
        arms.append((cnt_col, pct_col, key[1]))
    (c1, p1, n1), (c2, p2, n2) = arms
    out = []
    for r in body:
        lab = str(r[0]).strip() if r else ""
        if not lab:
            continue
        try:
            a1 = int(str(r[c1]).strip().replace(",", ""))
            a2 = int(str(r[c2]).strip().replace(",", ""))
            q1 = float(str(r[p1]).strip().rstrip("%").replace("·", "."))
            q2 = float(str(r[p2]).strip().rstrip("%").replace("·", "."))
        except Exception:
            continue
        if a1 > n1 or a2 > n2:
            continue
        if abs(a1 / n1 * 100 - q1) > 1.0 or abs(a2 / n2 * 100 - q2) > 1.0:
            continue
        out.append({
            "study": lab,
            "ai": a1, "bi": n1 - a1,
            "ci": a2, "di": n2 - a2,
            "_meta": {"source": "table", "page": page_no, "table": table_idx,
                      "template": "T_SEP_PCT_TWO_ARM", "colmap": "sep_count_pct_cols",
                      "verify": {"pct": "ok", "reported_pct": [q1, q2]},
                      "anchor": f"p{page_no} table#{table_idx + 1} row '{lab}' "
                                f"({a1}/{n1} vs {a2}/{n2}; separate n/% columns; pct-verified)"},
            "_review": {"confidence": "needs_review",
                        "reason": "n/% 分列两臂表（单层结局，非事件=n-事件推导），臂序需人工确认"},
        })
    # R8（2026-12-15）：重复行标签（PMC12959198 T2/T3: 'MAEs' 等在 30d / 6wk 两个时间块
    # 各出现一次）→ 标 timepoint_series（共享同一批受试者，不可当独立研究合并）。
    _lc = {}
    for rec in out:
        _lc[rec["study"]] = _lc.get(rec["study"], 0) + 1
    if any(v > 1 for v in _lc.values()):
        for rec in out:
            rec["_meta"]["analysis_type"] = "timepoint_series"
            rec["_review"] = {"confidence": "needs_review",
                              "reason": "时间点/分块重复测量（共享同一批受试者），不可作独立研究合并"}
    return out


def t_multi_endpoint(table, page_no, table_idx=0):
    """多结局列表（P1 新增，2026-12-14）：同一分组的多个结局/部位列（LN vs Lung）。

    与 t_dichot 的区别：t_dichot 把两列当实验组/对照组；本模板把每列识别为
    **一个结局**，每组 × 每结局输出一行，arm 保留原组名，endpoint 标注结局。
    产物为 needs_review（无对照臂、不做二臂比较，禁止静默进合并计算轨）。

    触发：_arm_columns 判定 colmap=rejected_multi_endpoint。
    """
    if not table or len(table) < 2:
        return []
    header_rows = table[:2]
    body = [r for r in table[1:] if r and any(r) and r[0] not in (None, "")]
    cols = _arm_columns(table[0], body, header_rows=header_rows)
    if not cols or cols.get("colmap") != "rejected_multi_endpoint":
        return []
    frac_cols = [cols["exp"], cols["ctrl"]]

    # 结局名：从表头行取该列最深的非空标签（第 2 行优先，否则第 1 行）
    ep_names = []
    for c in frac_cols:
        name = ""
        for hr in reversed(header_rows):
            if c < len(hr) and str(hr[c] or "").strip():
                name = _norm(hr[c]); break
        ep_names.append(name or "endpoint_%d" % c)

    rows = []
    for r in body:
        first = str(r[0] or "").strip()
        if not first or _frac(first) is not None:
            continue
        group = first
        for c, ep in zip(frac_cols, ep_names):
            f = _frac(r[c] if c < len(r) else None)
            if not f:
                continue
            rows.append({
                "study": "%s::%s" % (group, ep),
                "ai": f[0], "bi": f[1] - f[0],
                "ci": "", "di": "",  # 无对照臂 → 不填对照列，禁二臂合并
                "_meta": {"source": "table", "page": page_no, "table": table_idx,
                          "template": "T_MULTI_ENDPOINT", "colmap": "multi_endpoint",
                          "group": group, "endpoint": ep, "confidence": "needs_review",
                          "anchor": f"p{page_no} table#{table_idx + 1} row '{group}' endpoint '{ep}'"},
            })
    return rows


def t_continuous(table, page_no, table_idx=0):
    """连续结局模板：找 n / mean / SD × 两臂 列（关键词打分）。

    输出 te=mean差、sete 由 SD 与 n 合成（原始数值附 raw，供校验/人工）。
    匹配不到明确 mean/SD 结构 → 返回 []（宁缺勿错）。
    """
    if not table or len(table) < 2:
        return []
    header, body = table[0], [r for r in table[1:] if r and any(r)]
    # 表级防御：纯基线特征表（baseline/demographic/age… 且无结局词）不产效应量
    flat_hdr = " ".join(str(c or "") for c in header).lower()
    flat_body = " ".join(str(c or "") for r in body for c in r).lower()
    is_outcome = bool(_OUTCOME_KW.search(flat_hdr + " " + flat_body))
    # 2026-12-15 度量均衡轮 M2：基线表拟态——表头含 baseline/characteristic 时，
    # 只有**表头自身**带结局词才算结局表（旧实现看整表，body 里出现 outcome/change
    # 就放行 → PMC11423177 Table 1 'Characteristic' 基线表出 10 条假 continuous）。
    if _BASELINE_KW.search(flat_hdr) and not _OUTCOME_KW.search(flat_hdr):
        return []
    # n (%) 计数表防御：表内声明 'n (%)'/'no. (%)' → 全表为计数+百分数，
    # '2216 (93.4)' 会被 mean±(sd) 行内正则误配成对 → 跳过
    if re.search(r"n\s*\(%\)|no\.\s*\(%\)|number\s*\(%\)", flat_hdr + " " + flat_body):
        return []
    # n (%) 计数表防御 2：无声明但数值对几乎全为整数对（真实 m±SD 几乎必含小数）
    m_all = re.compile(r"(-?\d+\.?\d*)\s*[±(]\s*(\d+\.?\d*)")
    all_pairs = [q for r in body for v in r if v is not None and "/" not in str(v)
                 for q in m_all.findall(str(v))]
    if all_pairs and sum(1 for a, b in all_pairs
                         if "." not in a and "." not in b) >= 0.8 * len(all_pairs):
        return []
    n_cols = max((len(r) for r in [header] + body), default=0)
    kinds = {}
    for c in range(n_cols):
        h = _norm(header[c] if c < len(header) else "")
        col = [r[c] if c < len(r) else None for r in body]
        vals = [v for v in col if v not in (None, "")]
        if not vals:
            continue
        if re.search(r"\bn\b|no\.|样本|例数", h) and all(_num(v) is not None and _num(v) == int(_num(v)) for v in vals[:3]):
            kinds.setdefault("n", c)
        elif re.search(r"mean|均值|均数", h):
            kinds.setdefault("mean", c)
        elif re.search(r"\bsd\b|s\.d\.|std|标准差", h):
            kinds.setdefault("sd", c)
        elif re.search(r"\bse\b|标准误", h):
            kinds.setdefault("se", c)
    if not {"n", "mean"}.issubset(kinds) or ("sd" not in kinds and "se" not in kinds):
        kinds = None  # 列模式不成立；仍可走行内 'mean (sd)' 文本模式

    # 两臂拆分：优先行内 'mean (sd)' 文本对（P1 主路径）；列模式留 P2 扩展
    out = []
    m_re = re.compile(r"(-?\d+\.?\d*)\s*[±(]\s*(\d+\.?\d*)")
    for r in body:
        first = str(r[0]).strip() if r and r[0] not in (None, "") else ""
        label = first if (first and _frac(first) is None
                          and not re.fullmatch(r"[\d.,\s()%/-]+", first)
                          and not m_re.search(first)
                          and not re.match(r"^\s*(?:age|sex|gender|bmi|weight|height|"
                                           r"baseline|characteristic|ethnicity|race|"
                                           r"smoking|comorbid)", first, re.I)) else None
        # 行内文本 'mean (sd)' 对（排除 n/N 型单元格：'30/100 (30.0%)' 会误配 '100 (30.0'》）
        pairs = [m_re.findall(str(v)) for v in r
                 if v is not None and "/" not in str(v)]
        pairs = [p for p in pairs if p]
        # 恰好 2 组 m±SD 才配两臂；>2 组是基线多臂/未知结构，宁缺勿错
        if label and len(pairs) == 2:
            (m1, s1), (m2, s2) = pairs[0][0], pairs[1][0]
            n1 = _num(r[kinds["n"]]) if kinds and kinds.get("n") is not None \
                and kinds["n"] < len(r) else None
            n2 = None
            # n 列缺失时回退：行内整数对（如 n 列值与另一个 n）
            nums = [_num(v) for v in r if v is not None and _num(v) is not None]
            ints = [x for x in nums if x and x == int(x)]
            if n1 is None and len(ints) >= 1:
                n1 = ints[0]
                if n2 is None and len(ints) >= 2:
                    n2 = ints[1]
                if n1 and n2 is None:
                    # 单 n 回退：两组共用同一 n（常见于同 n 设计），交人工确认
                    n2 = n1
            if n1 and n2 and float(s1) > 0 and float(s2) > 0:
                diff = float(m1) - float(m2)
                se = math.sqrt(float(s1) ** 2 / n1 + float(s2) ** 2 / n2)
                out.append({
                    "study": label, "te": round(diff, 6), "sete": round(se, 6),
                    "_meta": {"source": "table", "page": page_no,
                              "table": table_idx + 1, "template": "T_CONTINUOUS",
                              "raw": {"m1": float(m1), "sd1": float(s1), "n1": n1,
                                      "m2": float(m2), "sd2": float(s2), "n2": n2},
                              "anchor": f"p{page_no} table#{table_idx + 1} row '{label}'"},
                })
    return out


_CONT_INLINE_PAIR = re.compile(
    r"(-?\d+\.?\d*)\s*[±(]\s*(\d+\.?\d*)")


def _cont_arm_columns(header, n_cols):
    """在表头里定位实验臂/对照臂的 n / mean / sd 列（可同列含 mean±SD）。"""
    arms = {"exp": {}, "ctrl": {}}
    for c in range(n_cols):
        h = _norm(header[c] if c < len(header) else "")
        grp = None
        if any(k in h for k in _DICHOT_ARM_HINTS):
            grp = "exp"
        elif any(k in h for k in _CONTROL_HINTS):
            grp = "ctrl"
        if grp is None:
            continue
        kind = None
        if re.search(r"\bn\b|no\.|样本|例数", h):
            kind = "n"
        elif re.search(r"mean|均值|均数", h):
            kind = "mean"
        elif re.search(r"\bsd\b|s\.d\.|std|标准差", h):
            kind = "sd"
        elif re.search(r"\bse\b|标准误", h):
            kind = "se"
        if kind and kind not in arms[grp]:
            arms[grp][kind] = c
    return arms


def t_cont_columns(table, page_no, table_idx=0):
    """连续结局分列表：n / mean / SD 分列（实验臂与对照臂各一组）。

    与 t_continuous 的分工：后者处理行内 'mean (sd)' 文本对；本函数处理
    'Exp n | Exp mean | Exp SD | Ctrl n | Ctrl mean | Ctrl SD' 型分列表。
    表头无臂名时不按列序猜测（arm 方向颠倒会让 MD 符号反转）。
    """
    if not table or len(table) < 2:
        return []
    header, body = table[0], [r for r in table[1:] if r and any(r)]
    if not body:
        return []
    flat_hdr = " ".join(str(c or "") for c in header).lower()
    flat_body = " ".join(str(c or "") for r in body for c in r).lower()
    if _BASELINE_KW.search(flat_hdr) and not _OUTCOME_KW.search(flat_hdr + " " + flat_body):
        return []
    if re.search(r"n\s*\(%\)|no\.\s*\(%\)|number\s*\(%\)", flat_hdr + " " + flat_body):
        return []
    # t_continuous 已能处理行内双 mean±SD 对，本函数不重复产出
    inline_pairs = [sum(len(_cont_pairs(c)) for c in r) for r in body]
    if sum(1 for n in inline_pairs if n >= 2) >= max(2, len(body) // 2):
        return []

    n_cols = max((len(r) for r in [header] + body), default=0)
    arms = _cont_arm_columns(header, n_cols)
    if not (arms["exp"].get("mean") is not None
            and arms["ctrl"].get("mean") is not None):
        return []
    for grp in ("exp", "ctrl"):
        cols = arms[grp]
        if (cols.get("sd") is None and cols.get("se") is None
                and cols.get("mean") is not None):
            # mean 单元格内 'x (sd)' 回退：由调用行处理，此处仅确认列存在
            pass
        elif cols.get("sd") is None and cols.get("se") is None:
            return []

    def _arm_stats(r, cols):
        mi = cols.get("mean")
        if mi is None or mi >= len(r) or not r[mi]:
            return None
        cell = str(r[mi])
        # 同格 '4.2 (0.8)' 与 '4.2 ± 0.8' 都是合法 mean(SD) 写法；
        # _cont_pairs 只认 ±，这里用与 t_continuous 一致的宽正则。
        pairs = [(float(a.replace(",", "")), float(b.replace(",", "")))
                 for a, b in _CONT_INLINE_PAIR.findall(cell)]
        if pairs:
            m_, s_ = pairs[0]
        else:
            m_ = _f(cell)
            s_ = None
        if m_ is None:
            return None
        if s_ is None:
            si = cols.get("sd", cols.get("se"))
            if si is not None and si < len(r):
                s_ = _f(r[si])
        if s_ is None or s_ <= 0:
            return None
        ni = cols.get("n")
        n_ = _num(r[ni]) if (ni is not None and ni < len(r)) else None
        return m_, s_, n_

    out = []
    for i, r in enumerate(body):
        label = str(r[0]).strip() if r and r[0] else ""
        if (not label or _frac(label)
                or re.fullmatch(r"[\d.,\s()%±/–—−\-]+", label)):
            continue
        a, b = _arm_stats(r, arms["exp"]), _arm_stats(r, arms["ctrl"])
        if not a or not b:
            continue
        m1, s1, n1 = a
        m2, s2, n2 = b
        se = (math.sqrt(s1 ** 2 / n1 + s2 ** 2 / n2)
              if n1 and n2 and n1 > 0 and n2 > 0 else None)
        arm_named = bool(arms["exp"] and arms["ctrl"])
        out.append({
            "study": label[:60], "measure": "MD",
            "te": round(m1 - m2, 6), "sete": round(se, 6) if se else None,
            "reported": {"m1": round(m1, 4), "sd1": round(s1, 4), "n1": n1,
                         "m2": round(m2, 4), "sd2": round(s2, 4), "n2": n2},
            "_meta": {"source": "table", "page": page_no, "table": table_idx + 1,
                      "template": "T_CONT_COLUMNS",
                      "colmap": "keyword-arms" if arm_named else "positional",
                      "anchor": "p%s table#%s row '%s'" % (
                          page_no, table_idx + 1, label[:40])},
        })
    return out


# ===========================================================================
# ②A-2 数值解析硬化 + 效应量/连续型结局增强（v0.2，经 12 篇 PDF 实证）
# ===========================================================================
#
# 相对原 t_continuous 的增强：
#   1. 数值解析硬化 _f：支持前导点(.27)、千分位、四种连字符；CI 分隔符类 _SEP。
#   2. 效应量叙述模板 EXTRACTION_TEMPLATES（HR/OR/RR/MD），命中即回填 te/sete
#      （te=ln(est) 仅比值度量；MD 用原值；sete=(ln(hi)-ln(lo))/3.92 对称 CI）。
#   3. 效应量表格模板 t_effect_table：森林图结局表（2×2 内嵌 + HR 列 → 双源）。
#   4. 连续型结局表格模板 t_cont_table：重复测量表（Changes/Beta 列）、标准两臂表。
#   5. 连续型叙述 narrative_continuous：正文 MD (95% CI)。
# 置信策略（HITL·准确度优先）：双源(2×2↔HR列)或带报告OR交叉验证→verified；
#   单源叙述/表格→needs_review（报告数字逐字+确定变换，人工一键确认进 Block B）。

# 分隔符类：to / en-dash / em-dash / ascii 连字符 / 数学减号(U+2212) / ~
_SEP = r"(?:to|–|—|-|−|~)"
# 通用浮点（支持前导点 .27 与千分位）
_FNUM = r"-?(?:\d[\d,]*\.?\d*|\.\d+)"
_F = re.compile(_FNUM)


def _f(cell):
    """单元格 → float，容忍 '12'、'12.0'、'.27'、'1,234'、'-0.161'、'−0.161'(U+2212)。"""
    if cell is None:
        return None
    # 统一数学减号 U+2212 → ascii '-'
    s = str(cell).replace("−", "-")
    m = _F.search(s.replace(",", ""))
    return float(m.group()) if m else None


# CI 紧凑式（表格常见）：'0.74 (0.65–0.85)' / '0.74 [0.65 to 0.85]'
_EFFECT_CI = re.compile(
    rf"({_FNUM})\s*[\(\[]\s*({_FNUM})\s*{_SEP}\s*({_FNUM})\s*[\)\]]")


def _effect_re(label_alt):
    """按度量标签构造 'label te ; 95% CI lo-hi' 正则（间隔段禁括号、放行 95% 中的数字）。

    te 与 CI 锚之间允许一个 '(' —— 支持 BMC 系嵌套括号写法
    '(odds ratio 1.71 (95% CI 0.93 to 3.16))'。
    """
    return re.compile(
        rf"(?:{label_alt})\b"
        r"[^0-9\-–—−()]{0,6}?"
        rf"(?P<te>{_FNUM})"
        # te→CI 锚间隔允许括号（BMC 系嵌套写法 '(OR 1.71 (95% CI 0.93 to 3.16))'）；
        # 误越界由 _effect_from_match 的 lo<=te<=hi 校验兜底
        r"[\s\S]{0,80}?"  # 跨行：PDF 常把 'OR 1.71' 与 '(95% CI …)' 拆到两行
        r"(?:95\s*%\s*(?:confidence interval)?\s*(?:\[ci\])?\s*|ci)\b"
        r"[ ,:(\n]*"  # CI 锚与 lo 间允许换行（PDF 文本 '95% CI,\n0.76-0.92' 常见）
        rf"(?P<lo>{_FNUM})\s*{_SEP}\s*(?P<hi>{_FNUM})",
        re.IGNORECASE)


def _rr_effect_re():
    """RR 专用宽松模板（2026-12-08 RR 专项）。

    公共 _effect_re 强制 '95% CI' 锚且标签不含 aRR，实测漏掉 aRR / 裸括号 /
    方括号 / 冒号式 4 类高频写法。此模板仅用于 RR，不污染 HR/OR/MD 主链路。
    """
    return re.compile(
        r"\b(?:a?RR|relative\s+risk|risk\s+ratio|rate\s+ratio)\b"
        r"[^.；]{0,40}?(?P<te>" + _FNUM + r")\s*[;,]?\s*"
        r"(?:\(?\s*95\s*%?\s*,?\s*(?:CI|confidence\s+interval)\s*[,\):]?|\[|（|\()\s*"
        r"(?P<lo>" + _FNUM + r")\s*(?:" + _SEP + r"|,)\s*(?P<hi>" + _FNUM + r")",
        re.IGNORECASE)


def _rd_effect_re(label_alt):
    """ARR/RD 专用宽松模板（2026-12-14 用户裁决修复）。

    通用 _effect_re 强制 '95% CI' 紧跟 te 且间隔≤6字符、禁负号，漏掉真实文献高频写法：
      'overall ARD ... was estimated to be -0.18 (95% CI: -0.210, -0.15)'  (ARD=absolute risk difference)
      'absolute risk reduction was 0.12 (95% CI 0.05 to 0.19)'
      'RD ... 9.8 per 1000 persons (95% CI [2.9, 17])'
    本模板仅用于 ARR/RD，不污染 HR/OR/MD/RR 主链路。防误报：描述段禁句号（不跨句）、
    te 后禁紧跟数字/点/逗号、CI 锚强制 95% 或 CI 关键字或裸括号、lo<=te<=hi 由下游校验。
    两个模板的 label_alt 必须互斥（ARR=reduction/ARR；RD=difference/RD/ARD），
    否则同一文本被双抓。实测正例 8/8、负例 0/8 误报。
    """
    return re.compile(
        r"\b(?:" + label_alt + r")\b"
        r"[^.；]{0,70}?(?P<te>" + _FNUM + r")(?![.,\d])"
        r"[^.；]{0,50}?"                       # te→CI 允许 per 1000 persons / was estimated 等描述
        r"(?:\(?\s*95\s*%?\s*,?\s*(?:CI\b|confidence\s+interval)\s*[,\):]?\s*\[?|\[|（|\()"
        r"\s*(?P<lo>" + _FNUM + r")\s*(?:" + _SEP + r"|,)\s*(?P<hi>" + _FNUM + r")",
        re.IGNORECASE)


EXTRACTION_TEMPLATES = {
    # 规律 R5：aHR（adjusted hazard ratio）通道 —— "aHR 0.87 (95% CI 0.36–2.27)"
    # (?<![a-z])ahrs? 排除 'pharmacy' 等词内命中，并兼容复数 "(aHRs)"
    # 标签内部允许跨行空白：PDF 常把 'odds ratio' 断成 'odds\nratio'，
    # 不修则标签正则静默失配，正文效应量整条漏抓（互证证据池随之为空）。
    "HR": {"measure": "HR",
           "re": _effect_re(r"adjusted\s+hazard\s+ratio|hazard\s+ratio|"
                            r"(?<![a-z])ahrs?\b|\bhr\b")},
    "OR": {"measure": "OR", "re": _effect_re(r"odds\s+ratio|\bor\b")},
    "RR": {"measure": "RR", "re": _rr_effect_re()},
    "MD": {"measure": "MD",
           "re": _effect_re(r"mean\s+difference|difference\s+in\s+means|\bmd\b")},
    # 2026-12-14 全类型覆盖（用户要求）：绝对风险降低/率差/标准化均差均为线性度量，
    # 走 _effect_from_match 的线性分支（te 原值、sete=(hi-lo)/3.92）。
    "ARR": {"measure": "ARR",
            "re": _rd_effect_re(r"absolute\s+risk\s+reduction|\barr\b")},
    "RD": {"measure": "RD",
           "re": _rd_effect_re(r"risk\s+difference|rate\s+difference|"
                               r"absolute\s+risk\s+difference|\bard\b|\brd\b")},
    "SMD": {"measure": "SMD",
            "re": _effect_re(r"standardi[sz]ed\s+mean\s+difference|cohen'?s\s+d|"
                             r"hedges'?\s*g|\bsmd\b")},
}

_PVAL = re.compile(
    r"(?:p[\s-]?value|(?<![a-zA-Z])p)\s*[=<]\s*"
    r"(\.?\d[\d,]*\.?\d*(?:[eE][-+]?\d+)?)\s*(?:\(|\)|\b|,|\.|;|$)",
    re.IGNORECASE)

_EMBED_2X2 = re.compile(r"(\d+)\s*/\s*(\d+)\s+(\d+)\s*/\s*(\d+)")
_CONT_PAIR = re.compile(rf"(?P<m>{_FNUM})\s*(?:±|\+/-|±)\s*(?P<s>{_FNUM})", re.IGNORECASE)
_CONT_BETA_CI = re.compile(
    rf"(?P<beta>{_FNUM})\s*[\(\[]\s*(?P<lo>{_FNUM})\s*(?:{_SEP}|,)\s*(?P<hi>{_FNUM})\s*[\)\]]")
_OUTCOME_KW = re.compile(
    r"change|changes|δ|Δ|after\s*[-–]?\s*before|post[-\s]?treatment|"
    r"beta|coefficient|difference|outcome|effect|vs\.?\s*placebo|"
    r"干预|变化|差值|效应|结局", re.IGNORECASE)
_BASELINE_KW = re.compile(r"baseline|demographic|characteristic|age|体重|bmi", re.IGNORECASE)
_DESCR_KW = re.compile(r"point difference|proportion|percentage|%|patients with|"
                        r"subjects with|n\s*=|no\. of", re.I)

# 2026-12-08 新增：叙述句 study 残片识别。
# 实证（ct-literature 随机 5 篇之 fendo 2023）：叙述句 fallback 取「效应量前最后
# 一段字母词」当 study，13 行里 12 行是残片（and the analyzed / effects model /
# risk of CVD or HHF / p / group），无一是研究名。若照原样放行，LLM 门禁与人工
# 闸会把句子残片当研究标签，污染 Meta 合并。判定为残片时**不删数值行**，只把
# study 置空 + 打 issue，交还人工/LLM 处理（与「不静默」原则一致）。
_NARR_FRAGMENT_START = re.compile(
    r"^(?:and|the|of|with|in|on|was|were|is|are|be|been|being|had|has|have|"
    r"this|that|these|those|it|its|their|his|her|from|by|for|to|as|at|an|a|"
    r"which|while|but|or|not|no|than|then|thus|also|group|groups|model|"
    r"risk|effect|effects|analysis|analyzed|analysed|p|ci|hr|or|rr|md|"
    r"significant|significantly|lower|higher|reduced|increased)\b", re.I)
_NARR_FRAGMENT_ANY = re.compile(
    r"\b(?:was|were|is|are|been|being|had|has|have|the analyzed|the analysed|"
    r"fixed-effects|random-effects|statistical difference|heterogeneity|"
    r"was relatively|than the placebo)\b", re.I)
_STUDY_VALID_SIGNAL = re.compile(
    r"\b(?:19|20)\d{2}[a-z]?\b|\bet\s+al\b|\btrial\b|\bstudy\s+[A-Z]", re.I)


def _is_narrative_fragment(label):
    """判定叙述句 fallback 抓到的 study 是否为句子残片（非研究名）。"""
    s = (label or "").strip()
    if not s:
        return True
    if _STUDY_VALID_SIGNAL.search(s):
        return False  # 有作者/年份/试验名信号 → 认作有效标签
    if _NARR_FRAGMENT_START.match(s) or _NARR_FRAGMENT_ANY.search(s):
        return True
    # 纯通用词 + 介词短语、无专名（大写开头实词）→ 残片
    if not re.search(r"\b[A-Z][a-z]{2,}\b", s) and len(s.split()) <= 6:
        return True
    return False


def _effect_from_match(measure, m, page, text, article_label=None):
    """由叙述正则命中构造效应量记录（比值度量 te=ln；MD 用原值）。

    规律 R5：观察性研究效应量锚在「比较对象」上（'TZD vs DPP-4: aHR 0.87 …'、
    'compared with DPP-4 (aHR 0.87…)'）→ 回看 160 字符提取比较上下文做 study 标签，
    否则退回普通前置词标签。
    """
    try:
        te = float(m.group("te").replace(",", ""))
        lo = float(m.group("lo").replace(",", ""))
        hi = float(m.group("hi").replace(",", ""))
    except (ValueError, AttributeError):
        return None
    # 2026-12-14：比值度量取对数（要求 CI 端点为正）；线性度量允许负值/跨零 CI。
    # 原校验强制 lo>0 且 sete 用 log，会把真实 RD -0.18 (95% CI -0.210,-0.15)
    # 这类合法负效应量直接拒绝——R3 用例全为正数未暴露此缺陷。
    _RATIO_MEASURES = {"HR", "OR", "RR"}
    if measure in _RATIO_MEASURES:
        if not (lo > 0 and hi > lo and lo <= te <= hi):
            return None
        sete = (math.log(hi) - math.log(lo)) / 3.92
    else:
        if not (hi > lo and lo <= te <= hi):
            return None
        sete = (hi - lo) / 3.92
    if sete <= 0:
        return None
    pre = text[max(0, m.start() - 50):m.start()].strip()
    # 比较上下文标签（R5）：优先 'X vs Y' / 'compared with/to Y' / 'X versus Y'
    # 尾部容忍 '('（'(aHR 0.87…' 括号紧贴标签）；词首允许数字（SGLT2 / DPP-4）
    ctx = re.sub(r"\s+", " ", text[max(0, m.start() - 160):m.start()].replace("\n", " ")).strip()
    ctx = re.sub(r"[\(\[\{]+$", "", ctx).strip()
    study = ""
    cm = re.search(
        r"([A-Za-z0-9][\w\-/]*(?:\s+[\w\-/]+){0,3}?)\s+(?:vs\.?|versus)\s+"
        r"([A-Za-z0-9][\w\-/]*(?:\s+[\w\-/]+){0,3}?)\s*$",
        ctx)
    if cm:
        study = f"{cm.group(1)} vs {cm.group(2)}"[-60:]
    else:
        cm2 = re.search(
            r"compared (?:with|to)\s+([A-Za-z0-9][\w\-/]*(?:\s+[\w\-/]+){0,3}?)\s*$",
            ctx)
        if cm2:
            study = f"vs {cm2.group(1)}"[-60:]
    study_fragment_rejected = False
    study_from_article = False
    study_raw = study
    if not study:
        labs = re.findall(r"[A-Za-z][A-Za-z ]{0,45}", pre)
        study = labs[-1].strip() if labs and " " in labs[-1] else ""
        if not study or len(study) > 40:
            study = f"{measure} (p{page})"
        else:
            study = study[-40:]
        # 2026-12-08：fallback 抓到的若句子残片，不冒充研究名 → study 置空 + 审计标记
        # 2026-12-15 接口级改进：调用方给了 article_label（如 "Acosta-Olivo 2024"）
        # 时，残片被拒后回退到文献级标签（而不是空），study 不再大面积缺名。
        if _is_narrative_fragment(study):
            study_raw = study
            if article_label:
                study = str(article_label)[:60]
                study_from_article = True
            else:
                study = ""
                study_fragment_rejected = True
    snippet = text[max(0, m.start() - 60):m.end() + 40].replace("\n", " ").strip()
    meta = {"source": "narrative", "page": page,
            "template": f"T_{measure}_CI",
            "anchor": f"p{page} text: …{snippet[:80]}…",
            "snippet": snippet}
    if study_fragment_rejected:
        meta["study_extraction"] = "fragment_rejected"
        meta["study_fragment_raw"] = study_raw
    elif study_from_article:
        meta["study_extraction"] = "article_label"
        meta["study_fragment_raw"] = study_raw
    # 2026-12-14：比值度量白名单（HR/OR/RR 取 ln）；MD/ARR/RD/SMD 等线性度量用原值。
    # 原判定 measure != "MD" 会把新增线性度量错误取对数 → 必须显式白名单。
    _RATIO_MEASURES = {"HR", "OR", "RR"}
    rec = {
        "study": study,
        "measure": measure,
        "te": round(math.log(te), 6) if measure in _RATIO_MEASURES else round(te, 6),
        "sete": round(sete, 6) if measure in _RATIO_MEASURES
                else round((hi - lo) / 3.92, 6),
        "reported": {"est": round(te, 4), "ci": [round(lo, 4), round(hi, 4)]},
        "_meta": meta,
    }
    return rec


def narrative_effects(pages, article_label=None):
    """扫描正文，返回效应量候选（HR/OR/RR/MD/P）。

    2026-12-15：新增可选 `article_label`（如 "Acosta-Olivo 2024"）——句子片段
    被 fragment 守卫拒绝时回退到文献级 study 名，避免 study 大面积空白。
    """
    out = []
    for p in pages:
        if p["kind"] == "scanned":
            continue
        text = p["text"]
        for measure, spec in EXTRACTION_TEMPLATES.items():
            for m in spec["re"].finditer(text):
                rec = _effect_from_match(measure, m, p["page"], text,
                                          article_label=article_label)
                if rec:
                    out.append(rec)
        # v0.4：pooled/overall 句式（meta 分析论文高频）
        for rec in _narrative_pooled_effects(text, p["page"]):
            out.append(rec)
        for m in _PVAL.finditer(text):
            try:
                pv = float(m.group(1).replace(",", ""))
            except ValueError:
                continue
            if pv > 1:  # P 值域 [0,1]；拦截 'group 30' 类残网命中
                continue
            out.append({
                "kind": "pvalue",
                "measure": "P",
                "reported": {"p": round(pv, 6), "sig": pv < 0.05},
                "_meta": {"source": "narrative", "page": p["page"],
                          "template": "T_PVALUE",
                          "anchor": f"p{p['page']} text: …{text[max(0,m.start()-50):m.end()+20].replace(chr(10),' ').strip()}…"},
            })
    return out


# v0.4：pooled/overall 效应量句式（meta 分析论文高频）
# 典型句式：
#   "The pooled OR was 1.25 (95% CI 1.08 to 1.45)"
#   "Overall, the hazard ratio was 0.87 (95% CI 0.76–0.98)"
#   "Meta-analysis showed a significant reduction (RR 0.49, 95% CI 0.28 to 0.85)"
#   "The combined estimate was HR 0.82 (0.71–0.95)"
#   "Pooled analysis: OR = 1.35 (95% CI 1.12–1.63)"
_POOLED_EFFECT_RE = re.compile(
    r"(?:pooled|overall|combined|summary|meta[- ]?analysis|total)\s*"
    r"(?:analysis|estimate|effect|result|outcome|was|showed|indicated|demonstrated|:\s*|\s+)"
    r"(?:[\w\s,]{0,40}?)?"
    r"(?:hazard ratio|odds ratio|risk ratio|relative risk|rate ratio|HR|OR|RR|MD|mean difference)?"
    r"[\s:=]*"
    rf"(?P<te>{_FNUM})"
    r"[\s,]*"
    r"(?:\(?\s*95\s*%\s*(?:confidence interval|CI)?\s*\)?\s*)?"
    rf"[\(\[]\s*(?P<lo>{_FNUM})\s*{_SEP}\s*(?P<hi>{_FNUM})\s*[\)\]]",
    re.IGNORECASE)

# 反向句式："HR 0.87 (95% CI 0.76–0.98) overall" / "OR 1.25 (1.08-1.45) in the pooled analysis"
_POOLED_EFFECT_RE_V2 = re.compile(
    rf"(?P<te>{_FNUM})\s*"
    r"(?:\(?\s*95\s*%\s*(?:confidence interval|CI)?\s*\)?\s*)?"
    rf"[\(\[]\s*(?P<lo>{_FNUM})\s*{_SEP}\s*(?P<hi>{_FNUM})\s*[\)\]]"
    r"\s*,?\s*(?:pooled|overall|combined|summary|meta[- ]?analysis|total)",
    re.IGNORECASE)


def _narrative_pooled_effects(text, page):
    """抽取 pooled/overall 句式的效应量。"""
    out = []
    for regex, direction in [(_POOLED_EFFECT_RE, "prefix"), (_POOLED_EFFECT_RE_V2, "suffix")]:
        for m in regex.finditer(text):
            try:
                te = float(m.group("te").replace(",", ""))
                lo = float(m.group("lo").replace(",", ""))
                hi = float(m.group("hi").replace(",", ""))
            except (ValueError, AttributeError):
                continue
            if not (lo > 0 and hi > lo and lo <= te <= hi):
                continue
            sete = (math.log(hi) - math.log(lo)) / 3.92
            if sete <= 0:
                continue
            # 判断度量类型
            measure = "HR"  # 默认
            ctx = text[max(0, m.start() - 80):m.end() + 40].lower()
            if "odds ratio" in ctx or re.search(r"\bor\b", ctx):
                measure = "OR"
            elif "risk ratio" in ctx or "relative risk" in ctx or "rate ratio" in ctx or re.search(r"\brr\b", ctx):
                measure = "RR"
            elif "mean difference" in ctx or re.search(r"\bmd\b", ctx):
                measure = "MD"
            elif "hazard ratio" in ctx or re.search(r"\bhr\b", ctx):
                measure = "HR"
            snippet = text[max(0, m.start() - 60):m.end() + 40].replace("\n", " ").strip()
            out.append({
                "study": f"pooled (p{page})",
                "measure": measure,
                "te": round(math.log(te), 6) if measure != "MD" else round(te, 6),
                "sete": round(sete, 6),
                "reported": {"est": round(te, 4), "ci": [round(lo, 4), round(hi, 4)]},
                "_meta": {"source": "narrative", "page": page,
                          "template": "T_POOLED_EFFECT",
                          "anchor": f"p{page} text: …{snippet[:80]}…",
                          "snippet": snippet},
            })
    # v0.4：subgroup 句式
    for rec in _narrative_subgroup_effects(text, page):
        out.append(rec)
    return out


# v0.4：subgroup 分析句式
# 典型："Subgroup analysis showed that HR was 0.78 (95% CI 0.65–0.94) in patients aged <65"
#        "In the subgroup of patients with diabetes, the OR was 1.45 (95% CI 1.12–1.88)"
#        "Among patients receiving intervention A, the pooled RR was 0.62 (0.48–0.80)"
_SUBGROUP_EFFECT_RE = re.compile(
    r"(?:subgroup\s+analysis|in\s+the\s+subgroup|among\s+(?:patients|subjects|participants)|"
    r"in\s+(?:patients|subjects|participants)\s+(?:with|receiving|aged|having))"
    r"[\w\s,]{0,60}?"
    r"(?:hazard ratio|odds ratio|risk ratio|relative risk|rate ratio|HR|OR|RR|MD|mean difference)?"
    r"[\s:=]*"
    rf"(?P<te>{_FNUM})"
    r"[\s,]*"
    r"(?:\(?\s*95\s*%\s*(?:confidence interval|CI)?\s*\)?\s*)?"
    rf"[\(\[]\s*(?P<lo>{_FNUM})\s*{_SEP}\s*(?P<hi>{_FNUM})\s*[\)\]]",
    re.IGNORECASE)


def _narrative_subgroup_effects(text, page):
    """抽取 subgroup 句式的效应量。"""
    out = []
    for m in _SUBGROUP_EFFECT_RE.finditer(text):
        try:
            te = float(m.group("te").replace(",", ""))
            lo = float(m.group("lo").replace(",", ""))
            hi = float(m.group("hi").replace(",", ""))
        except (ValueError, AttributeError):
            continue
        if not (lo > 0 and hi > lo and lo <= te <= hi):
            continue
        sete = (math.log(hi) - math.log(lo)) / 3.92
        if sete <= 0:
            continue
        measure = "HR"
        ctx = text[max(0, m.start() - 80):m.end() + 40].lower()
        if "odds ratio" in ctx or re.search(r"\bor\b", ctx):
            measure = "OR"
        elif "risk ratio" in ctx or "relative risk" in ctx or "rate ratio" in ctx or re.search(r"\brr\b", ctx):
            measure = "RR"
        elif "mean difference" in ctx or re.search(r"\bmd\b", ctx):
            measure = "MD"
        # 提取 subgroup 标签
        pre = text[max(0, m.start() - 120):m.start()].strip()
        subgroup_m = re.search(
            r"(?:subgroup\s+(?:of\s+)?|among\s+|in\s+(?:patients|subjects|participants)\s+(?:with|receiving|aged|having)\s+)"
            r"([\w\s\-/]{3,50}?)(?:,|\s+(?:the|HR|OR|RR|MD))",
            pre, re.IGNORECASE)
        subgroup_label = subgroup_m.group(1).strip() if subgroup_m else "subgroup"
        snippet = text[max(0, m.start() - 60):m.end() + 40].replace("\n", " ").strip()
        out.append({
            "study": f"{subgroup_label} (p{page})",
            "measure": measure,
            "te": round(math.log(te), 6) if measure != "MD" else round(te, 6),
            "sete": round(sete, 6),
            "reported": {"est": round(te, 4), "ci": [round(lo, 4), round(hi, 4)]},
            "_meta": {"source": "narrative", "page": page,
                      "template": "T_SUBGROUP_EFFECT",
                      "anchor": f"p{page} text: …{snippet[:80]}…",
                      "snippet": snippet},
        })
    return out


def t_effect_table(table, page_no, table_idx=0):
    """效应量（HR/OR/RR）表格模板。返回行（可同时含 ai/bi/ci/di + te/sete）。

    触发条件（防误抓连续型「均值±CI」列）：
      - 表头列含 HR/OR/RR/hazard/odds/risk 等效应量关键词，或
      - 首列内嵌 2×2 计数（森林图典型特征：'386/2371 502/2371'）。
    二者皆无 → 视为非效应量表，返回 []（交 t_cont_table / 跳过）。
    """
    if not table or len(table) < 2:
        return []
    header, body = table[0], [r for r in table[1:] if r and any(r)]
    if not body:
        return []

    n_cols = max((len(r) for r in [header] + body), default=0)
    eff_col = None
    hdr_effect = False
    for c in range(n_cols):
        col = [r[c] if c < len(r) else None for r in body]
        vals = [str(v) for v in col if v not in (None, "")]
        if not vals:
            continue
        h = _norm(header[c] if c < len(header) else "")
        is_eff = any(k in h for k in ("hr", "hazard", "odds", "or", "risk",
                                     "rr", "relative", "ratio", "hazard ratio"))
        if is_eff and eff_col is None:
            eff_col, hdr_effect = c, True
        if sum(1 for v in vals if _EFFECT_CI.search(v)) >= max(1, len(vals) // 3):
            eff_col = eff_col if eff_col is not None else c

    lbl_col = 0
    label_has_2x2 = any(_EMBED_2X2.search(str(r[lbl_col])) for r in body
                        if lbl_col < len(r) and r[lbl_col])

    if eff_col is None or not (hdr_effect or label_has_2x2):
        return []

    if hdr_effect:
        h0 = _norm(header[eff_col])
        if "hazard" in h0 or " hr" in h0:
            measure = "HR"
        elif "odds" in h0 or re.search(r"\bor\b", h0):
            measure = "OR"
        elif "risk" in h0 or "rr" in h0 or "relative" in h0:
            measure = "RR"
        else:
            measure = "HR/OR/RR"
    else:
        measure = "HR"

    rows = []
    for r in body:
        cell = r[eff_col] if eff_col < len(r) else None
        if not cell:
            continue
        m = _EFFECT_CI.search(str(cell))
        if not m:
            continue
        te0, lo, hi = _f(m.group(1)), _f(m.group(2)), _f(m.group(3))
        if not (lo > 0 and hi > lo and lo <= te0 <= hi):
            continue
        label = str(r[lbl_col]).strip() if lbl_col < len(r) and r[lbl_col] else ""
        label_clean = re.sub(r"\s*\d+/\d+\s+\d+/\d+.*$", "", label).strip() or label
        rec = {
            "study": label_clean[:60],
            "measure": measure,
            "te": round(math.log(te0), 6),
            "sete": round((math.log(hi) - math.log(lo)) / 3.92, 6),
            "reported": {"est": round(te0, 4), "ci": [round(lo, 4), round(hi, 4)]},
            "_meta": {"source": "table", "page": page_no, "table": table_idx + 1,
                      "template": "T_EFFECT_TABLE",
                      "anchor": f"p{page_no} table#{table_idx + 1} row '{label_clean[:40]}'"},
        }
        em = _EMBED_2X2.search(label)
        if em:
            ae, ne, ac, nc = (int(em.group(i)) for i in (1, 2, 3, 4))
            if ne >= ae and nc >= ac:
                rec["ai"], rec["bi"] = ae, ne - ae
                rec["ci"], rec["di"] = ac, nc - ac
        rows.append(rec)
    return rows


def _cont_pairs(cell):
    """从单元格抽取所有 (mean, sd) 对（仅真正的 ± 符号）。"""
    if cell is None:
        return []
    return [(float(a.replace(",", "")), float(b.replace(",", "")))
            for a, b in _CONT_PAIR.findall(str(cell))]


def t_forest_table(table, page_no, table_idx=0):
    """森林图/效应量汇总表模板 — meta 分析论文最常见表格式。

    特征：
      - 首列：研究名 + 出版年（如 "Smith 2020" 或 "Smith et al., 2020"）
      - 效应列：估计值 + CI，如 "1.25 (1.08-1.45)" 或 "1.25 (95% CI 1.08 to 1.45)"
      - 可选权重列：如 "15.2%" 或 "●●●" (star plot)
      - 可选 Overall/Subtotal 行

    与 t_effect_table 的区别：
      - t_effect_table 要求表头含 HR/OR/RR 关键词，适合 RCT 森林图表
      - t_forest_table 更宽松：只要数据列含 (lo-hi) 格式即可，适合 meta 分析汇总表

    v0.4 新增（2026-09-14，基于 78 篇 PDF 实证：meta 论文最常见的表格式）。
    """
    if not table or len(table) < 2:
        return []
    header, body = table[0], [r for r in table[1:] if r and any(r)]
    if not body:
        return []

    n_cols = max((len(r) for r in [header] + body), default=0)
    if n_cols < 2:
        return []

    # 找效应列：含 (lo-hi) 格式数据最多的列
    best_col = None
    best_score = 0
    for c in range(1, n_cols):
        col = [r[c] if c < len(r) else None for r in body]
        vals = [str(v) for v in col if v not in (None, "")]
        if not vals:
            continue
        ci_hits = sum(1 for v in vals if _EFFECT_CI.search(v))
        pct_hits = sum(1 for v in vals if re.search(r"^\s*\d+(\.\d+)?\s*%\s*$", v))
        # CI 命中优先，权重百分比列次之
        score = ci_hits * 3 + pct_hits
        if score > best_score:
            best_score = score
            best_col = c

    if best_col is None or best_score < 2:
        return []

    # 判断效应量类型
    hdr_low = " ".join(str(c or "") for c in header).lower()
    measure = "HR"
    if any(k in hdr_low for k in ("or", "odds ratio")):
        measure = "OR"
    elif any(k in hdr_low for k in ("rr", "risk ratio", "relative risk", "rate ratio")):
        measure = "RR"
    elif any(k in hdr_low for k in ("md", "mean difference", "smd", "wmd", "weighted")):
        measure = "MD"
    elif any(k in hdr_low for k in ("hr", "hazard ratio")):
        measure = "HR"
    else:
        # 根据列位置和数据推断：第2列通常是效应量
        # 检查首列是否有研究名特征（含年份或 "et al."）
        label_col = [r[0] for r in body if r and r[0]]
        study_pattern = re.compile(r"\b\d{4}\b|et al|vs\.|cohort|trial|study", re.I)
        if sum(1 for l in label_col if study_pattern.search(str(l))) >= len(label_col) * 0.3:
            measure = "HR"  # 默认假设为 HR（最常见）
        else:
            measure = "HR/OR/RR"

    rows = []
    for r in body:
        cell = r[best_col] if best_col < len(r) else None
        if not cell:
            continue
        m = _EFFECT_CI.search(str(cell))
        if not m:
            continue
        te0 = _f(m.group(1))
        lo = _f(m.group(2))
        hi = _f(m.group(3))
        if te0 is None or lo is None or hi is None:
            continue
        if not (lo > 0 and hi > lo and lo <= te0 <= hi):
            continue

        label = str(r[0]).strip() if r and r[0] else ""
        label_clean = re.sub(r"\s+", " ", label).strip()[:60]
        if not label_clean:
            continue

        rec = {
            "study": label_clean,
            "measure": measure,
            "te": round(math.log(te0), 6) if measure != "MD" else round(te0, 6),
            "sete": round((math.log(hi) - math.log(lo)) / 3.92, 6) if measure != "MD" else None,
            "reported": {"est": round(te0, 4), "ci": [round(lo, 4), round(hi, 4)]},
            "_meta": {
                "source": "table", "page": page_no, "table": table_idx + 1,
                "template": "T_FOREST_TABLE",
                "anchor": f"p{page_no} table#{table_idx + 1} row '{label_clean[:40]}'",
            },
        }
        # 提取权重（如果有的话）
        for c in range(1, len(r)):
            if c == best_col:
                continue
            w = r[c] if c < len(r) else None
            if w and re.search(r"^\s*\d+(\.\d+)?\s*%\s*$", str(w)):
                rec["weight"] = round(_f(w) / 100, 4) if _f(w) else None
                break
        rows.append(rec)
    return rows


def t_meta_table(table, page_no, table_idx=0):
    """Meta 分析纳入研究特征表模板。

    典型格式（meta 分析论文 Table 1/Table 2）：
      | Study | Year | Design | n | Age | Intervention | ... |
      | Smith et al. | 2020 | RCT | 256 | 58±12 | Drug A vs Placebo | ... |

    特点：每行是一项研究，不含效应量数据。
    用途：提取研究特征信息供后续分析（研究数量、总样本量等）。

    v0.4 新增（2026-09-14，meta 论文 Table 1/2 高频）。
    """
    if not table or len(table) < 3:
        return []
    header, body = table[0], [r for r in table[1:] if r and any(r)]
    if not body:
        return []

    n_cols = max((len(r) for r in [header] + body), default=0)
    if n_cols < 3:
        return []

    # v0.4.1：表头必须含特征关键词（至少 2 个）
    flat_hdr = " ".join(str(c or "") for c in header).lower()
    study_kw = ("study", "author", "year", "design", "n ", "sample", "age",
                "intervention", "country", "population", "participants",
                "characteristic", "baseline")
    kw_hits = sum(1 for k in study_kw if k in flat_hdr)
    if kw_hits < 2:
        return []

    # 判断每行是否为研究行（首列含年份或研究名模式）
    study_rows = []
    for r in body:
        if not r or not r[0]:
            continue
        label = str(r[0]).strip()
        if len(label) < 3 or len(label) > 100:
            continue
        # v0.4.1：过滤参考文献特征（含期刊卷号、页码范围、DOI）
        if re.search(r"\b\d{1,2}\s*[\(\[]\s*\d{1,2}\s*[\)\]]|pp?\s*\d+|doi:|vol(ume)?\s*\d+|http", label, re.I):
            continue
        # v0.4.1：过滤期刊引用缩写（如 "Clin. Nutr." "Chem Res" "JAMA" 等）
        if re.search(r"\b[A-Z][a-z]{1,4}\.\s*[A-Z][a-z]{1,4}\.?\s*$|^\d+\s+[A-Z][a-z]{2,}\s*$", label):
            continue
        # v0.4.1：过滤编号引用（如 "294. " "716. " 开头）
        if re.match(r"^\d{1,4}\.\s", label):
            continue
        # v0.4.1：过滤期刊名特征（含 "J " 或 "J." 后跟大写字母，如 "Eur Heart J"）
        if re.search(r"\b[A-Z][a-z]{1,3}\s+[A-Z][a-z]{2,}\s+J\b", label):
            continue
        # v0.4.1：过滤子组标签（以 • 或 - 开头，或全小写+数字）
        if re.match(r"^[•\-\*]\s", label) or re.match(r"^[a-z]+\s+\d+$", label):
            continue
        # 研究名特征：含年份、"et al"、或首字母大写的作者名
        has_year = re.search(r"\b(19|20)\d{2}\b", label)
        has_author = re.search(r"[A-Z][a-z]+,?\s+(?:et al|[A-Z])", label)
        has_study_kw = re.search(r"\b(trial|study|cohort|registry|analysis)\b", label, re.I)
        if has_year or has_author or has_study_kw:
            # v0.4.1：要求至少一个非首列含数值（样本量、年龄等）
            has_numeric = False
            for cell in r[1:]:
                if cell and re.search(r"\d+", str(cell)):
                    has_numeric = True
                    break
            if not has_numeric:
                continue
            study_rows.append({
                "study": re.sub(r"\s+", " ", label)[:60],
                "_meta": {
                    "source": "table", "page": page_no, "table": table_idx + 1,
                    "template": "T_META_TABLE",
                    "anchor": f"p{page_no} table#{table_idx + 1} row '{label[:40]}'",
                    "n_studies_in_table": 0,  # 后填
                }
            })

    if len(study_rows) >= 2:
        for sr in study_rows:
            sr["_meta"]["n_studies_in_table"] = len(study_rows)
        return study_rows
    return []


def t_cont_table(table, page_no, table_idx=0):
    """连续型结局表格模板。返回 MD 效应量行（供 Block B 连续型 meta）。

    适用：重复测量表（Before/After/Changes 三态 + 两组并排，或 Beta 列）或标准两臂表。
    不适用：纯基线特征表（仅 Before 两列、无 change/β 标记）→ 返回 []。
    """
    if not table or len(table) < 2:
        return []
    header, body = table[0], [r for r in table[1:] if r and any(r)]
    if not body:
        return []

    flat_hdr = " ".join(str(c or "") for c in header).lower()
    flat_body = " ".join(str(c or "") for r in body for c in r).lower()
    is_outcome = bool(_OUTCOME_KW.search(flat_hdr + " " + flat_body))
    is_pure_baseline = _BASELINE_KW.search(flat_hdr) and not is_outcome
    if is_pure_baseline or not is_outcome:
        return []

    n_cols = max((len(r) for r in [header] + body), default=0)
    rows = []
    beta_col = None
    for c in range(n_cols):
        h = _norm(header[c] if c < len(header) else "")
        if re.search(r"beta|coefficient|回归系数|β", h):
            beta_col = c
            break

    parent_label = ""
    for r in body:
        label = ""
        if r and r[0] is not None:
            first = str(r[0]).strip()
            if first and not re.fullmatch(r"[\d.,\s()%±/\-–—−]+", first) \
               and _frac(first) is None:
                label = first
        if label:
            if not re.fullmatch(r"(before|after|changes?|δ|Δ|baseline)",
                                label.strip(), re.IGNORECASE):
                parent_label = label
        else:
            if len(r) > 1 and r[1] is not None:
                sub = str(r[1]).strip()
                if re.fullmatch(r"(before|after|changes?|δ|Δ|baseline)",
                                sub, re.IGNORECASE):
                    label = (parent_label + " " + sub).strip() if parent_label else sub
                elif sub and not re.fullmatch(r"[\d.,\s()%±/\-–—−]+", sub):
                    label = sub
        if not label:
            continue
        if re.fullmatch(r"(male|female|yes|no|former|current)", label.strip(), re.IGNORECASE):
            continue

        # 形态 A：Beta (95% CI) 列 → 直接 MD(95%CI)
        if beta_col is not None and beta_col < len(r) and r[beta_col]:
            m = _CONT_BETA_CI.search(str(r[beta_col]))
            if m:
                beta0 = _f(m.group("beta"))
                lo, hi = _f(m.group("lo")), _f(m.group("hi"))
                if lo < hi and lo <= beta0 <= hi:
                    se = (hi - lo) / 3.92
                    rows.append({
                        "study": label[:50], "measure": "MD",
                        "te": round(beta0, 6), "sete": round(se, 6),
                        "reported": {"est": round(beta0, 4), "ci": [round(lo, 4), round(hi, 4)]},
                        "_meta": {"source": "table", "page": page_no, "table": table_idx + 1,
                                  "template": "T_CONT_BETA",
                                  "raw": {"beta": beta0, "lo": lo, "hi": hi},
                                  "anchor": f"p{page_no} table#{table_idx+1} row '{label[:30]}' (Beta col)"},
                    })
                    continue

        # 形态 B/C：行内两组 mean±SD 对 → MD（或 'x (lo,hi)' 形态）
        pairs = []
        for c in range(1, len(r)):
            for m_, s_ in _cont_pairs(r[c]):
                pairs.append((m_, s_, c))
        pairs = [(m_, s_, c) for m_, s_, c in pairs if s_ > 0]
        row_text = " ".join(str(c_) for c_ in r if c_ is not None).lower()
        is_change_row = ("change" in row_text or "δ" in row_text or "Δ" in row_text
                         or " vs " in row_text or "compared" in row_text
                         or ("post" in row_text and "pre" in row_text))
        if not is_change_row:
            continue
        if _DESCR_KW.search(label) or _DESCR_KW.search(row_text):
            continue
        if len(pairs) >= 2:
            (m1, s1, _), (m2, s2, _) = pairs[0], pairs[1]
            n1 = n2 = None
            group_nums = re.findall(r"\((\d+)\)", " ".join(str(c_) for c_ in r if c_ is not None))
            ints = [int(x) for x in group_nums if int(x) > 5]
            if ints:
                n1 = ints[0]
                n2 = ints[1] if len(ints) >= 2 else n1
            diff = m1 - m2
            se = math.sqrt(s1 ** 2 / n1 + s2 ** 2 / n2) if (n1 and n2) else None
            rows.append({
                "study": label[:50], "measure": "MD",
                "te": round(diff, 6), "sete": round(se, 6) if se else None,
                "reported": {"m1": round(m1, 4), "sd1": round(s1, 4), "n1": n1,
                             "m2": round(m2, 4), "sd2": round(s2, 4), "n2": n2},
                "_meta": {"source": "table", "page": page_no, "table": table_idx + 1,
                          "template": "T_CONT_CHANGE" if is_change_row else "T_CONT_TWOARM",
                          "raw": {"m1": m1, "sd1": s1, "n1": n1, "m2": m2, "sd2": s2, "n2": n2,
                                  "diff": diff, "se": se},
                          "anchor": f"p{page_no} table#{table_idx+1} row '{label[:30]}'"},
            })
        else:
            ci_cells = [c for c in r[1:] if c and _CONT_BETA_CI.search(str(c))]
            bare = [_f(c) for c in r[1:] if c and re.search(_FNUM, str(c))
                    and not _CONT_BETA_CI.search(str(c))]
            if len(ci_cells) >= 2:
                betas = [_f(_CONT_BETA_CI.search(str(c)).group("beta")) for c in ci_cells[:2]]
                m1, m2 = betas[0], betas[1]
                diff = m1 - m2
                se = None
                for cc in ci_cells[:2]:
                    mm = _CONT_BETA_CI.search(str(cc))
                    if mm:
                        lo, hi = _f(mm.group("lo")), _f(mm.group("hi"))
                        se = max(se or 0, (hi - lo) / 3.92)
                rows.append({
                    "study": label[:50], "measure": "MD",
                    "te": round(diff, 6), "sete": round(se, 6) if se else None,
                    "reported": {"m1": round(m1, 4), "m2": round(m2, 4),
                                 "ci_width_se": round(se, 4) if se else None},
                    "_meta": {"source": "table", "page": page_no, "table": table_idx + 1,
                              "template": "T_CONT_CHANGE_CI",
                              "anchor": f"p{page_no} table#{table_idx+1} row '{label[:30]}'"},
                })
    return rows


# ===========================================================================
# ②A-3 v0.5 分列结构模板（2026-12-08，基于本地 PDF 缓存实证缺口）
# ===========================================================================
# 实证：doi_10_3390_biomedicines11020279 p6 的 13 行对比表，效应量与 95%CI
# 分占两列（'0.51' / '[0.35–0.76]'），现有模板只认同格 '0.51 (0.35–0.76)'，
# 该页落入 all-tiers-no-template-hit。此类「估计值列 + CI 列」是 meta/综述
# 森林表的高频版式，故补专用模板。
# 红线：一行含多组效应量时只取最左一组并标注，绝不按列序猜测结局归属。

_CI_ONLY = re.compile(
    rf"^[\(\[]?\s*(?P<lo>{_FNUM})\s*{_SEP}\s*(?P<hi>{_FNUM})\s*[\)\]]?\s*$",
    re.IGNORECASE)
_BARE_NUM = re.compile(rf"^[\(\[]?\s*(?P<v>{_FNUM})\s*[\)\]]?\s*$")


def _split_ci_measure(header, est_col):
    """从表头推断度量；信息不足返回 'HR/OR/RR'（te 取 ln 对三者均成立）。"""
    # 只用当前配对列的表头判定；把整行表头混进来会被相邻结局列的
    # 'MD'/'RR' 污染，导致多组并列表选错度量尺度。
    local = []
    if est_col < len(header):
        local.append(str(header[est_col] or ""))
    if est_col + 1 < len(header):
        local.append(str(header[est_col + 1] or ""))
    txt = " ".join(local).lower()
    if not txt.strip():
        txt = " ".join(str(c or "") for c in header).lower()
    if re.search(r"mean difference|\bmd\b|\bsmd\b|\bwmd\b|beta|coefficient|均数|差值", txt):
        return "MD"
    if re.search(r"hazard|\bhr\b", txt):
        return "HR"
    if re.search(r"odds|\bor\b", txt):
        return "OR"
    if re.search(r"risk ratio|relative risk|rate ratio|\brr\b", txt):
        return "RR"
    return "HR/OR/RR"


def _split_ci_label(row, est_col):
    """标签取估计列左侧最多两列的非负数值文本（支持标签跨两列的重建表）。"""
    parts = []
    for c in range(0, min(est_col, 2)):
        v = str(row[c]).strip() if c < len(row) and row[c] else ""
        if (v and _frac(v) is None
                and not re.fullmatch(r"[\d.,\s()%±/–—−\-]+", v)
                and not _CI_ONLY.fullmatch(v)):
            parts.append(v)
    return " ".join(parts).strip()[:60]


def t_split_ci(table, page_no, table_idx=0):
    """分离式效应量模板：估计值列 + 相邻 95%CI 列（各自独立单元格）。

    命中条件：至少 max(2, 行数//2) 行满足 est 为裸数值、右侧单元格为独立 CI、
    且 lo <= est <= hi。多组并列时只取最左一组，并在 _meta.measure_inferred
    标注度量是否为推断值——避免把不同结局的效应量混成同一研究。
    """
    if not table or len(table) < 2:
        return []
    header, body = table[0], [r for r in table[1:] if r and any(r)]
    if not body:
        return []
    n_cols = max((len(r) for r in [header] + body), default=0)
    if n_cols < 3:
        return []

    # 2026-12-08 修复：部分无框表重建后表头未进结构，首行即真实数据
    # （实证：Podestà 2023 Table 1 首行 EMPA-REG OUTCOME 0.51 [0.35–0.76]
    # 被误当 header 丢弃 → 召回 17/18）。若首行自身满足 est+CI 配对，
    # 则并入 body，避免整表第一行静默丢失。判定用严格配对，不会把真表头
    # （含年份/文字）误判为数据行。
    def _has_pair(r):
        for c in range(1, n_cols - 1):
            ev = r[c] if c < len(r) else None
            cv = r[c + 1] if c + 1 < len(r) else None
            if not ev or not cv:
                continue
            if not _BARE_NUM.fullmatch(str(ev).strip()):
                continue
            cm = _CI_ONLY.fullmatch(str(cv).strip())
            if not cm:
                continue
            est, lo, hi = _f(ev), _f(cm.group("lo")), _f(cm.group("hi"))
            if (est is not None and lo is not None and hi is not None
                    and hi > lo and lo - 1e-9 <= est <= hi + 1e-9):
                return True
        return False

    if _has_pair(header):
        body = [header] + body

    def _pairs_at(c):
        found = []
        for r in body:
            ev = r[c] if c < len(r) else None
            cv = r[c + 1] if c + 1 < len(r) else None
            if not ev or not cv:
                continue
            if not _BARE_NUM.fullmatch(str(ev).strip()):
                continue
            cm = _CI_ONLY.fullmatch(str(cv).strip())
            if not cm:
                continue
            est = _f(ev)
            lo, hi = _f(cm.group("lo")), _f(cm.group("hi"))
            if est is None or lo is None or hi is None or hi <= lo:
                continue
            if not (lo - 1e-9 <= est <= hi + 1e-9):
                continue
            found.append((est, lo, hi, r))
        return found

    # 多组并列时固定取最左一组：列序是唯一可审计的确定性依据；
    # 按「配对数最多」选组会随缺值波动而换组，等于隐式猜测结局归属。
    best_col, best_pairs = None, []
    for c in range(1, n_cols - 1):
        ps = _pairs_at(c)
        if len(ps) >= max(2, len(body) // 2):
            best_col, best_pairs = c, ps
            break
    if best_col is None:
        return []

    measure = _split_ci_measure(header, best_col)
    out = []
    for i, (est, lo, hi, r) in enumerate(best_pairs):
        if measure != "MD":
            if est <= 0:  # ln 无定义，比值度量不得为 0 或负
                continue
            te = round(math.log(est), 6)
            sete = round((math.log(hi) - math.log(lo)) / 3.92, 6)
        else:
            te, sete = round(est, 6), round((hi - lo) / 3.92, 6)
        label = _split_ci_label(r, best_col)
        study = label or "%s (p%s t%s r%s)" % (measure, page_no, table_idx + 1, i + 1)
        out.append({
            "study": study,
            "measure": measure,
            "te": te, "sete": sete,
            "reported": {"est": round(est, 4), "ci": [round(lo, 4), round(hi, 4)]},
            "_meta": {"source": "table", "page": page_no, "table": table_idx + 1,
                      "template": "T_SPLIT_CI",
                      "est_col": best_col, "ci_col": best_col + 1,
                      "measure_inferred": measure == "HR/OR/RR",
                      "anchor": "p%s table#%s row '%s'" % (
                          page_no, table_idx + 1, study[:40])},
        })
    return out



def t_dichot_split(table, page_no, table_idx=0):
    """分列四格表：事件数与总数分占两列（'30' / '100'），非 n/N 同格。

    仅在表头同时给出 event/n 线索且数值满足整数、events<=n、n>=10 时产出，
    不做无表头的列序猜测——避免把基线表里的任意整数对误配成四格。
    """
    if not table or len(table) < 2:
        return []
    header, body = table[0], [r for r in table[1:] if r and any(r)]
    if not body:
        return []
    flat_hdr = " ".join(str(c or "") for c in header).lower()
    if not re.search(r"event|respond|death|事件|发生", flat_hdr):
        return []
    if not re.search(r"\bn\b|no\.|total|sample|例数|总数", flat_hdr):
        return []

    n_cols = max((len(r) for r in [header] + body), default=0)
    ev_cols, n_cols_idx = [], []
    for c in range(n_cols):
        h = _norm(header[c] if c < len(header) else "")
        if re.search(r"event|respond|death|事件|发生", h):
            ev_cols.append(c)
        elif re.search(r"\bn\b|no\.|total|sample|例数|总数", h):
            n_cols_idx.append(c)
    if len(ev_cols) < 2 or len(n_cols_idx) < 2:
        return []

    pairs = []
    for ec in ev_cols[:2]:
        nc = next((c for c in n_cols_idx if c > ec), None)
        if nc is None:
            nc = next((c for c in n_cols_idx if c < ec), None)
        if nc is None:
            return []
        pairs.append((ec, nc))
    if pairs[0][0] == pairs[1][0] or pairs[0][1] == pairs[1][1]:
        return []

    rows = []
    for r in body:
        cells = []
        ok = True
        for ec, nc in pairs:
            ev = _num(r[ec] if ec < len(r) else None)
            nv = _num(r[nc] if nc < len(r) else None)
            if (ev is None or nv is None or nv < 10
                    or ev != int(ev) or nv != int(nv) or not (0 <= ev <= nv)):
                ok = False
                break
            cells.append((int(ev), int(nv)))
        if not ok:
            continue
        label = str(r[0]).strip() if r and r[0] else ""
        if not label or _frac(label) or re.fullmatch(r"[\d.,\s()%/-]+", label):
            continue
        (ae, an), (ce, cn) = cells
        rows.append({
            "study": label[:60],
            "ai": ae, "bi": an - ae, "ci": ce, "di": cn - ce,
            "_meta": {"source": "table", "page": page_no, "table": table_idx + 1,
                      "template": "T_DICHOT_SPLIT",
                      "colmap": "header-split",
                      "anchor": "p%s table#%s row '%s'" % (
                          page_no, table_idx + 1, label[:40])},
        })
    return rows


def _is_junk_table(table):
    """无边框重建伪表过滤：参考文献列表 / 正文双栏 / 纯文本块。

    实证：本地缓存 10 篇抽样中 14 个 all-tiers-no-template-hit 页，至少 6 个
    是参考文献页或双栏正文被重建为「表」。此类页不是模板缺口，而是版面噪声；
    如实过滤并在 tier_report.junk_tables 计数，避免误导模板覆盖率评估。
    宁可保留伪表，不可误杀真表：出现任一数据信号即直接放行。
    """
    if not table or len(table) < 2:
        return True
    cells = [str(c or "") for r in table[:8] for c in r if c not in (None, "")]
    if not cells:
        return True
    flat = " ".join(cells)
    if (_EFFECT_CI.search(flat) or _frac(flat)
            or re.search(r"\d+\s*/\s*\d+", flat)
            or re.search(r"mean|hazard ratio|odds ratio|risk ratio|events|事件",
                         flat, re.I)):
        return False
    # 研究特征表（T_META_TABLE）无效应量信号，但作者/年份/样本量是真实数据；
    # 其行常含 'et al.' 与期刊缩写，不能按参考文献规则过滤。
    hdr = " ".join(str(c or "") for c in table[0]).lower()
    if sum(1 for k in ("study", "author", "year", "design", "n ", "sample",
                       "age", "intervention", "country", "population",
                       "participants", "characteristic", "baseline")
           if k in hdr) >= 2:
        return False
    ref_hits = sum(1 for c in cells if re.search(
        r"^\s*\d{1,4}\.\s|J\.\s?Clin\.|Ann\.\s?Oncol\.|doi:|https?://|"
        r"et al\.|pp?\s*\d+", c, re.I))
    if ref_hits >= max(2, len(cells) // 8):
        return True
    numeric = sum(1 for c in cells if re.search(r"\d", c))
    return numeric < len(cells) * 0.08


def narrative_continuous(pages):
    """正文连续型效应量（MD / mean difference (95% CI)）。"""
    out = []
    md_re = EXTRACTION_TEMPLATES["MD"]["re"]
    for p in pages:
        if p["kind"] == "scanned":
            continue
        text = p["text"]
        for m in md_re.finditer(text):
            rec = _effect_from_match("MD", m, p["page"], text)
            if rec:
                out.append(rec)
        for m in re.finditer(
                rf"(?:mean difference|difference in means|weighted mean difference|"
                rf"standardized mean difference|md)\b[^()]{0,80}?\(?\s*"
                rf"(?P<te>{_FNUM})\s*(?:,|;|\(|\[)?\s*(?:95%\s*ci|ci)\s*"
                rf"[\(\[:\s]*\s*(?P<lo>{_FNUM})\s*{_SEP}\s*(?P<hi>{_FNUM})",
                text, re.IGNORECASE):
            try:
                te = _f(m.group("te"))
                lo = _f(m.group("lo"))
                hi = _f(m.group("hi"))
            except (ValueError, AttributeError):
                continue
            if not (lo < hi and lo <= te <= hi):
                continue
            se = (hi - lo) / 3.92
            pre = text[max(0, m.start() - 50):m.start()].strip()
            labs = re.findall(r"[A-Za-z][A-Za-z ]{0,45}", pre)
            study = labs[-1].strip() if labs and " " in labs[-1] else "MD"
            study_rejected = False
            study_raw = study
            if _is_narrative_fragment(study):
                study_raw, study, study_rejected = study, "", True
            nmeta = {"source": "narrative", "page": p["page"],
                     "template": "T_MD_CI",
                     "anchor": f"p{p['page']} text: …{text[max(0,m.start()-50):m.end()+20].replace(chr(10),' ').strip()[:80]}…"}
            if study_rejected:
                nmeta["study_extraction"] = "fragment_rejected"
                nmeta["study_fragment_raw"] = study_raw
            out.append({
                "study": study[-40:], "measure": "MD",
                "te": round(te, 6), "sete": round(se, 6),
                "reported": {"est": round(te, 4), "ci": [round(lo, 4), round(hi, 4)]},
                "_meta": nmeta,
            })
    return out


# ---------------------------------------------------------------------------
# ②B 正文叙述模板（正则候选，零幻觉）
# ---------------------------------------------------------------------------

# 2026-12-14 扩展：兼容 "86% (12/14)" 反向写法（Ameni 2010 等 PLOS/ASM 系）
# 原模板只认 "12/14 (86%)"；反向写法导致叙述事件数整类漏抓。
_N_DICHOT = re.compile(
    r"(?:(?P<pct1>[\d.]+)\s*%\s*\(\s*(?P<a1>\d[\d,]*)\s*/\s*(?P<b1>\d[\d,]*)\s*\)"
    r"|(?P<a>\d[\d,]*)\s*/\s*(?P<b>\d[\d,]*)\s*(?:\((?P<pct>[\d.]+)\s*%?\))?)")
_MD_CI = re.compile(
    r"(?:mean difference|difference in means|均差|md)\D{0,80}?(-?\d+\.?\d*)\s*"
    r"(?:\(?\s*95\s*%?\s*ci|\[)\s*(-?\d+\.?\d*)\s*(?:to|,|—|–|~)\s*(-?\d+\.?\d*)",
    re.IGNORECASE)
_OR_CI = re.compile(
    r"(?:odds ratio|or)\D{0,40}?(\d+\.?\d*)\s*(?:\(?\s*95\s*%?\s*ci|\[)\s*"
    r"(\d+\.?\d*)\s*(?:to|,|—|–|~)\s*(\d+\.?\d*)", re.IGNORECASE)


def narrative_candidates(pages):
    """扫描正文，返回候选片段列表（全部 needs_review，除与表格互证通过者）。

    每个候选：{kind, page, snippet, payload}。不做臂方向推断——四格计数候选只给
    原文片段，由人工（或上下文 LLM，P2）指认实验/对照组。
    """
    out = []
    for p in pages:
        if p["kind"] == "scanned":
            continue
        for m in _N_DICHOT.finditer(p["text"]):
            # 兼容两种写法：12/14 (86%) 与 86% (12/14)
            a_s, b_s = m.group("a"), m.group("b")
            if a_s is None:
                a_s, b_s = m.group("a1"), m.group("b1")
            try:
                a, b = int(a_s.replace(",", "")), int(b_s.replace(",", ""))
            except (ValueError, AttributeError):
                continue
            if a <= b <= 100000 and b >= 10:
                s = max(0, m.start() - 90)
                snippet = p["text"][s:m.end() + 60].replace("\n", " ")
                # 2026-12-14：附「臂标签证据」——从片段前文提取最近的组名短语，
                # 供人工/LLM 指认实验 vs 对照时核对。**仅作证据，不做臂向判定**
                # （零幻觉红线：不猜臂向）。真实例：'SSI rate in the vancomycin
                # group was 1.3% (1/78)' → arm_hint='vancomycin group'。
                pre = p["text"][max(0, m.start() - 60):m.start()]
                am = re.search(r"(?:in|of|for|among)\s+(?:the\s+)?([A-Za-z][\w\s\-]{2,40}?)"
                               r"\s+(?:group|arm|cohort|patients?)\b[^.]{0,20}$", pre, re.I)
                arm_hint = " ".join(am.group(1).split())[:40] if am else ""
                out.append({"kind": "dichot_counts", "page": p["page"],
                            "snippet": snippet,
                            "payload": {"events": a, "total": b,
                                        "arm_hint": arm_hint}})
        for m in _MD_CI.finditer(p["text"]):
            s = max(0, m.start() - 90)
            out.append({"kind": "md_ci", "page": p["page"],
                        "snippet": p["text"][s:m.end() + 40].replace("\n", " "),
                        "payload": {"te": float(m.group(1)),
                                    "ci": [float(m.group(2)), float(m.group(3))]}})
        for m in _OR_CI.finditer(p["text"]):
            s = max(0, m.start() - 90)
            out.append({"kind": "or_ci", "page": p["page"],
                        "snippet": p["text"][s:m.end() + 40].replace("\n", " "),
                        "payload": {"te": float(m.group(1)),
                                    "ci": [float(m.group(2)), float(m.group(3))]}})
    return out


# ---------------------------------------------------------------------------
# ②B2 粗粒度全量候选（2026-12-08，用户裁定：不追求 100% 正确率，先全抓交用户判定）
# ---------------------------------------------------------------------------
# 设计红线：
#   - 只做「疑似数据」的文本识别，**不推断臂方向、不猜研究名、不做阈值校验**；
#     每条一律 needs_review 候选，绝不进 verified 主表。
#   - 宁可多抓（含假阳性），不漏抓——用户自行判定，是粗级别的存在意义。
#   - 每条都带原文 snippet + 页码，可逐条回溯。
# 六类模式：效应量+CI / 裸CI / P值 / n of N / 百分比 / 表格行标签。

# RR 专项（2026-12-08）：原正则 6 种高频写法漏抓（aRR / 全称 / 分号式 / CI 前逗号 / 冒号式）。
# 标签支持 aRR + 全称；标签→est 间隔放行英文分号但不放行句号（防跨句）；
# CI 锚兼容 '95% CI,'（逗号）与 '95% CI):'（冒号式）。
_COARSE_MEASURE_LABEL = (
    r"a?HR|hazard\s+ratio|a?OR|odds\s+ratio|"
    r"a?RR|relative\s+risk|risk\s+ratio|rate\s+ratio|"
    r"MD|mean\s+difference|SMD|beta|coefficient|均差|风险比|比值比"
)
_COARSE_EFFECT_CI = re.compile(
    r"\b(?P<measure>" + _COARSE_MEASURE_LABEL + r")\b"
    r"[^.；]{0,120}?(?P<est>-?\d+\.?\d*)\s*[;,]?\s*"
    r"(?:\(?\s*95\s*%?\s*,?\s*(?:CI|confidence\s+interval)\s*[,\):]?|\[|（|\()\s*"
    r"(?P<lo>-?\d+\.?\d*)\s*(?:to|,|—|–|~|-|至)\s*(?P<hi>-?\d+\.?\d*)",
    re.IGNORECASE)


def _normalize_measure(m: str) -> str:
    """度量标签归一：aHR→HR / aOR→OR / aRR→RR / 全称→缩写；大小写统一。"""
    s = (m or "").strip().lower()
    if "hazard" in s or s.startswith("ahr") or s == "hr":
        return "HR"
    if "odds" in s or s.startswith("aor") or s == "or":
        return "OR"
    if ("risk" in s or "ratio" in s or s.startswith("arr") or s == "rr") \
            and "hazard" not in s and "odds" not in s:
        return "RR"
    if "mean" in s or s == "md":
        return "MD"
    if s == "smd":
        return "SMD"
    return (m or "").strip().upper()
_COARSE_BARE_CI = re.compile(
    r"(?<![\w.])(?P<lo>-?\d+\.?\d*)\s*(?:[\(\[]|（)\s*"
    r"(?P<hi>-?\d+\.?\d*)\s*(?:[\)\]]|）)", re.IGNORECASE)
_COARSE_P = re.compile(r"\b[Pp]\s*(?:[<>=]|≤|≥)\s*0?\.\d+", re.IGNORECASE)
# 2026-12-14 全类型覆盖：NNT/NNH（无 CI 的整数，仅作粗粒度候选，不进 te/sete 严格体系）
_COARSE_NNT = re.compile(
    r"\b(?:number\s+needed\s+to\s+(?:treat|harm)|NNT|NNH)\b"
    r"[^.；\n]{0,30}?\b(?P<nnt>\d[\d,]*)\b",
    re.IGNORECASE)
_COARSE_NOFN = re.compile(r"\b\d[\d,]*\s+of\s+\d[\d,]*\b", re.IGNORECASE)
_COARSE_PCT = re.compile(r"\(\s*\d+\.?\d*\s*%\s*\)")
_COARSE_TABLEROW = re.compile(r"(?:Table|TABLE)\s*\d+[.:]?", re.IGNORECASE)
# 跨行表格关联：PDF 常把多列表格线性化为「列头行…数值行」，数值行本身不带
# measure 标签（如 "(RR [95%CI])" 在行24，"0.51 [0.35–0.76]" 在行33）。
# 这类 est [lo–hi] 裸方括号不被 _COARSE_EFFECT_CI（需标签）也不被
# _COARSE_BARE_CI（需 (lo(hi) 形式）覆盖，故用页级窗口把列头回填到数值行。
_COARSE_TABLE_VALUE = re.compile(
    r"(?<![\w.])(?P<est>-?\d+\.?\d*)\s*[\[(]\s*"
    r"(?P<lo>-?\d+\.?\d*)\s*(?:to|,|—|–|~|-|至)\s*"
    r"(?P<hi>-?\d+\.?\d*)\s*[\])]", re.IGNORECASE)
_COARSE_RR_HEADER = re.compile(
    r"\b(?:a?RR|relative\s+risk|risk\s+ratio|rate\s+ratio)\b"
    r"\s*[\[(]\s*95\s*%?\s*CI\b", re.IGNORECASE)
_COARSE_OTHER_HEADER = re.compile(
    r"\b(?:a?HR|hazard\s+ratio|a?OR|odds\s+ratio)\b"
    r"\s*[\[(]\s*95\s*%?\s*CI\b", re.IGNORECASE)
# 噪音过滤（2026-12-08，用户实证：页眉「N of M」、参考文献区间 [142–144]、
# 期刊卷期 18(5) 被误当 n/N 或 CI）。只过滤有明确结构特征的，保守不误伤真实 CI。
_COARSE_NOISE_JOURNAL_HEADER = re.compile(
    r"^\s*[A-Z][A-Za-z]+\s+\d{4}\s*,\s*\d+\s*,\s*\d+\s+\d+\s+of\s+\d+", re.IGNORECASE)
_COARSE_NOISE_VOL_ISSUE = re.compile(r"\d{4}\s*;\s*\d+\s*\(\s*\d+\s*\)\s*:")
_COARSE_NOISE_CITATION = re.compile(
    r"\b(?:Figure|Fig\.?|Table|et\s+al\.?|doi|pubmed|References?)\b|"
    r"[A-Z][a-z]+\s+[A-Z]\.[A-Z]\.?\s*;|\[\s*\d+\s*(?:[–-]\s*\d+)?\s*\]",
    re.IGNORECASE)


def _coarse_noise(kind, snippet, text, m_start, m_end, payload):
    """返回 True 表示该候选是高置信噪音，应剔除。保守：仅结构明确时剔除。"""
    sn = re.sub(r"\s+", " ", snippet).strip()
    if kind == "n_of_N":
        # 期刊页眉 "Nutrients 2021, 13, 2421 18 of 23" —— 页码/总页数，非研究 n/N
        if _COARSE_NOISE_JOURNAL_HEADER.match(sn):
            return True
    if kind in ("ci_only", "effect_ci"):
        ci = (payload or {}).get("ci") or []
        # 纯整数区间（无小数）才可能是引用/卷期；真实效应量 CI 几乎都含小数
        if len(ci) == 2 and str(ci[0]).lstrip("-").isdigit() and str(ci[1]).lstrip("-").isdigit():
            ctx = re.sub(r"\s+", " ", text[max(0, m_start - 80):min(len(text), m_end + 40)])
            if _COARSE_NOISE_VOL_ISSUE.search(ctx):   # 期刊卷期 2019;380(4):347
                return True
            if _COARSE_NOISE_CITATION.search(ctx) and \
                    not (payload or {}).get("measure"):   # Figure/作者/参考文献，且无 measure 标签
                return True
    return False


def coarse_candidates(pages, effect_type=None):
    """粗粒度全量候选：抓一切「可能是研究数据」的文本片段，交人工判定。

    返回 [{kind, page, snippet, payload, confidence:'needs_review'}]（若传入
    effect_type，每条额外带 batch_effect_type = 本次抓取任务预设的效应量类型）。
    不做任何数值推断/臂方向判定/研究名归属，只保留原文证据。
    """
    out = []
    for p in pages:
        if p.get("kind") == "scanned":
            continue
        text = p.get("text") or ""

        def add(kind, m, payload):
            s = max(0, m.start() - 100)
            e = min(len(text), m.end() + 80)
            snip = re.sub(r"\s+", " ", text[s:e]).strip()
            # 噪音过滤：页眉 N of M / 参考文献区间 / 期刊卷期（用户实证，保守规则）
            if _coarse_noise(kind, snip, text, m.start(), m.end(), payload):
                return
            out.append({"kind": kind, "page": p["page"],
                        "snippet": snip,
                        "payload": payload, "confidence": "needs_review"})

        _EFFECT_CI_STARTS_LOCAL = []
        _EFFECT_CI_SIGS = set()  # (est, lo, hi, measure) 去重键
        for m in _COARSE_EFFECT_CI.finditer(text):
            g = m.groupdict()
            _EFFECT_CI_STARTS_LOCAL.append(m.start())
            _measure = _normalize_measure(g["measure"])
            _EFFECT_CI_SIGS.add((g["est"], g["lo"], g["hi"], _measure))
            add("effect_ci", m, {"measure": _measure,
                                 "measure_raw": g["measure"],
                                 "est": g["est"], "ci": [g["lo"], g["hi"]]})

        # P1b 跨行表格关联：页内若有 RR 列头（如 "(RR [95%CI])"），则对
        # 无标签的 est [lo–hi] 数值行回填 measure=RR。仅当本行未被上面的
        # _COARSE_EFFECT_CI 抓到（即无同类候选）时才补，避免重复；且必须
        # 页内有 RR 列头，基线表/无 RR 表格不回填，负样本不误伤。
        rr_header = _COARSE_RR_HEADER.search(text)
        if rr_header:
            header_evidence = re.sub(r"\s+", " ", rr_header.group())[:60]
            for m in _COARSE_TABLE_VALUE.finditer(text):
                # 该数值若已被带标签正则命中，跳过（用位置去重）
                if any(abs(m.start() - x) < 4 for x in _EFFECT_CI_STARTS_LOCAL):
                    continue
                # 若该数值行前 60 字内有明确的 HR/OR 列头（inline），
                # 说明它是别的度量的表格，不能用页级 RR 列头误回填。
                local = text[max(0, m.start() - 60):m.start()]
                if _COARSE_OTHER_HEADER.search(local):
                    continue
                g = m.groupdict()
                # 若带标签正则已抓到同一 (est, lo, hi, RR)，不再重复添加
                if (g["est"], g["lo"], g["hi"], "RR") in _EFFECT_CI_SIGS:
                    continue
                _EFFECT_CI_SIGS.add((g["est"], g["lo"], g["hi"], "RR"))
                add("effect_ci", m, {
                    "measure": "RR", "measure_raw": "RR[table-header]",
                    "measure_evidence": header_evidence,
                    "table_inferred": True,
                    "est": g["est"], "ci": [g["lo"], g["hi"]]})

        for m in _COARSE_BARE_CI.finditer(text):
            g = m.groupdict()
            try:
                suspicious = float(g["lo"]) > float(g["hi"])
            except (TypeError, ValueError):
                suspicious = True
            payload = {"ci": [g["lo"], g["hi"]], "suspicious_order": suspicious}
            # P1 类型回填：裸 CI 前后 120 字窗口内若有明确 RR 标签且无其他度量，
            # 回填 measure=RR + measure_evidence，把「无类型噪音」变为可判定候选。
            s = max(0, m.start() - 120); e = min(len(text), m.end() + 120)
            ctx = text[s:e]
            rr_hit = re.search(r"\b(?:a?RR|relative\s+risk|risk\s+ratio|rate\s+ratio)\b", ctx, re.I)
            other = re.search(r"\b(?:a?HR|hazard\s+ratio|a?OR|odds\s+ratio|MD|SMD)\b", ctx, re.I)
            if rr_hit and not other:
                payload["measure"] = "RR"
                payload["measure_evidence"] = re.sub(r"\s+", " ", rr_hit.group())
            add("ci_only", m, payload)
        for m in _COARSE_P.finditer(text):
            add("p_value", m, {"text": m.group()})
        # 2026-12-14 全类型覆盖：NNT（无 CI，整数；只能作候选，不进 te/sete 严格体系）
        for m in _COARSE_NNT.finditer(text):
            add("nnt", m, {"nnt": int(m.group("nnt")), "measure": "NNT"})
        for m in _COARSE_NOFN.finditer(text):
            add("n_of_N", m, {"text": m.group()})
        for m in _COARSE_PCT.finditer(text):
            add("percent", m, {"text": m.group()})
        for m in _COARSE_TABLEROW.finditer(text):
            # 表格标题后紧跟的行文本，作为「表格内可能有数据」的定位线索
            e = min(len(text), m.end() + 600)
            block = re.sub(r"\s+", " ", text[m.start():e]).strip()
            snippet = block[:400]
            # 2026-12-11：原实现只认「Table N.」标记就把后 600 字整段收入候选，
            # 连「Table 1. In this study, we did not place much emphasis...」这种
            # 纯说明性文字也进列表（payload 仅 marker，无任何数值）。
            # 保守过滤：块内必须至少有一个数值 token（小数 / ± / 括号区间 / %），
            # 否则跳过。真实表格段（如 34.08 ± 0.91c）不受影响。
            # 2026-12-12（用户反馈「只命中 Table 1、没任何数据命中的不该放进来」）：
            #   ① 数值判定改用 snippet（展示给用户的 400 字），而非整块 600 字——
            #      原实现 600 字末尾偶有数字 token 让过滤放行，但用户看到的 400 字
            #      片段里没数据，形同「只命中 Table 1」的噪声。
            #   ② 期刊页眉（如「Biomedicines 2026, 14, 101 7 of 29 Table 1.」）整段
            #      是页眉 N of M + 表头文字，无研究数据，直接跳过。
            if _COARSE_NOISE_JOURNAL_HEADER.match(snippet):
                continue
            if not re.search(r"-?\d+\.?\d*\s*(?:±|\(|\[|%)|(?:\(|\[)\s*-?\d+\.?\d*\s*[-–—~,]", snippet):
                continue
            out.append({"kind": "table_block", "page": p["page"],
                        "snippet": snippet,
                        "payload": {"marker": m.group()},
                        "confidence": "needs_review"})
    if effect_type:
        for c in out:
            c["batch_effect_type"] = effect_type
    return out


# ---------------------------------------------------------------------------
# ②C occurred-in 叙述句模板（规律 R4，FIGARO-DKD 实证）
# ---------------------------------------------------------------------------
# NEJM 系惯用句："A primary outcome event occurred in 458 of 3686 patients
# (12.4%) in the finerenone group and in 519 of 3666 (14.2%) in the placebo
# group (hazard ratio, 0.87; 95% CI, 0.76–0.98; P = 0.03)."
# 要点：① 第二臂可省略 'patients'；② 结尾须兼容 '; P = 0.03)'；
#      ③ HR 括号段可选（无则仍产出纯 2×2 行，交人工补效应量）。

_OCCURRED_RE = re.compile(
    rf"(?:occurred\s+in|occurred\s+in)\s+"
    rf"(?P<a>\d[\d,]*)\s+of\s+(?P<na>\d[\d,]*)\s+(?:patients?|participants?|subjects?)\s*"
    rf"\((?P<pcta>[\d.]+)\s*%\)\s*(?:in\s+)?(?:the\s+)?(?P<arma>[^,()]+?)\s+group\s+"
    rf"and\s+(?:in\s+)?(?P<c>\d[\d,]*)\s+of\s+(?P<nc>\d[\d,]*)\s*"
    rf"(?:(?:patients?|participants?|subjects?)\s*)?\((?P<pctc>[\d.]+)\s*%\)\s*"
    rf"(?:in\s+)?(?:the\s+)?(?P<armb>[^,()]+?)\s+group\s*"
    rf"(?:\(\s*(?:hazard ratio|odds ratio|risk ratio)\s*,\s*"
    rf"(?P<te>{_FNUM})\s*;\s*95\s*%\s*(?:confidence\s+interval\s*(?:\[ci\])?|ci)\s*,\s*"
    rf"(?P<lo>{_FNUM})\s*{_SEP}\s*(?P<hi>{_FNUM})"
    rf"(?:\s*;\s*p\s*[<=]\s*[\d.]+\s*)?\)\s*)?",
    re.IGNORECASE)

# 结局标签：命中前的「… outcome」短语（'A primary outcome event occurred in…'）
_OUTCOME_LABEL_RE = re.compile(
    r"([A-Za-z][A-Za-z\-/ ]{2,60}?(?:composite\s+)?outcome)\s+(?:event|occurred)",
    re.IGNORECASE)

def narrative_occurred_in(pages):
    """扫正文 occurred-in 句式 → 2×2 四格行（含可选报告 HR/OR 供勾稽）。

    全部标 needs_review（单源叙述）；若同文表格给出同计数则由 ③ 跨源互证升级。
    """
    out = []
    for p in pages:
        if p["kind"] == "scanned":
            continue
        text = p["text"]
        for m in _OCCURRED_RE.finditer(text):
            try:
                a = int(m.group("a").replace(",", ""))
                na = int(m.group("na").replace(",", ""))
                c = int(m.group("c").replace(",", ""))
                nc = int(m.group("nc").replace(",", ""))
            except ValueError:
                continue
            if not (0 <= a <= na <= 200000 and 0 <= c <= nc <= 200000
                    and min(na, nc) >= 10):
                continue
            lm = _OUTCOME_LABEL_RE.search(text[max(0, m.start() - 200):m.start()])
            label = lm.group(1).strip() if lm else "outcome"
            label = re.sub(r"^(a|an|the)\s+", "", label, flags=re.I)[-60:]
            rec = {
                "study": label,
                "ai": a, "bi": na - a,      # 实验臂（第一臂）
                "ci": c, "di": nc - c,      # 对照臂（第二臂）
                "_meta": {"source": "narrative", "page": p["page"],
                          "template": "T_OCCURRED_IN",
                          "arms": [m.group("arma").strip(), m.group("armb").strip()],
                          "anchor": f"p{p['page']} text: …{text[max(0,m.start()-80):m.end()+20].replace(chr(10),' ').strip()[:90]}…"},
            }
            if m.group("te"):
                try:
                    te0 = float(m.group("te").replace(",", ""))
                    lo = float(m.group("lo").replace(",", ""))
                    hi = float(m.group("hi").replace(",", ""))
                except ValueError:
                    te0 = None
                if te0 and lo > 0 and hi > lo and lo <= te0 <= hi:
                    rec["measure"] = "HR"
                    rec["te"] = round(math.log(te0), 6)
                    rec["sete"] = round((math.log(hi) - math.log(lo)) / 3.92, 6)
                    rec["reported"] = {"est": round(te0, 4), "ci": [round(lo, 4), round(hi, 4)]}
            out.append(rec)
    return out


# ---------------------------------------------------------------------------
# ③ 一致性校验（纯代码，零幻觉）
# ---------------------------------------------------------------------------

def _fingerprint_match(est1, ci1, est2, ci2, est_tol=0.03, ci_tol=0.06):
    """两来源是否指向同一效应：ln(点估计) 与 CI 两端同时吻合。

    同时比对 3 个数而非只看点估计——单一 OR 值巧合概率不低，
    OR+CI 三者同时吻合才算互证。CI 容差 6% 容忍表格重算与正文报告
    因取整/连续性校正产生的差异。
    """
    try:
        if (est1 is None or est2 is None or not ci1 or not ci2
                or min(est1, est2) <= 0 or len(ci1) != 2 or len(ci2) != 2):
            return False
        if (abs(math.log(est1) - math.log(est2))
                / max(abs(math.log(est2)), 1e-6) > est_tol):
            return False
        for a, b in zip(ci1, ci2):
            if min(abs(a), abs(b)) < 1e-9:
                if abs(a - b) > 1e-6:
                    return False
            elif abs(a - b) / abs(b) > ci_tol:
                return False
        return True
    except (TypeError, ValueError):
        return False


def _build_evidence_pool(rows, reported_summary):
    """正文叙述行 + 外部 reported_summary 构成互证证据池（表格不能自证）。"""
    pool = []
    for r in rows:
        meta = r.get("_meta") or {}
        if meta.get("source") != "narrative":
            continue
        rep = r.get("reported") or {}
        est, ci = rep.get("est"), rep.get("ci")
        if est is None or not ci or len(ci) != 2:
            continue
        if min(ci) <= 0 and r.get("measure") != "MD":
            continue
        pool.append({"est": float(est), "ci": [float(x) for x in ci],
                     "page": meta.get("page"), "anchor": meta.get("anchor"),
                     "template": meta.get("template"), "study": r.get("study")})
    for label, d in (reported_summary or {}).items():
        if not isinstance(d, dict):
            continue
        est = d.get("or", d.get("est", d.get("hr", d.get("rr"))))
        ci = d.get("ci")
        if est is None or not ci or len(ci) != 2:
            continue
        try:
            pool.append({"est": float(est), "ci": [float(x) for x in ci],
                         "source": "reported_summary", "study": label})
        except (TypeError, ValueError):
            continue
    return pool


def _cross_source_evidence(est, ci, pool, exclude_anchor=None):
    """在证据池找数值指纹命中的另一来源；返回证据或 None。"""
    for ev in pool:
        if exclude_anchor and ev.get("anchor") == exclude_anchor:
            continue
        if _fingerprint_match(est, ci, ev["est"], ev["ci"]):
            return ev
    return None


def _ln(v):
    return math.log(v) if v > 0 else None


def check_dichot(row, reported_or=None, reported_ci=None):
    """四格表校验。返回 (ok: bool, checks: [str], recomputed: {or, ci})。

    - events ≤ total 两臂；ai+ci ≥ 1（避免 OR=0/∞ 崩溃交人工）；
    - 重算 OR 与报告值比对（相对误差 ≤1%）；
    - CI 由 Woolf 公式重算并与报告 CI 比对（≤2%）。
    """
    checks = []
    a, b_, c, d = row["ai"], row["bi"], row["ci"], row["di"]
    nt, nc = a + b_, c + d
    if not (0 <= a <= nt and 0 <= c <= nc):
        return False, ["events>total：事件数超过组总数"], None
    if nt == 0 or nc == 0:
        return False, ["zero-total：某组总数为 0"], None
    if min(a, b_, c, d) == 0:
        checks.append("zero-cell：存在零格，OR 重算需连续性校正（交人工确认）")
        return False, checks, None
    orn = (a * d) / (b_ * c)
    se = math.sqrt(1 / a + 1 / b_ + 1 / c + 1 / d)
    lo, hi = orn * math.exp(-1.96 * se), orn * math.exp(1.96 * se)
    if reported_or is not None:
        rel = abs(_ln(orn) - _ln(reported_or)) / max(abs(_ln(reported_or)), 1e-12)
        if rel > 0.01:
            return False, [f"or-mismatch：重算 lnOR={math.log(orn):.4f} vs 报告 "
                           f"{math.log(reported_or):.4f}（>{1}%）"], None
        checks.append("or-recompute-pass")
    if reported_ci is not None:
        if abs(lo - reported_ci[0]) / max(abs(reported_ci[0]), 1e-12) > 0.02 or \
           abs(hi - reported_ci[1]) / max(abs(reported_ci[1]), 1e-12) > 0.02:
            # CI 不匹配仍返回 rec：te/se 可由原始计数重算供人工参考，置信度单独降级
            return False, ["ci-mismatch：重算 95%CI 与报告值偏差 >2%"], \
                {"or": round(orn, 4), "ci": [round(lo, 4), round(hi, 4)]}
        checks.append("ci-recompute-pass")
    checks.append("counts-consistent")
    return True, checks, {"or": round(orn, 4),
                          "ci": [round(lo, 4), round(hi, 4)]}


def arbitrate_table_over_narrative(rows, candidates):
    """冲突仲裁（用户裁定 2026-12-14）：同页表格四格 vs 叙述计数冲突 → 以表格为准。

    边界（严格遵守）：
      - 只仲裁「表格四格」行（_meta.source != narrative）与 dichot_counts 候选；
      - 不改任何数值；只在表格行 _review 记 conflict 证据，候选标 superseded_by_table；
      - 不提升置信、不绕过人工闸——表格行仍按原分级路由。
    返回冲突条数。
    """
    tbl = [r for r in rows if (r.get("_meta") or {}).get("source") != "narrative"
           and all(k in r for k in ("ai", "bi", "ci", "di"))]
    if not tbl or not candidates:
        return 0
    counts = [c for c in candidates if c.get("kind") == "dichot_counts"]
    n_conflict = 0
    for r in tbl:
        meta = r.get("_meta") or {}
        page = meta.get("page")
        tab_pairs = {(r["ai"], r["ai"] + r["bi"]), (r["ci"], r["ci"] + r["di"])}
        hits = []
        for c in counts:
            if c.get("page") != page:
                continue
            pay = c.get("payload") or {}
            pair = (pay.get("events"), pay.get("total"))
            if pair[0] is None or pair[1] is None:
                continue
            # 同页叙述计数与表格两臂都不吻合 → 潜在冲突（口径/取整差异亦可能，如实上报）
            if pair not in tab_pairs:
                hits.append({"events": pair[0], "total": pair[1],
                             "snippet": c.get("snippet", "")[:120]})
        if hits:
            rev = r.setdefault("_review", {})
            rev["conflict"] = {
                "rule": "table_over_narrative",
                "table": {"ai": r["ai"], "n_exp": r["ai"] + r["bi"],
                          "ci": r["ci"], "n_ctrl": r["ci"] + r["di"]},
                "narrative_values": hits[:5],
                "decision": "table_retained",
                "note": "按裁定以表格为准；叙述差异保留为证据，须人工确认口径",
            }
            n_conflict += 1
            for c in counts:
                pay = c.get("payload") or {}
                if c.get("page") == page and (pay.get("events"), pay.get("total")) in {
                    (h["events"], h["total"]) for h in hits}:
                    c["superseded_by_table"] = True
    return n_conflict


def check_te_sete(te, sete, ci=None):
    """te/sete ↔ 95%CI 互推校验（Woolf：ci = te ± 1.96·sete）。"""
    checks = []
    if sete <= 0:
        return False, ["sete<=0"], None
    lo, hi = te - 1.96 * sete, te + 1.96 * sete
    if ci is not None:
        # CI 应近似对称于 te
        d_lo, d_hi = abs(te - ci[0]), abs(ci[1] - te)
        if d_lo == 0 or d_hi == 0:
            return False, ["ci-degenerate"], None
        if max(d_lo, d_hi) / min(d_lo, d_hi) > 1.25:
            # 阈值 1.25：报告值四舍五入会使 ln 空间轻微不对称（实测 ≤1.12），
            # 真正取错数值（如把不同 HR 拼接）比值远超此界（实测 4.6）
            return False, ["ci-asymmetric：CI 关于 te 明显不对称，疑似取错数值"], None
        w_re, w_rep = 3.92 * sete, (ci[1] - ci[0])
        if abs(w_re - w_rep) / max(w_rep, 1e-12) > 0.05:
            return False, [f"ci-width-mismatch：sete 推得宽度 {w_re:.4f} vs 报告 {w_rep:.4f}"], None
        checks.append("ci-recompute-pass")
    checks.append("te-sete-consistent")
    return True, checks, {"ci": [round(lo, 4), round(hi, 4)]}


# ---------------------------------------------------------------------------
# ④ 置信路由 + ⑤ 组装 A4 行
# ---------------------------------------------------------------------------

# 2026-12-08 新增：同表内「同一研究 + 不同人群」标注。
# 实证：Podestà 2023 Table 1 中 6 项试验同时出现在 Diabetic / Non-Diabetic
# 两组，效应量不同；引擎原样抽取 17 行全部数值正确，但 study 无组别标注，
# 合并时被当作 17 项独立研究 —— 违反独立性假设，是 Meta 最致命错误。
# 本函数不删行、不改数值，只给相关行加 population 标注 + issue 警告，
# 把判断权交还人工（与 LLM 门禁「不静默」原则一致）。
_POP_GROUP_RE = re.compile(
    r"^\s*(non[-\s]?diabetic\s+patients?|diabetic\s+patients?|"
    r"patients?\s+(?:with|without)\s+[a-z][a-z\s]{2,40}|"
    r"men|women|male|female|[<>≥≤]?\s*\d{1,3}\s*(?:yr|years|years\s+of\s+age))\s*$",
    re.IGNORECASE | re.MULTILINE)


def _annotate_population_groups(rows, pages):
    """给同表内重复 study（不同效应量）标注人群归属与 issue。返回标注行数。

    分组标题来自页文本（如 Diabetic Patients / Non-Diabetic Patients），
    用 study 名在页文本中的出现次序定位所属分组；无法可靠定位时仍打 issue，
    只是 population 标 'unspecified'，绝不猜测数值或组别。
    """
    page_text = {p["page"]: (p.get("text") or "") for p in pages}
    # 按 (page, table) 分组表格行
    groups = {}
    for idx, r in enumerate(rows):
        rev = r.get("_review") or {}
        if rev.get("source") != "table":
            continue
        key = (rev.get("page"), rev.get("table"))
        groups.setdefault(key, []).append(idx)

    flagged = 0
    for (page_no, table_no), idxs in groups.items():
        by_study = {}
        for i in idxs:
            s = (rows[i].get("study") or "").strip().upper()
            if s:
                by_study.setdefault(s, []).append(i)
        dups = {s: ii for s, ii in by_study.items() if len(ii) > 1}
        if not dups:
            continue
        txt = page_text.get(page_no, "")
        # 提取分组标题及其在页文本中的位置
        labels = [(m.start(), m.group(1).strip())
                  for m in _POP_GROUP_RE.finditer(txt)]
        for study, ii in dups.items():
            ests = [((rows[i].get("reported") or {}).get("est")) for i in ii]
            if len({str(e) for e in ests}) < 2:  # 同数值不视为不同人群
                continue
            # 按 study 在页文本中出现次序推断分组
            positions = [m.start() for m in re.finditer(
                re.escape(study.split()[0]) if study.split() else study,
                txt, re.IGNORECASE)]
            for j, i in enumerate(ii):
                rev = rows[i].setdefault("_review", {})
                pop = "unspecified"
                if labels and positions:
                    pos = positions[min(j, len(positions) - 1)]
                    prior = [lab for off, lab in labels if off <= pos]
                    if prior:
                        pop = prior[-1]
                rev["population"] = pop
                issues = rev.setdefault("issues", [])
                if "duplicate_study_different_population" not in issues:
                    issues.append("duplicate_study_different_population")
                flagged += 1
    return flagged


_BATCH_EFFECT_TYPES = {"HR", "aHR", "OR", "aOR", "RR", "MD", "SMD", "logHR", "lnOR"}


def require_batch_effect_type(effect_type):
    """抓取任务级效应量类型校验（2026-12-08）：粗级抓取前必须确认一次。

    一个 Meta 分析内所有纳入研究要抽的效应量类型是统一的，故类型属于
    「抓取任务」而非「单篇文献」属性——在抓取前选一次即可，审阅器只读继承。
    非法/空值直接抛错，杜绝抓取完成后才发现类型没定、被迫逐篇补设。
    """
    if not effect_type or not str(effect_type).strip():
        raise ValueError(
            "抓取前必须先确认本次 Meta 分析的效应量类型（一次即可，全批次统一）："
            "extract(..., effect_type='HR'|'OR'|'RR'|'MD'|'SMD'|'logHR'|'lnOR')。")
    t = str(effect_type).strip()
    if t not in _BATCH_EFFECT_TYPES:
        raise ValueError(
            f"未知效应量类型 {t}！允许值：{', '.join(sorted(_BATCH_EFFECT_TYPES))}。")
    return t


def extract(pdf_path, study_id=None, reported_summary=None, ocr=True,
            mode="coarse", effect_type=None):
    """主入口。返回 {rows, candidates, coarse_candidates, n_pages, review_summary}。

    effect_type（2026-12-08 新增，抓取任务级）：本次 Meta 分析要抽取的效应量
    类型。**粗级（coarse）抓取强制必填**——一次确认、全批次统一、审阅器继承，
    不在网页上逐篇重复设；精细（fine）主链路不要求，保持向后兼容。

    mode（2026-12-08 新增，默认 coarse）：
      - 'coarse'（粗，默认）：在严格抽取之外，额外全量扫描疑似研究数据片段
        （效应量+CI / 裸CI / P值 / n of N / 百分比 / 表格块），不做任何推断或
        阈值过滤，全部 needs_review 交用户判定。宁可多抓，不漏抓。
      - 'fine'（精细）：仅严格抽取（verified/needs_review 门禁），行为与 2026-12-08
        改动前完全一致；coarse_candidates 为空列表。

    rows：可直接喂 fullflow A4 extraction_table / b1 的字典列表：
      - 四格表行：{study, ai, bi, ci, di, te, sete, _review{...}}
      - 连续行：{study, te, sete, _review{...}}
    candidates：正文候选（均 needs_review）。
    reported_summary: 可选 {study_label: {"or": x, "ci": [lo, hi]}}，来自正文
      or_ci 候选——用于表格↔正文互证；未提供时四格表行只做结构勾稽。

    表格抓取按「通用 → 专用」逐页降级：T1 有框表（pdfplumber lines）→
    T2 无框表重建（PyMuPDF word 坐标）→ 叙述文本通道（独立，不降级）。
    页级命中即停（_review.tier/_review.method 可审计）；确实无法解析的页
    如实列入 review_summary.unresolved（不硬造、不误抓）。
    """
    reported_summary = reported_summary or {}
    pdf_path = _norm_path(pdf_path)

    # ── 抓取前效应量类型门（2026-12-08，用户裁定）──
    # 粗级抓取：没有预设类型直接抛错，绝不允许「抓完再逐篇设」；
    # 精细主链路（A4 → Block B）：无需此参数，行为完全不变。
    batch_effect_type = None
    if mode != "fine":
        batch_effect_type = require_batch_effect_type(effect_type)

    # ── 类型甄别：**仅作标注，不再是抽取前置门**（2026-09-10 规则变更）──
    # 规则：人工（A3 裁决表）确认文献类型后，下层一律不再做类型判断；
    # 需要改类型只能由人工确认、或人工主动发起。故此处保留 classify_pdf 的分类
    # 结果作**提示**（review_summary.type_notice），但绝不短路抽取——否则与人工
    # 裁决打架，并会引出 _skip_page_screen 之类的豁免补丁（已删除）。
    # 历史：规律 R1 曾对 review/guideline/protocol 直接排除（KDIGO/ESC 实证各被
    # 误抽 85–104 行垃圾）。该风险现改由 🔴 人工闸位 + review_note 提示承担。
    # 探测失败（如缺 PyMuPDF）不得阻断抽取 → 降级为 unknown。
    try:
        cls = classify_pdf(pdf_path)
    except Exception as e:  # noqa: BLE001
        cls = {"type": "unknown", "confidence": 0.0, "declared": "",
               "signals": [f"classify-fail: {type(e).__name__}: {e}"], "n_pages": 0}
    doc_type = cls["type"]
    _TYPE_CN = {"review": "综述", "guideline": "指南/共识/声明",
                "protocol": "研究方案（protocol，无结果数据）"}

    doc = parse_pdf(pdf_path, ocr=ocr)
    rows, candidates = [], []

    def _run_templates(tab, page_no, ti):
        return (t_dichot(tab, page_no, ti)
                + t_count_two_arm(tab, page_no, ti)
                + t_pct_two_arm(tab, page_no, ti)
                + t_multi_endpoint(tab, page_no, ti)
                + t_dichot_split(tab, page_no, ti)
                + t_continuous(tab, page_no, ti)
                + t_cont_columns(tab, page_no, ti)
                + t_effect_table(tab, page_no, ti)
                + t_cont_table(tab, page_no, ti)
                + t_forest_table(tab, page_no, ti)
                + t_meta_table(tab, page_no, ti)
                + t_split_ci(tab, page_no, ti))

    # 逐页逐层降级：命中该页即停；全层失败 → unresolved 如实记录
    tier_report, unresolved = {}, []
    for p in doc["pages"]:
        if p["kind"] == "scanned":
            unresolved.append({"page": p["page"], "reason": "scanned",
                               "note": "扫描页无文本层，P1 不支持 OCR，需人工/OCR 处理"})
            tier_report[p["page"]] = {"tiers": [], "n_rows": 0}
            continue
        page_rows, tiers_tried = [], []
        for tier in p.get("table_tiers", []):
            trs, junk = [], 0
            for ti, tab in enumerate(tier["tables"]):
                if _is_junk_table(tab):
                    junk += 1
                    continue
                for r in _run_templates(tab, p["page"], ti):
                    meta = r.get("_meta")
                    if isinstance(meta, dict):
                        meta["tier"] = tier["tier"]
                        meta["method"] = tier["method"]
                    trs.append(r)
            tiers_tried.append({"tier": tier["tier"], "method": tier["method"],
                                "n_tables": len(tier["tables"]),
                                "junk_tables": junk,
                                "n_rows": len(trs)})
            if trs:  # 该页在此层命中 → 采用，不再降级
                page_rows = trs
                break
        tier_report[p["page"]] = {"tiers": tiers_tried, "n_rows": len(page_rows)}
        if page_rows:
            rows.extend(page_rows)
        elif tiers_tried and any(
                t.get("junk_tables", 0) < t.get("n_tables", 0)
                for t in tiers_tried):
            # 检出了表格结构但所有模板层都不命中 → 如实上报（不硬造）；
            # 全层都是伪表（参考文献/正文双栏）不算模板缺口，tier_report 留痕即可。
            has_table_title = bool(re.search(
                r"Table\s+\d+", p.get("text") or "", re.IGNORECASE))
            unresolved.append({
                "page": p["page"], "reason": "all-tiers-no-template-hit",
                "note": ("页面检出表格且含 Table 标题，但无模板命中"
                         "（表结构非标准，建议人工录入）" if has_table_title
                         else "页面检出表格结构但无模板命中（非效应量表或版式未覆盖）"),
                "tiers": tiers_tried})
        # 无表格候选的纯正文页不属失败：叙述通道仍会扫其文本

    # 叙述效应量（HR/OR/RR/MD/P）→ 直接成行（已回填 te/sete）
    effects = narrative_effects(doc["pages"])
    rows.extend([e for e in effects if e.get("measure") != "P"])
    rows.extend(narrative_continuous(doc["pages"]))
    # 规律 R4：occurred-in 句式 → 2×2 四格行（FIGARO 等叙述句报告主结局）
    rows.extend(narrative_occurred_in(doc["pages"]))
    # 候选：① p 值（measure='P'，供显著性参考）；② 正文/表中「事件/总数」计数提及
    # （narrative_candidates，零幻觉，全部 needs_review，供人工判断是否为可入 2×2 的计数）
    # —— 之前 narrative_candidates 定义后从未被调用，导致综述类文献下载后界面一片空白。
    ncs = narrative_candidates(doc["pages"])
    candidates = [e for e in effects if e.get("measure") == "P"]
    candidates.extend(ncs)

    # 研究特征表（T_META_TABLE）不含效应量，本就不是可合并数据行；
    # 移入独立通道，避免以 failed 行污染 A4 审核台与 review 统计。
    study_characteristics, data_rows = [], []
    for r in rows:
        if (r.get("_meta") or {}).get("template") == "T_META_TABLE":
            study_characteristics.append(
                {k: v for k, v in r.items() if k != "_meta"})
        else:
            data_rows.append(r)
    rows = data_rows

    # 校验 + 置信路由（分级放行：勾稽全过 / 数值互证 / 表头臂名明确）
    # 证据池须在 pop("_meta") 之前构建：正文证据靠 _meta.source 区分来源。
    evidence_pool = _build_evidence_pool(rows, reported_summary)
    cross_source_ct = 0
    review = []
    for r in rows:
        meta = r.pop("_meta", {})
        checks, conf = [], None
        cross_ev = None
        if {"ai", "bi", "ci", "di"}.issubset(r):
            ok, checks, rec = check_dichot(r)
            if rec:
                # 重算值仅在行缺 te/sete 时回填，不覆盖表格自带的报告值
                # （sete 全模块统一 Woolf 约定：(lnhi-lnlo)/3.92 = se(lnOR)）
                r["te"] = r.get("te") or (round(math.log(rec["or"]), 4)
                                          if rec["or"] > 0 else None)
                r["sete"] = r.get("sete") or round(
                    (math.log(rec["ci"][1]) - math.log(rec["ci"][0])) / 3.92, 4)
            # 分级放行：① 森林表 2×2+HR 同表双源；② 正文/外部摘要数值互证；
            # ③ 表头明确标出实验/对照臂（keyword/header-split）且勾稽全过。
            # positional（按列序猜臂方向）与 occurred-in 叙述仍 needs_review。
            is_forest = "T_EFFECT_TABLE" in meta.get("template", "") and \
                {"ai", "bi", "ci", "di", "te"}.issubset(r)
            if ok and rec:
                cross_ev = _cross_source_evidence(
                    rec["or"], rec["ci"], evidence_pool, meta.get("anchor"))
                if cross_ev:
                    checks.append("cross-source-verified: %s" % (
                        cross_ev.get("anchor") or cross_ev.get("source")
                        or cross_ev.get("study") or "evidence"))
                    cross_source_ct += 1
            arm_keyword = meta.get("colmap") in ("keyword", "header-split")
            conf = ("verified" if ok and (is_forest or bool(cross_ev) or arm_keyword)
                    else "needs_review" if ok else "failed")
        elif "sete" in r and r.get("te") is not None:
            if r.get("sete") is None:
                # 连续型 MD 缺 n → 无法算 SE，数据不完整，待人工补 n
                checks, conf = ["missing-n: SE not computable"], "needs_review"
            else:
                # check_te_sete 的 ci 需与 te 同尺度：HR/OR/RR 的 te 为 ln 值，
                # reported.ci 是原始尺度 → 先取 ln 再校验；MD 的 te 本就是原值
                rep_ci = (r.get("reported") or {}).get("ci")
                raw_ci = list(rep_ci) if rep_ci else None
                if rep_ci is not None and r.get("measure") in (
                        "HR", "OR", "RR", "HR/OR/RR") and min(rep_ci) > 0:
                    rep_ci = [math.log(rep_ci[0]), math.log(rep_ci[1])]
                ok, checks, rec = check_te_sete(r["te"], r["sete"], ci=rep_ci)
                tpl = meta.get("template", "")
                if ok and raw_ci and min(raw_ci) > 0:
                    cross_ev = _cross_source_evidence(
                        (r.get("reported") or {}).get("est"), raw_ci,
                        evidence_pool, meta.get("anchor"))
                    if cross_ev:
                        checks.append("cross-source-verified: %s" % (
                            cross_ev.get("anchor") or cross_ev.get("source")
                            or cross_ev.get("study") or "evidence"))
                        cross_source_ct += 1
                # 表头度量明确 + 数值自洽的效应量表 → verified；
                # measure_inferred（无法判定 HR/OR/RR）与行内 mean±SD 配对仍 needs_review。
                explicit = (r.get("measure") not in (None, "HR/OR/RR")
                            and not meta.get("measure_inferred"))
                strong_table = tpl in ("T_SPLIT_CI", "T_FOREST_TABLE",
                                       "T_EFFECT_TABLE", "T_CONT_BETA")
                conf = ("verified" if ok and (bool(cross_ev) or
                                              (explicit and strong_table))
                        else "needs_review" if ok else "failed")
        else:
            ok, checks, conf = False, ["no-template"], "failed"
        r["_review"] = {"confidence": conf, "checks": checks, **meta}
        # 叙述句 study 残片 → 追加 issue（数值行保留，study 已置空，交人工/LLM 处理）
        if meta.get("study_extraction") == "fragment_rejected":
            _issues = r["_review"].setdefault("issues", [])
            if "narrative_fragment_as_study" not in _issues:
                _issues.append("narrative_fragment_as_study")
        if cross_ev:
            r["_review"]["cross_source"] = {
                "anchor": cross_ev.get("anchor"),
                "source": cross_ev.get("source"),
                "study": cross_ev.get("study"),
            }
        review.append({"study": r.get("study"), "measure": r.get("measure"),
                       "confidence": conf, "anchor": meta.get("anchor"),
                       "checks": checks})

    # 互证去重：正文叙述行被表格行数值印证后仅作证据（锚点已写进表格行
    # _review.cross_source），不再作为独立数据行，避免同一效应被重复合并。
    consumed_anchors = set()
    for r in rows:
        cs = (r.get("_review") or {}).get("cross_source") or {}
        if cs.get("anchor"):
            consumed_anchors.add(cs["anchor"])
    dup_dropped = []
    if consumed_anchors:
        kept_rows, kept_review = [], []
        for r, rv in zip(rows, review):
            rev = r.get("_review") or {}
            if (rev.get("source") == "narrative"
                    and rev.get("anchor") in consumed_anchors):
                dup_dropped.append({"study": r.get("study"),
                                    "anchor": rev.get("anchor")})
                continue
            kept_rows.append(r)
            kept_review.append(rv)
        rows, review = kept_rows, kept_review

    # 同表内重复 study（不同人群）标注：不删行、不改数值，只加 population
    # 与 issue，防止合并时把同一试验的不同人群当独立研究（独立性假设红线）。
    pop_flagged = _annotate_population_groups(rows, doc["pages"])

    # 正文候选全部列为 needs_review 项（供审核台逐条处理）
    for cand in candidates:
        meta = cand.get("_meta") or {}
        if cand.get("kind") == "pvalue":
            review.append({"kind": "pvalue", "confidence": "needs_review",
                           "page": meta.get("page"), "reported": cand.get("reported"),
                           "anchor": meta.get("anchor")})
        else:
            review.append({"kind": cand.get("kind", "candidate"),
                           "confidence": "needs_review", "page": cand.get("page"),
                           "snippet": cand.get("snippet"),
                           "payload": cand.get("payload")})

    n_v = sum(1 for x in review if x.get("confidence") == "verified")
    n_r = sum(1 for x in review if x.get("confidence") == "needs_review")
    # 2026-12-14 用户裁定：表格 vs 叙述冲突 → 以表格为准（只记录，不改数值/不提置信）
    n_table_conflict = arbitrate_table_over_narrative(rows, candidates)
    # 粗级别全量候选：默认开启；mode='fine' 时为空（保持旧行为）。
    # 独立于严格抽取结果，不参与任何置信路由/互证去重，纯供用户判定。
    coarse = (coarse_candidates(doc["pages"], effect_type=batch_effect_type)
              if mode != "fine" else [])
    return {"rows": rows, "candidates": candidates,
            "coarse_candidates": coarse,
            "batch_effect_type": batch_effect_type,
            "study_characteristics": study_characteristics,
            "n_pages": doc["n_pages"],
            "doc_type": doc_type, "doc_type_confidence": cls["confidence"],
            "review_summary": {
                "n_rows": len(rows), "verified": n_v, "needs_review": n_r,
                "cross_source_verified": cross_source_ct,
                "cross_source_deduped": len(dup_dropped),
                "cross_source_dropped": dup_dropped,
                "table_over_narrative_conflicts": n_table_conflict,
                "population_groups_flagged": pop_flagged,
                "extraction_mode": mode,
                "batch_effect_type": batch_effect_type,
                "coarse_candidates": len(coarse),
                "coarse_by_kind": dict(__import__("collections").Counter(
                    c.get("kind") for c in coarse)),
                "ocr_pages": sum(1 for p in doc["pages"] if p.get("ocr")),
                # 类型仅作标注：excluded 恒 False（键位保留以兼容旧消费点）
                "excluded": False,
                "doc_type": doc_type,
                "doc_type_confidence": cls["confidence"],
                "signals": cls.get("signals") or [],
                "type_notice": (("疑似%s（置信 %s）——本类文献通常不含原始 2×2 表，"
                                 "抽取为 0 行属正常；是否保留由人工在闸位确认"
                                 % (_TYPE_CN[doc_type], cls["confidence"]))
                                if doc_type in _TYPE_CN else None),
                "tier_report": tier_report,
                "unresolved": unresolved,
                "note": "verified 行须满足勾稽全过且至少一项强证据：表头臂名明确、"
                        "正文/外部摘要数值互证、同表 2×2+HR 双源、表头度量明确的"
                        "效应量表；仍建议抽检。needs_review 行必须人工确认后经 "
                        "extraction_guard stamp --confirm 方可进 Block B。"
                        "unresolved 页为多级降级后仍无法解析者，如实上报待人工"
                        "（scanned=OCR 失败或已关闭；all-tiers-no-template-hit="
                        "表结构非标准/版式未覆盖），不硬造、不误抓"}}


def to_a4_rows(result, study_prefix="S"):
    """提取结果 → fullflow A4 extraction_table 兼容行。

    兼容原行为：剥掉 _ 前缀内部字段。但**保留**可溯源的公开元数据
    （source_page / anchor / confidence / measure / arm），供工作台「逐篇文档展示」
    把抽取值与原文页码锚点对应起来（pdf_extractor v0.1.1 起）。
    """
    out = []
    for i, r in enumerate(result.get("rows", []), 1):
        row = {k: v for k, v in r.items() if not k.startswith("_") and v is not None}
        # 从 _review 提升溯源字段（原名 page 易与 row 内字段冲突 → 改名 source_page）
        rev = r.get("_review") or {}
        if "source_page" not in row and rev.get("page") is not None:
            row["source_page"] = rev["page"]
        if "anchor" not in row and rev.get("anchor"):
            row["anchor"] = rev["anchor"]
        if "confidence" not in row and rev.get("confidence"):
            row["confidence"] = rev["confidence"]
        row["study"] = row.get("study") or f"{study_prefix}{i}"
        out.append(row)
    return out


def extract_sections(pdf_path, max_chars_per_section=6000):
    """从 PDF 按章节切片文本（用于 C 档写作参考，非数据抽取）。

    返回 {abstract, introduction, methods, results, discussion, conclusion, other}
    每个字段为该章节的全文切片（截到 max_chars_per_section）。

    策略：纯 fitz 文本 + 正则锚点分节，不依赖表格/布局检测。
    章节标题允许编号前缀（"1 Introduction"、"2. Methods"、"RESULTS" 等）。
    若 PDF 无明确章节锚点 → 全部进 'other'。
    """
    import fitz as _fitz
    import re as _re
    pdf_path = _norm_path(pdf_path)
    if not os.path.isfile(pdf_path):
        return {}

    try:
        with _fitz.open(pdf_path) as doc:
            pages = [p.get_text() or "" for p in doc]
    except Exception:
        return {}

    if not pages:
        return {}

    full_text = "\f".join(pages)

    _SECTION_PATTERNS = [
        ("abstract",      r"(?:^|\n|\f)(?:[ \t]*\d+\.?[ \t]+)?(?:abstract|summary|executive\s+summary|opinion\s+statement)\b"),
        ("introduction",  r"(?:^|\n|\f)(?:[ \t]*\d+\.?[ \t]+)?(?:introduction|background|rationale)\b"),
        ("methods",       r"(?:^|\n|\f)(?:[ \t]*\d+\.?[ \t]+)?(?:methods?|methodology|materials?\s+and\s+methods?|study\s+design|search\s+strategy)\b"),
        ("results",       r"(?:^|\n|\f)(?:[ \t]*\d+\.?[ \t]+)?(?:results?|\bfindings\b(?!\s+(?:in|of|from|that|are|were|suggest|show|indicate|reveal|demonstrate|confirm))|outcomes\b(?!\s+(?:for|of|in|and|were|was|are|is|data))|analysis)\b"),
        ("discussion",    r"(?:^|\n|\f)(?:[ \t]*\d+\.?[ \t]+)?(?:discussion\b(?!\s+(?:and|of|section))|commentary|interpretation)\b"),
        ("conclusion",    r"(?:^|\n|\f)(?:[ \t]*\d+\.?[ \t]+)?(?:conclusions?|concluding|summary\s+and\s+conclusion|implications?\s+of)\b"),
    ]

    lower = full_text.lower()
    anchors = []
    for key, pat in _SECTION_PATTERNS:
        for m in _re.finditer(pat, lower, _re.MULTILINE):
            anchors.append((m.start(), key))
            break
    anchors.sort(key=lambda x: x[0])

    out = {k: "" for k, _ in _SECTION_PATTERNS}
    out["other"] = ""

    if not anchors:
        out["other"] = full_text[:max_chars_per_section * 3]
        return out

    for i, (start, key) in enumerate(anchors):
        end = anchors[i + 1][0] if i + 1 < len(anchors) else len(full_text)
        chunk = full_text[start:end].strip()
        if len(chunk) > max_chars_per_section:
            trunc = chunk[:max_chars_per_section]
            last_para = trunc.rfind("\n\n")
            if last_para > int(max_chars_per_section * 0.7):
                chunk = trunc[:last_para]
            else:
                chunk = trunc
        out[key] = chunk

    pre = full_text[:anchors[0][0]].strip()
    if pre:
        out["other"] = (pre[:max_chars_per_section] +
                        (("\n\n" + out["other"]) if out["other"] else ""))

    return out


if __name__ == "__main__":  # 供 CLI 冒烟：python pdf_extractor.py <pdf>
    import sys
    if len(sys.argv) > 2 and sys.argv[1] == "--sections":
        secs = extract_sections(sys.argv[2])
        print(json.dumps({k: (v[:200] + "..." if len(v) > 200 else v)
                          for k, v in secs.items() if v},
                         ensure_ascii=False, indent=2))
    else:
        res = extract(sys.argv[1])
        print(json.dumps(res["review_summary"], ensure_ascii=False, indent=2))
        for r in res["rows"]:
            print(json.dumps({k: r[k] for k in r if k != "_review"},
                             ensure_ascii=False))
