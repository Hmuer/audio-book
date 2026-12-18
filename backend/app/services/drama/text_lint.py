"""文本级体检（W195）：剧本/分镜/资产的纯函数 lint + CLI。

设计约束：
- **纯函数优先**：`lint_shots` / `lint_episodes` / `lint_result` 不碰 DB、不调 LLM，
  便于在生成阶段（LLM 结果刚拿到、还没落库）就拦负责人。
- 规则码固定（前端/报表按 code 聚合）：
  `duplicate_scene_desc` `narrator_dialogue` `fragmented_line` `unknown_speaker`
  `asset_not_referenced` `duration_mismatch` `beat_overlap` `unmotivated_spectacle`。
- level：`block` = 应交由生成阶段带纠偏重试；`warn` = 只告警（不阻断）。
- 落库：`persist_lint` 写 `drama_episodes.risk_warn_json`（key=`text_lint`）
  与当前任务 progress（key=`text_lint`），互不覆盖 risk.py 自己的结构。

CLI（只读，不改库）：
    python -m app.services.drama.text_lint --drama <uuid> [--episode <uuid>] [--json]
"""
from __future__ import annotations

import difflib
import json
import re
from typing import Any, Iterable

#: 中文口播速度（字/秒），用于 duration_mismatch 估算
SPEECH_CHARS_PER_SEC = 4.5
#: 同场相邻镜文本相似度阈值（≥ 视为重复描述）
DUP_DESC_RATIO = 0.9
#: 时长偏差阈值
DURATION_DEVIATION = 0.4
#: 台词密度目标（字/秒，来自成片配音语速口径）与全集下限比例
SPEECH_TARGET_PER_SEC = 2.5
DIALOGUE_FLOOR_RATIO = 0.7
#: 跨集承接：低于此值判「断裂」、高于此值判「复读」
BEAT_BREAK_RATIO = 0.25
BEAT_REPEAT_RATIO = 0.85
#: 兼容旧名（W195 用 0.2 判「无关」）
BEAT_LINK_RATIO = BEAT_BREAK_RATIO

_QUOTE_RE = re.compile(r"[「『“\"][^」』”\"]{1,200}[」』”\"]")
#: 旁白行里不该出现的「有人在说话」信号
_DIALOGUE_MARKS = ("你", "您", "吗？", "吗?", "呢", "吧", "啊", "呀")
_INTERJECTIONS = ("哟", "哎", "哼", "哈", "嘿", "喂", "呃", "唉", "呸", "嘻", "切")
#: 句末标点（含引号收尾）
_TERMINAL = tuple("。！？…!?」』”\"")
#: W346：无铺垫奇观词（首次出现必须有动机，见 SCRIPT_PROMPT 规则 18/19）
_SPECTACLE_RE = re.compile(
    r"买下.{0,8}街|整条街|黑卡|一个亿|十个亿|包下.{0,6}店|收购.{0,8}公司|"
    r"买下.{0,6}店|送你一家公司"
)
#: 动机/前因标记（同一段里出现即视为有铺垫）
_MOTIVE_RE = re.compile(
    r"因为|为了|之所以|打算|目的|借口|试探|调查|查清|查账|旧账|报复|复仇|盯上|"
    r"奉命|受雇|还债|救人|炫富|试探他|试探她"
)


def _text(value: Any) -> str:
    return str(value or "").strip()


def similarity(a: str, b: str) -> float:
    """两段文本相似度（0–1）；任一方为空返回 0。"""
    a, b = _text(a), _text(b)
    if not a or not b:
        return 0.0
    return difflib.SequenceMatcher(None, a, b).ratio()


def _issue(code: str, level: str, where: str, message: str,
           **detail: Any) -> dict:
    out = {"code": code, "level": level, "where": where, "message": message}
    detail = {k: v for k, v in detail.items() if v not in (None, "", [], {})}
    if detail:
        out["detail"] = detail
    return out


