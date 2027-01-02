"""W458：QA 预算升档 + 确定性校验校准 + 失败语义 + 被拒候选诊断。

对应今晨 05:00 run_20270102050024_eae132（6 个目标格全败、run 记 failed）的四类修复：

1. QA 首审 4000 token 被 reasoning 吃满 → 网关 502 空回复；预算提到 8000/12000，
   「截断 / 空回复 / spent on reasoning」都走一次升档重试；
2. 确定性校验误杀：全卡 25 个占位符、logline 3 个占位符、logline 92 字、
   跨字段「三天 vs 十五天」、why_this_length 中文数字；
3. 全部候选只是被质量/题材/母题拒收 + QA 异常 → run 记 skipped 而不是 failed；
4. 被拒候选的卡片与违规字段写进临时 JSON（不进 inspiration_items）。
"""
from __future__ import annotations

import json
from datetime import date

import pytest

from backend.app.ai.base import LLMTruncatedError
from backend.app.services.inspiration import distill as distill_mod
from backend.app.services.inspiration import pipeline, quality
from backend.app.services.inspiration.types import (
    InspirationNoNewTopics,
)
from backend.app.services.inspiration.distill import _empty_cell_view
from backend.tests.test_inspiration_quality_w452 import (
    _ARC,
    _STAGES,
    _Cell,
    _card,
)

# ---------------------------------------------------------------------------
# 1. QA 预算与「预算被打满」的升档重试
# ---------------------------------------------------------------------------


class _ScriptLlm:
    """按脚本抛异常/返回结果的假 LLM，记录每次 max_tokens。"""

    def __init__(self, *, errors: list[Exception] | None = None, result=None):
        self.errors = list(errors or [])
        self.result = result
        self.calls: list[dict] = []

    async def chat_structured(self, prompt, output_schema, **kwargs):
        self.calls.append({"prompt": prompt, "schema": output_schema, **kwargs})
        if self.errors:
            raise self.errors.pop(0)
        return self.result


def _clean_verdict() -> quality.QaVerdict:
    return quality.QaVerdict(
        title_attractiveness=4, title_support=[], title_scope="ok",
        voice_ok=True, novel_opening_ok=True,
    )


def test_qa_budgets_are_reasoning_sized():
    assert (quality.QA_AUDIT_MAX_TOKENS, quality.QA_AUDIT_MAX_TOKENS_CEILING) == (8000, 12000)
    assert (quality.QA_REWRITE_MAX_TOKENS, quality.QA_REWRITE_MAX_TOKENS_CEILING) == (
        12000, 16000,
    )
    assert (quality.QA_REAUDIT_MAX_TOKENS, quality.QA_REAUDIT_MAX_TOKENS_CEILING) == (8000, 12000)


@pytest.mark.asyncio
async def test_empty_reply_reasoning_502_escalates_once_and_succeeds():
    """今晨那条 502：Open Design: an empty reply ... spent on reasoning → 升档后成功。"""
    boom = RuntimeError(
        "LLM HTTP 502: Open Design: an empty reply (finish_reason=?) whole output "
        "spent on reasoning (the request's limit was 4000 tokens: raise max_tokens)"
    )
    llm = _ScriptLlm(errors=[boom], result=_clean_verdict())
    verdict = await quality._chat_escalating(
        "p", quality.QaVerdict, system_prompt="s", temperature=0.15,
        base_max_tokens=quality.QA_AUDIT_MAX_TOKENS,
        ceiling=quality.QA_AUDIT_MAX_TOKENS_CEILING, llm=llm,
    )
    assert verdict.title_attractiveness == 4
    assert len(llm.calls) == 2
    assert llm.calls[0]["max_tokens"] == quality.QA_AUDIT_MAX_TOKENS
    assert llm.calls[1]["max_tokens"] == quality.QA_AUDIT_MAX_TOKENS_CEILING
    assert llm.calls[1]["prompt"] == llm.calls[0]["prompt"], "预算不足只升档，不改 prompt"


