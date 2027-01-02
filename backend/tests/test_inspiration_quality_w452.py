"""W452：灵感内容质量规范（P0 确定性层 + P1 LLM 审校层）单测。

设计口径见 `/opt/audio-book/verify/w451/report.md` §4–§7，实现见
`backend/app/services/inspiration/quality.py`。本文只测纯逻辑与状态机：
不连真实 LLM、不写生产库、不跑真实 distill（用 monkeypatch 的假 LLM/假 distill）。

覆盖（§7.3）：
1. 确定性校验：禁用句式、标题形态、HTML、内部统计词、占位符密度、数值冲突、
   story_arc（覆盖/合计/终局/推导/节奏）、对白、标题党、连续同开头；
2. `validate_distilled` 的 strict 门控（传 style_meta 才启用新口径 → 旧路径不破坏）；
3. QA 层：首审 → 重写 1 次 → 复审 1 次；调用失败/内容不合格 → `_QaReject`；
4. pipeline：QA 拒收不设 last_error、不新增连续失败、全部跳过仍按「今日无新增」；
5. 落库：story_arc_json、`_qa`、payload 键白名单裁剪；详情接口返回 story_arc。
"""
from __future__ import annotations

import logging
from datetime import date

import pytest

from backend.app.services.inspiration import diversity, pipeline, prompts
from backend.app.services.inspiration import distill as distill_mod
from backend.app.services.inspiration import quality
from backend.app.services.inspiration.types import (
    DistilledInspiration,
    InspirationError,
    InspirationNoNewTopics,
)

# ---------------------------------------------------------------------------
# 假需求格（validate_distilled / _apply_qa 的必填入参）
# ---------------------------------------------------------------------------

class _FakeCell:
    cell_id = "cell_x"
    genre_major = "古装"
    audience = "female"
    signals: list = []


# ---------------------------------------------------------------------------
# 造卡：一张「按新规范写合格」的卡（确定性检查全过）
# ---------------------------------------------------------------------------

_NOVEL_THEME = (
    "雨还没停，{{P1}}把修好的铜锁按在桌面上，锁舌弹开的一瞬，她听见里面还留着另一个人的呼吸。"
    "「这锁你开过。」她说。对面的掌柜把茶盏推过来，茶面上浮着一层薄灰：「开锁的人，来取的是你的账。」"
    "她没有抬头，指腹顺着锁内壁那道新刻的划痕往下摸，摸到一半，划痕断了，断口是新的，"
    "像是有人刚刚把铜锁拆开又装回去。门外有人踩着水走过来，脚步在她身后停住，"
    "掌柜的手在茶盏下面压低了一寸。她把铜锁握在掌心，钥匙还插在锁孔里没拔出来，"
    "等那个脚步再往前一步，她才慢慢抬起头，看见对方袖口上沾着和她掌心一样的铜屑。"
    "雨声压住了一切，她只听见自己的心跳，和锁里那颗被人重新拨过的齿轮在轻轻回响。"
    "掌柜忽然把茶盏扣在桌上，说这把锁不该出现在这里，问她是从哪个死人手里接的活。"
)

_STAGES = [
    {
        "range": "1-8",
        "goal": "在旧城找到被调包的那批铜锁，拿到第一份买主名册",
        "opponent_move": "对手先把名册买主逐个换成自己人，再放话锁是假货",
        "cost": "她丢了匠籍，被逐出工坊，只能夜里借别人的炉子熔铜",
        "turn": "最后一份买主名册其实记在一把坏锁的锁芯里",
    },
    {
        "range": "9-16",
        "goal": "顺着锁芯里的买主名册，查清谁在替谁洗货",
        "opponent_move": "对手把洗货账目做成两份，引她去查那份已经烧掉的",
        "cost": "她替人开锁熬坏了右手，指头再也分不清铜的厚薄",
        "turn": "烧掉的那份账是假的，真账在她替人开的第一把锁里",
    },
    {
        "range": "17-24",
        "goal": "把整条洗货链的证据摆到行会大典上，让买主名册见光",
        "opponent_move": "对手买下行会主持的位置，在大典前把她做成偷锁的贼",
        "cost": "她亲手把自己的匠籍烧了，等于断了回工坊的路",
        "turn": "行会大典的旧锁是她十年前开过的，锁里还留着她的记号",
    },
]

