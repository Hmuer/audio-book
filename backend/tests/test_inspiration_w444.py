"""W444：12-27 05:00 自动灵感生成 0 条产出（31 分钟）的事故复盘修复单测。

事故三因（详见 `/opt/audio-book/verify/w444/report.md`）与本文对应关系：

A. **母题指纹误杀**（主因）。12-27 那轮 3 张新卡（《休书破口处的反击》
   《陪跑三年，我自己上场》《婚宴配方被抢后我一口尝出伪劣》）被确定性指纹拒收，
   理由是分别与《夜间抢修工…》《织样被夺…》《旧物残响…》《被退婚那日…》
   在「反派结构/核心冲突/结局走向」有 2–3 维同类。日志证据显示这些卡与旧条目
   同类的维度**只有**反派/冲突/结局，从未撞主角职业或能力来源——那三个维度是
   粗粒度通用桶（机构组织 / 旧案真相 / 公开清算 在 44 条里各出现十几次）。
   校准后：硬拒要求同类维度 ≥2 **且**含 role/ability 之一（「破局方式」同类），
   只撞通用套路交给语义闸门。本文前四节用生产库 44 条的真实指纹做回归锚点。

B. **截断 + 单条占位符错误**。12-27 日志有 21 次 `TRUNCATED max_tokens=6000`、
   1 次 502「输出被 reasoning 吃满」，以及 1 条 `PlaceholderRuleError:
   文本引用了未在 name_slots 声明的占位符 WORK1` 导致整条丢弃。
   修复：`DISTILL_MAX_TOKENS` 6000→10000→**16000**（W459，W452 加 story_arc 后输出变大）
   且截断重试**升档**（不再同值重发，上限 24000）、未声明占位符**自动补槽**（仍保留纠正重试路径）。

C. **「今天没有新选题」不再算失败**。0 条通过且没有 LLM/系统错误时记
   `status=skipped`（页面「无新增」），不计连续失败、不熔断、不告警。

本文只测纯逻辑与状态机，不连真实 LLM、不写生产库。
"""
from __future__ import annotations

from datetime import UTC, date, datetime

import pytest
from sqlalchemy import select

from backend.app.ai.base import LLMTruncatedError
from backend.app.db.models import InspirationRun
from backend.app.db.session import get_session_factory
from backend.app.services.inspiration import diversity, pipeline
from backend.app.services.inspiration import distill as distill_mod
from backend.app.services.inspiration import prompts
from backend.app.services.inspiration.profile import build_cells
from backend.app.services.inspiration.types import (
    DistilledInspiration,
    InspirationError,
    InspirationNoNewTopics,
    Signal,
)

NOW = datetime(2026, 12, 27, 5, 0, tzinfo=UTC)


# ---------------------------------------------------------------------------
# 生产库 44 条的真实母题指纹（只读回放，硬编码成回归锚点；来源见报告）
# ---------------------------------------------------------------------------

