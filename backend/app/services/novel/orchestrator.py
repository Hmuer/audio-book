"""小说创作阶段编排（P0 + P1）。

每个阶段函数自读 job/payload → 调 LLM → 记账 → 落库（含故事圣经/角色/摘要/台账/质检）。
P1：RAG-lite 事实锚点、双轨/伏笔台账、检查型质检+定向返修、按角色模型路由、分卷、run-all。
"""
from __future__ import annotations

import json
import logging
import math
import re
from pathlib import Path

from sqlalchemy import select, delete
from sqlalchemy.exc import IntegrityError

from ...db.session import get_session_factory
from .. import artifacts
from . import files as novel_files
from ...db.models import (
    CreationJob, NovelOutline, NovelChapterDraft, NovelBible, NovelCharacter,
    NovelChapterSummary, NovelFactLedger, NovelQaReport,
)
from ...core.config import settings
from ...ai.factory import get_llm
from . import schemas, prompts, memory, qa, exporter
from . import names as novel_names
from .usage import record_usage, check_budget
from .model_router import role_model

logger = logging.getLogger("novel.orchestrator")


class OutlineQualityError(RuntimeError):
    """大纲质量未达标：停止任务，绝不伪造章纲继续写正文。"""


class CharacterQualityError(OutlineQualityError):
    """角色命名/角色配置质量未达标：自动修复，不进入后续大纲。"""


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


async def _name_view(job_id: str) -> dict:
    """起名阶段的只读视图：台账上下文 + 渲染后的灵感字段 + 可用名清单块。

    任何异常都返回空视图（渲染器把占位符清掉，按旧行为继续），不影响创作主流程。
    """
    try:
        return await novel_names.prompt_name_context(job_id)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[novel] name view failed job={str(job_id)[:8]}: {type(e).__name__}: {e}")
        return {}


def _name_mapping(view: dict | None) -> dict:
    return dict((view or {}).get("mapping") or {})


def _name_san(view: dict | None, text) -> str:
    """LLM 输入文本：已起名的槽位换成台账真名，未解析的占位符直接清掉。"""
    return novel_names.sanitize_for_prompt(text, _name_mapping(view))


def _name_avail(view: dict | None) -> str:
    return str((view or {}).get("available_names") or "")


def _name_theme(payload: dict, view: dict | None) -> str:
    """主题文本：优先用渲染后的主题（含真实人名），跳过起名时退回原文清理版。"""
    fields = (view or {}).get("fields") or {}
    theme = str(fields.get("theme") or "")
    if theme.strip():
        return theme
    raw = str((payload.get("params", {}) or {}).get("theme") or "")
    return _name_san(view, raw) if raw else ""


async def _set_job(job_id: str, **fields) -> None:
    factory = get_session_factory()
    async with factory() as s:
        job = await s.get(CreationJob, job_id)
        if not job:
            return
        for k, v in fields.items():
            setattr(job, k, v)
        await s.commit()


async def _active_state(job_id: str) -> str:
    job = await _get_job(job_id)
    return job.status if job else "failed"


async def _update_character_states(job_id: str, meta: "schemas.ChapterMeta") -> None:
    changes = (meta.summary or {}).get("character_changes") or []
    if not changes:
        return
    factory = get_session_factory()
    async with factory() as s:
        for ch in changes:
            if not isinstance(ch, dict):
                continue
            name = ch.get("name")
            if not name:
                continue
            row = (await s.execute(
                select(NovelCharacter).where(NovelCharacter.job_id == job_id, NovelCharacter.name == str(name))
            )).scalar_one_or_none()
            if row is not None:
                row.state_json = json.dumps({"current_state": ch.get("change", "")}, ensure_ascii=False)
        await s.commit()


def _usage_sink(holder: dict):
    def sink(u):
        holder["usage"] = u
    return sink


async def _call_structured(job_id: str, stage: str, prompt: str, schema, *,
                           system_prompt: str, temperature: float = 0.8,
                           max_tokens: int = 4000, chapter_idx: int = 0,
                           role: str | None = None):
    holder: dict = {}
    result = await get_llm().chat_structured(
        prompt, schema, system_prompt=system_prompt,
        temperature=temperature, max_tokens=max_tokens,
        model=role_model(role or stage),
        usage_sink=_usage_sink(holder),
    )
    if holder.get("usage") is not None:
        await record_usage(job_id, chapter_idx=chapter_idx, stage=stage, usage=holder["usage"])
        await check_budget(job_id)
    return result


async def _chat_text(job_id: str, stage: str, prompt: str, *, role: str,
                     max_tokens: int, temperature: float = 0.85, chapter_idx: int = 0) -> str:
    res = await get_llm().chat_text(
        prompt, system_prompt="你是专业中文小说作家", temperature=temperature,
        max_tokens=max_tokens, model=role_model(role),
    )
    await record_usage(job_id, chapter_idx=chapter_idx, stage=stage, usage=res.usage)
    await check_budget(job_id)
    return res.text


# ---------------------------------------------------------------------------
# 落库：圣经 / 角色 / 摘要 / 台账 / 质检
# ---------------------------------------------------------------------------
async def _persist_bible(job_id: str, bible: dict) -> None:
    factory = get_session_factory()
    async with factory() as s:
        row = await s.get(NovelBible, job_id)
        if row is None:
            row = NovelBible(job_id=job_id)
            s.add(row)
        row.world_json = json.dumps(bible.get("world", ""), ensure_ascii=False)
        for k in ("power_system", "timeline", "factions", "glossary"):
            setattr(row, f"{k}_json", json.dumps(bible.get(k, []), ensure_ascii=False))
        await s.commit()


async def _persist_characters(job_id: str, characters: list) -> None:
    factory = get_session_factory()
    async with factory() as s:
        await s.execute(delete(NovelCharacter).where(NovelCharacter.job_id == job_id))
        for c in characters:
            s.add(NovelCharacter(
                job_id=job_id, name=str(c.get("name", "")), role=str(c.get("role", "supporting")),
                profile_json=json.dumps(c, ensure_ascii=False),
                state_json=json.dumps({"current_state": c.get("current_state", "")}, ensure_ascii=False),
            ))
        await s.commit()


async def _persist_summary(job_id: str, idx: int, meta: schemas.ChapterMeta) -> None:
    factory = get_session_factory()
    async with factory() as s:
        row = (await s.execute(
            select(NovelChapterSummary).where(
                NovelChapterSummary.job_id == job_id, NovelChapterSummary.chapter_idx == idx)
        )).scalar_one_or_none()
        if row is None:
            row = NovelChapterSummary(job_id=job_id, chapter_idx=idx)
            s.add(row)
        row.summary_json = json.dumps(meta.model_dump(), ensure_ascii=False)
        await s.commit()


async def _persist_ledger(job_id: str, idx: int, meta: schemas.ChapterMeta) -> None:
    summ = meta.summary or {}
    planted = summ.get("foreshadow_planted") or []
    paid = summ.get("foreshadow_paid") or []
    factory = get_session_factory()
    async with factory() as s:
        for key in planted:
            _exists = (await s.execute(
                select(NovelFactLedger).where(
                    NovelFactLedger.job_id == job_id, NovelFactLedger.kind == "foreshadow",
                    NovelFactLedger.key == str(key)[:256], NovelFactLedger.status == "open")
            )).scalar_one_or_none()
            if _exists is not None:
                continue
            s.add(NovelFactLedger(job_id=job_id, kind="foreshadow", key=str(key)[:256],
                                 value_json=json.dumps({"text": key}, ensure_ascii=False),
                                 opened_idx=idx, status="open"))
        for key in paid:
            rows = (await s.execute(
                select(NovelFactLedger).where(
                    NovelFactLedger.job_id == job_id, NovelFactLedger.kind == "foreshadow",
                    NovelFactLedger.key == str(key)[:256], NovelFactLedger.status == "open")
            )).scalars().all()
            if rows:
                for r in rows:
                    r.status = "closed"
                    r.closed_idx = idx
            else:
                s.add(NovelFactLedger(job_id=job_id, kind="foreshadow", key=str(key)[:256],
                                     value_json=json.dumps({"text": key}, ensure_ascii=False),
                                     opened_idx=idx, closed_idx=idx, status="closed"))
        await s.commit()


async def _persist_qa(job_id: str, idx: int, report: schemas.QAReport, model: str = "") -> None:
    factory = get_session_factory()
    async with factory() as s:
        s.add(NovelQaReport(
            job_id=job_id, chapter_idx=idx,
            scores_json=json.dumps(report.scores, ensure_ascii=False),
            issues_json=json.dumps([i.model_dump() for i in report.issues], ensure_ascii=False),
            verdict=report.verdict, model=model,
        ))
        await s.commit()


