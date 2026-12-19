"""生成前自检规则库（W76）：纯函数，不读写数据库、不 import ORM、只用标准库。

判定原则：
- **L0**：谓词精确、没有歧义，命中就阻断生成（调用方抛 ValueError / 落 failed）；
- **L1**：语义类判断误报率高，只告警并写 `drama_shots.preflight_warn_json`，不阻断。

每个问题项统一结构：
    {"where": "第1集·镜3", "rule": "g0_duration_sum", "kind": "L0", "msg": "中文可定位说明"}
"""
from __future__ import annotations

import json
import re
from pathlib import Path

# 与 services/drama/prompts.py 的映射保持同步（本模块只用标准库，故本地定义；
# test_drama_precheck.py 有断言防止两处漂移）。
EMOTIONS = (
    "calm", "happy", "sad", "angry", "fearful", "surprised", "disgusted", "tense",
)
CAMERA_MOVES = ("static", "push_in", "pull_out", "pan", "tilt", "shake")

#: 实测正常语速约 5 字/秒；超过 6 字/秒才认为台词塞不下
MAX_CHARS_PER_SECOND = 6.0
#: G0 时长合计允许偏差（W350：与用户线一致，90 秒 ±5% = 85.5–94.5）
DURATION_SUM_TOLERANCE = 0.05
#: G3 整集时长允许偏差
BATCH_DURATION_TOLERANCE = 0.15
#: W346：对白轮次——30 秒时段内最多 3 轮（一问一答/一次发言算一轮）
DIALOGUE_ROUNDS_PER_30S = 3
#: W346：每镜台词字数硬上限（字/秒兜底；语速 L1 仍是 6.0）
MAX_LINE_CHARS_PER_SECOND = 4.5
#: W366：台词下限预算（90 秒基准）——只给上限时模型一路收敛到 4 句/66 字，成片几乎没人说话
DIALOGUE_FLOOR_PER_90S = 6
#: W366：句数上限（与 SCRIPT_PROMPT 规则 14 一致；本单只用它写文案/给出允许区间）
DIALOGUE_CEIL_PER_90S = 8
#: W366：单句字数区间（提示词给区间，闸门只用于推导整集字数下限）
LINE_CHARS_FLOOR = 18
LINE_CHARS_CEIL = 26
#: W366：整集台词字数下限 = 6 句 × 18 字（90 秒基准，按集时长等比）
DIALOGUE_CHARS_FLOOR_PER_90S = DIALOGUE_FLOOR_PER_90S * LINE_CHARS_FLOOR
#: W366：整集台词字数上限 = 8 句 × 26 字（同一基准，提示词用）
DIALOGUE_CHARS_CEIL_PER_90S = DIALOGUE_CEIL_PER_90S * LINE_CHARS_CEIL
#: W348：一集内不同景别至少 3 种（去重计数）
MIN_SHOT_SIZES = 3
#: W348：一集内不同机位至少 2 种，且至少 1 种非 static
MIN_CAMERA_MOVES = 2
#: W348：scene_desc 重复判定的归一化前缀长度（去空白标点后取前 N 字）
DESC_DUP_PREFIX = 40

_PNG = b"\x89PNG\r\n\x1a\n"
_JPEG = b"\xff\xd8\xff"
_QUOTE_RE = re.compile(r"「[^」]{1,200}」|“[^”]{1,200}”")
_WS_RE = re.compile(r"\s+")
_DESC_PUNCT_RE = re.compile(r"[\s\W_]+", re.UNICODE)


def _issue(where: str, rule: str, kind: str, msg: str, **detail) -> dict:
    """问题项。`detail` 只放结构化数字（纠偏文案据此分轴计数，避免从字符串反解）。"""
    out = {"where": where, "rule": rule, "kind": kind, "msg": msg}
    if detail:
        out["detail"] = {k: v for k, v in detail.items() if v is not None}
    return out


def image_bytes_ok(data: bytes | None) -> bool:
    """PNG/JPEG 魔数判定（video/image 通道实际都只接受这两种）。"""
    if not data:
        return False
    return data.startswith(_PNG) or data.startswith(_JPEG)


def image_dimensions(data: bytes | None) -> tuple[int, int] | None:
    """从 PNG/JPEG 字节头读 (width, height)；读不出返回 None（当作损坏）。"""
    if not data:
        return None
    try:
        if data.startswith(_PNG):
            import struct
            # 8 字节魔数 + 4 字节长度 + "IHDR" + 4+4 宽高（大端）
            if len(data) < 24 or data[12:16] != b"IHDR":
                return None
            width, height = struct.unpack(">II", data[16:24])
        elif data.startswith(_JPEG):
            idx = 2
            while idx + 9 < len(data):
                if data[idx] != 0xFF:
                    idx += 1
                    continue
                marker = data[idx + 1]
                if marker in (0xD8, 0xD9):
                    idx += 2
                    continue
                seg_len = int.from_bytes(data[idx + 2:idx + 4], "big")
                if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
                              0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                    height = int.from_bytes(data[idx + 5:idx + 7], "big")
                    width = int.from_bytes(data[idx + 7:idx + 9], "big")
                    break
                idx += 2 + max(2, seg_len)
            else:
                return None
        else:
            return None
    except (IndexError, ValueError):
        return None
    if width <= 0 or height <= 0:
        return None
    return int(width), int(height)


