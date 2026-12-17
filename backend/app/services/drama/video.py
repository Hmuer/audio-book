"""视频阶段编排：BaseVideoProvider submit/poll/download（§8.6）。无激活模型返回 pending_model。

出片是分钟级慢任务（实测 Seedance 2.5 Flash 约 40–60 秒/5 秒镜头，MAGI-2 约 3.5 分钟）：
- 集内并发：`DRAMA_VIDEO_CONCURRENCY`（默认 3，夹取 1–5）个镜同时 submit + 轮询；
- 断点续跑复用：镜已有 `video_task_id` 且 `video_status=submitted` 时先 poll 旧任务，
  ready 直接下载、failed/失效才重新提交，避免网关侧重复渲染与扣费；
- 轮询从 `DRAMA_VIDEO_POLL_INTERVAL_SEC`（默认 10s）起指数退避、封顶 30 秒；
- 单镜上限 `DRAMA_VIDEO_TIMEOUT_SECONDS`（默认 75 分钟，覆盖 LibTV 长任务）；提交失败用同一个
  Idempotency-Key 重试，不会重复建任务。产物取回后落 drama 产物目录。
"""
from __future__ import annotations

import asyncio
import json
import logging
import subprocess
import time
import uuid
from pathlib import Path
from typing import Awaitable, Callable

from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from ...core.config import settings
from ...db.models import DramaEpisode, DramaProject, DramaShot
from ...db.session import get_session_factory
from .archive import archive_in_background, set_shot_key
from .usage import check_budget, estimate_generation_cost
from .generation_accounting import next_attempt, record_media_generation
from . import dialogue_check, precheck
from .freeze import ensure_project_writable
from .util import jload, sha256_short

logger = logging.getLogger(__name__)

_POLL_MAX_SECONDS = 30.0  # 实测 Seedance 40–60s 出片，30 秒封顶足够
_DEFAULT_TIMEOUT_SECONDS = 75 * 60
_DEFAULT_CONCURRENCY = 3
_MAX_CONCURRENCY = 5
_DB_RETRIES = 3
_DB_LOCK_MARKERS = ("database is locked", "database table is locked")
#: 下载重试次数与退避基数（实测 CLI download 偶发失败，重下即可）
_FETCH_ATTEMPTS = 3
_FETCH_RETRY_DELAY_SECONDS = 5.0

ProgressCb = Callable[[dict], Awaitable[None]]

#: 可视为「出片可用」的视频状态：dialogue_warn 是台词覆盖 0.45~0.7 的护栏档
#: （W110）——字幕承载台词、ASR 异读概率高，不重拍但要留痕。
READY_VIDEO_STATUSES = ("ready", "dialogue_warn")


def _poll_start_seconds() -> float:
    return max(5.0, float(settings.DRAMA_VIDEO_POLL_INTERVAL_SEC or 10))


def _timeout_seconds() -> int:
    return max(60, int(settings.DRAMA_VIDEO_TIMEOUT_SECONDS or _DEFAULT_TIMEOUT_SECONDS))


def _video_concurrency() -> int:
    """集内视频并发度：默认 3，夹取 1–5。"""
    raw = settings.DRAMA_VIDEO_CONCURRENCY
    try:
        n = int(raw) if raw is not None and raw != "" else _DEFAULT_CONCURRENCY
    except (TypeError, ValueError):
        n = _DEFAULT_CONCURRENCY
    return max(1, min(_MAX_CONCURRENCY, n))


def _line_beats(shot: DramaShot, duration: int) -> list[tuple[int, str]]:
    """把本镜台词均铺到时间轴上，得到 (秒, 台词) 节拍，供动作序列描述使用。"""
    lines = []
    for raw in jload(shot.lines_json, []) or []:
        text = str((raw or {}).get("text") or "").strip()
        if text:
            lines.append(text)
    if not lines:
        return []
    dur = max(1, int(duration))
    step = dur / len(lines)
    return [(max(1, min(dur, int(round(step * i + step / 2)))), t) for i, t in enumerate(lines)]


def _shot_eyeline(shot) -> dict:
    """本镜已落库的 eyeline（顶层列优先，回退 normalized）；为空返回 {}。

    台词重试只读这份契约，绝不重新推导 contact（HITL/导演意图不能被洗掉）。
    """
    def _jd(raw):
        if isinstance(raw, dict):
            return raw
        if isinstance(raw, str) and raw.strip():
            try:
                val = json.loads(raw)
            except (ValueError, TypeError):
                return {}
            return val if isinstance(val, dict) else {}
        return {}

    eyeline = _jd(getattr(shot, "eyeline", "{}"))
    if eyeline:
        return eyeline
    payload = _jd(getattr(shot, "shot_language_json", "{}"))
    normalized = payload.get("normalized") if isinstance(payload, dict) else None
    return _jd(normalized.get("eyeline")) if isinstance(normalized, dict) else {}


def _shot_language(shot) -> dict:
    try:
        data = json.loads(getattr(shot, "shot_language_json", "{}") or "{}")
    except (ValueError, TypeError):
        return {}
    return data.get("normalized") if isinstance(data, dict) else {}


def _dialogue_discipline(lines: list) -> list[str]:
    """台词表演纪律（W131）：逐字念读；同一拍只一人说话，打断/齐声为例外。

    只对真正有台词的镜生效；纯旁白不要求人物口型，也不强加「一人说话」。
    """
    entries = [x for x in lines or [] if isinstance(x, dict)
               and str(x.get("text") or "").strip()]
    if not entries:
        return []
    out = ["台词必须逐字念读，不得增删改数值、编号或专名"]
    if any(int(x.get("speaker_asset_id") or 0) != 0 for x in entries):
        out.insert(0, (
            "同一拍只安排一人说话，另一人只给身体反应（点头、皱眉、侧目或停顿）；"
            "打断或齐声仅在台词时间轴明确标注时例外，不得自行添加"
        ))
    return out


