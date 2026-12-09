"""资产状态版本（W78）：角色身份 / 剧情状态 / 图片版本三维度的读取侧。

- 一张 `drama_asset_states` 行 = 某资产在某状态下的**一个不可变图片版本**；
  当前版本 = 同 (asset_id, state_key) 下 `MAX(version)`；
- 分镜用 `asset_state_map_json`（`{asset_id: state_row_id}`）**锁定具体行**，
  因此把某角色的当前形态改掉，不会改到历史镜头用过的图；
- 分镜映射为空 / 指向别的资产 / 行已被删 → 一律回退该资产的 default 当前版本；
- 该资产连 default 行都没有（迁移前的老数据或异常数据）→ 返回空，调用方回退
  `drama_assets` 自身字段（与 W78 之前的行为一致，绝不因缺状态而断流）。

本轮只做出图取值：`overrides_json` 预留给结构化差异（服装/伤势/年龄等），不参与 prompt。
"""
from __future__ import annotations

import logging
from typing import Any, Iterable

from sqlalchemy import func, select

from ...db.models import DramaAsset, DramaAssetState
from ...db.session import get_session_factory
from .util import jload

logger = logging.getLogger(__name__)

#: 默认状态键（迁移回填 + 分镜空映射的落点）
DEFAULT_STATE_KEY = "default"
#: 出图图片状态里「可当参考图」的取值（与 shots._REF_OK_STATUS 一致）
IMAGED_STATUSES = ("imaged", "ready")


# ---------------------------------------------------------------------------
# 纯函数
# ---------------------------------------------------------------------------

def parse_state_map(raw: Any) -> dict[int, int]:
    """解析分镜的 `asset_state_map_json`：{asset_id: state_row_id}，非法项忽略。"""
    obj = jload(raw if isinstance(raw, str) else "{}", {})
    if not isinstance(obj, dict):
        return {}
    out: dict[int, int] = {}
    for k, v in obj.items():
        try:
            asset_id = int(k)
            row_id = int(v)
        except (TypeError, ValueError):
            continue
        if asset_id > 0 and row_id > 0:
            out[asset_id] = row_id
    return out


def current_default_states(states: Iterable[DramaAssetState]) -> dict[int, DramaAssetState]:
    """每个资产的 default 当前版本：{asset_id: 最高 version 的 default 行}。"""
    best: dict[int, DramaAssetState] = {}
    for st in states or ():
        if str(getattr(st, "state_key", "") or "") != DEFAULT_STATE_KEY:
            continue
        aid = getattr(st, "asset_id", None)
        if aid is None:
            continue
        aid = int(aid)
        cur = best.get(aid)
        if cur is None or int(st.version or 1) > int(cur.version or 1):
            best[aid] = st
    return best


def shot_asset_ids(shot) -> list[int]:
    """本镜涉及的资产 id（场景在前，保持出场顺序、去重）。"""
    out: list[int] = []
    seen: set[int] = set()

    def _add(value: Any) -> None:
        try:
            aid = int(value)
        except (TypeError, ValueError):
            return
        if aid > 0 and aid not in seen:
            seen.add(aid)
            out.append(aid)

    _add(getattr(shot, "scene_asset_id", None))
    for raw in jload(getattr(shot, "asset_ids_json", "[]") or "[]", []) or []:
        _add(raw)
    return out


def resolve_shot_states(
    shot, states: Iterable[DramaAssetState],
) -> dict[int, DramaAssetState]:
    """本镜每个出场资产该用哪个状态版本。

    显式映射优先（且该行必须真属于这个资产，防止串行）；映射为空/失效 → default 当前版本。
    返回 {asset_id: DramaAssetState}；没有任何状态行的资产不出现在结果里（调用方回退资产字段）。
    """
    by_id: dict[int, DramaAssetState] = {}
    for st in states or ():
        sid = getattr(st, "id", None)
        if sid is not None:
            by_id[int(sid)] = st
    defaults = current_default_states(states)
    mapped = parse_state_map(getattr(shot, "asset_state_map_json", "{}"))

    resolved: dict[int, DramaAssetState] = {}
    for aid in shot_asset_ids(shot):
        row = by_id.get(mapped.get(aid, 0))
        if row is not None and int(row.asset_id) == aid:
            resolved[aid] = row
            continue
        fallback = defaults.get(aid)
        if fallback is not None:
            resolved[aid] = fallback
    return resolved


def state_prompt_text(asset: DramaAsset, state: DramaAssetState | None) -> str:
    """出图文字锚：状态版本自己的 locked_prompt 优先，其次资产 desc 的 locked_prompt / 名字。"""
    if state is not None:
        locked = str(getattr(state, "locked_prompt", "") or "").strip()
        if locked:
            return locked
    desc = jload(getattr(asset, "desc_json", "{}") or "{}", {})
    if isinstance(desc, dict):
        locked = str(desc.get("locked_prompt") or "").strip()
        if locked:
            return locked
    return str(getattr(asset, "name", "") or "")


