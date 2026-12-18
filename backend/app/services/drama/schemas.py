"""五层剧本结构的 Pydantic 模型与校验（§8.1.7）。

命名与落库键保持一致：① OutlineLayer / ② CharacterSpec / ③ SceneSpec /
④ PropSpec → `OutlineResult`；⑤ → `ScriptResult`（分场 + 逐镜）。
校验失败一律抛 ValueError（由生成层重试，不静默跳过、不落半成品）。
"""
from __future__ import annotations

import re

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_validator, model_validator

from ...core.config import settings
from .prompts import CAMERA_MAP, EMOTION_MAP, SHOT_SIZES

EMOTIONS = tuple(EMOTION_MAP.keys())
CAMERA_MOVES = tuple(CAMERA_MAP.keys())
ROLE_TYPES = ("protagonist", "antagonist", "supporting", "functional")
SCENE_TYPES = ("interior", "exterior")
PROP_TYPES = ("key", "ambience")
GENDERS = ("male", "female", "unknown")
CREATION_MODES = ("original", "adaptation")
#: W350：beats 单项字数上限。规则 18 要求每拍写「谁/因为什么/做了什么/结果」，
#: 60 字与内容要求互相打架（W349 最高频失败）；放宽到 120 字，超限要求拆成两拍。
BEAT_MAX_CHARS = 120

_SCENE_NO_RE = re.compile(r"^\d+-\d+$")


def _text(value: str, name: str, *, required: bool = True, max_len: int | None = None,
          min_len: int = 0) -> str:
    v = (value or "").strip()
    if required and not v:
        raise ValueError(f"{name} 不能为空")
    if max_len is not None and len(v) > max_len:
        raise ValueError(f"{name} 超过长度上限 {max_len} 字（当前 {len(v)} 字）")
    if v and min_len and len(v) < min_len:
        raise ValueError(f"{name} 需至少 {min_len} 字（当前 {len(v)} 字）")
    return v


def _enum(value: str, name: str, allowed: tuple[str, ...]) -> str:
    v = (value or "").strip()
    if v not in allowed:
        raise ValueError(f"{name} 非法：{v or '（空）'}，只能是 {'/'.join(allowed)}")
    return v


def _episodes(value: list[int], name: str) -> list[int]:
    out: list[int] = []
    for i, x in enumerate(value or []):
        try:
            n = int(x)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{name} 第 {i + 1} 项不是整数：{x!r}") from exc
        if n < 1:
            raise ValueError(f"{name} 第 {i + 1} 项必须 ≥1：{n}")
        out.append(n)
    return out


# ---------------------------------------------------------------------------
# ① 故事大纲
# ---------------------------------------------------------------------------

class OutlineLayer(BaseModel):
    synopsis: str = ""
    selling_points: list[str] = Field(default_factory=list)
    protagonist: str = ""
    antagonist_force: str = ""
    genre_taste: str = ""
    creation_mode: str = ""
    source_note: str = ""

    @field_validator("synopsis")
    @classmethod
    def _v_synopsis(cls, v: str) -> str:
        return _text(v, "synopsis", max_len=800)

    @field_validator("selling_points")
    @classmethod
    def _v_selling_points(cls, v: list[str]) -> list[str]:
        items = [_text(x, "selling_points 单项") for x in (v or [])]
        if not 2 <= len(items) <= 5:
            raise ValueError(f"selling_points 需 2–5 条（当前 {len(items)} 条）")
        for item in items:
            if len(item) > 40:
                raise ValueError(f"selling_points 单项超过 40 字：{item[:20]}…")
        return items

    @field_validator("protagonist")
    @classmethod
    def _v_protagonist(cls, v: str) -> str:
        return _text(v, "protagonist", max_len=80)

    @field_validator("antagonist_force")
    @classmethod
    def _v_antagonist(cls, v: str) -> str:
        return _text(v, "antagonist_force", max_len=80)

    @field_validator("genre_taste")
    @classmethod
    def _v_genre_taste(cls, v: str) -> str:
        return _text(v, "genre_taste", max_len=120)

    @field_validator("creation_mode")
    @classmethod
    def _v_creation_mode(cls, v: str) -> str:
        return _enum(v, "creation_mode", CREATION_MODES)

    @field_validator("source_note")
    @classmethod
    def _v_source_note(cls, v: str) -> str:
        return _text(v, "source_note", required=False, max_len=200)


