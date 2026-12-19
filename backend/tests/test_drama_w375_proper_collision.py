"""W375：专名查重闸门（本地查重 warning + 检索查重 blocked/review/unknown）。

覆盖：
- 归一化复用 `title_collision` 那套；泛词/泛称不算专名（便利店、办公室、沈父、陈姐…）；
- 2 字人名弱信号不误判（「林晚晴」不算「林晚」；两次/标题才算命中；不单独顶到 blocked）；
- 逐字引用校验（quote 必须逐字出现在候选标题/摘要里）；
- 判定表：单人名命中→review、虚构专名→review、两专名同作品→blocked、检索失败/候选不足→unknown；
- 本地重名→warning 且不进 blocked；「已用名清单」注入 outline 提示词；
- 检查记录 append-only（只 INSERT）、结构化字段 `proper_collision` / `collision_kind` /
  `matched_title`，不塞 error 字符串；
- 闸门：block 抛、warn 不抛、off 不跑；24h 内同名复用不发检索；unknown 不复用。
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from backend.app.services.drama import proper_collision as pc
from backend.app.services.inspiration.originality import Candidate, SearchResult


# --------------------------------------------------------------------------- #
# 夹具
# --------------------------------------------------------------------------- #
def _asset(kind: str, name: str, aid: int = 1):
    return {"id": aid, "kind": kind, "name": name}


def _name(name: str, kind: str = "character", *, distinctive: bool | None = None):
    cls = pc.classify_name(name, kind)
    if distinctive is not None:
        cls["distinctive"] = distinctive
    return cls


def _cand(url: str, title: str, excerpt: str = "", platform: str = "起点中文网"):
    return Candidate(url=url, title=title, platform=platform, excerpt=excerpt)


def _sr(cands, queries=None, *, errors=None, no_tool_calls=0):
    qs = queries if queries is not None else [
        {"layer": "L1", "query": "q", "ok": True, "result_count": len(cands)},
    ]
    return SearchResult(candidates=list(cands), queries=list(qs),
                        errors=list(errors or []), no_tool_calls=no_tool_calls)


class _FakeSearcher:
    def __init__(self, sr):
        self.sr = sr
        self.calls: list[list] = []

    async def __call__(self, queries):
        self.calls.append(list(queries))
        if isinstance(self.sr, Exception):
            raise self.sr
        return self.sr


async def _seed_project(db, *, drama_id="w375p", title="读心测试",
                        assets=None, outline=None, source_item=None):
    from backend.app.db.models import DramaAsset, DramaProject

    db.add(DramaProject(
        id=drama_id, owner_user_id=1, title=title, logline="测试",
        genre_major="现代言情", genre_minor="都市总裁",
        duration_target_sec=90, budget_cny=8.0, spent_cny=0.0,
        outline_json=json.dumps(outline or {"synopsis": "林晚在便利店上夜班。"},
                                ensure_ascii=False),
        source_inspiration_id=source_item,
    ))
    for i, (kind, name) in enumerate(assets or [], 1):
        db.add(DramaAsset(drama_id=drama_id, kind=kind, name=name,
                          profile_json="{}", desc_json="{}"))
    await db.commit()


# =========================================================================== #
# 1) 归一化 / 泛词 / 2 字人名边界
# =========================================================================== #
def test_normalization_reuses_title_key():
    assert pc.proper_key(" 沈 砚 舟 ") == pc.proper_key("沈砚舟")
    assert pc.proper_key("林晚的便利店（夜班）") == "林晚的便利店"
    assert pc.proper_key("《青云宗》") == "青云宗"
    assert pc.proper_key("沈氏集团！") == "沈氏集团"


def test_generic_words_are_not_proper_names():
    for name, kind in (("便利店", "scene"), ("办公室", "scene"),
                       ("旧城区天台", "scene"), ("深夜便利店", "scene"),
                       ("沈家老宅茶室", "scene"), ("沈氏顶层办公室", "scene"),
                       ("胶片相机", "prop"), ("对折黑卡", "prop"),
                       ("银色发夹", "prop"), ("便利店热牛奶", "prop"),
                       ("陈姐", "character"), ("沈父", "character"),
                       ("周助理", "character")):
        cls = pc.classify_name(name, kind)
        assert cls["distinctive"] is False, (name, kind, cls)


def test_real_proper_names_are_distinctive():
    char_keys = {"林晚"}
    assert pc.classify_name("林晚", "character")["distinctive"] is True
    assert pc.classify_name("沈砚舟", "character")["distinctive"] is True
    assert pc.classify_name("苏小满", "character")["distinctive"] is True
    assert pc.classify_name("林晚的便利店（夜班）", "scene",
                            char_keys=char_keys)["distinctive"] is True
    assert pc.classify_name("沈氏集团顶层办公室", "scene")["distinctive"] is True
    assert pc.classify_name("青云宗", "org")["distinctive"] is True


def test_collect_project_names_extracts_org_and_skips_generic():
    assets = [
        _asset("character", "林晚", 1),
        _asset("character", "沈砚舟", 7),
        _asset("character", "陈姐", 2),
        _asset("scene", "林晚的便利店（夜班）", 3),
        _asset("scene", "沈氏集团顶层办公室", 4),
        _asset("scene", "旧城区天台", 5),
        _asset("prop", "对折黑卡", 6),
    ]
    outline = {"synopsis": "他掌控沈氏集团，青云宗弟子出现。"}
    names = pc.collect_project_names(assets, outline)
    keys = {n["key"] for n in names}
    assert "林晚" in keys and "沈砚舟" in keys
    assert "沈氏集团" in keys and "青云宗" in keys
    # 泛称保留在 names 清单里（distinctive=False，便于排查/前端展示），但不进检索
    by_name = {n["name"]: n for n in names}
    for generic in ("陈姐", "旧城区天台", "对折黑卡"):
        assert by_name[generic]["distinctive"] is False
    searchable = {n["name"] for n in pc.searchable_names(names)}
    assert "陈姐" not in searchable and "旧城区天台" not in searchable


def test_query_packing_quotes_names_and_caps_queries():
    names = [pc.classify_name(n, "character") for n in
             ("沈砚舟", "苏小满", "周叙", "苏曼", "林晚")]
    names += [pc.classify_name("沈氏集团", "org"), pc.classify_name("青云宗", "org")]
    # 默认：一条查询一个名字（实测打包会丢召回），总查询数受上限约束
    queries = pc.build_name_queries(names, max_queries=4)
    assert len(queries) == 4
    assert all(q["query"].count("“") == 1 for q in queries)
    assert any("角色" in q["query"] for q in queries)
    # 上限之外的名字不搜（宁少不超）
    all_q = pc.build_name_queries(names, max_queries=8)
    assert len(all_q) == 7
    assert any("公司" in q["query"] for q in all_q)
    # 显式打包（测试/其他调用方）仍支持多个名字一条查询
    packed = pc.build_name_queries(names, max_queries=4, per_query=5)
    assert any(q["query"].count("“") > 1 for q in packed)


# =========================================================================== #
# 2) 判定表
# =========================================================================== #
def test_single_person_name_hit_is_review_medium():
    names = [_name("沈砚舟")]
    cands = [_cand("https://u/1", "《白月光她不装了》", "男主沈砚舟步步紧逼，林晚无处可逃。")]
    judged = pc.judge_search(names, cands)
    status, risk, _reason = pc.decide_search_status(
        hits=judged["hits"], multi_name_works=judged["multi_name_works"],
        search_ok=True, checked_count=len(cands))
    assert judged["hits"] and judged["hits"][0]["proper_collision"] is True
    assert judged["hits"][0]["collision_kind"] == "exact"
    assert judged["hits"][0]["matched_title"] == "白月光她不装了"
    assert (status, risk) == ("review", "medium")


def test_fictional_proper_name_hit_is_review_medium():
    names = [pc.classify_name("青云宗", "org"), pc.classify_name("九转玄功", "skill")]
    cands = [_cand("https://u/2", "《仙途》", "少年拜入青云宗，修成九转玄功。")]
    judged = pc.judge_search(names, cands)
    assert len(judged["hits"]) == 2
    status, risk, _ = pc.decide_search_status(
        hits=judged["hits"], multi_name_works=judged["multi_name_works"],
        search_ok=True, checked_count=1)
    # 两个专名命中**同一作品** → blocked/high（虚构专名不是泛词）
    assert (status, risk) == ("blocked", "high")


def test_single_fictional_name_hit_is_review_medium():
    names = [pc.classify_name("青云宗", "org")]
    cands = [_cand("https://u/2", "《仙途》", "少年拜入青云宗，从此踏上仙途。")]
    judged = pc.judge_search(names, cands)
    assert len(judged["hits"]) == 1
    status, risk, _ = pc.decide_search_status(
        hits=judged["hits"], multi_name_works=judged["multi_name_works"],
        search_ok=True, checked_count=1)
    assert (status, risk) == ("review", "medium")


def test_two_names_same_work_is_blocked_high():
    names = [_name("沈砚舟"), _name("苏小满")]
    cands = [_cand("https://u/3", "《总裁的替身新娘》",
                   "沈砚舟与苏小满的爱恨纠葛，从一场误会开始。")]
    judged = pc.judge_search(names, cands)
    assert len(judged["multi_name_works"]) == 1
    assert set(judged["multi_name_works"][0]["names"]) == {"沈砚舟", "苏小满"}
    assert all(h.get("multi_name_work") for h in judged["hits"])
    status, risk, reason = pc.decide_search_status(
        hits=judged["hits"], multi_name_works=judged["multi_name_works"],
        search_ok=True, checked_count=1)
    assert (status, risk, reason) == ("blocked", "high", "multi_name_same_work")


def test_two_weak_two_char_names_same_work_not_blocked():
    """2 字人名是弱信号：同一作品里只有两个 2 字人名命中 → review，不顶到 blocked。"""
    names = [_name("林晚"), _name("苏曼")]
    cands = [_cand("https://u/4", "《她的秘密》",
                   "林晚和闺蜜苏曼。林晚笑了，苏曼也笑了。")]
    judged = pc.judge_search(names, cands)
    assert len(judged["hits"]) == 2, judged["hits"]
    assert list(judged["multi_name_works"]) == []  # 全是弱信号 → 不升级
    status, risk, _ = pc.decide_search_status(
        hits=judged["hits"], multi_name_works=judged["multi_name_works"],
        search_ok=True, checked_count=1)
    assert (status, risk) == ("review", "medium")


def test_search_failed_is_unknown():
    status, risk, reason = pc.decide_search_status(
        hits=[], multi_name_works=[], search_ok=False, checked_count=0,
        errors=["no_search_llm"])
    assert (status, risk, reason) == ("unknown", "unknown", "search_failed")


def test_insufficient_candidates_is_unknown():
    one = [_cand("https://u/5", "《某书》", "无关内容")]
    status, risk, reason = pc.decide_search_status(
        hits=[], multi_name_works=[], search_ok=True, checked_count=len(one))
    assert (status, risk, reason) == ("unknown", "unknown", "insufficient_candidates")


def test_no_hits_with_enough_candidates_is_passed():
    status, risk, _ = pc.decide_search_status(
        hits=[], multi_name_works=[], search_ok=True, checked_count=3)
    assert (status, risk) == ("passed", "low")


# =========================================================================== #
# 3) 2 字人名边界 / 逐字引用校验
# =========================================================================== #
def test_two_char_name_boundary_not_misjudged():
    rec = _name("林晚")
    # 「林晚晴」不是「林晚」（后接汉字「晴」不在虚词/标点里）——不误判
    assert pc.candidate_hit_for_name(rec, title="林晚晴的春天", excerpt="") is None
    assert pc.candidate_hit_for_name(rec, title="", excerpt="林晚晴在春天里散步。") is None
    # 后接虚词或标点（句号/逗号隔开算边界）→ 算命中（单次即可；文献里「女主：林晚」）
    hit = pc.candidate_hit_for_name(rec, title="陌生作品",
                                    excerpt="林晚说了一句话。")
    assert hit and hit["where"] == "excerpt"
    hit_mid = pc.candidate_hit_for_name(rec, title="",
                                        excerpt="女主：林晚，男主：陈景言。")
    assert hit_mid and hit_mid["where"] == "excerpt"
    hit2 = pc.candidate_hit_for_name(rec, title="林晚的秘密", excerpt="")
    assert hit2 and hit2["where"] == "title"


def test_quote_verification_rejects_fabricated_quote():
    assert pc.verify_quote("沈砚舟步步紧逼", "《某书》：沈砚舟步步紧逼，林晚无路可退。")
    assert not pc.verify_quote("沈砚舟是外星人", "《某书》：沈砚舟步步紧逼，林晚无路可退。")
    # 命中行里的 quote 必须是候选文本里的逐字片段
    names = [_name("沈砚舟")]
    cands = [_cand("https://u/6", "《某书》", "沈砚舟步步紧逼，林晚无路可退。")]
    judged = pc.judge_search(names, cands)
    for h in judged["hits"]:
        assert h["quote"] and pc.verify_quote(h["quote"], "《某书》\n沈砚舟步步紧逼，林晚无路可退。")


# =========================================================================== #
# 4) 本地查重（warning）
# =========================================================================== #
def test_local_exact_collision_is_warning():
    mine = [_name("林晚"), _name("沈砚舟")]
    others = [{
        "name": "林晚", "key": pc.proper_key("林晚"), "kind": "character",
        "matched_title": "对门暗战", "source": "local_inspiration", "source_id": 4,
    }]
    texts = [{"source_id": 24, "title": "听见你的心跳",
              "text": "林晚是个配音师。林晚戴上耳机。"}]
    warnings = pc.local_collisions(mine, others, texts)
    assert len(warnings) == 2
    assert all(w["proper_collision"] is True for w in warnings)
    assert all(w["collision_kind"] == "exact" for w in warnings)
    titles = {w["matched_title"] for w in warnings}
    assert titles == {"对门暗战", "听见你的心跳"}


def test_local_generic_name_not_warned():
    mine = [_name("便利店")]  # 泛词：distinctive=False
    others = [{"name": "便利店", "key": "便利店", "kind": "scene",
               "matched_title": "别的作品", "source": "local_project", "source_id": "x"}]
    texts = [{"source_id": 1, "title": "别的作品", "text": "她走进便利店买水。"}]
    assert pc.local_collisions(mine, others, texts) == []


def test_used_names_prompt_block_injected_only_when_non_empty():
    from backend.app.services.drama import prompts

    assert prompts.render_used_names_block([]) == ""
    block = prompts.render_used_names_block(["林晚", "沈砚舟", "青云宗"])
    assert "已用名清单" in block and "林晚" in block and "禁止重名" in block
    assert "沈砚舟" in block and "青云宗" in block


# =========================================================================== #
# 5) 记录 append-only + 结构化字段 + 闸门行为
# =========================================================================== #
@pytest.mark.asyncio
async def test_records_append_only_and_structured(_isolate_data_dir, db_session):
    from backend.app.db.models import DramaProperCheck

    await _seed_project(db_session, assets=[
        ("character", "沈砚舟"), ("character", "苏小满"), ("scene", "林晚的便利店（夜班）"),
    ])
    project = await db_session.get(
        __import__("backend.app.db.models", fromlist=["DramaProject"]).DramaProject,
        "w375p",
    )
    sr = _sr([_cand("https://u/9", "《总裁的替身新娘》",
                    "沈砚舟与苏小满的爱恨纠葛。")],
             queries=[{"layer": "L1", "query": "“沈砚舟” 小说 角色",
                       "ok": True, "result_count": 1}])
    fake = _FakeSearcher(sr)
    out1 = await pc.run_search_check(db_session, project, searcher=fake)
    assert out1["status"] == "blocked" and out1["risk_level"] == "high"
    assert out1["proper_collision"] is True
    hit = out1["hits"][0]
    assert hit["proper_collision"] is True
    assert hit["collision_kind"] == "exact"
    assert hit["matched_title"] == "总裁的替身新娘"
    # 命中不塞 error 字符串
    assert not out1["error"], out1["error"]
    # 再跑一次 → 追加一行（append-only），旧行原样保留
    out2 = await pc.run_search_check(db_session, project, searcher=fake)
    rows = list((await db_session.execute(
        select(DramaProperCheck).where(DramaProperCheck.drama_id == "w375p")
        .order_by(DramaProperCheck.id)
    )).scalars().all())
    assert len(rows) == 2 and rows[0].id < rows[1].id
    assert rows[0].status == rows[1].status == "blocked"
    assert out2["id"] > out1["id"]
    # 结构化字段确实落在库里（不解析 error）
    stored = json.loads(rows[0].hits_json)
    assert stored and stored[0]["proper_collision"] is True
    assert stored[0]["collision_kind"] == "exact"
    assert stored[0]["matched_title"] == "总裁的替身新娘"


@pytest.mark.asyncio
async def test_local_check_against_other_project_and_inspiration(
    _isolate_data_dir, db_session,
):
    from backend.app.db.models import InspirationItem, DramaProject
    from datetime import date

    await _seed_project(db_session, drama_id="w375_a", title="甲",
                        assets=[("character", "沈砚舟"), ("character", "陈姐")])
    await _seed_project(db_session, drama_id="w375_b", title="乙",
                        assets=[("character", "沈砚舟")])
    db_session.add(InspirationItem(
        owner_user_id=1, run_id="r", item_date=date(2026, 12, 19),
        title="听见你的心跳", logline="配音师林晚", recommended_type="drama",
        audience="female", genre_major="现代言情", genre_minor="甜宠",
        theme="林晚是个配音师，林晚戴上耳机。", hook="", dedupe_key="k1",
        protagonist_json=json.dumps({"identity": "林晚，25 岁配音师"},
                                    ensure_ascii=False),
    ))
    await db_session.commit()
    project = await db_session.get(DramaProject, "w375_a")
    out = await pc.run_local_check(db_session, project)
    # 沈砚舟 ↔ 乙项目（本地重名 warning）；陈姐是泛称 → 不告警
    names = {w["name"] for w in out["warnings"]}
    assert "沈砚舟" in names
    assert "陈姐" not in names
    assert out["status"] == "review" and out["risk_level"] == "medium"
    row = out["warnings"][0]
    assert row["proper_collision"] is True and row["collision_kind"] == "exact"
    assert row["matched_title"] == "乙"


@pytest.mark.asyncio
async def test_gate_block_warn_off_and_reuse(_isolate_data_dir, db_session, monkeypatch):
    from backend.app.db.models import DramaProject

    await _seed_project(db_session, assets=[("character", "沈砚舟"),
                                            ("character", "苏小满")])
    sr = _sr([_cand("https://u/10", "《总裁的替身新娘》",
                    "沈砚舟与苏小满的爱恨纠葛。")],
             queries=[{"layer": "L1", "query": "q", "ok": True, "result_count": 1}])
    fake = _FakeSearcher(sr)

    # block：blocked 抛 ProperNameCollisionError
    with pytest.raises(pc.ProperNameCollisionError) as ei:
        await pc.ensure_proper_gate("w375p", stage="assets", mode="block",
                                    searcher=fake)
    assert ei.value.code == "PROPER_NAME_BLOCKED"
    assert "同一作品命中多个专名" in str(ei.value)
    assert len(fake.calls) == 1

    # 复用：名称没变 → 24h 内不再发检索，直接按旧结论抛
    with pytest.raises(pc.ProperNameCollisionError):
        await pc.ensure_proper_gate("w375p", stage="shots", mode="block",
                                    searcher=fake)
    assert len(fake.calls) == 1, "名称未变时应复用，不再发检索"

    # warn：不抛，返回结论
    res = await pc.ensure_proper_gate("w375p", stage="assets", mode="warn",
                                      searcher=fake)
    assert res["status"] == "blocked" and res["mode"] == "warn"

    # off：不跑、不写记录
    before = await pc.latest_records(db_session, "w375p", limit=100)
    res_off = await pc.ensure_proper_gate("w375p", stage="assets", mode="off",
                                          searcher=fake)
    assert res_off is None
    after = await pc.latest_records(db_session, "w375p", limit=100)
    assert len(after) == len(before)


@pytest.mark.asyncio
async def test_unknown_is_not_reused_and_blocks_in_block_mode(
    _isolate_data_dir, db_session,
):
    await _seed_project(db_session, assets=[("character", "沈砚舟")])
    failed = _FakeSearcher(_sr([], queries=[], errors=["no_search_llm"]))
    res = await pc.ensure_proper_gate("w375p", stage="assets", mode="warn",
                                      searcher=failed)
    assert res["status"] == "unknown" and res["risk_level"] == "unknown"
    assert "no_search_llm" in (res["search"]["error"] or "")
    # unknown 不缓存：再跑一次会重新发检索
    await pc.ensure_proper_gate("w375p", stage="assets", mode="warn",
                                searcher=failed)
    assert len(failed.calls) >= 2

    # block 模式下 unknown 也拦（不放行）
    with pytest.raises(pc.ProperNameCollisionError) as ei:
        await pc.ensure_proper_gate("w375p", stage="assets", mode="block",
                                    searcher=failed)
    assert ei.value.code == "PROPER_NAME_UNKNOWN"
    assert "未能完成" in str(ei.value)


@pytest.mark.asyncio
async def test_unknown_reason_when_candidates_insufficient(
    _isolate_data_dir, db_session,
):
    await _seed_project(db_session, assets=[("character", "沈砚舟")])
    one = _FakeSearcher(_sr([_cand("https://u/1", "《无关》", "没有名字")],
                            queries=[{"layer": "L1", "query": "q", "ok": True,
                                      "result_count": 1}]))
    res = await pc.ensure_proper_gate("w375p", stage="assets", mode="warn",
                                      searcher=one)
    assert res["status"] == "unknown"
    assert "insufficient_candidates" in (res["search"]["error"] or "")


@pytest.mark.asyncio
async def test_outline_prompt_contains_used_names_block(
    _isolate_data_dir, db_session,
):
    from backend.app.services.drama import outline as outline_mod
    from backend.app.db.models import DramaProject

    await _seed_project(db_session, drama_id="w375_other", title="旧作",
                        assets=[("character", "陆衍"), ("character", "沈砚")])
    db_session.add(DramaProject(
        id="w375_new", owner_user_id=1, title="新作", logline="",
        genre_major="现代言情", genre_minor="", duration_target_sec=90,
        episodes_target=3, budget_cny=8.0, spent_cny=0.0,
    ))
    await db_session.commit()
    new = await db_session.get(DramaProject, "w375_new")
    used = await pc.used_names_for_prompt(db_session, "w375_new")
    assert "陆衍" in used or "沈砚" in used
    prompt = outline_mod.build_outline_prompt(new, used_names=used)
    assert "已用名清单" in prompt and "禁止重名" in prompt
    assert ("陆衍" in prompt) or ("沈砚" in prompt)
    # 不带清单时不注入（保持旧行为/不加噪音）
    assert "已用名清单" not in outline_mod.build_outline_prompt(new)


@pytest.mark.asyncio
async def test_pipeline_assets_stage_runs_gate_before_images(
    _isolate_data_dir, db_session, monkeypatch,
):
    """出图前入口：assets 阶段在调用出图前先跑专名闸门，拦住就不出图。"""
    from backend.app.db.models import DramaEpisode, DramaProject
    from backend.app.services.drama import assets as assets_mod
    from backend.app.services.drama import pipeline

    db_session.add(DramaProject(
        id="w375_pipe", owner_user_id=1, title="闸门项目", logline="",
        genre_major="现代言情", genre_minor="", duration_target_sec=90,
        episodes_target=3, budget_cny=8.0, spent_cny=0.0,
    ))
    db_session.add(DramaEpisode(
        id="w375_pipe_e1", owner_user_id=1, drama_id="w375_pipe", idx=1,
        title="第1集", status="scripted", error=None,
    ))
    await db_session.commit()

    called = {"gate": 0, "images": 0}

    async def fake_gate(drama_id, **kwargs):
        called["gate"] += 1
        raise pc.ProperNameCollisionError(
            drama_id, "blocked", message="专名查重未通过（blocked/high）：同名")

    async def fake_assets(*args, **kwargs):
        called["images"] += 1
        return {}

    monkeypatch.setattr(pc, "ensure_proper_gate", fake_gate)
    monkeypatch.setattr(assets_mod, "generate_episode_assets", fake_assets)
    with pytest.raises(pc.ProperNameCollisionError):
        await pipeline.run_stage("t_w375", "w375_pipe", "w375_pipe_e1", "assets", 1)
    assert called == {"gate": 1, "images": 0}, "闸门必须在任何出图调用之前执行"