def first_frame_dimensions(path: str | None) -> tuple[int, int] | None:
    """首帧图的尺寸（读文件头，不依赖 ffprobe；失败返回 None）。"""
    if not path:
        return None
    try:
        head = Path(path).open("rb").read(64 * 1024)
    except OSError:
        return None
    return image_dimensions(head)


def first_frame_state(path: str | None) -> str:
    """首帧文件状态：missing / not_image / ok（读取失败按 missing）。"""
    if not path:
        return "missing"
    try:
        data = Path(path).read_bytes()
    except OSError:
        return "missing"
    return "ok" if image_bytes_ok(data) else "not_image"


class PrecheckBlocked(ValueError):
    """G0 自检 L0 拦截（可被 script 阶段识别并带纠正提示重试）。

    与普通 ValueError 区分：调用方可以拿到 issues / 实际时长，生成具体纠正提示。
    """

    def __init__(self, message: str, *, issues: list[dict], where_idx: int = 0,
                 actual_seconds: int | None = None,
                 target_seconds: int | None = None) -> None:
        super().__init__(message)
        self.issues = list(issues or [])
        self.where_idx = int(where_idx or 0)
        self.actual_seconds = actual_seconds
        self.target_seconds = target_seconds
        self.result = None  # script 阶段挂上本次 LLM 结果，供容忍兜底复用

def raise_for_l0(
    issues: list[dict], *, header: str = "生成前自检未通过", where_idx: int = 0,
    actual_seconds: int | None = None, target_seconds: int | None = None,
) -> None:
    """把所有 L0 合并成一条可定位的 PrecheckBlocked（ValueError 子类）；无 L0 不动。"""
    blocked = [i for i in issues if i.get("kind") == "L0"]
    if not blocked:
        return
    detail = "；".join(f"{i['where']}：{i['msg']}" for i in blocked)
    raise PrecheckBlocked(
        f"{header}：{detail}", issues=blocked, where_idx=where_idx,
        actual_seconds=actual_seconds, target_seconds=target_seconds,
    )


def warnings_of(issues: list[dict]) -> list[dict]:
    return [i for i in issues if i.get("kind") == "L1"]


def merge_warnings(existing_json: str | None, issues: list[dict]) -> str:
    """把 L1 问题并入已有告警 JSON（按 where+rule 去重），返回可落库字符串。"""
    try:
        existing = json.loads(existing_json or "[]")
    except (ValueError, TypeError):
        existing = []
    if not isinstance(existing, list):
        existing = []
    seen = {(str(x.get("where")), str(x.get("rule"))) for x in existing
            if isinstance(x, dict)}
    out = list(existing)
    for item in warnings_of(issues):
        key = (str(item.get("where")), str(item.get("rule")))
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    return json.dumps(out, ensure_ascii=False)


def _line_text(shot) -> int:
    """本镜台词字数（去空白）。兼容 pydantic 对象与裸 dict（`_field` 取不到给空）。"""
    total = 0
    for line in (_field(shot, "lines", default=[]) or []):
        text = getattr(line, "text", "") if not isinstance(line, dict) else line.get("text", "")
        total += len(_WS_RE.sub("", str(text or "")))
    return total


def _field(obj, *names, default=None):
    """按顺序取 attribute / dict key；取不到给 default（兼容 pydantic 对象与裸 dict）。"""
    for name in names:
        if isinstance(obj, dict):
            if obj.get(name) is not None:
                return obj[name]
            continue
        value = getattr(obj, name, None)
        if value is not None:
            return value
    return default


def _shot_size(shot) -> str:
    """景别：Schema 字段名 shot_size，线上 JSON 别名 shotSize。"""
    return str(_field(shot, "shot_size", "shotSize", default="") or "").strip()


def _camera_move(shot) -> str:
    return str(_field(shot, "camera_move", "cameraMove", default="static") or "static").strip()


def dialogue_events(shots) -> tuple[list[tuple[float, float, int, int, int]], float]:
    """W361：把镜行摊成时间轴事件 `(start, end, speaker, shot_idx1based)` + 总秒数。

    每条台词占本镜时长均分（与 W347 度量口径一致）；W359/W361 的确定性后处理
    与轮次闸门共用这一份时间轴，避免两套口径。
    """
    events: list[tuple[float, float, int, int, int]] = []
    t = 0.0
    for i, shot in enumerate(shots, 1):
        duration = max(1.0, float(_field(shot, "duration_sec", default=5) or 5))
        lines = list(_field(shot, "lines", default=[]) or [])
        if lines:
            span = duration / len(lines)
            for j, line in enumerate(lines):
                speaker = int(_field(line, "speaker_asset_id", "speaker", default=0) or 0)
                events.append((t + j * span, t + (j + 1) * span, speaker, i, j))
        t += duration
    return events, t


