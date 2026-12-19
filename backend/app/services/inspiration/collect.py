"""采集：RSS / HTML / API → `Signal`。

复用 `services/daily/collect.py` 的 `parse_feed_xml` / `clean_title` / `strip_html`
（RSS 摘要显式传 limit=300）；HTML 用 httpx + BeautifulSoup 按 config_json 选择器解析；
API 按「激活 LLM 厂商」（magpie 网关）调用 OpenAI Responses 格式的 web_search。

安全（SSRF，见 PS §5.5）：仅 http/https、拒绝私有/回环/链路本地 IP、
重定向后重新校验、响应体 ≤2MB、超时 20s、只取文本不执行脚本。
"""
from __future__ import annotations

import asyncio
import hashlib
import time
import ipaddress
import json
import logging
import re
import socket
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

from ...core.config import get_active, list_providers, settings
from .backoff import classify_status, parse_retry_after
from .profile import QIDIAN_CATEGORY_TO_GENRE, finalize_signal
from .searxng import QUERY_CONCURRENCY as SEARX_QUERY_CONCURRENCY
from .searxng import SearchHit, provider_name, searx_search, url_key

#: 起点分类名集合（用于从「作者 · 分类 · 字数」副标题里区分分类与作者）
NOVEL_CATEGORIES = tuple(QIDIAN_CATEGORY_TO_GENRE)
from .types import Signal, InspirationError

logger = logging.getLogger(__name__)

USER_AGENT = (
    "Mozilla/5.0 (compatible; audio-book-inspiration/1.0; "
    "+https://audio-book.ls-lh.cn/bot)"
)

EXCERPT_LIMIT = 300
MAX_RESPONSE_BYTES = 2 * 1024 * 1024  # 2MB
MAX_REDIRECTS = 5

# api 来源（magpie web_search）的 URL 标题/摘要补抓参数
ENRICH_TIMEOUT_SECONDS = 10.0   # 单 URL 抓取超时（只取 <title> + meta description）
ENRICH_CONCURRENCY = 5          # 并发抓取上限
ENRICH_TOTAL_BUDGET_SECONDS = 60.0  # 单次 api 来源补抓阶段的总时间预算

_WS_RE = re.compile(r"\s+")
_UTM_RE = re.compile(r"utm_\w+=[^&]*&?", re.IGNORECASE)
#: magpie web_search 结果自带的引用序号 fragment（`...#1` / `...#12`）
_CITATION_FRAGMENT_RE = re.compile(r"#\d+$")

#: api 源（magpie web_search）默认超时：实测单次 46–53s，20s 必 ReadTimeout
DEFAULT_API_FETCH_TIMEOUT_SECONDS = 120


def _clean_citation_url(url: str) -> str:
    """去掉 web_search 结果的引用序号 fragment（保留 `#section` 这类真实锚点）。"""
    return _CITATION_FRAGMENT_RE.sub("", (url or "").strip())


def source_fetch_timeout(
    source: dict[str, Any], *,
    base_timeout: float | None = None, api_timeout: float | None = None,
) -> float:
    """按来源类型取抓取超时：api 走独立超时，html/rss 走基础超时（W137）。

    api 源走 magpie web_search，实测单次 46–53s，与榜单来源共用 20s 会让它每次必
    ReadTimeout；榜单来源通常几秒返回，放宽它们只会让卡死的站点拖慢整轮采集。
    返回 `max(api, base)`，防止把 api 超时配得比基础超时还小。
    """
    if base_timeout is None:
        base_timeout = float(settings.INSPIRATION_FETCH_TIMEOUT_SECONDS)
    if api_timeout is None:
        api_timeout = float(
            getattr(settings, "INSPIRATION_API_FETCH_TIMEOUT_SECONDS",
                    DEFAULT_API_FETCH_TIMEOUT_SECONDS)
            or DEFAULT_API_FETCH_TIMEOUT_SECONDS
        )
    source_type = str(source.get("source_type") or "rss").strip().lower()
    if source_type == "api":
        return max(float(api_timeout), float(base_timeout))
    return float(base_timeout)


