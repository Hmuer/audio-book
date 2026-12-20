"""W382：SearXNG 检索通道（默认搜索路径）单测。

覆盖：JSON 映射 / fragment 清洗 / 去重 / 排序 / limit / 空结果 / 超时 / 429 /
500 / 坏 JSON / 脏字段，以及两条入口（`collect._fetch_api` 与
`originality.search_candidates`）端到端不补抓、失败分类、空摘要兜底。
"""
from __future__ import annotations

import json

import httpx
import pytest

from backend.app.core import config as cfgmod
from backend.app.services.inspiration import collect
from backend.app.services.inspiration import originality as orig
from backend.app.services.inspiration.searxng import (
    DEFAULT_BLOCKED_DOMAINS,
    SearchHit,
    blocked_domains,
    clean_result_url,
    is_blocked_host,
    language_for_query,
    provider_name,
    searx_search,
    url_key,
)


def _client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _ok(rows) -> httpx.Response:
    return httpx.Response(200, json={"query": "q", "results": rows})


def _row(url: str, title: str = "标题", content: str = "摘要", score: float = 1.0,
         engine: str = "360search") -> dict:
    return {"url": url, "title": title, "content": content, "engine": engine,
            "score": score}


@pytest.fixture(autouse=True)
def _searxng_settings(monkeypatch):
    """默认 provider=searxng + 固定 base_url，避免用例打到真实 127.0.0.1:8080。"""
    monkeypatch.setattr(cfgmod.settings, "INSPIRATION_SEARCH_PROVIDER", "searxng")
    monkeypatch.setattr(cfgmod.settings, "SEARXNG_BASE_URL", "http://searx.test")
    monkeypatch.setattr(cfgmod.settings, "SEARXNG_TIMEOUT_SECONDS", 15)


async def test_searx_search_maps_fields_and_sorts(monkeypatch):
    rows = [
        _row("https://a.com/1#2", title="  A  标题 ", content="摘要一", score=0.4),
        _row("https://b.com/2", title="B", content="", score=2.5, engine="quark"),
        {"url": "https://c.com/3", "title": None, "content": None, "score": "bad"},
    ]
    seen: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _ok(rows)

    hits = await searx_search(_client(handler), "  剑骨焚天 小说  ")
    assert seen[0].url.params["q"] == "剑骨焚天 小说"
    assert seen[0].url.params["format"] == "json"
    assert seen[0].url.params["language"] == "zh-CN"
    assert seen[0].url.params["categories"] == "general"
    # 分数降序：b(2.5) → a(0.4) → c(0.0 容错)
    assert [h.url for h in hits] == ["https://b.com/2", "https://a.com/1", "https://c.com/3"]
    assert hits[1].title == "A 标题"  # 空白折叠
    assert hits[0].snippet == ""
    assert hits[2].score == 0.0 and hits[2].published is None
    assert hits[0].engine == "quark"


async def test_searx_search_filters_broken_urls():
    # W381 实测：SearXNG 上游真的会吐 `http:///go/v1/AZq…`（有路径无主机名）
    rows = [
        _row("http:///go/v1/AZq"),
        _row(""),
        _row("ftp://a.com/x"),
        "not-a-dict",
        _row("https://ok.example.com/1"),
    ]

    async def handler(request: httpx.Request) -> httpx.Response:
        return _ok(rows)

    hits = await searx_search(_client(handler), "q")
    assert [h.url for h in hits] == ["https://ok.example.com/1"]


async def test_searx_search_dedupes_by_url_key():
    rows = [
        _row("https://a.com/book/1?x=1", score=0.5),
        _row("https://a.com/book/1#ref", score=1.5),
    ]

    async def handler(request: httpx.Request) -> httpx.Response:
        return _ok(rows)

    hits = await searx_search(_client(handler), "q")
    assert len(hits) == 1 and hits[0].score == 1.5


async def test_searx_search_limit():
    rows = [_row(f"https://a.com/{i}", score=float(i)) for i in range(10)]

    async def handler(request: httpx.Request) -> httpx.Response:
        return _ok(rows)

    hits = await searx_search(_client(handler), "q", limit=3)
    assert [h.url for h in hits] == ["https://a.com/9", "https://a.com/8", "https://a.com/7"]
    assert await searx_search(_client(handler), "  ") == [], "空查询不打扰实例"
    assert await searx_search(_client(handler), "q", limit=0) == []