#: id → 5 维指纹（空串 = 该维未归类）。数据来自生产行 `motif_of(row)` 的实际输出。
PROD_MOTIFS: dict[int, dict[str, str]] = {
    17: {"role": "设备检修", "ability": "感知残留", "villain": "拆迁征收",
         "conflict": "整顿拆迁", "ending": "公开清算"},
    12: {"role": "", "ability": "感知残留", "villain": "宗门门派",
         "conflict": "复仇清算", "ending": "公开清算"},
    22: {"role": "", "ability": "感知残留", "villain": "机构组织",
         "conflict": "旧案真相", "ending": ""},
    24: {"role": "媒体演艺", "ability": "感知残留", "villain": "机构组织",
         "conflict": "旧案真相", "ending": "公开清算"},
    26: {"role": "", "ability": "细节稽核", "villain": "", "conflict": "旧案真相",
         "ending": ""},
    29: {"role": "旧物整理与归置", "ability": "感知残留", "villain": "",
         "conflict": "旧案真相", "ending": ""},
    36: {"role": "旧物整理与归置", "ability": "感知残留", "villain": "拆迁征收",
         "conflict": "旧案真相", "ending": "身份揭晓"},
    37: {"role": "", "ability": "账册算度", "villain": "宗族内宅",
         "conflict": "婚约情仇", "ending": "公开清算"},
    38: {"role": "匠人手艺", "ability": "细节稽核", "villain": "宗族内宅",
         "conflict": "机构组织", "ending": "公开清算"},
    # 事故前最近 6 条（#39–#44），W441 上线要挡的就是这 6 条
    39: {"role": "设备检修", "ability": "感知残留", "villain": "机构组织",
         "conflict": "旧案真相", "ending": ""},
    40: {"role": "旧物整理与归置", "ability": "感知残留", "villain": "拆迁征收",
         "conflict": "机构组织", "ending": "归隐离别"},
    41: {"role": "设备检修", "ability": "感知残留", "villain": "机构组织",
         "conflict": "机构组织", "ending": "公开清算"},
    42: {"role": "旧物整理与归置", "ability": "细节稽核", "villain": "机构组织",
         "conflict": "旧案真相", "ending": ""},
    43: {"role": "设备检修", "ability": "感知残留", "villain": "机构组织",
         "conflict": "旧案真相", "ending": "公开清算"},
    44: {"role": "设备检修", "ability": "感知残留", "villain": "拆迁征收",
         "conflict": "整顿拆迁", "ending": ""},
}

#: 12-27 那 3 张被误杀的新卡：指纹里只有「反派/冲突/结局」与旧条目同类
#: （这是运行记录 error 字段里真实记录的同类维度），role/ability 与旧条目不同。
#: role/ability 取哪一类不影响结论——它只需要「不等于旧条目的那一项」，
#: 测试里会断言 shared 维度集合严格等于日志记录的那几维。
FALSE_KILLS: list[tuple[str, int, list[str], dict[str, str]]] = [
    (
        "休书破口处的反击", 41,
        ["villain", "conflict", "ending"],
        {"role": "内宅女眷", "ability": "账册算度", "villain": "机构组织",
         "conflict": "机构组织", "ending": "公开清算"},
    ),
    (
        "陪跑三年，我自己上场", 38,
        ["conflict", "ending"],
        {"role": "媒体演艺", "ability": "人脉情报", "villain": "同业竞争",
         "conflict": "机构组织", "ending": "公开清算"},
    ),
    (
        "婚宴配方被抢后我一口尝出伪劣", 37,
        ["conflict", "ending"],
        {"role": "内宅女眷", "ability": "医毒之术", "villain": "同业竞争",
         "conflict": "婚约情仇", "ending": "公开清算"},
    ),
]


# ---------------------------------------------------------------------------
# A1. 3 张误杀卡：校准后放行
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("title,old_id,logged_dims,card", FALSE_KILLS)
def test_false_kill_cards_pass_after_calibration(title, old_id, logged_dims, card):
    old = PROD_MOTIFS[old_id]
    assert diversity.shared_dimensions(card, old) == logged_dims, (
        f"{title} 与 #{old_id} 的同类维度必须严格等于 12-27 记录的那几维"
    )
    assert not diversity.is_same_motif(card, old), (
        "只撞反派/冲突/结局这类通用桶、破局方式不同的新卡不得被硬拒"
    )
    assert diversity.find_motif_collisions(card, [old]) == [], "碰撞清单必须为空"


def test_false_kill_cards_would_have_been_killed_by_old_rule():
    """反证：旧的「≥2 维同类就硬拒」口径确实会误杀这 3 张（事故根因）。"""
    for _title, old_id, logged_dims, card in FALSE_KILLS:
        assert len(logged_dims) >= 2
        assert len(diversity.shared_dimensions(card, PROD_MOTIFS[old_id])) >= 2


