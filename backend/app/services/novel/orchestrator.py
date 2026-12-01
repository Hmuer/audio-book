"""小说创作阶段编排（P0）。

每个阶段函数自行完成：读取 job/payload → 调 LLM → 记账 → 落库。
被 novel_queue 的 worker 或单元测试直接调用。
"""
from __future__ import annotations

import json
import logging
from pathlib import Path

from sqlalchemy import select, delete

from ...db.session import get_session_factory
from ...db.models import CreationJob, NovelOutline, NovelChapterDraft
from ...core.config import settings
from ...ai.factory import get_llm
from . import schemas, prompts, memory, qa, exporter
from .usage import record_usage, check_budget

logger = logging.getLogger("novel.orchestrator")


# ---------------------------------------------------------------------------
# 存取辅助
# ---------------------------------------------------------------------------
def _data_dir(job_id: str) -> Path:
    d = Path(settings.DATA_DIR) / "novel" / job_id / "chapters"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _body_path(job_id: str, idx: int, version: int) -> Path:
    return _data_dir(job_id) / f"{int(idx):05d}_v{int(version)}.txt"


async def _get_job(job_id: str) -> CreationJob | None:
    factory = get_session_factory()
    async with factory() as s:
        return await s.get(CreationJob, job_id)


async def _get_payload(job_id: str) -> dict:
    job = await _get_job(job_id)
    if not job or not job.payload_json:
        return {}
    try:
        return json.loads(job.payload_json)
    except Exception:
        return {}


async def _set_payload(job_id: str, payload: dict) -> None:
    factory = get_session_factory()
    async with factory() as s:
        job = await s.get(CreationJob, job_id)
        if job:
            job.payload_json = json.dumps(payload, ensure_ascii=False)
            await s.commit()


async def _set_job(job_id: str, **fields) -> None:
    factory = get_session_factory()
    async with factory() as s:
        job = await s.get(CreationJob, job_id)
        if not job:
            return
        for k, v in fields.items():
            setattr(job, k, v)
        await s.commit()


def _usage_sink(holder: dict):
    def sink(u):
        holder["usage"] = u
    return sink


async def _call_structured(job_id: str, stage: str, prompt: str, schema, *,
                           system_prompt: str, temperature: float = 0.8,
                           max_tokens: int = 4000, chapter_idx: int = 0):
    holder: dict = {}
    result = await get_llm().chat_structured(
        prompt, schema, system_prompt=system_prompt,
        temperature=temperature, max_tokens=max_tokens,
        usage_sink=_usage_sink(holder),
    )
    if holder.get("usage") is not None:
        await record_usage(job_id, chapter_idx=chapter_idx, stage=stage, usage=holder["usage"])
        await check_budget(job_id)
    return result


# ---------------------------------------------------------------------------
# 阶段实现
# ---------------------------------------------------------------------------
async def gen_concept(job_id: str) -> dict:
    payload = await _get_payload(job_id)
    p = payload.get("params", {})
    prompt = prompts.render(
        "concept",
        genre=p.get("genre", ""), subgenre=p.get("subgenre", ""),
        audience=p.get("audience", "general"),
        target_chapters=p.get("target_chapters", 20),
        words_per_chapter=p.get("words_per_chapter", settings.NOVEL_CHAPTER_WORDS),
        theme=p.get("theme", ""),
    )
    card = await _call_structured(job_id, "concept", prompt, schemas.ConceptCard,
                                  system_prompt="你是资深中文网文策划", temperature=0.9, max_tokens=2000)
    payload["concept"] = card.model_dump()
    await _set_payload(job_id, payload)
    await _set_job(job_id, stage="concept", status="in_review", title=card.title or "")
    return {"stage": "concept", "title": card.title}


async def gen_bible(job_id: str) -> dict:
    payload = await _get_payload(job_id)
    concept = payload.get("concept", {})
    prompt = prompts.render("bible", concept=json.dumps(concept, ensure_ascii=False))
    bible = await _call_structured(job_id, "bible", prompt, schemas.StoryBible,
                                   system_prompt="你是小说世界观架构师", temperature=0.8, max_tokens=3000)
    payload["bible"] = bible.model_dump()
    await _set_payload(job_id, payload)
    await _set_job(job_id, stage="bible", status="in_review")
    return {"stage": "bible"}


