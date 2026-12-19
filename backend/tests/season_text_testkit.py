"""season_text 测试夹具：假 LLM、种子项目、媒体禁用守卫。"""
from __future__ import annotations

import re

from sqlalchemy import select

from backend.app.db.models import DramaAsset, DramaEpisode
from backend.app.db.session import get_session_factory
from backend.app.services.drama import create_drama_project
from backend.app.services.drama.schemas import (
    CharacterSpec,
    EpisodeOutlineBatch,
    EpisodeOutlineItem,
    FactExtractionResult,
    OutlineLayer,
    OutlineResult,
    PropSpec,
    SceneBlock,
    SceneSpec,
    ScriptResult,
    ShotLine,
    ShotSpec,
    VolumePlanResult,
)

_SCENE_LOCK = "空旷的现代都市便利店冷柜区，蓝白冷光，背景轻微虚化，纵深通道"
_PROP_LOCK = "准考证夹，透明塑料外壳带磨损边角，内页有红色印章与手写编号，竖版特写，暗色背景"


class FakeLLM:
    """按 schema 返回合法 JSON 对象；记录各阶段调用次数，可指定某集剧本失败。"""

    def __init__(self, *, fail_script_idx: int | None = None,
                 drama_id: str | None = None) -> None:
        self.fail_script_idx = fail_script_idx
        self.drama_id = drama_id
        self.outline_calls = 0
        self.volume_calls: list[int] = []
        self.episode_outline_calls: list[int] = []
        self.script_calls: list[int] = []
        self.fact_calls = 0

    async def chat_structured(self, prompt: str, schema, **_kwargs):
        name = schema.__name__
        if name == "OutlineResult":
            self.outline_calls += 1
            return OutlineResult(
                outline=OutlineLayer(
                    synopsis="主角被卷入一场荒诞的资格考试，必须在规则夹缝里求生。",
                    selling_points=["规则怪谈", "反套路逆袭"],
                    protagonist="周游，落榜多年的妖修",
                    antagonist_force="考试院与雷劫规则",
                    genre_taste="黑色幽默 + 现代玄幻",
                    creation_mode="original",
                    source_note="",
                ),
                characters=[CharacterSpec(
                    name="周游", role_type="protagonist", gender="male",
                    profile="落魄但机灵的妖修青年",
                )],
                scenes=[SceneSpec(
                    name="便利店冷柜区", scene_type="interior",
                    drama_function="主角与妖怪第一次接触",
                    action_constraints="货架之间仅容一人侧身通过",
                    reusable_positions="冷柜前、收银台侧",
                    locked_prompt=_SCENE_LOCK,
                )],
                props=[PropSpec(
                    name="准考证夹", prop_type="key",
                    drama_function="压住雷劫的关键道具",
                    usage_boundary="只在本集出现，不展开来历",
                    locked_prompt=_PROP_LOCK,
                )],
            )
        if name == "VolumePlanResult":
            m = re.search(r"第\s*(\d+)\s*卷", prompt or "")
            seq = int(m.group(1)) if m else 1
            self.volume_calls.append(seq)
            return VolumePlanResult(
                seq=seq, title=f"第 {seq} 卷",
                summary=f"第 {seq} 卷：主角在规则夹缝中站稳脚跟，并发现考试院背后的更大阴谋。",
                index=[],
            )
        if name == "_SceneDescRewrite":
            # W201：拆镜描述去重（返回唯一文本，避免同场重复）
            n = len(getattr(self, "desc_rewrite_calls", [])) + 1
            if not hasattr(self, "desc_rewrite_calls"):
                self.desc_rewrite_calls = []
            self.desc_rewrite_calls.append(n)
            return schema(scene_desc=f"改写{n}：特写冷柜玻璃反光，主角指节发白，侧脸半阴影。")
        if name == "_CarryOverRewrite":
            return schema(carry_over=("上集门外雷声更近；本集雷声压到走廊尽头，"
                                     "主角握紧准考证夹贴墙站定。"))
        if name in ("EpisodeOutlineBatch", "EpisodeOutlineRaw"):
            m = re.search(r"第\s*(\d+)\s*–\s*(\d+)\s*集", prompt or "")
            first = int(m.group(1)) if m else 1
            last = int(m.group(2)) if m else first
            self.episode_outline_calls.append(first)
            episodes = [{
                "idx": i, "logline": f"第 {i} 集：冲突升级",
                "conflict": "主角必须在规则与生存之间做出选择",
                "key_events": ["事件一", "事件二"],
                "closing_hook": "门外传来第二次雷声",
                "characters": ["周游"],
            } for i in range(first, last + 1)]
            if name == "EpisodeOutlineRaw":
                return schema.model_validate(
                    {"volume_seq": 1, "episodes": episodes}
                )
            return EpisodeOutlineBatch(
                volume_seq=1,
                episodes=[EpisodeOutlineItem(**e) for e in episodes],
            )
        if name == "ScriptResult":
            m = re.search(r"第\s*(\d+)\s*集", prompt or "")
            idx = int(m.group(1)) if m else 1
            self.script_calls.append(idx)
            if self.fail_script_idx is not None and idx == self.fail_script_idx:
                raise RuntimeError("mock_llm_timeout")
            async with get_session_factory()() as s:
                char = (await s.execute(
                    select(DramaAsset).where(
                        DramaAsset.drama_id == self.drama_id,
                        DramaAsset.kind == "character",
                    ).limit(1)
                )).scalars().first()
                scene = (await s.execute(
                    select(DramaAsset).where(
                        DramaAsset.drama_id == self.drama_id,
                        DramaAsset.kind == "scene",
                    ).limit(1)
                )).scalars().first()
            char_id = int(char.id) if char is not None else 0
            scene_id = int(scene.id) if scene is not None else 0
            return ScriptResult(
                idx=idx,
                title=f"第 {idx} 集",
                target_duration_sec=30,
                genre_taste="黑色幽默 + 现代玄幻",
                beats=["开场", "冲突", "反转"],
                atmosphere="冷色调，紧张",
                carry_over=("上集门外雷声更近；本集雷声已压到走廊尽头，主角握紧准考证夹。"
                            if idx > 1 else ""),
                hook="门外雷声更近",
                asset_refs={"character_ids": [char_id], "scene_ids": [scene_id],
                            "prop_ids": []},
                synopsis="主角在冷柜前发现异常。",
                prev_summary="上集结尾：雷声逼近。",
                scenes=[SceneBlock(
                    scene_no=f"{idx}-1", scene_asset_id=scene_id,
                    time="夜晚", characters=[char_id], content="主角贴近冷柜。",
                )],
                shots=[ShotSpec(
                    idx=i, scene_no=f"{idx}-1",
                    scene_desc=f"第 {i} 镜：主角在冷柜前侧身观察",
                    asset_ids=[char_id], scene_asset_id=scene_id,
                    # W348：景别/机位多样性是硬闸门，假 LLM 必须产出合格样本
                    emotion="tense",
                    camera_move=("push_in" if i % 2 else "static"),
                    shot_size=("中景", "全景", "近景")[i % 3],
                    duration_sec=5,
                    # W373：30 秒集的台词上限是 3 句（8 句/90 秒等比），6 镜只给 3 句，
                    # 每句 21 字 → 合计 63 字（下限 36、上限 69 字）。
                    lines=([ShotLine(speaker_asset_id=char_id,
                                     text="冷柜里那口气还没散，准考证夹在我手上发烫。")]
                           if i % 2 else []),
                ) for i in range(1, 7)],
            )
        if name == "FactExtractionResult":
            self.fact_calls += 1
            return FactExtractionResult(facts=[], continuity_state={})
        raise AssertionError(f"unexpected schema {name}")


