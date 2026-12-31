"""W79「灵感尺度必须按内容推断」单测。

覆盖三件事：
1. prompt 里不再有「默认值」引导、示例值全是占位符且明确禁止照抄；
2. 三组差异明显的信号（古装权谋 / 都市快节奏复仇 / 悬疑单点奇观）产出的
   集数、时长、风格、画幅各不相同，且不等于旧版写死的 10/90/2D国漫厚涂；
3. 模型照抄旧默认或占位符时：先重试，最后仍不合格则标记 inference_missing、
   清掉不能落库的占位符、夹紧越界数值。
"""
from __future__ import annotations

from datetime import UTC, datetime

import pytest

from backend.app.services.inspiration import distill as distill_mod
from backend.app.services.inspiration import pipeline
from backend.app.services.inspiration import prompts
from backend.app.services.inspiration.distill import (
    DISTILL_RETRIES,
    check_inference,
    normalize_inference,
)
from backend.app.services.inspiration.profile import build_cells
from backend.app.services.inspiration.types import (
    DistilledInspiration,
    InspirationError,
    Signal,
)

NOW = datetime(2026, 12, 10, 2, 0, tzinfo=UTC)
LEGACY_TRIPLE = (10, 90, "2D国漫厚涂")


def _genre_tags(title: str) -> tuple[str, list[str]]:
    if any(w in title for w in ("权谋", "朝堂", "宫斗", "夺嫡")):
        return "古代言情", ["宫斗"]
    if any(w in title for w in ("复仇", "打脸", "都市", "职场")):
        return "都市", ["复仇"]
    if any(w in title for w in ("悬疑", "凶案", "推理", "诡")):
        return "悬疑", ["悬疑"]
    return "玄幻", ["系统"]


def _signal(title: str, idx: int = 0, excerpt: str = "") -> Signal:
    genre, tags = _genre_tags(title)
    return Signal(
        sid=f"s{idx}_a1b2c3d4", title=title, url=f"https://example.com/{idx}",
        excerpt=excerpt or f"{title}的摘录内容", source_id=1, source_name="测试来源",
        source_type="html", weight=1.0, published=NOW, fetched_at=NOW,
        meta_json={"genre_major": genre, "tags": tags, "platform": "测试平台"},
    )


def _cell(*titles: str):
    """把一组标题聚成一个需求格（W248 起 distill 的入参）。"""
    cells = build_cells([_signal(t, i) for i, t in enumerate(titles)])
    assert len(cells) == 1, f"测试标题应聚成 1 格，实际 {len(cells)}"
    return cells[0]


def _cell_view() -> dict:
    return _cell("古装权谋剧《夺嫡》登顶长线榜", "朝堂争斗题材回暖").to_view()


def _base_output(**overrides) -> dict:
    """一份形状完整、内容合规的提炼结果（默认值未被写死：48/110/16:9）。"""
    data = {
        "title": "林间旧祠堂",
        "logline": "被逐出家门的少年在旧祠堂里捡到半本族谱。",
        "recommended_type": "drama",
        "audience": "male",
        "audience_detail": "18-30 岁男性，通勤刷竖屏",
        "genre_major": "玄幻",
        "genre_minor": "东方玄幻",
        "theme": "底层逆袭与家国旧账",
        "hook": "族谱第一页写着他还没出生的死期。",
        "protagonist_json": {"identity": "杂役", "desire": "翻身",
                             "obstacle": "族规", "golden_finger": "半本族谱"},
        "rhythm": "每集一个反转",
        "platform_advice": "竖屏短剧平台",
        "monetization_advice": "分账 + 付费",
        "scale_json": {"episodes": 48, "duration_sec": 110},
        "novel_payload": {
            "audience": "male", "genre": "玄幻", "subgenre": "东方玄幻",
            "theme": "被逐出家门的少年靠着半本族谱一步步翻案。" * 20,
            "notes": "", "target_chapters": 80, "words_per_chapter": 2800,
        },
        "drama_payload": {
            "style": "2D赛璐璐动画", "episodes_target": 48,
            "duration_target_sec": 110, "aspect_ratio": "16:9",
            "visual_refs": "旧祠堂、雨夜灯笼",
        },
        "inference_notes": (
            "episodes_target：48 集，按题材叙事容量推；"
            "duration_target_sec：110 秒，按投放平台推；"
            "style：2D赛璐璐动画，按题材推；"
            "aspect_ratio：16:9，按横屏投放形态推"
        ),
        "scores": {"heat": 80, "competition": 50, "gap": 70, "feasibility": 80, "total": 71},
        "source_ids": ["s0_a1b2c3d4"],
    }
    data.update(overrides)
    return data