async def gen_characters(job_id: str) -> dict:
    payload = await _get_payload(job_id)
    prompt = prompts.render(
        "characters",
        concept=json.dumps(payload.get("concept", {}), ensure_ascii=False),
        bible=json.dumps(payload.get("bible", {}), ensure_ascii=False),
    )
    roster = await _call_structured(job_id, "characters", prompt, schemas.CharacterRoster,
                                    system_prompt="你是小说角色设计师", temperature=0.8, max_tokens=3000)
    payload["characters"] = [c.model_dump() for c in roster.characters]
    await _set_payload(job_id, payload)
    await _set_job(job_id, stage="characters", status="in_review")
    return {"stage": "characters", "count": len(roster.characters)}


async def gen_outline(job_id: str) -> dict:
    payload = await _get_payload(job_id)
    concept = payload.get("concept", {})
    target = int(payload.get("params", {}).get("target_chapters")
                 or concept.get("target_chapters") or 20)
    prompt = prompts.render(
        "outline", target_chapters=target,
        concept=json.dumps(concept, ensure_ascii=False),
        bible=json.dumps(payload.get("bible", {}), ensure_ascii=False),
        characters=json.dumps(payload.get("characters", []), ensure_ascii=False),
    )
    tree = await _call_structured(job_id, "outline", prompt, schemas.OutlineTree,
                                  system_prompt="你是小说大纲策划", temperature=0.8, max_tokens=6000)
    chapters = list(tree.chapters)
    # 数量校验补齐（缺失则用占位章纲补足；多余则截断）
    if len(chapters) < target:
        for i in range(len(chapters) + 1, target + 1):
            chapters.append(schemas.ChapterPlan(idx=i, title=f"第{i}章", goal="推进主线", word_target=int(concept.get("words_per_chapter") or settings.NOVEL_CHAPTER_WORDS)))
    chapters = chapters[:target]
    for i, c in enumerate(chapters, start=1):
        c.idx = i
    payload["outline"] = {"main_line": tree.main_line, "volumes": [v.model_dump() for v in tree.volumes],
                          "chapters": [c.model_dump() for c in chapters], "frozen": False}
    await _set_payload(job_id, payload)
    # 落 novel_outline（章级），便于检索/展示
    factory = get_session_factory()
    async with factory() as s:
        await s.execute(delete(NovelOutline).where(NovelOutline.job_id == job_id))
        for c in chapters:
            s.add(NovelOutline(job_id=job_id, level="chapter", idx=c.idx, title=c.title,
                               summary=c.goal, data_json=json.dumps(c.model_dump(), ensure_ascii=False),
                               status="planned"))
        await s.commit()
    await _set_job(job_id, stage="outline", status="in_review")
    return {"stage": "outline", "chapters": len(chapters)}


async def freeze_outline(job_id: str) -> dict:
    payload = await _get_payload(job_id)
    if payload.get("outline"):
        payload["outline"]["frozen"] = True
    await _set_payload(job_id, payload)
    factory = get_session_factory()
    async with factory() as s:
        rows = (await s.execute(select(NovelOutline).where(NovelOutline.job_id == job_id))).scalars().all()
        for r in rows:
            r.status = "frozen"
        await s.commit()
    await _set_job(job_id, stage="chapter_plan", status="approved")
    return {"stage": "chapter_plan", "frozen": True}


def _find_plan(outline: dict, idx: int) -> dict:
    for c in outline.get("chapters", []):
        if int(c.get("idx", 0)) == int(idx):
            return c
    return {"idx": idx, "title": f"第{idx}章", "goal": "推进主线"}


