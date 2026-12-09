"""LibTV CLI 通道（W71）：统一子进程调用、项目→画布映射、水印判定。

关键约束（用户实测/documented）：
- 后端 cwd 是仓库目录，**必须显式 `-p <projectUuid>`**，不能依赖 `.libtv/project.json`；
- 参数一律用列表传给 `asyncio.create_subprocess_exec`，禁止拼 shell 字符串
  （prompt 里有中文、引号、`{{Node}}` 占位符）；
- `--run` 本身同步阻塞到终态，外面不要再包轮询；
- 超时必须杀掉整个进程组，避免 CLI/node 子进程成为孤儿。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import signal
import tempfile
import uuid
from pathlib import Path

from sqlalchemy import select, update

from ...core.config import settings
from ...db.models import DramaProject
from ...db.session import get_session_factory

logger = logging.getLogger(__name__)

DEFAULT_CLI_PATH = "/root/.libtv/libtv"
_UUID_RE = re.compile(r"[0-9a-f]{32}")
_LOCKS: dict[str, asyncio.Lock] = {}
_WATERMARK: str | None = None


class LibTVCliError(RuntimeError):
    """LibTV CLI 失败（已转成中文可执行提示）。"""


def cli_path() -> str:
    return str(getattr(settings, "LIBTV_CLI_PATH", DEFAULT_CLI_PATH) or DEFAULT_CLI_PATH)


def _ensure_cli() -> str:
    path = cli_path()
    if not os.path.isfile(path):
        raise LibTVCliError(
            f"LibTV CLI 不存在：{path}。请检查设置「AI漫剧 → LIBTV_CLI_PATH」，"
            "或在服务器上安装并登录 libtv。"
        )
    return path


def _json_failure(text: str) -> str | None:
    """从逐行 JSON 输出里识别失败终态（返回错误摘要，None=未发现失败）。"""
    for line in reversed((text or "").splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except (ValueError, TypeError):
            continue
        if not isinstance(obj, dict):
            continue
        for key in ("status", "state"):
            if str(obj.get(key) or "").lower() in (
                "failed", "error", "cancelled", "canceled",
            ):
                return str(obj.get("error") or obj.get("message") or f"status={obj.get(key)}")[:500]
        if obj.get("success") is False:
            return str(obj.get("error") or obj.get("message") or "success=false")[:500]
        err = obj.get("error")
        if isinstance(err, dict) and err.get("message"):
            return str(err["message"])[:500]
        if isinstance(err, str) and err.strip():
            return err[:500]
    return None


async def run_libtv(
    args: list[str], *, timeout: float, cwd: str | None = None,
) -> str:
    """执行 libtv 子进程，返回 stdout；非 0/超时/失败终态抛 LibTVCliError。

    - 参数列表直传，不经过 shell；
    - 独立进程组，超时 killpg，确保不留孤儿；
    - cwd 缺省用临时目录（避免误读仓库/任意目录的 `.libtv/project.json`）。
    """
    cli = _ensure_cli()
    own_cwd = cwd is None
    workdir = cwd or tempfile.mkdtemp(prefix="libtv_cwd_")
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            cli, *args,
            cwd=workdir,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        try:
            out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.CancelledError:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            try:
                await asyncio.wait_for(proc.communicate(), timeout=10)
            except (asyncio.TimeoutError, ProcessLookupError):
                pass
            raise
        except asyncio.TimeoutError:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            try:
                await asyncio.wait_for(proc.communicate(), timeout=10)
            except (asyncio.TimeoutError, ProcessLookupError):
                pass
            raise LibTVCliError(
                f"LibTV CLI 超时（>{int(timeout)} 秒），已终止进程：libtv {' '.join(args[:3])}"
            ) from None
    except FileNotFoundError as e:
        raise LibTVCliError(f"无法启动 LibTV CLI（{cli}）：{e}") from e
    finally:
        if own_cwd:
            shutil.rmtree(workdir, ignore_errors=True)

    stdout = (out_b or b"").decode("utf-8", errors="replace")
    stderr = (err_b or b"").decode("utf-8", errors="replace")
    if proc.returncode != 0:
        detail = (stderr or stdout).strip()[-800:]
        raise LibTVCliError(
            f"LibTV CLI 失败（exit={proc.returncode}）：{detail or '无错误输出'}"
        )
    failed = _json_failure(stdout)
    if failed:
        raise LibTVCliError(f"LibTV 生成失败：{failed}")
    return stdout


async def _load_project(drama_id: str) -> tuple[str | None, str]:
    factory = get_session_factory()
    async with factory() as s:
        row = (await s.execute(
            select(DramaProject).where(DramaProject.id == drama_id)
        )).scalars().first()
    if row is None:
        return None, drama_id[:8]
    return (row.libtv_project_uuid or None), (row.title or drama_id[:8])


async def _store_project_uuid(drama_id: str, project_uuid: str) -> str:
    factory = get_session_factory()
    async with factory() as s:
        await s.execute(
            update(DramaProject)
            .where(DramaProject.id == drama_id,
                   DramaProject.libtv_project_uuid.is_(None))
            .values(libtv_project_uuid=project_uuid)
        )
        await s.commit()
        row = (await s.execute(
            select(DramaProject).where(DramaProject.id == drama_id)
        )).scalars().first()
    if row is None:
        raise LibTVCliError(f"LibTV 画布映射失败：项目 {drama_id[:8]} 不存在")
    stored = row.libtv_project_uuid or project_uuid
    if stored != project_uuid:
        logger.warning("[libtv] 并发创建了多个画布，保留已落库的 %s", stored)
    return stored


def _uuid_from_list(raw: str, name: str) -> str | None:
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return None
    items = data.get("projectMetaList") or data.get("items") or []
    for item in items:
        if not isinstance(item, dict):
            continue
        if str(item.get("name") or "") == name and item.get("uuid"):
            return str(item["uuid"])
    for item in items:
        if isinstance(item, dict) and item.get("uuid"):
            return str(item["uuid"])
    return None


async def _create_project(drama_id: str, title: str) -> str:
    name = f"audio-book {(title or drama_id[:8])[:36]} [{drama_id[:8]}]"
    logger.info("[libtv] 首次为项目创建画布：%s", name)
    out = await run_libtv(
        ["project", "create", name, "-w", "0", "-t", "0"], timeout=180,
    )
    match = _UUID_RE.search(out or "")
    if match:
        return match.group(0)
    # create 输出没有 uuid 时按名称回查列表
    listing = await run_libtv(
        ["project", "list", "--name", name, "--page-size", "10", "-w", "0", "-t", "0"],
        timeout=120,
    )
    found = _uuid_from_list(listing, name)
    if not found:
        raise LibTVCliError(f"LibTV 画布创建后无法定位 UUID（画布名：{name}）")
    return found


async def ensure_project_uuid(drama_id: str | None) -> str:
    """drama 项目 → LibTV 画布 UUID（首次创建并回写，幂等）。"""
    if not drama_id:
        raise LibTVCliError(
            "LibTV 图片/视频通道需要 drama 项目上下文（封面等场景请继续使用 magpie 通道）"
        )
    project_uuid, title = await _load_project(drama_id)
    if project_uuid:
        return project_uuid
    lock = _LOCKS.setdefault(drama_id, asyncio.Lock())
    async with lock:
        project_uuid, title = await _load_project(drama_id)
        if project_uuid:
            return project_uuid
        created = await _create_project(drama_id, title)
        return await _store_project_uuid(drama_id, created)


async def probe_login() -> None:
    """视频阶段启动前的联网登录探针（`account info`，约 0.8s）。

    `libtv status` 只读本地 credentials.json，token 失效仍显示 loggedIn=true；
    `account info` 会真正请求服务端，401 时非 0 退出/空输出，能提前止损。
    """
    try:
        out = await run_libtv(["account", "info"], timeout=20)
    except LibTVCliError as e:
        raise LibTVCliError(
            f"LibTV 登录态探针失败（请先在服务器执行 `libtv login` 重新登录）：{e}"
        ) from e
    text = (out or "").strip()
    if not text:
        raise LibTVCliError(
            "LibTV 登录态探针失败：`account info` 无输出（token 可能已失效，请重新登录）"
        )
    try:
        data = json.loads(text)
    except (ValueError, TypeError) as e:
        raise LibTVCliError(f"LibTV 登录态探针返回非 JSON：{text[:200]}") from e
    if not isinstance(data, dict) or not data.get("user") or not data.get("activeAccount"):
        raise LibTVCliError(
            "LibTV 登录态异常：`account info` 未返回用户/账户信息，请重新登录后再跑视频"
        )


async def watermark_flag() -> str:
    """下载必须显式断言水印：会员 false、非会员 true。解析失败时保守用 true。"""
    global _WATERMARK
    if _WATERMARK is not None:
        return _WATERMARK
    try:
        out = await run_libtv(["account", "info"], timeout=60)
        data = json.loads(out)
        member = ((data.get("activeAccount") or {}).get("memberAccount") or {})
        _WATERMARK = "false" if member.get("effective") else "true"
    except Exception as e:  # noqa: BLE001
        logger.warning("[libtv] 会员态解析失败，下载按非会员水印断言: %s: %s",
                       type(e).__name__, e)
        _WATERMARK = "true"
    return _WATERMARK


def pick_downloaded(directory: str | Path, *, kinds: tuple[str, ...]) -> Path:
    """在下载目录里挑最新产物（CLI 按节点名落文件）。"""
    root = Path(directory)
    files = [
        p for p in root.rglob("*")
        if p.is_file() and p.suffix.lower() in kinds
    ]
    if not files:
        raise LibTVCliError(f"LibTV 下载目录没有找到产物（{root}）")
    return max(files, key=lambda p: p.stat().st_mtime)


def new_node_name(prefix: str, drama_id: str, request_key: str) -> str:
    """画布内唯一节点名（带随机后缀，重跑不撞名）。"""
    key = re.sub(r"[^0-9a-zA-Z_]", "", request_key or "")[:16] or uuid.uuid4().hex[:8]
    return f"{prefix}_{(drama_id or '')[:8]}_{key}_{uuid.uuid4().hex[:6]}"
