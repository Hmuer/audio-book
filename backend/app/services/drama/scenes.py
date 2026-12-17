"""W304：`drama_episodes.scenes_json` 读写兼容层 + 生成时分镜数快照（零迁移）。

为什么要快照：分镜的「声明镜数」以前只在拼 prompt 时算过（`script.py::_shot_count`），
从不落库；对账只能拿**当前脚本**重算，而三轨改镜数后当前脚本会变 → 集体误判。
现在生成剧本时把**每场声明镜数 + 期望镜数 + 版本**随 `scenes_json` 一起落盘（JSON 内部字段，
不加表列），之后对账只读这份快照，不读当前脚本。

格式（v2，向后兼容旧的一维数组）：
``{"schema_version": "drama-scenes/v2",
   "scenes": [...原样 SceneBlock dict...],
   "snapshot": {"expected_shots": 8, "declared_shots": 8,
                "declared_by_scene": {"1-1": 3, "1-2": 2},
                "scripts_version": "p0-none", "shot_profile_version": "p0-none",
                "taken_at": "..."}}``

- 旧数据：`scenes_json` 是数组 → `load_scenes` 原样返回，`load_snapshot` 返回 `{}`（无快照 =
  不对账，不误报）；前端读 `scenes_json` 的字段仍拿到数组（API 层解包）。
- 版本占位：`scripts_version` / `shot_profile_version` 当前写成固定占位值 `p0-none`
  （还没有真正的脚本/分镜 profile 版本号；有版本管理后再写真实值，字段名不变）。
"""
from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

SCENES_SCHEMA = "drama-scenes/v2"
SCRIPTS_VERSION = "p0-none"
SHOT_PROFILE_VERSION = "p0-none"


def _load(raw: Any) -> Any:
    if isinstance(raw, (list, dict)):
        return raw
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        try:
            return json.loads(text)
        except (TypeError, ValueError):
            return []
    return []


def load_scenes(raw: Any) -> list[dict]:
    """取分场正文数组：兼容 v2 包装对象与旧的一维数组，非法输入返回 []。"""
    data = _load(raw)
    if isinstance(data, dict):
        data = data.get("scenes")
    if not isinstance(data, list):
        return []
    return [x for x in data if isinstance(x, dict)]


def load_snapshot(raw: Any) -> dict:
    """取生成时快照；旧数据/回滚数据没有快照 → `{}`（对账时跳过，不猜）。"""
    data = _load(raw)
    if isinstance(data, dict) and isinstance(data.get("snapshot"), dict):
        return dict(data["snapshot"])
    return {}


def dump_scenes(scenes: list[dict], snapshot: dict | None = None) -> str:
    """落库格式：总是 v2 包装；`snapshot=None` 表示这份数据不做声明镜数对账。"""
    payload = {
        "schema_version": SCENES_SCHEMA,
        "scenes": [dict(x) for x in (scenes or []) if isinstance(x, dict)],
        "snapshot": dict(snapshot) if isinstance(snapshot, dict) else {},
    }
    return json.dumps(payload, ensure_ascii=False)


def build_snapshot(
    *,
    expected_shots: int | None = None,
    declared_by_scene: dict[str, int] | None = None,
    scripts_version: str = SCRIPTS_VERSION,
    shot_profile_version: str = SHOT_PROFILE_VERSION,
    tracks_by_scene: dict[str, dict] | None = None,
) -> dict:
    """生成时快照（`script.py` 在写 scenes_json 时调用）。

    W317：`tracks_by_scene`（`{scene_no: {track, confidence, rule_ids,
    classifier_version}}`）只在该开关打开时传入；**不传/传 None 时不写该键**，
    所以关闭开关的落库结果与 W304 基线逐字节一致（旧数据也不会被改写）。
    """
    declared = {
        str(k): int(v) for k, v in (declared_by_scene or {}).items() if str(k)
    }
    total = sum(declared.values())
    expected = int(expected_shots) if expected_shots is not None else total
    snapshot = {
        "expected_shots": expected,
        "declared_shots": total,
        "declared_by_scene": declared,
        "scripts_version": str(scripts_version or SCRIPTS_VERSION),
        "shot_profile_version": str(shot_profile_version or SHOT_PROFILE_VERSION),
        "taken_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    if tracks_by_scene is not None:
        snapshot["tracks_by_scene"] = {
            str(k): dict(v) for k, v in tracks_by_scene.items()
            if str(k) and isinstance(v, dict)
        }
    return snapshot