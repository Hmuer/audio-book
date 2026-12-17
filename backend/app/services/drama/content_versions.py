"""内容版本核心（P1 · 契约 §A/§B）。

七类内容（`project_outline` / `asset_profile` / `asset_state` / `volume_outline`
/ `episode_outline` / `episode_script` / `shot_prompts`）共用一个版本表：
`drama_content_version`，`version` 同对象内 1-based 连续，当前版本 = `MAX(version)`。

要点（写死，别在别处另写一套）：
- **快照是完整 JSON**（不是 diff）；`content_hash` = 规范化 JSON 的 sha256；
- **AI 写入也进版本表**，且同 hash 幂等（不制造空版本）；
- 人工保存默认 `locked=true`；AI 重跑遇锁定 → `ContentLocked`（需显式 force）；
- 并发：`expected_version` 不匹配 → `ContentVersionConflict`；唯一约束兜底；
- 回滚 = 以 `source=rollback` 追加新版本（不删历史、不回填旧号）；
- 失效传播由 `content_invalidation` 负责，本模块只管版本与业务表回写。

表结构归属 P0（后端·通用）；这里带一个**幂等**的 `ensure_content_schema()`，
仅用于「表尚未建好时」让本模块与测试能跑（CREATE IF NOT EXISTS / 缺列才 ALTER），
不替代 P0 的迁移，也不改 models.py / session.py。
"""
from __future__ import annotations

import hashlib
import json
import logging
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError, OperationalError

from . import scenes as scenes_mod

logger = logging.getLogger(__name__)

#: 七类可编辑内容（与契约 A.2 枚举一致）
TARGET_TYPES = (
    "project_outline",
    "asset_profile",
    "asset_state",
    "volume_outline",
    "episode_outline",
    "episode_script",
    "shot_prompts",
)

#: 每类内容的必需键（契约 A.4）
REQUIRED_KEYS: dict[str, tuple[str, ...]] = {
    "project_outline": ("synopsis", "selling_points"),
    "asset_profile": ("name", "profile", "desc"),
    "asset_state": ("label", "locked_prompt", "overrides"),
    "volume_outline": ("title", "summary"),
    "episode_outline": ("title", "logline", "outline"),
    "episode_script": ("script", "scenes"),
    "shot_prompts": ("image_prompt", "video_prompt"),
}

#: W231：整块替换语义下**不得被静默清空**的已知字段（当前值非空时，提交内容里必须保留）。
#: `asset_profile` 的 `desc` / `asset_state` 的 `locked_prompt` 是出图文字锚，缺了会让
#: 分镜/定妆图退化成只有名字，而且版本表里看只是一次普通保存 —— 所以在写版本前就 422。
_ASSET_MUST_KEEP: dict[str, tuple[tuple[str, ...], ...]] = {
    "asset_profile": (("desc", "locked_prompt"),),
    "asset_state": (("locked_prompt",),),
}

#: 体积上限（契约 A.2：普通 64 KiB、剧本 256 KiB）
MAX_CONTENT_BYTES = 64 * 1024
MAX_SCRIPT_BYTES = 256 * 1024

_SOURCE_VALUES = ("ai", "human", "rollback")


class ContentError(Exception):
    """内容编辑类错误基类（路由层映射 HTTP 状态码）。"""

    code = "CONTENT_ERROR"
    status = 400


class ContentVersionConflict(ContentError):
    """版本冲突（409）。"""

    code = "CONTENT_VERSION_CONFLICT"
    status = 409

    def __init__(self, current_version: int, current_hash: str,
                 current_updated_at: str | None = None) -> None:
        self.current_version = int(current_version)
        self.current_hash = current_hash
        self.current_updated_at = current_updated_at
        super().__init__("内容已被其他修改更新，请刷新后重试")


class ContentVersionRequired(ContentError):
    """缺 expected_version/If-Match（422）。"""

    code = "CONTENT_VERSION_REQUIRED"
    status = 422


class ContentLocked(ContentError):
    """人工锁定后 AI 想覆盖（409）。"""

    code = "CONTENT_LOCKED"
    status = 409

    def __init__(self, current_version: int) -> None:
        self.current_version = int(current_version)
        super().__init__("该内容已被人工锁定，自动重跑会覆盖人工稿；请显式 force_rewrite=true 或先解锁")


class ContentNotFound(ContentError):
    code = "CONTENT_NOT_FOUND"
    status = 404


class ContentInvalid(ContentError):
    code = "CONTENT_INVALID"
    status = 422

    def __init__(self, message: str) -> None:
        super().__init__(message)


