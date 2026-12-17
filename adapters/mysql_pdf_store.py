# -*- coding: utf-8 -*-
"""mysql_pdf_store.py — 共享 PDF 库存储层（MySQL ctdb · reflib_refs）

母本：ct-base/adapters/mysql_pdf_store.py
注入副本：ct-py-backend/src/pdf_library_store.py（后端 handler 使用，须与母本同字节）

定位（2026-12-07 用户拍板「复用 reflib_refs」）：
  · 元数据落 reflib_refs（与 ct-protocol 参考库同表，origin='lit_pdf' 区分）；
  · 本体 ≤64MB 落 reflib_refs.file_body；>64MB 落 reflib_file_chunks（8MB 分片）；
  · 去重键 dedup_key：doi:<归一> > pmid:<id> > sha256:<hex>（UNIQUE，根治并发竞态）。

为什么复用 reflib_refs（用户 2026-12-07 选择）：
  · 分片 / 幂等 / 目录 / 全文索引 / 工作台召回在 ct-protocol 侧已全部现成，
    ct-protocol 零改造即可用 mysql-search / mysql-fetch 消费共享 PDF；
  · 代价（已知，不静默）：
    1) reflib_refs 无独立 pmid 列，PMID 只是 ext_id 的取值之一；跨用户去重以
       DOI 为主路径（ct-literature 的 work 普遍带 DOI），PMID / sha256 为副路径；
    2) ct-protocol 既有 dedup_key 形如 `<source>:<ext_id>`，本模块用 `doi:<norm>`，
        两者对同一篇论文会生成**不同键** → 若 ct-protocol 已入过该文，本模块会再入
        一条（不覆盖）。反向互补：lookup 有「按 ext_id 值反查」第二路径兜底。

真实表结构（2026-12-07 连库核实 ctdb，权威）：
  reflib_refs：dedup_key VARCHAR(255) UNIQUE(uk_dedup_key)、title 500、ext_id 128、
               journal 300、file_name 255、skill_version 32、note TEXT、
               已有 idx_sha256 / idx_source / idx_year / idx_fetched_at / ft_ngram
               （**无 idx_ext_id**，本模块幂等补齐）。
  reflib_file_chunks：PRIMARY KEY(ref_id, chunk_idx) —— 分片键是 **ref_id**，
               不是 dedup_key。本模块一律先取 ref_id 再操作分片。
  GLOBAL max_allowed_packet = 64MB（本模块每次连接仍显式抬会话值，防重启回落）。

职责边界：只做存储层（connect / upsert / lookup / fetch / stats）。
凭据由调用方注入（后端走 CT_MYSQL_* env）；本模块**不硬编码任何凭据**。
永不抛异常给主流程：所有函数返回 dict，失败带明确 note。
"""
from __future__ import annotations

import datetime
import hashlib
import os
import uuid
from typing import Any, Dict, List, Optional

# ── 常量 ────────────────────────────────────────────────────────────────
TABLE_NAME = os.environ.get("CT_PDF_STORE_TABLE", "reflib_refs")
CHUNKS_TABLE = os.environ.get("CT_PDF_STORE_CHUNKS_TABLE", "reflib_file_chunks")

ORIGIN = "lit_pdf"                     # reflib_refs.origin 取值，区分文献共享库
SESSION_PACKET_BYTES = 64 * 1024 * 1024   # 每次连接后显式抬会话 packet（重启不丢）
CHUNK_TARGET_BYTES = 8 * 1024 * 1024      # 单分片 8MB（< 客户端默认 16MB 且 < 会话 64MB）
MAX_FILE_BYTES = 256 * 1024 * 1024        # 逻辑上限 256MB
INLINE_LIMIT_BYTES = SESSION_PACKET_BYTES  # ≤64MB 直存 file_body；超出走分片

# 字段长度上限（严格对齐 ctdb 真实 varchar 宽度，超出即截断，避免严格模式报错）
LIMITS = {
    "dedup_key": 255,
    "title": 500,
    "source": 64,
    "ext_id": 128,
    "journal": 300,
    "topic_tags": 60000,     # TEXT 65535，留余量
    "source_trust": 32,
    "sha256": 64,
    "file_name": 255,
    "license": 64,
    "owner_uid": 64,
    "origin": 32,
    "skill_version": 32,
    "note": 60000,           # TEXT
    "ref_id": 64,
}