# ---------------------------------------------------------------------------
# RAG-lite 事实锚点 + 记忆
# ---------------------------------------------------------------------------
async def _rag_facts(job_id: str, plan: dict, limit: int = 6) -> str:
    """从章摘要 + 未回收伏笔 + 术语表做关键词检索，返回事实锚点文本。"""
    terms = [str(x) for x in (plan.get("cast") or [])]
    goal = str(plan.get("goal", ""))
    terms += [t for t in [goal[:12]] if t]
    factory = get_session_factory()
    async with factory() as s:
        summaries = (await s.execute(
            select(NovelChapterSummary).where(NovelChapterSummary.job_id == job_id)
            .order_by(NovelChapterSummary.chapter_idx)
        )).scalars().all()
        open_fs = (await s.execute(
            select(NovelFactLedger).where(
                NovelFactLedger.job_id == job_id, NovelFactLedger.kind == "foreshadow",
                NovelFactLedger.status == "open")
        )).scalars().all()
    candidates: list[tuple[int, str]] = []
    for r in summaries:
        try:
            sdata = json.loads(r.summary_json or "{}")
        except Exception:
            sdata = {}
        text = json.dumps(sdata, ensure_ascii=False)
        score = sum(1 for t in terms if t and t in text)
        if score > 0:
            candidates.append((score, f"[第{r.chapter_idx}章摘要] {text[:300]}"))
    for f in open_fs[:limit]:
        candidates.append((1, f"[未回收伏笔·{f.key}] 埋设于第{f.opened_idx}章，需在本章/后续回收"))
    candidates.sort(key=lambda x: -x[0])
    picked = [c[1] for c in candidates[:limit]]
    return "\n".join(picked) if picked else "（无）"


async def _recent_summaries(job_id: str, before_idx: int, k: int) -> list[dict]:
    factory = get_session_factory()
    async with factory() as s:
        rows = (await s.execute(
            select(NovelChapterSummary).where(
                NovelChapterSummary.job_id == job_id,
                NovelChapterSummary.chapter_idx < before_idx,
            ).order_by(NovelChapterSummary.chapter_idx)
        )).scalars().all()
    out = []
    for r in rows:
        try:
            out.append({"chapter_idx": r.chapter_idx, "summary": json.loads(r.summary_json or "{}")})
        except Exception:
            out.append({"chapter_idx": r.chapter_idx, "summary": {}})
    return out[-int(k or 8):]


# ---------------------------------------------------------------------------
# 阶段实现
# ---------------------------------------------------------------------------
async def gen_concept(job_id: str) -> dict:
    payload = await _get_payload(job_id)
    p = payload.get("params", {})
    view = await _name_view(job_id)
    raw_theme = str(p.get("theme", "") or "")
    raw_notes = str(p.get("notes", "") or "")
    # 起名阶段在 concept 之后：此时台账通常还没有名字。灵感带入的 theme/notes
    # 若带 {{...}}，就原样交给 concept 模板（模板要求原样保留、书名一律 {{WORK1}}），
    # 不注入「可用名清单」，避免「保留占位符」与「只许用清单名」互相打架。
    unresolved = bool(novel_names.find_residue_tokens(raw_theme)
                      or novel_names.find_residue_tokens(raw_notes))
    if (view or {}).get("has_slots") and not (view or {}).get("skipped") and not unresolved:
        theme = _name_theme(payload, view)
        notes = _name_san(view, raw_notes)
    else:
        theme = raw_theme
        notes = raw_notes
    prompt = prompts.render(
        "concept", genre=p.get("genre", ""), subgenre=p.get("subgenre", ""),
        audience=p.get("audience", "general"),
        target_chapters=p.get("target_chapters", 20),
        words_per_chapter=p.get("words_per_chapter", settings.NOVEL_CHAPTER_WORDS),
        theme=theme,
        notes=notes,
    )
    card = await _call_structured(job_id, "concept", prompt, schemas.ConceptCard,
                                  system_prompt="你是资深中文网文策划", temperature=0.9, max_tokens=2000,
                                  role="concept")
    payload["concept"] = card.model_dump()
    # L0 slot 保留检查：只诊断（写进 payload 供界面提示），不阻断后续阶段
    warnings = novel_names.concept_slot_report(
        {"title": "", "theme": raw_theme, "notes": raw_notes}, card.model_dump(),
        novel_names.job_slots(await _get_job(job_id)),
    )
    if warnings:
        payload["concept_slot_warnings"] = warnings
        logger.warning(f"[novel] concept slot warn job={str(job_id)[:8]}: {warnings[:3]}")
    else:
        payload.pop("concept_slot_warnings", None)
    await _set_payload(job_id, payload)
    # concept 书名可能是 {{WORK1}} 这类占位符：起名完成前不写 job.title，
    # 保留建项目时的标题；gen_names 会用渲染后的书名回填。
    _title = str(card.title or "").strip()
    if novel_names.find_residue_tokens(_title):
        await _set_job(job_id, stage="concept", status="in_review")
    else:
        await _set_job(job_id, stage="concept", status="in_review", title=_title)
    return {"stage": "concept", "title": _title, "slot_warnings": warnings}


async def gen_names(job_id: str) -> dict:
    """起名阶段：概念卡之后、设定圣经之前，按槽位规格自动采用推荐名。

    幂等：已锁定/已手选的名字一律不覆盖；旧任务无 `name_slots_json` 直接跳过。
    失败不抛：候选不足/台账异常都按旧行为继续（保留占位符→导出前拦截）。
    """
    job = await _get_job(job_id)
    if job is None:
        return {"stage": "names", "has_slots": False, "skipped": True, "reason": "job_missing"}
    slots = novel_names.job_slots(job)
    if not slots:
        payload = await _get_payload(job_id)
        payload.pop("names", None)
        payload.pop("names_error", None)
        await _set_payload(job_id, payload)
        await _set_job(job_id, stage="names", status="in_review")
        return {"stage": "names", "has_slots": False, "skipped": True,
                "reason": "no_slots", "generated": 0}
    ctx = await novel_names.ensure_names_for_job(job_id)
    if ctx.get("skipped"):
        # 用户显式跳过：不动台账、不补名
        await _set_job(job_id, stage="names", status="in_review")
        payload = await _get_payload(job_id)
        payload["names"] = {"skipped": True, "has_slots": True,
                            "names_version": int(getattr(job, "names_version", 0) or 0)}
        await _set_payload(job_id, payload)
        return {"stage": "names", "has_slots": True, "skipped": True,
                "reason": "user_skipped", "generated": 0}
    view = await _name_view(job_id)
    concept_title = str((view or {}).get("concept_title") or "").strip()
    payload = await _get_payload(job_id)
    payload["names"] = {
        "has_slots": True,
        "skipped": False,
        "generated": len(ctx.get("generated") or []),
        "degraded_slots": ctx.get("degraded_slots") or [],
        "failed_slots": ctx.get("failed_slots") or [],
        "unsupported_slots": ctx.get("unsupported_slots") or [],
        "unresolved_slots": ctx.get("unresolved_slots") or [],
        "naming_version": ctx.get("naming_version"),
        "names_version": int(getattr(job, "names_version", 0) or 0),
    }
    if ctx.get("error"):
        payload["names_error"] = ctx["error"]
    await _set_payload(job_id, payload)
    fields: dict = {"stage": "names", "status": "in_review"}
    if concept_title:
        fields["title"] = concept_title[:256]
    await _set_job(job_id, **fields)
    return {"stage": "names", "has_slots": True, "skipped": False,
            "generated": len(ctx.get("generated") or []),
            "degraded_slots": ctx.get("degraded_slots") or [],
            "failed_slots": ctx.get("failed_slots") or [],
            "unresolved_slots": ctx.get("unresolved_slots") or [],
            "concept_title": concept_title}


async def gen_bible(job_id: str) -> dict:
    payload = await _get_payload(job_id)
    view = await _name_view(job_id)
    prompt = prompts.render("bible",
                            concept=_name_san(view, json.dumps(payload.get("concept", {}), ensure_ascii=False)),
                            theme=_name_theme(payload, view),
                            available_names=_name_avail(view))
    bible = await _call_structured(job_id, "bible", prompt, schemas.StoryBible,
                                   system_prompt="你是小说世界观架构师", temperature=0.8, max_tokens=3000,
                                   role="bible")
    d = bible.model_dump()
    payload["bible"] = d
    await _set_payload(job_id, payload)
    await _persist_bible(job_id, d)
    await _set_job(job_id, stage="bible", status="in_review")
    return {"stage": "bible"}


