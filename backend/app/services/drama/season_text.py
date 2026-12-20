"""season_text：全季纯文本编排（契约 `season-text/v1`）。

设计约束（contracts.md §0/§1）：
- 不是九阶段之一，**不进 `pipeline.STAGES`、不走 `run_stage()`**；
  任务身份固定为 `stage="season_text"`，由本模块独立 writer 写游标；
- 通用 `pipeline._progress` 会覆写 `task.stage`，这里**绝不调用**；
- 只跑纯 LLM 文本（大纲/卷纲/集纲/剧本/事实），显式跳过 GVLM 与任何媒体生成/TTS；
- 业务事务提交成功后才推进游标；恢复时以业务库为准，游标落后只补、领先回退。
"""
from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select

from ...core.config import settings
from ...db.models import (
    DramaEpisode,
    DramaGenerationTask,
    DramaProject,
    DramaQueueItem,
    DramaShot,
    DramaUsage,
    DramaVolume,
)
from ...db.session import get_session_factory
from .freeze import ensure_project_writable
from . import facts as facts_mod
from . import names as names_mod
from . import outline as outline_mod
from . import script as script_mod
from . import volumes as volumes_mod
from .util import jdump, jload

logger = logging.getLogger(__name__)

SEASON_TEXT_STAGE = "season_text"
SEASON_TEXT_KIND = "season_text"
SCHEMA_VERSION = "season-text/v1"
PHASES = ("outline", "volume_outline", "episode_outline", "script", "shots")
TEXT_READY_STATUSES = ("scripted", "confirmed")
ACTIVE_STATUSES = ("queued", "running")
#: 测试/演练用故障注入开关（默认关闭）：`fail:<unit_key>` 或 `kill:<unit_key>`
FAULT_ENV = "DRAMA_SEASON_TEXT_FAULT"
REWRITE_REASON = "rewrite_requires_confirmation"
TOKEN_BUDGET_REASON = "text_token_budget"
BUDGET_EXCEEDED_REASON = "budget_exceeded"
MAX_REASON_CHARS = 2000


class SeasonTextPaused(RuntimeError):
    """可恢复暂停（预算/需要人工确认）：任务置 blocked，游标保留。"""


class SeasonTextPartial(SeasonTextPaused):
    """W343：部分集文本失败——其余集已继续完成，任务置 blocked 可续跑。

    与 `SeasonTextFailure` 的区别：整季不再因为**单集**失败而停摆；
    失败集写 `failed_episodes` 游标 + 集 `status=failed/error`，resume 从这些集重试。
    """


class SeasonTextFailure(RuntimeError):
    """文本单元失败：任务置 failed，游标记录 failed，后续依赖单元不再执行。

    只有**非集级**单元（outline / volume_outline / episode_outline）失败才整季抛错；
    集级的 script/shots 失败改走 `SeasonTextPartial`（W343）。
    """


class SeasonTextConfirmRequired(RuntimeError):
    """restart 缺少 confirm_rewrite。"""


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def initial_cursor() -> dict:
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": SEASON_TEXT_KIND,
        "phase": "outline",
        "volume_index": None,
        "episode_id": None,
        "completed_episodes": [],
        "failed": None,
        "updated_at": _now_iso(),
    }


def cursor_of(task: DramaGenerationTask) -> dict | None:
    progress = jload(task.progress_json, {}) if (task.progress_json or "").strip() else {}
    cursor = progress.get(SEASON_TEXT_KIND) if isinstance(progress, dict) else None
    return cursor if isinstance(cursor, dict) else None


def _progress_of(task: DramaGenerationTask) -> dict:
    progress = jload(task.progress_json, {}) if (task.progress_json or "").strip() else {}
    return progress if isinstance(progress, dict) else {}


async def _write_cursor(
    task_id: str, cursor: dict, *, status: str | None = None, error: str | None = None,
) -> None:
    """独立 writer：只改 `progress_json.season_text`，保留其它顶层键。"""
    cursor["updated_at"] = _now_iso()
    factory = get_session_factory()
    async with factory() as s:
        task = await s.get(DramaGenerationTask, task_id)
        if task is None:
            return
        progress = _progress_of(task)
        progress[SEASON_TEXT_KIND] = cursor
        task.progress_json = jdump(progress)
        if status is not None:
            task.status = status
            if status in ("success", "failed", "blocked", "cancelled"):
                task.finished_at = _utcnow()
        if error is not None:
            task.error = error[:MAX_REASON_CHARS]
        task.updated_at = _utcnow()
        await s.commit()