class _FixedLLM:
    """固定返回同一份结果的假 LLM，用来测「照抄 → 重试 → 标记」链路。"""

    def __init__(self, payload: dict):
        self.payload = payload
        self.calls = 0

    async def chat_structured(self, prompt, output_schema, **kwargs):
        self.calls += 1
        return output_schema.model_validate(self.payload)


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    """重试退避 2s/8s 在测试里不该真的等。"""
    async def _noop(_delay):  # noqa: ANN001
        return None
    monkeypatch.setattr(distill_mod.asyncio, "sleep", _noop)


# ---------------------------------------------------------------------------
# 1. prompt：去掉「默认」引导 + 示例全是占位符
# ---------------------------------------------------------------------------

def test_prompt_has_no_default_bias():
    text = prompts.render_distill_prompt(
        _cell_view(), genre_map=prompts.render_genre_map(), genre_pref="",
    )
    # 旧措辞必须消失
    assert "（默认 2D国漫厚涂）" not in text
    assert "（默认 9:16）" not in text
    assert "固定 20" not in text
    assert "2500；" not in text


def test_prompt_example_values_are_placeholders():
    text = prompts.render_distill_prompt(
        _cell_view(), genre_map=prompts.render_genre_map(), genre_pref="",
    )
    for field in ("episodes_target", "duration_target_sec", "style",
                  "target_chapters", "words_per_chapter", "episodes", "duration_sec"):
        assert f'"{field}": "<' in text, f"{field} 的示例值必须是占位符"
    # W111：画幅不再让模型推断，示例里固定 9:16
    assert '"aspect_ratio": "9:16"' in text
    assert "禁止照抄" in text
    # 旧版示例里的写死值不得再出现在示例里
    assert '"episodes_target": 10' not in text
    assert '"target_chapters": 20' not in text
    assert '"style": "2D国漫厚涂"' not in text


def test_prompt_states_inference_dimensions_and_notes_requirement():
    text = prompts.render_distill_prompt(
        _cell_view(), genre_map=prompts.render_genre_map(), genre_pref="",
    )
    for kw in ("叙事容量", "爽点密度", "平台与受众", "固定 9:16",
               "不要一律填 2D国漫厚涂", "按题材篇幅与叙事密度推断"):
        assert kw in text, kw
    assert "inference_notes" in text
    # W111：画幅固定，不再要求模型推断，notes 覆盖三项即可
    assert "episodes_target、duration_target_sec、style" in text
    assert "画幅固定 9:16" in text


def test_prompt_distinguishes_public_theme_from_novel_theme():
    """W84：两个 theme 同名是歧义根源，prompt 必须显式区分「一句话」与「主题正文」。"""
    text = prompts.render_distill_prompt(
        _cell_view(), genre_map=prompts.render_genre_map(), genre_pref="",
    )
    assert "顶层 theme 与 novel_payload.theme 是两个不同字段" in text
    assert "≤40 字" in text, "公共 theme 要写明一句话长度上限"
    assert "300–800 字" in text, "novel_payload.theme 要写明是 300–800 字正文"
    assert "绝不允许写成一句话" in text
    # 两处占位符必须能区分开（不同字符串）
    assert '"theme": "<300-800 字小说主题正文，不是一句话>"' in text
    assert "一句话核心情绪价值" in text


