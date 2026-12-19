"""采集纯函数单测：RSS 解析复用、HTML 解析、magpie web_search 映射、SSRF 校验、摘录截断。"""
from __future__ import annotations

from datetime import UTC, datetime

import pytest

from backend.app.services.inspiration.collect import (
    EXCERPT_LIMIT,
    _assert_public_ip,
    _enrich_urls,
    _fetch_api,
    _truncate,
    extract_search_urls,
    fetch_title_and_description,
    parse_html_signals,
    signals_from_rss_items,
    validate_http_url,
)
from backend.app.services.daily.collect import parse_feed_xml
from backend.app.services.inspiration.types import InspirationError


RSS_XML = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>test</title>
<item><title>【重磅】被宗门除名后我靠养猪成圣</title>
<link>https://example.com/a/1?utm_source=x</link>
<description><![CDATA[<p>这是一段很长的摘录内容，</p>会被截断到三百字。]]></description>
<pubDate>Mon, 06 Dec 2026 10:00:00 GMT</pubDate></item>
<item><title>没有链接的条目</title><description>x</description></item>
</channel></rss>
"""

# magpie /responses 真实返回结构（2026-12-06 实测）：
# output[] 里 type=="web_search_call" 的项，其 action.sources 只有 {type,url}
MAGPIE_PAYLOAD = {
    "output": [
        {"type": "message", "id": "msg_1", "role": "assistant", "status": "completed",
         "content": [{"type": "output_text", "text": "综述正文…"}]},
        {"type": "web_search_call", "id": "ws_1", "status": "completed",
         "action": {"type": "search", "query": "漫剧 爆款 题材",
                    "queries": ["漫剧 爆款 题材"],
                    "sources": [
                        {"type": "url", "url": "https://a.com/1"},
                        {"type": "url", "url": "https://b.com/2"},
                        {"type": "url", "url": "https://a.com/1"},  # 重复 URL
                        {"type": "url", "url": "https://c.com/3"},
                    ]}},
        {"type": "message", "id": "msg_2", "role": "assistant", "status": "completed",
         "content": [{"type": "output_text", "text": "结论…"}]},
    ]
}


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


# ---------------------------------------------------------------------------
# magpie web_search
# ---------------------------------------------------------------------------

def test_extract_search_urls_real_shape():
    urls = extract_search_urls(MAGPIE_PAYLOAD)
    assert urls == ["https://a.com/1", "https://b.com/2", "https://c.com/3"], "去重且只取 web_search_call.sources.url"


def test_extract_search_urls_empty_and_missing_output():
    assert extract_search_urls({}) == []
    assert extract_search_urls({"output": []}) == []
    assert extract_search_urls({"output": [{"type": "message", "content": []}]}) == []
    assert extract_search_urls({"output": [{"type": "web_search_call", "action": {}}]}) == []


class _FakeResp:
    def __init__(self, status_code=200, payload=None, html=b""):
        self.status_code = status_code
        self._payload = payload
        self.content = html
        self.headers: dict = {}

    def json(self):
        return self._payload


class _FakeClient:
    """最小 httpx.AsyncClient 替身：只实现 collect 用到的 post / get。"""

    def __init__(self, post_resp=None, get_html=b""):
        self._post_resp = post_resp if post_resp is not None else _FakeResp()
        self._get_html = get_html
        self.post_calls: list[dict] = []
        self.get_calls: list[str] = []

    async def post(self, url, *, json=None, headers=None, timeout=None):
        self.post_calls.append({"url": url, "json": json, "headers": headers})
        return self._post_resp

    async def get(self, url, *, headers=None, timeout=None, follow_redirects=None):
        self.get_calls.append(url)
        return _FakeResp(status_code=200, html=self._get_html)


HTML_TITLE = (
    b"<html><head><title>\xe6\x9f\x90\xe7\x8e\x84\xe5\xb9\xbb\xe7\x88\x86\xe6\xac\xbe</title>"
    b"<meta name='description' content='\xe4\xb8\x80\xe5\x8f\xa5\xe8\xaf\x9d\xe7\xae\x80\xe4\xbb\x8b'></head></html>"
)


@pytest.mark.asyncio
async def test_fetch_title_and_description(monkeypatch):
    async def _fake_safe_get(client, url, *, headers=None, timeout=None, max_redirects=5):
        return _FakeResp(status_code=200, html=HTML_TITLE)

    import backend.app.services.inspiration.collect as collect
    monkeypatch.setattr(collect, "_safe_get", _fake_safe_get)
    title, desc = await fetch_title_and_description(_FakeClient(), "https://a.com/1")
    assert title == "某玄幻爆款"
    assert desc == "一句话简介"


@pytest.mark.asyncio
async def test_fetch_title_and_description_missing_meta(monkeypatch):
    async def _fake_safe_get(client, url, *, headers=None, timeout=None, max_redirects=5):
        return _FakeResp(status_code=200, html=b"<html><head><title>T</title></head></html>")

    import backend.app.services.inspiration.collect as collect
    monkeypatch.setattr(collect, "_safe_get", _fake_safe_get)
    title, desc = await fetch_title_and_description(_FakeClient(), "https://a.com/1")
    assert title == "T" and desc == ""


def _api_source(**cfg):
    base = {"id": 9, "name": "magpie搜索", "source_type": "api", "url": "https://magpie.example/v1",
            "weight": 1.0, "enabled": True, "config_json": '{"query":"漫剧 爆款 题材","max_results":20}',
            "headers_json": "{}"}
    base.update(cfg)
    return base


@pytest.mark.asyncio
async def test_fetch_api_normal_and_truncation(monkeypatch):
    import backend.app.services.inspiration.collect as collect
    monkeypatch.setattr(collect.settings, "INSPIRATION_SEARCH_PROVIDER", "magpie")

    monkeypatch.setattr(collect, "_resolve_search_llm",
                        lambda: {"base_url": "https://magpie.example/v1", "api_key": "k", "model": "group/book"})
    payload = dict(MAGPIE_PAYLOAD)
    client = _FakeClient(post_resp=_FakeResp(status_code=200, payload=payload), get_html=HTML_TITLE)

    async def _fake_fetch(client, url, *, timeout):
        return "标题", "摘要"
    monkeypatch.setattr(collect, "fetch_title_and_description", _fake_fetch)

    source = _api_source(config_json='{"query":"漫剧 爆款 题材","max_results":2}')
    signals, err = await _fetch_api(client, source, timeout=20.0)
    assert err is None
    assert len(signals) == 2, "max_results=2 截断"
    assert signals[0].url == "https://a.com/1"
    assert signals[0].title == "标题" and signals[0].excerpt == "摘要"
    assert signals[0].source_type == "api" and signals[0].source_name == "magpie搜索"
    # 只发一次搜索请求；最小参数，不带对话参数
    assert len(client.post_calls) == 1
    call = client.post_calls[0]
    assert call["url"] == "https://magpie.example/v1/responses"
    assert call["json"] == {"model": "group/book", "input": "漫剧 爆款 题材",
                            "tools": [{"type": "web_search"}], "max_output_tokens": 1200}
    assert call["headers"]["Authorization"] == "Bearer k"


@pytest.mark.asyncio
async def test_fetch_api_empty_result_is_failure_not_skip(monkeypatch):
    """W139：网关 200 但没有任何 web_search_call → 判失败，不能当「空结果成功」。"""
    import backend.app.services.inspiration.collect as collect
    monkeypatch.setattr(collect.settings, "INSPIRATION_SEARCH_PROVIDER", "magpie")

    monkeypatch.setattr(collect, "_resolve_search_llm",
                        lambda: {"base_url": "https://magpie.example/v1", "api_key": "k", "model": "m"})
    client = _FakeClient(post_resp=_FakeResp(status_code=200, payload={"output": []}))
    with pytest.raises(collect.SourceFetchError) as ei:
        await _fetch_api(client, _api_source(), timeout=120.0)
    assert ei.value.kind == "no_tool_call"
    assert "未执行 web_search" in str(ei.value)


@pytest.mark.asyncio
async def test_fetch_api_query_empty_runs_all_default_queries(monkeypatch):
    """query 为空 → 跑全部 5 个默认查询词，结果合并去重并截断。"""
    import backend.app.services.inspiration.collect as collect

    monkeypatch.setattr(collect.settings, "INSPIRATION_SEARCH_PROVIDER", "magpie")
    import json as _json

    import backend.app.services.inspiration.collect as collect
    from backend.app.core import config as cfgmod

    monkeypatch.setattr(collect, "_resolve_search_llm",
                        lambda: {"base_url": "https://magpie.example/v1", "api_key": "k", "model": "m"})
    monkeypatch.setattr(cfgmod.settings, "INSPIRATION_SEARCH_QUERIES_JSON",
                        _json.dumps(["词1", "词2", "词3", "词4", "词5"], ensure_ascii=False))

    called: list[str] = []

    def _payload(query: str) -> dict:
        # 词1 与词2 返回同一个 URL（去重）；其余各给一个
        idx = {"词1": 1, "词2": 1, "词3": 3, "词4": 4, "词5": 5}[query]
        return {"output": [{"type": "web_search_call", "action": {
            "sources": [{"type": "url", "url": f"https://a.com/{idx}"}]}}]}

    async def _fake_call(client, search, query, *, timeout):
        called.append(query)
        return _payload(query)

    async def _fake_enrich(client, urls):
        return [(u, "标题", "摘要") for u in urls]

    monkeypatch.setattr(collect, "_call_web_search", _fake_call)
    monkeypatch.setattr(collect, "_enrich_urls", _fake_enrich)

    source = _api_source(config_json='{"query":"","max_results":20}')
    signals, err = await _fetch_api(_FakeClient(), source, timeout=20.0)
    assert err is None
    assert called == ["词1", "词2", "词3", "词4", "词5"], "覆盖全部默认查询词"
    # 词1/词2 去重 → 4 条
    assert [s.url for s in signals] == [
        "https://a.com/1", "https://a.com/3", "https://a.com/4", "https://a.com/5",
    ]
    assert all(s.title == "标题" and s.excerpt == "摘要" for s in signals)


@pytest.mark.asyncio
async def test_fetch_api_missing_key_skips(monkeypatch):
    import backend.app.services.inspiration.collect as collect
    monkeypatch.setattr(collect.settings, "INSPIRATION_SEARCH_PROVIDER", "magpie")

    monkeypatch.setattr(collect, "_resolve_search_llm", lambda: None)
    client = _FakeClient()
    signals, err = await _fetch_api(client, _api_source(), timeout=20.0)
    assert signals == [] and err is None
    assert client.post_calls == [], "没有 key 时不应发搜索请求"


@pytest.mark.asyncio
async def test_fetch_api_http_error_raises(monkeypatch):
    import backend.app.services.inspiration.collect as collect
    monkeypatch.setattr(collect.settings, "INSPIRATION_SEARCH_PROVIDER", "magpie")

    monkeypatch.setattr(collect, "_resolve_search_llm",
                        lambda: {"base_url": "https://magpie.example/v1", "api_key": "k", "model": "m"})
    client = _FakeClient(post_resp=_FakeResp(status_code=500, payload={"error": "x"}))
    with pytest.raises(InspirationError) as ei:
        await _fetch_api(client, _api_source(), timeout=20.0)
    assert "500" in str(ei.value)


@pytest.mark.asyncio
async def test_enrich_urls_falls_back_on_failure(monkeypatch):
    """补抓失败/异常 → 回退空标题空摘录，不阻塞。"""
    import backend.app.services.inspiration.collect as collect

    async def _boom(client, url, *, timeout):
        raise RuntimeError("抓不到")

    monkeypatch.setattr(collect, "fetch_title_and_description", _boom)
    results = await _enrich_urls(_FakeClient(), ["https://a.com/1", "https://b.com/2"])
    assert results == [("https://a.com/1", "", ""), ("https://b.com/2", "", "")]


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


# ---------------------------------------------------------------------------
# HTML 榜单来源（起点移动端）与编码解码
# ---------------------------------------------------------------------------

QIDIAN_HTML = """
<html><body><div class="rank-list">
<div class="y-list__item" data-index="0"><!--[--><a href="//m.qidian.com/book/1035420986/" title="玄鉴仙族最新章节在线阅读" class="_bookItem_1i1u2_93"><img src="https://img.example.com/x.png"><div class="_bookItemRight_1i1u2_98"><div class="_topTitle_1i1u2_157"><div class="_ranking_1i1u2_264 _front_1i1u2_313">1</div><h2 class="_title_1i1u2_355" title="月票榜第1位">玄鉴仙族</h2><div><div class="_bookTitleR_1i1u2_162">2.9万月票</div></div></div><p class="_bookDesc_1i1u2_103">陆江仙熬夜猝死，残魂却附在了一面满是裂痕的青灰色铜镜上。</p><p class="_subTitle_1i1u2_406">季越人</p></div></a><!--]--></div>
<div class="y-list__item" data-index="1"><!--[--><a href="//m.qidian.com/book/1050460263/" title="神宠供应商最新章节在线阅读" class="_bookItem_1i1u2_93"><img src="https://img.example.com/x2.png"><div class="_bookItemRight_1i1u2_98"><div class="_topTitle_1i1u2_157"><div class="_ranking_1i1u2_264 _front_1i1u2_313">2</div><h2 class="_title_1i1u2_355" title="月票榜第2位">神宠供应商</h2><div><div class="_bookTitleR_1i1u2_162">2.1万月票</div></div></div><p class="_bookDesc_1i1u2_103">宠物也能成为最强战力。</p><p class="_subTitle_1i1u2_406">作者乙</p></div></a><!--]--></div>
</div></body></html>
"""

QIDIAN_CONFIG = {
    "item_selector": "div.y-list__item",
    "title_selector": 'h2[class*="_title_"]',
    "link_selector": 'a[class*="_bookItem_"]',
    "summary_selector": 'p[class*="_bookDesc_"]',
    "base_url": "https://m.qidian.com",
}


def test_parse_qidian_mobile_rank_with_class_contains_selectors():
    signals = parse_html_signals(
        QIDIAN_HTML, config=QIDIAN_CONFIG, source_id=10, source_name="起点月票榜",
        weight=1.0, fetched_at=datetime.now(UTC),
    )
    assert len(signals) == 2
    assert signals[0].title == "玄鉴仙族"
    assert signals[0].url == "https://m.qidian.com/book/1035420986/"
    assert signals[0].excerpt == "陆江仙熬夜猝死，残魂却附在了一面满是裂痕的青灰色铜镜上。"
    assert signals[1].title == "神宠供应商"
    assert signals[1].url == "https://m.qidian.com/book/1050460263/"
    # 顶层「月票榜」标题不在 item 内，不会被当成书
    assert all(s.source_type == "html" for s in signals)


def test_html_excerpt_truncated_to_300():
    long_desc = "<div class='y-list__item'><a class='_bookItem_x' href='/book/1'><h2 class='_title_x'>书</h2><p class='_bookDesc_x'>" + "长" * 600 + "</p></a></div>"
    signals = parse_html_signals(
        long_desc, config=QIDIAN_CONFIG, source_id=1, source_name="x",
        weight=1.0, fetched_at=datetime.now(UTC),
    )
    assert len(signals[0].excerpt) <= 300


def test_parse_html_bytes_gbk_decoding():
    """GBK/GB18030 页面（晋江类）按实际编码解码，中文不乱码。"""
    html = (
        '<html><head><meta http-equiv="Content-Type" content="text/html; charset=gb18030"></head>'
        '<body><div class="list"><div class="item"><a class="b" href="/book/1">'
        '<h2 class="t">玄鉴仙族</h2><p class="d">简介内容</p></a></div></div></body></html>'
    )
    content = html.encode("gb18030")
    signals = parse_html_signals(
        content,
        config={
            "item_selector": "div.item",
            "title_selector": "h2.t",
            "link_selector": "a.b",
            "summary_selector": "p.d",
            "base_url": "https://example.com",
        },
        source_id=1, source_name="晋江", weight=1.0, fetched_at=datetime.now(UTC),
    )
    assert signals[0].title == "玄鉴仙族"
    assert signals[0].excerpt == "简介内容"


def test_parse_html_bytes_explicit_encoding():
    """Content-Type 头 charset 优先：显式 gb18030 时正确解码。"""
    from backend.app.services.inspiration.collect import decode_html_bytes

    html = '<html><head><meta charset="gbk"></head><body>正文中文</body></html>'
    text = decode_html_bytes(html.encode("gbk"), encoding="gb18030")
    assert "正文中文" in text


# ---------------------------------------------------------------------------
# zongyimi 短剧榜单（两步入口 + 榜单页解析）
# ---------------------------------------------------------------------------

ZONGYIMI_RANK_HTML = """
<ol class="rank-list" aria-label="原生短剧热播榜">
<li class="rank-row">
  <div class="rank-position rank-leading">1</div>
  <div class="rank-poster-wrap"><a class="poster" href="/drama/subject/452026842006/" aria-label="莞城人生的作品资料"></a></div>
  <div class="rank-work">
    <div class="rank-work-title"><h2><a href="/drama/subject/452026842006/">莞城人生</a></h2></div>
    <p class="rank-work-tags">真人AI,现代言情</p>
    <p class="rank-work-summary">二零零五年，陈欢被谈了三年的女友卷走母亲的救命钱。</p>
    <div class="rank-work-facts"><span>137 集</span><span>出品：希希剧场</span></div>
    <a class="rank-detail-link" href="/drama/subject/452026842006/">查看作品资料 →</a>
  </div>
