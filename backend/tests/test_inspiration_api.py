"""灵感 API 单测：状态/列表/详情/编辑/淘汰/生成/运行/熔断重置/来源 CRUD。"""
from __future__ import annotations

import json
from datetime import UTC, date, datetime

import pytest

from backend.app.services.inspiration import pipeline
from backend.app.db.models import InspirationRun


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


async def _seed_item(**overrides):
    from backend.app.db.session import get_session_factory
    from backend.app.db.models import InspirationItem

    base = dict(
        owner_user_id=None, run_id="run_x", item_date=date(2026, 12, 6),
        title="被宗门除名后我靠养猪成圣", logline="一句话卖点",
        recommended_type="drama", audience="male", audience_detail="18-30 男",
        genre_major="玄幻", genre_minor="东方玄幻", theme="核心情绪价值",
        hook="钩子", protagonist_json="{}", scale_json="{}",
        novel_payload_json=json.dumps({
            "audience": "male", "genre": "玄幻", "subgenre": "东方玄幻",
            "theme": "长" * 300, "notes": "", "target_chapters": 20,
            "words_per_chapter": 2500,
        }, ensure_ascii=False),
        drama_payload_json=json.dumps({
            "style": "2D国漫厚涂", "episodes_target": 10,
            "duration_target_sec": 90, "aspect_ratio": "9:16",
        }, ensure_ascii=False),
        dedupe_key="k1", status="new", created_at=_now(), updated_at=_now(),
    )
    base.update(overrides)
    factory = get_session_factory()
    async with factory() as s:
        item = InspirationItem(**base)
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


@pytest.mark.asyncio
async def test_status_endpoint(_isolate_data_dir, admin_token, monkeypatch):
    from backend.app.core import config as cfgmod
    monkeypatch.setattr(cfgmod.settings, "INSPIRATION_ENABLED", True)
    async with _client(admin_token) as c:
        r = await c.get("/api/inspirations/status")
        assert r.status_code == 200
        body = r.json()
        assert body["enabled"] is True
        assert body["running"] is False
        assert "circuit_open" in body
        assert "next_run_at" in body


@pytest.mark.asyncio
async def test_list_and_detail(_isolate_data_dir, admin_token):
    item_id = await _seed_item()
    async with _client(admin_token) as c:
        r = await c.get("/api/inspirations")
        assert r.status_code == 200
        body = r.json()
        assert body["total"] == 1
        assert body["items"][0]["id"] == item_id
        assert body["items"][0]["genre_major"] == "玄幻"

        r = await c.get(f"/api/inspirations/{item_id}")
        assert r.status_code == 200
        detail = r.json()
        assert detail["title"].startswith("被宗门除名")
        assert detail["novel_payload"]["genre"] == "玄幻"
        assert "scores" in detail


@pytest.mark.asyncio
async def test_list_filters(_isolate_data_dir, admin_token):
    await _seed_item()
    async with _client(admin_token) as c:
        r = await c.get("/api/inspirations", params={"status": "new"})
        assert r.json()["total"] == 1
        r = await c.get("/api/inspirations", params={"status": "adopted"})
        assert r.json()["total"] == 0
        r = await c.get("/api/inspirations", params={"q": "养猪"})
        assert r.json()["total"] == 1
        r = await c.get("/api/inspirations", params={"q": "不存在"})
        assert r.json()["total"] == 0


@pytest.mark.asyncio
async def test_patch_and_reject(_isolate_data_dir, admin_token):
    item_id = await _seed_item()
    async with _client(admin_token) as c:
        r = await c.patch(f"/api/inspirations/{item_id}", json={"title": "改过的标题"})
        assert r.status_code == 200
        r = await c.get(f"/api/inspirations/{item_id}")
        assert r.json()["title"] == "改过的标题"

        # 受众非法拦截
        r = await c.patch(f"/api/inspirations/{item_id}", json={"audience": "general"})
        assert r.status_code == 422

        # 题材非法拦截
        r = await c.patch(f"/api/inspirations/{item_id}", json={"genre_major": "不存在"})
        assert r.status_code == 422

        r = await c.post(f"/api/inspirations/{item_id}/reject")
        assert r.status_code == 200
        assert r.json()["status"] == "rejected"


