"""漫剧草稿项目的公共服务（供灵感一键创建 + /api/drama/projects 复用）。"""
from __future__ import annotations

import json
import logging
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ...db.models import DramaEpisode, DramaProject, DramaVolume

logger = logging.getLogger(__name__)

# 千集结构（W66 阶段 1）
TEXT_STATUSES = ("draft", "queued", "outline_ready", "scripted", "confirmed", "degraded")
VOLUME_STATUSES = ("draft", "generating", "ready", "failed")
# 「文本已就绪」用于卷完成率/滚动触发（集纲就绪不算文本完成）
TEXT_READY = frozenset({"scripted", "confirmed"})
# 「媒体已推进」用于卷媒体进度（assets_ready 及以后）
MEDIA_READY = frozenset({"assets_ready", "shots_ready", "voiced", "video_ready", "composed", "exported"})


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def volume_seq_for(idx: int, size: int | None = None) -> int:
    """集号 → 卷号（从 1 开始，按 DRAMA_VOLUME_SIZE 分卷）。"""
    from ...core.config import settings as _settings
    n = max(1, int(size if size is not None else (_settings.DRAMA_VOLUME_SIZE or 20)))
    return (max(1, int(idx)) - 1) // n + 1


def episode_media_status(ep) -> str:
    """集媒体阶段的外部语义（draft 之前的文本阶段统一记为 draft）。"""
    st = str(getattr(ep, "status", "") or "draft")
    if st in TEXT_READY or st in ("draft", ""):
        return "draft"
    if st in MEDIA_READY:
        return st
    return "draft"


def episode_brief(ep, ctx: "EpisodeBriefContext | None" = None) -> dict:
    """项目详情/分页列表用的瘦身集视图（不含 script_json/scenes_json/prev_summary）。

    契约 §4：保留原有六字段，**只做加法**补 `text_state / media_state / current_stage /
    stalled_at_episode / failure / cursor / comparable_ratio` 与集序号。
    `ctx` 缺失（老调用点/单测）时这七个字段一律按「取不到」返回 null，绝不猜测。
    """
    brief = {
        "id": ep.id, "idx": ep.idx, "title": ep.title,
        # 集序号（第 N 集）：前端不必从主键/数组位置猜
        "episode_number": int(getattr(ep, "idx", 0) or 0),
        "status": ep.status,
        "text_status": getattr(ep, "text_status", "draft") or "draft",
        "media_status": episode_media_status(ep),
        "text_state": _text_state(ep, ctx),
        "media_state": _media_state(ep, ctx),
        "current_stage": _current_stage(ep, ctx),
        "stalled_at_episode": _stalled_at_episode(ctx),
        "failure": _failure_view(ep, ctx),
        # W355：集级事实来源（详情接口一直返回它）；总览优先用它，避免旧季游标覆盖新事实
        "error": getattr(ep, "error", None),
        "cursor": _cursor_view(ctx),
        "comparable_ratio": _comparable_ratio(ep, ctx),
        # W304：三态完备性（incomplete/blocked/unknown/pass）+ 缺件清单；页面红条与列表标记用
        "qa_state": _qa_state(ep, ctx),
        # W346：降级可见（镜头语言未生效等）；无标记返回 None，页面不显示
        "degraded": _degraded_view(ep),
    }
    return brief


def _degraded_view(ep) -> dict | None:
    """W346：集风险字段里的降级标记（`risk_warn_json.degraded`），无则 None。"""
    try:
        data = json.loads(getattr(ep, "risk_warn_json", None) or "{}")
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    degraded = data.get("degraded")
    return degraded if isinstance(degraded, dict) and degraded else None


# ---------------------------------------------------------------------------
# episode_brief 扩展（契约 §4，W175）
# ---------------------------------------------------------------------------
SEASON_TEXT_STAGE = "season_text"
SEASON_PHASES = ("outline", "volume_outline", "episode_outline", "script", "shots")
# 参与 current_stage 的媒体阶段（compose 也在内：合成中也要能看出在干什么）
_MEDIA_STAGES = ("assets", "shots", "tts", "video", "compose")


