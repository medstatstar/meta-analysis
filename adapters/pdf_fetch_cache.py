# -*- coding: utf-8 -*-
"""pdf_fetch_cache.py — PDF 下载「结论缓存」层（MySQL ctdb）。

【ct-base 共享母本 · 2026-12-13 上收】
    母本：ct-base/adapters/pdf_fetch_cache.py
    注入副本：meta-analysis/adapters/pdf_fetch_cache.py、ct-literature/adapters/pdf_fetch_cache.py
    （须与母本逐字一致，由 shared_sync_check._MULTI_PATH_SHARED 守护）

    上收依据（§16.24）：PDF 下载结论缓存是家族共享需求——避免对收费端反复发无效
    请求。此前 meta 用完整 7 状态 MySQL 表，ct-literature 只有本地 JSON 弱版
    （单个 pdf_failed 状态、24h TTL），是同一能力的强弱两份实现。现 mother 单一真源，
    两端注入逐字副本直连同一 ctdb 表；ct-literature 保留本地 JSON 作 MySQL 不可用时的
    降级兜底。**数据抽取逻辑（extract_failed 状态的生产、pdf_extractor）是 meta-analysis
    私有需求，不随本模块上收**——本模块只提供状态词汇表与存取，不碰抽取算法。

背景（2026-12-10 用户要求）：
    PDF 下载每次批量跑都要对收费端反复发无效请求 —— 付费墙 / 查不到 / 抽取失败的
    文献，下一轮重跑时又被完整重试一遍。要做的是：**批量下载前先查一次远端库，
    已有结论的直接给结论（PDF 链接或明确的无法下载原因），只对新增文献真下载。**

与 ct-base 共享 PDF 库（reflib_refs）的关系：
    · reflib_refs 存的是**本体**（origin='lit_pdf'），由 mysql_pdf_store 读写；
    · 本模块存的是**结论**（付费墙原因、抽取失败、来源），轻量、可在无本体时存在；
    · 两者用同一套去重键（dedup_key：doi > pmid > title-哈希），成功写回时
      pdf_ref_id 指向 reflib_refs.ref_id，使「别的技能上传过的 PDF」能直接复用。
    结论表独立成表，不往 reflib_refs 塞失败行（避免污染文献共享库语义）。

失效策略（用户 2026-12-10 裁定「分级失效」）：
    · 成功类（downloaded / uploaded / preprint）= 永久有效，命中即复用；
    · 付费墙 / 查不到 = 90 天后允许重试（期刊可能转为 OA）；
    · 抽取失败 = 永久记录但语义是「本体已有、只需重抽」，不会重新请求下载端。

设计纪律（对齐 ct-base mysql_pdf_store）：
    · 永不向上抛异常：所有函数返回 dict，失败带 note（下载主流程不得因缓存层挂掉）；
    · 不硬编码凭据：env CT_MYSQL_* 优先，其次读本机 ct-protocol 的 mysql.dat；
    · 无凭据时 enabled()=False，调用方静默退化为「无缓存」行为，不报错、不阻塞。
"""
from __future__ import annotations

import datetime
import hashlib
import os
import re

TABLE_NAME = os.environ.get("CT_PDF_CACHE_TABLE", "pdf_fetch_cache")
# 来源技能标记（审计用）：默认 "shared"，各技能调用 record() 时显式传本技能名。
# 上收前 meta 写死 "meta-analysis"；上收为共享母本后不能硬编码单一技能名。
SKILL_VERSION_DEFAULT = os.environ.get("CT_PDF_CACHE_SKILL", "shared")

# ── 结论状态 ────────────────────────────────────────────────────────────
ST_DOWNLOADED = "downloaded"          # 下载成功 + 抽取成功
ST_EXTRACT_FAILED = "extract_failed"  # 本体已落地，抽取失败（只需重抽，不再下载）
ST_UPLOADED = "uploaded"              # 用户自行上传
ST_PREPRINT = "preprint"              # 预印本替代命中
ST_PAYWALLED = "paywalled"            # 付费墙（通过门控但无 OA 副本）
ST_NOT_FOUND = "not_found"            # 各渠道均未找到
ST_FAILED = "failed"                  # 其它失败（网络 / 解析 / 未知）