# ---------------------------------------------------------------------------
# 规则：动机（W346 L1 观测，不拦）
# ---------------------------------------------------------------------------

def lint_motivation(*, beats: Iterable[str] = (), scenes: Iterable[dict] = (),
                    shots: Iterable[dict] = ()) -> list[dict]:
    """无铺垫奇观设定 → L1 告警（`unmotivated_spectacle`，不阻断生成）。

    判据（确定性）：同一段文本里出现奇观词（黑卡/买下整条街/一个亿…），
    且**找不到任何动机/前因标记**（因为/为了/试探/调查/旧账…）→ 命中。
    只看 beats、分场正文、分镜画面描述；同段有动机即不报。
    """
    issues: list[dict] = []
    texts: list[tuple[str, str]] = []
    for i, beat in enumerate(list(beats or []), 1):
        texts.append((f"beats 第{i}拍", _text(beat)))
    for scene in list(scenes or []):
        if not isinstance(scene, dict):
            continue
        no = str(scene.get("scene_no") or "")
        texts.append((f"场 {no or '?'}", _text(scene.get("content"))))
    for shot in list(shots or []):
        if not isinstance(shot, dict):
            continue
        idx = int(shot.get("idx") or 0)
        texts.append((f"镜{idx or '?'}", _text(shot.get("scene_desc"))))
    for where, text in texts:
        if not text:
            continue
        m = _SPECTACLE_RE.search(text)
        if not m or _MOTIVE_RE.search(text):
            continue
        issues.append(_issue(
            "unmotivated_spectacle", "warn", where,
            f"出现无铺垫的奇观设定「{m.group(0)}」：首次出现的金手指/道具/商业行为必须"
            "先给出合乎人设与处境的动机，再落行为与台词",
            excerpt=text[:80], spectacle=m.group(0),
        ))
    return issues


# ---------------------------------------------------------------------------
# 规则：单镜/单集
# ---------------------------------------------------------------------------

def dialogue_shaped(text: str, character_names: Iterable[str] = ()) -> bool:
    """这段文本看起来像「有人在说话」吗（用于挑出被误标 speaker=0 的台词）。"""
    t = _text(text)
    if not t:
        return False
    if _QUOTE_RE.search(t):
        return True
    if t.startswith(_INTERJECTIONS):
        return True
    if any(mark in t[:6] for mark in ("你", "您")):
        return True
    if t.endswith(("？", "?")) and not any(n and n in t for n in character_names):
        # 问句且没有点名角色（第三人称叙述里很少直接发问）
        return True
    if any(t.startswith(mark) for mark in ("我", "咱")) and len(t) <= 24:
        return True
    return False


def _terminal(text: str) -> bool:
    return _text(text).endswith(_TERMINAL)


