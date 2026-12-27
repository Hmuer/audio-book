"""W398：灵感占位符改造（纯函数 + distill 校验/重试/落库 + 比对归一 + 详情 API）。

不调真实 LLM / 网络 / 付费；LLM 用剧本 stub。
"""
from __future__ import annotations

import json
from datetime import UTC, date, datetime

import pytest

from backend.app.services.inspiration import dedupe as dedupe_mod
from backend.app.services.inspiration import distill as distill_mod
from backend.app.services.inspiration import originality as orig_mod
from backend.app.services.inspiration import pipeline as pipeline_mod
from backend.app.services.inspiration import prompts
from backend.app.services.inspiration.profile import build_cells
from backend.app.services.inspiration.types import (
    DistilledInspiration,
    InspirationError,
    Signal,
)
from backend.app.services.naming import placeholders as ph
from backend.app.services.naming.placeholders import (
    GENDER_TO_FILTER,
    ERA_TO_FILTER,
    ROLES_BY_KIND,
    PlaceholderValidationError,
)

NOW = datetime(2026, 12, 20, 2, 0, tzinfo=UTC)


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------

def _signal(title: str = "玄幻题材信号", idx: int = 0) -> Signal:
    return Signal(
        sid=f"s{idx}_a1b2c3d4", title=title, url=f"https://example.com/{idx}",
        excerpt="摘录", source_id=1, source_name="测试来源", source_type="html",
        weight=1.0, published=NOW, fetched_at=NOW,
        meta_json={"genre_major": "玄幻", "tags": ["系统"], "platform": "测试平台"},
    )


def _cell():
    cells = build_cells([_signal()])
    assert len(cells) == 1
    return cells[0]


def _slots() -> list[dict]:
    return [
        {"slot": "P1", "kind": "P", "role": "protagonist", "gender": "female",
         "era": "ancient", "tone": ["清冷"], "count": 1},
        {"slot": "SECT1", "kind": "SECT", "role": "antagonist_faction",
         "gender": None, "era": "ancient", "tone": ["邪道"], "count": 1},
        {"slot": "ITEM1", "kind": "ITEM", "role": "key_item",
         "gender": None, "era": "ancient", "tone": ["攻"], "count": 1},
        {"slot": "PLACE1", "kind": "PLACE", "role": "core_scene",
         "gender": None, "era": "ancient", "tone": ["幽"], "count": 1},
    ]


def _theme_text() -> str:
    seg = "{{P1}}被{{SECT1}}逐出宗门后，带着{{ITEM1}}在{{PLACE1}}重新开始。"
    text = seg * 12
    assert ph.estimate_rendered_length(text) >= 200
    return text


def _payload(**overrides) -> dict:
    data = {
        "title": "被逐出宗门后的隐忍反杀",
        "logline": "{{P1}}被{{SECT1}}逐出后，带着{{ITEM1}}重新杀回。",
        "recommended_type": "drama",
        "audience": "male",
        "audience_detail": "18-30 岁男性",
        "genre_major": "玄幻",
        "genre_minor": "东方玄幻",
        "theme": "{{P1}}被至亲背叛后的隐忍反杀",
        "hook": "{{P1}}在雨夜被{{SECT1}}除名。",
        "protagonist_json": {
            "identity": "{{P1}}——{{SECT1}}外门弟子", "desire": "洗清污名",
            "obstacle": "{{SECT1}}长老追杀", "golden_finger": "{{ITEM1}}",
        },
        "rhythm": "每集一个反转",
        "platform_advice": "竖屏短剧平台",
        "monetization_advice": "分账 + 付费",
        "scale_json": {"episodes": 48, "duration_sec": 110},
        "novel_payload": {
            "audience": "male", "genre": "玄幻", "subgenre": "东方玄幻",
            "theme": _theme_text(), "notes": "",
            "target_chapters": 80, "words_per_chapter": 2800,
        },
        "drama_payload": {
            "style": "2D赛璐璐动画", "episodes_target": 48,
            "duration_target_sec": 110, "aspect_ratio": "9:16",
            "visual_refs": "{{PLACE1}}雨夜、{{ITEM1}}微光",
        },
        "inference_notes": (
            "episodes_target：48 集，按题材叙事容量推；"
            "duration_target_sec：110 秒，按投放平台推；"
            "style：2D赛璐璐动画，按题材推"
        ),
        "name_slots": _slots(),
        "scores": {"heat": 80, "competition": 50, "gap": 70,
                   "feasibility": 80, "total": 71},
        "source_ids": [],
    }
    data.update(overrides)
    return data


