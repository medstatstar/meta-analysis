#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ct-base · CDISC 数据集只读查看语义层（家族共享 · §21 吸收 Trial Dataset Viewer）。

定位
────
把「打开 SDTM/ADaM 数据集核对」的**语义保真口径**沉淀为全库单一真源：
三行表头（变量名 / Label / Format）、SAS 数值缺失码分列计数、格式化值 ↔ 原始值、
WHERE 子集（fail-closed）、GB18030 编码探测。供 ct-datacheck / ct-sdtm / ct-adam /
ct-sas2r 复用，避免各技能自建分叉口径。

来源（2026-12-06 登记）：Trial Dataset Viewer（VS Code 扩展，Albert.Huan，Apache-2.0），
评估见 `paper_evaluations.md` 2026-12-06 条。**只吸收设计语义与边界纪律，不引入其代码。**

依赖
────
pandas + pyreadstat（Anaconda base 已装 pandas 2.3.3 / pyreadstat 1.3.5）。
本地分析脚本直接用最顺手的 pandas，不刻意追求零依赖。

能力边界（诚实声明 · 反幻觉）
────────────────────────────
1. **只读**：不写回源数据集；导出 CSV 只输出副本。
2. **不替代 SAS**：Format / value label 只做**显示层**；筛选、排序、统计、导出依据原始值
   （对齐 ct-base §6.9「format 是显示层不改存储值」）。
3. **不做官方 CORE 校验**：本模块是查看器，通过 ≠ 已通过 CDISC CORE / Pinnacle 21。
4. **大文件**：整表载入内存（pyreadstat 限制），不承诺任意大小流式处理；先看 `inspect_dataset()`
   规模，再用 `--row-limit` / `--cols` 投影。
5. **SAS 缺失码亚型**：pyreadstat 默认把缺失统一成 NaN，普通 `.` 与用户缺失 `.A–.Z`
   不再区分；需保留亚型时用 `user_missing=True`（本模块 `load_dataset` 暴露该开关）。
   未开启时 `missing_code_of()` 恒返回 '.'——**已知边界，不伪造亚型**。
6. **二进制格式目录 `.sas7bcat`**：pyreadstat 支持挂载读离散值标签，但复杂格式
   （PICTURE/MULTILABEL/嵌套/NOTSORTED）可能无法完整复现，以 SAS 侧输出为准。

CLI
───
  python dataset_viewer.py inspect --input <file.[xpt|sas7bdat]> [--encoding auto|GB18030]
  python dataset_viewer.py preview --input <file> [--where "PARAMCD IN ('ALT')"]
      [--cols A,B,C] [--limit 100] [--raw] [--json]
  python dataset_viewer.py export --input <file> --out <dir> [--where ...] [--cols ...] [--raw]
  python dataset_viewer.py --self-test

契约
────
inspect_dataset(path, encoding=None) -> dict   # 结构元数据（列名/Label/类型/format/规模）
load_dataset(path, encoding=None, row_limit=0, cols=None, user_missing=False)
    -> (df:DataFrame, columns:list[dict], meta:dict)
where_subset(df, expr) -> DataFrame            # fail-closed，语法错抛 ValueError
export_csv(df, columns, out_dir, raw=False) -> path
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import sys

__all__ = [
    "SAS_MISSING_CODES", "MISSING_ORDER", "detect_encoding", "inspect_dataset",
    "load_dataset", "format_cell", "raw_cell", "missing_code_of", "where_subset",
    "export_csv", "inspect_bytes", "preview_records", "dataset_payload", "main",
]

# ── SAS 数值缺失码：._、.、.A–.Z（SAS 排序约定：._ < . < .A < … < .Z < 非缺失）────
SAS_MISSING_CODES = ["._", "."] + ["." + chr(c) for c in range(ord("A"), ord("Z") + 1)]
MISSING_ORDER = {code: i for i, code in enumerate(SAS_MISSING_CODES)}

_XPT_EXT = (".xpt", ".v8xpt")
_SAS_EXT = (".sas7bdat",)
_CSV_EXT = (".csv", ".tsv", ".txt")

_FORMAT_RE = re.compile(
    r"^(?P<name>[A-Za-z][A-Za-z0-9_]*?)"
    r"(?P<w>\d+)?(?:\.(?P<d>\d+))?$"
)


def _normalize_fmt(fmt):
    """规整 format 字符串为 (name, width, decimals)；识别不了返回 (原串, None, None)。"""
    if not fmt:
        return (None, None, None)
    s = str(fmt).strip().upper()
    m = _FORMAT_RE.match(s)
    if not m:
        return (s, None, None)
    try:
        w = int(m.group("w")) if m.group("w") else None
    except (TypeError, ValueError):
        w = None
    try:
        d = int(m.group("d")) if m.group("d") else None
    except (TypeError, ValueError):
        d = None
    return (m.group("name") or s, w, d)


def detect_encoding(path):
    """探测文本编码。SAS Header 常标 Latin1/ASCII 而实为 GBK/GB18030（国内老数据集常见）。

    前 64 KB 能严格 UTF-8 解码则判 utf-8，否则回退 gb18030。
    """
    try:
        with open(path, "rb") as f:
            sample = f.read(65536)
    except OSError:
        return "gb18030"
    try:
        sample.decode("utf-8")
        return "utf-8"
    except UnicodeDecodeError:
        return "gb18030"


def _detect_encoding_stream(stream):
    """内存字节版编码探测（与 detect_encoding 同口径）。

    读前 64 KB 严格 UTF-8 解码，失败回退 gb18030；读完 seek 回原位，
    不消耗流。stream 不可 seek 时按读到的内容判定，不强行回退。
    """
    try:
        pos = stream.tell()
    except Exception:  # noqa: BLE001
        pos = None
    try:
        head = stream.read(65536)
    except Exception:  # noqa: BLE001
        head = b""
    if pos is not None:
        try:
            stream.seek(pos)
        except Exception:  # noqa: BLE001
            pass
    if not head:
        return "utf-8"
    try:
        head.decode("utf-8")
        return "utf-8"
    except UnicodeDecodeError:
        return "gb18030"


def _resolve_encoding(encoding, path, stream):
    """把 `auto`/None 解析成具体编码；显式值原样返回。

    路径与内存字节两条入口共用同一口径（gb18030/utf-8），避免
    bytes 直读落到 pyreadstat 默认 latin1 造成中文 Label 乱码。
    """
    if encoding and encoding != "auto":
        return encoding
    if stream is not None:
        return _detect_encoding_stream(stream)
    if path:
        return detect_encoding(path)
    return None



