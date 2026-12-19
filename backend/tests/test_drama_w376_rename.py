"""W376：专名确定性重命名（`app/services/drama/rename_names.py`）。

覆盖：dry-run 不写库 / 全字段替换 / 幂等 / 特名单趟无级联 / content_version
只改当前版本且重算 hash / 历史版本不动 / fact_key 与资产名唯一键冲突即中止 /
其它项目与历史任务日志不动 / 替换后旧名复扫为 0。
"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.services.drama import rename_names as rn  # noqa: E402
from app.services.drama.content_versions import content_hash  # noqa: E402

PID = "p-w376"
OTHER = "p-other"

SCHEMA = """
CREATE TABLE drama_projects (
    id TEXT PRIMARY KEY, title TEXT, logline TEXT, hook TEXT, theme TEXT,
    protagonist_json TEXT, outline_json TEXT, script_source_text TEXT,
    frozen_reason TEXT
);
CREATE TABLE drama_assets (
    id INTEGER PRIMARY KEY, drama_id TEXT, kind TEXT, name TEXT, desc_json TEXT,
    profile_json TEXT, drama_function TEXT
);
CREATE UNIQUE INDEX ux_drama_assets_drama_kind_name
    ON drama_assets (drama_id, kind, name);
CREATE TABLE drama_asset_states (
    id INTEGER PRIMARY KEY, asset_id INTEGER, label TEXT, overrides_json TEXT,
    locked_prompt TEXT
);
CREATE TABLE drama_episodes (
    id TEXT PRIMARY KEY, drama_id TEXT, idx INTEGER, title TEXT, synopsis TEXT,
    prev_summary TEXT, logline TEXT, script_json TEXT, scenes_json TEXT,
    outline_json TEXT, continuity_state_json TEXT, risk_warn_json TEXT
);
CREATE TABLE drama_shots (
    id INTEGER PRIMARY KEY, drama_id TEXT, episode_id TEXT, scene_desc TEXT,
    lines_json TEXT, characterAction TEXT, sceneTags TEXT,
    lightingAndAtmosphere TEXT, audioEffects TEXT, shot_language_json TEXT,
    staging TEXT, eyeline TEXT, image_prompt TEXT, video_prompt TEXT,
    image_prompt_override TEXT, video_prompt_override TEXT,
    preflight_warn_json TEXT, speaker_warn_json TEXT, image_qa_json TEXT,
    ref_manifest_json TEXT, asset_state_map_json TEXT
);
CREATE TABLE drama_volumes (
    id TEXT PRIMARY KEY, drama_id TEXT, title TEXT, summary TEXT
);
CREATE TABLE drama_facts (
    id INTEGER PRIMARY KEY, drama_id TEXT, fact_key TEXT, fact_value TEXT
);
CREATE UNIQUE INDEX ux_drama_facts_drama_key ON drama_facts (drama_id, fact_key);
CREATE TABLE drama_content_version (
    id INTEGER PRIMARY KEY, drama_id TEXT, target_type TEXT, target_id TEXT,
    version INTEGER, content_json TEXT, content_hash TEXT, source TEXT,
    created_at TEXT
);
CREATE UNIQUE INDEX ux_drama_content_version
    ON drama_content_version (drama_id, target_type, target_id, version);