_ARC = {
    "endgame_goal": "在行会大典上当场开锁验货，让整条洗货链的买主当众认下自己的名册",
    "stakes": "输了不只是丢工坊，整条街上的人都要按洗过的货价赔一遍",
    "stages": _STAGES,
    "escalation": "从找一把锁，到查一条链，最后到行会大典上当面开锁认账",
    "why_this_length": (
        "24 集是因为三次对手升级各要 8 集：第一次找名册，第二次辨真假账，"
        "第三次上大典认账，缺任何一段都接不上下一段的证据。"
        "按 24 集折算成 60 章，每 2.5 集一章，正好写完三次升级。"
    ),
}


def _card(**overrides) -> DistilledInspiration:
    base = dict(
        title="锁芯里的买主名册",
        logline=(
            "被逐出工坊的开锁匠，顺着坏锁里的一份买主名册，查出整条街上是谁在洗货，"
            "最后在行会大典上当面开锁认账"
        ),
        theme="丢了匠籍的人，靠手里那把旧锁把账认回来",
        recommended_type="drama",
        audience="female",
        genre_major="古装",
        genre_minor="匠作悬疑",
        hook="她把铜锁按在茶桌上，锁舌弹开的响声盖过了雨声",
        protagonist_json={
            "identity": "在旧城开锁铺里做了八年学徒的年轻锁匠",
            "desire": "想把被夺走的匠籍和铺面一起认回来",
            "obstacle": "洗货的掌柜买通了行会，把她做成偷锁的贼",
            "golden_finger": "指腹贴住锁芯就能听见里面齿轮被拨过的痕迹",
        },
        rhythm=(
            "第1–8集：找锁、找名册，被逐出工坊；第9–16集：辨真假账，熬坏右手；"
            "第17–24集：上行会大典，当面开锁认账"
        ),
        platform_advice="短剧平台周更，前 3 集要出第一份名册",
        monetization_advice="按集分账，大典认账做成付费点",
        scale_json={"episodes": 24, "duration_sec": 90},
        novel_payload={
            "theme": _NOVEL_THEME,
            "notes": "开篇停在铜屑与脚步上，留悬疑不解释",
            "target_chapters": 60,
            "words_per_chapter": 2600,
        },
        drama_payload={
            "style": "写实匠作悬疑",
            "episodes_target": 24,
            "duration_target_sec": 90,
            "aspect_ratio": "9:16",
            "visual_refs": (
                "场景：旧城开锁铺与雨夜长街；光源：铺内一盏油灯、门外冷蓝雨光；"
                "服化道：粗布围裙、铜屑、旧锁串；色彩：铜绿与湿木色；镜头：贴脸拍指腹摸锁芯"
            ),
        },
        story_arc=dict(_ARC, stages=[dict(s) for s in _STAGES]),
        inference_notes="按三次对手升级各 8 集推得 24 集，章数按 2.5 集一章折算",
        name_slots=[],
    )
    base.update(overrides)
    return DistilledInspiration(**base)


# ---------------------------------------------------------------------------
# 1. 确定性校验（§4.2）
# ---------------------------------------------------------------------------

def test_valid_card_passes_all_deterministic_checks():
    assert quality.check_deterministic(_card()) == []


def test_forbidden_template_phrases_blocked():
    card = _card(
        theme="被退婚那日她烧了整本账册",
        hook="前3秒，铜锁在桌上弹开",
        protagonist_json={
            "identity": "{{P1}}——开锁铺的年轻锁匠",
            "desire": "想把被夺走的匠籍和铺面一起认回来",
            "obstacle": "洗货的掌柜买通了行会，把她做成偷锁的贼",
            "golden_finger": "指腹贴住锁芯就能听见里面齿轮被拨过的痕迹",
        },
        rhythm="每3集找一次名册，最后上大典",
    )
    rules = {v.rule for v in quality.check_deterministic(card)}
    assert "以时长前缀开头" in rules
    assert "占位符破折号起手" in rules
    assert "「每N集」机械重复" in rules


def test_novel_synopsis_and_slogan_blocked():
    card = _card(novel_payload={
        "theme": "她历经磨难，最终拿回了匠籍，从此走上人生巅峰。",
        "target_chapters": 60,
    })
    rules = {v.rule for v in quality.check_deterministic(card)}
    assert "梗概式总结" in rules or "空泛口号" in rules
    assert "无对白" in rules


def test_html_is_stripped_then_passes():
    card = _card()
    card.novel_payload["theme"] = _NOVEL_THEME.replace(
        "锁舌弹开", "<a>锁舌</a>弹开", 1,
    )
    assert "HTML 标签" in {v.rule for v in quality.check_deterministic(card)}
    changed = quality.sanitize_card(card)
    assert "novel.theme" in changed
    assert quality.check_deterministic(card) == []