async def seed_project(
    db_session, *, episodes_target: int = 2, duration_target_sec: int = 30,
    title: str = "季测项目",
):
    project, _ = await create_drama_project(
        db_session,
        owner_user_id=1,
        title=title,
        logline="测试用",
        episodes_target=episodes_target,
        duration_target_sec=duration_target_sec,
    )
    await db_session.commit()
    return project


async def episodes_of(drama_id: str) -> list[DramaEpisode]:
    async with get_session_factory()() as s:
        return list((await s.execute(
            select(DramaEpisode).where(DramaEpisode.drama_id == drama_id)
            .order_by(DramaEpisode.idx)
        )).scalars().all())


def install_no_media_guards(monkeypatch) -> dict:
    """任何媒体/GVLM 调用都立即失败；返回计数器。"""
    from backend.app.ai import factory as ai_factory
    from backend.app.services.drama import assets, shot_language, shots, tts, video

    calls = {"image": 0, "video": 0, "gvlm": 0, "assets": 0, "shots": 0, "tts": 0}

    def _deny(name):
        def _fn(*_args, **_kwargs):
            calls[name] += 1
            raise AssertionError(f"season_text 不得调用 {name}")
        return _fn

    monkeypatch.setattr(ai_factory, "get_image_provider", _deny("image"))
    monkeypatch.setattr(ai_factory, "get_video", _deny("video"))
    monkeypatch.setattr(shot_language, "enhance_episode", _deny("gvlm"))
    monkeypatch.setattr(shots, "generate_episode_shots", _deny("shots"))
    monkeypatch.setattr(assets, "generate_episode_assets", _deny("assets"))
    monkeypatch.setattr(video, "generate_episode_video", _deny("video"))
    monkeypatch.setattr(tts, "generate_episode_tts", _deny("tts"))
    return calls


def no_retry_sleep(monkeypatch) -> None:
    """把 LLM 校验重试间隔压到 0，避免失败用例睡 10 秒。"""
    from backend.app.services.drama import script, volumes

    monkeypatch.setattr(script, "_RETRY_DELAYS", (0.0, 0.0))
    monkeypatch.setattr(volumes, "_RETRY_DELAYS", (0.0, 0.0))