# reflib_refs 写入列（顺序即 INSERT 顺序，与 reflib_mysql.py::_COLUMNS 一致）
COLUMNS = [
    "ref_id", "dedup_key", "title", "source", "ext_id", "year", "journal",
    "topic_tags", "source_trust", "sha256", "bytes", "file_name", "file_path",
    "file_body", "license", "owner_uid", "origin", "fetched_at",
    "skill_version", "note",
]
# 查询列（不含 file_body，避免大数据传输；含自动时间戳）
QUERY_COLS = [c for c in COLUMNS if c != "file_body"] + ["created_at", "updated_at"]

# 分片表 DDL（与 ct-protocol reflib_mysql.py::CHUNKS_DDL 同构：主键 ref_id）
#
# 2026-12-07 实测修正：`reflib_refs.ref_id` 是 utf8mb4_unicode_ci，而真实库中
# 既有 `reflib_file_chunks.ref_id` 是 utf8mb4_general_ci——两表按 ref_id 关联
# （JOIN / IN 子查询 / DELETE ... WHERE ref_id IN (SELECT ...)）时 MySQL 抛
# 1267 "Illegal mix of collations"。DDL 显式对齐到 unicode_ci；已建表不会因
# IF NOT EXISTS 改变，另配 CHUNKS_COLLATE_DDL 幂等 MODIFY 兜底。
CHUNKS_DDL = """
CREATE TABLE IF NOT EXISTS `{table}` (
  `ref_id`  VARCHAR(64) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci
            NOT NULL COMMENT '对应 reflib_refs.ref_id（排序规则须与主表一致）',
  `chunk_idx`  INT NOT NULL COMMENT '分片序号 0-based',
  `chunk_data` LONGBLOB NOT NULL COMMENT '分片字节',
  `chunk_bytes` INT NOT NULL,
  PRIMARY KEY (`ref_id`, `chunk_idx`),
  KEY `idx_ref_id` (`ref_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='共享 PDF 大文件本体分片'
""".format(table=CHUNKS_TABLE)

# 既有表列排序规则对齐（幂等 MODIFY）。失败只 WARN：读取路径另有 COLLATE 兜底。
CHUNKS_COLLATE_DDL = (
    "ALTER TABLE `{table}` MODIFY COLUMN `ref_id` "
    "VARCHAR(64) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci NOT NULL "
    "COMMENT '对应 reflib_refs.ref_id'"
).format(table=CHUNKS_TABLE)

# reflib_refs 补齐索引（幂等）：ext_id 供「按 DOI/PMID 值」反查（dedup_key 之外的第二条命中路径）。
# 真实表无此索引；ext_id VARCHAR(128) utf8mb4 = 512B，完整列索引安全（< 3072B 上限）。
EXTID_INDEX_DDL = (
    "ALTER TABLE `{table}` ADD INDEX `idx_ext_id` (`ext_id`)"
    .format(table=TABLE_NAME)
)


class PdfStoreError(Exception):
    """存储层异常（明确报错，不静默）。"""


# ── 凭据 ────────────────────────────────────────────────────────────────
def _adjacent_credentials():
    """加载同目录的 `mysql_credentials`（凭据母本），失败返回 None。

    为什么不用裸 `import mysql_credentials`：本模块会被**按路径加载**
    （例：meta-analysis 的 `_shared_pdf_store()` 用 importlib 指定文件路径），
    此时调用方的 sys.path 里没有 adapters/，裸 import 必然失败 → env_creds
    静默回退到「只读 env」→ 母本自闭环又失效。这里按文件路径定位，
    两种加载方式都能拿到同一个真源。
    """
    try:
        import importlib.util
        here = os.path.dirname(os.path.abspath(__file__))
        cands = [os.path.join(here, "mysql_credentials.py"),
                 os.path.expanduser(
                     "~/.workbuddy/skills/ct-base/adapters/mysql_credentials.py")]
        for p in cands:
            if not os.path.exists(p):
                continue
            spec = importlib.util.spec_from_file_location(
                "_mysql_credentials_adjacent", p)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod
    except Exception:
        pass
    try:
        import mysql_credentials as _m       # 最后兜底：sys.path 里已有
        return _m
    except Exception:
        return None


