"""强制重新识别（force）checkpoint 清理单元测试。"""
from __future__ import annotations


def _full_prog():
    return {
        "char_slice_mode": "slices_v1",
        "char_extract_raw_list": [{"name": "甲"}],
        "char_slice_completed": True,
        "dedup_done": True,
        "voice_recs_done": True,
        "dialogue_completed_chapters": [0, 1, 2],
        "dialogue_attrs_by_chapter_json": {"0": []},
        "dialogue_failed_batches": {"3": {}},
        "instructions_done": True,
        "emotion_raw": {"0:0": "calm"},
        "auto_retry_failed": {"attempts": 1},
        "polish_done": True,  # 润色 checkpoint 不应被清
    }


def test_force_dialogue_scope_clears_dialogue_keeps_character_and_polish():
    from backend.app.services.project import _clear_force_checkpoints

    p = _full_prog()
    _clear_force_checkpoints(p, "dialogue")
    # 对白/情绪 checkpoint 清掉 → 会真正重跑对白归属与情绪
    for k in ("dialogue_completed_chapters", "dialogue_attrs_by_chapter_json",
              "dialogue_failed_batches", "instructions_done", "emotion_raw", "auto_retry_failed"):
        assert k not in p, f"{k} 应被清掉"
    # 角色识别 / 去重 / 音色 / 润色 保留
    for k in ("char_slice_mode", "char_extract_raw_list", "char_slice_completed",
              "dedup_done", "voice_recs_done", "polish_done"):
        assert k in p, f"{k} 应保留"


def test_force_all_scope_also_clears_character_checkpoints():
    from backend.app.services.project import _clear_force_checkpoints

    p = _full_prog()
    _clear_force_checkpoints(p, "all")
    for k in ("char_slice_mode", "char_extract_raw_list", "char_slice_completed",
              "dedup_done", "voice_recs_done", "dialogue_completed_chapters", "instructions_done"):
        assert k not in p, f"{k} 应被清掉"
    assert "polish_done" in p  # 润色仍保留（内容未变）


def test_trigger_prepare_accepts_force_kwargs():
    import inspect
    from backend.app.services.project import trigger_prepare_project

    sig = inspect.signature(trigger_prepare_project)
    assert "force" in sig.parameters
    assert "scope" in sig.parameters