#: 成功类：命中即可复用，永不失效
SUCCESS_STATES = frozenset({ST_DOWNLOADED, ST_UPLOADED, ST_PREPRINT})
#: 失败类：90 天后允许重试（期刊可能转 OA）
RETRY_STATES = frozenset({ST_PAYWALLED, ST_NOT_FOUND, ST_FAILED})
#: 特殊：本体已在，只是抽取失败 —— 永久记录，但每次可重抽
REEXTRACT_STATES = frozenset({ST_EXTRACT_FAILED})

FAILURE_RETRY_DAYS = 90

DDL = """
CREATE TABLE IF NOT EXISTS `{table}` (
  `dedup_key`   VARCHAR(255) NOT NULL COMMENT 'doi:<norm> > pmid:<id> > title:<sha1前16>',
  `title`       VARCHAR(500) DEFAULT NULL,
  `doi`         VARCHAR(255) DEFAULT NULL,
  `status`      VARCHAR(32)  NOT NULL COMMENT 'downloaded/extract_failed/uploaded/preprint/paywalled/not_found/failed',
  `reason`      VARCHAR(500) DEFAULT NULL COMMENT '面向用户的失败原因原文',
  `gate`        VARCHAR(64)  DEFAULT NULL COMMENT '产生该结论的门控/阶段标识',
  `source`      VARCHAR(64)  DEFAULT NULL COMMENT 'oa/publisher/upload/preprint/shared_lib',
  `pdf_ref_id`  VARCHAR(64)  DEFAULT NULL COMMENT 'reflib_refs.ref_id（本体在共享库时）',
  `pdf_local`   VARCHAR(500) DEFAULT NULL COMMENT '本机落盘绝对路径（仅本机有意义）',
  `tried_at`    DATETIME     DEFAULT NULL,
  `expires_at`  DATETIME     DEFAULT NULL COMMENT 'NULL=永久有效（成功类）',
  `hits`        INT          NOT NULL DEFAULT 0 COMMENT '被复用次数',
  `skill_version` VARCHAR(32) DEFAULT NULL,
  `note`        TEXT,
  PRIMARY KEY (`dedup_key`),
  KEY `idx_status` (`status`),
  KEY `idx_expires` (`expires_at`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
  COMMENT='PDF 下载结论缓存（跨会话复用，减少收费端无效请求）'
""".format(table=TABLE_NAME)

_CRED_MOD = {"mod": None, "tried": False}


def _ctbase_credentials():
    """加载凭据母本 `mysql_credentials`；不可用返回 None。

    路径优先级（发布态 / 开发态都成立）：
      1. **同目录同名文件** —— 发布包由 ct-base 的 publish_inject（PER_SKILL_ASSETS）
         注入到此，脱离底座也能用；
      2. `~/.workbuddy/skills/ct-base/adapters/mysql_credentials.py` —— 开发态直连真源。
    不做普通跨技能 import（技能是独立发布单元，未装 ct-base 时不应因此报错）。
    """
    if _CRED_MOD["tried"]:
        return _CRED_MOD["mod"]
    _CRED_MOD["tried"] = True
    try:
        import importlib.util
        here = os.path.dirname(os.path.abspath(__file__))
        cands = [os.path.join(here, "mysql_credentials.py"),
                 os.path.expanduser(
                     "~/.workbuddy/skills/ct-base/adapters/mysql_credentials.py")]
        for p in cands:
            if not os.path.exists(p):
                continue
            spec = importlib.util.spec_from_file_location("_ct_base_mysql_creds", p)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            _CRED_MOD["mod"] = mod
            return mod
        return None
    except Exception:
        return None