def build_video_prompt(
    shot: DramaShot, *, scene_mode: bool | None = None, assets: dict | None = None,
) -> str:
    """图生视频提示词：首帧 + 站位/视线 + 场级景别路线 + 唯一主运镜 + 动作/台词时间轴。

    场级一镜到底：景别路线来自 shot_language（GVLM 编译或旧字段降级），
    不再无条件追加「全景→中景→近景」。W123 起站位/视线排在景别之前，
    避免模型把「推近」理解成「转向观众推近」。
    """
    if scene_mode is None:
        from .script import shot_mode

        scene_mode = shot_mode() == "scene"
    dur = max(1, int(shot.duration_sec or 5))
    beats = _line_beats(shot, dur)
    parts: list[str] = []
    normalized = _shot_language(shot)
    lines: list = []
    try:
        lines = json.loads(shot.lines_json or "[]")
    except (ValueError, TypeError):
        lines = []
    if not isinstance(lines, list):
        lines = []

    from .shot_language import (
        continuity_clause, neutralize_prompt_scene_desc, render_blocking_parts,
        render_video_parts,
    )
    from .shots import (
        asset_name_map, focus_character_name, shot_blocking, single_focus_clause,
    )

    from . import model_capabilities

    capability = model_capabilities.resolve_video_profile()
    blocking = shot_blocking(shot, assets, capability=capability)
    names = asset_name_map(assets)
    rendered_blocking = render_blocking_parts(
        blocking["staging"], blocking["eyeline"], names)

    def _append_blocking() -> None:
        # 渲染句自带「过肩构图/视线」标签，不要再加前缀（会变成「视线：视线：」）
        if rendered_blocking.get("staging"):
            parts.append(rendered_blocking["staging"])
        if rendered_blocking.get("eyeline"):
            parts.append(rendered_blocking["eyeline"])

    if scene_mode:
        parts.append("以给定首帧为起点做图生视频，一镜到底的连续画面，全场不切镜、不换机位、不重新构图")
        if shot.scene_desc:
            # W131：scene_desc 只作画面信息；洗掉引号/冒号，避免间接引语被朗读
            parts.append("本场情节：" + neutralize_prompt_scene_desc(shot.scene_desc))
            parts.append("台词只以「台词时间轴」为准，其余描述文字仅为画面信息，禁止朗读")
        _append_blocking()
        if normalized:
            rendered = render_video_parts(normalized, lines, dur, names)
            if rendered.get("shot_size_route"):
                parts.append("景别路线：" + rendered["shot_size_route"])
            if rendered.get("camera_phrases"):
                parts.append("运镜：" + rendered["camera_phrases"])
            if (blocking.get("staging") or {}).get("mode") == "over_shoulder":
                # W127 盲测痛点：push_in 把前景过肩角色裁成悬空手臂
                parts.append(
                    "保持前景过肩角色的肩背稳定在画内，避免推镜将其裁切成悬空手臂")
            if rendered.get("character_action"):
                parts.append("动作节拍：" + rendered["character_action"])
            if rendered.get("dialogue_timeline"):
                parts.append("台词时间轴（以给定台词为准）：" + rendered["dialogue_timeline"])
            if rendered.get("lighting"):
                parts.append("光线氛围：" + rendered["lighting"])
        else:
            # 旧数据（无 W86 字段）：保留通用回退句，绝不输出空 prompt
            size = str(getattr(shot, "shot_size", "") or "").strip()
            if size:
                parts.append(f"景别：{size}（机位固定，不做全景到特写的强制推进）")
            else:
                parts.append(
                    "景别在本场内缓慢推进（全景建立空间 → 中景交代动作 → 近景落到情绪），"
                    "推进靠机位小幅移动实现，不许跳切"
                )
            if beats:
                seq = "；".join(f"第{t}秒「{x}」" for t, x in beats)
                parts.append("动作与台词顺序：" + seq)
            parts.append(
                "每句台词对应一次明确的动作或表情变化，说完再做下一件事，不许一次性念完"
            )
    else:
        parts.append(
            "以给定首帧图为起点做图生视频。画面："
            + neutralize_prompt_scene_desc(shot.scene_desc or ""))
        if shot.scene_desc:
            parts.append("台词只以「台词时间轴」为准，其余描述文字仅为画面信息，禁止朗读")
        _append_blocking()
        size = str(getattr(shot, "shot_size", "") or "").strip()
        if size:
            parts.append(f"景别：{size}")
        if beats:
            parts.append("动作节奏：" + "；".join(f"第{t}秒「{x}」" for t, x in beats))
    # W131：一拍只安排一人说话（防画面双人同时张嘴）；打断/齐声留剧情例外
    dialogue_parts = _dialogue_discipline(lines)
    if dialogue_parts:
        parts.extend(dialogue_parts)
    if shot.camera_move and shot.camera_move != "static":
        parts.append(f"运镜：{shot.camera_move}")
        if (blocking.get("staging") or {}).get("mode") == "over_shoulder":
            parts.append(
                "保持前景过肩角色的肩背稳定在画内，避免推镜将其裁切成悬空手臂")
    if shot.emotion:
        parts.append(f"情绪基调：{shot.emotion}")
    # 单清晰脸 + 防克隆约束（实测：同框两个以上清晰角色，模型必然复制同一个人）
    eyeline = blocking.get("eyeline") or {}
    partner_id = eyeline.get("toAssetId")
    partner_name = names.get(partner_id, "") if partner_id is not None else ""
    parts.append(single_focus_clause(
        focus_character_name(shot, assets) if assets is not None else "",
        scene_type=blocking.get("sceneType", ""),
        staging=blocking.get("staging"),
        eyeline=eyeline,
        partner_name=partner_name,
        camera_contact=str(eyeline.get("cameraContact") or "forbidden"),
    ))
    continuity = continuity_clause(blocking.get("staging") or {}, eyeline)
    tail = (
        f"时长 {dur} 秒；人物外观、服装、场景陈设、光线方向与首帧保持一致；"
        "禁止换装、换景、镜面翻转、人物消失或新增人物"
    )
    # 对话场把「禁止反打」改写成可执行正句；其它场沿用原句
    tail += ("；" + continuity) if continuity else "；禁止跳切、反打、新机位"
    parts.append(tail)
    return "。".join(x for x in parts if x.strip())


def _extract_last_frame(video_path: str, out_path: Path) -> bool:
    """用 ffmpeg 取视频尾帧存为 PNG；失败返回 False（调用方回退原首帧）。"""
    try:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        proc = subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-sseof", "-0.3", "-i", video_path,
             "-frames:v", "1", "-update", "1", str(out_path)],
            capture_output=True, timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0 and out_path.is_file() and out_path.stat().st_size > 0


def _valid_first_frame(path: str | None) -> bool:
    """首帧是否可用：文件存在 + PNG/JPEG 魔数 + 能读出尺寸（W190 的 L0 判据）。"""
    if not path:
        return False
    if precheck.first_frame_state(path) != "ok":
        return False
    return precheck.first_frame_dimensions(path) is not None


def _same_scene_prev_ready(shot, prev) -> bool:
    """同场前镜已出片（尾帧可抽取的物理前提）。"""
    return bool(
        prev is not None
        and shot.scene_no
        and shot.scene_no == prev.scene_no
        and (prev.video_status or "") in READY_VIDEO_STATUSES
        and (prev.video_path or "").strip()
        and Path(prev.video_path).is_file()
    )


#: 同场但「时间跳跃/跳切」的文本信号（分镜 plotDescription / scene_desc）
_TIME_JUMP_WORDS = (
    "次日", "第二天", "翌日", "隔天", "第三天", "数日后", "三日后", "月后", "年后",
    "片刻后", "稍后", "良久", "半晌", "转眼", "与此同时", "半个时辰", "一个时辰",
    "入夜", "当夜", "傍晚", "夜深", "事后", "一炷香",
)

#: 屏幕站位镜像对（判断是否跨轴/反打）
_MIRROR_POSITIONS = {
    "left_foreground": "right_foreground", "right_foreground": "left_foreground",
    "left_middle": "right_middle", "right_middle": "left_middle",
    "offscreen_left": "offscreen_right", "offscreen_right": "offscreen_left",
}


def _shot_text(shot) -> str:
    """本镜可用于「时间跳跃」判定的文本：scene_desc + 分镜表 plotDescription。"""
    parts = [str(getattr(shot, "scene_desc", "") or "")]
    try:
        raw = jload(getattr(shot, "shot_language_json", "{}") or "{}", {}) or {}
        rows = ((raw.get("raw") or {}).get("rows") or [])
        idx = int(getattr(shot, "idx", 0) or 0)
        for row in rows:
            if isinstance(row, dict) and int(row.get("shotNumber") or 0) == idx:
                parts.append(str(row.get("plotDescription") or ""))
                break
    except (TypeError, ValueError, AttributeError):
        pass
    return " ".join(p for p in parts if p)


def _blocking_evidence(shot, assets) -> dict:
    """取本镜构图契约：解析后的 staging/eyeline + **落库原值**（POV 意图在解析时可能被
    规范化掉，原值才是「这条镜头怎么拍的」的直接证据）。"""
    from .shot_language import resolve_shot_blocking

    out: dict = {"raw_eyeline": {}, "raw_staging": {}}
    try:
        out["raw_eyeline"] = jload(getattr(shot, "eyeline", "{}") or "{}", {}) or {}
        out["raw_staging"] = jload(getattr(shot, "staging", "{}") or "{}", {}) or {}
    except (TypeError, ValueError):
        pass
    try:
        out.update(resolve_shot_blocking(shot, assets))
    except Exception as e:  # noqa: BLE001  构图解析失败就按"不连续"处理（安全侧）
        logger.warning("[drama] 首帧判据：构图解析失败 shot=%s: %s: %s",
                       getattr(shot, "id", "?"), type(e).__name__, e)
    return out


