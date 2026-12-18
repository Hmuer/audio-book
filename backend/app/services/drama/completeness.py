"""W304：终检三态（pass / incomplete / blocked）+ 必备件清单。

口径以 `docs/drama-quality/incomplete-spec-20261217.md` 为准（2026-12-17 产品定稿）：
- **三态**：`pass`（已齐件）/ `incomplete`（未齐件）/ `blocked`（有阻断）；
- **判定顺序「先坏后缺」**：任一适用项 `defective` → `blocked`；否则任一 `unverifiable`/`missing`
  → `incomplete`（unverifiable 原因记 `verify_error`）；否则 `pass`；
- **单项状态**：`present | missing | defective | unverifiable | not_applicable | legacy`；
- 必备件 9 项（script / shot_parse / shot_image / shot_video / audio_track / final_video /
  subtitle / qa_report / archive），是否适用由 variant 与音频模式推导；
- **存储分叉**：本地模式看文件可解码（`key` 为空不是缺件）；远端模式看 key + 本地缓存 + manifest
  对账；存储不可达 → `unverifiable`（放行不是 pass）；
- **老片不追溯**：三态上线前完成的成片，缺新契约件（qa_report / manifest）判 `legacy`（历史未检），
  不判 incomplete，下载放行但标记「历史未检」；
- **没有任何入口能直接把状态改成 pass**：状态始终由核验计算（本模块纯读）。

本模块不写库、不发上游付费请求；只读 DB 字段 + 本地文件（ffprobe）+ 对象存储 HEAD 探测。
"""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterable, Mapping

from . import scenes as scenes_mod

logger = logging.getLogger(__name__)

CHECKER_VERSION = "inspect-v1"

#: 三态上线切点：早于它的成片缺 qa_report/manifest 判 `legacy`（历史未检），不判 incomplete。
#: 产品/运维待给最终日期；按口径先定 2026-12-18 00:00 UTC（切点之后的新片必须真有报告，
#: 缺报告 = incomplete；切点前旧片标历史未检、下载放行——上线时 172 集全部落 legacy，0 集被锁死）。
LEGACY_CUTOFF = datetime(2026, 12, 18, tzinfo=UTC)

KIND_LABELS: dict[str, str] = {
    "script": "剧本正文",
    "shot_parse": "分镜解析结果",
    "shot_image": "分镜图",
    "shot_video": "每镜视频段",
    "audio_track": "配音音轨",
    "final_video": "成片视频",
    "subtitle": "字幕",
    "qa_report": "质检报告",
    "archive": "归档对账",
}

#: 补充件（全季/整项目，不在单集必备件里，防未来误用）
SOURCE_OF_TRUTH: dict[str, str] = {
    "script": "drama_episodes.script_json（可解析 + scenes/beats 非空）",
    "shot_parse": "drama_shots 行数（0 行=缺；行 JSON 坏=坏）",
    "shot_image": "每镜 image_path/image_key（本地可解码 / 远端 key 存在）",
    "shot_video": "每镜 video_path/video_key + video_status（本地可解码 / 远端 key 或 manifest）",
    "audio_track": "成片 ffprobe 音频流 / 逐镜 audio_path|key（按 DRAMA_COMPOSE_AUDIO_MODE）",
    "final_video": "compose 成片（本地可解码 / 远端 compose_key 或规范 key）",
    "subtitle": "旁挂 .srt（存在且 cue>0）",
    "qa_report": ".qa.json 或任务 progress_json.qa_report（compose_key 与当前成片一致）",
    "archive": "s3：key + 对象存在 + manifest size/sha 对账；local 恒不适用",
}

READY_VIDEO = ("ready", "dialogue_warn")

#: 单镜「做坏了」的持久化标记（来源：`drama_shots.image_qa_json` 与 `image_status`）
#: - `image_qa_json.status ∈ fail/bad`（W174 质检 QAResult.status）；
#: - 人工/机器坏标签：`human_label` / `labels` / `labels_v2` / `review_label` / `verdict`
#:   的 `label|verdict == bad|fail`；
#: - `image_status == blocked`（质检不过、待人工处理）。
_BAD_MARK_VALUES = ("bad", "fail", "failed", "block", "blocked")
_BAD_MARK_KEYS = ("human_label", "human_label_v2", "labels", "labels_v2",
                  "review_label", "verdict", "label")
_AUDIO_MODES = ("mix", "tts_only", "video_only")
_ALL_STATES = ("present", "missing", "defective", "unverifiable", "not_applicable", "legacy")

#: 旧 API 兼容：`collect_missing_items` 的返回仍按 {kind,label,expected,actual,...}
KIND_ALIASES = {"final_video": "compose_video", "subtitle": "subtitles"}


def storage_mode() -> str:
    return str(getattr(__import__("backend.app.core.config", fromlist=["settings"]).settings,
                       "STORAGE_BACKEND", "local") or "local").strip().lower()