def env_creds() -> Dict[str, Any]:
    """连接凭据 → 委派 `mysql_credentials`（ct-base 单一真相源）。

    2026-12-10 用户裁定：凭据解析上收后，本模块必须**自己就能连上库**。
    此前这里只读 CT_MYSQL_* env，而实际密码只存在于技能目录的 mysql.dat 里
    → 母本 connect() 必然抛 "MySQL 密码未配置"，共享基座反而依赖下游技能。
    现在优先委派（配置发现覆盖 ct-base/config 与旧 ct-protocol/config），
    仅在 mysql_credentials 不可用时回退到「只读 env」的旧行为（不中断既有部署）。

    返回 {"host","port","user","password","database"}；password 空 = 未配置。
    """
    mc = _adjacent_credentials()
    if mc is not None:
        try:
            cfg = mc.get_mysql_config()
            return {"host": cfg.get("host") or os.environ.get("CT_MYSQL_HOST") or "",
                    "port": int(cfg.get("port") or 3306),
                    "user": cfg.get("user") or "ctsiteuser",
                    "password": cfg.get("password") or "",
                    "database": cfg.get("database") or "ctdb"}
        except Exception:
            pass
    # ── 回退：原行为（只读 env）──────────────────────────────────────────
    port_raw = os.environ.get("CT_MYSQL_PORT")
    try:
        port = int(port_raw) if port_raw else 3306
    except (TypeError, ValueError):
        port = 3306
    return {
        "host": os.environ.get("CT_MYSQL_HOST") or "",
        "port": port,
        "user": os.environ.get("CT_MYSQL_USER") or "ctsiteuser",
        "password": os.environ.get("CT_MYSQL_PASSWORD") or "",
        "database": os.environ.get("CT_MYSQL_DATABASE") or "ctdb",
    }


def _import_pymysql():
    try:
        import pymysql  # type: ignore
        return pymysql
    except Exception as e:  # noqa: BLE001
        raise PdfStoreError("pymysql 未安装（pip install pymysql）: %s" % e)


def connect(creds: Dict[str, Any] = None):
    """建立 MySQL 连接（凭据注入；缺密码明确报错）。

    每次连接显式把会话 max_allowed_packet 抬到 64MB——服务器重启后 GLOBAL
    会回落（历史基线 4MB），不抬则大 PDF 写入会失败。无权限时静默退回服务器默认。
    """
    cfg = creds or env_creds()
    if not cfg.get("password"):
        raise PdfStoreError(
            "MySQL 密码未配置（检查 env CT_MYSQL_PASSWORD，或 mysql_credentials 的"
            "配置发现路径：ct-base/config/mysql.dat / ct-protocol/config/mysql.dat）；"
            "存储层不猜测、不静默")
    pymysql = _import_pymysql()
    conn = pymysql.connect(
        host=cfg["host"], port=int(cfg["port"]), user=cfg["user"],
        password=cfg["password"], database=cfg["database"],
        charset="utf8mb4", autocommit=False, connect_timeout=15,
    )
    try:
        cur = conn.cursor()
        cur.execute("SET SESSION max_allowed_packet=%d" % SESSION_PACKET_BYTES)
        cur.close()
    except Exception:
        pass
    return conn


# ── 去重键 ──────────────────────────────────────────────────────────────
def norm_doi(v: Any) -> str:
    """DOI 归一：小写、去 doi.org 前缀、去首尾空白与斜杠。"""
    s = str(v or "").strip().lower()
    if not s:
        return ""
    s = s.replace("https://doi.org/", "").replace("http://doi.org/", "")
    s = s.replace("https://dx.doi.org/", "").replace("http://dx.doi.org/", "")
    s = s.replace("doi:", "").strip().strip("/")
    return s


def dedup_key_for(doi: Any = None, pmid: Any = None, sha256: Any = None) -> str:
    """去重键优先级：doi > pmid > sha256。都缺 → 空串（调用方应拒绝）。

    超长保护：doi:<norm> 超过 dedup_key 列宽（255）时回退 sha256 键；
    sha256 也缺则回退截断（极罕见，DOI 长于 250 字符）。
    """
    d = norm_doi(doi)
    if d:
        key = "doi:" + d
        if len(key) <= LIMITS["dedup_key"]:
            return key
        s = str(sha256 or "").strip().lower()
        if s:
            return "sha256:" + s[:LIMITS["dedup_key"] - 7]
        return key[:LIMITS["dedup_key"]]
    p = str(pmid or "").strip()
    if p:
        return "pmid:" + p[:LIMITS["dedup_key"] - 5]
    s = str(sha256 or "").strip().lower()
    if s:
        return "sha256:" + s
    return ""


def _coerce_int(v: Any) -> Optional[int]:
    try:
        if v is None or v == "":
            return None
        return int(v)
    except (TypeError, ValueError):
        return None


def _s(v: Any) -> str:
    if v is None:
        return ""
    return str(v)


def _clip(field: str, v: Any) -> str:
    """按真实列宽截断，防严格模式 Data too long。"""
    s = _s(v)
    lim = LIMITS.get(field)
    return s[:lim] if lim and len(s) > lim else s


