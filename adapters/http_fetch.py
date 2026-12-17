# -*- coding: utf-8 -*-
"""meta-analysis 共享 HTTP 取数层（P5，2026-11-03）。

背景：P1–P4 归一后，`literature_probe` / `registry_probe` 各自保留了一份末位
兜底用的 `_get_json`——三份实现逐字符相同（仅 UA / backoff / 重试码集合 / 错误
消息不同）。本模块把它们合并为单一实现，参数化差异，行为与归一前**逐项等价**
（把回归风险降到最低）。

约束：**纯 stdlib、不依赖 ct-literature**。末位兜底执行器必须在 ct-literature
不可用时（技能未安装 / 发布沙箱未 bundled）照常工作（§20.19.7 红线 2：不取消
本地引擎），故不能直接复用 ct-literature 的 `http_utils`——那是归一**主路径**的
实现，不是兜底的依赖。

语义（与归一前一致）：
  - HTTP 429：尊重 `Retry-After` 头；无头则指数退避。
  - 5xx / `retry_codes` 命中：指数退避。
  - 其他 4xx：`non_retryable="raise"` 立即抛原异常（literature / registry 语义）；
    `"break"` 记为最后一次失败、最终抛 RuntimeError（NCBI 语义）。
  - 网络 / 超时异常（URLError / OSError / TimeoutError）：指数退避。
  - 重试耗尽：抛 RuntimeError（消息含 `what`）。
"""
import json
import time
import urllib.error
import urllib.request
import urllib.parse

UA = "meta-analysis-skill/2.1.1"

# ---------------------------------------------------------------------------
# 进程级 per-host 熔断（2026-12-12 · ct-base 全链路耗时优化 S1）
# 与 PY 后端 sources/_common.py 同款口径：阈值 2 / 冷却 600s，按 host 共享，
# 上游连续 429/5xx/超时时开闸快速失败，避免多处各自长超时串行叠加。
#   - 仅统计「可重试失败」（429/5xx/网络超时）；4xx 立即失败不记账。
#   - 成功即清零；冷却到期后半开（清零放行一次真实请求）。
#   - env 覆盖：CT_HTTP_BREAKER_THRESHOLD / CT_HTTP_BREAKER_COOLDOWN。
# ---------------------------------------------------------------------------
try:
    import os as _os
except ImportError:  # pragma: no cover
    _os = None


def _breaker_threshold() -> int:
    try:
        return max(1, int((_os.environ if _os else {}).get("CT_HTTP_BREAKER_THRESHOLD", "2")))
    except (TypeError, ValueError):
        return 2


def _breaker_cooldown() -> int:
    try:
        return max(1, int((_os.environ if _os else {}).get("CT_HTTP_BREAKER_COOLDOWN", "600")))
    except (TypeError, ValueError):
        return 600


_HTTP_BREAKER = {}


def _breaker_host(url):
    try:
        return (urllib.parse.urlparse(url).netloc or url).lower()
    except Exception:  # noqa: BLE001
        return str(url).lower()


def _breaker_open(host):
    st = _HTTP_BREAKER.get(host)
    if not st:
        return False
    until = st.get("until") or 0.0
    if until and time.time() < until:
        return True
    if until and time.time() >= until:
        st.update(fails=0, until=0.0)  # 冷却到期 → 半开
    return False


def _breaker_note(host, ok):
    st = _HTTP_BREAKER.setdefault(host, {"fails": 0, "until": 0.0})
    if ok:
        st.update(fails=0, until=0.0)
        return
    st["fails"] = int(st.get("fails") or 0) + 1
    if st["fails"] >= _breaker_threshold() and not st.get("until"):
        st["until"] = time.time() + _breaker_cooldown()


def get_json(url, ua=None, timeout=30, max_retries=3, backoff=2.0,
             retry_codes=None, non_retryable="raise", what="request"):
    """GET `url` 并解析 JSON，带统一重试 / 退避。

    Parameters
    ----------
    retry_codes : HTTP 状态码集合，命中即退避重试。默认 ``None`` = 429 + 全部 5xx。
    non_retryable : 非重试码的处理——``"raise"``（默认，抛原 HTTPError）或
        ``"break"``（记为最后失败，最终抛 RuntimeError）。
    what : 错误消息里的请求名（如 ``"Europe PMC request"``）。
    """
    host = _breaker_host(url)
    if _breaker_open(host):
        raise RuntimeError("%s failed: HTTP breaker open for %s (cooldown)" % (what, host))

    ua = ua or UA
    last = None
    # 2026-12-12 修复：原为 range(1, max_retries + 1)，当 max_retries=0 时循环一次都不执行
    # → 直接抛 "failed after 0 retries: None"，即「不重试」被实现成「根本不发请求」。
    # 参数语义是「重试次数」，故至少执行 1 次尝试；retries>=1 的行为保持不变
    # （原 retries=1 已经是 1 次尝试，此处 max(1,1)=1 完全一致）。
    try:
        _attempts = max(1, int(max_retries if max_retries is not None else 3))
    except (TypeError, ValueError):
        _attempts = 3
    for attempt in range(1, _attempts + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": ua})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                _breaker_note(host, True)  # 成功清零
                return data
        except urllib.error.HTTPError as e:
            code = getattr(e, "code", None)
            # retry_codes=None → 429 + 全部 5xx（literature / registry 语义）；
            # 显式传入 → 只有列表内的码才算可重试（NCBI 语义：429/500/502/503，
            # 504 等其它 5xx 立即失败——与原 _ncbi_get_json 逐项等价）。
            if retry_codes is None:
                retryable = (code == 429 or 500 <= (code or 0) < 600)
            else:
                retryable = code in retry_codes
            if retryable:
                if attempt < max_retries:
                    if code == 429:
                        ra = (e.headers or {}).get("Retry-After")
                        try:
                            wait = float(ra) if ra else backoff ** (attempt - 1)
                        except (TypeError, ValueError):
                            wait = backoff ** (attempt - 1)
                    else:
                        wait = backoff ** (attempt - 1)
                    time.sleep(wait)
                    continue
                _breaker_note(host, False)  # 429/5xx 重试耗尽 → 记账
                last = e
                break
            if non_retryable == "break":
                # 不可重试码（如 NCBI 504 显式判死）：4xx/显式判死不记账，
                # 由调用方自身熔断负责，避免跨 host 误伤其它端点。
                last = e
                break
            raise
        except (urllib.error.URLError, OSError, TimeoutError) as e:
            if attempt < max_retries:
                time.sleep(backoff ** (attempt - 1))
                continue
            _breaker_note(host, False)  # 网络/超时重试耗尽 → 记账
            last = e
            break
    raise RuntimeError("%s failed after %d retries: %s"
                       % (what, max_retries, last))
