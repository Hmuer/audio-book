"""采集：RSS / HTML / API → `Signal`。

复用 `services/daily/collect.py` 的 `parse_feed_xml` / `clean_title` / `strip_html`
（RSS 摘要显式传 limit=300）；HTML 用 httpx + BeautifulSoup 按 config_json 选择器解析；
API 按 INSPIRATION_SEARCH_PROVIDER 调用 Tavily / Bocha。

安全（SSRF，见 PS §5.5）：仅 http/https、拒绝私有/回环/链路本地 IP、
重定向后重新校验、响应体 ≤2MB、超时 20s、只取文本不执行脚本。
"""
from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import logging
import re
import socket
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

from ...core.config import settings
from .types import Signal, InspirationError

logger = logging.getLogger(__name__)

USER_AGENT = (
    "Mozilla/5.0 (compatible; audio-book-inspiration/1.0; "
    "+https://audio-book.ls-lh.cn/bot)"
)

EXCERPT_LIMIT = 300
MAX_RESPONSE_BYTES = 2 * 1024 * 1024  # 2MB
MAX_REDIRECTS = 5

_WS_RE = re.compile(r"\s+")
_UTM_RE = re.compile(r"utm_\w+=[^&]*&?", re.IGNORECASE)


def _truncate(text: str, limit: int = EXCERPT_LIMIT) -> str:
    """统一截断摘录。输入应为已去标签、折叠空白的纯文本。"""
    return _WS_RE.sub(" ", (text or "")).strip()[:limit]


def _assert_public_ip(ip_str: str) -> None:
    """拒绝私有 / 回环 / 链路本地 / 保留 / 组播 / 未指定地址。"""
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError as e:
        raise InspirationError(f"无法解析的 IP 地址：{ip_str}") from e
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    ):
        raise InspirationError(f"目标地址属于内网/保留地址，已拒绝：{ip_str}")


def _resolve_public_host(host: str) -> None:
    """解析域名（或 IP 字面量）并校验所有解析结果均为公网地址。"""
    try:
        # 直接是 IP 字面量时 ipaddress 可解析，走快速校验
        ipaddress.ip_address(host)
        _assert_public_ip(host)
        return
    except ValueError:
        pass
    except InspirationError:
        raise
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as e:
        raise InspirationError(f"域名解析失败：{host}（{e}）") from e
    if not infos:
        raise InspirationError(f"域名解析无结果：{host}")
    for info in infos:
        _assert_public_ip(info[4][0])


def validate_http_url(url: str) -> str:
    """校验并返回 http(s) URL；非法/内网地址抛 InspirationError。"""
    raw = (url or "").strip()
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https"):
        raise InspirationError(f"仅允许 http/https 地址：{raw[:80] or '（空）'}")
    host = parsed.hostname
    if not host:
        raise InspirationError(f"地址缺少主机名：{raw[:80]}")
    _resolve_public_host(host)
    return raw


def _sid(url: str, idx: int) -> str:
    """稳定的短信号 id（供 LLM 引用）。"""
    h = hashlib.sha1((url or f"idx{idx}").encode("utf-8")).hexdigest()[:8]
    return f"s{idx}_{h}"


def _credibility(source_type: str, weight: float) -> str:
    if weight >= 1.5:
        return "high"
    if weight <= 0.5:
        return "low"
    return "medium"


# ---------------------------------------------------------------------------
# 纯解析函数（可离线单测）
# ---------------------------------------------------------------------------

def signals_from_rss_items(
    items: list[Any],
    *,
    source_id: int | None,
    source_name: str,
    source_type: str,
    weight: float,
    fetched_at: datetime | None,
    start_idx: int = 0,
) -> list[Signal]:
    """把 daily.collect.parse_feed_xml 的 NewsItem 列表转成 Signal。

    NewsItem.summary 已去标签（≤400），这里再显式截到 300。
    """
    from ..daily.collect import strip_html

    out: list[Signal] = []
    for i, item in enumerate(items):
        title = (getattr(item, "title", "") or "").strip()
        link = (getattr(item, "link", "") or "").strip()
        if not title or not link:
            continue
        summary = strip_html(getattr(item, "summary", "") or "", limit=EXCERPT_LIMIT)
        published = getattr(item, "published", None)
        out.append(Signal(
            sid=_sid(link, start_idx + i),
            title=title[:256],
            url=link[:1024],
            excerpt=summary,
            source_id=source_id,
            source_name=source_name,
            source_type=source_type,
            weight=weight,
            published=published,
            fetched_at=fetched_at,
            credibility=_credibility(source_type, weight),
        ))
    return out


def _node_text(node: Any, selector: str | None) -> str:
    if selector:
        el = node.select_one(selector)
        return " ".join(el.get_text(" ", strip=True).split()) if el else ""
    return " ".join(node.get_text(" ", strip=True).split())


