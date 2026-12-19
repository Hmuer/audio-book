"""W361：确定性后处理（时长归一 / 对白轮次重排 / 机位兜底）。

设计边界（Chief 2026-12-19 拍板 A 方案）：
- **不动台词文本、不删句、不改镜数**；只改「台词在时间轴上的位置」「单镜时长」
  与（兜底时）一镜的机位。
- 对轮次无效的「切场」不做：全局 30 秒滑动窗口与 `scene_no` 无关，切场还制造
  「场号不在 `scenes_json` 场列表里」的脏数据。
- 幂等：已合规的行原样返回（同一对象、零变更）。
- 修不动时**诚实返回** `unfixable_dialogue_budget`，由调用方转成 L0 让模型删句。

时间轴口径与 `precheck.dialogue_events()` 完全一致（每条台词占本镜时长均分，
speaker 变更算一轮），避免闸门与修补两套算法。

W362：重排目标镜**必须含该台词的说话人**（`asset_ids` / 场次声明角色 / staging
参与者）。同场优先、跨场次之；找不到可用目标就判不可修（`no_target_shot_for_speaker`），
绝不把台词挪到看不到说话人的镜头里——那会变成「看到 B 的脸、听到 A 的声音」。
"""
from __future__ import annotations

import copy
import dataclasses
import logging
import math

from ...core.config import settings
from . import precheck

logger = logging.getLogger(__name__)

#: 每 90 秒的台词句数上限（与 SCRIPT_PROMPT 规则 14 一致）
MAX_LINES_PER_90S = 8
#: 一轮重排最多尝试次数（只往后挪，单调，必然收敛）
_MAX_PASSES = 60
#: W371：句数不足时**拆句**（同说话人按标点拆两句）——可拆的最小句长与拆出每段下限
LINE_SPLIT_MIN_CHARS = 18
LINE_SPLIT_MIN_PART = 6
#: 一集最多拆几句（防止把整集拆成碎片；拆句只补到下限，不会超）
MAX_LINE_SPLITS_PER_EPISODE = 12
#: 可切分的标点（按这些字符把长句拆成两段，标点留在前一段）
_SPLIT_PUNCT = "，；、…：。！？"



@dataclasses.dataclass
class PostfixOutcome:
    rows: list
    notes: list[dict] = dataclasses.field(default_factory=list)
    unfixable: dict | None = None


def _dur(row) -> int:
    return max(1, int(getattr(row, "duration_sec", 5) or 5))


def _lines(row) -> list:
    return list(getattr(row, "lines", None) or [])


def _spk(line) -> int:
    if isinstance(line, dict):
        return int(line.get("speaker_asset_id") or 0)
    return int(getattr(line, "speaker_asset_id", 0) or 0)


def _chars(lines) -> int:
    total = 0
    for line in lines:
        text = line.get("text", "") if isinstance(line, dict) else getattr(line, "text", "")
        total += len("".join(str(text or "").split()))
    return total


def _get(row, name, default=None):
    if isinstance(row, dict):
        return row.get(name, default)
    return getattr(row, name, default)


def _scene_no(row) -> str:
    return str(_get(row, "scene_no", "") or "")


def _scene_asset_id(row):
    val = _get(row, "scene_asset_id", None)
    try:
        return int(val) if val is not None else None
    except (TypeError, ValueError):
        return None


def _int_set(values) -> set[int]:
    out: set[int] = set()
    for val in values or []:
        try:
            out.add(int(val))
        except (TypeError, ValueError):
            continue
    return out


def _asset_ids(row) -> set[int]:
    return _int_set(_get(row, "asset_ids", None))


def _participant_ids(row) -> set[int]:
    """staging.participants 里的出场角色（W123 站位/朝向的顶层投影）。"""
    staging = _get(row, "staging", None)
    if not isinstance(staging, dict):
        return set()
    ids: set[int] = set()
    for item in staging.get("participants") or []:
        if isinstance(item, dict):
            ids |= _int_set([item.get("assetId")])
    return ids