async def _write_meta(task_id: str, **updates) -> dict:
    factory = get_session_factory()
    async with factory() as s:
        task = await s.get(DramaGenerationTask, task_id)
        if task is None:
            return {}
        progress = _progress_of(task)
        meta = progress.get("season_text_meta")
        if not isinstance(meta, dict):
            meta = {}
        meta.update(updates)
        progress["season_text_meta"] = meta
        task.progress_json = jdump(progress)
        task.updated_at = _utcnow()
        await s.commit()
        return meta


async def _read_task(task_id: str) -> DramaGenerationTask | None:
    factory = get_session_factory()
    async with factory() as s:
        return await s.get(DramaGenerationTask, task_id)


async def _latest_usage_id(drama_id: str) -> int:
    factory = get_session_factory()
    async with factory() as s:
        return int(await s.scalar(
            select(func.coalesce(func.max(DramaUsage.id), 0)).where(
                DramaUsage.drama_id == drama_id,
            )
        ) or 0)


async def _budget_used(drama_id: str, usage_start_id: int) -> int:
    """本季文本任务累计 LLM 字符数（token 的保守近似）。"""
    factory = get_session_factory()
    async with factory() as s:
        total = await s.scalar(
            select(func.coalesce(func.sum(DramaUsage.chars), 0)).where(
                DramaUsage.drama_id == drama_id,
                DramaUsage.id > int(usage_start_id),
                DramaUsage.kind == "llm",
            )
        )
    try:
        return int(total or 0)
    except (TypeError, ValueError):
        return 0


def token_budget() -> int:
    try:
        return max(0, int(getattr(settings, "DRAMA_SEASON_TEXT_TOKEN_BUDGET", 0) or 0))
    except (TypeError, ValueError):
        return 0


# ---------------------------------------------------------------------------
# 提交 / 幂等 / 恢复入口
# ---------------------------------------------------------------------------

def _submit_response(
    task: DramaGenerationTask, cursor: dict, *, reused: bool,
) -> dict:
    return {
        "task_id": task.id,
        "drama_id": task.drama_id,
        "kind": SEASON_TEXT_KIND,
        "status": task.status,
        "reused": bool(reused),
        "progress": {SEASON_TEXT_KIND: cursor},
    }


