"""W336：标题硬信号——同名作品本身就是撞车，不能只靠 LLM 比要素。

产品口径（Chief 已核，见 W336 对话）：
- 候选标题归一化后与本条「灵感标题 / elements.title_core」**完全相同**，或
  一方是另一方的子串且短边 ≥4 字（且短边不是纯题材泛词）→ `title_collision`；
- 命中撞名**不允许 passed**：结论取 `review/medium/score 2.0`（不取 blocked，
  因为 blocked 在 `gate_item` 里永远 409、force/allow_review 都越不过；review 才能走
  `allow_review=True + override_reason` 的留痕放行）；
- `unknown` 不动（保住重查通道）；
- 结构化输出：命中行 `title_collision: true` + `collision_kind` + `collision_title`，
  check 级 `title_collision` 块 `{count, summary, items}`，前端不解析 `error` 诊断串。
"""
from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from backend.app.db.models import InspirationItem, InspirationOriginalityCheck


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


# ---------------------------------------------------------------------------
# 纯规则：归一化 / exact / contains / 泛词与长度保护
# ---------------------------------------------------------------------------

def test_title_key_strips_platform_tails_and_notes():
    from backend.app.services.inspiration import originality as o

    assert o.title_key("《剑骨焚天》") == "剑骨焚天"
    # 懒人听书的真实形态：全书名 + 集数 + 演播者 + 平台名
    assert o.title_key(
        "剑骨焚天有声小说全集（共127集） - 清禾言蹊、喜马拉雅演播 - 懒人听书"
    ) == "剑骨焚天"
    # QQ 阅读的「_第X章 …-QQ阅读」尾巴
    assert o.title_key(
        "规则怪谈：我在副本里当管理员_第2章 规则解释权归我在线阅读-QQ阅读"
    ) == "规则怪谈我在副本里当管理员"
    assert o.title_key("") == "" and o.title_key(None) == ""


def test_exact_collision_is_strongest_and_ignores_extra_suffix():
    from backend.app.services.inspiration import originality as o

    assert o.title_collision_kind("剑骨焚天", "剑骨焚天") == o.TITLE_KEY_EXACT
    # 站点尾巴切干净后仍是整名一致
    assert o.title_collision_kind(
        "剑骨焚天", "剑骨焚天有声小说全集（共127集） - 清禾言蹊、喜马拉雅演播 - 懒人听书"
    ) == o.TITLE_KEY_EXACT
    assert o.title_collision_kind("灰烬契约", "灰烬契约（全本）") == o.TITLE_KEY_EXACT
    # 整名一致不设长度下限（「重生」这种也要算），只有单字/空标题不算
    assert o.title_collision_kind("重生", "重生") == o.TITLE_KEY_EXACT
    assert o.title_collision_kind("剑", "剑") == ""
    assert o.title_collision_kind("", "") == ""


def test_contains_collision_requires_four_chars_on_short_side():
    from backend.app.services.inspiration import originality as o

    assert o.title_collision_kind(
        "穿成异界废柴后我靠脑洞封神", "穿成异界废柴后我靠脑洞封神了"
    ) == o.TITLE_KEY_CONTAINS
    # 两字名太泛：不按同名算
    assert o.title_collision_kind("剑骨", "剑骨焚天") == ""


def test_generic_short_title_does_not_kill_long_titles():
    """「规则怪谈」「重生」这类题材前缀不能把同题材的长标题全判成撞名。"""
    from backend.app.services.inspiration import originality as o

    assert o.title_collision_kind("规则怪谈", "规则怪谈：我在副本里当管理员") == ""
    assert o.title_collision_kind("重生", "重生之都市修仙") == ""
    assert o.title_collision_kind("修仙系统", "修仙系统之剑道") == ""
    # 但本条自己就叫「规则怪谈：我在副本里当管理员」时，同名的候选必须命中
    assert o.title_collision_kind(
        "规则怪谈：我在副本里当管理员",
        "规则怪谈：我在副本里当管理员_第2章 规则解释权归我在线阅读-QQ阅读",
    ) == o.TITLE_KEY_EXACT


def test_long_similar_title_is_not_a_collision():
    from backend.app.services.inspiration import originality as o

    assert o.title_collision_kind(
        "穿成异界废柴后我靠脑洞封神", "我在异界靠脑洞封神了"
    ) == ""
    assert o.title_collision_kind("剑骨焚天", "焚天剑骨录") == ""