@dataclass(slots=True)
class EpisodeBriefContext:
    """episode_brief 的派生数据（一次请求按项目聚合，避免逐集查库）。

    - `season_*`：最新一条非 cancelled 的 season_text 任务与其独立游标；
    - `media_stage`：`{episode_id: stage}`，queued/running 的媒体任务；
    - `qa_report`：`{episode_id: 当前 compose_key 对应的 qa_report}`；
    - `volume_seq`：`{volume_id: seq}`，只用于判断卷级游标覆盖哪一集。
    """
    season_task_id: str | None = None
    season_status: str | None = None
    season_cursor: dict | None = None
    media_stage: dict[str, str] = field(default_factory=dict)
    qa_report: dict[str, dict] = field(default_factory=dict)
    volume_seq: dict[str, int] = field(default_factory=dict)
    project_status: str | None = None
    #: W304：`{episode_id: 实际落库分镜行数}`，用于分镜解析对账（只读生成时快照）
    shot_count: dict[str, int] = field(default_factory=dict)
    #: W315：`{episode_id: [defect...]}`，单镜质检坏标记（列表/详情三态用）
    shot_defects: dict[str, list] = field(default_factory=dict)


def _volume_index_of(ep, ctx: EpisodeBriefContext | None) -> int | None:
    if ctx is not None:
        vol_id = getattr(ep, "volume_id", None)
        if vol_id and vol_id in ctx.volume_seq:
            return int(ctx.volume_seq[vol_id])
    try:
        return volume_seq_for(int(getattr(ep, "idx", 0) or 1))
    except Exception:  # noqa: BLE001
        return None


def _cursor_covers_episode(ep, ctx: EpisodeBriefContext | None) -> bool:
    """游标当前单元是否作用于本集（不是从 task.stage 猜，看游标自己的字段）。"""
    cursor = ctx.season_cursor if ctx is not None else None
    if not isinstance(cursor, dict):
        return False
    phase = str(cursor.get("phase") or "")
    if phase in ("script", "shots"):
        return str(cursor.get("episode_id") or "") == ep.id
    if phase in ("volume_outline", "episode_outline"):
        vol = cursor.get("volume_index")
        return vol is not None and _volume_index_of(ep, ctx) == int(vol)
    return False


def _text_state(ep, ctx: EpisodeBriefContext | None) -> str:
    """契约 §4 `text_state`：由 text_status + season 游标投影；degraded 不得映射 ready。"""
    # W355：集级失败优先——text_status 可能还停在旧值（如 scripted），但集已 failed，
    # 页面不能同时显示「已就绪」和「已失败」。
    if str(getattr(ep, "status", "") or "") == "failed":
        return "failed"
    ts = str(getattr(ep, "text_status", "draft") or "draft")
    if ts == "degraded":
        return "degraded"
    if ts in TEXT_READY:
        return "ready"
    if ctx is None or ctx.season_status is None:
        return "not_started"
    status = ctx.season_status
    failed = (ctx.season_cursor or {}).get("failed") or {}
    if failed and str(failed.get("episode_id") or "") == ep.id:
        return "failed"
    # 预算/需人工确认 → 任务 blocked，页面投影为 paused（契约 §1.4）
    if status == "blocked":
        return "paused"
    if status == "failed":
        # 上游（全局/卷）失败：本集没有失败，只是被停
        return "paused"
    if status == "cancelled":
        return "not_started"
    if status in ("queued", "running"):
        # 只有「任务还在排/在跑」才可能是 queued；success 里的 draft 集是没被纳入（not_started）
        if status == "running" and _cursor_covers_episode(ep, ctx):
            return "running"
        return "queued"
    return "not_started"


_MEDIA_TASK_STATE = {
    "assets": "assets_running",
    "shots": "shots_running",
    "video": "video_running",
    "tts": "partial",
}


