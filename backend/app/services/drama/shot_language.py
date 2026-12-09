"""镜头语言（W86）：把 GVLM 短镜导演构思确定性编译成场级一镜到底指令。

设计文档：`docs/drama-shot-language-design.md`。

分两层：
- **纯函数编译器**（`compile_scene_language` / `build_legacy_language` / `render_*`）：
  不读 DB、不发请求，测试完全离线；
- **LibTV 调用封装**（`enhance_episode`）：整集一次 GVLM 3.1，畸形时一次 CVLM 5.5 修复，
  任何失败只降级、不抛错，绝不阻断剧本落库。
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from typing import Any

from ...core.config import settings
from .prompts import SHOT_SIZES

logger = logging.getLogger(__name__)

SHOT_SIZE_ORDER = {"特写": 0, "近景": 1, "中景": 2, "全景": 3, "远景": 4}
SIZE_ALIASES = {
    "大全景": "全景", "大远景": "远景", "中近景": "中景", "近特写": "特写",
    "特写镜头": "特写", "近景镜头": "近景", "中景镜头": "中景",
    "全景镜头": "全景", "远景镜头": "远景", "极特写": "特写",
}
SCHEMA_VERSION = 1
PROMPT_VERSION = "w86-shot-language-1"
DEFAULT_MODEL = "GVLM 3.1"
REPAIR_MODEL = "CVLM 5.5"

_SCENE_PREFIX_RE = re.compile(r"场号?\s*(\d+-\d+)\s*[｜|:：]")
_QUOTE_STRIP_RE = re.compile(r"[\s，。！？、；：,.!?;:\"'“”‘’（）()【】\[\]]")


# ---------------------------------------------------------------------------
# 行归一化
# ---------------------------------------------------------------------------

def size_from_text(text: str | None) -> str | None:
    """从 scene_desc 等自由文本里解析景别（先长别名，再枚举）。"""
    raw = str(text or "")
    for alias in sorted(SIZE_ALIASES, key=len, reverse=True):
        if alias in raw:
            return SIZE_ALIASES[alias]
    for size in SHOT_SIZES:
        if size in raw:
            return size
    return None


def normalize_shot_size(value: str | None) -> str | None:
    v = str(value or "").strip()
    if not v:
        return None
    v = SIZE_ALIASES.get(v, v)
    return v if v in SHOT_SIZE_ORDER else None


def _camera_hint_from_text(text: str | None) -> str | None:
    t = str(text or "")
    if any(k in t for k in ("向前推", "推近", "推镜", "push in", "推进")):
        return "push_in"
    if any(k in t for k in ("后拉", "拉远", "pull out", "拉开")):
        return "pull_out"
    if any(k in t for k in ("横移", "摇", "pan", "tilt")):
        return "pan"
    if any(k in t for k in ("固定", "静止", "static")):
        return "static"
    return None


def _scene_no_of(row: dict) -> str | None:
    for key in ("sceneNo", "scene_no", "scene"):
        val = str(row.get(key) or "").strip()
        if re.match(r"^\d+-\d+$", val):
            return val
    desc = str(row.get("plotDescription") or row.get("scene_desc") or "")
    m = _SCENE_PREFIX_RE.search(desc)
    if m:
        return m.group(1)
    return None


def normalize_libtv_rows(rows: list[Any] | None) -> dict:
    """把 GVLM 的 `data.rows` 归一化为 {scene_no: [row...]}，非法行记 warning。"""
    out: dict[str, list[dict]] = {}
    warnings: list[str] = []
    for i, raw in enumerate(rows or [], 1):
        if not isinstance(raw, dict):
            warnings.append(f"第{i}行不是对象，已忽略")
            continue
        scene_no = _scene_no_of(raw)
        if not scene_no:
            warnings.append(f"第{i}行缺场号（plotDescription 需以「场号X-Y｜」开头），已忽略")
            continue
        size = normalize_shot_size(raw.get("shotSize") or raw.get("shot_size"))
        try:
            dur = float(raw.get("durationSeconds") or raw.get("duration_sec") or 0)
        except (TypeError, ValueError):
            dur = 0.0
        row = {
            "shot_number": int(raw.get("shotNumber") or i),
            "scene_no": scene_no,
            "shot_size": size,
            "duration_sec": max(0.2, dur),
            "plot": str(raw.get("plotDescription") or "").strip(),
            "action": str(raw.get("characterAction") or "").strip(),
            "emotion": str(raw.get("emotion") or "").strip(),
            "lighting": str(raw.get("lightingAndAtmosphere") or "").strip(),
            "audio": str(raw.get("audioEffects") or "").strip(),
            "scene_tags": raw.get("sceneTags") or [],
            "dialogue": str(raw.get("dialogue") or "").strip(),
            "camera_hint": _camera_hint_from_text(
                raw.get("videoMotionPrompt") or raw.get("cameraMove") or ""
            ),
            "image_prompt": str(raw.get("imageGenerationPrompt") or "").strip(),
            "video_prompt": str(raw.get("videoMotionPrompt") or "").strip(),
        }
        if size is None and (raw.get("shotSize") or "").strip():
            warnings.append(
                f"第{i}行景别非法：{raw.get('shotSize')}，已忽略该行景别"
            )
        out.setdefault(scene_no, []).append(row)
    return {"scenes": out, "warnings": warnings}


# ---------------------------------------------------------------------------
# 编译
# ---------------------------------------------------------------------------

def _as_lines(db_lines: list[Any] | None) -> list[dict]:
    out: list[dict] = []
    for ln in db_lines or []:
        if isinstance(ln, dict):
            out.append({
                "text": str(ln.get("text") or ""),
                "speaker_asset_id": int(ln.get("speaker_asset_id") or 0),
                "emotion": str(ln.get("emotion") or ""),
            })
        else:
            out.append({
                "text": str(getattr(ln, "text", "") or ""),
                "speaker_asset_id": int(getattr(ln, "speaker_asset_id", 0) or 0),
                "emotion": str(getattr(ln, "emotion", "") or ""),
            })
    return out


def _weighted_dominant(items: list[tuple[str, float]]) -> str:
    weights: dict[str, float] = {}
    for text, w in items:
        if text:
            weights[text] = weights.get(text, 0.0) + max(0.1, w)
    if not weights:
        return ""
    return max(weights, key=weights.get)


def _boundaries(rows: list[dict], duration_sec: int) -> list[tuple[int, int]]:
    total = sum(max(0.2, float(r.get("duration_sec") or 0)) for r in rows)
    durations = [max(0.2, float(r.get("duration_sec") or 0)) for r in rows]
    if total <= 0:
        durations = [duration_sec / max(1, len(rows))] * len(rows)
        total = sum(durations)
    scale = float(duration_sec) / total
    bounds: list[tuple[int, int]] = []
    acc = 0.0
    for d in durations:
        start = int(round(acc * scale))
        acc += d
        end = int(round(acc * scale))
        bounds.append((start, max(start + 1, end)))
    bounds[-1] = (bounds[-1][0], duration_sec)
    return bounds


def _route_fixed(
    sizes: list[str | None], duration_sec: int, explicit_route: list[dict] | None = None,
) -> tuple[bool, str]:
    if explicit_route:
        return True, str(explicit_route[0].get("shotSize") or "")
    valid = [s for s in sizes if s]
    if not valid:
        return True, ""
    if len(set(valid)) == 1:
        return True, valid[0]
    changes = [i for i in range(1, len(valid)) if valid[i] != valid[i - 1]]
    direction = 0
    turns = 0
    for i in changes:
        d = SHOT_SIZE_ORDER[valid[i]] - SHOT_SIZE_ORDER[valid[i - 1]]
        d = 1 if d > 0 else -1
        if direction and d != direction:
            turns += 1
        direction = d
    if turns >= 1:
        return True, _weighted_dominant([(s, duration_sec / len(valid)) for s in valid])
    if len(changes) > 2:
        return True, valid[0]
    return False, ""


def _build_route(
    rows: list[dict], duration_sec: int, sizes: list[str | None],
) -> list[dict]:
    valid_idx = [i for i, s in enumerate(sizes) if s]
    if not valid_idx:
        return []
    first = sizes[valid_idx[0]]
    last = sizes[valid_idx[-1]]
    assert first and last
    d = SHOT_SIZE_ORDER[last] - SHOT_SIZE_ORDER[first]
    if d == 0:
        return [{"startSec": 0, "endSec": duration_sec, "shotSize": first,
                 "purpose": "固定景别"}]
    step = 1 if d > 0 else -1
    targets = [first]
    cur = SHOT_SIZE_ORDER[first]
    while cur != SHOT_SIZE_ORDER[last]:
        cur += step
        inverse = {v: k for k, v in SHOT_SIZE_ORDER.items()}
        targets.append(inverse[cur])
    if len(targets) > 3:
        targets = [targets[0], targets[len(targets) // 2], targets[-1]]
    # 每段至少 3 秒；不够就砍掉中间段
    n = len(targets)
    if n > 1 and duration_sec < 3 * n:
        targets = [targets[0], targets[-1]] if duration_sec >= 6 else [targets[0]]
    weights = []
    for t in targets:
        idxs = [i for i, s in enumerate(sizes) if s == t]
        weights.append(sum(float(rows[i].get("duration_sec") or 1) for i in idxs) or 1.0)
    total_w = sum(weights)
    route: list[dict] = []
    acc = 0.0
    for i, (t, w) in enumerate(zip(targets, weights)):
        start = int(round(acc))
        acc += duration_sec * w / total_w
        end = duration_sec if i == len(targets) - 1 else int(round(acc))
        route.append({
            "startSec": start, "endSec": max(start + 1, end), "shotSize": t,
            "purpose": ("建立空间" if t in ("全景", "远景")
                        else "动作/关系" if t == "中景" else "落情绪"),
        })
    return route


def _dialogue_chars(db_lines: list[dict]) -> int:
    return sum(len(_QUOTE_STRIP_RE.sub("", x.get("text") or "")) for x in db_lines)


def _snap_to_lines(t: int, db_lines: list[dict], duration_sec: int) -> int:
    return max(0, min(duration_sec - 2, int(t)))


def _action_beats(
    rows: list[dict], db_lines: list[dict], duration_sec: int, fixed: bool,
) -> list[dict]:
    candidates = [(i, r) for i, r in enumerate(rows) if str(r.get("action") or "").strip()]
    if not candidates:
        return []
    max_actions = min(3, max(1, duration_sec // 8))
    if _dialogue_chars(db_lines) >= 40 or len(db_lines) >= 2:
        max_actions = min(max_actions, 2)
    if fixed:
        texts = []
        for _, r in candidates:
            text = str(r.get("action") or "").strip()
            if text and text not in texts:
                texts.append(text)
        return [{"startSec": 0, "endSec": duration_sec, "text": "；".join(texts[:3])}] if texts else []

    picked = candidates[:max_actions]
    if len(picked) > max_actions:
        picked = picked[:max_actions]
    beats: list[dict] = []
    bounds = _boundaries(rows, duration_sec)
    for idx, row in picked:
        text = str(row.get("action") or "").strip()
        if not text:
            continue
        start, end = bounds[min(idx, len(bounds) - 1)] if bounds else (0, duration_sec)
        start = _snap_to_lines(start, db_lines, duration_sec)
        end = min(duration_sec - 2, max(start + 3, end))
        if beats and start < beats[-1]["startSec"]:
            start = beats[-1]["startSec"] + 1
            end = max(start + 3, end)
        beats.append({"startSec": start, "endSec": max(start + 3, end), "text": text})
    if beats:
        beats[-1]["endSec"] = min(duration_sec - 2, beats[-1]["endSec"])
        if beats[-1]["endSec"] <= beats[-1]["startSec"]:
            beats[-1]["endSec"] = min(duration_sec, beats[-1]["startSec"] + 3)
    return beats[:max_actions]


def _dialog_delivery(rows: list[dict], db_lines: list[dict]) -> list[dict]:
    out: list[dict] = []
    for i, line in enumerate(db_lines):
        target = _QUOTE_STRIP_RE.sub("", line.get("text") or "")
        if not target:
            continue
        for row in rows:
            spoken = str(row.get("dialogue") or "").strip()
            if not spoken:
                continue
            if "：" in spoken or ":" in spoken:
                spoken = re.split(r"[:：]", spoken, maxsplit=1)[1]
            if _QUOTE_STRIP_RE.sub("", spoken) == target:
                out.append({"lineIndex": i, "note": row.get("emotion") or "语气自然"})
                break
    return out


def compile_scene_language(
    *, scene_no: str, rows: list[dict] | None, db_lines: list[dict] | None,
    duration_sec: int, camera_hint: str = "static",
    explicit_route: list[dict] | None = None, scene_desc: str = "",
) -> dict:
    """把同场短镜压缩成场级 NormalizedSceneLanguage（纯函数）。"""
    duration = max(1, int(duration_sec or 1))
    lines = _as_lines(db_lines)
    rows = [r for r in (rows or []) if isinstance(r, dict)]
    warnings: list[str] = []

    sizes = [normalize_shot_size(r.get("shot_size")) for r in rows]
    fixed, fixed_size = _route_fixed(sizes, duration, explicit_route)
    if camera_hint == "static" and not explicit_route:
        fixed = True
    if fixed and not fixed_size:
        fixed_size = (
            size_from_text(scene_desc)
            or _weighted_dominant([
                (s, float(rows[i].get("duration_sec") or 1))
                for i, s in enumerate(sizes) if s
            ])
            or "中景"
        )
    if fixed and fixed_size not in SHOT_SIZE_ORDER:
        fixed_size = "中景"

    if explicit_route:
        route = [
            {"startSec": int(x.get("startSec") or 0),
             "endSec": int(x.get("endSec") or duration),
             "shotSize": normalize_shot_size(x.get("shotSize")) or "中景",
             "purpose": str(x.get("purpose") or "")}
            for x in explicit_route
        ]
    elif fixed:
        route = [{"startSec": 0, "endSec": duration, "shotSize": fixed_size,
                  "purpose": "固定景别 · 同一连续表演"}]
    else:
        route = _build_route(rows, duration, sizes)
        if not route:
            fixed = True
            route = [{"startSec": 0, "endSec": duration, "shotSize": fixed_size or "中景",
                      "purpose": "固定景别"}]

    if any(r["endSec"] - r["startSec"] < 3 for r in route) and len(route) > 1:
        fixed = True
        route = [{"startSec": 0, "endSec": duration, "shotSize": route[0]["shotSize"],
                  "purpose": "固定景别"}]

    # 运镜：固定=static；否则只保留推/拉；pan/tilt 需主导
    plan_move = "static"
    phrases = ["全程固定机位，不推不拉", "不切镜", "不换机位"]
    if not fixed:
        first_order = SHOT_SIZE_ORDER[route[0]["shotSize"]]
        last_order = SHOT_SIZE_ORDER[route[-1]["shotSize"]]
        plan_move = "pull_out" if last_order > first_order else "push_in"
        phrases = (
            ["全程一次连续缓慢推近", "不切镜", "不换机位", "无跳切"]
            if plan_move == "push_in" else
            ["全程一次连续缓慢拉远", "不切镜", "不换机位", "无跳切"]
        )
        if camera_hint in ("pan", "tilt", "shake"):
            hints = [r.get("camera_hint") for r in rows if r.get("camera_hint")]
            dominant = _weighted_dominant([
                (r.get("camera_hint") or "", float(r.get("duration_sec") or 1)) for r in rows
            ])
            if dominant == camera_hint and len(hints) * 2 >= len(rows):
                plan_move = camera_hint
                phrases = [f"主运镜：{camera_hint}", "只保留一个主运镜", "不切镜"]

    actions = _action_beats(rows, lines, duration, fixed)
    lighting = _weighted_dominant([
        (str(r.get("lighting") or ""), float(r.get("duration_sec") or 1)) for r in rows
    ])
    light_events: list[dict] = []
    if not fixed and lighting:
        last = str(rows[-1].get("lighting") or "") if rows else ""
        if last and last != lighting and any(k in last for k in ("暗", "亮", "压低")):
            light_events.append({"startSec": max(0, duration - 3), "endSec": duration,
                                 "text": last[:100]})

    audio_items = [
        (str(r.get("audio") or ""), float(r.get("duration_sec") or 1)) for r in rows
    ]
    audio_texts: list[str] = []
    for text, _w in audio_items:
        if text and text not in audio_texts:
            audio_texts.append(text)
    audio_cues: list[dict] = []
    if audio_texts:
        audio_cues.append({"startSec": 0, "endSec": duration, "text": audio_texts[0]})
        for text in audio_texts[1:3]:
            audio_cues.append({"startSec": max(0, duration // 2), "endSec": duration,
                               "text": text})

    tags: list[str] = []
    for r in rows:
        raw_tags = r.get("scene_tags")
        if isinstance(raw_tags, str):
            candidates = [x.strip() for x in re.split(r"[，,、;；]", raw_tags) if x.strip()]
        elif isinstance(raw_tags, list):
            candidates = [str(x).strip() for x in raw_tags if str(x).strip()]
        else:
            candidates = []
        for t in candidates:
            if t not in tags:
                tags.append(t[:20])

    if not rows:
        warnings.append("本场无可用短镜，按旧字段降级编译")
    return {
        "shotSizeRoute": route,
        "characterAction": actions,
        "lightingAndAtmosphere": {"base": lighting, "events": light_events},
        "audioEffects": audio_cues,
        "dialogueDelivery": _dialog_delivery(rows, lines),
        "cameraPlan": {"cameraMove": plan_move, "phrases": phrases},
        "sceneTags": tags[:5],
        "fixedShotSize": fixed,
        "warnings": warnings,
    }


def build_legacy_language(shot: Any) -> dict:
    """旧分镜（无 GVLM/无新字段）从 scene_desc/camera_move/lines 构造最小结果。"""
    def g(name: str, default: Any = "") -> Any:
        if isinstance(shot, dict):
            return shot.get(name, default)
        return getattr(shot, name, default)

    desc = str(g("scene_desc") or "")
    camera = str(g("camera_move") or "static")
    duration = max(1, int(g("duration_sec", 5) or 5))
    lines = _as_lines(g("lines", []) or [])
    size = size_from_text(desc) or "中景"
    fixed = True
    route = [{"startSec": 0, "endSec": duration, "shotSize": size,
              "purpose": "旧数据回退 · 固定景别"}]
    move = "static"
    if camera in ("push_in", "pull_out") and duration >= 8:
        start = "全景" if camera == "push_in" else "近景"
        end = "中景" if camera == "push_in" else "全景"
        route = [
            {"startSec": 0, "endSec": duration // 2, "shotSize": start, "purpose": "建立"},
            {"startSec": duration // 2, "endSec": duration, "shotSize": end, "purpose": "推进"},
        ]
        size = start
        fixed = False
        move = camera
    action = desc[:160]
    return {
        "shotSizeRoute": route,
        "characterAction": ([{"startSec": 0, "endSec": duration, "text": action}]
                            if action else []),
        "lightingAndAtmosphere": {"base": "", "events": []},
        "audioEffects": [],
        "dialogueDelivery": [],
        "cameraPlan": {"cameraMove": move,
                       "phrases": (["全程固定机位，不推不拉", "不切镜", "不换机位"]
                                   if fixed else ["一次连续推进", "不切镜"])},
        "sceneTags": [],
        "fixedShotSize": fixed,
        "warnings": ["legacy"],
    }


# ---------------------------------------------------------------------------
# prompt 渲染
# ---------------------------------------------------------------------------

def _fmt_sec(v: int) -> str:
    return f"{int(v)}秒"


def render_first_frame_parts(normalized: dict) -> dict:
    """首帧只取：首景别 + 首段静态动作 + 光线 base；不含未来变化。"""
    route = normalized.get("shotSizeRoute") or []
    size = str(route[0].get("shotSize") or "") if route else ""
    action = ""
    for beat in normalized.get("characterAction") or []:
        if int(beat.get("startSec") or 0) == 0:
            action = str(beat.get("text") or "").split("；")[0][:80]
            break
    lighting = str((normalized.get("lightingAndAtmosphere") or {}).get("base") or "")
    return {"shot_size": size, "action": action, "lighting": lighting}


def _dialogue_timeline(lines: list[dict], duration_sec: int) -> list[dict]:
    usable = [x for x in lines if str(x.get("text") or "").strip()]
    if not usable:
        return []
    weights = [max(1, len(_QUOTE_STRIP_RE.sub("", x.get("text") or ""))) for x in usable]
    total = sum(weights)
    out: list[dict] = []
    acc = 0.0
    for line, w in zip(usable, weights):
        start = int(round(acc * duration_sec / total))
        acc += w
        end = int(round(acc * duration_sec / total))
        out.append({"startSec": start, "endSec": max(start + 1, end),
                    "text": str(line.get("text") or "")[:60],
                    "speaker_asset_id": int(line.get("speaker_asset_id") or 0)})
    return out


def render_video_parts(normalized: dict, db_lines: list[dict] | None,
                       duration_sec: int) -> dict:
    route = normalized.get("shotSizeRoute") or []
    route_text = " → ".join(
        f"{_fmt_sec(r['startSec'])}–{_fmt_sec(r['endSec'])}{r['shotSize']}"
        f"（{r.get('purpose') or '叙事'}）" for r in route
    )
    plan = normalized.get("cameraPlan") or {}
    actions = "；".join(
        f"{_fmt_sec(b['startSec'])}–{_fmt_sec(b['endSec'])}：{b['text']}"
        for b in normalized.get("characterAction") or []
    )
    light = normalized.get("lightingAndAtmosphere") or {}
    light_text = str(light.get("base") or "")
    if light.get("events"):
        ev = light["events"][0]
        light_text += f"；{_fmt_sec(ev['startSec'])} 后{ev['text']}"
    dialogue = "；".join(
        f"{_fmt_sec(x['startSec'])}–{_fmt_sec(x['endSec'])}「{x['text']}」"
        for x in _dialogue_timeline(_as_lines(db_lines), duration_sec)
    )
    return {
        "shot_size_route": route_text,
        "camera_move": str(plan.get("cameraMove") or "static"),
        "camera_phrases": "、".join(plan.get("phrases") or []),
        "character_action": actions,
        "dialogue_timeline": dialogue,
        "lighting": light_text,
    }


# ---------------------------------------------------------------------------
# LibTV GVLM / CVLM 调用封装
# ---------------------------------------------------------------------------

def _request_hash(prompt: str, model: str) -> str:
    raw = f"{prompt}|{model}|{PROMPT_VERSION}|{SCHEMA_VERSION}"
    return "sha256:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()


def build_director_prompt(
    project: Any, episode_idx: int, title: str, scenes: list[Any], shots: list[Any],
) -> str:
    """整集一次导演增强 prompt：要求每行 plotDescription 带「场号X-Y｜」前缀。"""
    blocks: list[str] = []
    for block in scenes:
        no = str(getattr(block, "scene_no", "") or "")
        members = [s for s in shots if str(getattr(s, "scene_no", "") or "") == no]
        dur = sum(int(getattr(m, "duration_sec", 5) or 5) for m in members)
        contents = str(getattr(block, "content", "") or "")
        detail = "\n".join(
            f"  镜{int(getattr(m, 'idx', 0) or 0)}｜{int(getattr(m, 'duration_sec', 5) or 5)}秒｜"
            f"{getattr(m, 'camera_move', 'static')}｜{getattr(m, 'emotion', 'calm')}｜"
            f"{str(getattr(m, 'scene_desc', '') or '')[:120]}"
            for m in members
        )
        lines: list[str] = []
        for m in members:
            for ln in (getattr(m, "lines", None) or []):
                text = ln.get("text") if isinstance(ln, dict) else getattr(ln, "text", "")
                if text:
                    lines.append(str(text))
        blocks.append(
            f"场号 {no}｜时长 {dur} 秒｜场景正文：{contents}\n现有短镜：\n{detail}\n"
            f"权威台词：{'；'.join(lines) if lines else '（无）'}"
        )
    return f"""你是漫剧分镜导演。为《{project.title or ''}》第 {episode_idx} 集