</li>
<li class="rank-row">
  <div class="rank-position rank-leading">2</div>
  <div class="rank-poster-wrap"><a class="poster" href="/drama/subject/518192774082/" aria-label="五十岁宠夫的作品资料"></a></div>
  <div class="rank-work">
    <div class="rank-work-title"><h2><a href="/drama/subject/518192774082/">五十岁宠夫，反骨仔排队喊我妈</a></h2></div>
    <p class="rank-work-tags">女频</p>
    <p class="rank-work-summary">五十岁的她重活一世，决定只宠自己。</p>
    <div class="rank-work-facts"><span>80 集</span><span>出品：XX剧场</span></div>
    <a class="rank-detail-link" href="/drama/subject/518192774082/">查看作品资料 →</a>
  </div>
</li>
</ol>
"""

ZONGYIMI_CONFIG = {
    "entry_url": "https://www.zongyimi.com/drama/rankings/native/",
    "entry_selector": "a.rank-date-card",
    "item_selector": "ol.rank-list li.rank-row",
    "title_selector": "div.rank-work-title h2 a",
    "link_selector": "div.rank-work-title h2 a",
    "summary_selector": "p.rank-work-summary",
    "base_url": "https://www.zongyimi.com",
}


def test_parse_zongyimi_rank_page():
    signals = parse_html_signals(
        ZONGYIMI_RANK_HTML, config=ZONGYIMI_CONFIG, source_id=20,
        source_name="原生短剧热播榜", weight=1.0, fetched_at=datetime.now(UTC),
    )
    assert len(signals) == 2
    assert signals[0].title == "莞城人生"
    assert signals[0].url == "https://www.zongyimi.com/drama/subject/452026842006/"
    assert signals[0].excerpt == "二零零五年，陈欢被谈了三年的女友卷走母亲的救命钱。"
    assert signals[1].title == "五十岁宠夫，反骨仔排队喊我妈"


ZONGYIMI_ENTRY_HTML = """
<div class="rank-date-grid">
  <a class="rank-date-card" href="/drama/rankings/native/2026-12-05/"><div><time datetime="2026-12-05">2026-12-05</time></div></a>
  <a class="rank-date-card" href="/drama/rankings/native/2026-12-04/"></a>