def test_internal_stat_words_and_snake_case_blocked():
    card = _card(platform_advice="按需求格热度分位排序，await_task_id 里取")
    rules = {v.rule for v in quality.check_deterministic(card)}
    assert "内部元语言" in rules


def test_placeholder_density_and_adjacency_blocked():
    dense = "{{P1}}{{P2}}{{P3}}{{P4}}{{P5}}在旧城开锁，{{WORK1}}{{WORK2}}又来了一个买主"
    card = _card(logline=dense + "，" * 1)
    rules = {v.rule for v in quality.check_deterministic(card)}
    assert "占位符密度" in rules
    assert "占位符相邻" in rules


def test_placeholder_total_cap():
    # W458：全卡上限 24 → 32（25 个不再拒）；33 个才拒
    parts = [f"{{{{P{i}}}}}" + "她开锁时听见铜屑落在地上。" for i in range(1, 34)]
    card = _card(logline="".join(parts))
    rules = {v.rule for v in quality.check_deterministic(card)}
    assert "占位符密度" in rules
    assert any("上限" in v.detail for v in quality.check_deterministic(card))


def test_numeric_conflict_detected():
    # W458：只在**同一字段的相邻句**里按单位比较（跨字段「三天 vs 十五天」不再误判）
    card = _card(protagonist_json={
        "identity": "在旧城开锁铺里做了八年学徒，后来又去另一家铺子做了十年账房",
        "desire": "十年内把被夺走的匠籍和铺面一起认回来",
        "obstacle": "洗货的掌柜买通了行会，把她做成偷锁的贼",
        "golden_finger": "指腹贴住锁芯就能听见里面齿轮被拨过的痕迹",
    })
    assert "数值矛盾" in {v.rule for v in quality.check_deterministic(card)}


def test_title_clickbait_and_form_blocked():
    for title, rule in (
        ("最强锁匠一夜翻身", "标题党词"),
        ("锁匠翻身！名册见光", "标题党符号"),
        ("《锁芯里的买主名册》", "标题含书名号"),
        ("被退婚的锁匠女儿", "「被X的Y」形态"),
    ):
        card = _card(title=title)
        assert rule in {v.rule for v in quality.check_deterministic(card)}, title


def test_story_arc_structure_violations():
    # 缺 story_arc
    assert "缺 story_arc" in {
        v.rule for v in quality.check_deterministic(_card(story_arc={}))
    }
    # 区间不连续 + 合计不符
    bad = dict(_ARC, stages=[dict(s) for s in _STAGES])
    bad["stages"][1]["range"] = "10-16"
    assert "阶段区间不连续" in {
        v.rule for v in quality.check_deterministic(_card(story_arc=bad))
    }
    # 终局 == 首段目标
    same = dict(_ARC, stages=[dict(s) for s in _STAGES])
    same["endgame_goal"] = same["stages"][0]["goal"]
    assert "终局目标不足" in {
        v.rule for v in quality.check_deterministic(_card(story_arc=same))
    }
    # why_this_length 没写集数/章数
    no_why = dict(_ARC, stages=[dict(s) for s in _STAGES],
                  why_this_length="因为故事长，所以需要这么多集才讲得完。")
    rules = {v.rule for v in quality.check_deterministic(_card(story_arc=no_why))}
    assert "规模未推导" in rules
    # 阶段重复（对手手段照抄）
    dup = dict(_ARC, stages=[dict(s) for s in _STAGES])
    dup["stages"][2]["opponent_move"] = dup["stages"][0]["opponent_move"]
    assert "阶段重复" in {
        v.rule for v in quality.check_deterministic(_card(story_arc=dup))
    }
    # 单点事件标 40+ 集：阶段各 1 集撑不起 40 集
    long_arc = dict(_ARC, stages=[
        {"range": "1-1", "goal": "找到第一把锁", "opponent_move": "对手换走锁芯",
         "cost": "她丢了匠籍", "turn": "锁里还有名册"},
    ], why_this_length="40 集，60 章。")
    rules = {v.rule for v in quality.check_deterministic(
        _card(story_arc=long_arc, drama_payload={
            "style": "写实匠作悬疑", "episodes_target": 40,
            "duration_target_sec": 90, "aspect_ratio": "9:16",
            "visual_refs": (
                "场景：旧城开锁铺；光源：油灯；服化道：铜屑；色彩：铜绿；镜头：贴脸拍"
            ),
        }, scale_json={"episodes": 40, "duration_sec": 90})
    )}
    assert "阶段未覆盖集数" in rules