def _node_link(node: Any, selector: str | None, base_url: str) -> str:
    href = ""
    if selector:
        el = node.select_one(selector)
        if el is not None:
            href = el.get("href") or ""
    else:
        # 节点本身是 <a> 时取自身 href，否则取第一个 <a>
        if node.name == "a":
            href = node.get("href") or ""
        else:
            a = node.find("a")
            if a is not None:
                href = a.get("href") or ""
    href = (href or "").strip()
    if not href:
        return ""
    return urljoin(base_url, href) if base_url else href


def parse_html_signals(
    content: bytes | str,
    *,
    config: dict[str, Any],
    source_id: int | None,
    source_name: str,
    weight: float,
    fetched_at: datetime | None,
    start_idx: int = 0,
    request_url: str = "",
) -> list[Signal]:
    """按 config_json 选择器解析 HTML 列表页为信号。纯函数，便于单测。"""
    from ..daily.collect import parse_date

    raw = content.encode("utf-8") if isinstance(content, str) else content
    soup = BeautifulSoup(raw, "lxml")
    item_selector = str(config.get("item_selector") or "").strip()
    if not item_selector:
        raise InspirationError("html 来源缺少 item_selector 配置")
    base_url = str(config.get("base_url") or request_url or "").strip()

    out: list[Signal] = []
    nodes = soup.select(item_selector)
    for i, node in enumerate(nodes):
        title = _node_text(node, config.get("title_selector") or None)
        link = _node_link(node, config.get("link_selector") or None, base_url)
        if not title or not link:
            continue
        summary = _node_text(node, config.get("summary_selector") or None)
        if not summary:
            summary = _fallback_excerpt(node, title)
        excerpt = _truncate(summary)
        published = parse_date(_node_text(node, config.get("date_selector") or None))
        out.append(Signal(
            sid=_sid(link, start_idx + i),
            title=title[:256],
            url=link[:1024],
            excerpt=excerpt,
            source_id=source_id,
            source_name=source_name,
            source_type="html",
            weight=weight,
            published=published,
            fetched_at=fetched_at,
            credibility=_credibility("html", weight),
        ))
    return out


def _fallback_excerpt(node: Any, title: str) -> str:
    """摘录选择器未配置/未命中时的回退：条目根文本去掉标题部分。"""
    text = " ".join(node.get_text(" ", strip=True).split())
    if title and title in text:
        text = text.replace(title, "", 1).strip()
    return _truncate(text)


def signals_from_tavily(
    payload: dict[str, Any],
    *,
    source_id: int | None,
    source_name: str,
    weight: float,
    fetched_at: datetime | None,
    start_idx: int = 0,
) -> list[Signal]:
    """把 Tavily 搜索结果 JSON 转成信号。纯函数，便于单测。"""
    out: list[Signal] = []
    results = payload.get("results") or []
    if not isinstance(results, list):
        return out
    for i, r in enumerate(results):
        if not isinstance(r, dict):
            continue
        title = str(r.get("title") or "").strip()
        url = str(r.get("url") or "").strip()
        if not title or not url:
            continue
        excerpt = _truncate(str(r.get("content") or ""))
        published = None
        pd = r.get("published_date")
        if pd:
            try:
                published = datetime.fromisoformat(str(pd).replace("Z", "+00:00"))
            except ValueError:
                published = None
        out.append(Signal(
            sid=_sid(url, start_idx + i),
            title=title[:256],
            url=url[:1024],
            excerpt=excerpt,
            source_id=source_id,
            source_name=source_name,
            source_type="api",
            weight=weight,
            published=published,
            fetched_at=fetched_at,
            credibility=_credibility("api", weight),
        ))
    return out


def signals_from_bocha(
    payload: dict[str, Any],
    *,
    source_id: int | None,
    source_name: str,
    weight: float,
    fetched_at: datetime | None,
    start_idx: int = 0,
) -> list[Signal]:
    """把 Bocha 搜索结果 JSON 转成信号。纯函数，便于单测。"""
    out: list[Signal] = []
    pages = ((payload.get("data") or {}).get("webPages") or {}).get("value") or []
    if not isinstance(pages, list):
        return out
    for i, r in enumerate(pages):
        if not isinstance(r, dict):
            continue
        title = str(r.get("name") or "").strip()
        url = str(r.get("url") or "").strip()
        if not title or not url:
            continue
        excerpt = _truncate(str(r.get("snippet") or r.get("summary") or ""))
        out.append(Signal(
            sid=_sid(url, start_idx + i),
            title=title[:256],
            url=url[:1024],
            excerpt=excerpt,
            source_id=source_id,
            source_name=source_name,
            source_type="api",
            weight=weight,
            published=None,
            fetched_at=fetched_at,
            credibility=_credibility("api", weight),
        ))
    return out


