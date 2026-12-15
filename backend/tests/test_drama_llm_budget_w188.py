"""W188：文本阶段 LLM 预算（32768/升档 65536）、截断显式失败、失败也落账。

背景：项目实际模型 magpie `group/book`（千帆 deepseek-v4.1-flash）先产长思考，
`max_tokens=8000` 时大纲连续 3 次 `finish_reason=length`，任务失败但 token 已消耗、
账本 0 行。这里锁四件事：
1. 预算来自设置 `DRAMA_LLM_MAX_TOKENS`（默认 32768）；
2. `finish_reason=length` → provider 抛 `LLMTruncatedError`（不再混成 JSON 解析错）；
3. 截断自动升档 65536 重试一次，仍截断则报错信息带**阶段 + 当前上限**；
4. 失败调用的真实 token 写进 `drama_usage`（kind=llm），不再「花了钱账本没有」。
"""
from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from backend.app.ai.base import LLMTruncatedError, LLMUsage
from backend.app.services.drama.llm_budget import (
    DEFAULT_MAX_TOKENS,
    ESCALATED_MAX_TOKENS,
    StageLLMBudgetError,
    chat_structured_for_stage,
    llm_max_tokens,
)


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


from pydantic import BaseModel


class _Out(BaseModel):
    """provider 需要真实 pydantic schema；字段留空即可。"""


class _FakeLLM:
    """按预算决定「截断还是成功」，并记录每次 max_tokens。"""

    def __init__(self, *, truncate_until: int = 0, tokens_in: int = 900,
                 tokens_out: int = 8000):
        self.calls: list[int] = []
        self.truncate_until = int(truncate_until)
        self.tokens_in = tokens_in
        self.tokens_out = tokens_out

    async def chat_structured(self, prompt, schema, *, system_prompt=None,
                              temperature=0.2, max_tokens=8000, max_retries=1,
                              usage_sink=None):
        self.calls.append(int(max_tokens))
        if usage_sink is not None:
            usage_sink(LLMUsage(tokens_in=self.tokens_in, tokens_out=self.tokens_out,
                                model="fake"))
        if int(max_tokens) < self.truncate_until:
            raise LLMTruncatedError(max_tokens=int(max_tokens), resp_chars=5669,
                                    tokens_in=self.tokens_in,
                                    tokens_out=self.tokens_out, model="fake")
        return _Out()


# --------------------------------------------------------------- 设置与预算 --

def test_default_budget_is_32768_and_configurable(monkeypatch):
    from backend.app.core import config as cfgmod

    assert DEFAULT_MAX_TOKENS == 32768
    assert ESCALATED_MAX_TOKENS == 65536
    assert cfgmod.Settings.model_fields["DRAMA_LLM_MAX_TOKENS"].default == 32768
    assert llm_max_tokens() == 32768

    monkeypatch.setattr(cfgmod.settings, "DRAMA_LLM_MAX_TOKENS", 16000)
    assert llm_max_tokens() == 16000
    monkeypatch.setattr(cfgmod.settings, "DRAMA_LLM_MAX_TOKENS", "bad")
    assert llm_max_tokens() == DEFAULT_MAX_TOKENS


def test_setting_is_editable():
    from backend.app.api.routes import _EDITABLE_SETTINGS

    typ, group, _desc = _EDITABLE_SETTINGS["DRAMA_LLM_MAX_TOKENS"]
    assert typ == "int" and group == "AI漫剧"


# ----------------------------------------------------------------- 升档重试 --

@pytest.mark.asyncio
async def test_truncation_escalates_to_65536_and_succeeds(monkeypatch):
    from backend.app.core import config as cfgmod

    monkeypatch.setattr(cfgmod.settings, "DRAMA_LLM_MAX_TOKENS", 32768)
    llm = _FakeLLM(truncate_until=65536)  # 32768 截断、65536 成功
    out = await chat_structured_for_stage(
        stage="outline", llm=llm, prompt="p", schema=_Out, system_prompt="s",
        drama_id="d_x",
    )
    assert isinstance(out, _Out)
    assert llm.calls == [32768, 65536], "截断后必须升档到 65536 重试一次"


@pytest.mark.asyncio
async def test_double_truncation_raises_with_stage_and_limit(monkeypatch):
    from backend.app.core import config as cfgmod

    monkeypatch.setattr(cfgmod.settings, "DRAMA_LLM_MAX_TOKENS", 32768)
    llm = _FakeLLM(truncate_until=10 ** 9)  # 一直截断
    with pytest.raises(StageLLMBudgetError) as ei:
        await chat_structured_for_stage(
            stage="script", llm=llm, prompt="p", schema=_Out, system_prompt="s",
            drama_id="d_x",
        )
    msg = str(ei.value)
    assert "script" in msg, "报错必须带阶段"
    assert "65536" in msg, "报错必须带当前上限"
    assert llm.calls == [32768, 65536]