def env_creds():
    """连接凭据 → 委派 ct-base 的 `mysql_credentials`（单一真相源）。

    2026-12-10（用户裁定）：此前本模块自己复制了 XOR 密钥 + 解码逻辑（20 行），
    与 ct-protocol 的私有实现构成第二份分叉。现统一委托母本——母本的「配置发现」
    覆盖 `<skills>/ct-base/config/mysql.dat`（新家）与 `ct-protocol/config/mysql.dat`
    （迁移期兼容），凭据放哪个技能目录下都能找到。

    母本不可用时回退「只读 env」，保持无 ct-base 的环境仍能工作。
    """
    mod = _ctbase_credentials()
    if mod is not None:
        try:
            cfg = mod.get_mysql_config()
            return {
                "host": cfg.get("host") or os.environ.get("CT_MYSQL_HOST") or "",
                "port": int(cfg.get("port") or 3306),
                "user": cfg.get("user") or "ctsiteuser",
                "password": cfg.get("password") or "",
                "database": cfg.get("database") or "ctdb",
            }
        except Exception:
            pass
    # ── 回退：只读 env ──────────────────────────────────────────────────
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


def enabled() -> bool:
    """缓存层是否可用（有密码 + 装了 pymysql）。不可用即退化为无缓存，不报错。"""
    try:
        import importlib.util
        if not importlib.util.find_spec("pymysql"):
            return False
        return bool(env_creds().get("password"))
    except Exception:
        return False


def connect(creds=None):
    """建立连接；失败返回 None（调用方据此退化为无缓存）。"""
    cfg = creds or env_creds()
    if not cfg.get("password"):
        return None
    try:
        import pymysql
        return pymysql.connect(
            host=cfg["host"], port=int(cfg["port"]), user=cfg["user"],
            password=cfg["password"], database=cfg["database"],
            charset="utf8mb4", autocommit=True, connect_timeout=8,
        )
    except Exception:
        return None


def ensure_table(conn) -> bool:
    try:
        cur = conn.cursor()
        cur.execute(DDL)
        cur.close()
        return True
    except Exception:
        return False


# ── 去重键 ──────────────────────────────────────────────────────────────
def norm_doi(v) -> str:
    s = str(v or "").strip().lower()
    if not s:
        return ""
    for p in ("https://doi.org/", "http://doi.org/",
              "https://dx.doi.org/", "http://dx.doi.org/"):
        s = s.replace(p, "")
    s = s.replace("doi:", "").strip().strip("/")
    return s


