from __future__ import annotations
import asyncio
import gzip
import logging
import re
import shutil
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from fastapi import FastAPI, Request
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, RedirectResponse, Response

from .core.config import settings
from .db.session import init_db
from .api.routes import router as api_router, auth_router, public_router
from .api.agent_routes import router as agent_router
from .api.daily_routes import router as daily_router, public_router as daily_public_router
from .api.novel_routes import router as novel_router, public_router as novel_public_router
from .api.novel_names_routes import router as novel_names_router
from .api.inspiration_routes import router as inspiration_router
from .api.drama_routes import router as drama_router, ticket_router as drama_ticket_router
from .api.drama_content_routes import router as drama_content_router
from .api.drama_names_routes import router as drama_names_router
from .api.drama_qa_routes import router as drama_qa_router
from .api.demand_map_routes import router as demand_map_router
from .api.naming_routes import router as naming_router
from .services.auth import seed_admin_user

# ---------------------------------------------------------------------------
# 日志配置：同时输出到 stdout 和文件
# - LOG_FILE="" 时只走 stdout，不落盘
# - 文件 UTF-8，避免中文字符 ??? 替换
# - 解决 502/prepare 异常时"关掉终端日志就丢"的问题
#
# 文件滚动（H-19）：按天滚动 + gzip 压缩 + 按保留天数清理，取代旧的
# RotatingFileHandler(10MB×5)。旧方案三个问题：
#   ① 按大小滚动一天能切出十几个碎文件，排查时得挨个翻；
#   ② 无压缩，10MB×5 永远只有 50MB 窗口，大书 prepare 一天就滚没了；
#   ③ 按份数清理与"我要看上周三的日志"的时间直觉不匹配。
# 新方案：app.log → 每天 0 点 → app.log.YYYY-MM-DD.gz，保留最近
# LOG_RETENTION_DAYS 天（默认 14），启动/滚动时都清一次过期归档。
# 注：单进程部署（start.sh 一个 uvicorn worker）；多 worker 各自持有
# fd 同时写同一文件会滚乱，那是后续需求。
# ---------------------------------------------------------------------------
_LOG_FMT = logging.Formatter(
    "%(asctime)s | %(levelname)-5s | %(name)s:%(lineno)d | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
_log_level = getattr(logging, (settings.LOG_LEVEL or "INFO").upper(), logging.INFO)

# 归档文件名里的日期（TimedRotatingFileHandler MIDNIGHT 的 suffix）
_ARCHIVE_DATE_RE = re.compile(r"\.(\d{4}-\d{2}-\d{2})\.gz$")


class _DailyGzipFileHandler(TimedRotatingFileHandler):
    """按天滚动（午夜）+ gzip 压缩 + 按保留天数清理过期归档。

    不用 stdlib 的 namer/rotator 扩展点，直接在 doRollover 后追加两步，
    时间戳/DST/重开流的逻辑全部复用父类实现：
    1. 压缩所有「裸归档」（正常只有刚滚出的一个；上次崩溃残留在压缩前
       的裸文件也会在这里补上 —— 幂等）
    2. 清理超过保留期的 .gz（保留期从 settings 实时读，改配置立即生效，
       无需重启）
    """

    def __init__(self, filename: str, encoding: str = "utf-8"):
        super().__init__(
            filename, when="MIDNIGHT", backupCount=0, encoding=encoding
        )
        # 启动即清一次：服务器停一周没触发滚动，过期归档也不能积压
        self._cleanup_expired()

    def doRollover(self) -> None:
        super().doRollover()  # 改名 app.log → app.log.YYYY-MM-DD，重开流
        self._compress_plain_archives()
        self._cleanup_expired()

    # ---- 内部工具 ----

    def _compress_plain_archives(self) -> None:
        """把所有非 .gz 归档压成 .gz 并删原文件（gzip 压缩级别 6，日志文本
        实测压到 5~8%，10MB 当天文件 → 几百 KB 归档）。"""
        try:
            base = Path(self.baseFilename)
            for plain in base.parent.glob(base.name + ".*"):
                if plain.name.endswith(".gz") or plain.is_dir():
                    continue
                gz_path = plain.with_name(plain.name + ".gz")
                with open(plain, "rb") as f_in, gzip.open(
                    gz_path, "wb", compresslevel=6
                ) as f_out:
                    shutil.copyfileobj(f_in, f_out)
                plain.unlink()
        except OSError as e:
            # 归档压缩失败绝不影响日志写入主路径
            print(f"[logger][WARN] 归档压缩失败: {e}", flush=True)

    def _cleanup_expired(self) -> None:
        """删除超过保留期的 .gz 归档。日期优先从文件名解析（与滚动时间轴一致），
        解析失败回退文件 mtime。"""
        try:
            retention_days = max(
                1, int(getattr(settings, "LOG_RETENTION_DAYS", 14) or 14)
            )
            cutoff = date.today() - timedelta(days=retention_days)
            base = Path(self.baseFilename)
            for gz in base.parent.glob(base.name + ".*.gz"):
                m = _ARCHIVE_DATE_RE.search(gz.name)
                if m:
                    try:
                        d = datetime.strptime(m.group(1), "%Y-%m-%d").date()
                    except ValueError:
                        d = date.fromtimestamp(gz.stat().st_mtime)
                else:
                    d = date.fromtimestamp(gz.stat().st_mtime)
                if d < cutoff:
                    gz.unlink()
        except OSError as e:
            print(f"[logger][WARN] 过期归档清理失败: {e}", flush=True)


# 根 logger：先清掉 uvicorn/pytest 可能预挂的 handler，避免重复行
_root = logging.getLogger()
for _h in list(_root.handlers):
    _root.removeHandler(_h)
_root.setLevel(_log_level)

# 1) stdout handler
_stream_h = logging.StreamHandler()
_stream_h.setLevel(_log_level)
_stream_h.setFormatter(_LOG_FMT)
_root.addHandler(_stream_h)

# 2) 文件 handler（按天滚动 + gzip + 保留 LOG_RETENTION_DAYS 天）
if settings.LOG_FILE:
    try:
        _log_path = Path(settings.LOG_FILE)
        # 相对路径相对进程 CWD 解析；父目录不存在则自动创建
        _log_path.parent.mkdir(parents=True, exist_ok=True)
        _file_h = _DailyGzipFileHandler(filename=str(_log_path), encoding="utf-8")
        _file_h.setLevel(_log_level)
        _file_h.setFormatter(_LOG_FMT)
        _root.addHandler(_file_h)
        # 用 print 不走 logging，避免首行自己被过滤；给部署者一个明确指向
        print(
            f"[logger] 文件日志已启用: {str(_log_path)} "
            f"(level={logging.getLevelName(_log_level)}, "
            f"按天滚动+gzip, retention={settings.LOG_RETENTION_DAYS}d)",
            flush=True,
        )
    except Exception as _e:  # 权限/路径不可写时，不能把整个 app 拖崩
        print(f"[logger][WARN] 启用文件日志失败，回退仅 stdout: {_e}", flush=True)

logger = logging.getLogger("novel-tts")

# 屏蔽 httpx/httpcore 内部请求日志（我们自己会在 provider 层打更有上下文的日志）。
# H-24：实测 383 章一次 prepare 约 3 万行日志里近 2.9 万行是 httpcore 的 DEBUG
# 噪音——根 logger 被 setLevel(INFO) 后，第三方库里未显式 setLevel 的 logger
# （httpcore 就是）会继承根级别并把 DEBUG/INFO 全放出来。显式抬到 WARNING 才能压住。
for _noisy in ("httpx", "httpcore", "httpcore.http11", "httpcore.http2",
               "httpcore.connection", "asyncio", "uvicorn.access"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 先建库（app_settings 表需要存在）→ 再回填 providers 配置 → 再迁移旧 JSON → 最后加载 app_settings
    await init_db()
    logger.info("DB initialized")
    # W317：文武三轨影子档数据文件启动校验（R1–R11）。校验失败**拒绝启动**——
    # 数据文件是轨参数的唯一权威，不允许「先跑起来再说」；文件坏了必须由发布/CI 拦住。
    from .services.drama import track_profiles as _track_profiles

    _track = _track_profiles.load()   # TrackProfileError 直接向上抛
    logger.info("[drama] 轨道影子档 profile=%s version=%s tier=%s",
                _track.profile_id, _track.version, _track.active_tier)
    try:
        from .services.drama.content_versions import ensure_content_schema
        await ensure_content_schema()   # W205：内容版本/失效/override 列（幂等）
    except Exception as e:  # noqa: BLE001  建表失败不能阻断启动（P0 也会建）
        logger.warning("[drama] content schema ensure failed: %s: %s",
                       type(e).__name__, e)
    try:
        from .core.config import (
            load_providers_config_from_disk,
            load_runtime_settings_async,
            migrate_legacy_runtime_settings_json_once,
            _init_persistable_keys,
        )
        _init_persistable_keys()
        # providers 还在 JSON（不在本次迁移范围内）
        load_providers_config_from_disk()
        # 一次性迁移：旧 runtime_settings.json → app_settings，迁移后 JSON 被删
        await migrate_legacy_runtime_settings_json_once()
        # 从 DB 回填到 settings.*
        await load_runtime_settings_async()
        # 对象存储模式不再持久化 TTS 段缓存；此时配置已从 DB 回填。
        from .services.build import _run_seg_cache_gc_if_needed
        await asyncio.to_thread(_run_seg_cache_gc_if_needed, True)
    except Exception as e:
        logger.warning(f"[startup] 配置回填失败: {type(e).__name__}: {e}")
    # 启动时确保默认 admin 账号存在
    await seed_admin_user()
    # P1 #5：把 owner_user_id IS NULL 的孤儿项目一次性归属到 admin，
    # 让资源归属过滤立刻生效（不再泄露给"任意登录用户"）。
    try:
        from sqlalchemy import select
        from .db.session import get_session_factory
        from .db.models import User
        from .services.ownership import claim_orphan_projects
        factory = get_session_factory()
        async with factory() as s:
            admin = (
                await s.execute(
                    select(User).where(User.username == settings.SEED_ADMIN_USER)
                )
            ).scalar_one_or_none()
            if admin:
                n = await claim_orphan_projects(s, admin)
                if n:
                    logger.info(f"[ownership] 启动时已将 {n} 个孤儿项目归属到 admin")
    except Exception as e:
        logger.error(f"[ownership] 孤儿项目归属失败: {type(e).__name__}: {e}")
    # 启动 prepare 的启动恢复 + 看门狗：
    #   - 3s 后扫 DB 中 status=preparing 的项目，从 checkpoint 自动恢复
    #     （解决服务重启 / uvicorn reload / 杀进程后 status 卡死 preparing）
    #   - 15s 看门狗轮询：progress.updated_at 超过 PREPARE_STUCK_MINUTES 未更新，
    #     视为卡死自动恢复
    from .services.project import ensure_prepare_watchdog_started
    ensure_prepare_watchdog_started()
    # P1 #6：启动一次性媒体签名 token 过期清理后台任务
    try:
        from .services.media_sign import ensure_cleanup_started
        ensure_cleanup_started()
    except Exception as e:
        logger.error(f"[media_sign] 启动清理后台任务失败: {type(e).__name__}: {e}")
    # 科技前沿日报：清理上次进程退出时残留的"生成中"状态
    try:
        from .services.daily.pipeline import recover_stale_run
        if recover_stale_run():
            logger.info("[daily] 已清理残留的生成中状态")
    except Exception as e:
        logger.warning(f"[daily] 启动状态恢复失败: {type(e).__name__}: {e}")
    # 「灵感」功能：启动恢复（残留 running → failed）+ 每日调度器
    try:
        from .services.inspiration import pipeline as inspiration_pipeline
        from .services.inspiration import scheduler as inspiration_scheduler
        await inspiration_pipeline.recover_stale_runs()
        await inspiration_scheduler.seed_default_sources()
        inspiration_scheduler.ensure_scheduler_started()
    except Exception as e:
        logger.error(f"[inspiration] 启动恢复/调度器失败: {type(e).__name__}: {e}")
    # P1 #7：启动后台任务持久化（JobTask 表）的启动恢复 + 看门狗；
    # 把上次没跑完的孤儿任务自动 enqueue 一次，避免 UI 永远卡"合成中"。
    try:
        from .services.job_tasks import ensure_job_task_watchdog_started
        ensure_job_task_watchdog_started()
    except Exception as e:
        logger.error(f"[job_task] 启动 watchdog 失败: {type(e).__name__}: {e}")
    # 任务队列：识别/构建两条独立串行车道；服务重启后自动恢复排队任务
    try:
        from .services.task_queue import ensure_task_queue_started
        await ensure_task_queue_started()
    except Exception as e:
        logger.error(f"[task_queue] 启动调度器失败: {type(e).__name__}: {e}")
    # AI 小说创作：独立串行队列（仅 NOVEL_ENABLED 时启动；空表轮询开销可忽略）
    try:
        from .core.config import settings as _settings
        if getattr(_settings, "NOVEL_ENABLED", False):
            from .services.novel_queue import ensure_novel_queue_started
            await ensure_novel_queue_started()
    except Exception as e:
        logger.error(f"[novel_queue] 启动失败: {type(e).__name__}: {e}")
    # AI 漫剧：独立车道（仅 DRAMA_ENABLED 时启动；空表轮询开销可忽略）
    try:
        from .core.config import settings as _drama_settings
        if getattr(_drama_settings, "DRAMA_ENABLED", False):
            from .services.drama import queue as drama_queue
            await drama_queue.ensure_drama_queue_started()
    except Exception as e:
        logger.error(f"[drama.queue] 启动失败: {type(e).__name__}: {e}")
    try:
        yield
    finally:
        try:
            from .services.task_queue import stop_task_queue
            await stop_task_queue()
        except Exception:
            pass
        try:
            from .services.novel_queue import stop_novel_queue
            await stop_novel_queue()
        except Exception:
            pass
        try:
            from .services.drama import queue as drama_queue
            await drama_queue.stop_drama_queue()
        except Exception:
            pass
        try:
            from .services.inspiration.scheduler import stop_scheduler
            await stop_scheduler()
        except Exception:
            pass


app = FastAPI(
    title="AI 有声小说生成器",
    version="1.0.0",
    lifespan=lifespan,
    # 强制路由尾斜杠规范化：/api/projects/ → 307 → /api/projects
    # 避免前端 trailingSlash 或代理加斜杠导致 StaticFiles fallback 到 404
    redirect_slashes=True,
)

# W246：项目冻结 —— 服务层守卫抛出的 ProjectFrozen 统一映射 409 + code=PROJECT_FROZEN，
# 覆盖任何漏显式预检的路由（例如 queue.submit / 全季文本编排在服务层抛错）。
from .services.drama.freeze import ProjectFrozen as _ProjectFrozen  # noqa: E402


@app.exception_handler(_ProjectFrozen)
async def _handle_project_frozen(request: Request, exc: _ProjectFrozen):
    from fastapi.responses import JSONResponse

    return JSONResponse(
        status_code=409,
        content={"detail": {
            "detail": str(exc), "code": exc.code,
            "frozen_reason": exc.reason, "drama_id": exc.drama_id,
            "action": exc.action,
        }},
    )


# 大文件下载 / 流式传输：告诉前端反向代理（Nginx / Caddy）
# "不要缓冲整个响应再发"。代理默认会等整个 body 写完才 flush，
# 下载大 ZIP（可能 300MB+/整本书）时代理长时间不回客户端字节，
# 客户端 / CDN 先认为超时断开，浏览器就会看到 502，哪怕 uvicorn 没挂。
# 命中以下路径时统一设置响应头：
#   - download-all      : 整包 ZIP 下载
#   - chapters/*/download: 单章 MP3 下载
#   - /media/*          : 静态 MP3 试听 / <audio> 流式
_DOWNLOAD_PATH_RE = re.compile(
    r"(download-all$|chapters/\d+/download$|^/media/)"
)


@app.middleware("http")
async def _disable_proxy_buffering_for_downloads(
    request: Request, call_next
) -> Response:
    # ---- 尾斜杠规范化（内部转发，不返回307）----
    # 背景：next.config.js trailingSlash + 某些代理/previewer 会强制
    # "/api/projects" → "/api/projects/"。而 FastAPI 路由注册是"/api/projects"，
    # 精确匹配失败后，StaticFiles mount 在 "/" 会吞掉该请求，返回 404 HTML。
    #
    # 处理策略：
    #   - 检测到请求路径以 "/" 结尾且属于 /api 或 /media 前缀，
    #     直接修改 scope["path"] 去掉末尾斜杠，让 call_next 走正确的 APIRouter。
    #     这样对前端是"同一个请求"，不会触发浏览器的 fetch redirect 安全限制。
    #   - 如果 path == "/" 不处理（首页要正常返回）。
    path = request.url.path
    if (
        len(path) > 1
        and path.endswith("/")
        and (path.startswith("/api/") or path.startswith("/media/"))
    ):
        clean = path.rstrip("/") or "/"
        # Starlette scope 可变对象；直接修改 path、raw_path、full_path
        # 让后续的 call_next 按规范化后的路径重新匹配路由。
        scope = request.scope
        raw_query = scope.get("query_string", b"")
        scope["path"] = clean
        scope["raw_path"] = clean.encode("utf-8")
        if raw_query:
            scope["full_path"] = (clean + "?" + raw_query.decode("latin-1")).encode("utf-8")
        else:
            scope["full_path"] = clean.encode("utf-8")
    resp: Response = await call_next(request)
    if _DOWNLOAD_PATH_RE.search(request.url.path):
        # X-Accel-Buffering=no 对 Nginx 生效；Caddy 用类似的 disable_buffering
        # 也会尊重该头；对直连客户端没副作用。
        resp.headers.setdefault("X-Accel-Buffering", "no")
        # 额外显式给 Transfer-Encoding 放行（chunked），
        # 避免某些代理强制 Content-Length 后再发。
        if "Content-Length" not in resp.headers:
            resp.headers.setdefault("Transfer-Encoding", "chunked")
    return resp


# 路由挂载顺序：先 auth（无鉴权）→ public（无鉴权）→ agent（独立服务 token）
# → 业务（强制 JWT）
app.include_router(auth_router)
app.include_router(public_router)
# DSH Agent 桥接：不走用户 JWT，由 X-DSH-Token 单独鉴权（见 agent_routes.py）
app.include_router(agent_router)
# 科技前沿日报：feed.xml 公开（?key=），其余走用户 JWT（见 daily_routes.py）
app.include_router(daily_public_router)
app.include_router(daily_router)
# AI 小说创作（浏览器 JWT；NOVEL_ENABLED=false 时各端点返回 404）
app.include_router(novel_public_router)
app.include_router(novel_router)
# 小说起名阶段（浏览器 JWT；旧任务无槽位时走「无槽位」分支）
app.include_router(novel_names_router)
# 「灵感」功能（浏览器 JWT）
app.include_router(inspiration_router)
# 需求地图统计（只读；浏览器 JWT）
app.include_router(demand_map_router)
# 起名内核（浏览器 JWT；确定性、零网络、零 LLM）
app.include_router(naming_router)
# 漫剧草稿（浏览器 JWT）
app.include_router(drama_router)
# 下载票据路由：浏览器 <a href> 无法带 Authorization，入口自行校验 ticket/Bearer
app.include_router(drama_ticket_router)
app.include_router(drama_content_router)
app.include_router(drama_names_router)
app.include_router(drama_qa_router)
app.include_router(api_router)

# /media -> audio files（鉴权 + Range 支持）
media_dir = Path(settings.AUDIO_DIR)
media_dir.mkdir(parents=True, exist_ok=True)


def _token_from_scope(scope: dict) -> str | None:
    """从 ASGI scope 提取 token：Authorization: Bearer > ?token=…。

    StaticFiles.get_response(scope) 没有 Request 对象；我们直接解析 scope['headers'] 与 query string。
    """
    # headers（bytes）
    for k, v in scope.get("headers") or []:
        if k == b"authorization":
            try:
                decoded = v.decode("latin", errors="replace")
            except Exception:
                continue
            scheme, _, value = decoded.partition(" ")
            if scheme.lower() == "bearer" and value:
                return value.strip()
    # query string
    qs = scope.get("query_string") or b""
    if qs:
        try:
            from urllib.parse import parse_qs
            params = parse_qs(qs.decode("utf-8", errors="replace"))
            tok_list = params.get("token") or []
            if tok_list and tok_list[0]:
                return tok_list[0].strip()
        except Exception:
            return None
    return None


# 自定义 StaticFiles 支持 Range（浏览器 <audio> 拖动）+ JWT 鉴权
class _RangedAuthStaticFiles(StaticFiles):
    """需要有效 JWT 才能访问的静态文件服务。

    校验方式： Authorization: Bearer <token> 或 ?token=<token>（后者供
    <audio src="...?token=..."> 等浏览器原生标签消费；前者供 fetch 用）。

    P1 #5 资源归属：所有 build_<id>_ 文件（章节、分卷 ZIP、预览、时间轴）
    都按 build → project 校验 owner；preview_u<uid>_ 文件按创建者校验。

    目录解析：每次请求都重新读 settings.AUDIO_DIR，这样测试中通过
    monkeypatch 修改 settings.AUDIO_DIR 也能立即生效（无需重启进程）。
    """

    def lookup_path(self, path: str):  # type: ignore[override]
        """每次请求实时解析 settings.AUDIO_DIR，避免 mount 时锁死目录。"""
        import os as _os
        directory = _os.path.realpath(str(settings.AUDIO_DIR))
        joined = _os.path.join(directory, path)
        full_path = _os.path.realpath(joined)
        if _os.path.commonpath([full_path, directory]) != directory:
            return "", None
        try:
            return full_path, _os.stat(full_path)
        except (FileNotFoundError, NotADirectoryError):
            return "", None

    async def get_response(self, path, scope):  # type: ignore[override]
        from starlette.responses import JSONResponse

        # DISABLE_AUTH（调试模式）：直接放行，不要求 token
        if settings.DISABLE_AUTH:
            return await super().get_response(path, scope)

        token = _token_from_scope(scope)
        if not token:
            return JSONResponse(
                {"detail": "Missing token"}, status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
        username: str | None = None
        try:
            from .api.routes import _decode_token_for_static
            username = _decode_token_for_static(token, settings)
        except Exception as e:
            logger.warning(f"[media] 鉴权失败: {type(e).__name__}: {e}")
            return JSONResponse(
                {"detail": "Invalid token"}, status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
        if not username:
            return JSONResponse(
                {"detail": "Invalid token"}, status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )

        # 只要属于 build，就必须按 project 校验；不能只枚举 MP3/整包 ZIP，
        # 否则分卷 ZIP 和含正文的 timings.json 会绕过归属检查。
        import re as _re
        m = _re.match(r"^build_(?P<build_id>[A-Za-z0-9]+)_", path)
        preview = _re.fullmatch(r"preview_u(?P<user_id>\d+)_[0-9a-f]{32}\.mp3", path)
        if path.startswith("preview_") and not preview:
            return JSONResponse({"detail": "旧预览文件无归属信息"}, status_code=403)
        if m or preview:
            try:
                from .db.session import get_session_factory
                from .db.models import Build, Project, User
                from .services.ownership import is_admin_user
                from sqlalchemy import select

                async def _check_owner() -> bool:
                    factory = get_session_factory()
                    async with factory() as s:
                        user = (
                            await s.execute(
                                select(User).where(User.username == username)
                            )
                        ).scalar_one_or_none()
                        if not user:
                            return False
                        if is_admin_user(user):
                            return True
                        if preview:
                            return user.id == int(preview.group("user_id"))
                        b = await s.get(Build, m.group("build_id"))
                        if not b:
                            return False
                        p = await s.get(Project, b.project_id)
                        if not p:
                            return False
                        # 自己的；或孤儿池 owner=0（仅 admin；上面已 return True 放过 admin）
                        return p.owner_user_id == user.id

                allowed = await _check_owner()
                if not allowed:
                    return JSONResponse(
                        {"detail": "无权访问该媒体资源"}, status_code=403,
                    )
            except Exception as e:
                # DB 故障保守拒绝，避免越权
                logger.error(f"[media] 归属校验异常: {type(e).__name__}: {e}")
                return JSONResponse(
                    {"detail": "media auth check failed"}, status_code=503,
                )

        return await super().get_response(path, scope)


app.mount("/media", _RangedAuthStaticFiles(directory=str(media_dir)), name="media")

# 前端 out 目录：先尝试相对 repo 根路径
FRONTEND_OUT_CANDIDATES = [
    Path(__file__).resolve().parent.parent.parent / "frontend" / "out",
    Path("./frontend/out").resolve(),
]
frontend_out: Path | None = None
for p in FRONTEND_OUT_CANDIDATES:
    if p.exists() and (p / "index.html").exists():
        frontend_out = p
        break

if frontend_out:
    logger.info(f"挂载前端静态目录: {frontend_out}")
    app.mount("/", StaticFiles(directory=str(frontend_out), html=True), name="frontend")
else:
    logger.warning(
        "前端构建产物未找到 (frontend/out/index.html)。"
        "请先 `cd frontend && npm install && npm run build`，或运行 start.sh。"
    )

    @app.get("/")
    async def root_missing():
        return {
            "message": "前端还未构建，请先运行 start.sh 或构建 frontend",
            "docs": "/docs",
        }