async def test_searx_search_empty_results():
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"query": "q", "results": []})

    assert await searx_search(_client(handler), "q") == []


async def test_searx_search_missing_results_key_is_empty():
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"query": "q"})

    assert await searx_search(_client(handler), "q") == []


async def test_searx_search_timeout_kind():
    async def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timeout", request=request)

    with pytest.raises(collect.SourceFetchError) as ei:
        await searx_search(_client(handler), "q")
    assert ei.value.kind == "timeout"


async def test_searx_search_http_500_kind():
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="boom")

    with pytest.raises(collect.SourceFetchError) as ei:
        await searx_search(_client(handler), "q")
    assert ei.value.kind == "http_5xx" and ei.value.status == 500


async def test_searx_search_http_429_retry_after():
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "90"}, text="slow down")

    with pytest.raises(collect.SourceFetchError) as ei:
        await searx_search(_client(handler), "q")
    err = ei.value
    assert err.kind == "http_429" and err.status == 429 and err.retry_after == 90


async def test_searx_search_bad_json_kind():
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>json 格式没开</html>")

    with pytest.raises(collect.SourceFetchError) as ei:
        await searx_search(_client(handler), "q")
    assert ei.value.kind == "json_error"


async def test_searx_search_requires_base_url(monkeypatch):
    monkeypatch.setattr(cfgmod.settings, "SEARXNG_BASE_URL", "")
    with pytest.raises(collect.SourceFetchError) as ei:
        await searx_search(_client(None), "q")
    assert ei.value.kind == "config_error"


def test_provider_name_default_rollback_and_invalid(monkeypatch):
    assert provider_name() == "searxng"
    monkeypatch.setattr(cfgmod.settings, "INSPIRATION_SEARCH_PROVIDER", "magpie")
    assert provider_name() == "magpie", "只有显式 magpie 才回滚旧路"
    monkeypatch.setattr(cfgmod.settings, "INSPIRATION_SEARCH_PROVIDER", "tavily")
    assert provider_name() == "searxng", "非法值不静默回退旧路，按 searxng"
    monkeypatch.setattr(cfgmod.settings, "INSPIRATION_SEARCH_PROVIDER", "")
    assert provider_name() == "searxng"


def test_clean_result_url_cases():
    assert clean_result_url("https://a.com/x#12") == "https://a.com/x"
    assert clean_result_url("https://a.com/x#section") == "https://a.com/x#section"
    assert clean_result_url("a.com/x") == "https://a.com/x"
    assert clean_result_url("//a.com/x") == "https://a.com/x"
    for bad in ("", "   ", "http:///go/v1/x", "javascript:alert(1)", "ftp://a.com/x",
                "https:///nohost"):
        assert clean_result_url(bad) == ""


def test_url_key_parity_with_originality():
    for url in (
        "https://www.a.com/book/1?x=1",
        "http://a.com/book/1/#ref",
        "//a.com/x",
        "a.com/x",
        "https://a.com/x/",
    ):
        assert url_key(url) == orig._url_key(url), url


def _api_source(config_json: str) -> dict:
    return {"id": 9, "name": "SearXNG 搜索", "type": "api", "weight": 1.0,
            "enabled": True, "config_json": config_json, "headers_json": "{}"}


async def test_fetch_api_searx_end_to_end(monkeypatch):
    """api 源：直接用返回的 title/content 入库，不再逐 URL 补抓。"""
    async def _boom(*a, **k):
        raise AssertionError("searxng 通道不应调用 _enrich_urls")

    monkeypatch.setattr(collect, "_enrich_urls", _boom)
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.params["q"])
        return _ok([
            _row("https://www.lanrentingshu.com/book/88031533",
                 title="剑骨焚天有声小说全集（共127集）",
                 content="身负剑骨的少年苏斩遭退婚蒙冤，踏上修仙之路。"),
            _row("https://example.com/b", title="第二条", content=""),
        ])

    source = _api_source('{"query":"剑骨焚天 小说","max_results":2}')
    signals, err = await collect._fetch_api(_client(handler), source, timeout=120.0)
    assert err is None and len(signals) == 2
    assert calls == ["剑骨焚天 小说"], "config.query 单次使用"
    assert signals[0].title == "剑骨焚天有声小说全集（共127集）"
    assert signals[0].excerpt.startswith("身负剑骨的少年苏斩")
    assert signals[0].meta_json["query"] == "剑骨焚天 小说"
    assert signals[0].meta_json["source_kind"] == "search"
    assert signals[0].meta_json["audience_channel"] == "web_search"
    assert signals[0].source_type == "api"