def lint_shots(shots: list[dict], assets: list[dict] | None = None,
               *, episode_idx: int = 1,
               target_duration_sec: int | None = None) -> list[dict]:
    """shots 每项：{idx, scene_no, scene_desc, duration_sec, asset_ids, lines}。

    assets 每项：{id, kind, name}（kind: character/scene/prop）。
    """
    assets = list(assets or [])
    chars = {int(a["id"]): a for a in assets if a.get("kind") == "character"}
    all_ids = {int(a["id"]) for a in assets}
    names = [a.get("name") or "" for a in assets if a.get("kind") == "character"]
    issues: list[dict] = []

    ordered = sorted(shots or [], key=lambda s: int(s.get("idx") or 0))
    prev = None
    for shot in ordered:
        idx = int(shot.get("idx") or 0)
        where = f"第{episode_idx}集·镜{idx}"
        desc = _text(shot.get("scene_desc"))
        lines = list(shot.get("lines") or [])
        asset_ids = [int(x) for x in (shot.get("asset_ids") or [])]

        # duplicate_scene_desc：同场相邻镜描述几乎一样（换机位/焦点失败）
        if prev is not None and shot.get("scene_no") and shot.get("scene_no") == prev.get(
                "scene_no"):
            ratio = similarity(desc, _text(prev.get("scene_desc")))
            if ratio >= DUP_DESC_RATIO:
                issues.append(_issue(
                    "duplicate_scene_desc", "warn", where,
                    f"与上一镜（镜{int(prev.get('idx') or 0)}）同场且描述重复"
                    f"（相似度 {ratio:.2f}），出图会得到两张几乎一样的画面；"
                    "请换机位/景别/动作焦点",
                    ratio=round(ratio, 3),
                    prev_idx=int(prev.get("idx") or 0),
                ))

        # 台词行规则
        for j, line in enumerate(lines):
            text = _text(line.get("text"))
            if not text:
                continue
            speaker = int(line.get("speaker_asset_id") or 0)
            # narrator_dialogue：旁白 slot 里放的是角色台词
            if speaker == 0 and dialogue_shaped(text, names):
                issues.append(_issue(
                    "narrator_dialogue", "block", where,
                    f"第{j + 1}句被标为旁白（speaker=0），但内容是角色台词"
                    f"「{text[:24]}」，会被旁白音色念出来；请绑定在场角色或改成第三人称叙述",
                    line_index=j, text=text[:60],
                ))
            # unknown_speaker：说话人不在资产表
            if speaker and speaker not in all_ids:
                issues.append(_issue(
                    "unknown_speaker", "block", where,
                    f"第{j + 1}句说话人 id={speaker} 不在资产表中",
                    line_index=j, speaker_asset_id=speaker,
                ))
            # 时长估算（整镜一次性算，见下）；这里只收集行长度

            # fragmented_line（同说话人碎片 / 跨说话人切句）
            if j == 0:
                continue
            prev_line = lines[j - 1]
            prev_text = _text(prev_line.get("text"))
            prev_speaker = int(prev_line.get("speaker_asset_id") or 0)
            if speaker and speaker == prev_speaker:
                if len(text) < 4 or not _terminal(prev_text):
                    issues.append(_issue(
                        "fragmented_line", "block", where,
                        f"第{j}–{j + 1}句同一说话人被切成两段"
                        f"（「{prev_text[-8:]}」+「{text[:8]}」），应合并为一句",
                        line_index=j, text=text[:40],
                    ))
            elif speaker != prev_speaker and not _terminal(prev_text):
                # 前一句没说完就换了人：很像"一句完整的话拆给两个人"
                if not _QUOTE_RE.match(text):
                    issues.append(_issue(
                        "fragmented_line", "block", where,
                        f"第{j}句换了说话人，但上一句未收尾（「{prev_text[-10:]}」），"
                        "疑似把一句完整台词拆给了两个角色",
                        line_index=j, prev_text=prev_text[-40:], text=text[:40],
                    ))

        # duration_mismatch：按台词字数估算口播时长 vs 该镜时长
        dur = int(shot.get("duration_sec") or 0)
        spoken = sum(len(_text(l.get("text"))) for l in lines
                     if int(l.get("speaker_asset_id") or 0) != 0)
        narrated = sum(len(_text(l.get("text"))) for l in lines
                       if int(l.get("speaker_asset_id") or 0) == 0)
        if dur > 0:
            est = (spoken + narrated) / SPEECH_CHARS_PER_SEC
            if est > 0 and abs(est - dur) / dur > DURATION_DEVIATION:
                issues.append(_issue(
                    "duration_mismatch", "warn", where,
                    f"台词 {spoken + narrated} 字估算 {est:.1f}s，镜长 {dur}s，"
                    f"偏差 {abs(est - dur) / dur:.0%}（>40%），配音/字幕会挤或留白",
                    estimated_sec=round(est, 2), duration_sec=dur,
                ))

        # asset_not_referenced：引用了不存在的资产；说话角色未登记
        for aid in asset_ids:
            if aid not in all_ids:
                issues.append(_issue(
                    "asset_not_referenced", "block", where,
                    f"分镜引用了不存在的资产 id={aid}",
                    asset_id=aid,
                ))
        for j, line in enumerate(lines):
            speaker = int(line.get("speaker_asset_id") or 0)
            if speaker and speaker in all_ids and speaker not in chars:
                issues.append(_issue(
                    "asset_not_referenced", "warn", where,
                    f"第{j + 1}句说话人 id={speaker} 不是角色资产（kind 不是 character）",
                    line_index=j, asset_id=speaker,
                ))
        prev = shot

    # dialogue_sparse（W201）：零台词镜 / 单镜台词不足 / 全集台词量不足
    total_spoken = 0
    zero_line = 0
    for shot in ordered:
        idx = int(shot.get("idx") or 0)
        where = f"第{episode_idx}集·镜{idx}"
        dur = int(shot.get("duration_sec") or 0)
        lines = list(shot.get("lines") or [])
        chars = sum(len(_text(l.get("text"))) for l in lines)
        total_spoken += chars
        if not lines:
            zero_line += 1
            issues.append(_issue(
                "dialogue_sparse", "warn", where,
                f"零台词镜（{dur}s），成片这一段没有音轨内容",
                scope="shot", duration_sec=dur,
            ))
            continue
        if dur > 0:
            floor = dur * SPEECH_TARGET_PER_SEC * DIALOGUE_FLOOR_RATIO
            if chars < floor:
                issues.append(_issue(
                    "dialogue_sparse", "warn", where,
                    f"台词 {chars} 字，按 {SPEECH_TARGET_PER_SEC} 字/秒 × {dur}s "
                    f"下限 {floor:.0f} 字，偏少 {1 - chars / max(1.0, floor):.0%}",
                    scope="shot", chars=chars, floor=round(floor),
                ))
    if target_duration_sec:
        target = int(target_duration_sec) * SPEECH_TARGET_PER_SEC * DIALOGUE_FLOOR_RATIO
        if total_spoken < target:
            issues.append(_issue(
                "dialogue_sparse", "warn", f"第{episode_idx}集·全集",
                f"全集合计台词 {total_spoken} 字，按 {target_duration_sec}s × "
                f"{SPEECH_TARGET_PER_SEC} 字/秒 × {DIALOGUE_FLOOR_RATIO:.0%} "
                f"需 ≥{target:.0f} 字（现 {total_spoken / max(1, int(target_duration_sec)):.1f} 字/秒）",
                scope="episode", chars=total_spoken, floor=round(target),
                zero_line_shots=zero_line,
            ))
    return issues