class _ScriptedLLM:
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
# 1. 纯函数：解析 / 渲染 / 枚举 / title
# ---------------------------------------------------------------------------

def test_parse_extract_and_render_placeholders():
    text = "{{P1}}在{{SECT1}}被逐，{{P1}}带{{ITEM1}}归来。"
    assert ph.find_placeholders(text) == ["P1", "SECT1", "P1", "ITEM1"]
    assert ph.find_bad_placeholders(text) == []
    rendered = ph.render_text(
        text, {"P1": "沈清禾", "SECT1": "落霞宗", "ITEM1": "断水刃"},
    )
    assert rendered == "沈清禾在落霞宗被逐，沈清禾带断水刃归来。"
    assert ph.render_text("{{P1}}/{{X9}}", {"P1": "甲"}) == "甲/{{X9}}"
    assert ph.render_text("{{P1}}", {}, missing="empty") == ""
    with pytest.raises(PlaceholderValidationError):
        ph.render_text("{{P1}}", {}, missing="raise")


def test_bad_placeholder_syntax_detected():
    for bad in ("{{p1}}", "{{P0}}", "{{P100}}", "{{XX1}}", "{{P1}", "P1}}", "{{ P1 }}"):
        assert ph.find_bad_placeholders(bad), bad


def test_slot_spec_enum_validation():
    ok = ph.slot_spec_errors(_slots())
    assert ok == []
    bad_cases = [
        {"slot": "P1", "kind": "SECT", "role": "protagonist"},       # 前缀/kind 不一致
        {"slot": "P1", "kind": "P", "role": "boss"},                  # role 非法
        {"slot": "P1", "kind": "P", "role": "protagonist", "gender": "x"},
        {"slot": "P1", "kind": "P", "role": "protagonist", "era": "future"},
        {"slot": "P1", "kind": "P", "role": "protagonist", "count": 0},
        {"slot": "P1", "kind": "P", "role": "protagonist", "tone": "清冷"},
        {"slot": "P1", "kind": "P", "role": "protagonist", "extra": 1},
        {"slot": "P1", "kind": "P"},
        {"slot": "BAD1", "kind": "P", "role": "protagonist"},
    ]
    for spec in bad_cases:
        errs = ph.slot_spec_errors([spec])
        assert errs, f"应拒绝：{spec}"
    # 重复 slot
    dup = _slots()[0]
    assert any("重复" in e for e in ph.slot_spec_errors([dup, dict(dup)]))


def test_role_enum_is_fixed_per_kind():
    for kind, roles in ROLES_BY_KIND.items():
        assert kind in ph.KINDS
        assert roles and all(isinstance(r, str) and r for r in roles)
        for role in roles:
            assert role in ph.ROLE_LABELS
    # 每个 kind 的 role 不少于 2 个、无重复
    for kind, roles in ROLES_BY_KIND.items():
        assert len(set(roles)) == len(roles) and len(roles) >= 2, kind


def test_title_rules():
    assert ph.validate_title("被逐出宗门后的隐忍反杀") == []
    assert any("占位符" in e for e in ph.validate_title("{{P1}}的逆袭"))
    assert any("书名号" in e for e in ph.validate_title("《逐出宗门》"))
    # 后缀型专名（落霞宗 不在 W388 禁词表里）
    errs = ph.validate_title("落霞宗外门少年")
    assert errs and "专名" in errs[0]
    # 姓氏启发式只做 L2：title 硬校验不因「王牌」这类主题词误杀
    assert ph.validate_title("王牌保镖的逆袭") == []
    assert any("王牌" in w for w in ph.lint_payload(
        {"title": "王牌保镖的逆袭"}, [{"slot": "P1", "kind": "P",
                                      "role": "protagonist"}]))


# ---------------------------------------------------------------------------
# 2. validate_payload：一一对应 / 裁剪未引用 / 语法
# ---------------------------------------------------------------------------

def test_unreferenced_slots_are_trimmed_not_rejected():
    slots = _slots() + [
        {"slot": "ORG1", "kind": "ORG", "role": "protagonist_org",
         "gender": None, "era": "ancient", "tone": ["正统"], "count": 1},
        {"slot": "WORK1", "kind": "WORK", "role": "core_work",
         "gender": None, "era": None, "tone": ["热血"], "count": 1},
    ]
    res = ph.validate_payload(_payload(), slots)
    assert res.ok, res.errors
    assert res.dropped_slots == ["ORG1", "WORK1"]
    kept = {s["slot"] for s in res.kept_slots}
    assert kept == {"P1", "SECT1", "ITEM1", "PLACE1"}