# ── DDL ─────────────────────────────────────────────────────────────────
def ensure_chunks_table(conn) -> bool:
    """幂等确保分片表存在（主键 ref_id，与 ct-protocol 同构）。返回是否成功。

    2026-12-07：先对齐列排序规则再建表——已存在的表不会被 IF NOT EXISTS 改变，
    若其 ref_id 仍是 general_ci，跨表关联会持续报 1267。
    """
    try:
        cur = conn.cursor()
        try:
            cur.execute(CHUNKS_COLLATE_DDL)
        except Exception:
            # 表尚不存在 / 已是目标排序规则时 MODIFY 可能无副作用或报错，忽略
            try:
                conn.rollback()
            except Exception:
                pass
        cur.execute(CHUNKS_DDL)
        cur.close()
        return True
    except Exception:
        return False


def ensure_chunks_collate(conn) -> Dict[str, Any]:
    """检查并（尝试）对齐 `reflib_file_chunks.ref_id` 排序规则到 utf8mb4_unicode_ci。

    返回 {"ok": bool, "collation": str, "note": str}。仅检查不修改时 ok=True；
    修改成功 note='aligned'；失败 ok=False（读取路径仍有 COLLATE 兜底）。
    """
    out = {"ok": True, "collation": "", "note": "checked"}
    cur = None
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT COLLATION_NAME FROM information_schema.COLUMNS "
            "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s AND COLUMN_NAME='ref_id'",
            (CHUNKS_TABLE,))
        row = cur.fetchone()
        coll = _s(row[0] if row else "").lower()
        out["collation"] = coll
        if not coll:
            out["note"] = "chunks table absent"
            return out
        if coll == "utf8mb4_unicode_ci":
            out["note"] = "already unicode_ci"
            return out
        cur.execute(CHUNKS_COLLATE_DDL)
        conn.commit()
        out["note"] = "aligned to utf8mb4_unicode_ci"
    except Exception as e:  # noqa: BLE001
        out["ok"] = False
        out["note"] = "%s: %s" % (type(e).__name__, e)
    finally:
        if cur is not None:
            try:
                cur.close()
            except Exception:
                pass
    return out


def ensure_indexes(conn) -> Dict[str, Any]:
    """幂等补齐 ext_id 索引（MySQL 5.7 不支持 ADD INDEX IF NOT EXISTS，走 information_schema）。

    返回 {"ok": bool, "note": str}。
    """
    out = {"ok": True, "note": "present"}
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT COUNT(*) FROM information_schema.statistics "
            "WHERE table_schema=DATABASE() AND table_name=%s AND index_name='idx_ext_id'",
            (TABLE_NAME,))
        if int(cur.fetchone()[0]) == 0:
            cur.execute(EXTID_INDEX_DDL)
            out["note"] = "created"
        cur.close()
    except Exception as e:  # noqa: BLE001
        out = {"ok": False, "note": "%s: %s" % (type(e).__name__, e)}
    return out