def lint_episodes(episodes: list[dict]) -> list[dict]:
    """episodes 每项：{idx, hook, carry_over}；检查相邻集钩子与承接。"""
    issues: list[dict] = []
    ordered = sorted(episodes or [], key=lambda e: int(e.get("idx") or 0))
    for i in range(1, len(ordered)):
        prev, cur = ordered[i - 1], ordered[i]
        hook = _text(prev.get("hook") or prev.get("closing_hook"))
        carry = _text(cur.get("carry_over"))
        if not hook:
            continue
        if not carry:
            issues.append(_issue(
                "beat_overlap", "warn", f"第{int(cur.get('idx') or i + 1)}集·开头",
                f"上一集结尾有钩子（「{hook[:24]}」），但本集 carry_over 为空，衔接可能断",
                prev_idx=int(prev.get("idx") or 0),
            ))
            continue
        ratio = similarity(hook, carry)
        # W201 P2：双向阈值——<0.25 判「断裂」、>0.85 判「复读」
        if ratio < BEAT_BREAK_RATIO:
            issues.append(_issue(
                "beat_overlap", "block", f"第{int(cur.get('idx') or i + 1)}集·开头",
                f"承接断裂：本集承接（「{carry[:24]}」）与上一集钩子（「{hook[:24]}」）"
                f"相似度仅 {ratio:.2f}（<{BEAT_BREAK_RATIO}），事件/时间/地点对不上",
                ratio=round(ratio, 3), prev_idx=int(prev.get("idx") or 0),
                kind_detail="break",
            ))
        elif ratio > BEAT_REPEAT_RATIO:
            issues.append(_issue(
                "beat_overlap", "block", f"第{int(cur.get('idx') or i + 1)}集·开头",
                f"承接复读：本集承接与上一集钩子相似度 {ratio:.2f}"
                f"（>{BEAT_REPEAT_RATIO}），几乎逐字复述原文",
                ratio=round(ratio, 3), prev_idx=int(prev.get("idx") or 0),
                kind_detail="repeat",
            ))
    return issues


