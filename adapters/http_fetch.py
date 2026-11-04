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

UA = "meta-analysis-skill/2.1.1"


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
    ua = ua or UA
    last = None
    for attempt in range(1, max_retries + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": ua})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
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
                last = e
                break
            if non_retryable == "break":
                last = e
                break
            raise
        except (urllib.error.URLError, OSError, TimeoutError) as e:
            if attempt < max_retries:
                time.sleep(backoff ** (attempt - 1))
                continue
            last = e
            break
    raise RuntimeError("%s failed after %d retries: %s"
                       % (what, max_retries, last))