def _continuity_verdict(shot, prev, assets) -> dict:
    """按分镜字段自动判定「镜头是否连续」（W190 第 2 层判据，不人肉）。

    用到的字段：`scene_no`（是否同场）、`chain_from_shot_id`（是否显式拆段）、
    `staging.participants[].screenPosition/bodyFacing` 与 `eyeline.cameraContact/
    cameraPerspective`（正反打/过肩反切/主观镜头）、`scene_desc` 与分镜表
    `plotDescription`（时间跳跃/跳切）。返回 `{continuous, reason, fields}`。
    """
    ev: dict = {
        "scene_no": getattr(shot, "scene_no", None),
        "prev_scene_no": getattr(prev, "scene_no", None) if prev is not None else None,
        "chain_from_shot_id": getattr(shot, "chain_from_shot_id", None),
        "prev_idx": getattr(prev, "idx", None) if prev is not None else None,
    }
    if prev is None:
        return {"continuous": False, "reason": "no_prev_shot", "fields": ev}
    if not (shot.scene_no and shot.scene_no == prev.scene_no):
        return {"continuous": False, "reason": "cross_scene", "fields": ev}

    # 显式拆段（同场同动作的后段）：直接视为连续，但仍过末帧质量闸门
    if getattr(shot, "chain_from_shot_id", None) == getattr(prev, "id", None):
        ev["chained"] = True
        return {"continuous": True, "reason": "explicit_chain", "fields": ev}

    b_shot = _blocking_evidence(shot, assets)
    b_prev = _blocking_evidence(prev, assets)
    ey_shot = b_shot.get("eyeline") or {}
    ey_prev = b_prev.get("eyeline") or {}
    ev.update({
        "cameraContact": ey_shot.get("cameraContact") or ey_prev.get("cameraContact"),
        "cameraPerspective": (ey_shot.get("cameraPerspective")
                              or ey_prev.get("cameraPerspective")),
        "compositionKey": b_shot.get("compositionKey"),
    })
    raw_eyes = [b_prev.get("raw_eyeline") or {}, b_shot.get("raw_eyeline") or {}]
    for ey in (ey_shot, ey_prev, *raw_eyes):
        contact = str(ey.get("cameraContact") or "forbidden")
        persp = str(ey.get("cameraPerspective") or "observer")
        if contact not in ("", "forbidden") or persp in ("character_pov", "audience"):
            return {"continuous": False, "reason": f"reverse_or_pov({contact}/{persp})",
                    "fields": ev}

    def _focus(blocking: dict) -> dict:
        fid = blocking.get("focusAssetId")
        parts = [p for p in ((blocking.get("staging") or {}).get("participants") or [])
                 if isinstance(p, dict)]
        for part in parts:
            if part.get("assetId") == fid:
                return part
        # 焦点字段与 staging 不一致时，用「唯一清晰脸」的人（观众实际看到的那位）
        for part in parts:
            if str(part.get("visibility") or "") == "single_clear_face":
                return part
        return {}

    p_shot, p_prev = _focus(b_shot), _focus(b_prev)
    ev.update({
        "focus": p_shot.get("assetId"),
        "screenPosition": p_shot.get("screenPosition"),
        "bodyFacing": p_shot.get("bodyFacing"),
        "prev_focus": p_prev.get("assetId"),
        "prev_screenPosition": p_prev.get("screenPosition"),
        "prev_bodyFacing": p_prev.get("bodyFacing"),
    })
    pos_s, pos_p = str(p_shot.get("screenPosition") or ""), str(p_prev.get("screenPosition") or "")
    face_s, face_p = str(p_shot.get("bodyFacing") or ""), str(p_prev.get("bodyFacing") or "")
    if pos_s and pos_p and _MIRROR_POSITIONS.get(pos_p) == pos_s:
        return {"continuous": False, "reason": "reverse_cut(position_mirrored)",
                "fields": ev}
    if {face_s, face_p} == {"left", "right"}:
        return {"continuous": False, "reason": "reverse_cut(facing_swapped)",
                "fields": ev}

    text = _shot_text(shot)
    hits = [w for w in _TIME_JUMP_WORDS if w in text]
    ev["time_words"] = hits
    if hits:
        return {"continuous": False, "reason": "time_jump(" + "/".join(hits[:3]) + ")",
                "fields": ev}
    return {"continuous": True, "reason": "continuous", "fields": ev}


def _tail_frame_quality(path) -> dict:
    """末帧质量闸门：黑帧 / 运动模糊 / 人物结构（无 cv2，用代理并如实标注）。

    纯 Python + ffmpeg 灰度缩略帧（160x284），不引新依赖：
    - black：均值过暗或对比度过低；
    - blur：拉普拉斯方差过低（运动模糊的典型特征）；
    - person：中心带的边缘占比（**代理**，不是人脸检测；venv 无 cv2/人脸模型，
      结果里标 `check=proxy_no_face_model`，便于事后复核）。
    """
    import subprocess

    gate: dict = {"check": "proxy_no_face_model"}
    try:
        proc = subprocess.run(
            ["ffmpeg", "-v", "error", "-i", str(path),
             "-vf", "scale=160:284,format=gray", "-frames:v", "1", "-f", "rawvideo", "-"],
            capture_output=True, timeout=60,
        )
        data = proc.stdout or b""
        if proc.returncode != 0 or len(data) < 160 * 284:
            return {"ok": False, "reason": "frame_unreadable", **gate}
    except (OSError, subprocess.SubprocessError) as e:
        return {"ok": False, "reason": f"ffmpeg_failed({type(e).__name__})", **gate}

    w, h = 160, 284
    px = data[: w * h]
    n = float(w * h)
    mean = sum(px) / n
    var = sum((v - mean) ** 2 for v in px[::7]) / max(1.0, len(px[::7]))
    std = var ** 0.5
    lap_sum = lap_sq = 0.0
    edge_hits = 0
    edge_total = 0
    for y in range(1, h - 1):
        row = y * w
        for x in range(1, w - 1):
            i = row + x
            lap = 4 * px[i] - px[i - 1] - px[i + 1] - px[i - w] - px[i + w]
            lap_sum += lap
            lap_sq += lap * lap
            if 0.2 * w <= x <= 0.8 * w and 0.15 * h <= y <= 0.85 * h:
                edge_total += 1
                if abs(lap) > 25:
                    edge_hits += 1
    lap_cnt = float(max(1, (w - 2) * (h - 2)))
    lap_mean = lap_sum / lap_cnt
    lap_var = max(0.0, lap_sq / lap_cnt - lap_mean * lap_mean)
    central_edge = edge_hits / float(max(1, edge_total))

    black_ok = mean >= 8.0 and std >= 5.0
    blur_ok = lap_var >= 8.0
    person_ok = central_edge >= 0.002
    gate.update({
        "mean": round(mean, 1), "std": round(std, 1),
        "lap_var": round(lap_var, 1), "central_edge": round(central_edge, 4),
        "black": black_ok, "blur": blur_ok, "person": person_ok,
    })
    reasons = []
    if not black_ok:
        reasons.append("black_frame")
    if not blur_ok:
        reasons.append("motion_blur")
    if not person_ok:
        reasons.append("no_person_proxy")
    return {"ok": not reasons, "reason": ",".join(reasons) or "ok", **gate}


def _asset_reference_image(shot, assets: dict[int, "DramaAsset"] | None) -> str | None:
    """资产图兜底：本镜角色的定妆图优先，其次场景/其它资产（跨场与反打都用它）。"""
    if not assets:
        return None
    ids: list[int] = []
    for aid in jload(getattr(shot, "asset_ids_json", "[]") or "[]", []) or []:
        try:
            ids.append(int(aid))
        except (TypeError, ValueError):
            continue
    scene_id = getattr(shot, "scene_asset_id", None)
    if scene_id:
        try:
            ids.append(int(scene_id))
        except (TypeError, ValueError):
            pass
    ordered = []
    for aid in ids:
        asset = assets.get(aid)
        if asset is None or asset.kind == "prop":
            continue
        ordered.append(asset)
    ordered.sort(key=lambda a: 0 if a.kind == "character" else 1)
    for asset in ordered:
        path = (asset.image_path or "").strip()
        if _valid_first_frame(path):
            return path
    return None


async def _retry_shot_image_once(
    shot, *, drama_id: str, owner_user_id: int | None,
) -> None:
    """缺图时重试出图一次（沿用现有 provider/参考图，走统一预检与记账）。"""
    from . import shots as shots_mod

    factory = get_session_factory()
    async with factory() as s:
        project = await s.get(DramaProject, drama_id)
    if project is None:
        return
    try:
        await shots_mod.generate_shot_image(
            drama_id, owner_user_id, int(shot.id), project, seed_offset=1,
            manual=True,  # 首帧补救只补一张，不触发 QA 自动重试链（避免额外花费）
        )
    except Exception as e:  # noqa: BLE001  出图失败只影响首帧补救
        logger.warning("[drama] 首帧补救：重试出图失败 shot=%s: %s: %s",
                       shot.id, type(e).__name__, e)
    # 把最新 image_path/状态同步回内存对象（调用方之后还要判断）
    async with factory() as s:
        row = await s.get(DramaShot, int(shot.id))
        if row is not None:
            shot.image_path = row.image_path
            shot.image_status = row.image_status