def summarize(issues: list[dict]) -> dict:
    by_code: dict[str, int] = {}
    for it in issues:
        by_code[it["code"]] = by_code.get(it["code"], 0) + 1
    return {
        "total": len(issues),
        "block": sum(1 for x in issues if x.get("level") == "block"),
        "warn": sum(1 for x in issues if x.get("level") == "warn"),
        "by_code": by_code,
    }


# ---------------------------------------------------------------------------
# 生成阶段适配：LLM 结果 → lint / 纠偏提示
# ---------------------------------------------------------------------------

def _shot_dict(spec: Any) -> dict:
    lines = []
    for ln in (getattr(spec, "lines", None) or []):
        lines.append({
            "speaker_asset_id": int(getattr(ln, "speaker_asset_id", 0) or 0),
            "text": _text(getattr(ln, "text", "")),
        })
    return {
        "idx": int(getattr(spec, "idx", 0) or 0),
        "scene_no": getattr(spec, "scene_no", None),
        "scene_desc": _text(getattr(spec, "scene_desc", "")),
        "duration_sec": int(getattr(spec, "duration_sec", 0) or 0),
        "asset_ids": [int(x) for x in (getattr(spec, "asset_ids", None) or [])],
        "lines": lines,
    }


def lint_result(result: Any, assets: list[Any], *, episode_idx: int = 1,
                target_duration_sec: int | None = None) -> list[dict]:
    """LLM ScriptResult（shots 为 pydantic 对象）→ issues。"""
    shots = [_shot_dict(s) for s in (getattr(result, "shots", None) or [])]
    asset_dicts = [{
        "id": int(getattr(a, "id", 0) or 0),
        "kind": getattr(a, "kind", ""),
        "name": getattr(a, "name", ""),
    } for a in (assets or [])]
    return lint_shots(shots, asset_dicts, episode_idx=episode_idx,
                      target_duration_sec=target_duration_sec)


_BLOCKING_CODES = ("narrator_dialogue", "fragmented_line", "unknown_speaker")


def correction_hint(issues: list[dict], *, hard: bool = False) -> str:
    """把 lint issues 拼成下一轮 prompt 的纠偏提示（只带 block 级）。"""
    blocking = [i for i in issues if i.get("level") == "block"]
    if not blocking:
        return ""
    head = ("\n\n【第 2 次格式纠正：台词归属仍然不对，请逐条修正】"
            if hard else "\n\n【格式纠正：台词归属/断句不符合要求】")
    lines = [f"- {i['where']}：{i['message']}" for i in blocking[:12]]
    tail = (
        "\n规则：①旁白（speaker_asset_id=0）只能写非对话的第三人称叙述，"
        "带引号、第二人称、语气词或问句的内容必须绑定在场角色；"
        "②同一个角色连续说完的话不要拆成多行，也不要把一句话拆给两个角色；"
        "③说话人 id 必须是本集已登记的角色资产。"
        "请重新输出**完整** JSON，不要只给改动片段。"
    )
    return head + "\n" + "\n".join(lines) + tail