# ---------------------------------------------------------------------------
# 2. 三组差异信号 → 三组不同尺度（且不全是旧默认）
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_three_distinct_signal_sets_yield_distinct_scales(monkeypatch):
    from backend.tests.mock_providers import MockLLMProvider

    llm = MockLLMProvider()
    groups = {
        "古装权谋": _cell("古装权谋剧《夺嫡》登顶长线榜", "朝堂争斗题材回暖"),
        "都市复仇": _cell("都市复仇爽剧《归来》播放破亿", "打脸剧情成短视频热门"),
        "悬疑单元": _cell("悬疑单元剧《雨夜凶案》口碑走高", "推理类内容需求上升"),
    }
    seen: dict[str, tuple] = {}
    for name, cluster in groups.items():
        out = await distill_mod.distill(cluster, llm)
        payload = out.drama_payload
        seen[name] = (
            payload.get("episodes_target"), payload.get("duration_target_sec"),
            payload.get("style"), payload.get("aspect_ratio"),
        )
        assert out.inference_missing is False, f"{name} 不应被判未推断"
        assert out.inference_notes.strip(), "inference_notes 不得为空"
        for field in distill_mod.INFERENCE_FIELDS:
            assert field in out.inference_notes, f"notes 未覆盖 {field}"

    episodes = {v[0] for v in seen.values()}
    durations = {v[1] for v in seen.values()}
    styles = {v[2] for v in seen.values()}
    aspects = {v[3] for v in seen.values()}
    assert len(episodes) == 3, f"三组信号的集数必须不同：{seen}"
    assert len(durations) == 3, f"三组信号的时长必须不同：{seen}"
    assert len(styles) == 3, f"三组信号的风格必须不同：{seen}"
    assert aspects == {"9:16"}, f"W111 起画幅固定 9:16：{seen}"
    assert not any(v[:3] == LEGACY_TRIPLE for v in seen.values()), "不得出现旧版写死的 10/90/2D国漫厚涂"


@pytest.mark.asyncio
async def test_valid_content_output_passes_without_retry():
    llm = _FixedLLM(_base_output())
    out = await distill_mod.distill(_cell("古装权谋剧登顶"), llm)
    assert llm.calls == 1, "合规结果不应触发重试"
    assert out.inference_missing is False
    assert out.scale_json["episodes"] == out.drama_payload["episodes_target"] == 48


@pytest.mark.asyncio
async def test_single_legit_vertical_aspect_is_not_penalized():
    """9:16 本身是竖屏短剧的合法结论：单项命中旧默认不判「未推断」。"""
    llm = _FixedLLM(_base_output(drama_payload={
        "style": "写实生活", "episodes_target": 36,
        "duration_target_sec": 100, "aspect_ratio": "9:16", "visual_refs": "",
    }, inference_notes=(
        "episodes_target：36 集；duration_target_sec：100 秒；"
        "style：写实生活；aspect_ratio：9:16（明确竖屏短剧）"
    )))
    out = await distill_mod.distill(_cell("都市复仇爽剧"), llm)
    assert llm.calls == 1
    assert out.inference_missing is False and out.drama_payload["aspect_ratio"] == "9:16"


# ---------------------------------------------------------------------------
# 3. 照抄旧默认 / 占位符 / 越界：重试 + 标记 + 规范化
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_legacy_defaults_retry_then_flag():
    payload = _base_output(
        scale_json={"episodes": 10, "duration_sec": 90},
        novel_payload={
            "audience": "male", "genre": "玄幻", "subgenre": "东方玄幻",
            "theme": "被逐出家门的少年靠着半本族谱一步步翻案。" * 20,
            "notes": "", "target_chapters": 20, "words_per_chapter": 2500,
        },
        drama_payload={
            "style": "2D国漫厚涂", "episodes_target": 10,
            "duration_target_sec": 90, "aspect_ratio": "9:16", "visual_refs": "",
        },
        inference_notes="",
    )
    llm = _FixedLLM(payload)
    out = await distill_mod.distill(_cell("玄幻题材信号"), llm)

    assert llm.calls == DISTILL_RETRIES + 1, "照抄旧默认必须重试满次数"
    assert out.inference_missing is True
    assert {"episodes_target", "duration_target_sec", "style", "aspect_ratio"} <= set(
        out.inference_missing_fields
    )
    assert out.inference_notes, "未推断时也要给出说明，不能留空"
    # 旧默认值本身是合法数字，保留但已被标记
    assert out.drama_payload["episodes_target"] == 10