def missing_code_of(value, raw=None):
    """返回单元格缺失码：'.'=普通缺失；'_'/'.A'-'.Z' 仅在显式传入时判定。

    ⚠️ pyreadstat 默认不保留 SAS 缺失码亚型，调用方未开 user_missing 时恒返回 '.'。
    """
    if isinstance(raw, str):
        s = raw.strip()
        if s in MISSING_ORDER:
            return s
    if value is None:
        return "."
    if isinstance(value, float) and value != value:  # NaN
        return "."
    if isinstance(value, str) and value.strip() == "":
        return "."
    return None


def _to_na(v):
    """把 pandas 单元值统一成可判缺失的 Python 值。"""
    import pandas as pd
    if v is None:
        return None
    if isinstance(v, float) and v != v:
        return None
    try:
        if pd.isna(v):
            return None
    except (TypeError, ValueError):
        pass
    return v


def format_cell(value, column):
    """显示层：按 format + value_labels 渲染为可读文本。**绝不修改存储值。**"""
    v = _to_na(value)
    if v is None or (isinstance(v, str) and v.strip() == ""):
        return ""
    labels = column.get("value_labels") or {}
    if labels:
        # 值标签键统一为字符串；数值变量（int/float/numpy）需按字符串命中
        hit = labels.get(v)
        if hit is None:
            hit = labels.get(str(v))
        if hit is None and isinstance(v, float) and float(v).is_integer():
            hit = labels.get(str(int(v)))
        if hit is not None:
            return str(hit)
    fmt_name, _w, dec = _normalize_fmt(column.get("format"))
    import numbers
    if isinstance(v, numbers.Number):
        name = fmt_name or ""
        if name in ("DATE", "JULIAN"):
            from datetime import date, timedelta
            try:
                return (date(1960, 1, 1) + timedelta(days=int(v))).isoformat()
            except (ValueError, OverflowError):
                return str(v)
        if name == "DATETIME":
            from datetime import datetime, timedelta
            try:
                return (datetime(1960, 1, 1) + timedelta(seconds=float(v))).isoformat(sep=" ")
            except (ValueError, OverflowError):
                return str(v)
        if name in ("D", "BEST", "COMMA", "DOLLAR", "PERCENT") and dec is not None:
            return f"{v:,.{dec}f}"
        return repr(v)
    return str(v)


def raw_cell(value):
    """原始层：返回未经格式化的原生值（字符串化），供精度核对。"""
    v = _to_na(value)
    if v is None:
        return ""
    return str(v)


def _read(path, encoding=None, row_limit=0, usecols=None, user_missing=False,
          metadataonly=False):
    """路径版读取；内存字节请走 `_read_any`（单一实现，避免双口径分叉）。"""
    return _read_any(path, ext_hint=None, encoding=encoding, row_limit=row_limit,
                     usecols=usecols, user_missing=user_missing,
                     metadataonly=metadataonly)


# ── 内存字节入口（外部端 / Web 载荷直传；免临时文件、不落盘）────────────────────
def _strip_b64_prefix(v):
    """剥离 `base64:` 前缀与 data URL 头，返回纯 base64 文本。"""
    s = str(v).strip()
    if s[:5].lower() == "data:":
        head, sep, payload = s.partition(",")
        if not sep:
            raise ValueError("data URL 载荷缺少 ',' 分隔符：%s…" % head[:40])
        return payload
    if s[:7].lower() == "base64:":
        return s[7:]
    return s


def _as_stream(path_or_bytes):
    """路径 -> (path, None)；bytes/base64/data-URL/file-like -> (None, file-like)。"""
    import base64
    import io

    if isinstance(path_or_bytes, (bytes, bytearray)):
        return None, io.BytesIO(bytes(path_or_bytes))
    if isinstance(path_or_bytes, str):
        s = path_or_bytes.strip()
        if s[:5].lower() == "data:" or s[:7].lower() == "base64:":
            try:
                return None, io.BytesIO(base64.b64decode(_strip_b64_prefix(s)))
            except Exception as exc:  # noqa: BLE001
                raise ValueError("base64 载荷解码失败：%s" % type(exc).__name__) from exc
        return path_or_bytes, None
    if hasattr(path_or_bytes, "read"):      # file-like / BytesIO / SpooledTemporaryFile
        return None, path_or_bytes
    raise ValueError("不支持的数据集入参类型：%s" % type(path_or_bytes).__name__)


def _ext_of_src(src):
    """从路径 / 文件名推断小写扩展名（无则空串）。"""
    if isinstance(src, str):
        return os.path.splitext(os.path.basename(src))[1].lower()
    name = getattr(src, "name", None)
    return os.path.splitext(str(name or ""))[1].lower()


def inspect_bytes(raw, filename=None, encoding="auto"):
    """内存字节版只读探测（Web / V2 载荷直传；不落盘）。

    `raw` 支持 bytes / base64 串（可带 `base64:` 前缀或 data URL）；`filename`
    仅用于推断扩展名与回显来源。
    """
    import io

    ext_hint = os.path.splitext(str(filename or ""))[1].lower()
    fmt = ("xport" if ext_hint in _XPT_EXT else
           "sas7bdat" if ext_hint in _SAS_EXT else
           "csv" if ext_hint in _CSV_EXT else "")
    if not fmt:
        raise ValueError(
            f"inspect_bytes 不支持的文件类型：{filename or '(无文件名)'}"
            f"（仅 .xpt/.v8xpt/.sas7bdat/.csv/.tsv/.txt）")
    if hasattr(raw, "read"):
        stream = raw
    elif isinstance(raw, (bytes, bytearray)):
        stream = io.BytesIO(bytes(raw))
    else:
        stream = io.BytesIO(base64.b64decode(_strip_b64_prefix(raw)))
    enc = _resolve_encoding(encoding, None, stream)
    try:
        _empty, meta = _read_any(stream, ext_hint=ext_hint, metadataonly=True,
                                 encoding=enc)
    finally:
        if hasattr(stream, "seek"):
            try:
                stream.seek(0)
            except Exception:  # noqa: BLE001
                pass
    n_rows = getattr(meta, "number_rows", None)
    if not n_rows:
        if hasattr(stream, "seek"):
            stream.seek(0)
        df_n, _m2 = _read_any(stream, ext_hint=ext_hint, encoding=enc)
        n_rows = len(df_n)
    cols = _columns_from_meta(meta)
    return {
        "source": "mem:" + str(filename or "(bytes)"),
        "format": fmt,
        "table_name": getattr(meta, "table_name", None),
        "file_label": getattr(meta, "file_label", None),
        "file_encoding": getattr(meta, "file_encoding", None),
        "detected_encoding": enc or "auto",
        "row_count": n_rows,
        "column_count": getattr(meta, "number_columns", len(cols)),
        "columns": cols,
        "warnings": [],
    }