def _qa_state(ep, ctx: EpisodeBriefContext | None) -> dict:
    """W304：本集三态完备性（`incomplete|blocked|unknown|pass`）+ 缺件清单。

    - 报告存在 → 取报告 `overall.status`；旧报告（无 status）由 `overall_status` 映射；
    - 实时分镜解析对账（只看生成时快照 + 当前分镜行数）：发现问题 → `incomplete`
      （缺件优先于 blocked）；不缺时保留报告状态；
    - 没有报告 → `unknown`（不得当 pass）。
    """
    from . import completeness, qa_gates

    qa = ctx.qa_report.get(ep.id) if ctx is not None else None
    report_status: str | None = None
    report_missing: list = []
    report_id = None
    if isinstance(qa, dict):
        report_status = qa_gates.overall_status(qa.get("overall"))
        overall = qa.get("overall") if isinstance(qa.get("overall"), dict) else {}
        items = overall.get("missing_items")
        if isinstance(items, list):
            report_missing = [x for x in items if isinstance(x, dict)]
        report_id = qa.get("report_id")
    shot_count = None
    defects: list = []
    if ctx is not None:
        shot_count = int(ctx.shot_count.get(ep.id, 0) or 0)
        defects = list(ctx.shot_defects.get(ep.id) or [])
        # W304：未进入生产的纯壳集不标 incomplete（页面显示未开始），避免项目列表全红
        if not completeness.episode_started(
            scenes_json=getattr(ep, "scenes_json", None), shot_count=shot_count,
            compose_key=getattr(ep, "compose_key", None),
            status=getattr(ep, "status", None),
        ):
            return {"status": "unknown", "started": False, "missing_items": [],
                    "defects": [], "report_id": None,
                    "has_report": report_status is not None}
    # 合并：实时对账项按 kind 覆盖报告里的同类项（分镜被删/改后不应继续报旧值）
    merged: dict[str, dict] = {str(x.get("kind")): x for x in report_missing}
    if shot_count is not None:
        live = completeness.parse_missing_item(
            getattr(ep, "scenes_json", None), shot_count,
        )
        if live is not None:
            merged[str(live.get("kind"))] = live
    missing = list(merged.values())
    # 产品口径「先坏后缺」：报告 blocked 或单镜判坏优先于缺件
    if defects:
        status = "blocked"
    elif report_status == "blocked":
        status = "blocked"
    elif report_status == "incomplete" or missing:
        status = "incomplete"
    elif report_status in ("pass", "unknown"):
        status = report_status
    else:
        status = "unknown"
    return {
        "status": status,
        "started": True,
        "missing_items": missing,
        "defects": defects,
        "report_id": report_id,
        "has_report": report_status is not None,
    }


def _media_state(ep, ctx: EpisodeBriefContext | None) -> str:
    """契约 §4 `media_state`；未知不是 ready。

    映射（本次实现口径，全部来自既有字段，不新增查询）：
    - 当前报告 overall.blocking / 项目预算 blocked → blocked；
    - status exported/composed → composed；video_ready → ready；
    - assets_ready/shots_ready/voiced → partial（有产物但未成片）；
    - status failed 或 video_status failed/dialogue_failed → failed；
    - 有 queued/running 媒体任务 → assets_running/shots_running/video_running（tts → partial）；
    - 其余（文本阶段/草稿）→ not_started。
    """
    qa = ctx.qa_report.get(ep.id) if ctx is not None else None
    # W304：三态投影。缺件（incomplete）优先于 blocked；旧报告走 overall_status 兼容。
    qa_status = _qa_state(ep, ctx).get("status") if ctx is not None else None
    if qa_status == "blocked":
        return "blocked"
    if qa_status == "incomplete":
        return "incomplete"
    if qa_status == "blocked":
        return "blocked"
    if ctx is not None and ctx.project_status == "blocked":
        return "blocked"
    st = str(getattr(ep, "status", "draft") or "draft")
    vst = str(getattr(ep, "video_status", "") or "")
    if st in ("composed", "exported"):
        return "composed"
    if st == "failed" or vst in ("failed", "dialogue_failed"):
        return "failed"
    stage = (ctx.media_stage.get(ep.id) if ctx is not None else None) or ""
    if st == "video_ready":
        return "ready"
    if st in ("assets_ready", "shots_ready", "voiced"):
        return "partial"
    if stage in _MEDIA_TASK_STATE:
        return _MEDIA_TASK_STATE[stage]
    return "not_started"


