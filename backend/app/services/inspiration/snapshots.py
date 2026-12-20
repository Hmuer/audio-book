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
import gzip
import hashlib
import html as html_lib
import json
import os
import re
import time
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Awaitable, Callable, Sequence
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

#: 「空返回」判定（W329）：2026-12-18 iqiyi_short 曾出现 25ms / 0 条的「空壳」
#: （正常是 21s / 590 条），典型症状是响应体只有几十字节。榜单页正常都在 100KB 以上，
#: 小体量 200 一律当「空壳」而不是「今天没内容」。
MIN_ROOT_BYTES = 4096
#: 空壳重试间隔（秒）。W423：原来是 2.5s——iqiyi 2026-12-20 那次两次尝试（总跨度
#: 2651ms）都落在同一个 SSR 降级窗口里，等于没重试。实测该降级是「秒级窗口」：
#: 同一时刻 root（CDN 边缘缓存）正常、11 个子榜（动态 SSR）全退化成 14.8KB SPA 空壳。
#: 改成 20s 才能跨出同一次抖动，同时仍远小于一次采集的分钟级预算。
EMPTY_RETRY_DELAY = 20.0
#: 子榜「空壳」体量上限（W423）：正常子榜页 ≥100KB，iqiyi 降级窗口的 SPA 空壳约
#: 14.8KB；<32KB 且解析 0 行的子榜记为 shell board，用于识别「整源没空、但大部分
#: 子榜静默降级」这种会被 status=ok 掩盖的半失败。
SHELL_BOARD_BYTES = 32768
#: 半失败重试门槛：出现 ≥2 个 shell 子榜时整源再抓一次（仅在异常时触发，
#: 不做「每板各重试一次」（11 板 × N 次会把源站打疼）。
PARTIAL_SHELL_MIN_BOARDS = 2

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
    # sitemap 差分源专用：本次全集（仅 --apply 成功时落状态文件，不进库）
    state_ids: list[str] | None = None
    # sitemap 差分源专用：运行元信息（总 ID 数/集合哈希/新增数/截断/分片状态）
    meta: dict[str, Any] | None = None
    # 多路径差分源专用（红果题材切片）：每个路径各自的状态文件（只落成功的路径）
    state_files: list[dict[str, Any]] | None = None
    # 运行元信息的一行摘要。`inspiration_snapshot_runs` 没有 meta 列（不改 schema），
    # 只能复用现有 `error` 列（SQLite String(512)）落这行；失败时 error 优先。
    run_note: str | None = None
    # 入库源名覆盖（行与 run 都用它）；空则沿用 source_key
    record_key: str | None = None

    @property
    def db_key(self) -> str:
        return self.record_key or self.source_key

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


#: 采集执行器签名：默认是单页/多子榜的 `fetch_source`；需要多请求+状态的源
#: （如红果 sitemap 日差分）在注册表里换成自己的 runner，采集循环不用改分支。
SourceRunner = Callable[..., Awaitable["SourceResult"]]


@dataclass(slots=True)
class SourceSpec:
    key: str
    url: str
    platform: str
    headers: dict[str, str]
    parser: Callable[..., list[SnapshotRow]] | None = None
    discover: Callable[[bytes | str, str], list[Board]] | None = None
    filter_by_board: bool = False
    runner: SourceRunner | None = None
    # 入库用的 source_key 覆盖：采集单元（--source/注册表）与库里的源可以不叫同一个名字。
    record_key: str | None = None