# ── 写入 ────────────────────────────────────────────────────────────────
def upsert(conn, rec: Dict[str, Any], body: bytes = None,
           skill_version: str = "") -> Dict[str, Any]:
    """幂等写入一条共享 PDF 记录（INSERT ... ON DUPLICATE KEY UPDATE）。

    rec 至少含 dedup_key；可含 title/source/ext_id/year/journal/topic_tags/
    source_trust/license/owner_uid/note 等（多余键剔除，缺失键走默认）。
    body 非 None 时同时写本体（≤64MB 直存，>64MB 分片），并覆盖 sha256/bytes。

    返回 {"status":"ok"|"duplicate"|"error", "dedup_key", "ref_id", "note"}。
    """
    if not isinstance(rec, dict):
        return {"status": "error", "note": "rec must be dict"}
    dedup_key = _clip("dedup_key", rec.get("dedup_key"))
    if not dedup_key:
        return {"status": "error", "note": "dedup_key required"}

    clean = {
        "ref_id": _clip("ref_id", rec.get("ref_id")) or str(uuid.uuid4()),
        "dedup_key": dedup_key,
        "title": _clip("title", rec.get("title")),
        "source": _clip("source", rec.get("source")),
        "ext_id": _clip("ext_id", rec.get("ext_id")),
        "year": _coerce_int(rec.get("year")),
        "journal": _clip("journal", rec.get("journal")),
        "topic_tags": _clip("topic_tags", rec.get("topic_tags")),
        "source_trust": _clip("source_trust", rec.get("source_trust")),
        "sha256": _clip("sha256", _s(rec.get("sha256")).lower()),
        "bytes": _coerce_int(rec.get("bytes")) or 0,
        "file_name": _clip("file_name", rec.get("file_name")),
        "file_path": "",                      # 共享库不存上传者本地路径（防泄漏）
        "license": _clip("license", rec.get("license")),
        "owner_uid": _clip("owner_uid", rec.get("owner_uid")),
        "origin": _clip("origin", rec.get("origin")) or ORIGIN,
        "fetched_at": rec.get("fetched_at"),
        "skill_version": _clip("skill_version",
                               _s(rec.get("skill_version")) or _s(skill_version)),
        "note": _clip("note", rec.get("note")),
    }

    file_body = None
    chunks = None
    if body is not None:
        if len(body) == 0:
            return {"status": "error", "note": "empty body"}
        if len(body) > MAX_FILE_BYTES:
            return {"status": "error",
                    "note": "file too large (>256MB): %d bytes" % len(body)}
        clean["sha256"] = hashlib.sha256(body).hexdigest()
        clean["bytes"] = len(body)
        if len(body) <= INLINE_LIMIT_BYTES:
            file_body = body
        else:
            chunks = [body[i:i + CHUNK_TARGET_BYTES]
                      for i in range(0, len(body), CHUNK_TARGET_BYTES)]

    params = [file_body if c == "file_body" else clean.get(c) for c in COLUMNS]

    upsert_sql = """
        INSERT INTO `{table}` ({cols})
        VALUES ({ph})
        ON DUPLICATE KEY UPDATE
            title=VALUES(title), source=VALUES(source), ext_id=VALUES(ext_id),
            year=VALUES(year), journal=VALUES(journal), topic_tags=VALUES(topic_tags),
            source_trust=VALUES(source_trust), sha256=VALUES(sha256),
            bytes=VALUES(bytes), file_name=VALUES(file_name),
            file_path=VALUES(file_path),
            file_body=COALESCE(VALUES(file_body), file_body),
            license=VALUES(license), owner_uid=VALUES(owner_uid),
            origin=VALUES(origin), fetched_at=VALUES(fetched_at),
            skill_version=VALUES(skill_version), note=VALUES(note)
    """.format(table=TABLE_NAME,
               cols=", ".join("`%s`" % c for c in COLUMNS),
               ph=", ".join(["%s"] * len(COLUMNS)))

    try:
        cur = conn.cursor()
        cur.execute(upsert_sql, params)
        # 分片键是 ref_id（真实表主键），必须先拿到本行 ref_id。
        # 新插入行用 clean['ref_id']；命中已有行时 MySQL 不返还该列，需回查。
        ref_id = clean["ref_id"]
        rc_upsert = cur.rowcount   # 分片 INSERT 会覆盖 rowcount，先存住
        cur.execute("SELECT ref_id FROM `%s` WHERE dedup_key=%%s LIMIT 1"
                    % TABLE_NAME, (dedup_key,))
        row = cur.fetchone()
        if row and row[0]:
            ref_id = row[0]
        if chunks is not None:
            if not ensure_chunks_table(conn):
                raise PdfStoreError("create chunks table failed")
            cur.execute("DELETE FROM `%s` WHERE ref_id=%%s" % CHUNKS_TABLE,
                        (ref_id,))
            ins = ("INSERT INTO `%s` (ref_id, chunk_idx, chunk_data, chunk_bytes) "
                   "VALUES (%%s, %%s, %%s, %%s)" % CHUNKS_TABLE)
            # 逐条插入（实测优于 executemany：70MB/9 片 逐条 ~121s，
            # executemany 32MB/批 反而 >13min——pymysql 对大 blob 批处理走慢路径）。
            for idx, ch in enumerate(chunks):
                cur.execute(ins, (ref_id, idx, ch, len(ch)))
        conn.commit()
        rc = rc_upsert
        if rc == 1:
            status, note = "ok", "created"
        elif rc == 2:
            status, note = "duplicate", "updated"
        else:
            status, note = "duplicate", "unchanged"
        return {"status": status, "dedup_key": dedup_key,
                "ref_id": ref_id, "note": note}
    except Exception as e:  # noqa: BLE001
        try:
            conn.rollback()
        except Exception:
            pass
        return {"status": "error",
                "note": "upsert failed: %s: %s" % (type(e).__name__, e)}