def _current_stage(ep, ctx: EpisodeBriefContext | None) -> str | None:
    """契约 §4 `current_stage`：当前执行单元，无活动为 null（不从 season_text 猜 script）。"""
    if ctx is not None and ctx.season_status in ("queued", "running", "blocked"):
        if _cursor_covers_episode(ep, ctx):
            phase = str((ctx.season_cursor or {}).get("phase") or "")
            if phase in SEASON_PHASES:
                return phase
    if ctx is not None:
        stage = ctx.media_stage.get(ep.id)
        if stage in _MEDIA_STAGES:
            return stage
    return None


def _stalled_at_episode(ctx: EpisodeBriefContext | None) -> str | None:
    """契约 §4：全局/卷级停点为 null，单集失败为游标 `failed.episode_id`。"""
    failed = (ctx.season_cursor or {}).get("failed") if ctx is not None else None
    if isinstance(failed, dict):
        return str(failed.get("episode_id") or "") or None
    return None


def _failure_view(ep, ctx: EpisodeBriefContext | None) -> dict | None:
    """失败原因：集级 `episode.error` 优先于季级游标（W355）。

    集级是事实来源（单集重跑失败会刷新 `episode.error`），季游标只是整季批次记录；
    旧游标绝不能覆盖新事实，否则总览与详情会各说各的（第 23 集实测 122 秒 vs 110 秒）。

    W364：**非 failed 集不再无条件回传季级 failure**。季级游标只用于「整季任务当前
    blocked 且游标点的这一集确实还没出文本」——否则一整批旧记录会挂到 30 集上：
    面板显示「已就绪/0 失败」却又说「失败 1 集：第 23 集（110 秒，±10%）」，而详情页
    根本没有这条失败。判定用集自己的 `status/error/text_status`，不靠批次记录。
    """
    ep_error = str(getattr(ep, "error", "") or "").strip()
    ep_failed = str(getattr(ep, "status", "") or "") == "failed"
    if ep_failed and ep_error:
        cursor_failed = (ctx.season_cursor or {}).get("failed") if ctx is not None else None
        phase = None
        if isinstance(cursor_failed, dict) and str(cursor_failed.get("episode_id") or "") == ep.id:
            phase = cursor_failed.get("phase")
        since = None
        updated = getattr(ep, "updated_at", None)
        if updated is not None:
            try:
                since = updated.strftime("%Y-%m-%dT%H:%M:%SZ")
            except Exception:  # noqa: BLE001 - 时间格式失败不影响失败视图
                since = None
        return {"phase": phase, "reason": ep_error, "since": since}
    failed = (ctx.season_cursor or {}).get("failed") if ctx is not None else None
    if not isinstance(failed, dict):
        return None
    # W364：只有「季任务正 blocked + 游标点的正是这一集 + 这一集还没出文本」才回传季级原因。
    if str(getattr(ctx, "season_status", "") or "") != "blocked":
        return None
    if str(failed.get("episode_id") or "") != str(getattr(ep, "id", "") or ""):
        return None
    if _episode_text_done(ep):
        return None
    return {
        "phase": failed.get("phase"),
        "reason": failed.get("reason"),
        "since": failed.get("since"),
    }


def _episode_text_done(ep) -> bool:
    """本集文本是否已完成（`text_status` 或 `status` 到达 TEXT_READY 即算完成）。"""
    text_status = str(getattr(ep, "text_status", "") or "")
    status = str(getattr(ep, "status", "") or "")
    return text_status in TEXT_READY or status in TEXT_READY