@dataclass(frozen=True, slots=True)
class SourceBlueprint:
    """源注册表的一项：新增 HTML 源只需加一条，不用改采集/CLI 分支。"""
    key: str
    url_template: str
    platform: str
    headers: dict[str, str]
    parser: Callable[..., list[SnapshotRow]] | None = None
    discover: Callable[[bytes | str, str], list[Board]] | None = None
    filter_by_board: bool = False
    runner: SourceRunner | None = None
    record_key: str | None = None

    def build(self, day: date) -> SourceSpec:
        return SourceSpec(
            key=self.key, url=self.url_template.format(ym=day.strftime("%Y%m")),
            platform=self.platform, headers=self.headers, parser=self.parser,
            discover=self.discover, filter_by_board=self.filter_by_board,
            runner=self.runner, record_key=self.record_key,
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
        source_key=spec.record_key or spec.key, snapshot_date=day, item_key=key,
        platform=spec.platform,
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


# ---------------------------------------------------------------------------
# W267：红果 sitemap 日差分
#
# 口径（写死，别改口，W331/W332 查实后定的）：
#   new(appeared) = 「sitemap 新出现条目」——两次全集的差集。**不是上新量**：
#     11,246 条里 id 号段比昨日最大 id 还大的只有 52 条（真新剧上界 0.5%），
#     其余是分片窗口位移/上游批量重写带来的回补。
#   new(lastmod)  = 「近一日更新/新增条目」——`<lastmod>` 晚于上次抓取时刻的条目。
#     注意 lastmod 是**批量写时间戳**：12-18 这 11,246 条只落在 86 秒内（46 个取值），
#     所以它测的是「上游批量作业写过多少条」，不是「新上架多少部」。
#   ① 「新出现」可能是回填/重新上架/反爬抖动，不等于新发布；
#   ② 详情页被字节跳动 acrawler JS 墙拦，本源不含题材（genre 恒 null）；
#   ③ 与平台自称在架量无法对齐（分类页可见面仅 800×85，sitemap 有 68 万 ID）。
# 合规：只拉 robots 允许的 /sitemap/ 与 /detail?series_id=；
#   /player/*/*、/series/、/query/ 与 ?topic=/?sort_type=/?time=/?gender= 一律不碰。
# 成本：33 个分片（约 18MB gzip）、串行 ≥1.2s；详情页每 run 最多探 3 个，撞墙即熔断。
# ---------------------------------------------------------------------------
_HONGGUO_SITEMAP_INDEX = "https://hongguoduanju.com/sitemap/hongguoduanju/index.xml"
_HONGGUO_DETAIL_TMPL = "https://hongguoduanju.com/detail?series_id={sid}"
SITEMAP_STATE_SUBDIR = "hongguo_sitemap"
SITEMAP_STATE_RETENTION_DAYS = 3
SITEMAP_NEW_LIMIT = 200
SITEMAP_DETAIL_PROBES = 3
SITEMAP_DETAIL_INTERVAL = 1.5
# 分片 XML 解压后约 5.2MB，不能套用 HTML 页的 2MB 上限；这是 XML，不含正文。
SITEMAP_MAX_BYTES = 8 * 1024 * 1024
_LOC_RE = re.compile(r"<loc>(.*?)</loc>", re.S)
_DETAIL_ID_RE = re.compile(r"/detail(?:\.html)?\?series_id=([0-9A-Za-z_.-]+)")
_PLAYER_PATH_RE = re.compile(r"/player/")
# robots 明确 Disallow 的 query 参数（红果站方只禁 query 式筛选，不禁路径式）
_ROBOTS_DISALLOW_QUERY = {"background", "setting", "topic", "sort_type", "time", "gender"}
_ROBOTS_DISALLOW_PATH_PREFIX = ("/player/", "/series/", "/query/")
# 字节跳动 acrawler 挑战页特征（不执行 JS 必然命中）
_ACRAWLER_MARKERS = ("byted_acrawler", "__ac_signature", "__ac_nonce", "_$jsvmprt")
_SITEMAP_ROOT = "https://hongguoduanju.com"


def assert_robots_allowed(url: str) -> None:
    """robots 合规闸门：命中 Disallow 的路径/query 参数直接拒绝请求。"""
    parts = urlsplit(url)
    path = parts.path or "/"
    for prefix in _ROBOTS_DISALLOW_PATH_PREFIX:
        if path.startswith(prefix):
            raise ValueError(f"robots 禁止: {prefix}* -> {path}")
    params = {k.lower() for k, _ in parse_qsl(parts.query, keep_blank_values=True)}
    blocked = params & _ROBOTS_DISALLOW_QUERY
    if blocked:
        raise ValueError(f"robots 禁止的 query 参数: {', '.join(sorted(blocked))}")


def parse_sitemap_locs(content: bytes | str) -> list[str]:
    """取出 XML 里的全部 <loc>（分片索引与分片正文通用）。"""
    text = content.decode("utf-8", "replace") if isinstance(content, bytes) else content
    return [html_lib.unescape(m.strip()) for m in _LOC_RE.findall(text) if m.strip()]


_URL_BLOCK_RE = re.compile(r"<url>(.*?)</url>", re.S)
_LASTMOD_RE = re.compile(r"<lastmod>(.*?)</lastmod>", re.S)


def normalize_lastmod(raw: str) -> str:
    """`<lastmod>` → 可比较的 ISO 串（带时区，秒级）；不合法一律空串（不猜）。"""
    text = html_lib.unescape(raw or "").strip()
    if not text:
        return ""
    try:
        # 分片里是 2026-12-17T11:21:24+08:00；个别源可能只有日期
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return ""
    if parsed.tzinfo is None:
        parsed = parsed.astimezone()
    return parsed.isoformat(timespec="seconds")


def parse_sitemap_detail_urls(content: bytes | str) -> tuple[dict[str, str], int]:
    """分片正文 → ({detail series_id: lastmod}, player URL 数)。

    与 `parse_sitemap_detail_ids` 的区别：这里**保留每个 URL 的 `<lastmod>`**
    （W331 查实：分片里每个 loc 都带 lastmod，旧解析器把它丢了，于是只能算差集，
    差集会把「窗口位移」当成上新）。`<lastmod>` 缺失/不合法 → 值为空串，下游不吃它。
    """
    text = content.decode("utf-8", "replace") if isinstance(content, bytes) else content
    blocks = _URL_BLOCK_RE.findall(text)
    if not blocks:  # 兼容没有 <url> 包裹的 XML / 测试 fixture
        ids, players = parse_sitemap_detail_ids(text)
        return {sid: "" for sid in ids}, players
    lastmods: dict[str, str] = {}
    players = 0
    for block in blocks:
        loc_m = _LOC_RE.search(block)
        if not loc_m:
            continue
        loc = html_lib.unescape(loc_m.group(1).strip())
        if _PLAYER_PATH_RE.search(loc):
            players += 1
            continue
        id_m = _DETAIL_ID_RE.search(loc)
        if not id_m:
            continue
        lm_m = _LASTMOD_RE.search(block)
        lastmods[id_m.group(1)] = normalize_lastmod(lm_m.group(1)) if lm_m else ""
    return lastmods, players


def parse_sitemap_detail_ids(content: bytes | str) -> tuple[list[str], int]:
    """分片正文 → (detail 页 series_id 列表, player URL 数)。

    红果的 detail 与 player 是成对 URL；只取 detail，player 一个都不碰
    （robots `Disallow: /player/*/*`）。
    """
    locs = parse_sitemap_locs(content)
    ids: set[str] = set()
    players = 0
    for loc in locs:
        if _PLAYER_PATH_RE.search(loc):
            players += 1
            continue
        m = _DETAIL_ID_RE.search(loc)
        if m:
            ids.add(m.group(1))
    return _sorted_ids(ids), players


def _sorted_ids(values: Sequence[str] | set[str] | Sequence[int]) -> list[str]:
    """ID 升序：纯数字按数值排（红果 series_id 是长整数串），其余按字符串。"""
    ordered = sorted({str(v) for v in values}, key=_id_sort_key)
    return ordered


def _id_sort_key(value: str) -> tuple[int, int, str]:
    return (0, int(value), "") if value.isdigit() else (1, 0, value)


def ids_sha256(ids: Sequence[str]) -> str:
    """集合指纹：对「升序 ID 以 \\n 连接」取 sha256，便于跨 run 比对。"""
    return hashlib.sha256("\n".join(ids).encode("utf-8")).hexdigest()


def new_ids_since(current: Sequence[str] | set[str],
                  previous: Sequence[str] | set[str] | None) -> list[str]:
    """当前全集 - 上一日全集，升序返回；没有上一日时返回空（绝不猜）。"""
    if previous is None:
        return []
    return _sorted_ids(set(current) - set(previous))


def classify_hongguo_detail(content: bytes | str) -> str:
    """详情页判定：`challenge`（JS 墙/空壳）或 `ok`。"""
    text = content.decode("utf-8", "replace") if isinstance(content, bytes) else content
    lowered = text[:4000]
    if any(marker in lowered for marker in _ACRAWLER_MARKERS):
        return "challenge"
    if len(text) < 2000 or "<body></body>" in lowered:
        return "challenge"
    return "ok"


_LD_GENRE_RE = re.compile(r'"genre"\s*:\s*"([^"]{1,40})"')
_OG_GENRE_RE = re.compile(
    r'<meta[^>]+(?:property|name)="(?:og:novel:category|novel:category)"[^>]+content="([^"]{1,40})"',
    re.I,
)


def extract_hongguo_detail_genre(content: bytes | str) -> str | None:
    """从详情页取题材；只认 JSON-LD `genre` 与 `og:novel:category`。

    红果详情页当前被 JS 墙拦，实测拿不到题材；这里只做「墙如果解除」的窄接口，
    取不到就 None，绝不从标题/正文猜。
    """
    text = content.decode("utf-8", "replace") if isinstance(content, bytes) else content
    for pattern in (_LD_GENRE_RE, _OG_GENRE_RE):
        m = pattern.search(text)
        if m:
            value = _truncate(html_lib.unescape(m.group(1)), 40)
            if value:
                return value
    return None


def sitemap_state_dir(state_dir: str | Path | None = None) -> Path:
    """状态目录：默认 `$DATA_DIR/snapshots/hongguo_sitemap`（不进 git 仓库）。"""
    if state_dir:
        return Path(state_dir)
    return Path(settings.DATA_DIR) / "snapshots" / SITEMAP_STATE_SUBDIR


def sitemap_state_path(state_dir: str | Path, day: date) -> Path:
    return sitemap_state_dir(state_dir) / f"ids-{day.isoformat()}.json.gz"


def sitemap_meta_path(state_dir: str | Path, day: date) -> Path:
    return sitemap_state_dir(state_dir) / f"runs-{day.isoformat()}.json"


def _atomic_write_bytes(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}")
    tmp.write_bytes(payload)
    os.replace(tmp, path)


def _atomic_write_text(path: Path, text: str) -> None:
    _atomic_write_bytes(path, text.encode("utf-8"))


def save_sitemap_state(
    state_dir: str | Path, day: date, ids: Sequence[str], meta: dict[str, Any],
) -> Path:
    """落「当日全集 + 运行元信息」；只保留最近 3 天（只为次日差分）。"""
    ordered = _sorted_ids(ids)
    payload = {
        "date": day.isoformat(),
        "count": len(ordered),
        "sha256": ids_sha256(ordered),
        "ids": ordered,
    }
    body = gzip.compress(json.dumps(payload, ensure_ascii=False).encode("utf-8"), 6)
    path = sitemap_state_path(state_dir, day)
    _atomic_write_bytes(path, body)
    _atomic_write_text(
        sitemap_meta_path(state_dir, day),
        json.dumps({"date": day.isoformat(), **meta}, ensure_ascii=False, indent=1),
    )
    prune_sitemap_state(state_dir)
    return path


def load_sitemap_state(path: str | Path) -> list[str] | None:
    """读当日全集；文件缺失、损坏、哈希不符都返回 None（下游判「无上一日」）。"""
    p = Path(path)
    if not p.is_file():
        return None
    try:
        raw = gzip.decompress(p.read_bytes())
        data = json.loads(raw)
        ids = data.get("ids")
        if not isinstance(ids, list) or not ids:
            return None
        ordered = _sorted_ids([str(x) for x in ids])
        if data.get("sha256") and data["sha256"] != ids_sha256(ordered):
            return None
        if data.get("count") is not None and int(data["count"]) != len(ordered):
            return None
        return ordered
    except (OSError, ValueError, EOFError, TypeError):
        return None


def find_previous_sitemap_state(
    state_dir: str | Path, day: date, *, max_back: int = SITEMAP_STATE_RETENTION_DAYS,
) -> tuple[date | None, list[str] | None, bool]:
    """找上一份可用全集：返回 (日期, ID 列表, 是否有损坏/缺失痕迹)。

    只往前找 `max_back` 天（保留期就是为差分用的）；一天都没有 → 判「无上一日」。
    绝不自动重建历史：没有就是没有，宁可这天 0 行，也不误报上新。
    """
    corrupt = False
    for back in range(1, max_back + 1):
        prev_day = day - timedelta(days=back)
        path = sitemap_state_path(state_dir, prev_day)
        if not path.is_file():
            continue
        ids = load_sitemap_state(path)
        if ids is None:
            corrupt = True
            continue
        return prev_day, ids, corrupt
    return None, None, corrupt


def prune_sitemap_state(state_dir: str | Path,
                        keep: int = SITEMAP_STATE_RETENTION_DAYS) -> list[Path]:
    """按日期只留最近 `keep` 份全集与元信息（幂等，删的是自己写的文件）。"""
    directory = sitemap_state_dir(state_dir)
    if not directory.is_dir():
        return []
    dates: dict[str, list[Path]] = {}
    for pattern, prefix, suffix in (
        ("ids-*.json.gz", "ids-", ".json.gz"),
        ("runs-*.json", "runs-", ".json"),
    ):
        for path in sorted(directory.glob(pattern)):
            name = path.name
            if not (name.startswith(prefix) and name.endswith(suffix)):
                continue
            raw = name[len(prefix):len(name) - len(suffix)]
            try:
                date.fromisoformat(raw)
            except ValueError:
                continue
            dates.setdefault(raw, []).append(path)
    removed: list[Path] = []
    for raw in sorted(dates)[:-keep] if keep > 0 else sorted(dates):
        for path in dates[raw]:
            try:
                path.unlink()
                removed.append(path)
            except OSError:
                continue
    return removed


def _enforce_sitemap_size(resp: httpx.Response, limit: int = SITEMAP_MAX_BYTES) -> bytes:
    content = resp.content
    if len(content) > limit:
        raise ValueError(f"sitemap 响应体超过 {limit // (1024 * 1024)}MB"
                         f"（{len(content)} 字节），已拒绝")
    return content


async def fetch_hongguo_sitemap(
    client: httpx.AsyncClient, spec: SourceSpec, *, day: date, timeout: float,
    state_dir: str | Path | None = None,
) -> SourceResult:
    """红果 sitemap 日差分 runner：拉 33 分片 → 全集差集（新出现） + lastmod 口径（近一日更新）。

    失败语义：任一分片非 2xx 即整源 failed，**不落半批、不写状态**——否则
    残缺全集会让次日差分把存量误判成「新出现」。
    """
    started = time.monotonic()
    fetched_at = _fetched_at_now()
    shard_meta: list[dict[str, Any]] = []
    http_status: int | None = None
    total_bytes = 0
    ids_all: set[str] = set()
    lastmods: dict[str, str] = {}
    current = "index"
    meta: dict[str, Any] = {"kind": "sitemap_diff", "index_url": spec.url}
    try:
        assert_robots_allowed(spec.url)
        resp = await _safe_get(client, spec.url, headers=spec.headers, timeout=timeout)
        http_status = resp.status_code
        if resp.status_code >= 400:
            raise _http_failure(resp, label=f"{spec.key} index HTTP")
        body = _enforce_sitemap_size(resp)
        total_bytes += len(body)
        shards = parse_sitemap_locs(body)
        for shard in shards:
            assert_robots_allowed(shard)
        if not shards:
            raise ValueError("sitemap index 未解析到任何分片")
        ok_shards = 0
        for idx, shard in enumerate(shards):
            current = f"shard{idx + 1}"
            if idx:
                await asyncio.sleep(MIN_SOURCE_INTERVAL)
            began = time.monotonic()
            r = await _safe_get(client, shard, headers=spec.headers, timeout=timeout)
            if r.status_code >= 400:
                raise _http_failure(r, label=f"{spec.key} {current} HTTP")
            body = _enforce_sitemap_size(r)
            total_bytes += len(body)
            det_map, players = parse_sitemap_detail_urls(body)
            ids_all.update(det_map)
            # 跨分片重复出现的 id 保留「较晚」的 lastmod（页面里有重复时取最新一次写入）
            for sid, lm in det_map.items():
                if lm and lm > lastmods.get(sid, ""):
                    lastmods[sid] = lm
            ok_shards += 1
            shard_meta.append({
                "n": idx + 1, "url": shard, "status": r.status_code,
                "bytes": len(body), "detail_ids": len(det_map),
                "player_urls": players, "ms": int((time.monotonic() - began) * 1000),
            })

        previous_day, previous_ids, corrupt = find_previous_sitemap_state(sitemap_state_dir(state_dir), day)
        gap_days = (day - previous_day).days if previous_day else None
        new_ids = new_ids_since(ids_all, previous_ids)
        # W331：消失量是判断「new_ids 可信度」的关键对照（sitemap 是有限窗口，
        # 每天既有新增也有轮换出去），只报 new 会把人吓一跳。
        gone_ids = (
            len(set(previous_ids) - set(ids_all)) if previous_ids is not None else None
        )
        # 口径（W332，写死别改口）：
        #   new(appeared)：sitemap 全集差集 —— 「本次抓取里出现、上次抓取里没有的条目」，
        #                  会被分片窗口位移放大，**不是上新量**（W331 查实：11,246 里真新剧上界 52）。
        #   new(lastmod) ：`<lastmod>` 晚于「上次抓取时刻」的条目 —— 「上次抓完以后被上游写入/更新过的条目」。
        #                  lastmod 秒级、带 +08:00，所以用精确到秒的切点；没有上次抓取时刻时
        #                  退回「上一日 00:00」（按天），这时是**上界**，在 note 里标 basis=prev_day。
        prev_crawl_at = sitemap_prev_crawl_at(sitemap_state_dir(state_dir), previous_day)
        if prev_crawl_at:
            lastmod_cutoff = prev_crawl_at
            lastmod_basis = "prev_crawl"
        elif previous_day is not None:
            lastmod_cutoff = f"{previous_day.isoformat()}T00:00:00+08:00"
            lastmod_basis = "prev_day"
        else:
            lastmod_cutoff = None
            lastmod_basis = "no_prev"
        new_by_lastmod = count_lastmod_since(lastmods, lastmod_cutoff)
        lastmod_missing = sum(1 for sid in ids_all if not lastmods.get(sid))

        truncated = len(new_ids) > SITEMAP_NEW_LIMIT
        selected = pick_newest_sitemap_ids(new_ids, SITEMAP_NEW_LIMIT)

        detail_probes: list[dict[str, Any]] = []
        detail_blocked = False
        genres: dict[str, str | None] = {}
        verdicts: dict[str, str] = {}
        for idx, sid in enumerate(selected[:SITEMAP_DETAIL_PROBES]):
            if idx:
                await asyncio.sleep(SITEMAP_DETAIL_INTERVAL)
            detail_url = _HONGGUO_DETAIL_TMPL.format(sid=sid)
            assert_robots_allowed(detail_url)
            began = time.monotonic()
            try:
                d = await _safe_get(client, detail_url, headers=spec.headers, timeout=timeout)
                verdict = classify_hongguo_detail(d.content) if d.status_code < 400 else "http_error"
                verdicts[sid] = verdict
                detail_probes.append({
                    "id": sid, "status": d.status_code, "verdict": verdict,
                    "bytes": len(d.content), "ms": int((time.monotonic() - began) * 1000),
                })
                if verdict == "challenge" or d.status_code >= 400:
                    # 撞墙即熔断：不硬打满 200 次，也不为凑字段重试。
                    detail_blocked = True
                    if verdict == "challenge":
                        break
                else:
                    genres[sid] = extract_hongguo_detail_genre(d.content)
            except Exception as e:  # noqa: BLE001 - 详情页失败不该拖垮整源
                verdicts[sid] = "error"
                detail_probes.append({
                    "id": sid, "status": None, "verdict": f"error:{type(e).__name__}",
                    "ms": int((time.monotonic() - began) * 1000),
                })
                detail_blocked = True
                break

        rows: list[SnapshotRow] = []
        for idx, sid in enumerate(selected):
            detail_url = _HONGGUO_DETAIL_TMPL.format(sid=sid)
            genre = genres.get(sid)
            fields = {
                "detail_url": detail_url,
                "id": sid,
                "series_id": sid,
                "genre": genre,
                # probed=取过题材；撞墙后没探的记 challenge（同一次 run 同一堵墙）；
                # 其余记 not_probed。都是事实记账，不猜题材。
                "detail_status": verdicts.get(sid) or (
                    "challenge" if detail_blocked else "not_probed"
                ),
            }
            rows.append(_row(
                spec=spec, day=day, url=detail_url, rank=idx + 1,
                list_size=len(selected), fields=fields, raw_hash=None,
                http_status=http_status, fetched_at=fetched_at,
                latency_ms=int((time.monotonic() - started) * 1000),
            ))

        latency = int((time.monotonic() - started) * 1000)
        ordered_ids = _sorted_ids(ids_all)
        meta.update({
            "shard_count": len(shards), "ok_shards": ok_shards,
            "failed_shards": 0, "total_bytes": total_bytes,
            "total_ids": len(ordered_ids), "set_sha256": ids_sha256(ordered_ids),
            "new_ids": len(new_ids), "removed_ids": gone_ids, "truncated": truncated,
            "new_by_lastmod": new_by_lastmod, "lastmod_basis": lastmod_basis,
            "lastmod_cutoff": lastmod_cutoff, "lastmod_missing": lastmod_missing,
            "fetched_at": fetched_at.isoformat(timespec="seconds"),
            "selected": len(selected),
            "previous_date": previous_day.isoformat() if previous_day else None,
            "gap_days": gap_days, "state_missing": previous_ids is None,
            "state_corrupt": corrupt,
            "detail_probes": detail_probes, "detail_blocked": detail_blocked,
            "elapsed_ms": latency, "shards": shard_meta,
        })
        return SourceResult(
            source_key=spec.key, status="ok" if rows else "empty", rows=rows,
            http_status=http_status, latency_ms=latency, fetched_at=fetched_at,
            url=spec.url, snapshot_date=day, state_ids=ordered_ids, meta=meta,
            run_note=sitemap_run_note(meta), record_key=spec.record_key,
        )
    except Exception as e:  # noqa: BLE001 - 单源失败不影响其它源
        latency = int((time.monotonic() - started) * 1000)
        status = getattr(e, "status", None) or http_status
        kind = getattr(e, "kind", "") or type(e).__name__
        meta.update({
            "shard_count": len(shard_meta) or None, "ok_shards": len(shard_meta),
            "failed_shards": 1, "total_bytes": total_bytes,
            "total_ids": len(ids_all), "elapsed_ms": latency,
            "failed_at": current, "shards": shard_meta,
        })
        return SourceResult(
            source_key=spec.key, status="failed", rows=[], http_status=status,
            error=f"[{current}] {kind}: {str(e)}"[:500], latency_ms=latency,
            fetched_at=fetched_at, url=spec.url, snapshot_date=day, meta=meta,
            record_key=spec.record_key,
        )


def save_sitemap_sidecars(results: Sequence[SourceResult],
                          *, state_dir: str | Path | None = None) -> list[Path]:
    """**只在 --apply 成功后**落状态文件；dry-run/失败绝不写。"""
    written: list[Path] = []
    for result in results:
        if result.snapshot_date is None or result.state_ids is None:
            continue
        if result.status == "failed":
            continue
        written.append(save_sitemap_state(
            sitemap_state_dir(state_dir), result.snapshot_date,
            result.state_ids, dict(result.meta or {}),
        ))
    return written


# ---------------------------------------------------------------------------
# W300：红果「体裁×题材」路径切片差分（题材级「切片新出现条目」）
#
# 口径（写死在代码与报告里，别拿它当别的意思）：
#   - 这不是「某题材全部新增」，而是**该题材切片前 N 条里的新面孔数（切片新出现）**；
#   - 站点每个切片硬上限 800 条（page=35 → 404），5 页只看到前 120 名；
#   - 只能看榜单面，看不到全量供给，12 个路径的新增也**不能相加**成「全站题材新增」。
#
# 合规：robots 只禁 query 式筛选（?topic=/?sort_type=/?time=/?gender=/?background=
#   /?setting=），路径式 /category/{genre}/{topic} 由站方 sitemap 自己就在推；
#   本 runner 只发路径式 + 仅 `page` 一个 query 参数，`assert_robots_allowed` 兜底。
#
# 成本：12 路径 × 5 页 = 60 请求/天，串行 ≥1.5s（约 2 分钟）；单路径失败隔离、
#   404 即停（翻超封顶）、不重试；失败路径**不写状态**，避免次日把存量误判成新增。
# ---------------------------------------------------------------------------
_HONGGUO_CAT_ROOT = "https://hongguoduanju.com"
HONGGUO_CAT_GENRES: tuple[str, ...] = ("ai-drama", "comic-drama")
#: 试水 6 题材：覆盖「爱情/悬疑/古装/都市/玄幻/志怪」，与漫剧供给最相关；
#: 红果没有「系统规则怪谈」路径，用最近的「志怪(supernatural)」替代（见报告）。
HONGGUO_CAT_TOPICS: tuple[str, ...] = (
    "romance", "suspense", "costume", "urban", "fantasy", "supernatural",
)
HONGGUO_CAT_TOPIC_NAMES: dict[str, str] = {
    "romance": "爱情", "suspense": "悬疑", "costume": "古装",
    "urban": "都市", "fantasy": "玄幻", "supernatural": "志怪",
}
HONGGUO_CAT_PAGES = 5
HONGGUO_CAT_PAGE_SIZE = 24
HONGGUO_CAT_INTERVAL = 1.5
#: 单 run 新面孔入库上限（防首日无基线/大换血时一次写爆）；超出记 truncated。
HONGGUO_CAT_NEW_LIMIT = 500
CAT_STATE_SUBDIR = "hongguo_cat"
CAT_STATE_RETENTION_DAYS = 3
_CAT_DETAIL_LINK_RE = re.compile(r"/detail(?:\.html)?\?series_id=([0-9A-Za-z_.-]+)")
_CAT_PATH_PAIRS: tuple[tuple[str, str], ...] = tuple(
    (genre, topic) for genre in HONGGUO_CAT_GENRES for topic in HONGGUO_CAT_TOPICS
)


def cat_slice_path(genre: str, topic: str) -> str:
    """切片路径（不含 query）；只接受注册过的体裁×题材组合。"""
    if genre not in HONGGUO_CAT_GENRES:
        raise ValueError(f"未注册的体裁: {genre}")
    if topic not in HONGGUO_CAT_TOPICS:
        raise ValueError(f"未注册的题材: {topic}")
    return f"/category/{genre}/{topic}"


def cat_slice_url(genre: str, topic: str, page: int) -> str:
    """切片页 URL：路径式 + 仅 `page` 一个参数（robots 允许的唯一形态）。"""
    if not 1 <= page <= HONGGUO_CAT_PAGES:
        raise ValueError(f"页号越界: {page}（本源只抓前 {HONGGUO_CAT_PAGES} 页）")
    url = f"{_HONGGUO_CAT_ROOT}{cat_slice_path(genre, topic)}?page={page}"
    params = {k.lower() for k, _ in parse_qsl(
        urlsplit(url).query, keep_blank_values=True)}
    if params - {"page"}:
        raise ValueError(f"切片 URL 只允许 page 参数: {sorted(params - {'page'})}")
    assert_robots_allowed(url)
    return url


def parse_cat_slice_ids(content: bytes | str) -> list[str]:
    """切片页 HTML → series_id 列表（**保持页面顺序**，rank 依赖它）。

    列表页是 SSR，24 张卡各带一个 `/detail?series_id=` 链接；同一页内重复只算首个。
    不做任何标题/题材猜测：本函数只认链接里的 ID。
    """
    text = content.decode("utf-8", "replace") if isinstance(content, bytes) else content
    seen: set[str] = set()
    out: list[str] = []
    for match in _CAT_DETAIL_LINK_RE.finditer(text):
        sid = match.group(1)
        if sid in seen:
            continue
        seen.add(sid)
        out.append(sid)
    return out


def cat_item_key(genre: str, topic: str, sid: str) -> str:
    """item_key 带上路径：同一部剧出现在多个题材切片时，各算各的「该题材新面孔」。"""
    raw = f"hongguo_cat:{genre}/{topic}:{sid}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def sitemap_prev_crawl_at(state_dir: str | Path, day: date | None) -> str | None:
    """上一次 sitemap 抓取时刻（ISO，带时区）。

    优先读 runs-<day>.json 里的 `fetched_at`（本改动起写入）；没有就退回该文件 mtime
    —— 文件就是抓取时写的，mtime 与实际抓取时刻误差在秒级，足够做 lastmod 的切点。
    """
    if day is None:
        return None
    path = sitemap_meta_path(state_dir, day)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        data = {}
    raw = data.get("fetched_at") if isinstance(data, dict) else None
    if raw:
        try:
            parsed = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.astimezone()
            return parsed.isoformat(timespec="seconds")
        except ValueError:
            pass
    try:
        return datetime.fromtimestamp(path.stat().st_mtime).astimezone().isoformat(
            timespec="seconds"
        )
    except OSError:
        return None


def count_lastmod_since(lastmods: dict[str, str], cutoff: str | None) -> int | None:
    """lastmod 严格晚于切点（字符串比较；两侧都是带时区的 ISO、同一时区偏移）。"""
    if not cutoff:
        return None
    return sum(1 for lm in lastmods.values() if lm and lm > cutoff)


def pick_newest_sitemap_ids(new_ids: Sequence[str], limit: int) -> list[str]:
    """截断时保留**最新**的一批：按 id 降序取前 `limit` 个，返回仍按 id 升序。

    两个坑都实测过（W331/W332）：
    1. 旧实现是 `new_ids[:limit]`，而 `new_ids` 升序 → 落库的永远是最小的 200 个 id，
       也就是最老的回补条目，方向正好相反。
    2. 也不能按 `lastmod` 排序：红果的 lastmod 是**批量写时间戳**，12-18 这批 11,246 个
       新增条目只落在 86 秒内、46 个不同取值（11:21:07–11:22:33），按它排等于在同一个
       批量里随机挑 200 个（实测只能捞到 52 个真新剧候选里的 2 个）。id 号段单调，
       才代表「作品出现的先后」，所以用 id 做排序键。
    """
    if len(new_ids) <= limit:
        return list(new_ids)
    picked = sorted(new_ids, key=_id_sort_key, reverse=True)[:limit]
    return _sorted_ids(picked)


def sitemap_run_note(meta: dict[str, Any]) -> str:
    """sitemap 运行摘要一行（≤512 字符），落 `inspiration_snapshot_runs.error`。

    runs 表没有 meta 列（不改 schema），复用 `error` 列：截断、以及「今天消失多少 ID」
    在库里也必须看得见 —— 只看 `new_ids` 会被窗口轮换/采样抖动骗（W331）。
    """
    prev = meta.get("previous_date") or "-"
    gone = "n/a" if meta.get("removed_ids") is None else meta.get("removed_ids")
    lm = meta.get("new_by_lastmod")
    return (
        f"sitemap total={meta.get('total_ids', 0)} "
        f"new(appeared)={meta.get('new_ids', 0)} "
        f"new(lastmod)={'n/a' if lm is None else lm} "
        f"basis={meta.get('lastmod_basis') or '-'} gone={gone} "
        f"selected={meta.get('selected', 0)} "
        f"truncated={int(bool(meta.get('truncated')))} "
        f"shards={meta.get('ok_shards', 0)}/{meta.get('shard_count', 0)} "
        f"prev={prev} gap={meta.get('gap_days')} "
        f"detail={'challenge' if meta.get('detail_blocked') else 'ok'}"
    )[:512]


def cat_state_base(state_dir: str | Path | None = None) -> Path:
    """状态根目录：默认 `$DATA_DIR/snapshots/hongguo_cat`（不进 git 仓库）。"""
    if state_dir:
        return Path(state_dir)
    return Path(settings.DATA_DIR) / "snapshots" / CAT_STATE_SUBDIR


def cat_slice_state_dir(base: str | Path, genre: str, topic: str) -> Path:
    """每个路径一个独立状态目录（`{genre}__{topic}`），互不覆盖。"""
    return Path(base) / f"{genre}__{topic}"


def cat_run_note(meta: dict[str, Any]) -> str:
    """压成一行运行摘要（≤512 字符），落 `inspiration_snapshot_runs.error`。

    runs 表没有 meta 列（本单不改 schema），只能复用现有 `error` 列；
    完整 per-path meta 另存各路径的 `runs-YYYY-MM-DD.json` 与报告。
    """
    paths = meta.get("path_results") or []
    head = (
        f"cat_slice paths={meta.get('paths_total', 0)} "
        f"ok={meta.get('paths_ok', 0)} fail={meta.get('paths_failed', 0)} "
        f"new={meta.get('new_total', 0)} req={meta.get('requests', 0)} "
        f"elapsed_ms={meta.get('elapsed_ms', 0)} "
        f"404={len(meta.get('page_404') or [])} "
        f"trunc={int(bool(meta.get('truncated')))}"
    )
    parts: list[str] = []
    for item in paths:
        status = {"ok": "ok", "empty": "empty", "failed": "fail"}.get(
            item.get("status"), "fail")
        parts.append(
            f"{item.get('genre')}/{item.get('topic')}:{status},"
            f"{item.get('ids', 0)},{item.get('new', 0)}"
        )
    text = head + "; " + "; ".join(parts) if parts else head
    return text[:512]


async def fetch_hongguo_cat(
    client: httpx.AsyncClient, spec: SourceSpec, *, day: date, timeout: float,
    state_dir: str | Path | None = None,
) -> SourceResult:
    """红果题材切片日差分 runner：12 路径 × 5 页 → 每路径与上一份全集求差。

    失败语义：**单路径失败只影响该路径**（不写状态、不产行），其它路径照常；
    404 表示翻过该切片封顶（page=35 起），记 `page_404` 后立即停该路径的后续页。
    首日没有上一份全集时 0 行（绝不猜），但当天全集仍会落状态，供次日差分。
    """
    started = time.monotonic()
    fetched_at = _fetched_at_now()
    base = cat_state_base(state_dir)
    path_results: list[dict[str, Any]] = []
    state_files: list[dict[str, Any]] = []
    rows: list[SnapshotRow] = []
    requests_made = 0
    new_total = 0
    truncated = False
    http_status: int | None = None
    first_failure: str | None = None

    for genre, topic in _CAT_PATH_PAIRS:
        path = cat_slice_path(genre, topic)
        slice_dir = cat_slice_state_dir(base, genre, topic)
        previous_day, previous_ids, corrupt = find_previous_sitemap_state(
            slice_dir, day, max_back=CAT_STATE_RETENTION_DAYS,
        )
        ids_order: list[str] = []
        rank_map: dict[str, int] = {}
        pages_ok = 0
        page_404: int | None = None
        empty_page: int | None = None
        last_status: int | None = None
        last_page_ids = 0
        failure: str | None = None

        for page in range(1, HONGGUO_CAT_PAGES + 1):
            url = cat_slice_url(genre, topic, page)
            if requests_made:
                await asyncio.sleep(HONGGUO_CAT_INTERVAL)
            requests_made += 1
            try:
                resp = await _safe_get(client, url, headers=spec.headers, timeout=timeout)
            except Exception as e:  # noqa: BLE001 - 单路径失败隔离
                failure = f"请求失败: {type(e).__name__}: {e}"[:200]
                break
            last_status = resp.status_code
            if resp.status_code == 404:
                page_404 = page
                break
            if resp.status_code >= 400:
                failure = f"HTTP {resp.status_code}"
                break
            body = _enforce_size(resp)
            page_ids = parse_cat_slice_ids(body)
            last_page_ids = len(page_ids)
            if not page_ids:
                # 200 但空列表：切片到底了；与 404 一样停，不再翻。
                empty_page = page
                break
            pages_ok += 1
            if http_status is None:
                http_status = resp.status_code
            for offset, sid in enumerate(page_ids):
                if sid in rank_map:
                    continue
                rank_map[sid] = (page - 1) * HONGGUO_CAT_PAGE_SIZE + offset + 1
                ids_order.append(sid)

        if failure:
            if first_failure is None:
                first_failure = f"{genre}/{topic}: {failure}"
            path_results.append({
                "genre": genre, "topic": topic,
                "name": HONGGUO_CAT_TOPIC_NAMES.get(topic, topic),
                "path": path, "status": "failed", "error": failure,
                "pages_ok": pages_ok, "ids": len(ids_order), "new": 0,
                "page_404": page_404, "empty_page": empty_page,
                "previous_date": previous_day.isoformat() if previous_day else None,
                "state_missing": previous_ids is None, "state_corrupt": corrupt,
                "http_status": last_status,
            })
            continue

        new_ids = new_ids_since(ids_order, previous_ids)
        remaining = max(HONGGUO_CAT_NEW_LIMIT - len(rows), 0)
        path_truncated = len(new_ids) > remaining
        selected = new_ids[:remaining]
        truncated = truncated or path_truncated
        new_total += len(new_ids)
        elapsed_ms = int((time.monotonic() - started) * 1000)
        for sid in selected:
            rows.append(_row(
                spec=spec, day=day,
                url=f"{_HONGGUO_CAT_ROOT}/detail?series_id={sid}",
                rank=rank_map.get(sid), list_size=len(ids_order),
                fields={
                    "genre": genre, "topic": topic,
                    "topic_name": HONGGUO_CAT_TOPIC_NAMES.get(topic, topic),
                    "path": path,
                    "detail_url": f"{_HONGGUO_CAT_ROOT}/detail?series_id={sid}",
                    "series_id": sid,
                    "rank_in_slice": rank_map.get(sid),
                    "page": max((rank_map.get(sid, 1) - 1)
                                // HONGGUO_CAT_PAGE_SIZE + 1, 1),
                },
                raw_hash=None, http_status=last_status,
                fetched_at=fetched_at, latency_ms=elapsed_ms,
                key=cat_item_key(genre, topic, sid),
            ))

        # 只有成功抓到的路径才落状态；失败路径不能覆盖旧全集。
        state_files.append({
            "dir": str(slice_dir), "ids": ids_order,
            "meta": {
                "genre": genre, "topic": topic, "path": path,
                "pages_ok": pages_ok, "page_404": page_404,
                "empty_page": empty_page,
            },
        })
        path_results.append({
            "genre": genre, "topic": topic,
            "name": HONGGUO_CAT_TOPIC_NAMES.get(topic, topic),
            "path": path,
            "status": "ok" if pages_ok else "empty",
            "pages_ok": pages_ok,
            # 第 5 页仍是满 24 条 → 该切片后面可能还有，但本源只抓到这 120 名。
            "more_pages_possible": bool(
                pages_ok and page_404 is None and empty_page is None
                and last_page_ids == HONGGUO_CAT_PAGE_SIZE),
            "ids": len(ids_order), "new": len(new_ids),
            "selected": len(selected), "truncated": path_truncated,
            "page_404": page_404, "empty_page": empty_page,
            "previous_date": previous_day.isoformat() if previous_day else None,
            "state_missing": previous_ids is None, "state_corrupt": corrupt,
            "http_status": last_status,
        })

    latency = int((time.monotonic() - started) * 1000)
    ok_count = sum(1 for p in path_results if p["status"] == "ok")
    empty_count = sum(1 for p in path_results if p["status"] == "empty")
    failed_count = sum(1 for p in path_results if p["status"] == "failed")
    meta: dict[str, Any] = {
        "kind": "cat_slice_diff",
        "genres": list(HONGGUO_CAT_GENRES),
        "topics": list(HONGGUO_CAT_TOPICS),
        "pages_per_path": HONGGUO_CAT_PAGES,
        "paths_total": len(_CAT_PATH_PAIRS),
        "paths_ok": ok_count, "paths_empty": empty_count,
        "paths_failed": failed_count,
        "page_404": [
            f"{p['genre']}/{p['topic']}@p{p['page_404']}"
            for p in path_results if p.get("page_404")
        ],
        "new_total": new_total, "selected": len(rows),
        "requests": requests_made, "truncated": truncated,
        "elapsed_ms": latency, "path_results": path_results,
    }
    if failed_count == len(_CAT_PATH_PAIRS):
        return SourceResult(
            source_key=spec.key, status="failed", rows=[], http_status=http_status,
            error=(f"全部 {failed_count} 路径失败: {first_failure or '未知'}")[:500],
            latency_ms=latency, fetched_at=fetched_at,
            url=f"{_HONGGUO_CAT_ROOT}/category/{HONGGUO_CAT_GENRES[0]}",
            snapshot_date=day, meta=meta, state_files=[],
            run_note=cat_run_note(meta), record_key=spec.record_key,
        )
    return SourceResult(
        source_key=spec.key, status="ok" if rows else "empty", rows=rows,
        http_status=http_status, latency_ms=latency, fetched_at=fetched_at,
        url=f"{_HONGGUO_CAT_ROOT}/category/{HONGGUO_CAT_GENRES[0]}",
        snapshot_date=day, meta=meta, state_files=state_files,
        run_note=cat_run_note(meta), record_key=spec.record_key,
    )


def save_cat_sidecars(results: Sequence[SourceResult],
                      *, state_dir: str | Path | None = None) -> list[Path]:
    """**只在 --apply 成功后**落每个路径的状态文件；dry-run/失败绝不动旧状态。

    `state_dir` 只为 CLI 调用对称保留：runner 已把每路径目录解析成绝对/最终路径。
    """
    written: list[Path] = []
    for result in results:
        if result.snapshot_date is None or result.status == "failed":
            continue
        for item in result.state_files or []:
            ids = item.get("ids")
            if ids is None:
                continue
            written.append(save_sitemap_state(
                Path(item["dir"]), result.snapshot_date,
                list(ids), dict(item.get("meta") or {}),
            ))
    return written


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
        # 第 8 源：红果 sitemap 日差分（sitemap 新出现条目 + lastmod 近一日更新）。
        # 因为它是「多请求 + 跨天状态」而不是单页榜单。
        SourceBlueprint("hongguo_sitemap", _HONGGUO_SITEMAP_INDEX, "hongguo",
                        {"User-Agent": _DESKTOP_UA}, None,
                        runner=fetch_hongguo_sitemap,
                        record_key="hongguo_sitemap_new"),
        # 第 9 源：红果「体裁×题材」路径切片日差分（题材级「切片新出现」）。
        # 与 hongguo_sitemap 相互独立：sitemap 看全量 ID 面，本源只看 12 个切片的
        # 前 5 页（120 名/路径）；独立状态、独立入库源名，互不覆盖。
        SourceBlueprint("hongguo_cat", (
            f"{_HONGGUO_CAT_ROOT}/category/{HONGGUO_CAT_GENRES[0]}"
            f"/{HONGGUO_CAT_TOPICS[0]}"
        ), "hongguo", {"User-Agent": _DESKTOP_UA}, None,
            runner=fetch_hongguo_cat,
            record_key="hongguo_cat_new"),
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


def classify_empty_result(
    *, root_bytes: int, boards: list["Board"], rows: list["SnapshotRow"],
    multi_board: bool = False,
) -> tuple[str, bool]:
    """空返回分档（W329）：`(kind, retryable)`；有行返回 `("", False)`。

    - `empty_body`：响应体小到不可能含榜单内容（<`MIN_ROOT_BYTES`）——多是 CDN/风控空壳；
    - `no_boards`：多子榜源（`multi_board`）只抓到入口页本身、一个子榜都没发现
      （`discover` 失败时 `fetch_source` 会退化成 `[Board("", "", root_url)]`，
      页面结构变了就是指这种）——空壳或页面结构变了；
    - `parse_empty`：内容体量正常却解析 0 条——解析器该修（确定性，重试无用）。

    前两档判「疑似临时抖动」→ 重试一次；`parse_empty` 不重试。
    """
    if rows:
        return "", False
    if root_bytes < MIN_ROOT_BYTES:
        return "empty_body", True
    if multi_board and len(boards) <= 1:
        return "no_boards", True
    return "parse_empty", False


async def fetch_source(
    client: httpx.AsyncClient, spec: SourceSpec, *, day: date, timeout: float,
) -> SourceResult:
    """单源采集：多子榜串行抓取；任一子榜失败则整源 failed，不落半批数据。

    W329：空返回不再静默——分 `empty_body` / `no_boards` / `parse_empty` 三档写进
    run 的 error/run_note，并对疑似抖动的那两档重试一次（间隔 ≥`EMPTY_RETRY_DELAY`）。
    解析器问题（`parse_empty`）不重试：那是确定性故障，重试只会多打源站。
    """
    started = time.monotonic()
    fetched_at = _fetched_at_now()
    current_board = ""
    last_status: int | None = None

    async def _attempt() -> dict[str, Any]:
        """一次完整抓取（根页 + 各子榜串行）；返回本次的观测值与行。"""
        nonlocal current_board, last_status
        resp = await _safe_get(client, spec.url, headers=spec.headers, timeout=timeout)
        http_status = resp.status_code
        last_status = http_status
        if http_status >= 400:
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
        shell_boards = 0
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
                last_status = status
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
            if not page_rows and len(body) < SHELL_BOARD_BYTES:
                shell_boards += 1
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
        for row in rows:
            row.latency_ms = int((time.monotonic() - started) * 1000)
        return {
            "rows": rows, "boards": boards, "root_bytes": len(root_body),
            "root_url": root_url, "http_status": http_status,
            "shell_boards": shell_boards,
        }

    try:
        info = await _attempt()
        multi_board = bool(spec.discover)
        kind, retryable = classify_empty_result(
            root_bytes=info["root_bytes"], boards=info["boards"], rows=info["rows"],
            multi_board=multi_board,
        )
        # W423：整源有行、但多个子榜是空壳时也重试一次——否则 status=ok 会把
        # 「大部分子榜静默降级」掩盖成「今天内容就是少」。
        if not retryable and info["rows"] and info["shell_boards"] >= PARTIAL_SHELL_MIN_BOARDS:
            retryable = True
            kind = "partial_shell"
        retried = 0
        if retryable:
            retried = 1
            await asyncio.sleep(EMPTY_RETRY_DELAY)
            info = await _attempt()
            first_kind = kind
            kind, _ = classify_empty_result(
                root_bytes=info["root_bytes"], boards=info["boards"], rows=info["rows"],
                multi_board=multi_board,
            )
            if not kind and info["rows"] and info["shell_boards"] >= PARTIAL_SHELL_MIN_BOARDS:
                kind = "partial_shell"
        else:
            first_kind = kind
        rows = info["rows"]
        latency = int((time.monotonic() - started) * 1000)
        shell_boards = info["shell_boards"]
        note: str | None = None
        if not rows:
            # 空返回必须留痕：以后一眼能分清「空壳 / 没子榜 / 解析器坏了」。
            note = (
                f"empty:{kind or 'unknown'} root_bytes={info['root_bytes']} "
                f"boards={len(info['boards'])} shell_boards={shell_boards} retried={retried} "
                f"http={info['http_status']} elapsed_ms={latency}"
            )[:512]
        elif kind == "partial_shell":
            # 重试后仍有多数字榜是空壳：数据是「部分成功」，不能算 ok 也不能整源丢。
            note = (
                f"partial_shell:boards={len(info['boards'])} shell_boards={shell_boards} "
                f"root_bytes={info['root_bytes']} retried={retried} elapsed_ms={latency}"
            )[:512]
        elif retried:
            note = (
                f"retry_recovered:{first_kind} attempts=2 "
                f"root_bytes={info['root_bytes']} boards={len(info['boards'])} "
                f"shell_boards={shell_boards} "
                f"elapsed_ms={latency}"
            )[:512]
        elif shell_boards:
            # 少量子榜空壳（未到重试门槛）：留痕不重试，避免为个别板多打源站。
            note = (
                f"partial:shell_boards={shell_boards} boards={len(info['boards'])} "
                f"root_bytes={info['root_bytes']} elapsed_ms={latency}"
            )[:512]
        return SourceResult(
            source_key=spec.key, status="ok" if rows else "empty", rows=rows,
            http_status=info["http_status"], latency_ms=latency,
            fetched_at=fetched_at, url=info["root_url"], snapshot_date=day,
            run_note=note,
            meta={
                "boards": len(info["boards"]),
                "root_bytes": info["root_bytes"],
                "shell_boards": shell_boards,
                "retried": retried,
                "empty_kind": kind or None,
            },
        )
    except Exception as e:  # noqa: BLE001 - 单源失败不能影响其它源
        latency = int((time.monotonic() - started) * 1000)
        status = getattr(e, "status", None) or last_status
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
    state_dir: str | Path | None = None,
) -> list[SourceResult]:
    """串行采集全部源；源间至少 `interval` 秒，单源失败不阻塞其它源。

    注册表里带 `runner` 的源（红果 sitemap 日差分）走自己的多请求执行器，
    其余源仍走注入的 `fetcher`（保持测试可替换）。
    """
    specs = build_sources(day, keys=keys)
    own_client = client is None
    client = client or httpx.AsyncClient(follow_redirects=False)
    results: list[SourceResult] = []
    try:
        for idx, spec in enumerate(specs):
            if idx and interval > 0:
                await asyncio.sleep(interval)
            try:
                if spec.runner is not None:
                    result = await spec.runner(
                        client, spec, day=day, timeout=timeout, state_dir=state_dir,
                    )
                else:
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
            source_key=result.db_key,
            snapshot_date=result.snapshot_date,
            status=result.status,
            item_count=result.item_count,
            http_status=result.http_status,
            # 失败保留 error；成功源的「运行元信息一行摘要」也复用这一列
            # （表没有 meta 列且本单不改 schema，见 SourceResult.run_note）。
            error=result.error or result.run_note,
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
                "meta": r.meta,
            }
            for r in results
        ],
    }
