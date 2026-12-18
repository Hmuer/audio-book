"""下游失效传播与三选一决定（P2 · 契约 §A.5）。

保存只**标记**失效，不自动删产物、不自动提交付费任务：
`keep_all` / `discard_all` / `discard_selected` 由人决定，执行标记写
`drama_episodes.content_stale_json` 与镜头 `image_status/video_status=stale`。

传播矩阵（契约写死）：

| 保存的 target | 受影响的集 | 受影响的镜 | 标记 |
|---|---|---|---|
| project_outline | 全部集 | 全部镜 | 全季 text_stale / shots_stale / assets_stale |
| asset_profile / asset_state | 引用该资产的镜所在集 | 这些镜 | assets_stale；镜 image ready→stale |
| volume_outline | 本卷 + 之后所有卷的集 | 这些集的镜 | 本卷 script_stale；后续卷 text_stale |
| episode_outline | 本集 + idx 更大的集 | 本集镜 | 本集 script_stale；后续 text_stale + continuity_stale |
| episode_script | 本集 + idx 更大的集 | 本集全部镜 | 本集 shots_stale + continuity_stale；后续 text_stale |
| shot_prompts | 该镜所在集 | 该镜 | 镜 image/video ready→stale |
"""
from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, text

logger = logging.getLogger(__name__)

DECISIONS = ("keep_all", "discard_all", "discard_selected")
STATUS_BY_DECISION = {
    "keep_all": "kept_all",
    "discard_all": "discarded_all",
    "discard_selected": "discarded_selected",
}

#: 只把「已完成态」改 stale（契约 A.5 规则 1）
READY_IMAGE = ("ready",)
READY_VIDEO = ("ready", "dialogue_warn")

_STALE_FLAGS = ("text_stale", "script_stale", "assets_stale",
                "shots_stale", "continuity_stale")


class InvalidationError(Exception):
    code = "INVALIDATION_ERROR"
    status = 400


class InvalidationNotFound(InvalidationError):
    code = "INVALIDATION_NOT_FOUND"
    status = 404


class InvalidationSelectionInvalid(InvalidationError):
    code = "INVALIDATION_SELECTION_INVALID"
    status = 422


def _iso(value) -> str | None:
    """统一时间输出：原始 SQL 读回可能是 str 也可能是 datetime。"""
    if value is None:
        return None
    return value.isoformat(sep=" ", timespec="seconds") if hasattr(value, "isoformat") else str(value)


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _jlist(raw: str | None) -> list[int]:
    try:
        data = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    return [int(x) for x in data] if isinstance(data, list) else []


async def _episode_rows(s, drama_id: str) -> list:
    from ...db.models import DramaEpisode
    return list((await s.execute(
        select(DramaEpisode).where(DramaEpisode.drama_id == drama_id)
        .order_by(DramaEpisode.idx)
    )).scalars().all())


async def _shot_rows(s, drama_id: str) -> list:
    from ...db.models import DramaShot
    return list((await s.execute(
        select(DramaShot).where(DramaShot.drama_id == drama_id)
        .order_by(DramaShot.idx)
    )).scalars().all())


