"""W447：原创链路的输出预算 + 截断升档。

事故：12-31 05:03 新灵感 #54《拆开傀儡，当众认回这双手》的要素抽取
`[LLM] TRUNCATED model=group/book schema=OriginalityElements max_tokens=1200
tok_c=1200 resp_chars=298` → `extract_failed` → 整条检查 `unknown`。
1200 token 被 reasoning 吃满，六要素 JSON 只有几百字符却写不出来。

覆盖：
1. 抽取器预算 4000；截断升档 8000 后成功；两次截断才回退本地要素；
2. 判定器预算 2000+200*n；截断升档到 max(6000, 2*base)；两次截断 → judge_failed；
3. 端到端：抽取第一次截断、升档成功后，check_item_originality 不再落 unknown。
"""
from __future__ import annotations

import logging
from datetime import UTC, datetime

import pytest

from backend.app.ai.base import LLMTruncatedError
from backend.app.db.session import get_session_factory, init_db
from backend.app.services.inspiration import originality as orig
from backend.app.services.inspiration.originality import (
    Candidate,
    JudgeResult,
    OriginalityElements,
    SearchResult,
    check_item_originality,
    extract_elements,
    _judge_once,
)

_SAMPLE = {
    "title_core": "傀儡师当众拆开傀儡认回自己的手",
    "protagonist_identity": "被拐卖十年的傀儡匠人，靠刻木纹记自己的手",
    "core_conflict": "主家要她永远当傀儡替身，她在寿宴上拆开傀儡认回手",
    "world_rule": "木偶替身必须刻主家的名字，刻自己的手纹就脱离控制",
    "key_prop": "一只刻着旧手纹的木傀儡",
    "unique_combination": "被拐十年来的人用木傀儡当替身，当众拆开认回身份",
    "proper_nouns": ["柳家班"],
    "era": "",
}


def _trunc(max_tokens: int) -> LLMTruncatedError:
    return LLMTruncatedError(max_tokens=max_tokens, resp_chars=298,
                             tokens_in=734, tokens_out=max_tokens)


class _FakeLLM:
    """按调用顺序返回结果的假 LLM，记录每次 max_tokens 与 schema。"""

    def __init__(self, outcomes: list):
        self.outcomes = list(outcomes)
        self.calls: list[dict] = []

    async def chat_structured(self, prompt, schema, **kwargs):
        self.calls.append({"schema": schema, "max_tokens": kwargs.get("max_tokens"),
                           "prompt": prompt})
        out = self.outcomes.pop(0) if self.outcomes else {"candidates": []}
        if isinstance(out, Exception):
            raise out
        if schema is OriginalityElements:
            return OriginalityElements(**out)
        return JudgeResult(**out) if isinstance(out, dict) else out


def _item(**kw):
    base = {"id": 54, "title": "拆开傀儡，当众认回这双手",
            "logline": "她当了十年傀儡替身，寿宴上拆开木偶认回自己的手。", "genre_major": "古装"}
    base.update(kw)
    return base


def _candidates(n: int = 3) -> list[Candidate]:
    return [
        Candidate(url=f"https://example.com/c{i}",
                  title=f"替身木偶 第{i}章",
                  excerpt=("傀儡替身被主家养十年，寿宴上拆开木偶认回手纹；"
                           "木偶刻着主家的名字，刻自己的手纹才能脱离控制，"
                           "她在众人面前认回了自己的身份与名字。") ,
                  query_layer="L1")
        for i in range(n)
    ]


# ------------------------------------------------------------------ 抽取器

@pytest.mark.asyncio
async def test_extract_uses_4000_budget():
    fake = _FakeLLM([_SAMPLE])
    elements, err = await extract_elements(_item(), llm=fake)
    assert err == ""
    assert [c["max_tokens"] for c in fake.calls] == [orig.EXTRACT_MAX_TOKENS]
    assert orig.EXTRACT_MAX_TOKENS == 4000
    assert elements.title_core == _SAMPLE["title_core"]


