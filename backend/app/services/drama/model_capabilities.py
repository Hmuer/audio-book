"""视频模型能力档案（ModelCapabilityProfile）。

设计文档：`docs/drama-facing-decouple-profile-design.md` §3。

通用导演契约与「单一模型短板补丁」分离：单清晰脸、参考图剔除、单场不切机位、
动作密度上限等约束由这里的 Profile 承接，业务代码不再满处写
`if model == "HappyWan"`。首版为代码内注册表，不建 DB 表。
"""
from __future__ import annotations

from dataclasses import dataclass

from ...core.config import get_active, settings

PROFILE_VERSION = "v1"


@dataclass(frozen=True)
class ModelCapabilityProfile:
    """不可变能力档案：一个 Profile 描述某类模型需要施加的安全约束。"""

    profile_id: str
    provider: str
    model_patterns: tuple[str, ...]
    max_clear_faces: int = 1
    exclude_nonfocus_front_refs: bool = True
    single_scene_single_camera: bool = True
    allow_reverse_shot: bool = False
    max_action_beats: int = 3
    seconds_per_action: int = 8
    dialogue_action_cap: int = 2
    ref_image_limit: int = 4

    def action_limit(self, duration_sec: int, dialogue_chars: int, line_count: int) -> int:
        """动作节拍上限：min(Profile 上限, 时长//每节拍秒数)，台词密时再压到 cap。"""
        n = min(
            self.max_action_beats,
            max(1, int(duration_sec) // max(1, int(self.seconds_per_action))),
        )
        if dialogue_chars >= 40 or line_count >= 2:
            n = min(n, self.dialogue_action_cap)
        return max(1, int(n))

    def rule_hits(self, *, action_limit: int | None = None) -> list[dict]:
        """实际命中的补丁清单（只记生效项，不列 Profile 全部能力）。"""
        hits: list[dict] = []
        if self.max_clear_faces:
            hits.append({
                "rule": "max_clear_faces", "value": int(self.max_clear_faces),
                "effect": "nonfocus_to_shoulder_back" if self.max_clear_faces == 1
                else "multi_clear_faces_allowed",
            })
        if self.exclude_nonfocus_front_refs:
            hits.append({"rule": "exclude_nonfocus_front_refs", "value": True})
        if self.single_scene_single_camera:
            hits.append({"rule": "single_scene_single_camera", "value": True})
        if action_limit is not None:
            hits.append({"rule": "action_limit", "value": int(action_limit)})
        return hits


#: HappyWan（LibTV 画布）实测：多清晰脸必复制、正面定妆图抢权重、动作过密丢台词。
HAPPYWAN_V1 = ModelCapabilityProfile(
    profile_id="happywan_v1",
    provider="libtv",
    model_patterns=("happywan",),
)

#: 未知 provider/model 的默认档：保留与 HappyWan 相同的保守安全约束，
#: 不能因为模型名缺失就放开。永远保留，作为新模型失败时的回退档。
CONSERVATIVE_V1 = ModelCapabilityProfile(
    profile_id="conservative_v1",
    provider="*",
    model_patterns=("*",),
)

REGISTRY: tuple[ModelCapabilityProfile, ...] = (HAPPYWAN_V1, CONSERVATIVE_V1)


def _norm(value: str | None) -> str:
    return str(value or "").strip().lower()


def resolve_profile(provider: str | None, model: str | None) -> ModelCapabilityProfile:
    """按 provider + 规范化 model 匹配 Profile；未识别一律回退 conservative_v1。"""
    prov = _norm(provider)
    name = _norm(model)
    for profile in REGISTRY:
        if profile.profile_id == CONSERVATIVE_V1.profile_id:
            continue
        if profile.provider != "*" and profile.provider != prov:
            continue
        if any(pat != "*" and pat in name for pat in profile.model_patterns):
            return profile
    return CONSERVATIVE_V1


def video_identity() -> tuple[str, str]:
    """当前漫剧视频通道的 (provider, model)，用于解析 Profile 与写产物元数据。

    LibTV 走 `LIBTV_VIDEO_MODEL`；其它通道优先取激活厂商的模型 id。
    """
    provider = str(getattr(settings, "DRAMA_VIDEO_PROVIDER", "magpie") or "magpie")
    if provider.strip().lower() == "libtv":
        model = str(getattr(settings, "LIBTV_VIDEO_MODEL", "") or "HappyWan")
        return provider.strip(), model.strip()
    try:
        pid, mid, _prov = get_active("video")
    except Exception:  # noqa: BLE001  配置异常不阻断生成，按未识别档处理
        pid, mid = "", ""
    model = (
        str(mid or "").strip()
        or str(getattr(settings, "ACTIVE_VIDEO_MODEL", "") or "").strip()
        or str(getattr(settings, "DRAMA_VIDEO_MODEL", "") or "").strip()
    )
    return str(pid or provider).strip(), model


def resolve_video_profile() -> ModelCapabilityProfile:
    provider, model = video_identity()
    return resolve_profile(provider, model)


def capability_meta(
    profile: ModelCapabilityProfile, *, provider: str | None = None,
    model: str | None = None, action_limit: int | None = None,
) -> dict:
    """写进 `shot_language_json.capability` 的产物元数据。"""
    prov, name = video_identity()
    return {
        "profileId": profile.profile_id,
        "provider": str(provider or prov),
        "model": str(model or name),
        "version": PROFILE_VERSION,
        "ruleHits": profile.rule_hits(action_limit=action_limit),
    }