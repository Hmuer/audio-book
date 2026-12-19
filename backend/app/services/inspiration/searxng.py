"""W382：本地 SearXNG 检索客户端。

替代 magpie `/responses` 的 `web_search` 工具：直接 `GET {SEARXNG_BASE_URL}/search`
（`format=json`），一次拿回 `url/title/content`——既不需要「让模型调工具」，也不需要
事后逐个 URL 补抓标题/摘要（旧链路单次实测 46–53s，且偶发模型不调工具）。

失败分类沿用 `SourceFetchError.kind`（timeout / network / http_429 / http_403 /
http_5xx / http_4xx / json_error / config_error），供来源级退避与状态页显示。
错误对象在函数内 lazy import，避免 `collect ↔ searxng` 的顶层循环导入。
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any, Iterable
from urllib.parse import urlsplit

import httpx

from ...core.config import settings
from .backoff import classify_status, parse_retry_after

logger = logging.getLogger(__name__)

#: 单次查询默认取回条数
DEFAULT_LIMIT = 20
#: 单请求超时（SearXNG 本地聚合，实测单查询 0.7–1.1s；15s 已是很宽的余量）
DEFAULT_TIMEOUT_SECONDS = 15
DEFAULT_LANGUAGE = "zh-CN"
DEFAULT_CATEGORIES = "general"
#: 查询并发上限：本地实例只是一层聚合，上游引擎（brave/quark/360search）已经出现
#: 429 / CAPTCHA / Suspended，并发压到 3，别把限流当并发练习场。
QUERY_CONCURRENCY = 3

#: `#1` / `#12` 类引用 fragment（与 `collect._clean_citation_url` 同语义）
_CITATION_FRAGMENT_RE = re.compile(r"#\d+$")
_WS_RE = re.compile(r"\s+")
_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.\-]*:")

#: 非法的 provider 取值只提示一次，避免每次检索刷日志
_WARNED_PROVIDER_VALUES: set[str] = set()


@dataclass(slots=True)
class SearchHit:
    """SearXNG 的一条结果（字段名对齐后端既有口径）。"""

    url: str
    title: str = ""
    snippet: str = ""
    engine: str = ""
    score: float = 0.0
    published: str | None = None


def provider_name() -> str:
    """当前搜索通道：`searxng`（默认）| `magpie`（旧路）。

    只有显式配置 `INSPIRATION_SEARCH_PROVIDER=magpie` 才走旧路；空值、`searxng`
    以及任何非法取值都按 searxng 处理——**不允许静默回退到 magpie**，故障必须暴露。
    """
    raw = str(getattr(settings, "INSPIRATION_SEARCH_PROVIDER", "") or "").strip().lower()
    if raw == "magpie":
        return "magpie"
    if raw and raw != "searxng" and raw not in _WARNED_PROVIDER_VALUES:
        _WARNED_PROVIDER_VALUES.add(raw)
        logger.warning(
            "[inspiration] 未知 INSPIRATION_SEARCH_PROVIDER=%r，按 searxng 处理", raw,
        )
    return "searxng"


def clean_result_url(raw: Any) -> str:
    """结果 URL 规范化；不可用（无主机名等）返回空串。

    - 去掉 `#1`/`#12` 这类引用序号后缀（保留 `#section` 真实锚点）；
    - `//host/x` 补 `https:`；无 scheme 补 `https://`；只放行 http/https；
    - **主机名为空一律丢弃**：SearXNG 上游真会吐 `http:///go/v1/AZq…`（有路径、
      无主机名）这种拼接坏链，它既不能展示也不能补抓。
    """
    value = str(raw or "").strip()
    if not value:
        return ""
    value = _CITATION_FRAGMENT_RE.sub("", value)
    if value.startswith("//"):
        value = "https:" + value
    elif _SCHEME_RE.match(value):
        # 已带 scheme：非 http/https（javascript:/data:/ftp:/mailto:…）一律丢弃
        if not value.lower().startswith(("http://", "https://")):
            return ""
    else:
        value = "https://" + value
    try:
        parts = urlsplit(value)
    except ValueError:
        return ""
    if parts.scheme.lower() not in ("http", "https"):
        return ""
    if not (parts.hostname or "").strip():
        return ""
    return value


def url_key(url: str) -> str:
    """URL 去重键：忽略 query/fragment 与末尾斜杠（与 `originality._url_key` 逐字一致，
    parity 由测试锁定——两处合并候选时的「同一个页面」口径必须相同）。"""
    raw = str(url or "").strip()
    if raw.startswith("//"):
        raw = "https:" + raw
    elif "://" not in raw:
        raw = "https://" + raw
    try:
        parts = urlsplit(raw)
    except ValueError:
        return raw.lower()
    host = (parts.hostname or "").lower()
    path = (parts.path or "/").rstrip("/") or "/"
    return f"{parts.scheme.lower()}://{host}{path}"


def _fail(
    message: str, *, kind: str = "other", status: int | None = None,
    retry_after: int | None = None,
):
    from .collect import SourceFetchError

    return SourceFetchError(message, kind=kind, status=status, retry_after=retry_after)


def _settings_int(name: str, default: int) -> int:
    try:
        value = int(getattr(settings, name, default) or default)
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


async def searx_search(
    client: httpx.AsyncClient, query: str, *, limit: int | None = None,
    timeout: float | None = None, language: str | None = None,
    categories: str | None = DEFAULT_CATEGORIES,
    engines: Iterable[str] | str | None = None,
) -> list[SearchHit]:
    """跑一条查询，返回按分数排序、已去重截断的命中（无结果返回 `[]`）。

    空 query 直接返回 `[]`（不打扰实例）；传输/HTTP/JSON 故障抛
    `SourceFetchError`（带 kind），由调用方决定记失败还是整体抛出。
    """
    q = str(query or "").strip()
    if not q:
        return []
    base = str(getattr(settings, "SEARXNG_BASE_URL", "") or "").strip().rstrip("/")
    if not base:
        raise _fail("SearXNG 未配置 SEARXNG_BASE_URL", kind="config_error")
    secs = float(timeout or _settings_int("SEARXNG_TIMEOUT_SECONDS", DEFAULT_TIMEOUT_SECONDS))
    lang = str(language or getattr(settings, "SEARXNG_LANGUAGE", "") or DEFAULT_LANGUAGE).strip()
    params: dict[str, str] = {
        "q": q,
        "format": "json",
        "language": lang,
        "categories": str(categories or DEFAULT_CATEGORIES),
    }
    if engines:
        joined = engines if isinstance(engines, str) else ",".join(
            str(e).strip() for e in engines if str(e).strip()
        )
        if joined:
            params["engines"] = joined
    try:
        resp = await client.get(f"{base}/search", params=params, timeout=secs)
    except httpx.TimeoutException as e:
        raise _fail(f"SearXNG 检索超时（{secs:.0f}s）：{q[:40]}", kind="timeout") from e
    except httpx.TransportError as e:
        raise _fail(f"SearXNG 连接失败：{type(e).__name__}", kind="network") from e
    if resp.status_code >= 400:
        status = int(resp.status_code)
        retry_after = None
        if status == 429:
            try:
                retry_after = parse_retry_after(resp.headers.get("retry-after"))
            except Exception:  # noqa: BLE001 —— 头格式脏不该盖掉主失败
                retry_after = None
        raise _fail(
            f"SearXNG HTTP {status}", kind=classify_status(status),
            status=status, retry_after=retry_after,
        )
    try:
        payload = resp.json()
    except (ValueError, TypeError) as e:
        raise _fail(
            "SearXNG 返回不是合法 JSON（确认 settings.yml 的 search.formats 含 json）",
            kind="json_error",
        ) from e
    if not isinstance(payload, dict):
        raise _fail("SearXNG 返回 JSON 顶层不是对象", kind="json_error")
    rows = payload.get("results")
    if not isinstance(rows, list):
        logger.warning("[inspiration] SearXNG 返回缺少 results 数组，按空结果处理")
        return []

    hits: list[SearchHit] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        url = clean_result_url(row.get("url"))
        if not url:
            continue
        title = _WS_RE.sub(" ", str(row.get("title") or "")).strip()
        snippet = _WS_RE.sub(" ", str(row.get("content") or "")).strip()
        try:
            score = float(row.get("score") or 0.0)
        except (TypeError, ValueError):
            score = 0.0
        published = row.get("publishedDate")
        hits.append(SearchHit(
            url=url,
            title=title,
            snippet=snippet,
            engine=str(row.get("engine") or ""),
            score=score,
            published=str(published) if published else None,
        ))

    # 同 URL 保高分；再按分数降序（分数相同保持实例返回顺序）→ 截断
    deduped: list[SearchHit] = []
    seen: dict[str, int] = {}
    for hit in hits:
        key = url_key(hit.url)
        if key in seen:
            idx = seen[key]
            if hit.score > deduped[idx].score:
                deduped[idx] = hit
            continue
        seen[key] = len(deduped)
        deduped.append(hit)
    deduped.sort(key=lambda h: h.score, reverse=True)
    cap = int(limit) if limit is not None else DEFAULT_LIMIT
    return deduped[:max(0, cap)]
