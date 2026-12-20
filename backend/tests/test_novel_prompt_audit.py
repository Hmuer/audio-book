"""提示词与模板防回归审计：防跨书硬编码、防变量遗漏。"""
from pathlib import Path
import re
from backend.app.services.novel import prompts

PROMPT_DIR = Path(prompts.__file__).parent / "prompts"
BANNED_STORY_TERMS = ("静默日", "陈默", "林薇", "囤货", "末世", "末日", "噬灵", "林动", "青云宗")


def test_all_prompt_templates_render_with_all_placeholders():
    for path in sorted(PROMPT_DIR.glob("*.md")):
        text = path.read_text(encoding="utf-8")
        variables = sorted(set(re.findall(r"\$\{([A-Za-z0-9_]+)\}", text)))
        kwargs = {v: f"__{v}__" for v in variables}
        rendered = prompts.render(path.stem, **kwargs)
        assert "${" not in rendered, f"{path.name} 有未替换变量"


def test_prompt_templates_have_no_cross_story_hardcoding():
    for path in sorted(PROMPT_DIR.glob("*.md")):
        text = path.read_text(encoding="utf-8")
        for term in BANNED_STORY_TERMS:
            assert term not in text, f"{path.name} 含作品专属词：{term}"


def test_outline_phase_plan_has_no_story_specific_terms():
    from backend.app.services.novel.orchestrator import _outline_phase_plan
    plan = _outline_phase_plan(40)
    for term in BANNED_STORY_TERMS:
        assert term not in plan, f"stage plan 含作品专属词：{term}"


def test_render_raises_on_missing_variable():
    import pytest
    with pytest.raises(ValueError):
        prompts.render("bible", concept="只有立意卡")


def test_no_dead_default_prompt_copy():
    """提示词只保留 prompts/*.md 单一来源，避免旧内置副本再次污染新书。"""
    import backend.app.services.novel.prompts as p
    assert not hasattr(p, "DEFAULT_PROMPTS")


def test_bible_prompt_uses_current_theme():
    text = prompts.render("bible", concept="临时立意卡", theme="少年剑修在雪山得到一柄断剑",
                          available_names="")
    assert "少年剑修在雪山得到一柄断剑" in text
    for term in ("静默日", "囤货", "陈默"):
        assert term not in text