def _present_ids(row, scene_chars, scene_char_by_asset) -> set[int]:
    """本镜「画面里有哪些人」：asset_ids ∪ staging 参与者 ∪ 所属场声明角色。

    与 `script.speaker_binding_warnings` 的既有口径一致（本镜资产 + 场次角色），
    再并入 staging 参与者，避免同一套「谁在画面里」出现两种说法。
    """
    ids = _asset_ids(row) | _participant_ids(row)
    no = _scene_no(row)
    if no and scene_chars:
        ids |= set(scene_chars.get(no) or set())
    sid = _scene_asset_id(row)
    if sid is not None and scene_char_by_asset:
        ids |= set(scene_char_by_asset.get(sid) or set())
    return ids


def scene_character_maps(scenes):
    """从 `ScriptResult.scenes` 取「场号 → 角色 id」与「场景资产 → 角色 id」。"""
    by_no: dict[str, set[int]] = {}
    by_asset: dict[int, set[int]] = {}
    for block in scenes or []:
        chars = _int_set(_get(block, "characters", None))
        no = str(_get(block, "scene_no", "") or "")
        if no:
            by_no.setdefault(no, set()).update(chars)
        sid = _scene_asset_id(block)
        if sid is not None:
            by_asset.setdefault(sid, set()).update(chars)
    return by_no, by_asset


def _clone_rows(rows) -> list:
    out = []
    for row in rows:
        if dataclasses.is_dataclass(row) and not isinstance(row, type):
            out.append(dataclasses.replace(row, lines=list(_lines(row))))
        else:
            new = copy.copy(row)
            new.lines = list(_lines(row))
            out.append(new)
    return out


def _set_duration(row, duration: int):
    if dataclasses.is_dataclass(row) and not isinstance(row, type):
        return dataclasses.replace(row, duration_sec=duration)
    new = copy.copy(row)  # 永不就地改写调用方传入的行
    new.duration_sec = duration
    return new


def _max_shot_seconds() -> int:
    return max(1, int(getattr(settings, "DRAMA_SCENE_MAX_SECONDS", 30) or 30))


# --------------------------------------------------------------------------- #
# 1) 时长归一
# --------------------------------------------------------------------------- #
def _normalize_duration(rows, target_sec: int):
    """总时长偏离 ±5% 时按比例均摊，镜数不变、单镜不超过模型上限。"""
    if not rows or target_sec <= 0:
        return rows, None
    durations = [_dur(r) for r in rows]
    total = sum(durations)
    if total <= 0 or abs(total - target_sec) / float(target_sec) <= precheck.DURATION_SUM_TOLERANCE:
        return rows, None
    if len(rows) > target_sec:  # 每镜至少 1 秒，无法归一到目标
        return rows, None
    cap = _max_shot_seconds()
    raw = [d * target_sec / float(total) for d in durations]
    ints = [max(1, min(cap, int(math.floor(x)))) for x in raw]
    remaining = target_sec - sum(ints)
    while remaining > 0:
        cand = [i for i in range(len(ints)) if ints[i] < cap]
        if not cand:
            break
        cand.sort(key=lambda i: -(raw[i] - ints[i]))
        ints[cand[0]] += 1
        remaining -= 1
    while remaining < 0:
        cand = [i for i in range(len(ints)) if ints[i] > 1]
        if not cand:
            break
        cand.sort(key=lambda i: (raw[i] - ints[i]))
        ints[cand[0]] -= 1
        remaining += 1
    if sum(ints) != target_sec:
        return rows, None

    out = _clone_rows(rows)
    for i, row in enumerate(out):
        out[i] = _set_duration(row, ints[i])
    note = {"kind": "duration_normalized", "from": total, "to": target_sec,
            "durations": ints}
    logger.warning("[drama] 时长归一 %s → %d 秒（按比例，镜数不变）", total, target_sec)
    return out, note