async def ensure_first_frame(
    shot, *, drama_id: str, episode_id: str, owner_user_id: int | None,
    video_dir: Path, prev_shot=None, assets: dict | None = None,
    allow_image_retry: bool = True,
) -> tuple[str | None, str, dict]:
    """保证本镜有一张合格首帧（W190 三层补救，返回 `(path, source, detail)`）。

    source 枚举：`generated` / `retry_generated` / `prev_shot_last_frame` /
    `character_ref` / `none`；detail 带**判定依据（用了哪些分镜字段）**与
    **末帧质量闸门结果**，写进 first_frame_source 附注，便于事后排查。

    第 2 层不是"同场就抽末帧"，而是 `_continuity_verdict` 自动判定：
    同场+动作连续+无时间跳跃+非正反打 → 前镜末帧；反打/过肩反切/主观镜头 →
    定妆图；时间跳跃/跳切 → 资产图；跨场 → 资产图（绝不用上一场末帧）。
    这里只负责拿图：不走纯文生、不提交视频，拿不到返回 none 由调用方标 blocked。
    """
    basis = "分镜图有效（文件+PNG/JPEG 魔数+可读尺寸）"

    def _shot_image_usable() -> bool:
        # W213：质检 blocked/stale/failed 的图不得当首帧（blocked 是待人工，不是可用产物）
        status = str(getattr(shot, "image_status", "") or "")
        return status in ("ready",) and _valid_first_frame(
            getattr(shot, "image_path", None))

    if _shot_image_usable():
        return str(shot.image_path), "generated", {"basis": basis}

    if allow_image_retry:
        await _retry_shot_image_once(
            shot, drama_id=drama_id, owner_user_id=owner_user_id,
        )
        if _shot_image_usable():
            return str(shot.image_path), "retry_generated", {
                "basis": "缺图 → 重试出图一次成功",
            }

    verdict = _continuity_verdict(shot, prev_shot, assets)
    if verdict.get("continuous") and _same_scene_prev_ready(shot, prev_shot):
        tail = video_dir / f"first_frame_shot_{shot.id}.png"
        if _extract_last_frame(str(prev_shot.video_path), tail) and _valid_first_frame(str(tail)):
            gate = _tail_frame_quality(tail)
            if gate.get("ok"):
                logger.info("[drama] 首帧补救：前镜尾帧 shot=%s prev=%s",
                            shot.id, prev_shot.id)
                return str(tail), "prev_shot_last_frame", {
                    "basis": verdict, "gate": gate,
                }
            logger.warning(
                "[drama] 前镜末帧未过质量闸门（%s），改用资产图 shot=%s",
                gate.get("reason"), shot.id,
            )
            ref = _asset_reference_image(shot, assets)
            if ref:
                return ref, "character_ref", {"basis": verdict, "gate": gate}
            return None, "none", {"basis": verdict, "gate": gate}

    ref = _asset_reference_image(shot, assets)
    if ref:
        logger.info("[drama] 首帧补救：定妆图/资产图 shot=%s（%s）",
                    shot.id, verdict.get("reason"))
        return ref, "character_ref", {"basis": verdict}
    return None, "none", {"basis": verdict}


async def _record_first_frame_source(shot_id: int, source: str,
                                     detail: dict | None = None) -> None:
    """把首帧来源 + 判定依据 + 闸门结果写进该镜 preflight_warn_json。"""
    factory = get_session_factory()
    async with factory() as s:
        shot = await s.get(DramaShot, shot_id)
        if shot is None:
            return
        msg = f"首帧来源={source}"
        if detail:
            basis = detail.get("basis")
            if isinstance(basis, dict):
                fields = basis.get("fields") or {}
                keys = ("scene_no", "prev_scene_no", "chain_from_shot_id",
                        "cameraContact", "cameraPerspective", "focus",
                        "screenPosition", "bodyFacing", "prev_screenPosition",
                        "prev_bodyFacing", "time_words")
                compact = {k: fields.get(k) for k in keys if fields.get(k) is not None}
                msg += f"；判据={basis.get('reason')}" + (
                    f" {json.dumps(compact, ensure_ascii=False)}" if compact else "")
            elif basis:
                msg += f"；判据={basis}"
            gate = detail.get("gate")
            if isinstance(gate, dict):
                msg += ("；闸门=" + json.dumps(
                    {k: gate.get(k) for k in
                     ("ok", "reason", "mean", "std", "lap_var", "central_edge",
                      "black", "blur", "person", "check")},
                    ensure_ascii=False,
                ))
        issue = {
            "where": f"镜{int(shot.idx or 0)}",
            "rule": "first_frame_source",
            "kind": "L1",
            "msg": msg[:800],
        }
        shot.preflight_warn_json = precheck.merge_warnings(
            shot.preflight_warn_json, [issue],
        )
        await s.commit()


def _is_task_gone(exc: Exception) -> bool:
    """轮询报 4xx / 任务不存在（已过期）：视为旧任务失效，可重新提交。"""
    text = str(exc)
    return "HTTP 4" in text or "not found" in text.lower()


def _video_model_caps(provider) -> tuple[str, int]:
    """(模型显示名, duration_max)。LibTV HappyWan 的 schema 上限 45 秒。"""
    model = str(getattr(provider, "model", "") or settings.DRAMA_VIDEO_MODEL or "video")
    if getattr(provider, "provider", "") == "libtv":
        return model, 45
    try:
        from ...ai.providers.magpie_video import model_caps
        return model, int(model_caps(model).get("duration_max") or 0)
    except Exception:  # noqa: BLE001  未知 provider 不误拦
        return model, 0


async def _merge_preflight(episode_id: str, issues: list[dict]) -> None:
    """把整集级 L1 告警并入该集每个镜头的 preflight_warn_json（幂等去重）。"""
    if not precheck.warnings_of(issues):
        return
    factory = get_session_factory()
    async with factory() as s:
        rows = (await s.execute(
            select(DramaShot).where(DramaShot.episode_id == episode_id)
        )).scalars().all()
        for row in rows:
            row.preflight_warn_json = precheck.merge_warnings(
                row.preflight_warn_json, issues,
            )
        await s.commit()


async def _append_shot_warn(shot_id: int, *, rule: str, msg: str, where: str) -> None:
    """单镜告警写进 preflight_warn_json（同 where+rule 覆盖旧值；不新增迁移列）。

    台词覆盖值每次重跑都会变，必须覆盖而不是按 precheck.merge_warnings 去重保留旧值。
    """
    factory = get_session_factory()
    async with factory() as s:
        shot = await s.get(DramaShot, shot_id)
        if shot is None:
            return
        current = jload(shot.preflight_warn_json, []) or []
        if not isinstance(current, list):
            current = []
        current = [
            x for x in current
            if not (isinstance(x, dict) and x.get("where") == where and x.get("rule") == rule)
        ]
        current.append({"where": where, "rule": rule, "kind": "L1", "msg": msg})
        shot.preflight_warn_json = json.dumps(current, ensure_ascii=False)
        await s.commit()


async def _verify_shot_dialogue(shot, local_path: str, *, episode_idx: int) -> dict | None:
    """有台词的镜才跑 ASR；无台词/开关关闭/校验不可用时返回 None（不拦截出片）。"""
    lines = jload(shot.lines_json, []) or []
    if not dialogue_check.line_texts(lines):
        return None
    if not dialogue_check.dialogue_verify_enabled():
        return None
    where = f"第{episode_idx}集·镜{shot.idx}"
    if not local_path:
        await _append_shot_warn(
            shot.id, rule="dialogue_check_error", where=where,
            msg="无本地视频文件，台词校验跳过（未拦截）",
        )
        return None
    result = await asyncio.to_thread(dialogue_check.coverage, local_path, lines)
    if result.get("check_error"):
        await _append_shot_warn(
            shot.id, rule="dialogue_check_error", where=where,
            msg=f"台词校验不可用：{result['check_error']}（未拦截）",
        )
        return None
    if result.get("checked"):
        threshold = float(getattr(settings, "DRAMA_DIALOGUE_MIN_COVERAGE", 0.7) or 0.7)
        await _append_shot_warn(
            shot.id, rule="dialogue_coverage", where=where,
            msg=(f"台词覆盖 avg={result['avg']:.2f} min={result['min']:.2f} "
                 f"（阈值 {threshold:.2f}）"),
        )
    return result


def dialogue_retry_hint(shot) -> str:
    """台词重试追加句（纯函数，便于离线契约测试）。

    W123：只纠正发音与完整度，不写任何朝向镜头的话术——重试不得改构图。
    纯旁白（speaker 全为 0）改用旁白修正句，不要求人物口型。
    W128：允许镜头接触时保持既定视角与 0–15° 角度，不再要求「不得改成正面口播」。
    """
    raw_lines = jload(getattr(shot, "lines_json", "[]"), []) or []
    if not isinstance(raw_lines, list):
        return ""
    lines = dialogue_check.line_texts(raw_lines)
    if not lines:
        return ""
    entries = [
        ln for ln in raw_lines
        if isinstance(ln, dict) and str(ln.get("text") or "").strip()
    ]
    # 只有「显式写了 speaker_asset_id=0」才算纯旁白；缺字段的老数据按角色台词修正，
    # 否则会误放宽成「不要求口型」。
    explicit_zero = [ln for ln in entries if ln.get("speaker_asset_id") is not None]
    speakers = [int(ln.get("speaker_asset_id") or 0) for ln in explicit_zero]
    spoken = "／".join(lines)
    if speakers and len(explicit_zero) == len(entries) and all(x == 0 for x in speakers):
        return (
            "。旁白完整性修正：保持首帧构图与人物朝向不变，完整清晰说出以下旁白，"
            "不新增人物口播或口型要求：" + spoken
        )
    eyeline = _shot_eyeline(shot)
    contact = str(eyeline.get("cameraContact") or "forbidden")
    if contact not in ("", "forbidden"):
        allowed = eyeline.get("allowedRangeDegrees") or [0, 15]
        return (
            "。台词完整性修正：严格保持首帧的既定视角、镜头接触、站位和运镜不变，"
            "不得重新构图；说话角色面部相对镜头 "
            f"{allowed[0]}–{allowed[1]}°、口部无遮挡，"
            "逐句完整说出以下台词，不得省略、不得含糊带过、不得增删改数值：" + spoken
        )
    allowed = eyeline.get("allowedRangeDegrees") or [20, 45]
    return (
        "。台词完整性修正：严格保持首帧的站位、视线、景别和运镜不变，"
        "不得改成正面口播或重新构图。当前说话焦点维持 "
        f"{allowed[0]}–{allowed[1]}° 侧身并看向既定对话对象，"
        "口部无遮挡，逐句完整说出以下台词，不得省略、不得含糊带过、不得增删改数值：" + spoken
    )


