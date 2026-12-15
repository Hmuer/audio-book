"""W221：分镜 image_prompt 的文字约束改为「允许场景固有文字、禁止伪造/水印」。"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from backend.app.core.config import settings
from backend.app.services.drama import shots


def _asset(aid: int, name: str, kind: str = "character", **kw):
    base = dict(id=aid, kind=kind, name=name, desc_json="{}", role_type="",
                profile_json="{}", image_path=None, image_key=None,
                status="ready", locked_prompt=None)
    base.update(kw)
    return SimpleNamespace(**base)


def _shot(idx: int = 1, **kw):
    base = dict(
        id=idx, idx=idx, scene_no="1-1", scene_desc="雨夜街口，店铺门头亮着灯",
        lines_json="[]", duration_sec=12, emotion="calm", camera_move="static",
        asset_ids_json="[]", scene_asset_id=None, shot_size="中景",
        character_action="", lighting_and_atmosphere="霓虹侧光", audio_effects="",
        shot_language_json="{}", staging="{}", eyeline="{}",
        image_path=None, image_status="pending", video_path=None,
        video_status="pending", video_task_id=None, audio_path=None,
        drama_id="d1", episode_id="e1",
    )
    base.update(kw)
    return SimpleNamespace(**base)


def test_scene_prompt_allows_real_signage_text(monkeypatch):
    monkeypatch.setattr(settings, "DRAMA_SHOT_MODE", "scene", raising=False)
    assets = {10: _asset(10, "沈砚")}
    prompt = shots.build_image_prompt(
        SimpleNamespace(style="2D国漫厚涂"),
        _shot(asset_ids_json="[10]"), assets,
    )
    assert "允许场景中本就存在的招牌" in prompt
    assert "门牌、价目表、标语" in prompt
    assert "不加文字与标注" not in prompt, "旧的全禁文字约束必须移除"


def test_scene_prompt_still_ban_watermark_and_fake_text(monkeypatch):
    monkeypatch.setattr(settings, "DRAMA_SHOT_MODE", "scene", raising=False)
    prompt = shots.build_image_prompt(
        SimpleNamespace(style="2D国漫厚涂"), _shot(asset_ids_json="[]"), {},
    )
    assert "不要出现清晰可读、内容错误的伪造文字" in prompt
    assert "不要水印、logo、字幕、UI 浮层" in prompt


def test_scene_prompt_keeps_other_composition_constraints(monkeypatch):
    """不动其它约束：连续布景/不拼接/不叠多视图仍在。"""
    monkeypatch.setattr(settings, "DRAMA_SHOT_MODE", "scene", raising=False)
    prompt = shots.build_image_prompt(
        SimpleNamespace(style="2D国漫厚涂"), _shot(asset_ids_json="[]"), {},
    )
    assert "同一空间内连续布景" in prompt
    assert "不拼接、不叠多视图" in prompt
    assert "严禁同一人物复制出现" in prompt  # 防角色复制约束未动