async def submit_season_text(
    drama_id: str, owner_user_id: int | None, *,
    mode: str = "resume", confirm_rewrite: bool = False,
) -> dict:
    """提交/恢复全季文本编排（幂等）。

    - resume：active → 复用；failed/blocked/cancelled → 复位同一行续跑；success → 直接返回；
    - restart：显式 confirm 后重置游标，允许重写已有文本产物。
    """
    if mode not in ("resume", "restart"):
        raise ValueError("mode 只能是 resume / restart")
    if mode == "restart" and not bool(confirm_rewrite):
        raise SeasonTextConfirmRequired("restart 需要显式 confirm_rewrite=true")

    from . import queue as drama_queue  # 延迟导入，避免循环依赖

    factory = get_session_factory()
    reused = False
    async with factory() as s:
        project = await s.get(DramaProject, drama_id)
        if project is None:
            raise LookupError("漫剧项目不存在")
        # W246：冻结项目不允许再投入 LLM 编排（服务层守卫）
        await ensure_project_writable(s, drama_id, "全季文本编排")
        rows = list((await s.execute(
            select(DramaGenerationTask).where(
                DramaGenerationTask.drama_id == drama_id,
                DramaGenerationTask.stage == SEASON_TEXT_STAGE,
            ).order_by(DramaGenerationTask.created_at.desc(),
                       DramaGenerationTask.id.desc())
        )).scalars().all())
        latest = rows[0] if rows else None
        for other in rows[1:]:
            if other.status in ACTIVE_STATUSES:
                other.status = "cancelled"
                other.finished_at = _utcnow()
                other.error = "superseded_by_latest_season_text_task"

        if latest is not None and mode == "resume" and latest.status == "success":
            await s.commit()
            cursor = cursor_of(latest) or initial_cursor()
            return _submit_response(latest, cursor, reused=True)

        if latest is None:
            cursor = initial_cursor()
            usage_start = await _latest_usage_id(drama_id)
            task = DramaGenerationTask(
                id=f"drama_task_{os.urandom(8).hex()}",
                owner_user_id=owner_user_id,
                drama_id=drama_id,
                episode_id=None,
                stage=SEASON_TEXT_STAGE,
                status="queued",
                progress_json=jdump({
                    SEASON_TEXT_KIND: cursor,
                    "season_text_meta": {
                        "mode": "resume",
                        "usage_start_id": usage_start,
                        "created_at": _now_iso(),
                    },
                }),
                created_at=_utcnow(),
                updated_at=_utcnow(),
            )
            s.add(task)
            await s.flush()
            s.add(DramaQueueItem(
                task_id=task.id, drama_id=drama_id, status="queued",
                created_at=_utcnow(),
            ))
            await s.commit()
            task_id = task.id
        else:
            task = latest
            task_id = task.id
            reused = True
            if mode == "restart":
                usage_start = await _latest_usage_id(drama_id)
                cursor = initial_cursor()
                task.progress_json = jdump({
                    SEASON_TEXT_KIND: cursor,
                    "season_text_meta": {
                        "mode": "restart",
                        "usage_start_id": usage_start,
                        "requested_at": _now_iso(),
                        "restart_done": [],
                    },
                })
                task.status = "queued"
                task.error = None
                task.started_at = None
                task.finished_at = None
                task.updated_at = _utcnow()
                action = await drama_queue._ensure_queued_item(s, task, force=True)
            elif task.status in ACTIVE_STATUSES:
                reused = True
                await drama_queue._ensure_queued_item(s, task)
                action = "reused"
            else:
                # failed / blocked / cancelled → 复位同一行，保留游标与首次 failed
                progress = _progress_of(task)
                if not isinstance(progress.get(SEASON_TEXT_KIND), dict):
                    progress[SEASON_TEXT_KIND] = initial_cursor()
                    task.progress_json = jdump(progress)
                task.status = "queued"
                task.error = None
                task.started_at = None
                task.finished_at = None
                task.updated_at = _utcnow()
                action = await drama_queue._ensure_queued_item(s, task, force=True)
            await s.commit()
            logger.info(
                "[drama.season_text] submit reuse task=%s mode=%s status=%s action=%s",
                task_id[:8], mode, task.status, action,
            )

    drama_queue._wake()
    task = await _read_task(task_id)
    assert task is not None
    return _submit_response(task, cursor_of(task) or initial_cursor(), reused=reused)


# ---------------------------------------------------------------------------
# 单元规划（以业务库为准：游标不是完成凭证）
# ---------------------------------------------------------------------------

@dataclass
class Unit:
    phase: str
    volume_index: int | None = None
    episode_id: str | None = None
    episode_idx: int | None = None

    @property
    def key(self) -> str:
        if self.phase == "outline":
            return "outline"
        if self.phase in ("volume_outline", "episode_outline"):
            return f"{self.phase}:{self.volume_index}"
        return f"{self.phase}:{self.episode_idx}"


@dataclass
class SeasonState:
    project: DramaProject
    volumes: dict[int, DramaVolume] = field(default_factory=dict)
    episodes: list[DramaEpisode] = field(default_factory=list)
    shots: dict[str, list[DramaShot]] = field(default_factory=dict)
    asset_ids: set[int] = field(default_factory=set)


async def _load_state(drama_id: str) -> SeasonState | None:
    factory = get_session_factory()
    async with factory() as s:
        project = await s.get(DramaProject, drama_id)
        if project is None:
            return None
        volumes = list((await s.execute(
            select(DramaVolume).where(DramaVolume.drama_id == drama_id)
            .order_by(DramaVolume.seq)
        )).scalars().all())
        episodes = list((await s.execute(
            select(DramaEpisode).where(DramaEpisode.drama_id == drama_id)
            .order_by(DramaEpisode.idx)
        )).scalars().all())
        shots = list((await s.execute(
            select(DramaShot).where(DramaShot.drama_id == drama_id)
            .order_by(DramaShot.idx)
        )).scalars().all())
        from ...db.models import DramaAsset  # 本模块只读资产 id 做引用校验
        asset_ids = {
            int(x) for x in (await s.scalars(
                select(DramaAsset.id).where(DramaAsset.drama_id == drama_id)
            )).all()
        }
    grouped: dict[str, list[DramaShot]] = {}
    for shot in shots:
        grouped.setdefault(str(shot.episode_id), []).append(shot)
    return SeasonState(
        project=project,
        volumes={int(v.seq): v for v in volumes},
        episodes=episodes,
        shots=grouped,
        asset_ids=asset_ids,
    )