def _cursor_view(ctx: EpisodeBriefContext | None) -> dict | None:
    """契约 §4：running/paused/partial_failed 必填；not_started/ready 可空。"""
    if ctx is None or not isinstance(ctx.season_cursor, dict):
        return None
    status = ctx.season_status
    failed = ctx.season_cursor.get("failed")
    required = (
        status in ("queued", "running", "blocked")
        or (status == "failed" and bool(failed))
    )
    if not required:
        return None
    cursor = ctx.season_cursor
    return {
        "phase": cursor.get("phase"),
        "volume_index": cursor.get("volume_index"),
        "episode_id": cursor.get("episode_id"),
        "task_id": ctx.season_task_id,
        "updated_at": cursor.get("updated_at"),
    }


def _comparable_ratio(ep, ctx: EpisodeBriefContext | None) -> float | None:
    """契约 §4：只取当前 QA 报告的 `overall.comparable_ratio`；未跑/无分母为 null。"""
    qa = ctx.qa_report.get(ep.id) if ctx is not None else None
    if not isinstance(qa, dict):
        return None
    # W304：comparable_ratio 移到报告顶层；旧报告仍在 overall 里
    ratio = qa.get("comparable_ratio")
    if ratio is None:
        ratio = (qa.get("overall") or {}).get("comparable_ratio")
    try:
        return None if ratio is None else float(ratio)
    except (TypeError, ValueError):
        return None


async def load_episode_brief_context(
    session: AsyncSession, drama_id: str, *, project: DramaProject | None = None,
) -> EpisodeBriefContext:
    """按项目聚合 episode_brief 需要的派生数据（season 游标 / 媒体任务 / QA 报告）。"""
    from ...db.models import DramaGenerationTask
    from .season_text import cursor_of

    ctx = EpisodeBriefContext()
    ctx.project_status = str(getattr(project, "status", "") or "") or None

    volumes = (await session.execute(
        select(DramaVolume).where(DramaVolume.drama_id == drama_id)
    )).scalars().all()
    ctx.volume_seq = {v.id: int(v.seq) for v in volumes}

    # 1) season_text 游标：取最新一条非 cancelled 任务（历史多条只认最新）
    season_task = (await session.execute(
        select(DramaGenerationTask).where(
            DramaGenerationTask.drama_id == drama_id,
            DramaGenerationTask.stage == SEASON_TEXT_STAGE,
            DramaGenerationTask.status != "cancelled",
        ).order_by(DramaGenerationTask.created_at.desc()).limit(1)
    )).scalars().first()
    if season_task is not None:
        ctx.season_task_id = season_task.id
        ctx.season_status = str(season_task.status or "")
        ctx.season_cursor = cursor_of(season_task)

    # 2) 在跑的媒体任务：running 优先于 queued（先 queued 后 running 覆盖）
    tasks = (await session.execute(
        select(DramaGenerationTask).where(
            DramaGenerationTask.drama_id == drama_id,
            DramaGenerationTask.status.in_(("queued", "running")),
            DramaGenerationTask.stage.in_(_MEDIA_STAGES),
            DramaGenerationTask.episode_id.is_not(None),
        ).order_by(DramaGenerationTask.created_at)
    )).scalars().all()
    for task in tasks:
        if str(task.status or "") == "queued" and task.episode_id in ctx.media_stage:
            continue
        ctx.media_stage[task.episode_id] = str(task.stage or "")

    # W304：每集实际落库分镜行数（分镜解析对账用；只读计数，不加载行）
    from ...db.models import DramaShot
    from sqlalchemy import func as _func

    shot_rows = (await session.execute(
        select(DramaShot.episode_id, _func.count()).where(
            DramaShot.drama_id == drama_id
        ).group_by(DramaShot.episode_id)
    )).all()
    for _ep_id, _cnt in shot_rows:
        ctx.shot_count[str(_ep_id)] = int(_cnt or 0)
    # W315：单镜质检坏标记（只取三列，列表/详情不跑文件检查）
    qa_rows = (await session.execute(
        select(DramaShot.episode_id, DramaShot.id, DramaShot.idx,
               DramaShot.image_qa_json, DramaShot.image_status).where(
            DramaShot.drama_id == drama_id
        )
    )).all()
    for _ep_id, _sid, _idx, _qa, _st in qa_rows:
        defect = completeness.shot_defect(type("_S", (), {
            "id": _sid, "idx": _idx, "image_qa_json": _qa, "image_status": _st,
        })())
        if defect is not None:
            ctx.shot_defects.setdefault(str(_ep_id), []).append(defect)

    # 3) 当前 QA 报告：只认 compose_key 与集当前成片一致的报告（旧片不追溯）
    episodes = (await session.execute(
        select(DramaEpisode.id, DramaEpisode.compose_key).where(
            DramaEpisode.drama_id == drama_id
        )
    )).all()
    expected = {str(e.id): str(e.compose_key or "") for e in episodes}
    if any(expected.values()):
        compose_tasks = (await session.execute(
            select(DramaGenerationTask).where(
                DramaGenerationTask.drama_id == drama_id,
                DramaGenerationTask.stage == "compose",
            ).order_by(DramaGenerationTask.created_at.desc()).limit(100)
        )).scalars().all()
        for task in compose_tasks:
            try:
                progress = json.loads(task.progress_json or "{}")
            except (TypeError, ValueError):
                continue
            report = progress.get("qa_report") if isinstance(progress, dict) else None
            if not isinstance(report, dict):
                continue
            ep_id = str(report.get("episode_id") or "")
            if not ep_id or ep_id in ctx.qa_report:
                continue
            if expected.get(ep_id) and report.get("compose_key") == expected[ep_id]:
                ctx.qa_report[ep_id] = report
    return ctx


