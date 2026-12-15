"""W188：outline 校验失败时的**字段级纠偏**（质量门槛不动，让模型按提示重写）。

覆盖：
1. 提示里必须有字段路径、约束（30）、上次实际长度（27）；
2. 第一次 27 字 → 第二次 35 字：第二轮成功，且第二轮 prompt 真的带上了纠偏；
3. 两次都失败 → 抛出可诊断错误（带字段与实测长度），且没有第三次调用。
"""
from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
from pydantic import BaseModel, ValidationError, field_validator

from backend.app.services.drama import outline as outline_mod


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


class _Char(BaseModel):
    name: str = ""
    memory_hook: str = ""

    @field_validator("memory_hook")
    def _v_memory_hook(cls, v: str) -> str:  # noqa: N805
        n = len(v)
        if n < 30:
            raise ValueError(f"memory_hook 需至少 30 字（当前 {n} 字）")
        if n > 60:
            raise ValueError(f"memory_hook 需至多 60 字（当前 {n} 字）")
        return v


class _Outlineish(BaseModel):
    characters: list[_Char] = []


def _validation_error(hook: str = "短" * 27) -> ValidationError:
    with pytest.raises(ValidationError) as ei:
        _Outlineish.model_validate({"characters": [
            {"name": "林昭", "memory_hook": "甲" * 32},
            {"name": "沈砚", "memory_hook": "乙" * 33},
            {"name": "老宗主", "memory_hook": hook},
        ]})
    return ei.value


def test_correction_contains_field_constraint_and_actual():
    err = _validation_error()
    hint = outline_mod._field_level_correction(err, hard=False)
    assert "characters[2].memory_hook" in hint, "必须点名到字段路径"
    assert "30" in hint and "27" in hint, "必须带约束与实际长度"
    hard = outline_mod._field_level_correction(err, hard=True)
    assert "第 2 次" in hard and "characters[2].memory_hook" in hard


def test_correction_names_the_character_when_result_available():
    err = _validation_error()

    class _R:
        characters = [_Char(name="甲", memory_hook="x" * 32),
                      _Char(name="乙", memory_hook="x" * 32),
                      _Char(name="老宗主", memory_hook="x" * 32)]

    hint = outline_mod._field_level_correction(err, hard=True, result=_R())
    assert "老宗主" in hint, "第 2 次纠偏要点名具体角色"


def test_non_validation_error_falls_back_to_message():
    hint = outline_mod._field_level_correction(RuntimeError("结构不对"), hard=False)
    assert "结构不对" in hint


@pytest.mark.asyncio
async def test_retry_with_correction_succeeds_second_round(
    _isolate_data_dir, db_session, monkeypatch,
):
    llm = _isolate_data_dir["llm"]
    from backend.app.db.models import DramaProject
    from backend.app.db.session import get_session_factory

    async with get_session_factory()() as s:
        s.add(DramaProject(
            id="d_w188fix", owner_user_id=1, title="老宅铜钱",
            logline="被逐杂役靠一枚铜钱翻盘", audience="male",
            genre_major="玄幻", genre_minor="东方玄幻", theme="底层逆袭",
            hook="沈砚认出铜钱", style="2D国漫厚涂", episodes_target=3,
            duration_target_sec=90, aspect_ratio="9:16", status="draft",
            created_at=_now(), updated_at=_now(),
        ))
        await s.commit()
        project = await s.get(DramaProject, "d_w188fix")

    prompts: list[str] = []
    err = _validation_error()

    async def _fake(*, stage, llm, prompt, schema, **kw):
        prompts.append(prompt)
        if len(prompts) == 1:
            raise err
        # 第二轮交给 conftest 的 mock LLM 产出合法 OutlineResult
        return await __import__(
            "backend.app.ai.factory", fromlist=["get_llm"]
        ).get_llm().chat_structured(prompt, schema)

    monkeypatch.setattr(outline_mod, "chat_structured_for_stage", _fake)
    result = await outline_mod.generate_outline(llm, project)

    assert result.characters, "第二轮应拿到合法大纲"
    assert len(prompts) == 2
    assert "characters[2].memory_hook" in prompts[1]
    assert "30" in prompts[1] and "27" in prompts[1]
    assert prompts[1].startswith(prompts[0].split("【格式纠正")[0]), "只在原 prompt 后追加"


@pytest.mark.asyncio
async def test_two_failures_raise_diagnosable_error(
    _isolate_data_dir, db_session, monkeypatch,
):
    llm = _isolate_data_dir["llm"]
    from backend.app.db.models import DramaProject
    from backend.app.db.session import get_session_factory

    async with get_session_factory()() as s:
        s.add(DramaProject(
            id="d_w188fail", owner_user_id=1, title="老宅铜钱",
            logline="x", audience="male", genre_major="玄幻", genre_minor="东方玄幻",
            theme="底层逆袭", hook="x", style="2D国漫厚涂", episodes_target=3,
            duration_target_sec=90, aspect_ratio="9:16", status="draft",
            created_at=_now(), updated_at=_now(),
        ))
        await s.commit()
        project = await s.get(DramaProject, "d_w188fail")

    calls = {"n": 0}
    err = _validation_error()

    async def _fake(*, stage, llm, prompt, schema, **kw):
        calls["n"] += 1
        raise err

    monkeypatch.setattr(outline_mod, "chat_structured_for_stage", _fake)
    with pytest.raises(RuntimeError) as ei:
        await outline_mod.generate_outline(llm, project)

    msg = str(ei.value)
    assert "memory_hook" in msg and "30" in msg and "27" in msg, "报错要可诊断"
    assert calls["n"] == 3, "首轮 + 2 次重试（最多重试 2 次）"