# ---------------------------------------------------------------------------
# ② 人物小传
# ---------------------------------------------------------------------------

class CharacterSpec(BaseModel):
    name: str = ""
    role_type: str = ""
    gender: str = "unknown"
    profile: str = ""
    drama_function: str = ""
    tags: list[str] = Field(default_factory=list)
    speech_style: str = ""
    speech_flaw: str = ""
    memory_hook: str = ""
    arc: str = ""
    under_pressure: str = ""
    addressing_rules: str = ""
    first_episode: int = 1
    key_episodes: list[int] = Field(default_factory=list)

    @field_validator("name")
    @classmethod
    def _v_name(cls, v: str) -> str:
        return _text(v, "角色 name", max_len=40)

    @field_validator("role_type")
    @classmethod
    def _v_role_type(cls, v: str) -> str:
        return _enum(v, "role_type", ROLE_TYPES)

    @field_validator("gender")
    @classmethod
    def _v_gender(cls, v: str) -> str:
        return _enum(v or "unknown", "gender", GENDERS)

    @field_validator("profile")
    @classmethod
    def _v_profile(cls, v: str) -> str:
        return _text(v, "profile", max_len=300)

    @field_validator("drama_function")
    @classmethod
    def _v_drama_function(cls, v: str) -> str:
        return _text(v, "drama_function", max_len=120)

    @field_validator("tags")
    @classmethod
    def _v_tags(cls, v: list[str]) -> list[str]:
        items = [_text(x, "tags 单项") for x in (v or [])]
        if len(items) > 6:
            raise ValueError(f"tags 最多 6 个（当前 {len(items)} 个）")
        for item in items:
            if len(item) > 12:
                raise ValueError(f"tags 单项超过 12 字：{item}")
        return items

    @field_validator("speech_style")
    @classmethod
    def _v_speech_style(cls, v: str) -> str:
        return _text(v, "speech_style", max_len=120)

    @field_validator("speech_flaw")
    @classmethod
    def _v_speech_flaw(cls, v: str) -> str:
        return _text(v, "speech_flaw", max_len=80)

    @field_validator("memory_hook")
    @classmethod
    def _v_memory_hook(cls, v: str) -> str:
        return _text(v, "memory_hook", max_len=80, min_len=30)

    @field_validator("arc")
    @classmethod
    def _v_arc(cls, v: str) -> str:
        return _text(v, "arc", max_len=150)

    @field_validator("under_pressure")
    @classmethod
    def _v_under_pressure(cls, v: str) -> str:
        return _text(v, "under_pressure", max_len=100)

    @field_validator("addressing_rules")
    @classmethod
    def _v_addressing_rules(cls, v: str) -> str:
        return _text(v, "addressing_rules", max_len=120)

    @field_validator("first_episode")
    @classmethod
    def _v_first_episode(cls, v: int) -> int:
        n = int(v or 1)
        if n < 1:
            raise ValueError(f"first_episode 必须 ≥1：{n}")
        return n

    @field_validator("key_episodes")
    @classmethod
    def _v_key_episodes(cls, v: list[int]) -> list[int]:
        return _episodes(v, "key_episodes")


# ---------------------------------------------------------------------------
# ③ 场景设计
# ---------------------------------------------------------------------------

class SceneSpec(BaseModel):
    name: str = ""
    scene_type: str = ""
    drama_function: str = ""
    action_constraints: str = ""
    reusable_positions: str = ""
    locked_prompt: str = ""
    first_episode: int = 1
    key_episodes: list[int] = Field(default_factory=list)

    @field_validator("name")
    @classmethod
    def _v_name(cls, v: str) -> str:
        return _text(v, "场景 name", max_len=40)

    @field_validator("scene_type")
    @classmethod
    def _v_scene_type(cls, v: str) -> str:
        return _enum(v, "scene_type", SCENE_TYPES)

    @field_validator("drama_function")
    @classmethod
    def _v_drama_function(cls, v: str) -> str:
        return _text(v, "drama_function", max_len=120)

    @field_validator("action_constraints")
    @classmethod
    def _v_action_constraints(cls, v: str) -> str:
        return _text(v, "action_constraints", max_len=150)

    @field_validator("reusable_positions")
    @classmethod
    def _v_reusable_positions(cls, v: str) -> str:
        return _text(v, "reusable_positions", max_len=150)

    @field_validator("locked_prompt")
    @classmethod
    def _v_locked_prompt(cls, v: str) -> str:
        return _text(v, "locked_prompt", max_len=80, min_len=30)

    @field_validator("first_episode")
    @classmethod
    def _v_first_episode(cls, v: int) -> int:
        n = int(v or 1)
        if n < 1:
            raise ValueError(f"first_episode 必须 ≥1：{n}")
        return n

    @field_validator("key_episodes")
    @classmethod
    def _v_key_episodes(cls, v: list[int]) -> list[int]:
        return _episodes(v, "key_episodes")