def test_text_referencing_undeclared_slot_is_rejected():
    payload = _payload(logline="{{P9}}从{{SECT1}}逃出。")
    res = ph.validate_payload(payload, _slots())
    assert not res.ok
    assert any("P9" in e for e in res.errors)


def test_bad_syntax_in_payload_is_rejected():
    payload = _payload(hook="{{p1}}在雨夜被除名。")
    res = ph.validate_payload(payload, _slots())
    assert not res.ok
    assert any("非法占位符语法" in e for e in res.errors)


def test_slot_preservation_check():
    before = {"logline": "{{P1}}被{{SECT1}}逐出", "theme": "{{P1}}的逆袭"}
    assert ph.check_slots_preserved(before, {"logline": "{{P1}}被{{SECT1}}逐出并归来",
                                             "theme": "{{P1}}的逆袭"}) == []
    lost = ph.check_slots_preserved(before, {"logline": "{{P1}}被逐出", "theme": "{{P1}}的逆袭"})
    assert lost and any("丢失" in e and "SECT1" in e for e in lost)
    added = ph.check_slots_preserved(before, {"logline": "{{P1}}被{{SECT1}}逐出，{{ORG1}}旁观",
                                              "theme": "{{P1}}的逆袭"})
    assert added and any("新增" in e and "ORG1" in e for e in added)


# ---------------------------------------------------------------------------
# 3. 比对归一 / 长度估算 / 起名参数映射
# ---------------------------------------------------------------------------

def test_normalize_for_comparison_removes_placeholders():
    assert ph.normalize_for_comparison("{{P1}}被{{SECT1}}逐出") == "被逐出"
    assert ph.normalize_for_comparison("{{P1}}") == ""
    assert ph.normalize_for_comparison("无占位文本") == "无占位文本"


def test_theme_length_uses_rendered_estimate():
    # 40 个 {{P1}}：原长 240 + 正文 120 = 360，估算 360 − 3×40 = 240 ≥ 200
    ok_theme = "{{P1}}" * 40 + "正文内容" * 30
    assert len(ok_theme) > 200
    assert ph.estimate_rendered_length(ok_theme) == len(ok_theme) - 120
    payload = _payload()
    payload["novel_payload"]["theme"] = ok_theme
    distill_mod.validate_distilled(DistilledInspiration.model_validate(payload), cell=_cell())

    # 原长 205 ≥ 200，但估算 205 − 3×30 = 115 < 200 → 拒绝
    short_theme = "{{P1}}" * 30 + "字" * 25
    assert len(short_theme) == 205 and ph.estimate_rendered_length(short_theme) == 115
    payload2 = _payload()
    payload2["novel_payload"]["theme"] = short_theme
    with pytest.raises(InspirationError, match="渲染后估算"):
        distill_mod.validate_distilled(
            DistilledInspiration.model_validate(payload2), cell=_cell(),
        )


def test_naming_params_mapping():
    assert GENDER_TO_FILTER == {"male": "男", "female": "女", "unknown": "中性"}
    assert ERA_TO_FILTER == {"modern": "现代", "ancient": "古风", "xianxia": "古风"}
    params = ph.slots_to_naming_params(_slots()[0])
    # W402：tone 只传单个合法词（naming generate 契约）
    assert params == {"kind": "P", "count": 1, "gender": "女", "era": "古风", "tone": "清冷"}
    sect = ph.slots_to_naming_params(_slots()[1])
    assert sect == {"kind": "SECT", "count": 1, "era": "古风", "tone": "邪道"}
    assert "gender" not in sect
    modern = ph.slots_to_naming_params(
        {"slot": "P2", "kind": "P", "role": "supporting", "gender": "male",
         "era": "modern", "tone": [], "count": 2},
    )
    assert modern == {"kind": "P", "count": 2, "gender": "男", "era": "现代"}
    xianxia = ph.slots_to_naming_params(
        {"slot": "P3", "kind": "P", "role": "supporting", "gender": "unknown",
         "era": "xianxia", "tone": ["灵动"], "count": 1},
    )
    assert xianxia["gender"] == "中性" and xianxia["era"] == "古风"
    assert xianxia["tone"] == "灵动"
    assert ph.slot_label(_slots()[0]) == "待命名·主角（女·古风）"