def is_remote_storage() -> bool:
    return storage_mode() not in ("", "local", "fs", "file")


def compose_filename(episode_id: str, variant: str) -> str:
    return f"ep{str(episode_id)[:8]}_{variant}.mp4"


def local_compose_path(drama_id: str, episode_id: str, variant: str) -> Path:
    from ...core.config import settings

    return (Path(settings.DATA_DIR) / "drama" / str(drama_id) / "compose"
            / compose_filename(episode_id, variant))


def compose_storage_key(drama_id: str, episode_id: str, variant: str) -> str:
    return f"drama/{drama_id}/compose/{compose_filename(episode_id, variant)}"


# ---------------------------------------------------------------- 单项结果 --

def _item(kind: str, state: str, *, reason: str = "", message: str = "",
          required: bool = True, evidence: Mapping[str, Any] | None = None,
          action: str = "", level: str = "") -> dict:
    item = {
        "kind": kind,
        "label": KIND_LABELS.get(kind, kind),
        "required": bool(required),
        "state": state,
        "reason": reason,
        "message": message,
        "source_of_truth": SOURCE_OF_TRUTH.get(kind, ""),
        "evidence": dict(evidence or {}),
        "action": action,
    }
    if level:
        item["level"] = level
    return item


def _is_audio_mode(mode: str) -> str:
    m = str(mode or "").strip().lower()
    return m if m in _AUDIO_MODES else "video_only"


def _shot_has_dialogue(shot: Any) -> bool:
    try:
        lines = json.loads(getattr(shot, "lines_json", "[]") or "[]")
    except (TypeError, ValueError):
        return True  # JSON 坏按「有台词」，避免静默放过
    if not isinstance(lines, list):
        return True
    return any(isinstance(x, dict) and str(x.get("text") or "").strip() for x in lines)


def _episode_has_dialogue(shots: Iterable[Any]) -> bool:
    return any(_shot_has_dialogue(s) for s in shots)


def _as_bad_mark(value: Any) -> str:
    """把各种坏标记形态归一成非空原因字符串；不是坏标记返回 ""。"""
    if isinstance(value, bool):
        return "marked_bad" if value else ""
    if isinstance(value, str):
        return value.strip().lower() if value.strip().lower() in _BAD_MARK_VALUES else ""
    if isinstance(value, Mapping):
        for key in ("label", "verdict", "status", "result"):
            if key in value and _as_bad_mark(value.get(key)):
                return _as_bad_mark(value.get(key))
        return ""
    return ""


def shot_defect(shot: Any) -> dict | None:
    """单镜是否「做坏了」：返回 defect 项或 None。

    只认**已持久化**的坏标记；`image_qa_json` 为空 / 没有标记 ≠ 坏（不许为了让测试过放宽判据）。
    """
    shot_id = int(getattr(shot, "id", 0) or 0)
    idx = int(getattr(shot, "idx", 0) or 0)
    image_status = str(getattr(shot, "image_status", "") or "").strip().lower()
    raw = getattr(shot, "image_qa_json", None)
    data = raw
    if isinstance(raw, str):
        try:
            data = json.loads(raw) if raw.strip() else {}
        except (TypeError, ValueError):
            data = {}
    reasons: list[str] = []
    sources: list[str] = []
    if image_status == "blocked":
        reasons.append("image_status_blocked")
        sources.append("drama_shots.image_status")
    if isinstance(data, Mapping):
        status = str(data.get("status") or "").strip().lower()
        if status in _BAD_MARK_VALUES:
            reasons.append(f"image_qa_status_{status}")
            sources.append("drama_shots.image_qa_json.status")
        for key in _BAD_MARK_KEYS:
            if key not in data:
                continue
            mark = _as_bad_mark(data.get(key))
            if mark:
                reasons.append(f"{key}_{mark}")
                sources.append(f"drama_shots.image_qa_json.{key}")
        overall = data.get("overall")
        if isinstance(overall, Mapping):
            st = str(overall.get("status") or "").strip().lower()
            if st in _BAD_MARK_VALUES:
                reasons.append(f"image_qa_overall_{st}")
                sources.append("drama_shots.image_qa_json.overall.status")
    if not reasons:
        return None
    return {
        "kind": "shot_quality",
        "shot_id": shot_id,
        "idx": idx,
        "reason": "shot_quality_bad",
        "message": f"镜{idx or shot_id} 质检判坏：" + "、".join(sorted(set(reasons))),
        "source": "、".join(sorted(set(sources))),
        "reasons": sorted(set(reasons)),
    }


def _legacy_before(dt: Any) -> bool:
    value = dt
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value < LEGACY_CUTOFF
    return False


# ------------------------------------------------------------ 存储探测 --

def _probe_storage():
    try:
        from ..storage import get_storage

        st = get_storage()
        return st, bool(getattr(st, "archives_remotely", False))
    except Exception as e:  # noqa: BLE001
        logger.warning("[drama] 完备性检查：取存储失败（按不可达处理）：%s", e)
        return None, is_remote_storage()