class ContentTooLarge(ContentError):
    code = "CONTENT_TOO_LARGE"
    status = 413


# ---------------------------------------------------------------------------
# 规范化 / hash / ETag
# ---------------------------------------------------------------------------

def canonical_json(content: dict) -> str:
    return json.dumps(content, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))


def content_hash(content: dict) -> str:
    return "sha256:" + hashlib.sha256(canonical_json(content).encode("utf-8")).hexdigest()


def make_etag(version: int, digest: str) -> str:
    return f'"v{int(version)}-{digest.replace("sha256:", "")[:8]}"'


def validate_content(target_type: str, content: Any) -> dict:
    """校验必需键与体积；返回原对象（多余键原样保留）。"""
    if target_type not in TARGET_TYPES:
        raise ContentInvalid(f"未知 target_type：{target_type}")
    if not isinstance(content, dict):
        raise ContentInvalid("content 必须是对象")
    missing = [k for k in REQUIRED_KEYS[target_type] if k not in content]
    if missing:
        raise ContentInvalid(
            f"{target_type} 缺少必需键：{', '.join(missing)}"
        )
    raw = canonical_json(content).encode("utf-8")
    limit = MAX_SCRIPT_BYTES if target_type == "episode_script" else MAX_CONTENT_BYTES
    if len(raw) > limit:
        raise ContentTooLarge(
            f"content 体积 {len(raw)} 字节超过上限 {limit}（{target_type}）"
        )
    return content


def _iso(value) -> str | None:
    """统一时间输出：原始 SQL 读回可能是 str 也可能是 datetime。"""
    if value is None:
        return None
    return value.isoformat(sep=" ", timespec="seconds") if hasattr(value, "isoformat") else str(value)


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


# ---------------------------------------------------------------------------
# 幂等建表/补列（表结构最终归 P0；这里只保证本模块能独立跑起来）
# ---------------------------------------------------------------------------

_SCHEMA_READY: set[str] = set()

_CONTENT_VERSION_DDL = """
CREATE TABLE IF NOT EXISTS drama_content_version (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    drama_id VARCHAR(64) NOT NULL,
    target_type VARCHAR(32) NOT NULL,
    target_id VARCHAR(64) NOT NULL,
    version INTEGER NOT NULL,
    content_json TEXT NOT NULL,
    content_hash VARCHAR(64) NOT NULL,
    source VARCHAR(16) NOT NULL,
    base_version INTEGER,
    task_id VARCHAR(64),
    edit_note VARCHAR(512),
    actor_user_id INTEGER,
    locked BOOLEAN NOT NULL DEFAULT 0,
    created_at DATETIME NOT NULL
)
"""

_INVALIDATION_DDL = """
CREATE TABLE IF NOT EXISTS drama_content_invalidation (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    drama_id VARCHAR(64) NOT NULL,
    source_version_id INTEGER NOT NULL,
    source_target_type VARCHAR(32) NOT NULL,
    source_target_id VARCHAR(64) NOT NULL,
    affected_episode_ids_json TEXT NOT NULL,
    affected_shot_ids_json TEXT NOT NULL,
    status VARCHAR(16) NOT NULL DEFAULT 'pending',
    decision_note VARCHAR(512),
    decided_by_user_id INTEGER,
    created_at DATETIME NOT NULL,
    decided_at DATETIME
)
"""

_INDEXES = (
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_drama_content_version "
    "ON drama_content_version (drama_id, target_type, target_id, version)",
    "CREATE INDEX IF NOT EXISTS ix_drama_content_version_target "
    "ON drama_content_version (drama_id, target_type, target_id, version)",
    "CREATE INDEX IF NOT EXISTS ix_drama_content_version_drama "
    "ON drama_content_version (drama_id)",
    "CREATE INDEX IF NOT EXISTS ix_drama_content_invalidation_drama_status "
    "ON drama_content_invalidation (drama_id, status)",
)

_EXTRA_COLUMNS = (
    ("drama_shots", "image_prompt_override", "TEXT"),
    ("drama_shots", "video_prompt_override", "TEXT"),
    ("drama_episodes", "content_stale_json", "TEXT DEFAULT '{}'"),
    ("drama_episodes", "quality_retry_count", "INTEGER DEFAULT 0"),
)