def state_label_clause(state: DramaAssetState | None) -> str:
    """非默认状态的短标签（如「（状态：受伤）」），为空表示无需标注。"""
    if state is None:
        return ""
    if str(getattr(state, "state_key", "") or "") == DEFAULT_STATE_KEY:
        return ""
    label = str(getattr(state, "label", "") or "").strip()
    return f"（状态：{label}）" if label else ""


def state_image_ref(
    asset: DramaAsset, state: DramaAssetState | None,
) -> tuple[str, str]:
    """出图/参考图取值：(图片本地路径, 图片状态)。

    有状态行时**只**认状态行：某状态还没出图就返回空路径（宁可没有参考图，也不拿
    default 的图冒充「受伤/换装」形态）；无状态行时才回退资产字段（迁移前老数据）。
    """
    if state is not None:
        return (
            str(getattr(state, "image_path", "") or "").strip(),
            str(getattr(state, "image_status", "") or "").strip()
            or str(getattr(asset, "status", "") or "").strip(),
        )
    return (
        str(getattr(asset, "image_path", "") or "").strip(),
        str(getattr(asset, "status", "") or "").strip(),
    )


def state_image_filename(asset_id: int, state_id: int, version: int) -> str:
    """状态版本图片文件名：同一 (state, version) 恒定，不同版本必不同 → 永不覆盖旧图。"""
    return f"asset_{int(asset_id)}_state_{int(state_id)}_v{int(version)}.png"


def legacy_image_filename(asset_id: int) -> str:
    """W78 之前的命名（仅无状态行的残留数据使用）。"""
    return f"asset_{int(asset_id)}.png"


# ---------------------------------------------------------------------------
# 数据库读取 / 版本推进
# ---------------------------------------------------------------------------

async def load_states(drama_id: str) -> list[DramaAssetState]:
    """一个项目下全部状态版本行（出图时一次性取，避免逐资产查询）。"""
    factory = get_session_factory()
    async with factory() as s:
        rows = (
            await s.execute(
                select(DramaAssetState)
                .join(DramaAsset, DramaAsset.id == DramaAssetState.asset_id)
                .where(DramaAsset.drama_id == drama_id)
                .order_by(DramaAssetState.asset_id, DramaAssetState.state_key,
                          DramaAssetState.version)
            )
        ).scalars().all()
        return list(rows)


async def ensure_default_state(session, asset: DramaAsset) -> DramaAssetState:
    """取该资产的 default 当前版本；没有则懒建 v1（新资产不必等迁移回填）。"""
    row = (
        await session.execute(
            select(DramaAssetState)
            .where(
                DramaAssetState.asset_id == asset.id,
                DramaAssetState.state_key == DEFAULT_STATE_KEY,
            )
            .order_by(DramaAssetState.version.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if row is not None:
        return row
    desc = jload(getattr(asset, "desc_json", "{}") or "{}", {})
    locked = str(desc.get("locked_prompt") or "") if isinstance(desc, dict) else ""
    row = DramaAssetState(
        asset_id=asset.id,
        state_key=DEFAULT_STATE_KEY,
        label="默认",
        overrides_json="{}",
        locked_prompt=locked or None,
        image_path=str(getattr(asset, "image_path", "") or "") or None,
        image_key=str(getattr(asset, "image_key", "") or "") or None,
        image_seed=getattr(asset, "image_seed", None),
        image_status="imaged" if str(getattr(asset, "image_path", "") or "").strip() else "pending",
        version=1,
    )
    session.add(row)
    await session.flush()
    return row


async def next_state_version(session, state: DramaAssetState) -> DramaAssetState:
    """在同 (asset_id, state_key) 下推进一个新版本（空图）：旧图/旧行一律不动。"""
    current = (
        await session.execute(
            select(func.max(DramaAssetState.version)).where(
                DramaAssetState.asset_id == state.asset_id,
                DramaAssetState.state_key == state.state_key,
            )
        )
    ).scalar_one()
    row = DramaAssetState(
        asset_id=state.asset_id,
        state_key=state.state_key,
        label=state.label,
        overrides_json=state.overrides_json or "{}",
        locked_prompt=state.locked_prompt,
        image_status="pending",
        version=int(current or 1) + 1,
    )
    session.add(row)
    await session.flush()
    logger.info(
        "[drama] 资产 %s 状态 %s 推进到 v%s（旧版本保留）",
        state.asset_id, state.state_key, row.version,
    )
    return row


async def state_for_image(session, asset: DramaAsset, *, state_id: int | None = None) -> DramaAssetState:
    """出图要落到哪一行：显式 state_id（校验归属）→ 否则 default 当前版本。

    若目标行已经有图，则推进一个新版本后再出图 —— 这是「禁止覆盖」的落点：
    同一个状态重出图会新建 v(n+1) 行与新文件名，旧图仍可被历史分镜引用。
    """
    row: DramaAssetState | None = None
    if state_id is not None:
        row = await session.get(DramaAssetState, int(state_id))
        if row is not None and int(row.asset_id) != int(asset.id):
            logger.warning("[drama] 状态 %s 不属于资产 %s，回退 default", state_id, asset.id)
            row = None
    if row is None:
        row = await ensure_default_state(session, asset)
    if str(row.image_path or "").strip():
        row = await next_state_version(session, row)
    return row