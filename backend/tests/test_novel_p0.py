"""AI 小说创作 P0 单元/集成测试（离线，使用 Fake LLM）。"""
from __future__ import annotations

import json
from datetime import datetime, UTC

import pytest

from backend.app.ai.base import LLMUsage, LLMTextResult
from backend.app.services.novel import qa, exporter, orchestrator
from backend.app.services.novel.schemas import ConceptCard, OutlineTree, QAReport


class FakeNovelLLM:
    def __init__(self):
        self.structured = []
        self.texts = 0

    async def chat_structured(self, prompt, schema, **kw):
        name = schema.__name__
        self.structured.append(name)
        if name == "ConceptCard":
            return schema(title="试炼之路", title_candidates=["试炼之路"], premise="少年踏入险境",
                          genre="玄幻", audience="male", target_chapters=2, words_per_chapter=1200,
                          selling_points=["热血"])
        if name == "StoryBible":
            return schema(world="九州", power_system=[{"name": "炼气", "levels": []}])
        if name == "CharacterRoster":
            return schema(characters=[{"name": "陆子虞", "role": "protagonist"}])
        if name == "OutlineTree":
            return schema(main_line="成长", chapters=[
                {"idx": 1, "title": "初入江湖", "goal": "入宗", "word_target": 1200},
                {"idx": 2, "title": "初战", "goal": "试炼", "word_target": 1200},
            ])
        if name == "ChapterMeta":
            return schema(title="初入江湖", summary={"events": ["入宗"]}, hook_type="悬念")
        if name == "QAReport":
            return schema(scores={"consistency": 82, "character": 82, "plot": 82,
                                  "world": 82, "readability": 82, "hook": 82}, issues=[], verdict="pass")
        raise RuntimeError("unexpected schema " + name)

    async def chat_text(self, prompt, **kw):
        self.texts += 1
        return LLMTextResult(text=("测试正文内容一段。" * 300),
                             usage=LLMUsage(tokens_in=100, tokens_out=200, model="fake-model"),
                             finish_reason="stop")


def _new_job(job_id="jobtest1", budget=50.0):
    from backend.app.db.models import CreationJob
    return CreationJob(
        job_id=job_id, content_type="novel", workflow_version="novel-v1",
        stage="concept", status="draft", title="", owner_user_id=1,
        payload_json=json.dumps({"params": {"theme": "少年成长", "genre": "玄幻",
                                            "target_chapters": 2, "words_per_chapter": 1200}}),
        budget_cny=budget,
        created_at=datetime.now(UTC).replace(tzinfo=None),
        updated_at=datetime.now(UTC).replace(tzinfo=None),
    )


# ---------------- 纯函数 ----------------
def test_qa_placeholder_and_truncation():
    report = qa.evaluate("主角走进房间，他", word_target=100)
    dims = {i.dimension for i in report.issues}
    assert "placeholder" in dims
    assert "truncation" in dims
    assert report.verdict == "needs_human"


def test_qa_pass():
    text = ("少年握紧长剑，踏上石阶。" * 400) + "。"
    report = qa.evaluate(text, word_target=1200,
                         llm_scores={"consistency": 85, "character": 85, "plot": 85,
                                     "world": 85, "readability": 85, "hook": 85})
    assert report.scores["overall"] > 75
    assert report.verdict == "pass"


def test_exporter_heading_and_bytes():
    assert exporter.chapter_heading(3, "风起") == "第3章 风起"
    content, filename, _ = exporter.export_bytes("测试书", [(1, "开端", "正文。")], "txt")
    assert filename == "测试书.txt"
    assert "第1章 开端" in content.decode("utf-8")


def test_schemas_defaults():
    card = ConceptCard()
    assert card.audience == "general"
    tree = OutlineTree()
    assert tree.chapters == []
    rep = QAReport()
    assert rep.verdict == "pass"


# ---------------- 集成（Fake LLM + 临时 DB） ----------------
async def test_pipeline_end_to_end(db_session, monkeypatch):
    fake = FakeNovelLLM()
    monkeypatch.setattr(orchestrator, "get_llm", lambda: fake)
    db_session.add(_new_job("job_e2e"))
    await db_session.commit()

    for stage in ("concept", "bible", "characters", "outline", "freeze"):
        await orchestrator.run_stage("job_e2e", stage)
    await orchestrator.run_stage("job_e2e", "write", 1)
    await orchestrator.run_stage("job_e2e", "write", 2)
    r = await orchestrator.run_stage("job_e2e", "qa", 1)
    assert r["verdict"] == "pass"
    fin = await orchestrator.run_stage("job_e2e", "finalize")
    assert fin["status"] == "ready" and fin["chapters"] == 2

    from backend.app.db.models import CreationJob, NovelChapterDraft
    from sqlalchemy import select
    job = await db_session.get(CreationJob, "job_e2e")
    assert job.stage == "finalize" and job.status == "ready"
    drafts = (await db_session.execute(
        select(NovelChapterDraft).where(NovelChapterDraft.job_id == "job_e2e"))).scalars().all()
    assert len({d.chapter_idx for d in drafts}) == 2


async def test_budget_blocks(db_session, monkeypatch):
    from backend.app.core import config as cfgmod
    from backend.app.services.novel import usage
    from backend.app.db.models import CreationJob
    monkeypatch.setattr(cfgmod.settings, "NOVEL_MODEL_PRICES", '{"default": {"in": 1000.0, "out": 1000.0}}')
    db_session.add(_new_job("job_budget", budget=1.0))
    await db_session.commit()
    with pytest.raises(usage.NovelBudgetExceeded):
        await usage.record_usage("job_budget", stage="prose",
                                 usage=LLMUsage(tokens_in=10000, tokens_out=10000, model="m"))
        await usage.check_budget("job_budget")
    job = await db_session.get(CreationJob, "job_budget")
    await db_session.refresh(job)
    assert job.status == "blocked"


async def test_queue_submit_idempotent(db_session):
    from backend.app.services import novel_queue
    a = await novel_queue.submit("job_q", "write", chapter_idx=1)
    b = await novel_queue.submit("job_q", "write", chapter_idx=1)
    assert a["id"] == b["id"]