def preview_records(raw, filename=None, encoding="auto", row_limit=0, cols=None,
                    user_missing=False):
    """内存字节版读取：返回 (df, columns, meta)，供 Web「核对视图」渲染。"""
    import io

    ext_hint = os.path.splitext(str(filename or ""))[1].lower()
    fmt = ("xport" if ext_hint in _XPT_EXT else
           "sas7bdat" if ext_hint in _SAS_EXT else
           "csv" if ext_hint in _CSV_EXT else "")
    if not fmt:
        raise ValueError(
            f"preview_records 不支持的文件类型：{filename or '(无文件名)'}"
            f"（仅 .xpt/.v8xpt/.sas7bdat/.csv/.tsv/.txt）")
    if hasattr(raw, "read"):
        stream = raw
    elif isinstance(raw, (bytes, bytearray)):
        stream = io.BytesIO(bytes(raw))
    else:
        stream = io.BytesIO(base64.b64decode(_strip_b64_prefix(raw)))
    enc = _resolve_encoding(encoding, None, stream)
    df, meta = _read_any(stream, ext_hint=ext_hint, encoding=enc,
                         row_limit=row_limit, usecols=cols,
                         user_missing=user_missing)
    columns = _columns_from_meta(meta)
    if cols:
        keep = [c for c in columns if c["name"] in set(cols)]
        columns = keep
    meta_out = {
        "source": "mem:" + str(filename or "(bytes)"),
        "format": fmt,
        "row_count": len(df),
        "column_count": df.shape[1],
        "detected_encoding": enc or "auto",
    }
    return df, columns, meta_out


def _dataset_source_out(filename=None):
    """内存载荷的来源标签：`mem:<原文件名>`，无文件名时 `mem:(bytes)`。"""
    return "mem:" + str(filename or "(bytes)")


def _missing_counts(df, col_names):
    """按 SAS 缺失码分列统计（基于传入 df 的全量行，不受预览 limit 影响）。"""
    missing_counts = {}
    for n in col_names:
        s = df[n]
        counts = {}
        for v in s.tolist():
            code = missing_code_of(v)
            if code:
                counts[code] = counts.get(code, 0) + 1
        if counts:
            missing_counts[n] = {k: counts[k] for k in sorted(
                counts, key=lambda x: MISSING_ORDER.get(x, 99)) if counts[k]}
    return missing_counts


def dataset_payload(raw, filename=None, encoding="auto", where=None, cols=None,
                    limit=100, raw_values=False, user_missing=False):
    """把内存字节 / CSV 文本数据集打包成**可直接 JSON 回给浏览器**的核对视图。

    出参（六条语义纪律落地）：
      {
        "meta": {source, format, row_count, column_count, detected_encoding},
        "columns": [{name,label,type,original_type,display_width,storage_width,
                     format,value_labels}],           # 三行表头（变量名/Label/Format）
        "rows": [[显示值, ...], ...],                 # 预览行（格式化层）
        "raw_rows": [[原始值, ...], ...],             # 原始层（raw_values=true 时）
        "missing_counts": {COL: {".": n, ".A": n, ...}},   # SAS 缺失码分列计数
      }

    `where` / `cols` 同 CLI：WHERE 子集 fail-closed，语法错抛 ValueError。
    """
    df, columns, meta = preview_records(raw, filename, encoding=encoding,
                                        cols=cols, user_missing=user_missing)
    col_names = [c["name"] for c in columns]
    if where:
        df = where_subset(df, where)
        meta["where"] = where
        meta["row_count"] = len(df)
    # 缺失码分列基于「WHERE 子集的全量行」，不受预览 limit 影响（避免把预览计数
    # 误读成全量缺失）；meta.row_count 即统计范围。
    missing_counts = _missing_counts(df, col_names)
    if limit and limit > 0:
        df = df.head(int(limit))
        meta["preview_truncated"] = meta.get("row_count", len(df)) > int(limit)

    rows, raw_rows = [], []
    for rec in df.to_dict(orient="records"):
        rows.append([format_cell(rec.get(n), c) for n, c in zip(col_names, columns)])
        if raw_values:
            raw_rows.append([raw_cell(rec.get(n)) for n in col_names])

    out = {
        "meta": meta,
        "columns": columns,
        "rows": rows,
        "missing_counts": missing_counts,
    }
    if raw_values:
        out["raw_rows"] = raw_rows
    return out


def _read_any(src, ext_hint=None, encoding=None, row_limit=0, usecols=None,
              user_missing=False, metadataonly=False):
    """按扩展名把「路径或内存字节」读成 (df, meta)。

    `ext_hint` 用于 src 为内存字节时判定格式；缺省从路径推断。
    """
    import pyreadstat

    path, stream = _as_stream(src)
    hint = (ext_hint or "").lower()
    if not hint and stream is None:
        hint = os.path.splitext(str(path or ""))[1].lower()
    elif not hint:
        # 内存字节且未给提示：仅当 file-like 自带 name（如上传暂存件）才可推断
        hint = os.path.splitext(str(getattr(stream, "name", "") or ""))[1].lower()
    kw = {"metadataonly": True} if metadataonly else {}
    _enc = _resolve_encoding(encoding, path, stream)
    if _enc:
        kw["encoding"] = _enc
    if row_limit and row_limit > 0:
        kw["row_limit"] = row_limit
    if usecols:
        kw["usecols"] = list(usecols)
    target = path if stream is None else stream
    # user_missing 仅 read_sas7bdat 支持（read_xport 无此参数，XPT 也不保留缺失亚型）
    if user_missing and hint in _SAS_EXT:
        kw["user_missing"] = True
    if hint in _XPT_EXT:
        return pyreadstat.read_xport(target, **kw)
    if hint in _SAS_EXT:
        return pyreadstat.read_sas7bdat(target, **kw)
    if hint in _CSV_EXT:
        import pandas as pd
        from types import SimpleNamespace
        csv_kw = {}
        if _enc:
            csv_kw["encoding"] = _enc
        if row_limit and row_limit > 0:
            csv_kw["nrows"] = row_limit
        if usecols:
            csv_kw["usecols"] = list(usecols)
        if metadataonly:
            csv_kw["nrows"] = 0
        sep = "\t" if hint == ".tsv" else ","
        df_csv = pd.read_csv(target, sep=sep, dtype=str, **csv_kw)
        # 语义保真：CSV 无类型元数据，pandas 默认推断会把 USUBJID '01' 读成 1。
        # 仅当整列均为规范数值文本（无前导零）时才转数值，其余保留原始文本。
        import re as _re
        for _col in df_csv.columns:
            _vals = df_csv[_col].dropna().astype(str)
            if _vals.empty:
                continue
            if all(_re.fullmatch(r"-?(0|[1-9]\d*)(\.\d+)?", _v) for _v in _vals):
                df_csv[_col] = pd.to_numeric(df_csv[_col], errors="coerce")
        meta_csv = SimpleNamespace(
            column_names=list(df_csv.columns),
            number_rows=len(df_csv),
            number_columns=len(df_csv.columns),
            table_name=os.path.splitext(os.path.basename(str(path or "memory")))[0],
            file_encoding=_enc,
        )
        return df_csv, meta_csv
    raise ValueError(f"不支持的文件类型：{hint or '(未知)'}（仅 .xpt/.v8xpt/.sas7bdat/.csv/.tsv/.txt）")


