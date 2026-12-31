from __future__ import annotations
import json as _json
import logging
import time as _time
import urllib.parse
from pathlib import Path
from typing import Literal
from fastapi import APIRouter, Depends, HTTPException, Request, UploadFile, File, Form
from fastapi.responses import FileResponse, RedirectResponse, Response
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..db.session import get_session_factory
from ..db.models import Build, BuildArtifact, Project, User
from ..ai.factory import get_tts, get_tts_by_voice_id
from ..core.config import is_sensitive_setting_key, settings
from ..services.auth import (
    authenticate,
    create_access_token,
    decode_token,
    get_user_by_username,
    LoginResp,
    UserInfo,
    change_password,
    login as auth_service_login,
)
from ..services.library import (
    LibraryError,
    get_catalog,
    import_library_book,
    load_catalog,
)
from ..services.project import (
    create_project,
    import_file as project_import_file,
    import_text as project_import_text,
    trigger_prepare_project,
    cancel_prepare_project,
    get_project,
    list_projects,
    update_project,
    generate_project_metadata,
    delete_project,
    get_project_chapters,
    get_project_chapter_detail,
    get_project_characters,
    update_character_voice,
    update_dialogue_speaker,
    DialogueLine,
    list_pronunciation_rules,
    create_pronunciation_rule,
    update_pronunciation_rule,
    delete_pronunciation_rule,
    ProjectResp,
    ProjectDetailResp,
    ProjectListItem,
    ProjectPrepareResp,
    ProjectPrepareTriggerResp,
    ProjectPrepareCancelResp,
    ChapterSummary,
    ChapterDetail,
    CharacterWithVoice,
    CharacterResp,
    PronunciationRule,
    PronunciationRuleInput,
)
from ..services.ownership import (
    is_admin_user,
    get_project_for_user,
    assert_project_writable,
    claim_orphan_projects,
)
from ..services.media_sign import (
    issue_media_token,
    consume_media_token,
    ensure_cleanup_started as ensure_media_cleanup_started,
)
from ..services.build import (
    start_build,
    get_build,
    list_builds,
    get_build_status,
    delete_build,
    cancel_build,
    pause_build,
    resume_build,
    retry_failed_build,
    _ensure_project_not_running,
    _parse_zip_shards,
    BuildResp,
    BuildDetailResp,
    BuildListItem,
    BuildStatusResp,
)
from ..services.book_split import strip_chapter_prefix
from ..services.storage import get_storage, media_key
from ..services.audio_seek import ensure_chapter_seekable

logger = logging.getLogger(__name__)


# =====================================================================
# P1-6: X-Tt-Logid 全链路透传
# 豆包 TTS 异常对象可能带 `logid` 属性（DoubaoTTSResponseError /
# DoubaoTTSResponseV3Error / RuntimeError 子类）。routes.py 在 5xx 响应里
# 附上 logid 字段，方便前端/日志按 logid 反查。
# =====================================================================
def _extract_logid_from_exc(e: BaseException) -> str | None:
    """从异常对象里尝试提取 logid（按 P1-6 约定的属性名）。"""
    logid = getattr(e, "logid", None)
    if logid:
        return str(logid)
    # 沿 __cause__ 链向上找
    cause = getattr(e, "__cause__", None)
    if cause is not None and cause is not e:
        return _extract_logid_from_exc(cause)
    return None


def _http_exc_with_logid(status: int, msg: str, e: BaseException) -> HTTPException:
    """构造 HTTPException；若 e 带 logid 则附到 detail dict 的 logid 字段。"""
    logid = _extract_logid_from_exc(e)
    if logid:
        return HTTPException(
            status_code=status,
            detail={"message": msg, "logid": logid},
        )
    return HTTPException(status_code=status, detail=msg)


# =====================================================================
# 上传辅助：流式读取 + 立即超限拒绝（避免整文件先读入内存）
# P1 #8：分块累加 read_count，超出 max_bytes 立即 413；客户端断开时让连接
# 自然结束；不支持重新协商（Tomcat-style 413）。
# =====================================================================
async def _read_upload_with_limit(
    file: UploadFile, max_bytes: int, chunk_size: int = 64 * 1024
) -> bytes:
    """流式读取 UploadFile 直到 EOF 或超 max_bytes。超限时抛 413。
    
    - 文件大小未知（无法预判 content-length）也按流式处理；
    - 单块大小 chunk_size，足够缓冲 / 内存友好；
    - 抛 HTTPException(413) 由 FastAPI 捕获并返回。
    """
    total = 0
    buf = bytearray()
    while True:
        chunk = await file.read(chunk_size)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(
                413,
                f"上传内容过大（> {max_bytes} bytes），已收到 {total} 后终止",
            )
        buf.extend(chunk)
    return bytes(buf)


# 业务路由：所有 endpoint 默认强制 JWT 鉴权（dependencies 在 get_current_user 定义后追加）
router = APIRouter(prefix="/api", tags=["novel-tts"])

# auth 路由：无鉴权（登录本身不需要 token；me/change-password/logout 在 endpoint 内显式 Depends）
auth_router = APIRouter(prefix="/api/auth", tags=["auth"])

# 公开路由：/health 仅用于运维健康检查，不要求登录
public_router = APIRouter(prefix="/api", tags=["public"])


async def get_db() -> AsyncSession:
    factory = get_session_factory()
    async with factory() as s:
        yield s


# =====================================================================
# 鉴权：JWT 依赖 + /api/auth/* 路由
# =====================================================================

# auto_error=False 让 401 由我们自己抛（带 WWW-Authenticate 头）
_bearer = HTTPBearer(auto_error=False)


async def get_current_user(
    creds: HTTPAuthorizationCredentials | None = Depends(_bearer),
    token: str | None = None,
) -> User:
    """
    JWT 鉴权依赖。所有需要登录的 /api/* 路由通过 Depends(get_current_user) 强制校验。
    DISABLE_AUTH=True 时直接放行（仅本地调试/测试用）。

    token 来源（优先级）：
      1. Authorization: Bearer <token> 头（前端 fetch 默认走这里）
      2. ?token=<jwt> 查询参数（浏览器 <a href download> / <audio src> 无法设头时的兜底）
    """
    if settings.DISABLE_AUTH:
        # 测试模式：放行。无 token 时返回一个虚拟 admin（保证非 None）
        user = await get_user_by_username(settings.SEED_ADMIN_USER)
        if not user:
            # 极端情况：DB 还没 seed，构造一个临时 User
            user = User(id=0, username="disabled-auth", password_hash="", is_active=True)
        return user

    # 解析原始 token：优先 header，回退到查询参数
    raw_token: str | None = None
    if creds and creds.scheme.lower() == "bearer":
        raw_token = creds.credentials
    elif token:
        raw_token = token
    if not raw_token:
        raise HTTPException(
            status_code=401,
            detail="未提供认证 token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    username = decode_token(raw_token)
    if not username:
        raise HTTPException(
            status_code=401,
            detail="token 无效或已过期",
            headers={"WWW-Authenticate": "Bearer"},
        )
    user = await get_user_by_username(username)
    if not user or not user.is_active:
        raise HTTPException(
            status_code=401,
            detail="用户不存在或已禁用",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user


# 现在 get_current_user 已定义，给业务 router 追加全局 dependencies
router.dependencies = [Depends(get_current_user)]


def _decode_token_for_static(raw_token: str, settings) -> str | None:
    """供 StaticFiles 调用的精简鉴权：校验 token 签名/有效性，返回 username。

    与 get_current_user 共享 decode_token；返回 username 而不是 User 对象，
    因为 /media 调用方拿到 username 后会自己按需查 DB 完成归属校验
    （P1 #5）。
    """
    if settings.DISABLE_AUTH:
        return None
    username = decode_token(raw_token)
    if not username:
        raise HTTPException(
            status_code=401,
            detail="token 无效或已过期",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return username


# ---------- Auth Requests ----------

class LoginRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=64)
    password: str = Field(..., min_length=1, max_length=128)


class ChangePasswordRequest(BaseModel):
    old_password: str = Field(..., min_length=1, max_length=128)
    new_password: str = Field(..., min_length=6, max_length=128)


@auth_router.post("/login", response_model=LoginResp)
async def api_auth_login(req: LoginRequest, request: Request):
    """登录：用户名 + 密码 → JWT。"""
    # P1 #9 速率限制：每 IP 每分钟 5 次登录尝试
    from ..services.rate_limit import enforce_login_rate_limit
    await enforce_login_rate_limit(request)
    t0 = _time.perf_counter()
    remote = request.client.host if request.client else "?"
    logger.info(
        f"[HTTP] POST /api/auth/login client={remote} username={req.username!r}"
    )
    try:
        login_resp = await auth_service_login(req.username, req.password)
        elapsed_ms = int((_time.perf_counter() - t0) * 1000)
        logger.info(
            f"[HTTP] 200 /api/auth/login client={remote} "
            f"username={login_resp.user.username!r} "
            f"must_change_password={login_resp.must_change_password} total_ms={elapsed_ms}"
        )
        return login_resp
    except HTTPException:
        raise
    except ValueError as e:
        msg = str(e)
        # prod 安全拦截（默认 admin/admin 默认密码 → 禁登）这类明确"权限/策略拒绝"，返回 403；
        # 其余（用户名/密码错误等鉴权失败）返回 401（旧契约）
        if any(x in msg for x in (
            "生产环境需先修改默认",
            "STRICT_PROD_SECURITY",
            "请联系管理员",
            "默认 admin 密码",
        )):
            logger.warning(
                f"[HTTP] 403 /api/auth/login client={remote} "
                f"username={req.username!r} -> {e}"
            )
            raise HTTPException(403, msg)
        logger.warning(
            f"[HTTP] 401 /api/auth/login client={remote} "
            f"username={req.username!r} -> {e}"
        )
        raise HTTPException(401, msg)
    except Exception as e:
        logger.error(
            f"[HTTP] 500 /api/auth/login -> {type(e).__name__}: {e}",
            exc_info=True,
        )
        raise HTTPException(500, f"登录失败: {type(e).__name__}: {e}")


@auth_router.get("/me", response_model=UserInfo)
async def api_auth_me(current: User = Depends(get_current_user)):
    """返回当前登录用户信息（用于前端刷新页面后校验 token 有效性）。"""
    return UserInfo(
        id=current.id,
        username=current.username,
        is_active=current.is_active,
        created_at=current.created_at.isoformat() if current.created_at else None,
    )


@auth_router.post("/change-password")
async def api_auth_change_password(
    req: ChangePasswordRequest,
    current: User = Depends(get_current_user),
):
    """修改自己的密码（admin 首次登录强制改密会在此接口把 must_change_password 置 False）。"""
    try:
        res = await change_password(
            username=current.username,
            old_password=req.old_password,
            new_password=req.new_password,
            is_admin_self_change=True,
        )
        logger.info(f"[auth] 用户 {current.username!r} 修改了密码")
        return res
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        logger.error(f"[auth] 改密失败 user={current.username!r} -> {type(e).__name__}: {e}")
        raise HTTPException(500, f"改密失败: {type(e).__name__}: {e}")


@auth_router.post("/logout")
async def api_auth_logout(current: User = Depends(get_current_user)):
    """
    无状态 JWT 注销：服务端不存黑名单（单机单用户场景没必要）。
    前端清掉本地 token 即可。这里只是占位返回 ok，方便前端统一调用。
    """
    return {"ok": True}


# ---------- Requests ----------

class PrepareRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=50000)
    enable_polish: bool = True


class SynthesizeRequest(BaseModel):
    job_id: str
    voice_assignments: dict[str, str] = Field(default_factory=dict)
    narrator_voice_id: str
    segment_overrides: dict[int, str] | None = None
    speed: float = Field(default=1.0, ge=0.5, le=2.0)


class TtsPreviewRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=500)
    voice_id: str
    speed: float = Field(default=1.0, ge=0.5, le=2.0)


# ---------- Health & Voices ----------

@public_router.get("/health")
async def health():
    return {"status": "ok", "service": "novel-tts"}


@router.get("/voices")
async def api_list_voices(
    tts_provider: str | None = None,
    free_only: bool = False,
    current: User = Depends(get_current_user),
):
    """只列出设置页激活 TTS 的官方音色。"""
    try:
        return await list_voices(tts_provider, free_only=free_only)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


async def list_voices(
    tts_provider: str | None = None,
    *,
    free_only: bool = False,
):
    """服务层音色池；不接受与激活 TTS 不一致的厂商。"""
    from ..core.config import get_active
    from ..ai.factory import get_tts

    active, _, _ = get_active("tts")
    active = active or "doubao"
    if active not in ("doubao", "minimax"):
        raise ValueError("请先在设置页激活豆包或 MiniMax TTS")
    if tts_provider and tts_provider.lower() != active:
        raise ValueError(f"当前激活 TTS 为 {active}，不能请求 {tts_provider} 音色")
    final = await get_tts(active).list_voices()

    # P2-5：free_only 过滤。只保留豆包 (provider=doubao) 且 free=True 的音色。
    if free_only:
        final = [
            v for v in final
            if v.get("provider") == "doubao"
            and v.get("free") is True
        ]

    return {"voices": final, "count": len(final)}


@router.get("/doubao/models/options")
async def api_doubao_model_options(current: User = Depends(get_current_user)):
    """豆包官方系统 TTS 模型选项。"""
    from ..ai.providers.doubao.models import get_all_options
    return get_all_options()


# ---------- Chapter & Book 路由已移除（项目制统一入口：/api/projects/*）----------
# 已删除：
#   POST /api/chapter/prepare        → 旧单章模式（移除）
#   POST /api/chapter/synthesize     → 旧单章模式（移除）
#   POST /api/book/upload            → 旧整本模式（移除）
#   POST /api/book/prepare           → 旧整本模式（移除）
#   POST /api/book/synthesize        → 旧整本模式（移除）
#   GET  /api/book/{job_id}/status   → 旧整本模式（移除）
#   GET  /api/book/{job_id}/download-all → 旧整本模式（移除）
#   GET  /api/book/{job_id}/chapters/{idx}/download → 旧整本模式（移除）


@router.post("/tts/preview")
async def api_tts_preview(
    req: TtsPreviewRequest,
    request: Request,
    current: User = Depends(get_current_user),
):
    t0 = _time.perf_counter()
    remote = request.client.host if request.client else "?"
    logger.info(
        f"[HTTP] POST /api/tts/preview client={remote} "
        f"voice={req.voice_id} text_len={len(req.text)} speed={req.speed}"
    )
    try:
        from ..core.config import get_active
        from ..ai.factory import get_tts
        active = get_active("tts")[0] or "doubao"
        if req.voice_id not in {v["id"] for v in (await list_voices())["voices"]}:
            raise HTTPException(400, f"音色不属于当前激活 TTS {active} 的官方音色库")
        tts = get_tts(active)
        audio_dir = Path(settings.AUDIO_DIR)
        audio_dir.mkdir(parents=True, exist_ok=True)
        # 试听文件不属于 Build，过期后清理，避免反复试听持续占满磁盘。
        cutoff = _time.time() - 24 * 60 * 60
        for stale in audio_dir.glob("preview_*.mp3"):
            try:
                if stale.stat().st_mtime < cutoff:
                    stale.unlink()
            except OSError:
                pass
        import uuid as _uuid
        fname = f"preview_u{current.id}_{_uuid.uuid4().hex}.mp3"
        fpath = str(audio_dir / fname)
        path, dur_ms = await tts.synthesize_to_file(
            req.text, req.voice_id, fpath, speed=req.speed
        )
        elapsed_ms = int((_time.perf_counter() - t0) * 1000)
        logger.info(
            f"[HTTP] 200 /api/tts/preview voice={req.voice_id} "
            f"dur_ms={dur_ms} total_ms={elapsed_ms}"
        )
        return {
            "audio_filename": fname,
            "audio_url": f"/media/{fname}",
            "duration_ms": dur_ms,
        }
    except HTTPException:
        raise
    except Exception as e:
        elapsed_ms = int((_time.perf_counter() - t0) * 1000)
        logger.error(
            f"[HTTP] 500 /api/tts/preview client={remote} "
            f"voice={req.voice_id} total_ms={elapsed_ms} -> "
            f"{type(e).__name__}: {e}",
            exc_info=True,
        )
        raise _http_exc_with_logid(500, f"TTS 失败: {type(e).__name__}: {e}", e)