async def ensure_content_schema(conn=None) -> None:
    """幂等补齐本模块依赖的表/列（P0 建好后这里是空操作）。"""
    from ...db.session import get_engine

    engine = get_engine()
    key = str(engine.url)
    if key in _SCHEMA_READY:
        return
    async with engine.begin() as bind:
        for ddl in (_CONTENT_VERSION_DDL, _INVALIDATION_DDL, *_INDEXES):
            await bind.execute(text(ddl))
        for table, column, coltype in _EXTRA_COLUMNS:
            rows = (await bind.execute(text(f"PRAGMA table_info({table})"))).fetchall()
            if not rows:
                # 业务表还没建（init_db 尚未跑）：交给 create_all，不在此处硬 ALTER
                continue
            names = {r[1] for r in rows}
            if column not in names:
                await bind.execute(
                    text(f"ALTER TABLE {table} ADD COLUMN {column} {coltype}")
                )
    _SCHEMA_READY.add(key)


# ---------------------------------------------------------------------------
# 读：当前版本 / 版本列表 / 某一版
# ---------------------------------------------------------------------------

async def current_version_row(s, drama_id: str, target_type: str,
                              target_id: str):
    """当前版本行（同对象 MAX(version)）；无版本返回 None。"""
    return (await s.execute(
        text(
            "SELECT * FROM drama_content_version WHERE drama_id=:d AND "
            "target_type=:t AND target_id=:i ORDER BY version DESC LIMIT 1"
        ),
        {"d": drama_id, "t": target_type, "i": str(target_id)},
    )).mappings().first()


def _row_public(row) -> dict:
    content = json.loads(row["content_json"]) if row else {}
    return {
        "version": int(row["version"]) if row else 0,
        "content": content,
        "content_hash": row["content_hash"] if row else "",
        "source": row["source"] if row else "",
        "locked": bool(row["locked"]) if row else False,
        "etag": make_etag(int(row["version"]), row["content_hash"]) if row else '"v0-"',
        "created_at": _iso(row.get("created_at") if row else None),
        "edit_note": row["edit_note"] if row else None,
        "base_version": row["base_version"] if row else None,
        "task_id": row["task_id"] if row else None,
    }


async def get_current(s, drama_id: str, target_type: str, target_id: str) -> dict:
    """当前内容快照 + ETag。没有版本时从业务表现算一份（不落库）。"""
    if target_type not in TARGET_TYPES:
        raise ContentInvalid(f"未知 target_type：{target_type}")
    row = await current_version_row(s, drama_id, target_type, target_id)
    if row is not None:
        return _row_public(row)
    content = await read_business_content(s, drama_id, target_type, target_id)
    digest = content_hash(content)
    return {
        "version": 0, "content": content, "content_hash": digest, "source": "",
        "locked": False, "etag": '"v0-"', "created_at": None,
        "edit_note": None, "base_version": None, "task_id": None,
    }


async def list_versions(s, drama_id: str, target_type: str, target_id: str,
                        *, page: int = 1, page_size: int = 20) -> dict:
    page = max(1, int(page))
    page_size = max(1, min(100, int(page_size)))
    total = await s.scalar(
        text(
            "SELECT COUNT(*) FROM drama_content_version WHERE drama_id=:d AND "
            "target_type=:t AND target_id=:i"
        ),
        {"d": drama_id, "t": target_type, "i": str(target_id)},
    )
    rows = (await s.execute(
        text(
            "SELECT id, version, content_hash, source, base_version, task_id, "
            "edit_note, actor_user_id, locked, created_at FROM drama_content_version "
            "WHERE drama_id=:d AND target_type=:t AND target_id=:i "
            "ORDER BY version DESC LIMIT :lim OFFSET :off"
        ),
        {"d": drama_id, "t": target_type, "i": str(target_id),
         "lim": page_size, "off": (page - 1) * page_size},
    )).mappings().all()
    items = []
    for r in rows:
        items.append({
            "version": int(r["version"]),
            "content_hash": r["content_hash"],
            "source": r["source"],
            "base_version": r["base_version"],
            "task_id": r["task_id"],
            "edit_note": r["edit_note"],
            "actor_user_id": r["actor_user_id"],
            "locked": bool(r["locked"]),
            "created_at": _iso(r["created_at"]),
        })
    return {"total": int(total or 0), "page": page, "page_size": page_size,
            "items": items}


async def get_version(s, drama_id: str, target_type: str, target_id: str,
                      version: int) -> dict:
    row = (await s.execute(
        text(
            "SELECT * FROM drama_content_version WHERE drama_id=:d AND "
            "target_type=:t AND target_id=:i AND version=:v"
        ),
        {"d": drama_id, "t": target_type, "i": str(target_id), "v": int(version)},
    )).mappings().first()
    if row is None:
        raise ContentNotFound(f"版本不存在：{target_type}/{target_id}@{version}")
    return _row_public(row)