async def _retry_video_for_dialogue(
    provider, shot, *, drama_id: str, episode_id: str, video_dir: Path,
    timeout: int, prev_shot=None, assets: dict | None = None, token: str = "",
    owner_user_id: int | None = None,
) -> tuple[str, str] | None:
    """台词覆盖不足时带纠正提示重生成一次（换幂等键，避免网关返回旧任务）。

    W207：重生成是**第二次真实上游消耗**，成功/失败都必须记一行（attempt 递增）。
    """
    hint = dialogue_retry_hint(shot)
    if not hint:
        return None
    # W190：重生成同样必须有首帧；这里不重复触发付费出图（allow_image_retry=False）
    frame, source, detail = await ensure_first_frame(
        shot, drama_id=drama_id, episode_id=episode_id, owner_user_id=None,
        video_dir=video_dir, prev_shot=prev_shot, assets=assets,
        allow_image_retry=False,
    )
    await _record_first_frame_source(shot.id, source, detail)
    if frame is None:
        logger.warning("[drama] 台词重生成缺首帧，拒绝提交（不以纯文生放行）shot=%s", shot.id)
        return None
    async with get_session_factory()() as s:
        attempt = await next_attempt(
            s, drama_id=drama_id, object_type="shot",
            object_id=str(shot.id), kind="video",
        )
    _, retry_bill = await _video_model_and_bill(shot)
    prompt = build_video_prompt(shot, assets=assets) + hint
    # W246：冻结后不得再发起任何上游提交（台词重试同样算）
    async with get_session_factory()() as _guard_s:
        await ensure_project_writable(_guard_s, drama_id, "视频重试提交")
    # W315：系统自动重试是付费动作 → 系统授权留痕（固定 reason_code）
    async with get_session_factory()() as _auth_s:
        from . import authorizations as _auth_mod

        await _auth_mod.authorize_system(
            _auth_s, action="regenerate_paid", scope_kind="shot",
            scope_ids=[shot.id, drama_id, episode_id],
            reason_code="system_dialogue_retry",
            reason="台词覆盖不足自动重生成一次（系统）",
        )
        await _auth_s.commit()
    try:
        task_id = await provider.submit(
            prompt, image_path=frame, seconds=int(shot.duration_sec or 5),
            idem_key=_shot_idempotency_key(
                drama_id, episode_id, shot, frame_path_override=frame, attempt=1,
                token=token,
            ),
        )
    except Exception as e:  # noqa: BLE001  重生成失败保留原片，最终按未达标处理
        logger.warning("[drama] 台词重生成提交失败 shot=%s: %s: %s",
                       shot.id, type(e).__name__, e)
        await _record_video_usage(
            drama_id, episode_id, owner_user_id, shot, attempt=attempt,
            output_ok=False, upstream_status="failed", terminal=False,
            bill=retry_bill, reason=f"台词重生成提交失败：{type(e).__name__}: {e}",
        )
        return None
    await _set_video_status(shot.id, "submitted", task_id=task_id, prompt=prompt)
    result = await _poll_until_done(provider, task_id, timeout)
    if result.get("status") != "ready":
        logger.warning("[drama] 台词重生成未成功 shot=%s status=%s",
                       shot.id, result.get("status"))
        await _record_video_usage(
            drama_id, episode_id, owner_user_id, shot, attempt=attempt,
            output_ok=False, upstream_status=str(result.get("status") or "failed"),
            terminal=(result.get("source") == "provider"), bill=retry_bill,
            reason=f"台词重生成失败：{result.get('error') or result.get('status')}",
        )
        return None
    local = await _fetch_video(provider, task_id, video_dir, shot)
    remote = result.get("url") or ""
    if not local and not remote:
        await _record_video_usage(
            drama_id, episode_id, owner_user_id, shot, attempt=attempt,
            output_ok=False, upstream_status="failed", terminal=False,
            reason="台词重生成产物取回失败且无远端地址",
        )
        return None
    await _record_video_usage(
        drama_id, episode_id, owner_user_id, shot, attempt=attempt,
        output_ok=True, bill=retry_bill,
    )
    return local, remote