def episode_text_ready(ep) -> bool:
    return (getattr(ep, "text_status", "draft") or "draft") in TEXT_READY


async def ensure_volumes(session: AsyncSession, drama_id: str, max_seq: int) -> list[DramaVolume]:
    """确保第 1..max_seq 卷记录存在（只补缺失，不改已有卷纲）。"""
    if max_seq <= 0:
        return []
    rows = (await session.execute(
        select(DramaVolume).where(DramaVolume.drama_id == drama_id)
    )).scalars().all()
    by_seq = {int(v.seq): v for v in rows}
    out = list(rows)
    for seq in range(1, max_seq + 1):
        if seq in by_seq:
            continue
        vol = DramaVolume(
            id=uuid.uuid4().hex, drama_id=drama_id, seq=seq,
            title=f"第 {seq} 卷", summary=None, status="draft",
            created_at=_utcnow(), updated_at=_utcnow(),
        )
        session.add(vol)
        by_seq[seq] = vol
        out.append(vol)
    if any(seq not in {int(v.seq) for v in rows} for seq in range(1, max_seq + 1)):
        await session.flush()
    return sorted(out, key=lambda v: int(v.seq))


async def ensure_episode_shells(
    session: AsyncSession, project: DramaProject, *,
    owner_user_id: int | None = None, target: int | None = None,
) -> dict:
    """一次性建满集壳：idx 1..target（受 DRAMA_MAX_EPISODES 保护），并分配卷。

    幂等：只补缺失的集号；已有集若缺 volume_id 一并回填。返回新建的集 id 列表。
    """
    from ...core.config import settings as _settings

    cap = max(1, int(_settings.DRAMA_MAX_EPISODES or 1000))
    want = max(1, int(target if target is not None else (project.episodes_target or 1)))
    target = min(want, cap)
    size = max(1, int(_settings.DRAMA_VOLUME_SIZE or 20))

    rows = (await session.execute(
        select(DramaEpisode).where(DramaEpisode.drama_id == project.id)
    )).scalars().all()
    by_idx = {int(e.idx): e for e in rows}
    max_idx = max(by_idx) if by_idx else 0
    max_seq = volume_seq_for(max(target, max_idx), size)
    volumes = await ensure_volumes(session, project.id, max_seq)
    vol_by_seq = {int(v.seq): v for v in volumes}

    created: list[str] = []
    for idx in range(1, target + 1):
        ep = by_idx.get(idx)
        seq = volume_seq_for(idx, size)
        vid = vol_by_seq[seq].id
        if ep is not None:
            if not ep.volume_id:
                ep.volume_id = vid
            continue
        ep = DramaEpisode(
            id=f"ep_{uuid.uuid4().hex[:16]}",
            owner_user_id=owner_user_id if owner_user_id is not None else project.owner_user_id,
            drama_id=project.id, idx=idx, title=f"第 {idx} 集",
            status="draft", text_status="draft", video_status="pending_model",
            volume_id=vid,
            created_at=_utcnow(), updated_at=_utcnow(),
        )
        session.add(ep)
        by_idx[idx] = ep
        created.append(ep.id)
    if created or any(not e.volume_id for e in rows):
        await session.flush()
    total = max(max_idx, target)
    return {"created": len(created), "total": total, "episode_ids": created}