def test_naming_params_tone_only_legal_single_value():
    """W402：tone 必须落在该 kind 词表内且只取第一个合法值；无合法值则不传。"""
    from backend.app.services.naming import kinds as naming_kinds

    # PLACE 词表：仙/幽/荒/市/秘境；「孤绝」非法 → 整个 tone 不传（不返回非法值）
    place_bad = ph.slots_to_naming_params({
        "slot": "PLACE1", "kind": "PLACE", "role": "core_scene",
        "gender": None, "era": "ancient", "tone": ["孤绝", "冷清"], "count": 1,
    })
    assert "tone" not in place_bad
    assert place_bad == {"kind": "PLACE", "count": 1, "era": "古风"}
    # 数组里既有非法也有合法 → 取第一个合法值（单个字符串）
    place_mixed = ph.slots_to_naming_params({
        "slot": "PLACE1", "kind": "PLACE", "role": "core_scene",
        "gender": None, "era": "ancient", "tone": ["孤绝", "幽", "秘境"], "count": 1,
    })
    assert place_mixed["tone"] == "幽"
    # 未提供 tone → 不传
    no_tone = ph.slots_to_naming_params({
        "slot": "ITEM1", "kind": "ITEM", "role": "key_item",
        "gender": None, "era": None, "tone": None, "count": 1,
    })
    assert "tone" not in no_tone
    # P 词表里任意合法 tone 都只返回单个字符串，且与 naming.kinds 词表一致
    p_vocab = naming_kinds.filter_options("P")["tone"]
    for tone in p_vocab:
        out = ph.slots_to_naming_params({
            "slot": "P1", "kind": "P", "role": "protagonist",
            "gender": "female", "era": "ancient", "tone": [tone], "count": 1,
        })
        assert out["tone"] == tone and isinstance(out["tone"], str)
    # 每个 kind 的合法 tone 都能被识别、非法值一律丢弃
    for kind in naming_kinds.KINDS:
        vocab = naming_kinds.filter_options(kind).get("tone") or []
        assert vocab, kind
        spec = {"slot": f"{kind}1", "kind": kind, "role": ROLES_BY_KIND[kind][0],
                "gender": None, "era": None, "tone": ["完全不存在的词", vocab[0]],
                "count": 1}
        assert ph.slots_to_naming_params(spec)["tone"] == vocab[0]
        spec_bad = dict(spec, tone=["完全不存在的词"])
        assert "tone" not in ph.slots_to_naming_params(spec_bad)


def test_old_null_slots_skip_checks():
    assert ph.parse_name_slots(None) is None
    assert ph.lint_payload({"title": "旧标题有林晚"}, None) == []
    assert ph.validate_payload({"title": "旧标题"}, None).ok


def test_dedupe_no_longer_collides_on_placeholder_only_fields():
    a = {
        "title": "沙雕动画：我在宗门当咸鱼",
        "logline": "{{P1}}被{{SECT1}}逐出", "theme": "{{P1}}的逆袭",
        "protagonist_json": {"identity": "{{P1}}", "desire": "{{P1}}",
                             "obstacle": "{{P1}}", "golden_finger": "{{P1}}"},
        "genre_minor": "东方玄幻",
    }
    b = {
        "title": "末世囤货：我的仓库能升级",
        "logline": "{{P1}}重生在{{PLACE1}}", "theme": "{{P1}}的复仇",
        "protagonist_json": {"identity": "{{P1}}", "desire": "{{P1}}",
                             "obstacle": "{{P1}}", "golden_finger": "{{P1}}"},
        "genre_minor": "东方玄幻",
    }
    # 修复前：四要素都是 {{P1}} → 重合 4 ≥ 3 → 误判重复；修复后不撞
    assert dedupe_mod.find_cross_day_duplicate(b, [a]) is None
    # 真实相同文本仍能判重（正向对照）
    c = dict(a)
    assert dedupe_mod.find_cross_day_duplicate(c, [a]) is a
    # 主题去重 key：占位符主题不再全撞；全占位符主题也不退化成空 key
    k1 = dedupe_mod.topic_dedupe_key("玄幻", "{{P1}}的逆袭")
    k2 = dedupe_mod.topic_dedupe_key("玄幻", "{{P1}}的复仇")
    assert k1 != k2
    assert dedupe_mod.topic_dedupe_key("玄幻", "{{P1}}") != dedupe_mod.topic_dedupe_key(
        "玄幻", "{{SECT1}}")

    # 原创性要素：占位符要素归一为空、不参与重合；elements_hash 反映真实内容
    ea = orig_mod.local_elements(a)
    eb = orig_mod.local_elements(b)
    assert ea.protagonist_identity == "" and ea.core_conflict == ""
    assert orig_mod.element_overlap(ea, eb) == []
    a2 = dict(a, protagonist_json={"identity": "{{P1}}被逐出的弟子",
                                   "desire": "{{P1}}想复仇", "obstacle": "长老追杀",
                                   "golden_finger": "{{ITEM1}}"})
    b2 = dict(a2, protagonist_json={"identity": "{{P1}}穿越成猫",
                                    "desire": "{{P1}}想回家", "obstacle": "猫贩子",
                                    "golden_finger": "{{P1}}的爪子"})
    assert orig_mod.elements_hash(orig_mod.local_elements(a2)) != orig_mod.elements_hash(
        orig_mod.local_elements(b2))
    # 只在占位符编号上不同 → 归一后 hash 相同（不因编号不同视为不同故事）
    a3 = dict(a2, protagonist_json=dict(a2["protagonist_json"], identity="{{P2}}被逐出的弟子"))
    assert orig_mod.elements_hash(orig_mod.local_elements(a2)) == orig_mod.elements_hash(
        orig_mod.local_elements(a3))


