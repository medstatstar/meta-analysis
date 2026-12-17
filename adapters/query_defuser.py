"""共享检索式防御：剔除「结果/获益导向短语」作为必选 AND 词（假 0 修复）。

2026-12-14 根因：主题里的 `renal protection` / `cardiovascular benefits` 是 O（结局）
维度，被当成 P/I 的必选限定词做 `[tiab]` AND 时，同一主题的 RCT 命中从 78 塌到 0。
此类短语在任何「主题→检索式」构造路径上都会造成假 0，故在 ct-literature
执行器层（fetch_pubmed / fetch_europepmc）统一拦截。

【架构约定：主源 + 副本拷贝，不做运行时跨技能 import】
线上共用一台后端服务器时跨技能调用没问题，但**发布出去的技能端不保证同时
安装 ct-literature**；运行时 import 另一个技能会 ModuleNotFoundError。
因此：本文件是唯一 MASTER，其它技能发布时把本文件**逐字节复制**到自身
`adapters/query_defuser.py`，副本不得手工编辑。改主源后由
`ct-base/scripts/publish_inject.py` 逐字注入副本，`ct-base/scripts/shared_sync_check.py`
在发布前拦截漂移。（历史上曾用 cross_skill_loader 动态加载，已按发布场景废弃。）

只动**结构化检索式**（含布尔 AND/OR 或字段标签），纯自然语言主题不介入。
只剔除「器官/系统 + protection/benefit(s)」短语整体，保留 renal / cardiovascular
等真实限定语。幂等；剔空时保留原串。
"""
import re as _re

MASTER_SOURCE = "ct-base/adapters/query_defuser.py"
MASTER_VERSION = "2026-12-14.2"

_OUTCOME_RE = _re.compile(r"\b\w+[\s-]+(?:protection|benefits?)\b", _re.I)
_NOMINAL_RE = _re.compile(r"\b(?:reno|cardio)protection\b", _re.I)
_STRUCTURED_RE = _re.compile(r"\bAND\b|\bOR\b|\[[A-Za-z]{2,6}\]", _re.I)
_FIELD_RE = _re.compile(r"\[[A-Za-z][A-Za-z _-]{0,20}\]")


def _core_words(s):
    cleaned = _FIELD_RE.sub(" ", s)
    toks = _re.findall(r"[A-Za-z][A-Za-z0-9-]+", cleaned)
    stop = {"and", "or", "not", "the", "of", "in", "for", "with", "to", "a", "an"}
    return [t.lower() for t in toks if t.lower() not in stop]


def drop_outcome_phrases(text):
    """【假 0 修复单一真源】剔除结果/获益导向短语（O 维度），供所有技能引用。

    只做文本级剔除，不判断是否结构化——因此既能喂给裸主题串（meta-analysis
    `literature_probe._drop_outcome_phrases` 委托本函数），也能被本模块 `defuse()`
    用于结构化检索式。两处正则常量是本文件仅有的定义，其它技能不得再复制。

    CT 系列其它技能使用本技能内的**逐字节副本**：
        from .query_defuser import drop_outcome_phrases
    副本由 ct-base/scripts/publish_inject.py 从 MASTER 注入，禁止自行改写正则。
    """
    s = str(text or "").strip()
    if not s:
        return s
    out = _OUTCOME_RE.sub(" ", s)
    out = _NOMINAL_RE.sub(" ", out)
    # 带引号的短语被剔词后残留独立空引号 ""，只清独立者，避免跨界合并相邻正常短语
    out = _re.sub(r'(?<!\S)"\s*"(?!\S)', " ", out)
    return _re.sub(r"\s+", " ", out).strip()


def defuse(query):
    """返回 (cleaned, changed)；纯主题串 / 剔除后过空时原样返回。"""
    s = str(query or "")
    if not s or not _STRUCTURED_RE.search(s):
        return s, False
    out = _OUTCOME_RE.sub(" ", s)
    out = _NOMINAL_RE.sub(" ", out)
    # 清理由剔除产生的空短语+字段标签，如 (" "[tiab]) / " "[tiab]
    out = _re.sub(r'\(\s*"\s*"\s*\)', " ", out)
    out = _re.sub(r'"\s*"\s*\[[A-Za-z][A-Za-z _-]{0,20}\]', " ", out)
    # 循环清理空括号、只剩布尔算子的括号、孤立布尔算子（直到稳定）
    for _ in range(4):
        prev = out
        out = _re.sub(r"\(\s*\)", " ", out)
        out = _re.sub(r"\(\s*(?:AND|OR)(?:\s+(?:AND|OR))*\s*\)", " ", out)
        out = _re.sub(r"\b(AND|OR)\s+(?=\bAND\b|\bOR\b)", "", out)
        out = _re.sub(r"\s+", " ", out).strip()
        if out == prev:
            break
    # 清行首/行尾孤立布尔算子（结果短语位于首位时曾留下前导 AND，导致检索式非法→0 命中）
    out = _re.sub(r"^(?:AND|OR)\s+", "", out).strip()
    out = _re.sub(r"\s+(?:AND|OR)$", "", out).strip()
    out = out.strip(" ,;")
    out = _re.sub(r"\s+", " ", out).strip()
    if len(_core_words(out)) < 2:
        return s, False
    return out, out != s