《{title or ''}》做整集镜头语言设计（共 {len(scenes)} 场）。

输出要求（每行一个短镜，宁可少而准）：
- 每行 plotDescription 必须以「场号X-Y｜」开头（X-Y 用我给的场号），否则该行作废；
- 字段：shotSize（特写/近景/中景/全景/远景）、durationSeconds、plotDescription、
  characterAction、emotion、lightingAndAtmosphere、audioEffects、dialogue。
- 同场最终是一镜到底：不得写跳切、反打、换机位；短镜只是导演构思。
- 同场只给一条景别路线；允许全程固定中景/近景。需要建立空间的场（如金銮殿大全景开场）
  可以给「全景→中景→近景」的连续推近；单角色台词/微表情场（如皇帝端坐）
  必须全程固定中景、不推镜，哪怕你想先给全景建立也不采用。
- 同场光线方向/色温不变；音效每场最多一个持续底 + 一个事件。
- 每场 2–4 个短镜；18 秒场最多 2 个主动作节拍，动作要合并，不要逐句罗列。
- dialogue 只作台词语气参考，不得改写我给的权威台词。

{chr(10).join(blocks)}
"""


async def _call_script_node(model: str, prompt: str, drama_id: str) -> dict:
    from ...ai.providers.libtv_cli import (
        ensure_project_uuid, new_node_name, run_libtv,
    )

    project_uuid = await ensure_project_uuid(drama_id)
    name = new_node_name("ab_lang", drama_id, model.replace(" ", "")[:8])
    timeout = float(getattr(settings, "DRAMA_SHOT_LANGUAGE_TIMEOUT_SECONDS", 180) or 180)
    await run_libtv(
        ["node", "create", name, "-t", "script", "-p", project_uuid,
         "-s", f"model={model}", "--prompt", prompt, "--run"],
        timeout=timeout,
    )
    out = await run_libtv(["node", name, "-p", project_uuid], timeout=90)
    data = json.loads(out)
    payload = data.get("data") or {}
    rows = payload.get("rows")
    task = payload.get("taskInfo") or {}
    return {
        "rows": rows if isinstance(rows, list) else [],
        "task_id": str(task.get("taskId") or ""),
        "credits": task.get("credits"),
        "node_name": name,
    }


async def _cached_director(episode_id: str | None, request_hash: str) -> dict | None:
    if not episode_id:
        return None
    try:
        from sqlalchemy import select

        from ...db.models import DramaShot
        from ...db.session import get_session_factory

        async with get_session_factory()() as s:
            rows = (await s.execute(
                select(DramaShot).where(DramaShot.episode_id == episode_id)
            )).scalars().all()
        cache: dict[str, dict] = {}
        for row in rows:
            try:
                payload = json.loads(row.shot_language_json or "{}")
            except (ValueError, TypeError):
                continue
            if payload.get("requestHash") != request_hash:
                continue
            scene_no = str(row.scene_no or "")
            normalized = payload.get("normalized")
            if scene_no and isinstance(normalized, dict):
                cache[scene_no] = normalized
        return cache or None
    except Exception:  # noqa: BLE001
        return None


async def enhance_episode(
    project: Any, episode_id: str | None, episode_idx: int, title: str,
    scenes: list[Any], shots: list[Any],
) -> dict:
    """整集一次 GVLM；畸形时一次 CVLM 修复；任何失败返回 {}（调用方走 legacy）。"""
    if not bool(getattr(settings, "DRAMA_SHOT_LANGUAGE_ENABLED", True)):
        return {}
    prompt = build_director_prompt(project, episode_idx, title, scenes, shots)
    model = str(getattr(settings, "DRAMA_SHOT_LANGUAGE_MODEL", DEFAULT_MODEL) or DEFAULT_MODEL)
    req_hash = _request_hash(prompt, model)
    cached = await _cached_director(episode_id, req_hash)
    if cached:
        logger.info("[drama] 镜头语言命中缓存 episode=%s", (episode_id or "")[:8])
        return {
            s: {"normalized": n, "rows": [], "source": {
                "provider": "libtv", "model": model, "status": "cached",
                "elapsedMs": 0, "credits": None, "fallbackReason": "",
            }, "requestHash": req_hash}
            for s, n in cached.items()
        }

    import time

    started = time.monotonic()
    source = {"provider": "libtv", "model": model, "status": "fallback",
              "elapsedMs": 0, "credits": None, "fallbackReason": ""}
    try:
        first = await _call_script_node(model, prompt, project.id)
        raw_rows = list(first["rows"] or [])
        norm = normalize_libtv_rows(first["rows"])
        valid_scenes = set(norm["scenes"])
        wanted = {str(getattr(b, "scene_no", "") or "") for b in scenes}
        if not norm["scenes"] or len(valid_scenes & wanted) < max(1, len(wanted) // 2):
            repair_model = str(getattr(
                settings, "DRAMA_SHOT_LANGUAGE_REPAIR_MODEL", REPAIR_MODEL))
            repair_prompt = (
                "下面是一张分镜表 JSON。请只修复格式，不改剧情：每一行必须包含 "
                "plotDescription（以「场号X-Y｜」开头）、shotSize、durationSeconds、"
                "characterAction、lightingAndAtmosphere、audioEffects、emotion。"
                f"\n原始数据：\n{json.dumps(first['rows'], ensure_ascii=False)[:12000]}"
            )
            repaired = await _call_script_node(repair_model, repair_prompt, project.id)
            norm = normalize_libtv_rows(repaired["rows"])
            raw_rows.extend(repaired["rows"] or [])
            source["repairModel"] = repair_model
            valid_scenes = set(norm["scenes"])

        by_scene: dict[str, list] = norm["scenes"]
        if not by_scene:
            source["elapsedMs"] = int((time.monotonic() - started) * 1000)
            source["fallbackReason"] = "GVLM/CVLM 均未返回可用场行"
            logger.warning("[drama] 镜头语言无可用场，降级主剧本")
            return {}
        result: dict[str, dict] = {}
        for block in scenes:
            no = str(getattr(block, "scene_no", "") or "")
            rows = by_scene.get(no) or []
            members = [s for s in shots if str(getattr(s, "scene_no", "") or "") == no]
            dur = sum(int(getattr(m, "duration_sec", 5) or 5) for m in members)
            lines = [ln for m in members for ln in (getattr(m, "lines", None) or [])]
            camera = next(
                (str(getattr(m, "camera_move", "static") or "static") for m in members
                 if str(getattr(m, "camera_move", "static") or "static") != "static"),
                "static",
            )
            normalized = compile_scene_language(
                scene_no=no, rows=rows, db_lines=lines, duration_sec=max(1, dur),
                camera_hint=camera, scene_desc=str(getattr(block, "content", "") or ""),
            ) if rows else build_legacy_language({
                "scene_desc": str(getattr(block, "content", "") or ""),
                "camera_move": camera, "duration_sec": dur, "lines": lines,
            })
            scene_raw = [
                r for r in raw_rows if isinstance(r, dict) and _scene_no_of(r) == no
            ]
            result[no] = {
                "normalized": normalized,
                "rows": rows,
                "raw": scene_raw or [r for r in raw_rows if isinstance(r, dict)],
                "source": dict(source),
                "requestHash": req_hash,
                "warnings": norm["warnings"],
            }
        source["status"] = "success" if result and all(
            v["rows"] for v in result.values()
        ) else "partial"
        source["elapsedMs"] = int((time.monotonic() - started) * 1000)
        source["credits"] = first.get("credits")
        for entry in result.values():
            entry["source"] = dict(source)
        logger.info("[drama] 镜头语言完成 episode=%s status=%s scenes=%d",
                    (episode_id or "")[:8], source["status"], len(result))
        return result
    except Exception as e:  # noqa: BLE001  导演增强永不阻断剧本
        source["elapsedMs"] = int((time.monotonic() - started) * 1000)
        source["fallbackReason"] = f"{type(e).__name__}: {e}"[:300]
        logger.warning("[drama] 镜头语言失败，降级使用主剧本: %s: %s",
                       type(e).__name__, e)
        return {}

# ---------------------------------------------------------------------------
# 拆段切片：同场 35s→30s+5s 时，每段只保留自己时间窗口内的动作/锚点
# ---------------------------------------------------------------------------

def _overlap(item: dict, start: int, end: int) -> tuple[int, int] | None:
    a = max(int(item.get("startSec") or 0), start)
    b = min(int(item.get("endSec") or 0), end)
    if b <= a:
        return None
    return a - start, b - start


def slice_language(
    normalized: dict, start: int, end: int, *,
    line_offset: int = 0, part_line_count: int | None = None,
    is_first_part: bool = True,
) -> dict:
    """把整场编译结果裁到 [start,end) 窗口，时间锚点重基到段内。

    拆段后每段只保留窗口内的景别/动作/音效；窗口内没有动作时，非首段写
    「延续前段动作」，避免把整场动作复制到 5 秒段里。
    """
    start = max(0, int(start))
    end = max(start + 1, int(end))
    duration = end - start
    out = {k: v for k, v in normalized.items() if k not in (
        "shotSizeRoute", "characterAction", "audioEffects",
        "lightingAndAtmosphere", "dialogueDelivery",
    )}

    route: list[dict] = []
    for seg in normalized.get("shotSizeRoute") or []:
        win = _overlap(seg, start, end)
        if win is None:
            continue
        route.append({
            "startSec": win[0], "endSec": win[1],
            "shotSize": seg.get("shotSize") or "中景",
            "purpose": seg.get("purpose") or "",
        })
    if not route:
        # 窗口落在原路线之外：取离窗口最近的景别，固定成本段
        segs = normalized.get("shotSizeRoute") or []
        nearest = segs[-1] if segs else {}
        route = [{"startSec": 0, "endSec": duration,
                  "shotSize": nearest.get("shotSize") or "中景",
                  "purpose": "延续前段景别"}]
    if route[0]["startSec"] > 0:
        route[0]["startSec"] = 0
    route[-1]["endSec"] = duration
    out["shotSizeRoute"] = route

    actions: list[dict] = []
    for beat in normalized.get("characterAction") or []:
        win = _overlap(beat, start, end)
        if win is None:
            continue
        actions.append({"startSec": win[0], "endSec": win[1],
                        "text": str(beat.get("text") or "")})
    if not actions and not is_first_part:
        actions = [{"startSec": 0, "endSec": duration, "text": "延续前段动作"}]
    out["characterAction"] = actions

    audio: list[dict] = []
    for cue in normalized.get("audioEffects") or []:
        win = _overlap(cue, start, end)
        if win is None:
            continue
        audio.append({"startSec": win[0], "endSec": win[1],
                      "text": str(cue.get("text") or "")})
    out["audioEffects"] = audio

    light = dict(normalized.get("lightingAndAtmosphere") or {"base": "", "events": []})
    events: list[dict] = []
    for ev in light.get("events") or []:
        win = _overlap(ev, start, end)
        if win is None:
            continue
        events.append({"startSec": win[0], "endSec": win[1],
                       "text": str(ev.get("text") or "")})
    light["events"] = events
    out["lightingAndAtmosphere"] = light

    delivery: list[dict] = []
    limit = (line_offset + (part_line_count or 0)) if part_line_count is not None else None
    for item in normalized.get("dialogueDelivery") or []:
        idx = int(item.get("lineIndex") or 0)
        if idx < line_offset or (limit is not None and idx >= limit):
            continue
        delivery.append({"lineIndex": idx - line_offset,
                         "note": str(item.get("note") or "")})
    out["dialogueDelivery"] = delivery
    out["warnings"] = list(normalized.get("warnings") or []) + (
        ["sliced"] if start > 0 else []
    )
    return out
