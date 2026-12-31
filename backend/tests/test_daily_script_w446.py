"""W446：03:00 每日 AI 前沿播客脚本的输出预算与「截断升档」路径。

事故背景（只读日志实测）：`group/book` 上 8000 token 的输出会被 reasoning 吃满，
12-23/24/25/27/29 连续 5 天主稿截断 → 直接退回离线模板；12-25 那次 502 响应原文
就是「the whole output spent on reasoning (the request's limit was 8000 tokens:
raise max_tokens in the agent…)」。原实现没有任何升档路径，
`LLMTruncatedError` 与其它异常一样落到 `except Exception` → 模板。

覆盖：
1. 主稿预算 16000、扩写预算 16000（原 8000/9000）；
2. 截断 → 升档 24000 重试一次，且不追加纠正段；
3. 连续两次截断 → 仍回退模板（不阻塞出片）；
4. 非截断异常（如 502）→ 不升档，直接模板；
5. 扩写路径同样升档。
"""
from __future__ import annotations

import logging
from datetime import UTC, datetime

import pytest

from backend.app.ai.base import LLMTruncatedError
from backend.app.services.daily import script as script_mod
from backend.app.services.daily.script import DailyScriptLLM, generate_script
from backend.app.services.daily.types import Cluster, NewsItem, ScoredTopic