# ---------------------------------------------------------------------------
# ④ 道具设计
# ---------------------------------------------------------------------------

class PropSpec(BaseModel):
    name: str = ""
    prop_type: str = ""
    drama_function: str = ""
    usage_boundary: str = ""
    locked_prompt: str = ""
    first_episode: int = 1
    key_episodes: list[int] = Field(default_factory=list)

    @field_validator("name")
    @classmethod
    def _v_name(cls, v: str) -> str:
        return _text(v, "道具 name", max_len=40)

    @field_validator("prop_type")
    @classmethod
    def _v_prop_type(cls, v: str) -> str:
        return _enum(v, "prop_type", PROP_TYPES)

    @field_validator("drama_function")
    @classmethod
    def _v_drama_function(cls, v: str) -> str:
        return _text(v, "drama_function", max_len=120)

    @field_validator("usage_boundary")
    @classmethod
    def _v_usage_boundary(cls, v: str) -> str:
        return _text(v, "usage_boundary", max_len=150)

    @field_validator("locked_prompt")
    @classmethod
    def _v_locked_prompt(cls, v: str) -> str:
        return _text(v, "locked_prompt", max_len=80, min_len=30)

    @field_validator("first_episode")
    @classmethod
    def _v_first_episode(cls, v: int) -> int:
        n = int(v or 1)
        if n < 1:
            raise ValueError(f"first_episode 必须 ≥1：{n}")
        return n

    @field_validator("key_episodes")
    @classmethod
    def _v_key_episodes(cls, v: list[int]) -> list[int]:
        return _episodes(v, "key_episodes")


class OutlineResult(BaseModel):
    outline: OutlineLayer
    characters: list[CharacterSpec] = Field(default_factory=list)
    scenes: list[SceneSpec] = Field(default_factory=list)
    props: list[PropSpec] = Field(default_factory=list)

    @model_validator(mode="after")
    def _v_unique_and_required(self):
        if not self.characters:
            raise ValueError("characters 至少 1 条")
        if not self.scenes:
            raise ValueError("scenes 至少 1 条")
        for label, items in (("角色", self.characters), ("场景", self.scenes),
                             ("道具", self.props)):
            names = [x.name for x in items]
            dup = next((n for n in names if names.count(n) > 1), None)
            if dup:
                raise ValueError(f"同一项目内{label}名唯一（重复：{dup}）")
        return self


# ---------------------------------------------------------------------------
# ⑤ 分集剧本
# ---------------------------------------------------------------------------

class SceneBlock(BaseModel):
    scene_no: str = ""
    scene_asset_id: int = 0
    time: str = ""
    characters: list[int] = Field(default_factory=list)
    content: str = ""

    @field_validator("scene_no")
    @classmethod
    def _v_scene_no(cls, v: str) -> str:
        v = (v or "").strip()
        if not _SCENE_NO_RE.match(v):
            raise ValueError(f"scene_no 格式应为 集号-场序（如 1-1），实际：{v or '（空）'}")
        return v

    @field_validator("time")
    @classmethod
    def _v_time(cls, v: str) -> str:
        return _text(v, "分场 time", max_len=20)

    @field_validator("characters")
    @classmethod
    def _v_characters(cls, v: list[int]) -> list[int]:
        if not v:
            raise ValueError("分场 characters 至少 1 个")
        return [int(x) for x in v]

    @field_validator("content")
    @classmethod
    def _v_content(cls, v: str) -> str:
        return _text(v, "分场 content", max_len=400)


