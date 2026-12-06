"""AI 小说创作 P0/P1 单元/集成测试（离线，Fake LLM）。"""
from __future__ import annotations

import json
from datetime import datetime, UTC

import pytest

from backend.app.ai.base import LLMUsage, LLMTextResult
from backend.app.services.novel import qa, exporter, orchestrator
from backend.app.services.novel.schemas import ConceptCard, OutlineTree, QAReport, ChapterMeta


class FakeNovelLLM:
    def __init__(self):
        self.structured = []
        self.texts = 0
        self.models = []

    async def chat_structured(self, prompt, schema, **kw):
        name = schema.__name__
        self.structured.append(name)
        self.models.append(kw.get("model"))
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
            return schema(title="初入江湖", summary={"events": ["入宗"], "foreshadow_planted": ["神秘玉佩"]},
                          hook_type="悬念")
        if name == "ChapterPlan":
            import re as _re
            m = _re.search(r"第\s*(\d+)\s*章", prompt)
            idx = int(m.group(1)) if m else len(self.structured)
            return schema(idx=idx, title=f"章节{idx}", goal="推进具体剧情冲突", conflict="测试冲突", word_target=1200)
        if name == "QAReport":
            return schema(scores={"consistency": 82, "character": 82, "plot": 82,
                                  "world": 82, "readability": 82, "hook": 82}, issues=[], verdict="pass")
        raise RuntimeError("unexpected schema " + name)

    async def chat_text(self, prompt, **kw):
        self.texts += 1
        return LLMTextResult(text=("测试正文内容一段。" * 300),
                             usage=LLMUsage(tokens_in=100, tokens_out=200, model=kw.get("model") or "fake-model"),
                             finish_reason="stop")


def _new_job(job_id="jobtest1", budget=50.0, target=2):
    from backend.app.db.models import CreationJob
    return CreationJob(
        job_id=job_id, content_type="novel", workflow_version="novel-v1",
        stage="concept", status="draft", title="", owner_user_id=1,
        payload_json=json.dumps({"params": {"theme": "少年成长", "genre": "玄幻",
                                            "target_chapters": target, "words_per_chapter": 1200}}),
        budget_cny=budget,
        created_at=datetime.now(UTC).replace(tzinfo=None),
        updated_at=datetime.now(UTC).replace(tzinfo=None),
    )


# ---------------- 纯函数 ----------------
def test_qa_placeholder_and_truncation():
    report = qa.evaluate("主角走进房间，他", word_target=100)
    dims = {i.dimension for i in report.issues}
    assert "placeholder" in dims and "truncation" in dims
    assert report.verdict == "needs_human"


def test_qa_pass():
    text = ("少年握紧长剑，踏上石阶。" * 400) + "。"
    report = qa.evaluate(text, word_target=1200,
                         llm_scores={"consistency": 85, "character": 85, "plot": 85,
                                     "world": 85, "readability": 85, "hook": 85})
    assert report.scores["overall"] > 75 and report.verdict == "pass"


def test_exporter_formats_and_label():
    assert exporter.chapter_heading(3, "风起") == "第3章 风起"
    content, filename, _ = exporter.export_bytes("测试书", [(1, "开端", "正文。")], "txt")
    s = content.decode("utf-8")
    assert filename == "测试书.txt" and "第1章 开端" in s and "AI" in s
    md, _, _ = exporter.export_bytes("测试书", [(1, "开端", "正文。")], "md")
    assert b"AI" in md


def test_export_epub():
    try:
        import ebooklib  # noqa: F401
    except Exception:
        pytest.skip("ebooklib 未安装")
    data, filename, media = exporter.export_bytes("测试书", [(1, "开端", "正文。")], "epub")
    assert filename.endswith(".epub") and media == "application/epub+zip" and len(data) > 100