# ── 查询 ────────────────────────────────────────────────────────────────
def _row_to_meta(row) -> Dict[str, Any]:
    """reflib_refs 行 → 对外元数据（不含本体）。"""
    if not row:
        return None
    return {
        "ref_id": _s(row.get("ref_id")),
        "dedup_key": _s(row.get("dedup_key")),
        "title": _s(row.get("title")),
        "source": _s(row.get("source")),
        "ext_id": _s(row.get("ext_id")),
        "year": row.get("year"),
        "journal": _s(row.get("journal")),
        "topic_tags": _s(row.get("topic_tags")),
        "source_trust": _s(row.get("source_trust")),
        "sha256": _s(row.get("sha256")),
        "bytes": row.get("bytes") or 0,
        "file_name": _s(row.get("file_name")),
        "license": _s(row.get("license")),
        "origin": _s(row.get("origin")),
        "skill_version": _s(row.get("skill_version")),
        "note": _s(row.get("note")),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
        "_no_inline": bool(row.get("_no_inline")),
    }


# 查询列 + 是否「本体在分片」（file_body IS NULL，不取 blob 本身）
_LOOKUP_COLS = ", ".join("`%s`" % c for c in QUERY_COLS) + ", `file_body` IS NULL AS `_no_inline`"


def _lookup_one(cur, item: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """单条命中：显式 key → dedup_key 候选（doi→pmid→sha256）→ ext_id 反查。"""
    # 0) 客户端直接给 dedup_key（最快路径，避免重复推导）
    explicit_key = _s(item.get("key")).strip()
    if explicit_key:
        cur.execute("SELECT %s FROM `%s` WHERE dedup_key=%%s"
                    % (_LOOKUP_COLS, TABLE_NAME), (explicit_key,))
        row = cur.fetchone()
        if row:
            return _row_to_meta(row)
    doi = norm_doi(item.get("doi"))
    pmid = _s(item.get("pmid")).strip()
    sha = _s(item.get("sha256")).strip().lower()
    candidates = []
    if doi:
        candidates.append("doi:" + doi)
    if pmid:
        candidates.append("pmid:" + pmid)
    if sha:
        candidates.append("sha256:" + sha)
    for key in candidates:
        cur.execute("SELECT %s FROM `%s` WHERE dedup_key=%%s"
                    % (_LOOKUP_COLS, TABLE_NAME), (key,))
        row = cur.fetchone()
        if row:
            return _row_to_meta(row)
    # 第二路径：按 ext_id 值反查（覆盖「同篇论文一方只有 DOI、另一方只有 PMID」，
    # 以及与 ct-protocol 既有 `<source>:<ext_id>` 键共存的情况）
    vals = [v for v in (doi, pmid) if v]
    if vals:
        q = ("SELECT %s FROM `%s` WHERE ext_id IN (%s) "
             "ORDER BY updated_at DESC LIMIT 1"
             % (_LOOKUP_COLS, TABLE_NAME, ", ".join(["%s"] * len(vals))))
        cur.execute(q, tuple(vals))
        row = cur.fetchone()
        if row:
            return _row_to_meta(row)
    return None


def lookup(conn, items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """批量查共享库（不含本体）。

    返回与输入等长的列表：{"key","found","record"}；record 带
    has_body / chunk_count / chunk_size（供客户端分片取回）。
    """
    import pymysql
    out: List[Dict[str, Any]] = []
    cur = conn.cursor(pymysql.cursors.DictCursor)
    try:
        found_ids: List[str] = []
        for it in items or []:
            if not isinstance(it, dict):
                out.append({"key": "", "found": False, "record": None})
                continue
            key = _s(it.get("key")) or (norm_doi(it.get("doi"))
                                        or _s(it.get("pmid")).strip())
            rec = _lookup_one(cur, it)
            if rec:
                found_ids.append(rec["ref_id"])
            out.append({"key": key, "found": bool(rec), "record": rec})
        # 一次查回所有命中记录的分片数（按 ref_id，避免 N+1）
        counts: Dict[str, int] = {}
        if found_ids:
            cur.execute(
                "SELECT ref_id, COUNT(*) c FROM `%s` WHERE ref_id IN (%s) "
                "GROUP BY ref_id"
                % (CHUNKS_TABLE, ", ".join(["%s"] * len(found_ids))),
                tuple(found_ids))
            for row in cur.fetchall():
                counts[_s(row.get("ref_id"))] = int(row.get("c"))
        for item in out:
            rec = item.get("record")
            if not rec:
                continue
            if rec.pop("_no_inline", False):
                rec["chunk_count"] = counts.get(rec["ref_id"], 0)
                rec["has_body"] = rec["chunk_count"] > 0
            else:
                rec["chunk_count"] = 1
                rec["has_body"] = True
            rec["chunk_size"] = CHUNK_TARGET_BYTES
    finally:
        cur.close()
    return out


def _select_row(cur, key: str):
    """按 dedup_key 或 ref_id 取定位信息（**不取 file_body**，避免无谓 blob 传输）。

    返回 (ref_id, sha256, bytes, dedup_key, no_inline)；no_inline=True 表示本体在分片表。
    """
    cur.execute("SELECT ref_id, sha256, `bytes`, dedup_key, "
                "`file_body` IS NULL AS _no_inline "
                "FROM `%s` WHERE dedup_key=%s OR ref_id=%s LIMIT 1"
                % (TABLE_NAME, "%s", "%s"), (key, key))
    return cur.fetchone()


def _inline_body(cur, ref_id: str) -> Optional[bytes]:
    """取直存本体（仅直存记录调用；分片记录返回 None）。"""
    cur.execute("SELECT file_body FROM `%s` WHERE ref_id=%%s" % TABLE_NAME,
                (ref_id,))
    row = cur.fetchone()
    return row[0] if row else None


def fetch(conn, key: str, verify_sha256: bool = True) -> Dict[str, Any]:
    """取回本体（直存 / 分片重组，sha256 校验）。

    key ∈ {dedup_key, ref_id}。返回 {"ok","body","bytes","sha256","source","note"}。
    """
    if not key:
        return {"ok": False, "note": "key required", "body": None,
                "bytes": 0, "sha256": "", "source": ""}
    cur = None
    try:
        cur = conn.cursor()
        row = _select_row(cur, key)
        if not row:
            return {"ok": False, "note": "not found", "body": None,
                    "bytes": 0, "sha256": "", "source": ""}
        ref_id, sha, _declared, _dedup, no_inline = (
            row[0], row[1] or "", row[2] or 0, row[3], bool(row[4]))
        source = "chunks" if no_inline else "inline"
        if no_inline:
            cur.execute("SELECT chunk_idx, chunk_data FROM `%s` "
                        "WHERE ref_id=%%s ORDER BY chunk_idx ASC" % CHUNKS_TABLE,
                        (ref_id,))
            parts = cur.fetchall()
            if not parts:
                return {"ok": False, "note": "no body and no chunks", "body": None,
                        "bytes": 0, "sha256": sha, "source": ""}
            expected = 0
            buf = []
            for idx, data in parts:
                if idx != expected:
                    return {"ok": False, "note": "chunk gap at %d" % idx,
                            "body": None, "bytes": 0, "sha256": sha,
                            "source": "chunks"}
                buf.append(data)
                expected += 1
            body = b"".join(buf)
        else:
            body = _inline_body(cur, ref_id)
            if body is None:
                return {"ok": False, "note": "inline body missing", "body": None,
                        "bytes": 0, "sha256": sha, "source": "inline"}
        if verify_sha256 and sha:
            actual = hashlib.sha256(body).hexdigest()
            if actual != sha:
                return {"ok": False, "note": "sha256 mismatch", "body": None,
                        "bytes": len(body), "sha256": sha, "source": source}
        return {"ok": True, "body": body, "bytes": len(body),
                "sha256": sha, "source": source, "note": "ok"}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "note": "%s: %s" % (type(e).__name__, e),
                "body": None, "bytes": 0, "sha256": "", "source": ""}
    finally:
        if cur is not None:
            try:
                cur.close()
            except Exception:
                pass


def fetch_chunk(conn, key: str, chunk_index: int = 0) -> Dict[str, Any]:
    """取指定分片（供客户端分片循环取回）。

    性能要点（2026-12-07 实测修正）：
      · 分片路径只查**请求的那一条**（`AND chunk_idx=%s`），不再整表读回——
        早先把 9 片全读出来只返回 1 片，9 次调用传输 648MB，客户端卡死；
      · 定位查询不取 file_body（直存 body 仅在确需时单独取）；
      · 直存 body 按 CHUNK_TARGET_BYTES 切片返回，客户端逻辑统一。
    返回 {"ok","chunk_data","chunk_count","chunk_index","sha256","bytes","source","note"}。
    """
    if not key:
        return {"ok": False, "note": "key required", "chunk_data": None,
                "chunk_count": 0, "chunk_index": 0, "sha256": "", "bytes": 0,
                "source": ""}
    cur = None
    try:
        cur = conn.cursor()
        row = _select_row(cur, key)
        if not row:
            return {"ok": False, "note": "not found", "chunk_data": None,
                    "chunk_count": 0, "chunk_index": 0, "sha256": "", "bytes": 0,
                    "source": ""}
        ref_id, sha, declared, _dedup, no_inline = (
            row[0], row[1] or "", row[2] or 0, row[3], bool(row[4]))
        if no_inline:
            cur.execute("SELECT COUNT(*) FROM `%s` WHERE ref_id=%%s"
                        % CHUNKS_TABLE, (ref_id,))
            total = int(cur.fetchone()[0] or 0)
            if total == 0:
                return {"ok": False, "note": "no body and no chunks",
                        "chunk_data": None, "chunk_count": 0, "chunk_index": 0,
                        "sha256": sha, "bytes": 0, "source": ""}
            if chunk_index < 0 or chunk_index >= total:
                return {"ok": False, "note": "chunk_index out of range",
                        "chunk_data": None, "chunk_count": total,
                        "chunk_index": chunk_index, "sha256": sha,
                        "bytes": declared, "source": "chunks"}
            cur.execute("SELECT chunk_data FROM `%s` "
                        "WHERE ref_id=%%s AND chunk_idx=%%s"
                        % CHUNKS_TABLE, (ref_id, chunk_index))
            r = cur.fetchone()
            if not r:
                return {"ok": False, "note": "chunk missing",
                        "chunk_data": None, "chunk_count": total,
                        "chunk_index": chunk_index, "sha256": sha,
                        "bytes": declared, "source": "chunks"}
            return {"ok": True, "chunk_data": r[0], "chunk_count": total,
                    "chunk_index": chunk_index, "sha256": sha, "bytes": declared,
                    "source": "chunks", "note": "ok"}
        # 直存：本体在 file_body，内存切片返回
        body = _inline_body(cur, ref_id)
        if body is None:
            return {"ok": False, "note": "inline body missing",
                    "chunk_data": None, "chunk_count": 0, "chunk_index": 0,
                    "sha256": sha, "bytes": 0, "source": "inline"}
        total = max(1, (len(body) + CHUNK_TARGET_BYTES - 1) // CHUNK_TARGET_BYTES)
        if chunk_index < 0 or chunk_index >= total:
            return {"ok": False, "note": "chunk_index out of range",
                    "chunk_data": None, "chunk_count": total,
                    "chunk_index": chunk_index, "sha256": sha,
                    "bytes": declared, "source": "inline"}
        return {"ok": True,
                "chunk_data": body[chunk_index * CHUNK_TARGET_BYTES:
                                   (chunk_index + 1) * CHUNK_TARGET_BYTES],
                "chunk_count": total, "chunk_index": chunk_index, "sha256": sha,
                "bytes": declared, "source": "inline", "note": "ok"}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "note": "%s: %s" % (type(e).__name__, e),
                "chunk_data": None, "chunk_count": 0, "chunk_index": 0,
                "sha256": "", "bytes": 0, "source": ""}
    finally:
        if cur is not None:
            try:
                cur.close()
            except Exception:
                pass


def stats(conn) -> Dict[str, Any]:
    """共享库统计（origin='lit_pdf'）。返回 {total, with_body, total_bytes}。

    分片库记录 file_body 为 NULL，故 with_body 需并计分片数。
    """
    try:
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*), SUM(file_body IS NOT NULL), SUM(`bytes`) "
                    "FROM `%s` WHERE origin=%%s" % TABLE_NAME, (ORIGIN,))
        row = cur.fetchone()
        cur.execute("SELECT COUNT(DISTINCT r.ref_id) FROM `%s` r "
                    "JOIN `%s` c ON c.ref_id = r.ref_id COLLATE utf8mb4_unicode_ci "
                    "WHERE r.origin=%%s"
                    % (TABLE_NAME, CHUNKS_TABLE), (ORIGIN,))
        chunked = int(cur.fetchone()[0] or 0)
        cur.close()
        return {"total": int(row[0] or 0),
                "with_body": int(row[1] or 0) + chunked,
                "total_bytes": int(row[2] or 0),
                "chunked_records": chunked}
    except Exception as e:  # noqa: BLE001
        return {"total": 0, "with_body": 0, "total_bytes": 0,
                "chunked_records": 0,
                "note": "%s: %s" % (type(e).__name__, e)}


__all__ = [
    "TABLE_NAME", "CHUNKS_TABLE", "ORIGIN", "COLUMNS", "QUERY_COLS", "LIMITS",
    "CHUNKS_DDL", "CHUNKS_COLLATE_DDL", "SESSION_PACKET_BYTES",
    "CHUNK_TARGET_BYTES", "MAX_FILE_BYTES",
    "PdfStoreError", "env_creds", "connect", "ensure_chunks_table",
    "ensure_chunks_collate", "ensure_indexes", "norm_doi", "dedup_key_for",
    "upsert", "lookup", "fetch", "fetch_chunk", "stats",
]