# =====================================================================
# 项目制 API（新架构：Project → Build → BuildArtifact）
# =====================================================================


# ---------- Requests ----------

class CreateProjectRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=256)


class ImportTextRequest(BaseModel):
    text: str = Field(..., min_length=1)
    filename_hint: str = Field(default="pasted_text.txt", max_length=256)


class LibraryBookResp(BaseModel):
    uid: str
    title: str
    author: str = ""
    category: str = ""
    category_slug: str = ""
    chapter_count: int = 0
    word_count: int = 0
    size_bytes: int = 0
    status: str = ""


class LibraryCategoryResp(BaseModel):
    name: str
    slug: str = ""
    count: int = 0
    chapters: int = 0
    txt_bytes: int = 0


class LibraryInfoResp(BaseModel):
    name: str
    prefix: str
    generated_at: str
    totals: dict
    categories: list[LibraryCategoryResp]
    cached_at: float


class LibraryBooksResp(BaseModel):
    total: int
    items: list[LibraryBookResp]


class LibraryImportRequest(BaseModel):
    uid: str = Field(..., min_length=1, max_length=128)


class UpdateProjectRequest(BaseModel):
    name: str | None = Field(default=None, max_length=256)
    description: str | None = Field(default=None, max_length=5000)
    tags: str | None = Field(default=None, max_length=256)
    book_category: str | None = Field(default=None, max_length=64)
    # 喜马拉雅专辑卖点限制 20 字（中文按字符计）。
    selling_points: str | None = Field(default=None, max_length=20)
    default_narrator_voice_id: str | None = None
    default_speed: float | None = Field(default=None, ge=0.5, le=2.0)
    cover_color: str | None = None


class UpdateCharacterVoiceRequest(BaseModel):
    voice_id: str | None = None  # None 表示清除


class StartBuildRequest(BaseModel):
    voice_assignments: dict[str, str] = Field(default_factory=dict)
    narrator_voice_id: str = ""
    default_male_voice_id: str = ""
    default_female_voice_id: str = ""
    speed: float = Field(default=1.0, ge=0.5, le=2.0)
    # 构建模式（Task 4/8 新增）。多播剧（Seed-Audio）模式已下线，
    # 有效值只剩 "classic"；None = 调用方未指定 → 由 build 层回落到
    # Project.default_build_mode，再兜底 classic。
    # 显式传 "classic" 表示「明确要 classic」，不再被项目默认值覆盖。
    mode: Literal["classic"] | None = Field(default=None)
    tts_provider: str | None = Field(default=None)
    # 旁白情感/风格指令（可选；角色的在 ProjectCharacter 上配置）
    narrator_emotion: str = Field(default="", max_length=32)
    narrator_instruction: str = Field(default="", max_length=512)


class CancelBuildRequest(BaseModel):
    reason: str | None = Field(default=None, max_length=200)


class RetryFailedBuildRequest(BaseModel):
    """失败章重试。默认仅重跑失败章（失败章列表来源：failed_chapters_json 或 Artifact.status==failed）。

    H-5：chapters 显式指定要重跑的章（0-based chapter_idx，与 artifacts 对齐），
    并入重合成集合 —— 用于质检可疑章重跑 / 用户手动指定；其余章硬链接复用原音频。
    """
    force_restart_failed_only: bool = True
    chapters: list[int] | None = None


def _direct_object_url(
    project_id: str, build_id: str, filename: str | None,
    *, download_name: str | None = None,
) -> str | None:
    """G-4/G-5：对象存储产物的签名下载链接；local 后端返回 None。

    用于「本地副本已按决策 6 清理」的场景：此时本地文件不存在是**正常状态**，
    应把请求重定向到对象存储，而不是报 404。
    download_name：给 COS 的 ResponseContentDisposition，保证下载文件名是书名/章节区间，
    而不是内部 build_id 文件名。
    """
    if not filename:
        return None
    st = get_storage()
    if not st.archives_remotely:
        return None
    return st.url(
        media_key(project_id, build_id, filename),
        filename=download_name,
        disposition="attachment" if download_name else "inline",
    )


def _safe_download_name_build(book_title: str | None, build_id: str, ext: str) -> str:
    """构造 build 下载文件名（中文 + fallback 安全），ext 带点。"""
    base = (book_title or "").strip() or f"有声书_{build_id[:8]}"
    for ch in '\\/:*?"<>|\r\n\t':
        base = base.replace(ch, "_")
    base = base[:100].strip() or f"有声书_{build_id[:8]}"
    return f"{base}{ext}"


# ---------- 项目 CRUD ----------

@router.post("/projects", response_model=ProjectResp)
async def api_create_project(
    req: CreateProjectRequest,
    request: Request,
    current: User = Depends(get_current_user),
):
    """创建项目（status=draft）。P1 #5：显式写入 owner_user_id。"""
    t0 = _time.perf_counter()
    remote = request.client.host if request.client else "?"
    logger.info(
        f"[HTTP] POST /api/projects client={remote} "
        f"user={current.username!r} name={req.name!r}"
    )
    try:
        resp = await create_project(req.name, owner_user_id=current.id)
        elapsed_ms = int((_time.perf_counter() - t0) * 1000)
        logger.info(
            f"[HTTP] 200 /api/projects project_id={resp.project_id[:8]}... total_ms={elapsed_ms}"
        )
        return resp
    except Exception as e:
        logger.error(f"[HTTP] 500 /api/projects -> {type(e).__name__}: {e}", exc_info=True)
        raise HTTPException(500, f"创建项目失败: {type(e).__name__}: {e}")


@router.get("/projects", response_model=list[ProjectListItem])
async def api_list_projects(
    request: Request,
    current: User = Depends(get_current_user),
):
    """项目列表。P1 #5：按当前用户过滤（admin 看全部）。"""
    try:
        if is_admin_user(current):
            return await list_projects(admin_view=True)
        return await list_projects(
            owner_user_id=current.id, include_orphan=True
        )
    except Exception as e:
        logger.error(f"[HTTP] 500 /api/projects -> {type(e).__name__}: {e}", exc_info=True)
        raise HTTPException(500, f"列表查询失败: {type(e).__name__}: {e}")


@router.get("/projects/{project_id}", response_model=ProjectDetailResp)
async def api_get_project(
    project_id: str,
    request: Request,
    current: User = Depends(get_current_user),
):
    """项目详情（含 chapters 摘要 + characters + 最近 build）。P1 #5：归属校验。"""
    factory = get_session_factory()
    async with factory() as s:
        await get_project_for_user(s, project_id, current)
    try:
        return await get_project(project_id)
    except ValueError as e:
        raise HTTPException(404 if str(e).startswith("项目不存在") else 400, str(e))
    except Exception as e:
        logger.error(
            f"[HTTP] 500 /api/projects/{project_id} -> {type(e).__name__}: {e}",
            exc_info=True,
        )
        raise HTTPException(500, f"详情查询失败: {type(e).__name__}: {e}")


@router.patch("/projects/{project_id}", response_model=ProjectResp)
async def api_update_project(
    project_id: str,
    req: UpdateProjectRequest,
    request: Request,
    current: User = Depends(get_current_user),
):
    """更新项目名称/备注/标签/配置。P1 #5：写权限校验。"""
    factory = get_session_factory()
    async with factory() as s:
        await assert_project_writable(s, project_id, current)
    try:
        return await update_project(
            project_id,
            name=req.name,
            description=req.description,
            tags=req.tags,
            book_category=req.book_category,
            selling_points=req.selling_points,
            default_narrator_voice_id=req.default_narrator_voice_id,
            default_speed=req.default_speed,
            cover_color=req.cover_color,
        )
    except ValueError as e:
        raise HTTPException(404 if str(e).startswith("项目不存在") else 400, str(e))
    except Exception as e:
        logger.error(
            f"[HTTP] 500 PATCH /api/projects/{project_id} -> {type(e).__name__}: {e}",
            exc_info=True,
        )
        raise HTTPException(500, f"更新失败: {type(e).__name__}: {e}")


@router.post("/projects/{project_id}/metadata/generate", response_model=ProjectResp)
async def api_generate_project_metadata(
    project_id: str, current: User = Depends(get_current_user),
):
    """用当前 LLM 重新生成书籍资料与当前 TTS 旁白，供已有项目补填。"""
    async with get_session_factory()() as session:
        await assert_project_writable(session, project_id, current)
    try:
        return await generate_project_metadata(project_id, overwrite=True)
    except ValueError as exc:
        raise HTTPException(404 if str(exc).startswith("项目不存在") else 400, str(exc))


@router.post("/projects/{project_id}/cover/upload")
async def api_upload_cover(
    project_id: str, file: UploadFile = File(...), current: User = Depends(get_current_user),
):
    from ..services.cover import MAX_IMAGE_BYTES, upload_cover, cover_status
    async with get_session_factory()() as session:
        await assert_project_writable(session, project_id, current)
    data = await _read_upload_with_limit(file, MAX_IMAGE_BYTES)
    try:
        await upload_cover(project_id, data)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return await cover_status(project_id)


@router.post("/projects/{project_id}/cover/generate")
async def api_generate_cover(project_id: str, current: User = Depends(get_current_user)):
    from ..services.cover import start_cover_generation
    async with get_session_factory()() as session:
        await assert_project_writable(session, project_id, current)
    try:
        return await start_cover_generation(project_id)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.delete("/projects/{project_id}/cover")
async def api_remove_cover(project_id: str, current: User = Depends(get_current_user)):
    from ..services.cover import remove_cover, cover_status
    async with get_session_factory()() as session:
        await assert_project_writable(session, project_id, current)
    try:
        await remove_cover(project_id)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return await cover_status(project_id)


@router.get("/projects/{project_id}/cover/status")
async def api_cover_status(project_id: str, current: User = Depends(get_current_user)):
    from ..services.cover import cover_status
    async with get_session_factory()() as session:
        await get_project_for_user(session, project_id, current)
    return await cover_status(project_id)


@router.get("/projects/{project_id}/cover")
async def api_get_cover(project_id: str, current: User = Depends(get_current_user)):
    from ..services.cover import read_cover
    async with get_session_factory()() as session:
        await get_project_for_user(session, project_id, current)
    try:
        result = await read_cover(project_id)
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    if not result:
        raise HTTPException(404, "尚未设置封面")
    data, mime = result
    return Response(data, media_type=mime, headers={"Cache-Control": "private, no-store"})


@router.delete("/projects/{project_id}")
async def api_delete_project(
    project_id: str,
    request: Request,
    current: User = Depends(get_current_user),
):
    """删除项目（级联删除 DB + 磁盘文件）。项目正在合成（Build 运行中）时拒绝删除。
    P1 #5：归属校验 + 写权限校验。"""
    factory = get_session_factory()
    async with factory() as s:
        await assert_project_writable(s, project_id, current)
    try:
        await _ensure_project_not_running(project_id, action="删除项目")
        await delete_project(project_id)
        return {"ok": True, "project_id": project_id}
    except ValueError as e:
        # 来自 _ensure_project_not_running 的"项目正在运行"错误 → 409 冲突
        raise HTTPException(409, str(e))
    except Exception as e:
        logger.error(
            f"[HTTP] 500 DELETE /api/projects/{project_id} -> {type(e).__name__}: {e}",
            exc_info=True,
        )
        raise HTTPException(500, f"删除失败: {type(e).__name__}: {e}")


# ---------- 公共书库（从书库导入） ----------

@router.get("/library", response_model=LibraryInfoResp)
async def api_library_info(
    refresh: bool = False,
    current: User = Depends(get_current_user),
):
    """书库概览：分类、总量、索引生成时间。refresh=1 时强制重拉 index.json。"""
    try:
        cat = await load_catalog(force=refresh)
    except LibraryError as e:
        raise HTTPException(503, str(e))
    except Exception as e:
        logger.error(f"[HTTP] 500 GET /api/library -> {type(e).__name__}: {e}", exc_info=True)
        raise HTTPException(500, f"读取书库失败: {type(e).__name__}: {e}")
    return LibraryInfoResp(
        name=cat.name,
        prefix=cat.prefix,
        generated_at=cat.generated_at,
        totals=cat.totals,
        categories=[LibraryCategoryResp(**c) for c in cat.categories if c.get("name")],
        cached_at=cat.loaded_at,
    )


@router.get("/library/books", response_model=LibraryBooksResp)
async def api_library_books(
    category: str | None = None,
    q: str | None = None,
    limit: int = 40,
    offset: int = 0,
    current: User = Depends(get_current_user),
):
    """书库书目：按分类过滤 + 标题/作者关键字搜索，分页返回（内存过滤，毫秒级）。"""
    limit = max(1, min(int(limit), 200))
    offset = max(0, int(offset))
    try:
        cat = await get_catalog()
    except LibraryError as e:
        raise HTTPException(503, str(e))
    except Exception as e:
        logger.error(
            f"[HTTP] 500 GET /api/library/books -> {type(e).__name__}: {e}", exc_info=True,
        )
        raise HTTPException(500, f"读取书库失败: {type(e).__name__}: {e}")
    total, books = cat.query(category=category, q=q, limit=limit, offset=offset)
    return LibraryBooksResp(
        total=total,
        items=[LibraryBookResp(**b.to_public()) for b in books],
    )


@router.post("/projects/{project_id}/import-library", response_model=ProjectResp)
async def api_project_import_library(
    project_id: str,
    req: LibraryImportRequest,
    request: Request,
    current: User = Depends(get_current_user),
):
    """从公共书库导入：按 uid 回源 TXT 到项目（等价于上传文件）。"""
    factory = get_session_factory()
    async with factory() as s:
        await assert_project_writable(s, project_id, current)
    remote = request.client.host if request.client else "?"
    t0 = _time.perf_counter()
    logger.info(
        f"[HTTP] POST /api/projects/{project_id[:8]}.../import-library "
        f"client={remote} user={current.username!r} uid={req.uid}"
    )
    try:
        resp = await import_library_book(project_id, req.uid)
    except LibraryError as e:
        raise HTTPException(409, str(e))
    except ValueError as e:
        raise HTTPException(404 if str(e).startswith("项目不存在") else 400, str(e))
    except Exception as e:
        logger.error(
            f"[HTTP] 500 /api/projects/{project_id[:8]}.../import-library -> "
            f"{type(e).__name__}: {e}",
            exc_info=True,
        )
        raise HTTPException(500, f"导入失败: {type(e).__name__}: {e}")
    elapsed_ms = int((_time.perf_counter() - t0) * 1000)
    logger.info(
        f"[HTTP] 200 /api/projects/{project_id[:8]}.../import-library total_ms={elapsed_ms}"
    )
    return resp


# ---------- 文件导入 + 识别 ----------