CLICHED_CHARACTER_NAMES = {
    "林动", "林尘", "林轩", "林天", "林拓", "苏婉", "苏雪", "苏小冉",
    "叶辰", "叶凡", "萧炎", "顾清寒", "沈清歌", "楚风", "陆沉", "江辰",
    "秦墨", "白浅", "云澈", "夜玄", "龙傲天", "慕容雪", "上官婉儿",
    "血煞老祖", "血魔老祖",
}
_CHARACTER_TITLE_WORDS = {"主角", "男主", "女主", "反派", "角色a", "角色A", "大祭司", "宗主", "老祖", "长老", "掌门", "师父"}
_COMPOUND_SURNAMES = ("慕容", "上官", "欧阳", "司马", "诸葛", "东方", "南宫", "西门", "公孙", "夏侯", "皇甫", "尉迟", "令狐", "长孙", "宇文", "司徒", "司空", "端木", "独孤")


async def _existing_character_names(job_id: str, limit: int = 200) -> list[str]:
    """同用户小说已用角色名（含当前任务历史），用于跨书/重生成去重。"""
    job = await _get_job(job_id)
    if job is None:
        return []
    factory = get_session_factory()
    async with factory() as s:
        rows = (await s.execute(
            select(NovelCharacter.name)
            .join(CreationJob, CreationJob.job_id == NovelCharacter.job_id)
            .where(CreationJob.owner_user_id == job.owner_user_id)
            .order_by(NovelCharacter.id.desc()).limit(limit)
        )).scalars().all()
    out: list[str] = []
    for name in rows:
        clean = str(name or "").strip()
        if clean and clean not in out:
            out.append(clean)
    return out


def _character_surname(name: str) -> str:
    for surname in _COMPOUND_SURNAMES:
        if name.startswith(surname):
            return surname
    return name[:1]


def _character_name_issues(chars: list[dict], existing_names: list[str],
                           ledger_names: set[str] | None = None) -> list[str]:
    """向后兼容入口：硬问题 + 软提示一起返回（老测试直接 join 用）。"""
    hard, soft = _name_issue_split(chars, existing_names, ledger_names)
    return hard + soft


def _name_issue_split(chars: list[dict], existing_names: list[str],
                      ledger_names: set[str] | None = None) -> tuple[list[str], list[str]]:
    """角色命名校验分流。

    hard：空名/称号词/本书重名 —— 必须重试，重试耗尽也要拦住；
    soft：模板名/跨书重名/姓氏集中 —— 名字来自起名台账时只能提示（改了就违背台账），
          其余情况仍按硬问题处理（保持原有质量闸门）。
    """
    ledger = {str(n).strip() for n in (ledger_names or set()) if str(n).strip()}
    hard: list[str] = []
    soft: list[str] = []
    names = [str(c.get("name") or "").strip() for c in chars]
    for name in names:
        if not name:
            hard.append("存在空角色名")
        elif name in _CHARACTER_TITLE_WORDS:
            hard.append(f"角色名是称号/占位词：{name}")
        elif name in CLICHED_CHARACTER_NAMES:
            if name in ledger:
                soft.append(f"高频模板名来自起名台账，按台账保留：{name}")
            else:
                hard.append(f"使用了高频模板名：{name}")
        elif name in existing_names:
            if name in ledger:
                soft.append(f"与近期作品重名但来自起名台账，按台账保留：{name}")
            else:
                hard.append(f"角色名与近期作品重复：{name}")
    duplicates = sorted({n for n in names if n and names.count(n) > 1})
    if duplicates:
        hard.append("本书角色名重复：" + "、".join(duplicates))
    surnames = [_character_surname(n) for n in names if n]
    if len(names) >= 3 and len(set(surnames)) < 3:
        if ledger and all(n in ledger for n in names if n):
            soft.append("主要角色姓氏过于集中，但名字全部来自起名台账，按台账保留")
        else:
            hard.append("主要角色姓氏过于集中，至少需要 3 个不同姓氏")
    return hard, soft


_ROLE_PRIORITY = {"protagonist": 0, "main": 0, "antagonist": 1, "villain": 1, "supporting": 2}


def _missing_ledger_people(chars: list[dict], ledger_people: list[dict]) -> list[str]:
    """台账人物槽位里还没出现在角色表的名字。"""
    if not ledger_people:
        return []
    used = {_normalized_cast_name(c.get("name")) for c in chars if isinstance(c, dict)}
    return [p["name"] for p in ledger_people if _normalized_cast_name(p["name"]) not in used]


def _backfill_ledger_people(chars: list[dict], ledger_people: list[dict]) -> list[dict]:
    """重试耗尽的确定性回填：把缺失的台账人名换进同名分量的角色，尽量不造重复。

    只在「角色表里存在可替换角色」时替换名字；替换后仍缺的人名留作 warning，
    不新建角色、不改角色其他字段，保证阶段不会卡死。
    """
    out = [dict(c) for c in chars]
    used = {_normalized_cast_name(c.get("name")) for c in out}
    ledger_names = {_normalized_cast_name(p["name"]) for p in ledger_people}
    for person in sorted(ledger_people,
                         key=lambda p: _ROLE_PRIORITY.get(str(p.get("role") or ""), 3)):
        name = _normalized_cast_name(person["name"])
        if not name or name in used:
            continue
        target_role = str(person.get("role") or "")
        candidates = []
        for i, c in enumerate(out):
            cname = _normalized_cast_name(c.get("name"))
            if cname in ledger_names and cname:
                continue
            if str(c.get("role") or "") == target_role:
                candidates.insert(0, i)
            else:
                candidates.append(i)
        if not candidates:
            continue
        i = candidates[0]
        old = _normalized_cast_name(out[i].get("name"))
        if old:
            used.discard(old)
        out[i]["name"] = person["name"]
        used.add(name)
        logger.info(f"[novel] ledger name backfilled role={target_role or '-'} name={person['name']}")
    return out


async def gen_characters(job_id: str) -> dict:
    payload = await _get_payload(job_id)
    view = await _name_view(job_id)
    theme = _name_theme(payload, view)
    avail = _name_avail(view)
    ledger_people = novel_names.person_ledger_names((view or {}).get("ctx"))
    ledger_names = {p["name"] for p in ledger_people}
    existing_names = await _existing_character_names(job_id)
    feedback = "（无，按命名要求生成）"
    chars: list[dict] = []
    hard: list[str] = []
    soft: list[str] = []
    for attempt in range(3):
        prompt = prompts.render(
            "characters",
            theme=theme,
            concept=_name_san(view, json.dumps(payload.get("concept", {}), ensure_ascii=False)),
            bible=_name_san(view, json.dumps(payload.get("bible", {}), ensure_ascii=False)),
            existing_names="、".join(existing_names) or "（无）",
            name_feedback=feedback,
            available_names=avail,
        )
        roster = await _call_structured(job_id, "characters", prompt, schemas.CharacterRoster,
                                        system_prompt="你是小说角色设计师", temperature=0.8, max_tokens=3000,
                                        role="characters")
        chars = [c.model_dump() for c in roster.characters]
        hard, soft = _name_issue_split(chars, existing_names, ledger_names)
        missing = _missing_ledger_people(chars, ledger_people)
        if missing:
            hard = hard + [f"起名清单里的角色名必须原样出现在角色表：{'、'.join(missing)}"]
        if not hard:
            break
        feedback = "上次命名不合格：" + "；".join(hard[:8]) + "。请重新设计所有角色姓名，避免重复和模板化；清单里的名字必须原样使用。"
        logger.warning(f"[novel] character naming rejected attempt={attempt+1} issues={hard}")
    if hard:
        # 清单名未落表属于「可用名清单」与模型发挥的冲突：确定性回填，不卡死阶段
        if ledger_people:
            chars = _backfill_ledger_people(chars, ledger_people)
            hard, soft = _name_issue_split(chars, existing_names, ledger_names)
            missing = _missing_ledger_people(chars, ledger_people)
            if missing:
                soft.append("起名清单角色名未能全部落入角色表：" + "、".join(missing))
        if hard:
            raise CharacterQualityError("角色命名自动优化未通过：" + "；".join(hard[:8]))
    if soft:
        payload["character_name_warnings"] = soft
        logger.warning(f"[novel] character naming warnings job={str(job_id)[:8]}: {soft[:5]}")
    else:
        payload.pop("character_name_warnings", None)
    payload["characters"] = chars
    await _set_payload(job_id, payload)
    await _persist_characters(job_id, chars)
    await _set_job(job_id, stage="characters", status="in_review")
    return {"stage": "characters", "count": len(chars)}