class AssetRefs(BaseModel):
    character_ids: list[int] = Field(default_factory=list)
    scene_ids: list[int] = Field(default_factory=list)
    prop_ids: list[int] = Field(default_factory=list)

    @field_validator("character_ids", "scene_ids", "prop_ids")
    @classmethod
    def _v_ids(cls, v: list[int]) -> list[int]:
        return [int(x) for x in (v or [])]


class ShotLine(BaseModel):
    speaker_asset_id: int = 0  # 0=旁白
    text: str = ""
    emotion: str = "calm"

    @field_validator("speaker_asset_id")
    @classmethod
    def _v_speaker(cls, v: int) -> int:
        return int(v or 0)

    @field_validator("emotion")
    @classmethod
    def _v_emotion(cls, v: str) -> str:
        return _enum(v or "calm", "lines.emotion", EMOTIONS)


class ShotSpec(BaseModel):
    """短镜（导演构思）。镜头语言字段用 LibTV scriptText 的 camelCase 别名。"""

    model_config = ConfigDict(populate_by_name=True)

    idx: int = 1
    scene_no: str | None = None
    scene_desc: str = ""
    asset_ids: list[int] = Field(default_factory=list)
    scene_asset_id: int | None = None
    emotion: str = "calm"
    camera_move: str = "static"
    duration_sec: int = 5
    lines: list[ShotLine] = Field(default_factory=list)
    shot_size: str = Field(default="", alias="shotSize")
    character_action: str = Field(default="", alias="characterAction")
    scene_tags: list[str] = Field(default_factory=list, alias="sceneTags")
    lighting_and_atmosphere: str = Field(default="", alias="lightingAndAtmosphere")
    audio_effects: str = Field(default="", alias="audioEffects")
    # W123 站位与视线：只接受对象（枚举与 id 由 shot_language 编译期校验降级）
    staging: dict = Field(default_factory=dict)
    eyeline: dict = Field(default_factory=dict)

    @field_validator("scene_desc")
    @classmethod
    def _v_scene_desc(cls, v: str) -> str:
        return _text(v, "分镜 scene_desc", max_len=1024)

    @field_validator("scene_no")
    @classmethod
    def _v_scene_no(cls, v: str | None) -> str | None:
        if v is None or not str(v).strip():
            return None
        v = str(v).strip()
        if not _SCENE_NO_RE.match(v):
            raise ValueError(f"分镜 scene_no 格式应为 集号-场序（如 1-1），实际：{v}")
        return v

    @field_validator("asset_ids")
    @classmethod
    def _v_asset_ids(cls, v: list[int]) -> list[int]:
        return [int(x) for x in (v or [])]

    @field_validator("emotion")
    @classmethod
    def _v_emotion(cls, v: str) -> str:
        return _enum(v or "calm", "emotion", EMOTIONS)

    @field_validator("camera_move")
    @classmethod
    def _v_camera_move(cls, v: str) -> str:
        return _enum(v or "static", "camera_move", CAMERA_MOVES)

    @field_validator("shot_size")
    @classmethod
    def _v_shot_size(cls, v: str) -> str:
        value = (v or "").strip()
        if value and value not in SHOT_SIZES:
            raise ValueError(f"shotSize 非法：{value}，只能是 {'/'.join(SHOT_SIZES)}")
        return value

    @field_validator("character_action")
    @classmethod
    def _v_character_action(cls, v: str) -> str:
        return _text(v or "", "characterAction", required=False, max_len=400)

    @field_validator("scene_tags")
    @classmethod
    def _v_scene_tags(cls, v: list[str]) -> list[str]:
        items = [_text(str(x), "sceneTags 单项", max_len=20) for x in (v or []) if str(x).strip()]
        if len(items) > 5:
            raise ValueError(f"sceneTags 最多 5 项（当前 {len(items)} 项）")
        return items

    @field_validator("lighting_and_atmosphere")
    @classmethod
    def _v_lighting(cls, v: str) -> str:
        return _text(v or "", "lightingAndAtmosphere", required=False, max_len=200)

    @field_validator("audio_effects")
    @classmethod
    def _v_audio_effects(cls, v: str) -> str:
        return _text(v or "", "audioEffects", required=False, max_len=200)

    @field_validator("staging", "eyeline")
    @classmethod
    def _v_blocking(cls, v: dict) -> dict:
        """W123/W128：只接受对象；非对象降级为空（由编译器补默认值，不阻断整镜）。

        W128 额外收敛 eyeline 枚举，并**剥掉 LLM 伪造的 hitl 特权**：
        `contactSource=hitl` / `hitl_override` 只能由 API/HITL 写入，模型输出一律
        按 generated 重新推导（编译期还会再校验一次）。
        """
        if not isinstance(v, dict):
            return {}
        out = dict(v)
        if out.get("contactSource") not in (None, "generated"):
            out["contactSource"] = "generated"
        if out.get("contactSource") == "generated" \
                and out.get("cameraContact") == "hitl_override":
            out.pop("cameraContact", None)   # 生成侧不认人工枚举
        directions = {
            "screen_left", "screen_right", "action_target",
            "offscreen_left", "offscreen_right", "none", "camera",
        }
        if out.get("direction") not in directions:
            out.pop("direction", None)
        if out.get("cameraPerspective") not in (
            None, "observer", "character_pov", "audience"):
            out.pop("cameraPerspective", None)
        for key in ("fromAssetId", "toAssetId"):
            if key in out and not isinstance(out[key], (int, type(None))):
                try:
                    out[key] = int(out[key])
                except (TypeError, ValueError):
                    out.pop(key, None)
        return out

    @field_validator("duration_sec")
    @classmethod
    def _v_duration(cls, v: int) -> int:
        n = int(v or 5)
        if not 1 <= n <= 15:
            raise ValueError(f"duration_sec 需在 1–15 秒：{n}")
        return n