# --------------------------------------------------------------------------- #
# 2) 轮次重排（只往后挪台词，文本/镜数/单镜时长不变）
# --------------------------------------------------------------------------- #
def _shot_starts(rows) -> list[float]:
    starts, t = [], 0.0
    for row in rows:
        starts.append(t)
        t += _dur(row)
    return starts


def _window_tail_plan(rows, win_start: float):
    """找出最坏窗口里「从第 4 轮开始」的台词，返回 [(shot_idx0, line_idx0, line)]。

    事件携带原始 line 下标，移动只动这些下标，保证顺序与文本都不变。
    """
    events, _total = precheck.dialogue_events(rows)
    win_end = win_start + 30.0
    inside = [e for e in events if e[1] > win_start and e[0] < win_end]
    if not inside:
        return []
    rounds, prev, cut = 0, None, None
    for e in inside:
        if e[2] != prev:
            rounds += 1
            prev = e[2]
            if rounds == precheck.DIALOGUE_ROUNDS_PER_30S + 1 and cut is None:
                cut = e
    if cut is None:
        return []
    tail = [e for e in inside if (e[0], e[4]) >= (cut[0], cut[4])]
    plan = []
    for _start, _end, _spk_id, shot_no, line_idx in tail:
        lines = _lines(rows[shot_no - 1])
        if line_idx < len(lines):
            plan.append((shot_no - 1, line_idx, lines[line_idx]))
    return plan


def _pick_target(rows, starts, dest_chars, present, shot_i: int, line, win_end: float):
    """挑一个「窗口之后、源镜之后、含说话人、还有字数余量」的目标镜。

    同场（`scene_no` 相同）优先，跨场但含说话人允许；没有含说话人的目标时返回
    `no_target_shot_for_speaker`——**不许**硬挪，也不许临时给目标镜加角色。
    窗口之后已无镜头时返回 `no_target_shot_after_window`：那是台词总量超上限，
    与「角色不在后续镜头里」必须分开报，不能混成一句话。
    """
    spk = _spk(line)
    need = _chars([line])
    cap_ratio = precheck.MAX_LINE_CHARS_PER_SECOND
    later = [d for d in range(shot_i + 1, len(rows)) if starts[d] >= win_end]
    if not later:
        return None, "no_target_shot_after_window"
    candidates = [d for d in later if not spk or spk in present[d]]
    if not candidates:
        return None, ("no_target_shot_for_speaker" if spk else "no_target_shot")
    usable = [d for d in candidates
              if dest_chars[d] + need <= _dur(rows[d]) * cap_ratio]
    if not usable:
        return None, "no_target_capacity"
    src_scene = _scene_no(rows[shot_i])
    usable.sort(key=lambda d: (0 if src_scene and _scene_no(rows[d]) == src_scene else 1, d))
    return usable[0], None