def _volume_rules() -> dict:
    try:
        return json.loads(settings.NOVEL_VOLUME_RULES_JSON or "{}")
    except Exception:
        return {}


def _chapters_per_volume(total: int) -> int:
    rules = _volume_rules()
    if total < 100:
        return 0
    if total >= 1000:
        return int(rules.get("gte1000", 100) or 100)
    return int(rules.get("100_999", 50) or 50)


def _normalized_cast_name(value) -> str:
    return str(value or "").strip().split("（")[0].split("(")[0].strip()


def _plan_good(c: "schemas.ChapterPlan", character_names: set[str] | None = None) -> bool:
    title = valid_chapter_title(c.title)
    goal = (c.goal or "").strip()
    if not title or goal in ("", "推进主线") or len(goal) < 6:
        return False
    if character_names:
        for raw in (c.cast or []):
            name = _normalized_cast_name(raw)
            if name and name not in character_names:
                return False
    return True


def _plan_failure_reason(c: "schemas.ChapterPlan", existing: list[str],
                         character_names: set[str] | None = None) -> str:
    title = valid_chapter_title(c.title)
    goal = (c.goal or "").strip()
    if not title:
        return "标题为空、过短或格式不合规"
    if title in existing:
        return "标题与已有章节重复"
    if not goal or goal == "推进主线":
        return "剧情目标为空或空泛"
    if len(goal) < 6:
        return "剧情目标过短"
    if character_names:
        for raw in (c.cast or []):
            name = _normalized_cast_name(raw)
            if name and name not in character_names:
                return f"cast 中出现角色表外姓名：{name}"
    return "章节信息不完整"


async def _repair_outline_title(job_id: str, idx: int, target: int, last: "schemas.ChapterPlan",
                                existing: list[str], main_line: str, theme: str) -> str:
    prompt = prompts.render("outline_title_fix", idx=idx, goal=last.goal or "",
                            conflict=last.conflict or "", main_line=main_line or "（见立意卡）",
                            existing_titles="、".join(existing) or "（无）")
    for _ in range(2):
        try:
            r = await _call_structured(job_id, "outline_title", prompt, schemas.ChapterTitle,
                                       system_prompt="你是小说编辑", temperature=0.7,
                                       max_tokens=500, role="outline")
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[novel] outline title repair model error ch={idx}: {type(e).__name__}: {e}")
            continue
        title = valid_chapter_title(r.title)
        if title and title not in existing:
            return title
    return ""


async def _repair_outline_plan(job_id: str, idx: int, target: int, concept_s: str, bible_s: str,
                               chars_s: str, previous: str, existing: list[str], last: "schemas.ChapterPlan",
                               reason: str, main_line: str, theme: str,
                               character_names: set[str] | None = None,
                               available_names: str = "") -> "schemas.ChapterPlan | None":
    prompt = prompts.render(
        "outline_repair", idx=idx, target_chapters=target, theme=theme,
        available_names=available_names,
        concept=concept_s, bible=bible_s, characters=chars_s,
        main_line=main_line or "（见立意卡）",
        existing_titles="、".join(existing) or "（无）", previous=previous or "（开篇）",
        reason=reason, bad_title=last.title or "", bad_goal=last.goal or "",
        bad_conflict=last.conflict or "",
        bad_events="、".join(str(x) for x in (last.key_events or [])),
        bad_hooks="、".join(str(x) for x in (last.hooks or [])),
    )
    for _ in range(2):
        try:
            c = await _call_structured(job_id, "outline_repair", prompt, schemas.ChapterPlan,
                                       system_prompt="你是小说大纲策划", temperature=0.75,
                                       max_tokens=2000, role="outline")
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[novel] outline plan repair model error ch={idx}: {type(e).__name__}: {e}")
            continue
        c.idx = idx
        title = valid_chapter_title(c.title)
        if title and title not in existing and _plan_good(c, character_names):
            c.title = title
            return c
    return None


async def _outline_single(job_id: str, idx: int, target: int, concept_s: str, bible_s: str,
                          chars_s: str, previous: str, existing: list[str],
                          theme: str = "", main_line: str = "",
                          character_names: set[str] | None = None,
                          available_names: str = "") -> "schemas.ChapterPlan":
    last = None
    for _ in range(3):
        prompt = prompts.render("outline_single", idx=idx, target_chapters=target,
                                theme=theme, concept=concept_s, bible=bible_s, characters=chars_s,
                                previous=previous or "（开篇）",
                                existing_titles="、".join(existing) or "（无）",
                                main_line=main_line or "（见立意卡）",
                                available_names=available_names)
        try:
            c = await _call_structured(job_id, "outline", prompt, schemas.ChapterPlan,
                                       system_prompt="你是小说大纲策划", temperature=0.8,
                                       max_tokens=1600, role="outline")
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[novel] outline single model error ch={idx}: {type(e).__name__}: {e}")
            continue
        last = c
        c.idx = idx
        title = valid_chapter_title(c.title)
        if title and title not in existing and _plan_good(c, character_names):
            c.title = title
            return c
    # 自动修复：先尝试只修标题，再尝试重写整章章纲；不允许停下来让人补
    if last is not None:
        reason = _plan_failure_reason(last, existing, character_names)
        logger.warning(f"[novel] outline candidate rejected ch={idx} reason={reason} candidate={last.model_dump()}")
        goal_ok = bool((last.goal or "").strip()) and (last.goal or "").strip() not in ("", "推进主线") and len((last.goal or "").strip()) >= 6
        cast_ok = not character_names or all(
            (not _normalized_cast_name(raw)) or _normalized_cast_name(raw) in character_names
            for raw in (last.cast or [])
        )
        if goal_ok and cast_ok:
            fixed_title = await _repair_outline_title(job_id, idx, target, last, existing, main_line, theme)
            if fixed_title:
                last.title = fixed_title
                logger.info(f"[novel] outline title repaired ch={idx} title={fixed_title}")
                return last
        repaired = await _repair_outline_plan(job_id, idx, target, concept_s, bible_s, chars_s,
                                              previous, existing, last, reason, main_line, theme,
                                              character_names, available_names=available_names)
        if repaired is not None:
            logger.info(f"[novel] outline plan repaired ch={idx} title={repaired.title}")
            return repaired
    logger.warning(f"[novel] outline auto-repair exhausted ch={idx} last={last!r}")
    raise OutlineQualityError(
        f"大纲第 {idx} 章自动修复仍未通过质量校验，系统将继续自动重试优化"
    )


