"""W255：每日榜单历史快照（只存解析字段，不存整页 HTML）。

边界（重要）：
- 本模块只负责「抓榜单 → 解析 → 落 `inspiration_snapshots`」；
  不生成灵感、不调用 LLM、不 import 任何 prompt/distill/score/tagging 模块。
- 快照里的 title/summary/author 仅作库内溯源，**绝不进入生成提示词**；
  `to_llm_view()` 的白名单仍是唯一漏斗（测试断言本表不被 prompt 读取）。
- 不新写反爬：复用 `collect._safe_get` 的 SSRF 防护/2MB 上限与现有 UA；
  串行采集、源间至少 1.2s；403/429 不重试，直接记 failed，避免打源站。
- 历史不可回填：`--date` 只标记抓取批次与起点分类榜月份，不能把今天的页面
  变成昨天的快照。要从今天开始逐日累积。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any, Awaitable, Callable
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import httpx
from bs4 import BeautifulSoup
from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ...core.config import settings
from ...db.models import InspirationSnapshot, InspirationSnapshotRun
from .collect import (
    SourceFetchError,
    _enforce_size,
    _http_failure,
    _safe_get,
    decode_html_bytes,
)
from .profile import _parse_metric

PARSE_VERSION = "snap-v1"
DEFAULT_TIMEOUT = 20.0
MIN_SOURCE_INTERVAL = 1.2

# 与现有采集器一致的起点移动端 UA/选择器；不另写一套解析。
_QIDIAN_MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 "
    "Mobile/15E148 Safari/604.1"
)
_DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
)
_QIDIAN_CONFIG: dict[str, Any] = {
    "item_selector": "div.y-list__item",
    "title_selector": 'h2[class*="_title_"]',
    "link_selector": 'a[class*="_bookItem_"]',
    "summary_selector": 'p[class*="_bookDesc_"]',
    "base_url": "https://m.qidian.com",
}

#: 默认采集源（zongyimi 当前不可用，不进默认；magpie 是搜索生成结果，不是日榜）
QIDIAN_CATEGORY_IDS: tuple[str, ...] = ("21",)

_HONGGUO_URL = "https://hongguoduanju.com/rank/hot-ai-drama"
_BAIDU_URL = "https://top.baidu.com/board?tab=realtime"
_IQIYI_ANIME_URL = "https://www.iqiyi.com/ranks1/37/0"
_IQIYI_SHORT_URL = "https://www.iqiyi.com/ranks1/35/0"
_IQIYI_METRIC_KINDS = {
    "实时热度": "heat",
    "飙升幅度": "rise_pct",
    "最高热度": "peak_heat",
}
_IQIYI_AID_RE = re.compile(r"aid=([0-9]+)")
_IQIYI_YEAR_RE = re.compile(r"(?:19|20)\d{2}")
_IQIYI_NUMBER_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*(%)?")
_HEAT_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*(万|亿)?")
_RANK_HEAD_RE = re.compile(r"^\s*(\d+)\s+([^ ].*)$", re.S)
_TRACKING_PARAMS = {
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "gclid", "fbclid", "spm", "from", "source",
}


def local_today(now: datetime | None = None) -> date:
    """按 `settings.INSPIRATION_TIMEZONE` 返回本地日期（非法时区回退上海）。"""
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    try:
        tz = ZoneInfo(settings.INSPIRATION_TIMEZONE or "Asia/Shanghai")
    except (ZoneInfoNotFoundError, ValueError):
        tz = ZoneInfo("Asia/Shanghai")
    base = now or datetime.now(tz)
    if base.tzinfo is None:
        base = base.replace(tzinfo=UTC)
    return base.astimezone(tz).date()


def normalize_url(raw: str) -> str:
    """去 fragment / utm / 默认端口，host 小写，query 排序；保留业务参数。"""
    raw = (raw or "").strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
    except ValueError:
        return raw
    if parts.scheme not in ("http", "https"):
        return raw
    host = (parts.hostname or "").lower()
    if not host:
        return raw
    port = parts.port
    netloc = host if port in (None, 80, 443) else f"{host}:{port}"
    path = parts.path or "/"
    if path != "/":
        path = path.rstrip("/")
    query = [
        (k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if k.lower() not in _TRACKING_PARAMS
    ]
    query.sort()
    return urlunsplit((parts.scheme.lower(), netloc, path, urlencode(query, doseq=True), ""))


def item_key(platform: str, url: str) -> str:
    """`sha256(platform + ':' + normalized_url)[:16]`（与架构报告口径一致）。"""
    norm = normalize_url(url)
    return hashlib.sha256(f"{platform}:{norm}".encode("utf-8")).hexdigest()[:16]


def _truncate(text: Any, limit: int) -> str:
    s = " ".join(str(text or "").split())
    return s[:limit]


def _metric(raw: str) -> int | None:
    m = _HEAT_RE.search(raw or "")
    if not m:
        return None
    value = _parse_metric(m.group(1) + (m.group(2) or ""))
    return int(value) if value is not None else None


def _fetched_at_now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


@dataclass(slots=True)
class SnapshotRow:
    source_key: str
    snapshot_date: date
    item_key: str
    platform: str
    rank_pos: int | None
    list_size: int | None
    fields: dict[str, Any]
    raw_hash: str | None
    http_status: int | None
    fetched_at: datetime
    status: str = "ok"
    latency_ms: int | None = None
    parse_version: str = PARSE_VERSION

    def fields_json(self) -> str:
        return json.dumps(self.fields, ensure_ascii=False, separators=(",", ":"))


@dataclass(slots=True)
class SourceResult:
    source_key: str
    status: str  # ok | empty | failed
    rows: list[SnapshotRow] = field(default_factory=list)
    http_status: int | None = None
    error: str | None = None
    latency_ms: int | None = None
    fetched_at: datetime = field(default_factory=_fetched_at_now)
    url: str = ""
    # 补采/空源也必须有明确日期，不能回退「今天」造成历史错位。
    snapshot_date: date | None = None

    @property
    def item_count(self) -> int:
        return len(self.rows)

    @property
    def list_size(self) -> int | None:
        sizes = [r.list_size for r in self.rows if r.list_size is not None]
        return max(sizes) if sizes else None


@dataclass(frozen=True, slots=True)
class Board:
    """榜单页里的一个子榜；`list_id` 是页面 href 的稳定路径。"""
    list_id: str
    list_name: str
    url: str


@dataclass(slots=True)
class SourceSpec:
    key: str
    url: str
    platform: str
    headers: dict[str, str]
    parser: Callable[..., list[SnapshotRow]]
    discover: Callable[[bytes | str, str], list[Board]] | None = None
    filter_by_board: bool = False


@dataclass(frozen=True, slots=True)
class SourceBlueprint:
    """源注册表的一项：新增 HTML 源只需加一条，不用改采集/CLI 分支。"""
    key: str
    url_template: str
    platform: str
    headers: dict[str, str]
    parser: Callable[..., list[SnapshotRow]]
    discover: Callable[[bytes | str, str], list[Board]] | None = None
    filter_by_board: bool = False

    def build(self, day: date) -> SourceSpec:
        return SourceSpec(
            key=self.key, url=self.url_template.format(ym=day.strftime("%Y%m")),
            platform=self.platform, headers=self.headers, parser=self.parser,
            discover=self.discover, filter_by_board=self.filter_by_board,
        )


def _qidian_blueprints() -> tuple[SourceBlueprint, ...]:
    headers = {"User-Agent": _QIDIAN_MOBILE_UA}
    out = [
        SourceBlueprint("qidian_yuepiao", "https://m.qidian.com/rank/yuepiao/",
                        "qidian", headers, parse_qidian_snapshot),
        SourceBlueprint("qidian_newbook", "https://m.qidian.com/rank/newbook/",
                        "qidian", headers, parse_qidian_snapshot),
    ]
    for catid in QIDIAN_CATEGORY_IDS:
        out.append(SourceBlueprint(
            f"qidian_category:catid{catid}",
            f"https://m.qidian.com/rank/yuepiao/catid{catid}/{{ym}}/",
            "qidian", headers, parse_qidian_snapshot,
        ))
    return tuple(out)


def _row(
    *, spec: SourceSpec, day: date, url: str, rank: int | None, list_size: int | None,
    fields: dict[str, Any], raw_hash: str | None, http_status: int | None,
    fetched_at: datetime, latency_ms: int, key: str | None = None,
) -> SnapshotRow:
    key = key or item_key(spec.platform, url)
    return SnapshotRow(
        source_key=spec.key, snapshot_date=day, item_key=key, platform=spec.platform,
        rank_pos=rank, list_size=list_size, fields=fields, raw_hash=raw_hash,
        http_status=http_status, fetched_at=fetched_at, latency_ms=latency_ms,
    )


def parse_qidian_snapshot(
    content: bytes | str, *, spec: SourceSpec, day: date, request_url: str,
    http_status: int, fetched_at: datetime, latency_ms: int, raw_hash: str | None,
    board: Board | None = None,
) -> list[SnapshotRow]:
    """起点月票/新书/分类榜：复用 `parse_html_signals` 的既有解析。"""
    from .collect import parse_html_signals

    signals = parse_html_signals(
        content, config=_QIDIAN_CONFIG, source_id=None,
        source_name=spec.key, weight=1.0, fetched_at=fetched_at,
        request_url=request_url,
    )
    list_size = len(signals)
    rows: list[SnapshotRow] = []
    for sig in signals:
        meta = sig.meta_json or {}
        fields = {
            "title": _truncate(sig.title, 256),
            "url": sig.url,
            "summary": _truncate(sig.excerpt, 300),
            "author": _truncate(meta.get("author"), 64),
            "category_path": _truncate(meta.get("category_path"), 64),
            "votes": meta.get("votes"),
            "word_count": meta.get("word_count"),
            "rank_channel": "newbook" if "newbook" in request_url else "yuepiao",
            "heat_percentile": meta.get("heat_percentile"),
            "newness": meta.get("newness") or "unknown",
            "genre_major": meta.get("genre_major") or "",
            "published": sig.published.isoformat() if sig.published else None,
        }
        rows.append(_row(
            spec=spec, day=day, url=sig.url, rank=meta.get("rank_pos"),
            list_size=list_size, fields=fields, raw_hash=raw_hash,
            http_status=http_status, fetched_at=fetched_at, latency_ms=latency_ms,
        ))
    return rows


def parse_hongguo_snapshot(
    content: bytes | str, *, spec: SourceSpec, day: date, request_url: str,
    http_status: int, fetched_at: datetime, latency_ms: int, raw_hash: str | None,
    board: Board | None = None,
) -> list[SnapshotRow]:
    """红果热播 AI 短剧榜：按实测结构解析；没有「集数」就绝不猜。"""
    text = content if isinstance(content, str) else decode_html_bytes(content)
    soup = BeautifulSoup(text, "lxml")
    nodes = soup.select("article")
    list_size = len(nodes)
    rows: list[SnapshotRow] = []
    for idx, node in enumerate(nodes):
        title_node = node.select_one("h2")
        title = _truncate(title_node.get_text(" ", strip=True) if title_node else "", 256)
        link_node = title_node.find_parent("a") if title_node is not None else None
        if link_node is None:
            link_node = node.select_one('a[href*="/detail"]')
        href = str(link_node.get("href") or "").strip() if link_node is not None else ""
        if not title or not href:
            continue
        url = urljoin(request_url, href)
        desc_node = node.select_one('p[class*="description"]')
        summary = _truncate(
            desc_node.get_text(" ", strip=True) if desc_node is not None else "", 300,
        )
        cat_node = node.select_one('p[class*="categories"]')
        category = _truncate(
            cat_node.get_text(" ", strip=True) if cat_node is not None else "", 80,
        )
        # 分类文本形如「古装 · 人物A · 人物B」；人物名只留在 category 原文，
        # 不拆成独立字段，避免下游误用。
        genre = _truncate(category.split("·")[0], 40) if category else ""
        metrics = node.select_one('p[class*="metrics"]')
        heat = _metric(metrics.get_text(" ", strip=True) if metrics is not None else "")
        engagement = [
            _truncate(li.get_text(" ", strip=True), 40)
            for li in node.select("ul[class*='engagement'] li")
        ]
        score = None
        favorites = likes = None
        for value in engagement:
            if score is None and value.endswith("分"):
                try:
                    score = float(value[:-1])
                except ValueError:
                    pass
            elif favorites is None and "收藏" in value:
                favorites = _metric(value)
            elif likes is None and "点赞" in value:
                likes = _metric(value)
        episode_links = len(node.select('div[class*="episode-list"] a[class*="episode"]'))
        fields = {
            "title": title,
            "url": url,
            "summary": summary,
            "category": category,
            "genre": genre,
            "heat": heat,
            "score": score,
            "favorites": favorites,
            "likes": likes,
            # 页面无日期字段；episode_links 只是「分集容器里观测到的链接数」，
            # 不能当 episode_count（实测同一部剧 24 个链接、但页面无「集」单位）。
            "published": None,
            "episode_links": episode_links,
        }
        rows.append(_row(
            spec=spec, day=day, url=url, rank=idx + 1, list_size=list_size,
            fields=fields, raw_hash=raw_hash, http_status=http_status,
            fetched_at=fetched_at, latency_ms=latency_ms,
        ))
    return rows


def parse_baidu_hot_snapshot(
    content: bytes | str, *, spec: SourceSpec, day: date, request_url: str,
    http_status: int, fetched_at: datetime, latency_ms: int, raw_hash: str | None,
    board: Board | None = None,
) -> list[SnapshotRow]:
    """百度实时热搜：只收有明确名次的行，首条无排名 hero 不进快照。"""
    text = content if isinstance(content, str) else decode_html_bytes(content)
    soup = BeautifulSoup(text, "lxml")
    parsed: list[tuple[int, str, str, str, int | None]] = []
    for node in soup.select('[class*="row_"]'):
        head = node.select_one('[class*="row-head"]')
        if head is None:
            continue
        head_text = _truncate(head.get_text(" ", strip=True), 300)
        m = _RANK_HEAD_RE.match(head_text)
        if not m:
            continue
        rank = int(m.group(1))
        title = _truncate(m.group(2), 256)
        if not title:
            continue
        desc = node.select_one('span[class*="desc"]')
        summary = _truncate(
            desc.get_text(" ", strip=True) if desc is not None else "", 300,
        )
        link = node.select_one("a[href]")
        href = str(link.get("href") or "").strip() if link is not None else ""
        if not href:
            continue
        url = urljoin(request_url, href)
        count = node.select_one('[class*="count-num"]')
        heat = _metric(count.get_text(" ", strip=True) if count is not None else "")
        parsed.append((rank, title, url, summary, heat))
    list_size = len(parsed)
    rows: list[SnapshotRow] = []
    for rank, title, url, summary, heat in parsed:
        fields = {"title": title, "url": url, "summary": summary, "heat": heat}
        rows.append(_row(
            spec=spec, day=day, url=url, rank=rank, list_size=list_size,
            fields=fields, raw_hash=raw_hash, http_status=http_status,
            fetched_at=fetched_at, latency_ms=latency_ms,
        ))
    return rows


def parse_iqiyi_subboards(content: bytes | str, entry_url: str) -> list[Board]:
    """从榜单首页的 `.rtab__sub__link` 现取子榜，禁止硬编码 13 位 id。"""
    text = content if isinstance(content, str) else decode_html_bytes(content)
    soup = BeautifulSoup(text, "lxml")
    entry_host = (urlsplit(entry_url).hostname or "").lower()
    boards: list[Board] = []
    seen: set[str] = set()
    for node in soup.select(".rtab__sub__link"):
        href = str(node.get("href") or "").strip()
        if not href:
            continue
        url = urljoin(entry_url, href)
        parts = urlsplit(url)
        if (parts.hostname or "").lower() != entry_host:
            continue
        if not parts.path.startswith("/ranks1/"):
            continue
        list_id = parts.path
        if list_id in seen:
            continue
        list_name = _truncate(node.get_text(" ", strip=True), 40)
        if not list_name:
            continue
        seen.add(list_id)
        boards.append(Board(list_id, list_name, url))
    root_path = urlsplit(entry_url).path
    if not boards or root_path not in seen:
        boards.insert(0, Board(root_path, "", entry_url))
    return boards


def _iqiyi_type(node: Any) -> tuple[int | None, list[str]]:
    node_type = node.select_one(".rvi__type1")
    raw = node_type.get_text(" ", strip=True) if node_type is not None else ""
    year_m = _IQIYI_YEAR_RE.search(raw)
    year = int(year_m.group(0)) if year_m else None
    tags: list[str] = []
    for part in raw.split("/"):
        for word in part.split():
            if word and not _IQIYI_YEAR_RE.fullmatch(word) and word not in tags:
                tags.append(word)
    return year, tags


def _iqiyi_metric(node: Any) -> tuple[str, str, float | None, str]:
    name_node = node.select_one(".rvi__index__txt")
    num_node = node.select_one(".rvi__index__num")
    name = _truncate(name_node.get_text(" ", strip=True) if name_node is not None else "", 24)
    raw = _truncate(num_node.get_text(" ", strip=True) if num_node is not None else "", 24)
    m = _IQIYI_NUMBER_RE.search(raw)
    value = float(m.group(1)) if m else None
    unit = (m.group(2) or "") if m else ""
    return name, raw, value, unit


def _iqiyi_cover_host(node: Any) -> str:
    cover = node.select_one(".rvi__img")
    raw = ""
    if cover is not None:
        raw = str(cover.get("id") or "").strip()
        if not raw:
            img = cover.select_one("img")
            raw = str(img.get("src") or "").strip() if img is not None else ""
    if raw.startswith("//"):
        raw = "https:" + raw
    return (urlsplit(raw).hostname or "") if raw else ""


def _iqiyi_badges(node: Any) -> list[str]:
    out: list[str] = []
    for tag in node.select(".rvi__tag"):
        if "display:none" in str(tag.get("style") or "").replace(" ", ""):
            continue
        text = _truncate(tag.get_text(" ", strip=True), 24)
        if text and text not in out:
            out.append(text)
    return out


def _iqiyi_title(node: Any) -> str:
    title_node = node.select_one(".rvi__tit1")
    if title_node is None:
        return ""
    # 关键：title 属性才是干净标题；get_text 会把名次 span 拼进去。
    title = _truncate(title_node.get("title"), 256)
    if title:
        return title
    text = _truncate(title_node.get_text(" ", strip=True), 256)
    return re.sub(r"^\s*\d+\s+", "", text)


def parse_iqiyi_snapshot(
    content: bytes | str, *, spec: SourceSpec, day: date, request_url: str,
    http_status: int, fetched_at: datetime, latency_ms: int, raw_hash: str | None,
    board: Board | None = None,
) -> list[SnapshotRow]:
    """爱奇艺榜单：标题取 title 属性；指标名与值必须成对保存。"""
    text = content if isinstance(content, str) else decode_html_bytes(content)
    soup = BeautifulSoup(text, "lxml")
    nodes = soup.select(".rvi__box")
    list_size = len(nodes)
    board = board or Board("", "", request_url)
    term = board.list_name[:-1] if board.list_name.endswith("榜") else board.list_name
    tag_sets = [_iqiyi_type(node)[1] for node in nodes]
    # 只有榜名本身出现在 type1 类型词里、才按该题材二次过滤；热播/飙升/必看等
    # 没有对应类型词的榜不误杀。子榜 id 不硬编码，榜名也从页面现取。
    filter_active = bool(spec.filter_by_board and term and any(term in tags for tags in tag_sets))
    rows_by_key: dict[str, SnapshotRow] = {}
    for idx, node in enumerate(nodes):
        title = _iqiyi_title(node)
        href = str(node.get("href") or "").strip()
        if not title or not href:
            continue
        url = urljoin(request_url, href)
        aid_m = _IQIYI_AID_RE.search(str(node.get("data-pb-v2") or ""))
        aid = aid_m.group(1) if aid_m else ""
        key = f"iqiyi:{aid}" if aid else None
        rank_node = node.select_one(".rvi__No")
        rank_text = rank_node.get_text(" ", strip=True) if rank_node is not None else ""
        rank_m = re.search(r"\d+", rank_text)
        rank = int(rank_m.group(0)) if rank_m else idx + 1
        year, tags = _iqiyi_type(node)
        if filter_active and term not in tags:
            continue
        metric_name, metric_raw, metric_value, metric_unit = _iqiyi_metric(node)
        board_meta = {
            "list_id": board.list_id,
            "list_name": board.list_name,
            "list_size": list_size,
            "rank": rank,
            "metric_name": metric_name,
            "metric_value": metric_value,
            "metric_raw": metric_raw,
            "metric_unit": metric_unit,
        }
        if key and key in rows_by_key:
            rows_by_key[key].fields.setdefault("boards", []).append(board_meta)
            continue
        fields = {
            "title": title,
            "url": url,
            "aid": aid or None,
            "list_id": board.list_id,
            "list_name": board.list_name,
            "metric_name": metric_name,
            "metric_value": metric_value,
            "metric_raw": metric_raw,
            "metric_unit": metric_unit,
            "metric_kind": _IQIYI_METRIC_KINDS.get(metric_name, "unknown"),
            "year": year,
            "genre_tags": tags,
            "board_filter": term if filter_active else None,
            "badges": _iqiyi_badges(node),
            "published": None,
            "cover_host": _iqiyi_cover_host(node),
            "boards": [board_meta],
        }
        row = _row(
            spec=spec, day=day, url=url, rank=rank, list_size=list_size,
            fields=fields, raw_hash=raw_hash, http_status=http_status,
            fetched_at=fetched_at, latency_ms=latency_ms, key=key,
        )
        if key:
            rows_by_key[key] = row
        else:
            rows_by_key[url] = row
    return list(rows_by_key.values())


def _source_blueprints() -> tuple[SourceBlueprint, ...]:
    """注册表：新增 HTML 源只加一条 SourceBlueprint，采集与 CLI 无需改分支。"""
    return (
        *_qidian_blueprints(),
        SourceBlueprint("hongguo_hot_ai", _HONGGUO_URL, "hongguo",
                        {"User-Agent": _DESKTOP_UA}, parse_hongguo_snapshot),
        SourceBlueprint("baidu_hot", _BAIDU_URL, "baidu",
                        {"User-Agent": _DESKTOP_UA}, parse_baidu_hot_snapshot),
        SourceBlueprint("iqiyi_anime", _IQIYI_ANIME_URL, "iqiyi",
                        {"User-Agent": _DESKTOP_UA}, parse_iqiyi_snapshot,
                        discover=parse_iqiyi_subboards),
        SourceBlueprint("iqiyi_short", _IQIYI_SHORT_URL, "iqiyi",
                        {"User-Agent": _DESKTOP_UA}, parse_iqiyi_snapshot,
                        discover=parse_iqiyi_subboards, filter_by_board=True),
    )


SOURCE_BLUEPRINTS: tuple[SourceBlueprint, ...] = _source_blueprints()


def available_source_keys() -> list[str]:
    return [b.key for b in SOURCE_BLUEPRINTS]


def build_sources(day: date, *, keys: list[str] | None = None) -> list[SourceSpec]:
    """按注册表构造本批采集源；分类榜月份取 `day`。"""
    specs = [b.build(day) for b in SOURCE_BLUEPRINTS]
    by_key = {s.key: s for s in specs}
    if keys:
        unknown = [k for k in keys if k not in by_key]
        if unknown:
            raise ValueError(f"未知快照源: {', '.join(unknown)}")
        return [by_key[k] for k in keys]
    return specs


async def fetch_source(
    client: httpx.AsyncClient, spec: SourceSpec, *, day: date, timeout: float,
) -> SourceResult:
    """单源采集：多子榜串行抓取；任一子榜失败则整源 failed，不落半批数据。"""
    started = time.monotonic()
    fetched_at = _fetched_at_now()
    http_status: int | None = None
    raw_hash: str | None = None
    current_board = ""
    try:
        resp = await _safe_get(client, spec.url, headers=spec.headers, timeout=timeout)
        http_status = resp.status_code
        if resp.status_code >= 400:
            raise _http_failure(resp, label=f"{spec.key} HTTP")
        root_body = _enforce_size(resp)
        root_hash = hashlib.sha256(root_body).hexdigest()
        root_url = str(resp.url)
        if spec.discover:
            boards = spec.discover(root_body, root_url)
            if not boards:
                boards = [Board("", "", root_url)]
        else:
            boards = [Board("", "", root_url)]

        rows: list[SnapshotRow] = []
        rows_by_key: dict[str, SnapshotRow] = {}
        for idx, board in enumerate(boards):
            board_url = board.url or root_url
            current_board = board.list_name or board.list_id or spec.key
            if normalize_url(board_url) == normalize_url(root_url):
                body, status, rh, req_url = root_body, http_status, root_hash, root_url
            else:
                if idx:
                    await asyncio.sleep(MIN_SOURCE_INTERVAL)
                board_resp = await _safe_get(
                    client, board_url, headers=spec.headers, timeout=timeout,
                )
                status = board_resp.status_code
                if status >= 400:
                    raise _http_failure(board_resp, label=f"{spec.key} {current_board} HTTP")
                body = _enforce_size(board_resp)
                rh = hashlib.sha256(body).hexdigest()
                req_url = str(board_resp.url)
            latency = int((time.monotonic() - started) * 1000)
            page_rows = spec.parser(
                body, spec=spec, day=day, request_url=req_url,
                http_status=status, fetched_at=fetched_at,
                latency_ms=latency, raw_hash=rh, board=board,
            )
            for row in page_rows:
                existing = rows_by_key.get(row.item_key)
                if existing is None:
                    rows_by_key[row.item_key] = row
                    rows.append(row)
                    continue
                # 同一 aid 跨子榜：保留首行（根页），把子榜来源追加到 boards。
                metas = row.fields.get("boards") or []
                bucket = existing.fields.setdefault("boards", [])
                for meta in metas:
                    if not any(m.get("list_id") == meta.get("list_id") for m in bucket):
                        bucket.append(meta)
        latency = int((time.monotonic() - started) * 1000)
        for row in rows:
            row.latency_ms = latency
        return SourceResult(
            source_key=spec.key, status="ok" if rows else "empty", rows=rows,
            http_status=http_status, latency_ms=latency, fetched_at=fetched_at,
            url=root_url, snapshot_date=day,
        )
    except Exception as e:  # noqa: BLE001 - 单源失败不能影响其它源
        latency = int((time.monotonic() - started) * 1000)
        status = getattr(e, "status", None) or http_status
        kind = getattr(e, "kind", "") or type(e).__name__
        prefix = f"[{current_board}] " if current_board else ""
        return SourceResult(
            source_key=spec.key, status="failed", rows=[], http_status=status,
            error=f"{prefix}{kind}: {str(e)}"[:500], latency_ms=latency,
            fetched_at=fetched_at, url=spec.url, snapshot_date=day,
        )


async def collect_all(
    *,
    day: date,
    keys: list[str] | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    interval: float = MIN_SOURCE_INTERVAL,
    client: httpx.AsyncClient | None = None,
    fetcher: Callable[..., Awaitable[SourceResult]] = fetch_source,
) -> list[SourceResult]:
    """串行采集全部源；源间至少 `interval` 秒，单源失败不阻塞其它源。"""
    specs = build_sources(day, keys=keys)
    own_client = client is None
    client = client or httpx.AsyncClient(follow_redirects=False)
    results: list[SourceResult] = []
    try:
        for idx, spec in enumerate(specs):
            if idx and interval > 0:
                await asyncio.sleep(interval)
            try:
                result = await fetcher(client, spec, day=day, timeout=timeout)
            except Exception as e:  # noqa: BLE001 - 采集器兜底：单源异常不阻塞其它源
                result = SourceResult(
                    source_key=spec.key, status="failed", http_status=None,
                    error=f"{type(e).__name__}: {str(e)}"[:500],
                    url=spec.url, snapshot_date=day,
                )
            if result.snapshot_date is None:
                result.snapshot_date = day
            results.append(result)
    finally:
        if own_client:
            await client.aclose()
    return results


async def upsert_results(session: AsyncSession, results: list[SourceResult]) -> None:
    """同源同日同 item 幂等 upsert；状态表每个源每天一行。"""
    for result in results:
        if result.snapshot_date is None:
            raise ValueError(f"源 {result.source_key} 缺少 snapshot_date")
        for row in result.rows:
            stmt = sqlite_insert(InspirationSnapshot).values(
                source_key=row.source_key,
                snapshot_date=row.snapshot_date,
                item_key=row.item_key,
                platform=row.platform,
                rank_pos=row.rank_pos,
                list_size=row.list_size,
                fields_json=row.fields_json(),
                raw_hash=row.raw_hash,
                http_status=row.http_status,
                fetched_at=row.fetched_at,
                status=row.status,
                latency_ms=row.latency_ms,
                parse_version=row.parse_version,
            )
            stmt = stmt.on_conflict_do_update(
                index_elements=["source_key", "snapshot_date", "item_key"],
                set_={
                    "rank_pos": stmt.excluded.rank_pos,
                    "list_size": stmt.excluded.list_size,
                    "fields_json": stmt.excluded.fields_json,
                    "raw_hash": stmt.excluded.raw_hash,
                    "http_status": stmt.excluded.http_status,
                    "fetched_at": stmt.excluded.fetched_at,
                    "status": stmt.excluded.status,
                    "latency_ms": stmt.excluded.latency_ms,
                    "parse_version": stmt.excluded.parse_version,
                },
            )
            await session.execute(stmt)

        run = sqlite_insert(InspirationSnapshotRun).values(
            source_key=result.source_key,
            snapshot_date=result.snapshot_date,
            status=result.status,
            item_count=result.item_count,
            http_status=result.http_status,
            error=result.error,
            latency_ms=result.latency_ms,
            fetched_at=result.fetched_at,
            parse_version=PARSE_VERSION,
        )
        run = run.on_conflict_do_update(
            index_elements=["source_key", "snapshot_date"],
            set_={
                "status": run.excluded.status,
                "item_count": run.excluded.item_count,
                "http_status": run.excluded.http_status,
                "error": run.excluded.error,
                "latency_ms": run.excluded.latency_ms,
                "fetched_at": run.excluded.fetched_at,
                "parse_version": run.excluded.parse_version,
            },
        )
        await session.execute(run)
    await session.commit()


async def collect_and_persist(
    session: AsyncSession | None,
    results: list[SourceResult],
    *,
    dry_run: bool,
) -> dict[str, Any]:
    """dry-run 不碰 DB；apply 才 upsert。返回可打印摘要。"""
    if not dry_run:
        if session is None:
            raise ValueError("apply 需要数据库 session")
        await upsert_results(session, results)
    return summary_dict(results, dry_run=dry_run)


def summary_dict(results: list[SourceResult], *, dry_run: bool) -> dict[str, Any]:
    return {
        "dry_run": dry_run,
        "source_count": len(results),
        "ok_sources": sum(1 for r in results if r.status == "ok"),
        "failed_sources": sum(1 for r in results if r.status == "failed"),
        "empty_sources": sum(1 for r in results if r.status == "empty"),
        "planned_rows": sum(r.item_count for r in results),
        "sources": [
            {
                "source_key": r.source_key,
                "status": r.status,
                "item_count": r.item_count,
                "list_size": r.list_size,
                "http_status": r.http_status,
                "latency_ms": r.latency_ms,
                "error": r.error,
                "url": r.url,
            }
            for r in results
        ],
    }