def _outline_ok(state: SeasonState) -> bool:
    return bool((state.project.outline_json or "").strip())


def _volume_ok(volume: DramaVolume | None) -> bool:
    return bool(volume is not None and (volume.summary or "").strip())


def _episode_outline_ok(ep: DramaEpisode) -> bool:
    raw = (ep.outline_json or "").strip()
    if not raw or (ep.text_status or "") == "degraded":
        return False
    data = jload(raw, {})
    return isinstance(data, dict) and not bool(data.get("_degraded"))


def _script_ok(ep: DramaEpisode) -> bool:
    return bool(
        (ep.script_json or "").strip()
        and (ep.scenes_json or "").strip()
        and (ep.text_status or "") in TEXT_READY_STATUSES
    )


def _shots_ok(state: SeasonState, ep: DramaEpisode) -> bool:
    rows = state.shots.get(str(ep.id)) or []
    if not rows:
        return False
    idxs = sorted(int(getattr(r, "idx", 0) or 0) for r in rows)
    if idxs != list(range(1, len(rows) + 1)):
        return False
    for row in rows:
        if int(getattr(row, "duration_sec", 0) or 0) <= 0:
            return False
        if not str(getattr(row, "scene_desc", "") or "").strip():
            return False
        try:
            lines = json.loads(getattr(row, "lines_json", "[]") or "[]")
        except (TypeError, ValueError):
            return False
        if not isinstance(lines, list):
            return False
        for line in lines:
            if not isinstance(line, dict):
                return False
            try:
                int(line.get("speaker_asset_id") or 0)
            except (TypeError, ValueError):
                return False
        try:
            aids = json.loads(getattr(row, "asset_ids_json", "[]") or "[]")
        except (TypeError, ValueError):
            return False
        if not isinstance(aids, list):
            return False
        if any(int(a) not in state.asset_ids for a in aids):
            return False
        scene_id = getattr(row, "scene_asset_id", None)
        if scene_id is not None and int(scene_id) not in state.asset_ids:
            return False
    return True


def _volume_episodes(state: SeasonState) -> dict[int, list[DramaEpisode]]:
    from . import volume_seq_for
    groups: dict[int, list[DramaEpisode]] = {}
    for ep in state.episodes:
        groups.setdefault(volume_seq_for(int(ep.idx)), []).append(ep)
    return groups


def _completed_ids(state: SeasonState) -> set[str]:
    return {
        str(ep.id) for ep in state.episodes
        if _script_ok(ep) and _shots_ok(state, ep)
    }


def plan_units(
    state: SeasonState, *, restart: bool = False,
    restart_done: set[str] | None = None,
    skip_episode_ids: set[str] | None = None,
) -> list[Unit]:
    """按依赖顺序列出待执行单元；restart 模式强制重跑；skip 跳过本轮已失败的集。"""
    # W347：restart 必须是显式布尔——此前用 `bool(restart_done)` 判断，
    # 而 restart 首轮 restart_done 为空集合（falsy），已完成单元全按 done_in_db
    # 跳过，全季已完成时会排出 0 个单元并直接 success（静默 no-op）。
    # `restart_done` 现在只负责「本轮已重跑过的单元不重复跑」。
    restart_done = restart_done or set()
    skip_episodes = {str(x) for x in (skip_episode_ids or set())}

    def _needed(unit: Unit, done_in_db: bool) -> bool:
        if unit.key in restart_done:
            return False
        return restart or (not done_in_db)

    units: list[Unit] = []
    if _needed(Unit("outline"), _outline_ok(state)):
        units.append(Unit("outline"))
    groups = _volume_episodes(state)
    for seq in sorted(groups):
        vol = state.volumes.get(seq)
        vol_eps = groups[seq]
        if _needed(Unit("volume_outline", volume_index=seq), _volume_ok(vol)):
            units.append(Unit("volume_outline", volume_index=seq))
        if _needed(
            Unit("episode_outline", volume_index=seq),
            all(_episode_outline_ok(ep) for ep in vol_eps),
        ):
            units.append(Unit("episode_outline", volume_index=seq))
        for ep in vol_eps:
            if str(ep.id) in skip_episodes:
                # W343：本轮已判失败的集不再重试（避免同一 runner 内死循环）；
                # resume 会开新一轮 runner，skip 集自然清空、失败集重新排队。
                continue
            complete = _script_ok(ep) and _shots_ok(state, ep)
            if complete and not restart:
                continue
            if _needed(
                Unit("script", episode_id=str(ep.id), episode_idx=int(ep.idx)),
                _script_ok(ep),
            ):
                units.append(Unit(
                    "script", volume_index=seq,
                    episode_id=str(ep.id), episode_idx=int(ep.idx),
                ))
            if _needed(
                Unit("shots", episode_id=str(ep.id), episode_idx=int(ep.idx)),
                _shots_ok(state, ep),
            ):
                units.append(Unit(
                    "shots", volume_index=seq,
                    episode_id=str(ep.id), episode_idx=int(ep.idx),
                ))
    return units