class ScriptResult(BaseModel):
    """⑤ 分集剧本：一次 LLM 调用同时产出本集元信息 + 分场正文 + 逐镜分镜。"""
    # 导演增强结果（GVLM/CVLM 归一化后的场级镜头语言）；不进 LLM schema、不落剧本 JSON
    _director: dict = PrivateAttr(default_factory=dict)

    idx: int = 1
    title: str = ""
    target_duration_sec: int = 0
    genre_taste: str = ""
    beats: list[str] = Field(default_factory=list)
    atmosphere: str = ""
    carry_over: str = ""
    hook: str = ""
    asset_refs: AssetRefs = Field(default_factory=AssetRefs)
    synopsis: str = ""
    scenes: list[SceneBlock] = Field(default_factory=list)
    shots: list[ShotSpec] = Field(default_factory=list)
    prev_summary: str = ""

    @field_validator("title")
    @classmethod
    def _v_title(cls, v: str) -> str:
        return _text(v, "title", max_len=60)

    @field_validator("genre_taste")
    @classmethod
    def _v_genre_taste(cls, v: str) -> str:
        return _text(v, "genre_taste", max_len=120)

    @field_validator("beats")
    @classmethod
    def _v_beats(cls, v: list[str]) -> list[str]:
        items = [_text(x, "beats 单项") for x in (v or [])]
        if not 3 <= len(items) <= 12:
            raise ValueError(f"beats 需 3–12 条（当前 {len(items)} 条）")
        for i, item in enumerate(items, 1):
            if len(item) > BEAT_MAX_CHARS:
                raise ValueError(
                    f"beats 第 {i} 条 {len(item)} 字，超过上限 {BEAT_MAX_CHARS} 字"
                    f"（约 {item[:16]}…）：请**拆成两条拍**分别写清动机与结果，"
                    "不得删除「谁/因为什么/做了什么/结果」中的任何一项"
                )
        return items

    @field_validator("atmosphere")
    @classmethod
    def _v_atmosphere(cls, v: str) -> str:
        return _text(v, "atmosphere", max_len=80)

    @field_validator("carry_over")
    @classmethod
    def _v_carry_over(cls, v: str) -> str:
        return _text(v, "carry_over", required=False, max_len=150)

    @field_validator("hook")
    @classmethod
    def _v_hook(cls, v: str) -> str:
        return _text(v, "hook", max_len=150)

    @field_validator("synopsis")
    @classmethod
    def _v_synopsis(cls, v: str) -> str:
        return _text(v, "synopsis", max_len=300)

    @field_validator("scenes")
    @classmethod
    def _v_scenes(cls, v: list[SceneBlock]) -> list[SceneBlock]:
        if not 1 <= len(v) <= 12:
            raise ValueError(f"scenes 需 1–12 场（当前 {len(v)} 场）")
        nos = [s.scene_no for s in v]
        if len(set(nos)) != len(nos):
            raise ValueError(f"scenes 场号重复：{nos}")
        return v

    @field_validator("prev_summary")
    @classmethod
    def _v_prev_summary(cls, v: str) -> str:
        return _text(v, "prev_summary", required=False, max_len=500)