</div>
"""


@pytest.mark.asyncio
async def test_resolve_entry_url_takes_first_card(monkeypatch):
    import backend.app.services.inspiration.collect as collect

    async def _fake_safe_get(client, url, *, headers=None, timeout=None, max_redirects=5):
        assert url == "https://www.zongyimi.com/drama/rankings/native/"
        return _FakeResp(status_code=200, html=ZONGYIMI_ENTRY_HTML.encode("utf-8"))

    monkeypatch.setattr(collect, "_safe_get", _fake_safe_get)
    source = {"url": "https://www.zongyimi.com/drama/rankings/native/", "headers_json": "{}"}
    resolved = await collect._resolve_entry_url(_FakeClient(), source, ZONGYIMI_CONFIG, timeout=20.0)
    assert resolved == "https://www.zongyimi.com/drama/rankings/native/2026-12-05/"


@pytest.mark.asyncio
async def test_resolve_entry_url_falls_back_when_no_match(monkeypatch):
    import backend.app.services.inspiration.collect as collect

    async def _fake_safe_get(client, url, *, headers=None, timeout=None, max_redirects=5):
        return _FakeResp(status_code=200, html="<html><body>没有榜单卡片</body></html>".encode("utf-8"))

    monkeypatch.setattr(collect, "_safe_get", _fake_safe_get)
    source = {"url": "https://www.zongyimi.com/drama/rankings/native/", "headers_json": "{}"}
    resolved = await collect._resolve_entry_url(_FakeClient(), source, ZONGYIMI_CONFIG, timeout=20.0)
    assert resolved == "https://www.zongyimi.com/drama/rankings/native/"


# ---------------------------------------------------------------------------
# W137：api 源独立超时 / 失败类型透传 / web_search 引用后缀清理
# ---------------------------------------------------------------------------

def test_source_fetch_timeout_by_source_type(monkeypatch):
    """api（magpie web_search）走独立 120s；html/rss 仍用基础 20s。"""
    import backend.app.services.inspiration.collect as collect
    from backend.app.core import config as cfgmod

    monkeypatch.setattr(cfgmod.settings, "INSPIRATION_FETCH_TIMEOUT_SECONDS", 20)
    monkeypatch.setattr(cfgmod.settings, "INSPIRATION_API_FETCH_TIMEOUT_SECONDS", 120)

    assert collect.source_fetch_timeout({"source_type": "api"}) == 120.0
    assert collect.source_fetch_timeout({"source_type": "API"}) == 120.0
    assert collect.source_fetch_timeout({"source_type": "html"}) == 20.0
    assert collect.source_fetch_timeout({"source_type": "rss"}) == 20.0
    assert collect.source_fetch_timeout({}) == 20.0, "缺 source_type 按 rss 处理"
    # 可配置性：把 api 超时调小也不能低于基础超时
    assert collect.source_fetch_timeout(
        {"source_type": "api"}, base_timeout=20, api_timeout=5,
    ) == 20.0
    # 调大则生效
    assert collect.source_fetch_timeout(
        {"source_type": "api"}, base_timeout=20, api_timeout=180,
    ) == 180.0


@pytest.mark.asyncio
async def test_collect_sources_assigns_timeout_per_source_type(monkeypatch):
    """collect_sources 逐源取超时：api=120s，html/rss=20s（不是一刀切）。"""
    import backend.app.services.inspiration.collect as collect
    from backend.app.core import config as cfgmod

    monkeypatch.setattr(cfgmod.settings, "INSPIRATION_FETCH_TIMEOUT_SECONDS", 20)
    monkeypatch.setattr(cfgmod.settings, "INSPIRATION_API_FETCH_TIMEOUT_SECONDS", 120)

    seen: dict[int, float] = {}

    async def _fake_fetch(client, source, *, timeout, api_queries=None, day=None):
        seen[source["id"]] = timeout
        return [], None

    monkeypatch.setattr(collect, "_fetch_one", _fake_fetch)
    sources = [
        {"id": 2, "name": "短剧分账题材搜索", "source_type": "api",
         "url": "https://magpie.example/v1/responses", "enabled": True},
        {"id": 4, "name": "起点月票榜", "source_type": "html",
         "url": "https://m.qidian.com/rank/yuepiao/", "enabled": True},
        {"id": 9, "name": "某个 RSS", "source_type": "rss",
         "url": "https://example.com/rss", "enabled": True},
    ]
    await collect.collect_sources(sources)
    assert seen == {2: 120.0, 4: 20.0, 9: 20.0}


@pytest.mark.asyncio
async def test_api_failure_keeps_kind_and_retry_after(monkeypatch):
    """包装「全部查询失败」时必须保留 kind/status/retry_after（否则退避只能记 other）。"""
    import backend.app.services.inspiration.collect as collect
    monkeypatch.setattr(collect.settings, "INSPIRATION_SEARCH_PROVIDER", "magpie")

    monkeypatch.setattr(collect, "_resolve_search_llm",
                        lambda: {"base_url": "https://magpie.example/v1",
                                 "api_key": "k", "model": "m"})

    async def _boom(client, search, query, *, timeout):
        raise collect.SourceFetchError(
            "magpie web_search HTTP 429", kind="http_429", status=429, retry_after=30,
        )

    monkeypatch.setattr(collect, "_call_web_search", _boom)
    with pytest.raises(collect.SourceFetchError) as ei:
        await collect._fetch_api(_FakeClient(), _api_source(), timeout=120.0)
    err = ei.value
    assert err.kind == "http_429"
    assert err.status == 429
    assert err.retry_after == 30
    assert "429" in str(err)


@pytest.mark.asyncio
async def test_fetch_one_reports_timeout_kind_for_api_source(monkeypatch):
    """端到端：api 源 ReadTimeout → 错误字典 kind='timeout'（退避按 timeout 记账）。"""
    import backend.app.services.inspiration.collect as collect
    monkeypatch.setattr(collect.settings, "INSPIRATION_SEARCH_PROVIDER", "magpie")

    monkeypatch.setattr(collect, "_resolve_search_llm",
                        lambda: {"base_url": "https://magpie.example/v1",
                                 "api_key": "k", "model": "m"})

    async def _timeout(client, search, query, *, timeout):
        raise collect.SourceFetchError(
            "magpie web_search 请求失败: ReadTimeout", kind="timeout",
        )

    monkeypatch.setattr(collect, "_call_web_search", _timeout)
    batch, err = await collect._fetch_one(_FakeClient(), _api_source(), timeout=120.0)
    assert batch == []
    assert err is not None
    assert err["kind"] == "timeout"
    assert err["retry_after"] is None
    assert "ReadTimeout" in err["error"]


def test_extract_search_urls_strips_citation_fragment():
    """web_search 结果带 `#1`/`#2` 引用序号：入库前去掉，同一页不同序号应合并。"""
    import backend.app.services.inspiration.collect as collect

    payload = {"output": [{"type": "web_search_call", "action": {"sources": [
        {"type": "url", "url": "https://a.com/x.html#1"},
        {"type": "url", "url": "https://a.com/x.html#3"},
        {"type": "url", "url": "https://b.com/y#section"},
        {"type": "url", "url": "https://c.com/z"},
        {"type": "url", "url": "https://c.com/z#2"},
    ]}}]}
    assert collect.extract_search_urls(payload) == [
        "https://a.com/x.html", "https://b.com/y#section", "https://c.com/z",
    ]


@pytest.mark.asyncio
async def test_fetch_api_urls_are_citation_clean(monkeypatch):
    """_fetch_api 产出的信号 URL 不带 `#N` 后缀。"""
    import backend.app.services.inspiration.collect as collect
    monkeypatch.setattr(collect.settings, "INSPIRATION_SEARCH_PROVIDER", "magpie")

    monkeypatch.setattr(collect, "_resolve_search_llm",
                        lambda: {"base_url": "https://magpie.example/v1",
                                 "api_key": "k", "model": "m"})
    payload = {"output": [{"type": "web_search_call", "action": {"sources": [
        {"type": "url", "url": "https://a.com/1#1"},
        {"type": "url", "url": "https://b.com/2#7"},
    ]}}]}
    client = _FakeClient(post_resp=_FakeResp(status_code=200, payload=payload))

    async def _fake_enrich(client, urls):
        return [(u, "标题", "摘要") for u in urls]

    monkeypatch.setattr(collect, "_enrich_urls", _fake_enrich)
    signals, err = await collect._fetch_api(client, _api_source(), timeout=120.0)
    assert err is None
    assert [s.url for s in signals] == ["https://a.com/1", "https://b.com/2"]


# ---------------------------------------------------------------------------
# W139：区分「未调用工具 / 无来源 / 真抓到了」——不把模型正文当检索结果
# ---------------------------------------------------------------------------

def _magpie_payload(*, calls: int = 1, sources: int = 0, text: str = "") -> dict:
    out: list[dict] = [{"type": "reasoning", "id": "r1", "summary": []}]
    for i in range(calls):
        out.append({
            "type": "web_search_call", "id": f"ws{i}", "status": "completed",
            "action": {
                "type": "search", "query": "q",
                "sources": ([{"type": "url", "url": f"https://x.com/{j}"} for j in range(sources)]
                            if i == 0 else []),
            },
        })
    if text:
        out.append({"type": "message", "id": "m1", "role": "assistant", "status": "completed",
                    "content": [{"type": "output_text", "text": text}]})
    return {"output": out, "usage": {"total_tokens": 1}}


def test_count_web_search_calls_and_assistant_excerpt():
    import backend.app.services.inspiration.collect as collect

    payload = _magpie_payload(calls=2, sources=3, text="搜索工具不可用\n第二行")
    assert collect.count_web_search_calls(payload) == 2
    assert collect.extract_search_urls(payload) == [f"https://x.com/{i}" for i in range(3)]
    excerpt = collect.assistant_text_excerpt(payload)
    assert "搜索工具不可用" in excerpt and "\n" not in excerpt


@pytest.mark.asyncio
async def test_no_web_search_call_is_failure_with_quota_hint(monkeypatch):
    """实测形态：HTTP 200 + 仅 reasoning/message，正文里写着上游配额耗尽。"""
    import backend.app.services.inspiration.collect as collect
    monkeypatch.setattr(collect.settings, "INSPIRATION_SEARCH_PROVIDER", "magpie")

    monkeypatch.setattr(collect, "_resolve_search_llm",
                        lambda: {"base_url": "https://magpie.example/v1", "api_key": "k", "model": "m"})
    hint = "多次检索均未成功：search failed: deepseek/deepseek-flash: out of its allowance until 05:30 UTC+0"
    client = _FakeClient(post_resp=_FakeResp(status_code=200,
                                             payload=_magpie_payload(calls=0, text=hint)))
    with pytest.raises(collect.SourceFetchError) as ei:
        await _fetch_api(client, _api_source(), timeout=120.0)
    err = ei.value
    assert err.kind == "provider_quota", "配额类失败要单独标出，便于运维判断与退避处理"
    assert "未执行 web_search" in str(err)
    assert "out of its allowance" in str(err), "网关侧原因必须带进错误信息（诊断用）"


@pytest.mark.asyncio
async def test_no_tool_call_without_quota_hint(monkeypatch):
    import backend.app.services.inspiration.collect as collect
    monkeypatch.setattr(collect.settings, "INSPIRATION_SEARCH_PROVIDER", "magpie")

    monkeypatch.setattr(collect, "_resolve_search_llm",
                        lambda: {"base_url": "https://magpie.example/v1", "api_key": "k", "model": "m"})
    client = _FakeClient(post_resp=_FakeResp(
        status_code=200, payload=_magpie_payload(calls=0, text="我直接根据已有知识分析。"),
    ))
    with pytest.raises(collect.SourceFetchError) as ei:
        await _fetch_api(client, _api_source(), timeout=120.0)
    assert ei.value.kind == "no_tool_call"
    assert "已有知识" in str(ei.value)


@pytest.mark.asyncio
async def test_search_called_but_no_sources_is_failure(monkeypatch):
    import backend.app.services.inspiration.collect as collect
    monkeypatch.setattr(collect.settings, "INSPIRATION_SEARCH_PROVIDER", "magpie")

    monkeypatch.setattr(collect, "_resolve_search_llm",
                        lambda: {"base_url": "https://magpie.example/v1", "api_key": "k", "model": "m"})
    client = _FakeClient(post_resp=_FakeResp(
        status_code=200, payload=_magpie_payload(calls=1, sources=0, text=""),
    ))
    with pytest.raises(collect.SourceFetchError) as ei:
        await _fetch_api(client, _api_source(), timeout=120.0)
    assert ei.value.kind == "no_sources"
    assert "执行 1 次" in str(ei.value)


@pytest.mark.asyncio
async def test_search_with_sources_is_success(monkeypatch):
    import backend.app.services.inspiration.collect as collect
    monkeypatch.setattr(collect.settings, "INSPIRATION_SEARCH_PROVIDER", "magpie")

    monkeypatch.setattr(collect, "_resolve_search_llm",
                        lambda: {"base_url": "https://magpie.example/v1", "api_key": "k", "model": "m"})
    client = _FakeClient(post_resp=_FakeResp(
        status_code=200, payload=_magpie_payload(calls=1, sources=2),
    ))

    async def _fake_enrich(client, urls):
        return [(u, "标题X", "摘要Y") for u in urls]

    monkeypatch.setattr(collect, "_enrich_urls", _fake_enrich)
    signals, err = await _fetch_api(client, _api_source(), timeout=120.0)
    assert err is None
    assert [s.url for s in signals] == ["https://x.com/0", "https://x.com/1"]
    assert all(s.title == "标题X" and s.excerpt == "摘要Y" for s in signals)