def _sentence_block(chars: int) -> str:
    """造一段**恰好** `chars` 字的口播文本（句号结尾，避免被 _truncate 改长度）。"""
    assert chars > 0, "空段由调用方传空串"
    unit = "这是本期口播的一段测试内容。"
    repeated = unit * ((chars - 1) // len(unit) + 1)
    return repeated[: chars - 1] + "。"


def _topics() -> dict:
    item = NewsItem(
        title="OpenAI 发布新模型，推理能力提升",
        link="https://example.com/a",
        summary="官方称推理基准提升 30%。",
        source="机器之心",
        published=datetime.now(UTC),
    )
    topic = ScoredTopic(cluster=Cluster(items=[item]), score=1.0, dims={}, reasons=[])
    return {"main": topic, "subs": [], "quicks": []}


class _FakeLLM:
    """按调用序号抛错的假 LLM，记录每次调用的 max_tokens。"""

    def __init__(self, *, outcomes: list, sections):
        self.outcomes = list(outcomes)
        self.sections = sections
        self.calls: list[dict] = []

    async def chat_structured(self, prompt, schema, **kwargs):
        self.calls.append({"prompt": prompt, "max_tokens": kwargs.get("max_tokens"),
                           "temperature": kwargs.get("temperature")})
        outcome = self.outcomes.pop(0) if self.outcomes else "ok"
        if isinstance(outcome, Exception):
            raise outcome
        sections = outcome if isinstance(outcome, dict) else self.sections
        return DailyScriptLLM(**sections)


def _sections(chars: int = 0, *, title: str = "AI 模型能力再提升") -> dict:
    """造一份总长度约 `chars` 字的合法结构化脚本。

    `chars`=0 → 3800 字（超过 `DAILY_SCRIPT_MIN_CHARS`，不触发扩写）；
    各段都控制在 `DailyScriptLLM` 的 Field 上限内（intro 600 / main 2000 /
    sub1 1200 / sub2 1200 / outro 400）。
    """
    total = chars if chars > 0 else 3800
    remaining = total
    out: dict = {"title": title, "quick": ""}
    for key, cap in (("intro", 600), ("main", 2000), ("sub1", 1200),
                     ("sub2", 1200), ("outro", 400)):
        take = min(cap, remaining)
        out[key] = _sentence_block(take) if take else ""
        remaining -= take
    assert remaining == 0, "测试用字数超出 schema 各段上限之和"
    return out


def _trunc(max_tokens: int = 8000) -> LLMTruncatedError:
    return LLMTruncatedError(max_tokens=max_tokens, resp_chars=261, tokens_in=1821,
                             tokens_out=max_tokens)


@pytest.fixture(autouse=True)
def _llm_on(monkeypatch):
    from backend.app.core import config as cfgmod
    monkeypatch.setattr(cfgmod.settings, "DAILY_LLM_ENABLED", True)


def _install(monkeypatch, fake: _FakeLLM) -> None:
    from backend.app.ai import factory

    monkeypatch.setattr(factory, "get_llm", lambda: fake)


def test_budgets_raised_above_old_values():
    assert script_mod.DAILY_SCRIPT_MAX_TOKENS == 16000
    assert script_mod.DAILY_SCRIPT_MAX_TOKENS_CEILING == 24000
    assert script_mod.DAILY_SCRIPT_MAX_TOKENS_CEILING > script_mod.DAILY_SCRIPT_MAX_TOKENS
    # 旧值 8000（主稿）/9000（扩写）都在新预算之下
    assert script_mod.DAILY_SCRIPT_MAX_TOKENS > 9000


@pytest.mark.asyncio
async def test_main_draft_uses_16000_and_keeps_llm(monkeypatch):
    fake = _FakeLLM(outcomes=[], sections=_sections())
    _install(monkeypatch, fake)
    result = await generate_script(_topics(), date="2026-12-30")
    assert result.used_llm is True
    assert len(fake.calls) == 1
    assert fake.calls[0]["max_tokens"] == 16000
    assert result.text, "LLM 成功时应有正文"
    assert "AI 辅助" in result.shownotes


@pytest.mark.asyncio
async def test_truncated_main_escalates_to_ceiling_once(monkeypatch, caplog):
    fake = _FakeLLM(outcomes=[_trunc(16000)], sections=_sections())
    _install(monkeypatch, fake)
    with caplog.at_level(logging.WARNING):
        result = await generate_script(_topics(), date="2026-12-30")
    assert result.used_llm is True
    assert [c["max_tokens"] for c in fake.calls] == [16000, 24000]
    # 截断是预算问题：升档重试不该追加纠正段
    assert fake.calls[1]["prompt"] == fake.calls[0]["prompt"]
    assert any("升档到 24000" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_truncated_twice_falls_back_to_template_without_blocking(monkeypatch):
    fake = _FakeLLM(outcomes=[_trunc(16000), _trunc(24000)], sections=_sections())
    _install(monkeypatch, fake)
    result = await generate_script(_topics(), date="2026-12-30")
    assert result.used_llm is False
    assert [c["max_tokens"] for c in fake.calls] == [16000, 24000]
    assert "AI 辅助制作" in result.text, "模板必须带 AI 声明"
    assert "离线模板" in result.shownotes


@pytest.mark.asyncio
async def test_non_truncation_error_does_not_escalate(monkeypatch):
    fake = _FakeLLM(outcomes=[RuntimeError("LLM HTTP 502: upstream")], sections=_sections())
    _install(monkeypatch, fake)
    result = await generate_script(_topics(), date="2026-12-30")
    assert result.used_llm is False
    assert [c["max_tokens"] for c in fake.calls] == [16000]


@pytest.mark.asyncio
async def test_expansion_uses_16000_and_escalates(monkeypatch, caplog):
    fake = _FakeLLM(
        outcomes=[
            _sections(2000),          # 主稿太短（< 3400 字）→ 触发扩写
            _trunc(16000),            # 扩写第一次被截断
            _sections(4000),          # 升档后成功
        ],
        sections=_sections(4000),
    )
    _install(monkeypatch, fake)
    with caplog.at_level(logging.WARNING):
        result = await generate_script(_topics(), date="2026-12-30")
    assert [c["max_tokens"] for c in fake.calls] == [16000, 16000, 24000]
    assert "【长度不合格】" in fake.calls[1]["prompt"]
    assert result.used_llm is True
    assert any("升档到 24000" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_expansion_truncated_twice_keeps_short_script(monkeypatch):
    fake = _FakeLLM(
        outcomes=[_sections(2000), _trunc(16000), _trunc(24000)],
        sections=_sections(4000),
    )
    _install(monkeypatch, fake)
    result = await generate_script(_topics(), date="2026-12-30")
    # 扩写失败不阻塞出片：保留主稿（LLM 产出），不是模板
    assert result.used_llm is True
    assert [c["max_tokens"] for c in fake.calls] == [16000, 16000, 24000]