def test_title_collisions_rows_are_structured_and_skip_library():
    from backend.app.services.inspiration import originality as o

    hits = [
        {"source": "library", "url": "https://lib/1", "title": "剑骨焚天",
         "platform": "library"},
        {"url": "https://x/1", "title": "剑骨焚天有声小说全集（共127集）", "platform": ""},
        {"url": "https://x/2", "title": "完全无关的作品", "platform": "起点"},
        {"url": "", "title": "剑骨焚天", "platform": "起点"},
    ]
    rows = o.title_collisions(["剑骨焚天"], hits)
    assert len(rows) == 1
    row = rows[0]
    assert row["url"] == "https://x/1"
    assert row["kind"] == o.TITLE_KEY_EXACT
    assert row["matched_title"] == "剑骨焚天"
    # 平台缺失时按 URL 回退
    assert row["platform"] == "x"

    o.mark_title_collisions(hits, rows)
    flagged = [h for h in hits if h.get("title_collision")]
    assert len(flagged) == 1
    assert flagged[0]["title_collision"] is True
    assert flagged[0]["collision_kind"] == o.TITLE_KEY_EXACT
    assert flagged[0]["collision_title"] == "剑骨焚天"
    # 候选原始标题/平台原样保留（前端要显示原串）
    assert flagged[0]["title"] == "剑骨焚天有声小说全集（共127集）"

    assert o.title_collision_note(rows) == "title_collision:x"
    assert o.title_collision_summary(rows) == "同名作品：剑骨焚天（x）"


def test_title_collision_info_reads_back_structured_fields():
    from backend.app.services.inspiration import originality as o

    no_hit = SimpleNamespace(hits_json="[]")
    assert o.title_collision_info(no_hit) is None
    legacy = SimpleNamespace(hits_json=json.dumps([{
        "url": "https://x/1", "title": "剑骨焚天（全本）", "platform": "起点",
        "collision_kind": o.TITLE_KEY_EXACT, "collision_title": "剑骨焚天",
    }], ensure_ascii=False))
    info = o.title_collision_info(legacy)
    assert info and info["count"] == 1
    assert info["summary"] == "同名作品：剑骨焚天（起点）"
    assert info["items"][0]["title"] == "剑骨焚天（全本）"


# ---------------------------------------------------------------------------
# 真实流程：假 LLM / 假检索（标题撞、要素不撞 = W336 要补的盲区）
# ---------------------------------------------------------------------------

class _NoMatchLLM:
    """要素零重合的判定：只有标题这一路能发现撞车。"""

    def __init__(self, elements=None):
        self.calls = 0
        self._elements = elements

    async def chat_structured(self, prompt, output_schema, **_kw):
        from backend.app.services.inspiration import originality as o

        self.calls += 1
        if output_schema is o.OriginalityElements:
            return self._elements or o.OriginalityElements(
                title_core="剑骨焚天", protagonist_identity="外门弟子甲",
                core_conflict="道统之争乙", world_rule="灵潮规则丙",
                key_prop="断剑丁", unique_combination="独特组合戊",
            )
        if output_schema is o.JudgeResult:
            return o.JudgeResult(candidates=[])
        raise AssertionError(f"unexpected schema {output_schema}")


class _TitleHitSearcher:
    def __init__(self):
        self.calls = 0

    async def __call__(self, queries):
        from backend.app.services.inspiration import originality as o

        self.calls += 1
        cands = [
            o.Candidate(
                url="https://www.lanrentingshu.com/book/88031533",
                title="剑骨焚天有声小说全集（共127集） - 清禾言蹊、喜马拉雅演播 - 懒人听书",
                platform="www.lanrentingshu.com",
                excerpt="身负剑骨的少年苏斩遭退婚蒙冤，踏上修仙之路，以一剑焚天、逆袭崛起。",
                fetched_at=_now(),
            ),
            o.Candidate(url="https://x/2", title="断剑鸣：清寒问道记", platform="起点",
                        excerpt="清寒问道记是凌霜创作的短篇类小说。", fetched_at=_now()),
            o.Candidate(url="https://x/3", title="灵潮纪事", platform="起点",
                        excerpt="灵潮降临，宗门弟子各寻出路。", fetched_at=_now()),
            o.Candidate(url="https://x/4", title="外门弟子日志", platform="起点",
                        excerpt="外门弟子的日常修行记录。", fetched_at=_now()),
        ]
        return o.SearchResult(
            candidates=cands,
            queries=[{"layer": "L1", "query": f"q{i}", "ok": True, "result_count": 4}
                     for i in range(4)],
        )


class _NoSearch:
    """复用路径必须一次检索都不发：真被调用就炸。"""

    calls = 0

    async def __call__(self, queries):
        raise AssertionError("复用路径不应重新检索")