@pytest.mark.asyncio
async def test_generate_conflict_and_mock(_isolate_data_dir, admin_token, monkeypatch):
    from backend.app.api import inspiration_routes
    from backend.app.services.inspiration.types import InspirationError

    async with _client(admin_token) as c:
        # 已在运行时 → 409
        async def _busy(*a, **kw):
            raise InspirationError("已有生成任务在运行中，请稍候")
        monkeypatch.setattr(
            inspiration_routes.pipeline, "start_run", _busy,
        )
        r = await c.post("/api/inspirations/generate", json={"trigger": "manual"})
        assert r.status_code == 409

        # 正常触发 → 202
        async def _ok(*a, **kw):
            return {"run_id": "run_test", "started_at": "2026-12-06T10:00:00"}
        monkeypatch.setattr(
            inspiration_routes.pipeline, "start_run", _ok,
        )
        r = await c.post("/api/inspirations/generate", json={"trigger": "manual"})
        assert r.status_code == 202
        assert r.json()["run_id"] == "run_test"


@pytest.mark.asyncio
async def test_runs_list_and_detail(_isolate_data_dir, admin_token, db_session):
    from backend.app.db.models import InspirationRun

    now = _now()
    db_session.add(InspirationRun(
        id="run_1", run_date=date(2026, 12, 6), trigger="manual",
        status="failed", stage="failed", progress=0, error="测试错误",
        started_at=now, finished_at=now, created_at=now, log_tail="line1\nline2",
    ))
    await db_session.commit()

    async with _client(admin_token) as c:
        r = await c.get("/api/inspirations/runs")
        assert r.status_code == 200
        assert r.json()["total"] == 1

        r = await c.get("/api/inspirations/runs/run_1")
        assert r.status_code == 200
        detail = r.json()
        assert detail["run_id"] == "run_1"
        assert detail["status"] == "failed"
        assert detail["log_tail"] == ["line1", "line2"]


@pytest.mark.asyncio
async def test_circuit_breaker(_isolate_data_dir, admin_token, db_session):
    from backend.app.db.models import InspirationRun

    now = _now()
    for i in range(2):
        db_session.add(InspirationRun(
            id=f"run_f{i}", run_date=date(2026, 12, 5), trigger="manual",
            status="failed", stage="failed", created_at=now,
        ))
    await db_session.commit()

    assert await pipeline.consecutive_failures() == 2
    assert await pipeline.circuit_open() is True

    async with _client(admin_token) as c:
        r = await c.get("/api/inspirations/status")
        assert r.json()["circuit_open"] is True
        assert r.json()["consecutive_failures"] == 2

        r = await c.post("/api/inspirations/reset-circuit")
        assert r.status_code == 200
        assert await pipeline.circuit_open() is False


@pytest.mark.asyncio
async def test_sources_crud_and_test(_isolate_data_dir, admin_token, monkeypatch):
    from backend.app.api import inspiration_routes
    from backend.app.services.inspiration.types import Signal

    async with _client(admin_token) as c:
        r = await c.post("/api/inspirations/sources", json={
            "name": "起点月票榜", "source_type": "rss",
            "url": "https://example.com/rss", "weight": 1.0,
            "enabled": True, "config_json": {}, "headers_json": {},
        })
        assert r.status_code == 200
        sid = r.json()["id"]

        r = await c.get("/api/inspirations/sources")
        assert r.json()["items"][0]["id"] == sid

        r = await c.patch(f"/api/inspirations/sources/{sid}", json={
            "name": "改名", "source_type": "rss",
            "url": "https://example.com/rss2", "weight": 2.0,
            "enabled": False, "config_json": {}, "headers_json": {},
        })
        assert r.status_code == 200
        assert r.json()["name"] == "改名"

        # test 抓取（离线 mock）
        now = datetime.now(UTC)
        fake_signals = [
            Signal(sid="s0", title="标题一", url="https://a.com/1", excerpt="",
                   source_id=sid, source_name="x", source_type="rss",
                   fetched_at=now),
            Signal(sid="s1", title="标题二", url="https://a.com/2", excerpt="",
                   source_id=sid, source_name="x", source_type="rss",
                   fetched_at=now),
        ]
        async def _fake(*a, **kw):
            return fake_signals, []
        monkeypatch.setattr(
            inspiration_routes.collect_mod, "collect_sources", _fake,
        )
        r = await c.post(f"/api/inspirations/sources/{sid}/test")
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True
        assert body["count"] == 2
        assert body["samples"] == ["标题一", "标题二"]

        r = await c.delete(f"/api/inspirations/sources/{sid}")
        assert r.status_code == 200
        r = await c.get("/api/inspirations/sources")
        assert r.json()["items"] == []