# ---------------------------------------------------------------------------
# A2. 旧 6 条（#39–#44）：校准后仍两两被拦
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("new_id", [39, 40, 41, 42, 43, 44])
def test_old_six_still_blocked(new_id):
    """#39–#44 每条都至少能与一条更早的条目判同一母题（否则 W441 白做）。"""
    earlier = [i for i in PROD_MOTIFS if i < new_id]
    hits = [
        i for i in earlier
        if diversity.is_same_motif(PROD_MOTIFS[new_id], PROD_MOTIFS[i])
    ]
    assert hits, f"#{new_id} 校准后不再被任何更早条目拦住"


def test_old_six_pairwise_pairs_blocked_details():
    """具体到关键对：拦住的理由必须是「破局方式同类 + 至少一维」。"""
    for new_id, old_id in ((39, 17), (40, 29), (41, 12), (42, 26), (43, 39), (44, 43)):
        shared = diversity.shared_dimensions(PROD_MOTIFS[new_id], PROD_MOTIFS[old_id])
        assert len(shared) >= 2 and set(shared) & set(diversity.MOTIF_CORE_DIMENSIONS), (
            f"#{new_id} vs #{old_id}：{shared}"
        )
        assert diversity.is_same_motif(PROD_MOTIFS[new_id], PROD_MOTIFS[old_id])


def test_same_core_but_different_genre_still_blocked():
    """跨题材只要破局方式 + 压迫方同类，仍然要拦（别把校准做过火）。"""
    xianxia = {"role": "设备检修", "ability": "感知残留", "villain": "宗门门派",
               "conflict": "旧案真相", "ending": "公开清算"}
    urban = PROD_MOTIFS[39]
    assert diversity.is_same_motif(xianxia, urban)
    text = diversity.describe_collision([({"title": "旧故事"}, ["ability", "conflict"])])
    assert text.startswith("《旧故事》")
    assert "能力来源" in text and "核心冲突" in text


def test_generic_buckets_alone_never_block():
    """只有反派/冲突/结局同类（无 role/ability）→ 一律不硬拒。"""
    a = {"role": "内宅女眷", "ability": "账册算度", "villain": "机构组织",
         "conflict": "旧案真相", "ending": "公开清算"}
    b = {"role": "设备检修", "ability": "感知残留", "villain": "机构组织",
         "conflict": "旧案真相", "ending": "公开清算"}
    assert len(diversity.shared_dimensions(a, b)) == 3
    assert not diversity.is_same_motif(a, b)


# ---------------------------------------------------------------------------
# A3. 语义闸门 prompt 口径与指纹口径一致
# ---------------------------------------------------------------------------

def test_motif_judge_prompt_is_calibrated():
    text = prompts.MOTIF_JUDGE_PROMPT
    for kw in ("破局方式", "通用收尾仪式", "不算", "判 same_motif=false",
               '"same_motif": false'):
        assert kw in text, f"语义闸门口径缺少：{kw}"
    assert "≥2 项实质相同" not in text, "旧口径（2 维即同母题）必须从 prompt 里去掉"
    # 反例必须写进 prompt：两条都「查旧案 + 公开清算」但破局方式不同 → 不同母题
    assert "检修工" in text and "被休的商户女" in text


class _VerdictLLM:
    """按脚本返回 MotifVerdict 的假 LLM；可配置前 N 次抛截断/其它异常。"""

    def __init__(self, *, same: bool = True, truncations: int = 0, boom: Exception | None = None):
        self.same = same
        self.truncations = truncations
        self.boom = boom
        self.calls: list[dict] = []

    async def chat_structured(self, prompt, output_schema, **kwargs):
        self.calls.append({"prompt": prompt, **kwargs})
        if self.boom is not None:
            raise self.boom
        if len(self.calls) <= self.truncations:
            raise LLMTruncatedError(max_tokens=kwargs.get("max_tokens", 0), tokens_out=300)
        return output_schema(same_motif=self.same, matched=1, dims=["能力来源"],
                             reason="同源能力")