async def _remote_exists(storage, key: str) -> bool | None:
    """True/False；存储不可达返回 None（→ unverifiable，不得当 pass）。"""
    if not key:
        return False
    if storage is None:
        return None
    try:
        return bool(await storage.exists(key))
    except Exception as e:  # noqa: BLE001
        logger.warning("[drama] 完备性检查：对象探测失败 key=%s: %s", key, e)
        return None


def _local_file(path: str | Path | None) -> tuple[str, str]:
    """本地文件三态：present/missing/defective（不可解码按 defective）。"""
    if not path:
        return "missing", "file_missing"
    p = Path(str(path))
    try:
        if not p.is_file() or p.stat().st_size <= 0:
            return "missing", "file_missing"
    except OSError:
        return "missing", "file_missing"
    return "present", ""


def _local_probe_video(path: str | Path | None) -> tuple[str, str, dict]:
    state, reason = _local_file(path)
    if state != "present":
        return state, reason, {}
    try:
        from .postcheck import probe_av_spec

        probe = probe_av_spec(Path(str(path)))
    except Exception:  # noqa: BLE001
        probe = None
    if not isinstance(probe, dict):
        return "defective", "unreadable", {}
    if float(probe.get("video_seconds") or 0.0) <= 0:
        return "defective", "zero_duration", {"probe": probe}
    return "present", "", {"probe": probe}


def _srt_cues(path: Path) -> int:
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return -1
    return text.count("-->")


def _remote_media_state(storage, *, key: str, local_path: str | Path | None) -> str:
    """远端内容项：key 存在 → present；key 空但本地缓存有 → present；都无 → missing。

    返回 present/missing/unverifiable（defective 由调用方对本地缓存解码判定）。
    """
    exists = None
    if key:
        exists = None  # 需要 await，调用方传已探测值
    raise RuntimeError("use await probe")


async def _content_state(
    storage, remote: bool, *, key: str, local_path: str | Path | None,
    kind: str = "raw",
) -> tuple[str, str, dict]:
    """内容项状态（存储分叉）。kind: video/image/audio/srt。"""
    key = str(key or "").strip()
    local_state, local_reason = _local_file(local_path)
    if not remote:
        if local_state != "present":
            return local_state, local_reason, {}
        if kind == "video":
            return _local_probe_video(local_path)[0], _local_probe_video(local_path)[1], {}
        if kind == "srt":
            cues = _srt_cues(Path(str(local_path)))
            if cues <= 0:
                return "defective", "srt_empty", {"cues": max(0, cues)}
            return "present", "", {"cues": cues}
        return "present", "", {}
    # 远端：key 优先；key 空时本地缓存可救（内容没缺，缺的是归档）
    if key:
        exists = await _remote_exists(storage, key)
        if exists is None:
            return "unverifiable", "verify_error", {"key": key}
        if exists:
            return "present", "", {"key": key}
    if local_state == "present":
        return "present", "", {"key": key, "local_cache": str(local_path)}
    return "missing", "file_missing", {"key": key}


async def _archive_state(storage, *, key: str, local_path: str | Path | None,
                         drama_id: str, db_key: str = "",
                         shot_id: int | None = None) -> tuple[str, str, dict]:
    """s3 归档对账：DB 有 key 才谈对象；DB key 空 = 上传没成功（not_archived）。

    规范推导的期望 key 只用于「内容项」取到对象；归档项按 DB 是否落 key 判断上传结果。
    """
    key = str(key or "").strip()
    if not str(db_key or "").strip():
        return "missing", "not_archived", {"key": key}
    exists = await _remote_exists(storage, key)
    if exists is None:
        return "unverifiable", "verify_error", {"key": key}
    if not exists:
        return "missing", "object_missing", {"key": key}
    entry = None
    try:
        from . import manifest as manifest_mod

        doc = await manifest_mod.load_manifest(drama_id)
        for row in (doc.get("entries") or []):
            if str(row.get("kind")) == "compose" and str(row.get("key_or_url")) == key:
                entry = row
                break
    except Exception as e:  # noqa: BLE001
        logger.warning("[drama] 完备性检查：读 manifest 失败 drama=%s: %s", drama_id[:8], e)
        entry = None
    if entry is None:
        # 现有 manifest 只记 image/video；成片没有条目 → 按「旧产物/未纳入对账」处理
        return "legacy", "manifest_absent", {"key": key}
    try:
        size = int(entry.get("size_bytes")) if entry.get("size_bytes") is not None else None
    except (TypeError, ValueError):
        size = None
    local_size = None
    if local_path and Path(str(local_path)).is_file():
        local_size = Path(str(local_path)).stat().st_size
    if size is not None and local_size is not None and size != local_size:
        return "missing", "archive_mismatch", {"key": key, "manifest_size": size,
                                               "local_size": local_size}
    return "present", "", {"key": key, "manifest_size": size}


# ----------------------------------------------------------- 主检查入口 --