# ----------------------------------------------------------------- 失败落账 --

@pytest.mark.asyncio
async def test_failed_call_records_usage(_isolate_data_dir, db_session, monkeypatch):
    from backend.app.core import config as cfgmod
    from backend.app.db.models import DramaProject, DramaUsage
    from backend.app.db.session import get_session_factory

    monkeypatch.setattr(cfgmod.settings, "DRAMA_LLM_MAX_TOKENS", 32768)
    async with get_session_factory()() as s:
        s.add(DramaProject(id="d_w188", title="t", style="2D国漫厚涂",
                           episodes_target=3, duration_target_sec=90,
                           budget_cny=8.0, spent_cny=0.0,
                           created_at=_now(), updated_at=_now()))
        await s.commit()

    llm = _FakeLLM(truncate_until=10 ** 9)
    with pytest.raises(StageLLMBudgetError):
        await chat_structured_for_stage(
            stage="outline", llm=llm, prompt="p", schema=_Out, system_prompt="s",
            drama_id="d_w188", owner_user_id=1,
        )

    async with get_session_factory()() as s:
        rows = (await s.execute(
            select(DramaUsage).where(DramaUsage.drama_id == "d_w188")
        )).scalars().all()
    assert len(rows) == 1, "失败调用必须留下一条用量"
    row = rows[0]
    assert row.kind == "llm" and row.stage == "outline"
    assert row.chars == (900 + 8000) * 2, "两次尝试的 token 都要算进去"
    assert row.cost_cny > 0


@pytest.mark.asyncio
async def test_other_failure_also_records_usage(_isolate_data_dir, db_session,
                                                monkeypatch):
    """非截断失败（如校验错）也要落账，别让真实消耗消失。"""
    from backend.app.core import config as cfgmod
    from backend.app.db.models import DramaProject, DramaUsage
    from backend.app.db.session import get_session_factory

    monkeypatch.setattr(cfgmod.settings, "DRAMA_LLM_MAX_TOKENS", 32768)

    class _Boom(_FakeLLM):
        async def chat_structured(self, prompt, schema, **kw):
            self.calls.append(int(kw.get("max_tokens") or 0))
            sink = kw.get("usage_sink")
            if sink is not None:
                sink(LLMUsage(tokens_in=500, tokens_out=1200, model="fake"))
            raise ValueError("2 validation errors")

    async with get_session_factory()() as s:
        s.add(DramaProject(id="d_w188b", title="t", style="2D国漫厚涂",
                           episodes_target=1, duration_target_sec=90,
                           budget_cny=8.0, spent_cny=0.0,
                           created_at=_now(), updated_at=_now()))
        await s.commit()

    with pytest.raises(ValueError):
        await chat_structured_for_stage(
            stage="episode_outline", llm=_Boom(), prompt="p", schema=_Out,
            drama_id="d_w188b",
        )
    async with get_session_factory()() as s:
        rows = (await s.execute(
            select(DramaUsage).where(DramaUsage.drama_id == "d_w188b")
        )).scalars().all()
    assert len(rows) == 1 and rows[0].chars == 1700


# --------------------------------------------------- provider 截断识别（真代码） --

class _TruncResponse:
    def __init__(self, content: str):
        self.status_code = 200
        self.headers: dict[str, str] = {}
        self._payload = {
            "choices": [{"message": {"content": content}, "finish_reason": "length"}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 8000, "total_tokens": 8100},
        }
        self.text = json.dumps(self._payload, ensure_ascii=False)

    def json(self):
        return self._payload


class _TruncClient:
    def __init__(self, sink):
        self._sink = sink

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, headers=None, json=None):  # noqa: A002
        self._sink.append(json or {})
        return _TruncResponse('{"characters": [{"name": "林昭"')


@pytest.mark.asyncio
async def test_provider_raises_truncated_on_finish_reason_length(monkeypatch):
    import httpx

    from backend.app.ai.providers.minimax import llm as llm_mod

    reqs: list[dict] = []
    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **kw: _TruncClient(reqs))

    seen: list[LLMUsage] = []
    provider = llm_mod.MiniMaxLLMProvider(api_key="test", base_url="http://fake.local/v1")
    with pytest.raises(LLMTruncatedError) as ei:
        await provider.chat_structured(
            "p", _Out, system_prompt="s", max_tokens=32768, max_retries=1,
            usage_sink=seen.append,
        )
    err = ei.value
    assert err.max_tokens == 32768 and err.finish_reason == "length"
    assert err.tokens_out == 8000, "截断异常要带真实 completion tokens"
    assert seen and seen[0].tokens_out == 8000, "provider 必须把截断消耗回传给上层"
    assert reqs and reqs[0]["max_tokens"] == 32768