def _move_window_tail(rows, win_start: float, present: list[set[int]]) -> dict:
    """把最坏窗口超出的整段台词挪到窗口之后**含说话人**的镜头。

    返回 `{"ok": True, "info": ..., "rows": [...]}` 或
    `{"ok": False, "reason": ...}`；失败时**一句都不挪**（同一窗口整体回滚）。
    """
    plan = _window_tail_plan(rows, win_start)
    if not plan:
        return {"ok": False, "reason": "rounds_remain"}
    starts = _shot_starts(rows)
    win_end = win_start + 30.0
    by_shot: dict[int, list[tuple[int, object]]] = {}
    for shot_i, line_i, line in plan:
        by_shot.setdefault(shot_i, []).append((line_i, line))

    # 先算出「移走之后」每个镜的剩余台词与字数，再按容量把尾巴装到窗口之后的镜头。
    remove: dict[int, set[int]] = {}
    for shot_i, line_i, _line in plan:
        remove.setdefault(shot_i, set()).add(line_i)
    remaining: dict[int, list] = {}
    for i, row in enumerate(rows):
        lines = _lines(row)
        remaining[i] = [x for j, x in enumerate(lines) if j not in remove.get(i, set())]
    dest_lines: dict[int, list] = {}
    dest_chars: dict[int, int] = {i: _chars(v) for i, v in remaining.items()}
    cross_moves: list[dict] = []
    for shot_i in sorted(by_shot):
        for _line_i, line in by_shot[shot_i]:
            dest, reason = _pick_target(
                rows, starts, dest_chars, present, shot_i, line, win_end,
            )
            if dest is None:
                return {"ok": False, "reason": reason or "rounds_remain"}
            dest_lines.setdefault(dest, []).append(line)
            dest_chars[dest] += _chars([line])
            spk = _spk(line)
            if spk and _scene_no(rows[dest]) != _scene_no(rows[shot_i]):
                cross_moves.append({
                    "shot": dest + 1,
                    "speaker_asset_id": spk,
                    "from_scene": _scene_no(rows[shot_i]) or None,
                    "to_scene": _scene_no(rows[dest]) or None,
                })

    out = []
    for i, row in enumerate(rows):
        lines = list(remaining[i])
        if i in dest_lines:
            lines = dest_lines[i] + lines
        out.append(_replace_lines(row, lines))
    info = {
        "from": sorted({_scene_no(rows[i]) for i, _, _ in plan}),
        "to": sorted({_scene_no(out[i]) for i in dest_lines}),
        "turns": len(plan),
        "window": [round(win_start, 1), round(win_end, 1)],
        "shots": sorted({i + 1 for i in dest_lines}),
        "source_shots": sorted({i + 1 for i, _, _ in plan}),
        "cross_scene_moves": cross_moves,
    }
    return {"ok": True, "info": info, "rows": out}


def _replace_lines(row, lines):
    if dataclasses.is_dataclass(row) and not isinstance(row, type):
        return dataclasses.replace(row, lines=list(lines))
    new = copy.copy(row)  # 永不就地改写调用方传入的行
    new.lines = list(lines)
    return new


def _line_text_of(line) -> str:
    if isinstance(line, dict):
        return str(line.get("text") or "")
    return str(getattr(line, "text", "") or "")


def _line_clone_with_text(line, text):
    """复制一行台词并换 text（保持说话人/情绪等其它字段不变）。"""
    if isinstance(line, dict):
        new = dict(line)
        new["text"] = text
        return new
    if hasattr(line, "model_copy"):  # pydantic v2（ShotLine）
        try:
            return line.model_copy(update={"text": text})
        except Exception:  # noqa: BLE001 - 兜底走 copy
            pass
    if dataclasses.is_dataclass(line) and not isinstance(line, type):
        return dataclasses.replace(line, text=text)
    new = copy.copy(line)  # 永不就地改写调用方传入的行
    new.text = text
    return new


def split_text_once(text: str) -> tuple[str, str] | None:
    """按标点把一句拆成两段（标点留在前段）；拆不出（太短/无合适标点）返回 None。

    W371：拆句是「同一个人连续说」——说话人不变、轮次不变，只把一句话分成两口。
    """
    text = str(text or "")
    if len(text) < LINE_SPLIT_MIN_CHARS:
        return None
    best: tuple[float, str, str] | None = None
    for i, ch in enumerate(text[:-1]):
        if ch not in _SPLIT_PUNCT:
            continue
        head, tail = text[: i + 1], text[i + 1:].lstrip()
        if len(head.strip()) < LINE_SPLIT_MIN_PART:
            continue
        if len(tail.strip()) < LINE_SPLIT_MIN_PART:
            continue
        score = abs((i + 1) - len(text) / 2.0)
        if best is None or score < best[0]:
            best = (score, head, tail)
    return (best[1], best[2]) if best else None


def splittable_line_count(rows) -> int:
    """可拆的台词句数（供早闸判断「拆句能否补到下限」）。"""
    return sum(1 for row in rows or [] for line in _lines(row)
               if split_text_once(_line_text_of(line)))


