"""W388：灵感提炼阶段的 AI 惯用专名闸门与重试纠正。

覆盖：
1. prompt 里的命名硬性条款与紧凑禁词清单（与校验共用同一份 `CLICHE_TERMS`）；
2. `check_cliche_names` 在 title/logline/theme/hook/rhythm/平台建议/变现建议/
   protagonist_json/novel_payload/drama_payload/inference_notes 每个字段都能抓到；
3. 不误杀合法专名（林葭、沈砚舟、青芜堂、归墟档案…）、题材词、真实机构与真实地名；
4. 词根模板（玄天阁/幽冥派/星辰殿）命中、白云宗/天台宗/龙门石窟放行；
5. distill 重试：第一次带惯用名 → 第二次干净则成功，且第二次收到的 prompt 带纠正段；
   两次都脏则最终抛错（不落库）；非惯用名的失败也带纠正段。
"""
from __future__ import annotations

from datetime import UTC, datetime

import pytest

from backend.app.services.inspiration import cliche_names as cliche_mod
from backend.app.services.inspiration import distill as distill_mod
from backend.app.services.inspiration import prompts
from backend.app.services.inspiration.cliche_names import (
    CLICHE_TERMS,
    ClicheNameError,
    check_cliche_names,
    find_cliche_names,
    render_cliche_block,
)
from backend.app.services.inspiration.distill import (
    CORRECTION_HEADER,
    DISTILL_RETRIES,
    build_correction,
    validate_distilled,
)
from backend.app.services.inspiration.profile import build_cells
from backend.app.services.inspiration.types import (
    DistilledInspiration,
    InspirationError,
    Signal,
)

NOW = datetime(2026, 12, 10, 2, 0, tzinfo=UTC)


# ---------------------------------------------------------------------------
# 夹具（与 test_inspiration_inference.py 同口径：晋级格 + 48/110/16:9 的合规输出）
# ---------------------------------------------------------------------------


def _signal(title: str, idx: int = 0) -> Signal:
    return Signal(
        sid=f"s{idx}_a1b2c3d4", title=title, url=f"https://example.com/{idx}",
        excerpt=f"{title}的摘录内容", source_id=1, source_name="测试来源",
        source_type="html", weight=1.0, published=NOW, fetched_at=NOW,
        meta_json={"genre_major": "玄幻", "tags": ["系统"], "platform": "测试平台"},
    )


def _cell(*titles: str):
    cells = build_cells([_signal(t, i) for i, t in enumerate(titles)])
    assert len(cells) == 1, f"测试标题应聚成 1 格，实际 {len(cells)}"
    return cells[0]


def _cell_view() -> dict:
    return _cell("玄幻题材信号").to_view()


def _base_output(**overrides) -> dict:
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
            # W452：novel 正文口径 300–800 字（12 遍按渲染估算只有 240 字）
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


def _put(payload: dict, path: str, value: str) -> dict:
    """按点分路径写入文本（支持 protagonist_json.golden_finger 这类嵌套）。"""
    data = {k: (dict(v) if isinstance(v, dict) else v) for k, v in payload.items()}
    head, _, tail = path.partition(".")
    if tail:
        data[head][tail] = value
    else:
        data[head] = value
    return data


class _ScriptedLLM:
    """按剧本依次返回结果，并记录每次收到的 prompt。"""

    def __init__(self, payloads: list[dict]):
        self.payloads = list(payloads)
        self.prompts: list[str] = []
        self.calls = 0

    async def chat_structured(self, prompt, output_schema, **_kwargs):
        self.prompts.append(prompt)
        self.calls += 1
        idx = min(self.calls - 1, len(self.payloads) - 1)
        return output_schema.model_validate(self.payloads[idx])


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    async def _noop(_delay):  # noqa: ANN001
        return None
    monkeypatch.setattr(distill_mod.asyncio, "sleep", _noop)


# ---------------------------------------------------------------------------
# 1. prompt：命名硬性条款 + 紧凑禁词清单
# ---------------------------------------------------------------------------


def test_prompt_has_naming_clause():
    text = prompts.render_distill_prompt(_cell_view())
    assert "AI 惯用名" in text
    assert "所有自造专名必须原创" in text
    # 禁词以紧凑清单注入，且是完整表（校验兜底之外，prompt 也不漏核心词）
    for term in ("青云宗", "林晚", "九转玄功", "玄天大陆"):
        assert term in text, term
    # 取字方法（不是给示例名让模型照抄）
    for kw in ("取字方法", "职业", "地域", "器物", "方言", "行业黑话", "逐字自检", "复姓"):
        assert kw in text, kw
    assert "不堆复姓" in text
    # 不许给出可直接照抄的示例名
    assert "例如「" not in text.split("所有自造专名必须原创")[1].split("输出前逐字自检")[0]