def test_schemas_defaults():
    assert ConceptCard().audience == "general"
    assert OutlineTree().chapters == []
    assert QAReport().verdict == "pass"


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
    await orchestrator.run_stage("job_e2e", "qa", 2)
    fin = await orchestrator.run_stage("job_e2e", "finalize")
    assert fin["status"] == "ready" and fin["chapters"] == 2

    from backend.app.db.models import (CreationJob, NovelChapterDraft, NovelBible,
                                       NovelCharacter, NovelChapterSummary, NovelFactLedger, NovelQaReport)
    from sqlalchemy import select
    job = await db_session.get(CreationJob, "job_e2e")
    assert job.status == "ready"
    assert (await db_session.get(NovelBible, "job_e2e")) is not None
    chars = (await db_session.execute(select(NovelCharacter).where(NovelCharacter.job_id == "job_e2e"))).scalars().all()
    assert len(chars) == 1
    summ = (await db_session.execute(select(NovelChapterSummary).where(NovelChapterSummary.job_id == "job_e2e"))).scalars().all()
    assert len(summ) == 2
    led = (await db_session.execute(select(NovelFactLedger).where(NovelFactLedger.job_id == "job_e2e"))).scalars().all()
    assert len(led) >= 1  # 伏笔台账（同 key 去重）
    qa_rows = (await db_session.execute(select(NovelQaReport).where(NovelQaReport.job_id == "job_e2e"))).scalars().all()
    assert len(qa_rows) >= 1


async def test_run_all(db_session, monkeypatch):
    fake = FakeNovelLLM()
    monkeypatch.setattr(orchestrator, "get_llm", lambda: fake)
    db_session.add(_new_job("job_all"))
    await db_session.commit()
    r = await orchestrator.run_stage("job_all", "run_all")
    assert r["status"] == "ready" and r["chapters"] == 2


async def test_model_routing(db_session, monkeypatch):
    from backend.app.core import config as cfgmod
    monkeypatch.setattr(cfgmod.settings, "NOVEL_DEFAULT_ROLE_MODELS", '{"concept": "modelC", "extract": "modelE"}')
    fake = FakeNovelLLM()
    monkeypatch.setattr(orchestrator, "get_llm", lambda: fake)
    db_session.add(_new_job("job_route"))
    await db_session.commit()
    await orchestrator.run_stage("job_route", "concept")
    assert "modelC" in fake.models


async def test_version_increment(db_session, monkeypatch):
    fake = FakeNovelLLM()
    monkeypatch.setattr(orchestrator, "get_llm", lambda: fake)
    db_session.add(_new_job("job_ver"))
    await db_session.commit()
    meta = ChapterMeta(title="t", summary={}, hook_type="x")
    v1 = await orchestrator._save_draft("job_ver", 1, "正文一。", meta)
    v2 = await orchestrator._save_draft("job_ver", 1, "正文二。", meta)
    assert (v1, v2) == (1, 2)


async def test_save_draft_never_writes_blank_title(db_session):
    from backend.app.db.models import NovelChapterDraft
    from sqlalchemy import select
    meta = ChapterMeta(title="", summary={})
    await orchestrator._save_draft("job_blank_title", 7, "正文。", meta)
    row = (await db_session.execute(select(NovelChapterDraft).where(
        NovelChapterDraft.job_id == "job_blank_title", NovelChapterDraft.chapter_idx == 7))).scalar_one()
    assert row.title == "章节7"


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


async def test_queue_resubmit_after_success(db_session):
    from backend.app.services import novel_queue
    a = await novel_queue.submit("job_rq", "write", chapter_idx=1)
    await novel_queue._finish(a["id"], "success")
    b = await novel_queue.submit("job_rq", "write", chapter_idx=1)  # 终态重跑不应 500
    assert b["id"] == a["id"] and b["status"] == "queued"