# ---------------------------------------------------------------------------
# W385：来源列表透出「实际检索地址」+ 当前搜索通道
# ---------------------------------------------------------------------------

def _magpie_url() -> str:
    """DB 里 api 源的历史地址（W382 后已不再被请求，但列值不动）。"""
    return "https://magpie.ls-lh.cn/v1/responses"


async def _seed_three_sources(client) -> dict[str, dict]:
    """建 api / html / rss 各一条，返回列表（按 source_type 索引）。"""
    payloads = [
        ("灵感搜索 · q", "api", _magpie_url(), {"query": "q", "max_results": 20}),
        ("起点月票榜", "html", "https://m.qidian.com/rank/yuepiao/",
         {"item_selector": "li"}),  # html 必须有 item_selector，否则 422
        ("某 RSS", "rss", "https://example.com/rss", {}),
    ]
    for name, stype, url, cfg in payloads:
        r = await client.post("/api/inspirations/sources", json={
            "name": name, "source_type": stype, "url": url, "weight": 1.0,
            "enabled": True, "config_json": cfg, "headers_json": {},
        })
        assert r.status_code == 200, (stype, r.text)
    items = (await client.get("/api/inspirations/sources")).json()["items"]
    return {x["source_type"]: x for x in items}


@pytest.mark.asyncio
async def test_sources_effective_url_searxng_default(_isolate_data_dir, admin_token, monkeypatch):
    """默认 searxng：api 源 `effective_url` 是本地检索端点，`url` 原值不变。"""
    from backend.app.core import config as cfgmod

    monkeypatch.setattr(cfgmod.settings, "INSPIRATION_SEARCH_PROVIDER", "searxng")
    monkeypatch.setattr(cfgmod.settings, "SEARXNG_BASE_URL", "http://127.0.0.1:8080")
    async with _client(admin_token) as c:
        items = await _seed_three_sources(c)
        api = items["api"]
        assert api["url"] == _magpie_url(), "`url` 必须是 DB 原值，不能被改写"
        assert api["effective_url"] == "http://127.0.0.1:8080/search"
        assert api["search_provider"] == "searxng"
        # html / rss 不走搜索通道：地址就是 DB 的 url，provider 为空串
        for stype in ("html", "rss"):
            assert items[stype]["effective_url"] == items[stype]["url"]
            assert items[stype]["search_provider"] == ""

        # 单条返回（POST/PATCH 也走同一个 _source_public，字段一致）
        r = await c.patch(f"/api/inspirations/sources/{api['id']}", json={
            "name": "改名", "source_type": "api", "url": _magpie_url(),
            "weight": 2.0, "enabled": False,
            "config_json": {"query": "q2"}, "headers_json": {},
        })
        assert r.status_code == 200
        body = r.json()
        assert body["effective_url"] == "http://127.0.0.1:8080/search"
        assert body["search_provider"] == "searxng"
        assert body["url"] == _magpie_url()


