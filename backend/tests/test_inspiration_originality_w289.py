"""W289：原创检索的查询构造与「0 次工具调用」识别。

覆盖三件事：
1. `build_queries` 输出的是短关键词查询（不再是 40–60 字要素长句）；
2. `_call_web_search` 的 instructions / tool_choice 只在本单开启，采源默认不变；
3. 模型不发起 web_search 时记 `no_tool_call` 并重试 1 次，绝不能记成「0 结果」。
"""
import json

import httpx
import pytest

from app.services.inspiration import collect
from app.services.inspiration import originality as orig


def _payload(calls: int, *, urls: int = 3, term: str = "") -> dict:
    output = []
    for i in range(calls):
        output.append({
            "type": "web_search_call",
            "action": {
                "query": term or f"网关实际检索词{i}",
                "sources": [
                    {"type": "url", "url": f"https://example.com/{i}/{j}"}
                    for j in range(urls)
                ],
            },
        })
    # 附带一条正文，模拟「模型直接作答」的情形
    output.append({"type": "message", "content": [{"type": "output_text", "text": "完成"}]})
    return {"output": output}


def _elements(**kw):
    from app.services.inspiration.originality import OriginalityElements
    base = dict(
        title_core="老居民楼拆迁风波中五户人家的烟火气",
        protagonist_identity="老居民楼里的普通水电工，四十岁，单身，照顾瘫痪父亲",
        core_conflict="开发商施压拆迁与邻里利益分歧下，主角想保住房子和街坊不被拆散",
        world_rule="对楼里每户人家的隐秘困境了如指掌，成为唯一能串联起所有人的纽带",
        key_prop="水电工因熟知每户隐秘困境成为串联所有人的纽带",
        unique_combination="对楼里每户人家的隐秘困境了如指掌，成为唯一能串联起所有人的纽带",
        proper_nouns=[], era="", 
    )
    base.update(kw)
    return OriginalityElements(**base)


def _item(**kw):
    base = {"title": "烟火人间", "genre_major": "现实"}
    base.update(kw)
    return base


def test_build_queries_are_short_keywords():
    qs = orig.build_queries(_elements(), _item())
    assert len(qs) == orig.QUERY_COUNT
    texts = [q["query"] for q in qs]
    assert texts[0] == "烟火人间 小说"
    assert len(set(texts)) == len(texts)
    for q in qs:
        t = q["query"]
        # 关键词部分 ≤ 20 字，含「小说/短剧/设定/作品」整体 ≤ 25 字
        assert len(t) <= 25, t
        assert "  " not in t
        # 旧版长句的典型特征：把整段要素原样拼进去
        assert _elements().protagonist_identity not in t
        assert _elements().core_conflict not in t


def test_build_queries_title_query_flags_rename_copy():
    qs = orig.build_queries(_elements(), _item(title="天庭备用功力"))
    assert qs[0]["query"] == "天庭备用功力 小说"


def test_build_queries_dedupe_and_fill():
    # 标题/题材为空时仍给满 6 条，且不重复、不产生空查询或纯「小说」查询
    qs = orig.build_queries(
        _elements(era=""),
        _item(title="", genre_major=""),  # type: ignore[arg-type]
    )
    texts = [q["query"] for q in qs]
    assert len(texts) == orig.QUERY_COUNT
    assert len(set(texts)) == len(texts)
    for t in texts:
        assert len(t) > 4, t
        assert t.split(" ")[0] not in {"小说", "短剧", "设定", "作品"}


@pytest.mark.asyncio
async def test_call_web_search_optional_instructions():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json=_payload(1))

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as c:
        search = {"base_url": "https://gw/v1", "api_key": "k", "model": "m"}
        await collect._call_web_search(c, search, "烟火人间 小说", timeout=5)
        assert "instructions" not in seen["body"]
        assert "tool_choice" not in seen["body"]
        await collect._call_web_search(
            c, search, "烟火人间 小说", timeout=5,
            instructions="必须先调用 web_search", force_search=True,
        )
        assert seen["body"]["instructions"] == "必须先调用 web_search"
        assert seen["body"]["tool_choice"] == "required"
        assert seen["body"]["tools"] == [{"type": "web_search"}]