async def _seed_item(db_session, **overrides) -> InspirationItem:
    base = dict(
        owner_user_id=1, run_id="run_w336", item_date=date(2026, 12, 18),
        title="剑骨焚天", logline="少年以断剑骨焚天逆袭。", recommended_type="drama",
        audience="male", genre_major="玄幻", genre_minor="东方玄幻",
        theme="逆袭", hook="断剑鸣", dedupe_key=f"w336-{id(overrides)}",
        status="new", originality_status="passed",
        created_at=_now(), updated_at=_now(),
    )
    base.update(overrides)
    item = InspirationItem(**base)
    db_session.add(item)
    await db_session.commit()
    await db_session.refresh(item)
    return item


@pytest.mark.asyncio
async def test_same_title_different_plot_never_passes(db_session):
    """同标题不同情节：要素零重合也必须 review，且证据是结构化的。"""
    from backend.app.services.inspiration import originality as o

    item = await _seed_item(db_session)
    llm, searcher = _NoMatchLLM(), _TitleHitSearcher()
    check = await o.check_item_originality(
        db_session, item, gate_scope="item", llm=llm, searcher=searcher,
        model="fake-model",
    )

    # 判要素的那一路本来是 passed（0 个有效要素）；标题硬信号把它按成 review
    assert searcher.calls == 1
    assert check.status == o.TITLE_COLLISION_STATUS == "review"
    assert check.risk_level == o.TITLE_COLLISION_RISK == "medium"
    assert check.score == o.TITLE_COLLISION_SCORE == 2.0
    assert (check.error or "").startswith("title_collision:")
    assert item.originality_status == "review"

    info = o.title_collision_info(check)
    assert info and info["count"] == 1
    assert info["summary"] == "同名作品：剑骨焚天（www.lanrentingshu.com）"
    hits = json.loads(check.hits_json)
    flagged = [h for h in hits if h.get("title_collision")]
    assert len(flagged) == 1
    assert flagged[0]["collision_kind"] == o.TITLE_KEY_EXACT
    assert flagged[0]["collision_title"] == "剑骨焚天"
    assert flagged[0]["title"].startswith("剑骨焚天有声小说全集")
    # 没撞名的候选不许被打标
    assert [h["title"] for h in hits if h.get("title_collision")] == [flagged[0]["title"]]


@pytest.mark.asyncio
async def test_gate_demands_human_override_for_title_collision(db_session):
    from backend.app.services.inspiration import originality as o

    item = await _seed_item(db_session, title="剑骨焚天", dedupe_key="w336-gate")
    llm, searcher = _NoMatchLLM(), _TitleHitSearcher()

    with pytest.raises(o.OriginalityGateError) as exc:
        await o.gate_item(db_session, item, gate_scope="project",
                          llm=llm, searcher=searcher)
    assert exc.value.code == "ITEM_ORIGINALITY_REVIEW"
    assert exc.value.originality_status == "review"

    # 复用同一结论：闸门再问一次不写新证据（否则每次试探都多一行）
    rows = (await db_session.execute(
        select(InspirationOriginalityCheck).where(
            InspirationOriginalityCheck.item_id == item.id,
        )
    )).scalars().all()
    assert len(rows) == 1
    with pytest.raises(o.OriginalityGateError):
        await o.gate_item(db_session, item, gate_scope="project",
                          llm=llm, searcher=searcher)
    rows2 = (await db_session.execute(
        select(InspirationOriginalityCheck).where(
            InspirationOriginalityCheck.item_id == item.id,
        )
    )).scalars().all()
    assert len(rows2) == 1

    # 人工「同名不同故事」确认：allow_review + 理由才放行（留痕由调用方负责）
    check = await o.gate_item(
        db_session, item, gate_scope="project", llm=llm, searcher=searcher,
        allow_review=True,
        override_reason="同名不同故事：对方是修仙逆袭，我们是悬疑复仇线",
    )
    assert check.status == "review"
    assert item.originality_status == "review"