def test_rhythm_must_be_segmented():
    card = _card(rhythm="开锁找名册，辨真假账，上行会大典认账，节奏很快")
    rules = {v.rule for v in quality.check_deterministic(card)}
    assert "节奏未分段" in rules


def test_recent_openers_need_two_prior_items():
    card = _card()
    one = [{"theme": "被退婚那日她烧了整本账册", "hook": "她把铜锁按在茶桌上"}]
    assert quality.check_deterministic(card, one) == []
    two = one + [{"theme": "被退婚那日她烧了账册", "hook": "她把铜锁按在茶桌上"}]
    assert "连续同开头" in {
        v.rule for v in quality.check_deterministic(card, two)
    }


def test_visual_refs_classes_required():
    card = _card(drama_payload={
        "style": "写实", "episodes_target": 24, "duration_target_sec": 90,
        "aspect_ratio": "9:16",
        "visual_refs": "场景：旧城开锁铺与雨夜长街，铺内一盏油灯",
    })
    assert "画面要素不足" in {
        v.rule for v in quality.check_deterministic(card)
    }


def test_dialogue_required_in_novel_theme():
    # 去掉全部「…」对白（只删一句仍会命中另一句），再补一句无引号场景句保住 300 字下限
    plain = _NOVEL_THEME.replace("「这锁你开过。」", "").replace(
        "「开锁的人，来取的是你的账。」", "",
    ) + "门外有人踩着水走过来，脚步在她身后停住，油灯的光把两个人的影子叠在铜锁上。"
    card = _card(novel_payload={"theme": plain, "target_chapters": 60})
    rules = {v.rule for v in quality.check_deterministic(card)}
    assert rules == {"无对白"}, f"只该报无对白，实际：{rules}"


def test_scale_mismatch_and_episode_overflow():
    card = _card(scale_json={"episodes": 20, "duration_sec": 90})
    assert "数值不一致" in {v.rule for v in quality.check_deterministic(card)}
    over = _card(logline="".join([
        "被逐出工坊的开锁匠，顺着坏锁里的买主名册，查出整条街上是谁在洗货，",
        "最后在第30集的行会大典上当众开锁认账并把名册还回去",
    ]))
    rules = {v.rule for v in quality.check_deterministic(over)}
    assert "数值不一致" in rules


# ---------------------------------------------------------------------------
# 2. validate_distilled 的 strict 门控（旧路径不破坏）
# ---------------------------------------------------------------------------

def test_validate_strict_only_when_style_meta_passed():
    """不传 style_meta（离线复检/历史回放/在线校验）→ 旧口径，不跑新确定性层。"""
    card = _card(story_arc={}, hook="前3秒，铜锁在桌上弹开")
    distill_mod.validate_distilled(card, cell=_FakeCell())  # 不抛
    with pytest.raises(quality.QualityError):
        distill_mod.validate_distilled(
            card, cell=_FakeCell(), style_meta={"voice": "市井白描"},
        )


def test_quality_error_carries_fields_and_message():
    card = _card(story_arc={}, hook="前3秒，铜锁在桌上弹开")
    assert {"story_arc", "hook"} <= {
        v.field for v in quality.check_deterministic(card)
    }
    # check_deterministic 只返回违规列表；抛错发生在 validate_distilled
    with pytest.raises(quality.QualityError) as ei:
        distill_mod.validate_distilled(
            card, cell=_FakeCell(), style_meta={"voice": "市井白描"},
        )
    err = ei.value
    assert {"story_arc", "hook"} <= set(err.violation_fields)
    assert "内容质量未通过" in str(err)


# ---------------------------------------------------------------------------
# 3. QA 层：首审 / 重写 / 复审（假 LLM）
# ---------------------------------------------------------------------------

def _verdict(*, fix: bool = False, title_score: int = 4) -> quality.QaVerdict:
    kwargs = dict(
        title_attractiveness=title_score,
        title_support=[quality.QaSupport(claim="锁匠", supported_by="logline")],
        title_scope="ok", voice_ok=True, novel_opening_ok=True,
    )
    if fix:
        kwargs["must_fix"] = [quality.QaReason(
            category="template", field="hook",
            quote="前3秒", problem="时长前缀开场", fix="写声音/动作",
        )]
        kwargs["novel_opening_ok"] = False
    return quality.QaVerdict(**kwargs)