# ---------------------------------------------------------------------------
# 整体校验（落库前）
# ---------------------------------------------------------------------------

def validate_outline_result(result: OutlineResult, project) -> None:
    """用户指定字段保护：creation_mode 必须等于项目推导值（Agent 不得改写）。"""
    expected = "adaptation" if (project.script_source_text or "").strip() else "original"
    actual = (result.outline.creation_mode or "").strip()
    if actual != expected:
        raise ValueError(
            f"creation_mode 与项目不一致（模型 {actual or '（空）'}，项目 {expected}）"
        )


def validate_script_result(
    result: ScriptResult,
    *,
    idx: int,
    duration_target_sec: int,
    max_shots: int,
    character_ids: set[int],
    scene_ids: set[int],
    prop_ids: set[int],
) -> None:
    """⑤ 引用完整性 + 分场/分镜对应 + 用户指定字段保护（§8.1.7）。

    任一不通过抛 ValueError，错误信息带场号 / 镜号 / 具体 id。
    """
    if int(result.idx) != int(idx):
        raise ValueError(f"本集集号不一致（模型 {result.idx}，请求 {idx}）")
    if int(result.target_duration_sec) != int(duration_target_sec):
        raise ValueError(
            f"target_duration_sec 与项目不一致（模型 {result.target_duration_sec}，"
            f"项目 {duration_target_sec}）"
        )
    if not 6 <= len(result.shots) <= int(max_shots):
        raise ValueError(f"镜数 {len(result.shots)} 不在 6–{max_shots} 范围")
    if int(idx) > 1 and not (result.carry_over or "").strip():
        raise ValueError("carry_over 不能为空（非首集需承接上集钩子）")

    scene_nos = [s.scene_no for s in result.scenes]
    for i, block in enumerate(result.scenes, 1):
        prefix = block.scene_no.split("-", 1)[0]
        if prefix != str(idx):
            raise ValueError(
                f"第 {i} 场 scene_no 集号前缀与第 {idx} 集不一致：{block.scene_no}"
            )
        if i > 1:
            prev_seq = int(result.scenes[i - 2].scene_no.split("-", 1)[1])
            seq = int(block.scene_no.split("-", 1)[1])
            if seq <= prev_seq:
                raise ValueError(f"第 {i} 场 scene_no 未递增：{block.scene_no}")

    for i, block in enumerate(result.scenes, 1):
        if block.scene_asset_id not in scene_ids:
            raise ValueError(
                f"引用完整性校验失败：第 {i} 场 scene_asset_id 含不存在的场景 id "
                f"{block.scene_asset_id}"
            )
        for cid in block.characters:
            if cid not in character_ids:
                raise ValueError(
                    f"引用完整性校验失败：第 {i} 场 characters 含不存在的角色 id {cid}"
                )

    for i, shot in enumerate(result.shots, 1):
        if shot.scene_no and shot.scene_no not in scene_nos:
            raise ValueError(f"第 {i} 镜 scene_no 不在本集分场中：{shot.scene_no}")
        if shot.scene_asset_id is not None and shot.scene_asset_id not in scene_ids:
            raise ValueError(
                f"引用完整性校验失败：第 {i} 镜 scene_asset_id 含不存在的场景 id "
                f"{shot.scene_asset_id}"
            )
        for aid in shot.asset_ids:
            if aid not in character_ids and aid not in scene_ids and aid not in prop_ids:
                raise ValueError(
                    f"引用完整性校验失败：第 {i} 镜 asset_ids 含不存在的资产 id {aid}"
                )
        for line in shot.lines:
            if line.speaker_asset_id and line.speaker_asset_id not in character_ids:
                raise ValueError(
                    f"引用完整性校验失败：第 {i} 镜 lines 含不存在的角色 id "
                    f"{line.speaker_asset_id}"
                )

    refs = result.asset_refs
    if not refs.character_ids:
        raise ValueError("asset_refs.character_ids 至少 1 个角色")
    for cid in refs.character_ids:
        if cid not in character_ids:
            raise ValueError(
                f"引用完整性校验失败：asset_refs.character_ids 含不存在的角色 id {cid}"
            )
    for sid in refs.scene_ids:
        if sid not in scene_ids:
            raise ValueError(
                f"引用完整性校验失败：asset_refs.scene_ids 含不存在的场景 id {sid}"
            )
    for pid in refs.prop_ids:
        if pid not in prop_ids:
            raise ValueError(
                f"引用完整性校验失败：asset_refs.prop_ids 含不存在的道具 id {pid}"
            )