async def compute_affected(s, drama_id: str, target_type: str,
                           target_id: str) -> dict:
    """按传播矩阵算「语义受影响的集/镜」，并给出要打的标记。"""
    eps = await _episode_rows(s, drama_id)
    shots = await _shot_rows(s, drama_id)
    shots_by_ep: dict[str, list] = {}
    for sh in shots:
        shots_by_ep.setdefault(sh.episode_id, []).append(sh)

    def ep_ids(items) -> list[str]:
        return [e.id for e in items]

    def shot_ids(items) -> list[int]:
        return [int(sh.id) for sh in items]

    plan: dict = {"episode_ids": [], "shot_ids": [], "flags": {},
                  "image_status_stale": [], "video_status_stale": []}

    if target_type == "project_outline":
        plan["episode_ids"] = ep_ids(eps)
        plan["shot_ids"] = shot_ids(shots)
        plan["flags"] = {"text_stale": True, "shots_stale": True,
                         "assets_stale": True}
        return plan

    if target_type in ("asset_profile", "asset_state"):
        aid = int(target_id)
        hit_shots = []
        for sh in shots:
            ids = _jlist(sh.asset_ids_json)
            if aid in ids:
                hit_shots.append(sh)
                continue
            try:
                mapping = json.loads(sh.asset_state_map_json or "{}")
            except (TypeError, ValueError):
                mapping = {}
            if isinstance(mapping, dict) and str(aid) in {str(v) for v in mapping.values()}:
                hit_shots.append(sh)
        hit_eps = {sh.episode_id for sh in hit_shots}
        plan["episode_ids"] = [e.id for e in eps if e.id in hit_eps]
        plan["shot_ids"] = shot_ids(hit_shots)
        plan["flags"] = {"assets_stale": True}
        if target_type == "asset_profile":
            plan["image_status_stale"] = shot_ids(hit_shots)
        return plan

    if target_type == "volume_outline":
        from ...db.models import DramaVolume
        vol = await s.get(DramaVolume, str(target_id))
        if vol is None:
            raise InvalidationError("卷不存在")
        seq = int(vol.seq)
        size = _volume_size()
        own_ep_ids, later_ep_ids = [], []
        for e in eps:
            idx = int(getattr(e, "idx", 0) or 0)
            # W346：优先按集真实归属（volume_id）；老数据没有 volume_id 才退回区间。
            # 旧实现用 `idx <= seq*size` 会把**前面各卷**的集也算进本卷：
            # 第 2 卷首次生成时会误判「卷纲重写」，把第 1 卷已出剧本的 1–20 集也标待重生成。
            vid = str(getattr(e, "volume_id", "") or "")
            if vid:
                belongs = vid == str(vol.id)
            else:
                belongs = (seq - 1) * size < idx <= seq * size
            if belongs:
                own_ep_ids.append(e.id)
            elif idx > seq * size:
                later_ep_ids.append(e.id)
        plan["episode_ids"] = own_ep_ids + later_ep_ids
        plan["shot_ids"] = shot_ids(
            [sh for sh in shots if sh.episode_id in set(plan["episode_ids"])]
        )
        plan["flags"] = {"script_stale_episodes": own_ep_ids,
                         "text_stale_episodes": later_ep_ids}
        return plan

    if target_type in ("episode_outline", "episode_script"):
        from ...db.models import DramaEpisode
        ep = await s.get(DramaEpisode, target_id)
        if ep is None:
            raise InvalidationError("集不存在")
        own = [ep]
        later = [e for e in eps if int(e.idx) > int(ep.idx)]
        plan["episode_ids"] = ep_ids(own + later)
        plan["shot_ids"] = shot_ids(shots_by_ep.get(ep.id, []))
        if target_type == "episode_outline":
            plan["flags"] = {"script_stale_episodes": [ep.id],
                             "text_stale_episodes": ep_ids(later),
                             "continuity_stale_episodes": ep_ids(later)}
        else:
            plan["flags"] = {"shots_stale_episodes": [ep.id],
                             "continuity_stale_episodes": [ep.id],
                             "text_stale_episodes": ep_ids(later)}
        return plan

    if target_type == "shot_prompts":
        from ...db.models import DramaShot
        shot = await s.get(DramaShot, int(target_id))
        if shot is None:
            raise InvalidationError("分镜不存在")
        plan["episode_ids"] = [shot.episode_id]
        plan["shot_ids"] = [int(shot.id)]
        plan["image_status_stale"] = [int(shot.id)]
        plan["video_status_stale"] = [int(shot.id)]
        return plan

    raise InvalidationError(f"未知 target_type：{target_type}")


def _volume_size() -> int:
    from ...core.config import settings
    return max(1, int(settings.DRAMA_VOLUME_SIZE or 20))