def _needs_rewrite_confirmation(state: SeasonState, unit: Unit) -> bool:
    """resume 会覆盖已有文本/媒体产物时，停在 rewrite_requires_confirmation。"""
    if unit.phase == "script" and unit.episode_id:
        for row in state.shots.get(unit.episode_id) or []:
            if (
                (getattr(row, "image_status", "") or "") == "ready"
                or (getattr(row, "audio_status", "") or "") in ("ready", "skipped")
                or (getattr(row, "video_status", "") or "") in (
                    "ready", "dialogue_warn", "dialogue_failed", "skipped",
                )
            ):
                return True
        return False
    if unit.phase in ("volume_outline", "episode_outline") and unit.volume_index:
        groups = _volume_episodes(state)
        for ep in groups.get(int(unit.volume_index), []):
            if (ep.script_json or "").strip():
                return True
            for row in state.shots.get(str(ep.id)) or []:
                if (getattr(row, "image_status", "") or "") == "ready":
                    return True
    return False


# ---------------------------------------------------------------------------
# 单元执行
# ---------------------------------------------------------------------------

async def _run_unit(
    unit: Unit, state: SeasonState, llm, owner_user_id: int | None,
) -> dict:
    if unit.phase == "outline":
        # W399：outline 入口幂等自愈起名（旧游标停在 outline 也照样补）
        name_ctx = await names_mod.ensure_names_for_project(state.project.id)
        result = await outline_mod.generate_outline(
            llm, state.project, name_ctx=name_ctx,
        )
        return await outline_mod.persist_outline(
            state.project.id, owner_user_id, state.project, result,
        )

    if unit.phase == "volume_outline":
        seq = int(unit.volume_index or 1)
        volumes = [state.volumes[k] for k in sorted(state.volumes)]
        name_ctx = await names_mod.load_name_context_for_project(state.project.id)
        result = await volumes_mod.generate_volume_plan(
            llm, state.project, seq, volumes, name_ctx=name_ctx,
        )
        prompt_chars = len(volumes_mod._outline_block(state.project, name_ctx)) + 800
        return await volumes_mod.persist_volume_plan(
            state.project.id, result, prompt_chars=prompt_chars,
        )

    groups = _volume_episodes(state)
    if unit.phase == "episode_outline":
        seq = int(unit.volume_index or 1)
        volume = state.volumes.get(seq)
        if volume is None:
            raise RuntimeError(f"第 {seq} 卷不存在")
        vol_eps = groups.get(seq) or []
        name_ctx = await names_mod.load_name_context_for_project(state.project.id)
        batch = await volumes_mod.generate_episode_outlines(
            llm, state.project, volume, vol_eps, name_ctx=name_ctx,
        )
        res = await volumes_mod.persist_episode_outlines(
            state.project.id, volume, vol_eps, batch,
            prompt_chars=2000 + len(volume.summary or ""),
        )
        if int(res.get("degraded") or 0) > 0:
            # 契约 §2.1：集纲 degraded 不算完成，season_text 必须停，不得继续
            raise SeasonTextFailure(
                f"episode_outline_degraded:vol={seq}:degraded={res.get('degraded')}"
            )
        return res

    ep = next(
        (x for x in state.episodes if str(x.id) == str(unit.episode_id)), None,
    )
    if ep is None:
        raise SeasonTextFailure(f"episode_missing:{unit.episode_id}")

    if unit.phase == "script":
        ctx = await script_mod.load_project_context(state.project.id)
        ep_ctx = await script_mod.load_episode_context(state.project.id, str(ep.id))
        hook = await script_mod.previous_hook(state.project.id, int(ep.idx))
        name_ctx = await names_mod.load_name_context_for_project(state.project.id)
        result = await script_mod.generate_script(
            llm, state.project, int(ep.idx), ep.prev_summary or "",
            outline=ctx["outline"], characters=ctx["characters"],
            scenes=ctx["scenes"], props=ctx["props"], prev_hook=hook,
            context=ep_ctx, episode_id=str(ep.id),
            owner_user_id=owner_user_id,
            # W346：批量路径也要触发镜头语言增强（仅 LibTV 通道可用时真正调用；
            # 失败会写集降级标记，不阻断剧本）。此前 allow_director=False 是
            # 「导演增强 0 次」的直接原因。
            allow_director=True,
            name_ctx=name_ctx,
        )
        await script_mod.persist_script(
            state.project.id, owner_user_id, str(ep.id), result,
        )
        fact_res = await facts_mod.update_episode_facts(
            llm, state.project.id, str(ep.id), int(ep.idx), result,
            owner_user_id=owner_user_id,
        )
        if fact_res.get("error"):
            await _mark_continuity_unknown(str(ep.id), str(fact_res.get("error")))
        return fact_res

    if unit.phase == "shots":
        if not _shots_ok(state, ep):
            raise SeasonTextFailure(f"episode_shots_invalid:idx={int(ep.idx)}")
        return {"ok": True}

    raise SeasonTextFailure(f"unknown_phase:{unit.phase}")