def dialogue_correction(issues: list[dict]) -> str:
    """台词密度不足时的纠偏提示（W201 P1）。"""
    sparse = [i for i in issues if i.get("code") == "dialogue_sparse"
              and i.get("level") in ("warn", "block")]
    if not sparse:
        return ""
    lines = [f"- {i['where']}：{i['message']}" for i in sparse[:10]]
    return ("\n\n【台词密度纠正】本集合计台词不足，成片会出现长段静默：\n"
            + "\n".join(lines)
            + f"\n请提高台词密度：每镜目标 = duration_sec × {SPEECH_TARGET_PER_SEC} 字/秒"
              f"（±30%），全集合计 ≥ 时长 × {SPEECH_TARGET_PER_SEC} × "
              f"{DIALOGUE_FLOOR_RATIO:.0%} 字；零台词镜最多 1 个。"
              "用角色对白/内心独白补，不要拉长动作描述凑字数。"
              "请重新输出**完整** JSON。")


def beat_correction(prev_hook: str, carry_over: str) -> str:
    """跨集承接断裂/复读时的纠偏提示（W201 P2）。"""
    if not _text(prev_hook):
        return ""
    ratio = similarity(prev_hook, carry_over)
    if BEAT_BREAK_RATIO <= ratio <= BEAT_REPEAT_RATIO:
        return ""
    kind = "断裂" if ratio < BEAT_BREAK_RATIO else "复读"
    return (f"\n\n【跨集承接纠正：{kind}】上一集结尾钩子（{prev_hook[:120]}）与本集 "
            f"carry_over（{carry_over[:120]}）相似度 {ratio:.2f}。"
            "carry_over 必须承接上一集钩子的**事件、时间、地点**并推进一小步，"
            f"但不得逐字复述原文；目标相似度 {BEAT_BREAK_RATIO:.2f}–{BEAT_REPEAT_RATIO:.2f}。"
            "请重写 carry_over。")


# ---------------------------------------------------------------------------
# DB 适配：读库体检 / 落库
# ---------------------------------------------------------------------------

def _script_json_hook(script_json: str | None) -> str:
    try:
        data = json.loads(script_json or "{}")
    except (TypeError, ValueError):
        return ""
    if not isinstance(data, dict):
        return ""
    return _text(data.get("hook") or "")


async def lint_episode_db(drama_id: str, episode_id: str | None = None) -> dict:
    """只读体检：返回 {issues, summary, episodes: {id: idx}}。"""
    from sqlalchemy import select

    from ...db.models import DramaAsset, DramaEpisode, DramaShot
    from ...db.session import get_session_factory

    async with get_session_factory()() as s:
        asset_rows = (await s.execute(
            select(DramaAsset).where(DramaAsset.drama_id == drama_id)
        )).scalars().all()
        asset_dicts = [{"id": int(a.id), "kind": a.kind, "name": a.name}
                       for a in asset_rows]
        ep_query = select(DramaEpisode).where(DramaEpisode.drama_id == drama_id)
        if episode_id:
            ep_query = ep_query.where(DramaEpisode.id == episode_id)
        episodes = (await s.execute(ep_query.order_by(DramaEpisode.idx))).scalars().all()
        from ...db.models import DramaProject as _DP
        _project = await s.get(_DP, drama_id)
        ep_target = int(getattr(_project, "duration_target_sec", 0) or 0) or None
        issues: list[dict] = []
        meta: dict = {}
        if len(episodes) >= 1 and not episode_id:
            issues.extend(lint_episodes([{
                "idx": int(e.idx or 0),
                "hook": _script_json_hook(e.script_json),
                "carry_over": _script_json_hook_carry(e.script_json),
            } for e in episodes]))
        for ep in episodes:
            rows = (await s.execute(
                select(DramaShot).where(DramaShot.episode_id == ep.id)
                .order_by(DramaShot.idx)
            )).scalars().all()
            shots = [{
                "idx": int(r.idx or 0), "scene_no": r.scene_no,
                "scene_desc": r.scene_desc or "",
                "duration_sec": int(r.duration_sec or 0),
                "asset_ids": [int(x) for x in _json_list(r.asset_ids_json)],
                "lines": [{"speaker_asset_id": int(ln.get("speaker_asset_id") or 0),
                           "text": ln.get("text") or ""}
                          for ln in _json_list(r.lines_json)],
            } for r in rows]
            issues.extend(lint_shots(shots, asset_dicts, episode_idx=int(ep.idx or 0),
                                     target_duration_sec=ep_target))
            # W346：集纲/分场/分镜的「无铺垫奇观」L1 观测（只告警，进 risk_warn_json）
            try:
                script_obj = json.loads(ep.script_json or "{}")
            except (TypeError, ValueError):
                script_obj = {}
            beats = script_obj.get("beats") if isinstance(script_obj, dict) else None
            try:
                from . import scenes as scenes_mod

                scene_blocks = scenes_mod.load_scenes(ep.scenes_json)
            except Exception:  # noqa: BLE001 - 解析失败不阻断体检
                scene_blocks = []
            issues.extend(lint_motivation(
                beats=beats if isinstance(beats, list) else [],
                scenes=scene_blocks, shots=shots,
            ))
            meta[str(ep.id)] = int(ep.idx or 0)
    return {"issues": issues, "summary": summarize(issues), "episodes": meta}