async def on_content_saved(
    s, *, drama_id: str, target_type: str, target_id: str, version_id: int,
    plan: dict | None = None,
) -> dict:
    """W218：人工与 AI 的**唯一**收敛通道——一次内容保存产生一条 pending 失效。

    路由（PATCH/rollback/旧资产入口）与 `content_versions.record_ai_content` 都必须走这里，
    禁止再在别处手写 `compute_affected + create_invalidation` 两套逻辑。
    """
    plan = plan if plan is not None else await compute_affected(
        s, drama_id, target_type, str(target_id))
    return await create_invalidation(
        s, drama_id=drama_id, source_version_id=int(version_id),
        source_target_type=target_type, source_target_id=str(target_id), plan=plan,
    )


_READY_TEXT = ("scripted", "confirmed")
_READY_EP = ("video_ready", "composed", "exported")


async def downstream_has_products(
    s, drama_id: str, target_type: str, target_id: str, plan: dict | None = None,
) -> bool:
    """受影响范围里是否已有**已完成下游**（文本已写/媒体已就绪）。

    W218 用它避免「首次生成」也造失效：整季刚由 AI 写完、下游尚不存在时，
    若每个 AI 落库都挂一条 pending，页面会把刚生成的内容全标成「待重生成」。
    重写（同对象已有历史版本）不受此限，由调用方另行判断。
    """
    from ...db.models import DramaEpisode

    plan = plan if plan is not None else await compute_affected(
        s, drama_id, target_type, str(target_id))
    ep_ids = {str(x) for x in plan.get("episode_ids") or []}
    if target_type in ("episode_outline", "episode_script"):
        ep_ids.discard(str(target_id))  # 本集是「上游」，不算下游产物
    if not ep_ids:
        return False
    rows = (await s.execute(
        select(DramaEpisode.text_status, DramaEpisode.status).where(
            DramaEpisode.id.in_(list(ep_ids)))
    )).all()
    return any(
        str(text_status or "") in _READY_TEXT or str(status or "") in _READY_EP
        for text_status, status in rows
    )


async def create_invalidation(s, *, drama_id: str, source_version_id: int,
                              source_target_type: str, source_target_id: str,
                              plan: dict) -> dict:
    """写一条 pending 失效记录（一次保存一条）。"""
    from .content_versions import ensure_content_schema

    await ensure_content_schema()
    ep_ids = sorted({str(x) for x in plan.get("episode_ids") or []})
    shot_ids = sorted({int(x) for x in plan.get("shot_ids") or []})
    res = await s.execute(
        text(
            "INSERT INTO drama_content_invalidation (drama_id, source_version_id, "
            "source_target_type, source_target_id, affected_episode_ids_json, "
            "affected_shot_ids_json, status, created_at) VALUES (:d, :vid, :tt, "
            ":ti, :eps, :shots, 'pending', :now)"
        ),
        {"d": drama_id, "vid": int(source_version_id), "tt": source_target_type,
         "ti": str(source_target_id), "eps": json.dumps(ep_ids, ensure_ascii=False),
         "shots": json.dumps(shot_ids), "now": _utcnow()},
    )
    inv_id = int(res.lastrowid)
    logger.info(
        "[drama.content] invalidation created id=%s drama=%s source=%s/%s "
        "eps=%d shots=%d",
        inv_id, drama_id[:8], source_target_type, source_target_id,
        len(ep_ids), len(shot_ids),
    )
    return {
        "id": inv_id, "status": "pending",
        "affected_episode_ids": ep_ids, "affected_shot_ids": shot_ids,
        "options": list(DECISIONS),
    }


async def get_invalidation(s, invalidation_id: int) -> dict:
    row = (await s.execute(
        text("SELECT * FROM drama_content_invalidation WHERE id=:i"),
        {"i": int(invalidation_id)},
    )).mappings().first()
    if row is None:
        raise InvalidationNotFound("失效记录不存在")
    return {
        "id": int(row["id"]),
        "drama_id": row["drama_id"],
        "source_version_id": int(row["source_version_id"]),
        "source_target_type": row["source_target_type"],
        "source_target_id": row["source_target_id"],
        "affected_episode_ids": json.loads(row["affected_episode_ids_json"] or "[]"),
        "affected_shot_ids": json.loads(row["affected_shot_ids_json"] or "[]"),
        "status": row["status"],
        "decision_note": row["decision_note"],
        "created_at": _iso(row["created_at"]),
        "decided_at": _iso(row["decided_at"]),
    }