# ---------------------------------------------------------------------------
# 4. prompt 契约
# ---------------------------------------------------------------------------

def test_distill_prompt_has_placeholder_contract():
    text = prompts.render_distill_prompt(_cell().to_view())
    assert "所有具名实体一律用占位符" in text
    for kind in ph.KINDS:
        assert f"{{{{{kind}n}}}}" in text or kind in text
    assert "name_slots" in text
    assert "零占位符" in text and "书名号" in text
    # 10 类与 role 枚举注入
    roles_line = prompts.render_slot_roles()
    for kind, roles in ROLES_BY_KIND.items():
        assert f"{kind}（" in roles_line
        for role in roles:
            assert role in roles_line
    # W388 命名条款保留（禁词清单仍在 prompt 里）
    assert "AI 惯用名" in text and "青云宗" in text
    # JSON 示例里给出 name_slots 与占位符用法
    assert '"name_slots"' in text
    assert '"logline": "{{P1}}' in text or "{{P1}}" in text


# ---------------------------------------------------------------------------
# 5. distill：校验 + 重试纠正 + 裁剪
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_distill_valid_payload_prunes_unreferenced_slot():
    data = _payload()
    data["name_slots"] = _slots() + [
        {"slot": "ORG1", "kind": "ORG", "role": "protagonist_org",
         "gender": None, "era": "ancient", "tone": ["正统"], "count": 1},
    ]
    llm = _ScriptedLLM([data])
    out = await distill_mod.distill(_cell(), llm)
    assert llm.calls == 1
    assert {s["slot"] for s in out.name_slots} == {"P1", "SECT1", "ITEM1", "PLACE1"}
    assert "{{P1}}" in out.logline and "{{P1}}" in out.novel_payload["theme"]


@pytest.mark.asyncio
async def test_distill_undeclared_slot_autofilled_in_one_call():
    """W444：只是「引用了没声明的槽」不再整条丢弃，也不再多花一次 LLM 调用。

    12-27 事故里 `PlaceholderRuleError: WORK1` 直接丢掉整条候选；现在补一个
    契约合法的中性槽（kind 取前缀、P1→protagonist、P≥2→supporting、gender/era
    留空），起名阶段可再调。真规格错（role 非法、kind 与前缀不符、语法错）
    仍然抛错走纠正重试，见 test_validate_distilled_rejects_bad_slot_specs。
    """
    data = _payload(logline="{{P1}}被{{SECT1}}逐出，又被{{P9}}追杀。")
    llm = _ScriptedLLM([data])
    out = await distill_mod.distill(_cell(), llm)
    assert llm.calls == 1, "可修复的校验错不该再烧一次 LLM 调用"
    assert "{{P9}}" in out.logline
    slots = {s["slot"]: s for s in out.name_slots}
    assert "P9" in slots
    assert slots["P9"]["kind"] == "P"
    assert slots["P9"]["role"] == "supporting"
    assert slots["P9"]["gender"] is None and slots["P9"]["era"] is None
    assert slots["P1"]["role"] == "protagonist"
    assert distill_mod.CORRECTION_HEADER not in llm.prompts[0]