async def _generate_one_shot(
    provider, shot, *, drama_id: str, episode_id: str, owner_user_id: int | None,
    video_dir: Path, timeout: int, prev_shot=None, assets: dict | None = None,
    episode_idx: int = 0, episode_shot_ids: set[int] | None = None,
    first_frame_sink: dict | None = None,
    first_frame_note_sink: dict | None = None,
) -> str:
    """单镜出片（复用旧任务 → 提交 → 轮询 → 取回）；返回 ready / failed / skipped。

    断点续跑：`video_task_id` 非空且 `video_status == submitted` 时先 poll 旧任务；
    - ready：直接下载落盘，不重新提交（不重复扣费）；
    - failed / 任务失效（4xx、找不到）：才重新 submit（仍用原幂等键）。
    单镜任何异常都在此捕获并落 failed，不影响其它镜。
    """
    # W190：不再「没有 image_path 就静默 skipped」——先走三层首帧补救，
    # 拿不到就 blocked（绝不以纯文生放行）。
    # 已是台词不达标的镜被再次提交（用户点「重新生成视频」/重跑视频阶段）：
    # 换一个一次性 token，否则幂等键会命中上一次的旧任务，重跑等于没跑。
    manual_retry = (shot.video_status or "") in ("dialogue_failed", "dialogue_warn")
    retry_token = uuid.uuid4().hex[:12] if manual_retry else ""
    # W207：每次真正提交上游都对应一个 attempt；成功/失败都用同一个号记账，
    # `recorded` 保证同一次生成不会被重复写行（续跑/重入）。
    recorded: set[int] = set()
    live_attempt: int | None = None

    async def _next_video_attempt() -> int:
        async with get_session_factory()() as s:
            return await next_attempt(
                s, drama_id=drama_id, object_type="shot",
                object_id=str(shot.id), kind="video",
            )

    async def _record_attempt(
        attempt_no: int, *, output_ok: bool, upstream_status: str | None = None,
        terminal: bool = True, bill=None, reason: str = "",
    ) -> None:
        recorded.add(int(attempt_no))
        await _record_video_usage(
            drama_id, episode_id, owner_user_id, shot,
            attempt=int(attempt_no), output_ok=output_ok,
            upstream_status=upstream_status, terminal=terminal,
            bill=bill, reason=reason,
        )

    try:
        result: dict | None = None
        task_id = (shot.video_task_id or "").strip()
        if task_id and shot.video_status == "submitted":
            logger.info("[drama] 复用已有视频任务 shot=%s task=%s", shot.id, task_id)
            result = await _poll_until_done(provider, task_id, timeout)
            if result.get("status") in ("failed", "gone"):
                logger.info("[drama] 旧视频任务不可用（%s），重新提交 shot=%s",
                            result.get("status"), shot.id)
                # W207：旧任务失败也是一次真实上游消耗，必须落账（gone 未确认 → 不写退款证据）
                _, stale_bill = await _video_model_and_bill(shot)
                await _record_attempt(
                    await _next_video_attempt(), output_ok=False,
                    upstream_status=str(result.get("status") or "failed"),
                    terminal=(result.get("status") == "failed"
                              and result.get("source") == "provider"),
                    bill=stale_bill,
                    reason=(f"复用旧视频任务失败（{result.get('status')}）："
                            f"{result.get('error') or '无错误信息'}"),
                )
                task_id = ""
                result = None

        if result is None:
            prompt = build_video_prompt(shot, assets=assets)
            # W190 首帧保障：三层补救（已有图/重试出图/前镜尾帧/定妆图）
            frame, source, detail = await ensure_first_frame(
                shot, drama_id=drama_id, episode_id=episode_id,
                owner_user_id=owner_user_id, video_dir=video_dir,
                prev_shot=prev_shot, assets=assets,
            )
            await _record_first_frame_source(shot.id, source, detail)
            if first_frame_sink is not None:
                first_frame_sink[str(shot.id)] = source
            if first_frame_note_sink is not None:
                first_frame_note_sink[str(shot.id)] = {
                    "source": source,
                    "basis": (detail or {}).get("basis"),
                    "gate": (detail or {}).get("gate"),
                }
            if frame is None:
                reason = (
                    "首帧保障失败（blocked）：既有分镜图缺失、重试出图一次仍失败、"
                    "无同场前镜尾帧、也无角色定妆图/资产图；"
                    "拒绝以纯文生提交（HappyWan 纯文生质量最差），请人工补图后重跑"
                )
                logger.warning("[drama] 首帧保障失败 shot=%s：%s", shot.id, reason)
                await _set_video_status(shot.id, "blocked", error=reason)
                return "blocked"
            chain_from = prev_shot.id if (
                source == "prev_shot_last_frame" and prev_shot is not None
            ) else None
            # G2 视频前自检（最贵）：时长超模型上限必须拦，绝不能交给上游静默 clamp
            model_name, duration_max = _video_model_caps(provider)
            episode_ids = episode_shot_ids or {
                int(prev_shot.id) for _ in (0,) if prev_shot is not None
            }
            precheck.raise_for_l0(
                precheck.check_before_video(
                    model=model_name, duration_max=duration_max,
                    duration_sec=int(shot.duration_sec or 5),
                    first_frame_path=frame, video_prompt=prompt,
                    chain_from_shot_id=chain_from, episode_shot_ids=episode_ids,
                    shot_idx=int(shot.idx or 0), episode_idx=int(episode_idx or 0),
                ),
                header=f"第{episode_idx}集·镜{shot.idx}视频自检未通过",
            )
            await _set_video_status(
                shot.id, "pending", error=None, chain_from_shot_id=chain_from,
            )
            # W246：冻结后不得再发起任何上游提交（含整集跑到一半被冻结、轮询后的重提交）
            async with get_session_factory()() as _guard_s:
                await ensure_project_writable(_guard_s, drama_id, "视频提交")
            # W207：真正提交前定下本次 attempt；提交失败/轮询失败/成功都用它记账
            live_attempt = await _next_video_attempt()
            _, submit_bill = await _video_model_and_bill(shot)
            try:
                task_id = await provider.submit(
                    prompt, image_path=frame,
                    seconds=int(shot.duration_sec or 5),
                    idem_key=_shot_idempotency_key(
                        drama_id, episode_id, shot, frame_path_override=frame,
                        token=retry_token,
                    ),
                )
            except Exception as e:  # noqa: BLE001 - 提交失败也要落账
                await _record_attempt(
                    live_attempt, output_ok=False, upstream_status="failed",
                    terminal=False, bill=submit_bill,
                    reason=f"视频提交失败：{type(e).__name__}: {e}",
                )
                raise
            await _set_video_status(shot.id, "submitted", task_id=task_id, prompt=prompt)
            result = await _poll_until_done(provider, task_id, timeout)
            if result.get("status") == "gone":
                result = {"status": "failed", "source": result.get("source", "provider"),
                          "error": result.get("error") or "视频任务已失效（未找到）"}

        if result.get("status") == "ready":
            # 优先取回 MP4 落本地；取回失败则保留网关返回的远端 URL
            local = await _fetch_video(provider, task_id, video_dir, shot)
            remote = result.get("url") or ""
            if not local and not remote:
                # 既没落地、也没有可用远端地址：绝不能标 ready，
                # 否则合成阶段读到 video_path 为空会静默丢镜（实测场5 就是这样消失的）。
                if live_attempt is None:
                    live_attempt = await _next_video_attempt()
                if live_attempt not in recorded:
                    # 上游报成功但产物取不回：按「没拿到产物」记上游失败，不写退款证据
                    await _record_attempt(
                        live_attempt, output_ok=False, upstream_status="failed",
                        terminal=False,
                        reason="产物取回失败且无远端地址（任务报成功但资源不可下载）",
                    )
                await _set_video_status(
                    shot.id, "failed",
                    error="产物取回失败且无远端地址（任务报成功但资源不可下载）",
                )
                return "failed"
            if live_attempt is None:
                # 复用上一轮已提交的任务直接成功：本轮没有新提交，按下一次 attempt 记账
                live_attempt = await _next_video_attempt()
            await _record_attempt(live_attempt, output_ok=True)

            # 台词覆盖闸门（W97/W110）：视频自带对白是唯一音源，出片后必须机器验证。
            verdict = await _verify_shot_dialogue(shot, local, episode_idx=episode_idx)
            tier = dialogue_check.classify(verdict)
            if tier == "fail":
                # 只有「确实没说」（< REGEN_COVERAGE）才重生成；0.45~0.7 属于
                # ASR 异读/叙事包装句的灰色区，重拍整镜不划算 → 只告警。
                logger.warning(
                    "[drama] 台词覆盖低于重生成线，重生成一次 shot=%s idx=%s avg=%s min=%s low=%s",
                    shot.id, shot.idx, verdict.get("avg"), verdict.get("min"),
                    [x.get("text") for x in (verdict.get("low_lines") or [])],
                )
                retried = await _retry_video_for_dialogue(
                    provider, shot, drama_id=drama_id, episode_id=episode_id,
                    owner_user_id=owner_user_id,
                    video_dir=video_dir, timeout=timeout, prev_shot=prev_shot,
                    assets=assets, token=retry_token,
                )
                if retried is not None:
                    local, remote = retried
                    verdict = await _verify_shot_dialogue(
                        shot, local, episode_idx=episode_idx,
                    )
                    tier = dialogue_check.classify(verdict)
                if tier == "fail":
                    error = dialogue_check.format_failure(verdict)
                    await _set_video_status(
                        shot.id, "dialogue_failed", url=local or remote, error=error,
                    )
                    logger.warning("[drama] 台词校验最终未通过 shot=%s idx=%s: %s",
                                   shot.id, shot.idx, error)
                    return "dialogue_failed"

            if tier == "warn":
                await _set_video_status(
                    shot.id, "dialogue_warn", url=local or remote, error=None,
                )
                logger.warning(
                    "[drama] 台词覆盖偏低但保留（不重生成）shot=%s idx=%s avg=%s min=%s",
                    shot.id, shot.idx, verdict.get("avg"), verdict.get("min"),
                )
                outcome = "dialogue_warn"
            else:
                await _set_video_status(
                    shot.id, "ready", url=local or remote, error=None,
                )
                outcome = "ready"
            if local:
                archive_in_background(
                    drama_id, "video", local, filename=Path(local).name,
                    on_key=lambda k: set_shot_key(shot.id, "video_key", k),
                )
            return outcome
        if live_attempt is None:
            live_attempt = await _next_video_attempt()
        if live_attempt not in recorded:
            _, fail_bill = await _video_model_and_bill(shot)
            await _record_attempt(
                live_attempt, output_ok=False,
                upstream_status=str(result.get("status") or "failed"),
                terminal=(result.get("source") == "provider"),
                bill=fail_bill,
                reason=f"视频任务失败：{result.get('error') or '无错误信息'}",
            )
        await _set_video_status(shot.id, "failed", error=result.get("error"))
        return "failed"
    except Exception as e:  # noqa: BLE001  单镜失败隔离
        logger.warning("[drama] 单镜视频失败 shot=%s: %s: %s", shot.id, type(e).__name__, e)
        if live_attempt is not None and live_attempt not in recorded:
            try:
                await _record_attempt(
                    live_attempt, output_ok=False, upstream_status="failed",
                    terminal=False, reason=f"视频流程异常：{type(e).__name__}: {e}",
                )
            except Exception as exc:  # noqa: BLE001 - 记账失败不改失败结论
                logger.warning("[drama] 异常路径记账失败 shot=%s: %s", shot.id, exc)
        await _set_video_status(shot.id, "failed", error=f"{type(e).__name__}: {e}")
        return "failed"


async def _probe_libtv_login_if_needed() -> None:
    """LibTV 视频阶段启动前先探登录态，避免跑几十分钟后才发现 401。"""
    if str(getattr(settings, "DRAMA_VIDEO_PROVIDER", "magpie") or "magpie").lower() != "libtv":
        return
    from ...ai.providers.libtv_cli import probe_login

    await probe_login()


