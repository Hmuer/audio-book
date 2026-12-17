"""W292：判定前抓候选正文（≈2000 字）+ URL 去重 + 标题命中扩送判。

覆盖：
1. 正文抽取（去脚本/标签/框架行，只留像正文的行）；
2. 抓取规矩：robots Disallow 放弃、403/429 立即放弃不重试、反爬页放弃、太短退回；
3. 候选按 URL（忽略 query）去重；
4. 路由：标题命中时额外送判第 4–6 名，没有标题命中不扩；
5. 证据构成：抓到正文用 `fulltext`、抓不到退回 `snippet`；quote 只认该候选实际
   证据文本；证据行只落 ≤200 字 quote 与 URL，正文本身不进任何返回结构。
"""
import json

import httpx
import pytest

from app.services.inspiration import collect
from app.services.inspiration import fulltext as ft
from app.services.inspiration import originality as orig


def _elements(**kw):
    base = dict(
        title_core="工科状元：金殿复试",
        protagonist_identity="穿越成状元预备役的工科生",
        core_conflict="被皇帝勒令金殿复试，满朝文武等着看笑话",
        world_rule="用表格核账、数据算河工破局",
        key_prop="一本三百年前的古籍",
        unique_combination="工科生用现代工程手段应付古代科举",
        proper_nouns=[], era="",
    )
    base.update(kw)
    return orig.OriginalityElements(**base)


def _cand(url, title, excerpt="平台说明"):
    return orig.Candidate(url=url, title=title, excerpt=excerpt, platform="x")


@pytest.fixture(autouse=True)
def _reset_fetch_state(monkeypatch):
    # 测试用假域名解析不了：跳过 SSRF 域名校验（该逻辑由 collect 自己的用例覆盖）
    monkeypatch.setattr(collect, "validate_http_url", lambda url: None)
    ft._ROBOTS_CACHE.clear()
    ft._LAST_FETCH_AT = 0.0
    yield
    ft._ROBOTS_CACHE.clear()
    ft._LAST_FETCH_AT = 0.0


# ---------------------------------------------------------------------------
# 正文抽取
# ---------------------------------------------------------------------------

def test_html_to_text_drops_scripts_and_frame_lines():
    raw = (
        "<html><head><style>.a{color:red}</style>"
        "<script>var x=1;function f(){}</script></head><body>"
        "<div>登录</div>"
        '<p class="nav">正文第一段，写得足够长，还带标点。</p>'
        "<p>第二段 &amp; 实体内容，同样够长。</p>"
        "</body></html>"
    )
    text = ft.html_to_text(raw)
    assert "var x" not in text and ".a{color" not in text
    assert "登录" not in text
    assert "正文第一段" in text and "&" in text


def test_content_lines_keeps_prose_and_drops_navigation():
    nav = "首页\n排行\n目录\n登录\n"
    prose = "沈砚的父亲花十万两替他买了个状元，皇帝却要在金銮殿亲自复试。" * 30
    out = ft.content_lines(nav + prose)
    assert "首页" not in out
    assert "沈砚的父亲" in out


def test_content_lines_falls_back_when_filtering_leaves_nothing():
    raw = "\n".join(["第一行", "第二行"] * 120)  # 全部太短，过滤后为空 -> 退回未过滤全文
    assert ft.content_lines(raw) == raw


# ---------------------------------------------------------------------------
# URL 去重
# ---------------------------------------------------------------------------

def test_url_key_ignores_query_fragment_and_trailing_slash():
    assert orig._url_key("https://X.com/a/b/?q=1#f") == orig._url_key("https://x.com/a/b")


def test_dedupe_candidates_keeps_first_per_page():
    first = _cand("https://x.com/p?q=1", "同名作品A")
    second = _cand("https://x.com/p?q=2", "同名作品B")
    other = _cand("https://x.com/q", "另一个候选")
    assert orig.dedupe_candidates([first, second, other]) == [first, other]