@pytest.mark.asyncio
async def test_sources_effective_url_magpie_rollback(_isolate_data_dir, admin_token, monkeypatch):
    """回滚到 magpie：api 源显示 DB 的 url（旧字段含义），非 api 源不受影响。"""
    from backend.app.core import config as cfgmod

    monkeypatch.setattr(cfgmod.settings, "INSPIRATION_SEARCH_PROVIDER", "magpie")
    async with _client(admin_token) as c:
        items = await _seed_three_sources(c)
        api = items["api"]
        assert api["search_provider"] == "magpie"
        assert api["effective_url"] == api["url"] == _magpie_url()
        for stype in ("html", "rss"):
            assert items[stype]["effective_url"] == items[stype]["url"]
            assert items[stype]["search_provider"] == ""


@pytest.mark.asyncio
async def test_sources_effective_url_trailing_slash_and_empty_base(
    _isolate_data_dir, admin_token, monkeypatch,
):
    """`SEARXNG_BASE_URL` 带尾斜杠不能拼出 `//search`；配成空时给空串（不顶替旧地址）。"""
    from backend.app.core import config as cfgmod
    from backend.app.api import inspiration_routes

    monkeypatch.setattr(cfgmod.settings, "INSPIRATION_SEARCH_PROVIDER", "searxng")
    endpoint = inspiration_routes._searxng_search_endpoint

    monkeypatch.setattr(cfgmod.settings, "SEARXNG_BASE_URL", "http://searx.local:9999/")
    assert endpoint() == "http://searx.local:9999/search"
    monkeypatch.setattr(cfgmod.settings, "SEARXNG_BASE_URL", "  http://searx.local:9999/  ")
    assert endpoint() == "http://searx.local:9999/search", "首尾空白也要吃掉"
    monkeypatch.setattr(cfgmod.settings, "SEARXNG_BASE_URL", "")
    assert endpoint() == ""

    # 端到端：空 base 时 api 源的 effective_url 为空串，而不是回退成 DB 的 magpie 地址
    async with _client(admin_token) as c:
        items = await _seed_three_sources(c)
        assert items["api"]["effective_url"] == ""
        assert items["api"]["search_provider"] == "searxng"
        assert items["api"]["url"] == _magpie_url()