async def append_episode(
    session: AsyncSession, project: DramaProject, *, owner_user_id: int | None = None,
) -> DramaEpisode | None:
    """追加一集（超过 target 时用）；受 DRAMA_MAX_EPISODES 上限保护。"""
    from ...core.config import settings as _settings

    cap = max(1, int(_settings.DRAMA_MAX_EPISODES or 1000))
    size = max(1, int(_settings.DRAMA_VOLUME_SIZE or 20))
    max_idx = (await session.execute(
        select(DramaEpisode.idx).where(DramaEpisode.drama_id == project.id)
    )).scalars().all()
    nxt = (max(max_idx) if max_idx else 0) + 1
    if nxt > cap:
        return None
    volumes = await ensure_volumes(session, project.id, volume_seq_for(nxt, size))
    vol_by_seq = {int(v.seq): v for v in volumes}
    ep = DramaEpisode(
        id=f"ep_{uuid.uuid4().hex[:16]}",
        owner_user_id=owner_user_id if owner_user_id is not None else project.owner_user_id,
        drama_id=project.id, idx=nxt, title=f"第 {nxt} 集",
        status="draft", text_status="draft", video_status="pending_model",
        volume_id=vol_by_seq[volume_seq_for(nxt, size)].id,
        created_at=_utcnow(), updated_at=_utcnow(),
    )
    session.add(ep)
    await session.flush()
    return ep


async def find_by_source_inspiration(
    session: AsyncSession, source_inspiration_id: int | None,
) -> DramaProject | None:
    """按来源灵感 id 查已存在的漫剧草稿（幂等）。"""
    if source_inspiration_id is None:
        return None
    return (
        await session.execute(
            select(DramaProject).where(
                DramaProject.source_inspiration_id == source_inspiration_id
            )
        )
    ).scalar_one_or_none()