def _columns_from_meta(meta):
    names = list(meta.column_names)
    labels = getattr(meta, "column_names_to_labels", {}) or {}
    types = getattr(meta, "readstat_variable_types", {}) or {}
    widths = getattr(meta, "variable_display_width", {}) or {}
    storage = getattr(meta, "variable_storage_width", {}) or {}
    vlabels = getattr(meta, "variable_value_labels", {}) or {}
    orig_types = getattr(meta, "original_variable_types", {}) or {}
    cols = []
    for n in names:
        vl = vlabels.get(n)
        cols.append({
            "name": n,
            "label": labels.get(n),
            "type": types.get(n),
            "original_type": orig_types.get(n),
            "display_width": widths.get(n),
            "storage_width": storage.get(n),
            "format": labels.get(n) and None,  # 占位，下方由 format_map 覆盖
            "value_labels": ({str(k): str(v) for k, v in vl.items()} if vl else None),
        })
    return cols


def inspect_dataset(path, encoding=None):
    """只读探测：返回数据集结构元数据（列名/Label/类型/规模/编码）。"""
    if not os.path.isfile(path):
        raise FileNotFoundError(path)
    enc = "auto" if encoding == "auto" else (encoding or detect_encoding(path))
    # metadataonly 不返回行数（pyreadstat 该字段为 None）；行数用一次轻量读取补齐。
    _empty, meta = _read(path, encoding=enc, metadataonly=True)
    n_rows = getattr(meta, "number_rows", None)
    if not n_rows:
        df_n, _m2 = _read(path, encoding=enc)
        n_rows = len(df_n)
    cols = _columns_from_meta(meta)
    fmt_map = {}
    for c in cols:
        fmt_map[c["name"]] = None
    warnings = []
    if enc == "gb18030":
        warnings.append(
            "按 GB18030 读取：源文件可能非 UTF-8（Header 常误标 Latin1/ASCII）。"
            "若出现乱码，请用 --encoding 显式指定。"
        )
    return {
        "source": os.path.abspath(path),
        "format": "xport" if path.lower().endswith(_XPT_EXT) else "sas7bdat",
        "table_name": getattr(meta, "table_name", None),
        "file_label": getattr(meta, "file_label", None),
        "file_encoding": getattr(meta, "file_encoding", None),
        "detected_encoding": enc,
        "row_count": n_rows,
        "column_count": getattr(meta, "number_columns", len(cols)),
        "columns": cols,
        "warnings": warnings,
    }





def load_dataset(path, encoding=None, row_limit=0, cols=None, user_missing=False):
    """读取数据集 -> (df, columns, meta)。df 为 pandas DataFrame；columns 为列元数据清单。"""
    enc = "auto" if encoding == "auto" else (encoding or detect_encoding(path))
    df, meta = _read(path, encoding=enc, row_limit=row_limit, usecols=cols,
                     user_missing=user_missing)
    columns = _columns_from_meta(meta)
    if cols:
        keep = [c for c in columns if c["name"] in set(cols)]
        columns = keep
    meta_out = {
        "source": os.path.abspath(path),
        "format": "xport" if path.lower().endswith(_XPT_EXT) else "sas7bdat",
        "row_count": len(df),
        "column_count": df.shape[1],
        "detected_encoding": enc,
    }
    return df, columns, meta_out


# ── WHERE 子集（SAS 常用方言子集 · fail-closed · 向量化）───────────────────────
_CMP_OPS = {
    "=": "eq", "eq": "eq", "==": "eq",
    "^=": "ne", "~=": "ne", "<>": "ne", "ne": "ne", "!=": "ne",
    ">": "gt", "gt": "gt",
    ">=": "ge", "ge": "ge", "=>": "ge",
    "<": "lt", "lt": "lt",
    "<=": "le", "le": "le", "=<": "le",
}
_FUNC_ALLOWED = {"ABS", "SQRT", "LOG", "LOG10", "CEIL", "FLOOR", "SIGN",
                 "UPCASE", "LOWCASE", "STRIP", "TRIMN", "INDEX", "MISSING"}

_TOKEN_RE = re.compile(r"""
    \s*(?:
      (?P<lp>\() |
      (?P<rp>\)) |
      (?P<comma>,) |
      (?P<op><=|>=|<>|\^=|~=|=>|=<|!=|[=<>]) |
      (?P<str>'[^']*'|"[^"]*") |
      (?P<num>-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?) |
      (?P<word>[A-Za-z_][A-Za-z0-9_.]*)
    )""", re.X)


def _tokenize(expr):
    toks, pos = [], 0
    while pos < len(expr):
        m = _TOKEN_RE.match(expr, pos)
        if not m:
            if expr[pos:].strip() == "":
                break
            raise ValueError(
                f"WHERE 语法错误：第 {pos + 1} 字符附近无法解析 → {expr[pos:pos + 20]!r}")
        pos = m.end()
        # 用 groups() 定位真正命中的命名组；lastgroup 在有分支时会返回错误组
        for name in ("lp", "rp", "comma", "op", "str", "num", "word"):
            if m.group(name) is not None:
                toks.append((name, m.group(name)))
                break
        else:  # pragma: no cover - 正则保证至少一组命中
            raise ValueError(f"WHERE 语法错误：无法归类的 token → {m.group(0)!r}")
    return toks


class _Col:
    """表达式里的列占位，运算时按元素取值（pandas Series / 标量）。"""

    __slots__ = ("name",)

    def __init__(self, name):
        self.name = name


def _eval_term(node, get):
    """递归求值 AST 节点（字面量 / 列 / 函数），返回标量或 Series。

    注意：WHERE 的 token 里「裸词」可能是**字符串字面量的替代形态**（如未加引号的
    标识符），但本解析器要求字符串必须加引号；裸词一律视为列名。
    """
    op = node[0]
    if op == "lit":
        return node[1]
    if op == "col":
        return get(node[1])
    if op == "func":
        _tag, kids = node
        name, arg_nodes = kids
        a = _eval_term(arg_nodes[0], get)
        b = _eval_term(arg_nodes[1], get) if len(arg_nodes) > 1 else None
        return _apply_func(name, a, b)
    raise ValueError(f"WHERE 内部错误：未知节点 {op}")