# ---------------------------------------------------------------------------
# 业务表读写（七类内容统一入口）
# ---------------------------------------------------------------------------

async def read_business_content(s, drama_id: str, target_type: str,
                                target_id: str) -> dict:
    """直接从业务表读当前内容快照（无版本表时用于首次 GET）。"""
    from .util import jload

    if target_type == "project_outline":
        from ...db.models import DramaProject
        p = await s.get(DramaProject, target_id)
        if p is None or p.id != drama_id and str(p.id) != str(drama_id):
            if p is None:
                raise ContentNotFound("项目不存在")
        data = jload(p.outline_json, {}) or {}
        return {
            "title": p.title, "logline": p.logline, "theme": p.theme,
            "hook": p.hook,
            "synopsis": data.get("synopsis", ""),
            "selling_points": data.get("selling_points", []),
            "protagonist": data.get("protagonist", ""),
            "antagonist_force": data.get("antagonist_force", ""),
            "genre_taste": data.get("genre_taste", ""),
        }

    if target_type == "asset_profile":
        from ...db.models import DramaAsset
        a = await s.get(DramaAsset, int(target_id))
        if a is None:
            raise ContentNotFound("资产不存在")
        return {
            "name": a.name, "kind": a.kind,
            "profile": jload(a.profile_json, {}) or {},
            "desc": jload(a.desc_json, {}) or {},
            "role_type": a.role_type, "drama_function": a.drama_function,
            "gender": a.gender,
            "voice": {"voice_id": a.voice_id, "speed": a.voice_speed,
                      "pitch": a.voice_pitch},
        }

    if target_type == "asset_state":
        # W210：target_id 是**状态主键**，不能再按资产 id 先查一轮（同号会误判 404）
        from ...db.models import DramaAssetState
        st = await s.get(DramaAssetState, int(target_id))
        if st is None:
            raise ContentNotFound("角色状态不存在")
        return {"label": st.label, "locked_prompt": st.locked_prompt,
                "overrides": jload(st.overrides_json, {}) or {}}

    if target_type == "volume_outline":
        from ...db.models import DramaVolume
        v = await s.get(DramaVolume, str(target_id))
        if v is None:
            raise ContentNotFound("卷不存在")
        return {"title": v.title or "", "summary": v.summary or ""}

    if target_type == "episode_outline":
        from ...db.models import DramaEpisode
        ep = await s.get(DramaEpisode, target_id)
        if ep is None:
            raise ContentNotFound("集不存在")
        return {"title": ep.title or "", "logline": ep.logline or "",
                "outline": jload(ep.outline_json, {}) or {}}

    if target_type == "episode_script":
        from ...db.models import DramaEpisode
        ep = await s.get(DramaEpisode, target_id)
        if ep is None:
            raise ContentNotFound("集不存在")
        # W304：scenes_json 可能是 v2 包装（scenes + snapshot），版本内容只存 scenes 数组
        return {"script": jload(ep.script_json, {}) or {},
                "scenes": scenes_mod.load_scenes(ep.scenes_json)}

    if target_type == "shot_prompts":
        from ...db.models import DramaShot
        shot = await s.get(DramaShot, int(target_id))
        if shot is None:
            raise ContentNotFound("分镜不存在")
        img_ov, vid_ov = await load_prompt_overrides(s, int(target_id))
        return {"image_prompt": img_ov or (shot.image_prompt or ""),
                "video_prompt": vid_ov or (shot.video_prompt or "")}

    raise ContentInvalid(f"未知 target_type：{target_type}")


async def _existing_tables(s) -> set[str]:
    """当前库已建的表名（内容版本表由本模块幂等创建，旧库/测试库可能还没有）。"""
    from sqlalchemy import inspect

    return set(await s.run_sync(
        lambda sync_s: set(inspect(sync_s.connection()).get_table_names())))