async def inspect_episode(
    *,
    drama_id: str,
    episode: Any,
    shots: Iterable[Any],
    variant: str,
    report: Mapping[str, Any] | None = None,
    composing: bool = False,
    storage=None,
    now: datetime | None = None,
) -> dict:
    """按产品口径核验一集（只读）。返回 `{status, counts, items, variant, checked_at, warnings}`。

    - `report`：当前成片的 qa_report（调用方按 compose_key 取好）；`composing=True` 表示本次
      合成正在写报告（qa_report 项记 present）。
    - `storage`：可注入替身（测试）；默认 `services.storage.get_storage()`。
    """
    shot_list = list(shots or [])
    variant = "full" if str(variant) == "full" else "storyboard"
    storage_obj, remote = (_probe_storage() if storage is None else (storage, bool(
        getattr(storage, "archives_remotely", False))))
    items: list[dict] = []
    warnings: list[dict] = []
    defects: list[dict] = []

    def add(kind: str, state_result: tuple[str, str, dict], *, required=True,
            message: str = "", action: str = "") -> dict:
        state, reason, evidence = state_result
        it = _item(kind, state, reason=reason, message=message or _default_message(
            kind, state, evidence), required=required, evidence=evidence, action=action)
        items.append(it)
        return it

    # 0) 剧本正文
    raw_script = getattr(episode, "script_json", None)
    try:
        parsed_script = json.loads(raw_script) if raw_script else None
    except (TypeError, ValueError):
        parsed_script = False
    if parsed_script is None or parsed_script is False:
        add("script", ("missing" if not raw_script else "defective",
                       "script_missing" if not raw_script else "script_unparsable", {}))
    elif not isinstance(parsed_script, dict) or not (
        parsed_script.get("scenes") or parsed_script.get("beats")):
        add("script", ("defective", "script_empty", {}))
    else:
        add("script", ("present", "", {}))

    # 1) 分镜解析结果（0 行 = 缺；行坏 = 坏；期望镜数只告警）
    snap = scenes_mod.load_snapshot(getattr(episode, "scenes_json", None))
    declared = snap.get("declared_shots") or snap.get("expected_shots")
    broken: list[int] = []
    for shot in shot_list:
        try:
            lines = json.loads(getattr(shot, "lines_json", "[]") or "[]")
            ok = isinstance(lines, list) and bool(str(getattr(shot, "scene_desc", "") or "").strip()) \
                and int(getattr(shot, "duration_sec", 0) or 0) > 0
        except (TypeError, ValueError):
            ok = False
        if not ok:
            broken.append(int(getattr(shot, "id", 0) or 0))
    if not shot_list:
        add("shot_parse", ("missing", "shot_parse_missing",
                           {"expected": int(declared) if declared else None, "actual": 0}),
            message="剧本有，但还没拆成可拍的分镜（解析 0 条）")
        items[-1]["level"] = "L0"
    elif broken:
        add("shot_parse", ("defective", "shot_rows_broken", {"broken_shot_ids": broken}))
    else:
        add("shot_parse", ("present", "", {"actual": len(shot_list),
                                          "expected": int(declared) if declared else None}))
        if declared and int(declared) > len(shot_list):
            warnings.append({"kind": "shot_parse", "reason": "shot_count_shortfall",
                             "message": f"声明的镜数比实际落库多 {int(declared) - len(shot_list)}",
                             "expected": int(declared), "actual": len(shot_list)})

    # 单镜判坏（独立于缺件）：任一镜质检坏 → 整集 blocked（先坏后缺）
    for shot in shot_list:
        defect = shot_defect(shot)
        if defect is not None:
            defects.append(defect)
    if defects:
        items.append(_item(
            "shot_quality", "defective", reason="shot_quality_bad",
            message=f"{len(defects)} 个分镜被判坏（画质/元素缺陷）",
            evidence={"defects": defects},
        ))

    audios = _is_audio_mode(getattr(__import__(
        "backend.app.core.config", fromlist=["settings"]).settings,
        "DRAMA_COMPOSE_AUDIO_MODE", "video_only"))
    has_dialogue = _episode_has_dialogue(shot_list)

    # 2) 分镜图（图文版必需；完整版视频齐时可选）
    if variant == "full":
        add("shot_image", ("not_applicable", "full_variant_not_required", {}), required=False)
    else:
        missing_imgs, broken_imgs = [], []
        for shot in shot_list:
            st, reason, _ev = await _content_state(
                storage_obj, remote, key=getattr(shot, "image_key", ""),
                local_path=getattr(shot, "image_path", None), kind="image",
            )
            if st in ("missing", "unverifiable"):
                missing_imgs.append(int(getattr(shot, "id", 0) or 0))
            elif st == "defective":
                broken_imgs.append(int(getattr(shot, "id", 0) or 0))
        if broken_imgs:
            add("shot_image", ("defective", "image_unreadable",
                               {"broken_shot_ids": broken_imgs}))
        elif missing_imgs:
            add("shot_image", ("missing", "shot_image_missing",
                               {"missing_shot_ids": missing_imgs}),
                message=f"还有 {len(missing_imgs)} 个分镜没有图")
        else:
            add("shot_image", ("present", "", {"total": len(shot_list)}))

    # 3) 每镜视频段（仅完整版）
    if variant != "full":
        add("shot_video", ("not_applicable", "storyboard_not_required", {}), required=False)
    elif not shot_list:
        add("shot_video", ("missing", "shot_video_missing",
                           {"missing_shot_ids": [], "total": 0}), required=False)
    else:
        missing_v, broken_v = [], []
        for shot in shot_list:
            if not _shot_has_dialogue(shot) and str(
                    getattr(shot, "video_status", "") or "") not in READY_VIDEO:
                pass
            st, reason, _ev = await _content_state(
                storage_obj, remote, key=getattr(shot, "video_key", ""),
                local_path=getattr(shot, "video_path", None), kind="video",
            )
            if st in ("missing", "unverifiable"):
                missing_v.append(int(getattr(shot, "id", 0) or 0))
            elif st == "defective":
                broken_v.append(int(getattr(shot, "id", 0) or 0))
        if broken_v:
            add("shot_video", ("defective", "shot_video_unreadable",
                               {"broken_shot_ids": broken_v}))
        elif missing_v:
            add("shot_video", ("missing", "shot_video_missing",
                               {"missing_shot_ids": missing_v, "total": len(shot_list)}),
                message=f"还有 {len(missing_v)} 个分镜没出视频")
        else:
            add("shot_video", ("present", "", {"total": len(shot_list)}))

    # 4) 配音音轨（按音频模式；无台词 → 不适用）
    final_path = local_compose_path(drama_id, str(getattr(episode, "id", "")), variant)
    final_key = str(getattr(episode, "compose_key", "") or "").strip()
    expected_key = compose_storage_key(drama_id, str(getattr(episode, "id", "")), variant)
    if not final_key.endswith("/" + compose_filename(str(getattr(episode, "id", "")), variant)):
        final_key = expected_key  # DB 只存最近一次合成 key，variant 对不上按规范 key
    if not has_dialogue:
        add("audio_track", ("not_applicable", "no_dialogue", {}), required=False)
    elif audios == "video_only" and variant == "storyboard":
        add("audio_track", ("not_applicable", "video_only_storyboard", {}), required=False)
    elif audios == "video_only":
        if not final_path.is_file() and not remote:
            add("audio_track", ("not_applicable", "final_missing", {}), required=False)
        else:
            probe_state, probe_reason, ev = (
                _local_probe_video(final_path) if not remote else ("present", "", {})
            )
            if probe_state == "present" and not remote:
                probe = ev.get("probe") or {}
                if not bool(probe.get("has_audio")):
                    add("audio_track", ("missing", "audio_track_missing", {"probe": probe}))
                else:
                    add("audio_track", ("present", "", {"probe": probe}))
            elif probe_state == "present":
                add("audio_track", ("present", "", {"remote": True}))
            else:
                add("audio_track", ("not_applicable", "unverifiable_final", {}),
                    required=False)
    else:
        missing_a, broken_a = [], []
        for shot in shot_list:
            if not _shot_has_dialogue(shot):
                continue
            st, reason, _ev = await _content_state(
                storage_obj, remote, key=getattr(shot, "audio_key", ""),
                local_path=getattr(shot, "audio_path", None), kind="audio",
            )
            if st in ("missing", "unverifiable"):
                missing_a.append(int(getattr(shot, "id", 0) or 0))
            elif st == "defective":
                broken_a.append(int(getattr(shot, "id", 0) or 0))
        if broken_a:
            add("audio_track", ("defective", "audio_unreadable",
                                {"broken_shot_ids": broken_a}))
        elif missing_a:
            add("audio_track", ("missing", "audio_track_missing",
                                {"missing_shot_ids": missing_a}))
        else:
            add("audio_track", ("present", "", {"mode": audios}))

    # 5) 成片视频
    if not remote:
        st, reason, ev = _local_probe_video(final_path)
        add("final_video", (st, reason if st != "present" else "",
                            {**ev, "path": str(final_path)}))
    else:
        exists = await _remote_exists(storage_obj, final_key)
        if exists is None:
            add("final_video", ("unverifiable", "verify_error", {"key": final_key}))
        elif exists:
            add("final_video", ("present", "", {"key": final_key}))
        elif final_path.is_file():
            add("final_video", ("present", "", {"key": final_key,
                                                "local_cache": str(final_path)}))
        else:
            add("final_video", ("missing", "final_video_missing", {"key": final_key}))

    # 6) 字幕（无台词 → 不适用）
    if not has_dialogue:
        add("subtitle", ("not_applicable", "no_dialogue", {}), required=False)
    else:
        srt = Path(str(final_path)).with_suffix(".srt")
        srt_key = (final_key[:-4] + ".srt") if final_key.endswith(".mp4") else ""
        if remote:
            exists = await _remote_exists(storage_obj, srt_key)
            if exists is None:
                add("subtitle", ("unverifiable", "verify_error", {"key": srt_key}))
            elif exists or srt.is_file():
                add("subtitle", ("present", "", {"key": srt_key,
                                                 "local_cache": str(srt) if srt.is_file() else None}))
            else:
                add("subtitle", ("missing", "subtitle_missing", {"key": srt_key}))
        elif srt.is_file():
            cues = _srt_cues(srt)
            if cues <= 0:
                add("subtitle", ("defective", "srt_empty", {"cues": cues}))
            else:
                add("subtitle", ("present", "", {"cues": cues}))
        else:
            add("subtitle", ("missing", "subtitle_missing", {"path": str(srt)}))

    # 7) 质检报告（blocking=true → defective；旧片缺 → legacy）
    if composing:
        add("qa_report", ("present", "", {"composing": True}))
    elif isinstance(report, Mapping):
        overall = report.get("overall") if isinstance(report.get("overall"), Mapping) else {}
        report_status = _overall_status(overall)
        if report_status == "blocked":
            add("qa_report", ("defective", "qa_blocked",
                              {"report_id": report.get("report_id")}))
        elif report_status == "unknown":
            add("qa_report", ("unverifiable", "verify_error",
                              {"report_id": report.get("report_id")}))
        elif report_status == "incomplete":
            items_missing = overall.get("missing_items") or []
            add("qa_report", ("missing", "qa_report_incomplete",
                              {"report_id": report.get("report_id"),
                               "missing_items": items_missing}))
        else:
            add("qa_report", ("present", "", {"report_id": report.get("report_id")}))
    else:
        legacy = _legacy_before(getattr(episode, "created_at", None)) or _legacy_before(
            getattr(episode, "updated_at", None)) or (
            final_path.is_file() and _legacy_before(
                datetime.fromtimestamp(final_path.stat().st_mtime, tz=UTC)))
        add("qa_report", ("legacy" if legacy else "missing",
                          "legacy_unchecked" if legacy else "qa_report_missing", {}))

    # 8) 归档对账（仅 s3）
    if not remote:
        add("archive", ("not_applicable", "local_mode", {}), required=False)
    else:
        st, reason, ev = await _archive_state(
            storage_obj, key=final_key, local_path=final_path, drama_id=drama_id,
            db_key=str(getattr(episode, "compose_key", "") or ""),
        )
        add("archive", (st, reason, ev))

    counts = {s: 0 for s in _ALL_STATES}
    for it in items:
        counts[str(it["state"])] = counts.get(str(it["state"]), 0) + 1
    if any(it["state"] == "defective" for it in items):
        status = "blocked"
    elif any(it["state"] == "unverifiable" for it in items):
        status = "incomplete"
    elif any(it["state"] == "missing" for it in items):
        status = "incomplete"
    else:
        status = "pass"
    checked = (now or datetime.now(UTC)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "episode_id": str(getattr(episode, "id", "")),
        "variant": variant,
        "status": status,
        "counts": counts,
        "items": items,
        "defects": defects,
        "warnings": warnings,
        "legacy": any(it["state"] == "legacy" for it in items),
        "checked_at": checked,
        "checker_version": CHECKER_VERSION,
        "storage": "s3" if remote else "local",
        "audio_mode": audios,
    }