# ---------------------------------------------------------------------------
# 抓取规矩
# ---------------------------------------------------------------------------

def _html_client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True)


@pytest.mark.asyncio
async def test_fetch_respects_robots_disallow():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /private\n")
        return httpx.Response(200, text="<p>" + "正文够长的一段。" * 200 + "</p>",
                              headers={"content-type": "text/html"})

    async with _html_client(handler) as client:
        out = await ft.fetch_candidate_text(
            "https://robots.example.com/private/x", client=client, min_interval=0,
        )
    assert out.reason == "robots_disallow"
    assert out.text == ""


@pytest.mark.asyncio
async def test_fetch_403_is_blocked_without_retry():
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        calls["n"] += 1
        return httpx.Response(403, text="forbidden")

    async with _html_client(handler) as client:
        out = await ft.fetch_candidate_text(
            "https://block.example.com/x", client=client, min_interval=0,
        )
    assert out.reason == "fetch_blocked" and out.status == 403
    assert calls["n"] == 1  # 只发一次，不重试


@pytest.mark.asyncio
async def test_fetch_anti_bot_page_is_blocked():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(
            200, text="<html><body>百度安全验证，请稍后重试</body></html>",
            headers={"content-type": "text/html"},
        )

    async with _html_client(handler) as client:
        out = await ft.fetch_candidate_text(
            "https://wall.example.com/x", client=client, min_interval=0,
        )
    assert out.reason == "fetch_blocked"


@pytest.mark.asyncio
async def test_fetch_too_short_falls_back():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(200, text="<p>短</p>", headers={"content-type": "text/html"})

    async with _html_client(handler) as client:
        out = await ft.fetch_candidate_text(
            "https://empty.example.com/x", client=client, min_interval=0,
        )
    assert out.reason == "too_short" and not out.ok