def norm_title(v) -> str:
    """标题归一：小写、去 HTML 标签、非字母数字压成单空格（跨库写法差异容忍）。"""
    s = re.sub(r"<[^>]+>", " ", str(v or "").lower())
    s = re.sub(r"[^0-9a-z\u4e00-\u9fff]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def cache_key_for(doi=None, pmid=None, title=None) -> str:
    """结论缓存键：doi > pmid > title-哈希（与 reflib_refs 的 dedup_key 同构）。

    无 DOI 的文献占比不低（尤其预印本 / 老文献 / 非英文刊），title 哈希保证
    同一篇论文在不同轮次能得到同一个键。
    """
    d = norm_doi(doi)
    if d:
        return ("doi:" + d)[:255]
    p = str(pmid or "").strip()
    if p:
        return ("pmid:" + p)[:255]
    t = norm_title(title)
    if t:
        return ("title:" + hashlib.sha1(t.encode("utf-8")).hexdigest()[:16])[:255]
    return ""


# ── 结论分类 ────────────────────────────────────────────────────────────
_PAYWALL_HINTS = (
    "付费墙", "paywall", "no open access", "not open access", "closed access",
    "no oa", "无 oa", "subscription", "requires subscription", "403", "402",
    "access denied", "forbidden",
)
_NOTFOUND_HINTS = (
    "未找到", "not found", "404", "no pdf", "no full text", "no fulltext",
    "无法定位", "未定位",
)


def classify_failure(reason=None, gate=None) -> str:
    """把下载失败原因归类成缓存状态（决定是否值得下一轮重试）。

    判定顺序：付费墙 → 查不到 → 其它失败。宁可归入可重试类，也不要把一次
    网络抖动永久记成"不可下载"（那会让用户永远拿不到本该能下的 PDF）。
    """
    gate_s = str(gate or "").lower()
    blob = (str(reason or "") + " " + gate_s).lower()
    if any(h in blob for h in _PAYWALL_HINTS):
        return ST_PAYWALLED
    if any(h in blob for h in _NOTFOUND_HINTS):
        return ST_NOT_FOUND
    return ST_FAILED


def _now():
    return datetime.datetime.now()


def _expiry_for(status):
    """成功类永久（None）；失败类 90 天；抽取失败永久（本体已在，只需重抽）。"""
    if status in SUCCESS_STATES or status in REEXTRACT_STATES:
        return None
    return _now() + datetime.timedelta(days=FAILURE_RETRY_DAYS)


def _dt(v):
    if v is None:
        return None
    if isinstance(v, datetime.datetime):
        return v
    try:
        return datetime.datetime.strptime(str(v)[:19], "%Y-%m-%d %H:%M:%S")
    except Exception:
        return None


# ── 批量查询 / 写入 ─────────────────────────────────────────────────────
def bulk_lookup(conn, keys) -> dict:
    """一次往返查回全部结论（**批量下载前的前置筛除依据**）。

    返回 {dedup_key: {status, reason, source, pdf_ref_id, pdf_local, expires_at,
                      valid(bool), hits}}。
    valid=False 表示结论已过期（调用方应重新尝试）。
    """
    ks = [k for k in dict.fromkeys(keys or []) if k]
    if not ks:
        return {}
    out = {}
    try:
        import pymysql
        cur = conn.cursor(pymysql.cursors.DictCursor)
        # 分批 IN，避免超长 SQL（每批 500 键足够，256 字节键 × 500 < max_allowed_packet）
        for i in range(0, len(ks), 500):
            batch = ks[i:i + 500]
            cur.execute(
                "SELECT dedup_key,status,reason,`source`,pdf_ref_id,pdf_local,"
                "expires_at,hits FROM `%s` WHERE dedup_key IN (%s)"
                % (TABLE_NAME, ", ".join(["%s"] * len(batch))), tuple(batch))
            for row in cur.fetchall():
                exp = _dt(row.get("expires_at"))
                out[row["dedup_key"]] = {
                    "status": row.get("status"),
                    "reason": row.get("reason"),
                    "source": row.get("source"),
                    "pdf_ref_id": row.get("pdf_ref_id"),
                    "pdf_local": row.get("pdf_local"),
                    "hits": int(row.get("hits") or 0),
                    "expires_at": exp,
                    # 无过期时间 = 永久有效
                    "valid": (exp is None) or (exp > _now()),
                }
        cur.close()
    except Exception:
        return out          # 缓存层故障 → 当作无命中，绝不阻塞下载
    return out


def record(conn, key, status, *, title=None, doi=None, reason=None, gate=None,
           source=None, pdf_ref_id=None, pdf_local=None, note=None,
           skill_version=SKILL_VERSION_DEFAULT) -> dict:
    """写入/更新一条结论（幂等 upsert）。

    hits 语义：复用次数，只在「命中后被下游真正用掉」时由 bump_hit 累加，
    写入时不清零 —— 便于观察某篇文献被反复命中的情况。
    """
    if not key or not status:
        return {"ok": False, "note": "key/status required"}
    exp = _expiry_for(status)
    try:
        cur = conn.cursor()
        # 注意：表名只能用 f-string 注入，**不能**用 `% TABLE_NAME`——SQL 里已有大量
        # 留给 pymysql 的 %s 值占位，用 % 格式化会把它们一起当格式符（曾报
        # "not enough arguments for format string"）。
        sql = (
            f"INSERT INTO `{TABLE_NAME}` (dedup_key,title,doi,status,`reason`,gate,`source`,"
            "pdf_ref_id,pdf_local,tried_at,expires_at,hits,skill_version,note) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,0,%s,%s) "
            "ON DUPLICATE KEY UPDATE title=VALUES(title), doi=VALUES(doi), "
            "status=VALUES(status), `reason`=VALUES(`reason`), gate=VALUES(gate), "
            "`source`=VALUES(`source`), "
            "pdf_ref_id=COALESCE(VALUES(pdf_ref_id), pdf_ref_id), "
            "pdf_local=COALESCE(VALUES(pdf_local), pdf_local), "
            "tried_at=VALUES(tried_at), expires_at=VALUES(expires_at), "
            "skill_version=VALUES(skill_version), note=VALUES(note)"
        )
        cur.execute(sql, (
            str(key)[:255], str(title or "")[:500] or None, str(doi or "")[:255] or None,
             str(status)[:32], str(reason or "")[:500] or None, str(gate or "")[:64] or None,
             str(source or "")[:64] or None, str(pdf_ref_id or "")[:64] or None,
             str(pdf_local or "")[:500] or None, _now(), exp,
             str(skill_version)[:32], note))
        cur.close()
        return {"ok": True, "dedup_key": key, "status": status}
    except Exception as e:
        return {"ok": False, "note": "%s: %s" % (type(e).__name__, e)}


def delete(conn, key) -> dict:
    """删除一条结论缓存（2026-12-17 用户授权）。

    用途：a4_pool 发现「已下载但不是有效 PDF」（出版商反爬 HTML）时，按该文献的
    dedup_key 精确删除失败结论，使下一轮能重新尝试下载，而不是被旧结论 cached_blocked
    永久挡住。

    ⚠️ 只按 dedup_key 精确删（不用 DOI 模糊 LIKE，避免误伤同 DOI 前缀的其它记录）。
    删除是破坏性操作：调用方须先算出可靠 key（doi: / pmid: / title:hash），
    并保留删除审计（返回 deleted 行数）。无 key / 无连接时静默返回 ok=False。
    """
    if not key:
        return {"ok": False, "note": "key required", "deleted": 0}
    try:
        cur = conn.cursor()
        cur.execute(f"DELETE FROM `{TABLE_NAME}` WHERE dedup_key = %s", (str(key)[:255],))
        n = cur.rowcount
        cur.close()
        return {"ok": True, "dedup_key": key, "deleted": int(n or 0)}
    except Exception as e:
        return {"ok": False, "note": "%s: %s" % (type(e).__name__, e), "deleted": 0}


def bump_hit(conn, keys) -> int:
    """命中复用计数 +1（批量；失败静默）。"""
    ks = [k for k in dict.fromkeys(keys or []) if k]
    if not ks:
        return 0
    try:
        cur = conn.cursor()
        for i in range(0, len(ks), 500):
            batch = ks[i:i + 500]
            cur.execute("UPDATE `%s` SET hits=hits+1 WHERE dedup_key IN (%s)"
                        % (TABLE_NAME, ", ".join(["%s"] * len(batch))), tuple(batch))
        cur.close()
        return len(ks)
    except Exception:
        return 0


def stats(conn) -> dict:
    """结论缓存统计（供诊断 / 汇报）。"""
    try:
        import pymysql
        cur = conn.cursor(pymysql.cursors.DictCursor)
        cur.execute("SELECT `status`, COUNT(*) c FROM `%s` GROUP BY `status`" % TABLE_NAME)
        rows = cur.fetchall()
        cur.close()
        return {r["status"]: int(r["c"]) for r in rows}
    except Exception as e:
        return {"error": "%s: %s" % (type(e).__name__, e)}


__all__ = [
    "TABLE_NAME", "DDL", "FAILURE_RETRY_DAYS",
    "ST_DOWNLOADED", "ST_EXTRACT_FAILED", "ST_UPLOADED", "ST_PREPRINT",
    "ST_PAYWALLED", "ST_NOT_FOUND", "ST_FAILED",
    "SUCCESS_STATES", "RETRY_STATES", "REEXTRACT_STATES",
    "enabled", "connect", "ensure_table", "env_creds",
    "norm_doi", "norm_title", "cache_key_for", "classify_failure",
    "bulk_lookup", "record", "bump_hit", "stats",
]