@router.post("/projects/{project_id}/import", response_model=ProjectResp)
async def api_project_import(
    project_id: str,
    request: Request,
    file: UploadFile = File(...),
    current: User = Depends(get_current_user),
):
    """上传/替换项目源文件（multipart/form-data）。P1 #5：写权限校验；P1 #8：流式读取。"""
    factory = get_session_factory()
    async with factory() as s:
        await assert_project_writable(s, project_id, current)
    t0 = _time.perf_counter()
    remote = request.client.host if request.client else "?"
    MAX_SIZE = 50 * 1024 * 1024
    # P1 #8：流式读取，超 50MB 立即 413。
    content = await _read_upload_with_limit(file, MAX_SIZE)
    # P1 #8：ZIP-bomb 防御 —— 简单压缩比校验。客户端声明的 content-length 与
    # 实际读到的 bytes 比例超过 100x 视为可疑，直接拒绝。
    declared = request.headers.get("content-length")
    if declared:
        try:
            ratio = len(content) / max(int(declared), 1)
            if ratio > 100.0:
                logger.warning(
                    f"[upload] 可疑压缩比 client={remote} "
                    f"declared={declared} actual={len(content)} ratio={ratio:.1f}x"
                )
                raise HTTPException(
                    400,
                    f"压缩比异常 ({ratio:.1f}x)，疑似 zip-bomb；请检查源文件",
                )
        except ValueError:
            pass
    logger.info(
        f"[HTTP] POST /api/projects/{project_id[:8]}.../import "
        f"client={remote} user={current.username!r} filename={file.filename} size={len(content)}"
    )
    try:
        resp = await project_import_file(project_id, content, file.filename or "book.txt")
        elapsed_ms = int((_time.perf_counter() - t0) * 1000)
        logger.info(
            f"[HTTP] 200 /api/projects/{project_id[:8]}.../import total_ms={elapsed_ms}"
        )
        return resp
    except ValueError as e:
        raise HTTPException(404 if str(e).startswith("项目不存在") else 400, str(e))
    except RuntimeError as e:
        raise HTTPException(409, str(e))
    except Exception as e:
        logger.error(
            f"[HTTP] 500 /api/projects/{project_id[:8]}.../import -> "
            f"{type(e).__name__}: {e}",
            exc_info=True,
        )
        raise HTTPException(500, f"导入失败: {type(e).__name__}: {e}")


@router.post("/projects/{project_id}/import-text", response_model=ProjectResp)
async def api_project_import_text(
    project_id: str,
    req: ImportTextRequest,
    request: Request,
    current: User = Depends(get_current_user),
):
    """粘贴文本导入项目（浏览器直接粘贴小说正文）。P1 #5：写权限校验。"""
    factory = get_session_factory()
    async with factory() as s:
        await assert_project_writable(s, project_id, current)
    t0 = _time.perf_counter()
    remote = request.client.host if request.client else "?"
    text_len = len(req.text.encode("utf-8"))
    logger.info(
        f"[HTTP] POST /api/projects/{project_id[:8]}.../import-text "
        f"client={remote} user={current.username!r} text_len={text_len} hint={req.filename_hint!r}"
    )
    # 大小限制：50MB UTF-8 上限 = ~1700 万字（对中文 txt 绰绰有余）
    MAX_LEN = 50 * 1024 * 1024
    if text_len > MAX_LEN:
        raise HTTPException(413, f"粘贴内容过大: {text_len} 字节 > {MAX_LEN} 字节（50MB）")
    try:
        resp = await project_import_text(
            project_id,
            text=req.text,
            filename_hint=req.filename_hint,
        )
        elapsed_ms = int((_time.perf_counter() - t0) * 1000)
        logger.info(
            f"[HTTP] 200 /api/projects/{project_id[:8]}.../import-text total_ms={elapsed_ms}"
        )
        return resp
    except ValueError as e:
        raise HTTPException(404 if str(e).startswith("项目不存在") else 400, str(e))
    except RuntimeError as e:
        raise HTTPException(409, str(e))
    except Exception as e:
        logger.error(
            f"[HTTP] 500 /api/projects/{project_id[:8]}.../import-text -> "
            f"{type(e).__name__}: {e}",
            exc_info=True,
        )
        raise HTTPException(500, f"导入失败: {type(e).__name__}: {e}")


class PrepareTriggerReq(BaseModel):
    """强制重新识别选项。force=True 时清 checkpoint 真正重跑。

    scope: "dialogue"（默认，重跑对白归属+情绪，保留角色/润色）| "all"（角色识别等也重做）。
    """
    force: bool = False
    scope: str = "dialogue"


@router.post(
    "/projects/{project_id}/prepare",
    response_model=ProjectPrepareTriggerResp,
    status_code=202,
)
async def api_project_prepare(
    project_id: str,
    request: Request,
    req: PrepareTriggerReq | None = None,
    current: User = Depends(get_current_user),
):
    """
    触发识别（后台异步执行，HTTP 202 立即返回）。
    执行路径：切章 → 角色识别（50k 切片）→ 角色 dedup → 对白归属（14 章/批）→ 音色推荐 → 落库。
    进度/错误请轮询 GET /projects/{project_id}，读取 prepare_progress：
      - stage: start / split / characters / dedup / dialogues / voice_recs / done
      - last_error / last_error_at：失败时带具体原因（切章失败、LLM 429 等）
      - char_slice_total / char_slice_completed_n / char_failed_slices：角色识别进度
      - dialogue_total_batches / dialogue_completed_chapters_count / dialogue_failed_batches：对白归属进度
    P1 #5：写权限校验。
    """
    # P1 #9 速率限制：每 (user, project) 每分钟 3 次 prepare 触发
    from ..services.rate_limit import enforce_prepare_rate_limit
    await enforce_prepare_rate_limit(request, user_id=current.id, project_id=project_id)
    factory = get_session_factory()
    async with factory() as s:
        await assert_project_writable(s, project_id, current)
    t0 = _time.perf_counter()
    remote = request.client.host if request.client else "?"
    logger.info(
        f"[HTTP] POST /api/projects/{project_id[:8]}.../prepare "
        f"client={remote} user={current.username!r}"
    )
    try:
        resp = await trigger_prepare_project(
            project_id,
            force=bool(req.force) if req else False,
            scope=(req.scope if req and req.scope else "dialogue"),
            enqueue_only=True,
        )
        elapsed_ms = int((_time.perf_counter() - t0) * 1000)
        logger.info(
            f"[HTTP] 202 /api/projects/{project_id[:8]}.../prepare "
            f"triggered total_ms={elapsed_ms}"
        )
        return resp
    except ValueError as e:
        raise HTTPException(404 if str(e).startswith("项目不存在") else 400, str(e))
    except RuntimeError as e:
        raise HTTPException(409 if "正在合成" in str(e) else 400, str(e))
    except Exception as e:
        logger.error(
            f"[HTTP] 500 /api/projects/{project_id[:8]}.../prepare -> "
            f"{type(e).__name__}: {e}",
            exc_info=True,
        )
        # 触发阶段异常（非后台执行期）返回具体错误，方便前端直接提示
        raise HTTPException(
            500,
            f"触发识别失败: {type(e).__name__}: {e}",
        )


@router.post(
    "/projects/{project_id}/prepare/cancel",
    response_model=ProjectPrepareCancelResp,
)
async def api_project_prepare_cancel(
    project_id: str,
    request: Request,
    current: User = Depends(get_current_user),
):
    """
    H-2：取消正在运行的识别（prepare）。

    - 后台任务被取消，但**不算失败**：项目状态从 preparing 恢复为 imported，
      progress_json 写 stage=cancelled（checkpoint 全部保留）。
    - 再次 POST /prepare 即从断点续跑（已完成的切片/批次不重算）。
    - 幂等：没有在跑的任务时返回 cancelled=False。
    P1 #5：写权限校验。
    """
    factory = get_session_factory()
    async with factory() as s:
        await assert_project_writable(s, project_id, current)
    t0 = _time.perf_counter()
    remote = request.client.host if request.client else "?"
    logger.info(
        f"[HTTP] POST /api/projects/{project_id[:8]}.../prepare/cancel "
        f"client={remote} user={current.username!r}"
    )
    try:
        resp = await cancel_prepare_project(project_id)
        elapsed_ms = int((_time.perf_counter() - t0) * 1000)
        logger.info(
            f"[HTTP] 200 /api/projects/{project_id[:8]}.../prepare/cancel "
            f"cancelled={resp.cancelled} total_ms={elapsed_ms}"
        )
        return resp
    except ValueError as e:
        raise HTTPException(404, str(e))
    except Exception as e:
        logger.error(
            f"[HTTP] 500 /api/projects/{project_id[:8]}.../prepare/cancel -> "
            f"{type(e).__name__}: {e}",
            exc_info=True,
        )
        raise HTTPException(
            500,
            f"取消识别失败: {type(e).__name__}: {e}",
        )


@router.get("/projects/{project_id}/chapters", response_model=list[ChapterSummary])
async def api_project_chapters(
    project_id: str,
    request: Request,
    current: User = Depends(get_current_user),
):
    """章节列表。P1 #5：读权限校验。"""
    factory = get_session_factory()
    async with factory() as s:
        await get_project_for_user(s, project_id, current)
    try:
        return await get_project_chapters(project_id)
    except ValueError as e:
        raise HTTPException(404, str(e))
    except Exception as e:
        logger.error(
            f"[HTTP] 500 /api/projects/{project_id[:8]}.../chapters -> "
            f"{type(e).__name__}: {e}",
            exc_info=True,
        )
        raise HTTPException(500, f"章节查询失败: {type(e).__name__}: {e}")


@router.get(
    "/projects/{project_id}/chapters/{chapter_idx}",
    response_model=ChapterDetail,
)
async def api_project_chapter_detail(
    project_id: str,
    chapter_idx: int,
    request: Request,
    current: User = Depends(get_current_user),
):
    """单章详情：正文 + 逐行对白归属（用于前端角色-行标注视图）。P1 #5：读权限校验。"""
    factory = get_session_factory()
    async with factory() as s:
        await get_project_for_user(s, project_id, current)
    try:
        return await get_project_chapter_detail(project_id, chapter_idx)
    except ValueError as e:
        raise HTTPException(404, str(e))
    except Exception as e:
        logger.error(
            f"[HTTP] 500 /api/projects/{project_id[:8]}.../chapters/{chapter_idx} -> "
            f"{type(e).__name__}: {e}",
            exc_info=True,
        )
        raise HTTPException(500, f"章节详情查询失败: {type(e).__name__}: {e}")


@router.get(
    "/projects/{project_id}/characters",
    response_model=list[CharacterWithVoice],
)
async def api_project_characters(
    project_id: str,
    request: Request,
    current: User = Depends(get_current_user),
):
    """角色 + 音色列表。P1 #5：读权限校验。"""
    factory = get_session_factory()
    async with factory() as s:
        await get_project_for_user(s, project_id, current)
    try:
        return await get_project_characters(project_id)
    except ValueError as e:
        raise HTTPException(404, str(e))
    except Exception as e:
        logger.error(
            f"[HTTP] 500 /api/projects/{project_id[:8]}.../characters -> "
            f"{type(e).__name__}: {e}",
            exc_info=True,
        )
        raise HTTPException(500, f"角色查询失败: {type(e).__name__}: {e}")


@router.patch(
    "/projects/{project_id}/characters/{char_id}",
    response_model=CharacterResp,
)
async def api_update_character_voice(
    project_id: str,
    char_id: int,
    req: UpdateCharacterVoiceRequest,
    request: Request,
    current: User = Depends(get_current_user),
):
    """更新角色音色。P1 #5：写权限校验。"""
    factory = get_session_factory()
    async with factory() as s:
        await assert_project_writable(s, project_id, current)
    try:
        return await update_character_voice(project_id, char_id, req.voice_id)
    except ValueError as e:
        raise HTTPException(404 if str(e).startswith("角色不存在") else 400, str(e))
    except Exception as e:
        logger.error(
            f"[HTTP] 500 PATCH /api/projects/{project_id[:8]}.../characters/{char_id} -> "
            f"{type(e).__name__}: {e}",
            exc_info=True,
        )
        raise HTTPException(500, f"更新音色失败: {type(e).__name__}: {e}")


class UpdateDialogueSpeakerRequest(BaseModel):
    speaker: str = Field(min_length=1, max_length=128)


@router.patch(
    "/projects/{project_id}/dialogues/{dialogue_id}",
    response_model=DialogueLine,
)
async def api_update_dialogue_speaker(
    project_id: str,
    dialogue_id: int,
    req: UpdateDialogueSpeakerRequest,
    request: Request,
    current: User = Depends(get_current_user),
):
    """人工修正一条对白的说话人（LLM 归属错误兜底；confidence 置 1.0）。P1 #5：写权限校验。"""
    factory = get_session_factory()
    async with factory() as s:
        await assert_project_writable(s, project_id, current)
    try:
        return await update_dialogue_speaker(project_id, dialogue_id, req.speaker)
    except ValueError as e:
        raise HTTPException(404, str(e))
    except Exception as e:
        logger.error(
            f"[HTTP] 500 PATCH /api/projects/{project_id[:8]}.../dialogues/{dialogue_id} -> "
            f"{type(e).__name__}: {e}",
            exc_info=True,
        )
        raise HTTPException(500, f"修正说话人失败: {type(e).__name__}: {e}")


# =================== 发音规则 ===================
@router.get(
    "/projects/{project_id}/pronunciation-rules",
    response_model=list[PronunciationRule],
)
async def api_list_pronunciation_rules(
    project_id: str,
    current: User = Depends(get_current_user),
):
    factory = get_session_factory()
    async with factory() as s:
        await get_project_for_user(s, project_id, current)
    return await list_pronunciation_rules(project_id)


@router.post(
    "/projects/{project_id}/pronunciation-rules",
    response_model=PronunciationRule,
)
async def api_create_pronunciation_rule(
    project_id: str,
    body: PronunciationRuleInput,
    current: User = Depends(get_current_user),
):
    factory = get_session_factory()
    async with factory() as s:
        await assert_project_writable(s, project_id, current)
    try:
        return await create_pronunciation_rule(project_id, body)
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.put(
    "/projects/{project_id}/pronunciation-rules/{rule_id}",
    response_model=PronunciationRule,
)
async def api_update_pronunciation_rule(
    project_id: str,
    rule_id: int,
    body: PronunciationRuleInput,
    current: User = Depends(get_current_user),
):
    factory = get_session_factory()
    async with factory() as s:
        await assert_project_writable(s, project_id, current)
    try:
        return await update_pronunciation_rule(project_id, rule_id, body)
    except ValueError as e:
        msg = str(e)
        if "不存在" in msg:
            raise HTTPException(404, msg)
        raise HTTPException(400, msg)


@router.delete("/projects/{project_id}/pronunciation-rules/{rule_id}")
async def api_delete_pronunciation_rule(
    project_id: str,
    rule_id: int,
    current: User = Depends(get_current_user),
):
    factory = get_session_factory()
    async with factory() as s:
        await assert_project_writable(s, project_id, current)
    try:
        await delete_pronunciation_rule(project_id, rule_id)
        return {"ok": True}
    except ValueError as e:
        raise HTTPException(404, str(e))


# ---------- Build 任务 ----------


# ---- P1 #6：媒体签名 URL（避免完整 JWT 出现在 URL） ----