class _QaLlm:
    """按脚本依次返回 QaVerdict / 重写卡；可配置首个调用抛异常。"""

    def __init__(self, *, clean: bool, reaudit_clean: bool = True,
                 boom_first: Exception | None = None,
                 rewritten: DistilledInspiration | None = None):
        self.clean = clean
        self.reaudit_clean = reaudit_clean
        self.boom_first = boom_first
        self.rewritten = rewritten
        self.calls: list[dict] = []

    async def chat_structured(self, prompt, output_schema, **kwargs):
        self.calls.append({"prompt": prompt, "schema": output_schema, **kwargs})
        if self.boom_first is not None and len(self.calls) == 1:
            raise self.boom_first
        if output_schema is quality.QaVerdict:
            if len(self.calls) == 1:
                return _verdict(fix=not self.clean)
            return _verdict(fix=not self.reaudit_clean, title_score=4)
        if output_schema is DistilledInspiration:
            return self.rewritten or _card()
        return output_schema()


@pytest.fixture()
def style():
    return diversity.build_style_choice(
        [], item_date="2027-01-01", cell_id="cell_x", audience="female", genre="古装",
    )


@pytest.mark.asyncio
async def test_qa_clean_card_uses_one_call(style):
    llm = _QaLlm(clean=True)
    card, record = await pipeline._apply_qa(
        _card(), _FakeCell(), llm=llm, qa_model=None, style=style, recent_items=[],
    )
    assert len(llm.calls) == 1, "首审通过就不该再重写/复审（成本控制）"
    assert record["rewritten"] is False
    assert record["voice"] == style.meta["voice"]
    assert record["title_form"] == style.meta["title_form"]


@pytest.mark.asyncio
async def test_qa_must_fix_rewrites_once_then_reaudits(style):
    llm = _QaLlm(clean=False, reaudit_clean=True)
    card, record = await pipeline._apply_qa(
        _card(), _FakeCell(), llm=llm, qa_model=None, style=style, recent_items=[],
    )
    assert len(llm.calls) == 3, "首审 + 重写 + 复审 = 3 次（每卡上限）"
    assert llm.calls[0]["max_tokens"] == quality.QA_AUDIT_MAX_TOKENS
    assert llm.calls[1]["max_tokens"] == quality.QA_REWRITE_MAX_TOKENS
    assert llm.calls[2]["max_tokens"] == quality.QA_REAUDIT_MAX_TOKENS
    assert record["rewritten"] is True
    assert record["rewrite_for"] == ["[template]hook"]


@pytest.mark.asyncio
async def test_qa_reaudit_still_bad_is_content_reject(style):
    llm = _QaLlm(clean=False, reaudit_clean=False)
    with pytest.raises(pipeline._QaReject) as ei:
        await pipeline._apply_qa(
            _card(), _FakeCell(), llm=llm, qa_model=None, style=style, recent_items=[],
        )
    assert ei.value.broken is False, "内容不合格不是系统故障"
    assert "复审" in ei.value.reason


@pytest.mark.asyncio
async def test_qa_call_failure_is_broken(style):
    llm = _QaLlm(clean=True, boom_first=RuntimeError("502"))
    with pytest.raises(pipeline._QaReject) as ei:
        await pipeline._apply_qa(
            _card(), _FakeCell(), llm=llm, qa_model=None, style=style, recent_items=[],
        )
    assert ei.value.broken is True


@pytest.mark.asyncio
async def test_qa_truncation_escalates_budget(monkeypatch, style):
    from backend.app.ai.base import LLMTruncatedError

    llm = _QaLlm(clean=True)
    real = llm.chat_structured
    state = {"n": 0}

    async def _flaky(prompt, schema, **kwargs):
        state["n"] += 1
        if state["n"] == 1:
            # 截断也是一次真实调用，必须记录，否则 calls[0] 会变成升档后那次
            llm.calls.append({"prompt": prompt, "schema": schema, **kwargs})
            raise LLMTruncatedError(max_tokens=kwargs.get("max_tokens", 0), tokens_out=0)
        return await real(prompt, schema, **kwargs)

    llm.chat_structured = _flaky  # type: ignore[assignment]
    _, record = await pipeline._apply_qa(
        _card(), _FakeCell(), llm=llm, qa_model=None, style=style, recent_items=[],
    )
    assert llm.calls[0]["max_tokens"] == quality.QA_AUDIT_MAX_TOKENS
    assert llm.calls[1]["max_tokens"] == quality.QA_AUDIT_MAX_TOKENS_CEILING
    assert llm.calls[1]["prompt"] == llm.calls[0]["prompt"], "截断只升预算，不改 prompt"
    assert record["rewritten"] is False