async def _reconcile_episode_video(episode_id: str) -> dict:
    """按本集所有镜头状态收敛 episode.video_status / status。"""
    factory = get_session_factory()
    async with factory() as s:
        latest = (await s.execute(
            select(DramaShot).where(DramaShot.episode_id == episode_id)
        )).scalars().all()
        ready_now = sum(1 for x in latest if x.video_status in READY_VIDEO_STATUSES)
        skipped_now = sum(
            1 for x in latest
            if x.video_status in ("skipped", "failed", "dialogue_failed", "blocked")
        )
        episode = await s.get(DramaEpisode, episode_id)
        if episode is not None:
            if ready_now == len(latest) and latest:
                episode.video_status = "ready"
                episode.status = "video_ready"
            elif ready_now > 0:
                episode.video_status = "partial"
            elif skipped_now == len(latest) and latest:
                episode.video_status = "skipped"
            await s.commit()
    return {"ready": ready_now, "skipped": skipped_now, "total": len(latest)}


def _shot_done(shot: DramaShot) -> bool:
    return bool(shot.video_status in READY_VIDEO_STATUSES and shot.video_path
                and Path(shot.video_path).is_file())


async def generate_episode_video(
    drama_id: str, owner_user_id: int | None, episode_id: str,
    *, progress_cb: ProgressCb | None = None,
) -> dict:
    """集内并发执行：Semaphore 限 `DRAMA_VIDEO_CONCURRENCY` 镜同时出片，逐镜回报进度。

    无激活模型返回 pending_model；已 ready 且文件存在的镜直接跳过（断点续跑）。
    progress_cb 形如 {"step": "video", "done": n, "total": N, "ready": x, "failed": y}，
    由 pipeline 写入任务进度（前端按 step 展示）。
    """
    from ...ai.factory import get_video
    from ...ai.image_context import media_gen_context

    # W246：冻结守卫（整集视频）
    async with get_session_factory()() as _guard_s:
        await ensure_project_writable(_guard_s, drama_id, "视频生成")
    await _probe_libtv_login_if_needed()
    with media_gen_context(drama_id=drama_id, request_key=f"episode_{episode_id[:8]}", kind="video"):
        provider = get_video()
    if provider is None:
        # 未配置视频模型不是失败：video_status 保持 pending_model
        async with get_session_factory()() as s:
            episode = await s.get(DramaEpisode, episode_id)
            if episode is not None:
                episode.video_status = "pending_model"
                await s.commit()
        return {"status": "pending_model"}

    factory = get_session_factory()
    async with factory() as s:
        await check_budget(s, drama_id)
        shots = (await s.execute(
            select(DramaShot).where(DramaShot.episode_id == episode_id).order_by(DramaShot.idx)
        )).scalars().all()
        episode_row = await s.get(DramaEpisode, episode_id)
        project_row = await s.get(DramaProject, drama_id)
        episode_idx = int(getattr(episode_row, "idx", 0) or 0)
        target_duration = int(getattr(project_row, "duration_target_sec", 0) or 0)

    timeout = _timeout_seconds()
    video_dir = Path(settings.DATA_DIR) / "drama" / drama_id / "video"
    video_dir.mkdir(parents=True, exist_ok=True)

    total = len(shots)
    pending = [s for s in shots if not _shot_done(s)]
    counts = {"done": total - len(pending), "ready": total - len(pending),
              "failed": 0, "skipped": 0, "blocked": 0}
    first_frames: dict[str, str] = {}
    first_frame_notes: dict[str, dict] = {}
    progress_lock = asyncio.Lock()

    async def _notify() -> None:
        if progress_cb is None:
            return
        async with progress_lock:
            state = {"step": "video", "done": counts["done"], "total": total,
                     "ready": counts["ready"], "failed": counts["failed"],
                     "skipped": counts["skipped"], "blocked": counts["blocked"],
                     "first_frames": dict(first_frames),
                     "first_frame_notes": dict(first_frame_notes)}
        try:
            await progress_cb(state)
        except Exception as e:  # noqa: BLE001  进度写失败不影响出片
            logger.warning("[drama] 视频进度写入失败: %s: %s", type(e).__name__, e)

    await _notify()
    sem = asyncio.Semaphore(_video_concurrency())

    by_idx = {sh.idx: sh for sh in shots}
    from .shots import load_assets

    asset_map = await load_assets(drama_id)
    # 同场拆段必须串行：后段首帧要取前段成片尾帧，并发会拿到不存在的尾帧
    scene_locks: dict[str, asyncio.Lock] = {}

    async def _run(shot: DramaShot) -> str:
        async with sem:
            lock = scene_locks.setdefault(str(shot.scene_no or f"idx{shot.idx}"), asyncio.Lock())
            async with lock:
                outcome = await _generate_one_shot(
                    provider, shot, drama_id=drama_id, episode_id=episode_id,
                    owner_user_id=owner_user_id, video_dir=video_dir, timeout=timeout,
                    prev_shot=by_idx.get(shot.idx - 1), assets=asset_map,
                    episode_idx=episode_idx,
                    episode_shot_ids={sh.id for sh in shots},
                    first_frame_sink=first_frames,
                    first_frame_note_sink=first_frame_notes,
                )
        counts["done"] += 1
        if outcome in ("ready", "dialogue_warn"):
            counts["ready"] += 1
        elif outcome in ("failed", "dialogue_failed"):
            counts["failed"] += 1
        elif outcome == "blocked":
            counts["blocked"] += 1
        elif outcome == "skipped":
            counts["skipped"] += 1
        await _notify()
        return outcome

    # G3 整集批前自检（只告警）：时长合计 / 多焦点 / 场号 / 链路成环
    from .shots import focus_character_name
    batch_issues = precheck.check_before_batch(
        shots=[
            {"id": sh.id, "idx": sh.idx, "scene_no": sh.scene_no,
             "duration_sec": int(sh.duration_sec or 0),
             "chain_from_shot_id": sh.chain_from_shot_id}
            for sh in shots
        ],
        target_duration_sec=target_duration,
        focus_names=[focus_character_name(sh, asset_map) for sh in shots],
    )
    for item in precheck.warnings_of(batch_issues):
        logger.warning("[drama] 整集视频告警 episode=%s %s: %s",
                       episode_id[:8], item["rule"], item["msg"])
    await _merge_preflight(episode_id, batch_issues)

    results = await asyncio.gather(*[_run(s) for s in pending], return_exceptions=True)
    for item in results:
        if isinstance(item, BaseException):
            # 兜底：_generate_one_shot 内部已捕获，这里只防编排自身异常中断整批
            counts["failed"] += 1
            logger.error("[drama] 视频编排异常: %s: %s", type(item).__name__, item)

    summary = await _reconcile_episode_video(episode_id)
    return {"ready": summary["ready"], "failed": counts["failed"],
            "skipped": counts["skipped"], "total": summary["total"]}


async def generate_shot_video(
    drama_id: str, owner_user_id: int | None, shot_id: int,
) -> dict:
    """单镜补跑（页面「重新生成视频」）：只跑这一镜，再收敛本集状态。

    内部复用 `_generate_one_shot`，因此同样具备「旧任务续跑复用」行为。
    """
    from ...ai.factory import get_video
    from ...ai.image_context import media_gen_context

    # W246：冻结守卫（单镜视频补跑）
    async with get_session_factory()() as _guard_s:
        await ensure_project_writable(_guard_s, drama_id, "视频生成")
    await _probe_libtv_login_if_needed()
    with media_gen_context(drama_id=drama_id, request_key=f"shot_{shot_id}", kind="video"):
        provider = get_video()
    factory = get_session_factory()
    async with factory() as s:
        shot = await s.get(DramaShot, shot_id)
        if shot is None:
            return {"status": "missing"}
        episode_id = shot.episode_id
        episode_row = await s.get(DramaEpisode, episode_id)
        episode_idx = int(getattr(episode_row, "idx", 0) or 0)
        episode_shot_ids = {
            int(x) for x in (await s.execute(
                select(DramaShot.id).where(DramaShot.episode_id == episode_id)
            )).scalars().all()
        }
    if provider is None:
        await _set_video_status(shot_id, "pending_model")
        return {"status": "pending_model"}

    video_dir = Path(settings.DATA_DIR) / "drama" / drama_id / "video"
    video_dir.mkdir(parents=True, exist_ok=True)
    from .shots import load_assets

    asset_map = await load_assets(drama_id)
    async with factory() as s:
        prev = (await s.execute(
            select(DramaShot).where(
                DramaShot.episode_id == episode_id, DramaShot.idx == shot.idx - 1,
            )
        )).scalar_one_or_none()
    try:
        async with factory() as s:
            await check_budget(s, drama_id)
        outcome = await _generate_one_shot(
            provider, shot, drama_id=drama_id, episode_id=episode_id,
            owner_user_id=owner_user_id, video_dir=video_dir,
            timeout=_timeout_seconds(), prev_shot=prev, assets=asset_map,
            episode_idx=episode_idx, episode_shot_ids=episode_shot_ids,
        )
    except Exception as e:  # noqa: BLE001  预算熔断等前置失败也要落到镜头状态
        logger.warning("[drama] 单镜补跑前置失败 shot=%s: %s: %s", shot_id, type(e).__name__, e)
        await _set_video_status(shot_id, "failed", error=f"{type(e).__name__}: {e}")
        outcome = "failed"
    summary = await _reconcile_episode_video(episode_id)
    return {"shot": outcome, **summary}