@router.get("/media/sign")
async def api_media_sign(
    build_id: str,
    kind: str,
    idx: int | None = None,
    ttl_seconds: int = 300,
    current: User = Depends(get_current_user),
):
    """签发媒体下载地址。

    - kind=chapter_mp3   必须带 idx（章节号）
    - kind=all_zip       idx 可选 = ZIP 分片下标（F-7 分片打包；不传 = 第 0 片）
    - ttl_seconds        1~600（默认 300 = 5 分钟）

    G-4：远端产物返回 COS 签名直链 —— 不占用后端带宽；本地产物回落到
    媒体 token（TTL 内可重复使用，见 B-6）。
    """
    if kind == "chapter_mp3":
        if idx is None:
            raise HTTPException(400, "kind=chapter_mp3 时必须提供 idx")
        kind_norm = "chapter_mp3"
    elif kind == "all_zip":
        kind_norm = "all_zip"
    else:
        raise HTTPException(400, f"不支持的 kind: {kind!r}")
    ttl = max(1, min(int(ttl_seconds), 600))

    factory = get_session_factory()
    async with factory() as s:
        b = await s.get(Build, build_id)
        if not b:
            raise HTTPException(404, "build 不存在")
        await get_project_for_user(s, b.project_id, current)

        st = get_storage()
        if st.archives_remotely:
            # 直链需要产物文件名来拼 key（本地 token 路径不需要，故只在远端时解析）
            filename: str | None = None
            download_name: str | None = None
            if kind_norm == "chapter_mp3":
                art = (
                    await s.execute(
                        select(BuildArtifact).where(
                            BuildArtifact.build_id == build_id,
                            BuildArtifact.chapter_idx == idx,
                        )
                    )
                ).scalar_one_or_none()
                filename = art.audio_filename if art else None
            else:
                shards = _parse_zip_shards(b)
                if shards:
                    si = 0 if idx is None else max(0, min(int(idx), len(shards) - 1))
                    shard = shards[si]
                    filename = shard["filename"]
                    proj = await s.get(Project, b.project_id)
                    book_title = proj.book_title if proj else None
                    if len(shards) > 1:
                        download_name = (
                            _safe_download_name_build(book_title, b.build_id, "")
                            + f"_第{int(shard['start']) + 1:03d}-{int(shard['end']) + 1:03d}章.zip"
                        )
                    else:
                        download_name = _safe_download_name_build(book_title, b.build_id, ".zip")
            # 归档失败时本地副本仍在；此时直链可能指向根本不存在的对象。
            # 优先用本地签名下载，仅在本地已清理时返回 COS 直链。
            if filename and not (Path(settings.AUDIO_DIR) / filename).is_file():
                if kind_norm == "chapter_mp3":
                    await ensure_chapter_seekable(b.project_id, build_id, filename)
            if filename and not (Path(settings.AUDIO_DIR) / filename).is_file():
                direct = st.url(
                    media_key(b.project_id, build_id, filename),
                    filename=download_name,
                    disposition="attachment" if download_name else "inline",
                )
                if direct:
                    # COS 链接已签名，不需要媒体 token 记录。
                    return {"token": None, "expires_at": None, "url": direct, "direct": True}

        token_info = await issue_media_token(
            s,
            build_id=build_id,
            kind=kind_norm,
            chapter_idx=idx,
            user_id=current.id,
            ttl_seconds=ttl,
        )
    return token_info


@router.get("/projects/{project_id}/builds/{build_id}/chapter-signs")
async def api_build_chapter_signs(
    project_id: str,
    build_id: str,
    request: Request,
    start: int = 0,
    count: int = 60,
    ttl_seconds: int = 300,
    current: User = Depends(get_current_user),
):
    """批量签发章节音频 URL（F-5）。

    为什么需要：前端逐章签发在数千章规模下是数千次串行请求（>100s，且会超过
    签名 5 分钟 TTL —— 先签的还没播就过期）。批量接口让「一批可见章节」只花 1 次往返。

    - start/count：章节下标区间（0-based，count 上限 200，防一次签发过多）
    - 只返回**有音频产物**的章节；其余章节不出现在 items 里
    """
    start = max(0, int(start))
    count = max(1, min(int(count), 200))
    ttl = max(1, min(int(ttl_seconds), 600))

    factory = get_session_factory()
    items: list[dict] = []
    async with factory() as s:
        await get_project_for_user(s, project_id, current)
        b = await s.get(Build, build_id)
        if not b or b.project_id != project_id:
            raise HTTPException(404, "build 不存在")
        rows = (
            await s.execute(
                select(BuildArtifact)
                .where(
                    BuildArtifact.build_id == build_id,
                    BuildArtifact.chapter_idx >= start,
                    BuildArtifact.chapter_idx < start + count,
                )
                .order_by(BuildArtifact.chapter_idx)
            )
        ).scalars().all()
        for art in rows:
            if not art.audio_filename:
                continue
            info = await issue_media_token(
                s,
                build_id=build_id,
                kind="chapter_mp3",
                chapter_idx=art.chapter_idx,
                user_id=current.id,
                ttl_seconds=ttl,
            )
            items.append({"chapter_idx": art.chapter_idx, "url": info["url"]})
    return {"items": items, "start": start, "count": count}


@public_router.get("/media/stream")
async def api_media_stream(
    token: str,
    request: Request,
):
    """用媒体签名 token 取出媒体文件。

    不接受完整登录 JWT，只接受媒体签名 token（sub_kind=media）。
    token 在 TTL 内可重复使用（B-6）：`<audio>` 拖动进度条会重复请求同一 URL。
    """
    payload = await consume_media_token(token)
    if not payload:
        raise HTTPException(
            401,
            "media token 无效或已过期",
            headers={"WWW-Authenticate": "Bearer"},
        )
    build_id = payload["build_id"]
    kind = payload["kind"]
    idx = payload["idx"]

    # 反查 artifact / zip 文件名
    from sqlalchemy import select as _select
    factory = get_session_factory()
    async with factory() as s:
        b = await s.get(Build, build_id)
        if not b:
            raise HTTPException(404, "build 不存在")
        # F-7：all_zip 分片的章节区间与总片数（仅分片打包时填充）
        zip_range: tuple[int, int] | None = None
        zip_shard_total = 0
        if kind == "chapter_mp3":
            art = (
                await s.execute(
                    _select(BuildArtifact).where(
                        BuildArtifact.build_id == build_id,
                        BuildArtifact.chapter_idx == idx,
                    )
                )
            ).scalar_one_or_none()
            if not art or not art.audio_filename:
                raise HTTPException(404, f"章节 {idx} 尚未生成")
            audio_filename = art.audio_filename
            art_title = art.title
        elif kind == "all_zip":
            # F-7：idx 表示分片下标（不传 = 第 0 片，兼容老链接）
            shards = _parse_zip_shards(b)
            if not shards:
                raise HTTPException(400, "整包 ZIP 尚未生成")
            si = 0 if idx is None else max(0, min(int(idx), len(shards) - 1))
            shard = shards[si]
            audio_filename = shard["filename"]
            art_title = "all"
            zip_range = (int(shard["start"]) + 1, int(shard["end"]) + 1)
            zip_shard_total = len(shards)
        else:
            raise HTTPException(400, f"unknown kind {kind!r}")

    audio_dir = Path(settings.AUDIO_DIR)
    fpath = audio_dir / audio_filename
    if kind == "chapter_mp3":
        await ensure_chapter_seekable(b.project_id, build_id, audio_filename)
    if not fpath.is_file():
        # G-5：对象存储 + 本地已清理 → 重定向到 COS 签名链接。
        direct = _direct_object_url(b.project_id, build_id, audio_filename)
        if direct:
            return RedirectResponse(url=direct, status_code=307)
        raise HTTPException(404, "文件不存在")
    if kind == "chapter_mp3":
        clean_title = strip_chapter_prefix(art_title or '')
        fname = f"第{idx+1:03d}章 {clean_title or '章节'}.mp3"
        for ch in '\\/:*?"<>|\r\n\t':
            fname = fname.replace(ch, "_")
        return FileResponse(
            path=str(fpath),
            media_type="audio/mpeg",
            headers={
                "Content-Disposition": f"inline; filename*=UTF-8''{urllib.parse.quote(fname.encode('utf-8'), safe='')}",
                "Cache-Control": "private, max-age=300",
            },
            filename=fname,
        )
    else:  # all_zip
        # 取 book_title 拼中文文件名
        proj = None
        async with factory() as s2:
            from ..db.models import Project
            proj = await s2.get(Project, b.project_id)
        book_title = proj.book_title if proj else None
        if zip_range and zip_shard_total > 1:
            # 分片包：文件名带上章节区间，避免用户拿到一堆同名 zip
            download_name = (
                _safe_download_name_build(book_title, build_id, "")
                + f"_第{zip_range[0]:03d}-{zip_range[1]:03d}章.zip"
            )
        else:
            download_name = _safe_download_name_build(book_title, build_id, ".zip")
        return FileResponse(
            path=str(fpath),
            media_type="application/zip",
            headers={
                "Content-Disposition": f"attachment; filename*=UTF-8''{urllib.parse.quote(download_name.encode('utf-8'), safe='')}",
                "Cache-Control": "private, max-age=300",
            },
            filename=download_name,
        )


@router.post("/projects/{project_id}/builds", response_model=BuildResp)
async def api_start_build(
    project_id: str,
    req: StartBuildRequest,
    request: Request,
    current: User = Depends(get_current_user),
):
    """创建并启动 Build（后台任务，立即返回）。P1 #5：写权限校验。"""
    # P1 #9 速率限制：每 (user, project) 每分钟 3 次 build 启动
    from ..services.rate_limit import enforce_build_rate_limit
    await enforce_build_rate_limit(request, user_id=current.id, project_id=project_id)
    factory = get_session_factory()
    async with factory() as s:
        await assert_project_writable(s, project_id, current)
    t0 = _time.perf_counter()
    remote = request.client.host if request.client else "?"
    logger.info(
        f"[HTTP] POST /api/projects/{project_id[:8]}.../builds client={remote} "
        f"user={current.username!r} voices={len(req.voice_assignments)} "
        f"narrator={req.narrator_voice_id} speed={req.speed}"
    )
    try:
        from ..services.task_queue import submit_build_item, set_build_queue_message, has_active_build
        from ..services.build import is_build_running_any
        lane_busy = is_build_running_any() or await has_active_build()
        resp = await start_build(
            project_id=project_id,
            voice_assignments=req.voice_assignments,
            narrator_voice_id=req.narrator_voice_id,
            default_male_voice_id=req.default_male_voice_id,
            default_female_voice_id=req.default_female_voice_id,
            speed=req.speed,
            mode=req.mode,
            tts_provider=req.tts_provider,
            narrator_emotion=req.narrator_emotion,
            narrator_instruction=req.narrator_instruction,
            defer=lane_busy,
        )
        # 构建车道忙时才入队；空闲则已直接启动（defer=False）。
        if lane_busy and resp.status == "queued":
            q = await submit_build_item(resp.build_id, project_id)
            ahead = max(0, int(q.get("position") or 1) - 1)
            msg = (
                f"已排队：前面还有 {ahead} 个构建任务，完成后自动开始"
                if ahead > 0 else "已加入构建队列，正在启动合成…"
            )
            await set_build_queue_message(resp.build_id, msg)
            try:
                resp.progress_msg = msg
            except Exception:
                pass
        elapsed_ms = int((_time.perf_counter() - t0) * 1000)
        logger.info(
            f"[HTTP] 200 /api/projects/{project_id[:8]}.../builds "
            f"build_id={resp.build_id[:8]}... status={resp.status} total_ms={elapsed_ms}"
        )
        return resp
    except ValueError as e:
        raise HTTPException(404 if str(e).startswith("项目不存在") else 400, str(e))
    except RuntimeError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        logger.error(
            f"[HTTP] 500 /api/projects/{project_id[:8]}.../builds -> "
            f"{type(e).__name__}: {e}",
            exc_info=True,
        )
        raise HTTPException(500, f"启动 build 失败: {type(e).__name__}: {e}")


@router.get("/projects/{project_id}/builds", response_model=list[BuildListItem])
async def api_list_builds(
    project_id: str,
    request: Request,
    current: User = Depends(get_current_user),
):
    """Build 历史列表。P1 #5：读权限校验。"""
    factory = get_session_factory()
    async with factory() as s:
        await get_project_for_user(s, project_id, current)
    try:
        return await list_builds(project_id)
    except ValueError as e:
        raise HTTPException(404, str(e))
    except Exception as e:
        logger.error(
            f"[HTTP] 500 /api/projects/{project_id[:8]}.../builds -> "
            f"{type(e).__name__}: {e}",
            exc_info=True,
        )
        raise HTTPException(500, f"build 列表查询失败: {type(e).__name__}: {e}")


@router.get("/projects/{project_id}/builds/{build_id}", response_model=BuildDetailResp)
async def api_get_build(
    project_id: str,
    build_id: str,
    request: Request,
    current: User = Depends(get_current_user),
):
    """Build 详情（含 artifacts，可用于轮询）。P1 #5：读权限校验。"""
    factory = get_session_factory()
    async with factory() as s:
        await get_project_for_user(s, project_id, current)
    try:
        return await get_build(project_id, build_id)
    except ValueError as e:
        raise HTTPException(404, str(e))
    except Exception as e:
        logger.error(
            f"[HTTP] 500 /api/projects/{project_id[:8]}.../builds/{build_id[:8]}... -> "
            f"{type(e).__name__}: {e}",
            exc_info=True,
        )
        raise HTTPException(500, f"build 详情查询失败: {type(e).__name__}: {e}")


@router.get(
    "/projects/{project_id}/builds/{build_id}/status",
    response_model=BuildStatusResp,
)
async def api_build_status(
    project_id: str,
    build_id: str,
    request: Request,
    current: User = Depends(get_current_user),
):
    """轮询用：仅 progress + artifacts（精简版，比详情少配置快照字段）。P1 #5：读权限校验。"""
    factory = get_session_factory()
    async with factory() as s:
        await get_project_for_user(s, project_id, current)
        b = await s.get(Build, build_id)
        if not b or b.project_id != project_id:
            raise HTTPException(404, "build 不存在")
    try:
        return await get_build_status(build_id)
    except ValueError as e:
        raise HTTPException(404, str(e))
    except Exception as e:
        logger.error(
            f"[HTTP] 500 /api/projects/{project_id[:8]}.../builds/{build_id[:8]}.../status -> "
            f"{type(e).__name__}: {e}",
            exc_info=True,
        )
        raise HTTPException(500, f"build 状态查询失败: {type(e).__name__}: {e}")


@router.get(
    "/projects/{project_id}/builds/{build_id}/chapters/{idx}/download"
)
async def api_build_chapter_download(
    project_id: str,
    build_id: str,
    idx: int,
    request: Request,
    current: User = Depends(get_current_user),
):
    """单章下载：返回 FileResponse，强制浏览器保存为中文文件名。P1 #5：读权限校验。"""
    factory = get_session_factory()
    async with factory() as s:
        await get_project_for_user(s, project_id, current)
        b = await s.get(Build, build_id)
        if not b or b.project_id != project_id:
            raise HTTPException(404, "build 不存在")
        art = (
            await s.execute(
                select(BuildArtifact).where(
                    BuildArtifact.build_id == build_id,
                    BuildArtifact.chapter_idx == idx,
                )
            )
        ).scalar_one_or_none()
        if not art or not art.audio_filename:
            raise HTTPException(404, f"章节 {idx} 尚未生成")
        audio_filename = art.audio_filename
        art_title = art.title

    audio_dir = Path(settings.AUDIO_DIR)
    fpath = audio_dir / audio_filename
    await ensure_chapter_seekable(project_id, build_id, audio_filename)
    if not fpath.is_file():
        # G-5：对象存储 + 本地已清理 → 重定向到 COS 签名链接。
        direct = _direct_object_url(project_id, build_id, audio_filename)
        if direct:
            return RedirectResponse(url=direct, status_code=307)
        raise HTTPException(404, f"章节 {idx} 音频文件不存在")
    clean_title = strip_chapter_prefix(art_title or '')
    fname = f"第{idx+1:03d}章 {clean_title or '章节'}.mp3"
    for ch in '\\/:*?"<>|\r\n\t':
        fname = fname.replace(ch, "_")
    ascii_name = urllib.parse.quote(fname.encode("utf-8"), safe="")
    headers = {
        "Content-Disposition": f"attachment; filename*=UTF-8''{ascii_name}"
    }
    return FileResponse(
        path=str(fpath),
        media_type="audio/mpeg",
        headers=headers,
        filename=fname,
    )