async def purge_target_versions(
    s, *, drama_id: str, target_type: str, target_ids: list[int] | tuple[int, ...],
) -> int:
    """删除某些对象的全部内容版本（对象将被删/被整批替换时调用，防 id 复用后串历史）。

    `drama_content_version.target_id` 是字符串；分镜整批重建会**复用自增 id**，
    不清理会让新镜读到旧镜的提示词版本历史。返回删除条数。
    """
    ids = [str(int(x)) for x in (target_ids or [])]
    if not ids or "drama_content_version" not in await _existing_tables(s):
        return 0
    placeholders = ",".join(f":i{n}" for n in range(len(ids)))
    params = {"d": str(drama_id), "t": str(target_type)}
    params.update({f"i{n}": v for n, v in enumerate(ids)})
    result = await s.execute(
        text("DELETE FROM drama_content_version WHERE drama_id=:d "
             f"AND target_type=:t AND target_id IN ({placeholders})"),
        params,
    )
    return int(result.rowcount or 0)


async def load_prompt_overrides_bulk(
    s, shot_ids: list[int] | tuple[int, ...] | set[int],
) -> dict[int, tuple[str, str]]:
    """一次读多镜 override：{shot_id: (image_override, video_override)}（列缺失返回 {}）。"""
    ids = sorted({int(x) for x in (shot_ids or [])})
    if not ids:
        return {}
    placeholders = ",".join(str(x) for x in ids)  # 已强制 int，无注入面
    try:
        rows = (await s.execute(
            text("SELECT id, image_prompt_override, video_prompt_override "
                 f"FROM drama_shots WHERE id IN ({placeholders})"),
        )).mappings().all()
    except Exception:  # noqa: BLE001 列不存在时按无 override 处理
        return {}
    return {
        int(r["id"]): (r["image_prompt_override"] or "",
                       r["video_prompt_override"] or "")
        for r in rows
    }


async def write_prompt_overrides(
    s, *, shot_id: int, image_prompt: str | None, video_prompt: str | None,
) -> tuple[str, str]:
    """写人工 override 两列（空串 = 清除，回到 AI 稿）+ 按契约 A.3-3 把 ready 产物标 stale。

    只影响该镜的**下次生成**，不会触发任何自动重跑。
    """
    img = str(image_prompt or "").strip()
    vid = str(video_prompt or "").strip()
    await s.execute(
        text("UPDATE drama_shots SET image_prompt_override=:i, "
             "video_prompt_override=:v WHERE id=:id"),
        {"i": img or None, "v": vid or None, "id": int(shot_id)},
    )
    await mark_shot_prompts_stale(s, int(shot_id))
    return img, vid


async def mark_shot_prompts_stale(s, shot_id: int) -> None:
    """契约 A.3-3：人工改提示词后，ready 的图/视频置 stale（不删产物、不自动重跑）。"""
    await _mark_shot_prompts_stale(s, shot_id)


async def load_prompt_overrides(s, shot_id: int) -> tuple[str, str]:
    """读人工 override（列可能尚未建：返回空串）。"""
    try:
        row = (await s.execute(
            text("SELECT image_prompt_override, video_prompt_override "
                 "FROM drama_shots WHERE id=:i"),
            {"i": int(shot_id)},
        )).mappings().first()
    except Exception:  # noqa: BLE001  列不存在时按无 override 处理
        return "", ""
    if row is None:
        return "", ""
    return (row["image_prompt_override"] or "", row["video_prompt_override"] or "")