@pytest.mark.asyncio
async def test_extract_truncated_once_escalates_to_8000(caplog):
    fake = _FakeLLM([_trunc(1200), _SAMPLE])
    with caplog.at_level(logging.WARNING):
        elements, err = await extract_elements(_item(), llm=fake)
    assert err == ""
    assert [c["max_tokens"] for c in fake.calls] == [4000, 8000]
    assert elements.title_core == _SAMPLE["title_core"]
    assert any("升档到 8000" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_extract_truncated_twice_falls_back_to_local():
    fake = _FakeLLM([_trunc(1200), _trunc(8000)])
    elements, err = await extract_elements(_item(), llm=fake)
    # 两次都截断才走原回退：本地要素 + extract_failed（调用方据此落 unknown）
    assert [c["max_tokens"] for c in fake.calls] == [4000, 8000]
    assert err.startswith("extract_failed:LLMTruncatedError")
    assert isinstance(elements, OriginalityElements)


# ------------------------------------------------------------------ 判定器

@pytest.mark.asyncio
async def test_judge_budget_scales_with_candidates():
    fake = _FakeLLM([{"candidates": []}])
    cands = _candidates(2)
    await _judge_once(OriginalityElements(**_SAMPLE), cands, fake)
    assert [c["max_tokens"] for c in fake.calls] == [2400]


@pytest.mark.asyncio
async def test_judge_truncated_once_escalates_to_ceiling(caplog):
    fake = _FakeLLM([_trunc(2400), {"candidates": []}])
    cands = _candidates(2)
    with caplog.at_level(logging.WARNING):
        out = await _judge_once(OriginalityElements(**_SAMPLE), cands, fake)
    assert isinstance(out, JudgeResult)
    assert [c["max_tokens"] for c in fake.calls] == [2400, 6000]
    assert any("升档到 6000" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_judge_truncated_twice_reports_failure():
    fake = _FakeLLM([_trunc(2400), _trunc(6000)])
    with pytest.raises(LLMTruncatedError):
        await _judge_once(OriginalityElements(**_SAMPLE), _candidates(2), fake)
    assert [c["max_tokens"] for c in fake.calls] == [2400, 6000]


# ------------------------------------------------------------------ 端到端

def _now():
    return datetime.now(UTC).replace(tzinfo=None)


@pytest.fixture(autouse=True)
def _gate_on(monkeypatch):
    from backend.app.core import config as cfgmod
    monkeypatch.setattr(cfgmod.settings, "ORIGINALITY_GATE_ENABLED", True)


@pytest.mark.asyncio
async def test_extract_escalation_keeps_check_out_of_unknown():
    """抽取第一次截断、升档成功后，闸门应给出结论（不再因截断落 unknown）。"""
    await init_db()
    async with get_session_factory()() as s:
        from backend.app.db.models import InspirationItem

        item = InspirationItem(
            owner_user_id=1, run_id="run_w447", item_date=_now().date(),
            title="拆开傀儡，当众认回这双手",
            logline="她当了十年傀儡替身，寿宴上拆开木偶认回自己的手。",
            recommended_type="novel", audience="female", genre_major="古装",
            genre_minor="宅斗", theme="身份与自救",
            hook="寿宴当场拆开傀儡",
            protagonist_json='{"name": "柳青禾"}', scale_json="{}",
            status="new", originality_status="unchecked",
            dedupe_key=f"w447-{_now().timestamp():.6f}",
            created_at=_now(), updated_at=_now(),
        )
        s.add(item)
        await s.commit()

        fake = _FakeLLM([_trunc(1200), _SAMPLE, {"candidates": []}, {"candidates": []}])

        async def _searcher(queries):
            return SearchResult(candidates=_candidates(3), queries=[])

        check = await check_item_originality(
            s, item, gate_scope="recheck", refresh=True,
            llm=fake, searcher=_searcher, fetch_fulltext=False,
        )
        assert check.status != "unknown", "抽取升档成功后不应再落 unknown"
        assert [c["max_tokens"] for c in fake.calls][:2] == [4000, 8000]
        await s.refresh(item)
        assert item.originality_status != "unknown"