@router.get("/projects/{project_id}/builds/{build_id}/chapters/{idx}/preview")
async def api_build_chapter_preview(
    project_id: str,
    build_id: str,
    idx: int,
    request: Request,
    current: User = Depends(get_current_user),
):
    """P2-3：章节预告片（前 N 秒预览）。

    独立于 Build 流水线 —— 不重新跑 TTS，只截取章节 MP3 的前 15s 拼成预览。
    首次访问生成并缓存到 audio_dir/build_<id>_ch<NN>_preview.mp3，后续直接返回缓存。
    P1 #5：归属校验。
    """
    factory = get_session_factory()
    async with factory() as s:
        await get_project_for_user(s, project_id, current)
        b = await s.get(Build, build_id)
        if not b or b.project_id != project_id:
            raise HTTPException(404, "build 不存在")
        art = (
            await s.execute(
                select(BuildArtifact).where(
                    BuildArtifact.build_id == build_id,
                    BuildArtifact.chapter_idx == idx,
                )
            )
        ).scalar_one_or_none()
        if not art or art.status != "done":
            raise HTTPException(404, f"章节 {idx} 尚未完成合成")
        art_title = art.title or ""

    audio_dir = Path(settings.AUDIO_DIR)
    from ..services.preview import DEFAULT_PREVIEW_SECONDS, get_or_generate_preview
    pv = get_or_generate_preview(build_id, idx, audio_dir=audio_dir)
    if pv is None:
        raise HTTPException(404, f"章节 {idx} 音频文件不存在（无法生成预告片）")

    clean_title = strip_chapter_prefix(art_title)
    fname = f"第{idx+1:03d}章 {clean_title or '章节'}_preview.mp3"
    for ch in '\\/:*?"<>|\r\n\t':
        fname = fname.replace(ch, "_")
    ascii_name = urllib.parse.quote(fname.encode("utf-8"), safe="")
    return FileResponse(
        path=str(pv),
        media_type="audio/mpeg",
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{ascii_name}",
            "Cache-Control": "private, max-age=3600",
        },
        filename=fname,
    )


@router.get("/projects/{project_id}/builds/{build_id}/download-all")
async def api_build_download_all(
    project_id: str,
    build_id: str,
    request: Request,
    shard: int = 0,
    current: User = Depends(get_current_user),
):
    """下载打包好的 ZIP（中文文件名）。F-7 起为分片打包，用 shard 指定第几片。

    保留该路由主要为脚本/直链场景；前端走 /media/sign + /media/stream。
    """
    factory = get_session_factory()
    async with factory() as s:
        await get_project_for_user(s, project_id, current)
        b = await s.get(Build, build_id)
        if not b or b.project_id != project_id:
            raise HTTPException(404, "build 不存在")
        shards = _parse_zip_shards(b)
        if not shards:
            raise HTTPException(400, "整包 ZIP 尚未生成，请先等合成完成")
        si = max(0, min(int(shard), len(shards) - 1))
        picked = shards[si]
        zip_filename = picked["filename"]
        zip_range = (int(picked["start"]) + 1, int(picked["end"]) + 1)
        shard_total = len(shards)
        book_title = None
        proj = await s.get(Project, project_id)
        if proj:
            book_title = proj.book_title

    if shard_total > 1:
        download_name = (
            _safe_download_name_build(book_title, build_id, "")
            + f"_第{zip_range[0]:03d}-{zip_range[1]:03d}章.zip"
        )
    else:
        download_name = _safe_download_name_build(book_title, build_id, ".zip")
    audio_dir = Path(settings.AUDIO_DIR)
    zip_path = audio_dir / zip_filename
    if not zip_path.is_file():
        # G-5：对象存储 + 本地已清理时，本地文件不存在是正常状态 → 重定向到签名链接。
        direct = _direct_object_url(
            project_id, build_id, zip_filename, download_name=download_name,
        )
        if direct:
            return RedirectResponse(url=direct, status_code=307)
        raise HTTPException(404, "ZIP 文件不存在")
    ascii_name = urllib.parse.quote(download_name.encode("utf-8"), safe="")
    headers = {
        "Content-Disposition": f"attachment; filename*=UTF-8''{ascii_name}"
    }
    return FileResponse(
        path=str(zip_path),
        media_type="application/zip",
        headers=headers,
        filename=download_name,
    )


# ---------- 合成前预估 / 用量 / 字幕 ----------

@router.get("/projects/{project_id}/estimate")
async def api_project_estimate(
    project_id: str,
    request: Request,
    speed: float = 1.0,
    current: User = Depends(get_current_user),
):
    """合成前预估：章节数/分段数/预计音频时长与体积/LLM 调用量。零外部调用。P1 #5：读权限校验。"""
    factory = get_session_factory()
    async with factory() as s:
        await get_project_for_user(s, project_id, current)
    from ..services.build import estimate_project_build
    try:
        return await estimate_project_build(project_id, speed=speed)
    except ValueError as e:
        raise HTTPException(404, str(e))
    except Exception as e:
        logger.error(
            f"[HTTP] 500 /api/projects/{project_id[:8]}.../estimate -> "
            f"{type(e).__name__}: {e}",
            exc_info=True,
        )
        raise HTTPException(500, f"预估失败: {type(e).__name__}: {e}")


@router.get("/projects/{project_id}/usage")
async def api_project_usage(
    project_id: str,
    request: Request,
    limit: int = 20,
    current: User = Depends(get_current_user),
):
    """项目累计供应商用量（LLM prepare + TTS build）。P1 #5：读权限校验。"""
    factory = get_session_factory()
    async with factory() as s:
        await get_project_for_user(s, project_id, current)
    from ..services.build import get_project_usage
    try:
        return await get_project_usage(project_id, limit=limit)
    except ValueError as e:
        raise HTTPException(404, str(e))
    except Exception as e:
        logger.error(
            f"[HTTP] 500 /api/projects/{project_id[:8]}.../usage -> "
            f"{type(e).__name__}: {e}",
            exc_info=True,
        )
        raise HTTPException(500, f"用量查询失败: {type(e).__name__}: {e}")


@router.get("/projects/{project_id}/builds/{build_id}/chapters/{idx}/lrc")
async def api_build_chapter_lrc(
    project_id: str,
    build_id: str,
    idx: int,
    request: Request,
    with_speaker: bool = True,
    current: User = Depends(get_current_user),
):
    """下载单章 LRC 歌词（时间轴为该章内相对时间，与章节 MP3 对齐）。
    不再提供整本 LRC —— 每章 LRC 由「下载全部 ZIP」和本接口按章下发。P1 #5：读权限校验。"""
    factory = get_session_factory()
    async with factory() as s:
        await get_project_for_user(s, project_id, current)
        b = await s.get(Build, build_id)
        if not b or b.project_id != project_id:
            raise HTTPException(404, "build 不存在")
        art = (
            await s.execute(
                select(BuildArtifact).where(
                    BuildArtifact.build_id == build_id,
                    BuildArtifact.chapter_idx == idx,
                )
            )
        ).scalar_one_or_none()
        if not art or art.status != "done":
            raise HTTPException(404, f"章节 {idx} 尚未完成合成")
        art_title = art.title or ""
    from ..services.subtitles import generate_chapter_lrc
    try:
        fname, content = await generate_chapter_lrc(
            build_id, idx, title=art_title, with_speaker=with_speaker,
            require_final=False,
        )
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        logger.error(
            f"[HTTP] 500 lrc build_id={build_id[:8]}... ch{idx} -> {type(e).__name__}: {e}",
            exc_info=True,
        )
        raise HTTPException(500, f"歌词生成失败: {type(e).__name__}: {e}")
    ascii_name = urllib.parse.quote(fname.encode("utf-8"), safe="")
    return Response(
        content=content,
        media_type="text/plain; charset=utf-8",
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{ascii_name}",
        },
    )


@router.get("/projects/{project_id}/builds/{build_id}/chapters/{idx}/srt")
async def api_build_chapter_srt(
    project_id: str,
    build_id: str,
    idx: int,
    request: Request,
    with_speaker: bool = True,
    current: User = Depends(get_current_user),
):
    """下载单章 SRT 字幕（时间轴为该章内相对时间，与章节 MP3 对齐）。"""
    factory = get_session_factory()
    async with factory() as s:
        await get_project_for_user(s, project_id, current)
        b = await s.get(Build, build_id)
        if not b or b.project_id != project_id:
            raise HTTPException(404, "build 不存在")
        art = (
            await s.execute(
                select(BuildArtifact).where(
                    BuildArtifact.build_id == build_id,
                    BuildArtifact.chapter_idx == idx,
                )
            )
        ).scalar_one_or_none()
        if not art or art.status != "done":
            raise HTTPException(404, f"章节 {idx} 尚未完成合成")
        art_title = art.title or ""
    from ..services.subtitles import generate_chapter_srt
    try:
        fname, content = await generate_chapter_srt(
            build_id, idx, title=art_title, with_speaker=with_speaker,
            require_final=False,
        )
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        logger.error(
            f"[HTTP] 500 srt build_id={build_id[:8]}... ch{idx} -> {type(e).__name__}: {e}",
            exc_info=True,
        )
        raise HTTPException(500, f"字幕生成失败: {type(e).__name__}: {e}")
    ascii_name = urllib.parse.quote(fname.encode("utf-8"), safe="")
    return Response(
        content=content,
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{ascii_name}"},
    )


@router.get("/projects/{project_id}/builds/{build_id}/subtitles.srt.zip")
async def api_build_srt_zip(
    project_id: str,
    build_id: str,
    request: Request,
    current: User = Depends(get_current_user),
):
    """导出该构建所有已完成章节的 SRT 字幕（ZIP，每章一个 .srt）。"""
    import io
    import re
    import zipfile
    from ..db.models import Project as _Project
    factory = get_session_factory()
    async with factory() as s:
        await get_project_for_user(s, project_id, current)
        b = await s.get(Build, build_id)
        if not b or b.project_id != project_id:
            raise HTTPException(404, "build 不存在")
        p = await s.get(_Project, project_id)
        proj_name = (p.name if p else "") or "有声书"
        arts = list((await s.execute(
            select(BuildArtifact).where(
                BuildArtifact.build_id == build_id,
                BuildArtifact.status == "done",
            ).order_by(BuildArtifact.chapter_idx)
        )).scalars().all())
    if not arts:
        raise HTTPException(404, "还没有已完成章节，暂无可导出的字幕")
    from ..services.subtitles import generate_chapters_srt
    try:
        srt_by_chapter = await generate_chapters_srt(build_id, require_final=False)
    except Exception as e:
        logger.error(f"[HTTP] 500 srt zip build_id={build_id[:8]}... -> {type(e).__name__}: {e}", exc_info=True)
        raise HTTPException(500, f"字幕生成失败: {type(e).__name__}: {e}")
    buf = io.BytesIO()
    book_dir = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", proj_name).strip() or "有声书"
    n = 0
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for art in arts:
            content = srt_by_chapter.get(art.chapter_idx, "")
            if not (content or "").strip():
                continue
            title = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", strip_chapter_prefix(art.title or "")).strip()
            name = f"第{art.chapter_idx + 1:03d}章" + (f"_{title}" if title else "") + ".srt"
            zf.writestr(f"{book_dir}/{name}", content)
            n += 1
    if n == 0:
        raise HTTPException(404, "暂无可导出的 SRT 字幕")
    payload = buf.getvalue()
    fname = f"{proj_name}_SRT字幕.zip"
    ascii_name = urllib.parse.quote(fname.encode("utf-8"), safe="")
    return Response(
        content=payload,
        media_type="application/zip",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{ascii_name}"},
    )


@router.delete("/projects/{project_id}/builds/{build_id}")
async def api_delete_build(
    project_id: str,
    build_id: str,
    request: Request,
    current: User = Depends(get_current_user),
):
    """删除 build + 磁盘 MP3 文件。项目正在合成（Build 运行中）时拒绝删除。
    P1 #5：写权限校验。"""
    factory = get_session_factory()
    async with factory() as s:
        await assert_project_writable(s, project_id, current)
    try:
        await _ensure_project_not_running(project_id, action="删除 build")
        await delete_build(project_id, build_id)
        return {"ok": True, "build_id": build_id}
    except ValueError as e:
        raise HTTPException(404, str(e))
    except Exception as e:
        logger.error(
            f"[HTTP] 500 DELETE /api/projects/{project_id[:8]}.../builds/{build_id[:8]}... -> "
            f"{type(e).__name__}: {e}",
            exc_info=True,
        )
        raise HTTPException(500, f"删除 build 失败: {type(e).__name__}: {e}")


@router.get("/queue")
async def api_get_queue(current: User = Depends(get_current_user)):
    """当前识别/构建任务队列（两条独立车道）。"""
    from ..services.task_queue import list_queue
    return await list_queue()


@router.delete("/queue/{item_id}")
async def api_cancel_queue_item(item_id: int, current: User = Depends(get_current_user)):
    """取消排队中的任务（仅 queued；运行中的走各自 cancel 接口）。"""
    from ..services.task_queue import cancel_item
    ok = await cancel_item(item_id)
    if not ok:
        raise HTTPException(404, "队列项不存在或已不在排队状态")
    return {"ok": True}


@router.post("/projects/{project_id}/builds/{build_id}/pause", response_model=BuildResp)
async def api_pause_build(
    project_id: str,
    build_id: str,
    request: Request,
    current: User = Depends(get_current_user),
):
    """暂停构建（当前章完成后停在章边界，保留断点，可继续）。"""
    factory = get_session_factory()
    async with factory() as s:
        await assert_project_writable(s, project_id, current)
    try:
        return await pause_build(project_id, build_id)
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.post("/projects/{project_id}/builds/{build_id}/resume", response_model=BuildResp)
async def api_resume_build(
    project_id: str,
    build_id: str,
    request: Request,
    current: User = Depends(get_current_user),
):
    """继续已暂停的构建（同一 Build 断点续跑，已完成章跳过）。"""
    factory = get_session_factory()
    async with factory() as s:
        await assert_project_writable(s, project_id, current)
    try:
        return await resume_build(project_id, build_id)
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.post("/projects/{project_id}/builds/{build_id}/cancel", response_model=BuildResp)
async def api_cancel_build(
    project_id: str,
    build_id: str,
    request: Request,
    req_body: CancelBuildRequest | None = None,
    current: User = Depends(get_current_user),
):
    """取消 Build（queued/running 可取消；终态则抛 409）。P1 #5：写权限校验。"""
    factory = get_session_factory()
    async with factory() as s:
        await assert_project_writable(s, project_id, current)
    try:
        return await cancel_build(
            project_id=project_id,
            build_id=build_id,
            reason=(req_body.reason if req_body else None),
        )
    except ValueError as e:
        msg = str(e)
        # 简单粗暴：服务里报『已是终态 / 不允许取消』的 ValueError 当作 409
        if "已是终态" in msg or "已取消" in msg or "不可取消" in msg or "终态" in msg:
            raise HTTPException(409, msg)
        raise HTTPException(404, msg)
    except Exception as e:
        logger.error(
            f"[HTTP] 500 POST /api/projects/{project_id[:8]}.../builds/{build_id[:8]}.../cancel -> "
            f"{type(e).__name__}: {e}",
            exc_info=True,
        )
        raise HTTPException(500, f"取消失败: {type(e).__name__}: {e}")


