# -*- coding: utf-8 -*-
"""网页功能开关（单一真源，2026-12-16 口径）。

背景 —— 现行裁定：
    「A4 独立阶段关闭；PDF 抽取与审核在工作台「数据获取 / 数据提取」tab 内完成，
     计算链止于 A3，B1 接收 tab 审核后的数据。」（2026-12-09 / 12-10）
    网页另提供 A1 选题评估、B1 合并计算、系统选项与完整报告（后台 LLM）。

设计原则：
- **集中开关**：后端（block_a / fullflow / form_schema / server）与前端（GET /api/features）
  读同一份定义，不散落魔法布尔值。
- **隐藏 ≠ 删除**：所有被隐藏的能力代码原样保留，恢复只需把对应值改回 True
  （或临时用环境变量覆盖，便于线上排查）。
- 语义：True = 提供该功能；False = 隐藏。

环境变量覆盖（临时调试 / CI，无需改代码）：
    CT_FEATURE_A4_EXTRACTION=1     → 恢复 A4 数据提取
    CT_FEATURE_FASTPATH_PDF=1      → 恢复「自备 PDF 跳 A4」通道
    CT_FEATURE_FASTPATH_RAW_CSV=1  → 开关「自备原始数据进 B」通道（默认已开）
    CT_FEATURE_FASTPATH_DRAFT=1    → 开关「自备 B 信封进 C」通道（默认已开）
"""

import os

#: 功能开关表（True = 提供；False = 隐藏）
FEATURES = {
    # A4 数据获取：2026-12-16 用户裁定「A4 编码正式启用」——A4.data_extraction 已成为
    # 「数据获取」tab 的正式阶段编码（时间轴/会话状态可见），不再是隐藏备用。
    # ⚠️ 本开关控制的是 **fullflow 自动抽取旁路**（block_a A4 阶段 / /api/upload_pdf /
    # /api/upload_pdf_auto / fastpath data_mode="pdf"），仍保持 False：数据获取执行走下方
    # review_tab 的人工路径，避免 fullflow 再跑一遍 A4 造成重复抽取。开关与「A4 编码可见」
    # 已解耦（form_schema / 前端 STAGE_ORDER 恒定含 A4），翻本开关只影响自动抽取阶梯。
    "a4_extraction": False,
    # 数据提取 tab（2026-12-10 收编）：工作台内原生完成「选文献 / 上传 PDF → 抽取
    # → 审核 → 提交进 B1」。此开关**只放行 pdf_extractor 抽取**，不激活已从流程移除
    # 的 A4 阶段（流程尾部仍止于 A3），故与 a4_extraction 分立；8766 外部审阅服务
    # 随之废弃（tab 不再依赖本地手动启动的服务）。
    "review_tab": True,
    # 依赖 a4_extraction；A4 关闭后该通道随之关闭。
    "fastpath_pdf": False,
    # 开始页「我已备好原始数据 → 直接进 B 部分合并计算」（2026-09-17 重新开放）
    "fastpath_raw_csv": True,
    # 开始页「我已备好 B 信封 → 直接进 C 部分撰稿」（2026-09-17 新增：
    # 后端 run_fastpath("draft") 早已支持，但「论文撰写」锁定期间入口关闭，
    # 避免绕过锁定；恢复写作模块时同步改回 True（前后端一起改）。
    "fastpath_draft": False,
}

_ENV_KEYS = {
    "a4_extraction": "CT_FEATURE_A4_EXTRACTION",
    "review_tab": "CT_FEATURE_REVIEW_TAB",
    "fastpath_pdf": "CT_FEATURE_FASTPATH_PDF",
    "fastpath_raw_csv": "CT_FEATURE_FASTPATH_RAW_CSV",
    "fastpath_draft": "CT_FEATURE_FASTPATH_DRAFT",
}

_TRUE_WORDS = ("1", "true", "yes", "on", "y", "t")


def enabled(name):
    """读取开关。环境变量优先；未知名字返回 True（未知项不误伤既有能力）。"""
    env_key = _ENV_KEYS.get(name)
    if env_key:
        raw = os.environ.get(env_key)
        if raw is not None and str(raw).strip() != "":
            return str(raw).strip().lower() in _TRUE_WORDS
    return bool(FEATURES.get(name, True))


def a4_extraction_enabled():
    """A4 数据提取是否启用（block_a 抽取路径 / fullflow 推进逻辑共用）。"""
    return enabled("a4_extraction")


def review_tab_enabled():
    """数据提取 tab 是否启用（tab 内上传 / 抽取 / 审核 / 提交共用）。

    2026-12-10：收编外部 8766 审阅器后，tab 改由工作台服务端承载；
    与 a4_extraction 分立，本开关只影响「tab 内本地 PDF 抽取」，不影响流程阶段。
    """
    return enabled("review_tab")


def as_dict():
    """开关快照（供 build_state 与 GET /api/features 下发前端）。"""
    return {k: enabled(k) for k in FEATURES}