class SourceFetchError(InspirationError):
    """带结构化失败类型的抓取错误，供「来源退避」分类。

    - `kind`：http_429 / http_403 / http_5xx / http_4xx / timeout / network / other；
    - `status`：HTTP 状态码（非 HTTP 失败为 None）；
    - `retry_after`：429 时 `Retry-After` 解析出的秒数（优先用于设置等待）。
    """

    def __init__(
        self, message: str, *, kind: str = "other",
        status: int | None = None, retry_after: int | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.status = status
        self.retry_after = retry_after


def _http_failure(resp: httpx.Response, *, label: str = "HTTP") -> SourceFetchError:
    """HTTP >=400 → 结构化失败；429 同时取出 Retry-After 秒数。"""
    status = int(resp.status_code)
    retry_after = None
    if status == 429:
        try:
            retry_after = parse_retry_after(resp.headers.get("retry-after"))
        except Exception:  # noqa: BLE001 - 头异常不影响失败分类
            retry_after = None
    return SourceFetchError(
        f"{label} {status}", kind=classify_status(status), status=status,
        retry_after=retry_after,
    )


def _exception_kind(e: BaseException) -> str:
    """异常 → 失败类型标签（已知 kind 优先，其次按 httpx 异常分类）。"""
    kind = getattr(e, "kind", None)
    if isinstance(kind, str) and kind:
        return kind
    if isinstance(e, httpx.TimeoutException):
        return "timeout"
    if isinstance(e, httpx.TransportError):
        return "network"
    return "other"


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


def decode_html_bytes(content: bytes, encoding: str | None = None) -> str:
    """按响应实际编码解码 HTML bytes。

    优先级：调用方给的 charset（Content-Type 头）→ meta charset →
    bs4 UnicodeDammit 探测 → utf-8 替换解码。
    """
    tried: set[str] = set()

    def _try(name: str | None) -> str | None:
        if not name:
            return None
        name = name.lower()
        if name in tried:
            return None
        tried.add(name)
        try:
            return content.decode(name, errors="replace")
        except (LookupError, UnicodeDecodeError):
            return None

    if result := _try(encoding):
        return result
    # 常见别名归并：网页 meta 常写 gbk/gb2312/gb18030，按 gb18030 解码最宽
    head = content[:2048]
    meta = re.search(
        rb'<meta[^>]+charset\s*=\s*["\']?\s*([A-Za-z0-9_\-]+)',
        head, re.IGNORECASE,
    )
    meta_charset = meta.group(1).decode("ascii", errors="ignore") if meta else None
    if meta_charset and meta_charset.lower() in ("gbk", "gb2312"):
        meta_charset = "gb18030"
    if result := _try(meta_charset):
        return result
    from bs4 import UnicodeDammit

    d = UnicodeDammit(content)
    if d.unicode_markup:
        return d.unicode_markup
    return content.decode("utf-8", errors="replace")


def _charset_from_headers(resp: httpx.Response) -> str | None:
    ctype = resp.headers.get("content-type", "")
    m = re.search(r"charset\s*=\s*['\"]?([A-Za-z0-9_\-]+)", ctype, re.IGNORECASE)
    return m.group(1) if m else None



# ---------------------------------------------------------------------------
# W248 A1：榜单元数据解析（真实字段 + 规则派生）
# ---------------------------------------------------------------------------

_QIDIAN_RANK_SEL = 'div[class*="_ranking_"]'
_QIDIAN_VOTES_SEL = 'div[class*="_bookTitleR_"]'
_QIDIAN_SUBTITLE_SEL = 'p[class*="_subTitle_"]'
_RANK_TEXT_RE = re.compile(r"第\s*(\d+)\s*名|(\d+)\s*(?:名|位)")
_HEAT_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*(万|亿)?\s*(?:热度|播放量|播放|人气)")
_METRIC_TEXT_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*(万|亿)?\s*(?:月票|票|字|热度|播放)?")


def _qidian_meta(node: Any, index: int, list_size: int) -> dict[str, Any]:
    meta: dict[str, Any] = {}
    rank_text = _node_text(node, _QIDIAN_RANK_SEL)
    m = _RANK_TEXT_RE.search(rank_text) if rank_text else None
    meta["rank_pos"] = int(next(g for g in m.groups() if g)) if m else index + 1
    meta["list_size"] = list_size
    votes_text = _node_text(node, _QIDIAN_VOTES_SEL)
    if votes_text:
        digits = re.search(r"([0-9]+(?:\.[0-9]+)?\s*(?:万|亿)?)", votes_text)
        if digits:
            meta["votes"] = _parse_cn_metric(digits.group(1))
    subtitle = _node_text(node, _QIDIAN_SUBTITLE_SEL)
    if subtitle:
        parts = [p.strip() for p in re.split(r"[·/|]", subtitle) if p.strip()]
        for part in parts:
            if "字" in part:
                meta["word_count"] = _parse_cn_metric(part)
            elif meta.get("category_path") is None and part in NOVEL_CATEGORIES:
                meta["category_path"] = part
            elif not meta.get("author") and part not in NOVEL_CATEGORIES:
                meta["author"] = part
    return meta


def _parse_cn_metric(raw: str) -> int | None:
    from .profile import _parse_metric  # 单一实现，避免两套「万/亿」解析漂移
    return _parse_metric(raw)


def _generic_rank_meta(node: Any, config: dict[str, Any], index: int, list_size: int) -> dict[str, Any]:
    meta: dict[str, Any] = {"list_size": list_size}
    rank_text = _node_text(node, config.get("rank_selector") or None)
    m = _RANK_TEXT_RE.search(rank_text) if rank_text else None
    meta["rank_pos"] = int(next(g for g in m.groups() if g)) if m else index + 1
    heat_text = _node_text(node, config.get("heat_selector") or None)
    if heat_text:
        hm = _HEAT_RE.search(heat_text)
        if hm:
            meta["heat"] = _parse_cn_metric(hm.group(1) + (hm.group(2) or ""))
    category = _node_text(node, config.get("category_selector") or None)
    if category:
        meta["category_path"] = category[:40]
    return meta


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
    encoding: str | None = None,
) -> list[Signal]:
    """按 config_json 选择器解析 HTML 列表页为信号。纯函数，便于单测。

    - 选择器是 CSS 选择器，支持「class 包含」写法如 `[class*="_title_"]`
      （soupsieve），适配 CSS Module 哈希后缀会变的场景；
    - bytes 入参时按 encoding / UnicodeDammit 解码（支持 GBK/GB18030 页面）。
    """
    from ..daily.collect import parse_date

    text = content if isinstance(content, str) else decode_html_bytes(content, encoding=encoding)
    soup = BeautifulSoup(text, "lxml")
    item_selector = str(config.get("item_selector") or "").strip()
    if not item_selector:
        raise InspirationError("html 来源缺少 item_selector 配置")
    base_url = str(config.get("base_url") or request_url or "").strip()
    host = (urlparse(request_url or base_url).hostname or "").lower()
    label = f"{source_name} {base_url}".lower()
    is_qidian = "qidian.com" in host or "qidian" in label or "起点" in source_name
    is_zongyimi = "zongyimi" in host or "zongyimi" in label
    platform = "qidian" if is_qidian else ("zongyimi" if is_zongyimi else (host or "web"))
    audience_channel = (
        "male_qidian" if is_qidian else ("short_drama" if is_zongyimi else "html_rank")
    )
    rank_channel = "newbook" if "newbook" in (request_url or "") else ""

    out: list[Signal] = []
    nodes = soup.select(item_selector)
    list_size = len(nodes)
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
        meta = (
            _qidian_meta(node, i, list_size)
            if is_qidian
            else _generic_rank_meta(node, config, i, list_size)
        )
        sig = Signal(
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
            meta_json=meta,
        )
        out.append(finalize_signal(
            sig,
            platform=platform,
            source_kind="rank",
            audience_channel=audience_channel,
            rank_channel=rank_channel,
        ))
    return out