async def _mark_episode_failed(episode_id: str, reason: str) -> None:
    """W343：把失败集标成 `status=failed` + `error`（列表/详情可见；resume 成功后覆盖）。"""
    factory = get_session_factory()
    async with factory() as s:
        ep = await s.get(DramaEpisode, episode_id)
        if ep is None:
            return
        ep.status = "failed"
        ep.error = str(reason or "")[:MAX_REASON_CHARS]
        ep.updated_at = _utcnow()
        await s.commit()


def _partial_summary(failed_episodes: list[dict]) -> str:
    parts = []
    for item in failed_episodes:
        idx = item.get("episode_idx")
        reason = str(item.get("reason") or "")
        parts.append(f"第{idx}集：{reason[:120]}")
    head = f"{len(failed_episodes)} 集文本生成失败（其余已完成，可从失败集续跑）："
    return head + "；".join(parts)


async def _mark_continuity_unknown(episode_id: str, error: str) -> None:
    """事实抽取失败：按契约标 continuity_unknown，不阻塞剧本单元。"""
    factory = get_session_factory()
    async with factory() as s:
        ep = await s.get(DramaEpisode, episode_id)
        if ep is None:
            return
        data = jload(ep.continuity_state_json, {}) or {}
        if not isinstance(data, dict):
            data = {}
        data["_continuity_unknown"] = True
        data["_continuity_error"] = str(error)[:200]
        ep.continuity_state_json = jdump(data)
        await s.commit()
    logger.warning("[drama.season_text] 事实抽取失败，标 continuity_unknown ep=%s: %s",
                   episode_id[:8], error)


async def _refresh_for_unit(drama_id: str, state: SeasonState, unit: Unit) -> None:
    factory = get_session_factory()
    async with factory() as s:
        if unit.phase == "outline":
            state.project = await s.get(DramaProject, drama_id) or state.project
            return
        if unit.phase == "volume_outline":
            seq = int(unit.volume_index or 1)
            row = (await s.execute(
                select(DramaVolume).where(
                    DramaVolume.drama_id == drama_id, DramaVolume.seq == seq,
                )
            )).scalar_one_or_none()
            if row is not None:
                state.volumes[seq] = row
            return
        if unit.phase == "episode_outline":
            seq = int(unit.volume_index or 1)
            groups = _volume_episodes(state)
            ids = [str(ep.id) for ep in groups.get(seq, [])]
            if ids:
                rows = list((await s.execute(
                    select(DramaEpisode).where(DramaEpisode.id.in_(ids))
                )).scalars().all())
                by_id = {str(r.id): r for r in rows}
                state.episodes = [by_id.get(str(e.id), e) for e in state.episodes]
            return
        if unit.episode_id:
            ep = await s.get(DramaEpisode, unit.episode_id)
            if ep is not None:
                state.episodes = [
                    ep if str(e.id) == str(ep.id) else e for e in state.episodes
                ]
            rows = list((await s.execute(
                select(DramaShot).where(DramaShot.episode_id == unit.episode_id)
                .order_by(DramaShot.idx)
            )).scalars().all())
            state.shots[str(unit.episode_id)] = rows