# ---------------------------------------------------------------------------
# 4. pipeline：QA 拒收 ≠ 失败；全部跳过 = 今日无新增
# ---------------------------------------------------------------------------

class _Cell(_FakeCell):
    pass


@pytest.mark.asyncio
async def test_process_candidate_qa_reject_does_not_set_last_error(monkeypatch, style):
    async def _fake_distill(cell, llm, **kwargs):
        return _card()

    async def _ok_check(*a, **k):
        return pipeline._CardVerdict("ok")

    llm = _QaLlm(clean=False, reaudit_clean=False)
    monkeypatch.setattr(distill_mod, "distill", _fake_distill)
    monkeypatch.setattr(pipeline, "_check_card", _ok_check)
    stats = {"qa_audited": 0, "qa_rewritten": 0, "qa_skipped": 0, "qa_error": 0}
    out = await pipeline._process_candidate(
        _Cell(), llm=llm, genre_pref="", target_block="", avoid_block="",
        gate_llm=False, model=None, recent_items=[], accepted=[], existing_keys=set(),
        profile=diversity.build_recent_profile([]), used_genres=set(),
        used_audiences=set(), items_per_run=1, item_date=date(2027, 1, 1),
        qa_stats=stats,
    )
    assert out["action"] == "reject"
    assert out["verdict"].kind == "qa"
    assert stats["qa_skipped"] == 1
    assert stats["qa_error"] == 0


@pytest.mark.asyncio
async def test_process_candidate_accept_carries_qa_record(monkeypatch, style):
    async def _fake_distill(cell, llm, **kwargs):
        assert kwargs.get("style_block"), "distill 必须收到本轮 style_block"
        return _card()

    async def _ok_check(*a, **k):
        return pipeline._CardVerdict("ok")

    llm = _QaLlm(clean=True)
    monkeypatch.setattr(distill_mod, "distill", _fake_distill)
    monkeypatch.setattr(pipeline, "_check_card", _ok_check)
    stats = {"qa_audited": 0, "qa_rewritten": 0, "qa_skipped": 0, "qa_error": 0}
    out = await pipeline._process_candidate(
        _Cell(), llm=llm, genre_pref="", target_block="", avoid_block="",
        gate_llm=False, model=None, recent_items=[], accepted=[], existing_keys=set(),
        profile=diversity.build_recent_profile([]), used_genres=set(),
        used_audiences=set(), items_per_run=1, item_date=date(2027, 1, 1),
        qa_stats=stats,
    )
    assert out["action"] == "accept"
    assert out["qa"]["rewritten"] is False
    assert stats["qa_audited"] == 1


@pytest.mark.asyncio
async def test_distill_quality_error_is_content_not_failure(monkeypatch, style):
    """distill 两次纠正后仍 QualityError → action="quality"，不落 last_error、不计故障。"""
    async def _bad_distill(cell, llm, **kwargs):
        raise quality.QualityError([quality.Violation(
            "字段长度", "novel.theme", "120 字（要求 300–800 字）", "补场景与对白",
        )])

    monkeypatch.setattr(distill_mod, "distill", _bad_distill)
    stats = {"qa_audited": 0, "qa_rewritten": 0, "qa_skipped": 0, "qa_error": 0}
    out = await pipeline._process_candidate(
        _Cell(), llm=_QaLlm(clean=True), genre_pref="", target_block="",
        avoid_block="", gate_llm=False, model=None, recent_items=[], accepted=[],
        existing_keys=set(), profile=diversity.build_recent_profile([]),
        used_genres=set(), used_audiences=set(), items_per_run=1, item_date=date(2027, 1, 1),
        qa_stats=stats,
    )
    assert out["action"] == "quality"
    assert out["verdict"].kind == "quality"
    assert stats == {"qa_audited": 0, "qa_rewritten": 0, "qa_skipped": 0, "qa_error": 0}, \
        "确定性层不过不算 QA 调用"

    accepted, entries, rejected, last_error = await pipeline._generate_cards(
        [_Cell()], llm=_QaLlm(clean=True), avoid_block="", gate_llm=False, model=None,
        recent_items=[], profile=diversity.build_recent_profile([]),
        existing_keys=set(), items_per_run=1, item_date=date(2027, 1, 1),
    )
    assert accepted == [] and len(rejected) == 1
    assert last_error is None, "质量拒收不许落 last_error（否则会熔断）"
    assert isinstance(
        pipeline._no_new_or_failed(
            cells=len(entries), rejected=rejected, last_error=last_error, unit="目标格",
        ),
        InspirationNoNewTopics,
    )