async def test_fetch_api_searx_records_query_per_row(monkeypatch):
    async def handler(request: httpx.Request) -> httpx.Response:
        return _ok([_row(f"https://a.com/{request.url.params['q']}")])

    source = _api_source('{"query":"","max_results":5}')
    signals, _ = await collect._fetch_api(_client(handler), source, timeout=120.0)
    assert len(signals) == 5
    assert all(s.meta_json["query"] for s in signals)


async def test_fetch_api_searx_no_results_raises():
    async def handler(request: httpx.Request) -> httpx.Response:
        return _ok([])

    with pytest.raises(collect.SourceFetchError) as ei:
        await collect._fetch_api(
            _client(handler), _api_source('{"query":"冷门词","max_results":5}'),
            timeout=120.0,
        )
    assert ei.value.kind == "no_results"


async def test_fetch_api_searx_http_error_raises():
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="boom")

    with pytest.raises(collect.SourceFetchError) as ei:
        await collect._fetch_api(
            _client(handler), _api_source('{"query":"词","max_results":5}'),
            timeout=120.0,
        )
    assert ei.value.kind == "http_5xx" and ei.value.status == 500


def _queries(n: int = 2) -> list[dict]:
    return [{"layer": f"L{i + 1}", "kind": "title", "query": f"查询{i + 1}"}
            for i in range(n)]


async def test_search_candidates_searx_end_to_end(monkeypatch):
    async def _boom(*a, **k):
        raise AssertionError("有摘要时不应补抓")

    monkeypatch.setattr(orig, "_enrich_urls", _boom)

    async def handler(request: httpx.Request) -> httpx.Response:
        q = request.url.params["q"]
        return _ok([
            _row(f"https://x.com/{q}/a", title=f"{q} 标题A", content=f"{q} 摘要A"),
            _row(f"https://x.com/{q}/b", title=f"{q} 标题B", content=f"{q} 摘要B"),
        ])

    res = await orig.search_candidates(_queries(2), client=_client(handler))
    assert len(res.candidates) == 4
    assert all(c.title and c.excerpt for c in res.candidates)
    assert [c.query_layer for c in res.candidates] == ["L1", "L2", "L1", "L2"]
    assert res.errors == [] and res.no_tool_calls == 0
    assert len(res.queries) == 2
    for row in res.queries:
        assert row["ok"] is True and row["result_count"] == 2
        assert row["web_search_calls"] == 0 and row["tokens"] == 0
        assert row["search_terms"] == [] and row["retried"] is False
        assert isinstance(row["latency_ms"], int) and row["latency_ms"] >= 0


async def test_search_candidates_searx_round_robin_caps(monkeypatch):
    async def handler(request: httpx.Request) -> httpx.Response:
        q = request.url.params["q"]
        return _ok([_row(f"https://x.com/{q}/{i}", title=f"{q}-{i}", content="摘要")
                    for i in range(orig.QUERY_TOP_N)])

    res = await orig.search_candidates(_queries(3), client=_client(handler))
    assert len(res.candidates) == orig.CANDIDATE_LIMIT
    # 轮转：前 CANDIDATE_LIMIT 条里每个查询都有代表
    assert {c.query_layer for c in res.candidates} == {"L1", "L2", "L3"}