def _outline_phase_plan(target: int) -> str:
    def rng(a: int, b: int) -> str:
        return f"{a}-{b}章"
    n = max(5, target)
    seg = max(1, n // 5)
    bounds = [(1, seg), (seg + 1, 2 * seg), (2 * seg + 1, 3 * seg), (3 * seg + 1, 4 * seg), (4 * seg + 1, n)]
    labels = [
        "开篇：主角日常、核心目标与首个异常/冲突；",
        "准备与第一次转折：主角采取行动、积累资源/关系/能力，出现第一次明确转折；",
        "核心危机：主要威胁、灾难或对手正式爆发，局势升级；",
        "对抗与成长：势力冲突、能力/关系升级、代价显现，主角被迫做出选择；",
        "真相与收束：核心真相/最终决战、情感与主题落点、给读者希望的结局。",
    ]
    return "\n".join(f"第{rng(a,b)}：{lab}" for (a,b),lab in zip(bounds,labels) if a <= n)


async def gen_outline(job_id: str) -> dict:
    payload = await _get_payload(job_id)
    concept = payload.get("concept", {})
    params = payload.get("params", {}) or {}
    target = int(params.get("target_chapters") or concept.get("target_chapters") or 20)
    view = await _name_view(job_id)
    avail = _name_avail(view)
    theme = _name_theme(payload, view)
    concept_s = _name_san(view, json.dumps(concept, ensure_ascii=False))
    bible_s = _name_san(view, json.dumps(payload.get("bible", {}), ensure_ascii=False))
    chars_s = _name_san(view, json.dumps(payload.get("characters", []), ensure_ascii=False))
    character_names = {
        _normalized_cast_name(c.get("name"))
        for c in (payload.get("characters") or []) if isinstance(c, dict) and c.get("name")
    }
    chunk = max(3, min(10, int(getattr(settings, "NOVEL_OUTLINE_CHUNK", 10) or 10)))
    main_line = ""
    chapters: list[schemas.ChapterPlan] = []
    existing: list[str] = []
    for start in range(1, target + 1, chunk):
        end = min(target, start + chunk - 1)
        count = end - start + 1
        previous = "\n".join(f"第{c.idx}章 {c.title}：{c.goal}" for c in chapters[-8:]) or "（开篇）"
        got: list[schemas.ChapterPlan] | None = None
        chunk_failure = ""
        for _attempt in range(2):
            cp = prompts.render("outline_chunk", start=start, end=end, count=count,
                                target_chapters=target, concept=concept_s, bible=bible_s,
                                characters=chars_s, previous=previous,
                                existing_titles="、".join(existing) or "（无）",
                                main_line=_name_san(view, main_line or concept.get("premise", "") or "（见立意卡）"),
                                phase_plan=_outline_phase_plan(target),
                                theme=theme or _name_san(view, concept.get("premise", "")),
                                available_names=avail)
            try:
                tree = await _call_structured(job_id, "outline", cp, schemas.OutlineTree,
                                              system_prompt="你是小说大纲策划", temperature=0.85,
                                              max_tokens=6000, role="outline")
            except Exception as e:  # noqa: BLE001
                chunk_failure = f"model error: {type(e).__name__}: {e}"
                logger.warning(f"[novel] outline chunk model error start={start} end={end}: {chunk_failure}")
                continue
            if tree.main_line and not main_line:
                main_line = tree.main_line
            cand = list(tree.chapters)
            if len(cand) >= count:
                ok = True
                seen = set(existing)
                for j in range(count):
                    c = cand[j]
                    c.idx = start + j
                    title = valid_chapter_title(c.title)
                    if not title or title in seen or not _plan_good(c, character_names):
                        chunk_failure = f"ch={start+j} title={c.title!r} goal={c.goal!r}"
                        ok = False
                        break
                    seen.add(title)
                if ok:
                    got = [cand[j] for j in range(count)]
                    for c in got:
                        c.title = valid_chapter_title(c.title)
                    break
        if got is None:
            logger.warning(f"[novel] outline chunk fallback start={start} end={end} last_invalid={chunk_failure or 'count/schema'}")
            # 分块失败则逐章补，绝不塞「第N章/推进主线」占位
            got = []
            local_existing = list(existing)
            for idx in range(start, end + 1):
                prev = "\n".join(f"第{c.idx}章 {c.title}：{c.goal}" for c in chapters[-8:]) or "（开篇）"
                c = await _outline_single(job_id, idx, target, concept_s, bible_s, chars_s,
                                          prev, local_existing,
                                          theme=theme or _name_san(view, concept.get("premise", "")),
                                          main_line=_name_san(view, main_line or concept.get("premise", "")),
                                          character_names=character_names,
                                          available_names=avail)
                if c is None:
                    raise OutlineQualityError(
                        f"大纲第 {idx} 章自动修复后仍未通过质量校验，系统将继续自动重试优化"
                    )
                got.append(c)
                local_existing.append(valid_chapter_title(c.title))
        for c in got:
            existing.append(valid_chapter_title(c.title))
            chapters.append(c)
    if not main_line:
        main_line = concept.get("premise", "") or ""
    main_line = _name_san(view, main_line)
    chapters = chapters[:target]
    for i, c in enumerate(chapters, start=1):
        c.idx = i
        if not c.word_target:
            c.word_target = int(concept.get("words_per_chapter") or settings.NOVEL_CHAPTER_WORDS)
    per_vol = _chapters_per_volume(target)
    volumes = []
    if per_vol > 0:
        for vi, start in enumerate(range(1, target + 1, per_vol), start=1):
            end = min(target, start + per_vol - 1)
            volumes.append({"idx": vi, "title": f"第{vi}卷", "summary": "", "start": start, "end": end})
    else:
        volumes.append({"idx": 1, "title": "第一卷", "summary": "", "start": 1, "end": target})
    payload["outline"] = {"main_line": main_line, "volumes": volumes,
                          "chapters": [c.model_dump() for c in chapters], "frozen": False}
    await _set_payload(job_id, payload)
    factory = get_session_factory()
    async with factory() as s:
        await s.execute(delete(NovelOutline).where(NovelOutline.job_id == job_id))
        for v in volumes:
            s.add(NovelOutline(job_id=job_id, level="volume", idx=v["idx"], title=v["title"],
                               summary=f"第{v['start']}-{v['end']}章", data_json=json.dumps(v, ensure_ascii=False)))
        for c in chapters:
            vidx = next((v["idx"] for v in volumes if v["start"] <= c.idx <= v["end"]), 1)
            s.add(NovelOutline(job_id=job_id, level="chapter", idx=c.idx, title=c.title,
                               summary=c.goal, data_json=json.dumps({**c.model_dump(), "volume_idx": vidx}, ensure_ascii=False),
                               status="planned"))
        await s.commit()
    await _set_job(job_id, stage="outline", status="in_review")
    return {"stage": "outline", "chapters": len(chapters), "volumes": len(volumes)}


async def freeze_outline(job_id: str) -> dict:
    payload = await _get_payload(job_id)
    outline = payload.get("outline") or {}
    chapters = outline.get("chapters") or []
    if not chapters:
        raise RuntimeError("大纲为空，不能锁定")
    if any(not valid_chapter_title(c.get("title")) or (c.get("goal") or "") in ("", "推进主线") for c in chapters):
        raise RuntimeError("大纲存在空标题/占位章纲，不能锁定")
    _titles = [valid_chapter_title(c.get("title")) for c in chapters]
    if len(_titles) != len(set(_titles)):
        raise RuntimeError("大纲存在重复章节标题，不能锁定")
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
    raise RuntimeError(f"章节 {idx} 不在大纲中；请先重新生成/修复大纲，不能用占位章纲继续创作")


async def _current_draft(job_id: str, idx: int) -> NovelChapterDraft | None:
    factory = get_session_factory()
    async with factory() as s:
        return (await s.execute(
            select(NovelChapterDraft).where(
                NovelChapterDraft.job_id == job_id, NovelChapterDraft.chapter_idx == idx,
            ).order_by(NovelChapterDraft.version.desc()).limit(1)
        )).scalar_one_or_none()


def _read_body(path: str) -> str:
    try:
        return Path(path).read_text(encoding="utf-8")
    except Exception:
        return ""


async def _save_draft(job_id: str, idx: int, prose: str, meta: schemas.ChapterMeta,
                      status: str = "draft") -> int:
    """单事务内取版本+写入，冲突自动重算重试，避免并发版本竞态。"""
    for _attempt in range(5):
        factory = get_session_factory()
        async with factory() as s:
            versions = (await s.execute(
                select(NovelChapterDraft.version).where(
                    NovelChapterDraft.job_id == job_id, NovelChapterDraft.chapter_idx == idx)
            )).scalars().all()
            version = (max(versions) + 1) if versions else 1
            body_path = _body_path(job_id, idx, version)
            body_path.write_text(prose, encoding="utf-8")
            s.add(NovelChapterDraft(
                job_id=job_id, chapter_idx=idx, volume_idx=0,
                title=(meta.title or f"章节{idx}"), body_path=str(body_path),
                word_count=qa.count_chinese_words(prose), status=status,
                summary_json=json.dumps(meta.model_dump(), ensure_ascii=False), version=version,
            ))
            try:
                await s.commit()
            except IntegrityError:
                await s.rollback()
                continue
            artifacts.archive_in_background(
                novel_files.chapter_key(job_id, body_path.name), body_path,
                on_key=lambda k, _i=idx, _v=version: novel_files.set_draft_body_key(
                    job_id, _i, _v, k),
            )
            return version
    raise RuntimeError("保存草稿版本冲突重试失败")


_BAD_TITLES = {"无题", "未命名", "标题", "本章", "新章节", "章"}


def valid_chapter_title(title: str | None) -> str:
    clean = exporter.clean_title(title or "")
    if not clean or clean in _BAD_TITLES or len(clean) < 2:
        return ""
    return clean


async def _latest_titles(job_id: str, exclude_idx: int | None = None) -> list[str]:
    factory = get_session_factory()
    async with factory() as s:
        rows = (await s.execute(
            select(NovelChapterDraft).where(NovelChapterDraft.job_id == job_id)
        )).scalars().all()
    latest: dict[int, NovelChapterDraft] = {}
    for r in rows:
        if r.chapter_idx not in latest or r.version > latest[r.chapter_idx].version:
            latest[r.chapter_idx] = r
    out = []
    for idx, r in latest.items():
        if exclude_idx is not None and idx == exclude_idx:
            continue
        title = exporter.clean_title(r.title)
        if title:
            out.append(title)
    return out


async def _title_is_duplicate(job_id: str, chapter_idx: int, title: str) -> bool:
    return bool(title) and title in await _latest_titles(job_id, chapter_idx)


def _bad_title_style(title: str) -> bool:
    if not title:
        return True
    if "·" in title and ("轮" in title or "循环" in title):
        return True
    return bool(re.match(r"^第[0-9零〇一二三四五六七八九十百千两]+(?:轮|次循环|次|章)", title))


async def _ensure_chapter_title(job_id: str, chapter_idx: int, plan: dict,
                                prose: str, meta: "schemas.ChapterMeta") -> "schemas.ChapterMeta":
    """保证章节有可读且全书唯一的标题：meta → 大纲 → LLM 生成 → 摘要兜底。"""
    existing = await _latest_titles(job_id, chapter_idx)
    plan_title = valid_chapter_title(plan.get("title"))
    meta_title = valid_chapter_title(meta.title)
    title = ""
    # 大纲标题优先（当 meta 标题只是「第七轮/第七次循环」等编号式时尤其如此）
    if plan_title and plan_title not in existing and (not meta_title or _bad_title_style(meta_title)):
        title = plan_title
    elif meta_title and meta_title not in existing:
        title = meta_title
    if not title and plan_title and plan_title not in existing:
        title = plan_title
    if not title:
        try:
            for _attempt in range(3):
                r = await _call_structured(
                    job_id, "chapter_title",
                    prompts.render("chapter_title", prose=prose[:3000],
                                   existing_titles="、".join(existing) or "（无）"),
                    schemas.ChapterTitle,
                    system_prompt="你是小说编辑，擅长起章节标题",
                    temperature=0.3, max_tokens=200, chapter_idx=chapter_idx, role="extract",
                )
                candidate = valid_chapter_title(r.title)
                if candidate and candidate not in existing:
                    title = candidate
                    break
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[novel] chapter title gen failed ch={chapter_idx}: {e}")
    if not title:
        events = (meta.summary or {}).get("events") or []
        if events:
            title = valid_chapter_title(str(events[0])[:12])
    # 不要用「第X章」作为兜底：exporter.clean_title 会把它剥成空字符串。
    meta.title = title or f"章节{chapter_idx}"
    return meta


def segment_count(word_target: int, segment_words: int) -> int:
    """超长章节按 segment_words 分段生成时的段数。"""
    return max(1, math.ceil(max(1, int(word_target)) / max(1, int(segment_words))))


async def gen_chapter(job_id: str, chapter_idx: int, force: bool = False) -> dict:
    _st = await _active_state(job_id)
    if _st in ("cancelled", "paused", "blocked"):
        return {"stage": "writing", "chapter_idx": chapter_idx, "status": _st, "skipped": True}
    if not force:
        _existing = await _current_draft(job_id, chapter_idx)
        if _existing is not None and _existing.status == "final":
            return {"stage": "writing", "chapter_idx": chapter_idx, "skipped": True, "reason": "already_final"}
    payload = await _get_payload(job_id)
    outline = payload.get("outline", {})
    plan = _find_plan(outline, chapter_idx)
    view = await _name_view(job_id)
    avail = _name_avail(view)
    story_premise = _name_theme(payload, view) or (payload.get("concept", {}) or {}).get("premise", "")
    k = int(settings.NOVEL_SUMMARY_LAST_K or 8)
    recent = await _recent_summaries(job_id, chapter_idx, k)
    rag = await _rag_facts(job_id, plan, int(settings.NOVEL_RAG_TOP_K or 6))
    word_target = int(plan.get("word_target") or settings.NOVEL_CHAPTER_WORDS)
    max_tokens = int(settings.NOVEL_CHAPTER_MAX_TOKENS or 6000)
    segment_words = max(500, int(getattr(settings, "NOVEL_CHAPTER_SEGMENT_WORDS", 3500) or 3500))
    total_segments = segment_count(word_target, segment_words)
    if total_segments <= 1:
        prompt = prompts.render(
            "chapter_prose",
            story_premise=story_premise,
            main_line=_name_san(view, (payload.get("outline", {}) or {}).get("main_line", "")),
            chapter_index=chapter_idx,
            target_chapters=int((payload.get("params", {}) or {}).get("target_chapters") or 40),
            bible=_name_san(view, memory.format_bible(payload.get("bible"))),
            characters=_name_san(view, memory.format_characters(payload.get("characters"))),
            recent_summaries=_name_san(view, memory.format_recent_summaries(recent, k)),
            rag_facts=_name_san(view, rag),
            chapter_plan=_name_san(view, memory.format_chapter_plan(plan)),
            word_target=word_target,
            available_names=avail,
        )
        prose = await _chat_text(job_id, "prose", prompt, role="prose", chapter_idx=chapter_idx,
                                 max_tokens=max_tokens)
    else:
        parts: list[str] = []
        for seg in range(1, total_segments + 1):
            _st = await _active_state(job_id)
            if _st in ("cancelled", "paused", "blocked"):
                return {"stage": "writing", "chapter_idx": chapter_idx, "status": _st, "skipped": True}
            seg_prompt = prompts.render(
                "chapter_segment",
                story_premise=story_premise,
                main_line=_name_san(view, (payload.get("outline", {}) or {}).get("main_line", "")),
                chapter_index=chapter_idx,
                target_chapters=int((payload.get("params", {}) or {}).get("target_chapters") or 40),
                bible=_name_san(view, memory.format_bible(payload.get("bible"))),
                characters=_name_san(view, memory.format_characters(payload.get("characters"))),
                recent_summaries=_name_san(view, memory.format_recent_summaries(recent, k)),
                chapter_plan=_name_san(view, memory.format_chapter_plan(plan)),
                segment_no=seg, segment_total=total_segments, segment_words=segment_words,
                previous_tail=(parts[-1][-1200:] if parts else "（本章开头，请起笔）"),
                available_names=avail,
            )
            part = await _chat_text(job_id, "prose", seg_prompt, role="prose", chapter_idx=chapter_idx,
                                    max_tokens=max_tokens)
            parts.append((part or "").strip())
        prose = "\n\n".join([p for p in parts if p])
    # 去掉模型可能在正文开头写的「## 第X章 标题」和结尾「本章完」标记
    prose = exporter.clean_body(prose)
    _existing_titles = await _latest_titles(job_id, chapter_idx)
    meta_prompt = prompts.render("chapter_meta", prose=prose[:8000],
                                 plan_title=plan.get("title", ""),
                                 existing_titles="、".join(_existing_titles) or "（无）")
    meta = await _call_structured(job_id, "chapter_meta", meta_prompt, schemas.ChapterMeta,
                                  system_prompt="你是小说编辑", temperature=0.2,
                                  max_tokens=int(getattr(settings, "NOVEL_CHAPTER_META_MAX_TOKENS", 3000) or 3000),
                                  chapter_idx=chapter_idx, role="extract")
    meta = await _ensure_chapter_title(job_id, chapter_idx, plan, prose, meta)
    version = await _save_draft(job_id, chapter_idx, prose, meta)
    await _persist_summary(job_id, chapter_idx, meta)
    await _persist_ledger(job_id, chapter_idx, meta)
    await _update_character_states(job_id, meta)
    if (await _active_state(job_id)) not in ("cancelled", "paused", "blocked"):
        await _set_job(job_id, stage="writing", status="draft")
    return {"stage": "writing", "chapter_idx": chapter_idx,
            "word_count": qa.count_chinese_words(prose), "version": version}


async def run_qa(job_id: str, chapter_idx: int) -> dict:
    _st = await _active_state(job_id)
    if _st in ("cancelled", "paused", "blocked"):
        return {"stage": "qa", "chapter_idx": chapter_idx, "verdict": "skipped", "status": _st}
    await novel_files.ensure_chapter_files(job_id)
    draft = await _current_draft(job_id, chapter_idx)
    if draft is None:
        return {"stage": "qa", "chapter_idx": chapter_idx, "verdict": "missing"}
    prose = _read_body(draft.body_path)
    payload = await _get_payload(job_id)
    plan = _find_plan(payload.get("outline", {}), chapter_idx)
    view = await _name_view(job_id)
    word_target = int(plan.get("word_target") or settings.NOVEL_CHAPTER_WORDS)
    max_rev = int(settings.NOVEL_MAX_REVISIONS or 3)

    final_report = None
    for attempt in range(0, max_rev + 1):
        # 每次质检/返修循环都重新取最新版本，避免返修生成的新标题未被校验
        draft = await _current_draft(job_id, chapter_idx)
        if draft is None:
            return {"stage": "qa", "chapter_idx": chapter_idx, "verdict": "missing"}
        llm_scores = None
        qa_failed = False
        try:
            check_prompt = prompts.render(
                "chapter_check",
                bible=_name_san(view, memory.format_bible(payload.get("bible"))),
                prose=_name_san(view, prose[:8000]),
            )
            rep = await _call_structured(job_id, "qa", check_prompt, schemas.QAReport,
                                         system_prompt="你是严格的小说质检编辑", temperature=0.1,
                                         max_tokens=1500, chapter_idx=chapter_idx, role="checker")
            llm_scores = rep.scores
        except Exception as e:
            logger.warning(f"[novel] LLM qa failed job={job_id[:8]} ch={chapter_idx}: {type(e).__name__}: {e}")
            qa_failed = True
        final_report = qa.evaluate(prose, word_target, llm_scores=llm_scores)
        _title_clean = valid_chapter_title(draft.title)
        _title_dup = await _title_is_duplicate(job_id, chapter_idx, _title_clean)
        if not _title_clean or _title_dup:
            final_report.verdict = "revise"
            final_report.issues.append(schemas.QAIssue(
                dimension="title", severity="high",
                evidence="章节标题缺失、空泛或与其他章重复",
                suggestion="系统自动生成一个 2–10 字、贴合本章内容且全书唯一的标题",
            ))
        if qa_failed:
            final_report.verdict = "revise"
            final_report.issues.append(schemas.QAIssue(dimension="qa_error", severity="high",
                                                        evidence="质检模型调用失败", suggestion="系统自动重试质检"))
        # 质检失败一律进入自动返修，不产生「需人工」状态
        if final_report.verdict == "needs_human":
            final_report.verdict = "revise"
        await _persist_qa(job_id, chapter_idx, final_report)
        if final_report.verdict != "revise" or attempt >= max_rev:
            break
        # 定向返修：只改问题处（重新生成全章文本，附问题清单）
        issues_text = "\n".join(f"- [{i.severity}] {i.dimension}: {i.suggestion}" for i in final_report.issues)
        revise_prompt = prompts.render(
            "revise_patch",
            bible=_name_san(view, memory.format_bible(payload.get("bible"))),
            prose=_name_san(view, prose),
            issues=_name_san(view, issues_text) or "（整体质量偏低，请提升可读性与钩子）",
            word_target=word_target,
        )
        try:
            prose = await _chat_text(job_id, "revise", revise_prompt, role="prose",
                                     chapter_idx=chapter_idx, max_tokens=int(settings.NOVEL_CHAPTER_MAX_TOKENS or 6000))
            _existing_titles2 = await _latest_titles(job_id, chapter_idx)
            meta = await _call_structured(job_id, "chapter_meta",
                                          prompts.render("chapter_meta", prose=prose[:8000],
                                                         plan_title=plan.get("title", ""),
                                                         existing_titles="、".join(_existing_titles2) or "（无）"),
                                          schemas.ChapterMeta, system_prompt="你是小说编辑",
                                          temperature=0.2,
                                          max_tokens=int(getattr(settings, "NOVEL_CHAPTER_META_MAX_TOKENS", 3000) or 3000),
                                          chapter_idx=chapter_idx, role="extract")
            # 返修版本同样必须保证标题非空且全书唯一；不能把模型空标题直接落库
            meta = await _ensure_chapter_title(job_id, chapter_idx, plan, prose, meta)
            await _save_draft(job_id, chapter_idx, prose, meta, status="revising")
            await _persist_summary(job_id, chapter_idx, meta)
        except Exception as e:
            logger.warning(f"[novel] revise failed job={job_id[:8]} ch={chapter_idx}: {e}")
            break

    status = "final" if final_report and final_report.verdict == "pass" else "revising"
    factory = get_session_factory()
    async with factory() as s:
        d = (await s.execute(
            select(NovelChapterDraft).where(
                NovelChapterDraft.job_id == job_id, NovelChapterDraft.chapter_idx == chapter_idx)
            .order_by(NovelChapterDraft.version.desc()).limit(1)
        )).scalar_one_or_none()
        if d:
            d.qa_json = json.dumps(final_report.model_dump(), ensure_ascii=False) if final_report else None
            d.status = status
            await s.commit()
    _st = await _active_state(job_id)
    if _st not in ("cancelled", "paused", "blocked", "ready", "published"):
        await _set_job(job_id, stage="qa", status="in_review")
    return {"stage": "qa", "chapter_idx": chapter_idx,
            "verdict": final_report.verdict if final_report else "unknown",
            "overall": final_report.scores.get("overall") if final_report else None}


async def _auto_finalize(job_id: str, _chapter_idx: int = 0) -> dict:
    """定稿前自动返修：不合格章节强制重生成+重新质检，不要求人工参与。"""
    retries = max(1, int(getattr(settings, "NOVEL_QA_AUTO_RETRIES", 3) or 3))
    result = await finalize_job(job_id)
    for attempt in range(1, retries + 1):
        blocking = list(result.get("blocking_chapters") or [])
        if not blocking:
            return result
        logger.warning(f"[novel] auto QA repair job={job_id[:8]} attempt={attempt}/{retries} blocking={blocking[:20]}")
        for idx in blocking:
            st = await _active_state(job_id)
            if st in ("cancelled", "paused", "blocked"):
                return result
            await gen_chapter(job_id, int(idx), force=True)
            await run_qa(job_id, int(idx))
        result = await finalize_job(job_id)
    return result


async def finalize_job(job_id: str) -> dict:
    await novel_files.ensure_chapter_files(job_id)
    payload = await _get_payload(job_id)
    factory = get_session_factory()
    async with factory() as s:
        rows = (await s.execute(
            select(NovelChapterDraft).where(NovelChapterDraft.job_id == job_id)
        )).scalars().all()
        job = await s.get(CreationJob, job_id)
        title = (job.title if job else "") or payload.get("concept", {}).get("title", "") or "未命名"
        latest: dict[int, NovelChapterDraft] = {}
        for r in rows:
            if r.chapter_idx not in latest or r.version > latest[r.chapter_idx].version:
                latest[r.chapter_idx] = r
        chapters = [(idx, latest[idx].title, _read_body(latest[idx].body_path)) for idx in sorted(latest)]
        concept = payload.get("concept", {})
        metadata = {"description": concept.get("premise", ""),
                    "selling_points": "、".join(concept.get("selling_points", []) or [])}
        out_dir = Path(settings.DATA_DIR) / "novel" / job_id
        out_dir.mkdir(parents=True, exist_ok=True)
        md = exporter.assemble_markdown(title, chapters, metadata)
        final_path = out_dir / "final.md"
        final_path.write_text(md, encoding="utf-8")
        artifacts.archive_in_background(
            novel_files.final_key(job_id), final_path,
            on_key=lambda k: novel_files.set_final_md_key(job_id, k),
        )
        _target = int((payload.get("params", {}) or {}).get("target_chapters") or len(latest) or 0)
        _missing = [i for i in range(1, _target + 1) if i not in latest]
        blocking = sorted(set(_missing + [int(i) for i, r in latest.items() if r.status != "final"]))
        _title_map: dict[str, list[int]] = {}
        for _idx, _r in latest.items():
            _t = exporter.clean_title(_r.title)
            _title_map.setdefault(_t, []).append(_idx)
        _dup_titles = {t_: ids for t_, ids in _title_map.items() if t_ and len(ids) > 1}
        _dup_ids = sorted({i for ids in _dup_titles.values() for i in ids})
        if _dup_ids:
            blocking = sorted(set(blocking + _dup_ids))
        # 占位符残留属于「还没起名」而不是「章节质量不合格」：不进 blocking_chapters，
        # 否则 _auto_finalize 会把整章重写一遍也修不好。
        residues: list[dict] = []
        if job is not None:
            try:
                residues = await novel_names.job_placeholder_residue(s, job, include_chapters=True)
            except Exception as e:  # noqa: BLE001
                logger.warning(f"[novel] finalize residue scan failed job={str(job_id)[:8]}: "
                               f"{type(e).__name__}: {e}")
        if residues:
            logger.warning(f"[novel] finalize blocked by placeholder residue job={str(job_id)[:8]} "
                           f"count={len(residues)} first={residues[:3]}")
        final_status = "ready" if (not blocking and not residues) else "in_review"
        if job:
            job.title = title
            job.result_json = json.dumps({"chapter_count": len(chapters),
                                          "final_md": str(out_dir / "final.md"), "prompt_version": prompts.PROMPT_VERSION,
                                          "workflow_version": (job.workflow_version if job else ""),
                                          "blocking_chapters": blocking,
                                          "placeholder_residues": residues[:50]}, ensure_ascii=False)
            job.stage = "finalize"
            if blocking:
                job.status = "in_review"
                job.error = f"{len(blocking)} 章未通过自动质检，系统可继续自动返修：{blocking[:20]}"
            elif residues:
                job.status = "in_review"
                _where = "、".join(sorted({str(r.get("path") or "") for r in residues})[:6])
                job.error = ("内容里还有未渲染的占位符（{{...}}），已阻断定稿：请先完成起名/选名，"
                             "或用「跳过起名」按旧行为重跑；位置：" + _where)[:500]
            else:
                job.status = "ready"
                job.error = None
            await s.commit()
    return {"stage": "finalize", "chapters": len(chapters), "status": final_status,
            "blocking_chapters": blocking, "placeholder_residues": residues[:50]}


async def _job_status(job_id: str) -> str:
    job = await _get_job(job_id)
    return job.status if job else "failed"


async def _set_progress(job_id: str, done: int, total: int, stage: str = "run_all") -> None:
    """进度只允许前进，避免重启/断点续跑时用新的局部计数覆盖旧进度。"""
    progress = {"stage": stage, "chapter_done": done, "chapter_total": total,
                "percent": round(done * 100.0 / max(1, total), 1)}
    job = await _get_job(job_id)
    try:
        previous = json.loads((job.progress_json if job else "") or "{}") or {}
    except Exception:
        previous = {}
    if previous.get("chapter_total") == total and float(previous.get("percent") or 0) > progress["percent"]:
        previous["stage"] = previous.get("stage") or stage
        progress = previous
    await _set_job(job_id, progress_json=json.dumps(progress, ensure_ascii=False))


async def run_full_pipeline(job_id: str) -> dict:
    """一键成书：concept→bible→characters→outline→freeze→write→qa→finalize。

    支持取消/暂停（章节间检查状态）与断点续跑（已有 final 章节跳过）。
    """
    await _set_job(job_id, error=None)

    async def aborted() -> str | None:
        st = await _job_status(job_id)
        if st == "cancelled":
            return "cancelled"
        if st == "paused":
            return "paused"
        return None

    _pre = await aborted()
    if _pre:
        return {"stage": "run_all", "status": _pre, "chapter_done": 0, "chapter_total": 0}

    # 断点续跑：已有立意/设定/角色/完整大纲时不要从头重生成，否则会覆盖
    # 已写好的章节与已有大纲；只补缺失的阶段，再从缺失章节继续。
    payload = await _get_payload(job_id)
    if not payload.get("concept"):
        await gen_concept(job_id)
        payload = await _get_payload(job_id)
    # 起名阶段永远执行（幂等：已锁定/已手选不动，旧任务无槽位直接跳过）
    _a = await aborted()
    if _a:
        return {"stage": "run_all", "status": _a, "chapter_done": 0, "chapter_total": 0}
    await gen_names(job_id)
    payload = await _get_payload(job_id)
    if not payload.get("bible"):
        await gen_bible(job_id)
        payload = await _get_payload(job_id)
    if not payload.get("characters"):
        await gen_characters(job_id)
        payload = await _get_payload(job_id)
    target = int((payload.get("params", {}) or {}).get("target_chapters")
                 or (payload.get("concept", {}) or {}).get("target_chapters") or 10)
    outline = payload.get("outline") or {}
    if len(outline.get("chapters") or []) < target:
        _a = await aborted()
        if _a:
            return {"stage": "run_all", "status": _a, "chapter_done": 0, "chapter_total": target}
        await gen_outline(job_id)
        payload = await _get_payload(job_id)
    if not (payload.get("outline") or {}).get("frozen"):
        _a = await aborted()
        if _a:
            return {"stage": "run_all", "status": _a, "chapter_done": 0, "chapter_total": target}
        await freeze_outline(job_id)
        payload = await _get_payload(job_id)
    done = 0
    for idx in range(1, target + 1):
        a = await aborted()
        if a:
            return {"stage": "run_all", "status": a, "chapter_done": done, "chapter_total": target}
        d = await _current_draft(job_id, idx)
        if d and d.status == "final":
            done += 1
            continue
        await gen_chapter(job_id, idx)
        await run_qa(job_id, idx)
        done += 1
        await _set_progress(job_id, done, target)
    return await _auto_finalize(job_id)


EARLY_LOCK_STAGES = {"concept", "names", "bible", "characters", "outline", "freeze", "write", "run_all"}


def stage_precondition(job_status: str | None, payload: dict | None, stage: str) -> str | None:
    """返回不可执行原因（None 表示允许）。用于接口层做顺序与定稿锁定校验。"""
    payload = payload or {}
    if job_status in ("ready", "published") and stage in EARLY_LOCK_STAGES:
        return "已定稿：不能再执行前置创作流程。如需重做，请新建任务或删除后重来。"
    if stage == "names" and not payload.get("concept"):
        return "请先完成「① 立意」。"
    if stage == "bible" and not payload.get("concept"):
        return "请先完成「① 立意」。"
    if stage == "characters" and not payload.get("bible"):
        return "请先完成「② 设定圣经」。"
    if stage == "outline" and not payload.get("characters"):
        return "请先完成「③ 角色」。"
    if stage == "freeze" and not (payload.get("outline") or {}).get("chapters"):
        return "请先生成「④ 分卷大纲」。"
    if stage == "write" and not (payload.get("outline") or {}).get("frozen"):
        return "请先「⑤ 锁定大纲」。"
    return None


async def gen_all_chapters(job_id: str) -> dict:
    """补齐整本书未完成的章节：已 final 的章节跳过，只写缺失/未定稿章节。"""
    payload = await _get_payload(job_id)
    target = int((payload.get("params", {}) or {}).get("target_chapters") or 10)
    done = 0
    final_count = 0
    for idx in range(1, target + 1):
        st = await _active_state(job_id)
        if st in ("cancelled", "paused", "blocked"):
            return {"stage": "writing", "status": st, "chapter_done": done, "chapter_total": target}
        d = await _current_draft(job_id, idx)
        if d is not None and d.status == "final":
            final_count += 1
            done += 1
            continue
        await gen_chapter(job_id, idx, force=False)
        done += 1
        await _set_progress(job_id, done, target, stage="writing")
    if (await _active_state(job_id)) not in ("cancelled", "paused", "blocked"):
        await _set_job(job_id, stage="writing",
                       status="ready" if target > 0 and final_count >= target else "draft")
    return {"stage": "writing", "chapter_done": done, "chapter_total": target}


STAGE_HANDLERS = {
    "concept": lambda jid, idx: gen_concept(jid),
    "names": lambda jid, idx: gen_names(jid),
    "bible": lambda jid, idx: gen_bible(jid),
    "characters": lambda jid, idx: gen_characters(jid),
    "outline": lambda jid, idx: gen_outline(jid),
    "freeze": lambda jid, idx: freeze_outline(jid),
    "write": lambda jid, idx: (gen_chapter(jid, idx, force=True) if int(idx or 0) > 0 else gen_all_chapters(jid)),
    "qa": lambda jid, idx: run_qa(jid, idx),
    "finalize": lambda jid, idx: _auto_finalize(jid, idx),
    "run_all": lambda jid, idx: run_full_pipeline(jid),
}


async def run_stage(job_id: str, stage: str, chapter_idx: int = 0) -> dict:
    # 重试失败任务时清掉旧的错误信息，避免界面一直显示上一次失败原因
    _job = await _get_job(job_id)
    if _job is not None and _job.status in ("failed", "needs_human"):
        await _set_job(job_id, status="draft", error=None)
    # 队列已真正开始执行：同步为 running；终态/暂停/取消的任务保持原状态
    if _job is None or _job.status not in ("cancelled", "paused", "blocked", "ready", "published"):
        await _set_job(job_id, status="running", error=None)
    handler = STAGE_HANDLERS.get(stage)
    if handler is None:
        raise ValueError(f"未知阶段: {stage}")
    return await handler(job_id, int(chapter_idx or 0))