@router.post("/projects/{project_id}/builds/{build_id}/retry-failed", response_model=BuildResp)
async def api_retry_failed_build(
    project_id: str,
    build_id: str,
    request: Request,
    req_body: RetryFailedBuildRequest | None = None,
    current: User = Depends(get_current_user),
):
    """创建一个 retry build：仅重跑 source build 中失败的章节，其余章节直接复用原 MP3（完整 ZIP）。
    P1 #5：写权限校验。"""
    # P1 #9 速率限制：retry 也算 build 启动，复用同一个 key
    from ..services.rate_limit import enforce_build_rate_limit
    await enforce_build_rate_limit(request, user_id=current.id, project_id=project_id)
    factory = get_session_factory()
    async with factory() as s:
        await assert_project_writable(s, project_id, current)
    t0 = _time.perf_counter()
    remote = request.client.host if request.client else "?"
    logger.info(
        f"[HTTP] POST /api/projects/{project_id[:8]}.../builds/{build_id[:8]}.../retry-failed "
        f"client={remote} user={current.username!r}"
    )
    try:
        resp = await retry_failed_build(
            source_build_id=build_id,
            force_restart_failed_only=(
                req_body.force_restart_failed_only if req_body else True
            ),
            chapters=(req_body.chapters if req_body else None),
        )
        elapsed_ms = int((_time.perf_counter() - t0) * 1000)
        logger.info(
            f"[HTTP] 200 POST /api/projects/{project_id[:8]}.../builds/{build_id[:8]}.../retry-failed -> "
            f"new_build_id={resp.build_id[:8]}... total_ms={elapsed_ms}"
        )
        return resp
    except ValueError as e:
        msg = str(e)
        if "没有失败章可重试" in msg or "无失败章" in msg:
            raise HTTPException(400, msg)
        raise HTTPException(404, msg)
    except Exception as e:
        logger.error(
            f"[HTTP] 500 POST /api/projects/{project_id[:8]}.../builds/{build_id[:8]}.../retry-failed -> "
            f"{type(e).__name__}: {e}",
            exc_info=True,
        )
        raise HTTPException(500, f"失败章重试失败: {type(e).__name__}: {e}")


# =====================================================================
# 系统设置 GET / PUT
# =====================================================================

# 可通过 API 修改的字段白名单（不含 JWT_SECRET、DISABLE_AUTH 等安全敏感项）
_EDITABLE_SETTINGS = {
    # ---- AI 小说创作（novel）----
    "NOVEL_ENABLED": ("bool", "AI小说创作", "启用 AI 小说创作功能"),
    "NOVEL_CHAPTER_WORDS": ("int", "AI小说创作", "每章目标字数"),
    "NOVEL_MAX_CHAPTERS": ("int", "AI小说创作", "单本最大章节数"),
    "NOVEL_MAX_WORDS_PER_CHAPTER": ("int", "AI小说创作", "单章最大字数（超过则分段生成）"),
    "NOVEL_CHAPTER_SEGMENT_WORDS": ("int", "AI小说创作", "长章节分段生成的目标段字数"),
    "NOVEL_OUTLINE_CHUNK": ("int", "AI小说创作", "超长书大纲分块生成的每块章数"),
    "NOVEL_TASK_TIMEOUT_SECONDS": ("int", "AI小说创作", "单个队列任务超时（秒）"),
    "NOVEL_QUEUE_CONCURRENCY": ("int", "AI小说创作", "小说任务并发数（不同书并行，同一本书内部串行）"),
    "NOVEL_OUTLINE_AUTO_RETRIES": ("int", "AI小说创作", "大纲质量未达标自动重试次数"),
    "NOVEL_CHAPTER_MAX_TOKENS": ("int", "AI小说创作", "单次正文生成 max_tokens"),
    "NOVEL_CHAPTER_META_MAX_TOKENS": ("int", "AI小说创作", "章节元信息提取 max_tokens"),
    "NOVEL_MAX_REVISIONS": ("int", "AI小说创作", "单章质检返修硬上限"),
    "NOVEL_QA_AUTO_RETRIES": ("int", "AI小说创作", "质检不通过自动重生成轮数"),
    "NOVEL_QUALITY_THRESHOLD": ("float", "AI小说创作", "质检通过分（0-100）"),
    "NOVEL_AI_FLAVOR_THRESHOLD": ("float", "AI小说创作", "去 AI 味阈值（0-1）"),
    "NOVEL_SUMMARY_LAST_K": ("int", "AI小说创作", "记忆最近 K 章摘要"),
    "NOVEL_RAG_TOP_K": ("int", "AI小说创作", "RAG 事实锚点命中数"),
    "NOVEL_CONTEXT_TOKEN_BUDGET": ("int", "AI小说创作", "每次生成上下文 token 预算"),
    "NOVEL_BUDGET_CNY_PER_BOOK": ("float", "AI小说创作", "单书预算（元，熔断）"),
    "NOVEL_JOB_MAX_HOURS": ("int", "AI小说创作", "单书最大时长（小时）"),
    "NOVEL_LLM_TIMEOUT": ("int", "AI小说创作", "单次 LLM 超时（秒）"),
    "NOVEL_RETENTION_DAYS": ("int", "AI小说创作", "失败/旧版本数据保留天数"),
    "NOVEL_VOLUME_RULES_JSON": ("str", "AI小说创作", "分卷规则 JSON"),
    "NOVEL_AUTO_APPROVE_STAGES": ("str", "AI小说创作", "批量自动过闸门阶段（逗号分隔）"),
    "NOVEL_DEFAULT_ROLE_MODELS": ("str", "AI小说创作", "按角色模型映射 JSON（P1）"),
    "NOVEL_MODEL_PRICES": ("str", "AI小说创作", "模型单价 JSON（元/千token）"),
    # ---- 多厂商模型配置（新结构；前端按厂商卡片编辑）----
    "PROVIDERS_CONFIG": ("json", "模型配置", "厂商配置 JSON（前端按卡片管理）"),
    "ACTIVE_TTS_PROVIDER": ("str", "模型配置", "激活的 TTS 厂商"),
    "ACTIVE_TTS_MODEL": ("str", "模型配置", "激活的 TTS 模型"),
    "ACTIVE_LLM_PROVIDER": ("str", "模型配置", "激活的 LLM 厂商"),
    "ACTIVE_LLM_MODEL": ("str", "模型配置", "激活的 LLM 模型"),
    "ACTIVE_VIDEO_PROVIDER": ("str", "模型配置", "激活的视频厂商（AI 漫剧）"),
    "ACTIVE_VIDEO_MODEL": ("str", "模型配置", "激活的视频模型（AI 漫剧）"),
    # ---- 遗留扁平字段（保留兜底；新 UI 不再展示）----
    # 注：MiniMax TTS 的 TTS_API_KEY / TTS_BASE_URL / TTS_RPM_LIMIT 已随 TTS 一起删除。
    "LLM_API_KEY": ("str", "模型配置", "LLM API Key（遗留）"),
    "LLM_BASE_URL": ("str", "模型配置", "LLM Base URL（遗留）"),
    "LLM_MODEL_PRO": ("str", "模型配置", "LLM 模型（遗留）"),
    # 超时
    "LLM_TIMEOUT": ("int", "超时配置", "LLM 超时（秒）"),
    "TTS_TIMEOUT": ("int", "超时配置", "TTS 超时（秒）"),
    "UVICORN_TIMEOUT": ("int", "超时配置", "Uvicorn 超时（秒）"),
    "BUILD_RUNNING_TIMEOUT_HOURS": ("int", "超时配置", "Build 运行超时（小时）"),
    "BUILD_QUEUED_TIMEOUT_MINUTES": ("int", "超时配置", "Build 排队超时（分钟，超时判定为孤儿）"),
    # 限流
    "LLM_MAX_CONCURRENCY": ("int", "限流配置", "LLM 最大并发（改后立即生效，无需重启）"),
    "LLM_QUOTA_RETRY_SECS": ("int", "限流配置", "402 配额耗尽熔断秒数（窗口内调用不发 HTTP 直接快速失败；到期自动探测恢复）"),
    "PREPARE_RECOVERY_MAX_RESTARTS": ("int", "限流配置", "识别中断后看门狗自动恢复的最大次数（超过后置为 failed 停止自动重试，防配额幽灵消耗）"),
    "LLM_CHAR_EXTRACT_SLICE_SIZE": ("int", "限流配置", "角色识别切片大小（字符）"),
    "CHAR_EXTRACT_CONCURRENCY": ("int", "限流配置", "角色识别切片并发度（实际=min(本值, LLM 最大并发)；改后立即生效）"),
    "DIALOGUE_BATCH_CHAPTERS": ("int", "限流配置", "对白归属批大小（章/批）"),
    "DIALOGUE_BATCH_MAX_CHARS": ("int", "限流配置", "对白归属单次请求正文字符上限"),
    "DIALOGUE_BATCH_TIMEOUT_SECONDS": ("int", "限流配置", "对白归属单批超时秒数"),
    "DIALOGUE_BATCH_CONCURRENCY": ("int", "限流配置", "对白归属批并发度"),
    "DIALOGUE_BATCH_RETRY_COUNT": ("int", "限流配置", "对白归属重试次数"),
    # 逐段语音指令（豆包 2.0 context_texts，LLM 生成）
    "VOICE_INSTRUCTION_ENABLED": ("bool", "限流配置", "逐段语音指令（豆包 2.0 context_texts，LLM 生成）"),
    "VOICE_INSTRUCTION_BATCH_CHAPTERS": ("int", "限流配置", "逐段语音指令批大小（章/批）"),
    "VOICE_INSTRUCTION_BATCH_CONCURRENCY": ("int", "限流配置", "逐段语音指令批并发度"),
    "TTS_MAX_CONCURRENCY": ("int", "限流配置", "TTS 最大并发（改后立即生效，无需重启）"),
    # 缓存
    "TTS_SEGMENT_CACHE_MAX_ENTRIES": ("int", "缓存配置", "段缓存 LRU 上限（条）"),
    "TTS_SEGMENT_CACHE_TTL_DAYS": ("int", "缓存配置", "段缓存过期天数"),
    "TTS_SEGMENT_CACHE_MAX_SIZE_GB": ("int", "缓存配置", "段缓存最大磁盘占用（GB）"),
    # 章节切分
    "CHAPTER_SPLIT_PATTERNS": ("list[str]", "章节切分", "切章正则匹配规则（每条一行）"),
    "CHAPTER_SPLIT_MIN_MATCHES": ("int", "章节切分", "最少匹配章节数"),
    "CHAPTER_SPLIT_HARD_FALLBACK_ENABLED": ("bool", "章节切分", "旧版兼容项：无标题书籍现始终按段落切分"),
    "CHAPTER_SPLIT_HARD_FALLBACK_MAX_CHARS": ("int", "章节切分", "硬切每块字符上限"),
    # 合成质量
    "TTS_MAX_SEGMENT_CHARS": ("int", "合成质量", "单段最大字符数（超长自动按句读切分）"),
    "POLISH_ENABLED": ("bool", "合成质量", "prepare 时用 LLM 润色纠错（每章一次调用，增加费用）"),
    "POLISH_MODE": ("str", "合成质量", "润色模式：diff（默认，LLM 只输出错字清单本地应用，约为 rewrite 耗时 1/10）/ rewrite（整章重写，回退通道）"),
    "POLISH_CONCURRENCY": ("int", "合成质量", "润色并发度（实际=min(本值, LLM 最大并发)；改后立即生效）"),
    # 对象存储（腾讯云 COS，走 S3 兼容协议）
    "STORAGE_BACKEND": ("str", "对象存储", "存储后端：local（仅本地盘）/ s3（腾讯云 COS）"),
    "S3_ENDPOINT": ("str", "对象存储", "COS 地域端点或桶访问域名，例：https://cos.ap-guangzhou.myqcloud.com"),
    "S3_REGION": ("str", "对象存储", "地域，例：ap-guangzhou"),
    "S3_BUCKET": ("str", "对象存储", "存储桶名（支持私有桶）"),
    "S3_ACCESS_KEY": ("str", "对象存储", "访问密钥 SecretId"),
    "S3_SECRET_KEY": ("str", "对象存储", "访问密钥 SecretKey"),
    "S3_PREFIX": ("str", "对象存储", "key 前缀（可留空），例：novel-tts"),
    "S3_PUBLIC_BASE_URL": ("str", "对象存储", "公开 CDN 下载域名（可留空，使用 COS 一小时签名链接）"),
    "S3_PATH_STYLE": ("bool", "对象存储", "是否用 path-style 寻址（COS 默认 false，MinIO 需 true）"),
    "STORAGE_CLEANUP_LOCAL": ("bool", "对象存储", "归档成功后删除本地副本（省磁盘；关掉可留双份便于排查）"),
    # 日志
    "LOG_LEVEL": ("str", "日志配置", "日志级别（INFO=阶段摘要；DEBUG 才有逐次 LLM 调用明细）"),
    "LOG_FILE": ("str", "日志配置", "日志文件路径"),
    "LOG_RETENTION_DAYS": ("int", "日志配置", "按天压缩归档保留天数（每天 0 点滚动压缩，超期自动清理；改后生效无需重启）"),
    # 认证
    "JWT_EXP_DAYS": ("int", "认证配置", "JWT 过期天数"),
    # ---- 豆包运行参数（页面化 P-env）----
    "DOUBAO_TTS_USE_V3": ("bool", "豆包配置", "豆包 TTS 切 v3 协议（默认 True；关掉会退回 v1 老端点）"),
    "DOUBAO_TTS_RPM_LIMIT": ("int", "豆包配置", "豆包 TTS RPM 限流"),
    "MINIMAX_TTS_RPM_LIMIT": ("int", "限流配置", "MiniMax T2A v2 请求预算（默认 10 RPM；免费 10、充值 20，主/子账号共享）"),
    "DOUBAO_AUDIO_SAMPLE_RATE": ("int", "豆包配置", "豆包合成采样率（Hz，默认 24000）"),
    "DOUBAO_AUDIO_LOUDNESS_RATE": ("int", "豆包配置", "豆包合成响度（-50~100，默认 0）"),
    "DOUBAO_TTS_V3_BASE_URL": ("str", "豆包配置", "豆包 v3 TTS 端点（留空走 provider）"),
    # ---- 「灵感」功能（每日选题情报）----
    "INSPIRATION_ENABLED": ("bool", "灵感", "启用灵感功能（总开关；关闭后不自动运行，手动也禁用）"),
    "INSPIRATION_DAILY_TIME": ("str", "灵感", "每日运行时间 HH:MM（非法回退 05:00）"),
    "INSPIRATION_TIMEZONE": ("str", "灵感", "调度时区（非法回退 Asia/Shanghai）"),
    "INSPIRATION_ITEMS_PER_RUN": ("int", "灵感", "每次生成条数（默认 3；同轮每题材/每引擎最多 1 条）"),
    "INSPIRATION_TARGET_SIGNALS": ("int", "灵感", "单轮目标信号数（单源配额 = ceil(目标/启用源数)）"),
    "INSPIRATION_DEDUPE_DAYS": ("int", "灵感", "主题去重窗口（天）"),
    "INSPIRATION_SIGNAL_WINDOW_HOURS": ("int", "灵感", "信号时间窗口（小时）"),
    "INSPIRATION_MAX_SIGNALS": ("int", "灵感", "单次最多处理信号数"),
    "INSPIRATION_FETCH_TIMEOUT_SECONDS": ("int", "灵感", "单来源抓取超时（秒，html/rss）"),
    "INSPIRATION_API_FETCH_TIMEOUT_SECONDS": ("int", "灵感", "API 搜索源抓取超时（秒）"),
    "INSPIRATION_LLM_MODEL": ("str", "灵感", "提炼/打分 LLM 模型（空=使用当前激活 LLM）"),
    "INSPIRATION_QA_ENABLED": ("bool", "灵感", "质量审校开关（关=只跑确定性校验；跳过不算失败）"),
    "INSPIRATION_QA_MODEL": ("str", "灵感", "质量审校模型（空=沿用提炼模型，再空=当前激活）"),
    "INSPIRATION_SEARCH_QUERIES_JSON": ("json", "灵感", "搜索查询词列表 JSON"),
    "INSPIRATION_CIRCUIT_FAILURES": ("int", "灵感", "连续失败熔断阈值"),
    "INSPIRATION_ALERT_WEBHOOK": ("str", "灵感", "告警 webhook（空则用日报告警 webhook）"),
    "INSPIRATION_RETENTION_DAYS": ("int", "灵感", "运行记录保留天数"),
    # ---- AI 漫剧（drama）----
    "DRAMA_ENABLED": ("bool", "AI漫剧", "启用 AI 漫剧功能（关闭后生成类接口 404、队列不启动）"),
    "NAMING_ENABLED": (
        "bool", "AI漫剧",
        "起名阶段：true=自动生成推荐名（默认）/ false=只关闭新生成，仍拦截残留占位符",
    ),
    "DRAMA_QUEUE_CONCURRENCY": ("int", "AI漫剧", "漫剧车道并发（同一项目内串行）"),
    "DRAMA_SHOT_SECONDS": ("int", "AI漫剧", "默认单镜时长（秒）"),
    "DRAMA_SHOT_MODE": ("str", "AI漫剧", "分镜粒度：scene=一场一镜 / shot=逐镜（回退）"),
    "DRAMA_SCENE_GATE_MODE": (
        "str", "AI漫剧",
        "场景数据闸门（付费出图前）：off=不判（默认）/ warn=判并记录 / block=L0 阻断；"
        "灰度开关，打开需报批",
    ),
    "DRAMA_SCENE_MAX_SECONDS": ("int", "AI漫剧", "场景长镜单段时长上限（秒），超出按上限均分"),
    "DRAMA_TRACK_SHADOW_ENABLED": (
        "bool", "AI漫剧",
        "文武三轨影子档（record_only）：只分类并记录版本，不改镜数/时长/提示词；"
        "默认关。唯一轨相关设置项——轨参数只在 track_profiles.json，不在设置页",
    ),
    "DRAMA_MAX_SHOTS_PER_EPISODE": ("int", "AI漫剧", "单集镜数硬上限"),
    "DRAMA_MAX_EPISODES": ("int", "AI漫剧", "单项目集数上限（千集规模，默认 1000）"),
    "DRAMA_VOLUME_SIZE": ("int", "AI漫剧", "每卷集数（默认 20，卷纲/集纲与分页按此分卷）"),
    "DRAMA_SHOT_LANGUAGE_ENABLED": (
        "bool", "AI漫剧", "镜头语言：整集一次导演增强（失败自动降级）",
    ),
    "DRAMA_SHOT_LANGUAGE_PROVIDER": (
        "str", "AI漫剧",
        "镜头语言通道：llm=项目 LLM（默认，按 CNY 记账）/ libtv=LibTV GVLM/CVLM（积分，opt-in）",
    ),
    "DRAMA_SHOT_LANGUAGE_MODEL": (
        "str", "AI漫剧", "libtv 通道镜头语言模型名（默认 GVLM 3.1；llm 通道不用它）",
    ),
    "DRAMA_SHOT_LANGUAGE_REPAIR_MODEL": (
        "str", "AI漫剧", "libtv 通道畸形修复模型名（默认 CVLM 5.5，每集最多一次）",
    ),
    "DRAMA_SHOT_LANGUAGE_TIMEOUT_SECONDS": (
        "int", "AI漫剧", "镜头语言单次调用超时（秒，默认 180）",
    ),
    "DRAMA_AUTO_PREFETCH": (
        "bool", "AI漫剧",
        "滚动预生成下一卷（默认关；关闭时仅记日志，手动生成入口不受影响）",
    ),
    "DRAMA_IMAGE_CONCURRENCY": ("int", "AI漫剧", "分镜图/资产图生成并发"),
    "DRAMA_IMAGE_TIMEOUT_SECONDS": ("int", "AI漫剧", "单图生成超时（秒）"),
    "DRAMA_VIDEO_TIMEOUT_SECONDS": ("int", "AI漫剧", "单镜视频轮询超时（秒，默认 4500=75 分钟，覆盖 LibTV 长任务）"),
    "DRAMA_VIDEO_MODEL": (
        "str", "AI漫剧",
        "视频模型 id（高级覆盖）：默认跟随「模型配置」里激活的视频模型，"
        "此处填写可单独覆盖（脚本用）；都为空=未配置",
    ),
    "DRAMA_VIDEO_POLL_INTERVAL_SEC": ("int", "AI漫剧", "单镜视频首轮轮询间隔（秒，指数退避封顶 30 秒）"),
    "DRAMA_VIDEO_RESOLUTION": ("str", "AI漫剧", "视频输出分辨率（720p/1080p；模型不支持时回退该模型默认值）"),
    "DRAMA_VIDEO_CONCURRENCY": ("int", "AI漫剧", "单集视频并发镜数（1–5，越界自动夹取）"),
    "DRAMA_IMAGE_PROVIDER": (
        "str", "AI漫剧", "漫剧图片通道：magpie（默认 HTTP）/ libtv（本地 CLI 画布，支持参考图）",
    ),
    "DRAMA_VIDEO_PROVIDER": (
        "str", "AI漫剧", "漫剧视频通道：magpie（默认 HTTP）/ libtv（本地 CLI 画布）",
    ),
    "LIBTV_CLI_PATH": ("str", "AI漫剧", "libtv CLI 绝对路径（默认 /root/.libtv/libtv）"),
    "LIBTV_IMAGE_MODEL": ("str", "AI漫剧", "LibTV 图片模型显示名（libtv model search --type image）"),
    "LIBTV_VIDEO_MODEL": ("str", "AI漫剧", "LibTV 视频模型显示名（如 HappyWan）"),
    "LIBTV_IMAGE_QUALITY": ("str", "AI漫剧", "LibTV 图片画质（默认 1K，开发期最低画质）"),
    "LIBTV_VIDEO_RESOLUTION": ("str", "AI漫剧", "LibTV 视频分辨率（默认 480P，开发期最低画质）"),
    "LIBTV_IMAGE_TIMEOUT_SECONDS": ("int", "AI漫剧", "LibTV 单图生成超时（秒，默认 300）"),
    "LIBTV_VIDEO_TIMEOUT_SECONDS": ("int", "AI漫剧", "LibTV 单视频生成超时（秒，默认 4200）"),
    "LIBTV_TTS_TIMEOUT_SECONDS": ("int", "AI漫剧", "LibTV Seed Audio 单句配音超时（秒，默认 600）"),
    "DRAMA_COMPOSE_AUDIO_MODE": (
        "str", "AI漫剧",
        "完整版音轨模式：video_only=仅视频原音（默认） / mix=视频环境声+TTS对白 / "
        "tts_only=仅配音（丢弃视频音轨）",
    ),
    "DRAMA_TTS_ENABLED": (
        "bool", "AI漫剧",
        "TTS 配音阶段开关（默认关：成片用视频自带对白，tts 阶段标 skipped 不合成）",
    ),
    "DRAMA_DIALOGUE_VERIFY_ENABLED": (
        "bool", "AI漫剧",
        "台词覆盖闸门：每镜出片后 ASR 转写比对台词（不达标重生成 1 次）",
    ),
    "DRAMA_ASR_MODEL_DIR": (
        "str", "AI漫剧",
        "台词校验 ASR 模型目录（faster-whisper small，默认 /root/asr-models，仓库外）",
    ),
    "DRAMA_DIALOGUE_MIN_COVERAGE": (
        "float", "AI漫剧",
        "台词单句拼音覆盖率下限（默认 0.7，低于则判不达标）",
    ),
    "DRAMA_DIALOGUE_REGEN_COVERAGE": (
        "float", "AI漫剧",
        "低于该覆盖率才重生成（默认 0.45；0.45~0.7 只标 dialogue_warn 不重拍）",
    ),
    "DRAMA_BURN_SUBTITLES": (
        "bool", "AI漫剧",
        "合成时把字幕烧进画面（默认开；关闭则只保留旁挂 .srt）",
    ),
    "DRAMA_SUB_FONT_SIZE": (
        "int", "AI漫剧",
        "字幕字号 px（0=按画幅自动：竖屏 54 / 横屏 42）",
    ),
    "DRAMA_SUB_MARGIN_V": (
        "int", "AI漫剧",
        "字幕距底 px（0=按画幅自动：竖屏 140 / 横屏 85）",
    ),
    "DRAMA_SUB_MAX_CHARS": (
        "int", "AI漫剧",
        "字幕每行字数上限（0=按画幅自动：竖屏 13）",
    ),
    "DRAMA_POSTCHECK_ENABLED": (
        "bool", "AI漫剧",
        "成片体检开关（合成后检查流/时长/黑帧/音频/字幕带/转码，报告随片归档）",
    ),
    "DRAMA_POSTCHECK_BLOCK": (
        "bool", "AI漫剧",
        "成片体检拦截级是否阻止出片（默认关=纯报告模式，先跑满 10 集再谈升级）",
    ),
    "DRAMA_RISK_WARN": (
        "bool", "AI漫剧",
        "结构重复风险评分（只告警不阻断；按项目聚合、给分位数与样本量）",
    ),
    "DRAMA_BUDGET_CNY_PER_PROJECT": ("float", "AI漫剧", "单项目成本熔断阈值（元）"),
    "DRAMA_BUDGET_CREDITS_PER_PROJECT": (
        "float", "AI漫剧",
        "单项目积分预算上限（LibTV 用；0=未启用。汇率未知时靠它拦截积分耗尽）",
    ),
    "LIBTV_CREDIT_CNY": (
        "float", "AI漫剧",
        "LibTV 积分→人民币汇率（元/积分；0=未知，credits 照记、CNY 标 cny_unknown）",
    ),
    "DRAMA_IMAGE_CREDITS_OVERRIDE_PER_CALL": (
        "float", "AI漫剧",
        "图片积分单价缺失时的单张估算覆盖（积分/张；0=未配置=拒绝出图，"
        "仅单张可用且写审计）",
    ),
    "DRAMA_IMAGE_CREDITS_OVERRIDE_REASON": (
        "str", "AI漫剧",
        "上述估算覆盖的原因（写入 cost_audit.jsonl 审计）",
    ),
    "DRAMA_MODEL_PRICES": (
        "json", "AI漫剧",
        "漫剧单价表 JSON（元/千token、元/张、元/千字、元/秒；"
        "image_per_call_by_model / video_per_sec_by_model 可按模型 id 覆盖；"
        "video_credits_per_sec_by_model / image_credits_per_call_by_model 为 LibTV 积分价）",
    ),
    "DRAMA_LLM_TIMEOUT": ("int", "AI漫剧", "单次剧本/设定 LLM 超时（秒）"),
    "DRAMA_PROMPT_VERSION": ("str", "AI漫剧", "Prompt 版本号"),
    "DRAMA_TASK_TIMEOUT_HOURS": ("int", "AI漫剧", "单阶段任务超时（小时，孤儿判定）"),
    "DRAMA_SEASON_TEXT_TOKEN_BUDGET": (
        "int", "AI漫剧",
        "全季文本编排 LLM token 预算（0=不限；到点暂停任务，可调大后续跑）",
    ),
    "DRAMA_LLM_MAX_TOKENS": (
        "int", "AI漫剧",
        "文本阶段单次 LLM max_tokens（默认 32768；截断时自动升档 65536 重试一次）",
    ),
}