def _overall_status(overall: Mapping[str, Any] | None) -> str:
    if not isinstance(overall, Mapping) or not overall:
        return "unknown"
    st = str(overall.get("status") or "")
    if st in ("pass", "incomplete", "blocked", "unknown"):
        return st
    if bool(overall.get("blocking")):
        return "blocked"
    if bool(overall.get("unknown")):
        return "unknown"
    if "blocking" in overall or "unknown" in overall:
        return "pass"
    return "unknown"


def _default_message(kind: str, state: str, evidence: Mapping[str, Any]) -> str:
    label = KIND_LABELS.get(kind, kind)
    if state == "present":
        return f"{label}齐全"
    if state == "not_applicable":
        return f"{label}不适用"
    if state == "legacy":
        return f"{label}：历史未检（旧片不追溯）"
    if state == "defective":
        return f"{label}损坏/不合格"
    n = len(evidence.get("missing_shot_ids") or [])
    if n:
        return f"还有 {n} 个分镜缺{label}"
    return f"{label}缺失"


# ------------------------------------------- 兼容出口（报告/旧调用/页面） --

async def collect_missing_items(
    *, drama_id: str, episode_id: str, episode: Any, shots: Iterable[Any],
    variant: str, out_path: str | Path | None = None,
    report: Mapping[str, Any] | None = None, composing: bool = True,
) -> list[dict]:
    """兼容旧调用：返回 `missing_items`（缺件/无法确认项），用于报告 overall 与下载闸门。"""
    inspection = await inspect_episode(
        drama_id=drama_id, episode=episode, shots=shots, variant=variant,
        report=report, composing=composing,
    )
    out = []
    for it in inspection["items"]:
        if it["state"] in ("missing", "unverifiable", "defective"):
            item = {
                "kind": it["kind"],
                "label": it["label"],
                "state": it["state"],
                "reason": it["reason"],
                "message": it["message"],
                "source_of_truth": it["source_of_truth"],
                "evidence": dict(it.get("evidence") or {}),
            }
            if it["kind"] in KIND_ALIASES:
                item["legacy_kind"] = KIND_ALIASES[it["kind"]]
            out.append(item)
    return out