@pytest.mark.asyncio
async def test_search_candidates_zero_tool_call_is_not_zero_result(monkeypatch):
    monkeypatch.setattr(collect.settings, "INSPIRATION_SEARCH_PROVIDER", "magpie")
    calls = {"n": 0}

    async def fake_call(client, search, query, *, timeout, instructions=None, force_search=False):
        calls["n"] += 1
        return _payload(0)

    monkeypatch.setattr(orig, "_resolve_search_llm", lambda: {"base_url": "x", "api_key": "k", "model": "m"})
    monkeypatch.setattr(orig, "_call_web_search", fake_call)

    queries = orig.build_queries(_elements(), _item())
    res = await orig.search_candidates(queries)

    assert res.no_tool_calls == len(queries)
    assert res.candidates == []
    # 每条查询只重试 1 次 = 6×2 次调用
    assert calls["n"] == len(queries) * 2
    for row, q in zip(res.queries, queries):
        assert row["ok"] is False
        assert row["error"].endswith(":no_tool_call")
        assert row["result_count"] == 0
        assert row["retried"] is True
        assert row["query"] == q["query"]
    assert res.errors and all("no_tool_call" in e for e in res.errors)


@pytest.mark.asyncio
async def test_search_candidates_retry_recovers_and_records_terms(monkeypatch):
    monkeypatch.setattr(collect.settings, "INSPIRATION_SEARCH_PROVIDER", "magpie")
    calls = {"n": 0}

    async def fake_call(client, search, query, *, timeout, instructions=None, force_search=False):
        calls["n"] += 1
        # 第一次不搜，重试后才搜
        return _payload(0 if calls["n"] == 1 else 2, term="改写后的检索词")

    async def fake_enrich(client, urls):
        return [(u, "候选标题", "候选摘要") for u in urls]

    monkeypatch.setattr(orig, "_resolve_search_llm", lambda: {"base_url": "x", "api_key": "k", "model": "m"})
    monkeypatch.setattr(orig, "_call_web_search", fake_call)
    monkeypatch.setattr(orig, "_enrich_urls", fake_enrich)

    res = await orig.search_candidates(orig.build_queries(_elements(), _item())[:1])
    assert res.no_tool_calls == 0
    row = res.queries[0]
    assert row["ok"] is True and row["retried"] is True
    assert row["web_search_calls"] == 2
    assert row["search_terms"] == ["改写后的检索词"]
    assert row["result_count"] > 0


def test_unknown_reason_distinguishes_not_triggered():
    rows = [
        {"layer": "L1", "query": "a", "ok": True, "result_count": 0},
        {"layer": "L1", "query": "b", "ok": False, "result_count": 0},
    ]
    note = orig._unknown_reason(1, rows, planned=6, no_tool_calls=1)
    assert "search_not_triggered=1/2" in note
    assert "zero_result_queries=1/2" in note


def test_candidate_title_strips_site_suffix_for_similarity():
    core = "规则怪谈：我在副本里当管理员"
    same = "规则怪谈：我在副本里当管理员_蛋米粒小说规则怪谈：我在副本里当管理员全部章节列表-QQ阅读"
    other = "规则怪谈：我在精神病院当看门人_第16章 篡改者在线阅读-QQ阅读"
    # 整串直接算只有 0.48，会被 TITLE_RATIO(0.85) 挡在判定之外
    assert orig.title_similarity(core, same) < orig.TITLE_RATIO
    assert orig.title_similarity(
        core, orig.candidate_title(same)) >= orig.TITLE_RATIO
    # 不同作品仍然拉开距离，不能靠清洗把无关作品拉进判定
    assert orig.title_similarity(
        core, orig.candidate_title(other)) < orig.TITLE_RATIO