@pytest.mark.asyncio
async def test_truncated_error_still_escalates():
    llm = _ScriptLlm(
        errors=[LLMTruncatedError(max_tokens=8000, tokens_out=8000)],
        result=_clean_verdict(),
    )
    await quality._chat_escalating(
        "p", quality.QaVerdict, system_prompt="s", temperature=0.1,
        base_max_tokens=8000, ceiling=12000, llm=llm,
    )
    assert [c["max_tokens"] for c in llm.calls] == [8000, 12000]


@pytest.mark.asyncio
async def test_budget_error_twice_is_qa_error():
    boom = RuntimeError("LLM HTTP 502: an empty reply; raise max_tokens")
    llm = _ScriptLlm(errors=[boom, boom], result=_clean_verdict())
    with pytest.raises(RuntimeError):
        await quality._chat_escalating(
            "p", quality.QaVerdict, system_prompt="s", temperature=0.1,
            base_max_tokens=8000, ceiling=12000, llm=llm,
        )
    assert len(llm.calls) == 2, "升档只做一次，仍失败才算 qa_error"


@pytest.mark.asyncio
async def test_hard_error_is_not_escalated():
    llm = _ScriptLlm(errors=[RuntimeError("LLM HTTP 400: bad request")],
                     result=_clean_verdict())
    with pytest.raises(RuntimeError):
        await quality._chat_escalating(
            "p", quality.QaVerdict, system_prompt="s", temperature=0.1,
            base_max_tokens=8000, ceiling=12000, llm=llm,
        )
    assert len(llm.calls) == 1


# ---------------------------------------------------------------------------
# 2. 确定性校验校准
# ---------------------------------------------------------------------------


def test_card_placeholder_cap_is_32(monkeypatch):
    """全卡 25 个不再拒（今晨「共 25 个占位符（上限 24）」拒整卡），33 个才拒。"""
    assert quality.MAX_PLACEHOLDERS_PER_CARD == 32
    texts = [(f"f{i}", "{{P1}}在旧城开锁铺里等他") for i in range(25)]
    monkeypatch.setattr(quality, "public_texts", lambda card: texts)
    assert quality._check_placeholder_density(object()) == []

    texts = [(f"f{i}", "{{P1}}在旧城开锁铺里等他") for i in range(33)]
    monkeypatch.setattr(quality, "public_texts", lambda card: texts)
    violations = quality._check_placeholder_density(object())
    assert [v.field for v in violations] == ["全卡"]
    assert "上限 32" in violations[0].detail


def test_logline_three_placeholders_passes():
    """今晨 logline 3 个占位符被「本字段上限 2」反复拒 → 短字段固定 4 个名额。"""
    logline = (
        "{{P1}}被逐出工坊后的第三个雨夜，顺着坏锁里那份买主名册，查到街上究竟是谁在洗货"
        "并把拒收的旧锁重新熔了；{{P2}}替她把每一笔旧账重新记了一遍，"
        "{{P3}}守在后门旧炉子边，等那个每逢雨天来取锁的人"
    )
    card = _card(logline=logline)
    violations = quality.check_deterministic(card)
    assert [v for v in violations if v.field == "logline"] == [], violations


def test_length_tolerance_accepts_92_and_rejects_101():
    """今晨 logline 92 字（要求 30–90）只超 2 字就拒 → ±10% 容差。"""
    ok = (
        "{{P1}}被逐出工坊后的第三个雨夜，顺着坏锁里那份买主名册，查到街上究竟是谁在洗货"
        "并把拒收的旧锁重新熔了；{{P2}}替她把每一笔旧账重新记了一遍，"
        "{{P3}}守在后门旧炉子边，等那个每逢雨天来取锁的人"
    )
    assert quality.check_deterministic(_card(logline=ok)) == []

    too_long = ok + "，还把名册抄了一份藏在锁芯最深处"
    card = _card(logline=too_long)
    assert "字段长度" in {v.rule for v in quality.check_deterministic(card)}


