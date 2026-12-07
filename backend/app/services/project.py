"""
项目制服务（新架构）：把"整本小说"功能从旧 Job 表迁移到 Project → Build → BuildArtifact 三层结构。

本文件只负责 Project 层的 CRUD + 文件导入 + 识别（章节 / 角色 / 对白 / 音色）。
Build 合成逻辑见 services/build.py。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import NamedTuple

from pydantic import BaseModel
from sqlalchemy import select, delete, func

from ..core.config import settings
import re as _re

from ..db.models import (
    Project,
    Build,
    BuildArtifact,
    ProjectChapter,
    ProjectCharacter,
    ProjectDialogue,
    ProjectPronunciationRule,
)
from ..ai.base import LLMQuotaExhaustedError, LLMContentRejectedError
from ..db.session import get_session_factory
from .book_split import ChapterSplitError, split_book_chapters
from .chapter import Chapter
from .chapter_store import load_chapter, load_chapter_rows, load_chapters, save_chapters
from .book_metadata import BOOK_CATEGORIES, generate_book_metadata
from .epub_reader import read_epub as _read_epub
from .character import (
    Character,
    extract_characters_with_llm,
    deduplicate_characters_with_llm,
    apply_dedup,
    build_profiles_from_mentions_with_llm,
)
from .dialogue import (
    attribute_dialogues_with_llm,
    attribute_dialogues_batch_with_llm,
    ChapterDialogueBatchResult,
    complete_dialogues_with_quotes,
    DialogueAttribution,
    Anchor,
)
from .voice_recommender import VoiceRecommendation, recommend_voices_with_llm
from . import artifacts
from .voice_instruction import generate_dialogue_instructions
from .purge import purge_project

logger = logging.getLogger(__name__)

# 项目封面 6 个预设色（按 project_id hash 分配，避免用户选色负担）
COVER_COLOR_PRESETS: list[str] = [
    "#5B8FF9",  # 蓝
    "#5AD8A6",  # 绿
    "#F6BD16",  # 黄
    "#E86452",  # 红
    "#6DC8EC",  # 青
    "#945FB9",  # 紫
]


# =====================================================================
# Pydantic response 模型（全部定义在本文件内）
# =====================================================================

class ProjectResp(BaseModel):
    """项目基础信息（创建/导入/更新后返回）。"""
    project_id: str
    name: str
    book_title: str | None = None
    status: str
    source_filename: str | None = None
    source_file_size: int | None = None
    chapter_count: int = 0
    cover_color: str | None = None
    description: str | None = None
    tags: str | None = None
    book_category: str | None = None
    selling_points: str | None = None
    ximalaya_tags: dict | None = None
    has_cover: bool = False
    created_at: str | None = None
    updated_at: str | None = None


class ChapterSummary(BaseModel):
    """章节摘要（不返回正文，避免列表过大）。"""
    idx: int
    title: str
    text_len: int


class DialogueLine(BaseModel):
    """章节内的一条对白归属（前端渲染角色/旁白行用）。"""
    id: int  # ProjectDialogue.id，前端逐行修正说话人时回传
    segment_index: int
    anchor_text: str
    speaker: str
    text: str
    confidence: float = 1.0
    # 逐段语音指令（豆包 2.0 的 context_texts）：prepare 的 instructions 阶段由 LLM
    # 生成、合成时逐段下发。空串 = 不下发指令（平淡对白不必强行加情绪）。透出给前端
    # 是为了让用户能看见 LLM 到底给每句写了什么，而不是一个黑盒。
    instruction: str = ""


class ChapterDetail(BaseModel):
    """单章详情：正文 + 逐行对白归属。"""
    idx: int
    title: str
    text: str
    dialogues: list[DialogueLine] = []


class CharacterWithVoice(BaseModel):
    """角色 + 已分配音色。角色不绑定语气：对白语气由逐段 instruction 按内容生成。"""
    id: int
    name: str
    gender: str
    age: str
    personality: str
    canonical_name: str | None
    assigned_voice_id: str | None


class CharacterResp(BaseModel):
    """更新角色音色后返回。"""
    id: int
    name: str
    assigned_voice_id: str | None


class BuildBrief(BaseModel):
    """项目详情里嵌入的最近 build 简要信息。"""
    build_id: str
    status: str
    completed_chapters: int
    total_chapters: int
    created_at: str | None


class ProjectDetailResp(BaseModel):
    """项目详情：基础信息 + 章节摘要 + 角色 + 最近 build + prepare progress。"""
    project_id: str
    name: str
    book_title: str | None
    status: str
    source_filename: str | None
    source_file_size: int | None
    chapter_count: int
    cover_color: str | None
    description: str | None
    tags: str | None
    book_category: str | None = None
    selling_points: str | None = None
    ximalaya_tags: dict | None = None
    has_cover: bool = False
    cover_status: str | None = None
    cover_progress: int = 0
    cover_error: str | None = None
    default_narrator_voice_id: str | None
    default_speed: float
    created_at: str | None
    updated_at: str | None
    chapters: list[ChapterSummary]
    characters: list[CharacterWithVoice]
    last_build: BuildBrief | None = None
    # prepare 阶段进度（从 progress_json 解析），前端渲染子阶段进度条
    prepare_progress: dict | None = None


class ProjectListItem(BaseModel):
    """项目列表项（精简）。"""
    project_id: str
    name: str
    book_title: str | None
    status: str
    source_filename: str | None
    chapter_count: int
    cover_color: str | None
    created_at: str | None
    updated_at: str | None
    # prepare 阶段当前 stage（用于列表页快速显示"正在识别角色/对白..."）
    prepare_stage: str | None = None
    # prepare 进度白名单（同 ProjectDetailResp.prepare_progress）—— 列表页直接显示进度条，
    # 关闭标签页/刷新后用户仍能在项目工作台看到"角色切片 2/60 · 对白批 3/72"等。
    prepare_progress: dict | None = None
    # 构建进度（存在 queued/running 的 build 时填充；status 同时映射为 synthesizing）
    build_completed: int | None = None
    build_total: int | None = None


class ProjectPrepareResp(BaseModel):
    """prepare 完成后返回识别结果摘要。"""
    project_id: str
    book_title: str | None
    total_chapters: int
    chapters: list[ChapterSummary]
    characters: list[dict]
    voice_recommendations: list[dict]


class ProjectPrepareTriggerResp(BaseModel):
    """prepare 触发立即返回（202 Accepted）：后台任务在跑，前端轮询 GET /projects/{id}。"""
    project_id: str
    status: str
    message: str
    prepare_progress: dict | None = None


class ProjectPrepareCancelResp(BaseModel):
    """H-2：取消 prepare 的返回。cancelled=False 表示当前没有在跑的任务。"""
    project_id: str
    cancelled: bool
    status: str
    message: str
    prepare_progress: dict | None = None


# 正在运行的后台 prepare 任务（进程内）
#   project_id -> {task, start_ts, token}
#   - token 用来把『看门狗扫描出来的恢复启动』和『用户手动 /prepare 接口触发』区分开
#     避免同一 pid 被两个入口各开一条 task。
#   - 注意：进程重启 / uvicorn reload / gunicorn worker 切换 后本 dict 会空，
#     因此 lifespan startup 会扫 DB status=preparing 的项目，从 checkpoint 恢复。
_prepare_running_tasks: dict[str, dict] = {}

# prepare 看门狗：如果 progress.updated_at 在 MINUTES 内没变化，且 status 仍为 preparing，
# 视为任务卡死（可能进程 crash 中间断了），就从 checkpoint 自动恢复/或置 failed。
PREPARE_STUCK_MINUTES: int = int(getattr(settings, "PREPARE_STUCK_MINUTES", 10) or 10)
# 启动扫库延迟（秒）：让 DB/事件循环先就绪
PREPARE_STARTUP_SCAN_DELAY_SECONDS: float = float(
    getattr(settings, "PREPARE_STARTUP_SCAN_DELAY_SECONDS", 3.0) or 3.0
)
# 看门狗轮询间隔（秒）
PREPARE_WATCHDOG_INTERVAL_SECONDS: float = float(
    getattr(settings, "PREPARE_WATCHDOG_INTERVAL_SECONDS", 15.0) or 15.0
)
# 单项目启动恢复（startup/watchdog 触发）的并发上限，避免一次扫出 N 百个一起跑
PREPARE_RECOVERY_CONCURRENCY: int = int(
    getattr(settings, "PREPARE_RECOVERY_CONCURRENCY", 1) or 1
)
_watchdog_started = False


def _quota_retry_minutes() -> float:
    """H-28：402 配额耗尽失败后的自动重试间隔（分钟）。<= 0 表示关闭。

    动态读 settings（与 LLM_QUOTA_RETRY_SECS 同口径）：设置页/环境变量
    修改后立即生效，无需重启。
    """
    try:
        return float(getattr(settings, "PREPARE_QUOTA_RETRY_MINUTES", 5) or 0)
    except Exception:
        return 5.0


class _QuotaProbeModel(BaseModel):
    """配额探测用的最小响应 schema（H-28 探测降本）。"""
    ok: bool = True


async def generate_project_metadata(
    project_id: str, *, chapters: list[Chapter] | None = None, overwrite: bool = False,
) -> ProjectResp:
    """识别时填补空字段；手动点击 AI 生成时重写资料与旁白。"""
    from ..core.config import get_active
    from ..ai.factory import get_tts

    factory = get_session_factory()
    async with factory() as session:
        p = await session.get(Project, project_id)
        if not p:
            raise ValueError(f"项目不存在: {project_id}")
        if chapters is None:
            chapters = await load_chapters(session, project_id)
        if not chapters:
            raise ValueError("请先完成书籍识别，再生成书籍资料")
        title = p.book_title or p.name
        existing_category = (p.book_category or "").strip()
        needs = overwrite or not all((
            p.book_category, p.tags, p.selling_points, p.description,
            p.default_narrator_voice_id, p.ximalaya_tags_json,
        ))
        current_voice_id = p.default_narrator_voice_id or ""
    provider = get_active("tts")[0] or "doubao"
    try:
        voices = [v for v in await get_tts(provider).list_voices()
                  if v.get("provider") == provider]
    except Exception as exc:
        logger.warning("书籍资料读取 %s 音色失败：%s", provider, exc)
        voices = []
    # 更换激活 TTS 后，旧厂商旁白不再有效，需要为当前厂商重新选择。
    if voices and current_voice_id and current_voice_id not in {v.get("id") for v in voices}:
        needs = True
    if needs:
        metadata = await generate_book_metadata(
            title, chapters, voices,
            category_override=existing_category if not overwrite and existing_category in BOOK_CATEGORIES else "",
        )
        async with factory() as session:
            p = await session.get(Project, project_id)
            if not p:
                raise ValueError(f"项目不存在: {project_id}")
            if overwrite or not p.book_category:
                p.book_category = metadata.category
            if overwrite or not p.tags:
                p.tags = ",".join(metadata.tags)
            if overwrite or not p.selling_points:
                p.selling_points = metadata.selling_points
            if overwrite or not p.ximalaya_tags_json:
                p.ximalaya_tags_json = json.dumps(
                    metadata.ximalaya_tags.model_dump(), ensure_ascii=False,
                )
            if overwrite or not p.description:
                p.description = metadata.description
            if voices and (overwrite or not p.default_narrator_voice_id
                           or p.default_narrator_voice_id not in {v.get("id") for v in voices}):
                p.default_narrator_voice_id = metadata.narrator_voice_id or None
            await session.commit()
            await session.refresh(p)
            return _to_project_resp(p)
    async with factory() as session:
        p = await session.get(Project, project_id)
        assert p is not None
        return _to_project_resp(p)


async def _probe_llm_quota() -> bool:
    """H-28 探测降本：用几十字符的 mini 调用测配额是否已恢复。

    背景（用户账单实测）：H-28 每 5 分钟自动重试一次，重试间隔与 provider
    熔断窗口（300s）对齐——拉起时熔断恰好到期，第一次调用**真实发出**。
    旧实现这第一调是 prepare 的第一个正式调用（50k 字符级切片 prompt），
    即使被 402 拒绝也按 input 计费：凌晨无任务的低谷时段账单仍有
    ~1M 字符/小时的稳定消耗，全是他。改用本探测：402 → 不拉起 prepare、
    只把 next_at 推迟到下一轮；探测本身几十字符，成本可忽略。
    配额恢复时那次成功的探测调用（同样几十字符）是纯成本，可接受。

    返回 False 仅当明确 402；其他异常（网络抖动/mock 不识别探测 schema 等）
    一律返回 True 放行——误放行的代价只是 prepare 的第一次正式调用再撞
    一次 402，而误拦截会让重试机制失效。
    """
    from ..ai.factory import get_llm
    try:
        await get_llm().chat_structured(
            "ping",
            _QuotaProbeModel,
            max_tokens=8,
            max_retries=1,
            use_fast_model=True,
        )
        return True
    except LLMQuotaExhaustedError:
        return False
    except Exception:
        return True


# =====================================================================
# 内部工具
# =====================================================================

def _pick_cover_color(project_id: str) -> str:
    """按 project_id 字符串 hash 在 6 个预设色中选一个。"""
    # 注意：Python 内置 hash 在不同进程间不稳定（PYTHONHASHSEED），
    # 改用对字符 ord 累加，确保同一 project_id 在不同进程下得到同一颜色
    s = 0
    for ch in project_id:
        s = (s * 31 + ord(ch)) & 0xFFFFFFFF
    return COVER_COLOR_PRESETS[s % len(COVER_COLOR_PRESETS)]


def _detect_encoding(raw_bytes: bytes) -> str:
    """尝试常见中文编码，返回第一个能成功解码的编码名。"""
    if raw_bytes.startswith((b"\xff\xfe", b"\xfe\xff")):
        return "utf-16"
    for enc in ("utf-8-sig", "utf-8", "gbk", "gb18030", "big5"):
        try:
            raw_bytes.decode(enc)
            return enc
        except UnicodeDecodeError:
            continue
    return "utf-8"  # 兜底


def source_file_key(project_id: str, filename: str) -> str:
    """源文件对象存储 key：projects/{project_id}/source/{filename}。"""
    return f"projects/{project_id}/source/{filename}"


async def _ensure_source_local(p) -> bool:
    """源文件本地缺失且 DB 有归档 key 时回源到原路径；返回是否可用。"""
    path = p.source_file_path
    if not path:
        return False
    if os.path.isfile(path):
        return True
    key = p.source_file_key
    if key and await artifacts.fetch_to(key, Path(path)):
        logger.info("[project] 源文件已从对象存储回源 project=%s", str(p.project_id)[:8])
        return True
    return False


async def set_source_file_key(project_id: str, key: str) -> None:
    """公开入口：归档 / 回填成功后回写 ``projects.source_file_key``。"""
    await _set_source_file_key(project_id, key)


async def _set_source_file_key(project_id: str, key: str) -> None:
    factory = get_session_factory()
    async with factory() as s:
        row = await s.get(Project, project_id)
        if row is not None:
            row.source_file_key = key
            await s.commit()


def _project_source_path(project_id: str, ext: str = ".txt", *, replacing: bool = False) -> str:
    """首次导入沿用旧路径；替换时使用独立路径避免覆盖旧文件。"""
    uploads_dir = Path(settings.DATA_DIR) / "uploads"
    uploads_dir.mkdir(parents=True, exist_ok=True)
    suffix = f"_{uuid.uuid4().hex}" if replacing else ""
    return str(uploads_dir / f"proj_{project_id}{suffix}{ext}")


async def _store_imported_source(
    project_id: str, content: bytes, filename: str, charset: str,
    saved_path_ext: str, book_title_hint: str | None,
) -> ProjectResp:
    """替换源文件并清除旧识别结果；历史 Build 作为历史产物保留。"""
    factory = get_session_factory()
    old_path: str | None = None
    async with factory() as session:
        p = await session.get(Project, project_id)
        if not p:
            raise ValueError(f"项目不存在: {project_id}")
        if p.status == "preparing" or _is_prepare_running_for(project_id):
            raise RuntimeError("项目正在识别，请先取消识别后再替换源文件")
        active = (await session.execute(
            select(Build.build_id).where(
                Build.project_id == project_id,
                Build.status.in_(("queued", "running")),
            ).limit(1)
        )).scalar_one_or_none()
        if active:
            raise RuntimeError("项目正在合成，请先取消构建后再替换源文件")

        old_path = p.source_file_path
        new_path = _project_source_path(project_id, saved_path_ext, replacing=bool(old_path))
        try:
            Path(new_path).write_bytes(content)
            # 源文件改变后，旧章节/角色/对白不能再用于合成或展示。
            await session.execute(delete(ProjectChapter).where(ProjectChapter.project_id == project_id))
            await session.execute(delete(ProjectCharacter).where(ProjectCharacter.project_id == project_id))
            await session.execute(delete(ProjectDialogue).where(ProjectDialogue.project_id == project_id))
            p.chapters_json = None
            p.chapter_count = 0
            p.progress_json = None
            p.source_file_path = new_path
            p.source_filename = filename
            p.source_file_size = len(content)
            p.source_charset = charset
            if book_title_hint:
                p.book_title = book_title_hint
            if old_path:
                # 更换书籍正文后，旧书的资料与旁白不再适用；下次识别重新生成。
                p.description = None
                p.tags = None
                p.book_category = None
                p.selling_points = None
                p.ximalaya_tags_json = None
                p.default_narrator_voice_id = None
            p.status = "imported"
            await session.commit()
            await session.refresh(p)
            result = _to_project_resp(p)
        except Exception:
            await session.rollback()
            Path(new_path).unlink(missing_ok=True)
            raise

    artifacts.archive_in_background(
        source_file_key(project_id, Path(new_path).name), new_path,
        on_key=lambda k: _set_source_file_key(project_id, k),
    )
    if old_path and old_path != new_path:
        # 仅清理本项目在 uploads 下的旧源文件，避免意外删除外部路径。
        old = Path(old_path)
        uploads = Path(settings.DATA_DIR, "uploads").resolve()
        if old.parent.resolve() == uploads and old.name.startswith(f"proj_{project_id}"):
            try:
                old.unlink(missing_ok=True)
            except OSError as e:
                logger.warning("[project_import] 清理旧源文件失败 %s: %s", old, e)
    return result


def _parse_ximalaya_tags(raw: str | None) -> dict | None:
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _to_project_resp(p: Project) -> ProjectResp:
    return ProjectResp(
        project_id=p.project_id,
        name=p.name,
        book_title=p.book_title,
        status=p.status,
        source_filename=p.source_filename,
        source_file_size=p.source_file_size,
        chapter_count=p.chapter_count,
        cover_color=p.cover_color,
        description=p.description,
        tags=p.tags,
        book_category=p.book_category,
        selling_points=p.selling_points,
        ximalaya_tags=_parse_ximalaya_tags(getattr(p, "ximalaya_tags_json", None)),
        has_cover=bool(p.cover_key),
        created_at=p.created_at.isoformat() if p.created_at else None,
        updated_at=p.updated_at.isoformat() if p.updated_at else None,
    )


# =====================================================================
# CRUD
# =====================================================================

async def create_project(name: str, owner_user_id: int | None = None) -> ProjectResp:
    """创建空项目（status=draft）。

    P1 #5：owner_user_id 显式传入，避免任何登录用户都能创建项目但归属混乱。
    """
    project_id = uuid.uuid4().hex
    factory = get_session_factory()
    async with factory() as session:
        p = Project(
            project_id=project_id,
            name=name or "未命名项目",
            status="draft",
            cover_color=_pick_cover_color(project_id),
            owner_user_id=owner_user_id,
        )
        session.add(p)
        await session.commit()
        # 重新 load 一次拿到默认值（created_at 等）
        await session.refresh(p)
        logger.info(f"[project_create] project_id={project_id[:8]}... name={p.name!r}")
        return _to_project_resp(p)


async def import_file(project_id: str, file_content: bytes, filename: str) -> ProjectResp:
    """
    上传/替换项目源文件。

    支持 .txt / .md / .epub — EPUB 会先被解析成有序章节，拼成纯文本 .txt 落盘，
    后续 prepare_project 完全复用既有 TXT 流程。
    """
    ext = Path(filename).suffix.lower() or ".txt"
    if ext not in {".txt", ".md", ".epub"}:
        raise ValueError("仅支持 TXT、Markdown 和 EPUB 文件")
    if not file_content:
        raise ValueError("文件内容为空")
    saved_path_ext = ext

    book_title_hint = Path(filename).stem if filename else None
    author_hint = None

    # ---- EPUB 预处理 ----
    if ext == ".epub":
        logger.info(f"[project_import] 检测到 EPUB，开始解析 project_id={project_id[:8]}...")
        try:
            book = _read_epub(file_content)
            if not book.chapters:
                raise ValueError("EPUB 中没有可导入的正文")
            # 直接拼章节文本，章节间用两个空行分隔。
            # bs4 提取 EPUB 时已把 h1 标题（如「第一章 下山」）保留在每章开头，
            # split_book_chapters 的 ^第.+章 正则能完美识别。
            txt_content = "\n\n\n".join(ch.text for ch in book.chapters)
            file_content = txt_content.encode("utf-8")
            saved_path_ext = ".txt"
            book_title_hint = book.title or book_title_hint
            author_hint = book.author or None
            logger.info(
                f"[project_import] EPUB 解析完成 chapters={len(book.chapters)} "
                f"title={book.title!r} author={book.author!r} → 已转为 .txt 落盘"
            )
        except ValueError:
            raise
        except Exception as e:
            raise ValueError(f"EPUB 解析失败: {e}") from e

    charset = _detect_encoding(file_content)
    try:
        source_text = file_content.decode(charset)
    except UnicodeDecodeError as e:
        raise ValueError("文件编码无法识别，请转换为 UTF-8 后重试") from e
    if not source_text.strip() or "\x00" in source_text:
        raise ValueError("文件没有可读取的文本内容")

    result = await _store_imported_source(
        project_id, file_content,
        filename or f"proj_{project_id[:8]}{saved_path_ext}",
        charset, saved_path_ext, book_title_hint,
    )
    logger.info(
        "[project_import] project_id=%s... file=%s size=%s charset=%s",
        project_id[:8], result.source_filename, len(file_content), charset,
    )
    return result


async def import_text(
    project_id: str,
    text: str,
    filename_hint: str = "pasted_text.txt",
) -> ProjectResp:
    """
    粘贴纯文本导入：直接用字符串 → 按 UTF-8 编码落盘（因为是用户浏览器直接 paste，
    无字节歧义，不需要编码检测）→ 更新 source_* 字段 → status=imported。
    逻辑等价于 import_file（bytes），只是输入源直接是 text。
    """
    # 粘贴内容编码稳定（浏览器给的 JS string，直接 encode 成 utf-8）。
    file_content = text.encode("utf-8")
    if not file_content.strip():
        raise ValueError("粘贴内容为空")
    filename_hint = filename_hint or f"proj_{project_id[:8]}_pasted.txt"
    ext = Path(filename_hint).suffix.lower() or ".txt"
    if ext not in {".txt", ".md"}:
        raise ValueError("粘贴文本只支持 .txt 或 .md 文件名")
    stem = Path(filename_hint).stem
    book_title_hint = stem.strip() if stem.strip() and stem != "pasted_text" else None
    result = await _store_imported_source(
        project_id, file_content, filename_hint, "utf-8", ext, book_title_hint,
    )
    logger.info(
        "[project_import_text] project_id=%s... filename_hint=%s size=%s",
        project_id[:8], result.source_filename, len(file_content),
    )
    return result


_FORCE_DIALOGUE_RESET_KEYS = (
    "dialogue_completed_chapters", "dialogue_completed_chapters_count",
    "dialogue_attrs_by_chapter_json", "dialogue_failed_batches",
    "dialogue_failed_batch_count", "dialogue_completed_batches_count",
    "dialogue_total_batches", "dialogue_total_chapters",
    "dialogue_total_dialogues", "instructions_done", "instructions_raw",
    "emotion_raw", "auto_retry_failed",
)
_FORCE_ALL_EXTRA_KEYS = (
    "char_slice_mode", "char_slice_completed", "char_extract_raw_list",
    "char_slice_total", "char_failed_slices", "dedup_done", "voice_recs_done",
)


def _clear_force_checkpoints(prog: dict, scope: str) -> None:
    """强制重新识别前清 checkpoint（纯函数，便于单测）。

    scope="dialogue"：只清对白归属+情绪/指令，保留角色识别与润色 → 真正重跑对白归属。
    scope="all"：再清角色识别/去重/音色推荐 checkpoint（角色/对白行由调用方删除）。
    """
    for k in _FORCE_DIALOGUE_RESET_KEYS:
        prog.pop(k, None)
    if scope == "all":
        for k in _FORCE_ALL_EXTRA_KEYS:
            prog.pop(k, None)


async def trigger_prepare_project(
    project_id: str, force: bool = False, scope: str = "dialogue",
    enqueue_only: bool = False,
) -> ProjectPrepareTriggerResp:
    """
    触发项目识别（202 Accepted 模式）：校验项目状态 → 把项目置为 preparing →
    用 asyncio.create_task 后台启动 _run_prepare_project_in_background，立即返回。
    前端通过轮询 GET /projects/{id} 读取 prepare_progress 看进度、stage、last_error。
    """
    factory = get_session_factory()
    async with factory() as session:
        p = await session.get(Project, project_id)
        if not p:
            raise ValueError(f"项目不存在: {project_id}")
        active_build = (await session.execute(
            select(Build.build_id).where(
                Build.project_id == project_id,
                Build.status.in_(("queued", "running")),
            ).limit(1)
        )).scalar_one_or_none()
        if active_build:
            raise RuntimeError("项目正在合成，请先取消构建后再重新识别")
        if not await _ensure_source_local(p):
            p.status = "failed"
            await session.commit()
            raise RuntimeError("项目尚未导入源文件，请先调用 /import")

        # H-29：schema 残留 fail-fast——启动迁移删不掉的 NOT NULL 遗留列会让
        # prepare 跑完一整轮（大书上千万字符 LLM 消耗）才在收尾写库时炸
        # IntegrityError 全部报废。这里在烧任何 token 之前直接拒绝，错误
        # 信息给出手动修复指引。
        from ..db.session import schema_issues as _schema_issues
        _issues = _schema_issues()
        if _issues:
            p.status = "failed"
            try:
                prog = json.loads(p.progress_json) if p.progress_json else {}
                if not isinstance(prog, dict):
                    prog = {}
                prog["last_error"] = (
                    f"SchemaIssues: 数据库表结构与代码不一致（{', '.join(_issues)}），"
                    f"已阻止识别以免 LLM 消耗后写库报废。"
                    f"请按启动日志中的 ALTER TABLE 指引手动修复后重试。"
                )
                prog["last_error_at"] = _fmt_time_now()
                prog["last_error_type"] = "SchemaIssues"
                prog["updated_at"] = _fmt_time_now()
                p.progress_json = json.dumps(prog, ensure_ascii=False)
            except Exception:
                pass
            await session.commit()
            raise RuntimeError(
                f"数据库表结构与代码不一致（{', '.join(_issues)}），已阻止识别。"
                f"请按服务启动日志中的 ALTER TABLE 指引手动修复后重试。"
            )

        # 入队模式：车道空闲则直接启动（保持即时开始），车道忙才排队。
        if enqueue_only:
            from .task_queue import submit_prepare_item, has_active_prepare
            if not await has_active_prepare() and not is_prepare_running_any():
                enqueue_only = False  # 车道空闲 → 直接走下面的启动逻辑
        if enqueue_only:
            from .task_queue import submit_prepare_item
            prev_status = p.status
            # 先结束当前读事务再写队列，避免 SQLite 读写锁冲突
            await session.commit()
            res = await submit_prepare_item(
                project_id, force=force, scope=scope, prev_status=prev_status,
            )
            # 若还没有真正开始（不是已有 preparing/queued 任务），把项目标成「排队中」
            if prev_status not in ("preparing", "queued"):
                p.status = "queued"
                await session.commit()
            ahead = max(0, int(res.get("position") or 1) - 1)
            return ProjectPrepareTriggerResp(
                project_id=project_id,
                status="queued" if res.get("status") != "running" else "preparing",
                message=(
                    f"已加入识别队列（前面还有 {ahead} 个任务），前面的任务完成后会自动开始。"
                    if ahead > 0 else
                    "已加入识别队列，正在启动识别…"
                ),
                prepare_progress=None,
            )

        # 防并发重复触发：若当前进程内已有该项目的后台任务，则先取消旧任务
        _cancel_running_prepare_task(project_id, reason="用户重新触发 prepare，取消旧任务")

        p.status = "preparing"
        # 触发时先清掉上次的 last_error，写一个初始化 progress（前端能立即看到 stage=start）
        try:
            prog = json.loads(p.progress_json) if p.progress_json else {}
            if not isinstance(prog, dict):
                prog = {}
        except Exception:
            prog = {}
        # ===== 强制重新识别（对已识别完成的书也生效）=====
        # force=True：清掉对应 checkpoint，让 prepare 真正重跑而不是全部命中断点。
        #   scope="dialogue"（默认）：只重跑「对白归属 + 情绪/指令」，保留角色识别与润色（省钱省时、
        #       正好应用最新说话人判定纠偏）。
        #   scope="all"：角色识别/去重/音色推荐也全部重做（耗时/费额度更大）。
        if force:
            _clear_force_checkpoints(prog, scope)
            if scope == "all":
                # 清掉旧角色/对白行，避免重识别产生重复或残留
                await session.execute(
                    delete(ProjectCharacter).where(ProjectCharacter.project_id == project_id)
                )
                await session.execute(
                    delete(ProjectDialogue).where(ProjectDialogue.project_id == project_id)
                )
            prog["force_scope"] = scope
            logger.info(
                f"[project_prepare] project_id={project_id[:8]}... 强制重新识别 force=1 scope={scope}"
            )

        can_resume = bool(prog.get("char_slice_mode") and prog.get("char_extract_raw_list"))
        prog.update({
            "version": 1,
            "stage": "resume" if can_resume else "start",
            "started_at": _fmt_time_now(),
            "updated_at": _fmt_time_now(),
            "stage_timings": {},
        })
        # 有失败切片时，补出的角色会改变去重与音色推荐；有失败对白时，
        # 豆包逐段指令必须补齐新对白。保留逐章/逐片 checkpoint。
        if prog.get("char_failed_slices"):
            prog.pop("dedup_done", None)
            prog.pop("voice_recs_done", None)
        if prog.get("dialogue_failed_batches"):
            prog.pop("instructions_done", None)
        # 保留 checkpoint 字段，让重跑能恢复；把上一次的 last_error 归档到 prev_error
        if "last_error" in prog:
            prog.setdefault("prev_error", {
                "at": prog.get("last_error_at"),
                "msg": prog.get("last_error"),
            })
        prog.pop("last_error", None)
        prog.pop("last_error_at", None)
        p.progress_json = json.dumps(prog, ensure_ascii=False)
        await session.commit()

    # 后台启动真正的 prepare；fire-and-forget，异常全部在内部写 DB
    _enqueue_prepare_task(project_id, trigger="api")

    # 返回 202，透传 progress 给前端
    prepare_progress: dict | None = None
    try:
        prepare_progress = {k: v for k, v in prog.items() if k in (
            "version", "stage", "started_at", "updated_at",
        )}
    except Exception:
        prepare_progress = None
    return ProjectPrepareTriggerResp(
        project_id=project_id,
        status="preparing",
        message="已开始后台识别，请稍后刷新项目详情查看进度（阶段：切章 → 角色识别 → 对白归属 → 音色推荐 → 完成）。"
                "关闭标签页/刷新/重新打开浏览器后任务仍继续，可回到『项目工作台』查看进度。",
        prepare_progress=prepare_progress,
    )


def _is_prepare_running_for(project_id: str) -> bool:
    """当前进程内是否有某 pid 的 prepare 在真的跑着。"""
    info = _prepare_running_tasks.get(project_id)
    return bool(info and info["task"] and not info["task"].done())


def is_prepare_running_any() -> bool:
    """当前进程内是否有任意项目的 prepare 正在跑（识别任务队列用）。"""
    return any(
        info.get("task") and not info["task"].done()
        for info in _prepare_running_tasks.values()
    )


def _cancel_running_prepare_task(project_id: str, reason: str = "", kind: str = "retrigger") -> None:
    """取消（如果存在）某 pid 的本地 prepare task，不抛。

    H-2：kind 决定旧任务被取消后的收尾行为（协程自己持有 info 引用，dict 被 pop
    也能读到 kind）：
    - "retrigger"：用户重新触发 prepare，新任务即将接管 → 旧任务收尾**不写
      last_error / 不置 failed**。旧行为会写：trigger 已把状态写回 preparing，
      旧任务收尾晚于 commit 时会把 preparing 打成 failed（竞态）。
    - "user"：用户显式取消 → 终态（stage=cancelled + status=imported）由
      cancel_prepare_project() 同步写好，旧任务同样**不写**任何 DB 状态，
      只把 JobTask 记成 cancelled。
    - 其他（外部 cancel，如事件循环关闭）：保持旧行为（写 last_error + failed），
      因为没有别人替它写终态。
    """
    info = _prepare_running_tasks.pop(project_id, None)
    if info is None:
        return
    task = info.get("task")
    info["cancel_kind"] = kind
    if task and not task.done():
        logger.info(
            f"[project_prepare] project_id={project_id[:8]}... 取消正在运行的后台 prepare 任务。"
            + (f" reason={reason} kind={kind}" if reason else f" kind={kind}")
        )
        task.cancel()


def _enqueue_prepare_task(project_id: str, trigger: str) -> None:
    """
    启动后台 prepare task 并登记到 _prepare_running_tasks。
    并发：PREPARE_RECOVERY_CONCURRENCY 目前只用于 startup/watchdog 扫出来的大量项目，
    接口手动触发的优先级最高，直接并发启动（但每个 pid 至多 1 条）。

    H-2：把 info dict 作为参数传给协程（协程持有自己的登记引用）。
    旧实现收尾时重新 get(project_id)，会误删「接棒的新任务」的登记（retrigger 竞态）。
    """
    if _is_prepare_running_for(project_id):
        return  # 已经在跑，不重复启动
    import time as _time
    token = f"{trigger}-{os.urandom(4).hex()}"
    info: dict = {
        "task": None,
        "start_ts": _time.time(),
        "token": token,
        "trigger": trigger,
        "cancel_kind": None,
    }
    task = asyncio.create_task(
        _run_prepare_project_in_background(project_id, trigger=trigger, info=info),
        name=f"prepare:{project_id[:8]}:{trigger}",
    )
    info["task"] = task
    _prepare_running_tasks[project_id] = info
    logger.info(
        f"[project_prepare] project_id={project_id[:8]}... 后台任务启动 "
        f"(trigger={trigger}, token={token})"
    )


def _fmt_time_now() -> str:
    import time as _time
    return _time.strftime("%Y-%m-%d %H:%M:%S")


# =====================================================================
# H-13：prepare 各阶段耗时记录（stage_timings）
#
# 目的：页面上直接看到每个阶段花了多久（热点定位），正在执行的阶段
# 耗时实时增长（前端 1s tick + server_now_ms 时钟校准）。
#
# 结构（progress_json.stage_timings，随白名单透出到前端）：
#   {
#     "split":      {"started_ms": 1728..., "elapsed_ms": 1234},
#     "characters": {"started_ms": ..., "elapsed_ms": null},   # 进行中
#     ...
#   }
# - started_ms：**首次**进入该阶段时写（断点续跑保留历史起点 → elapsed
#   语义是「该阶段累计耗时」，含上次挂掉前跑掉的时间——这正是热点定位要的口径）
# - elapsed_ms：阶段完成时写死；进行中不写（前端用 server_now_ms 实时算）
# - server_now_ms：每次写 progress 都刷新，前端用来校准本机时钟偏差
# =====================================================================

_PREPARE_TIMED_STAGES: tuple[str, ...] = (
    "split", "polish", "characters", "dedup",
    "dialogues", "instructions", "voice_recs",
)


def _now_ms() -> int:
    import time as _time
    return int(_time.time() * 1000)


def _stage_timing_touch(prog: dict, stage: str, *, end: bool = False) -> None:
    """H-13：标记阶段计时。首次进入记 started_ms（幂等，不覆盖历史）；
    end=True 时写死 elapsed_ms（阶段完成，此后不再变化）。"""
    if stage not in _PREPARE_TIMED_STAGES:
        return
    timings = prog.setdefault("stage_timings", {})
    st = timings.setdefault(stage, {})
    now_ms = _now_ms()
    st.setdefault("started_ms", now_ms)
    if end:
        # 幂等：已写死 elapsed_ms 后再次 end 不再随 now 漂移（避免 1ms 抖动）
        if "elapsed_ms" not in st:
            st["elapsed_ms"] = now_ms - int(st.get("started_ms") or now_ms)


def _stamp_server_now(prog: dict) -> None:
    """H-13：progress 里刷服务器当前时刻（epoch ms），前端校准时钟用。"""
    prog["server_now_ms"] = _now_ms()


async def _read_write_progress_timing(
    project_id: str, stage: str, *, end: bool
) -> None:
    """H-13：split / polish 等在 prog 框架建立**之前**的阶段，
    用独立的小读写把阶段计时落库（低频，每阶段前后各一次）。

    ⚠️ 只写 stage_timings / server_now_ms，**绝不碰 prog["stage"]**：
    checkpoint 续跑判断（characters 阶段的 `stage in ("characters",...)`）
    依赖 stage 值 —— 在这里把 "characters" 改写成 "split" 会让续跑判断
    失效、已完成切片被静默重跑（H-13b 曾引入此回归，已回退）。
    split/polish 期间前端高亮停在「初始化」的问题由前端从 stage_timings
    推断运行阶段解决（推断比 stage 字段更精确）。
    """
    factory = get_session_factory()
    try:
        async with factory() as sess:
            proj = await sess.get(Project, project_id)
            if not proj:
                return
            try:
                prog = json.loads(proj.progress_json) if proj.progress_json else {}
                if not isinstance(prog, dict):
                    prog = {}
            except Exception:
                prog = {}
            _stage_timing_touch(prog, stage, end=end)
            _stamp_server_now(prog)
            prog["updated_at"] = _fmt_time_now()
            proj.progress_json = json.dumps(prog, ensure_ascii=False)
            await sess.commit()
    except Exception as e:
        logger.warning(
            f"[project_prepare] project_id={project_id[:8]}... 写阶段计时({stage})失败（不影响识别）: "
            f"{type(e).__name__}: {e}"
        )


async def _write_prepare_last_error(project_id: str, err_type: str, err_msg: str) -> None:
    """prepare 失败时写 last_error 到 progress_json（不覆盖 checkpoint），前端 GET /projects/{id} 可以看到具体错误。"""
    factory = get_session_factory()
    try:
        async with factory() as sess:
            proj = await sess.get(Project, project_id)
            if not proj:
                return
            try:
                prog = json.loads(proj.progress_json) if proj.progress_json else {}
                if not isinstance(prog, dict):
                    prog = {}
            except Exception:
                prog = {}
            prog["last_error"] = f"{err_type}: {err_msg}"
            prog["last_error_at"] = _fmt_time_now()
            prog["last_error_type"] = err_type
            prog["updated_at"] = _fmt_time_now()
            proj.progress_json = json.dumps(prog, ensure_ascii=False)
            await sess.commit()
    except Exception as e:
        logger.warning(
            f"[project_prepare] project_id={project_id[:8]}... "
            f"写 last_error 到 DB 失败: {type(e).__name__}: {e}"
        )


async def _write_quota_exhausted_failure(project_id: str, err_msg: str) -> None:
    """H-28：402 配额耗尽的失败收尾——failed + last_error + quota_retry 标记。

    与普通失败的区别：progress 写 quota_retry{attempts, next_at}，看门狗每轮
    扫描到期的项目自动重新触发 prepare（断点续跑），配额重置后无需人工。
    若重试间隔被设为 0（关闭自动重试），则不写标记，行为与旧版一致。

    原子写（单 session 单 commit，状态 + progress 一次落库），模式同
    _recover_one_preparing_project 的 RecoveryLimit 收口。
    """
    factory = get_session_factory()
    try:
        async with factory() as sess:
            proj = await sess.get(Project, project_id)
            if not proj:
                return
            prog = _parse_progress(proj)
            prog["last_error"] = f"LLMQuotaExhausted: {err_msg}"
            prog["last_error_at"] = _fmt_time_now()
            prog["last_error_type"] = "LLMQuotaExhausted"
            prog["updated_at"] = _fmt_time_now()
            minutes = _quota_retry_minutes()
            if minutes > 0:
                qr = prog.get("quota_retry") if isinstance(prog.get("quota_retry"), dict) else {}
                qr["attempts"] = int(qr.get("attempts") or 0) + 1
                qr["next_at"] = (
                    datetime.now() + timedelta(minutes=minutes)
                ).strftime("%Y-%m-%d %H:%M:%S")
                prog["quota_retry"] = qr
            else:
                prog.pop("quota_retry", None)
            if proj.status not in ("ready", "failed"):
                proj.status = "failed"
            proj.progress_json = json.dumps(prog, ensure_ascii=False)
            await sess.commit()
    except Exception as e:
        logger.warning(
            f"[project_prepare] project_id={project_id[:8]}... "
            f"写配额失败状态到 DB 失败: {type(e).__name__}: {e}"
        )


async def _run_prepare_project_in_background(
    project_id: str, *, trigger: str = "api", info: dict | None = None
) -> None:
    """
    后台任务：真正执行 prepare。
    - 所有异常不往外抛，全部：
        1) logger.error(exc_info=True)
        2) 写 last_error 到 progress_json
        3) 把项目 status 置为 failed（若 stage 不在"有部分 checkpoint 可恢复"的阶段）

    P1 #7：在最外层用 JobTask 跟踪：注册 → 周期心跳 → 终态写入。
    启动恢复 / 看门狗都通过 JobTask 表判定孤儿。
    H-2：info 是本任务自己的登记 dict（enqueue 时创建）；被 cancel 时通过
    info["cancel_kind"] 区分收尾行为（见 _cancel_running_prepare_task）。
    """
    if info is None:
        # 防御：老调用路径（watchdog 恢复等）没传 info 时造一个空壳，行为不变
        info = {"task": None, "start_ts": 0.0, "token": f"{trigger}-orphan", "trigger": trigger, "cancel_kind": None}
    from .job_tasks import (
        register_task,
        HeartbeatContext,
        finish_task,
        update_task_progress,
    )

    # 注册 JobTask；如果注册都失败（DB 长期挂），不要让用户看不到错误
    job_task_id: str | None = None
    try:
        job = await register_task("prepare", project_id, trigger=trigger)
        job_task_id = job.task_id
    except Exception as e:
        logger.error(
            f"[project_prepare] 注册 JobTask 失败 project_id={project_id[:8]}... "
            f"{type(e).__name__}: {e}",
            exc_info=True,
        )
        # 不阻塞真正 prepare 的执行；JobTask 不可用只意味着无法做启动恢复
        job_task_id = None

    final_job_status: str = "failed"
    final_error: str | None = None
    try:
        # 心跳只对 JobTask 生效：未注册时整个 context 是 no-op
        async with HeartbeatContext(job_task_id) as hb:
            try:
                # LLM 用量统计作用域：prepare 各阶段的 chat_structured 调用
                # 在 scope 内 track_llm() 累积，退出时自动写 UsageEvent
                from .usage import llm_usage_scope
                with llm_usage_scope(project_id):
                    await _do_prepare_project_async(project_id)
                final_job_status = "success"
            except LLMQuotaExhaustedError as e:
                # H-28：402 配额耗尽是「可自愈」的预期失败（配额重置后断点
                # 续跑即可完成），与真正的业务错误区分处理：
                #   - 不打 ERROR/traceback（与 H-22 provider 层降噪口径一致，
                #     熔断窗口内反复重试时避免刷屏）；
                #   - 写 quota_retry 标记，看门狗到点自动重试拉起，而不是
                #     置 failed 后干等用户手动触发（凌晨 402 → 整个配额窗口
                #     无人值守浪费 5 小时的实测场景）。
                logger.warning(
                    f"[project_prepare] 配额耗尽中止 project_id={project_id[:8]}... {e}"
                )
                await _write_quota_exhausted_failure(project_id, str(e))
                final_job_status = "failed"
                final_error = f"LLMQuotaExhausted: {e}"
            except (ValueError, RuntimeError, ChapterSplitError) as e:
                logger.error(
                    f"[project_prepare] 业务失败 project_id={project_id[:8]}... "
                    f"{type(e).__name__}: {e}",
                    exc_info=True,
                )
                await _write_prepare_last_error(project_id, type(e).__name__, str(e))
                await _mark_project_failed(project_id)
                final_job_status = "failed"
                final_error = f"{type(e).__name__}: {e}"
            except asyncio.CancelledError:
                # 用户取消 / 看门狗主动 kill → 记 cancelled。
                # H-2：按 cancel_kind 分流 ——
                #   user / retrigger：终态由发起方（cancel_prepare_project /
                #     trigger_prepare_project）同步写好，这里**不写**任何 DB 状态，
                #     否则旧任务收尾会把新任务刚写的 preparing 打回 failed（竞态）。
                #   其他（外部 cancel）：没人替它写终态，保持旧行为。
                kind = info.get("cancel_kind") or "external"
                logger.warning(
                    f"[project_prepare] 被取消 project_id={project_id[:8]}... kind={kind}"
                )
                if kind not in ("user", "retrigger"):
                    await _write_prepare_last_error(
                        project_id, "Cancelled", "task cancelled",
                    )
                    await _mark_project_failed(project_id)
                final_job_status = "cancelled"
                final_error = f"task cancelled ({kind})"
                raise
            except Exception as e:
                # H-29 日志降噪：到这里的一切异常都已在 _do_prepare_project_async
                # 最外层（FAIL 日志）打过一遍完整 traceback——这里再 exc_info=True
                # 就把 150 行栈原样打第二遍（用户实测：日志被双份巨型 traceback
                # 塞满）。这里只打一行摘要，完整栈看上一条 FAIL。
                logger.error(
                    f"[project_prepare] 未捕获异常 project_id={project_id[:8]}... "
                    f"{type(e).__name__}: {e}（traceback 见上方 FAIL 日志）"
                )
                await _write_prepare_last_error(project_id, type(e).__name__, str(e))
                await _mark_project_failed(project_id)
                final_job_status = "failed"
                final_error = f"{type(e).__name__}: {e}"
    finally:
        if job_task_id:
            try:
                await finish_task(
                    job_task_id,
                    status=final_job_status,
                    error_msg=final_error,
                )
            except Exception as e:
                logger.warning(
                    f"[project_prepare] 写 JobTask 终态失败 task_id={job_task_id}: {e}"
                )
        # 收尾：从运行中任务集合里移除「自己的」登记。
        # H-2：只删 dict 里还是本任务的 entry —— 旧实现重新 get 后无条件 pop，
        # retrigger 竞态下会误删「接棒的新任务」的登记，导致 _is_prepare_running_for
        # 误判 False、同 pid 可能再起一条并发 prepare。
        if _prepare_running_tasks.get(project_id) is info:
            _prepare_running_tasks.pop(project_id, None)
        # 清理 task 的异常（不然 asyncio 会报 Task exception was never retrieved）
        task = info.get("task")
        if task is not None:
            try:
                if not task.done():
                    pass
                else:
                    _ = task.exception()
            except asyncio.CancelledError:
                pass
            except Exception:
                pass


def _prepare_reached_partial(proj: "Project | None") -> bool:
    """判断一次失败的 prepare 是否已产出「可构建」的部分成果。

    条件：已提前落盘章节，且识别已推进到对白完成/语气/音色阶段（有已完成对白章）。
    ⚠️ 仅看 progress 还不够：对白是否真的**落库**由 `_mark_project_failed` 再查
    project_dialogues 行数确认，避免「内存里有对白、库里没有 → 构建成整本旁白」。
    """
    if proj is None or (proj.chapter_count or 0) <= 0:
        return False
    try:
        prog = json.loads(proj.progress_json or "{}")
        if not isinstance(prog, dict):
            prog = {}
    except Exception:
        prog = {}
    if prog.get("dialogue_completed_chapters"):
        return True
    stage = str(prog.get("stage") or "")
    return bool(prog.get("instructions_done")) or stage in (
        "instructions", "voice_recs", "done", "partial",
    )


async def _replace_chapter_dialogues(
    session, project_id: str, chapter_idx: int, attrs: list,
    *, instruction_map=None, emotion_map=None,
) -> None:
    """整章替换某章的 ProjectDialogue 行（Phase2 增量落盘 / 复用）。

    attrs 为 `DialogueAttribution.model_dump()` 形态：[{anchor:{start,end,text}, speaker, text, confidence}]。
    """
    await session.execute(
        delete(ProjectDialogue).where(
            ProjectDialogue.project_id == project_id,
            ProjectDialogue.chapter_idx == chapter_idx,
        )
    )
    for seg_idx, a in enumerate(attrs or []):
        if not isinstance(a, dict):
            continue
        anchor = a.get("anchor") or {}
        if not isinstance(anchor, dict):
            anchor = {}
        session.add(ProjectDialogue(
            project_id=project_id,
            chapter_idx=chapter_idx,
            segment_index=seg_idx,
            anchor_start=int(anchor.get("start", 0) or 0),
            anchor_end=int(anchor.get("end", 0) or 0),
            anchor_text=str(anchor.get("text", "") or ""),
            speaker=str(a.get("speaker", "") or ""),
            text=str(a.get("text", "") or ""),
            confidence=float(a.get("confidence", 1.0) or 1.0),
            instruction=str((instruction_map or {}).get((chapter_idx, seg_idx), "") or "")[:512],
            emotion=str((emotion_map or {}).get((chapter_idx, seg_idx), "") or "")[:16],
        ))


async def _mark_project_failed(project_id: str) -> None:
    """把项目置为 failed；仅当「已落盘且有对白数据」的部分成果才置 partial_success。"""
    factory = get_session_factory()
    try:
        async with factory() as sess:
            proj = await sess.get(Project, project_id)
            if not proj or proj.status in ("ready", "failed", "partial_success", "done"):
                return
            partial = False
            if _prepare_reached_partial(proj):
                # 关键安全门：确认 project_dialogues 已有行（否则构建会变成整本旁白平读）
                cnt = (await sess.execute(
                    select(func.count()).select_from(ProjectDialogue).where(
                        ProjectDialogue.project_id == project_id
                    )
                )).scalar() or 0
                partial = cnt > 0
            if partial:
                proj.status = "partial_success"
                logger.warning(
                    f"[project_prepare] project_id={project_id[:8]}... "
                    f"识别未全部完成但已有落盘对白 → status=partial_success（可先构建已识别章）"
                )
            else:
                proj.status = "failed"
            await sess.commit()
    except Exception as e:
        logger.warning(
            f"[project_prepare] project_id={project_id[:8]}... "
            f"写 status 失败: {type(e).__name__}: {e}"
        )


async def _write_prepare_cancelled(project_id: str) -> None:
    """H-2：写 stage=cancelled 到 progress_json（不算错误，不写 last_error）。

    checkpoint 字段全部保留 → 用户下次重新触发 prepare 可断点续跑。
    """
    factory = get_session_factory()
    try:
        async with factory() as sess:
            proj = await sess.get(Project, project_id)
            if not proj:
                return
            prog = _parse_progress(proj)
            prog["stage"] = "cancelled"
            prog["cancelled_at"] = _fmt_time_now()
            prog["updated_at"] = _fmt_time_now()
            proj.progress_json = json.dumps(prog, ensure_ascii=False)
            await sess.commit()
    except Exception as e:
        logger.warning(
            f"[project_prepare] project_id={project_id[:8]}... "
            f"写 stage=cancelled 失败: {type(e).__name__}: {e}"
        )


async def _mark_project_cancelled(project_id: str) -> None:
    """H-2：用户取消后把 status 从 preparing 恢复为 imported（可重新触发）。

    只动 preparing：ready/failed/其他状态是别的路径写的终态，不覆盖。
    """
    factory = get_session_factory()
    try:
        async with factory() as sess:
            proj = await sess.get(Project, project_id)
            if proj and proj.status == "preparing":
                proj.status = "imported"
                await sess.commit()
    except Exception as e:
        logger.warning(
            f"[project_prepare] project_id={project_id[:8]}... "
            f"写 status=imported（取消恢复）失败: {type(e).__name__}: {e}"
        )


async def cancel_prepare_project(project_id: str) -> ProjectPrepareCancelResp:
    """H-2：取消正在运行的 prepare（用户显式取消，不算失败）。

    - 进程内有任务在跑：cancel task（kind=user，任务收尾不写 DB），
      然后由本函数同步写终态：stage=cancelled + status=imported。
      checkpoint 保留 → 重新触发 prepare 时断点续跑。
    - 进程内没有任务但 status 卡在 preparing（后端重启后的孤儿）：
      直接复位（不等看门狗超时）。
    - 都不是：幂等返回 cancelled=False。
    """
    factory = get_session_factory()
    async with factory() as session:
        p = await session.get(Project, project_id)
        if not p:
            raise ValueError(f"项目不存在: {project_id}")

    running = _is_prepare_running_for(project_id)
    if running:
        _cancel_running_prepare_task(project_id, reason="用户取消", kind="user")
        # 终态在这里同步写（而非旧任务的 CancelledError 收尾）：写完即成定局，
        # 即使用户紧接着重新触发 prepare，也不会被旧任务的迟到写入打回。
        await _write_prepare_cancelled(project_id)
        await _mark_project_cancelled(project_id)
        logger.info(f"[project_prepare] project_id={project_id[:8]}... 用户取消 prepare 成功")
    else:
        # 没有在跑的任务：若状态卡在 preparing（如重启后的孤儿），复位成可重新触发的状态
        async with factory() as session:
            p = await session.get(Project, project_id)
            if p and p.status == "preparing":
                await _write_prepare_cancelled(project_id)
                await _mark_project_cancelled(project_id)
                running = True  # 复位成功也按「已取消」上报
                logger.info(
                    f"[project_prepare] project_id={project_id[:8]}... "
                    "无运行任务但状态为 preparing（孤儿），已复位为 imported"
                )

    prog_view: dict | None = None
    async with factory() as session:
        p = await session.get(Project, project_id)
        if p:
            prog_view = _prepare_progress_public_view(_parse_progress(p))
    return ProjectPrepareCancelResp(
        project_id=project_id,
        cancelled=running,
        status="cancelled" if running else "idle",
        message=(
            "已取消识别（已完成的部分会保留，重新点击「开始识别」可从断点继续）"
            if running
            else "当前没有正在运行的识别任务"
        ),
        prepare_progress=prog_view,
    )


# F-3：角色识别的切片口径标记。旧实现是按「字符偏移硬切」，会把一章拦腰截断；
# 现改为「按完整章节装桶」。两者片号含义不同，checkpoint 不兼容（见 _do_prepare_project_async）。
_CHAR_SLICE_MODE = "chapter"


class _CharBucket(NamedTuple):
    """角色识别的一「桶」：由**完整章节**拼成，绝不把一章切到两桶。"""

    text: str
    # full_text（= "\\n".join(章节正文)）上的字符区间 [start, end)
    start: int
    end: int
    chapter_idxs: list[int]


def _char_checkpoint_incompatible(prog: dict) -> bool:
    """角色识别 checkpoint 是否来自旧的「字符偏移切片」口径（不可复用）。

    片号在两种口径下含义不同：旧口径第 N 片是「全文第 N×50k 个字符起的一段」，
    新口径第 N 桶是「第 N 组装满的完整章节」。若沿用旧片号，续跑会把没跑过的桶
    当成已跑过的片跳过 → 静默漏掉角色识别。因此必须能判定并重置。
    """
    if prog.get("char_slice_mode") == _CHAR_SLICE_MODE:
        return False
    # 只有确实存在旧 checkpoint 时才算不兼容；全新项目（无任何 checkpoint）不受影响
    return bool(prog.get("char_slice_completed") or prog.get("char_extract_raw_list"))


def _bucket_chapters_by_chars(
    chapters: list[Chapter], max_chars: int
) -> list[_CharBucket]:
    """把章节按「完整章节」装桶，每桶字符数不超过 max_chars。

    为什么不能按字符偏移硬切：切片会落在某一章中间，同一章的前后半段分散到相邻两桶，
    角色识别看到的是残缺上下文，「一章」这个语义单元也被破坏。需求原文：
    「分批次不能只按字数，因为不能把章节拆分开，比如限制了一次 50K 字，那就只取这个
    字数范围内的完整章节内容。」

    规则：
    - 依次把**完整**章节累加进当前桶，直到「再加入下一章会超限」就封桶（尽量装满）；
    - 单章本身 > max_chars 时独占一桶（**绝不切章**）；
    - 桶文本用 "\\n" 连接，与 full_text 的 join 方式一致；start/end 即 full_text 上的
      字符区间，使进度显示（char_current_slice.start/end）语义保持不变。
    """
    max_chars = max(1, int(max_chars))
    buckets_idx: list[list[int]] = []
    cur: list[int] = []
    cur_len = 0
    for i, ch in enumerate(chapters):
        n = len(ch.text or "")
        add = n if not cur else n + 1  # +1 为 join 的换行符
        if cur and cur_len + add > max_chars:
            buckets_idx.append(cur)
            cur = []
            cur_len = 0
            add = n
        cur.append(i)
        cur_len += add
    if cur:
        buckets_idx.append(cur)

    out: list[_CharBucket] = []
    offset = 0
    for idxs in buckets_idx:
        text = "\n".join(chapters[i].text or "" for i in idxs)
        out.append(_CharBucket(
            text=text,
            start=offset,
            end=offset + len(text),
            chapter_idxs=[chapters[i].idx for i in idxs],
        ))
        offset += len(text) + 1  # 跳过分隔用的换行符，与 full_text 对齐
    return out


def _log_prepare_llm_estimate(project_id: str, chapters: list[Chapter], cfg) -> dict:
    """估算本次 prepare 的 LLM 调用量并打日志（F-8），返回估算 dict（H-3 透出前端）。

    调用量 ≈ 角色识别切片 + 对白归属批 + 语音指令批 + 音色推荐，其中后两者已按章切批；
    润色（POLISH_ENABLED）是每章一次，单独累计。

    为什么只打日志不改配置：`LLM_MAX_CONCURRENCY=1` 是为「按量套餐 RPM 严格」准备的
    保守默认值，擅自调高可能直接触发上游 429；但它在数千章规模下会让批并发参数完全
    失效（十几个小时的串行）。这里把「事实 + 建议」明确告知，把决定权留给用户。
    """
    def _ceil_div(a: int, b: int) -> int:
        return (a + b - 1) // b if b > 0 else 0

    total_chars = sum(len(c.text or "") for c in chapters)
    n_ch = len(chapters)
    slice_size = max(10000, int(getattr(cfg, "LLM_CHAR_EXTRACT_SLICE_SIZE", 0) or 50000))
    dbatch = max(1, int(getattr(cfg, "DIALOGUE_BATCH_CHAPTERS", 0) or 14))
    ibatch = max(1, int(getattr(cfg, "VOICE_INSTRUCTION_BATCH_CHAPTERS", 0) or 6))

    if getattr(cfg, "POLISH_ENABLED", False):
        # H-25 方案一：润色顺带产出人物名单 → 角色识别只剩「名单聚合 + 小批量
        # 档案补全」+「润色未覆盖章的回退切片」。名单量章前不可知（383 章实测
        # ~130 名 → 40 名/批 ≈ 4 批档案调用），按每 ~120 章累积 1 批粗估；
        # 未覆盖章按 10% 粗估（422/失败章，通常 ≪10%）。
        profile_calls = max(1, _ceil_div(n_ch, 120))
        uncovered_est = _ceil_div(total_chars // 10, slice_size)
        char_calls = profile_calls + uncovered_est
    else:
        # 无润色 → 无名单 → 全量切片扫描（旧口径）
        char_calls = _ceil_div(total_chars, slice_size)
    dialogue_char_cap = max(1000, int(getattr(cfg, "DIALOGUE_BATCH_MAX_CHARS", 12_000)))
    dialogue_calls = 0
    packed_chars = 0
    packed_chapters = 0
    for ch in chapters:
        size = len(ch.text or "")
        if size > dialogue_char_cap:
            if packed_chapters:
                dialogue_calls += 1
                packed_chars = packed_chapters = 0
            dialogue_calls += _ceil_div(size, dialogue_char_cap)
        else:
            if packed_chapters and (packed_chapters >= dbatch
                                    or packed_chars + size > dialogue_char_cap):
                dialogue_calls += 1
                packed_chars = packed_chapters = 0
            packed_chars += size
            packed_chapters += 1
    if packed_chapters:
        dialogue_calls += 1
    from ..core.config import get_active
    instruction_calls = (_ceil_div(n_ch, ibatch)
                         if get_active("tts")[0] != "minimax"
                         and bool(getattr(cfg, "VOICE_INSTRUCTION_ENABLED", True)) else 0)
    polish_calls = n_ch if getattr(cfg, "POLISH_ENABLED", False) else 0
    total_calls = char_calls + dialogue_calls + instruction_calls + 1 + polish_calls

    concurrency = max(1, int(getattr(cfg, "LLM_MAX_CONCURRENCY", 1) or 1))
    # H-17：润色有独立并发窗口（POLISH_CONCURRENCY），实际并发仍受全局 LLM sem
    # 约束（min 生效）；其余调用按全局并发摊算
    polish_conc = min(
        max(1, int(getattr(cfg, "POLISH_CONCURRENCY", 4) or 4)), concurrency
    )
    # 按每次 40s 粗估（对白归属/指令批输出更长，取偏保守的下限）
    est_hours = (
        (total_calls - polish_calls) * 40 / concurrency
        + polish_calls * 40 / polish_conc
    ) / 3600

    msg = (
        f"[project_prepare] project_id={project_id[:8]}... LLM 调用量估算："
        f"章节={n_ch} 总字数={total_chars} → 角色识别 {char_calls} + 对白归属 {dialogue_calls} "
        f"+ 语音指令 {instruction_calls} + 音色推荐 1"
        + (f" + 润色 {polish_calls}（并发={polish_conc}）" if polish_calls else "")
        + f" = {total_calls} 次；并发={concurrency} → 预计 {est_hours:.1f} 小时（每次按 40s 粗估）"
    )
    # 调用量大 + 串行时才用 WARNING（否则每本书都刷警告）
    if concurrency <= 1 and total_calls >= 200:
        logger.warning(
            msg
            + "。提示：当前 LLM_MAX_CONCURRENCY=1 会让批并发参数失效；若你的套餐 RPM 有余量，"
            "可在设置页「限流配置」把它调到 2~4 显著缩短耗时（改大后请留意 429 退避日志）。"
        )
    else:
        logger.info(msg)
    return {
        "total_calls": total_calls,
        "char_calls": char_calls,
        "dialogue_calls": dialogue_calls,
        "instruction_calls": instruction_calls,
        "polish_calls": polish_calls,
        "chapters": n_ch,
        "total_chars": total_chars,
        "concurrency": concurrency,
        # 保守估算（每次 40s / 并发）；实际耗时取决于模型速度
        "est_hours": round(est_hours, 2),
    }


async def _do_prepare_project_async(project_id: str) -> ProjectPrepareResp:
    """
    prepare 真正执行逻辑（HTTP 后台任务模式下被 _run_prepare_project_in_background 调用；
    测试可通过 prepare_project 别名同步等待，便于断言）。
    触发识别：读文件 → 章节识别 → 角色识别 → 对白归属 → 音色推荐 → 落库。
    status: imported → preparing → ready（失败时通过外层 try/except 置 failed）
    """
    import time as _time
    t0 = _time.perf_counter()
    factory = get_session_factory()

    # H-29：schema 残留 fail-fast（覆盖所有拉起路径：手动触发 / 看门狗崩溃
    # 恢复 / H-28 配额自动重试）。启动迁移删不掉的 NOT NULL 遗留列会让本
    # 函数跑完一整轮 LLM 流水线（大书上千万字符）才在收尾写库时炸
    # IntegrityError → 事务回滚、全部成果报废 → 配额重试再全量烧一遍。
    # 这里在烧任何 token 之前直接拒绝（trigger 入口已挡手动路径；此处
    # 兜住绕过 trigger 的自动拉起路径）。
    from ..db.session import schema_issues as _schema_issues
    _issues = _schema_issues()
    if _issues:
        raise RuntimeError(
            f"数据库表结构与代码不一致（{', '.join(_issues)}），已阻止识别以免 "
            f"LLM 消耗后写库报废。请按服务启动日志中的 ALTER TABLE 指引手动修复后重试。"
        )

    # 1. 取项目
    async with factory() as session:
        p = await session.get(Project, project_id)
        if not p:
            raise ValueError(f"项目不存在: {project_id}")
        if not await _ensure_source_local(p):
            # 缺失导入：先把项目置 failed（便于测试/前端直接看到状态），再抛业务异常
            p.status = "failed"
            await session.commit()
            raise RuntimeError("项目尚未导入源文件，请先调用 /import")
        p.status = "preparing"
        await session.commit()
        source_path = p.source_file_path
        charset = p.source_charset or "utf-8"
        original_filename = p.source_filename or ""
        # 读取项目归属（推荐日志与权限校验仍使用该信息）
        owner_user_id_for_recommend: int | None = p.owner_user_id

    # 2. 读文件
    try:
        raw_bytes = Path(source_path).read_bytes()
        try:
            raw_text = raw_bytes.decode(charset)
        except (UnicodeDecodeError, LookupError):
            # charset 错了，回退自动探测
            charset = _detect_encoding(raw_bytes)
            raw_text = raw_bytes.decode(charset)
        if not raw_text.strip():
            raise RuntimeError("源文件内容为空")
    except Exception as e:
        async with factory() as s2:
            p2 = await s2.get(Project, project_id)
            if p2:
                p2.status = "failed"
                await s2.commit()
        raise RuntimeError(f"读取源文件失败: {type(e).__name__}: {e}")

    logger.info(
        f"[project_prepare] project_id={project_id[:8]}... "
        f"file={original_filename} chars={len(raw_text)} charset={charset}"
    )

    try:
        # 3. 章节识别
        pt = _time.perf_counter()
        # H-13：split 阶段计时（prog 框架建立前，独立落库）
        await _read_write_progress_timing(project_id, "split", end=False)
        try:
            chapters = await split_book_chapters(raw_text)
        except ChapterSplitError as e:
            # 切章失败：不回退 LLM，不调用后续角色识别/对白归属，直接把错误信息提示给用户
            # 无统一章节标题的散文/诗集会按段落切为朗读单元。
            logger.warning(
                f"[project_prepare] project_id={project_id[:8]}... chapter split failed, "
                f"no LLM fallback → raise directly"
            )
            raise
        await _read_write_progress_timing(project_id, "split", end=True)
        logger.info(
            f"[project_prepare] project_id={project_id[:8]}... "
            f"split_chapters={len(chapters)} ms={int((_time.perf_counter()-pt)*1000)}"
        )

        # 2.5 元文本清洗（M2）：删除拉票/本章完/PS/公众号等非叙事行；识别并跳过
        #     「新书预览/公告/广告」整章。只改用于合成的正文副本，不动用户原文件。
        if bool(getattr(settings, "TEXT_CLEANUP_ENABLED", True)) and chapters:
            try:
                from .text_cleanup import clean_chapter_text, is_non_story_page
                _kept: list[Chapter] = []
                _dropped_pages: list[int] = []
                _removed_lines = 0
                _removed_chars = 0
                for _ch in chapters:
                    if is_non_story_page(_ch.title or "", _ch.text or ""):
                        _dropped_pages.append(_ch.idx)
                        continue
                    _clean, _rep = clean_chapter_text(_ch.text or "")
                    _removed_lines += int((_rep or {}).get("removed_lines", 0) or 0)
                    _removed_chars += int((_rep or {}).get("removed_chars", 0) or 0)
                    _ch.text = _clean
                    _kept.append(_ch)
                if _dropped_pages:
                    chapters = _kept
                    for _i, _ch in enumerate(chapters):
                        _ch.idx = _i
                logger.info(
                    f"[project_prepare] 元文本清洗：跳过非正文页 {len(_dropped_pages)} 章"
                    f"{_dropped_pages[:12]}，删除元文本行 {_removed_lines} 行/{_removed_chars} 字，"
                    f"剩余 {len(chapters)} 章"
                )
            except Exception as _ce:
                logger.warning(
                    f"[project_prepare] 元文本清洗失败，保留原文："
                    f"{type(_ce).__name__}: {_ce}"
                )

        # 2.6 提前落盘章节（Phase1）：切章 + 清洗后立刻持久化 chapters/chapter_count，
        #     长书后续任何阶段失败也不至于 chapter_count=0；章节列表立即可见、可断点。
        try:
            async with factory() as _cs:
                _p_early = await _cs.get(Project, project_id)
                if _p_early is not None:
                    _p_early.chapter_count = len(chapters)
                    _p_early.chapters_json = json.dumps(
                        [{"idx": c.idx, "title": c.title, "text": c.text} for c in chapters],
                        ensure_ascii=False,
                    )
                    await save_chapters(_cs, project_id, chapters)
                    await _cs.commit()
            logger.info(
                f"[project_prepare] project_id={project_id[:8]}... 提前落盘章节 {len(chapters)} 章"
            )
        except Exception as _pe:
            logger.warning(
                f"[project_prepare] 提前落盘章节失败（不影响识别）：{type(_pe).__name__}: {_pe}"
            )

        # F-8：算一下这次 prepare 大概要串行多少次 LLM 调用，并在「调用量大 + 并发=1」时
        # 明确提示。背景：LLM_MAX_CONCURRENCY=1 是为了避免按量套餐 RPM 429 的保守默认值，
        # 但它会让 DIALOGUE_BATCH_CONCURRENCY / VOICE_INSTRUCTION_BATCH_CONCURRENCY **失效**。
        # 数千章的书按 1 并发可能跑十几小时，用户很容易误以为卡死了 —— 必须显式告知，
        # 而不是悄悄跑；是否调高交给用户按自己的套餐决定（本函数不改任何配置）。
        # H-3：估算结果写入 progress_json（llm_estimate），前端可显示「预计多久」。
        llm_estimate = _log_prepare_llm_estimate(project_id, chapters, settings)

        # H-25 方案一：润色 sidecar 路径与指纹在**切分完成后立即**计算（此时
        # ch.text 还是原始切分文本；润色会原地改写 ch.text，之后再算指纹必失配）。
        # 润色块（写文本+名单）与角色名单块（读名单）共用。
        from .polish import polish_sidecar_fingerprint as _polish_fp
        polish_sidecar_path = Path(settings.DATA_DIR) / f"polish_{project_id}.json"
        polish_src_fp = _polish_fp([c.text or "" for c in chapters])
        chapter_split_fingerprint = polish_src_fp
        try:
            async with factory() as s:
                p_prog = await s.get(Project, project_id)
                if p_prog:
                    prog_e = _parse_progress(p_prog)
                    prog_e["llm_estimate"] = llm_estimate
                    _stamp_server_now(prog_e)
                    prog_e["updated_at"] = _fmt_time_now()
                    p_prog.progress_json = json.dumps(prog_e, ensure_ascii=False)
                    await s.commit()
        except Exception as e:
            logger.warning(
                f"[project_prepare] 写 llm_estimate 进度失败（不影响识别）: "
                f"{type(e).__name__}: {e}"
            )

        # -----------------------------------------------------------------
        # H-22 402 配额联动：任一 LLM 调用抛 LLMQuotaExhaustedError（provider
        # 层熔断中同样如此）→ 置 quota_hit，各并发循环里未起跑的任务静默跳过、
        # 在跑的任务不再重试；本阶段 gather 结束后 _raise_if_quota() 中止整个
        # prepare。窗口内继续跑毫无意义（每个调用都必然失败），还会把日志刷爆
        # （实测 383 章书 = 数百条重复 402 + traceback）。已完成部分有 checkpoint，
        # 配额重置后重跑 prepare 自动断点续跑。
        quota_hit = asyncio.Event()

        def _raise_if_quota() -> None:
            if quota_hit.is_set():
                # H-28：改抛 LLMQuotaExhaustedError（RuntimeError 子类，对既有
                # except RuntimeError 透明），让 _run_prepare_project_in_background
                # 能按类型精确识别配额失败 → 写 quota_retry 标记，由看门狗
                # 到点自动重试（而不是等用户手动触发）。
                minutes = _quota_retry_minutes()
                retry_hint = (
                    f"系统将每 {minutes:g} 分钟自动重试，配额恢复后自动断点续跑，无需手动操作。"
                    if minutes > 0
                    else "等配额重置后重新触发 prepare 将自动断点续跑，无需重新导入。"
                )
                raise LLMQuotaExhaustedError(
                    "LLM 配额已耗尽（HTTP 402，套餐周期内额度用完，约每 5 小时重置）。"
                    "prepare 已中止：已完成章节/切片有 checkpoint。" + retry_hint
                )
        # 3.5 LLM 润色纠错（可选，POLISH_ENABLED 控制；默认关闭）
        # - 按章润色（POLISH_MODE=diff：LLM 只输出「锚点→替换」错字清单，本地应用，
        #   H-18 默认；rewrite：整章重写，回退通道），修正错别字/同音字后替换内存中的
        #   章节文本，后续角色识别/对白归属/合成均基于润色后的文本
        # - checkpoint：data/polish_<pid>.json（v2，带章节指纹）。changed 与 clean
        #   （LLM 认证无误）都记录；rejected / failed 不记录 → 同一项目重跑
        #   prepare 时只补跑这些章，这就是「上次没润上的章」的补录路径
        #   （383 章实测 59 章未润上，H-18 前只能全量重跑）。源文件/切分参数变化
        #   → 指纹失配 → 整个作废重跑（不跨内容串档）。
        # - 单章润色失败一律保留原文，绝不阻塞 prepare
        if settings.POLISH_ENABLED and chapters:
            # 注：track_llm 已在 polish_with_llm / polish_diff_with_llm 内统一计数
            from .polish import (
                apply_polish_diffs,
                load_polish_sidecar_full,
                polish_diff_with_llm,
                polish_with_llm,
                save_polish_sidecar,
            )

            polish_t0 = _time.perf_counter()
            # H-13：polish 阶段计时（进行中不写 checkpoint，started_ms 供前端实时算）
            await _read_write_progress_timing(project_id, "polish", end=False)
            # H-18：指纹以「切分后的章节文本」为准（prepare 每次都从源文件重新切分）。
            # H-25：polish_src_fp / polish_sidecar_path 必须在**润色改写 ch.text 之前**
            # 计算好并提升到外层作用域 —— 角色名单阶段还要用同一指纹读 sidecar
            # 里的「人物提及名单」（润色后 ch.text 已变，重算必失配）。
            polished_map, mention_map, content_rejected_set = load_polish_sidecar_full(
                polish_sidecar_path, polish_src_fp
            )

            failed_chapters: list[int] = []
            content_rejected_chapters: list[int] = []

            # H-17：润色并发化（此前逐章串行是 prepare 最大热点）。章与章完全
            # 独立、逐章 checkpoint，与 H-11 角色识别切片并发同构：
            # - 窗口并发 POLISH_CONCURRENCY（默认 4），实际并发还受全局 LLM sem
            #   约束（min(两者) 生效）——LLM_MAX_CONCURRENCY=1 时仍串行（安全阀）。
            # - checkpoint 语义与串行版完全一致：sidecar 只增不删、续跑复用已完成章。
            # - 计数器 / polished_map / sidecar 落盘都在锁内 → 并发下统计与
            #   落盘无竞态；单章失败仍只保留原文，绝不阻塞 prepare。
            polish_concurrency = max(1, int(
                getattr(settings, "POLISH_CONCURRENCY", 4) or 4
            ))
            polish_sem = asyncio.Semaphore(polish_concurrency)
            polish_lock = asyncio.Lock()
            # H-18：新增 clean（LLM 认证原文无误）计数，与 rejected 显式区分
            # H-26：content_rejected 单列——422 审核拒绝的章不可自动补跑（同样
            # 的文本重跑永远再被拒），与可重试的 failed 必须分开统计/透出
            counters = {
                "changed": 0, "reused": 0, "clean": 0, "rejected": 0,
                "failed": 0, "content_rejected": 0,
            }
            use_diff_mode = str(
                getattr(settings, "POLISH_MODE", "diff") or "diff"
            ).lower() != "rewrite"

            def _write_polish_sidecar() -> None:
                """polished_map + mention_map + content_rejected_set → sidecar 落盘。"""
                save_polish_sidecar(
                    polish_sidecar_path, polish_src_fp, polished_map, mention_map,
                    content_rejected_set,
                )

            async def _polish_heartbeat_locked() -> None:
                """H-13b：polish 心跳 —— 每完成 10 章刷一次 updated_at/server_now_ms。

                polish 可能跑几小时（数千次 LLM 调用），期间完全不写库会让前端
                「更新于 X 分钟前」假死、时钟校准基准变陈旧。touch 幂等：
                started_ms 不覆盖（累计口径），只刷新 server_now_ms/updated_at。
                （H-17 并发化后在锁内调用，计数器读取无竞态）"""
                total_done = sum(counters.values())
                if total_done % 10 == 0:
                    await _read_write_progress_timing(project_id, "polish", end=False)

            async def _polish_one(ch: Chapter) -> None:
                # H-22：配额已命中 → 未起跑的章直接静默跳过（不计任何计数，
                # 该章保持"未润色"，重跑 prepare 自动补跑）
                if quota_hit.is_set():
                    return
                # checkpoint 复用：上次已润色过的章直接替换文本，不再调 LLM
                if str(ch.idx) in polished_map:
                    ch.text = polished_map[str(ch.idx)]
                    async with polish_lock:
                        counters["reused"] += 1
                        await _polish_heartbeat_locked()
                    return
                # H-26：内容审核拒绝章（sidecar 记录在案）直接跳过——同样的文本
                # 重跑永远再被 422 拒，不浪费注定失败的 LLM 调用；文本保留原文。
                # 想重试需换 LLM 渠道并重新导入文件（指纹重置）。
                if str(ch.idx) in content_rejected_set:
                    async with polish_lock:
                        counters["content_rejected"] += 1
                        content_rejected_chapters.append(ch.idx + 1)
                        await _polish_heartbeat_locked()
                    return
                try:
                    # 两阶段结构：sem 内只做 LLM 调用 + 纯函数判定（outcome），
                    # 锁内只做计数 / sidecar 落盘 —— 与旧版相同，无锁内 await LLM。
                    async with polish_sem:
                        # H-22：排队等 sem 期间配额可能已命中 → 二次检查，
                        # 避免熔断后 383 个任务空跑一圈
                        if quota_hit.is_set():
                            return
                        # H-25 方案一：润色顺带收集本章人物名单（零边际副产品）
                        ch_mentions: list[str] = []
                        if use_diff_mode:
                            diff_result = await polish_diff_with_llm(ch.text)
                            new_text, outcome = apply_polish_diffs(ch.text, diff_result)
                            _raw_names = diff_result.characters_mentioned or []
                        else:
                            result = await polish_with_llm(ch.text)
                            _raw_names = result.characters_mentioned or []
                            polished = (result.polished_text or "").strip()
                            if not polished:
                                # 空响应：视为被拒（保留原文）
                                new_text, outcome = ch.text, "rejected"
                            elif polished == ch.text:
                                new_text, outcome = ch.text, "clean"
                            elif (
                                result.is_reasonable
                                and 0.5 <= len(polished) / max(len(ch.text), 1) <= 1.5
                            ):
                                new_text, outcome = polished, "changed"
                            else:
                                # 自评不合理（过度修改）或长度异常 → 保留原文
                                new_text, outcome = ch.text, "rejected"
                        # 名单规整：去空白、章内去重、保序（LLM 偶尔重复输出同一名字）
                        _seen: set[str] = set()
                        for _n in _raw_names:
                            _n = (_n or "").strip()
                            if _n and _n not in _seen:
                                _seen.add(_n)
                                ch_mentions.append(_n)
                    async with polish_lock:
                        # H-25：只要 LLM 返回了结构化结果（含 rejected——锚点失配
                        # 但 LLM 确实读过原文），名单就有效，与文本一起进 sidecar
                        if ch_mentions:
                            mention_map[str(ch.idx)] = ch_mentions
                        if outcome == "changed":
                            ch.text = new_text
                            polished_map[str(ch.idx)] = new_text
                            counters["changed"] += 1
                            _write_polish_sidecar()
                        elif outcome == "clean":
                            # LLM 认证原文无误：也记入 sidecar，续跑/重跑不再复检
                            # （rewrite 模式下旧实现不记录，重跑会再调一次 LLM 白验一遍）
                            polished_map[str(ch.idx)] = ch.text
                            counters["clean"] += 1
                            _write_polish_sidecar()
                        else:  # rejected
                            # 不进 sidecar —— 重跑 prepare 时该章会被补跑
                            counters["rejected"] += 1
                        await _polish_heartbeat_locked()
                except LLMQuotaExhaustedError:
                    # H-22：配额耗尽不是章节级失败——不计 failed（该章保持
                    # 未润色，重跑自动补跑），置位后整阶段立即收尾中止
                    if not quota_hit.is_set():
                        logger.warning(
                            f"[project_prepare] project_id={project_id[:8]}... "
                            f"polish ch {ch.idx + 1} 遇到 402 配额耗尽，"
                            f"本阶段剩余章节跳过，prepare 将中止（checkpoint 已保住）。"
                        )
                    quota_hit.set()
                    return
                except LLMContentRejectedError as e:
                    # H-26：422 内容审核拒绝（输入含敏感词）≠ 普通失败——同样的
                    # 文本重跑永远再被拒，把它归进「可补跑失败」会让用户每次重跑
                    # 都白烧几次注定失败的调用。记入 sidecar 拒绝集，重跑直接跳过。
                    async with polish_lock:
                        counters["content_rejected"] += 1
                        content_rejected_chapters.append(ch.idx + 1)
                        content_rejected_set.add(str(ch.idx))
                        _write_polish_sidecar()
                        await _polish_heartbeat_locked()
                    logger.warning(
                        f"[project_prepare] project_id={project_id[:8]}... "
                        f"polish ch {ch.idx + 1} 内容审核拒绝（422，保留原文，"
                        f"重跑不再尝试）: {e}"
                    )
                except Exception as e:
                    async with polish_lock:
                        counters["failed"] += 1
                        failed_chapters.append(ch.idx + 1)
                        await _polish_heartbeat_locked()
                    logger.warning(
                        f"[project_prepare] project_id={project_id[:8]}... "
                        f"polish ch {ch.idx + 1} 失败，保留原文: {type(e).__name__}: {e}"
                    )

            await asyncio.gather(*[_polish_one(ch) for ch in chapters])

            # H-22：配额中止前兜底落一次盘（幂等；changed/clean 已即时落过），
            # 保住已润色章的 checkpoint → 重跑只补未润色章
            _write_polish_sidecar()
            _raise_if_quota()

            changed_n = counters["changed"]
            reused_n = counters["reused"]
            clean_n = counters["clean"]
            rejected_n = counters["rejected"]
            failed_n = counters["failed"]
            content_rejected_n = counters["content_rejected"]
            # 并发完成顺序乱序，日志里按章号升序展示
            failed_chapters.sort()
            content_rejected_chapters.sort()
            # 收尾兜底落一次盘（changed/clean 章已即时落过，这里保证极端中断后也一致）
            _write_polish_sidecar()

            # 未润色章数必须显式透出：3 次重试全失败时该章会静默保留原文，
            # 用户以为开了纠错却拿到未纠错文本 —— 不写日志/进度就完全不可见。
            polish_elapsed_ms = int((_time.perf_counter() - polish_t0) * 1000)
            polish_summary = (
                f"[project_prepare] project_id={project_id[:8]}... polish done: "
                f"changed={changed_n} reused={reused_n} clean={clean_n} "
                f"rejected={rejected_n} failed={failed_n} "
                f"content_rejected={content_rejected_n} / total={len(chapters)} "
                f"ms={polish_elapsed_ms}"
            )
            if failed_n or content_rejected_n:
                parts = []
                if failed_n:
                    parts.append(
                        f"{failed_n} 章未润色、已保留原文（可补跑），章号={failed_chapters}"
                    )
                if content_rejected_n:
                    parts.append(
                        f"{content_rejected_n} 章内容审核拒绝、保留原文"
                        f"（重跑不会自动补跑），章号={content_rejected_chapters}"
                    )
                logger.warning(f"{polish_summary}（{'；'.join(parts)}）")
            else:
                logger.info(polish_summary)
            try:
                async with factory() as s:
                    p_prog = await s.get(Project, project_id)
                    if p_prog:
                        prog_p = _parse_progress(p_prog)
                        _stage_timing_touch(prog_p, "polish", end=True)
                        prog_p.update({
                            "polish_total": len(chapters),
                            "polish_changed_n": changed_n,
                            "polish_reused_n": reused_n,
                            "polish_clean_n": clean_n,
                            "polish_rejected_n": rejected_n,
                            "polish_failed_n": failed_n,
                            # H-26：审核拒绝章单独透出（不混进可补跑的 failed）
                            "polish_content_rejected_n": content_rejected_n,
                            "polish_content_rejected_chapters": content_rejected_chapters,
                            "updated_at": _fmt_time_now(),
                        })
                        _stamp_server_now(prog_p)
                        p_prog.progress_json = json.dumps(prog_p, ensure_ascii=False)
                        await s.commit()
            except Exception as e:
                logger.warning(
                    f"[project_prepare] 写 polish 进度失败（不影响识别）: "
                    f"{type(e).__name__}: {e}"
                )

        # 4. 全书角色识别（50k 切片串行 + checkpoint：逐片写入 progress_json，
        #    重跑 prepare_project 时跳过已完成切片）
        characters_t0 = _time.perf_counter()
        full_text = "\n".join(c.text for c in chapters)

        # 4a. 加载/初始化 checkpoint
        async def _read_progress() -> dict:
            async with factory() as sess:
                proj = await sess.get(Project, project_id)
                if not proj or not proj.progress_json:
                    return {"version": 1}
                try:
                    return json.loads(proj.progress_json)
                except Exception:
                    logger.warning(
                        f"[project_prepare] project_id={project_id[:8]}... "
                        f"progress_json 解析失败，当作空 checkpoint 从头开始"
                    )
                    return {"version": 1}

        async def _write_progress(partial: dict) -> None:
            partial["updated_at"] = _time.strftime("%Y-%m-%d %H:%M:%S")
            # H-13：每次写进度都刷服务器当前时刻（前端做时钟校准 + 阶段耗时实时跳动）
            _stamp_server_now(partial)
            async with factory() as sess:
                proj = await sess.get(Project, project_id)
                if proj:
                    proj.progress_json = json.dumps(partial, ensure_ascii=False)
                    await sess.commit()

        prog = await _read_progress()
        previous_fingerprint = prog.get("chapter_split_fingerprint")
        previous_chapter_count = prog.get("dialogue_total_chapters") or prog.get("polish_total")
        # 标题规则或源文本变化后，旧 chapter_idx / 角色片号不再对应新章节。
        # 润色 sidecar 自带同一指纹，此处同步使其他 checkpoint 失效。
        if ((previous_fingerprint and previous_fingerprint != chapter_split_fingerprint)
                or (not previous_fingerprint and previous_chapter_count
                    and int(previous_chapter_count) != len(chapters))):
            logger.info("[project_prepare] 章节指纹变化，重置角色/对白/音色 checkpoint")
            prog = {
                k: v for k, v in prog.items()
                if k in ("stage_timings", "polish_total", "polish_changed_n",
                         "polish_reused_n", "polish_clean_n", "polish_rejected_n",
                         "polish_failed_n", "polish_content_rejected_n",
                         "polish_content_rejected_chapters", "restart_count", "prev_error")
            }
            prog["version"] = 1
        prog["chapter_split_fingerprint"] = chapter_split_fingerprint
        # 4b. 角色识别（按「完整章节」装桶，逐桶 checkpoint + 单桶级异常不崩整体）
        char_slice_size = max(10000, int(settings.LLM_CHAR_EXTRACT_SLICE_SIZE) or 50000)

        # H-17：polish 汇总键必须跨过下方两个「重建 prog」的重置路径存活：
        # ① checkpoint 口径不兼容 → prog = {}；② fresh 起跑 → else 分支整体重建。
        # 不带走的话，polish 阶段末尾落库的 polish_total / polish_failed_n 等
        # 会被吞掉 —— 「哪些章没润色」对用户永久不可见（该字段就是为暴露
        # 失败章数才写的；H-17 测试发现的既有 regression）。
        _polish_summary_keep = {
            k: prog[k]
            for k in (
                "polish_total", "polish_changed_n", "polish_reused_n",
                "polish_clean_n", "polish_rejected_n", "polish_failed_n",
                # H-26：审核拒绝章同样要跨 prog 重建存活（UI 区分可补跑/不可补跑）
                "polish_content_rejected_n", "polish_content_rejected_chapters",
                # H-23：restart_count 必须跨过下面两条 prog 重建路径存活——
                # 它是恢复上限（PREPARE_RECOVERY_MAX_RESTARTS）的计数命脉；
                # 被吞掉的话崩溃循环里每次恢复都从 0 数起，上限永远到不了，
                # 「任务停了 token 还在烧」的死循环依旧无界。
                "restart_count",
                # H-28：prev_error（上次失败的归档，触发/恢复/配额重试时写入）
                # 同样要跨重建存活——fresh 重跑把它吞掉的话，用户在 UI 上
                # 永远看不到上一次为什么失败，「上次错误」一栏形同虚设。
                "prev_error",
            )
            if k in prog
        }

        # F-3：切片口径已由「字符偏移硬切」改为「按完整章节装桶」。旧库的 checkpoint
        # 记的是偏移片的序号，两者含义完全不同 —— 不重置的话，续跑会把「没跑过的桶」
        # 当成「已跑过的片」直接跳过，静默漏掉角色识别。仅在确实存在旧 checkpoint 时重置。
        char_slice_mode = prog.get("char_slice_mode")
        # H-13：重置 prog 前保留已发生的阶段计时（split / polish 在此之前已落库）
        _keep_timings = dict(prog.get("stage_timings") or {})
        if _char_checkpoint_incompatible(prog):
            logger.warning(
                f"[project_prepare] project_id={project_id[:8]}... 角色识别 checkpoint "
                f"口径不兼容（slice_mode={char_slice_mode!r}，当前={_CHAR_SLICE_MODE!r}）"
                f" → 重置该阶段，从头识别"
            )
            prog = {}
        prog["stage_timings"] = _keep_timings
        prog["char_slice_mode"] = _CHAR_SLICE_MODE

        # ---- H-25 方案一：角色名单优先消费润色顺带产出的「人物提及名单」----
        # 润色本来就逐句精读全文找错字，人物名单是零边际成本的副产品；名单
        # 存在润色 sidecar（与润色文本同指纹，源文件变化自动作废）。有名单的章
        # 不再切片扫描，角色识别从「60×50k 全文重读」退化为「名单聚合 + 小批量
        # 档案补全」；只有润色未覆盖的章（POLISH_ENABLED=False / 旧版 sidecar /
        # 润色异常失败章）才回退到原有的切片全量扫描，行为与旧版完全一致。
        polish_mentions: dict[int, list[str]] = {}
        try:
            from .polish import load_polish_sidecar_full
            _, _raw_mentions, _ = load_polish_sidecar_full(polish_sidecar_path, polish_src_fp)
            polish_mentions = {
                int(k): list(v)
                for k, v in (_raw_mentions or {}).items()
                if v
            }
        except Exception:
            polish_mentions = {}
        uncovered_chapters = [c for c in chapters if not polish_mentions.get(c.idx)]
        char_buckets = _bucket_chapters_by_chars(uncovered_chapters, char_slice_size)
        char_slices: list[tuple[int, str]] = [
            (i, b.text) for i, b in enumerate(char_buckets)
        ]
        # 切片 checkpoint 的口径现在还绑定「未覆盖章集合」：sidecar 跨次运行新增
        # 润色章后覆盖集变化，旧切片号指向的章集合不同 → 必须整体重置（否则
        # 续跑会把没跑过的桶当已跑过的片跳过，静默漏识别）。
        # 兼容：旧 checkpoint 无 char_bucket_chapters 键 —— 仅当未覆盖集=全部章
        # （无任何名单，如 POLISH_ENABLED=False）时才可用（与旧版口径一致）。
        _uncovered_key = [c.idx for c in uncovered_chapters]
        _all_key = [c.idx for c in chapters]
        _bucket_ckpt = prog.get("char_bucket_chapters")
        _bucket_ckpt_ok = (
            (_bucket_ckpt == _uncovered_key)
            if _bucket_ckpt is not None
            else (_uncovered_key == _all_key)
        )
        completed_slice_idxs: set[int] = set(prog.get("char_slice_completed", []))
        failed_slice_idxs: dict[str, dict] = dict(prog.get("char_failed_slices", {}) or {})
        char_raw_list: list[dict] = list(prog.get("char_extract_raw_list", []) or [])
        # 名单档案 checkpoint（与切片 checkpoint 同口径重置；命中时跨中断复用）
        mention_profiles_raw: list[dict] = list(prog.get("char_mention_profiles") or [])

        # 写总 slice 数，前端用 completed_n / total_n 做进度条
        prog["char_slice_total"] = len(char_slices)
        prog["char_slice_completed_n"] = len(completed_slice_idxs)
        prog["char_full_text_len"] = len(full_text)
        # H-3：char 阶段重建 prog 时保留本次估算（checkpoint 命中/不兼容重置两条路径都覆盖）
        prog["llm_estimate"] = llm_estimate
        # H-25：名单来源透出给前端（polish_mentions=纯名单聚合 / mixed=名单+未覆盖切片
        # 回退 / full_scan=无名单全量切片）+ 覆盖章数
        prog["char_source"] = (
            "polish_mentions" if not uncovered_chapters
            else "mixed" if polish_mentions
            else "full_scan"
        )
        prog["char_mention_covered_n"] = len(polish_mentions)
        await _write_progress(prog)

        if (prog.get("stage") in ("resume", "partial", "characters", "dedup", "dialogues", "instructions", "voice_recs", "done")
                and char_raw_list and _bucket_ckpt_ok):
            logger.info(
                f"[project_prepare] project_id={project_id[:8]}... "
                f"命中角色识别 checkpoint：已完成 {len(completed_slice_idxs)}/{len(char_slices)} 切片，"
                f"失败 {len(failed_slice_idxs)} 切片，名单档案 {len(mention_profiles_raw)} 个，"
                f"润色名单覆盖 {len(polish_mentions)}/{len(chapters)} 章"
            )
        else:
            # 从头开始，重置
            completed_slice_idxs = set()
            failed_slice_idxs = {}
            char_raw_list = []
            mention_profiles_raw = []
            prog = {
                "version": 1,
                "stage": "characters",
                # H-13：保留 split / polish 的阶段计时（fresh 起跑也会先经过 split）
                "stage_timings": _keep_timings,
                # 切片口径标记必须随 fresh prog 落库 —— 旧代码这里丢键，
                # 完整跑完一次后 progress_json 里没有 char_slice_mode，
                # 下次 prepare 必被误判「口径不兼容」而重置角色 checkpoint
                # （H-25 的名单档案跨次复用依赖它存活）。
                "char_slice_mode": _CHAR_SLICE_MODE,
                "chapter_split_fingerprint": chapter_split_fingerprint,
                "char_slice_total": len(char_slices),
                "char_slice_completed": [],
                "char_slice_completed_n": 0,
                "char_failed_slices": {},
                "char_extract_raw_list": [],
                # H-25：切片/名单档案 checkpoint 的口径绑定（见上方 _bucket_ckpt_ok）
                "char_bucket_chapters": _uncovered_key,
                "char_mention_profiles": [],
                "char_source": prog.get("char_source", "full_scan"),
                "char_mention_covered_n": len(polish_mentions),
                "char_full_text_len": len(full_text),
                "dialogue_completed_chapters": [],
                # H-3：全新起跑也要带上本次估算
                "llm_estimate": llm_estimate,
            }
            # H-17：带回 polish 汇总键（见上方 _polish_summary_keep 注释）
            prog.update(_polish_summary_keep)
            await _write_progress(prog)

        # H-13：characters 阶段计时起点（断点续跑命中 checkpoint 时 setdefault 不覆盖，
        # elapsed 保持「累计耗时」口径）
        _stage_timing_touch(prog, "characters")

        # 基底快照：checkpoint 里已有的旧数据（断点续跑时已完成片的角色），
        # 本轮新完成片的结果按 idx 升序追加其后，重建完整列表（不重复合并）
        char_base_raw: list[dict] = list(char_raw_list)
        characters_merged: list[Character] = [
            Character(**d) for d in char_raw_list
        ]
        char_extract_retries = max(0, int(getattr(settings, "CHAR_EXTRACT_RETRY_COUNT", 2) or 0))

        # H-11：角色识别切片并发化（此前逐片串行是 prepare 最大串行热点）。
        # - 窗口并发：CHAR_EXTRACT_CONCURRENCY（默认 4），实际并发还受全局 LLM sem
        #   约束（min(两者) 生效）——LLM_MAX_CONCURRENCY=1 时仍串行（安全阀）。
        # - 逐片 checkpoint 语义与串行版完全一致：每片成功/失败都写库，断点续跑 /
        #   失败补跑行为不变。
        # - 顺序确定性：本轮新完成的片按 slice_idx 升序合并进 char_raw_list /
        #   characters_merged（并发完成顺序乱序，但结果顺序与串行版一致，dedup
        #   输入确定 → 同一本书重跑结果一致）。
        char_concurrency = max(1, int(
            getattr(settings, "CHAR_EXTRACT_CONCURRENCY", 4) or 4
        ))
        char_slice_sem = asyncio.Semaphore(char_concurrency)
        char_prog_lock = asyncio.Lock()
        # 本轮新完成片的结果暂存（idx → dumps），checkpoint 时按 idx 排序生成 flat 列表
        char_raw_new_by_idx: dict[int, list[dict]] = {}

        async def _process_one_char_slice(slice_idx: int, slice_text: str) -> None:
            """单切片角色识别（含重试）。成功 → 暂存结果 + checkpoint；
            重试耗尽 → 记入 char_failed_slices（重跑 prepare 自动补跑）。"""
            # H-22：配额已命中 → 未起跑的切片静默跳过（不写 failed checkpoint，
            # 该片保持未完成态，重跑 prepare 自动补跑）
            if quota_hit.is_set():
                return
            _bucket = char_buckets[slice_idx]
            async with char_prog_lock:
                prog["stage"] = "characters"
                prog["char_current_slice"] = {
                    "idx": slice_idx,
                    # F-3：按章装桶后桶长不等，start/end 必须取桶自身记录的真实区间，
                    # 不能再按 slice_idx * char_slice_size 推算
                    "start": _bucket.start,
                    "end": _bucket.end,
                    "slice_len": len(slice_text),
                    "chapters_n": len(_bucket.chapter_idxs),
                    "chapter_range": [
                        _bucket.chapter_idxs[0],
                        _bucket.chapter_idxs[-1],
                    ] if _bucket.chapter_idxs else [],
                }
                await _write_progress(prog)

            # 单切片重试：默认 2 次（provider 层另有 3 次总兜底），
            # 仍失败则记入 char_failed_slices，后续重跑 prepare 可自动补跑
            last_slice_err: str | None = None
            r: list[Character] = []
            for attempt in range(char_extract_retries + 1):
                # H-22：重试间隙配额可能已命中 → 不再起跑，直接按"未完成"退出
                if attempt > 0 and quota_hit.is_set():
                    return
                try:
                    logger.info(
                        f"[project_prepare] project_id={project_id[:8]}... "
                        f"chars slice {slice_idx+1}/{len(char_slices)} chars={len(slice_text)} "
                        f"attempt={attempt+1}/{char_extract_retries+1} start"
                    )
                    async with char_slice_sem:
                        r = await extract_characters_with_llm(slice_text)
                    last_slice_err = None
                    break
                except LLMQuotaExhaustedError:
                    # H-22：配额耗尽不算切片失败（不写 failed checkpoint），
                    # 置位后本片按"未完成"退出，重跑 prepare 自动补跑
                    if not quota_hit.is_set():
                        logger.warning(
                            f"[project_prepare] project_id={project_id[:8]}... "
                            f"chars slice {slice_idx+1}/{len(char_slices)} 遇到 402 配额耗尽，"
                            f"剩余切片跳过，prepare 将中止（checkpoint 已保住）。"
                        )
                    quota_hit.set()
                    return
                except LLMContentRejectedError as e:
                    # H-24：422 内容审核拒绝是确定性的（同一段原文重发必然再 422）
                    # —— 不再服务层重试（旧实现 2 次服务重试 × 3 次 provider 重试
                    # = 最多 9 次 50k 字符级调用全白烧）。直接记 failed 切片收口，
                    # 重跑 prepare 时可补跑（届时若仍 422 会同样快速失败）。
                    last_slice_err = f"LLMContentRejected: {e}"
                    logger.warning(
                        f"[project_prepare] project_id={project_id[:8]}... "
                        f"chars slice {slice_idx+1}/{len(char_slices)} 内容审核拒绝（422），"
                        f"跳过重试，记为失败切片待重跑补跑。"
                    )
                    async with char_prog_lock:
                        failed_slice_idxs[str(slice_idx)] = {
                            "slice_idx": int(slice_idx),
                            "slice_len": len(slice_text),
                            "retries": attempt + 1,
                            "last_err": last_slice_err,
                        }
                        prog["char_failed_slices"] = failed_slice_idxs
                        await _write_progress(prog)
                    return
                except Exception as e:
                    last_slice_err = f"{type(e).__name__}: {e}"
                    logger.warning(
                        f"[project_prepare] project_id={project_id[:8]}... "
                        f"chars slice {slice_idx+1}/{len(char_slices)} attempt={attempt+1} "
                        f"FAIL: {last_slice_err}"
                    )
                    # 每次失败都记 checkpoint，前端可看到当前哪片在失败重试
                    async with char_prog_lock:
                        failed_slice_idxs[str(slice_idx)] = {
                            "slice_idx": int(slice_idx),
                            "slice_len": len(slice_text),
                            "retries": attempt + 1,
                            "last_err": last_slice_err,
                        }
                        prog["char_failed_slices"] = failed_slice_idxs
                        await _write_progress(prog)

            async with char_prog_lock:
                if last_slice_err is not None:
                    # 重试耗尽：这片角色识别跳过，不写 char_slice_completed，
                    # 保留在 failed_slices 里；重跑 prepare 时会自动重试该切片
                    logger.error(
                        f"[project_prepare] project_id={project_id[:8]}... "
                        f"chars slice {slice_idx+1}/{len(char_slices)} 全部重试耗尽仍失败，"
                        f"暂时跳过该切片，重跑 prepare 会自动补跑。"
                    )
                    return
                # 该切片成功：从 failed 集合里移除，暂存结果并写 checkpoint
                failed_slice_idxs.pop(str(slice_idx), None)
                char_raw_new_by_idx[slice_idx] = [c.model_dump() for c in r]
                completed_slice_idxs.add(slice_idx)
                # 顺序确定性：完整列表 = 基底 + 本轮已完成片按 idx 升序（重建，不重复）
                char_raw_list[:] = char_base_raw + [
                    d
                    for i in sorted(char_raw_new_by_idx)
                    for d in char_raw_new_by_idx[i]
                ]
                characters_merged[:] = [Character(**d) for d in char_raw_list]
                prog["char_slice_completed"] = sorted(completed_slice_idxs)
                prog["char_slice_completed_n"] = len(completed_slice_idxs)
                prog["char_extract_raw_list"] = char_raw_list
                prog["char_failed_slices"] = failed_slice_idxs
                await _write_progress(prog)
                logger.info(
                    f"[project_prepare] project_id={project_id[:8]}... "
                    f"chars slice {slice_idx+1}/{len(char_slices)} done "
                    f"extracted={len(r)} cum_unique_chars={len({c.name for c in characters_merged})}"
                )

        pending_char_slices = [
            (slice_idx, slice_text)
            for slice_idx, slice_text in char_slices
            if slice_idx not in completed_slice_idxs
        ]
        for slice_idx, _text in char_slices:
            if slice_idx in completed_slice_idxs:
                logger.info(
                    f"[project_prepare] project_id={project_id[:8]}... "
                    f"chars slice {slice_idx+1}/{len(char_slices)} 跳过（checkpoint）"
                )
        if pending_char_slices:
            await asyncio.gather(
                *[_process_one_char_slice(i, t) for i, t in pending_char_slices]
            )
            # 全部片跑完：清掉「正在处理」标记（并发下逐片 pop 会互相打架，收尾统一清）
            async with char_prog_lock:
                prog.pop("char_current_slice", None)
                await _write_progress(prog)
            # H-22：配额耗尽 → 中止 prepare（已完成切片 checkpoint 已保住，
            # 重跑只补未完成片）
            _raise_if_quota()

        # ---- H-25 方案一：聚合润色名单 → 给「未被切片覆盖」的名字补档案 ----
        # 名单按章去重后统计「出现章数」（频次给档案 LLM 做重要性参考）；
        # 切片已产出同名角色的不再补（切片看过正文，档案质量更高）。
        # 名单档案 checkpoint 命中（同一覆盖集的中断续跑）则直接复用不重调。
        if polish_mentions:
            from collections import Counter as _Counter
            _name_ch_cnt: "_Counter[str]" = _Counter()
            for _names in polish_mentions.values():
                for _n in set(_names):
                    _name_ch_cnt[_n] += 1
            if not mention_profiles_raw and _name_ch_cnt:
                _slice_names = {d.get("name") for d in char_raw_list}
                _pending_profiles = [
                    (n, cnt) for n, cnt in _name_ch_cnt.most_common()
                    if n not in _slice_names
                ]
                if _pending_profiles:
                    logger.info(
                        f"[project_prepare] project_id={project_id[:8]}... "
                        f"润色名单聚合：覆盖 {len(polish_mentions)}/{len(chapters)} 章、"
                        f"去重 {len(_name_ch_cnt)} 名，其中 {len(_pending_profiles)} 名需补档案"
                        f"（其余已由切片扫描产出）"
                    )
                    try:
                        _profiled = await build_profiles_from_mentions_with_llm(_pending_profiles)
                        mention_profiles_raw = [c.model_dump() for c in _profiled]
                        prog["char_mention_profiles"] = mention_profiles_raw
                        await _write_progress(prog)
                    except LLMQuotaExhaustedError:
                        # 配额中止语义：不把「档案缺失」当成功 checkpoint 写下去
                        quota_hit.set()
                        _raise_if_quota()
                    except LLMContentRejectedError as e:
                        # 名单 prompt 只有名字，422 几乎不可能；真发生也按跳过处理
                        logger.warning(
                            f"[project_prepare] project_id={project_id[:8]}... "
                            f"名单档案补全被内容审核拒绝（422），{len(_pending_profiles)} 名跳过"
                            f"（对白开放词表兜底）：{e}"
                        )
                    except Exception as e:
                        logger.warning(
                            f"[project_prepare] project_id={project_id[:8]}... "
                            f"名单档案补全失败，{len(_pending_profiles)} 名跳过"
                            f"（对白开放词表兜底，不影响 prepare）：{type(e).__name__}: {e}"
                        )
            # 名单档案并入 raw 列表（顺序确定性：切片结果在前、档案按频次序在后；
            # 双保险去重：checkpoint 复用路径下 _pending_profiles 的过滤不重算）
            if mention_profiles_raw:
                _existing = {d.get("name") for d in char_raw_list}
                char_raw_list[:] = list(char_raw_list) + [
                    d for d in mention_profiles_raw
                    if d.get("name") and d["name"] not in _existing
                ]
                characters_merged[:] = [Character(**d) for d in char_raw_list]
                prog["char_extract_raw_list"] = char_raw_list

        # H-13：characters 阶段结束（含全部命中 checkpoint 直接跳过的情形；
        # setdefault 保历史起点 → elapsed 为该阶段累计耗时）
        _stage_timing_touch(prog, "characters", end=True)

        # 角色识别切片循环结束：若有失败切片，输出汇总 WARNING 便于排查
        if len(failed_slice_idxs) > 0:
            logger.warning(
                f"[project_prepare] project_id={project_id[:8]}... "
                f"角色识别阶段完成，但 {len(failed_slice_idxs)}/{len(char_slices)} 切片失败已跳过，"
                f"重跑 prepare 会自动补跑这些切片。"
            )

        # 散文/诗集/非虚构作品可能没有任何角色，旁白仍可正常合成。
        if not characters_merged and failed_slice_idxs:
            raise RuntimeError("角色识别切片全部失败，无法判断这是无角色书籍；请补跑失败切片")
        if not characters_merged:
            logger.info("[project_prepare] 未识别到角色，按纯旁白书籍继续")

        logger.info(
            f"[project_prepare] project_id={project_id[:8]}... "
            f"characters={len(characters_merged)} ms={int((_time.perf_counter()-characters_t0)*1000)}"
        )

        # 4c. dedup（完成后 checkpoint 跳到 dedup=done）
        # H-13：dedup 阶段计时（命中 checkpoint 则 start+end 同刻，elapsed≈0）
        dedup_t0 = _time.perf_counter()
        _stage_timing_touch(prog, "dedup")
        if prog.get("stage") in ("resume", "partial", "dedup", "dialogues", "instructions", "voice_recs", "done") and prog.get("dedup_done"):
            name_map: dict[str, str] = dict(prog.get("name_map", {}) or {})
            characters = [Character(**d) for d in prog.get("deduped_characters", []) or []]
            if not name_map:
                name_map = {c.name: c.name for c in characters}
            _stage_timing_touch(prog, "dedup", end=True)
            logger.info(
                f"[project_prepare] project_id={project_id[:8]}... "
                f"命中角色 dedup checkpoint：characters={len(characters)}"
            )
        else:
            if len(characters_merged) >= 2:
                names = [c.name for c in characters_merged]
                # dedup 不再传全文：原实现把 142 万字全文塞给 M2.x（204800 上下文）
                # 直接 HTTP 400；且全文对 dedup 无信息增益，靠名字字符串本身判断即可
                try:
                    dedup_results = await deduplicate_characters_with_llm(names)
                    characters, name_map = apply_dedup(characters_merged, dedup_results)
                except LLMQuotaExhaustedError:
                    raise
                except LLMContentRejectedError as e:
                    # 422 内容审核拒绝是确定性的：长书角色名单巨大时偶发。不能因此
                    # 打断整个 prepare（《仙途遗祸》即因这类异常变成 failed、章节全丢）。
                    # 降级：放弃去重，直接用合并前角色表继续（宁可不合并，不失败）。
                    logger.warning(
                        f"[project_prepare] project_id={project_id[:8]}... "
                        f"角色去重被内容审核拒绝（422），跳过去重继续：{e}"
                    )
                    characters = characters_merged
                    name_map = {c.name: c.name for c in characters}
                except Exception as e:
                    # 去重失败同理不致命：保留合并前角色表，后续仍可归属/合成。
                    logger.warning(
                        f"[project_prepare] project_id={project_id[:8]}... "
                        f"角色去重失败（{type(e).__name__}），跳过去重继续：{e}"
                    )
                    characters = characters_merged
                    name_map = {c.name: c.name for c in characters}
            else:
                characters = characters_merged
                name_map = {c.name: c.name for c in characters}
            prog["stage"] = "dedup"
            prog["dedup_done"] = True
            prog["deduped_characters"] = [c.model_dump() for c in characters]
            prog["name_map"] = name_map
            _stage_timing_touch(prog, "dedup", end=True)
            await _write_progress(prog)
        logger.info(
            f"[project_prepare] project_id={project_id[:8]}... "
            f"dedup characters={len(characters)} ms={int((_time.perf_counter()-dedup_t0)*1000)}"
        )

        # 5. 对白归属：14 章/批批量 + DIALOGUE_BATCH_CONCURRENCY 并发跑批，
        #    checkpoint 按章节记 dialogue_completed_chapters，重跑跳过已完成章节。
        pt = _time.perf_counter()
        batch_chapters_n = max(1, int(settings.DIALOGUE_BATCH_CHAPTERS) if hasattr(settings, "DIALOGUE_BATCH_CHAPTERS") else 14)
        batch_concurrency = max(1, int(settings.DIALOGUE_BATCH_CONCURRENCY) if hasattr(settings, "DIALOGUE_BATCH_CONCURRENCY") else 2)

        completed_ch_idxs: set[int] = set(prog.get("dialogue_completed_chapters", []))
        # 从 checkpoint 里读单章级别的 attrs 缓存（按 chapter_idx 存序列化 JSON）
        chapter_attrs_cache: dict[int, list] = {}
        raw_cache = prog.get("dialogue_attrs_by_chapter_json", {}) or {}
        if isinstance(raw_cache, dict):
            for k, v in raw_cache.items():
                try:
                    chapter_attrs_cache[int(k)] = v
                except Exception:
                    pass

        all_attrs_per_chapter: list[list] = [[] for _ in chapters]
        total_dialogues = 0

        # 对白阶段开始：写总章数/总批数到 progress，前端能直接算进度条
        prog["dialogue_total_chapters"] = len(chapters)
        prog["dialogue_completed_chapters_count"] = len(completed_ch_idxs)
        # H-13：dialogues 阶段计时起点
        _stage_timing_touch(prog, "dialogues")
        await _write_progress(prog)

        # 5a. 先把已完成章节的缓存填入
        for ch_idx in sorted(completed_ch_idxs):
            if 0 <= ch_idx < len(all_attrs_per_chapter):
                cached = chapter_attrs_cache.get(ch_idx)
                if cached:
                    try:
                        # 缓存里存的是 dict list，转回 DialogueAttribution-like dict（这里直接用就行，因为写 DB 只取字段）
                        all_attrs_per_chapter[ch_idx] = cached
                        total_dialogues += len(cached)
                    except Exception:
                        all_attrs_per_chapter[ch_idx] = []
                logger.info(
                    f"[project_prepare] project_id={project_id[:8]}... "
                    f"dialogue_attr chapter={ch_idx+1}/{len(chapters)} 跳过（checkpoint）"
                )

        # 历史空结果若与章内明显对白线索冲突，应重新识别，不能永久跳过。
        from .dialogue import _has_likely_dialogue
        for ch_idx in list(completed_ch_idxs):
            if (0 <= ch_idx < len(chapters)
                    and not chapter_attrs_cache.get(ch_idx)
                    and _has_likely_dialogue(chapters[ch_idx].text)):
                completed_ch_idxs.remove(ch_idx)
                chapter_attrs_cache.pop(ch_idx, None)
                logger.warning("[project_prepare] chapter=%s 历史空对白可疑，已加入补跑", ch_idx + 1)

        # 5b. 未完成章节按章数和总字符数双重上限切批。
        pending_chapters: list[tuple[int, str]] = []
        for ch in chapters:
            if ch.idx in completed_ch_idxs:
                continue
            # 当前归属器只标注带引号的对白；无引号正文无需付费调用模型。
            if not any(mark in ch.text for mark in ('“', '「', '『', '"')):
                completed_ch_idxs.add(ch.idx)
                chapter_attrs_cache[ch.idx] = []
            else:
                pending_chapters.append((ch.idx, ch.text))
        batch_char_cap = max(1000, int(settings.DIALOGUE_BATCH_MAX_CHARS))
        batches: list[list[tuple[int, str]]] = []
        for item in pending_chapters:
            if (not batches or len(batches[-1]) >= batch_chapters_n
                    or sum(len(t) for _, t in batches[-1]) + len(item[1]) > batch_char_cap):
                batches.append([])
            batches[-1].append(item)

        # 并发 semaphore 限制批并发（provider 层另有全局 LLM semaphore 兜底串行）
        dialogue_batch_sem = asyncio.Semaphore(batch_concurrency)
        # progress 写 DB / 改 prog dict 必须串行：多个批同时改 prog 会互相覆盖
        # （如批A写 dialogue_completed_chapters=[0..13]，批B写[14..27]，不加锁的话
        #  as_completed 里会同时读-改-写 prog，出现 lost update）
        progress_write_lock = asyncio.Lock()
        # 对白归属业务层重试（默认 DIALOGUE_BATCH_RETRY_COUNT=2，provider 层另有 3 次兜底）
        dialogue_batch_retries = max(0, int(
            getattr(settings, "DIALOGUE_BATCH_RETRY_COUNT", 2) or 0
        ))
        # 失败批 checkpoint：记录 {batch_idx: {"last_err": "...", "retries": N}}
        # H-24：拆分子批用字符串 key（"0L"/"0R"…）与整批 key 区分
        failed_batches_by_idx: dict[int | str, dict] = {}

        async def _process_one_batch(
            batch: list[tuple[int, str]], batch_idx: int, *,
            _fail_key: int | str | None = None, _depth: int = 0,
        ) -> tuple[int, list[tuple[int, list]] | None, str | None]:
            """
            返回：
              (batch_idx, list[(ch_idx, attrs_dict_list)] 或 None, err_msg 或 None)
            - 成功：err_msg=None，第二项非 None
            - 重试耗尽仍失败：第二项为 None，err_msg 有内容，调用方写入 failed_batches checkpoint
            - H-24 对半拆分兜底：重试耗尽且 len(batch)>2 时拆成两半递归处理。
              部分成功 → 只返回成功的章节（失败半边已用独立 key 写入 failed
              checkpoint，对应章保持 pending，重跑自动补跑）；全部失败才返回 None。
              失败与批体积强相关（200k+ 字符 prompt 是 600s ReadTimeout /
              系统性校验错的直接诱因），14 章全废的批拆成 7+7 往往一次就过。
            - _fail_key：failed checkpoint 的 dict key。拆分出的子批用
              f"{父key}L"/f"{父key}R"（避免与父 key 冲突——父批部分成功时
              调用方会 pop 父 key，子 key 的失败记录必须独立存活）。
            - _depth：拆分深度，len(batch)<=2 不再拆（最多 log2(14)≈4 层，
              防御性上限）。
            """
            fail_key = batch_idx if _fail_key is None else _fail_key
            last_err: str | None = None
            for attempt in range(dialogue_batch_retries + 1):
                # H-22：配额已命中 → 未起跑/待重试的批静默退出（不写 failed
                # checkpoint；对应章保持未完成，重跑自动补跑）
                if quota_hit.is_set():
                    return batch_idx, None, "quota_exhausted: 配额耗尽跳过"
                try:
                    async with dialogue_batch_sem:
                        logger.info(
                            f"[project_prepare] project_id={project_id[:8]}... "
                            f"dialogue batch {batch_idx+1}/{len(batches)} chapters="
                            f"{[c[0]+1 for c in batch]} attempt={attempt+1}/"
                            f"{dialogue_batch_retries+1} start"
                        )
                        results = await attribute_dialogues_batch_with_llm(batch, characters)
                    resp_by_idx = {r.chapter_idx: r.dialogues for r in results}
                    returned = set(resp_by_idx)
                    missing = {idx for idx, _ in batch} - returned
                    if missing:
                        # M1：LLM 整章漏返回时不再让整批失败——用确定性引号区间
                        # 兜底补全（漏掉的引号句/连续引号都能回收），保证「不漏台词」。
                        logger.warning(
                            f"[project_prepare] project_id={project_id[:8]}... "
                            f"dialogue 批 {batch_idx+1} LLM 未返回章 {sorted(missing)}，"
                            f"用引号区间兜底补全"
                        )
                    known_names = {c.name for c in characters}
                    out: list[tuple[int, list]] = []
                    for ch_idx_b, ch_text_b in batch:
                        attrs0 = resp_by_idx.get(ch_idx_b, [])
                        # M1：按确定性引号区间补全/校正（锚点精确、不漏、不重复）
                        completed = complete_dialogues_with_quotes(ch_text_b, attrs0, known_names)
                        for a in completed:
                            a.speaker = name_map.get(a.speaker, a.speaker)
                        out.append((ch_idx_b, [a.model_dump() for a in completed]))
                    # Phase2：本批对白立即落库（章级增量持久化）。长书中途失败时，
                    # 已完成批次的对白已进 project_dialogues → 可部分构建/断点续跑。
                    try:
                        async with factory() as _ps:
                            for _ci, _attrs in out:
                                await _replace_chapter_dialogues(_ps, project_id, _ci, _attrs)
                                await _ps.commit()
                    except Exception as _pe:
                        logger.warning(
                            f"[project_prepare] project_id={project_id[:8]}... "
                            f"增量落盘对白失败（不影响识别）：{type(_pe).__name__}: {_pe}"
                        )
                    return batch_idx, out, None
                except LLMQuotaExhaustedError:
                    # H-22：配额耗尽不算批失败（failed checkpoint 由中止语义
                    # 取代），置位后本批静默退出，gather 后统一中止 prepare
                    if not quota_hit.is_set():
                        logger.warning(
                            f"[project_prepare] project_id={project_id[:8]}... "
                            f"dialogue batch {batch_idx+1}/{len(batches)} 遇到 402 配额耗尽，"
                            f"剩余批跳过，prepare 将中止（checkpoint 已保住）。"
                        )
                    quota_hit.set()
                    return batch_idx, None, "quota_exhausted: 配额耗尽跳过"
                except Exception as e:
                    last_err = f"{type(e).__name__}: {str(e)[:500]}"
                    logger.warning(
                        f"[project_prepare] project_id={project_id[:8]}... "
                        f"dialogue batch {batch_idx+1}/{len(batches)} attempt={attempt+1} "
                        f"FAIL: {last_err}"
                    )
                    # 失败先记一次 checkpoint，让用户/前端看到失败批
                    async with progress_write_lock:
                        failed_batches_by_idx[fail_key] = {
                            "retries": attempt + 1,
                            "last_err": last_err,
                            "chapters": [int(c[0]) for c in batch],
                        }
                        prog["dialogue_failed_batches"] = {
                            str(k): v for k, v in failed_batches_by_idx.items()
                        }
                        prog["dialogue_completed_chapters"] = sorted(completed_ch_idxs)
                        prog["dialogue_attrs_by_chapter_json"] = chapter_attrs_cache
                        await _write_progress(prog)
            # H-24：重试耗尽 → 对半拆分兜底（quota 命中时保持静默退出语义，不拆）
            if len(batch) > 2 and not quota_hit.is_set():
                mid = len(batch) // 2
                halves = [batch[:mid], batch[mid:]]
                logger.warning(
                    f"[project_prepare] project_id={project_id[:8]}... "
                    f"dialogue batch {batch_idx+1}/{len(batches)} 重试耗尽，"
                    f"对半拆分兜底：{len(batch)} 章 → "
                    f"{len(halves[0])}+{len(halves[1])} 递归处理"
                )
                half_results = await asyncio.gather(*[
                    _process_one_batch(
                        h, batch_idx,
                        _fail_key=f"{fail_key}{'L' if i == 0 else 'R'}",
                        _depth=_depth + 1,
                    )
                    for i, h in enumerate(halves)
                ])
                salvage: list[tuple[int, list]] = []
                for _, h_out, _h_err in half_results:
                    if h_out:
                        salvage.extend(h_out)
                if salvage:
                    # 部分成功：返回成功章节（err=None 走调用方成功分支）；
                    # 失败半边的 checkpoint（独立 key）原样保留，
                    # 其章节不在 completed_ch_idxs 里，重跑自动补跑。
                    logger.warning(
                        f"[project_prepare] project_id={project_id[:8]}... "
                        f"dialogue batch {batch_idx+1}/{len(batches)} 拆分后部分拯救："
                        f"{len(salvage)}/{len(batch)} 章成功"
                    )
                    return batch_idx, salvage, None
                # 两半全失败：清掉子 key 避免与父 key 重复计数（父 key 记录仍在）
                async with progress_write_lock:
                    failed_batches_by_idx.pop(f"{fail_key}L", None)
                    failed_batches_by_idx.pop(f"{fail_key}R", None)
                    prog["dialogue_failed_batches"] = {
                        str(k): v for k, v in failed_batches_by_idx.items()
                    }
                    await _write_progress(prog)
            # 所有重试都失败（含拆分后仍全失败）
            logger.error(
                f"[project_prepare] project_id={project_id[:8]}... "
                f"dialogue batch {batch_idx+1}/{len(batches)} 全部重试耗尽，仍失败。"
                f"后续 prepare 重跑会重跑该批。"
            )
            return batch_idx, None, last_err

        if batches:
            batch_tasks = [
                asyncio.create_task(_process_one_batch(b, i))
                for i, b in enumerate(batches)
            ]
            # 全部批跑完再汇总（避免中途 checkpoint 与最终状态不一致影响后续 dedup）
            all_batch_results: list[tuple[int, list[tuple[int, list]] | None, str | None]] = (
                await asyncio.gather(*batch_tasks, return_exceptions=False)
            )
            # 写结果（串行，避免并发覆盖 prog dict）
            async with progress_write_lock:
                for batch_idx, batch_results, err in all_batch_results:
                    if batch_results is None:
                        # 该批失败，保留到 failed_batches，后续 prepare 重跑
                        failed_batches_by_idx.setdefault(batch_idx, {})
                        failed_batches_by_idx[batch_idx]["retries_exhausted"] = True
                        failed_batches_by_idx[batch_idx]["last_err"] = (
                            err or failed_batches_by_idx[batch_idx].get("last_err") or "unknown"
                        )
                        continue
                    # 成功：合并 per-chapter attrs
                    for ch_idx, attrs_dicts in batch_results:
                        if 0 <= ch_idx < len(all_attrs_per_chapter):
                            all_attrs_per_chapter[ch_idx] = attrs_dicts
                        completed_ch_idxs.add(ch_idx)
                        chapter_attrs_cache[ch_idx] = attrs_dicts
                        total_dialogues += len(attrs_dicts)
                        logger.info(
                            f"[project_prepare] project_id={project_id[:8]}... "
                            f"dialogue_attr chapter={ch_idx+1}/{len(chapters)} "
                            f"this_dialogues={len(attrs_dicts)} cum={total_dialogues}"
                        )
                    # 该批成功就从失败集合里移除（支持重跑 prepare 时补跑失败批）
                    failed_batches_by_idx.pop(batch_idx, None)
                # 统一写一次 checkpoint
                prog["stage"] = "dialogues"
                prog["dialogue_completed_chapters"] = sorted(completed_ch_idxs)
                prog["dialogue_completed_chapters_count"] = len(completed_ch_idxs)
                prog["dialogue_total_chapters"] = len(chapters)
                prog["dialogue_attrs_by_chapter_json"] = chapter_attrs_cache
                prog["dialogue_failed_batches"] = {
                    str(k): v for k, v in failed_batches_by_idx.items()
                }
                prog["dialogue_total_batches"] = len(batches)
                prog["dialogue_failed_batch_count"] = len(failed_batches_by_idx)
                prog["dialogue_completed_batches_count"] = (
                    len(batches) - len(failed_batches_by_idx)
                )
                prog["dialogue_total_dialogues"] = total_dialogues
                await _write_progress(prog)

            if failed_batches_by_idx:
                logger.warning(
                    f"[project_prepare] project_id={project_id[:8]}... "
                    f"对白归属完成但有 {len(failed_batches_by_idx)}/{len(batches)} 批仍失败。"
                    f"重跑 prepare 可自动重跑这些失败批。"
                )

        # H-22：配额耗尽 → 中止 prepare（已完成章节 checkpoint 已保住，
        # 重跑只补未完成章）。放在 checkpoint 写库之后，确保不丢。
        _raise_if_quota()

        # H-13：dialogues 阶段结束（含 batches 为空、全部命中 checkpoint 的情形）
        _stage_timing_touch(prog, "dialogues", end=True)
        logger.info(
            f"[project_prepare] project_id={project_id[:8]}... "
            f"dialogue_attr done total_dialogues={total_dialogues} "
            f"ms={int((_time.perf_counter()-pt)*1000)}"
        )

        # 5.5 逐段语音指令（豆包 2.0 的 context_texts）：对白归属完成后、音色推荐前
        # - 用 LLM 为每句对白生成「情绪 + 语气 + 节奏 + 音色质感」的自然语言指令，参与逐段合成
        # - checkpoint：完成后写 instructions_done + instructions_raw（"chapter:segment" → 指令），
        #   重跑 prepare 命中则跳过、不再调 LLM（口径与对白归属/音色推荐一致）
        # - 批级失败不致命（service 内整批按空串）；VOICE_INSTRUCTION_ENABLED=False 时整段跳过且不调 LLM
        pt = _time.perf_counter()
        # H-13：instructions 阶段计时（命中 checkpoint / 整段跳过则 start+end 同刻）
        _stage_timing_touch(prog, "instructions")
        instruction_map: dict[tuple[int, int], str] = {}
        emotion_map: dict[tuple[int, int], str] = {}
        from ..core.config import get_active
        active_tts = get_active("tts")[0] or "doubao"
        _emotion_enabled = bool(getattr(settings, "DIALOGUE_EMOTION_ENABLED", True)) and active_tts == "minimax"
        _instruction_enabled = bool(getattr(settings, "VOICE_INSTRUCTION_ENABLED", True)) and active_tts != "minimax"
        _ck_ok = (
            prog.get("stage") in ("resume", "partial", "instructions", "voice_recs", "done")
            and prog.get("instructions_done")
            and prog.get("instructions_provider") in (None, active_tts)
        )
        # 旧版 minimax 项目曾把「跳过指令」写成 instructions_done=True 的空 checkpoint：
        # 现在启用逐段情绪后必须识别为「未生成」并重跑，否则情绪永远是空。
        if _ck_ok and _emotion_enabled and total_dialogues > 0 and not (prog.get("emotion_raw") or {}):
            _ck_ok = False

        def _load_kv(raw) -> dict[tuple[int, int], str]:
            out: dict[tuple[int, int], str] = {}
            if isinstance(raw, dict):
                for k, v in raw.items():
                    try:
                        ch_s, seg_s = str(k).split(":", 1)
                        out[(int(ch_s), int(seg_s))] = str(v or "")
                    except Exception:
                        continue
            elif isinstance(raw, list):
                for item in raw:
                    try:
                        out[(int(item["chapter_idx"]), int(item["segment_index"]))] = str(
                            item.get("instruction") or item.get("emotion") or ""
                        )
                    except Exception:
                        continue
            return out

        if _ck_ok:
            instruction_map = _load_kv(prog.get("instructions_raw", {}))
            emotion_map = _load_kv(prog.get("emotion_raw", {}))
            logger.info(
                f"[project_prepare] project_id={project_id[:8]}... "
                f"命中逐段语气 checkpoint：instructions={len(instruction_map)} "
                f"emotions={len(emotion_map)}"
            )
        elif _emotion_enabled or _instruction_enabled:
            # all_attrs_per_chapter 按章下标 = ch.idx 排列，逐段下标即落库用的 segment_index
            dialogues_for_instr: dict[int, list] = {
                ch_idx: attrs
                for ch_idx, attrs in enumerate(all_attrs_per_chapter)
                if attrs
            }
            if _emotion_enabled:
                try:
                    from .dialogue_style import generate_dialogue_emotions
                    emotion_map = await generate_dialogue_emotions(
                        chapters, dialogues_for_instr, characters
                    )
                except LLMQuotaExhaustedError:
                    raise
                except Exception as e:
                    logger.warning(
                        f"[project_prepare] project_id={project_id[:8]}... "
                        f"dialogue_emotion failed: {type(e).__name__}: {e}"
                    )
                    emotion_map = {}
            if _instruction_enabled:
                try:
                    instruction_map = await generate_dialogue_instructions(
                        chapters, dialogues_for_instr, characters
                    )
                except LLMQuotaExhaustedError:
                    raise
                except Exception as e:
                    logger.warning(
                        f"[project_prepare] project_id={project_id[:8]}... "
                        f"voice_instruction failed: {type(e).__name__}: {e}"
                    )
                    instruction_map = {}
            prog["stage"] = "instructions"
            prog["instructions_done"] = True
            prog["instructions_provider"] = active_tts
            prog["instructions_raw"] = {
                f"{k[0]}:{k[1]}": v for k, v in instruction_map.items()
            }
            prog["emotion_raw"] = {
                f"{k[0]}:{k[1]}": v for k, v in emotion_map.items()
            }
            await _write_progress(prog)
        else:
            logger.info(
                f"[project_prepare] project_id={project_id[:8]}... "
                f"逐段语气生成关闭（TTS={active_tts}），按空串落库"
            )
            prog["stage"] = "instructions"
            prog["instructions_done"] = True
            prog["instructions_provider"] = active_tts
            prog["instructions_raw"] = {}
            prog["emotion_raw"] = {}
            await _write_progress(prog)
        # H-13：instructions 阶段结束
        _stage_timing_touch(prog, "instructions", end=True)
        logger.info(
            f"[project_prepare] project_id={project_id[:8]}... "
            f"instructions={len(instruction_map)} emotions={len(emotion_map)} "
            f"non_calm={sum(1 for v in emotion_map.values() if v and v != 'calm')} "
            f"ms={int((_time.perf_counter()-pt)*1000)}"
        )

        # Phase2：把逐段情绪/指令**按章写回已落盘的对白行**。这样即便后续
        # （书籍资料/音色推荐/收尾持久化）失败，已落盘章也带着情绪可部分构建，
        # 而不是回落到默认 calm。
        if instruction_map or emotion_map:
            try:
                async with factory() as _ss:
                    for _ch in chapters:
                        _attrs = (
                            all_attrs_per_chapter[_ch.idx]
                            if 0 <= _ch.idx < len(all_attrs_per_chapter) else []
                        )
                        if not _attrs:
                            continue
                        await _replace_chapter_dialogues(
                            _ss, project_id, _ch.idx, _attrs,
                            instruction_map=instruction_map, emotion_map=emotion_map,
                        )
                        # 逐章提交：避免一次长事务持有 SQLite 写锁，阻塞小说用量等并发写入
                        await _ss.commit()
                logger.info(
                    f"[project_prepare] project_id={project_id[:8]}... "
                    f"逐章写回情绪/指令完成 chapters={len(chapters)}"
                )
            except Exception as _we:
                logger.warning(
                    f"[project_prepare] project_id={project_id[:8]}... "
                    f"逐章写回情绪/指令失败（收尾会再写一次）：{type(_we).__name__}: {_we}"
                )

        # 6. 书籍资料和旁白先于角色音色推荐落库，推荐器才能排除旁白专用音色。
        try:
            await generate_project_metadata(project_id, chapters=chapters)
        except LLMQuotaExhaustedError:
            raise
        except Exception as exc:
            logger.warning(
                "[project_prepare] project_id=%s... AI 书籍资料生成失败，保留已有资料：%s: %s",
                project_id[:8], type(exc).__name__, exc,
            )
        async with factory() as metadata_session:
            metadata_project = await metadata_session.get(Project, project_id)
            narrator_for_recommend = (
                metadata_project.default_narrator_voice_id or "" if metadata_project else ""
            )

        # 7. 音色推荐（完成后 checkpoint 跳过）
        pt = _time.perf_counter()
        # H-13：voice_recs 阶段计时（命中 checkpoint 则 start+end 同刻）
        _stage_timing_touch(prog, "voice_recs")
        # 历史投毒 checkpoint 自愈：旧版音色推荐失败时也写成 voice_recs_done=True
        # （真实案例：798 角色单批输出超限全废），重跑永远跳过推荐 →
        # 有角色却 0 条推荐的 done checkpoint 视为未完成，强制重试
        _vr_raw = prog.get("voice_recs_raw", []) or []
        _vr_hit = (
            prog.get("stage") in ("resume", "partial", "voice_recs", "done")
            and prog.get("voice_recs_done")
            and (bool(_vr_raw) or not characters)
            and prog.get("voice_recs_provider") == active_tts
            and prog.get("voice_recs_narrator_id") == narrator_for_recommend
        )
        if _vr_hit:
            voice_recs: list[VoiceRecommendation] = [
                VoiceRecommendation(**d) for d in _vr_raw
            ]
            prog["voice_recs_missing_count"] = len({c.name for c in characters}
                                                    - {r.character_name for r in voice_recs})
            logger.info(
                f"[project_prepare] project_id={project_id[:8]}... "
                f"命中音色推荐 checkpoint：voice_recs={len(voice_recs)}"
            )
        else:
            if prog.get("voice_recs_done") and characters:
                logger.warning(
                    f"[project_prepare] project_id={project_id[:8]}... "
                    f"检测到 0 推荐的历史投毒 checkpoint（{len(characters)} 角色），重试音色推荐"
                )
            voice_recs = []
            try:
                # 纯旁白书籍无需角色音色推荐，也无需请求音色池或 LLM。
                if characters:
                    voice_recs = await recommend_voices_with_llm(
                        characters,
                        user_id=owner_user_id_for_recommend,
                        project_id=project_id,
                    )
            except LLMQuotaExhaustedError:
                # H-22：配额耗尽穿透（否则全空推荐会写成 voice_recs_done=True
                # 的投毒 checkpoint，重跑直接跳过）
                raise
            except Exception as e:
                logger.warning(f"[project_prepare] project_id={project_id[:8]}... voice_rec failed: {e}")
            prog["stage"] = "voice_recs"
            # 有角色却 0 条推荐 → 判定本阶段失败：**不写 voice_recs_done**，
            # 否则重跑 prepare 永远跳过音色推荐（真实案例：798 角色单批输出超限
            # 全废，写成 done=True 后所有角色永远无自动音色）。
            # characters 为空（无角色）时 0 推荐是合法终态，正常写 done。
            recommended_names = {r.character_name for r in voice_recs}
            missing_voice_recs = sum(c.name not in recommended_names for c in characters)
            prog["voice_recs_missing_count"] = missing_voice_recs
            if not missing_voice_recs:
                prog["voice_recs_done"] = True
                prog["voice_recs_raw"] = [r.model_dump() for r in voice_recs]
                prog["voice_recs_provider"] = active_tts
                prog["voice_recs_narrator_id"] = narrator_for_recommend
            else:
                prog["voice_recs_done"] = False
                prog["voice_recs_raw"] = [r.model_dump() for r in voice_recs]
                logger.warning(
                    f"[project_prepare] project_id={project_id[:8]}... "
                    f"{len(characters)} 个角色中 {missing_voice_recs} 个缺少音色推荐，重跑将重试"
                )
            await _write_progress(prog)
        # H-13：voice_recs 阶段结束
        _stage_timing_touch(prog, "voice_recs", end=True)
        logger.info(
            f"[project_prepare] project_id={project_id[:8]}... "
            f"voice_recs={len(voice_recs)} ms={int((_time.perf_counter()-pt)*1000)}"
        )

        # H-2：全部阶段跑完 → stage=done（终态，与 status=ready 对齐；
        # 旧行为停在 voice_recs，前端无法从 progress 判断「真的完成了」）
        incomplete = (len(completed_ch_idxs) < len(chapters) or bool(failed_batches_by_idx)
                      or bool(failed_slice_idxs) or bool(prog.get("polish_failed_n"))
                      or bool(prog.get("voice_recs_missing_count")))
        if prog.get("stage") != ("partial" if incomplete else "done"):
            prog["stage"] = "partial" if incomplete else "done"
            prog["updated_at"] = _fmt_time_now()
            # H-23：prepare 完整跑通 → 恢复计数清零（语义是「连续失败恢复」；
            # 成功后若再遇崩溃，重新享有完整恢复额度）
            if "restart_count" in prog:
                prog.pop("restart_count", None)
            # H-28：配额自动重试标记一并清掉（自动重试只针对 failed 中的
            # 402 项目；跑通即闭环，避免残留 attempts 误导前端展示）
            if "quota_retry" in prog:
                prog.pop("quota_retry", None)
            # 残留失败自动补跑：真正跑干净后清零计数（下次再失败重新享额度）
            if not incomplete and "auto_retry_failed" in prog:
                prog.pop("auto_retry_failed", None)
            await _write_progress(prog)

        # 7. 落库：先清旧数据 → 写新数据
        # voice_recs 转 name → voice_id 映射，方便直接落 assigned_voice_id
        voice_id_by_name: dict[str, str] = {
            r.character_name: r.suggested_voice_id for r in voice_recs
        }

        chapters_json = json.dumps(
            [{"idx": c.idx, "title": c.title, "text": c.text} for c in chapters],
            ensure_ascii=False,
        )

        async with factory() as session:
            p = await session.get(Project, project_id)
            assert p is not None
            # 清旧识别数据（重新 prepare 时复用）
            await session.execute(
                delete(ProjectCharacter).where(ProjectCharacter.project_id == project_id)
            )
            await session.execute(
                delete(ProjectDialogue).where(ProjectDialogue.project_id == project_id)
            )
            # 写新数据
            for c in characters:
                session.add(ProjectCharacter(
                    project_id=project_id,
                    name=c.name,
                    gender=c.gender,
                    age=c.age,
                    personality=c.personality,
                    canonical_name=c.name,
                    assigned_voice_id=voice_id_by_name.get(c.name),
                ))
            for ch_idx, attrs in enumerate(all_attrs_per_chapter):
                for seg_idx, a in enumerate(attrs):
                    # checkpoint 里缓存的 attrs 是 dict（含 anchor=dict），直接用 key 访问；
                    # 首次 fresh 路径里的 attrs 是 DialogueAttribution Pydantic 对象，支持属性访问。
                    # 用 duck-typing 方式兼容两种。
                    def _f(obj, key, default=None):
                        if isinstance(obj, dict):
                            v = obj.get(key, default)
                        else:
                            v = getattr(obj, key, default)
                        # anchor 嵌套
                        if key == "anchor" and isinstance(v, dict):
                            return v
                        return v
                    anchor = _f(a, "anchor")
                    if isinstance(anchor, dict):
                        a_start = int(anchor.get("start", 0))
                        a_end = int(anchor.get("end", 0))
                        a_text = str(anchor.get("text", ""))
                    else:
                        a_start = int(getattr(anchor, "start", 0) or 0)
                        a_end = int(getattr(anchor, "end", 0) or 0)
                        a_text = str(getattr(anchor, "text", "") or "")
                    speaker_raw = _f(a, "speaker", "")
                    text_raw = _f(a, "text", "")
                    conf_raw = _f(a, "confidence", 1.0)
                    # 逐段语音指令：按 (chapter_idx, segment_index) 对齐回填；缺失/空 → 空串
                    dlg_instruction = (instruction_map.get((ch_idx, seg_idx), "") or "")[:512]
                    # 逐段情绪标签（MiniMax 用）：缺失 → 空串（合成时回落 calm）
                    dlg_emotion = (emotion_map.get((ch_idx, seg_idx), "") or "")[:16]
                    session.add(ProjectDialogue(
                        project_id=project_id,
                        chapter_idx=ch_idx,
                        segment_index=seg_idx,
                        anchor_start=a_start,
                        anchor_end=a_end,
                        anchor_text=a_text,
                        speaker=str(speaker_raw),
                        text=str(text_raw),
                        confidence=float(conf_raw) if conf_raw is not None else 1.0,
                        instruction=dlg_instruction,
                        emotion=dlg_emotion,
                    ))
            p.chapters_json = chapters_json
            p.chapter_count = len(chapters)
            p.book_title = p.book_title or Path(original_filename).stem
            p.status = "partial_success" if incomplete else "ready"
            # F-4：正文落到 project_chapters（读取主路径），chapters_json 仅作兼容快照
            await save_chapters(session, project_id, chapters)
            await session.commit()

        # H-18：润色 sidecar **不再删除** —— 它现在是持久的润色 checkpoint
        # （内容已固化进 chapters_json，但 rejected/failed 章的重跑补录依赖它：
        # 重跑 prepare 时 sidecar 里的章 0 LLM 复用，缺的章才补调 LLM）。
        # 源文件/切分参数变化时由指纹自动作废；项目删除时由 delete_project 清理。

        total_ms = int((_time.perf_counter() - t0) * 1000)
        logger.info(
            f"[project_prepare] DONE project_id={project_id[:8]}... "
            f"total_ms={total_ms} chapters={len(chapters)} "
            f"characters={len(characters)} dialogues={total_dialogues}"
        )

        return ProjectPrepareResp(
            project_id=project_id,
            book_title=p.book_title,
            total_chapters=len(chapters),
            chapters=[
                ChapterSummary(idx=c.idx, title=c.title, text_len=len(c.text))
                for c in chapters
            ],
            characters=[c.model_dump() for c in characters],
            voice_recommendations=[r.model_dump() for r in voice_recs],
        )
    except Exception as e:
        # 失败收尾：已有部分成果则 partial_success（可先构建已识别章），否则 failed
        logger.error(
            f"[project_prepare] FAIL project_id={project_id[:8]}... "
            f"{type(e).__name__}: {e}",
            exc_info=True,
        )
        try:
            await _mark_project_failed(project_id)
        except Exception:
            pass
        raise


# 保持旧同步等待 API（测试/脚本使用）；HTTP 路由层改用 trigger_prepare_project（后台任务模式）
prepare_project = _do_prepare_project_async


# =====================================================================
# 启动恢复 + 看门狗：解决『关闭前端/刷新/服务重启后 preparing 卡死/进度看不见』问题
# =====================================================================

def _parse_progress(proj: Project) -> dict:
    try:
        prog = json.loads(proj.progress_json) if proj.progress_json else {}
        return prog if isinstance(prog, dict) else {}
    except Exception:
        return {}


# prepare_progress 向前端透出的白名单字段 + 派生计数（避免把原始对白 checkpoint 的长列表直接拖到列表页）
_PREPARE_PROGRESS_PUBLIC_KEYS: tuple[str, ...] = (
    "version",
    "stage",
    "started_at",
    "updated_at",
    "last_error",
    "last_error_at",
    "last_error_type",
    "prev_error",
    "restart_count",
    # H-28：配额耗尽自动重试状态（last_error_type=LLMQuotaExhausted 时出现）
    # {attempts: 累计 402 次数, next_at: 下次自动重试时刻}——前端可据此展示
    # 「将于 XX 自动重试」，用户不必手动守着。
    "quota_retry",
    # H-2：用户取消的时间戳（stage=cancelled 时出现）
    "cancelled_at",
    "char_slice_total",
    "char_slice_completed",
    "char_slice_completed_n",
    "char_current_slice",
    "char_failed_slices",
    "char_full_text_len",
    # H-25 方案一：角色识别来源（polish_mentions=润色名单聚合 / mixed=名单+未覆盖
    # 章切片回退 / full_scan=无名单全量切片）+ 名单覆盖章数
    "char_source",
    "char_mention_covered_n",
    "dedup_done",
    "dialogue_total_batches",
    "dialogue_completed_batches_count",
    "dialogue_failed_batch_count",
    "dialogue_completed_chapters",
    "dialogue_completed_chapters_count",
    "dialogue_total_chapters",
    "dialogue_failed_batches",
    "dialogue_total_dialogues",
    "voice_recs_done",
    "voice_recs_count",
    "voice_recs_missing_count",
    # 润色纠错（POLISH_ENABLED）：把"未润色章数"透出，避免失败静默
    "polish_total",
    "polish_changed_n",
    "polish_reused_n",
    "polish_clean_n",
    "polish_rejected_n",
    "polish_failed_n",
    # H-26：422 审核拒绝章（不可自动补跑）与可补跑失败章分开透出
    "polish_content_rejected_n",
    "polish_content_rejected_chapters",
    # H-3：LLM 调用量/耗时估算（prepare 开始后即可显示「预计多久」）
    "llm_estimate",
    # H-13：各阶段耗时（started_ms/elapsed_ms；正在执行的阶段 elapsed 由前端
    # 用 server_now_ms 实时计算，秒级跳动）
    "stage_timings",
    "server_now_ms",
)


def _prepare_progress_public_view(prog: dict | None) -> dict | None:
    if not isinstance(prog, dict):
        return None
    if not prog:
        return None
    out: dict = {k: prog[k] for k in _PREPARE_PROGRESS_PUBLIC_KEYS if k in prog}
    # 前端友好的派生计数：如果用户在列表上直接看不用再 len(list)
    if "char_slice_completed" in prog and "char_completed_n" not in out:
        c = prog["char_slice_completed"]
        out["char_completed_n"] = len(c) if isinstance(c, (list, dict, set, tuple)) else 0
    if isinstance(prog.get("char_failed_slices"), dict):
        out.setdefault("char_failed_slices_n", len(prog["char_failed_slices"]))
    if isinstance(prog.get("dialogue_completed_chapters"), (list, dict, set, tuple)):
        out.setdefault(
            "dialogue_completed_chapters_n",
            len(prog["dialogue_completed_chapters"]),
        )
    if isinstance(prog.get("dialogue_failed_batches"), (list, dict, set, tuple)):
        out.setdefault(
            "dialogue_failed_batches_n",
            len(prog["dialogue_failed_batches"]),
        )
    return out or None


async def _list_stuck_preparing_projects(stuck_minutes: int) -> list[tuple[Project, dict]]:
    """
    扫描 DB 中 status=preparing 的项目，按 updated_at 与内存 running_tasks 判断，
    返回『需要被恢复/标记失败』的 (Project, progress_dict) 列表。
    选择逻辑：
      1) 本进程里已经 running 的项目 -> 不算卡住，跳过（让它继续跑）。
      2) 本进程里没 task 记录，且 updated_at 距今超过 stuck_minutes 或 没有 updated_at
         -> 视为卡住。
      3) 还在 stuck_minutes 内且没有内存 task 的：也可以等，暂时不扫。
    """
    import time as _time
    now = _time.time()
    factory = get_session_factory()
    result: list[tuple[Project, dict]] = []
    async with factory() as sess:
        q = select(Project).where(Project.status == "preparing").order_by(Project.updated_at.asc())
        rows = (await sess.execute(q)).scalars().all()
        for proj in rows:
            if _is_prepare_running_for(proj.project_id):
                continue
            prog = _parse_progress(proj)
            updated_s = prog.get("updated_at") or _fmt_time_from_dt(proj.updated_at)
            stuck_seconds = _seconds_since(updated_s, now)
            if stuck_seconds is None or stuck_seconds >= stuck_minutes * 60:
                # 没有时间或明显超时，认为是『上次服务断了 / worker reload 把 task 丢了』的卡死
                result.append((proj, prog))
    return result


def _fmt_time_from_dt(dt) -> str | None:
    if dt is None:
        return None
    try:
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return str(dt)


def _seconds_since(s: str | None, now: float) -> float | None:
    if not s:
        return None
    import time as _time
    try:
        t = _time.mktime(_time.strptime(s, "%Y-%m-%d %H:%M:%S"))
        return now - t
    except Exception:
        return None


async def _recover_one_preparing_project(proj: Project, prog: dict, trigger: str) -> bool:
    """
    把一个 DB 中 status=preparing 且卡死的项目恢复：
    - 有 source_file → 从 checkpoint 继续（_do_prepare_project_async 内置 resume）
    - 没有 source_file / 路径不存在 → 直接置 failed + last_error（不可能再恢复，避免循环卡死）
    - H-23：restart_count 达到 PREPARE_RECOVERY_MAX_RESTARTS 后不再自动恢复 →
      置 failed + last_error。此前 restart_count 只增不查：进程反复死亡（OOM 等）
      时看门狗每轮都把同一项目重新拉起，每次恢复重跑未 checkpoint 的阶段，
      LLM 配额按滚动窗口释放多少吃多少 —— 「任务已停止 token 还在烧」的幽灵
      消耗死循环（实测无任务时段 7M tokens/小时 × 4 小时）。
    返回 True 表示已 enqueue 新 task，False 表示未恢复（含被上限拦截）。
    """
    pid = proj.project_id
    if _is_prepare_running_for(pid):
        return False
    factory = get_session_factory()
    async with factory() as sess:
        p_latest = await sess.get(Project, pid)
        if not p_latest:
            return False
        # 重新读一遍最新状态（避免并发导致我们用旧快照）
        if p_latest.status != "preparing":
            return False
        if not await _ensure_source_local(p_latest):
            # 没有源文件，不可能继续恢复；直接失败
            await sess.execute(
                __import__("sqlalchemy").text(
                    "UPDATE projects SET status='failed' WHERE project_id=:pid"
                ).bindparams(pid=pid)
            )
            await _write_prepare_last_error(
                pid,
                "SourceFileMissing",
                "服务重启后检测到项目仍在识别中，但源文件丢失，无法恢复。请删除项目后重新导入。",
            )
            await sess.commit()
            logger.warning(
                f"[project_prepare][recover] project_id={pid[:8]}... 源文件缺失，已置为 failed。"
            )
            return False
        # 把 stage 重置成 "restarted"（前端可显示"正在恢复…"），保留 checkpoint 字段
        latest_prog = _parse_progress(p_latest)
        # H-23：恢复次数上限（详见 config.PREPARE_RECOVERY_MAX_RESTARTS 注释）。
        # 达到上限 → failed 收口：自动恢复本质是「无人工确认的重试」，崩溃
        # 循环下每次都烧配额；置 failed 后用户排查（看 app.log 的 recover 行 /
        # 服务器内存）再手动触发，是最安全的行为。
        try:
            prev_restarts = int(latest_prog.get("restart_count") or 0)
        except Exception:
            prev_restarts = 0
        max_restarts = max(0, int(
            getattr(settings, "PREPARE_RECOVERY_MAX_RESTARTS", 3) or 3
        ))
        if prev_restarts >= max_restarts:
            # 与 _write_prepare_last_error 同款键，但直接在本 session 写：
            # 状态 + 错误一次 commit 原子落库（跨 session 双写会互相等锁）
            p_latest.status = "failed"
            latest_prog["last_error"] = (
                f"RecoveryLimit: 识别中断后已自动恢复 {prev_restarts} 次（上限 "
                f"{max_restarts} 次）仍未能完成，已停止自动恢复以避免反复消耗 "
                f"LLM 配额。请检查后端日志（搜 [recover]）与服务器内存/重启记录，"
                f"排查后手动重新触发「开始识别」将从断点继续。"
            )
            latest_prog["last_error_at"] = _fmt_time_now()
            latest_prog["last_error_type"] = "RecoveryLimit"
            latest_prog["updated_at"] = _fmt_time_now()
            p_latest.progress_json = json.dumps(latest_prog, ensure_ascii=False)
            await sess.commit()
            logger.warning(
                f"[project_prepare][recover] project_id={pid[:8]}... 自动恢复次数达上限"
                f"（{prev_restarts}/{max_restarts}），置为 failed 停止自动重试。"
            )
            return False
        latest_prog.setdefault("restart_count", 0)
        latest_prog["restart_count"] = prev_restarts + 1
        latest_prog["stage"] = "start"
        latest_prog["started_at"] = latest_prog.get("started_at") or _fmt_time_now()
        latest_prog["updated_at"] = _fmt_time_now()
        latest_prog.setdefault("prev_error", {}).update({
            "at": prog.get("last_error_at") or prog.get("updated_at"),
            "msg": prog.get("last_error") or f"服务中断，检测到 PREPARE_STUCK_MINUTES={PREPARE_STUCK_MINUTES} 未更新后自动恢复。",
        })
        latest_prog.pop("last_error", None)
        latest_prog.pop("last_error_at", None)
        p_latest.progress_json = json.dumps(latest_prog, ensure_ascii=False)
        await sess.commit()
    _enqueue_prepare_task(pid, trigger=trigger)
    logger.info(
        f"[project_prepare][recover] project_id={pid[:8]}... 已从 checkpoint 恢复 "
        f"(trigger={trigger}, restart_count={latest_prog.get('restart_count', '?')})"
    )
    return True


async def _scan_preparing_and_recover(trigger: str) -> None:
    """扫一圈 preparing 的卡死项目并恢复。"""
    try:
        stucks = await _list_stuck_preparing_projects(PREPARE_STUCK_MINUTES)
        if not stucks:
            return
        logger.info(
            f"[project_prepare][recover] 扫描到 {len(stucks)} 个 preparing 卡住的项目，"
            f"trigger={trigger}，开始恢复（并发上限={PREPARE_RECOVERY_CONCURRENCY}）。"
        )
        sem = asyncio.Semaphore(max(1, PREPARE_RECOVERY_CONCURRENCY))

        async def _do_one(item):
            async with sem:
                try:
                    await _recover_one_preparing_project(item[0], item[1], trigger)
                except Exception as e:
                    logger.warning(
                        f"[project_prepare][recover] 恢复 {item[0].project_id[:8]}... 失败: "
                        f"{type(e).__name__}: {e}"
                    )

        await asyncio.gather(*[_do_one(it) for it in stucks])
    except Exception as e:
        logger.warning(
            f"[project_prepare][recover] 扫描 preparing 异常，跳过本轮: "
            f"{type(e).__name__}: {e}"
        )


# =====================================================================
# H-28：402 配额耗尽自动重试
# 背景（用户实测）：凌晨 3 点配额耗尽 → prepare 置 failed 后无人拉起——
# 看门狗只扫 status=preparing（那是崩溃恢复的语义），failed 的 402 项目
# 只能等用户手动触发。配额窗口约 5 小时，若发生在夜间等于整窗浪费。
# 方案：402 失败时在 progress 写 quota_retry{attempts, next_at}，看门狗
# 每轮（15s）扫描到期的 failed 项目自动重新触发 prepare（checkpoint 断点
# 续跑）。配额仍耗尽时首个 LLM 调用重新 402 → 快速中止、再等下一轮：
# 熔断窗口内不发 HTTP、探测 402 不耗 token，重试成本约等于零。
# =====================================================================

def _is_quota_failed_prog(prog: dict) -> bool:
    """progress 是否是「402 配额耗尽」失败。

    新代码写 last_error_type="LLMQuotaExhausted"；H-28 上线前的**存量项目**
    是旧代码收尾的 last_error_type="RuntimeError" + 文案「LLM 配额已耗尽」
    （_raise_if_quota 的话术，前后两版前缀一致）——一并识别，否则部署后
    用户库里挂着的 402 项目（正是本需求的原案例）永远进不了自动重试。
    """
    if prog.get("last_error_type") == "LLMQuotaExhausted":
        return True
    return (
        prog.get("last_error_type") == "RuntimeError"
        and "LLM 配额已耗尽" in (prog.get("last_error") or "")
    )


async def _list_quota_retry_due_projects() -> list[tuple[Project, dict]]:
    """扫描 status=failed 且配额自动重试到期的项目。

    匹配条件（缺一不可）：
      - status == "failed"（preparing 在跑 / ready 完成 / 其他终态都不碰）
      - 402 配额失败（见 _is_quota_failed_prog；非 402 失败永不自动重试——
        业务错误重试只会重复失败）
      - quota_retry.next_at 已到期；**存量项目没有 quota_retry 标记 →
        视为立即可重试**（重试若再 402 会补写规范标记进入正常循环）
    """
    import time as _time
    factory = get_session_factory()
    result: list[tuple[Project, dict]] = []
    async with factory() as sess:
        q = (
            select(Project)
            .where(Project.status == "failed")
            .order_by(Project.updated_at.asc())
        )
        rows = (await sess.execute(q)).scalars().all()
        for proj in rows:
            if _is_prepare_running_for(proj.project_id):
                continue
            prog = _parse_progress(proj)
            if not _is_quota_failed_prog(prog):
                continue
            qr = prog.get("quota_retry")
            if isinstance(qr, dict) and qr.get("next_at"):
                due_s = _seconds_since(str(qr["next_at"]), _time.time())
                if due_s is None or due_s < 0:
                    continue
            result.append((proj, prog))
    return result


async def _retry_one_quota_failed_project(proj: Project, trigger: str) -> bool:
    """把一个配额耗尽 failed 的项目重新拉起（断点续跑）。返回 True 表示已 enqueue。

    与崩溃恢复（_recover_one_preparing_project）的关键区别：
      - 不计 restart_count：402 重试在配额耗尽期间不发 HTTP（熔断快速失败），
        不存在 H-23 的幽灵消耗，不该占用崩溃恢复的防死循环额度；
      - 源文件丢失 → 改写 last_error_type 收口（不可能成功，避免永扫）。
    """
    pid = proj.project_id
    if _is_prepare_running_for(pid):
        return False
    # H-28 探测降本：拉起前先用几十字符的 mini 调用测配额——402 则根本
    # 不启动 prepare（旧实现第一调是 50k 字符级正式调用，402 也按 input
    # 计费，低谷时段账单 ~1M 字符/小时）。仅推迟 next_at 等下一轮。
    if not await _probe_llm_quota():
        factory0 = get_session_factory()
        try:
            async with factory0() as sess0:
                p0 = await sess0.get(Project, pid)
                if p0 and p0.status == "failed":
                    prog0 = _parse_progress(p0)
                    qr0 = prog0.get("quota_retry")
                    if isinstance(qr0, dict):
                        minutes = _quota_retry_minutes()
                        qr0["next_at"] = (
                            datetime.now() + timedelta(minutes=minutes)
                        ).strftime("%Y-%m-%d %H:%M:%S")
                        prog0["quota_retry"] = qr0
                        p0.progress_json = json.dumps(prog0, ensure_ascii=False)
                        await sess0.commit()
        except Exception:
            pass
        logger.info(
            f"[project_prepare][quota_retry] project_id={pid[:8]}... "
            f"探测仍 402，本轮不拉起，等下一窗口。"
        )
        return False
    factory = get_session_factory()
    async with factory() as sess:
        p_latest = await sess.get(Project, pid)
        if not p_latest or p_latest.status != "failed":
            # 扫描到拉起之间用户可能已手动触发/删除，用最新状态收口
            return False
        prog = _parse_progress(p_latest)
        if not _is_quota_failed_prog(prog):
            return False
        if not await _ensure_source_local(p_latest):
            prog["last_error"] = (
                "SourceFileMissing: 配额自动重试时发现源文件已丢失，"
                "已停止自动重试。请删除项目后重新导入。"
            )
            prog["last_error_at"] = _fmt_time_now()
            prog["last_error_type"] = "SourceFileMissing"
            prog["updated_at"] = _fmt_time_now()
            p_latest.progress_json = json.dumps(prog, ensure_ascii=False)
            await sess.commit()
            logger.warning(
                f"[project_prepare][quota_retry] project_id={pid[:8]}... "
                f"源文件缺失，已停止自动重试。"
            )
            return False
        qr = prog.get("quota_retry") if isinstance(prog.get("quota_retry"), dict) else {}
        attempts = int(qr.get("attempts") or 0)
        prog.setdefault("prev_error", {}).update({
            "at": prog.get("last_error_at"),
            "msg": prog.get("last_error"),
        })
        prog.pop("last_error", None)
        prog.pop("last_error_at", None)
        prog["stage"] = "start"
        prog["updated_at"] = _fmt_time_now()
        p_latest.status = "preparing"
        p_latest.progress_json = json.dumps(prog, ensure_ascii=False)
        await sess.commit()
    _enqueue_prepare_task(pid, trigger="quota_retry")
    logger.info(
        f"[project_prepare][quota_retry] project_id={pid[:8]}... "
        f"配额耗尽自动重试 #{attempts}（trigger={trigger}），从 checkpoint 断点续跑。"
    )
    return True


async def _scan_quota_failed_and_retry(trigger: str) -> None:
    """扫一圈配额耗尽且到期的 failed 项目并自动重试拉起。"""
    if _quota_retry_minutes() <= 0:
        return  # 自动重试被配置关闭
    try:
        due = await _list_quota_retry_due_projects()
        if not due:
            return
        logger.info(
            f"[project_prepare][quota_retry] 扫描到 {len(due)} 个配额耗尽到期项目，"
            f"trigger={trigger}，自动重试（并发上限={PREPARE_RECOVERY_CONCURRENCY}）。"
        )
        sem = asyncio.Semaphore(max(1, PREPARE_RECOVERY_CONCURRENCY))

        async def _do_one(item):
            async with sem:
                try:
                    await _retry_one_quota_failed_project(item[0], trigger)
                except Exception as e:
                    logger.warning(
                        f"[project_prepare][quota_retry] 重试 "
                        f"{item[0].project_id[:8]}... 失败: {type(e).__name__}: {e}"
                    )

        await asyncio.gather(*[_do_one(it) for it in due])
    except Exception as e:
        logger.warning(
            f"[project_prepare][quota_retry] 扫描异常，跳过本轮: "
            f"{type(e).__name__}: {e}"
        )


# =====================================================================
# 残留失败自动补跑（对白批失败 / 角色切片失败等）
# ---------------------------------------------------------------------
# 旧行为：某批/切片重试耗尽 → 记入 progress 的 dialogue_failed_batches /
# char_failed_slices，prepare 以 partial_success 收尾，**必须用户手动点
# 「重跑识别」才补**。用户明确要求自动补跑，不能靠人工。
#
# 新行为：watchdog 每轮扫描「已完成但有残留失败且没有正在跑的 prepare/build」
# 的项目，到点自动重新拉起 prepare（断点续跑 → 只会重跑失败批/切片），
# 用 auto_retry_failed{attempts,next_at} 记录次数并做上限（默认 3 次），
# 真正跑干净（incomplete=False）后计数清零。
# =====================================================================

def _residual_failed_n(prog: dict) -> int:
    """进度里残留的失败单元数：对白失败批 + 角色失败切片。"""
    n = 0
    fb = prog.get("dialogue_failed_batches")
    if isinstance(fb, dict):
        n += len(fb)
    cs = prog.get("char_failed_slices")
    if isinstance(cs, dict):
        n += len(cs)
    return n


def _auto_retry_failed_enabled() -> bool:
    return bool(getattr(settings, "PREPARE_AUTO_RETRY_FAILED_ENABLED", True))


def _auto_retry_failed_minutes() -> float:
    try:
        return max(0.5, float(getattr(settings, "PREPARE_AUTO_RETRY_FAILED_MINUTES", 2) or 2))
    except Exception:
        return 2.0


def _auto_retry_failed_max() -> int:
    try:
        return max(1, int(getattr(settings, "PREPARE_AUTO_RETRY_FAILED_MAX", 3) or 3))
    except Exception:
        return 3


async def _list_auto_retry_failed_projects() -> list[tuple[Project, dict]]:
    """扫描「已完成但有残留失败、到点且未超上限」的项目。"""
    import time as _time
    if not _auto_retry_failed_enabled():
        return []
    factory = get_session_factory()
    result: list[tuple[Project, dict]] = []
    async with factory() as sess:
        rows = (
            await sess.execute(
                select(Project)
                .where(Project.status.in_(("ready", "partial_success")))
                .order_by(Project.updated_at.asc())
            )
        ).scalars().all()
        for proj in rows:
            if _is_prepare_running_for(proj.project_id):
                continue
            prog = _parse_progress(proj)
            if _residual_failed_n(prog) <= 0:
                continue
            ar = prog.get("auto_retry_failed")
            ar = ar if isinstance(ar, dict) else {}
            if int(ar.get("attempts") or 0) >= _auto_retry_failed_max():
                continue
            if ar.get("next_at"):
                due_s = _seconds_since(str(ar["next_at"]), _time.time())
                if due_s is None or due_s < 0:
                    continue
            # 有未终态 build 时跳过，避免与合成任务并发写库
            latest_build = (
                await sess.execute(
                    select(Build)
                    .where(Build.project_id == proj.project_id)
                    .order_by(Build.created_at.desc())
                    .limit(1)
                )
            ).scalars().first()
            if latest_build and latest_build.status not in (
                "success", "partial_success", "failed", "cancelled"
            ):
                continue
            result.append((proj, prog))
    return result


async def _retry_one_auto_failed_project(proj: Project, trigger: str) -> bool:
    """把有残留失败的项目重新拉起（断点续跑，只补失败批/切片）。"""
    pid = proj.project_id
    if _is_prepare_running_for(pid):
        return False
    factory = get_session_factory()
    async with factory() as sess:
        p = await sess.get(Project, pid)
        if not p or p.status not in ("ready", "partial_success"):
            return False
        prog = _parse_progress(p)
        if _residual_failed_n(prog) <= 0:
            return False
        if not await _ensure_source_local(p):
            prog["auto_retry_failed"] = {
                "attempts": _auto_retry_failed_max(),
                "note": "source_missing",
            }
            prog["updated_at"] = _fmt_time_now()
            p.progress_json = json.dumps(prog, ensure_ascii=False)
            await sess.commit()
            logger.warning(
                f"[project_prepare][auto_retry] project_id={pid[:8]}... "
                f"源文件缺失，停止自动补跑。"
            )
            return False
        ar = prog.get("auto_retry_failed")
        ar = ar if isinstance(ar, dict) else {}
        attempts = int(ar.get("attempts") or 0) + 1
        prog["auto_retry_failed"] = {
            "attempts": attempts,
            "last_at": _fmt_time_now(),
            "next_at": (
                datetime.now() + timedelta(minutes=_auto_retry_failed_minutes())
            ).strftime("%Y-%m-%d %H:%M:%S"),
        }
        prog["stage"] = "start"
        prog["updated_at"] = _fmt_time_now()
        p.status = "preparing"
        p.progress_json = json.dumps(prog, ensure_ascii=False)
        await sess.commit()
    _enqueue_prepare_task(pid, trigger="auto_retry")
    logger.info(
        f"[project_prepare][auto_retry] project_id={pid[:8]}... "
        f"检测到残留失败，自动补跑 #{attempts}/{_auto_retry_failed_max()}"
        f"（trigger={trigger}），断点续跑只补失败批/切片。"
    )
    return True


async def _scan_auto_retry_failed(trigger: str) -> None:
    """扫一圈有残留失败的项目并自动补跑。"""
    try:
        due = await _list_auto_retry_failed_projects()
        if not due:
            return
        logger.info(
            f"[project_prepare][auto_retry] 扫描到 {len(due)} 个有残留失败的项目，"
            f"trigger={trigger}，自动补跑。"
        )
        sem = asyncio.Semaphore(max(1, PREPARE_RECOVERY_CONCURRENCY))

        async def _do_one(item):
            async with sem:
                try:
                    await _retry_one_auto_failed_project(item[0], trigger)
                except Exception as e:
                    logger.warning(
                        f"[project_prepare][auto_retry] 补跑 "
                        f"{item[0].project_id[:8]}... 失败: {type(e).__name__}: {e}"
                    )

        await asyncio.gather(*[_do_one(it) for it in due])
    except Exception as e:
        logger.warning(
            f"[project_prepare][auto_retry] 扫描异常，跳过本轮: "
            f"{type(e).__name__}: {e}"
        )


async def _watchdog_loop() -> None:
    """后台轮询：每 PREPARE_WATCHDOG_INTERVAL_SECONDS 扫一次 preparing 卡死的项目并恢复。"""
    logger.info(
        f"[project_prepare][watchdog] 启动 (interval={PREPARE_WATCHDOG_INTERVAL_SECONDS}s, "
        f"stuck_minutes={PREPARE_STUCK_MINUTES}, recovery_concurrency={PREPARE_RECOVERY_CONCURRENCY})"
    )
    while True:
        try:
            await asyncio.sleep(PREPARE_WATCHDOG_INTERVAL_SECONDS)
        except asyncio.CancelledError:
            logger.info("[project_prepare][watchdog] 被 Cancelled，退出。")
            return
        try:
            await _scan_preparing_and_recover(trigger="watchdog")
        except Exception as e:
            logger.warning(
                f"[project_prepare][watchdog] 轮询异常: {type(e).__name__}: {e}"
            )
        # H-28：同一轮里顺带扫配额耗尽到期的 failed 项目（自动重试）。
        # 扫描本身在 _scan_quota_failed_and_retry 内部已全兜底，这里再保一层。
        try:
            await _scan_quota_failed_and_retry(trigger="watchdog")
        except Exception as e:
            logger.warning(
                f"[project_prepare][watchdog] 配额重试轮询异常: {type(e).__name__}: {e}"
            )
        # 残留失败（对白批 / 角色切片）自动补跑：不依赖用户手动点「重跑」。
        try:
            await _scan_auto_retry_failed(trigger="watchdog")
        except Exception as e:
            logger.warning(
                f"[project_prepare][watchdog] 残留失败补跑轮询异常: {type(e).__name__}: {e}"
            )


def ensure_prepare_watchdog_started() -> None:
    """
    在 FastAPI lifespan startup 里调用一次：
      1) 启动后 PREPARE_STARTUP_SCAN_DELAY_SECONDS 扫一次 preparing 卡死项目（服务重启/进程恢复）
      2) 起一个 15s 轮询的看门狗协程
    同一进程里保证只起一次（多 uvicorn worker 各起各的，没问题）。
    """
    global _watchdog_started
    if _watchdog_started:
        return
    _watchdog_started = True

    async def _delayed_startup_scan():
        try:
            await asyncio.sleep(PREPARE_STARTUP_SCAN_DELAY_SECONDS)
        except asyncio.CancelledError:
            return
        await _scan_preparing_and_recover(trigger="startup")
        # H-28：服务重启后，重启前因 402 置 failed 的项目也纳入自动重试
        # （quota_retry 标记持久在 progress_json 里，跨进程存活）。
        await _scan_quota_failed_and_retry(trigger="startup")

    asyncio.create_task(_delayed_startup_scan(), name="prepare-startup-scan")
    asyncio.create_task(_watchdog_loop(), name="prepare-watchdog")
    logger.info(
        f"[project_prepare] 启动恢复/看门狗已安排: startup_delay={PREPARE_STARTUP_SCAN_DELAY_SECONDS}s, "
        f"watchdog_interval={PREPARE_WATCHDOG_INTERVAL_SECONDS}s"
    )


async def _split_50k_and_run_chars_serial(text: str, coro_fn) -> list[Character]:
    """
    ⚠️ 已废弃 / 当前无任何调用点（dead code，2026-09-22 核查）。
    它按「字符偏移硬切」，会把一章拦腰截断；F-3 起角色识别改为
    `_bucket_chapters_by_chars`（按完整章节装桶）。**不要复用本函数**，
    保留仅为避免在本批次内做无关删除。

    整本小说角色识别：**全量逐 50k 切片串行跑，不截断、不抽样。**

    无论小说多长（10 万字 / 200 万字 / 1000 万字）都完整跑完：
    - 每 50k 字符切片调用一次角色识别 LLM
    - 所有切片结果合并后，再走一次去重（`deduplicate_characters_with_llm`）
    - 串行调用（配合 provider 层全局 semaphore 防 RPM 429）

    为什么不用"抽样前 50 万字"：
      后半本书出场的配角、阶段性反派、关键角色在"抽样截断"时会被漏掉，
      导致这些角色后续的对白归属全部失败（被识别成"旁白/未知"）。
      按 3000 字/章 × 1000 章 = 300 万字估算，大约需要 60 次 LLM 调用，
      即便串行跑 10s/次 也就 ~10 分钟，换来对白归属准确率完全可接受。

    输出：合并后的 Character 列表（调用方会再跑 dedup + canonical 归一化）
    """
    from ..core.config import settings
    total_chars = len(text)

    MAX = int(settings.LLM_CHAR_EXTRACT_SLICE_SIZE) if settings.LLM_CHAR_EXTRACT_SLICE_SIZE else 50000
    MAX = max(10000, MAX)
    if len(text) <= MAX:
        logger.info(f"[chars_split] total={total_chars} ≤ 50k，单切片处理")
        return await coro_fn(text)

    slices = [text[i:i+MAX] for i in range(0, len(text), MAX)]
    logger.info(
        f"[chars_split] total={total_chars} → slices={len(slices)} "
        f"(全量串行处理，每个 slice ≤ {MAX} chars；"
        f"预计耗时 ≈ {len(slices)} × 单次 LLM 时长，不会提前截断)"
    )
    merged: list[Character] = []
    for i, s in enumerate(slices):
        logger.info(
            f"[chars_split] slice {i+1}/{len(slices)} chars={len(s)} start"
        )
        r = await coro_fn(s)
        logger.info(
            f"[chars_split] slice {i+1}/{len(slices)} done chars={len(s)} "
            f"extracted_characters={len(r)}"
        )
        merged.extend(r)
    logger.info(
        f"[chars_split] ALL DONE slices={len(slices)} "
        f"raw_merged_characters={len(merged)}（下一步会做跨切片 dedup）"
    )
    return merged


async def get_project(project_id: str) -> ProjectDetailResp:
    """返回项目详情（含 chapters 摘要 + characters + 最近 build）。"""
    factory = get_session_factory()
    async with factory() as session:
        p = await session.get(Project, project_id)
        if not p:
            raise ValueError(f"项目不存在: {project_id}")

        # chapters 摘要（F-4：只查 text_len，不再解析全书 chapters_json）
        chapters: list[ChapterSummary] = [
            ChapterSummary(idx=r.idx, title=r.title, text_len=r.text_len)
            for r in await load_chapter_rows(session, project_id)
        ]

        # 角色
        stmt_c = select(ProjectCharacter).where(
            ProjectCharacter.project_id == project_id
        ).order_by(ProjectCharacter.id)
        char_rows = list((await session.execute(stmt_c)).scalars().all())
        characters = [
            CharacterWithVoice(
                id=c.id,
                name=c.name,
                gender=c.gender,
                age=c.age,
                personality=c.personality,
                canonical_name=c.canonical_name,
                assigned_voice_id=c.assigned_voice_id,
            )
            for c in char_rows
        ]

        # 最近 build（按 created_at desc 取一条）
        stmt_b = select(Build).where(
            Build.project_id == project_id
        ).order_by(Build.created_at.desc()).limit(1)
        last_build_row = (await session.execute(stmt_b)).scalar_one_or_none()
        last_build = (
            BuildBrief(
                build_id=last_build_row.build_id,
                status=last_build_row.status,
                completed_chapters=last_build_row.completed_chapters,
                total_chapters=last_build_row.total_chapters,
                created_at=last_build_row.created_at.isoformat() if last_build_row.created_at else None,
            )
            if last_build_row
            else None
        )

        # 存在活跃构建（queued/running）时，响应层把 status 映射为 synthesizing
        # （DB 中构建期间项目 status 保持 ready，不改状态机）
        has_active_build = last_build_row is not None and last_build_row.status in ("queued", "running")

        # prepare_progress：从 progress_json 解析出的白名单 dict（前端渲染 角色/对白 子阶段进度）
        prog_dict: dict | None = None
        if p.progress_json:
            try:
                pp = json.loads(p.progress_json)
                prog_dict = pp if isinstance(pp, dict) else None
            except Exception:
                prog_dict = None
        # H-15：服务器时钟。progress_json 里的 server_now_ms 只在 _write_progress
        # 写库时刷新，polish 等长阶段会过时数十秒；如果直接透出这个旧值，
        # 前端「本地流逝时间」外推基线就会错 → 刷新页面后耗时显示回退。
        # 每次读详情都用「当前时刻」覆写，前端拿到的永远是新鲜值。
        if prog_dict and "server_now_ms" in prog_dict:
            prog_dict["server_now_ms"] = _now_ms()
        prepare_progress = _prepare_progress_public_view(prog_dict)

        return ProjectDetailResp(
            project_id=p.project_id,
            name=p.name,
            book_title=p.book_title,
            status="synthesizing" if has_active_build else p.status,
            source_filename=p.source_filename,
            source_file_size=p.source_file_size,
            chapter_count=p.chapter_count,
            cover_color=p.cover_color,
            description=p.description,
            tags=p.tags,
            book_category=p.book_category,
            selling_points=p.selling_points,
            ximalaya_tags=_parse_ximalaya_tags(getattr(p, "ximalaya_tags_json", None)),
            has_cover=bool(p.cover_key),
            cover_status=p.cover_status,
            cover_progress=p.cover_progress or 0,
            cover_error=p.cover_error,
            default_narrator_voice_id=p.default_narrator_voice_id,
            default_speed=p.default_speed,
            created_at=p.created_at.isoformat() if p.created_at else None,
            updated_at=p.updated_at.isoformat() if p.updated_at else None,
            chapters=chapters,
            characters=characters,
            last_build=last_build,
            prepare_progress=prepare_progress,
        )


async def list_projects(
    owner_user_id: int | None = None,
    include_orphan: bool = False,
    admin_view: bool = False,
) -> list[ProjectListItem]:
    """项目列表（按创建时间倒序）。

    P1 #5 资源归属过滤：
    - owner_user_id 给出时：只返回 owner_user_id == 该值的项目 + （可选）owner_user_id == 0 的孤儿池
    - admin_view=True：跳过过滤，返回所有项目（仅供 seed admin 使用）
    - 都不传：兼容旧调用方（不推荐，路由层应显式传）
    """
    factory = get_session_factory()
    async with factory() as session:
        stmt = select(Project).order_by(Project.created_at.desc())
        if not admin_view:
            if owner_user_id is not None:
                if include_orphan:
                    stmt = stmt.where(
                        (Project.owner_user_id == owner_user_id)
                        | (Project.owner_user_id == 0)
                    )
                else:
                    stmt = stmt.where(Project.owner_user_id == owner_user_id)
        rows = list((await session.execute(stmt)).scalars().all())

        # 批量查活跃构建（queued/running）：项目构建期间 status 仍为 ready，
        # 这里在响应层映射为 synthesizing 并附带构建进度（不改 DB 状态）
        active_builds: dict[str, Build] = {}
        if rows:
            stmt_ab = select(Build).where(
                Build.project_id.in_([p.project_id for p in rows]),
                Build.status.in_(("queued", "running")),
            )
            for b in (await session.execute(stmt_ab)).scalars().all():
                active_builds[b.project_id] = b

        result: list[ProjectListItem] = []
        for p in rows:
            ab = active_builds.get(p.project_id)
            prog: dict | None = None
            if p.progress_json:
                try:
                    pp = json.loads(p.progress_json)
                    if isinstance(pp, dict):
                        prog = pp
                except Exception:
                    prog = None
            prepare_progress_pub = _prepare_progress_public_view(prog)
            prepare_stage: str | None = None
            if prepare_progress_pub and isinstance(prepare_progress_pub.get("stage"), str):
                prepare_stage = prepare_progress_pub["stage"]
            elif prog and isinstance(prog.get("stage"), str):
                prepare_stage = prog["stage"]
            result.append(ProjectListItem(
                project_id=p.project_id,
                name=p.name,
                book_title=p.book_title,
                status="synthesizing" if ab else p.status,
                source_filename=p.source_filename,
                chapter_count=p.chapter_count,
                cover_color=p.cover_color,
                created_at=p.created_at.isoformat() if p.created_at else None,
                updated_at=p.updated_at.isoformat() if p.updated_at else None,
                prepare_stage=prepare_stage,
                prepare_progress=prepare_progress_pub,
                build_completed=ab.completed_chapters if ab else None,
                build_total=ab.total_chapters if ab else None,
            ))
        return result


async def update_project(
    project_id: str,
    *,
    name: str | None = None,
    description: str | None = None,
    tags: str | None = None,
    book_category: str | None = None,
    selling_points: str | None = None,
    default_narrator_voice_id: str | None = None,
    default_speed: float | None = None,
    cover_color: str | None = None,
) -> ProjectResp:
    """更新项目名称/备注/标签/配置。"""
    if default_narrator_voice_id:
        from ..core.config import get_active
        from ..ai.factory import get_tts
        active = get_active("tts")[0] or "doubao"
        official_ids = {v["id"] for v in await get_tts(active).list_voices()}
        if default_narrator_voice_id not in official_ids:
            raise ValueError("旁白音色必须属于当前激活 TTS 的官方音色库")
    factory = get_session_factory()
    async with factory() as session:
        p = await session.get(Project, project_id)
        if not p:
            raise ValueError(f"项目不存在: {project_id}")
        if name is not None:
            p.name = name
        if description is not None:
            p.description = description
        if tags is not None:
            p.tags = tags
        if book_category is not None:
            p.book_category = book_category
        if selling_points is not None:
            p.selling_points = selling_points
        if default_narrator_voice_id is not None:
            p.default_narrator_voice_id = default_narrator_voice_id
        if default_speed is not None:
            p.default_speed = default_speed
        if cover_color is not None:
            p.cover_color = cover_color
        await session.commit()
        await session.refresh(p)
        return _to_project_resp(p)


async def delete_project(project_id: str) -> None:
    """
    级联删除：DB（Project + Builds + BuildArtifacts + ProjectCharacters + ProjectDialogues）
    + 源文件 + 所有构建的本地产物及对象存储产物。
    """
    factory = get_session_factory()
    async with factory() as session:
        p = await session.get(Project, project_id)
        if not p:
            # 已不存在，幂等返回
            return
        if p.status == "preparing" or _is_prepare_running_for(project_id):
            raise ValueError("项目正在识别，请先取消识别后再删除项目")
        active_build = (await session.execute(
            select(Build.build_id).where(
                Build.project_id == project_id,
                Build.status.in_(("queued", "running")),
            ).limit(1)
        )).scalar_one_or_none()
        if active_build:
            raise ValueError("项目正在合成，请先取消构建后再删除项目")
        from .cover import _tasks as cover_tasks
        if project_id in cover_tasks:
            raise ValueError("封面正在生成，请完成后再删除项目")

        # 收集所有 build 产物文件名，用于稍后删磁盘
        stmt_art = select(BuildArtifact.audio_filename).where(
            BuildArtifact.build_id.in_(
                select(Build.build_id).where(Build.project_id == project_id)
            )
        )
        art_filenames = [r for r in (await session.execute(stmt_art)).scalars().all() if r]

        # F-7：ZIP 可能是分片的，必须把全部分片名都收集起来（zip_filename 只是第 0 片）
        stmt_zip = select(Build.build_id, Build.zip_filename, Build.zip_filenames_json).where(
            Build.project_id == project_id
        )
        zip_names: set[str] = set()
        build_ids: list[str] = []
        for _bid, _single, _shards_json in (await session.execute(stmt_zip)).all():
            build_ids.append(_bid)
            if _single:
                zip_names.add(_single)
            if _shards_json:
                try:
                    for _d in json.loads(_shards_json) or []:
                        if isinstance(_d, dict) and _d.get("filename"):
                            zip_names.add(str(_d["filename"]))
                except Exception:
                    pass
        zip_filenames = sorted(zip_names)

        source_path = p.source_file_path

        # F-4：章节正文是独立表，用**批量 DELETE** 清理（不加 relationship 级联，
        # 否则会话会先把数千行正文全 load 进内存再逐行删，反而更慢更占内存）
        await session.execute(
            delete(ProjectChapter).where(ProjectChapter.project_id == project_id)
        )

        # 删 DB（cascade=all,delete-orphan 会自动连带 Build/BuildArtifact/ProjectCharacter/ProjectDialogue）
        await session.delete(p)
        await session.commit()

    # 删磁盘文件（在 session 关闭后做，避免占用 DB 连接）
    audio_dir = Path(settings.AUDIO_DIR)
    local_names = {fname for fname in [*art_filenames, *zip_filenames] if Path(fname).name == fname}
    for bid in build_ids:
        local_names.update(p.name for p in audio_dir.glob(f"build_{bid}_*") if p.is_file())
    for fname in local_names:
        try:
            fpath = audio_dir / fname
            if fpath.is_file():
                fpath.unlink()
        except OSError as e:
            logger.warning(f"[project_delete] 删音频文件失败: {fname} -> {e}")

    if source_path:
        try:
            sp = Path(source_path)
            if sp.is_file():
                sp.unlink()
        except OSError as e:
            logger.warning(f"[project_delete] 删源文件失败: {source_path} -> {e}")

    # 云端孤儿清理：DB 删除已提交、本地文件已删；对象存储失败只记 warning，
    # 不回滚 DB（W53 删除语义：删项目 = 删云端，失败可手动重试）。
    purge_res = {"objects": 0, "failed": 0, "skipped": True}
    try:
        purge_res = await purge_project(project_id)
    except Exception as e:  # noqa: BLE001
        logger.warning(
            "[project_delete] 清理对象存储失败 project=%s: %s: %s（DB 已删除）",
            project_id, type(e).__name__, e,
        )
        purge_res = {"objects": 0, "failed": 1, "skipped": False}

    # H-18：润色 checkpoint 现在跨 prepare 成功保留（重跑补录用），项目删除必须清理
    try:
        (Path(settings.DATA_DIR) / f"polish_{project_id}.json").unlink(missing_ok=True)
    except OSError as e:
        logger.warning(f"[project_delete] 删润色 checkpoint 失败: {e}")

    logger.info(
        f"[project_delete] project_id={project_id[:8]}... "
        f"deleted audio_files={len(art_filenames)} zips={len(zip_filenames)} "
        f"remote_objects={purge_res.get('objects', 0)} "
        f"remote_failed={purge_res.get('failed', 0)}"
    )


async def get_project_chapters(project_id: str) -> list[ChapterSummary]:
    """章节列表（不返回正文）。"""
    factory = get_session_factory()
    async with factory() as session:
        p = await session.get(Project, project_id)
        if not p:
            raise ValueError(f"项目不存在: {project_id}")
        # F-4：只查 idx/title/text_len
        return [
            ChapterSummary(idx=r.idx, title=r.title, text_len=r.text_len)
            for r in await load_chapter_rows(session, project_id)
        ]


async def get_project_chapter_detail(
    project_id: str, chapter_idx: int
) -> ChapterDetail:
    """单章详情：正文 + ProjectDialogue 逐行归属。"""
    factory = get_session_factory()
    async with factory() as session:
        p = await session.get(Project, project_id)
        if not p:
            raise ValueError(f"项目不存在: {project_id}")

        # F-4：只读目标章节那一行（不再解析全书 chapters_json）
        ch = await load_chapter(session, project_id, chapter_idx)
        if ch is None:
            raise ValueError(f"章节 {chapter_idx} 不存在")

        # 加载该章的 dialogue
        stmt = select(ProjectDialogue).where(
            ProjectDialogue.project_id == project_id,
            ProjectDialogue.chapter_idx == chapter_idx,
        ).order_by(ProjectDialogue.segment_index)
        rows = list((await session.execute(stmt)).scalars().all())

        dialogues = [
            DialogueLine(
                id=d.id,
                segment_index=d.segment_index,
                anchor_text=d.anchor_text or "",
                speaker=d.speaker or "",
                text=d.text or "",
                confidence=d.confidence,
                instruction=getattr(d, "instruction", "") or "",
            )
            for d in rows
        ]

        return ChapterDetail(
            idx=chapter_idx,
            title=ch.title or "",
            text=ch.text or "",
            dialogues=dialogues,
        )


async def update_dialogue_speaker(
    project_id: str, dialogue_id: int, speaker: str
) -> DialogueLine:
    """人工修正一条对白的说话人（LLM 归属错误时的兜底）。

    - speaker 置为人工确认值，confidence 同步置 1.0（标记"已复核"）
    - 修正后无需重跑 prepare；下次 build 时 voice_assignments[speaker]
      决定音色，段级缓存保证只有该角色的相关段重新合成
    """
    speaker = (speaker or "").strip()[:128]
    if not speaker:
        raise ValueError("speaker 不能为空")
    factory = get_session_factory()
    async with factory() as session:
        d = await session.get(ProjectDialogue, dialogue_id)
        if not d or d.project_id != project_id:
            raise ValueError(f"对白不存在: id={dialogue_id} project_id={project_id}")
        d.speaker = speaker
        d.confidence = 1.0
        await session.commit()
        await session.refresh(d)
        return DialogueLine(
            id=d.id,
            segment_index=d.segment_index,
            anchor_text=d.anchor_text or "",
            speaker=d.speaker or "",
            text=d.text or "",
            confidence=d.confidence,
            instruction=getattr(d, "instruction", "") or "",
        )


async def get_project_characters(project_id: str) -> list[CharacterWithVoice]:
    """角色 + 已分配音色。"""
    factory = get_session_factory()
    async with factory() as session:
        p = await session.get(Project, project_id)
        if not p:
            raise ValueError(f"项目不存在: {project_id}")
        stmt = select(ProjectCharacter).where(
            ProjectCharacter.project_id == project_id
        ).order_by(ProjectCharacter.id)
        rows = list((await session.execute(stmt)).scalars().all())
        return [
            CharacterWithVoice(
                id=c.id,
                name=c.name,
                gender=c.gender,
                age=c.age,
                personality=c.personality,
                canonical_name=c.canonical_name,
                assigned_voice_id=c.assigned_voice_id,
            )
            for c in rows
        ]


async def update_character_voice(
    project_id: str, character_id: int, voice_id: str | None,
) -> CharacterResp:
    """更新角色音色（voice_id 可为 None，表示清除）。"""
    if voice_id:
        from ..core.config import get_active
        from ..ai.factory import get_tts
        active = get_active("tts")[0] or "doubao"
        official_ids = {v["id"] for v in await get_tts(active).list_voices()}
        if voice_id not in official_ids:
            raise ValueError("角色音色必须属于当前激活 TTS 的官方音色库")
    factory = get_session_factory()
    async with factory() as session:
        stmt = select(ProjectCharacter).where(
            ProjectCharacter.id == character_id,
            ProjectCharacter.project_id == project_id,
        )
        c = (await session.execute(stmt)).scalar_one_or_none()
        if not c:
            raise ValueError(f"角色不存在: char_id={character_id} project_id={project_id}")
        c.assigned_voice_id = voice_id
        await session.commit()
        await session.refresh(c)
        return CharacterResp(
            id=c.id,
            name=c.name,
            assigned_voice_id=c.assigned_voice_id,
        )


# =====================================================================
# 发音规则（pronunciation rules）：实现已迁移到 services/pronunciation.py
# 这里 re-export 保持既有 import 兼容（routes / build 仍在用）：
#   from .project import PronunciationRule, apply_pronunciation_rules, ...
# =====================================================================
from .pronunciation import (  # noqa: E402,F401
    PronunciationRule,
    PronunciationRuleInput,
    apply_pronunciation_rules,
    create_pronunciation_rule,
    delete_pronunciation_rule,
    list_pronunciation_rules,
    update_pronunciation_rule,
)