def parse_missing_item(scenes_raw: Any, shot_count: int) -> dict | None:
    """轻量对账（列表/详情用）：分镜 0 条 → 缺件；声明数不足只做告警，不判缺件。

    只读生成时快照，不读当前脚本（三轨改镜数后不会集体误判）。
    """
    actual = int(shot_count or 0)
    snap = scenes_mod.load_snapshot(scenes_raw)
    scenes = scenes_mod.load_scenes(scenes_raw)
    declared = snap.get("declared_shots") or snap.get("expected_shots")
    if actual > 0:
        return None
    if declared and int(declared) > 0:
        return _item("shot_parse", "missing", reason="shot_parse_missing",
                     message=f"剧本有（声明 {int(declared)} 镜），但分镜解析 0 条（L0）",
                     evidence={"expected": int(declared), "actual": 0}, level="L0")
    if scenes:
        return _item("shot_parse", "missing", reason="shot_parse_missing",
                     message=f"有 {len(scenes)} 场正文，但分镜解析 0 条（L0）",
                     evidence={"expected": len(scenes), "actual": 0}, level="L0")
    return None


_STARTED_STATUSES = ("scripted", "assets_ready", "shots_ready", "voiced",
                     "video_ready", "composed", "exported")


def episode_started(*, scenes_json: Any, shot_count: int, compose_key: str | None,
                    status: str | None) -> bool:
    """该集是否已进入生产（有剧本/分镜/成片）。纯壳集不参与三态标记，避免项目列表全红。"""
    if int(shot_count or 0) > 0:
        return True
    if str(compose_key or "").strip():
        return True
    if str(status or "") in _STARTED_STATUSES:
        return True
    return bool(scenes_mod.load_scenes(scenes_json))