def test_numeric_conflict_same_field_adjacent_sentences():
    card = _card(protagonist_json={
        "identity": "在旧城开锁铺里做了八年学徒，后来又去另一家铺子做了十年账房",
        "desire": "想把被夺走的匠籍和铺面一起认回来",
        "obstacle": "洗货的掌柜买通了行会，把她做成偷锁的贼",
        "golden_finger": "指腹贴住锁芯就能听见里面齿轮被拨过的痕迹",
    })
    assert "数值矛盾" in {v.rule for v in quality.check_deterministic(card)}


def test_cross_field_days_are_not_a_conflict():
    """今晨误报：golden_finger「三天」vs desire「十五天」——不是一个概念。"""
    card = _card(protagonist_json={
        "identity": "在旧城开锁铺里做了八年学徒的年轻锁匠",
        "desire": "十五天内把被夺走的匠籍和铺面一起认回来",
        "obstacle": "洗货的掌柜买通了行会，把她做成偷锁的贼",
        "golden_finger": "指腹贴住锁芯，能听见三天内被拨过的齿轮痕迹",
    })
    assert "数值矛盾" not in {v.rule for v in quality.check_deterministic(card)}


def _scale_arc(why: str, episodes: int = 30, chapters: int = 60) -> dict:
    stages = [dict(s) for s in _STAGES]
    spans = ["1-10", "11-20", "21-30"]
    for stage, span in zip(stages, spans):
        stage["range"] = span
    return dict(
        _ARC, stages=stages, why_this_length=why,
    ), episodes, chapters


def test_why_this_length_accepts_chinese_numerals():
    """今晨要求 episodes_target=30 / target_chapters=60 的字面数字 → 接受「三十集」「六十章」。"""
    why = (
        "全剧共三十集：找名册、辨真假账、上行会大典各占十集，缺任何一段都接不上后手；"
        "按三十集折算成六十章，每半集一章，正好写完三次对手升级与最后的大典认账。"
    )
    arc, episodes, chapters = _scale_arc(why)
    novel = dict(_card().novel_payload)
    novel["target_chapters"] = chapters
    drama = dict(_card().drama_payload)
    drama["episodes_target"] = episodes
    card = _card(story_arc=arc, novel_payload=novel, drama_payload=drama,
                 scale_json={"episodes": episodes, "duration_sec": 90})
    assert quality.check_deterministic(card) == [], [
        str(v) for v in quality.check_deterministic(card)
    ]


def test_why_this_length_without_scale_still_rejected():
    arc, episodes, chapters = _scale_arc("故事很长，需要这么多集才能讲完三段对手升级。")
    novel = dict(_card().novel_payload)
    novel["target_chapters"] = chapters
    drama = dict(_card().drama_payload)
    drama["episodes_target"] = episodes
    card = _card(story_arc=arc, novel_payload=novel, drama_payload=drama,
                 scale_json={"episodes": episodes, "duration_sec": 90})
    assert "规模未推导" in {v.rule for v in quality.check_deterministic(card)}


# ---------------------------------------------------------------------------
# 3. distill 保留真实异常类型 → 内容质量拒收不再记 failed
# ---------------------------------------------------------------------------


class _TinyCell:
    cell_id = "cell_x"
    genre_major = ""
    audience = "female"
    signals: list = []

    def to_view(self) -> dict:
        return dict(_empty_cell_view()) | {"id": self.cell_id}


class _BadCardLlm:
    async def chat_structured(self, prompt, output_schema, **kwargs):
        return _card(story_arc={})


@pytest.mark.asyncio
async def test_distill_reraises_quality_error_not_wrapped(monkeypatch):
    """重试用尽时抛的必须是 QualityError 本身（不能包成 InspirationError）。"""
    monkeypatch.setattr(distill_mod, "DISTILL_BACKOFF", (0.0, 0.0))
    with pytest.raises(quality.QualityError):
        await distill_mod.distill(
            _TinyCell(), _BadCardLlm(), style_meta={"voice": "市井白描"},
        )


