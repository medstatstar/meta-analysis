#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""llm_prefill.py — 技能端 LLM 环节外化的「待办 / 预填」契约。

WHY THIS EXISTS
---------------
技能（Agent）上下文里，宿主 WorkBuddy 的内嵌模型本身就在回路中，一次翻译或一次
0–5 分判断对它来说是顺手的事。但工作台（FastAPI 独立进程）里 Agent 不在回路，
只能自己发 HTTP。两条路此前共用同一套 adapters，导致技能端也白跑一趟网络。

本模块只做一件事：把「需要模型做的事」变成一份**可交付给 Agent 的待办清单**，
以及一份**Agent 交回来的结果文件**。判定规则、阈值、prompt 的价值密度全部留在
原有模块（topic_translate / block_a），本文件不含任何业务判断。

边界（重要）
------------
- **只服务技能端**。工作台 llm_mode 恒为 http，永不进入本模块。
- **零第三方依赖**：标准库 only。
- **不缓存跨主题结果**：指纹不符一律视为未命中，宁可让 Agent 重做一次，
  也不拿上一个选题的翻译去检索下一个选题。
- **失败即降级为待办**，不抛业务错误、不写半成品。

文件布局（默认 .meta_llm/，可用 META_LLM_DIR 覆盖）
---------------------------------------------------
  need.<fp>.json          本次要 Agent 完成的任务清单（脚本写出）
  <task>.<fp>.json        Agent 回填的结果（Agent 写出，脚本读）
  .gitignore              自建，避免结果文件误入版本库

指纹 fp 由「选题 + PICOS + 任务输入」算出，同一输入重复跑复用同一文件名，
输入一变文件名即变 —— 这是防止串题的唯一手段。
"""
import hashlib
import json
import os
import tempfile

_SKILL = "meta-analysis"
_DIR_ENV = "META_LLM_DIR"
_DEFAULT_DIR = ".meta_llm"


class LLMNeedRequired(Exception):
    """agent 模式下缺少模型产物 → 由入口捕获，输出 need 清单并以 exit 3 结束。

    带上 tasks 而不是直接打印，是为了让入口决定输出形态（stdout JSON / 文件），
    并让单元测试可以断言「要了哪几项」而不解析 stdout。
    """

    def __init__(self, tasks, fingerprint=""):
        self.tasks = list(tasks or [])
        self.fingerprint = fingerprint
        super().__init__("need_llm: " + ", ".join(t.get("id", "?") for t in self.tasks))


def llm_dir(create=True):
    """预填目录（绝对路径）。META_LLM_DIR 优先，默认当前工作目录下 .meta_llm。"""
    d = os.environ.get(_DIR_ENV, "").strip() or _DEFAULT_DIR
    d = os.path.abspath(os.path.expanduser(d))
    if create:
        try:
            os.makedirs(d, exist_ok=True)
            gi = os.path.join(d, ".gitignore")
            if not os.path.exists(gi):
                with open(gi, "w", encoding="utf-8") as f:
                    f.write("# 技能端 LLM 预填产物（运行时生成，不入库）\n*\n")
        except OSError:
            pass
    return d


def fingerprint(*parts):
    """稳定指纹：任意可 JSON 序列化的片段 → 12 位十六进制。

    排序键后再序列化，保证 dict 顺序不影响结果（同一 PICOS 不同书写顺序不该
    产生两份待办）。无法序列化的对象退化为 repr，不影响主流程。
    """
    h = hashlib.sha256()
    for p in parts:
        try:
            s = json.dumps(p, ensure_ascii=False, sort_keys=True, default=repr)
        except (TypeError, ValueError):
            s = repr(p)
        h.update(s.encode("utf-8"))
        h.update(b"\x1f")
    return h.hexdigest()[:12]


def result_path(task_id, fp):
    return os.path.join(llm_dir(), "%s.%s.json" % (task_id, fp))


def need_path(fp):
    return os.path.join(llm_dir(), "need.%s.json" % fp)


def _read_json(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            obj = json.load(f)
        return obj if isinstance(obj, dict) else None
    except (OSError, ValueError):
        return None


def _write_json_atomic(path, obj):
    """先写临时文件再替换：避免 Agent 读到写了一半的 JSON。"""
    d = os.path.dirname(path) or "."
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp_", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp, path)
        return True
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return False


def read_result(task_id, fp, required_keys=None):
    """读 Agent 回填的结果。

    返回 dict；缺失/损坏/指纹不符/关键键为空 → 一律返回 None（调用方据此
    重新发起待办）。required_keys 里任一键缺失或空串即视为无效。
    """
    obj = _read_json(result_path(task_id, fp))
    if not obj:
        return None
    if str(obj.get("fingerprint") or "") != str(fp):
        return None
    payload = obj.get("result")
    if not isinstance(payload, dict):
        return None
    for k in (required_keys or ()):
        v = payload.get(k)
        if v is None:
            return None
        if isinstance(v, str) and not v.strip():
            return None
    return payload


def save_result(task_id, fp, payload, engine="agent", model=""):
    """供本地调试/测试直接落结果（技能端由 Agent 自己写文件，不走这里）。"""
    return _write_json_atomic(result_path(task_id, fp), {
        "skill": _SKILL, "task": task_id, "fingerprint": fp,
        "engine": engine, "model": model, "result": payload,
    })


def make_task(task_id, system, user, schema, note="", extra=None):
    """构造一条待办。system/user 是**已存在的**提示词，本模块不生产提示词。"""
    t = {
        "id": task_id,
        "prompt": {"system": system, "user": user},
        "output_schema": schema,
        "note": note,
    }
    if extra:
        t.update(extra)
    return t


def build_need(tasks, fp, extra=None):
    """待办清单（脚本 stdout 输出的正体）。tasks 里补上各自 out_file。"""
    out_tasks = []
    for t in tasks:
        t = dict(t)
        t["out_file"] = result_path(t["id"], fp)
        out_tasks.append(t)
    doc = {
        "status": "need_llm",
        "skill": _SKILL,
        "mode": "agent",
        "fingerprint": fp,
        "tasks": out_tasks,
        "how_to": (
            "逐项按 prompt 生成内容，校验通过后写入对应 out_file："
            '{"skill":"meta-analysis","task":"<id>","fingerprint":"%s","result":{...}}。'
            "全部写完后重跑原命令即可继续；不要改动 fingerprint。" % fp
        ),
    }
    if extra:
        doc.update(extra)
    return doc


def emit_need(tasks, fp, out_json=True, extra=None):
    """写 need 文件并（可选）打印到 stdout。返回清单 dict。"""
    doc = build_need(tasks, fp, extra=extra)
    if out_json:
        _write_json_atomic(need_path(fp), doc)
        print(json.dumps(doc, ensure_ascii=False, indent=2))
    return doc


__all__ = [
    "LLMNeedRequired", "llm_dir", "fingerprint", "result_path", "need_path",
    "read_result", "save_result", "make_task", "build_need", "emit_need",
]