def can_reach_floor_by_split(rows, target_sec: int) -> bool:
    """句数不足、但靠拆句能补到下限吗（早闸据此决定是否把问题留给后处理）。"""
    if not target_sec:
        return False
    budget = precheck.dialogue_floor_budget(target_sec)
    count = sum(len(_lines(r)) for r in rows or [])
    return count < int(budget["min_lines"]) and (
        count + splittable_line_count(rows) >= int(budget["min_lines"]))


def _split_lines_to_floor(rows, target_sec: int):
    """句数低于下限时，把长句按标点拆成两句（同说话人），补到下限为止。

    只动「句数」：总字数不变（两段拼起来等于原句）、说话人与轮次不变（同人连续说算 1 轮）。
    幂等：句数已达标或没有可拆长句时零变更。
    """
    if not target_sec:
        return rows, None
    budget = precheck.dialogue_floor_budget(target_sec)
    min_lines = int(budget["min_lines"])
    count = sum(len(_lines(r)) for r in rows or [])
    need = min_lines - count
    if need <= 0:
        return rows, None
    remaining = min(need, MAX_LINE_SPLITS_PER_EPISODE)
    out = _clone_rows(rows)
    splits: list[dict] = []
    for i, row in enumerate(out):
        if remaining <= 0:
            break
        lines = _lines(row)
        new_lines: list = []
        changed = False
        for line in lines:
            if remaining > 0:
                parts = split_text_once(_line_text_of(line))
                if parts:
                    new_lines.append(_line_clone_with_text(line, parts[0]))
                    new_lines.append(_line_clone_with_text(line, parts[1]))
                    splits.append({
                        "shot": i + 1,
                        "speaker_asset_id": _spk(line),
                        "from": _line_text_of(line)[:40],
                        "parts": [parts[0], parts[1]],
                    })
                    remaining -= 1
                    changed = True
                    continue
            new_lines.append(line)
        if changed:
            out[i] = _replace_lines(row, new_lines)
    if not splits:
        return rows, None
    line_count = sum(len(_lines(r)) for r in out)
    note = {
        "kind": "lines_split_for_floor",
        "splits": splits,
        "from_lines": count,
        "to_lines": line_count,
        "min_lines": min_lines,
    }
    logger.info("[drama] 拆句补下限：%d 句 → %d 句（拆了 %d 句，同说话人、字数不变）",
                count, line_count, len(splits))
    return out, note


def _max_rounds(rows) -> tuple[int, list]:
    over = precheck._dialogue_windows(rows)
    return (over[0][0] if over else 0), over


def _reflow_rounds(rows, present: list[set[int]]):
    """逐次把最坏窗口超出的对白挪到后面含说话人的镜头。

    返回 `(最佳行, 移动记录, 剩余最大轮, 剩余窗口, 失败原因)`；不可修时原因写清
    （`no_target_shot_for_speaker` / `no_target_capacity` / `rounds_remain`）。
    """
    max_rounds, over = _max_rounds(rows)
    if max_rounds <= precheck.DIALOGUE_ROUNDS_PER_30S:
        return rows, [], 0, [], None
    best_rows, best_round, best_over = rows, max_rounds, over
    cur = rows
    moves: list[dict] = []
    fail_reason: str | None = None
    for _ in range(_MAX_PASSES):
        cur_round, cur_over = _max_rounds(cur)
        if not cur_over:
            return cur, moves, 0, [], None
        if cur_round < best_round:
            best_rows, best_round, best_over = cur, cur_round, cur_over
        worst = cur_over[0]
        moved = _move_window_tail(cur, worst[1], present)
        if not moved.get("ok"):
            fail_reason = str(moved.get("reason") or "rounds_remain")
            break
        cur = moved["rows"]
        moves.append(moved["info"])
    cur_round, cur_over = _max_rounds(cur)
    if not cur_over:
        return cur, moves, 0, [], None
    if cur_round < best_round:
        best_rows, best_round, best_over = cur, cur_round, cur_over
    return best_rows, moves, best_round, best_over, fail_reason or "rounds_remain"