def _shot_idempotency_key(
    drama_id: str, episode_id: str, shot: DramaShot, *, frame_path_override: str | None = None,
    attempt: int = 0, token: str = "",
) -> str:
    """同 (drama, episode, shot, 首帧内容, 时长) 的重试共用一个幂等键。

    attempt>0 用于台词不达标后的纠正重生成：必须换键，否则网关直接返回旧任务。
    """
    from ...ai.providers.magpie_video import idempotency_key

    # 首帧内容 hash 进键：重出首帧（链式上游变化）后必须换键，否则网关直接返回旧任务，
    # 链式改造会被静默吞掉。
    frame = (frame_path_override if frame_path_override is not None else shot.image_path) or ""
    frame_hash = ""
    if frame.strip():
        try:
            frame_hash = sha256_short(Path(frame).read_bytes())
        except OSError:
            frame_hash = ""
    parts: list = [drama_id, episode_id, shot.id, frame,
                   int(shot.duration_sec or 5), frame_hash]
    if token:
        parts.append(f"manual-retry-{token}")
    if attempt:
        parts.append(f"dialogue-retry-{attempt}")
    return idempotency_key(*parts)


async def _poll_until_done(provider, task_id: str, timeout: int) -> dict:
    """指数退避轮询：起始 DRAMA_VIDEO_POLL_INTERVAL_SEC（默认 10s），封顶 30s。

    返回 ready / failed / gone；轮询报 4xx / 任务不存在时返回 gone（供续跑逻辑重新提交）。
    单次网络抖动不致命，继续退避重试直到终态或超时。

    W207：结果带 `source`（`provider` = 上游明确终态 / `timeout` = 我们单方面放弃），
    记账用它区分「平台确认失败（可退积分）」与「超时未确认（不写退款证据）」。
    """
    deadline = time.monotonic() + timeout
    interval = _poll_start_seconds()
    result: dict = {"status": "pending"}
    while time.monotonic() < deadline:
        await asyncio.sleep(min(interval, max(0.0, deadline - time.monotonic())))
        try:
            result = await provider.poll(task_id)
        except Exception as e:  # noqa: BLE001
            if _is_task_gone(e):
                return {"status": "gone", "error": str(e)[:500], "source": "provider"}
            logger.info("[drama] 视频轮询暂时失败 task=%s: %s: %s",
                        task_id, type(e).__name__, e)
            result = {"status": "rendering"}
        if result.get("status") in ("ready", "failed", "gone"):
            result = dict(result)
            result.setdefault("source", "provider")
            return result
        interval = min(_POLL_MAX_SECONDS, interval * 2)
    return {"status": "failed", "source": "timeout",
            "error": f"视频轮询超时（>{timeout}s）"}


async def _fetch_video(provider, task_id: str, video_dir: Path, shot: DramaShot) -> str:
    """取回 MP4 落本地；provider 不支持 download 或取回失败时返回空串（调用方回退远端 URL）。

    实测 CLI download 会偶发失败（同一画布节点过一会儿重下即可成功），因此重试几次再放弃。
    """
    downloader = getattr(provider, "download", None)
    if not callable(downloader):
        return ""
    last_error = ""
    for attempt in range(_FETCH_ATTEMPTS):
        try:
            return await downloader(task_id, str(video_dir), filename=f"shot_{shot.id}.mp4")
        except Exception as e:  # noqa: BLE001
            last_error = f"{type(e).__name__}: {e}"
            logger.warning("[drama] 视频取回失败（第 %s/%s 次）shot=%s: %s",
                           attempt + 1, _FETCH_ATTEMPTS, shot.id, last_error)
            if attempt < _FETCH_ATTEMPTS - 1:
                await asyncio.sleep(_FETCH_RETRY_DELAY_SECONDS * (attempt + 1))
    logger.warning("[drama] 视频取回最终失败，保留远端链接 shot=%s: %s", shot.id, last_error)
    return ""


async def _video_model_and_bill(shot: DramaShot):
    """视频成本：三个媒体调用点共用 `estimate_generation_cost`（W150）。

    - magpie/opendesign：按 `video_per_sec_by_model`/全局 `video_per_sec` 记 CNY；
    - libtv：按积分单价（key 带分辨率，如 `libtv:HappyWan@480P`）记 credits；
      汇率未配置时 CNY 记 0 且 `cny_unknown=1`，不冒充免费。
    """
    seconds = int(shot.duration_sec or 5)
    provider = str(getattr(settings, "DRAMA_VIDEO_PROVIDER", "magpie") or "magpie").lower()
    if provider == "libtv":
        model = f"libtv:{getattr(settings, 'LIBTV_VIDEO_MODEL', 'video')}"
        resolution = str(getattr(settings, "LIBTV_VIDEO_RESOLUTION", "") or "480P")
        bill = estimate_generation_cost(
            "video", model, provider="libtv", seconds=seconds,
            credit_key=f"{model}@{resolution.strip().upper()}",
        )
    else:
        model = settings.DRAMA_VIDEO_MODEL or "video"
        bill = estimate_generation_cost("video", model, provider=provider, seconds=seconds)
    return model, bill


async def _record_video_usage(
    drama_id: str, episode_id: str, owner_user_id: int | None, shot: DramaShot,
    *, attempt: int, output_ok: bool, upstream_status: str | None = None,
    terminal: bool = True, quality_ok: bool | None = None, bill=None,
    reason: str = "",
) -> None:
    """W207：视频生成三态记账（成功与失败都写一行）。

    写库失败只 warning——不能因为账本写不进去就吞掉「这一镜已出片/已失败」的结论；
    SQLite 并发写 `database is locked` 时仍按原策略指数退避重试。
    """
    model, default_bill = await _video_model_and_bill(shot)
    if bill is None and output_ok:
        bill = default_bill
    seconds = int(shot.duration_sec or 5)
    for retry in range(_DB_RETRIES):
        try:
            async with get_session_factory()() as s:
                await record_media_generation(
                    s, drama_id=drama_id, episode_id=episode_id, stage="video",
                    model=model, kind="video", bill=bill, output_ok=output_ok,
                    upstream_status=upstream_status, quality_ok=quality_ok,
                    terminal=terminal, attempt=attempt, object_type="shot",
                    object_id=str(shot.id), owner_user_id=owner_user_id,
                    calls=1, chars=seconds, reason=reason,
                )
                await s.commit()
            return
        except OperationalError as e:
            if not _is_db_locked(e) or retry >= _DB_RETRIES - 1:
                logger.warning("[drama] 视频记账失败 shot=%s: %s", shot.id, e)
                return
            await asyncio.sleep(0.5 * (2 ** retry))
        except Exception as e:  # noqa: BLE001 - 记账异常不得改变生成结论
            logger.warning("[drama] 视频记账异常 shot=%s: %s: %s",
                           shot.id, type(e).__name__, e)
            return


def _is_db_locked(exc: OperationalError) -> bool:
    text = str(exc).lower()
    return any(marker in text for marker in _DB_LOCK_MARKERS)


async def _set_video_status(shot_id: int, status: str, *, task_id: str | None = None,
                            url: str | None = None, prompt: str | None = None,
                            error: str | None = None,
                            chain_from_shot_id: int | None = None) -> None:
    """写镜头的视频状态；SQLite 并发写遇到 database is locked 时重试（最多 3 次，指数退避）。"""
    factory = get_session_factory()
    for attempt in range(_DB_RETRIES):
        try:
            async with factory() as s:
                shot = await s.get(DramaShot, shot_id)
                if shot is None:
                    return
                shot.video_status = status
                if task_id is not None:
                    shot.video_task_id = task_id
                if url:
                    shot.video_path = url
                if prompt is not None:
                    shot.video_prompt = prompt
                if error is not None:
                    shot.error = error[:500] if error else None
                if chain_from_shot_id is not None:
                    shot.chain_from_shot_id = chain_from_shot_id
                await s.commit()
            return
        except OperationalError as e:
            if not _is_db_locked(e) or attempt >= _DB_RETRIES - 1:
                raise
            logger.info("[drama] 写镜头状态遇到 database is locked，重试（%d/%d）",
                        attempt + 1, _DB_RETRIES)
            await asyncio.sleep(0.5 * (2 ** attempt))
