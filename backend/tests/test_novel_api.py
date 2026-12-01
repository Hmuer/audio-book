"""AI 小说创作 API 级测试（TestClient，DISABLE_AUTH，无真实 LLM）。"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(monkeypatch):
    from backend.app.core import config as cfgmod
    monkeypatch.setattr(cfgmod.settings, "DISABLE_AUTH", True)
    monkeypatch.setattr(cfgmod.settings, "NOVEL_ENABLED", True)
    from backend.app.main import app
    with TestClient(app) as c:
        yield c


def test_public_health_no_auth():
    from backend.app.main import app
    with TestClient(app) as c:
        r = c.get("/api/novel/health")
        assert r.status_code == 200
        assert "enabled" in r.json()


def test_create_validation(client):
    r = client.post("/api/novel/jobs", json={"theme": "x", "target_chapters": 0})
    assert r.status_code == 422
    r2 = client.post("/api/novel/jobs", json={"theme": "x" * 5000})
    assert r2.status_code == 422


def test_crud_and_cleanup(client):
    r = client.post("/api/novel/jobs", json={"theme": "少年觉醒", "genre": "玄幻",
                                             "target_chapters": 3, "words_per_chapter": 1200})
    assert r.status_code == 200, r.text
    job = r.json()
    jid = job["job_id"]
    assert job["stage"] == "concept" and job["target_chapters"] == 3

    assert client.get("/api/novel/jobs").json()["items"]
    assert client.get(f"/api/novel/jobs/{jid}").status_code == 200
    payload = client.get(f"/api/novel/jobs/{jid}/payload").json()
    assert payload.get("params", {}).get("target_chapters") == 3
    stats = client.get("/api/novel/stats").json()
    assert stats["total"] >= 1
    # 导出空书（无章节）也应 200
    ex = client.get(f"/api/novel/jobs/{jid}/export?format=md")
    assert ex.status_code == 200
    # 删除后不可见
    assert client.delete(f"/api/novel/jobs/{jid}").status_code == 200
    assert client.get(f"/api/novel/jobs/{jid}").status_code == 404


def test_stage_unknown(client):
    r = client.post("/api/novel/jobs", json={"theme": "x", "target_chapters": 1})
    jid = r.json()["job_id"]
    assert client.post(f"/api/novel/jobs/{jid}/stage/not_a_stage").status_code == 400


def test_publish_package_empty(client):
    r = client.post("/api/novel/jobs", json={"theme": "x", "target_chapters": 1})
    jid = r.json()["job_id"]
    rr = client.get(f"/api/novel/jobs/{jid}/publish-package")
    assert rr.status_code == 200
    assert rr.headers["content-type"] == "application/zip"
    assert rr.content[:2] == b"PK"


def test_limits_and_large_inputs(client):
    lim = client.get("/api/novel/limits")
    assert lim.status_code == 200 and lim.json()["max_chapters"] >= 10000
    r = client.post("/api/novel/jobs", json={
        "theme": "超长测试", "genre": "玄幻", "subgenre": "东方玄幻",
        "target_chapters": 5000, "words_per_chapter": 90000,
    })
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["target_chapters"] == 5000


def test_recommend_chapters(client, monkeypatch):
    from backend.app.api import novel_routes as nr
    from backend.app.services.novel import schemas

    class FakeLLM:
        async def chat_structured(self, *args, **kwargs):
            return schemas.ChapterRecommendation(
                recommended_chapters=60, range_min=45, range_max=80,
                reason="主题有复仇与成长双线，适合中长篇", structure="三卷：入宗/崛起/决战",
            )

    monkeypatch.setattr(nr, "get_llm", lambda: FakeLLM())
    r = client.post("/api/novel/recommend-chapters", json={
        "theme": "少年被逐出宗门后觉醒血脉复仇", "genre": "玄幻", "subgenre": "东方玄幻",
        "audience": "male", "words_per_chapter": 2500,
    })
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["recommended_chapters"] == 60 and d["range_min"] == 45 and d["estimated_total_words"] == 150000
    assert "复仇" in d["reason"]
    # 主题为空 → 友好 400
    r2 = client.post("/api/novel/recommend-chapters", json={"theme": "   "})
    assert r2.status_code == 400


def test_optimize_theme(client, monkeypatch):
    from backend.app.api import novel_routes as nr
    from backend.app.services.novel import schemas

    class FakeLLM:
        async def chat_structured(self, *args, **kwargs):
            return schemas.ThemeOptimization(
                optimized_theme="【核心设定】少年被逐出宗门后觉醒血脉。\n【主角与目标】复仇并守护。",
                one_line="被逐少年觉醒血脉，逆天改命",
                key_elements=["血脉", "复仇", "宗门"],
                reason="补全了主角目标与核心冲突",
            )

    monkeypatch.setattr(nr, "get_llm", lambda: FakeLLM())
    r = client.post("/api/novel/optimize-theme", json={
        "theme": "少年被逐出宗门后觉醒血脉复仇", "genre": "玄幻", "subgenre": "东方玄幻",
        "audience": "male", "words_per_chapter": 2500, "target_chapters": 60,
    })
    assert r.status_code == 200, r.text
    d = r.json()
    assert "核心设定" in d["optimized_theme"]
    assert d["one_line"] and d["key_elements"] == ["血脉", "复仇", "宗门"]
    r2 = client.post("/api/novel/optimize-theme", json={"theme": "  "})
    assert r2.status_code == 400