# --------------------------------------------------------------------------- #
# 3) 机位兜底（收窄：仅全 static 且存在 ≥8 秒镜头，只改中间那一镜）
# --------------------------------------------------------------------------- #
def _camera_fallback(rows):
    moves = [str(getattr(r, "camera_move", "static") or "static").strip() for r in rows]
    if not moves or any(m != "static" for m in moves):
        return rows, None
    candidates = [i for i, r in enumerate(rows) if _dur(r) >= 8]
    if not candidates:
        return rows, None
    target = candidates[len(candidates) // 2]
    out = _clone_rows(rows)
    out[target].camera_move = "pull_out"
    note = {"kind": "deterministic_camera_variety", "shot": target + 1,
            "rule": "全 static 且存在 ≥8 秒镜头 → 中间一镜改 pull_out"}
    logger.warning("[drama] 机位兜底：镜%s static → pull_out（确定性，仅一镜）", target + 1)
    return out, note


# --------------------------------------------------------------------------- #
# 入口
# --------------------------------------------------------------------------- #
def apply(rows, *, target_sec: int, scene_chars=None, scene_char_by_asset=None) -> PostfixOutcome:
    """对「落库行」做确定性修补；幂等。

    `scene_chars`（场号 → 角色 id）/ `scene_char_by_asset`（场景资产 → 角色 id）
    用来判断「目标镜里有没有这个说话人」，与 `script.speaker_binding_warnings` 同口径；
    即使不传，`asset_ids` + staging 参与者仍会生效。
    """
    rows = list(rows or [])
    if not rows:
        return PostfixOutcome(rows=[])
    notes: list[dict] = []
    cur = rows
    cur, note = _normalize_duration(cur, target_sec)
    if note:
        notes.append(note)
    normalized = cur
    # 「谁在画面里」只取决于镜头的资产集合，重排不改它，所以预先算一次。
    present = [_present_ids(r, scene_chars, scene_char_by_asset) for r in cur]
    cur, moves, max_rounds, over, fail_reason = _reflow_rounds(cur, present)
    if over:
        # 修不动：不保留任何「挪台词」的中间形态，台词必须逐字、顺序零改动。
        cur = normalized
        moves = []
    if moves:
        notes.append({"kind": "rounds_reflowed", "moves": moves,
                      "remaining_max_rounds": max_rounds})
        for move in moves:
            logger.info(
                "[drama] 轮次重排：窗口 %s 秒，挪 %d 轮台词 %s → 镜%s",
                move["window"], move["turns"], move["from"], move["shots"],
            )
            for cross in move.get("cross_scene_moves") or []:
                logger.info(
                    "[drama] cross_scene_move：角色 %s 的台词从场 %s 挪到镜%d（场 %s）",
                    cross["speaker_asset_id"], cross["from_scene"],
                    cross["shot"], cross["to_scene"],
                )
    if not over:
        # W371：句数不足时先**拆句**（同说话人，不新增轮次占位）——不要靠模型再加一句。
        cur, note = _split_lines_to_floor(cur, target_sec)
        if note:
            notes.append(note)
    cur, note = _camera_fallback(cur)
    if note:
        notes.append(note)
    unfixable = None
    if over:
        line_count = sum(len(_lines(r)) for r in cur)
        max_lines = max(1, int(round(MAX_LINES_PER_90S * target_sec / 90.0))) if target_sec else MAX_LINES_PER_90S
        unfixable = {
            "kind": "unfixable_dialogue_budget",
            "line_count": line_count,
            "max_lines": max_lines,
            "max_rounds": max_rounds,
            "window_seconds": 30,
            "reason": fail_reason or "rounds_remain",
        }
    return PostfixOutcome(rows=cur, notes=notes, unfixable=unfixable)
