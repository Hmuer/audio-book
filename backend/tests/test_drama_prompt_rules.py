"""W131 三条轻量 prompt 规则离线测试（不生成媒体、不读生产库）。

1. scene_desc 误念治理 + 一拍一人说话；
2. 资产参考图禁抄姿势/构图（前镜参考图不适用）；
3. 收窄版专名与数值规则。
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend.app.core.config import settings
from backend.app.services.drama import precheck, shots, video
from backend.app.services.drama import shot_language as lang
from backend.app.services.drama.prompts import SCRIPT_PROMPT


APP = Path(__file__).resolve().parents[1] / "app"


def _asset(aid: int, name: str, kind: str = "character", **kw) -> SimpleNamespace:
    base = dict(id=aid, kind=kind, name=name, desc_json="{}", role_type="",
                profile_json="{}", image_path=None, image_key=None,
                status="ready", locked_prompt=None)
    base.update(kw)
    return SimpleNamespace(**base)


def _shot(idx: int = 1, **kw) -> SimpleNamespace:
    base = dict(
        id=idx, idx=idx, scene_no="1-1", scene_desc="",
        lines_json="[]", duration_sec=12, emotion="calm", camera_move="static",
        asset_ids_json="[]", scene_asset_id=None, shot_size="中景",
        character_action="", lighting_and_atmosphere="暖金侧光", audio_effects="",
        shot_language_json="{}", staging="{}", eyeline="{}",
        image_path=None, image_status="pending", video_path=None,
        video_status="pending", video_task_id=None, audio_path=None,
        drama_id="d1", episode_id="e1",
    )
    base.update(kw)
    return SimpleNamespace(**base)


def _lines(*entries) -> str:
    return json.dumps([{"speaker_asset_id": sp, "text": t, "emotion": "calm"}
                       for sp, t in entries], ensure_ascii=False)


def _png(tmp_path: Path, name: str) -> str:
    path = tmp_path / f"{name}.png"
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + name.encode())
    return str(path)


# ------------------------------------------------------------ 1. scene_desc
def test_neutralize_strips_quotes_and_colons():
    raw = '冷柜里传来一句含糊的：‘有没有人……帮帮忙……’他说：“来吧”：别声张: now'
    out = lang.neutralize_prompt_scene_desc(raw)
    for ch in "“”‘’「」『』\"'：:":
        assert ch not in out
    assert "有没有人……帮帮忙……" in out
    assert "来吧" in out and "别声张" in out
    assert "，，" not in out
    # 空值安全
    assert lang.neutralize_prompt_scene_desc("") == ""
    assert lang.neutralize_prompt_scene_desc(None) == ""


def test_video_prompt_uses_neutralized_scene_desc_and_forbids_reading(monkeypatch):
    monkeypatch.setattr(settings, "DRAMA_SHOT_MODE", "scene", raising=False)
    raw_desc = '冷柜里传来一句含糊的：‘有没有人……帮帮忙……’他说：“我请你吃关东煮”：别客气'
    shot = _shot(scene_desc=raw_desc,
                 lines_json=_lines((10, "等一下，你会说话？")))
    assets = {10: _asset(10, "周游")}
    prompt = video.build_video_prompt(shot, assets=assets)
    assert "禁止朗读" in prompt
    assert "台词只以「台词时间轴」为准" in prompt
    # 引号/冒号的间接引语已被洗掉；原文（DB 副本）未被修改
    assert "：‘" not in prompt and "”：" not in prompt
    assert "冷柜里传来一句含糊的，有没有人……帮帮忙……" in prompt
    assert shot.scene_desc == raw_desc


def test_shot_mode_also_neutralizes_and_forbids_reading(monkeypatch):
    monkeypatch.setattr(settings, "DRAMA_SHOT_MODE", "shot", raising=False)
    shot = _shot(scene_desc='画外传来：“快跑”：', lines_json=_lines((10, "谁？")))
    prompt = video.build_video_prompt(shot, assets={10: _asset(10, "周游")})
    assert "画面：画外传来，快跑，" in prompt
    assert "禁止朗读" in prompt


# ------------------------------------------------------------ 一拍一人
def test_one_speaker_per_beat_rule_with_exceptions(monkeypatch):
    monkeypatch.setattr(settings, "DRAMA_SHOT_MODE", "scene", raising=False)
    shot = _shot(lines_json=_lines((10, "臣遵旨。"), (11, "朕要亲眼看看。")))
    prompt = video.build_video_prompt(shot, assets={10: _asset(10, "沈砚"),
                                                    11: _asset(11, "皇帝")})
    assert "同一拍只安排一人说话" in prompt
    assert "另一人只给身体反应" in prompt
    assert "打断或齐声" in prompt          # 明确剧情例外，不是一刀切
    assert "不得自行添加" in prompt
    assert "不得增删改数值" in prompt


def test_narration_does_not_get_one_speaker_rule(monkeypatch):
    monkeypatch.setattr(settings, "DRAMA_SHOT_MODE", "scene", raising=False)
    shot = _shot(lines_json=_lines((0, "万年前，天倾西北。")))
    prompt = video.build_video_prompt(shot, assets={10: _asset(10, "沈砚")})
    assert "同一拍只安排一人说话" not in prompt   # 旁白没有口型
    assert "不得增删改数值" in prompt              # 逐字念读仍适用


def test_no_lines_no_discipline_block(monkeypatch):
    monkeypatch.setattr(settings, "DRAMA_SHOT_MODE", "scene", raising=False)
    prompt = video.build_video_prompt(
        _shot(lines_json="[]", scene_desc="擂台上两人对峙"),
        assets={10: _asset(10, "张羽")})
    assert "同一拍只安排一人说话" not in prompt
    assert "不得增删改数值" not in prompt


def test_retry_hint_forbids_editing_numbers():
    shot = _shot(lines_json=_lines((10, "三百八十六块，一分不能少。")))
    hint = video.dialogue_retry_hint(shot)
    assert "不得增删改数值" in hint


def test_no_l0_gate_for_speaker_count():
    """一拍一人只是 prompt 约束，不得做成 L0 拦截（场级双人长镜天然多说话人）。"""
    source = (APP / "services" / "drama" / "precheck.py").read_text(encoding="utf-8")
    for token in ("一拍一人", "speaker_distinct", "distinct_speaker"):
        assert token not in source
    # 双人台词镜照样能拼出 prompt（不被前置拦截）
    prompt = video.build_video_prompt(
        _shot(lines_json=_lines((10, "甲"), (11, "乙"))),
        assets={10: _asset(10, "甲"), 11: _asset(11, "乙")})
    assert "同一拍只安排一人说话" in prompt


# ------------------------------------------------------------ 2. 参考图分工
def test_asset_reference_division_for_character_and_prop(monkeypatch):
    monkeypatch.setattr(settings, "DRAMA_SHOT_MODE", "scene", raising=False)
    assets = {10: _asset(10, "沈砚"), 20: _asset(20, "玉符", kind="prop")}
    prompt = shots.build_image_prompt(
        SimpleNamespace(style="2D国漫厚涂"),
        _shot(asset_ids_json="[10, 20]"), assets)
    assert "只取长相、发型、服装与材质" in prompt
    assert "不复制参考图的站姿、手势、机位、景别与背景" in prompt
    assert "只取造型、材质与细节" in prompt
    assert "不复制参考图的摆放位置、机位、景别与背景" in prompt


def test_prev_shot_reference_does_not_get_composition_ban(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "DRAMA_SHOT_MODE", "scene", raising=False)
    prev = _shot(0, image_path=_png(tmp_path, "prev"), image_status="ready")
    shot = _shot(1, asset_ids_json="[]", lines_json="[]")
    prompt = shots.build_image_prompt(
        SimpleNamespace(style="2D国漫厚涂"), shot, {}, )
    # 无资产参考图时不得出现禁抄姿势/机位条款
    assert "不复制参考图的站姿" not in prompt
    # 前镜参考图照常进参考图清单（此时没有角色资产），但不受禁抄构图条款约束
    prev_ready = _shot(0, image_path=_png(tmp_path, "prev2"), image_status="ready")
    _, manifest2 = shots.ref_images_and_manifest(
        _shot(1, asset_ids_json="[]"), {}, drama_id="d1", prev_shot=prev_ready)
    assert [m["source"] for m in manifest2] == ["prev_shot"]


def test_scene_reference_has_no_pose_ban(monkeypatch):
    monkeypatch.setattr(settings, "DRAMA_SHOT_MODE", "scene", raising=False)
    assets = {100: _asset(100, "金銮殿", kind="scene")}
    prompt = shots.build_image_prompt(
        SimpleNamespace(style="2D国漫厚涂"),
        _shot(scene_asset_id=100), assets)
    assert "不复制参考图的站姿" not in prompt
    assert "不复制参考图的摆放位置" not in prompt


# ------------------------------------------------------------ 3. 专名与数值
def test_script_prompt_has_narrowed_naming_and_number_rule():
    assert "数字+计量单位" in SCRIPT_PROMPT
    assert "长编号" in SCRIPT_PROMPT and "英文缩写" in SCRIPT_PROMPT
    assert "口语量级" in SCRIPT_PROMPT
    assert "第七次了" in SCRIPT_PROMPT        # 序数保留
    assert "三百八十六块" in SCRIPT_PROMPT    # 关键金额保留
    assert "严禁因此禁用人名或删除一切数字" in SCRIPT_PROMPT


def test_script_prompt_has_one_speaker_per_beat_rule():
    assert "同一拍只安排一人说话" in SCRIPT_PROMPT
    assert "打断或齐声" in SCRIPT_PROMPT
    assert "不得常规使用" in SCRIPT_PROMPT


def test_video_prompt_demands_verbatim_numbers(monkeypatch):
    monkeypatch.setattr(settings, "DRAMA_SHOT_MODE", "scene", raising=False)
    prompt = video.build_video_prompt(
        _shot(lines_json=_lines((10, "三百八十六块。"))),
        assets={10: _asset(10, "周砚")})
    assert "台词必须逐字念读" in prompt
    assert "不得增删改数值、编号或专名" in prompt