"""采集纯函数单测：RSS 解析复用、HTML 解析、API 映射、SSRF 校验、摘录截断。"""
from __future__ import annotations

from datetime import UTC, datetime

import pytest

from backend.app.services.inspiration.collect import (
    EXCERPT_LIMIT,
    _assert_public_ip,
    _truncate,
    parse_html_signals,
    signals_from_bocha,
    signals_from_rss_items,
    signals_from_tavily,
    validate_http_url,
)
from backend.app.services.daily.collect import parse_feed_xml


RSS_XML = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>test</title>
<item><title>【重磅】被宗门除名后我靠养猪成圣</title>
<link>https://example.com/a/1?utm_source=x</link>
<description><![CDATA[<p>这是一段很长的摘录内容，</p>会被截断到三百字。]]></description>
<pubDate>Mon, 06 Dec 2026 10:00:00 GMT</pubDate></item>
<item><title>没有链接的条目</title><description>x</description></item>
</channel></rss>
"""


def test_truncate_limits_excerpt():
    assert len(_truncate("长" * 1000)) == EXCERPT_LIMIT
    assert _truncate("  a  b  ") == "a b"


def test_rss_parse_reuses_daily_and_truncates():
    items = parse_feed_xml(RSS_XML.encode("utf-8"), "测试源")
    assert len(items) == 1, "无 title/link 的条目应被丢弃"
    signals = signals_from_rss_items(
        items, source_id=7, source_name="测试源", source_type="rss",
        weight=1.0, fetched_at=datetime.now(UTC),
    )
    assert len(signals) == 1
    s = signals[0]
    assert s.source_id == 7
    assert "宗门" in s.title
    assert len(s.excerpt) <= EXCERPT_LIMIT
    assert s.published is not None


def test_html_parse_selectors():
    html = """
    <html><body>
      <ul class="list">
        <li>
          <a class="title" href="/book/1">某玄幻爆款</a>
          <span class="date">2026-12-06</span>
          <p class="intro">一句话简介内容。</p>
        </li>
        <li>
          <a class="title" href="/book/2">第二本</a>
          <span class="date">2026-12-05</span>
          <!-- 无 summary_selector 命中则回退条目文本 -->
        </li>
      </ul>
    </body></html>
    """
    signals = parse_html_signals(
        html,
        config={
            "item_selector": "ul.list li",
            "title_selector": "a.title",
            "link_selector": "a.title",
            "date_selector": "span.date",
            "summary_selector": "p.intro",
            "base_url": "https://example.com",
        },
        source_id=1, source_name="榜单", weight=1.0, fetched_at=datetime.now(UTC),
    )
    assert len(signals) == 2
    assert signals[0].url == "https://example.com/book/1"
    assert signals[0].excerpt == "一句话简介内容。"
    # 第二条：summary_selector 未命中，回退条目文本（含标题，去掉 title 后非空）
    assert signals[1].url == "https://example.com/book/2"


def test_html_missing_item_selector_raises():
    with pytest.raises(Exception):
        parse_html_signals(
            "<html></html>", config={}, source_id=1, source_name="x",
            weight=1.0, fetched_at=datetime.now(UTC),
        )


def test_tavily_mapping():
    signals = signals_from_tavily(
        {"results": [
            {"title": "A", "url": "https://a.com", "content": "摘要内容", "published_date": "2026-12-06T00:00:00Z"},
            {"title": "", "url": "https://b.com", "content": ""},
        ]},
        source_id=9, source_name="tavily", weight=1.0, fetched_at=datetime.now(UTC),
    )
    assert len(signals) == 1
    assert signals[0].url == "https://a.com"
    assert signals[0].excerpt == "摘要内容"


def test_bocha_mapping():
    signals = signals_from_bocha(
        {"data": {"webPages": {"value": [
            {"name": "B", "url": "https://b.com", "snippet": "片段"},
        ]}}},
        source_id=9, source_name="bocha", weight=1.0, fetched_at=datetime.now(UTC),
    )
    assert len(signals) == 1
    assert signals[0].title == "B"
    assert signals[0].excerpt == "片段"


def test_ssrf_rejects_private_and_loopback():
    for bad in ("127.0.0.1", "10.0.0.1", "192.168.1.1", "169.254.1.1", "0.0.0.0"):
        with pytest.raises(Exception):
            _assert_public_ip(bad)
    with pytest.raises(Exception):
        validate_http_url("http://127.0.0.1/x")
    with pytest.raises(Exception):
        validate_http_url("ftp://example.com/x")
    # 公网 IP 字面量应通过（不触发 DNS）
    _assert_public_ip("8.8.8.8")