async def create_drama_project(
    session: AsyncSession,
    *,
    owner_user_id: int | None,
    title: str,
    logline: str = "",
    audience: str | None = None,
    genre_major: str | None = None,
    genre_minor: str | None = None,
    theme: str | None = None,
    hook: str | None = None,
    protagonist_json: dict | str | None = None,
    style: str = "2D国漫厚涂",
    episodes_target: int = 10,
    duration_target_sec: int = 90,
    aspect_ratio: str = "9:16",
    source_inspiration_id: int | None = None,
    source_type: str = "manual",
    script_source_text: str | None = None,
    narrator_voice_id: str | None = None,
    budget_cny: float | None = None,
    prompt_version: str | None = None,
) -> tuple[DramaProject, bool]:
    """创建漫剧项目（草稿/手动/粘贴原著）。返回 (project, 是否幂等命中已存在)。

    幂等：source_inspiration_id 非空时，重复创建返回已存在的草稿。
    （数据库部分唯一索引 ux_drama_projects_source_insp 兜底并发。）
    """
    existing = await find_by_source_inspiration(session, source_inspiration_id)
    if existing is not None:
        return existing, True

    if isinstance(protagonist_json, dict):
        protagonist_json = json.dumps(protagonist_json, ensure_ascii=False)
    elif not protagonist_json:
        protagonist_json = "{}"

    # W399：新项目从灵感带走起名槽位快照（旧灵感 name_slots_json 为 NULL → 保持旧行为）
    name_slots_json = None
    if source_inspiration_id is not None:
        try:
            from ...db.models import InspirationItem

            item = await session.get(InspirationItem, int(source_inspiration_id))
            if item is not None:
                name_slots_json = getattr(item, "name_slots_json", None) or None
        except (TypeError, ValueError):
            name_slots_json = None

    from ...core.config import settings as _settings

    now = _utcnow()
    project = DramaProject(
        id=uuid.uuid4().hex,
        owner_user_id=owner_user_id,
        title=(title or "")[:256],
        logline=(logline or "")[:512] or None,
        audience=(audience or "")[:32] or None,
        genre_major=(genre_major or "")[:64] or None,
        genre_minor=(genre_minor or "")[:64] or None,
        theme=theme,
        hook=(hook or "")[:1024] or None,
        protagonist_json=protagonist_json,
        style=(style or "2D国漫厚涂")[:128],
        episodes_target=int(episodes_target or 10),
        duration_target_sec=int(duration_target_sec or 90),
        aspect_ratio=(aspect_ratio or "9:16")[:16],
        status="draft",
        source_inspiration_id=source_inspiration_id,
        source_type=(source_type or "manual")[:16],
        script_source_text=(script_source_text or None),
        narrator_voice_id=(narrator_voice_id or None),
        budget_cny=float(budget_cny if budget_cny is not None else _settings.DRAMA_BUDGET_CNY_PER_PROJECT),
        prompt_version=(prompt_version or _settings.DRAMA_PROMPT_VERSION),
        name_slots_json=name_slots_json,
        names_version=0,
        names_skipped=False,
        created_at=now,
        updated_at=now,
    )
    session.add(project)
    # 千集结构：创建项目即一次性建满集壳（受 DRAMA_MAX_EPISODES / DRAMA_VOLUME_SIZE 约束）
    await ensure_episode_shells(
        session, project, owner_user_id=owner_user_id, target=int(project.episodes_target or 1),
    )
    return project, False


def drama_public(p: DramaProject) -> dict:
    """漫剧项目公开视图（供 API 返回）。"""
    raw_slots = getattr(p, "name_slots_json", None)
    try:
        name_slots = (
            json.loads(raw_slots)
            if isinstance(raw_slots, str) and raw_slots.strip() else None
        )
    except (TypeError, ValueError):
        name_slots = None
    if name_slots is not None and not isinstance(name_slots, list):
        name_slots = None
    return {
        "id": p.id,
        "title": p.title,
        "logline": p.logline,
        "audience": p.audience,
        "genre_major": p.genre_major,
        "genre_minor": p.genre_minor,
        "theme": p.theme,
        "hook": p.hook,
        "protagonist_json": p.protagonist_json,
        "style": p.style,
        "episodes_target": p.episodes_target,
        "duration_target_sec": p.duration_target_sec,
        "aspect_ratio": p.aspect_ratio,
        "status": p.status,
        "source_inspiration_id": p.source_inspiration_id,
        "source_type": p.source_type,
        "narrator_voice_id": p.narrator_voice_id,
        "budget_cny": p.budget_cny,
        "spent_cny": p.spent_cny,
        "prompt_version": p.prompt_version,
        # W246：项目冻结（null = 未冻结）；frozen_reason 供页面展示
        "frozen_at": (p.frozen_at.isoformat(sep=" ", timespec="seconds")
                      if getattr(p, "frozen_at", None) else None),
        "frozen_reason": getattr(p, "frozen_reason", None),
        # W399：起名阶段（旧项目/旧灵感无 slots → null，走旧行为）
        "name_slots": name_slots,
        "names_version": int(getattr(p, "names_version", 0) or 0),
        "names_skipped": bool(getattr(p, "names_skipped", False)),
        "created_at": p.created_at.isoformat(sep=" ", timespec="seconds") if p.created_at else None,
        "updated_at": p.updated_at.isoformat(sep=" ", timespec="seconds") if p.updated_at else None,
    }

"""AI 漫剧服务包（§8）：prompts → script → assets → shots → tts → video → compose → pipeline → queue。"""