def _unit_done_after(state: SeasonState, unit: Unit) -> bool:
    if unit.phase == "outline":
        return _outline_ok(state)
    if unit.phase == "volume_outline":
        return _volume_ok(state.volumes.get(int(unit.volume_index or 1)))
    if unit.phase == "episode_outline":
        groups = _volume_episodes(state)
        eps = groups.get(int(unit.volume_index or 1)) or []
        return bool(eps) and all(_episode_outline_ok(ep) for ep in eps)
    ep = next(
        (x for x in state.episodes if str(x.id) == str(unit.episode_id)), None,
    )
    if ep is None:
        return False
    if unit.phase == "script":
        return _script_ok(ep)
    if unit.phase == "shots":
        return _shots_ok(state, ep)
    return False


def _fault_action(unit: Unit) -> str | None:
    spec = (os.getenv(FAULT_ENV) or "").strip()
    if not spec or ":" not in spec:
        return None
    mode, _, key = spec.partition(":")
    if mode not in ("fail", "kill"):
        return None
    return mode if key.strip() == unit.key else None


# ---------------------------------------------------------------------------
# Runner（由 queue 以 stage=season_text 独立分发）
# ---------------------------------------------------------------------------

async def run_season_text(
    task_id: str, drama_id: str, owner_user_id: int | None,
) -> None:
    from ...ai.factory import get_llm

    task = await _read_task(task_id)
    if task is None:
        raise SeasonTextFailure("task_missing")
    progress = _progress_of(task)
    cursor = cursor_of(task) or initial_cursor()
    meta = progress.get("season_text_meta")
    if not isinstance(meta, dict):
        meta = {}
    if "usage_start_id" not in meta:
        meta = await _write_meta(task_id, usage_start_id=await _latest_usage_id(drama_id))
    restart_done: list[str] = list(meta.get("restart_done") or [])
    # W343：本轮已失败的集（仅内存，resume 新 runner 自动清空 → 失败集重新尝试）
    skip_episode_ids: set[str] = set()
    failed_episodes: list[dict] = []
    last_failed: dict | None = None
    started_at = time.monotonic()

    async def handle_episode_failure(unit: Unit, reason: str) -> bool:
        """W343：集级（script/shots）失败 → 记账 + 标集失败 + 跳过，返回 True 继续下一单元。"""
        nonlocal last_failed
        if unit.phase not in ("script", "shots") or not unit.episode_id:
            return False
        failed_episodes.append({
            "episode_id": str(unit.episode_id),
            "episode_idx": unit.episode_idx,
            "phase": unit.phase,
            "reason": reason[:MAX_REASON_CHARS],
        })
        skip_episode_ids.add(str(unit.episode_id))
        await _mark_episode_failed(str(unit.episode_id), reason)
        last_failed = _failed(cursor, unit.episode_id, unit.phase, reason)
        cursor["failed"] = last_failed
        await _write_cursor(task_id, cursor)
        logger.warning(
            "[drama.season_text] episode failed, continue task=%s idx=%s: %s",
            task_id[:8], unit.episode_idx, reason[:160],
        )
        return True

    while True:
        state = await _load_state(drama_id)
        if state is None:
            cursor["failed"] = _failed(cursor, None, "outline", "project_missing")
            await _write_cursor(task_id, cursor)
            raise SeasonTextFailure("project_missing")

        restart_mode = str(meta.get("mode") or "") == "restart"
        units = plan_units(
            state, restart=restart_mode,
            restart_done=set(restart_done) if restart_mode else None,
            skip_episode_ids=skip_episode_ids,
        )
        if not units:
            completed = sorted(
                (str(ep.id) for ep in state.episodes if str(ep.id) in _completed_ids(state)),
                key=lambda x: next(
                    (int(e.idx) for e in state.episodes if str(e.id) == x), 0,
                ),
            )
            cursor = {
                "schema_version": SCHEMA_VERSION,
                "kind": SEASON_TEXT_KIND,
                "phase": "shots",
                "volume_index": None,
                "episode_id": None,
                "completed_episodes": completed,
                "failed": last_failed,
                "updated_at": _now_iso(),
            }
            if failed_episodes:
                cursor["failed_episodes"] = list(failed_episodes)
            await _write_cursor(task_id, cursor)
            if failed_episodes:
                summary = _partial_summary(failed_episodes)
                logger.warning(
                    "[drama.season_text] partial task=%s drama=%s failed=%d completed=%d",
                    task_id[:8], drama_id[:8], len(failed_episodes), len(completed),
                )
                raise SeasonTextPartial(summary)
            await _write_cursor(task_id, cursor, status="success")
            logger.info(
                "[drama.season_text] done task=%s drama=%s episodes=%d elapsed=%.1fs",
                task_id[:8], drama_id[:8], len(completed), time.monotonic() - started_at,
            )
            return

        unit = units[0]
        if not restart_mode and _needs_rewrite_confirmation(state, unit):
            cursor = _with_current(cursor, unit)
            cursor["failed"] = _failed(
                cursor, unit.episode_id, unit.phase, REWRITE_REASON,
            )
            await _write_cursor(task_id, cursor)
            raise SeasonTextPaused(REWRITE_REASON)

        cursor = _with_current(cursor, unit)
        await _write_cursor(task_id, cursor)

        budget = token_budget()
        if budget > 0:
            used = await _budget_used(drama_id, int(meta.get("usage_start_id") or 0))
            if used >= budget:
                cursor["failed"] = _failed(
                    cursor, unit.episode_id, unit.phase, TOKEN_BUDGET_REASON,
                )
                await _write_cursor(task_id, cursor, error=TOKEN_BUDGET_REASON)
                raise SeasonTextPaused(TOKEN_BUDGET_REASON)

        try:
            await _run_unit(unit, state, get_llm(), owner_user_id)
        except SeasonTextFailure as e:
            reason = str(e)
            if await handle_episode_failure(unit, reason):
                continue
            cursor["failed"] = _failed(
                cursor, unit.episode_id, unit.phase, reason,
            )
            await _write_cursor(task_id, cursor)
            raise
        except Exception as e:  # noqa: BLE001
            from .usage import DramaBudgetExceeded
            reason = (
                BUDGET_EXCEEDED_REASON if isinstance(e, DramaBudgetExceeded)
                else f"{type(e).__name__}: {e}"
            )
            if not isinstance(e, DramaBudgetExceeded) and await handle_episode_failure(
                unit, reason,
            ):
                continue
            cursor["failed"] = _failed(
                cursor, unit.episode_id, unit.phase, reason,
            )
            await _write_cursor(task_id, cursor)
            if isinstance(e, DramaBudgetExceeded):
                raise SeasonTextPaused(reason) from e
            raise SeasonTextFailure(reason) from e

        # 业务事务已提交；故障注入点（模拟 kill -9 后“业务已提交、游标未推进”）
        fault = _fault_action(unit)
        if fault == "kill":
            logger.warning("[drama.season_text] 故障注入 kill unit=%s", unit.key)
            os._exit(137)
        if fault == "fail":
            raise SeasonTextFailure(f"injected_fault:{unit.key}")

        await _refresh_for_unit(drama_id, state, unit)
        if not _unit_done_after(state, unit):
            cursor["failed"] = _failed(
                cursor, unit.episode_id, unit.phase, "unit_not_committed",
            )
            await _write_cursor(task_id, cursor)
            raise SeasonTextFailure(f"unit_not_committed:{unit.key}")

        if restart_mode:
            restart_done.append(unit.key)
            await _write_meta(task_id, restart_done=restart_done)

        completed_ids = _completed_ids(state)
        completed = sorted(
            (str(ep.id) for ep in state.episodes if str(ep.id) in completed_ids),
            key=lambda x: next(
                (int(e.idx) for e in state.episodes if str(e.id) == x), 0,
            ),
        )
        cursor = {
            "schema_version": SCHEMA_VERSION,
            "kind": SEASON_TEXT_KIND,
            "phase": unit.phase,
            "volume_index": unit.volume_index,
            "episode_id": unit.episode_id,
            "completed_episodes": completed,
            "failed": None,
            "updated_at": _now_iso(),
        }
        await _write_cursor(task_id, cursor)


def _with_current(cursor: dict, unit: Unit) -> dict:
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": SEASON_TEXT_KIND,
        "phase": unit.phase,
        "volume_index": unit.volume_index,
        "episode_id": unit.episode_id,
        "completed_episodes": list(cursor.get("completed_episodes") or []),
        "failed": cursor.get("failed"),
        "updated_at": _now_iso(),
    }


def _failed(cursor: dict, episode_id: str | None, phase: str, reason: str) -> dict:
    previous = cursor.get("failed")
    since = _now_iso()
    if isinstance(previous, dict):
        same_point = (
            previous.get("episode_id") == episode_id
            and previous.get("phase") == phase
        )
        if same_point and previous.get("since"):
            since = str(previous.get("since"))
    return {
        "episode_id": episode_id,
        "phase": phase,
        "reason": str(reason)[:MAX_REASON_CHARS],
        "since": since,
    }
