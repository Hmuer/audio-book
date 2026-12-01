"""记忆装配（P0 简化版）。

P0 只做「最近 K 章摘要 + 设定 + 角色 + 本章章纲」的文本拼装；
RAG 事实锚点/双轨台账等留待 P1（见 docs/ai-novel-creation/04 §3）。
"""
from __future__ import annotations

import json


def _as_text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False)
    except Exception:
        return str(value)


def format_bible(bible: dict | None) -> str:
    if not bible:
        return "（无）"
    parts = []
    if bible.get("world"):
        parts.append(f"世界观：{bible['world']}")
    if bible.get("power_system"):
        parts.append("力量体系：" + _as_text(bible["power_system"]))
    if bible.get("factions"):
        parts.append("势力：" + _as_text(bible["factions"]))
    if bible.get("glossary"):
        parts.append("术语：" + _as_text(bible["glossary"]))
    return "\n".join(parts) or _as_text(bible)


def format_characters(characters: list | None) -> str:
    if not characters:
        return "（无）"
    lines = []
    for c in characters:
        if not isinstance(c, dict):
            continue
        lines.append(
            f"- {c.get('name','')}（{c.get('role','')}）：{c.get('personality','')}；目标：{c.get('goal','')}"
        )
    return "\n".join(lines) or _as_text(characters)


def format_recent_summaries(summaries: list[dict] | None, k: int = 8) -> str:
    if not summaries:
        return "（无，本章为开篇）"
    recent = summaries[-int(k or 8):]
    lines = []
    for s in recent:
        if isinstance(s, dict):
            idx = s.get("chapter_idx", "")
            summary = s.get("summary", s)
            lines.append(f"第{idx}章：{_as_text(summary)}")
        else:
            lines.append(_as_text(s))
    return "\n".join(lines)


def format_chapter_plan(plan: dict | None) -> str:
    if not plan:
        return "（无）"
    return _as_text(plan)