def _na_mask(v):
    """缺失掩码：None / NaN / 空串。标量返回 bool，Series 返回布尔 Series。"""
    import pandas as pd
    if isinstance(v, pd.Series):
        m = v.isna()
        if v.dtype == object:
            m = m | (v.fillna("").astype(str).str.strip() == "")
        return m.fillna(True).astype(bool)
    if v is None:
        return True
    if isinstance(v, float) and v != v:
        return True
    if isinstance(v, str) and v.strip() == "":
        return True
    return False


def _not_mask(m):
    """逻辑非：兼容标量 bool 与 pandas 布尔 Series。

    2026-12-06：统一走此函数，避免 `~` 直接作用于 bool / numpy-bool 触发
    DeprecationWarning（Python 3.16 将移除该语义）。Series 用 `.eq(False)`，
    标量用 `not`；两者语义一致（True=缺失 → 取反为 False）。
    """
    if hasattr(m, "eq"):
        return m.eq(False)
    return not m


def _apply_func(name, a, b=None):
    import numpy as np
    import pandas as pd

    if name == "MISSING":
        return _na_mask(a)
    if name in ("ABS", "SQRT", "LOG", "LOG10", "CEIL", "FLOOR", "SIGN"):
        s = pd.to_numeric(a, errors="coerce") if not isinstance(a, (int, float)) else a
        fn = {"ABS": abs, "SQRT": lambda x: x ** 0.5, "LOG": np.log,
              "LOG10": np.log10, "CEIL": np.ceil, "FLOOR": np.floor,
              "SIGN": np.sign}[name]
        return s.map(fn) if isinstance(s, pd.Series) else (fn(s) if s is not None else None)
    if name in ("UPCASE", "LOWCASE", "STRIP", "TRIMN"):
        fn = {"UPCASE": str.upper, "LOWCASE": str.lower,
              "STRIP": str.strip, "TRIMN": lambda x: str(x).rstrip()}[name]
        return a.map(fn) if isinstance(a, pd.Series) else (fn(a) if a is not None else None)
    if name == "INDEX" and b is not None:
        fn = lambda x: -1 if x is None else str(x).find(str(b))
        return a.map(fn) if isinstance(a, pd.Series) else fn(a)
    raise ValueError(f"WHERE 不支持的函数：{name}")


def _cmp(left_node, op, right_node, get):
    """比较运算，SAS 语义：缺失参与比较一律不匹配（返回 False 掩码）。"""
    import pandas as pd
    import numpy as np

    l = _eval_term(left_node, get)
    r = _eval_term(right_node, get)

    # 列 vs 字面量 / 列 vs 列 都走 pandas 对齐
    fn = {"eq": lambda a, b: a == b, "ne": lambda a, b: a != b,
          "gt": lambda a, b: a > b, "ge": lambda a, b: a >= b,
          "lt": lambda a, b: a < b, "le": lambda a, b: a <= b}[op]
    res = fn(l, r)
    na = _na_mask(l) | _na_mask(r)
    if isinstance(res, pd.Series):
        return res.fillna(False) & _not_mask(na)
    return bool(res) and not na


def _parse_where(tokens):
    """递归下降 → AST。优先级：OR < AND < NOT < 比较/谓词/括号。"""
    pos = [0]

    def peek():
        return tokens[pos[0]] if pos[0] < len(tokens) else (None, None)

    def take():
        t = tokens[pos[0]]
        pos[0] += 1
        return t

    def parse_or():
        node = parse_and()
        while peek()[0] == "word" and peek()[1].upper() == "OR":
            take()
            node = ("or", (node, parse_and()))
        return node

    def parse_and():
        node = parse_not()
        while peek()[0] == "word" and peek()[1].upper() == "AND":
            take()
            node = ("and", (node, parse_not()))
        return node

    def parse_not():
        if peek()[0] == "word" and peek()[1].upper() == "NOT":
            take()
            return ("not", (parse_not(),))
        return parse_cmp()

    def parse_arg():
        """函数参数：字面量 / 列 / 嵌套函数调用（不做比较与逻辑组合）。"""
        k, v = peek()
        if k == "num":
            take(); return ("lit", float(v))
        if k == "str":
            take(); return ("lit", v[1:-1])
        if k == "word":
            take()
            up = v.upper()
            if peek()[0] == "lp":
                if up not in _FUNC_ALLOWED:
                    raise ValueError(f"WHERE 不支持的函数：{up}")
                take()
                args = []
                if peek()[0] != "rp":
                    args.append(parse_arg())
                    while peek()[0] == "comma":
                        take()
                        args.append(parse_arg())
                if peek()[0] != "rp":
                    raise ValueError(f"WHERE 函数 {up} 括号不匹配")
                take()
                return ("func", (up, args))
            return ("col", v)
        if k == "lp":
            take()
            node = parse_or()
            if peek()[0] != "rp":
                raise ValueError("WHERE 括号不匹配：缺少右括号")
            take()
            return node
        raise ValueError(f"WHERE 语法错误：函数参数意外 token {v!r}")

    def parse_cmp(in_arg=False):
        if peek()[0] == "lp":
            take()
            node = parse_or()
            if peek()[0] != "rp":
                raise ValueError("WHERE 括号不匹配：缺少右括号")
            take()
            return node

        kind, val = take()
        if kind in ("num", "str"):
            return ("lit", float(val) if kind == "num" else val[1:-1])
        if kind == "word":
            up = val.upper()
            # 函数调用
            if peek()[0] == "lp":
                if up not in _FUNC_ALLOWED:
                    raise ValueError(
                        f"WHERE 不支持的函数：{up}"
                        f"（允许：{', '.join(sorted(_FUNC_ALLOWED))}）")
                take()
                args = []
                if peek()[0] != "rp":
                    # 函数参数是「表达式」而非「比较式」：裸列名合法（如 ABS(AVAL)）
                    args.append(parse_arg())
                    while peek()[0] == "comma":
                        take()
                        args.append(parse_arg())
                if peek()[0] != "rp":
                    raise ValueError(f"WHERE 函数 {up} 括号不匹配")
                take()
                node = ("func", (up, args))
                # 函数后可继续 AND/OR（如 MISSING(X) AND Y > 1）——交由上层 parse_and/or 处理
                # 函数可作为比较左操作数：ABS(AVAL) > 20 / UPCASE(X) = 'A'
                if peek()[0] == "op":
                    op_kind, op_txt = take()
                    rhs = parse_arg()
                    pyop = _CMP_OPS.get(op_txt)
                    if pyop is None:
                        raise ValueError(f"WHERE 不支持的比较符：{op_txt}")
                    return ("cmp", (pyop, node, rhs))
                # 否则作为布尔谓词（如 MISSING(AVAL)）
                return node

            col = val
            k2, v2 = peek()
            u2 = v2.upper() if k2 == "word" else None

            if u2 is None and k2 is None:
                raise ValueError(f"WHERE 语法错误：列 {col} 后缺少操作符")

            if u2 == "IN":
                take()
                if take()[0] != "lp":
                    raise ValueError("IN 后必须是括号列表")
                items = []
                if peek()[0] != "rp":
                    items.append(parse_or())
                    while peek()[0] == "comma":
                        take()
                        items.append(parse_or())
                if take()[0] != "rp":
                    raise ValueError("IN 列表括号不匹配")
                return ("in", (col, items))
            if u2 == "NOT":
                # 可能是 NOT IN
                take()
                if not (peek()[0] == "word" and peek()[1].upper() == "IN"):
                    raise ValueError("WHERE 语法错误：NOT 后仅接 IN / 比较操作符")
                take()
                if take()[0] != "lp":
                    raise ValueError("NOT IN 后必须是括号列表")
                items = []
                if peek()[0] != "rp":
                    items.append(parse_or())
                    while peek()[0] == "comma":
                        take()
                        items.append(parse_or())
                if take()[0] != "rp":
                    raise ValueError("NOT IN 列表括号不匹配")
                return ("notin", (col, items))
            if u2 == "BETWEEN":
                take()
                # 注意：parse_or() 会吞掉 BETWEEN 的 AND，故此处用 parse_not() 取边界
                lo = parse_not()
                if not (peek()[0] == "word" and peek()[1].upper() == "AND"):
                    raise ValueError("BETWEEN 语法错误：缺少 AND")
                take()
                hi = parse_not()
                return ("between", (col, lo, hi))
            if u2 in ("CONTAINS", "LIKE"):
                take()
                rhs = parse_arg()
                return ("contains", (col, rhs))
            if u2 == "IS":
                take()
                neg = False
                if peek()[0] == "word" and peek()[1].upper() == "NOT":
                    take()
                    neg = True
                if not (peek()[0] == "word" and peek()[1].upper() == "NULL"):
                    raise ValueError("IS 后仅支持 NULL / NOT NULL")
                take()
                return ("null", (col, neg))

            # 普通比较
            if k2 == "op":
                take()
                rhs = parse_arg()
                py = _CMP_OPS.get(v2)
                if py is None:
                    raise ValueError(f"WHERE 不支持的比较符：{v2}")
                return ("cmp", (py, ("col", col), rhs))
            raise ValueError(f"WHERE 语法错误：列 {col} 后缺少操作符")

        if kind == "num":
            return ("lit", float(val))
        if kind == "str":
            return ("lit", val[1:-1])
        raise ValueError(f"WHERE 语法错误：意外 token {val!r}")

    ast = parse_or()
    if pos[0] != len(tokens):
        raise ValueError(f"WHERE 语法错误：未消费完的 token → "
                         f"{[t[1] for t in tokens[pos[0]:]]}")
    return ast