def test_cliche_block_is_compact_and_complete():
    block = render_cliche_block()
    assert len(block) < 700, f"prompt 里注入的清单要紧凑，实际 {len(block)} 字"
    for group_title in ("宗门/组织禁用", "人名禁用", "功法/宝物/地名禁用",
                        "固定模板禁用", "复姓不鼓励"):
        assert group_title in block, group_title
    # 表里每个词都必须在清单里（prompt 与校验同源）
    for terms in CLICHE_TERMS.values():
        for term in terms:
            assert term in block, term


def test_prompt_is_deterministic_across_cells():
    """清单是静态的：不同格子渲染出的命名条款必须一字不差（便于缓存与排查）。"""
    first = prompts.render_distill_prompt(_cell_view())
    second = prompts.render_distill_prompt(_cell("另一个玄幻信号").to_view())
    section = "所有自造专名必须原创"
    assert first[first.index(section):first.index("输出前逐字自检")] == (
        second[second.index(section):second.index("输出前逐字自检")]
    )


# ---------------------------------------------------------------------------
# 2. 校验：命中即抛错，错误信息列词、能定位字段
# ---------------------------------------------------------------------------

_FIELD_CASES = [
    ("title", "青云宗外门少年"),
    ("logline", "陈默在雨夜把族谱烧了。"),
    ("theme", "林晚式的底层逆袭"),
    ("hook", "九转玄功只练成了半页。"),
    ("rhythm", "陆沉每集说一句狠话"),
    ("platform_advice", "叶辰同款竖屏投放"),
    ("monetization_advice", "参照萧炎那套付费点"),
    ("protagonist_json.golden_finger", "混沌珠"),
    ("novel_payload.theme", "少年握着那枚纳戒。" * 30),
    ("drama_payload.visual_refs", "玄天剑、雨夜灯笼"),
]


@pytest.mark.parametrize("path,text", _FIELD_CASES)
def test_validate_catches_cliche_in_each_field(path, text):
    payload = _put(_base_output(), path, text)
    d = DistilledInspiration.model_validate(payload)
    with pytest.raises(ClicheNameError) as exc:
        validate_distilled(d, cell=_cell("玄幻题材信号"))
    top = path.split(".")[0]
    assert top in exc.value.fields, f"命中字段应包含 {top}，实际 {exc.value.fields}"
    assert exc.value.terms, "错误信息必须列出命中的词"


def test_validate_catches_cliche_in_inference_notes():
    payload = _put(
        _base_output(),
        "inference_notes",
        "episodes_target：48 集，按题材容量推，主角苏小满式的成长线；"
        "duration_target_sec：110 秒，按平台推；"
        "style：2D赛璐璐动画，按题材推",
    )
    d = DistilledInspiration.model_validate(payload)
    with pytest.raises(ClicheNameError) as exc:
        validate_distilled(d, cell=_cell("玄幻题材信号"))
    assert "苏小满" in exc.value.terms
    assert "inference_notes" in exc.value.fields


def test_error_message_lists_terms_and_fields():
    hits = find_cliche_names({"title": "陈默", "hook": "陆沉"})
    assert {h.term for h in hits} == {"陈默", "陆沉"}
    with pytest.raises(ClicheNameError) as exc:
        check_cliche_names({"title": "陈默", "hook": "陆沉"})
    message = str(exc.value)
    assert "出现 AI 惯用名" in message
    assert "陈默" in message and "陆沉" in message
    assert "请更换" in message
    assert exc.value.terms == ["陆沉", "陈默"]  # 排序稳定
    assert exc.value.fields == ["hook", "title"]
    assert isinstance(exc.value, InspirationError), "必须是既有业务错误族，才能走重试链路"


def test_clean_output_passes():
    d = DistilledInspiration.model_validate(_base_output())
    assert find_cliche_names(d) == []
    validate_distilled(d, cell=_cell("玄幻题材信号"))  # 不抛错即通过


# ---------------------------------------------------------------------------
# 3. 不误杀：合法专名 / 题材词 / 真实机构与地名
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("text", [
    "林葭", "沈砚舟", "林葭的便利店", "青芜堂", "归墟档案", "周宥", "苏小禾",
    "陆青禾", "陈砚", "楚风汉韵",  # 「楚风」的合法搭配由 SAFE_PHRASES 放行
])
def test_legit_names_are_not_flagged(text):
    assert find_cliche_names({"theme": text}) == []


@pytest.mark.parametrize("text", [
    "林", "苏", "云", "青云", "凌",
    "修真", "宗门", "门派", "灵根", "丹田", "筑基", "元婴",
    "白云宗", "天台宗", "龙门石窟", "少林寺",
    "北京", "上饶", "杭州",
])
def test_plain_words_and_real_entities_are_not_flagged(text):
    assert find_cliche_names({"theme": text}) == [], f"{text} 不该被拦"