@pytest.mark.asyncio
async def test_sources_effective_url_matches_searx_search_request(monkeypatch):
    """列表显示的地址必须与检索侧真正请求的地址**逐字一致**（防两处拼法漂移）。"""
    import httpx

    from backend.app.api import inspiration_routes
    from backend.app.core import config as cfgmod
    from backend.app.services.inspiration import searxng as searxng_mod

    monkeypatch.setattr(cfgmod.settings, "SEARXNG_BASE_URL", "http://127.0.0.1:8080/")
    seen: dict[str, str] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url.copy_with(query=None))
        return httpx.Response(200, json={"results": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await searxng_mod.searx_search(client, "剑骨焚天 小说", limit=5)

    assert seen["url"] == "http://127.0.0.1:8080/search"
    assert inspiration_routes._searxng_search_endpoint() == seen["url"]


# ---------------------------------------------------------------------------
# 状态机约束 / 运行详情 / 生成信息 / 来源校验
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_state_machine_guards(_isolate_data_dir, admin_token):
    item_id = await _seed_item()
    async with _client(admin_token) as c:
        # 已淘汰的灵感不能再淘汰 / 重新生成 / 创建
        r = await c.post(f"/api/inspirations/{item_id}/reject")
        assert r.status_code == 200
        r = await c.post(f"/api/inspirations/{item_id}/reject")
        assert r.status_code == 409
        r = await c.post(f"/api/inspirations/{item_id}/regenerate", json={})
        assert r.status_code == 409
        r = await c.post(f"/api/inspirations/{item_id}/create", json={"target_type": "drama"})
        assert r.status_code == 409
        # 淘汰不影响已存在的 created_project_*（这里本来就没创建）
        r = await c.get(f"/api/inspirations/{item_id}")
        assert r.json()["status"] == "rejected"


@pytest.mark.asyncio
async def test_run_detail_has_stage_timings_and_log(_isolate_data_dir, admin_token, db_session):
    now = _now()
    db_session.add(InspirationRun(
        id="run_t", run_date=date(2026, 12, 6), trigger="auto_catchup",
        status="success", stage="done", progress=100, item_id=None,
        started_at=now, finished_at=now, created_at=now, log_tail="[collect] a\n[done] b",
        stage_timings_json=json.dumps({
            "collect": {"elapsed_ms": 120}, "dedupe": {"elapsed_ms": 5},
            "score": {"elapsed_ms": 900}, "distill": {"elapsed_ms": 1500},
            "persist": {"elapsed_ms": 12},
        }),
        llm_model="MiniMax-M3",
    ))
    await db_session.commit()
    async with _client(admin_token) as c:
        r = await c.get("/api/inspirations/runs/run_t")
        assert r.status_code == 200
        body = r.json()
        assert body["trigger"] == "auto_catchup"
        assert set(body["stage_timings"]) == {"collect", "dedupe", "score", "distill", "persist"}
        assert body["stage_timings"]["score"]["elapsed_ms"] == 900
        assert body["log_tail"] == ["[collect] a", "[done] b"]
        assert body["elapsed_seconds"] is not None
        assert body["llm_model"] == "MiniMax-M3"
        # 不存在的运行
        r = await c.get("/api/inspirations/runs/nope")
        assert r.status_code == 404
        # 非失败运行不能重试
        r = await c.post("/api/inspirations/runs/run_t/retry")
        assert r.status_code == 409


@pytest.mark.asyncio
async def test_item_detail_generation_info(_isolate_data_dir, admin_token, db_session):
    item_id = await _seed_item(run_id="run_gen")
    now = _now()
    db_session.add(InspirationRun(
        id="run_gen", run_date=date(2026, 12, 6), trigger="auto", status="success",
        stage="done", started_at=now, finished_at=now, created_at=now,
        llm_model="MiniMax-M3",
    ))
    await db_session.commit()
    async with _client(admin_token) as c:
        r = await c.get(f"/api/inspirations/{item_id}")
        d = r.json()
        assert d["run_id"] == "run_gen"
        assert d["llm_model"] == "MiniMax-M3"
        assert d["trigger"] == "auto"
        assert d["prompt_version"] == "inspire-v4"  # W452 升级
        assert d["generated_at"]
        # 平铺子分 + 原始 payload 字符串
        assert d["score_total"] == d["scores"]["total"]
        assert json.loads(d["novel_payload_json"])["target_chapters"] == 20
        assert d["novel_payload"]["audience"] == "male"


@pytest.mark.asyncio
async def test_patch_accepts_payload_as_string(_isolate_data_dir, admin_token):
    item_id = await _seed_item()
    async with _client(admin_token) as c:
        r = await c.patch(f"/api/inspirations/{item_id}", json={
            "novel_payload_json": json.dumps({"theme": "长" * 300, "audience": "male",
                                              "genre": "玄幻", "subgenre": "东方玄幻"}),
        })
        assert r.status_code == 200
        r = await c.get(f"/api/inspirations/{item_id}")
        assert r.json()["novel_payload"]["audience"] == "male"

        # 非法 JSON 字符串 → 422
        r = await c.patch(f"/api/inspirations/{item_id}", json={"drama_payload_json": "{bad json"})
        assert r.status_code == 422


@pytest.mark.asyncio
async def test_source_validation(_isolate_data_dir, admin_token, monkeypatch):
    async with _client(admin_token) as c:
        # 非 http(s)
        r = await c.post("/api/inspirations/sources", json={
            "name": "x", "source_type": "rss", "url": "ftp://example.com/rss",
        })
        assert r.status_code == 422
        # html 缺 item_selector
        r = await c.post("/api/inspirations/sources", json={
            "name": "x", "source_type": "html", "url": "https://example.com/rank",
            "config_json": {},
        })
        assert r.status_code == 422
        # 合法 html
        r = await c.post("/api/inspirations/sources", json={
            "name": "榜单", "source_type": "html", "url": "https://example.com/rank",
            "config_json": {"item_selector": "ul li", "title_selector": "a"},
        })
        assert r.status_code == 200
        body = r.json()
        assert body["config_json"]["item_selector"] == "ul li"
        assert body["last_status"] is None and body["last_fetch_at"] is None
        sid = body["id"]
        # PATCH 同样校验
        r = await c.patch(f"/api/inspirations/sources/{sid}", json={
            "name": "榜单", "source_type": "html", "url": "https://example.com/rank",
            "config_json": {},
        })
        assert r.status_code == 422
        # 测试抓取：来源失败时 ok=false 并带 error
        from backend.app.api import inspiration_routes

        async def _boom(*a, **kw):
            return [], [{"source": "榜单", "error": "HTTP 403"}]
        monkeypatch.setattr(inspiration_routes.collect_mod, "collect_sources", _boom)
        r = await c.post(f"/api/inspirations/sources/{sid}/test")
        assert r.status_code == 200
        assert r.json()["ok"] is False and "403" in r.json()["error"]


@pytest.mark.asyncio
async def test_drama_routes(_isolate_data_dir, admin_token):
    async with _client(admin_token) as c:
        body = {
            "title": "测试漫剧", "logline": "卖点", "audience": "female",
            "genre_major": "现代言情", "genre_minor": "甜宠", "theme": "主题", "hook": "钩子",
            "protagonist_json": "{}", "style": "2D国漫厚涂", "episodes_target": 12,
            "duration_target_sec": 60, "aspect_ratio": "9:16", "source_inspiration_id": 42,
        }
        r = await c.post("/api/drama/projects", json=body)
        assert r.status_code == 200
        first = r.json()
        assert first["status"] == "draft" and first["idempotent"] is False
        assert first["episodes_target"] == 12

        # 同一 source_inspiration_id 重复创建 → 返回已存在草稿
        r = await c.post("/api/drama/projects", json={**body, "title": "改了标题"})
        assert r.status_code == 200
        again = r.json()
        assert again["id"] == first["id"] and again["idempotent"] is True
        assert again["title"] == "测试漫剧"

        r = await c.get(f"/api/drama/projects/{first['id']}")
        assert r.status_code == 200
        assert r.json()["source_inspiration_id"] == 42

        r = await c.get("/api/drama/projects/nope")
        assert r.status_code == 404


@pytest.mark.asyncio
async def test_manual_source_test_writes_status_and_keeps_backoff_honest(
    _isolate_data_dir, admin_token, db_session, monkeypatch,
):
    """W139：手测结果必须与自动运行一致落库；失败不清退避/不累计次数，成功才清。"""
    from backend.app.api import inspiration_routes
    from backend.app.db.models import InspirationSource
    from backend.app.db.session import get_session_factory
    from backend.app.services.inspiration import backoff as backoff_mod
    from backend.app.services.inspiration.types import Signal

    async with get_session_factory()() as s:
        src = InspirationSource(
            name="源X", source_type="api", url="https://magpie.example/v1/responses",
            enabled=True, weight=1.0, config_json='{"query": "q"}', headers_json="{}",
        )
        s.add(src)
        await s.commit()
        await s.refresh(src)
        sid = src.id
    await backoff_mod.record({sid: {"ok": False, "error": "HTTP 403", "kind": "http_403"}})
    fails_before = (await backoff_mod.load_state())[str(sid)]["failures"]

    async def _fail(*a, **kw):
        return [], [{"source": "源X", "error": "magpie 未执行 web_search（网关无 web_search_call）",
                     "kind": "no_tool_call", "count": 0}]

    monkeypatch.setattr(inspiration_routes.collect_mod, "collect_sources", _fail)
    async with _client(admin_token) as c:
        body = (await c.post(f"/api/inspirations/sources/{sid}/test")).json()
        assert body["ok"] is False and body["last_error_kind"] == "no_tool_call"
        assert body["backoff_cleared"] is False

        item = next(x for x in (await c.get("/api/inspirations/sources")).json()["items"]
                    if x["id"] == sid)
        assert item["last_status"] == "error"
        assert "未执行 web_search" in (item["last_error"] or "")
        assert item["last_fetch_at"], "手测失败也要写 last_fetch_at"
        assert item["in_backoff"] is True, "手测失败不能顺手清退避"
        assert item["consecutive_failures"] == fails_before, "手测失败不得累计失败次数"
        # W143：失败类型必须落到来源行（退避 JSON 里是 http_403，这里应是手测的 no_tool_call）
        assert item["last_error_kind"] == "no_tool_call", "接口要优先读来源行的 kind"

    async def _ok(*a, **kw):
        now = datetime.now(UTC)
        return [Signal(sid="s0", title="真实标题", url="https://a.com/1", excerpt="",
                       source_id=sid, source_name="源X", source_type="api",
                       fetched_at=now)], []

    monkeypatch.setattr(inspiration_routes.collect_mod, "collect_sources", _ok)
    async with _client(admin_token) as c:
        body = (await c.post(f"/api/inspirations/sources/{sid}/test")).json()
        assert body["ok"] is True and body["count"] == 1
        assert body["samples"] == ["真实标题"]
        assert body["backoff_cleared"] is True, "真抓到条目才清退避"

        item = next(x for x in (await c.get("/api/inspirations/sources")).json()["items"]
                    if x["id"] == sid)
        assert item["last_status"] == "ok" and item["last_error"] is None
        assert item["in_backoff"] is False and item["consecutive_failures"] == 0
        assert item["last_error_kind"] is None, "成功要清空失败类型"


@pytest.mark.asyncio
async def test_sources_api_prefers_row_kind_and_falls_back_for_legacy(
    _isolate_data_dir, admin_token, db_session,
):
    """W143：kind 优先读来源行；行上为空（存量老数据）时回退退避 JSON。"""
    from backend.app.db.models import InspirationSource
    from backend.app.db.session import get_session_factory
    from backend.app.services.inspiration import backoff as backoff_mod

    async with get_session_factory()() as s:
        fresh = InspirationSource(
            name="新源", source_type="api", url="https://magpie.example/v1/responses",
            enabled=True, weight=1.0, config_json='{"query": "q"}', headers_json="{}",
            last_status="error", last_error="手测失败", last_error_kind="no_tool_call",
        )
        legacy = InspirationSource(
            name="老源", source_type="html", url="https://example.com/rank",
            enabled=True, weight=1.0, config_json='{"item_selector": "li"}',
            headers_json="{}", last_status="error", last_error="历史失败",
            last_error_kind=None,  # 存量行没有该值
        )
        s.add_all([fresh, legacy])
        await s.commit()
        await s.refresh(fresh)
        await s.refresh(legacy)
        fresh_id, legacy_id = fresh.id, legacy.id
    # 老源只有退避 JSON 里的类型
    await backoff_mod.record(
        {legacy_id: {"ok": False, "error": "HTTP 403", "kind": "http_403"}},
    )

    async with _client(admin_token) as c:
        items = {x["id"]: x for x in (await c.get("/api/inspirations/sources")).json()["items"]}
    assert items[fresh_id]["last_error_kind"] == "no_tool_call", "列上有值就优先用列"
    assert items[legacy_id]["last_error_kind"] == "http_403", "列上为空时回退退避 JSON"


@pytest.mark.asyncio
async def test_inspiration_source_kind_column_migration(_isolate_data_dir, db_session):
    """W143 迁移：旧库缺列时自动补列（幂等），存量行为空、已有数据不丢。"""
    from sqlalchemy import select, text

    from backend.app.db.models import InspirationSource
    from backend.app.db.session import get_session_factory, init_db

    async with get_session_factory()() as s:
        s.add(InspirationSource(
            name="存量源", source_type="html", url="https://example.com/rank",
            enabled=True, weight=1.0, config_json='{"item_selector": "li"}',
            headers_json="{}",
        ))
        await s.commit()

    try:
        await db_session.execute(text(
            "ALTER TABLE inspiration_sources DROP COLUMN last_error_kind"
        ))
        await db_session.commit()
    except Exception:  # noqa: BLE001 - 老 sqlite 不支持 DROP COLUMN
        pytest.skip("sqlite 不支持 DROP COLUMN，跳过旧库补列回归")

    await init_db()   # 补列
    await init_db()   # 幂等：再跑一次不报错
    await init_db()

    cols = {r[1] for r in (await db_session.execute(
        text("PRAGMA table_info(inspiration_sources)")
    )).fetchall()}
    assert "last_error_kind" in cols
    async with get_session_factory()() as s:
        row = (await s.execute(select(InspirationSource))).scalars().first()
        assert row is not None and (row.last_error_kind or "") == "", "存量行补列后为空"
        row.last_error_kind = "timeout"
        await s.commit()
    await init_db()
    async with get_session_factory()() as s:
        row = (await s.execute(select(InspirationSource))).scalars().first()
        assert row.last_error_kind == "timeout", "重复迁移不得清掉已有值"


@pytest.mark.asyncio
async def test_manual_failure_without_kind_falls_back_to_other(
    _isolate_data_dir, admin_token, monkeypatch,
):
    """W145：手测失败但异常没有 kind 时，来源行落 'other'，页面不再显示 None/旧类型。"""
    from backend.app.api import inspiration_routes
    from backend.app.db.models import InspirationSource
    from backend.app.db.session import get_session_factory

    async with get_session_factory()() as s:
        src = InspirationSource(
            name="无类型源", source_type="api", url="https://magpie.example/v1/responses",
            enabled=True, weight=1.0, config_json='{"query": "q"}', headers_json="{}",
        )
        s.add(src)
        await s.commit()
        await s.refresh(src)
        sid = src.id

    async def _boom(*a, **kw):
        raise RuntimeError("gateway down")

    monkeypatch.setattr(inspiration_routes.collect_mod, "collect_sources", _boom)
    async with _client(admin_token) as c:
        body = (await c.post(f"/api/inspirations/sources/{sid}/test")).json()
        assert body["ok"] is False
        assert body["last_error_kind"] is None   # 未分类时不虚构具体类型
        item = next(x for x in (await c.get("/api/inspirations/sources")).json()["items"]
                    if x["id"] == sid)
    assert item["last_status"] == "error"
    assert item["last_error_kind"] == "other"     # 行上必须有机器可读类型

    async with get_session_factory()() as s:
        row = await s.get(InspirationSource, sid)
    assert row.last_error_kind == "other"


@pytest.mark.asyncio
async def test_success_row_hides_stale_backoff_kind(
    _isolate_data_dir, admin_token,
):
    """W145：来源行已成功时不得回退显示退避 JSON 里的历史失败类型；
    行上为空且状态为 error 的老数据仍保留回退。"""
    from backend.app.db.models import InspirationSource
    from backend.app.db.session import get_session_factory
    from backend.app.services.inspiration import backoff as backoff_mod

    async with get_session_factory()() as s:
        src = InspirationSource(
            name="成功源", source_type="api", url="https://magpie.example/v1/responses",
            enabled=True, weight=1.0, config_json='{"query": "q"}', headers_json="{}",
            last_status="ok", last_error=None, last_error_kind="",
        )
        s.add(src)
        await s.commit()
        await s.refresh(src)
        sid = src.id
    await backoff_mod.record(
        {sid: {"ok": False, "error": "HTTP 429", "kind": "http_429"}},
    )

    async with _client(admin_token) as c:
        item = next(x for x in (await c.get("/api/inspirations/sources")).json()["items"]
                    if x["id"] == sid)
        assert item["last_error_kind"] is None, "成功态不得显示历史退避类型"

        # 老数据（无 kind 列值）且当前是失败态：仍回退退避 JSON
        async with get_session_factory()() as s:
            row = await s.get(InspirationSource, sid)
            row.last_status = "error"
            row.last_error = "历史失败"
            row.last_error_kind = None
            await s.commit()
        item = next(x for x in (await c.get("/api/inspirations/sources")).json()["items"]
                    if x["id"] == sid)
        assert item["last_error_kind"] == "http_429"