def _dialogue_windows(shots, *, window: float = 30.0,
                      step: float = 1.0) -> list[tuple[int, float, list[int]]]:
    """W348：按**滑动的 30 秒窗口**统计对白轮次（W346 的按场摊派是错的）。

    W346 实现给「一场 90 秒」开了 `3 × ceil(90/30) = 9 轮` 的口子，等于允许
    整场把 4 轮挤在同一个 30 秒里；用户口径是「**每 30 秒** ≤3 轮」，
    所以必须按时间轴累计，而不是按场时长摊派。

    时间轴：每条台词占本镜时长均分（与 W347 度量口径一致），speaker 变更算一轮；
    返回所有超限窗口 `(轮次, 窗口起点秒, 涉及的镜号列表)`，按轮次降序。
    """
    events, total = dialogue_events(shots)
    if not events:
        return []
    over: list[tuple[int, float, list[int]]] = []
    win_start = 0.0
    while win_start < max(1.0, total):
        win_end = win_start + window
        rounds = 0
        prev_speaker: int | None = None
        involved: list[int] = []
        for start, end, speaker, shot_no, _line_idx in events:
            if end <= win_start or start >= win_end:
                continue
            if speaker != prev_speaker:
                rounds += 1
                prev_speaker = speaker
            if shot_no not in involved:
                involved.append(shot_no)
        if rounds > DIALOGUE_ROUNDS_PER_30S:
            over.append((rounds, win_start, involved))
        win_start += step
    over.sort(key=lambda x: (-x[0], x[1]))
    return over


def dialogue_budget_issue(*, idx: int, line_count: int, target_sec: int,
                          max_lines: int, max_rounds: int,
                          reason: str = "") -> dict:
    """W361：台词总量超出「每 30 秒 ≤3 轮」的可修范围（重排后仍超）时的问题项。

    文案写死数字与删句优先级：**必须回模型删句**，不允许后处理替用户改内容。
    W362：`reason=no_target_shot_for_speaker` 时补一句「后续镜头里没有该角色出场」，
    说明为什么这条不能靠挪镜头修——避免模型以为只是「挪场」就能过。
    """
    msg = (
        f"本集 {line_count} 句台词，目标 {target_sec} 秒的上限是 {max_lines} 句"
        f"（每 30 秒 ≤3 轮）；确定性重排后 30 秒窗口仍有 {max_rounds} 轮 > 3，"
        "**挪场救不了，必须删句**：先删重复信息与语气填充（「哎哟」「行行行」这类碎句），"
        "再删与钩子无关的旁枝，保留推进主线的关键句"
    )
    if reason == "no_target_shot_for_speaker":
        msg += (
            "；这些台词的角色在后续镜头里**没有出场**，把台词挪过去会变成"
            "「看到别人的脸、听到这个人的声音」，所以不能靠挪镜头修："
            "请删句，或把该角色真正写进后面的镜头（不要新增无关角色）"
        )
    return _issue(f"第{idx}集·对白预算", "g0_dialogue_budget_unfixable", "L0", msg)