@pytest.mark.asyncio
async def test_placeholder_values_are_dropped_not_stored():
    payload = _base_output(
        novel_payload={
            "audience": "male", "genre": "玄幻", "subgenre": "东方玄幻",
            "theme": "被逐出家门的少年靠着半本族谱一步步翻案。" * 20,
            "notes": "", "target_chapters": "<按题材篇幅推断>",
            "words_per_chapter": "<按叙事密度推断>",
        },
        drama_payload={
            "style": "<按题材受众推断：写实电影质感/水墨>",
            "episodes_target": "<按叙事容量推断>",
            "duration_target_sec": "<按平台受众推断>",
            "aspect_ratio": "<按投放形态推断：9:16 或 16:9 或 1:1>",
            "visual_refs": "",
        },
        inference_notes="<逐项引用信号线索>",
    )
    llm = _FixedLLM(payload)
    out = await distill_mod.distill(_cell("玄幻题材信号"), llm)

    assert llm.calls == DISTILL_RETRIES + 1
    assert out.inference_missing is True
    # 占位符绝不能落库（下游一键创建会 int() 它）
    assert "episodes_target" not in out.drama_payload
    assert "duration_target_sec" not in out.drama_payload
    assert "style" not in out.drama_payload
    assert "aspect_ratio" not in out.drama_payload
    assert "target_chapters" not in out.novel_payload
    assert "words_per_chapter" not in out.novel_payload
    assert "episodes" not in out.scale_json


@pytest.mark.asyncio
async def test_out_of_range_numbers_clamped_and_flagged():
    payload = _base_output(
        drama_payload={
            "style": "冷调写实", "episodes_target": 999,
            "duration_target_sec": 5, "aspect_ratio": "21:9", "visual_refs": "",
        },
        scale_json={"episodes": 999, "duration_sec": 5},
    )
    llm = _FixedLLM(payload)
    out = await distill_mod.distill(_cell("悬疑凶案单元剧"), llm)

    assert llm.calls == DISTILL_RETRIES + 1
    assert out.inference_missing is True
    assert out.drama_payload["episodes_target"] == distill_mod.EPISODES_RANGE[1] == 200
    assert out.drama_payload["duration_target_sec"] == distill_mod.DURATION_RANGE[0] == 30
    assert "aspect_ratio" not in out.drama_payload, "非法画幅不落库，交回创建侧兜底"
    assert out.scale_json["episodes"] == 200 and out.scale_json["duration_sec"] == 30


def test_check_inference_clean_output_has_no_problems():
    d = DistilledInspiration.model_validate(_base_output())
    reasons, fields = check_inference(d)
    assert reasons == [] and fields == []


def test_normalize_inference_never_leaves_garbage():
    """规范化后再跑一次自检：不应再出现「占位符会落库」这类问题。"""
    d = DistilledInspiration.model_validate(_base_output(
        drama_payload={"style": "", "episodes_target": "abc",
                       "duration_target_sec": "120", "aspect_ratio": "16:9"},
    ))
    changed = normalize_inference(d)
    assert set(changed) >= {"style", "episodes_target", "duration_target_sec"}
    assert "episodes_target" not in d.drama_payload
    assert "style" not in d.drama_payload
    assert d.drama_payload["duration_target_sec"] == 120
    reasons, fields = check_inference(d)
    assert not any("占位" in r for r in reasons), "规范化后不应再判占位符照抄"
    assert any("缺少必需字段" in r for r in reasons), "缺字段要如实报「缺失」而不是「照抄」"
    assert {"episodes_target", "style"} <= set(fields)