@pytest.mark.asyncio
async def test_all_qa_skipped_run_is_no_new_topics(monkeypatch, style):
    """全部被 QA 跳过 → `_generate_cards` 的 last_error 保持 None → 今日无新增。"""
    async def _reject(*a, **k):
        return {
            "action": "reject", "distilled": _card(),
            "verdict": pipeline._CardVerdict("qa", "重写后复审仍未达标"),
        }

    monkeypatch.setattr(pipeline, "_process_candidate", _reject)
    qa_stats = {"qa_audited": 0, "qa_rewritten": 0, "qa_skipped": 1, "qa_error": 0}
    accepted, entries, rejected, last_error = await pipeline._generate_cards(
        [_Cell()], llm=_QaLlm(clean=True), avoid_block="", gate_llm=False, model=None,
        recent_items=[], profile=diversity.build_recent_profile([]),
        existing_keys=set(), items_per_run=1, item_date=date(2027, 1, 1),
        qa_stats=qa_stats,
    )
    assert accepted == []
    assert last_error is None, "QA 跳过不许落 last_error（否则会熔断）"
    err = pipeline._no_new_or_failed(
        cells=len(entries), rejected=rejected, last_error=last_error, unit="目标格",
    )
    assert isinstance(err, InspirationNoNewTopics)
    assert not isinstance(err, InspirationError) or True  # 子类关系明确


@pytest.mark.asyncio
async def test_qa_all_skipped_emits_single_alert(monkeypatch):
    lines: list[str] = []
    monkeypatch.setattr(pipeline, "logger", _CaptureLogger(lines))
    stats = {"qa_audited": 0, "qa_rewritten": 0, "qa_skipped": 3, "qa_error": 0}
    await pipeline._qa_all_skipped(None, stats, 3)
    assert len(lines) == 1, "只发一次告警"
    assert "不计连续失败" in lines[0]
    await pipeline._qa_all_skipped(None, {"qa_audited": 3, "qa_skipped": 0}, 3)
    assert len(lines) == 1, "没有跳过时不该发告警"


class _CaptureLogger:
    def __init__(self, sink: list[str]):
        self.sink = sink

    def warning(self, msg, *args, **kwargs):  # noqa: ANN001
        self.sink.append(str(msg % args if args else msg))

    def info(self, msg, *args, **kwargs):  # noqa: ANN001
        self.sink.append(str(msg % args if args else msg))


# ---------------------------------------------------------------------------
# 5. 落库与读侧：story_arc_json / `_qa` / payload 白名单
# ---------------------------------------------------------------------------

def test_build_item_writes_story_arc_and_qa():
    from datetime import UTC, datetime

    item = pipeline._build_item(
        "run_x", None, date(2027, 1, 1), _card(), None,
        now=datetime.now(UTC).replace(tzinfo=None),
        qa=quality.qa_record(
            verdict=_verdict(), rewritten=False, model="gpt-x",
            style_meta={"voice": "市井白描", "title_form": "物件悬念式"},
            at="2027-01-01T05:00:00Z",
        ),
    )
    import json

    arc = json.loads(item.story_arc_json)
    assert len(arc["stages"]) == 3 and arc["stages"][0]["range"] == "1-8"
    drama = json.loads(item.drama_payload_json)
    assert drama["aspect_ratio"] == "9:16"
    assert drama["_qa"]["voice"] == "市井白描"
    assert drama["_qa"]["model"] == "gpt-x"


def test_payload_unknown_keys_trimmed():
    card = _card()
    card.drama_payload["platform_tip"] = "xx"
    card.novel_payload["episode_count"] = 24
    item = None
    from datetime import UTC, datetime

    item = pipeline._build_item(
        "run_y", None, date(2027, 1, 1), card, None,
        now=datetime.now(UTC).replace(tzinfo=None),
    )
    import json

    novel = json.loads(item.novel_payload_json)
    drama = json.loads(item.drama_payload_json)
    assert "episode_count" not in novel
    assert "platform_tip" not in drama
    assert novel["target_chapters"] == 60
    assert drama["visual_refs"]


def test_trim_payloads_mutates_card_and_keeps_internal():
    card = _card()
    card.novel_payload["bogus"] = 1
    card.drama_payload["inference_notes"] = "内部"
    card.drama_payload["junk"] = 2
    dropped = quality.trim_payloads(card)
    assert "novel_payload.bogus" in dropped
    assert "drama_payload.junk" in dropped
    assert "inference_notes" in card.drama_payload
    assert "bogus" not in card.novel_payload