@pytest.mark.asyncio
async def test_reuse_path_escalates_cached_passed_without_research(db_session):
    """老证据（W336 之前落的 passed + 同名候选）在复用路径上必须翻 review。"""
    from backend.app.services.inspiration import originality as o

    item = await _seed_item(db_session, title="灰烬契约", dedupe_key="w336-reuse")
    elements = o.OriginalityElements(
        title_core="灰烬契约", protagonist_identity="外门弟子甲",
        core_conflict="道统之争乙", world_rule="灵潮规则丙",
        key_prop="断剑丁", unique_combination="独特组合戊",
    )
    stale = InspirationOriginalityCheck(
        item_id=item.id, gate_scope="auto", checked_at=_now(),
        status="passed", risk_level="low", score=0.0,
        elements_hash=o.elements_hash(elements),
        elements_json=elements.model_dump_json(),
        queries_json="[]",
        hits_json=json.dumps([{
            "url": "https://x/9", "title": "灰烬契约（全本）", "platform": "起点",
            "excerpt": "灰烬契约，全本完结。",
        }], ensure_ascii=False),
        model="fake-model", prompt_version=o.PROMPT_VERSION,
        latency_ms=1, error="evidence=fulltext:1/snippet:0", is_current=True,
    )
    db_session.add(stale)
    await db_session.commit()
    await db_session.refresh(stale)

    llm, searcher = _NoMatchLLM(elements), _NoSearch()
    check = await o.check_item_originality(
        db_session, item, gate_scope="item", llm=llm, searcher=searcher,
        model="fake-model",
    )

    assert searcher.calls == 0
    assert check.id != stale.id
    assert check.status == "review" and check.risk_level == "medium"
    assert check.score == 2.0
    assert (check.error or "").startswith("title_collision:")
    # 老证据里的取证统计跟着带过来（徽标仍能算「正文/摘要」）
    assert "evidence=fulltext:1/snippet:0" in (check.error or "")
    assert o.parse_evidence_basis(check) == {"fulltext": 1, "snippet": 0}

    rows = (await db_session.execute(
        select(InspirationOriginalityCheck).where(
            InspirationOriginalityCheck.item_id == item.id,
        ).order_by(InspirationOriginalityCheck.id)
    )).scalars().all()
    assert [r.id for r in rows if r.is_current] == [check.id]
    assert all(not r.is_current for r in rows if r.id == stale.id)
    await db_session.refresh(item)
    assert item.originality_status == "review"
    assert o.title_collision_info(check)["count"] == 1

    # 再调一次：复用已翻好的 review，不再追加证据（append-only 也不能长尾）
    again = await o.check_item_originality(
        db_session, item, gate_scope="item", llm=llm, searcher=searcher,
        model="fake-model",
    )
    assert again.id == check.id
    rows2 = (await db_session.execute(
        select(InspirationOriginalityCheck).where(
            InspirationOriginalityCheck.item_id == item.id,
        )
    )).scalars().all()
    assert len(rows2) == 2


# ---------------------------------------------------------------------------
# 真实夹具回归：生产库 23 条（2026-12-18 只读导出）
# ---------------------------------------------------------------------------

_FIXTURE = Path(__file__).parent / "fixtures" / "originality_titles_w336.json"


def test_real_fixture_only_two_items_flip_to_review():
    from backend.app.services.inspiration import originality as o

    data = json.loads(_FIXTURE.read_text(encoding="utf-8"))
    assert len(data["items"]) == 23

    collided: dict[int, list[dict]] = {}
    predicted: dict[int, str] = {}
    for entry in data["items"]:
        item = SimpleNamespace(title=entry["title"])
        elements = SimpleNamespace(title_core=entry["title_core"])
        rows = o.title_collisions(o.own_titles(item, elements), entry["hits"])
        if rows:
            collided[entry["item_id"]] = rows
        # 只动 passed/review；unknown 保住重查通道、blocked（人工/库内硬结论）不降级
        base = entry["status"]
        predicted[entry["item_id"]] = (
            "review" if rows and base in ("passed", "review") else base
        )
        assert predicted[entry["item_id"]] == base, entry["item_id"]

    # 生产库上只有 item 18、23 本来会是「passed 但同名」；其余撞名条目已经是
    # blocked 硬结论（千秋契/千秋契·玉符万年 这种同族名也在内），规则不该降级
    flipped_from_passed = {
        entry["item_id"] for entry in data["items"]
        if entry["item_id"] in collided and entry["pre_w336_check_status"] == "passed"
    }
    assert flipped_from_passed == {18, 23}
    assert {entry["item_id"] for entry in data["items"]
            if entry["item_id"] in collided and entry["status"] == "review"} >= {18, 23}
    for iid in (18, 23):
        assert {r["kind"] for r in collided[iid]} == {"exact"}
        assert {r["matched_title"] for r in collided[iid]}
    # 泛词前缀/长标题近名在真实数据上一条都没误杀
    assert all(
        entry["item_id"] in (18, 23)
        for entry in data["items"] if entry["item_id"] in collided
    )