@pytest.mark.asyncio
async def test_distill_two_dirty_attempts_raises_and_never_returns():
    bad = _payload(title="{{P1}}的逆袭")
    llm = _ScriptedLLM([bad, bad, bad])
    with pytest.raises(InspirationError, match="占位符"):
        await distill_mod.distill(_cell(), llm)
    assert llm.calls == distill_mod.DISTILL_RETRIES + 1
    # 重试纠正段可读（build_correction 处理占位符错误）
    msg = distill_mod.build_correction(PlaceholderValidationError(["title 不得包含占位符"]))
    assert "占位符" in msg and "name_slots" in msg


@pytest.mark.parametrize("override, needle", [
    ({"hook": "{{p1}}在雨夜被除名。"}, "语法"),
    ({"title": "落霞宗外门少年"}, "专名"),
    ({"title": "《逐出宗门》"}, "书名号"),
])
def test_validate_distilled_rejects_l0_violations(override, needle):
    """L0 硬拒只留「不可自动补齐」的：语法错 / 未占位专名 / 书名号。

    引用未声明槽（原先的 P9 参数）已改为自动补槽，不再是拒收项。
    """
    d = DistilledInspiration.model_validate(_payload(**override))
    with pytest.raises(InspirationError) as ei:
        distill_mod.validate_distilled(d, cell=_cell())
    assert needle in str(ei.value)


@pytest.mark.parametrize("bad_slots", [
    [{"slot": "P1", "kind": "SECT", "role": "protagonist"}],      # 前缀/kind
    [{"slot": "P1", "kind": "P", "role": "boss"}],                 # role 枚举
    [{"slot": "P1", "kind": "P", "role": "protagonist", "gender": "x"}],
])
def test_validate_distilled_rejects_bad_slot_specs(bad_slots):
    data = _payload(name_slots=bad_slots)
    d = DistilledInspiration.model_validate(data)
    with pytest.raises(InspirationError):
        distill_mod.validate_distilled(d, cell=_cell())


def test_validate_distilled_rejects_cliche_names_still():
    d = DistilledInspiration.model_validate(
        _payload(logline="{{P1}}在雨夜遇到了林晚。"),
    )
    with pytest.raises(InspirationError, match="惯用名"):
        distill_mod.validate_distilled(d, cell=_cell())


# ---------------------------------------------------------------------------
# 6. 落库与详情接口兼容
# ---------------------------------------------------------------------------

def test_build_item_persists_name_slots_and_old_rows_stay_null():
    cell = _cell()
    d = DistilledInspiration.model_validate(_payload())
    distill_mod.validate_distilled(d, cell=cell)
    item = pipeline_mod._build_item(
        "run_x", 1, date(2026, 12, 20), d, cell, now=NOW,
    )
    slots = json.loads(item.name_slots_json)
    assert {s["slot"] for s in slots} == {"P1", "SECT1", "ITEM1", "PLACE1"}

    # 无占位符（无专名）也必须写 "[]" 而不是 NULL
    d0 = DistilledInspiration.model_validate(_payload(
        title="被逐出宗门后的隐忍反杀",
        logline="被逐出宗门后的少年重新杀回。",
        theme="至亲背叛后的隐忍反杀",
        hook="雨夜被除名。",
        protagonist_json={"identity": "外门弟子", "desire": "洗清污名",
                          "obstacle": "长老追杀", "golden_finger": "残剑"},
        drama_payload={"style": "2D赛璐璐动画", "episodes_target": 48,
                       "duration_target_sec": 110, "aspect_ratio": "9:16",
                       "visual_refs": "雨夜"},
        novel_payload={"audience": "male", "genre": "玄幻", "subgenre": "东方玄幻",
                       "theme": "少年被逐出宗门后，在雨夜带着残剑重新站起。" * 12,
                       "notes": "", "target_chapters": 80, "words_per_chapter": 2800},
        name_slots=[],
    ))
    distill_mod.validate_distilled(d0, cell=cell)
    item0 = pipeline_mod._build_item("run_y", 1, date(2026, 12, 20), d0, cell, now=NOW)
    assert item0.name_slots_json == "[]"