# ---------------------------------------------------------------------------
# 异步采集
# ---------------------------------------------------------------------------

async def _safe_get(
    client: httpx.AsyncClient,
    url: str,
    *,
    headers: dict[str, str] | None,
    timeout: float,
    max_redirects: int = MAX_REDIRECTS,
) -> httpx.Response:
    """手动跟随重定向，每一跳（含重定向目标）都重新做 SSRF 校验。"""
    current = url
    for _hop in range(max_redirects + 1):
        # 域名解析是阻塞调用，放到线程池，避免卡住事件循环
        await asyncio.to_thread(validate_http_url, current)
        resp = await client.get(
            current, headers=headers, timeout=timeout, follow_redirects=False,
        )
        if resp.status_code in (301, 302, 303, 307, 308):
            loc = resp.headers.get("location")
            if not loc:
                return resp
            current = urljoin(current, loc)
            continue
        return resp
    raise InspirationError("重定向次数过多，已中止抓取")


def _enforce_size(resp: httpx.Response) -> bytes:
    content = resp.content
    if len(content) > MAX_RESPONSE_BYTES:
        raise InspirationError(f"响应体超过 2MB（{len(content)} 字节），已拒绝")
    return content


async def _fetch_rss(
    client: httpx.AsyncClient, source: dict[str, Any], *, timeout: float,
) -> tuple[list[Signal], None]:
    from ..daily.collect import parse_feed_xml

    url = str(source.get("url") or "")
    headers = _source_headers(source)
    resp = await _safe_get(client, url, headers=headers, timeout=timeout)
    if resp.status_code >= 400:
        raise InspirationError(f"HTTP {resp.status_code}")
    items = parse_feed_xml(_enforce_size(resp), str(source.get("name") or url))
    return signals_from_rss_items(
        items,
        source_id=source.get("id"),
        source_name=str(source.get("name") or url),
        source_type="rss",
        weight=float(source.get("weight") or 1.0),
        fetched_at=datetime.now(UTC),
    ), None


async def _fetch_html(
    client: httpx.AsyncClient, source: dict[str, Any], *, timeout: float,
) -> tuple[list[Signal], None]:
    url = str(source.get("url") or "")
    headers = _source_headers(source)
    resp = await _safe_get(client, url, headers=headers, timeout=timeout)
    if resp.status_code >= 400:
        raise InspirationError(f"HTTP {resp.status_code}")
    config = _parse_config(source)
    signals = parse_html_signals(
        _enforce_size(resp),
        config=config,
        source_id=source.get("id"),
        source_name=str(source.get("name") or url),
        weight=float(source.get("weight") or 1.0),
        fetched_at=datetime.now(UTC),
        request_url=url,
    )
    return signals, None


async def _fetch_api(
    client: httpx.AsyncClient, source: dict[str, Any], *, timeout: float,
) -> tuple[list[Signal], None]:
    provider = (settings.INSPIRATION_SEARCH_PROVIDER or "none").strip().lower()
    api_key = (settings.INSPIRATION_SEARCH_API_KEY or "").strip()
    if provider not in ("tavily", "bocha") or not api_key:
        # 未配置搜索 API：跳过该源（不算失败）
        return [], None
    config = _parse_config(source)
    query = str(config.get("query") or "").strip()
    if not query:
        # 回退：取默认查询词第一条
        default_queries = _default_search_queries()
        if not default_queries:
            return [], None
        query = default_queries[0]
    max_results = int(config.get("max_results") or 20)
    fetched_at = datetime.now(UTC)
    source_id = source.get("id")
    source_name = str(source.get("name") or query)
    weight = float(source.get("weight") or 1.0)

    if provider == "tavily":
        resp = await client.post(
            "https://api.tavily.com/search",
            json={"api_key": api_key, "query": query, "max_results": max_results},
            timeout=timeout,
        )
        if resp.status_code >= 400:
            raise InspirationError(f"Tavily HTTP {resp.status_code}")
        return signals_from_tavily(
            resp.json(), source_id=source_id, source_name=source_name,
            weight=weight, fetched_at=fetched_at,
        ), None

    # bocha
    resp = await client.post(
        "https://api.bochaai.com/v1/web-search",
        json={"query": query, "count": max_results, "summary": False},
        headers={"Authorization": f"Bearer {api_key}"},
        timeout=timeout,
    )
    if resp.status_code >= 400:
        raise InspirationError(f"Bocha HTTP {resp.status_code}")
    return signals_from_bocha(
        resp.json(), source_id=source_id, source_name=source_name,
        weight=weight, fetched_at=fetched_at,
    ), None


def _parse_config(source: dict[str, Any]) -> dict[str, Any]:
    try:
        cfg = json.loads(source.get("config_json") or "{}")
    except (TypeError, ValueError):
        cfg = {}
    return cfg if isinstance(cfg, dict) else {}