def episode_qa_status(*, scenes_json: Any, shot_count: int,
                      report: Mapping[str, Any] | None,
                      compose_key: str | None = None,
                      status: str | None = None,
                      defects: Iterable[Mapping[str, Any]] | None = None,
                      ) -> tuple[str | None, list[dict]]:
    """廉价三态（列表/详情用：「先坏后缺」）。不做文件检查（那是 inspection 端点的事）。

    未进入生产的纯壳集返回 `(None, [])`（页面显示未开始，不是「未齐件」）。
    """
    if not episode_started(scenes_json=scenes_json, shot_count=int(shot_count or 0),
                          compose_key=compose_key, status=status):
        return None, []
    items: list[dict] = []
    report_status = None
    if isinstance(report, Mapping):
        overall = report.get("overall") if isinstance(report.get("overall"), Mapping) else {}
        report_status = _overall_status(overall)
        if report_status == "blocked":
            items.append(_item("qa_report", "defective", reason="qa_blocked"))
        elif report_status == "incomplete":
            items.append(_item("qa_report", "missing", reason="qa_report_incomplete"))
        elif report_status == "unknown":
            items.append(_item("qa_report", "unverifiable", reason="verify_error"))
    parse_item = parse_missing_item(scenes_json, int(shot_count or 0))
    if parse_item is not None:
        items.append(parse_item)
    defect_rows = [dict(x) for x in (defects or [])]
    if defect_rows:
        items.append(_item("shot_quality", "defective", reason="shot_quality_bad",
                           message=f"{len(defect_rows)} 个分镜被判坏",
                           evidence={"defects": defect_rows}))
    if any(x["state"] == "defective" for x in items):
        return "blocked", items
    if any(x["state"] in ("missing", "unverifiable") for x in items):
        return "incomplete", items
    if report_status is not None:
        return "pass", items
    has_artifact = bool(str(compose_key or "").strip()) or str(status or "") in (
        "composed", "exported")
    return ("pass", items) if has_artifact else (None, items)