async def test_finalize_auto_rechecks_unchecked_chapter(db_session, monkeypatch):
    fake = FakeNovelLLM(); monkeypatch.setattr(orchestrator, "get_llm", lambda: fake)
    db_session.add(_new_job("job_gate", target=1)); await db_session.commit()
    for st in ("concept", "bible", "characters", "outline", "freeze"):
        await orchestrator.run_stage("job_gate", st)
    await orchestrator.run_stage("job_gate", "write", 1)  # 有稿但未质检
    fin = await orchestrator.run_stage("job_gate", "finalize")
    assert fin["status"] == "ready" and not fin.get("blocking_chapters")


async def test_cancel_skips_generation(db_session, monkeypatch):
    fake = FakeNovelLLM(); monkeypatch.setattr(orchestrator, "get_llm", lambda: fake)
    db_session.add(_new_job("job_cancel", target=1)); await db_session.commit()
    from backend.app.db.models import CreationJob
    j = await db_session.get(CreationJob, "job_cancel"); j.status = "cancelled"; await db_session.commit()
    r = await orchestrator.run_stage("job_cancel", "write", 1)
    assert r.get("skipped") and r.get("status") == "cancelled"


def test_stage_precondition_order_and_lock():
    from backend.app.services.novel.orchestrator import stage_precondition
    assert stage_precondition("draft", {}, "bible") is not None          # 缺①立意
    assert stage_precondition("draft", {"concept": {"title": "x"}}, "bible") is None
    assert stage_precondition("draft", {"concept": {}, "bible": {"world": "x"}}, "characters") is None
    assert stage_precondition("draft", {}, "write") is not None          # 未锁定大纲
    assert stage_precondition("ready", {"concept": {}, "bible": {}, "characters": {},
                                        "outline": {"chapters": [1], "frozen": True}}, "concept") is not None
    assert stage_precondition("published", {}, "run_all") is not None
    assert stage_precondition("ready", {}, "qa") is None                 # 定稿后仍可质检


def test_segment_count():
    from backend.app.services.novel.orchestrator import segment_count
    assert segment_count(1200, 3500) == 1
    assert segment_count(90000, 3500) == 26
    assert segment_count(3501, 3500) == 2


async def test_long_chapter_segmented_generation(db_session, monkeypatch):
    import json as _json
    from backend.app.db.models import CreationJob
    fake = FakeNovelLLM(); monkeypatch.setattr(orchestrator, "get_llm", lambda: fake)
    job = _new_job("job_seg", target=1)
    payload = {"params": {"target_chapters": 1, "words_per_chapter": 9000},
               "bible": {"world": "x"}, "characters": [],
               "outline": {"chapters": [{"idx": 1, "title": "长章", "goal": "g", "word_target": 9000}], "frozen": True}}
    job.payload_json = _json.dumps(payload, ensure_ascii=False)
    db_session.add(job); await db_session.commit()
    r = await orchestrator.run_stage("job_seg", "write", 1)
    assert r["chapter_idx"] == 1
    assert fake.texts == 3  # 9000 / 3500 → 3 段


async def test_outline_chunked_for_large_book(db_session, monkeypatch):
    fake = FakeNovelLLM(); monkeypatch.setattr(orchestrator, "get_llm", lambda: fake)
    db_session.add(_new_job("job_big", target=120)); await db_session.commit()
    await orchestrator.run_stage("job_big", "concept")
    await orchestrator.run_stage("job_big", "bible")
    await orchestrator.run_stage("job_big", "characters")
    await orchestrator.run_stage("job_big", "outline")
    payload = await orchestrator._get_payload("job_big")
    assert len(payload["outline"]["chapters"]) == 120
    assert payload["outline"]["chapters"][-1]["idx"] == 120
    assert fake.structured.count("OutlineTree") >= 12  # 120 / 10 → 至少 12 块


def test_truncation_end_markers_not_false_positive():
    from backend.app.services.novel.qa import _truncated
    assert _truncated("这是一个完整的结尾。\n\n（本章完）") is False
    assert _truncated("剧情还没结束，突然") is True
    assert _truncated("“你来了。”") is False