# 只读字段（展示用，不可通过 API 修改）
_READONLY_SETTINGS = {
    "ENV": ("str", "系统", "运行环境"),
    "DISABLE_AUTH": ("bool", "系统", "禁用认证"),
    "STRICT_PROD_SECURITY": ("bool", "系统", "严格生产安全"),
    "DATABASE_URL": ("str", "系统", "数据库 URL"),
    "DATA_DIR": ("str", "系统", "数据目录"),
    "AUDIO_DIR": ("str", "系统", "音频目录"),
    "BIND_HOST": ("str", "系统", "监听地址"),
    "PORT": ("int", "系统", "监听端口"),
}

# 需要脱敏回显的设置键（GET 回「***」+ 末 4 位；PUT 收到「***」占位时保留原值）。
# W147：此前这里是空集（注释写着"保留机制"），导致 S3_ACCESS_KEY / S3_SECRET_KEY /
# LLM_API_KEY 等**明文回显**。现在改为按 config.is_sensitive_setting_key 的规则
# 从可编辑 + 只读键里推导，后续任何 *_KEY/*_TOKEN/*_SECRET* 键自动纳入。
_SENSITIVE_SETTING_KEYS: set[str] = {
    key for key in (*_EDITABLE_SETTINGS, *_READONLY_SETTINGS)
    if is_sensitive_setting_key(key)
}


class SettingsResp(BaseModel):
    """设置项：key、值、类型、分组、标签、是否只读"""
    key: str
    value: str | int | float | bool | list | dict | None
    type: str
    group: str
    label: str
    readonly: bool = False


class SettingsUpdateReq(BaseModel):
    # json 类型既可能是对象也可能是数组（如 INSPIRATION_SEARCH_QUERIES_JSON），放宽为 list
    updates: dict[str, str | int | float | bool | list | dict] = Field(default_factory=dict)


# =====================================================================
# 多厂商模型配置（/api/providers GET/PUT）
# 设计：独立于 settings 通用接口，避免把超长 JSON 塞进 settingsUpdate.updates。
# =====================================================================


def _redact_provider(p: dict) -> dict:
    """脱敏单个厂商：所有 secret/key 字段只回显末4位 + configured 标志，绝不回显明文。

    支持脱敏的字段（豆包与 MiniMax 共用）：
      - api_key          (通用 / MiniMax)
      - secret           (豆包 SK)
      - app_id           (豆包 APP_ID，纯数字，但也脱敏避免泄露账号)

    GET 响应的所有敏感字段永远是 "***LAST4" 或空 + configured bool。
    """
    if not isinstance(p, dict):
        return p
    out = dict(p)
    for obsolete in ("icl_api_key", "icl_access_key", "icl_endpoint"):
        out.pop(obsolete, None)
    sensitive_fields = ("api_key", "secret", "app_id")
    for f in sensitive_fields:
        if f not in out:
            continue
        raw = (out.get(f) or "").strip()
        if raw:
            out[f] = "***" + raw[-4:]
            out[f"{f}_configured"] = True
        else:
            out[f] = ""
            out[f"{f}_configured"] = False
    return out


