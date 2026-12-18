"""生成前自检规则库（W76）：纯函数，不读写数据库、不 import ORM、只用标准库。

判定原则：
- **L0**：谓词精确、没有歧义，命中就阻断生成（调用方抛 ValueError / 落 failed）；
- **L1**：语义类判断误报率高，只告警并写 `drama_shots.preflight_warn_json`，不阻断。

每个问题项统一结构：
    {"where": "第1集·镜3", "rule": "g0_duration_sum", "kind": "L0", "msg": "中文可定位说明"}
"""
from __future__ import annotations

import json
import math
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
#: G0 时长合计允许偏差
DURATION_SUM_TOLERANCE = 0.10
#: G3 整集时长允许偏差
BATCH_DURATION_TOLERANCE = 0.15
#: W346：对白轮次——30 秒时段内最多 3 轮（一问一答/一次发言算一轮）
DIALOGUE_ROUNDS_PER_30S = 3
#: W346：每镜台词字数硬上限（字/秒兜底；语速 L1 仍是 6.0）
MAX_LINE_CHARS_PER_SECOND = 4.5

_PNG = b"\x89PNG\r\n\x1a\n"
_JPEG = b"\xff\xd8\xff"
_QUOTE_RE = re.compile(r"「[^」]{1,200}」|“[^”]{1,200}”")
_WS_RE = re.compile(r"\s+")


def _issue(where: str, rule: str, kind: str, msg: str) -> dict:
    return {"where": where, "rule": rule, "kind": kind, "msg": msg}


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

    def allows_duration_fallback(self, tolerance: float = 0.15) -> bool:
        """仅「时长合计不足」单条 L0，且在 tolerance 内，允许落库并按实际回写。"""
        rules = {str(i.get("rule")) for i in self.issues}
        if rules != {"g0_duration_sum"}:
            return False
        actual = self.actual_seconds
        target = self.target_seconds
        if not actual or not target or actual >= target:
            return False
        return (target - actual) / float(target) <= float(tolerance)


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


def _line_text(shot) -> str:
    total = 0
    for line in (getattr(shot, "lines", None) or []):
        text = getattr(line, "text", "") if not isinstance(line, dict) else line.get("text", "")
        total += len(_WS_RE.sub("", str(text or "")))
    return total


# ---------------------------------------------------------------------------
# G0：LLM 剧本输出后
# ---------------------------------------------------------------------------

def check_after_llm(result, *, idx: int, target_duration_sec: int) -> list[dict]:
    """校验 ScriptResult（结构校验之后调用）：时长合计 / 漏台词 / 枚举 / 台词容量。"""
    issues: list[dict] = []
    shots = list(getattr(result, "shots", None) or [])
    target = int(target_duration_sec or 0)

    total = sum(int(getattr(s, "duration_sec", 0) or 0) for s in shots)
    if target > 0 and abs(total - target) / float(target) > DURATION_SUM_TOLERANCE:
        issues.append(_issue(
            f"第{idx}集·镜合计", "g0_duration_sum", "L0",
            f"各镜时长合计 {total} 秒，与目标 {target} 秒偏差超过 10%",
        ))

    for i, shot in enumerate(shots, 1):
        where = f"第{idx}集·镜{i}"
        duration = max(1, int(getattr(shot, "duration_sec", 5) or 5))

        if not (getattr(shot, "lines", None) or []) and _QUOTE_RE.search(
            str(getattr(shot, "scene_desc", "") or "")
        ):
            issues.append(_issue(
                where, "g0_missing_lines", "L1",
                "scene_desc 里有引号对白但 lines 为空，可能漏了台词",
            ))

        emotion = str(getattr(shot, "emotion", "") or "")
        if emotion not in EMOTIONS:
            issues.append(_issue(
                where, "g0_emotion_enum", "L0",
                f"emotion 非法：{emotion or '（空）'}，只能是 {'/'.join(EMOTIONS)}",
            ))
        camera = str(getattr(shot, "camera_move", "") or "")
        if camera not in CAMERA_MOVES:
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
    # W346：对白轮次闸门——按场聚合（一场=一个空间/时段），30 秒最多 3 轮。
    # 超限只要求「拆场不拆镜」：长镜保留，把多余轮次分到下一场，镜数/时长不变。
    groups: dict[str, list] = {}
    for i, shot in enumerate(shots, 1):
        key = str(getattr(shot, "scene_no", "") or "") or f"__solo_{i}"
        groups.setdefault(key, []).append(shot)
    for scene_no, members in groups.items():
        total = sum(max(1, int(getattr(m, "duration_sec", 5) or 5)) for m in members)
        if total <= 0:
            continue
        allowed = max(
            DIALOGUE_ROUNDS_PER_30S,
            DIALOGUE_ROUNDS_PER_30S * int(math.ceil(total / 30.0)),
        )
        rounds = 0
        prev_speaker: int | None = None
        for m in members:
            for line in (getattr(m, "lines", None) or []):
                speaker = int(getattr(line, "speaker_asset_id", 0) or 0)
                if speaker != prev_speaker:
                    rounds += 1
                    prev_speaker = speaker
        if rounds > allowed:
            where = f"第{idx}集·{scene_no} 场"
            issues.append(_issue(
                where, "g0_dialogue_rounds", "L0",
                f"本场 {total} 秒内对白 {rounds} 轮，超过上限 {allowed} 轮"
                f"（超出 {rounds - allowed} 轮）；请**拆场不拆镜**：把超出的对话分到下一场，"
                "镜数与单镜时长不变",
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