def test_exporter_cleans_titles_and_body():
    from backend.app.services.novel.exporter import chapter_heading, clean_body
    assert chapter_heading(9, "第七章 北坡之下") == "第9章 北坡之下"
    assert chapter_heading(1, "第一章") == "第1章"
    body = "## 第一章\n\n正文开始。\n\n（本章完）"
    cleaned = clean_body(body)
    assert cleaned == "正文开始。"


def test_valid_chapter_title():
    from backend.app.services.novel.orchestrator import valid_chapter_title
    assert valid_chapter_title("第一章") == ""
    assert valid_chapter_title("第9章 北坡之下") == "北坡之下"
    assert valid_chapter_title("无题") == ""
    assert valid_chapter_title("唤醒者") == "唤醒者"


def test_clean_body_removes_nonstandard_markdown_heading():
    from backend.app.services.novel.exporter import clean_body
    assert clean_body("## 第九天：最后采购\n\n正文。\n\n（本章完）") == "正文。"


def test_bad_title_style_numbered_cycle():
    from backend.app.services.novel.orchestrator import _bad_title_style
    assert _bad_title_style("第七轮") is True
    assert _bad_title_style("第七次循环") is True
    assert _bad_title_style("第七轮·共生") is True
    assert _bad_title_style("反向追踪") is False


async def test_queue_allows_different_jobs_concurrently_but_not_same_job(db_session):
    from backend.app.db.models import NovelQueueItem
    from backend.app.services import novel_queue
    now = novel_queue._utcnow()
    rows = [
        NovelQueueItem(job_id="job_qa", chapter_idx=0, stage="write", status="queued", params_hash="", created_at=now, updated_at=now),
        NovelQueueItem(job_id="job_qa", chapter_idx=1, stage="qa", status="queued", params_hash="", created_at=now, updated_at=now),
        NovelQueueItem(job_id="job_qb", chapter_idx=0, stage="write", status="queued", params_hash="", created_at=now, updated_at=now),
    ]
    db_session.add_all(rows)
    await db_session.commit()
    a = await novel_queue._claim_next()
    b = await novel_queue._claim_next()
    assert a is not None and b is not None
    assert a.job_id == "job_qa" and b.job_id == "job_qb"
    assert await novel_queue._claim_next() is None  # 同一本书的剩余项不会并行抢占
    novel_queue._RUNNING_JOBS.clear()


async def test_outline_single_quality_failure_stops_without_fake_plan(monkeypatch):
    async def bad_call(*args, **kwargs):
        return orchestrator.schemas.ChapterPlan(idx=83, title="第八十三章", goal="推进主线")
    monkeypatch.setattr(orchestrator, "_call_structured", bad_call)
    import pytest
    with pytest.raises(orchestrator.OutlineQualityError):
        await orchestrator._outline_single(
            "job_quality", 83, 120,
            concept_s='{"words_per_chapter": 2500}',
            bible_s="{}", chars_s="[]", previous="（开篇）", existing=[],
            theme="测试主题",
        )


async def test_outline_single_passes_full_title_registry(monkeypatch):
    captured = []

    async def capture_call(job_id, stage, prompt, *args, **kwargs):
        captured.append(prompt)
        return orchestrator.schemas.ChapterPlan(
            idx=1, title="新的章节", goal="主角发现新的线索并做出选择",
            conflict="线索与旧线索冲突", key_events=["发现线索"], hooks=["章末出现意外"],
        )
    monkeypatch.setattr(orchestrator, "_call_structured", capture_call)
    existing = [f"旧标题{i}" for i in range(80)]
    await orchestrator._outline_single(
        "job_registry", 1, 120,
        concept_s='{"words_per_chapter": 2500}', bible_s="{}", chars_s="[]",
        previous="（开篇）", existing=existing, theme="测试主题", main_line="测试主线",
    )
    assert captured and "旧标题0" in captured[0] and "旧标题79" in captured[0]