def _json_list(raw: str | None) -> list:
    try:
        data = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    return data if isinstance(data, list) else []


def _script_json_hook_carry(script_json: str | None) -> str:
    try:
        data = json.loads(script_json or "{}")
    except (TypeError, ValueError):
        return ""
    if not isinstance(data, dict):
        return ""
    return _text(data.get("carry_over") or "")


async def persist_lint(drama_id: str, episode_id: str, issues: list[dict]) -> dict:
    """把体检结果写进集 risk_warn_json（key=text_lint）与任务 progress（key=text_lint）。

    只合并自己那一段，绝不覆盖 risk.py 写的其它结构。
    """
    from sqlalchemy import select

    from ...db.models import DramaEpisode, DramaGenerationTask
    from ...db.session import get_session_factory

    summary = summarize(issues)
    payload = {"summary": summary, "issues": issues[:200]}
    factory = get_session_factory()
    async with factory() as s:
        episode = await s.get(DramaEpisode, episode_id)
        if episode is not None:
            try:
                current = json.loads(episode.risk_warn_json or "{}")
            except (TypeError, ValueError):
                current = {}
            if not isinstance(current, dict):
                current = {}
            current["text_lint"] = payload
            episode.risk_warn_json = json.dumps(current, ensure_ascii=False)
        tasks = (await s.execute(
            select(DramaGenerationTask).where(
                DramaGenerationTask.drama_id == drama_id,
                DramaGenerationTask.status.in_(("running", "queued")),
            ).order_by(DramaGenerationTask.created_at.desc())
        )).scalars().all()
        if tasks:
            task = tasks[0]
            try:
                progress = json.loads(task.progress_json or "{}")
            except (TypeError, ValueError):
                progress = {}
            if not isinstance(progress, dict):
                progress = {}
            lint_map = progress.get("text_lint")
            if not isinstance(lint_map, dict):
                lint_map = {}
            lint_map[str(episode_id)] = summary
            progress["text_lint"] = lint_map
            task.progress_json = json.dumps(progress, ensure_ascii=False)
        await s.commit()
    return summary


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - CLI
    import argparse
    import asyncio

    parser = argparse.ArgumentParser(description="漫剧文本级体检（只读）")
    parser.add_argument("--drama", required=True)
    parser.add_argument("--episode", default=None)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    result = asyncio.run(lint_episode_db(args.drama, args.episode))
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    print(f"共 {result['summary']['total']} 条：block={result['summary']['block']} "
          f"warn={result['summary']['warn']}")
    for it in result["issues"]:
        print(f"[{it['level']}] {it['code']} {it['where']} — {it['message']}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())