@pytest.mark.asyncio
async def test_judge_truncation_escalates_then_judges(monkeypatch):
    """W444 实测：300 token 被 reasoning 吃满 → 闸门静默 fail-open，等于没开。"""
    from backend.app.services.inspiration.types import MotifVerdict
    assert MotifVerdict is not None
    card = {"title": "a", "logline": "b", "protagonist_json": "{}",
            "novel_payload_json": "{}"}
    recent = [{"title": "c", "logline": "d", "protagonist_json": "{}",
               "novel_payload_json": "{}"}]
    llm = _VerdictLLM(same=True, truncations=1)
    same, note = await diversity.llm_same_motif(card, recent, llm)
    assert same is True
    assert llm.calls[0]["max_tokens"] == diversity.LLM_JUDGE_MAX_TOKENS
    assert llm.calls[1]["max_tokens"] == diversity.LLM_JUDGE_MAX_TOKENS_CEILING
    assert "能力来源" in note


@pytest.mark.asyncio
async def test_judge_fail_open_on_other_errors():
    """闸门仍不允许把每日生成卡死：非截断异常 → 放行（same=False）。"""
    card = {"title": "a", "logline": "b", "protagonist_json": "{}",
            "novel_payload_json": "{}"}
    recent = [{"title": "c", "logline": "d", "protagonist_json": "{}",
               "novel_payload_json": "{}"}]
    same, note = await diversity.llm_same_motif(
        card, recent, _VerdictLLM(boom=RuntimeError("502")),
    )
    assert same is False and "判定不可用" in note

# ---------------------------------------------------------------------------
# B1. 反重复清单：控体积（12 行 × 32 字 → 8 行 × 24 字）
# ---------------------------------------------------------------------------

def _prod_like_items(n: int) -> list[dict]:
    return [
        {
            "title": f"生产条目标题{i}的完整长度控制在六十到九十字之间不要乱写",
            "logline": "一句话卖点，长度接近生产里的 60–90 字，用来验证截断后每段都不超限",
            "protagonist_json": {
                "identity": "某个具体的职业身份描述，三十字左右，比如夜班管线检修工",
                "golden_finger": "某种偏门感知能力，比如掌心贴住金属就能听见残留声音",
                "obstacle": "某个具体的压迫方，比如拆迁征收办与开发商的联合开发项目",
            },
            "novel_payload": {"theme": "小说主题正文的收尾段落。" * 40},
            "genre_major": "都市",
        }
        for i in range(n)
    ]


def test_used_block_trimmed_to_control_prompt_size():
    assert diversity.MAX_USED_LINES == 8, "12 行太多，prompt 输入量要压下来"
    assert diversity.USED_LINE_CLIP == 24
    block = diversity.render_used_block(_prod_like_items(12))
    lines = block.splitlines()
    assert len(lines) == diversity.MAX_USED_LINES
    for line in lines:
        assert len(line) <= 200, f"单行过长（{len(line)}）：{line}"
        parts = line.split("｜")
        body0 = parts[0].split("] ", 1)[-1]
        assert len(body0) <= diversity.USED_LINE_CLIP + 1, body0
        for seg in parts[1:]:
            body = seg.split("：", 1)[-1]
            assert len(body) <= diversity.USED_LINE_CLIP + 1, seg
    # 旧口径是「12 行 × 每段 32 字」，新口径是「8 行 × 每段 24 字」：
    # 显式按旧参数算一遍总体积，证明 prompt 反重复清单确实瘦身。
    items = _prod_like_items(12)
    old_block = _render_with_old_budget(items)
    assert len(block) < len(old_block), (
        f"新清单 {len(block)} 字不应超过旧口径 {len(old_block)} 字"
    )
    # 行数 12→8 已经抵掉三分之一，每段 32→24 又砍四分之一；字段标签是固定开销，
    # 所以总体积下限约 0.7，断言 0.75（再多就是别处漏了体积）。
    assert len(block) <= int(len(old_block) * 0.75), "反重复清单必须明显瘦身"