@pytest.mark.asyncio
async def test_fetch_ok_truncates_to_fulltext_chars():
    body = "".join(
        f"第{i}段：主角在雨夜搬进城中村，口袋里只剩两万块钱，他知道必须换个活法。"
        for i in range(60)
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(200, text=f"<p>{body}</p>",
                              headers={"content-type": "text/html"})

    async with _html_client(handler) as client:
        out = await ft.fetch_candidate_text(
            "https://ok.example.com/x", client=client, min_interval=0,
        )
    assert out.ok and out.reason == "ok"
    assert len(out.text) <= ft.FULLTEXT_CHARS
    assert "城中村" in out.text


# ---------------------------------------------------------------------------
# 送判路由 / 证据准备
# ---------------------------------------------------------------------------

def test_route_adds_ranks_4_to_6_when_title_hit():
    e = _elements()
    cands = [
        _cand("https://x/1", "工科生的金殿复试 - 短剧 - 短剧百科"),
        _cand("https://x/2", "无关作品2"),
        _cand("https://x/3", "无关作品3"),
        _cand("https://x/4", "无关作品4"),
        _cand("https://x/5", "无关作品5"),
        _cand("https://x/6", "无关作品6"),
    ]
    wants = orig._candidates_for_judge(e, cands)
    # 标题命中(1) + 前 2 名中的 2 + 标题命中扩送第 4–6 名（3、4、5）
    assert [c.url for c in wants] == [
        "https://x/1", "https://x/2", "https://x/4", "https://x/5", "https://x/6"
    ]


def test_route_does_not_expand_without_title_hit():
    """没有标题命中：只送排名前 2，不扩第 4–6 名。"""
    e = _elements()
    cands = [_cand(f"https://x/{i}", f"无关作品{i}") for i in range(6)]
    assert [c.url for c in orig._candidates_for_judge(e, cands)] == [
        "https://x/0", "https://x/1"
    ]


@pytest.mark.asyncio
async def test_prepare_evidence_upgrades_top_rank_to_fulltext():
    e = _elements()
    title_cand = _cand("https://x/1", "工科生的金殿复试 - 短剧", "平台样板简介")
    others = [_cand(f"https://x/{i}", f"无关作品{i}") for i in (2, 3, 4, 5, 6)]
    usable = [title_cand] + others
    wants = orig._candidates_for_judge(e, usable)
    fetched: list[list[str]] = []

    async def fetcher(urls):
        fetched.append(list(urls))
        return {u: ft.FetchOutcome(u, text="正文" * 800, reason="ok") for u in urls}

    evidence, stats = await orig._prepare_evidence(e, usable, wants, fetcher=fetcher)
    # 只有送判且在「前 2 名 / 标题命中」里的候选抓正文
    assert fetched == [["https://x/1", "https://x/2"]]
    assert evidence["https://x/1"]["evidence"] == orig.EVIDENCE_FULLTEXT
    assert stats["fulltext"] == 2
    assert stats["snippet"] == len(wants) - 2
    # 未抓正文的候选仍然只有摘要证据
    assert evidence["https://x/4"]["evidence"] == orig.EVIDENCE_SNIPPET


@pytest.mark.asyncio
async def test_prepare_evidence_falls_back_when_fetch_blocked():
    e = _elements()
    cand = _cand("https://x/1", "工科生的金殿复试 - 短剧", "摘要里的剧情句，可供引用。")
    usable = [cand]

    async def fetcher(urls):
        return {"https://x/1": ft.FetchOutcome("https://x/1", reason="fetch_blocked")}

    evidence, stats = await orig._prepare_evidence(e, usable, [cand], fetcher=fetcher)
    assert evidence["https://x/1"]["evidence"] == orig.EVIDENCE_SNIPPET
    assert evidence["https://x/1"]["text"] == cand.excerpt
    assert stats["fetch_blocked"] == 1 and stats["snippet"] == 1


# ---------------------------------------------------------------------------
# 逐字校验 / 证据标记
# ---------------------------------------------------------------------------

def _verdict(url, quote, code="E1", risk="high"):
    return orig.JudgeResult(candidates=[orig.HitVerdict(
        url=url, title="", matched_elements=[code],
        evidence=[orig.QuoteItem(element=code, quote=quote)], risk=risk,
    )])


def test_verify_accepts_quote_from_fulltext_and_tags_source():
    cand = _cand("https://x/1", "工科生的金殿复试", "平台样板简介")
    full = "沈砚的父亲花十万两替他买了个状元，皇帝却要在金銮殿亲自复试。"
    quote = "沈砚的父亲花十万两替他买了个状元"
    evidence = {"https://x/1": {"text": full, "evidence": orig.EVIDENCE_FULLTEXT}}
    rows = orig.verify_verdicts(_verdict("https://x/1", quote), [cand], evidence)
    assert rows[0]["matched_elements"] == ["E1"]
    assert rows[0]["evidence_source"] == orig.EVIDENCE_FULLTEXT
    assert rows[0]["evidence"][0]["quote"] == quote


def test_verify_rejects_quote_only_present_in_snippet():
    """证据换成正文后，只在摘要里出现的句子不再算命中（必须逐字来自实际证据）。"""
    cand = _cand("https://x/1", "工科生的金殿复试", "摘要里说他是工科毕业生。")
    full = "沈砚的父亲花十万两替他买了个状元，皇帝却要在金銮殿亲自复试。"
    evidence = {"https://x/1": {"text": full, "evidence": orig.EVIDENCE_FULLTEXT}}
    rows = orig.verify_verdicts(
        _verdict("https://x/1", "摘要里说他是工科毕业生"), [cand], evidence
    )
    assert rows[0]["matched_elements"] == []
    assert rows[0]["evidence"] == []


def test_verify_quote_truncated_without_fulltext_in_row():
    cand = _cand("https://x/1", "工科生的金殿复试", "短摘要")
    long_quote = "沈砚的父亲花十万两替他买了个状元，" * 40
    evidence = {"https://x/1": {"text": long_quote, "evidence": orig.EVIDENCE_FULLTEXT}}
    rows = orig.verify_verdicts(_verdict("https://x/1", long_quote), [cand], evidence)
    stored = rows[0]["evidence"][0]["quote"]
    assert len(stored) <= orig.QUOTE_MAX_CHARS
    # 证据行只放 quote 与 URL，放不下整段正文
    assert "text" not in rows[0] and "沈砚的父亲" * 30 not in json.dumps(rows[0])


def test_judge_prompt_labels_evidence_and_truncates_text():
    cand = _cand("https://x/1", "工科生的金殿复试", "摘要")
    full = "正文段落。" * 800
    prompt = orig._judge_prompt(
        _elements(), [cand], {"https://x/1": {"text": full, "evidence": "fulltext"}}
    )
    payload = json.loads(prompt.split("\n\n", 1)[1])
    row = payload["candidates"][0]
    assert row["evidence"] == "fulltext"
    assert len(row["text"]) == orig.FULLTEXT_CHARS


# ---------------------------------------------------------------------------
# 整条判定链
# ---------------------------------------------------------------------------

class _FakeLLM:
    def __init__(self, results):
        self.results = list(results)
        self.prompts: list[str] = []

    async def chat_structured(self, prompt, schema, **kwargs):
        self.prompts.append(prompt)
        return self.results.pop(0)


@pytest.mark.asyncio
async def test_run_judge_fulltext_evidence_consistent():
    e = _elements()
    cand = _cand("https://x/1", "工科生的金殿复试 - 短剧", "平台样板简介")
    full = "沈砚的父亲花十万两替他买了个状元，皇帝却要在金銮殿亲自复试。" * 20

    async def fetcher(urls):
        return {"https://x/1": ft.FetchOutcome("https://x/1", text=full, reason="ok")}

    verdict = _verdict("https://x/1", "沈砚的父亲花十万两替他买了个状元")
    out = await orig._run_judge(
        e, [cand], llm=_FakeLLM([verdict, verdict]), fetcher=fetcher,
    )
    assert out.inconsistent is False and out.judge_ok is True
    assert out.fetch_stats["fulltext"] == 1
    assert out.verified[0]["evidence_source"] == orig.EVIDENCE_FULLTEXT


@pytest.mark.asyncio
async def test_run_judge_two_passes_disagree_marks_inconsistent():
    e = _elements()
    cand = _cand("https://x/1", "工科生的金殿复试 - 短剧", "平台样板简介")
    full = "沈砚的父亲花十万两替他买了个状元，皇帝却要在金銮殿亲自复试。" * 20

    async def fetcher(urls):
        return {"https://x/1": ft.FetchOutcome("https://x/1", text=full, reason="ok")}

    first = _verdict("https://x/1", "沈砚的父亲花十万两替他买了个状元")
    second = orig.JudgeResult(candidates=[orig.HitVerdict(
        url="https://x/1", matched_elements=[], evidence=[], risk="low",
    )])
    out = await orig._run_judge(e, [cand], llm=_FakeLLM([first, second]), fetcher=fetcher)
    assert out.inconsistent is True and out.error == "judge_inconsistent"


@pytest.mark.asyncio
async def test_run_judge_fetch_failure_keeps_judging_on_snippet():
    e = _elements()
    cand = _cand("https://x/1", "工科生的金殿复试 - 短剧", "摘要里说他是穿越的工科毕业生。")

    async def fetcher(urls):
        return {"https://x/1": ft.FetchOutcome("https://x/1", reason="fetch_blocked")}

    verdict = _verdict("https://x/1", "摘要里说他是穿越的工科毕业生")
    out = await orig._run_judge(
        e, [cand], llm=_FakeLLM([verdict, verdict]), fetcher=fetcher,
    )
    assert out.verified[0]["evidence_source"] == orig.EVIDENCE_SNIPPET
    assert out.verified[0]["matched_elements"] == ["E1"]
    assert out.fetch_stats["fetch_blocked"] == 1