async def write_business_content(s, drama_id: str, target_type: str,
                                 target_id: str, content: dict) -> None:
    """把快照写回业务表（七类统一）。多余键按契约保留在 JSON 里。"""
    from .util import jdump, jload

    if target_type == "project_outline":
        from ...db.models import DramaProject
        p = await s.get(DramaProject, target_id)
        if p is None:
            raise ContentNotFound("项目不存在")
        data = json.loads(p.outline_json or "{}") if p.outline_json else {}
        if not isinstance(data, dict):
            data = {}
        for key in ("synopsis", "selling_points", "protagonist",
                    "antagonist_force", "genre_taste"):
            if key in content:
                data[key] = content[key]
        # 未知键原样保留（契约 A.4）
        for key, value in content.items():
            if key in ("title", "logline", "theme", "hook"):
                continue
            data.setdefault(key, value)
        p.outline_json = jdump(data)
        if "title" in content:
            p.title = str(content["title"])[:256]
        if "logline" in content:
            p.logline = str(content["logline"])[:512]
        if "theme" in content:
            p.theme = str(content["theme"])
        if "hook" in content:
            p.hook = str(content["hook"])[:1024]
        p.updated_at = _utcnow()
        return

    if target_type == "asset_profile":
        from ...db.models import DramaAsset
        a = await s.get(DramaAsset, int(target_id))
        if a is None:
            raise ContentNotFound("资产不存在")
        if "name" in content:
            a.name = str(content["name"])[:128]
        profile = content.get("profile") or {}
        if isinstance(profile, dict):
            old_profile = jload(a.profile_json, {}) or {}
            if not isinstance(old_profile, dict):
                old_profile = {}
            # W231：技术键由服务端维护——前端把技术键隐藏/不提交时不能让它们丢；
            # 用户改过的键自动进 `_locked_by_user`（AI 重跑跳过），与旧 PATCH 语义一致。
            merged = {k: v for k, v in old_profile.items()
                      if str(k).startswith("_")}
            changed: list[str] = []
            for key, value in profile.items():
                if str(key).startswith("_"):
                    continue
                merged[key] = value
                if old_profile.get(key) != value:
                    changed.append(str(key))
            locked = {str(x) for x in (old_profile.get("_locked_by_user") or [])
                      if isinstance(x, str)}
            locked |= set(changed)
            if isinstance(profile.get("_locked_by_user"), list):
                locked |= {str(x) for x in profile["_locked_by_user"]
                           if isinstance(x, str)}
            locked |= {k for k in ("role_type", "drama_function", "gender")
                       if k in content}
            merged["_locked_by_user"] = sorted(locked)
            if old_profile.get("_sources") is not None:
                merged["_sources"] = old_profile["_sources"]
            a.profile_json = jdump(merged)
        desc = content.get("desc") or {}
        if isinstance(desc, dict):
            # desc 同理：只保留服务端技术键（`_` 前缀），用户键整块替换
            old_desc = jload(a.desc_json, {}) or {}
            if isinstance(old_desc, dict):
                desc = {**{k: v for k, v in old_desc.items()
                           if str(k).startswith("_")}, **desc}
            a.desc_json = jdump(desc)
        else:
            a.desc_json = jdump(desc)
        if "role_type" in content:
            a.role_type = content["role_type"]
        if "drama_function" in content:
            a.drama_function = content["drama_function"]
        if "gender" in content:
            a.gender = content["gender"]
        voice = content.get("voice") or {}
        if isinstance(voice, dict):
            if "voice_id" in voice:
                a.voice_id = voice["voice_id"]
            if "speed" in voice:
                a.voice_speed = voice["speed"]
            if "pitch" in voice:
                a.voice_pitch = voice["pitch"]
        a.updated_at = _utcnow()
        return

    if target_type == "asset_state":
        from ...db.models import DramaAssetState
        st = await s.get(DramaAssetState, int(target_id))
        if st is None:
            raise ContentNotFound("角色状态不存在")
        if "label" in content:
            st.label = content["label"]
        if "locked_prompt" in content:
            st.locked_prompt = content["locked_prompt"]
        if "overrides" in content:
            st.overrides_json = jdump(content["overrides"] or {})
        return

    if target_type == "volume_outline":
        from ...db.models import DramaVolume
        v = await s.get(DramaVolume, str(target_id))
        if v is None:
            raise ContentNotFound("卷不存在")
        if "title" in content:
            v.title = str(content["title"])[:128]
        if "summary" in content:
            v.summary = str(content["summary"])
        v.updated_at = _utcnow()
        return

    if target_type == "episode_outline":
        from ...db.models import DramaEpisode
        ep = await s.get(DramaEpisode, target_id)
        if ep is None:
            raise ContentNotFound("集不存在")
        if "title" in content:
            ep.title = str(content["title"])[:128]
        if "logline" in content:
            ep.logline = str(content["logline"])
        if "outline" in content:
            ep.outline_json = jdump(content["outline"] or {})
        ep.updated_at = _utcnow()
        return

    if target_type == "episode_script":
        from ...db.models import DramaEpisode
        ep = await s.get(DramaEpisode, target_id)
        if ep is None:
            raise ContentNotFound("集不存在")
        scenes = content.get("scenes")
        if not isinstance(scenes, list) or not scenes:
            raise ContentInvalid("episode_script.scenes 至少要 1 项")
        ep.script_json = jdump(content.get("script") or {})
        # W304：回滚/人工改剧本后旧的生成时快照不再适用（不重建、不保留），
        # 写成无快照的 v2 包装 → 对账跳过（宁可不判，不误判）
        ep.scenes_json = scenes_mod.dump_scenes(scenes, None)
        ep.updated_at = _utcnow()
        # 契约 A.4：人工改剧本 → continuity_stale
        await _mark_continuity_stale(s, episode_id=target_id, drama_id=drama_id)
        return

    if target_type == "shot_prompts":
        image_prompt = str(content.get("image_prompt") or "")
        video_prompt = str(content.get("video_prompt") or "")
        # 只写 override；空串 = 回到 AI 稿
        await s.execute(
            text("UPDATE drama_shots SET image_prompt_override=:i, "
                 "video_prompt_override=:v WHERE id=:id"),
            {"i": image_prompt or None, "v": video_prompt or None,
             "id": int(target_id)},
        )
        await _mark_shot_prompts_stale(s, int(target_id))
        return

    raise ContentInvalid(f"未知 target_type：{target_type}")