def script_max_shots() -> int:
    return max(1, int(settings.DRAMA_MAX_SHOTS_PER_EPISODE))


# =====================================================================
# 三层大纲 / 事实库（W66 阶段 1）
# =====================================================================

FACT_TYPES = ("character", "relation", "prop", "timeline", "foreshadow", "location")


class VolumeIndexItem(BaseModel):
    """卷索引条目（后续卷标题，可为空卷纲）。"""
    seq: int = 1
    title: str = ""

    @field_validator("title")
    @classmethod
    def _v_title(cls, v: str) -> str:
        return _text(v or "", "卷标题", max_len=60) if (v or "").strip() else ""


class VolumePlanResult(BaseModel):
    """单卷卷纲 + 后续卷索引（一次 LLM）。"""
    seq: int = 1
    title: str = ""
    summary: str = ""
    index: list[VolumeIndexItem] = Field(default_factory=list)

    @field_validator("title")
    @classmethod
    def _v_title(cls, v: str) -> str:
        return _text(v or "", "卷标题", max_len=60) if (v or "").strip() else ""

    @field_validator("summary")
    @classmethod
    def _v_summary(cls, v: str) -> str:
        return _text(v or "", "卷纲", max_len=1200) if (v or "").strip() else ""


class EpisodeOutlineItem(BaseModel):
    """单集集纲（结构化）。"""
    idx: int = 1
    logline: str = ""
    conflict: str = ""
    key_events: list[str] = Field(default_factory=list)
    closing_hook: str = ""
    characters: list[str] = Field(default_factory=list)

    @field_validator("logline")
    @classmethod
    def _v_logline(cls, v: str) -> str:
        return _text(v or "", "集纲 logline", max_len=200) if (v or "").strip() else ""

    @field_validator("conflict")
    @classmethod
    def _v_conflict(cls, v: str) -> str:
        return _text(v or "", "集纲 conflict", max_len=400) if (v or "").strip() else ""

    @field_validator("key_events")
    @classmethod
    def _v_events(cls, v: list[str]) -> list[str]:
        items = [_text(str(x), "关键事件") for x in (v or []) if str(x).strip()]
        return items[:12]

    @field_validator("closing_hook")
    @classmethod
    def _v_hook(cls, v: str) -> str:
        return _text(v or "", "集纲结尾钩子", max_len=300) if (v or "").strip() else ""

    @field_validator("characters")
    @classmethod
    def _v_chars(cls, v: list[str]) -> list[str]:
        return [_text(str(x), "集纲角色") for x in (v or []) if str(x).strip()][:20]


class EpisodeOutlineBatch(BaseModel):
    volume_seq: int = 1
    episodes: list[EpisodeOutlineItem] = Field(default_factory=list)


class FactItem(BaseModel):
    fact_key: str
    fact_value: str = ""
    fact_type: str = "timeline"

    @field_validator("fact_key")
    @classmethod
    def _v_key(cls, v: str) -> str:
        return _text(v or "", "fact_key", max_len=160)

    @field_validator("fact_value")
    @classmethod
    def _v_value(cls, v: str) -> str:
        return _text(v or "", "fact_value", max_len=800) if (v or "").strip() else ""

    @field_validator("fact_type")
    @classmethod
    def _v_type(cls, v: str) -> str:
        return _enum(v or "timeline", "fact_type", FACT_TYPES)


class FactExtractionResult(BaseModel):
    facts: list[FactItem] = Field(default_factory=list)
    continuity_state: dict = Field(default_factory=dict)