async def _recent_summaries(job_id: str, before_idx: int, k: int) -> list[dict]:
    factory = get_session_factory()
    async with factory() as s:
        rows = (await s.execute(
            select(NovelChapterDraft).where(
                NovelChapterDraft.job_id == job_id,
                NovelChapterDraft.chapter_idx < before_idx,
            ).order_by(NovelChapterDraft.chapter_idx, NovelChapterDraft.version)
        )).scalars().all()
    out, seen = [], set()
    for r in reversed(rows):
        if r.chapter_idx in seen:
            continue
        seen.add(r.chapter_idx)
        try:
            out.append({"chapter_idx": r.chapter_idx,
                        "summary": json.loads(r.summary_json) if r.summary_json else {}})
        except Exception:
            out.append({"chapter_idx": r.chapter_idx, "summary": {}})
    out.reverse()
    return out[-int(k or 8):]


async def _current_draft(job_id: str, idx: int) -> NovelChapterDraft | None:
    factory = get_session_factory()
    async with factory() as s:
        row = (await s.execute(
            select(NovelChapterDraft).where(
                NovelChapterDraft.job_id == job_id,
                NovelChapterDraft.chapter_idx == idx,
            ).order_by(NovelChapterDraft.version.desc()).limit(1)
        )).scalar_one_or_none()
    return row


def _read_body(path: str) -> str:
    try:
        return Path(path).read_text(encoding="utf-8")
    except Exception:
        return ""


async def gen_chapter(job_id: str, chapter_idx: int) -> dict:
    payload = await _get_payload(job_id)
    outline = payload.get("outline", {})
    plan = _find_plan(outline, chapter_idx)
    k = int(settings.NOVEL_SUMMARY_LAST_K or 8)
    recent = await _recent_summaries(job_id, chapter_idx, k)
    word_target = int(plan.get("word_target") or settings.NOVEL_CHAPTER_WORDS)
    prompt = prompts.render(
        "chapter_prose",
        bible=memory.format_bible(payload.get("bible")),
        characters=memory.format_characters(payload.get("characters")),
        recent_summaries=memory.format_recent_summaries(recent, k),
        chapter_plan=memory.format_chapter_plan(plan),
        word_target=word_target,
    )
    text_res = await get_llm().chat_text(
        prompt, system_prompt="你是专业中文小说作家", temperature=0.85,
        max_tokens=int(settings.NOVEL_CHAPTER_MAX_TOKENS or 6000),
    )
    prose = text_res.text
    await record_usage(job_id, chapter_idx=chapter_idx, stage="prose", usage=text_res.usage)
    await check_budget(job_id)

    # 结构化元信息（标题/摘要/连贯性）——正文之外单独调用
    meta_prompt = prompts.render("chapter_meta", prose=prose[:8000])
    meta = await _call_structured(job_id, "chapter_meta", meta_prompt, schemas.ChapterMeta,
                                   system_prompt="你是小说编辑", temperature=0.2,
                                   max_tokens=1500, chapter_idx=chapter_idx)

    # 落库：版本号 = 现有最大 + 1
    factory = get_session_factory()
    async with factory() as s:
        rows = (await s.execute(
            select(NovelChapterDraft.version).where(
                NovelChapterDraft.job_id == job_id,
                NovelChapterDraft.chapter_idx == chapter_idx,
            )
        )).scalars().all()
        version = (max(rows) + 1) if rows else 1
    body_path = _body_path(job_id, chapter_idx, version)
    body_path.write_text(prose, encoding="utf-8")
    word_count = qa.count_chinese_words(prose)
    factory = get_session_factory()
    async with factory() as s:
        s.add(NovelChapterDraft(
            job_id=job_id, chapter_idx=chapter_idx, volume_idx=0,
            title=meta.title or plan.get("title", ""), body_path=str(body_path),
            word_count=word_count, status="draft",
            summary_json=json.dumps(meta.model_dump(), ensure_ascii=False),
            version=version,
        ))
        await s.commit()
    await _set_job(job_id, stage="writing", status="running")
    return {"stage": "writing", "chapter_idx": chapter_idx, "word_count": word_count, "version": version}