async def _mark_shot_prompts_stale(s, shot_id: int) -> None:
    """契约 A.3-3：人工改提示词后，ready 的图/视频置 stale（不删产物）。"""
    from ...db.models import DramaShot
    shot = await s.get(DramaShot, shot_id)
    if shot is None:
        return
    changed = False
    if shot.image_status == "ready":
        shot.image_status = "stale"
        changed = True
    if shot.video_status in ("ready", "dialogue_warn"):
        shot.video_status = "stale"
        changed = True
    if changed:
        shot.updated_at = _utcnow()


async def _mark_continuity_stale(s, *, episode_id: str, drama_id: str) -> None:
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
    data["continuity_stale"] = True
    data["marked_at"] = _utcnow().isoformat(sep=" ", timespec="seconds")
    ep.content_stale_json = json.dumps(data, ensure_ascii=False)
    ep.updated_at = _utcnow()


# ---------------------------------------------------------------------------
# 写版本（唯一入口）
# ---------------------------------------------------------------------------

def _dig(content: dict, path: tuple[str, ...]):
    value = content
    for key in path:
        value = value.get(key) if isinstance(value, dict) else None
    return value


async def validate_no_field_loss(
    s, *, drama_id: str, target_type: str, target_id: str, content: dict,
) -> None:
    """W231 防御：content 在这些 target_type 上是**整块替换**，缺键即丢。

    当前业务内容里 `desc.locked_prompt`（资产）或 `locked_prompt`（状态）非空时，
    提交内容里对应字段缺失或为空 → `ContentInvalid`（422），错误信息点名缺哪个键，
    避免前端只提交部分字段时静默清空出图文字锚。
    """
    rules = _ASSET_MUST_KEEP.get(target_type)
    if not rules:
        return
    try:
        current = await read_business_content(s, drama_id, target_type, str(target_id))
    except ContentNotFound:
        return
    for path in rules:
        old = _dig(current, path)
        if not str(old or "").strip():
            continue
        new = _dig(content, path)
        if not str(new or "").strip():
            field = ".".join(path)
            raise ContentInvalid(
                f"{target_type} 的 {field} 会被清空：content 是整块替换、缺键即丢，"
                f"请提交完整对象（保留 {field}）后重试"
            )