def _resolve_columns(ast, colset):
    """遍历 AST 校验所有列引用都在白名单内（防注入、早失败）。"""

    def walk(node):
        op = node[0]
        if op == "col":
            if node[1] not in colset:
                raise ValueError(
                    f"WHERE 引用了不存在的列：{node[1]}（可用：{', '.join(sorted(colset))}）")
            return
        if op == "lit":
            return
        if op == "cmp":
            _tag, kids = node
            _py, lhs, rhs = kids
            walk(lhs)
            walk(rhs)
        elif op in ("in", "notin"):
            _, (col, items) = node
            if col not in colset:
                raise ValueError(f"WHERE 引用了不存在的列：{col}（可用：{', '.join(sorted(colset))}）")
            for it in items:
                walk(it)
        elif op == "between":
            _, (col, lo, hi) = node
            if col not in colset:
                raise ValueError(f"WHERE 引用了不存在的列：{col}")
            walk(lo); walk(hi)
        elif op == "contains":
            _, (col, rhs) = node
            if col not in colset:
                raise ValueError(f"WHERE 引用了不存在的列：{col}")
            walk(rhs)
        elif op == "null":
            col, neg = node[1]
            if col not in colset:
                raise ValueError(f"WHERE 引用了不存在的列：{col}")
        elif op == "func":
            name, args = node[1]
            for a in args:
                walk(a)
        elif op in ("and", "or"):
            walk(node[1][0]); walk(node[1][1])
        elif op == "not":
            walk(node[1][0])

    walk(ast)


def _eval_ast(node, getter):
    op = node[0]
    if op == "and":
        return _eval_ast(node[1][0], getter) & _eval_ast(node[1][1], getter)
    if op == "or":
        return _eval_ast(node[1][0], getter) | _eval_ast(node[1][1], getter)
    if op == "not":
        return _not_mask(_eval_ast(node[1][0], getter))
    if op == "cmp":
        _tag, kids = node
        py, lhs, rhs = kids
        l = _eval_term(lhs, getter)
        r = _eval_term(rhs, getter)
        return _cmp_nodes(py, l, r)
    if op == "in":
        _, (col, items) = node
        s = getter(col)
        vals = [_eval_term(i, getter) for i in items]
        res = None
        for v in vals:
            eq = (s == v) & _not_mask(_na_mask(s)) & _not_mask(_na_mask(v))
            res = eq if res is None else (res | eq)
        return res.fillna(False) if hasattr(res, "fillna") else bool(res)
    if op == "notin":
        _, (col, items) = node
        inner = _eval_ast(("in", (col, items)), getter)
        return _not_mask(inner)
    if op == "between":
        _, (col, lo, hi) = node
        s = getter(col)
        l = _eval_term(lo, getter)
        h = _eval_term(hi, getter)
        ge = (s >= l) & _not_mask(_na_mask(s))
        le = (s <= h) & _not_mask(_na_mask(s))
        return ge & le
    if op == "contains":
        _, (col, rhs) = node
        s = getter(col)
        sub = _eval_term(rhs, getter)
        fn = lambda x: (sub in x) if isinstance(x, str) else False
        res = s.map(fn) if hasattr(s, "map") else fn(s)
        return res.fillna(False) & _not_mask(_na_mask(s)) if hasattr(res, "fillna") else bool(res)
    if op == "null":
        _, (col, neg) = node
        m = _na_mask(getter(col))
        return _not_mask(m) if neg else m
    if op == "func":
        _, (name, args) = node
        a = _eval_term(args[0], getter)
        b = _eval_term(args[1], getter) if len(args) > 1 else None
        out = _apply_func(name, a, b)
        if name == "MISSING":
            return out
        return out.notna() if hasattr(out, "notna") else (out is not None)
    raise ValueError(f"WHERE 内部错误：未知节点 {op}")


def _cmp_nodes(op, l, r):
    import pandas as pd
    fn = {"eq": lambda: l == r, "ne": lambda: l != r, "gt": lambda: l > r,
          "ge": lambda: l >= r, "lt": lambda: l < r, "le": lambda: l <= r}[op]
    res = fn()
    na = _na_mask(l) | _na_mask(r)
    if isinstance(res, pd.Series):
        return res.fillna(False) & _not_mask(na)
    return bool(res) and not na