@router.get("/providers")
async def get_providers(current: User = Depends(get_current_user)):
    """返回所有厂商配置（含未启用）和当前激活模型。

    安全：api_key 字段对调用方只暴露末4位 + configured 标记，绝不返回完整密钥。
    """
    from ..core.config import list_providers, get_active
    tts_pid, tts_mid, _ = get_active("tts")
    llm_pid, llm_mid, _ = get_active("llm")
    image_pid, image_mid, _ = get_active("image")
    video_pid, video_mid, _ = get_active("video")
    providers = list_providers()
    for p in providers:
        if p.get("id") == "minimax":
            p = dict(p)
            models = list(p.get("models") or [])
            for mid, label in (("speech-2.8-hd", "MiniMax Speech 2.8 HD"),
                               ("speech-2.8-turbo", "MiniMax Speech 2.8 Turbo"),
                               ("image-01", "MiniMax Image 01"),
                               ("image-01-live", "MiniMax Image 01 Live")):
                if not any(m.get("id") == mid for m in models):
                    models.append({"id": mid, "label": label, "kind": "image" if mid.startswith("image-") else "tts"})
            p["models"] = models
            providers = [p if item.get("id") == "minimax" else item for item in providers]
            break
    return {
        "providers": [_redact_provider(p) for p in providers],
        "active": {
            "tts": {"provider_id": tts_pid, "model_id": tts_mid},
            "llm": {"provider_id": llm_pid, "model_id": llm_mid},
            "image": {"provider_id": image_pid, "model_id": image_mid},
            "video": {"provider_id": video_pid, "model_id": video_mid},
        },
    }


@router.put("/providers")
async def update_providers(
    cfg: dict,
    current: User = Depends(get_current_user),
):
    """覆盖式保存多厂商结构；同时同步刷新 ACTIVE_* 字段，确保 TTS/LLM 即时生效。

    安全：
    - api_key 接受占位符 "***LAST4"：保留现有 key 不覆盖；
      接受空字符串：清空；接受其他：当作新值。
    - 校验每个 provider 的结构与字段名。
    """
    from ..core.config import save_providers_config, get_provider, get_active, _parse_providers_config
    if not isinstance(cfg, dict) or "providers" not in cfg:
        raise HTTPException(400, "请求体必须包含 providers 列表")

    providers_in = cfg.get("providers") or []
    active_in = cfg.get("active") or {}
    # 校验结构
    for i, p in enumerate(providers_in):
        if not isinstance(p, dict):
            raise HTTPException(400, f"providers[{i}] 不是对象")
        if "id" not in p or not p["id"]:
            raise HTTPException(400, f"providers[{i}].id 必填")
        # 敏感字段占位符处理：***xxxx → 保留原值；空字符串 → 清空；其他 → 新值
        # 覆盖全部 secret/key 字段（与 _redact_provider 对齐）。
        old_prov = next(
            (x for x in _parse_providers_config().get("providers", []) if x.get("id") == p["id"]),
            None,
        )
        for obsolete in ("icl_api_key", "icl_access_key", "icl_endpoint"):
            p.pop(obsolete, None)
        for f in ("api_key", "secret", "app_id"):
            raw = p.get(f)
            if isinstance(raw, str) and raw.startswith("***"):
                p[f] = (old_prov or {}).get(f, "")

    # 激活项：必须是已存在的 provider，且 model_id 必须是该 provider 下的 model 且 kind 一致
    for kind in ("tts", "llm", "image", "video"):
        a = (active_in.get(kind) or {})
        pid = a.get("provider_id")
        mid = a.get("model_id")
        if not pid:
            continue
        prov = next((p for p in providers_in if p.get("id") == pid), None)
        if not prov:
            raise HTTPException(400, f"active.{kind}.provider_id={pid!r} 不存在")
        old_pid, old_mid, old_prov = get_active(kind)
        inherited_disabled_default = (
            pid == old_pid and mid == old_mid
            and old_prov is not None and not old_prov.get("enabled")
        )
        if not prov.get("enabled") and not inherited_disabled_default:
            raise HTTPException(400, f"请先启用厂商 {pid}")
        if kind == "tts" and pid not in ("doubao", "minimax"):
            raise HTTPException(400, "TTS 只能激活豆包或 MiniMax")
        if mid:
            model = next((m for m in (prov.get("models") or []) if m.get("id") == mid), None)
            if not model:
                raise HTTPException(400, f"active.{kind}.model_id={mid!r} 不在厂商 {pid!r} 的模型列表中")
            if model.get("kind") != kind:
                raise HTTPException(
                    400,
                    f"active.{kind}.model_id={mid!r} 的 kind={model.get('kind')!r}，与角色 {kind!r} 不匹配",
                )
        if kind == "tts" and pid == "minimax":
            from ..ai.providers.minimax.tts import SUPPORTED_TTS_MODELS
            if mid not in SUPPORTED_TTS_MODELS:
                raise HTTPException(400, "请选择 MiniMax 官方支持的语音合成模型")
        if kind == "tts" and pid == "doubao" and mid not in ("volcano_tts", "seed-tts-2.0"):
            raise HTTPException(400, "豆包系统音色只支持语音合成 2.0 模型")
    save_providers_config(cfg)
    # 同步激活字段到 settings
    tts_a = active_in.get("tts") or {}
    llm_a = active_in.get("llm") or {}
    video_a = active_in.get("video") or {}
    settings.ACTIVE_TTS_PROVIDER = tts_a.get("provider_id") or ""
    settings.ACTIVE_TTS_MODEL = tts_a.get("model_id") or ""
    settings.ACTIVE_LLM_PROVIDER = llm_a.get("provider_id") or ""
    settings.ACTIVE_LLM_MODEL = llm_a.get("model_id") or ""
    settings.ACTIVE_VIDEO_PROVIDER = video_a.get("provider_id") or ""
    settings.ACTIVE_VIDEO_MODEL = video_a.get("model_id") or ""
    # W54：`active.video` 是唯一用户入口，保存时同步写入 DRAMA_VIDEO_MODEL，
    # 避免「设置页显示 A、漫剧实际用 B」。DRAMA_VIDEO_MODEL 仅作脚本/高级覆盖，
    # 通过设置页保存会被这里的激活值覆盖（两处保持一致）。
    settings.DRAMA_VIDEO_MODEL = settings.ACTIVE_VIDEO_MODEL
    # 同步值要落盘：否则重启后 DRAMA_VIDEO_MODEL 会回退到 app_settings 里的旧值，
    # 导致记账（video.py 读它取单价）与实际模型不符。
    try:
        from ..core.config import save_runtime_settings_async
        await save_runtime_settings_async(
            {"DRAMA_VIDEO_MODEL": settings.DRAMA_VIDEO_MODEL})
    except Exception as e:  # noqa: BLE001  持久化失败不影响保存
        logger.warning("[providers] 持久化 DRAMA_VIDEO_MODEL 失败: %s: %s",
                       type(e).__name__, e)
    # 让新的激活 LLM 厂商/模型/思考开关即时生效（否则单例会缓存旧实例）
    try:
        from ..ai.factory import invalidate_llm_cache
        invalidate_llm_cache()
    except Exception:
        pass

    return {
        "ok": True,
        "providers": [_redact_provider(p) for p in providers_in],
        "note": "已持久化到 data/providers_config.json，重启后端自动生效",
    }


_PROVIDER_SECRET_FIELDS = ("api_key", "secret", "app_id")
_PROVIDER_MASK = "***"


def _mask_providers_config_json(raw: str) -> str:
    """GET /settings 回显：厂商 api_key / secret / app_id 换成固定掩码，其它字段原样。

    `/api/providers` 已用 `_redact_provider` 脱敏，但设置页的 `PROVIDERS_CONFIG` 是
    同一份明文 JSON，管理员 token 泄露会直接暴露全部厂商 key，因此这里同样脱敏。
    """
    try:
        cfg = _json.loads(raw or "{}")
    except (TypeError, ValueError):
        return raw
    if not isinstance(cfg, dict) or not isinstance(cfg.get("providers"), list):
        return raw
    masked = []
    for prov in cfg["providers"]:
        if not isinstance(prov, dict):
            masked.append(prov)
            continue
        item = dict(prov)
        for field in _PROVIDER_SECRET_FIELDS:
            val = item.get(field)
            if isinstance(val, str) and val.strip():
                item[field] = _PROVIDER_MASK
        masked.append(item)
    out = dict(cfg)
    out["providers"] = masked
    return _json.dumps(out, ensure_ascii=False)


def _restore_providers_config_json(incoming: str, existing: str) -> str:
    """PUT /settings：厂商敏感字段收到掩码时保留库里原值，收到真实值才覆盖。

    按 provider id 匹配原配置；新增厂商的掩码字段无法还原，回落为空串。
    """
    try:
        new_cfg = _json.loads(incoming or "{}")
        old_cfg = _json.loads(existing or "{}")
    except (TypeError, ValueError):
        return incoming
    if not isinstance(new_cfg, dict) or not isinstance(new_cfg.get("providers"), list):
        return incoming
    old_by_id: dict[str, dict] = {}
    if isinstance(old_cfg, dict) and isinstance(old_cfg.get("providers"), list):
        for prov in old_cfg["providers"]:
            if isinstance(prov, dict) and prov.get("id"):
                old_by_id[str(prov["id"])] = prov
    restored = []
    for prov in new_cfg["providers"]:
        if not isinstance(prov, dict):
            restored.append(prov)
            continue
        item = dict(prov)
        old = old_by_id.get(str(item.get("id"))) or {}
        for field in _PROVIDER_SECRET_FIELDS:
            val = item.get(field)
            if not (isinstance(val, str) and val.startswith(_PROVIDER_MASK)):
                continue
            item[field] = old.get(field) if isinstance(old.get(field), str) else ""
        restored.append(item)
    out = dict(new_cfg)
    out["providers"] = restored
    return _json.dumps(out, ensure_ascii=False)


def _mask_secret(raw) -> str:
    """脱敏设置值：非空回显「***」+ 末 4 位，空回显空串。"""
    s = (raw or "").strip()
    if not s:
        return ""
    return "***" + s[-4:]


@router.get("/settings", response_model=list[SettingsResp])
async def get_settings(
    cred: HTTPAuthorizationCredentials = Depends(HTTPBearer()),
):
    """返回所有可配置项的当前值"""
    payload = decode_token(cred.credentials)
    if not payload:
        raise HTTPException(401, "无效凭证")

    result: list[SettingsResp] = []
    # 可编辑项
    for key, (typ, group, label) in _EDITABLE_SETTINGS.items():
        val = getattr(settings, key, None)
        if key in _SENSITIVE_SETTING_KEYS:
            val = _mask_secret(val)
        elif key == "PROVIDERS_CONFIG" and isinstance(val, str):
            val = _mask_providers_config_json(val)
        result.append(SettingsResp(
            key=key, value=val, type=typ, group=group, label=label, readonly=False,
        ))
    # 只读项
    for key, (typ, group, label) in _READONLY_SETTINGS.items():
        val = getattr(settings, key, None)
        # 简化：路径转字符串
        if hasattr(val, "__fspath__"):
            val = str(val)
        if key in _SENSITIVE_SETTING_KEYS:
            val = _mask_secret(val)
        result.append(SettingsResp(
            key=key, value=val, type=typ, group=group, label=label, readonly=True,
        ))
    return result


@router.put("/settings", response_model=dict)
async def update_settings(
    req: SettingsUpdateReq,
    cred: HTTPAuthorizationCredentials = Depends(HTTPBearer()),
):
    """更新运行时配置（内存 + app.db app_settings 表持久化）。支持 int/str/bool/list[str]/json。"""
    payload = decode_token(cred.credentials)
    if not payload:
        raise HTTPException(401, "无效凭证")

    updated: list[str] = []
    skipped: list[str] = []
    note_extras: list[str] = []

    for key, val in req.updates.items():
        if key not in _EDITABLE_SETTINGS:
            skipped.append(key)
            continue
        typ = _EDITABLE_SETTINGS[key][0]
        # 类型转换
        try:
            if typ == "int":
                val = int(val)
            elif typ == "float":
                val = float(val)
            elif typ == "bool":
                if isinstance(val, str):
                    val = val.lower() in ("1", "true", "yes", "on")
                val = bool(val)
            elif typ == "str":
                val = str(val)
            elif typ == "list[str]":
                # 支持传 list，或传入字符串时按换行拆分成 list
                if isinstance(val, list):
                    val = [str(x).strip() for x in val if str(x).strip()]
                else:
                    val = [
                        ln.strip() for ln in str(val).splitlines()
                        if ln.strip()
                    ]
            elif typ == "json":
                # 接受 dict 或 string；序列化后再写回 settings
                import json as _json_mod
                if isinstance(val, (dict, list)):
                    # 简单结构校验
                    val = _json_mod.dumps(val, ensure_ascii=False)
                elif isinstance(val, str):
                    # 校验 JSON 合法
                    parsed = _json_mod.loads(val)
                    val = _json_mod.dumps(parsed, ensure_ascii=False)
                else:
                    raise ValueError(f"json 字段类型不支持: {type(val)}")
            else:
                skipped.append(f"{key}(未知类型 {typ})")
                continue
        except (ValueError, TypeError) as e:
            skipped.append(f"{key}(类型转换失败: {e})")
            continue

        # 厂商配置：api_key / secret / app_id 收到掩码 → 保留库里原值（GET 回显的就是掩码）
        if key == "PROVIDERS_CONFIG" and isinstance(val, str):
            val = _restore_providers_config_json(val, getattr(settings, key, "") or "")

        # 脱敏键：前端回传「***xxxx」占位符时保留现有值，不覆盖
        if key in _SENSITIVE_SETTING_KEYS and isinstance(val, str) and val.startswith("***"):
            val = getattr(settings, key, None) or ""

        setattr(settings, key, val)
        updated.append(key)

    # 特殊钩子：修改切章正则后即时编译 + 校验
    if "CHAPTER_SPLIT_PATTERNS" in updated:
        try:
            from ..services.book_split import refresh_chapter_patterns
            compiled = refresh_chapter_patterns()
            total = len(settings.CHAPTER_SPLIT_PATTERNS)
            success = len(compiled)
            note_extras.append(f"章节切分规则已即时生效：{success}/{total} 条编译成功")
            if success < total:
                note_extras.append(f"⚠️ 有 {total - success} 条正则语法错误，已自动跳过")
        except Exception as e:
            skipped.append(f"CHAPTER_SPLIT_PATTERNS(编译异常: {e})")
            updated.remove("CHAPTER_SPLIT_PATTERNS")

    # P2 #14：把 updates 中白名单内非敏感键持久化到 app.db app_settings 表
    try:
        from ..core.config import save_runtime_settings_async
        persist_res = await save_runtime_settings_async(
            {k: getattr(settings, k, None) for k in updated}
        )
        if persist_res.get("saved"):
            note_extras.append(
                f"已持久化 {len(persist_res['saved'])} 个键，重启后自动生效"
            )
        sensitive_skipped = [
            s for s in persist_res.get("skipped", [])
            if s.startswith(tuple(f"{k}(" for k in _SENSITIVE_SETTING_KEYS))
        ]
        if sensitive_skipped:
            # 敏感键只在内存生效、不入库：明确告诉调用方重启后要 .env 提供
            note_extras.append(
                "敏感凭据（" + "、".join(s.split("(", 1)[0] for s in sensitive_skipped)
                + "）不入库：仅对当前进程生效，重启后请在 .env / 环境变量中配置"
            )
        for s in persist_res.get("skipped", []):
            # 不影响 PUT 响应；只在日志记
            logger.debug(f"[runtime_settings] skip: {s}")
    except Exception as e:
        logger.warning(f"[runtime_settings] persist err: {type(e).__name__}: {e}")

    logger.info(f"[Settings] 更新配置: {updated}")
    if skipped:
        logger.warning(f"[Settings] 跳过: {skipped}")

    note = "配置已即时生效（内存 + app.db 持久化）。"
    if note_extras:
        note += " · " + " · ".join(note_extras)

    return {
        "ok": True,
        "updated": updated,
        "skipped": skipped,
        "note": note,
    }