async def run_qa(job_id: str, chapter_idx: int) -> dict:
    draft = await _current_draft(job_id, chapter_idx)
    if draft is None:
        return {"stage": "qa", "chapter_idx": chapter_idx, "verdict": "missing"}
    prose = _read_body(draft.body_path)
    payload = await _get_payload(job_id)
    # LLM 一致性检查（可选，失败则只用硬规则）
    llm_scores = None
    try:
        check_prompt = prompts.render(
            "chapter_check", bible=memory.format_bible(payload.get("bible")), prose=prose[:8000],
        )
        report = await _call_structured(job_id, "qa", check_prompt, schemas.QAReport,
                                        system_prompt="你是严格的小说质检编辑", temperature=0.1,
                                        max_tokens=1500, chapter_idx=chapter_idx)
        llm_scores = report.scores
    except Exception as e:  # 质检失败不阻断
        logger.warning(f"[novel] LLM qa failed job={job_id[:8]} ch={chapter_idx}: {type(e).__name__}: {e}")
    plan = _find_plan(payload.get("outline", {}), chapter_idx)
    word_target = int(plan.get("word_target") or settings.NOVEL_CHAPTER_WORDS)
    final_report = qa.evaluate(prose, word_target, llm_scores=llm_scores)
    status = "final" if final_report.verdict == "pass" else ("needs_human" if final_report.verdict == "needs_human" else "revising")
    factory = get_session_factory()
    async with factory() as s:
        d = await s.get(NovelChapterDraft, draft.id)
        if d:
            d.qa_json = json.dumps(final_report.model_dump(), ensure_ascii=False)
            d.status = status
            await s.commit()
    return {"stage": "qa", "chapter_idx": chapter_idx, "verdict": final_report.verdict, "overall": final_report.scores.get("overall")}


async def finalize_job(job_id: str) -> dict:
    payload = await _get_payload(job_id)
    factory = get_session_factory()
    async with factory() as s:
        rows = (await s.execute(
            select(NovelChapterDraft).where(NovelChapterDraft.job_id == job_id)
        )).scalars().all()
        job = await s.get(CreationJob, job_id)
        title = (job.title if job else "") or payload.get("concept", {}).get("title", "") or "未命名"
        # 取每章最新版本
        latest: dict[int, NovelChapterDraft] = {}
        for r in rows:
            if r.chapter_idx not in latest or r.version > latest[r.chapter_idx].version:
                latest[r.chapter_idx] = r
        chapters = []
        for idx in sorted(latest):
            r = latest[idx]
            chapters.append((idx, r.title, _read_body(r.body_path)))
        concept = payload.get("concept", {})
        metadata = {
            "description": concept.get("premise", ""),
            "selling_points": "、".join(concept.get("selling_points", []) or []),
        }
        md = exporter.assemble_markdown(title, chapters, metadata)
        # 落定稿文件到 data 目录（便于下载/审计）
        out_dir = Path(settings.DATA_DIR) / "novel" / job_id
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "final.md").write_text(md, encoding="utf-8")
        if job:
            job.title = title
            job.result_json = json.dumps({"chapter_count": len(chapters),
                                          "final_md": str(out_dir / "final.md")}, ensure_ascii=False)
            job.stage = "finalize"
            job.status = "ready"
            await s.commit()
    return {"stage": "finalize", "chapters": len(chapters), "status": "ready"}


STAGE_HANDLERS = {
    "concept": lambda jid, idx: gen_concept(jid),
    "bible": lambda jid, idx: gen_bible(jid),
    "characters": lambda jid, idx: gen_characters(jid),
    "outline": lambda jid, idx: gen_outline(jid),
    "freeze": lambda jid, idx: freeze_outline(jid),
    "write": lambda jid, idx: gen_chapter(jid, idx),
    "qa": lambda jid, idx: run_qa(jid, idx),
    "finalize": lambda jid, idx: finalize_job(jid),
}


async def run_stage(job_id: str, stage: str, chapter_idx: int = 0) -> dict:
    handler = STAGE_HANDLERS.get(stage)
    if handler is None:
        raise ValueError(f"未知阶段: {stage}")
    return await handler(job_id, int(chapter_idx or 0))