def dialogue_floor_budget(target_sec: int) -> dict:
    """W366：按集时长等比给出**台词区间**（90 秒 = 6–8 句 / 108–208 字）。

    下限与「每句 18 字」自洽：6 句 × 18 字 = 108 字；上限 8 句 × 26 字 = 208 字。
    与既有上限（≤8 句/90 秒、每 30 秒 ≤3 轮、每镜 ≤时长×4.5 字）同时成立。
    """
    seconds = max(1, int(target_sec or 0))
    ratio = seconds / 90.0
    scenes, scenes_min, scenes_max = scene_budget(seconds)
    return {
        "seconds": seconds,
        "scenes": scenes,
        "scenes_min": scenes_min,
        "scenes_max": scenes_max,
        "scene_seconds": (int(seconds // scenes) if seconds % scenes == 0
                          else round(seconds / float(scenes), 1)),
        "min_lines": max(1, int(round(DIALOGUE_FLOOR_PER_90S * ratio))),
        "max_lines": max(1, int(round(DIALOGUE_CEIL_PER_90S * ratio))),
        "min_chars": max(1, int(round(DIALOGUE_CHARS_FLOOR_PER_90S * ratio))),
        "max_chars": max(1, int(round(DIALOGUE_CHARS_CEIL_PER_90S * ratio))),
        "line_chars_floor": LINE_CHARS_FLOOR,
        "line_chars_ceil": LINE_CHARS_CEIL,
        "rounds_per_30s": DIALOGUE_ROUNDS_PER_30S,
    }


def dialogue_floor_issue(*, idx: int, line_count: int, char_count: int,
                         target_sec: int) -> dict:
    """W366：整集台词**太稀**（句数或字数低于下限）——L0，回纠偏补台词。

    文案写死「现有 / 下限 / 目标区间 / 轮次上限」，避免模型继续「宁可少写」。
    """
    b = dialogue_floor_budget(target_sec)
    missing_lines = max(0, int(b["min_lines"]) - int(line_count))
    missing_chars = max(0, int(b["min_chars"]) - int(char_count))
    return _issue(
        f"第{idx}集·台词下限", "g0_dialogue_floor", "L0",
        f"本集仅 {line_count} 句 / {char_count} 字，下限 {b['min_lines']} 句 / "
        f"{b['min_chars']} 字，请补到 {b['min_lines']}–{b['max_lines']} 句、"
        f"每句 {b['line_chars_floor']}–{b['line_chars_ceil']} 字"
        f"（合计约 {b['min_chars']}–{b['max_chars']} 字），且每 30 秒不超过 "
        f"{b['rounds_per_30s']} 轮；补的是信息量与停顿后的关键句，"
        "不许靠堆轮次、也不许把动作/走位写进台词",
        line_count=int(line_count),
        char_count=int(char_count),
        min_lines=int(b["min_lines"]),
        max_lines=int(b["max_lines"]),
        min_chars=int(b["min_chars"]),
        max_chars=int(b["max_chars"]),
        line_chars_floor=int(b["line_chars_floor"]),
        line_chars_ceil=int(b["line_chars_ceil"]),
        missing_lines=missing_lines,
        missing_chars=missing_chars,
    )


def dialogue_totals(shots) -> tuple[int, int]:
    """整集台词（句数, 字数）：句数 = 所有 line 条数，字数 = 去空白后的字符数。"""
    line_count = 0
    char_count = 0
    for shot in shots or []:
        line_count += len(_field(shot, "lines", default=[]) or [])
        char_count += _line_text(shot)
    return line_count, char_count


#: W371：场次句数配额（替代 W368 的「每场 1–2 句」）——
#: 允许 0–2 个**无声场（0 句）**，其余场每场 1–3 句，**相邻场不得各 ≥3 句**。
SCENE_LINES_MIN = 1
SCENE_LINES_MAX = 3
#: 无声场上限 = round(场数 × 0.4)，下限 1（5 场 → 2 个、7 场 → 3 个）
SILENT_SCENE_RATIO = 0.4
#: W369：场数按集时长参数化——每场约 18 秒（一个长镜），60 秒 4 场、90 秒 5 场、
#: 120 秒 6–7 场；场数只影响剧本层场块数量，镜头仍按现有规则生成（一场合并成长镜）。
SCENE_SECONDS_PER_SCENE = 18.0
MIN_SCENES = 4


def scene_budget(target_sec: int) -> tuple[int, int, int]:
    """返回 `(scenes, scenes_min, scenes_max)`：提示词写死 `scenes`，校验接受 min–max。

    90 秒 → (5, 5, 5)；60 秒 → (4, 4, 4)；120 秒 → (7, 6, 7)；180 秒 → (10, 9, 10)。
    120 秒起给 1 场弹性（6–7 场），因为「每场 1–2 句、相邻不各 2」在 6 场时最多 9 句，
    而 120 秒预算上限是 11 句——写 7 场才装得下。
    """
    seconds = max(1, int(target_sec or 0))
    base = max(MIN_SCENES, int(round(seconds / SCENE_SECONDS_PER_SCENE)))
    # 场数必须装得下句数预算上限（每场 1–2 句、相邻不各 2 → 容量 = 2S − S//2）；
    # 180 秒 10 场只能放 15 句 < 预算上限 16，所以要抬到 11 场。
    max_lines = max(1, int(round(DIALOGUE_CEIL_PER_90S * seconds / 90.0)))
    while base < seconds and 2 * base - base // 2 < max_lines:
        base += 1
    if base <= 5:
        return base, base, base
    return base, base - 1, base


def scene_line_distribution(shots, target_sec: int | None = None
                            ) -> tuple[list[tuple[str, int]], list[str]]:
    """按场聚合台词句数，返回 `[(场号, 句数)...]` 与违规说明（L1 观测用）。

    规则（与 SCRIPT_PROMPT 一致）：**场数**按集时长参数化（`scene_budget`：90 秒 5 场、
    60 秒 4 场、120 秒 6–7 场）；**允许 0–2 个无声场（0 句）**（5 场），其余场每场 1–3 句；
    **相邻两场不得各 ≥3 句**（会挤成 4 轮）。产品明确允许无声场（用动作/反应承载信息），
    所以 0 句场只在「太多」时才算违规。
    """
    order: list[str] = []
    counts: dict[str, int] = {}
    for shot in shots or []:
        scene_no = str(_field(shot, "scene_no", default="") or "")
        if not scene_no:
            continue
        if scene_no not in counts:
            order.append(scene_no)
            counts[scene_no] = 0
        counts[scene_no] += len(_field(shot, "lines", default=[]) or [])
    dist = [(no, counts[no]) for no in order]
    problems: list[str] = []
    if target_sec and dist:
        b = dialogue_floor_budget(target_sec)
        if not (b["scenes_min"] <= len(dist) <= b["scenes_max"]):
            expect = (f"{b['scenes']} 场" if b["scenes_min"] == b["scenes_max"]
                      else f"{b['scenes_min']}–{b['scenes_max']} 场")
            problems.append(
                f"本集只分了 {len(dist)} 场，预算要求 {expect}"
                f"（每场约 {b['scene_seconds']} 秒）")
    if len(dist) < 2:
        return dist, problems
    silent = [(no, n) for no, n in dist if n == 0]
    max_silent = max(1, int(round(len(dist) * SILENT_SCENE_RATIO)))
    if len(silent) > max_silent:
        names = "、".join(f"场{no}" for no, _n in silent)
        problems.append(
            f"无声场太多：{len(silent)} 个（{names}），上限 {max_silent} 个"
            "——无声场用动作/反应承载信息是允许的，但超过上限整集会太安静")
    for no, n in dist:
        if n > SCENE_LINES_MAX:
            problems.append(f"场{no} 写了 {n} 句（每场最多 {SCENE_LINES_MAX} 句）")
    for i in range(1, len(dist)):
        prev_no, prev_n = dist[i - 1]
        cur_no, cur_n = dist[i]
        if prev_n >= SCENE_LINES_MAX and cur_n >= SCENE_LINES_MAX:
            problems.append(
                f"场{prev_no}/场{cur_no} 相邻各 ≥{SCENE_LINES_MAX} 句，"
                "两场台词挤在一起会变成 4 轮")
    return dist, problems


def scene_quota_issue(idx: int, dist: list[tuple[str, int]], problems: list[str],
                      *, target_sec: int | None = None) -> dict:
    """W368 P0-2 / W369：场次句数分布观测（**L1，不拦**），便于事后判断「补台词把轮次挤崩」。"""
    text = "、".join(f"场{no}={n}" for no, n in dist)
    total = sum(n for _no, n in dist)
    scenes_hit = ""
    if target_sec:
        b = dialogue_floor_budget(target_sec)
        expect = (f"{b['scenes']} 场" if b["scenes_min"] == b["scenes_max"]
                  else f"{b['scenes_min']}–{b['scenes_max']} 场")
        scenes_hit = f"本集 {len(dist)} 场（预算 {expect}）；"
    return _issue(
        f"第{idx}集·场次配额", "g0_scene_quota", "L1",
        f"各场句数：{text}（合计 {total}）；{scenes_hit}"
        f"规则：允许 0–2 个无声场（0 句），其余场每场 {SCENE_LINES_MIN}–"
        f"{SCENE_LINES_MAX} 句、相邻场不得各 ≥{SCENE_LINES_MAX} 句。"
        f"问题：{'；'.join(problems)}",
        scene_counts={no: n for no, n in dist},
        total_lines=total,
        scope="episode",
    )


def _shot_labels(shots, value_of, *, limit: int = 8) -> str:
    """把「镜1=中景、镜2=近景…」写成纠偏可定位的镜号清单（超长则省略）。"""
    parts = []
    for i, shot in enumerate(shots, 1):
        if i > limit:
            parts.append("…")
            break
        parts.append(f"镜{i}={value_of(shot) or '（空）'}")
    return "、".join(parts)


# ---------------------------------------------------------------------------
# G0：LLM 剧本输出后
# ---------------------------------------------------------------------------

def check_after_llm(result, *, idx: int, target_duration_sec: int,
                    view: str = "raw") -> list[dict]:
    """校验剧本输出。

    `view`：
    - `raw`（默认）：LLM 原始输出的逐镜（时长合计 / 漏台词 / 枚举 / 台词容量 / 轮次）；
    - `persisted`：**合并 + 导演增强后真正落库的镜**（景别/机位/描述重复 + 台词容量 /
      轮次）。风格三项必须对落库镜判，因为 scene 模式会把短镜合并成场镜、导演
      增强还会改写景别——只看 LLM 原始字段会与 `drama_shots` 实际值不一致。
    """
    issues: list[dict] = []
    shots = list(getattr(result, "shots", None) or [])
    target = int(target_duration_sec or 0)
    persisted = view == "persisted"

    total = sum(int(getattr(s, "duration_sec", 0) or 0) for s in shots)
    if target > 0 and abs(total - target) / float(target) > DURATION_SUM_TOLERANCE:
        issues.append(_issue(
            f"第{idx}集·镜合计", "g0_duration_sum", "L0",
            f"各镜时长合计 {total} 秒，与目标 {target} 秒偏差超过 ±5%"
            f"（必须落在 {target * 0.95:.1f}–{target * 1.05:.1f} 秒）",
        ))

    for i, shot in enumerate(shots, 1):
        where = f"第{idx}集·镜{i}"
        duration = max(1, int(getattr(shot, "duration_sec", 5) or 5))

        if not persisted and not (getattr(shot, "lines", None) or []) and _QUOTE_RE.search(
            str(getattr(shot, "scene_desc", "") or "")
        ):
            issues.append(_issue(
                where, "g0_missing_lines", "L1",
                "scene_desc 里有引号对白但 lines 为空，可能漏了台词",
            ))

        emotion = str(getattr(shot, "emotion", "") or "")
        if not persisted and emotion not in EMOTIONS:
            issues.append(_issue(
                where, "g0_emotion_enum", "L0",
                f"emotion 非法：{emotion or '（空）'}，只能是 {'/'.join(EMOTIONS)}",
            ))
        camera = str(getattr(shot, "camera_move", "") or "")
        if not persisted and camera not in CAMERA_MOVES:
            issues.append(_issue(
                where, "g0_camera_enum", "L0",
                f"camera_move 非法：{camera or '（空）'}，只能是 {'/'.join(CAMERA_MOVES)}",
            ))

        chars = _line_text(shot)
        # W346：每镜台词字数硬上限（4.5 字/秒）——配音塞不下时提前拦，不等 L1 告警
        char_cap = int(duration * MAX_LINE_CHARS_PER_SECOND)
        if chars > char_cap:
            issues.append(_issue(
                where, "g0_line_chars", "L0",
                f"台词 {chars} 字 / {duration} 秒，超过 {MAX_LINE_CHARS_PER_SECOND:g} 字/秒"
                f"上限 {char_cap} 字（超出 {chars - char_cap} 字），请删减或拆到其它镜",
            ))
        rate = chars / float(duration)
        if rate > MAX_CHARS_PER_SECOND:
            issues.append(_issue(
                where, "g0_speech_rate", "L1",
                f"台词 {chars} 字 / {duration} 秒 = {rate:.1f} 字/秒，超过 "
                f"{MAX_CHARS_PER_SECOND:.0f} 字/秒，配音可能超长",
            ))
    # W348：对白轮次闸门改为**滑动 30 秒窗口**（W346 的按场摊派会让 90 秒场
    # 容 9 轮，第 3/5/6/18 集 4 轮因此漏过）。超限只要求「拆场不拆镜」：
    # 长镜保留，把多余轮次分到下一场，镜数/单镜时长不变。
    over_windows = _dialogue_windows(shots)
    if over_windows:
        rounds, win_start, involved = over_windows[0]
        shot_text = "、".join(f"镜{i}" for i in involved[:6])
        issues.append(_issue(
            f"第{idx}集·{win_start:.0f}–{win_start + 30:.0f} 秒窗口",
            "g0_dialogue_rounds", "L0",
            f"本窗口（第 {win_start:.0f}–{win_start + 30:.0f} 秒，涉及{shot_text}）内"
            f"对白 {rounds} 轮，超过上限 {DIALOGUE_ROUNDS_PER_30S} 轮"
            f"（超出 {rounds - DIALOGUE_ROUNDS_PER_30S} 轮）；全集共 {len(over_windows)} 个"
            " 30 秒窗口超限。请**拆场不拆镜**：把超出的对话分到下一场，"
            "镜数与单镜时长不变",
        ))

    # W366：**整集台词下限**——只给上限时模型会一路收敛（实测 4.0 句 / 66 字 / 0.74 字/秒，
    # 只有允许量的六成）。太稀同样是质量问题（成片几乎没人说话）。
    # 判的是**整集总量**：允许多数镜头无声（用动作/反应承载信息），但整集台词必须达标。
    if target > 0 and shots:
        line_count, total_chars = dialogue_totals(shots)
        floor = dialogue_floor_budget(target)
        if line_count < floor["min_lines"] or total_chars < floor["min_chars"]:
            issues.append(dialogue_floor_issue(
                idx=idx, line_count=line_count, char_count=total_chars,
                target_sec=target,
            ))

    # W368 P0-2：场次句数分布（L1 观测，不拦）。补台词最容易把「相邻两场各 2 句」
    # 挤成 4 轮（第 1 集 33–63 秒 4 轮就是这么来的），所以把分布记下来便于事后判断。
    if shots:
        dist, quota_problems = scene_line_distribution(shots, target)
        if dist and quota_problems:
            issues.append(scene_quota_issue(idx, dist, quota_problems, target_sec=target))

    if not persisted:
        return issues

    # W348：景别多样性——一集内不同景别 ≥3 种。
    sizes: list[str] = []
    for shot in shots:
        size = _shot_size(shot)
        if size and size not in sizes:
            sizes.append(size)
    if len(shots) < MIN_SHOT_SIZES:
        # 镜数本身不够 3 个时，物理上凑不出 3 种景别（仅测试/极短集会出现）；
        # 不当成风格违规拦死，留给整集时长/镜数闸门处理。
        if sizes:
            issues.append(_issue(
                f"第{idx}集·景别", "g0_shot_size_missing", "L1",
                f"全集仅 {len(shots)} 镜，不足 {MIN_SHOT_SIZES} 种景别所需镜数，跳过多样性判定",
            ))
    elif not sizes:
        # 镜头语言未生效（固定景别兜底）时模型/导演都不产出景别，不能因此判死；
        # 该情形由项目级 degraded 标记可见（W346），这里只留 L1 观测。
        issues.append(_issue(
            f"第{idx}集·景别", "g0_shot_size_missing", "L1",
            "全集 shotSize 均为空（镜头语言未生效/固定景别兜底），本次不做景别多样性判定",
        ))
    elif len(sizes) < MIN_SHOT_SIZES:
        issues.append(_issue(
            f"第{idx}集·景别", "g0_shot_size_variety", "L0",
            f"全集只有 {len(sizes)} 种景别（{'/'.join(sizes)}）："
            f"{_shot_labels(shots, _shot_size)}；至少需要 {MIN_SHOT_SIZES} 种，"
            "请让不同场次改用不同取景（特写/近景/中景/全景/远景 中至少取 "
            f"{MIN_SHOT_SIZES} 种），不要整集只用同一两种景别",
        ))

    # W348：机位多样性——不得全部 static，且至少 2 种、其中至少 1 种非 static。
    moves: list[str] = []
    for shot in shots:
        move = _camera_move(shot)
        if move and move not in moves:
            moves.append(move)
    if len(shots) >= MIN_CAMERA_MOVES and moves and len(moves) < MIN_CAMERA_MOVES:
        non_static = [m for m in moves if m != "static"]
        where = f"第{idx}集·机位"
        labels = _shot_labels(shots, _camera_move)
        if not non_static:
            issues.append(_issue(
                where, "g0_camera_variety", "L0",
                f"全集机位全部为 static（固定机位）：{labels}；至少 1 镜需要 "
                "push_in/pull_out/pan/tilt 之一，且全集至少 2 种机位",
            ))
        else:
            issues.append(_issue(
                where, "g0_camera_variety", "L0",
                f"全集只有 1 种机位（{moves[0]}）：{labels}；至少需要 "
                f"{MIN_CAMERA_MOVES} 种，"
                "且至少 1 种非 static（push_in/pull_out/pan/tilt）",
            ))

    # W348：描述重复——归一化（去空白标点、取前 40 字）后同集内不得重复。
    by_key: dict[str, list[int]] = {}
    for i, shot in enumerate(shots, 1):
        desc = str(_field(shot, "scene_desc", default="") or "")
        key = _DESC_PUNCT_RE.sub("", desc)[:DESC_DUP_PREFIX]
        if not key:
            continue
        by_key.setdefault(key, []).append(i)
    for key, hit in by_key.items():
        if len(hit) > 1:
            names = "、".join(f"镜{i}" for i in hit)
            issues.append(_issue(
                f"第{idx}集·{names}", "g0_desc_duplicate", "L0",
                f"{names} 的 scene_desc 归一化后重复（前 {DESC_DUP_PREFIX} 字：{key[:20]}…）；"
                "同集内每镜的画面描述必须各自独立，请按本镜的具体动作/取景重写",
            ))
    return issues


# ---------------------------------------------------------------------------
# G1：分镜图生成前
# ---------------------------------------------------------------------------

def check_before_image(
    *, scene_mode: bool, ref_images: list[bytes] | None,
    truncated: bool = False,
) -> list[dict]:
    refs = list(ref_images or [])
    issues: list[dict] = []
    if scene_mode and not refs:
        issues.append(_issue(
            "本镜", "g1_scene_no_ref", "L0",
            "scene 模式必须有参考图，当前 0 张（会静默降级成纯文字出图，角色必崩）",
        ))
    for i, data in enumerate(refs, 1):
        if not image_bytes_ok(data):
            issues.append(_issue(
                f"参考图{i}", "g1_ref_not_image", "L0",
                "参考图不是有效 PNG/JPEG（魔数不符），上传后模型无法读取",
            ))
    if truncated:
        issues.append(_issue(
            "本镜", "g1_ref_truncated", "L1",
            f"参考图超过上限被截断（只保留前 4 张），一致性可能下降",
        ))
    return issues


# ---------------------------------------------------------------------------
# G2：视频生成前（最贵）
# ---------------------------------------------------------------------------

def check_before_video(
    *, model: str, duration_max: int, duration_sec: int,
    first_frame_path: str | None, video_prompt: str | None,
    chain_from_shot_id: int | None, episode_shot_ids: set[int] | None,
    shot_idx: int = 1, episode_idx: int = 1,
) -> list[dict]:
    issues: list[dict] = []
    where = f"第{episode_idx}集·镜{shot_idx}"
    dur = int(duration_sec or 0)

    if duration_max > 0 and dur > int(duration_max):
        issues.append(_issue(
            where, "g2_duration_over_model", "L0",
            f"模型 {model} 上限 {int(duration_max)} 秒，本镜 {dur} 秒，"
            "请换模型或拆段（提交会被静默截成残片）",
        ))

    state = first_frame_state(first_frame_path)
    if state == "missing":
        issues.append(_issue(
            where, "g2_first_frame_missing", "L0",
            "首帧缺失：缺图不得走纯文生（HappyWan 纯文生质量最差），请先补首帧",
        ))
    elif state == "not_image":
        issues.append(_issue(
            where, "g2_first_frame_not_image", "L0",
            "首帧不是有效 PNG/JPEG（魔数不符），无法解码",
        ))
    elif first_frame_dimensions(first_frame_path) is None:
        # W190：魔数对但尺寸读不出（截断/损坏）同样不能交给上游
        issues.append(_issue(
            where, "g2_first_frame_unreadable_size", "L0",
            "首帧图读不出尺寸（文件可能损坏），图生视频无法提交",
        ))

    if not str(video_prompt or "").strip():
        issues.append(_issue(
            where, "g2_empty_prompt", "L0",
            "video_prompt 为空，视频模型缺少动作/运镜指令",
        ))

    if chain_from_shot_id is not None and episode_shot_ids is not None:
        try:
            chain_id = int(chain_from_shot_id)
        except (TypeError, ValueError):
            chain_id = -1
        if chain_id not in {int(x) for x in episode_shot_ids}:
            issues.append(_issue(
                where, "g2_chain_not_same_episode", "L0",
                f"chain_from_shot_id={chain_from_shot_id} 不是本集存在的镜头",
            ))
    return issues


# ---------------------------------------------------------------------------
# G3：整集视频批处理前
# ---------------------------------------------------------------------------

def check_before_batch(
    *, shots: list[dict], target_duration_sec: int,
    focus_names: list[str] | None = None,
) -> list[dict]:
    """shots 每项：{"id": int, "idx": int, "scene_no": str|None,
    "duration_sec": int, "chain_from_shot_id": int|None}。"""
    issues: list[dict] = []
    items = list(shots or [])
    target = int(target_duration_sec or 0)
    total = sum(int(x.get("duration_sec") or 0) for x in items)
    if target > 0 and abs(total - target) / float(target) > BATCH_DURATION_TOLERANCE:
        issues.append(_issue(
            "整集", "g3_duration_sum", "L1",
            f"全镜合计 {total} 秒，与目标 {target} 秒偏差超过 15%",
        ))

    names = [str(n).strip() for n in (focus_names or []) if str(n or "").strip()]
    if len(set(names)) > 1:
        issues.append(_issue(
            "整集", "g3_multi_focus", "L1",
            f"本集出现 {len(set(names))} 个不同的清晰焦点角色（{('、'.join(sorted(set(names))))[:80]}），"
            "需确认单焦点约束是否被破坏",
        ))

    # W110：拆段本来就会让同一 scene_no 连续出现多次，那是正常的；
    # 只有「同一个 scene_no 在中间被别的场隔开后再次出现」才是真正的跨场重复。
    nos = [str(x.get("scene_no") or "") for x in items if str(x.get("scene_no") or "")]
    runs: list[str] = []
    for no in (str(x.get("scene_no") or "") for x in items):
        if not no:
            continue
        if not runs or runs[-1] != no:
            runs.append(no)
    seen_runs: set[str] = set()
    dup: list[str] = []
    for no in runs:
        if no in seen_runs and no not in dup:
            dup.append(no)
        seen_runs.add(no)
    if dup:
        issues.append(_issue(
            "整集", "g3_scene_dup", "L1", f"scene_no 重复：{('、'.join(dup))[:80]}",
        ))
    seqs: list[int] = []
    for no in nos:
        try:
            seqs.append(int(no.split("-", 1)[1]))
        except (IndexError, ValueError):
            continue
    ordered = list(dict.fromkeys(seqs))
    if ordered:
        expected = list(range(min(ordered), max(ordered) + 1))
        if ordered != expected:
            issues.append(_issue(
                "整集", "g3_scene_gap", "L1",
                f"scene_no 场序不连续：{('、'.join(map(str, ordered)))[:80]}",
            ))

    by_id = {int(x.get("id")): x.get("chain_from_shot_id") for x in items
             if x.get("id") is not None}
    for start in by_id:
        seen: set[int] = set()
        cur: int | None = start
        while cur is not None and cur in by_id:
            if cur in seen:
                issues.append(_issue(
                    "整集", "g3_chain_cycle", "L1",
                    f"chain_from_shot_id 成环（涉及镜 id {start}）",
                ))
                break
            seen.add(cur)
            nxt = by_id.get(cur)
            cur = int(nxt) if nxt is not None else None
        if any(i["rule"] == "g3_chain_cycle" for i in issues):
            break
    return issues