@pytest.mark.asyncio
async def test_search_candidates_records_raw_url_count_before_cap(monkeypatch):
    monkeypatch.setattr(collect.settings, "INSPIRATION_SEARCH_PROVIDER", "magpie")
    async def fake_call(client, search, query, *, timeout, instructions=None, force_search=False):
        return _payload(1, urls=12)

    async def fake_enrich(client, urls):
        return [(u, "候选标题", "候选摘要") for u in urls]

    monkeypatch.setattr(orig, "_resolve_search_llm", lambda: {"base_url": "x", "api_key": "k", "model": "m"})
    monkeypatch.setattr(orig, "_call_web_search", fake_call)
    monkeypatch.setattr(orig, "_enrich_urls", fake_enrich)

    res = await orig.search_candidates(orig.build_queries(_elements(), _item())[:1])
    row = res.queries[0]
    # 网关实际返回 12 个 URL，代码按 QUERY_TOP_N 截断后入库
    assert row["raw_result_count"] == 12
    assert row["result_count"] == orig.QUERY_TOP_N


def _cand(url, title, excerpt="平台说明"):
    from app.services.inspiration.originality import Candidate
    return Candidate(url=url, title=title, excerpt=excerpt, platform="x")


def test_candidates_for_judge_skips_unrelated_candidates():
    """无关候选不扩送判：只有排名前 2（W292 会抓正文）进判定，第 3 名起不送。"""
    e = _elements()
    cands = [_cand(f"https://x/{i}", f"无关作品{i}") for i in range(5)]
    assert [c.url for c in orig._candidates_for_judge(e, cands)] == [
        "https://x/0", "https://x/1"
    ]


def test_candidates_for_judge_routes_renamed_copy_by_title():
    """改名照搬：标题相似度 0.55 < 旧门槛 0.85，现在必须送判。"""
    e = _elements(title_core="工科状元：金殿复试")
    cand = _cand("https://duanjubaike.org/x", "工科生的金殿复试 - 短剧 - 短剧百科")
    assert orig.title_similarity(e.title_core, orig.candidate_title(cand.title)) < orig.TITLE_RATIO
    assert orig._candidates_for_judge(e, [cand]) == [cand]


def test_candidates_for_judge_routes_same_title_behind_site_suffix():
    """同名作品被站点后缀稀释到 0.48 < 0.85：清洗标题后必须送判。"""
    e = _elements(title_core="老居民楼拆迁风波")
    raw = "老居民楼拆迁风波_第1章在线阅读-QQ阅读"
    assert orig.title_similarity(e.title_core, raw) < orig.TITLE_RATIO
    assert orig._candidates_for_judge(e, [_cand("https://x/t", raw)]) == [
        _cand("https://x/t", raw)
    ]


def test_candidates_for_judge_routes_rich_excerpt_in_top_three():
    """前 3 名 + 有实质简介 -> 送判；第 3 名样例外的样板简介不送（前 2 名照送）。"""
    e = _elements()
    rich = _cand("https://m.maszzb.cn/x",
                 "我的销冠竟然吃不起9块9拼好饭",
                 "我去亏损了三年的分公司视察。一群人在吃299的进口和牛套餐，"
                 "说是公司福利。而业绩第一的销冠，吃着9块9的拼好饭。我问她为什么不"
                 "一起吃和牛。她小声说我并不是正式员工，吃饭不报销，9块9拼好饭对"
                 "我来说也挺贵了。真可笑，我的销冠竟然不是正式员工。")
    thin = _cand("https://book.qq.com/x", "盛夏的诀别_第7章在线阅读-QQ阅读",
                 "QQ阅读提供盛夏的诀别在线阅读服务，想看最新章节请关注QQ阅读。")
    assert orig._excerpt_is_rich(rich) and not orig._excerpt_is_rich(thin)
    # thin 排第 2：W292 起前 2 名一律送判（会抓正文），所以这里也在 wants 里
    assert orig._candidates_for_judge(e, [rich, thin]) == [rich, thin]


def test_candidates_for_judge_skips_boilerplate_beyond_top_two():
    """样板简介在第 3 名不再单独构成送判理由（前 2 名由 W292 正文补强兜住）。"""
    e = _elements()
    thin = [_cand(f"https://book.qq.com/{i}", f"无关{i}",
                  "QQ阅读提供在线阅读服务，想看最新章节请关注QQ阅读。") for i in range(3)]
    assert orig._candidates_for_judge(e, thin) == thin[:2]