def test_item_detail_returns_parsed_name_slots_and_old_null_compat():
    from backend.app.api.inspiration_routes import _item_detail
    from backend.app.db.models import InspirationItem

    def _item(name_slots_json):
        return InspirationItem(
            id=1, run_id="run_1", item_date=date(2026, 12, 20),
            title="被逐出宗门后的隐忍反杀",
            logline="{{P1}}被{{SECT1}}逐出后重新杀回。",
            recommended_type="drama", audience="male", genre_major="玄幻",
            genre_minor="东方玄幻", theme="{{P1}}的逆袭",
            hook="{{P1}}在雨夜被除名。",
            protagonist_json=json.dumps(
                {"identity": "{{P1}}", "desire": "复仇",
                 "obstacle": "长老追杀", "golden_finger": "残剑"}, ensure_ascii=False),
            novel_payload_json="{}", drama_payload_json="{}", scale_json="{}",
            dedupe_key="k", name_slots_json=name_slots_json,
            created_at=NOW, updated_at=NOW,
        )

    detail = _item_detail(_item(json.dumps(_slots(), ensure_ascii=False)), [])
    assert [s["slot"] for s in detail["name_slots"]] == ["P1", "SECT1", "ITEM1", "PLACE1"]
    assert detail["name_slots"][0]["role"] == "protagonist"
    assert isinstance(detail["name_warnings"], list)

    # 旧 31 条：NULL → None（不显示占位符 chip），不报错
    old = _item_detail(_item(None), [])
    assert old["name_slots"] is None
    assert old["name_warnings"] == []

    # 新条目无专名：[]（与旧 None 可区分）
    empty = _item_detail(_item("[]"), [])
    assert empty["name_slots"] == []

# ---------------------------------------------------------------------------
# 7. W402：PATCH 编辑接口的占位符保护
# ---------------------------------------------------------------------------

async def _seed_item_with_slots(slots):
    from backend.app.db.models import InspirationItem
    from backend.app.db.session import get_session_factory

    now = datetime.now(UTC).replace(tzinfo=None)
    factory = get_session_factory()
    async with factory() as s:
        item = InspirationItem(
            owner_user_id=None, run_id="run_w402", item_date=date(2026, 12, 20),
            title="被逐出宗门后的隐忍反杀",
            logline="{{P1}}被{{SECT1}}逐出后重新杀回。",
            recommended_type="drama", audience="male", genre_major="玄幻",
            genre_minor="东方玄幻", theme="{{P1}}的逆袭",
            hook="{{P1}}在雨夜被除名。",
            protagonist_json=json.dumps(
                {"identity": "{{P1}}", "desire": "复仇",
                 "obstacle": "长老追杀", "golden_finger": "残剑"}, ensure_ascii=False),
            scale_json="{}", novel_payload_json="{}", drama_payload_json="{}",
            dedupe_key="k_w402", status="new",
            name_slots_json=(
                None if slots is None else json.dumps(slots, ensure_ascii=False)
            ),
            created_at=now, updated_at=now,
        )
        s.add(item)
        await s.commit()
        await s.refresh(item)
        return item.id


def _client(token):
    from httpx import ASGITransport, AsyncClient
    from backend.app.main import app

    return AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test",
        headers={"Authorization": f"Bearer {token}"},
    )


def _two_slots():
    return [
        {"slot": "P1", "kind": "P", "role": "protagonist", "gender": "female",
         "era": "ancient", "tone": ["清冷"], "count": 1},
        {"slot": "SECT1", "kind": "SECT", "role": "antagonist_faction",
         "gender": None, "era": "ancient", "tone": ["邪道"], "count": 1},
    ]


@pytest.mark.asyncio
async def test_patch_rejects_broken_placeholders_422(_isolate_data_dir, admin_token):
    item_id = await _seed_item_with_slots(_two_slots())
    async with _client(admin_token) as c:
        before = (await c.get(f"/api/inspirations/{item_id}")).json()
        cases = [
            ({"logline": "{{p1}}被逐出后重新杀回。"}, "非法占位符语法"),
            ({"logline": "{{P1}}被{{SECT1}}逐出后，{{P1}重新杀回。"}, "非法占位符语法"),
            ({"logline": "{{P1}}被{{ORG9}}逐出后重新杀回。"}, "ORG9"),
            ({"theme": "{{P9}}的逆袭"}, "P9"),
            ({"title": "《逐出宗门》"}, "书名号"),
            ({"title": "{{P1}}的逆袭"}, "占位符"),
            ({"title": "落霞宗外门少年"}, "专名"),
            ({"hook": "{{P1}}在{{SKILL1}}下逃出生天。"}, "SKILL1"),
            ({"novel_payload_json": json.dumps(
                {"theme": "{{P1}}与{{P9}}的较量"}, ensure_ascii=False)}, "P9"),
        ]
        for body, needle in cases:
            r = await c.patch(f"/api/inspirations/{item_id}", json=body)
            assert r.status_code == 422, (body, r.status_code, r.text)
            detail = r.json().get("detail")
            text = detail if isinstance(detail, str) else json.dumps(detail, ensure_ascii=False)
            assert needle in text, (body, text)
            assert "占位符" in text or "title" in text or "非法" in text
        # 422 不落库：文本与 name_slots 都保持原样
        after = (await c.get(f"/api/inspirations/{item_id}")).json()
        assert after["logline"] == before["logline"]
        assert after["title"] == before["title"]
        assert after["name_slots"] == before["name_slots"]