def test_compound_surnames_are_discouraged_not_banned():
    """复姓是真实姓氏，只进 prompt 建议段，不进硬校验（历史/武侠题材确需）。"""
    assert find_cliche_names({"protagonist_json": {"identity": "慕容砚舟"}}) == []
    assert "慕容" in render_cliche_block()
    assert "复姓不鼓励" in render_cliche_block()


def test_term_match_is_case_of_substring_for_two_char_names():
    """2 字人名按子串命中（中文无词边界），这是已知取舍；误报由重试消化。"""
    hits = find_cliche_names({"theme": "王朝陆沉之后"})
    assert [h.term for h in hits] == ["陆沉"]
    assert find_cliche_names({"theme": "楚风汉韵"}) == []


# ---------------------------------------------------------------------------
# 4. 词根模板：命中/放行
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["玄天阁", "幽冥派", "星辰殿", "万剑谷", "无极教"])
def test_sect_template_hits(name):
    hits = find_cliche_names({"novel_payload": {"theme": f"他加入了{name}。"}})
    assert hits and hits[0].term == name
    assert hits[0].kind == "sect"


@pytest.mark.parametrize("name", ["白云宗", "天台宗", "龙门石窟"])
def test_sect_template_allows_real_faith_and_place_names(name):
    assert find_cliche_names({"novel_payload": {"theme": f"{name}在山上"}}) == []


@pytest.mark.parametrize("text", ["凌霄殿", "凌霄宝殿", "凌云寺", "凌云山"])
def test_canonical_myth_and_real_temple_names_are_not_flagged(text):
    """凌霄殿/凌霄宝殿是神话地名、凌云寺/凌云山是真实寺庙与地名：天庭题材必需。"""
    assert find_cliche_names({"novel_payload": {"theme": f"天庭的{text}上灯火通明"}}) == []


def test_lingxiao_sect_is_still_banned():
    """词根表让出「凌霄」之后，整词 凌霄宗 仍然硬禁（命中率不受影响）。"""
    hits = find_cliche_names({"novel_payload": {"theme": "他拜入凌霄宗"}})
    assert [h.term for h in hits] == ["凌霄宗"]


# ---------------------------------------------------------------------------
# 5. distill 重试：带纠正段，且基准 prompt 只发一次
# ---------------------------------------------------------------------------


async def test_retry_with_cliche_correction_then_success():
    dirty = _base_output(title="青云宗外门少年", hook="他在青云宗外门扫了三年地。")
    llm = _ScriptedLLM([dirty, _base_output()])
    out = await distill_mod.distill(_cell("玄幻题材信号"), llm)

    assert out.title == "林间旧祠堂"
    assert llm.calls == 2
    # 第一次是干净的基准 prompt，不带纠正段
    assert CORRECTION_HEADER not in llm.prompts[0]
    assert "上一次输出" not in llm.prompts[0]
    # 第二次在基准 prompt 之后追加纠正段，点名命中的词
    assert llm.prompts[1].startswith(llm.prompts[0])
    assert CORRECTION_HEADER in llm.prompts[1]
    assert "AI 惯用名" in llm.prompts[1]
    assert "青云宗" in llm.prompts[1]
    assert "不得再用同类模板" in llm.prompts[1]


async def test_all_attempts_dirty_raises_and_does_not_persist():
    dirty = _base_output(title="青云宗外门少年")
    llm = _ScriptedLLM([dirty])  # 每次都给脏结果
    # W458：重试用尽后 `raise last` 保留真实异常类型（不再包成 InspirationError），
    # 否则 pipeline 会把「内容需要人看」误判成系统故障、计入连续失败。
    with pytest.raises(ClicheNameError) as exc:
        await distill_mod.distill(_cell("玄幻题材信号"), llm)
    assert llm.calls == DISTILL_RETRIES + 1
    assert "出现 AI 惯用名" in str(exc.value)
    assert "青云宗" in str(exc.value)
    # 第三次之后不再追加纠正段（没有下一次请求了）
    assert llm.prompts[-1].count(CORRECTION_HEADER) >= 1


async def test_non_cliche_failure_also_gets_correction():
    llm = _ScriptedLLM([_base_output(title=""), _base_output()])
    out = await distill_mod.distill(_cell("玄幻题材信号"), llm)
    assert out.title == "林间旧祠堂"
    assert llm.calls == 2
    assert CORRECTION_HEADER in llm.prompts[1]
    assert "title 为空" in llm.prompts[1]


def test_correction_never_leaks_signal_titles():
    """纠正段只带命中词与原因，绝不把采集信号的标题回喂给模型。"""
    with pytest.raises(ClicheNameError) as exc:
        check_cliche_names({"title": "陈默"})
    correction = build_correction(exc.value)
    assert "陈默" in correction
    assert "测试信号标题" not in correction
    assert "玄幻题材信号" not in correction