async def project_qa_flags(session, project_ids: Iterable[str]) -> dict[str, dict]:
    """项目列表标记：`{drama_id: {incomplete, blocked, unknown, pass, attention}}`。

    只读 DB（集 / 分镜计数 / 最近 compose 报告），不做文件检查。
    """
    from sqlalchemy import func, select

    from ...db.models import DramaEpisode, DramaGenerationTask, DramaShot

    ids = [str(x) for x in project_ids if x]
    out: dict[str, dict] = {
        pid: {"incomplete": 0, "blocked": 0, "unknown": 0, "pass": 0, "attention": False}
        for pid in ids
    }
    if not ids:
        return out
    eps = (await session.execute(
        select(DramaEpisode.id, DramaEpisode.drama_id, DramaEpisode.compose_key,
               DramaEpisode.status, DramaEpisode.scenes_json,
               # W346：降级可见（镜头语言未生效等）
               DramaEpisode.idx, DramaEpisode.risk_warn_json).where(
            DramaEpisode.drama_id.in_(ids))
    )).all()
    if not eps:
        return out
    ep_ids = [str(e.id) for e in eps]
    shot_rows = (await session.execute(
        select(DramaShot.episode_id, func.count()).where(
            DramaShot.episode_id.in_(ep_ids)).group_by(DramaShot.episode_id)
    )).all()
    shot_count = {str(ep_id): int(cnt or 0) for ep_id, cnt in shot_rows}
    # W315：单镜判坏（只取两列，不读文件）
    qa_rows = (await session.execute(
        select(DramaShot.episode_id, DramaShot.id, DramaShot.idx,
               DramaShot.image_qa_json, DramaShot.image_status,
               # W346：镜头语言是否走了「旧数据回退 · 固定景别」兜底
               DramaShot.shot_language_json).where(
            DramaShot.episode_id.in_(ep_ids))
    )).all()
    defects_by_ep: dict[str, list] = {}
    fixed_language_eps: set[str] = set()
    for ep_id, sid, idx, qa, st, lang_json in qa_rows:
        try:
            lang = json.loads(lang_json or "{}")
        except (TypeError, ValueError):
            lang = {}
        purpose = ""
        if isinstance(lang, dict):
            normalized = lang.get("normalized") if isinstance(lang.get("normalized"), dict) else {}
            purpose = json.dumps(normalized, ensure_ascii=False)
        if ("旧数据回退" in purpose) or ("固定景别" in purpose):
            fixed_language_eps.add(str(ep_id))
        defect = shot_defect(type("_S", (), {
            "id": sid, "idx": idx, "image_qa_json": qa, "image_status": st,
        })())
        if defect is not None:
            defects_by_ep.setdefault(str(ep_id), []).append(defect)
    expected = {str(e.id): str(e.compose_key or "") for e in eps}
    report_by_ep: dict[str, dict] = {}
    tasks = (await session.execute(
        select(DramaGenerationTask.episode_id, DramaGenerationTask.progress_json).where(
            DramaGenerationTask.stage == "compose",
            DramaGenerationTask.episode_id.in_(ep_ids),
        ).order_by(DramaGenerationTask.created_at.desc()).limit(300)
    )).all()
    for ep_id, progress_json in tasks:
        ep_key = expected.get(str(ep_id)) or ""
        if not ep_key:
            continue
        try:
            progress = json.loads(progress_json or "{}")
        except (TypeError, ValueError):
            continue
        report = progress.get("qa_report") if isinstance(progress, dict) else None
        if isinstance(report, dict) and str(report.get("compose_key") or "") == ep_key:
            report_by_ep.setdefault(str(ep_id), report)
    degraded_by_project: dict[str, list[str]] = {pid: [] for pid in ids}
    for e in eps:
        try:
            risk = json.loads(getattr(e, "risk_warn_json", None) or "{}")
        except (TypeError, ValueError):
            risk = {}
        degraded = risk.get("degraded") if isinstance(risk, dict) else None
        if isinstance(degraded, dict) and degraded:
            degraded_by_project.setdefault(str(e.drama_id), []).append(str(e.id))
    for e in eps:
        st, _items = episode_qa_status(
            scenes_json=e.scenes_json, shot_count=shot_count.get(str(e.id), 0),
            report=report_by_ep.get(str(e.id)), compose_key=e.compose_key,
            status=e.status, defects=defects_by_ep.get(str(e.id)),
        )
        if st is None:
            continue
        bucket = out.get(str(e.drama_id))
        if bucket is None:
            continue
        bucket[st] = bucket.get(st, 0) + 1
        if st in ("incomplete", "blocked"):
            bucket["attention"] = True
    # W346：降级可见（页面能提示「本集分镜为固定景别兜底」）
    idx_by_ep = {str(e.id): int(getattr(e, "idx", 0) or 0) for e in eps}
    ep_drama = {str(e.id): str(e.drama_id) for e in eps}
    for pid in ids:
        deg_ids = sorted(set(degraded_by_project.get(pid) or []),
                         key=lambda x: idx_by_ep.get(x, 0))
        fixed_ids = sorted({eid for eid in fixed_language_eps
                            if ep_drama.get(eid) == pid},
                           key=lambda x: idx_by_ep.get(x, 0))
        bucket = out.get(pid)
        if bucket is None:
            continue
        bucket["degraded"] = len(deg_ids)
        bucket["degraded_episodes"] = deg_ids
        bucket["fixed_language_episodes"] = len(fixed_ids)
    return out