async def test_search_candidates_searx_enriches_empty_content(monkeypatch):
    enriched_calls: list[list[str]] = []

    async def _fake_enrich(client, urls):
        enriched_calls.append(list(urls))
        return [(u, "补抓标题", "补抓摘要") for u in urls]

    monkeypatch.setattr(orig, "_enrich_urls", _fake_enrich)

    async def handler(request: httpx.Request) -> httpx.Response:
        return _ok([_row("https://x.com/empty", title="", content="")])

    res = await orig.search_candidates(
        [{"layer": "L1", "query": "q"}], client=_client(handler),
    )
    assert enriched_calls == [["https://x.com/empty"]]
    assert len(res.candidates) == 1
    assert res.candidates[0].title == "补抓标题"
    assert res.candidates[0].excerpt == "补抓摘要"


async def test_search_candidates_searx_failure_records_error():
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="down")

    res = await orig.search_candidates(_queries(2), client=_client(handler))
    assert res.candidates == []
    assert len(res.errors) == 2 and "503" in res.errors[0]
    assert res.no_tool_calls == 0, "no_tool_call 是 magpie 专属语义"
    assert all(row["ok"] is False and row["error"] for row in res.queries)


async def test_search_candidates_searx_no_summary_candidate_kept(monkeypatch):
    """标题有、摘要补抓也失败 → 候选保留（专名查重可用），但 usable 判定在调用方。"""
    async def _fake_enrich(client, urls):
        return [(u, "", "") for u in urls]

    monkeypatch.setattr(orig, "_enrich_urls", _fake_enrich)

    async def handler(request: httpx.Request) -> httpx.Response:
        return _ok([_row("https://x.com/t", title="只有标题", content="")])

    res = await orig.search_candidates(
        [{"layer": "L1", "query": "q"}], client=_client(handler),
    )
    assert len(res.candidates) == 1
    assert res.candidates[0].excerpt == ""


async def test_fetch_api_searx_unexpected_error_isolates_query(monkeypatch):
    """单查询抛非 InspirationError 时：包成来源级失败，其它查询结果照常返回。"""
    real = collect.searx_search

    async def flaky(client, query, **kwargs):
        if query == "炸":
            raise ValueError("boom")
        return await real(client, query, **kwargs)

    monkeypatch.setattr(collect, "searx_search", flaky)

    async def handler(request: httpx.Request) -> httpx.Response:
        return _ok([_row(f"https://a.com/{request.url.params['q']}", title="t")])

    source = _api_source('{"query":"","max_results":5}')
    monkeypatch.setattr(collect.settings, "INSPIRATION_SEARCH_QUERIES_JSON",
                        '["炸", "好词"]')
    signals, _ = await collect._fetch_api(_client(handler), source, timeout=120.0)
    assert len(signals) == 1, "好词那条仍要入库"
    assert "好词" in (signals[0].meta_json["query"] or "")


async def test_fetch_api_searx_unexpected_error_all_queries_raises(monkeypatch):
    """所有查询都是非预期异常 → 来源级失败，kind 走 _exception_kind（不是空结果）。"""
    async def boom(client, query, **kwargs):
        raise ValueError("boom")

    monkeypatch.setattr(collect, "searx_search", boom)
    monkeypatch.setattr(collect.settings, "INSPIRATION_SEARCH_QUERIES_JSON", '["炸"]')

    with pytest.raises(collect.SourceFetchError) as ei:
        await collect._fetch_api(
            _client(lambda r: _ok([])), _api_source('{"query":"","max_results":5}'),
            timeout=120.0,
        )
    assert ei.value.kind == "other"


# ---------------------------------------------------------------------------
# W423：查询语言（英文专名不要按中文语料排序）
# ---------------------------------------------------------------------------

def test_language_for_query_cjk_vs_english(monkeypatch):
    monkeypatch.setattr(cfgmod.settings, "SEARXNG_LANGUAGE", "zh-CN")
    assert language_for_query("起点 军事 月票榜 近7天") == "zh-CN"
    assert language_for_query("Re:Zero 第二季 动画化") == "zh-CN"
    assert language_for_query("Squid Game season 3") == "en"
    assert language_for_query("Genshin Impact revenue 2026") == "en"
    assert language_for_query("") == "en"


def test_language_for_query_honours_configured_language(monkeypatch):
    monkeypatch.setattr(cfgmod.settings, "SEARXNG_LANGUAGE", "zh-Hant")
    assert language_for_query("斗罗大陆 动画") == "zh-Hant"