async def list_pending(s, drama_id: str, *, status: str = "pending",
                       limit: int = 50) -> list[dict]:
    rows = (await s.execute(
        text("SELECT id FROM drama_content_invalidation WHERE drama_id=:d AND "
             "status=:st ORDER BY id DESC LIMIT :lim"),
        {"d": drama_id, "st": status, "lim": int(limit)},
    )).all()
    out = []
    for (inv_id,) in rows:
        out.append(await get_invalidation(s, int(inv_id)))
    return out


# ---------------------------------------------------------------------------
# 标记执行
# ---------------------------------------------------------------------------

async def _mark_episode_flags(s, episode_id: str, flags: dict,
                              invalidation_id: int | None = None) -> None:
    from ...db.models import DramaEpisode
    ep = await s.get(DramaEpisode, episode_id)
    if ep is None:
        return
    try:
        data = json.loads(ep.content_stale_json or "{}")
    except (TypeError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    for key in _STALE_FLAGS:
        if flags.get(key):
            data[key] = True
    if invalidation_id is not None:
        sources = list(data.get("sources") or [])
        if invalidation_id not in sources:
            sources.append(int(invalidation_id))
        data["sources"] = sources
    data["marked_at"] = _utcnow().isoformat(sep=" ", timespec="seconds")
    ep.content_stale_json = json.dumps(data, ensure_ascii=False)
    ep.updated_at = _utcnow()


async def _clear_episode_flags(s, episode_id: str) -> None:
    """keep_all：清 stale 标记，但保留版本记录与 invalidation 审计。"""
    from ...db.models import DramaEpisode
    ep = await s.get(DramaEpisode, episode_id)
    if ep is None:
        return
    ep.content_stale_json = json.dumps({"cleared_at": _utcnow().isoformat(
        sep=" ", timespec="seconds")}, ensure_ascii=False)
    ep.updated_at = _utcnow()


async def _mark_shots(s, shot_ids: list[int], *, image: bool = False,
                      video: bool = False) -> list[int]:
    from ...db.models import DramaShot
    changed: list[int] = []
    for sid in shot_ids:
        shot = await s.get(DramaShot, int(sid))
        if shot is None:
            continue
        touched = False
        if image and shot.image_status in READY_IMAGE:
            shot.image_status = "stale"
            touched = True
        if video and shot.video_status in READY_VIDEO:
            shot.video_status = "stale"
            touched = True
        if touched:
            shot.updated_at = _utcnow()
            changed.append(int(shot.id))
    return changed


async def _apply_discard(s, drama_id: str, *, episode_ids: list[str],
                         plan: dict, invalidation_id: int) -> dict:
    """对选中的集执行「作废」标记（文本 flag + 镜头状态），不删任何产物。"""
    flags_common = {k: v for k, v in plan.get("flags", {}).items()
                    if not k.endswith("_episodes")}
    script_eps = set(plan.get("flags", {}).get("script_stale_episodes") or [])
    text_eps = set(plan.get("flags", {}).get("text_stale_episodes") or [])
    shots_eps = set(plan.get("flags", {}).get("shots_stale_episodes") or [])
    continuity_eps = set(plan.get("flags", {}).get("continuity_stale_episodes") or [])
    for ep_id in episode_ids:
        flags = dict(flags_common)
        if ep_id in script_eps:
            flags["script_stale"] = True
        if ep_id in text_eps:
            flags["text_stale"] = True
        if ep_id in shots_eps:
            flags["shots_stale"] = True
        if ep_id in continuity_eps:
            flags["continuity_stale"] = True
        await _mark_episode_flags(s, ep_id, flags, invalidation_id)
    shot_ids = [int(x) for x in plan.get("shot_ids") or []]
    img_ids = {int(x) for x in plan.get("image_status_stale") or []}
    vid_ids = {int(x) for x in plan.get("video_status_stale") or []}
    changed = await _mark_shots(
        s, shot_ids,
        image=bool(img_ids) or bool(plan.get("flags", {}).get("assets_stale")),
        video=bool(vid_ids),
    )
    return {"stale_episode_ids": list(episode_ids), "stale_shot_ids": changed}


async def resolve_invalidation(
    s, invalidation_id: int, *, decision: str,
    episode_ids: list[str] | None = None, note: str | None = None,
    user_id: int | None = None,
) -> dict:
    """三选一：keep_all / discard_all / discard_selected。

    只做标记与状态写库；**不提交任何任务**（text_tasks_submitted=0）。
    """
    if decision not in DECISIONS:
        raise InvalidationError(f"未知 decision：{decision}")
    inv = await get_invalidation(s, invalidation_id)
    affected_eps = list(inv["affected_episode_ids"])
    plan = await compute_affected(
        s, inv["drama_id"], inv["source_target_type"], inv["source_target_id"],
    )

    if decision == "keep_all":
        for ep_id in affected_eps:
            await _clear_episode_flags(s, ep_id)
        kept, discarded, stale_shots = affected_eps, [], []

    elif decision == "discard_all":
        res = await _apply_discard(
            s, inv["drama_id"], episode_ids=affected_eps, plan=plan,
            invalidation_id=invalidation_id,
        )
        kept, discarded = [], affected_eps
        stale_shots = res["stale_shot_ids"]

    else:  # discard_selected
        picked = [str(x) for x in (episode_ids or [])]
        if not picked:
            raise InvalidationSelectionInvalid("discard_selected 必须传 episode_ids")
        unknown = [x for x in picked if x not in affected_eps]
        if unknown:
            raise InvalidationSelectionInvalid(
                f"这些集不属于本次受影响范围：{', '.join(unknown[:5])}"
            )
        res = await _apply_discard(
            s, inv["drama_id"], episode_ids=picked, plan=plan,
            invalidation_id=invalidation_id,
        )
        kept = [x for x in affected_eps if x not in set(picked)]
        for ep_id in kept:
            await _clear_episode_flags(s, ep_id)
        discarded, stale_shots = picked, res["stale_shot_ids"]

    await s.execute(
        text("UPDATE drama_content_invalidation SET status=:st, decision_note=:n, "
             "decided_by_user_id=:u, decided_at=:now WHERE id=:i"),
        {"st": STATUS_BY_DECISION[decision], "n": (note or None),
         "u": user_id, "now": _utcnow(), "i": int(invalidation_id)},
    )
    logger.info(
        "[drama.content] invalidation resolved id=%s decision=%s kept=%d discarded=%d",
        invalidation_id, decision, len(kept), len(discarded),
    )
    return {
        "id": int(invalidation_id),
        "status": STATUS_BY_DECISION[decision],
        "kept_episode_ids": kept,
        "discarded_episode_ids": discarded,
        "discarded_shot_ids": stale_shots,
        "text_tasks_submitted": 0,
        "media_tasks_submitted": 0,
    }


async def episode_stale_flags(s, episode_id: str) -> dict:
    """读某集的 stale 标记（season_text 停机判断用）。"""
    from ...db.models import DramaEpisode
    ep = await s.get(DramaEpisode, episode_id)
    if ep is None:
        return {}
    try:
        data = json.loads(ep.content_stale_json or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


async def has_pending(s, drama_id: str) -> bool:
    n = await s.scalar(
        text("SELECT COUNT(*) FROM drama_content_invalidation WHERE drama_id=:d "
             "AND status='pending'"),
        {"d": drama_id},
    )
    return bool(int(n or 0))


async def stale_state(s, drama_id: str, target_type: str, target_id: str) -> bool:
    """W210：内容 GET 的 `stale`（待重生成确定态）——口径与失效表一致。

    判定顺序（二者取或）：
    1. 存在 **pending** 失效记录且范围覆盖该对象（含「这次保存就是这个对象」）；
    2. 该对象的下游已被作废（episode `content_stale_json` 有 flag / 镜头
       `image_status|video_status=stale`）——`discard_*` 之后 pending 虽已消费，
       但下游确实待重生成。

    「覆盖」按对象所在集/镜判断：集内容看 affected_episode_ids，镜提示词还看
    affected_shot_ids；卷看本卷集；资产看引用它的镜/集；全局大纲看整项目。
    """
    from ...db.models import DramaShot, DramaVolume

    target_type = str(target_type or "")
    tid = str(target_id)

    # --- 对象归属（集 / 镜 / 卷 / 资产） ---
    episode_ids: set[str] = set()
    shot_ids: set[int] = set()
    if target_type in ("episode_outline", "episode_script"):
        episode_ids.add(tid)
    elif target_type == "shot_prompts":
        try:
            shot_ids.add(int(tid))
        except (TypeError, ValueError):
            return False
        shot = await s.get(DramaShot, int(tid))
        if shot is not None:
            episode_ids.add(str(shot.episode_id))
    elif target_type == "volume_outline":
        vol = await s.get(DramaVolume, tid)
        if vol is None:
            return False
        rows = await _episode_rows(s, drama_id)
        episode_ids = {str(e.id) for e in rows
                       if str(getattr(e, "volume_id", "") or "") == str(vol.id)}
    elif target_type in ("asset_profile", "asset_state"):
        try:
            aid = int(tid)
        except (TypeError, ValueError):
            return False
        if target_type == "asset_state":
            from ...db.models import DramaAssetState
            st = await s.get(DramaAssetState, aid)
            aid = int(st.asset_id) if st is not None else aid
        shots = await _shot_rows(s, drama_id)
        for sh in shots:
            if aid in _jlist(getattr(sh, "asset_ids_json", "[]")):
                shot_ids.add(int(sh.id))
                episode_ids.add(str(sh.episode_id))
            else:
                try:
                    mapping = json.loads(getattr(sh, "asset_state_map_json", "") or "{}")
                except (TypeError, ValueError):
                    mapping = {}
                if isinstance(mapping, dict) and str(aid) in {str(v) for v in mapping.values()}:
                    shot_ids.add(int(sh.id))
                    episode_ids.add(str(sh.episode_id))
    elif target_type != "project_outline":
        return False

    # --- 1) pending 失效记录 ---
    pending = (await s.execute(
        text("SELECT source_target_type, source_target_id, affected_episode_ids_json, "
             "affected_shot_ids_json FROM drama_content_invalidation "
             "WHERE drama_id=:d AND status='pending'"),
        {"d": drama_id},
    )).mappings().all()
    for row in pending:
        src_type = str(row["source_target_type"] or "")
        src_id = str(row["source_target_id"] or "")
        if src_type == target_type and src_id == tid:
            return True
        try:
            affected_eps = {str(x) for x in json.loads(
                row["affected_episode_ids_json"] or "[]")}
            affected_shots = {int(x) for x in json.loads(
                row["affected_shot_ids_json"] or "[]")}
        except (TypeError, ValueError):
            affected_eps, affected_shots = set(), set()
        if affected_eps & episode_ids or affected_shots & shot_ids:
            return True
        if target_type == "project_outline" and src_type == "project_outline":
            return True

    # --- 2) 已作废的下游标记 ---
    if shot_ids:
        shots = await _shot_rows(s, drama_id)
        for sh in shots:
            if int(sh.id) in shot_ids and str(sh.image_status or "") == "stale":
                return True
            if int(sh.id) in shot_ids and str(sh.video_status or "") == "stale":
                return True
    rows_needed = bool(episode_ids) or target_type == "project_outline"
    if rows_needed:
        eps = await _episode_rows(s, drama_id)
        for ep in eps:
            if target_type != "project_outline" and str(ep.id) not in episode_ids:
                continue
            try:
                flags = json.loads(ep.content_stale_json or "{}")
            except (TypeError, ValueError):
                flags = {}
            if isinstance(flags, dict) and any(flags.get(k) for k in _STALE_FLAGS):
                return True
    return False