def _render_with_old_budget(items: list[dict]) -> str:
    """按 W441 的旧参数（12 行、每段裁到 32 字）复算一遍反重复清单。"""
    lines: list[str] = []
    for i, item in enumerate(items[:12], 1):
        pj = item.get("protagonist_json") or {}
        np_ = item.get("novel_payload") or {}
        clip = lambda s: (s[:32] + "…") if len(s) > 32 else s  # noqa: E731
        segs = [
            clip(str(item.get("logline") or "")),
            clip(str(pj.get("golden_finger") or "")),
            clip(str(pj.get("identity") or "")),
            clip(str(pj.get("obstacle") or "")),
            clip(str(np_.get("theme") or "")[-32:]),
        ]
        lines.append(f"{i}. {segs[0]}｜能力：{segs[1]}｜职业：{segs[2]}"
                     f"｜反派：{segs[3]}｜收尾：{segs[4]}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# B2. max_tokens 16000 + 截断升档（不再同值重试；W459 再把 10000/14000 提到 16000/24000）
# ---------------------------------------------------------------------------

def test_distill_max_tokens_raised():
    # W459：W452 新增 story_arc 后输出变大，10000 不够（2027-01-02 实测 14000 仍截断）
    assert distill_mod.DISTILL_MAX_TOKENS == 16000
    assert distill_mod.DISTILL_MAX_TOKENS_CEILING == 24000
    assert distill_mod.DISTILL_MAX_TOKENS_CEILING > distill_mod.DISTILL_MAX_TOKENS


def _signal(title: str, idx: int = 0) -> Signal:
    return Signal(
        sid=f"s{idx}_a1b2c3d4", title=title, url=f"https://example.com/{idx}",
        excerpt=f"{title}的摘录内容", source_id=1, source_name="测试来源",
        source_type="html", weight=1.0, published=NOW, fetched_at=NOW,
        meta_json={"genre_major": "都市", "tags": ["复仇"], "platform": "测试平台"},
    )


def _cell(*titles: str):
    cells = build_cells([_signal(t, i) for i, t in enumerate(titles)])
    assert len(cells) == 1
    return cells[0]


class _TruncatingLLM:
    """前 N 次抛 `LLMTruncatedError`（模拟 reasoning 吃满输出预算），之后正常返回。"""

    def __init__(self, truncations: int = 1):
        self.truncations = truncations
        self.calls: list[dict] = []

    async def chat_structured(self, prompt, output_schema, **kwargs):
        self.calls.append({"prompt": prompt, **kwargs})
        if len(self.calls) <= self.truncations:
            raise LLMTruncatedError(
                max_tokens=dict(self.calls[-1]).get("max_tokens", 6000),
                resp_chars=0, tokens_out=dict(self.calls[-1]).get("max_tokens", 6000),
                model="group/book",
            )
        return output_schema()


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    async def _noop(_delay):  # noqa: ANN001
        return None
    monkeypatch.setattr(distill_mod.asyncio, "sleep", _noop)


@pytest.mark.asyncio
async def test_truncation_retry_escalates_max_tokens(monkeypatch):
    """截断重试必须升档（同值重发只会再被截断一次）。"""
    # W452：validate_distilled 新增 recent_items/style_meta 关键字参数
    monkeypatch.setattr(
        distill_mod, "validate_distilled", lambda d, *, cell, **kw: None,
    )
    monkeypatch.setattr(distill_mod, "check_inference", lambda d: ([], []))
    monkeypatch.setattr(distill_mod, "normalize_inference", lambda d: ())
    llm = _TruncatingLLM(truncations=1)
    out = await distill_mod.distill(_cell("都市复仇短剧破亿"), llm)
    assert isinstance(out, DistilledInspiration)
    assert llm.calls[0]["max_tokens"] == distill_mod.DISTILL_MAX_TOKENS, "首轮用新基准值"
    assert llm.calls[1]["max_tokens"] == distill_mod.DISTILL_MAX_TOKENS_CEILING
    assert "未通过校验" not in llm.calls[1]["prompt"], "截断是预算问题，不追加纠正段"
    assert llm.calls[1]["prompt"] == llm.calls[0]["prompt"], "prompt 不变，只升 max_tokens"


@pytest.mark.asyncio
async def test_validation_failure_keeps_budget_and_adds_correction(monkeypatch):
    """内容校验失败走纠正重试，max_tokens 不动、prompt 追加纠正段（口径不变）。"""
    state = {"n": 0}

    def _validate(d, *, cell, **kw):  # noqa: ANN001
        state["n"] += 1
        if state["n"] == 1:
            raise InspirationError("theme 为空")
        return None

    monkeypatch.setattr(distill_mod, "validate_distilled", _validate)
    monkeypatch.setattr(distill_mod, "check_inference", lambda d: ([], []))
    monkeypatch.setattr(distill_mod, "normalize_inference", lambda d: ())
    llm = _TruncatingLLM(truncations=0)
    await distill_mod.distill(_cell("都市复仇短剧破亿"), llm)
    assert llm.calls[0]["max_tokens"] == distill_mod.DISTILL_MAX_TOKENS
    assert llm.calls[1]["max_tokens"] == distill_mod.DISTILL_MAX_TOKENS, "内容错不该改预算"
    assert distill_mod.CORRECTION_HEADER in llm.calls[1]["prompt"]


# ---------------------------------------------------------------------------
# B3. 未声明占位符自动补槽（WORK1 那条不再是「整条丢弃」）
# ---------------------------------------------------------------------------

def _card_with_work1(*, slots: list[dict] | None) -> DistilledInspiration:
    return DistilledInspiration(
        title="工作标题",
        theme="一句话情绪价值",
        logline="{{P1}}在{{WORK1}}的夹缝里翻出旧账",
        protagonist_json={"identity": "{{P1}}", "golden_finger": "算账"},
        name_slots=slots if slots is not None else [],
    )


def test_undeclared_placeholder_autofilled():
    """12-27 的事故现场：正文写了 {{WORK1}} 但 name_slots 没声明 → 自动补槽。"""
    card = _card_with_work1(slots=[{
        "slot": "P1", "kind": "P", "role": "protagonist",
        "gender": "female", "era": "ancient", "tone": ["清冷"], "count": 1,
    }])
    distill_mod._validate_placeholders(card)  # 不抛
    slots = [s["slot"] for s in card.name_slots]
    assert "WORK1" in slots
    work = next(s for s in card.name_slots if s["slot"] == "WORK1")
    assert work["kind"] == "WORK"
    assert work["role"] in ("core_work", "referenced_work")
    assert work["gender"] is None and work["era"] is None


def test_autofill_does_not_mask_real_spec_errors():
    """role 非法这类「模型真理解错」的错误不许被补槽掩盖，仍要纠正重试。"""
    card = _card_with_work1(slots=[{
        "slot": "P1", "kind": "P", "role": "not-a-role",
        "gender": None, "era": None, "tone": [], "count": 1,
    }])
    with pytest.raises(distill_mod.PlaceholderRuleError) as ei:
        distill_mod._validate_placeholders(card)
    assert "role" in str(ei.value), "role 非法必须作为真实规格错报出来"


def test_autofill_skips_unparsable_slot_names():
    """语法本身错（如 {{P0}}）不补槽，仍交纠正重试。"""
    card = DistilledInspiration(
        title="工作标题", theme="一句话",
        logline="{{P0}}出场", protagonist_json={}, name_slots=[],
    )
    with pytest.raises(distill_mod.PlaceholderRuleError):
        distill_mod._validate_placeholders(card)


# ---------------------------------------------------------------------------
# C1. 「今天没有新选题」≠ 失败
# ---------------------------------------------------------------------------

def test_no_new_or_failed_split():
    no_new = pipeline._no_new_or_failed(
        cells=3, rejected=[{"title": "A", "cell_id": "c1", "reason": "同类维度：能力来源"}],
        last_error=None, unit="目标格",
    )
    assert isinstance(no_new, InspirationNoNewTopics)
    assert "今日无新增" in str(no_new) and "母题同质拒收" in str(no_new)

    failed = pipeline._no_new_or_failed(
        cells=3, rejected=[], last_error=RuntimeError("502"), unit="目标格",
    )
    assert isinstance(failed, InspirationError)
    assert not isinstance(failed, InspirationNoNewTopics), "有 LLM/系统错误必须仍记失败"
    assert "502" in str(failed)


@pytest.mark.asyncio
async def test_no_new_topics_marks_skipped_without_circuit(db_session, monkeypatch):
    """skipped：状态/阶段/progress 与日志都对，但不计数、不熔断、不告警。"""
    now = datetime.now(UTC).replace(tzinfo=None)
    db_session.add(InspirationRun(
        id="run_skip", run_date=date(2026, 12, 27), trigger="auto", status="running",
        stage="distill", progress=75, started_at=now, created_at=now, log_tail="",
    ))
    await db_session.commit()

    alerts: list[str] = []
    monkeypatch.setattr(pipeline, "_notify_alert", lambda m: alerts.append(m))

    async def _raise_no_new(run_id, owner_user_id, *, genre_pref="", progress=None, force=False):
        raise InspirationNoNewTopics(
            "今日无新增：3 个目标格全部与近 7 天重复、冷却或同一母题"
        )

    monkeypatch.setattr(pipeline, "run_pipeline", _raise_no_new)
    await pipeline._run_guarded("run_skip", None, "")

    async with get_session_factory()() as s:
        run = await s.get(InspirationRun, "run_skip")
        assert run.status == "skipped"
        assert run.stage == "skipped"
        assert run.progress == 100
        assert run.finished_at is not None
        assert "今日无新增" in (run.error or "")
        assert run.log_tail.splitlines()[-1].startswith("[skipped] 今日无新增选题")

    assert alerts == [], "无新增不发告警"
    assert await pipeline.consecutive_failures() == 0, "skipped 不计连续失败"
    assert await pipeline.circuit_open() is False
    assert pipeline.is_running() is False


@pytest.mark.asyncio
async def test_skipped_run_does_not_reset_or_count_streak(db_session, monkeypatch):
    """skipped 既不加也不减连续失败（既不掩盖也不放大熔断）。"""
    now = datetime.now(UTC).replace(tzinfo=None)
    db_session.add(InspirationRun(
        id="run_fail_1", run_date=date(2026, 12, 26), trigger="auto", status="failed",
        stage="failed", progress=0, started_at=now, created_at=now, log_tail="",
    ))
    await db_session.commit()
    assert await pipeline.consecutive_failures() == 1

    db_session.add(InspirationRun(
        id="run_skip_2", run_date=date(2026, 12, 27), trigger="auto", status="running",
        stage="distill", progress=60, started_at=now, created_at=now, log_tail="",
    ))
    await db_session.commit()
    monkeypatch.setattr(pipeline, "_notify_alert", lambda m: None)

    async def _raise_no_new(run_id, owner_user_id, *, genre_pref="", progress=None, force=False):
        raise InspirationNoNewTopics("今日无新增：候选全部被冷却")

    monkeypatch.setattr(pipeline, "run_pipeline", _raise_no_new)
    await pipeline._run_guarded("run_skip_2", None, "")
    assert await pipeline.consecutive_failures() == 1, "skipped 不打断也不增加连败计数"