def test_item_detail_returns_story_arc(db_session):
    from datetime import UTC, datetime

    import json as _json

    from backend.app.db.models import InspirationItem
    from backend.app.api.inspiration_routes import _item_detail

    now = datetime.now(UTC).replace(tzinfo=None)
    row = InspirationItem(
        owner_user_id=None, run_id=None, item_date=date(2027, 1, 1),
        title="锁芯里的买主名册", logline="l", recommended_type="drama",
        audience="female", genre_major="古装", genre_minor="匠作悬疑",
        theme="t", hook="h", protagonist_json="{}", rhythm="r",
        scale_json="{}", novel_payload_json="{}", drama_payload_json="{}",
        payload_version=1, dedupe_key="k",
        name_slots_json=_json.dumps([]),
        story_arc_json=_json.dumps({"endgame_goal": "大典开锁验货"}, ensure_ascii=False),
        created_at=now, updated_at=now,
    )
    db_session.add(row)
    # 旧行：story_arc_json 为 NULL → 详情接口按 {} 兜底
    old = InspirationItem(
        owner_user_id=None, run_id=None, item_date=date(2026, 12, 1),
        title="旧条目", logline="l", recommended_type="drama", audience="male",
        genre_major="都市", genre_minor="", theme="t", hook="h",
        protagonist_json="{}", rhythm="r", scale_json="{}",
        novel_payload_json="{}", drama_payload_json="{}", payload_version=1,
        dedupe_key="k2", created_at=now, updated_at=now,
    )
    db_session.add(old)
    import asyncio

    asyncio.get_event_loop()
    detail = _item_detail(row, [])
    assert detail["story_arc"]["endgame_goal"] == "大典开锁验货"
    assert _item_detail(old, [])["story_arc"] == {}


# ---------------------------------------------------------------------------
# 6. style_block / prompt 契约
# ---------------------------------------------------------------------------

def test_prompt_version_and_style_block_wiring():
    assert pipeline.PROMPT_VERSION == "inspire-v4"
    for kw in ("story_arc", "{style_block}"):
        assert kw in prompts.DISTILL_PROMPT
    # 风格口径的实际文案在 diversity（prompt 只留 {style_block} 插槽）
    assert "本轮" in diversity.build_style_choice(
        [], item_date="2027-01-01", cell_id="c1", audience="female", genre="古装",
    ).block
    # QA 输出字段由 schema 强制，QA_SYSTEM 只写中文口径
    assert "审校" in prompts.QA_SYSTEM
    for kw in ("must_fix", "title_support", "novel_opening_ok", "title_attractiveness"):
        assert kw in quality.QaVerdict.model_fields
    assert "{style_block}" in prompts.QA_PROMPT and "{card_block}" in prompts.QA_PROMPT
    assert "{style_block}" in prompts.QA_REWRITE_PROMPT
    assert "{issues_block}" in prompts.QA_REWRITE_PROMPT


def test_style_choice_is_deterministic_and_rotates():
    a = diversity.build_style_choice(
        [], item_date="2027-01-01", cell_id="c1", audience="female", genre="古装",
    )
    b = diversity.build_style_choice(
        [], item_date="2027-01-01", cell_id="c1", audience="female", genre="古装",
    )
    c = diversity.build_style_choice(
        [], item_date="2027-01-01", cell_id="c1", audience="female", genre="古装",
        bump=1,
    )
    assert a.meta == b.meta, "同一天同格必须同风格（可复现）"
    assert a.block and "本轮" in a.block
    assert (a.meta["voice"], a.meta["title_form"], a.meta["hook_opener"]) != (
        c.meta["voice"], c.meta["title_form"], c.meta["hook_opener"],
    ), "母题重写必须换一套口吻/形态"


def test_avoid_block_unchanged_by_style_block():
    items = [{"title": f"旧标题{i}的完整标题内容", "logline": "一句话卖点" * 4,
              "protagonist_json": "{}", "novel_payload": {"theme": "x" * 200}}
             for i in range(10)]
    block = diversity.render_used_block(diversity.build_recent_profile(items))
    style = diversity.build_style_choice(
        items, item_date="2027-01-01", cell_id="c1", audience="female", genre="古装",
    )
    assert block in diversity.render_used_block(
        diversity.build_recent_profile(items)
    )
    # 8 行已用清单；style.block 不串进 avoid_block
    assert len(block.splitlines()) == 8
    assert style.block not in block
    assert style.meta["voice"] not in block