def _fallback_excerpt(node: Any, title: str) -> str:
    """摘录选择器未配置/未命中时的回退：条目根文本去掉标题部分。"""
    text = " ".join(node.get_text(" ", strip=True).split())
    if title and title in text:
        text = text.replace(title, "", 1).strip()
    return _truncate(text)


#: 网关正文里出现这些词 → 判为上游配额/限流（诊断用，不当权威结论）
_QUOTA_HINTS = (
    "allowance", "quota", "out of its", "rate limit", "rate_limit",
    "额度", "配额", "限流",
    # 网关把上游计费问题转述成中文时的常见措辞（W139 实测：服务端计费问题 / 后端余额不足）
    "余额", "计费", "欠费",
)


def _web_search_calls(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """output 里所有 web_search_call 项（网关真正执行了搜索才会有）。"""
    output = payload.get("output")
    if not isinstance(output, list):
        return []
    return [
        item for item in output
        if isinstance(item, dict) and item.get("type") == "web_search_call"
    ]


def count_web_search_calls(payload: dict[str, Any]) -> int:
    """本次响应实际执行了几次 web_search（0 = 模型没调工具/网关没执行）。"""
    return len(_web_search_calls(payload))


def assistant_text_excerpt(payload: dict[str, Any], limit: int = 160) -> str:
    """取助手正文的短摘要，仅作失败诊断（网关会把搜索失败原因写在正文里）。"""
    parts: list[str] = []
    output = payload.get("output")
    for item in output if isinstance(output, list) else []:
        if not isinstance(item, dict) or item.get("type") != "message":
            continue
        for c in (item.get("content") or []):
            if isinstance(c, dict):
                parts.append(str(c.get("text") or ""))
    text = _WS_RE.sub(" ", " ".join(parts)).strip()
    return text[:limit]


def extract_search_urls(payload: dict[str, Any]) -> list[str]:
    """从 magpie /responses 的 output 数组里抽出 web_search 命中 URL。

    实测结构（2026-12-06，magpie 网关）：
      output[] 里 type=="web_search_call" 的项，其 action.sources 是
      [{"type": "url", "url": "https://..."}] —— 只有 URL，没有 title/snippet。
    因此这里只返回 URL 清单，标题/摘要由 _enrich_urls 二次抓取补齐。
    """
    out: list[str] = []
    seen: set[str] = set()
    for item in _web_search_calls(payload):
        action = item.get("action")
        if not isinstance(action, dict):
            continue
        sources = action.get("sources")
        if not isinstance(sources, list):
            continue
        for s in sources:
            if not isinstance(s, dict):
                continue
            url = _clean_citation_url(str(s.get("url") or ""))
            if url and url not in seen:
                seen.add(url)
                out.append(url)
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


async def fetch_title_and_description(
    client: httpx.AsyncClient, url: str, *, timeout: float = ENRICH_TIMEOUT_SECONDS,
) -> tuple[str, str]:
    """只抓 <title> 与 meta description（复用 _safe_get 的 SSRF 防护 + 2MB 上限）。

    返回 (title, description)：title 截 256 字，description 截 300 字；
    失败抛异常，由调用方回退。只取文本，不执行脚本，不存正文。
    """
    resp = await _safe_get(client, url, headers={"User-Agent": USER_AGENT}, timeout=timeout)
    if resp.status_code >= 400:
        raise _http_failure(resp)
    soup = BeautifulSoup(_enforce_size(resp), "lxml")
    title = ""
    if soup.title is not None:
        title = " ".join(soup.title.get_text(" ", strip=True).split())
    desc = ""
    for meta in soup.find_all("meta"):
        if str((meta.get("name") or "")).lower() == "description":
            desc = str(meta.get("content") or "").strip()
            if desc:
                break
    return _truncate(title, 256), _truncate(desc, EXCERPT_LIMIT)


async def _fetch_rss(
    client: httpx.AsyncClient, source: dict[str, Any], *, timeout: float,
) -> tuple[list[Signal], None]:
    from ..daily.collect import parse_feed_xml

    url = str(source.get("url") or "")
    headers = _source_headers(source)
    resp = await _safe_get(client, url, headers=headers, timeout=timeout)
    if resp.status_code >= 400:
        raise _http_failure(resp)
    items = parse_feed_xml(_enforce_size(resp), str(source.get("name") or url))
    signals = signals_from_rss_items(
        items,
        source_id=source.get("id"),
        source_name=str(source.get("name") or url),
        source_type="rss",
        weight=float(source.get("weight") or 1.0),
        fetched_at=datetime.now(UTC),
    )
    host = (urlparse(url).hostname or "").lower() or "rss"
    for sig in signals:
        finalize_signal(
            sig, platform=host, source_kind="feed", audience_channel="rss",
        )
    return signals, None


async def _resolve_entry_url(
    client: httpx.AsyncClient, source: dict[str, Any], config: dict[str, Any], *, timeout: float,
) -> str:
    """两步榜单来源：先抓入口页，取最新一期榜单链接。

    config_json 可选字段：
    - entry_url：入口页（历史榜单列表页，不带日期）；
    - entry_selector：入口页里指向榜单页的 a 选择器（取第一个 href）。
    未配置则直接返回 source.url；抓取/解析失败回退 source.url，不阻塞整次运行。
    """
    entry_url = str(config.get("entry_url") or "").strip()
    entry_selector = str(config.get("entry_selector") or "").strip()
    if not entry_url or not entry_selector:
        return str(source.get("url") or "")
    try:
        resp = await _safe_get(
            client, entry_url, headers=_source_headers(source), timeout=timeout,
        )
        if resp.status_code >= 400:
            logger.warning("[inspiration] 榜单入口页 HTTP %s，回退默认 URL", resp.status_code)
            return str(source.get("url") or "")
        soup = BeautifulSoup(
            decode_html_bytes(_enforce_size(resp), _charset_from_headers(resp)), "lxml",
        )
        a = soup.select_one(entry_selector)
        href = (a.get("href") or "").strip() if a is not None else ""
        if href:
            base = str(config.get("base_url") or entry_url)
            resolved = urljoin(base, href)
            logger.info("[inspiration] 榜单入口解析到最新一期：%s", resolved)
            return resolved
        logger.warning("[inspiration] 榜单入口页未命中 entry_selector=%r，回退默认 URL", entry_selector)
    except Exception as e:  # noqa: BLE001 - 入口失败回退，不阻塞
        logger.warning("[inspiration] 榜单入口解析失败（%s），回退默认 URL", type(e).__name__)
    return str(source.get("url") or "")


#: 起点轮转：月票总榜 / 新书榜 / 分类月票榜，按日期确定性轮换
QIDIAN_ROTATION_KINDS = ("yuepiao", "newbook", "category")
QIDIAN_CATEGORY_IDS = ("21", "22", "4", "1", "2", "9", "10", "15")


def rotated_rank_url(
    url: str, *, day: date | None, config: dict[str, Any] | None = None,
) -> str:
    """按 hash(date) 轮转榜单 URL（当前只实现起点；其它平台原样返回）。

    - 第 3 天轮一次：`/rank/yuepiao/catid{id}/{yyyymm}/`（分类月票榜）；
    - 新书榜：`/rank/newbook/`；
    - 其余：`/rank/yuepiao/`（总榜）。
    可通过 config_json 的 `"rotate": false` 关闭（手测/回归用）。
    """
    cfg = config or {}
    if day is None or cfg.get("rotate") is False:
        return url
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if "qidian" not in host:
        return url
    kind = QIDIAN_ROTATION_KINDS[day.toordinal() % len(QIDIAN_ROTATION_KINDS)]
    if kind == "newbook":
        return "https://m.qidian.com/rank/newbook/"
    if kind == "category":
        catid = QIDIAN_CATEGORY_IDS[
            (day.toordinal() // len(QIDIAN_ROTATION_KINDS)) % len(QIDIAN_CATEGORY_IDS)
        ]
        return f"https://m.qidian.com/rank/yuepiao/catid{catid}/{day.strftime('%Y%m')}/"
    return "https://m.qidian.com/rank/yuepiao/"


async def _fetch_html(
    client: httpx.AsyncClient, source: dict[str, Any], *, timeout: float,
    day: date | None = None,
) -> tuple[list[Signal], None]:
    config = _parse_config(source)
    url = await _resolve_entry_url(client, source, config, timeout=timeout)
    url = rotated_rank_url(url, day=day, config=config)
    headers = _source_headers(source)
    resp = await _safe_get(client, url, headers=headers, timeout=timeout)
    if resp.status_code >= 400:
        raise _http_failure(resp)
    signals = parse_html_signals(
        _enforce_size(resp),
        config=config,
        source_id=source.get("id"),
        source_name=str(source.get("name") or url),
        weight=float(source.get("weight") or 1.0),
        fetched_at=datetime.now(UTC),
        request_url=url,
        encoding=_charset_from_headers(resp),
    )
    return signals, None


def _resolve_search_llm() -> dict[str, str] | None:
    """解析「激活 LLM 厂商」的 base_url/api_key/model（fallback：base_url 含 magpie 的厂商）。

    返回 {"base_url", "api_key", "model"}；拿不到则返回 None（api 来源跳过，不抛错）。
    注意：不要照搬对话参数（thinking 等），搜索请求用最小参数。
    """
    pid, mid, prov = get_active("llm")
    if prov and (prov.get("api_key") or "").strip() and (prov.get("base_url") or "").strip():
        model = mid or _first_llm_model(prov)
        if model:
            return {
                "base_url": str(prov["base_url"]).rstrip("/"),
                "api_key": str(prov["api_key"]).strip(),
                "model": str(model),
            }
    # fallback：找 base_url 含 magpie 且带 key 的厂商
    for p in list_providers():
        base = str(p.get("base_url") or "")
        if "magpie" not in base.lower():
            continue
        key = (p.get("api_key") or "").strip()
        if not key:
            continue
        model = _first_llm_model(p)
        if model:
            return {
                "base_url": base.rstrip("/"),
                "api_key": key,
                "model": str(model),
            }
    return None


def _first_llm_model(provider: dict[str, Any]) -> str | None:
    for m in (provider.get("models") or []):
        if isinstance(m, dict) and m.get("kind") == "llm" and m.get("id"):
            return str(m["id"])
    return None


async def _enrich_urls(
    client: httpx.AsyncClient, urls: list[str],
) -> list[tuple[str, str, str]]:
    """并发补抓标题/摘要：semaphore(5) + 单条 10s 超时 + 全程 60s 预算。

    返回与 urls 等长的 [(url, title, description)]；抓取失败/超时/超预算
    的条目回退 ("", "")，绝不阻塞整次运行。
    """
    sem = asyncio.Semaphore(ENRICH_CONCURRENCY)
    deadline = time.monotonic() + ENRICH_TOTAL_BUDGET_SECONDS
    results = await asyncio.gather(
        *[_enrich_one(client, sem, url, deadline) for url in urls],
        return_exceptions=True,
    )
    out: list[tuple[str, str, str]] = []
    for url, res in zip(urls, results):
        if isinstance(res, BaseException):
            out.append((url, "", ""))
        else:
            out.append(res)
    return out


async def _enrich_one(
    client: httpx.AsyncClient, sem: asyncio.Semaphore, url: str, deadline: float,
) -> tuple[str, str, str]:
    if time.monotonic() > deadline:
        return (url, "", "")
    try:
        async with sem:
            if time.monotonic() > deadline:
                return (url, "", "")
            title, desc = await fetch_title_and_description(
                client, url, timeout=ENRICH_TIMEOUT_SECONDS,
            )
    except Exception as e:  # noqa: BLE001 - 单 URL 失败回退，不阻塞
        logger.debug("[inspiration] 链接标题补抓失败 %s: %s", url[:80], type(e).__name__)
        return (url, "", "")
    return (url, title, desc)


async def _call_web_search(
    client: httpx.AsyncClient, search: dict[str, str], query: str, *, timeout: float,
    instructions: str | None = None,
    force_search: bool = False,
) -> dict[str, Any]:
    """单次 magpie /responses 调用（OpenAI Responses 格式 web_search）。

    目标固定为 magpie 网关，不做 SSRF 校验；key 只用于 Authorization，不落日志。
    最小参数：model/input/tools/max_output_tokens，不照搬对话参数（thinking 等）。

    W289：网关没有独立搜索接口，搜索仍由模型发起。`instructions` 用强指令把
    「先调 web_search 再作答」写进系统提示，`force_search` 追加
    `tool_choice="required"`。两者都为可选、默认关闭，灵感采源保持原有行为。
    """
    body: dict[str, Any] = {
        "model": search["model"],
        "input": query,
        "tools": [{"type": "web_search"}],
        "max_output_tokens": 1200,
    }
    if instructions:
        body["instructions"] = instructions
    if force_search:
        body["tool_choice"] = "required"
    try:
        resp = await client.post(
            f"{search['base_url']}/responses",
            json=body,
            headers={"Authorization": f"Bearer {search['api_key']}"},
            timeout=timeout,
        )
    except Exception as e:  # noqa: BLE001
        raise SourceFetchError(
            f"magpie web_search 请求失败: {type(e).__name__}", kind=_exception_kind(e),
        ) from e
    if resp.status_code >= 400:
        raise _http_failure(resp, label="magpie web_search HTTP")
    return resp.json()


async def _magpie_search_urls(
    client: httpx.AsyncClient, search: dict[str, Any], planned: list[str], *,
    timeout: float,
) -> tuple[list[str], dict[str, str]]:
    """magpie web_search 旧路（`INSPIRATION_SEARCH_PROVIDER=magpie` 才走）。

    逐词搜索、单个词失败记日志跳过；返回合并后的 URL 与命中查询词。
    全部落空时按 W137/W139 的**旧口径**抛失败（`no_tool_call` / `provider_quota` /
    `no_sources` 只在这条通道出现）。
    """
    urls: list[str] = []
    url_query: dict[str, str] = {}
    seen: set[str] = set()
    failures: list[InspirationError] = []
    calls = 0
    gateway_hint = ""
    for q in planned:
        try:
            payload = await _call_web_search(client, search, q, timeout=timeout)
        except InspirationError as e:
            failures.append(e)
            logger.warning("[inspiration] magpie 搜索失败（词 %r）：%s", q[:40], e)
            continue
        calls += count_web_search_calls(payload)
        if not gateway_hint:
            gateway_hint = assistant_text_excerpt(payload)
        for u in extract_search_urls(payload):
            if u not in seen:
                seen.add(u)
                urls.append(u)
                url_query[u] = q
    if urls:
        return urls, url_query
    if failures:
        first = failures[0]
        # 保留失败类型（timeout/rate_limit…）与 Retry-After：包成普通
        # InspirationError 会丢掉它们，退避只能记成 "other"（W137）
        raise SourceFetchError(
            f"magpie web_search 全部查询失败: {first}",
            kind=getattr(first, "kind", "") or _exception_kind(first),
            status=getattr(first, "status", None),
            retry_after=getattr(first, "retry_after", None),
        )
    # 网关返回 200 但没有可用来源：绝不把「模型正文」或空响应当成功（W139）。
    # 结构上分两种：一次 web_search_call 都没有 = 工具没执行；有调用但 sources 空 = 没来源。
    low = gateway_hint.lower()
    if calls <= 0:
        quota = any(h.lower() in low for h in _QUOTA_HINTS)
        kind = "provider_quota" if quota else "no_tool_call"
        msg = (
            "magpie 未执行 web_search（网关 HTTP 200 但无 web_search_call，"
            "模型正文不能当检索结果）"
        )
    else:
        kind = "no_sources"
        msg = f"magpie web_search 执行 {calls} 次但没有返回任何来源"
    if gateway_hint:
        msg += f"；网关侧提示：{gateway_hint}"
    raise SourceFetchError(msg, kind=kind)


async def _searx_rows(
    client: httpx.AsyncClient, planned: list[str], *, max_results: int,
    timeout: float | None = None,
) -> list[tuple[str, str, str, str]]:
    """SearXNG 通道：逐词并发检索 → 轮转合并去重 → `(url, title, excerpt, query)`。

    - 直接用 SearXNG 返回的 `title` / `content`，**不再逐 URL 补抓**（省掉 46–53s 慢尾巴）；
    - 轮转合并（而不是按词顺序堆叠后截断），避免第一个词把 `max_results` 吃光；
    - 单查询失败只记日志继续；全部落空时抛 `SourceFetchError`：有失败取**首个**失败
      的 kind/status/retry_after，没有失败但确实零结果 → `no_results`。
    """
    sem = asyncio.Semaphore(SEARX_QUERY_CONCURRENCY)
    failures: list[InspirationError] = []

    async def _one(q: str) -> list[SearchHit]:
        async with sem:
            try:
                return await searx_search(client, q, limit=max_results, timeout=timeout)
            except Exception as e:  # noqa: BLE001 —— 单查询失败不能中断其它查询
                if not isinstance(e, InspirationError):
                    # 非预期异常也记成来源级失败（kind 走 _exception_kind），不吞成空结果
                    e = SourceFetchError(
                        f"SearXNG 检索异常: {type(e).__name__}: {str(e)[:120]}",
                        kind=_exception_kind(e),
                    )
                failures.append(e)
                logger.warning("[inspiration] SearXNG 检索失败（词 %r）：%s", q[:40], e)
                return []

    per_query = await asyncio.gather(*(_one(q) for q in planned))
    rows: list[tuple[str, str, str, str]] = []
    seen: set[str] = set()
    for slot in range(max_results):
        for hits, q in zip(per_query, planned):
            if slot >= len(hits):
                continue
            hit = hits[slot]
            key = url_key(hit.url)
            if key in seen:
                continue
            seen.add(key)
            rows.append((hit.url, hit.title, _truncate(hit.snippet), q))
            if len(rows) >= max_results:
                return rows
    if rows:
        return rows
    if failures:
        first = failures[0]
        raise SourceFetchError(
            f"SearXNG 全部查询失败: {first}",
            kind=getattr(first, "kind", "") or _exception_kind(first),
            status=getattr(first, "status", None),
            retry_after=getattr(first, "retry_after", None),
        )
    raise SourceFetchError("SearXNG 全部查询无结果（上游还没收录这些词）", kind="no_results")


async def _fetch_api(
    client: httpx.AsyncClient, source: dict[str, Any], *, timeout: float,
    queries: list[str] | None = None,
) -> tuple[list[Signal], None]:
    provider = provider_name()
    search: dict[str, Any] | None = None
    if provider == "magpie":
        # 旧路依赖激活 LLM 的 magpie 凭据；searxng 通道不需要（也就不该因此跳过源）
        search = _resolve_search_llm()
        if search is None:
            # 未配置可用的 magpie LLM：跳过该源（不算失败）
            logger.info("[inspiration] api 来源跳过：未找到带 base_url/api_key 的激活 LLM（magpie）")
            return [], None
    config = _parse_config(source)
    query = str(config.get("query") or "").strip()
    # W248 C3：调用方传 query 矩阵优先；其次 config.query；最后跑全部默认词
    planned = [q.strip() for q in (queries or []) if q and q.strip()]
    if queries is not None and not planned:
        # W248 C3：调用方明确分配了空 query 列表 = 本轮矩阵未轮到该源，跳过不搜
        logger.info("[inspiration] api 来源 %s 本轮未分配 query，跳过", source.get("name"))
        return [], None
    if not planned:
        planned = [query] if query else _default_search_queries()
    if not planned:
        return [], None
    max_results = max(1, int(config.get("max_results") or 20))
    fetched_at = datetime.now(UTC)
    source_id = source.get("id")
    source_name = str(source.get("name") or query or "AI 全网选题搜索")
    weight = float(source.get("weight") or 1.0)

    if provider == "magpie":
        urls, url_query = await _magpie_search_urls(client, search, planned, timeout=timeout)
        urls = urls[:max_results]
        enriched = await _enrich_urls(client, urls)
        rows = [
            (url, title, excerpt, url_query.get(url, planned[0]))
            for url, title, excerpt in enriched
        ]
    else:
        # SearXNG 自带 title/content：不再补抓整页
        rows = await _searx_rows(client, planned, max_results=max_results)

    out: list[Signal] = []
    for i, (url, title, excerpt, hit_query) in enumerate(rows):
        sig = Signal(
            sid=_sid(url, i),
            title=(title or url)[:256],
            url=url[:1024],
            excerpt=excerpt,
            source_id=source_id,
            source_name=source_name,
            source_type="api",
            weight=weight,
            published=None,
            fetched_at=fetched_at,
            credibility=_credibility("api", weight),
            meta_json={"query": hit_query},
        )
        host = (urlparse(url).hostname or "").lower() or "web"
        out.append(finalize_signal(
            sig,
            platform=host,
            source_kind="search",
            audience_channel="web_search",
            query=hit_query,
        ))
    return out, None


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
    api_queries: dict[int, list[str]] | None = None,
    source_quotas: dict[int, int] | None = None,
    run_date: date | None = None,
) -> tuple[list[Signal], list[dict[str, Any]]]:
    """并发采集所有启用来源；逐源容错。返回 (signals, errors)。

    - 时间窗口过滤（无发布时间的条目保留）；
    - 单来源配额：`source_quotas[source_id]`（W248 C1），未传时保持旧上限 50；
    - `api_queries`：api 源按 query 矩阵搜索（W248 C3）；`run_date`：榜单轮转日期；
    - `statuses`（可选）按 source_id 回填 {ok, error, count}，供调用方回写
      `inspiration_sources.last_status/last_error/last_fetch_at`；
    - signals 已按发布时间倒序。
    """
    window_hours = window_hours if window_hours is not None else int(settings.INSPIRATION_SIGNAL_WINDOW_HOURS)
    max_signals = max_signals if max_signals is not None else int(settings.INSPIRATION_MAX_SIGNALS)
    base_timeout = float(settings.INSPIRATION_FETCH_TIMEOUT_SECONDS)
    now = now or datetime.now(UTC)

    enabled = [s for s in sources if s.get("enabled") and s.get("url")]
    if not enabled:
        return [], [{"source": "-", "error": "没有启用的来源"}]

    async with httpx.AsyncClient(headers={"User-Agent": USER_AGENT}) as client:
        results = await asyncio.gather(
            *[
                _fetch_one(
                    client, src,
                    timeout=source_fetch_timeout(
                        src, base_timeout=base_timeout,
                    ),
                    api_queries=(api_queries or {}).get(int(src.get("id") or 0)),
                    day=run_date,
                )
                for src in enabled
            ],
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
            res = ([], {
                "source": name, "error": f"{type(res).__name__}: {res}",
                "kind": _exception_kind(res), "retry_after": None,
            })
        batch, err = res
        if err:
            errors.append(err)
            logger.warning("[inspiration] 来源失败 %s: %s", name, err.get("error"))
        if statuses is not None and source_id is not None:
            # kind / retry_after 供「来源退避」分类（见 inspiration/backoff.py）
            statuses[int(source_id)] = {
                "ok": err is None,
                "error": (err or {}).get("error") or "",
                "count": len(batch),
                "kind": (err or {}).get("kind") or "",
                "retry_after": (err or {}).get("retry_after"),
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

    # 单来源配额（默认旧上限 50；W248 由调用方按 ceil(目标/启用源数) 传入）
    quotas = {int(k): int(v) for k, v in (source_quotas or {}).items()}
    default_quota = 50
    per_source: dict[str, int] = {}
    capped: list[Signal] = []
    for s in kept:
        key = str(s.source_id)
        quota = quotas.get(int(s.source_id or 0), default_quota)
        if per_source.get(key, 0) >= quota:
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
    api_queries: list[str] | None = None,
    day: date | None = None,
) -> tuple[list[Signal], dict[str, Any] | None]:
    """按来源类型分派；异常统一转 error，不阻断整次运行。"""
    source_type = str(source.get("source_type") or "rss").strip().lower()
    name = str(source.get("name") or source.get("url"))
    try:
        if source_type == "rss":
            return await _fetch_rss(client, source, timeout=timeout)
        if source_type == "html":
            return await _fetch_html(client, source, timeout=timeout, day=day)
        if source_type == "api":
            return await _fetch_api(client, source, timeout=timeout, queries=api_queries)
        return [], {
            "source": name, "error": f"未知来源类型 {source_type}",
            "kind": "config", "retry_after": None,
        }
    except Exception as e:  # noqa: BLE001 - 单源失败不阻断整次运行
        retry_after = getattr(e, "retry_after", None)
        return [], {
            "source": name,
            "error": f"{type(e).__name__}: {e}",
            "kind": _exception_kind(e),
            "status": getattr(e, "status", None),
            "retry_after": retry_after if isinstance(retry_after, int) else None,
        }