@pytest.mark.asyncio
async def test_all_content_rejects_are_skipped_not_failed(monkeypatch):
    """全轮只有内容质量拒收 + QA 异常 → last_error 为空 → InspirationNoNewTopics。"""
    async def _quality(cell, **kwargs):
        return {
            "action": "quality", "distilled": None,
            "verdict": pipeline._CardVerdict("quality", "内容质量未通过：占位符密度"),
            "violations": [{"rule": "占位符密度", "field": "logline", "detail": "3 个"}],
        }

    monkeypatch.setattr(pipeline, "_process_candidate", _quality)
    accepted, entries, rejected, last_error = await pipeline._generate_cards(
        [_Cell(), _Cell()], llm=object(), avoid_block="", gate_llm=False, model=None,
        recent_items=[], profile=pipeline.diversity.build_recent_profile([]),
        existing_keys=set(), items_per_run=1, item_date=date(2027, 1, 2),
    )
    assert accepted == [] and last_error is None, "内容拒收不许落 last_error"
    err = pipeline._no_new_or_failed(
        cells=2, attempted=len(entries), rejected=rejected,
        last_error=last_error, unit="目标格",
    )
    assert isinstance(err, InspirationNoNewTopics)
    assert "不计连续失败" in str(err)


# ---------------------------------------------------------------------------
# 4. 诊断 JSON（不进 inspiration_items）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reject_diagnostics_written_to_json(monkeypatch, tmp_path):
    monkeypatch.setattr(pipeline.settings, "LOG_FILE", str(tmp_path / "app.log"))
    diagnostics = [{
        "cell_id": "manju|言情", "action": "qa", "title": "签单走人，还是当众报出那串日期",
        "reason": "审校调用失败（RuntimeError: LLM HTTP 502 ... spent on reasoning）",
        "qa_broken": True,
        "violations": [{"rule": "占位符密度", "field": "logline", "detail": "3 个占位符"}],
        "card": {"title": "签单走人，还是当众报出那串日期", "logline": "……"},
    }]
    path = pipeline._write_reject_diagnostics(
        "run_w458", diagnostics, accepted=0, cell_total=1, items_target=1,
    )
    assert path and path.endswith("inspiration_rejects/run_w458.json")
    data = json.loads(open(path, encoding="utf-8").read())
    assert data["run_id"] == "run_w458"
    assert data["attempts"][0]["title"] == "签单走人，还是当众报出那串日期"
    assert data["attempts"][0]["qa_broken"] is True
    assert data["attempts"][0]["violations"][0]["field"] == "logline"


def _cell(cid: str) -> _Cell:
    cell = _Cell()
    cell.cell_id = cid
    return cell


@pytest.mark.asyncio
async def test_generate_cards_records_diagnostics_and_not_attempted(monkeypatch, tmp_path):
    """一条通过后取满 1 条 → 第二条目标格不尝试，也要写进诊断 JSON。"""
    monkeypatch.setattr(pipeline.settings, "LOG_FILE", str(tmp_path / "app.log"))

    async def _accept(cell, **kwargs):
        return {"action": "accept", "distilled": _card(), "verdict": pipeline._CardVerdict("ok"),
                "qa": {"rewritten": False}}

    monkeypatch.setattr(pipeline, "_process_candidate", _accept)
    accepted, entries, rejected, last_error = await pipeline._generate_cards(
        [_cell("c1"), _cell("c2")], llm=object(), avoid_block="",
        gate_llm=False, model=None,
        recent_items=[], profile=pipeline.diversity.build_recent_profile([]),
        existing_keys=set(), items_per_run=1, item_date=date(2027, 1, 2),
        run_id="run_w458b", cell_total=2,
    )
    assert len(accepted) == 1
    data = json.loads(
        (tmp_path / "inspiration_rejects" / "run_w458b.json").read_text(encoding="utf-8")
    )
    assert data["attempts"][0]["action"] == "not_attempted"
    assert data["attempts"][0]["cells"]
    assert data["cards_accepted"] == 1