@pytest.mark.asyncio
async def test_patch_rejects_corrupted_slot_specs_422(_isolate_data_dir, admin_token):
    bad_slots = [{"slot": "P1", "kind": "SECT", "role": "protagonist"}]
    item_id = await _seed_item_with_slots(bad_slots)
    async with _client(admin_token) as c:
        r = await c.patch(f"/api/inspirations/{item_id}", json={"theme": "{{P1}}的逆袭"})
        # 文本里引用的 P1 声明为 kind=SECT → 前缀/kind 不一致，拒
        assert r.status_code == 422
        detail = r.json()["detail"]
        assert "不一致" in detail or "前缀" in detail


@pytest.mark.asyncio
async def test_patch_trims_unreferenced_slots_and_detail_consistent(
    _isolate_data_dir, admin_token,
):
    item_id = await _seed_item_with_slots(_two_slots())
    async with _client(admin_token) as c:
        # 去掉全文对 SECT1 的引用 → 自动裁掉 SECT1，只留 P1（不整条拒）
        r = await c.patch(f"/api/inspirations/{item_id}", json={
            "logline": "{{P1}}被逐出后重新杀回。",
        })
        assert r.status_code == 200, r.text
        d = (await c.get(f"/api/inspirations/{item_id}")).json()
        assert d["logline"] == "{{P1}}被逐出后重新杀回。"
        assert [s["slot"] for s in d["name_slots"]] == ["P1"]
        # 详情返回的 slots 与文本引用一致
        assert set(ph.extract_referenced_slots({
            "title": d["title"], "logline": d["logline"], "theme": d["theme"],
            "hook": d["hook"], "protagonist_json": d["protagonist_json"],
            "novel_payload": d["novel_payload"], "drama_payload": d["drama_payload"],
        })) == {s["slot"] for s in d["name_slots"]}

        # 合法编辑（仍引用 P1）保留槽位
        r = await c.patch(f"/api/inspirations/{item_id}", json={
            "theme": "{{P1}}的绝地反杀", "logline": "{{P1}}归来。",
        })
        assert r.status_code == 200
        d2 = (await c.get(f"/api/inspirations/{item_id}")).json()
        assert [s["slot"] for s in d2["name_slots"]] == ["P1"]


@pytest.mark.asyncio
async def test_patch_old_item_null_slots_skips_placeholder_validation(
    _isolate_data_dir, admin_token,
):
    item_id = await _seed_item_with_slots(None)
    async with _client(admin_token) as c:
        # 旧条目：name_slots=null → 保持旧行为，不校验占位符（坏语法/未声明都放行）
        r = await c.patch(f"/api/inspirations/{item_id}", json={
            "logline": "{{p1}}旧条目里的花括号 {{P9}} 不拦。",
            "title": "旧标题也可以改",
        })
        assert r.status_code == 200, r.text
        d = (await c.get(f"/api/inspirations/{item_id}")).json()
        assert d["name_slots"] is None
        assert d["logline"] == "{{p1}}旧条目里的花括号 {{P9}} 不拦。"


@pytest.mark.asyncio
async def test_patch_valid_placeholder_free_new_item_ok(_isolate_data_dir, admin_token):
    """新条目 name_slots=[]：去掉全部占位符后正文合法，可以保存。"""
    item_id = await _seed_item_with_slots([])
    async with _client(admin_token) as c:
        r = await c.patch(f"/api/inspirations/{item_id}", json={
            "logline": "主角被逐出宗门后重新杀回。",
            "theme": "主角的逆袭",
            "hook": "主角在雨夜被除名。",
            "protagonist_json": {"identity": "外门弟子", "desire": "复仇",
                                 "obstacle": "长老追杀", "golden_finger": "残剑"},
        })
        assert r.status_code == 200, r.text
        d = (await c.get(f"/api/inspirations/{item_id}")).json()
        assert d["name_slots"] == []