def _source_headers(source: dict[str, Any]) -> dict[str, str]:
    headers = {"User-Agent": USER_AGENT}
    try:
        extra = json.loads(source.get("headers_json") or "{}")
    except (TypeError, ValueError):
        extra = {}
    if isinstance(extra, dict):
        for k, v in extra.items():
            if isinstance(k, str) and isinstance(v, str):
                headers[k] = v
    return headers


def _default_search_queries() -> list[str]:
    try:
        q = json.loads(settings.INSPIRATION_SEARCH_QUERIES_JSON or "[]")
    except (TypeError, ValueError):
        return []
    return [str(x) for x in q] if isinstance(q, list) else []


async def collect_sources(
    sources: list[dict[str, Any]],
    *,
    window_hours: int | None = None,
    now: datetime | None = None,
    max_signals: int | None = None,
    statuses: dict[int, dict[str, Any]] | None = None,
) -> tuple[list[Signal], list[dict[str, Any]]]:
    """并发采集所有启用来源；逐源容错。返回 (signals, errors)。

    - 时间窗口过滤（无发布时间的条目保留）；单来源最多 50 条；全量上限截断；
    - `statuses`（可选）按 source_id 回填 {ok, error, count}，供调用方回写
      `inspiration_sources.last_status/last_error/last_fetch_at`；
    - signals 已按发布时间倒序。
    """
    window_hours = window_hours if window_hours is not None else int(settings.INSPIRATION_SIGNAL_WINDOW_HOURS)
    max_signals = max_signals if max_signals is not None else int(settings.INSPIRATION_MAX_SIGNALS)
    timeout = float(settings.INSPIRATION_FETCH_TIMEOUT_SECONDS)
    now = now or datetime.now(UTC)

    enabled = [s for s in sources if s.get("enabled") and s.get("url")]
    if not enabled:
        return [], [{"source": "-", "error": "没有启用的来源"}]

    async with httpx.AsyncClient(headers={"User-Agent": USER_AGENT}) as client:
        results = await asyncio.gather(
            *[_fetch_one(client, src, timeout=timeout) for src in enabled],
            return_exceptions=True,
        )

    signals: list[Signal] = []
    errors: list[dict[str, Any]] = []
    start_idx = 0
    for src, res in zip(enabled, results):
        name = str(src.get("name") or src.get("url"))
        source_id = src.get("id")
        if isinstance(res, BaseException):
            # 理论上到不了这里（_fetch_one 已逐源容错），保险起见仍不阻断
            res = ([], {"source": name, "error": f"{type(res).__name__}: {res}"})
        batch, err = res
        if err:
            errors.append(err)
            logger.warning("[inspiration] 来源失败 %s: %s", name, err.get("error"))
        if statuses is not None and source_id is not None:
            statuses[int(source_id)] = {
                "ok": err is None,
                "error": (err or {}).get("error") or "",
                "count": len(batch),
            }
        for s in batch:
            s.sid = _sid(s.url, start_idx)
            start_idx += 1
            signals.append(s)

    # 时间窗口过滤；无发布时间的条目保留（降权由打分 prompt 处理）
    cutoff = now - timedelta(hours=window_hours)
    kept: list[Signal] = []
    for s in signals:
        if s.published is not None:
            if s.published.tzinfo is None:
                s.published = s.published.replace(tzinfo=UTC)
            if s.published < cutoff:
                continue
            if s.published > now + timedelta(hours=2):
                s.published = now
        kept.append(s)

    # 单来源最多 50 条
    per_source: dict[str, int] = {}
    capped: list[Signal] = []
    for s in kept:
        key = str(s.source_id)
        if per_source.get(key, 0) >= 50:
            continue
        per_source[key] = per_source.get(key, 0) + 1
        capped.append(s)

    capped.sort(
        key=lambda s: (s.published.timestamp() if s.published else 0.0, s.title),
        reverse=True,
    )
    return capped[:max_signals], errors


async def _fetch_one(
    client: httpx.AsyncClient, source: dict[str, Any], *, timeout: float,
) -> tuple[list[Signal], dict[str, Any] | None]:
    """按来源类型分派；异常统一转 error，不阻断整次运行。"""
    source_type = str(source.get("source_type") or "rss").strip().lower()
    name = str(source.get("name") or source.get("url"))
    try:
        if source_type == "rss":
            return await _fetch_rss(client, source, timeout=timeout)
        if source_type == "html":
            return await _fetch_html(client, source, timeout=timeout)
        if source_type == "api":
            return await _fetch_api(client, source, timeout=timeout)
        return [], {"source": name, "error": f"未知来源类型 {source_type}"}
    except Exception as e:  # noqa: BLE001 - 单源失败不阻断整次运行
        return [], {"source": name, "error": f"{type(e).__name__}: {e}"}