# ---------------------------------------------------------------------------
# 3b. W84：novel_payload.theme 写成一句话 → 硬校验失败且信息可诊断
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_one_line_novel_theme_rejected_with_diagnostic():
    """真实 LLM 曾把 novel_payload.theme 写成 43/51 字，报错必须点明是「主题正文」。"""
    llm = _FixedLLM(_base_output(novel_payload={
        "audience": "male", "genre": "玄幻", "subgenre": "东方玄幻",
        "theme": "被逐出家门的少年靠着半本族谱一步步翻案。",  # 一句话，远小于 300 字要求的正文
        "notes": "", "target_chapters": 80, "words_per_chapter": 2800,
    }))
    with pytest.raises(InspirationError) as ei:
        await distill_mod.distill(_cell("玄幻题材信号"), llm)
    message = str(ei.value)
    assert "小说主题正文" in message and "不是顶层一句话" in message
    assert llm.calls == DISTILL_RETRIES + 1, "硬校验失败应重试满次数后报错"


# ---------------------------------------------------------------------------
# 3c. 真实 LLM 实测快照（W84，magpie/group/book）：防回归
# ---------------------------------------------------------------------------

#: 三组信号在生产模型上的实测输出（集数/时长/风格/画幅/章数/单章字数/主题正文字数）
REAL_SNAPSHOT = {
    "A 古装权谋长线": {
        "episodes": 80, "duration": 240, "chapters": 260, "words": 3000, "theme_len": 343,
        "style": "写实电影质感，偏冷调，强调朝堂空间的纵深与服化道的历史厚重感",
        "aspect": "16:9",
    },
    "B 都市快节奏复仇": {
        "episodes": 45, "duration": 110, "chapters": 90, "words": 2200, "theme_len": 431,
        "style": "写实生活质感，冷灰主调、局部暖光打脸时刻提亮", "aspect": "9:16",
    },
    "C 悬疑单点奇观": {
        "episodes": 16, "duration": 75, "chapters": 48, "words": 2200, "theme_len": 505,
        "style": "冷调写实", "aspect": "9:16",
    },
}


def test_real_llm_snapshot_still_passes_checks():
    for name, s in REAL_SNAPSHOT.items():
        base = _base_output()
        d = DistilledInspiration.model_validate(_base_output(
            drama_payload={"style": s["style"], "episodes_target": s["episodes"],
                           "duration_target_sec": s["duration"],
                           "aspect_ratio": s["aspect"], "visual_refs": ""},
            novel_payload={**base["novel_payload"],
                           "theme": "长" * s["theme_len"],
                           "target_chapters": s["chapters"],
                           "words_per_chapter": s["words"]},
        ))
        reasons, fields = check_inference(d)
        assert reasons == [], f"{name} 的真实输出不应被自检判不合格：{reasons} {fields}"

    episodes = {s["episodes"] for s in REAL_SNAPSHOT.values()}
    durations = {s["duration"] for s in REAL_SNAPSHOT.values()}
    styles = {s["style"] for s in REAL_SNAPSHOT.values()}
    chapters = {s["chapters"] for s in REAL_SNAPSHOT.values()}
    assert len(episodes) == len(durations) == len(styles) == len(chapters) == 3, (
        "三组真实输出的集数/时长/风格/章数必须互不相同"
    )
    assert not any(
        (s["episodes"], s["duration"], s["style"]) == LEGACY_TRIPLE
        for s in REAL_SNAPSHOT.values()
    )
    assert all(s["theme_len"] >= 200 for s in REAL_SNAPSHOT.values()), (
        "novel_payload.theme 是主题正文，实测都在 200 字以上"
    )


# ---------------------------------------------------------------------------
# 4. 落库：推断依据与缺失标记进 drama_payload_json（不改动原有键）
# ---------------------------------------------------------------------------

def test_persist_keeps_inference_audit_additive():
    d = DistilledInspiration.model_validate(_base_output())
    payload = pipeline._drama_payload_json(d)
    assert payload["inference_notes"] == d.inference_notes
    assert "inference_missing" not in payload
    assert payload["episodes_target"] == 48 and payload["style"] == "2D赛璐璐动画"
    assert "inference_notes" not in d.drama_payload, "不能污染蒸馏对象本身"

    d.inference_missing = True
    d.inference_missing_fields = ["style", "aspect_ratio"]
    payload2 = pipeline._drama_payload_json(d)
    assert payload2["inference_missing"] is True
    assert payload2["inference_missing_fields"] == ["style", "aspect_ratio"]