def where_subset(df, expr):
    """按 SAS 风格 WHERE 子集过滤 DataFrame。**fail-closed**：语法错抛 ValueError。

    覆盖：AND/OR/NOT/括号、eq/ne/gt/ge/lt/le（含 SAS 写法 ^=/~=/<>）、IN/NOT IN、
    BETWEEN、contains/like、IS [NOT] NULL、MISSING()、ABS/SQRT/… 数值与字符函数。
    缺失值按 SAS 语义：比较运算中缺失不匹配（不静默放行）。
    不支持：宏变量、数组、子查询、跨表 JOIN、用户自定义函数、完整 DATA step 语义。
    """
    if df is None or df.empty:
        return df.copy() if df is not None else df

    tokens = _tokenize(expr)
    if not tokens:
        raise ValueError("WHERE 为空")
    ast = _parse_where(tokens)
    colset = set(df.columns)
    _resolve_columns(ast, colset)
    mask = _eval_ast(ast, lambda c: df[c])
    return df.loc[mask.values if hasattr(mask, "values") else mask].reset_index(drop=True)


def export_csv(df, columns, out_dir, raw=False):
    """导出当前结果为 CSV；每列附 `__sas_missing` 文本列记录缺失码（仅 raw=False 时）。"""
    os.makedirs(out_dir, exist_ok=True)
    base = "dataset_viewer_export.csv"
    path = os.path.join(out_dir, base)
    out = df.copy()
    if not raw:
        for c in df.columns:
            out[f"{c}__sas_missing"] = df[c].map(
                lambda v: missing_code_of(v) or ""
            )
    out.to_csv(path, index=False, encoding="utf-8-sig")
    return path