async def test_run_full_pipeline_resumes_existing_outline_without_regenerating(db_session, monkeypatch):
    fake = FakeNovelLLM()
    monkeypatch.setattr(orchestrator, "get_llm", lambda: fake)
    job = _new_job("job_resume", target=2)
    payload = {
        "params": {"target_chapters": 2, "words_per_chapter": 1200},
        "concept": {"title": "试炼之路", "premise": "少年踏入险境", "target_chapters": 2,
                    "words_per_chapter": 1200},
        "bible": {"world": "九州"},
        "characters": [{"name": "陆子虞", "role": "主角"}],
        "outline": {"main_line": "成长", "frozen": True, "chapters": [
            {"idx": 1, "title": "初入江湖", "goal": "入宗", "conflict": "门规冲突",
             "key_events": ["入宗"], "hooks": ["神秘玉佩"], "word_target": 1200},
            {"idx": 2, "title": "初战", "goal": "试炼", "conflict": "对手挑衅",
             "key_events": ["试炼"], "hooks": ["暗处目光"], "word_target": 1200},
        ]},
    }
    job.payload_json = json.dumps(payload, ensure_ascii=False)
    db_session.add(job); await db_session.commit()

    async def should_not_call(*args, **kwargs):
        raise AssertionError("已有完整基础资料时不应重新生成前置阶段")
    for name in ("gen_concept", "gen_bible", "gen_characters", "gen_outline", "freeze_outline"):
        monkeypatch.setattr(orchestrator, name, should_not_call)

    r = await orchestrator.run_full_pipeline("job_resume")
    assert r.get("status") in ("ready", "published")
    assert len(fake.structured) > 0


async def test_outline_single_auto_repairs_invalid_title(monkeypatch):
    calls = []

    async def fake_call(job_id, stage, prompt, schema, **kwargs):
        calls.append(schema.__name__)
        if schema.__name__ == "ChapterTitle":
            return schema(title="新生的火光")
        return schema(idx=57, title="第57章", goal="林动在绝境中发现新的线索并作出选择",
                       conflict="旧势力追杀", key_events=["发现线索"], hooks=["黑影出现"])
    monkeypatch.setattr(orchestrator, "_call_structured", fake_call)
    c = await orchestrator._outline_single(
        "job_repair", 57, 120, concept_s='{"words_per_chapter": 2500}',
        bible_s="{}", chars_s="[]", previous="（开篇）", existing=[], theme="测试主题",
    )
    assert c.title == "新生的火光"
    assert "ChapterTitle" in calls


def test_character_name_diversity_gate():
    chars = [
        {"name": "林动"}, {"name": "林尘"}, {"name": "苏婉"}, {"name": "大祭司"},
    ]
    issues = orchestrator._character_name_issues(chars, ["林尘"])
    text = "；".join(issues)
    assert "林动" in text or "林尘" in text
    assert "苏婉" in text or "模板" in text
    assert "大祭司" in text


def test_chapter_meta_normalizes_list_shape():
    from backend.app.services.novel.schemas import ChapterMeta
    meta = ChapterMeta.model_validate(["矿道中林尘继续追踪，凶兽可能苏醒。"])
    assert meta.summary["events"] == ["矿道中林尘继续追踪，凶兽可能苏醒。"]
    assert meta.title == ""


def test_structured_schema_shape_normalization():
    from backend.app.services.novel.schemas import ChapterPlan, OutlineTree, QAReport
    plan = ChapterPlan.model_validate(["事件一", "事件二"])
    assert plan.key_events == ["事件一", "事件二"]
    tree = OutlineTree.model_validate([{"idx": 1, "title": "开端", "goal": "主角出发"}])
    assert len(tree.chapters) == 1 and tree.chapters[0].title == "开端"
    report = QAReport.model_validate([{"dimension": "plot", "severity": "low", "evidence": "ok"}])
    assert len(report.issues) == 1