async def test_searx_search_sends_language_by_query_content():
    seen: list[dict] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(dict(request.url.params))
        return _ok([_row("https://a.com/1")])

    await searx_search(_client(handler), "Squid Game season 3")
    await searx_search(_client(handler), "起点 军事 月票榜")
    await searx_search(_client(handler), "Squid Game", language="all")
    assert [p["language"] for p in seen] == ["en", "zh-CN", "all"]


# ---------------------------------------------------------------------------
# W423：垃圾域名拉黑（默认名单 / 配置覆盖 / 关闭 / 子域 / 先剔除再截断）
# ---------------------------------------------------------------------------

def test_blocked_domains_default_and_settings_override(monkeypatch):
    monkeypatch.setattr(cfgmod.settings, "SEARXNG_BLOCKED_DOMAINS", "")
    assert blocked_domains() is DEFAULT_BLOCKED_DOMAINS or blocked_domains() == DEFAULT_BLOCKED_DOMAINS
    assert "thisav02.com" in blocked_domains()
    assert "bing.com" in blocked_domains()
    # 真实内容源绝不能在默认名单里
    for keep in ("qidian.com", "qimao.com", "fanqienovel.com", "jjwxc.net",
                 "douyin.com", "toutiao.com", "youtube.com", "daosearch.io"):
        assert keep not in blocked_domains()

    monkeypatch.setattr(
        cfgmod.settings, "SEARXNG_BLOCKED_DOMAINS",
        " Foo.Example:8443/path , bar.example ;https://baz.example/x",
    )
    assert blocked_domains() == ("foo.example", "bar.example", "baz.example")

    monkeypatch.setattr(cfgmod.settings, "SEARXNG_BLOCKED_DOMAINS", "none")
    assert blocked_domains() == ()


def test_is_blocked_host_subdomain_case_and_lookalike():
    assert is_blocked_host("dyhs8.fit", ("dyhs8.fit",))
    assert is_blocked_host("x.dyhs8.fit", ("dyhs8.fit",)), "子域要命中"
    assert is_blocked_host("DYHS8.FIT", ("dyhs8.fit",)), "大小写不敏感"
    assert not is_blocked_host("dyhs8.fit.evil.com", ("dyhs8.fit",)), "后缀拼接不能误伤"
    assert not is_blocked_host("qidian.com", ("dyhs8.fit",))
    assert not is_blocked_host(None, ("dyhs8.fit",))
    assert not is_blocked_host("", ("dyhs8.fit",))


async def test_searx_search_drops_blocked_domains_before_cap(monkeypatch):
    """垃圾站在截断前剔除：被拉黑的高分结果不能白占 limit 名额。"""
    monkeypatch.setattr(cfgmod.settings, "SEARXNG_BLOCKED_DOMAINS", "")
    rows = [
        _row("https://www.thisav02.com/a", title="垃圾", score=9.0),
        _row("https://d1gzkfbv62hj5e.cloudfront.net/b", title="壳", score=8.5),
        _row("https://www.bing.com/search?q=x", title="Search - Microsoft Bing", score=8.0),
        _row("https://www.qidian.com/book/1", title="起点书", score=7.0),
        _row("https://www.qimao.com/x", title="七猫书", score=6.0),
    ]

    async def handler(request: httpx.Request) -> httpx.Response:
        return _ok(rows)

    hits = await searx_search(_client(handler), "起点 军事 月票榜", limit=2)
    assert [h.url for h in hits] == [
        "https://www.qidian.com/book/1", "https://www.qimao.com/x",
    ]


async def test_searx_search_blocklist_can_be_disabled(monkeypatch):
    monkeypatch.setattr(cfgmod.settings, "SEARXNG_BLOCKED_DOMAINS", "none")
    rows = [_row("https://www.thisav02.com/a", score=3.0),
            _row("https://www.qidian.com/book/1", score=2.0)]

    async def handler(request: httpx.Request) -> httpx.Response:
        return _ok(rows)

    hits = await searx_search(_client(handler), "起点", limit=2)
    assert [h.url for h in hits] == [
        "https://www.thisav02.com/a", "https://www.qidian.com/book/1",
    ]