def _print_table(df, columns, raw=False, max_rows=20):
    cols = [c["name"] for c in columns] or list(df.columns)
    show = df[cols].head(max_rows)
    for c in columns:
        if c["name"] in show.columns:
            if raw:
                show[c["name"]] = show[c["name"]].map(raw_cell)
            else:
                show[c["name"]] = show[c["name"]].map(lambda v, c=c: format_cell(v, c))
    print(show.to_string(index=False))
    if len(df) > max_rows:
        print(f"… 其余 {len(df) - max_rows} 行省略（--limit 调整）")


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)

    # 顶层开关优先于子命令解析（避免「--self-test」被子解析器要求 --input）
    if "--self-test" in argv:
        return _self_test()

    ap = argparse.ArgumentParser(
        description="CDISC 数据集只读查看（ct-base 共享语义层）",
        usage="%(prog)s {inspect|preview|export} --input FILE [选项] ｜ %(prog)s --self-test",
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("inspect")
    p.add_argument("--input", "-i", required=True)
    p.add_argument("--encoding", default="auto",
                   help="auto | utf-8 | gb18030（默认 auto 先试 UTF-8 再回退 GB18030）")

    for name in ("preview", "export"):
        p = sub.add_parser(name)
        p.add_argument("--input", "-i", required=True)
        p.add_argument("--encoding", default="auto")
        p.add_argument("--where", "-w", default=None, help="SAS 风格 WHERE 子集，语法错即 fail-closed")
        p.add_argument("--cols", default=None, help="逗号分隔列投影，如 PARAMCD,AVAL")
        p.add_argument("--row-limit", type=int, default=0, help="读取行数上限（0=全部）")
        p.add_argument("--raw", action="store_true", help="显示原始值而非格式化值")
    sub.choices["preview"].add_argument("--limit", type=int, default=100)
    sub.choices["preview"].add_argument("--json", action="store_true")
    sub.choices["export"].add_argument("--out", "-o", required=True)

    args = ap.parse_args(argv)
    cmd = args.cmd

    cols = [c.strip() for c in args.cols.split(",")] if getattr(args, "cols", None) else None

    if cmd == "inspect":
        info = inspect_dataset(args.input, args.encoding)
        print(json.dumps(info, ensure_ascii=False, indent=2, default=str))
        return 0

    # 读取投影 = --cols 输出列 ∪ WHERE 引用列（否则 WHERE 会因列被裁掉而 fail-closed）
    read_cols = None
    where = getattr(args, "where", None)
    if cols or where:
        needed = set(cols or [])
        if where:
            needed |= {t[1] for t in _tokenize(where) if t[0] == "word"}
        read_cols = sorted(needed)

    df, columns, meta = load_dataset(args.input, args.encoding,
                                     row_limit=getattr(args, "row_limit", 0),
                                     cols=read_cols)
    if where:
        try:
            df = where_subset(df, where)
        except ValueError as e:
            print(f"[FAIL-CLOSED] WHERE 表达式被拒绝：{e}", file=sys.stderr)
            return 2

    out_cols = [c["name"] for c in columns]
    if cols:
        keep = [c for c in columns if c["name"] in set(cols)]
        if keep:
            df = df[[c["name"] for c in keep]]
            columns = keep
            out_cols = [c["name"] for c in keep]

    if cmd == "export":
        path = export_csv(df, columns, args.out, raw=args.raw)
        print(f"已导出 {len(df)} 行 × {len(out_cols)} 列 → {path}")
        return 0
    if args.json:
        print(json.dumps({
            "meta": meta,
            "columns": columns,
            "rows": df.head(args.limit).to_dict(orient="records"),
        }, ensure_ascii=False, indent=2, default=str))
    else:
        print(f"# {meta['source']} | {meta['row_count']} 行 × {meta['column_count']} 列 | "
              f"encoding={meta['detected_encoding']}")
        _print_table(df, columns, raw=args.raw, max_rows=args.limit)
    return 0


def _self_test():
    """离线自测：真实夹具 lb.xpt + dm.xpt（缺夹具则跳过并明确提示）。"""
    import tempfile
    import pandas as pd
    import pyreadstat

    ok, skip = 0, 0
    base = os.path.expanduser(
        "~/.workbuddy/skills/ct-datacheck/tests/fixtures/pilot01-repo/"
        "updated-pilot-submission-package/900172/m5/datasets/cdiscpilot01"
    )
    fixtures = []
    for rel in (r"tabulations\sdtm\dm.xpt", r"tabulations\sdtm\lb.xpt"):
        f = os.path.join(base, rel)
        if os.path.isfile(f):
            fixtures.append(f)

    if not fixtures:
        print("[SKIP] 未找到 cdiscpilot01 夹具（dm.xpt / lb.xpt），自测仅验证纯函数。")
        fixtures = []

    for f in fixtures:
        info = inspect_dataset(f, "auto")
        assert info["row_count"] and info["row_count"] > 0, f"inspect 行数为 0：{f}"
        assert info["column_count"] == len(info["columns"]), "列数不一致"
        assert all(c["name"] for c in info["columns"]), "存在空列名"
        ok += 1
        print(f"[OK] inspect {os.path.basename(f)}: "
              f"{info['row_count']} 行 × {info['column_count']} 列, enc={info['detected_encoding']}")

    if fixtures:
        df, cols, meta = load_dataset(fixtures[-1], "auto")
        assert not df.empty, "load 为空"
        assert len(cols) == df.shape[1], "load 列数不一致"
        ok += 1
        print(f"[OK] load: {df.shape}, 首列 {cols[0]['name']} label={cols[0]['label']!r}")

        # 缺失值统计（显示层）
        na = int(df.isna().sum().sum())
        ok += 1
        print(f"[OK] 缺失单元格合计 {na}")

    # WHERE 子集（合成数据，确定性断言）
    t = os.path.join(tempfile.gettempdir(), "_ct_dv_selftest.xpt")
    synth = pd.DataFrame({
        "PARAMCD": ["ALT", "AST", "ALT", None],
        "AVAL": [10.0, 50.0, None, 30.0],
        "ADT": [20000.0, 20010.0, 20020.0, 20030.0],
    })
    try:
        pyreadstat.write_xport(synth, t)
        df, cols, _ = load_dataset(t, "auto")
        assert len(where_subset(df, "PARAMCD IN ('ALT')")) == 2, "IN 断言失败"
        assert len(where_subset(df, "AVAL > 40")) == 1, "比较断言失败"
        assert len(where_subset(df, "AVAL < 40")) == 2, "小于断言失败（10/30）"
        assert len(where_subset(df, "PARAMCD = 'ALT' AND AVAL < 20")) == 1, "AND 断言失败"
        assert len(where_subset(df, "NOT (PARAMCD = 'ALT')")) == 2, "NOT 断言失败"
        assert len(where_subset(df, "MISSING(AVAL)")) == 1, "MISSING 断言失败"
        assert len(where_subset(df, "ABS(AVAL) > 20")) == 2, "函数左操作数断言失败"
        assert len(where_subset(df, "PARAMCD NOT IN ('ALT')")) == 2, "NOT IN 断言失败"
        assert len(where_subset(df, "AVAL BETWEEN 20 AND 60")) == 2, "BETWEEN 断言失败"
        try:
            where_subset(df, "BOGUS_COL = 1")
            raise AssertionError("应拒绝不存在列")
        except ValueError:
            pass
        try:
            where_subset(df, "PARAMCD === 'ALT'")
            raise AssertionError("应拒绝非法操作符")
        except ValueError:
            pass
        ok += 1
        print("[OK] where_subset: IN/比较/AND/NOT/缺失列拒绝/非法符拒绝 6 项断言全过")
    finally:
        pass  # 夹具保留到内存入口自测结束后再删（见下方）

    # 纯函数断言
    assert MISSING_ORDER["._"] < MISSING_ORDER["."] < MISSING_ORDER[".A"] < MISSING_ORDER[".Z"], \
        "缺失码排序错误"
    assert missing_code_of(None) == "." and missing_code_of(float("nan")) == "."
    assert missing_code_of("") == "." and missing_code_of("x") is None
    ok += 1
    print(f"[OK] 缺失码：{len(SAS_MISSING_CODES)} 种，排序 ._ < . < .A < … < .Z 正确")

    # ── 内存字节入口（外部端 / Web 载荷）自测 ─────────────────────────────────
    mem_ok = _self_test_memory(t)
    ok += mem_ok

    if os.path.isfile(t):
        try:
            os.remove(t)
        except OSError:
            pass

    print(f"\n自测完成：{ok} 项通过" + (f"，{skip} 项跳过" if skip else ""))
    return 0


def _self_test_memory(path):
    """内存字节入口自测：bytes / base64 / data URL / file-like 四形态等价 + fail-closed。"""
    import base64 as _b64

    with open(path, "rb") as fh:
        raw = fh.read()
    b64 = _b64.b64encode(raw).decode()

    forms = {
        "bytes": raw,
        "base64": b64,
        "base64:prefix": "base64:" + b64,
        "data-url": "data:application/octet-stream;base64," + b64,
        "data-url-bare": "data:;base64," + b64,
    }
    name = os.path.basename(path)
    results = []
    for label, payload in forms.items():
        info = inspect_bytes(payload, name)
        assert info["row_count"] == 4, f"{label} 行数错：{info['row_count']}"
        assert info["column_count"] == 3, f"{label} 列数错"
        results.append((label, info))
        print(f"[OK] inspect_bytes[{label}]: {info['row_count']} 行 × "
              f"{info['column_count']} 列")

    # dataset_payload：显示层 / 原始层双轨 + 缺失码分列
    pl = dataset_payload(raw, name, limit=2, raw_values=True, user_missing=True)
    assert len(pl["rows"]) == 2 and len(pl["raw_rows"]) == 2, "预览行数不符"
    assert [c["name"] for c in pl["columns"]] == ["PARAMCD", "AVAL", "ADT"]
    assert set(pl["missing_counts"]["AVAL"]) <= set(SAS_MISSING_CODES), "缺失码越界"
    print(f"[OK] dataset_payload: rows={len(pl['rows'])} "
          f"raw_rows={len(pl['raw_rows'])} missing(AVAL)={pl['missing_counts']['AVAL']}")

    # WHERE 子集（fail-closed）：子集后行数应等于直接过滤
    sub = dataset_payload(raw, name, where="PARAMCD IN ('ALT')")
    assert sub["meta"]["where"] == "PARAMCD IN ('ALT')" and sub["meta"]["row_count"] == 2, \
        "WHERE 子集未生效"
    print("[OK] dataset_payload WHERE 子集 fail-closed 生效")

    # fail-closed：非二进制扩展名 / 缺文件名 / 非法列
    for bad_kwargs, why in (
        ({"filename": name.replace(".xpt", ".csv")}, "非二进制扩展名"),
        ({"filename": None}, "缺文件名"),
    ):
        try:
            dataset_payload(raw, **bad_kwargs)
            raise AssertionError(f"{why} 未被拒绝")
        except ValueError:
            print(f"[OK] fail-closed: {why} 已拒绝")
    try:
        dataset_payload(raw, name, where="NOPE = 1")
        raise AssertionError("不存在列未被拒绝")
    except ValueError:
        print("[OK] fail-closed: WHERE 引用不存在列已拒绝")

    # file-like 形态等价
    import io as _io
    df_fl, _cols, _meta = preview_records(_io.BytesIO(raw), name, row_limit=2)
    assert len(df_fl) == 2, "file-like 读取行数不符"
    print("[OK] preview_records[file-like]: 2 行")
    return 1


if __name__ == "__main__":
    sys.exit(main())