async def append_content_version(
    s, *, drama_id: str, target_type: str, target_id: str, content: dict,
    source: str, expected_version: int | None = None,
    base_version: int | None = None, task_id: str | None = None,
    edit_note: str | None = None, actor_user_id: int | None = None,
    locked: bool | None = None, force_rewrite: bool = False,
    write_business: bool = True,
) -> dict:
    """追加一个内容版本（同事务内写业务表）。返回版本摘要。

    幂等：新快照 hash 与当前版本相同 → 直接返回当前版本，不插入。
    锁定：source=ai 且当前版本 locked → ContentLocked（除非 force_rewrite）。
    """
    if source not in _SOURCE_VALUES:
        raise ContentInvalid(f"未知 source：{source}")
    validate_content(target_type, content)
    if write_business and source == "human":
        # 只对**人工保存**防丢键：AI 落库是「读现状再记版本」；
        # 回滚是用户显式选择某个历史版本（哪怕那版没有 locked_prompt），不能被同一条规则挡住。
        await validate_no_field_loss(
            s, drama_id=drama_id, target_type=target_type,
            target_id=str(target_id), content=content,
        )
    digest = content_hash(content)

    cur = await current_version_row(s, drama_id, target_type, str(target_id))
    cur_version = int(cur["version"]) if cur else 0
    if expected_version is not None and int(expected_version) != cur_version:
        raise ContentVersionConflict(
            cur_version, cur["content_hash"] if cur else "",
            _iso(cur.get("created_at") if cur else None),
        )
    if cur is not None and str(cur["content_hash"]) == digest:
        # 幂等：AI 每次生成都算一遍 hash，同内容不涨版本
        return {**_row_public(cur), "created": False}

    if source == "ai" and cur is not None and bool(cur["locked"]) and not force_rewrite:
        raise ContentLocked(cur_version)

    new_version = cur_version + 1
    if locked is None:
        locked = source == "human"
    try:
        await s.execute(
            text(
                "INSERT INTO drama_content_version (drama_id, target_type, "
                "target_id, version, content_json, content_hash, source, "
                "base_version, task_id, edit_note, actor_user_id, locked, created_at) "
                "VALUES (:d, :t, :i, :v, :c, :h, :src, :bv, :tid, :note, :uid, "
                ":locked, :now)"
            ),
            {
                "d": drama_id, "t": target_type, "i": str(target_id),
                "v": new_version, "c": canonical_json(content), "h": digest,
                "src": source, "bv": base_version, "tid": task_id,
                "note": (edit_note or None), "uid": actor_user_id,
                "locked": 1 if locked else 0, "now": _utcnow(),
            },
        )
    except OperationalError as e:
        # 表还没建（P0 未落/测试库未 ensure）：不能因此拖垮生成，降级为「不落版本」
        if "no such table" in str(e).lower():
            logger.warning(
                "[drama.content] 版本表缺失，跳过版本写入 %s/%s：%s",
                target_type, target_id, e,
            )
            return None
        raise
    except IntegrityError as e:
        # 并发双写：唯一约束兜底 → 409
        latest = await current_version_row(s, drama_id, target_type, str(target_id))
        raise ContentVersionConflict(
            int(latest["version"]) if latest else cur_version,
            latest["content_hash"] if latest else "",
        ) from e

    if write_business:
        await write_business_content(
            s, drama_id, target_type, str(target_id), content,
        )

    row = await current_version_row(s, drama_id, target_type, str(target_id))
    logger.info(
        "[drama.content] version appended drama=%s %s/%s v=%d source=%s locked=%s",
        drama_id[:8], target_type, target_id, new_version, source, locked,
    )
    return {**_row_public(row), "created": True}


async def rollback_content(
    s, *, drama_id: str, target_type: str, target_id: str, to_version: int,
    expected_version: int, actor_user_id: int | None = None,
    edit_note: str | None = None,
) -> dict:
    """回滚：读取旧版本 → 以 source=rollback 追加新版本（不删历史）。"""
    target = await get_version(s, drama_id, target_type, str(target_id), to_version)
    return await append_content_version(
        s, drama_id=drama_id, target_type=target_type, target_id=str(target_id),
        content=target["content"], source="rollback",
        expected_version=expected_version, base_version=int(to_version),
        edit_note=edit_note, actor_user_id=actor_user_id, locked=True,
    )


async def record_ai_content(
    s, *, drama_id: str, target_type: str, target_id: str,
    task_id: str | None = None,
) -> dict | None:
    """AI 落库后把「业务表当前状态」记一个版本（source=ai，同 hash 幂等）。

    供 outline/volumes/script 等持久化点在同一事务里调用；业务字段已在
    调用方写好，这里 `write_business=False`，只做审计与锁定判断。
    人工已锁定时抛 ContentLocked（契约 B.5：自动重跑不得覆盖人工稿）。
    """
    try:
        content = await read_business_content(s, drama_id, target_type, str(target_id))
    except ContentNotFound:
        return None
    result = await append_content_version(
        s, drama_id=drama_id, target_type=target_type, target_id=str(target_id),
        content=content, source="ai", task_id=task_id,
        locked=False, write_business=False,
    )
    # W218：AI 落库与人工保存走**同一条**失效收敛通道（content_invalidation.on_content_saved）。
    # 只对「内容确实变化」的写入建失效；同 hash 幂等（created=False）不重复记。
    # 首次生成（本对象无历史版本且受影响集尚无已完成下游）不建 pending，
    # 否则整季刚由 AI 写完时页面会把全部内容标成「待重生成」；重写则一定建失效。
    if result and result.get("created"):
        try:
            from . import content_invalidation as invalidation_mod

            has_prior = int(result.get("version") or 1) > 1
            if has_prior or await invalidation_mod.downstream_has_products(
                s, drama_id, target_type, str(target_id)
            ):
                await invalidation_mod.on_content_saved(
                    s, drama_id=drama_id, target_type=target_type,
                    target_id=str(target_id),
                    version_id=int(result.get("version") or 0),
                )
        except Exception as e:  # noqa: BLE001 - 失效登记失败不能拖垮 AI 落库
            logger.warning(
                "[drama.content] AI 落库后失效登记失败 %s/%s: %s: %s",
                target_type, target_id, type(e).__name__, e,
            )
    return result