CREATE TABLE drama_generation_task (
    id TEXT PRIMARY KEY, drama_id TEXT, progress_json TEXT, error TEXT
);
"""


def _j(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _cv(conn, target_type: str, target_id: str, version: int, content: dict,
        source: str = "ai") -> None:
    conn.execute(
        "INSERT INTO drama_content_version (drama_id, target_type, target_id, version,"
        " content_json, content_hash, source, created_at) VALUES (?,?,?,?,?,?,?,?)",
        (PID, target_type, target_id, version, _j(content), content_hash(content),
         source, "2026-12-19"),
    )


def make_db(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    conn.execute(
        "INSERT INTO drama_projects (id,title,logline,hook,theme,protagonist_json,"
        "outline_json,script_source_text,frozen_reason) VALUES (?,?,?,?,?,?,?,?,?)",
        (PID, "读心后我成了全城白月光", "能听见谎言的便利店夜班店员林晚",
         "林晚把黑卡折成两半", "被谎言包围的女孩",
         _j({"identity": "24岁，便利店店员林晚"}),
         _j({"synopsis": "24岁的林晚在城郊便利店上夜班", "protagonist": "林晚"}),
         "林晚的原始梗概", None),
    )
    # 另一个项目：任何字段都不能被本项目的重命名碰到
    conn.execute(
        "INSERT INTO drama_projects (id,title,logline,outline_json) VALUES (?,?,?,?)",
        (OTHER, "别的项目", "别的项目也有林晚", _j({"synopsis": "林晚在不同项目"})),
    )
    rows = [
        # id, drama_id, kind, name, desc, profile, fn
        (1, PID, "character", "林晚",
         _j({"desc": "24岁便利店夜班店员，林晚"}), _j({"profile": "沈砚舟称她'林晚'或'晚晚'"}), "视角核心"),
        (2, PID, "character", "苏小满", _j({"desc": "林晚的闺蜜苏小满"}),
         _j({"profile": "叫林晚'晚晚'，苏小满爱说'小满'"}), "情感出口"),
        (3, PID, "character", "周叙", _j({"desc": "特助周叙"}),
         _j({"profile": "周叙称林晚'林小姐'"}), "信息中转"),
        (4, PID, "character", "苏曼", _j({"desc": "白班店长苏曼"}),
         _j({"profile": "苏曼姐"}), "生活线"),
        (5, PID, "scene", "林晚的便利店（夜班）",
         _j({"desc": "林晚的主场景"}), _j({}), "主场景"),
        (6, PID, "scene", "林晚的小出租屋", _j({"desc": "林晚住处"}), _j({}), "私人空间"),
        (7, OTHER, "character", "林晚", _j({"desc": "别的项目的林晚"}), _j({}), "别人的"),
    ]
    conn.executemany(
        "INSERT INTO drama_assets (id,drama_id,kind,name,desc_json,profile_json,"
        "drama_function) VALUES (?,?,?,?,?,?,?)", rows)
    conn.execute(
        "INSERT INTO drama_asset_states (id,asset_id,label,overrides_json,locked_prompt)"
        " VALUES (?,?,?,?,?)",
        (1, 1, "林晚默认状态", _j({"note": "林晚的旧红绳"}), "林晚的锁定描述"),
    )
    conn.execute(
        "INSERT INTO drama_episodes (id,drama_id,idx,title,synopsis,prev_summary,logline,"
        "script_json,scenes_json,outline_json,continuity_state_json,risk_warn_json)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        ("ep1", PID, 1, "林晚折卡", "林晚听见周叙心声", "上集苏曼提醒林晚",
         "林晚与苏小满、苏曼", _j({"beats": ["林晚夜班，苏小满来访"], "hook": "晚晚"}),
         _j({"scenes": [{"scene_no": "1-1", "characters": [1, 2], "content": "林晚看着苏小满"}]}),
         _j({"characters": ["林晚", "周叙", "苏曼"]}),
         _j({"name": "林晚", "state": "苏小满离开"}), _j([{"msg": "林晚异常"}])),
    )
    conn.execute(
        "INSERT INTO drama_shots (id,drama_id,episode_id,scene_desc,lines_json,"
        "characterAction,sceneTags,lightingAndAtmosphere,audioEffects,shot_language_json,"
        "staging,eyeline,image_prompt,video_prompt,image_prompt_override,"
        "video_prompt_override,preflight_warn_json,speaker_warn_json,image_qa_json,"
        "ref_manifest_json,asset_state_map_json) VALUES "
        "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (1, PID, "ep1", "近景：林晚看向周叙", _j([{"speaker_asset_id": 1, "text": "晚晚，别查了"}]),
         "林晚转身，苏曼跟上", _j(["便利店"]), "冷光打在林晚侧脸", "风铃",
         _j({"shotSize": "近景", "characters": [{"characterName": "林晚"},
                                                {"characterName": "苏曼"}]}),
         _j({"blocking": "林晚在收银台内侧"}), _j({"eyeline": "林晚→周叙"}),
         "林晚站在收银台后", "林晚把卡折成两半", "override 林晚", "override 周叙",
         _j([{"msg": "林晚台词偏长"}]), _j([{"msg": "苏小满不在场"}]),
         _j({"score": 1}), _j([{"ref": "林晚"}]),
         _j({"1": {"state": "林晚默认状态"}})),
    )
    conn.execute(
        "INSERT INTO drama_volumes (id,drama_id,title,summary) VALUES (?,?,?,?)",
        ("vol1", PID, "第1卷 林晚折卡", "林晚靠读心守住便利店"),
    )
    conn.executemany(
        "INSERT INTO drama_facts (id,drama_id,fact_key,fact_value) VALUES (?,?,?,?)",
        [
            (1, PID, "character:林晚:身份", "城郊便利店夜班店员林晚"),
            (2, PID, "relation:林晚与周叙:关系", "林晚与周叙互相试探"),
            (3, PID, "character:苏曼:状态", "苏曼在便利店"),
            (4, PID, "character:苏小满:身份", "林晚的闺蜜，自由摄影师"),
            (5, OTHER, "character:林晚:身份", "别的项目"),
        ],
    )
    conn.execute(
        "INSERT INTO drama_generation_task (id,drama_id,progress_json,error) VALUES (?,?,?,?)",
        ("t1", PID, _j({"note": "林晚进度"}), "林晚失败原因"),
    )
    # content_version：两个历史版本 + 当前版本
    _cv(conn, "episode_script", "ep1", 1,
        {"script": {"beats": ["林晚夜班"]},
         "scenes": [{"content": "林晚与苏小满"}]})
    _cv(conn, "episode_script", "ep1", 2,
        {"script": {"beats": ["林晚夜班", "苏小满来访"]},
         "scenes": [{"content": "林晚看着苏小满"}]})
    _cv(conn, "episode_outline", "ep1", 1,
        {"title": "林晚折卡", "logline": "林晚遇见周叙",
         "outline": {"characters": ["林晚", "苏曼"]}})
    _cv(conn, "asset_profile", "1", 1,
        {"name": "林晚", "profile": {"profile": "晚晚"}})
    conn.commit()
    return conn


@pytest.fixture()
def db(tmp_path: Path):
    conn = make_db(tmp_path / "w376.db")
    yield conn, tmp_path / "w376.db"
    conn.close()


def _snapshot(conn: sqlite3.Connection) -> dict:
    tables = ["drama_projects", "drama_assets", "drama_asset_states", "drama_episodes",
              "drama_shots", "drama_volumes", "drama_facts", "drama_content_version",
              "drama_generation_task"]
    out = {}
    for t in tables:
        out[t] = [dict(r) for r in conn.execute(f"SELECT * FROM {t} ORDER BY rowid")]
    return out


def test_preset_names_are_expected_and_length_neutral():
    got = {s.old: (s.new, dict(s.aliases)) for s in rn.W376_SPECS}
    assert got == {
        "林晚": ("林葭", {"晚晚": "葭葭"}),
        "苏小满": ("苏小禾", {"小满": "小禾"}),
        "周叙": ("周宥", {}),
        "苏曼": ("苏沅", {}),
    }
    repl, _ = rn.build_replacement_map(rn.W376_SPECS)
    assert all(len(k) == len(v) for k, v in repl.items())


def test_dry_run_writes_nothing_and_counts_by_table_and_field(db):
    conn, _ = db
    before = _snapshot(conn)
    plan = rn.plan_rename(conn, PID, rn.W376_SPECS)
    assert _snapshot(conn) == before  # 只读
    assert plan["total_replacements"] > 0
    assert plan["total_replacements"] == sum(plan["by_literal"].values())
    assert plan["by_name"]["林晚"] == (plan["by_literal"]["林晚"]
                                       + plan["by_literal"]["晚晚"])
    assert plan["tables"]["drama_projects"]["hits"] == 6  # logline/hook/protagonist/outline/源文
    assert plan["tables"]["drama_assets"]["fields"]["name"]["by_literal"] == {
        "林晚": 3, "苏小满": 1, "周叙": 1, "苏曼": 1}
    assert plan["tables"]["drama_facts"]["fields"]["fact_key"]["hits"] == 5
    assert plan["collisions"] == {}


def test_apply_replaces_all_scoped_fields_and_is_idempotent(db):
    conn, _ = db
    result = rn.apply_rename(conn, PID, rn.W376_SPECS)
    assert result["verify"]["clean"]
    p = conn.execute("SELECT * FROM drama_projects WHERE id=?", (PID,)).fetchone()
    assert "林晚" not in p["outline_json"] and "林葭" in p["outline_json"]
    names = {r["name"] for r in conn.execute(
        "SELECT name FROM drama_assets WHERE drama_id=?", (PID,))}
    assert names == {"林葭", "林葭的便利店（夜班）", "林葭的小出租屋",
                     "苏小禾", "周宥", "苏沅"}
    ep = conn.execute("SELECT * FROM drama_episodes WHERE id='ep1'").fetchone()
    for field in ("title", "synopsis", "prev_summary", "logline", "script_json",
                  "scenes_json", "outline_json", "continuity_state_json",
                  "risk_warn_json"):
        assert "林晚" not in ep[field] and "苏曼" not in ep[field], field
    assert "苏小禾" in ep["scenes_json"] and "周宥" in ep["outline_json"]
    assert "苏沅" in ep["outline_json"]
    shot = conn.execute("SELECT * FROM drama_shots WHERE id=1").fetchone()
    assert "晚晚" not in shot["lines_json"] and "葭葭" in shot["lines_json"]
    assert "周叙" not in shot["scene_desc"] and "周宥" in shot["scene_desc"]
    assert "苏曼" not in shot["characterAction"] and "苏沅" in shot["characterAction"]
    assert conn.execute("SELECT fact_key FROM drama_facts WHERE id=1").fetchone()[0] \
        == "character:林葭:身份"
    vol = conn.execute("SELECT * FROM drama_volumes WHERE id='vol1'").fetchone()
    assert vol["title"] == "第1卷 林葭折卡"
    # 幂等：plan 0 变更；apply 再跑 0 行
    again = rn.plan_rename(conn, PID, rn.W376_SPECS)
    assert again["total_replacements"] == 0
    result2 = rn.apply_rename(conn, PID, rn.W376_SPECS)
    assert sum(result2["rows_touched"].values()) == 0


def test_alias_single_pass_no_cascade(db):
    conn, _ = db
    conn.execute("UPDATE drama_episodes SET synopsis=? WHERE id='ep1'",
                 ("苏小满满口夸赞，小满又拉住林晚；林晚和晚晚",))
    conn.commit()
    rn.apply_rename(conn, PID, rn.W376_SPECS)
    text = conn.execute("SELECT synopsis FROM drama_episodes WHERE id='ep1'").fetchone()[0]
    assert text == "苏小禾满口夸赞，小禾又拉住林葭；林葭和葭葭"


def test_content_version_only_latest_is_renamed_and_hash_recomputed(db):
    conn, _ = db
    before = {r["id"]: dict(r) for r in conn.execute(
        "SELECT * FROM drama_content_version ORDER BY id")}
    rn.apply_rename(conn, PID, rn.W376_SPECS)
    after = {r["id"]: dict(r) for r in conn.execute(
        "SELECT * FROM drama_content_version ORDER BY id")}
    for rid, row in before.items():
        new = after[rid]
        if row["version"] == 2 or row["target_type"] in (
                "episode_outline", "asset_profile"):
            # 当前版本：内容已改，hash 必须与内容一致
            content = json.loads(new["content_json"])
            assert new["content_hash"] == content_hash(content)
            assert new["content_json"] != row["content_json"]
            assert "林晚" not in new["content_json"]
        else:
            # 历史版本：一字不动
            assert new == row
    plan = rn.plan_rename(conn, PID, rn.W376_SPECS)
    assert plan["content_versions"]["history_rows_untouched"] == 1
    assert plan["content_versions"]["history_rows_with_old"] == 1


def test_fact_key_collision_aborts_without_writing(db):
    conn, _ = db
    conn.execute("INSERT INTO drama_facts (id,drama_id,fact_key,fact_value) "
                 "VALUES (99,?, 'character:林葭:身份', '已存在的键')", (PID,))
    conn.commit()
    before = _snapshot(conn)
    with pytest.raises(rn.RenameError):
        rn.apply_rename(conn, PID, rn.W376_SPECS)
    assert _snapshot(conn) == before


def test_asset_name_collision_aborts_without_writing(db):
    conn, _ = db
    conn.execute("INSERT INTO drama_assets (id,drama_id,kind,name,desc_json,"
                 "profile_json,drama_function) VALUES (99,?, 'character', '林葭', '{}', '{}', '')",
                 (PID,))
    conn.commit()
    before = _snapshot(conn)
    with pytest.raises(rn.RenameError):
        rn.apply_rename(conn, PID, rn.W376_SPECS)
    assert _snapshot(conn) == before


def test_other_project_and_task_logs_untouched(db):
    conn, _ = db
    rn.apply_rename(conn, PID, rn.W376_SPECS)
    other = conn.execute("SELECT * FROM drama_projects WHERE id=?", (OTHER,)).fetchone()
    assert other["outline_json"] == _j({"synopsis": "林晚在不同项目"})
    assert conn.execute("SELECT name FROM drama_assets WHERE id=7").fetchone()[0] == "林晚"
    assert conn.execute("SELECT fact_value FROM drama_facts WHERE id=5").fetchone()[0] \
        == "别的项目"
    task = conn.execute("SELECT * FROM drama_generation_task WHERE id='t1'").fetchone()
    assert "林晚" in task["progress_json"] and "林晚" in task["error"]  # 历史日志不动
    # 本项目 error 字段不在白名单，也不动
    assert conn.execute("SELECT fact_key FROM drama_facts WHERE id=5").fetchone()[0] \
        == "character:林晚:身份"


def test_json_fields_remain_valid_after_apply(db):
    conn, _ = db
    rn.apply_rename(conn, PID, rn.W376_SPECS)
    checks = {
        "drama_projects": ("id", PID, ["protagonist_json", "outline_json"]),
        "drama_assets": ("drama_id", PID, ["desc_json", "profile_json"]),
        "drama_asset_states": (None, None, ["overrides_json"]),
        "drama_episodes": ("drama_id", PID, ["script_json", "scenes_json",
                                            "outline_json", "continuity_state_json",
                                            "risk_warn_json"]),
        "drama_shots": ("drama_id", PID, ["lines_json", "shot_language_json",
                                          "staging", "eyeline",
                                          "preflight_warn_json",
                                          "speaker_warn_json"]),
    }
    for table, (col, val, fields) in checks.items():
        q = f"SELECT * FROM {table}" + (f" WHERE {col}=?" if col else "")
        for row in conn.execute(q, ((val,) if col else ())):
            for field in fields:
                if row[field]:
                    json.loads(row[field])


def test_build_replacement_map_rejects_cascade_and_conflicts():
    with pytest.raises(rn.RenameError):
        rn.build_replacement_map([rn.NameRename("林晚", "林晚晴")])  # 新名含旧名
    # 两个字面量映射到同一新名是允许的（不同旧称→同一新名）
    rn.build_replacement_map([
        rn.NameRename("林晚", "林葭"),
        rn.NameRename("晚晚", "林葭"),
    ])
    # 同一字面量不同新名 → 冲突
    with pytest.raises(rn.RenameError):
        rn.build_replacement_map([
            rn.NameRename("林晚", "林葭", {"晚晚": "葭葭"}),
            rn.NameRename("晚晚", "微微"),
        ])


def test_cli_dry_run_and_json_out(db, tmp_path: Path):
    conn, path = db
    conn.close()
    out = tmp_path / "plan.json"
    code = rn.main(["--db", str(path), "--project-id", PID, "--preset", "w376",
                    "--json-out", str(out)])
    assert code == 0
    data = json.loads(out.read_text())
    assert data["dry_run"] is True and data["total_replacements"] > 0
    # 仍只读
    conn2 = sqlite3.connect(path)
    assert conn2.execute("SELECT name FROM drama_assets WHERE id=1").fetchone()[0] == "林晚"
    conn2.close()
