"""小说章节质检（P0：硬规则 + 质量评分）。

设计（见 docs/ai-novel-creation/04 §4）：
- 硬规则：字数下限、占位词、截断、AI 句式——纯函数、零成本、可单测；
- 质量分：0-100 综合分，>=阈值 pass，50-74 revise，<50 或含 high 问题 needs_human；
- LLM 一致性检查由 orchestrator 用 chapter_check 模板另行调用，本模块只合并分数。
"""
from __future__ import annotations

import re

from .schemas import QAIssue, QAReport

PLACEHOLDER_TOKENS = (
    "主角", "男主", "女主", "反派", "配角", "角色A", "角色B", "角色C",
    "某人", "路人甲", "路人乙",
)

AI_PATTERNS = (
    "首先", "其次", "最后，", "综上所述", "总而言之", "毫无疑问", "事实上，",
    "与此同时", "由此可见", "不由得", "不禁", "嘴角微微上扬", "眼中闪过一丝",
    "眼中闪过一抹", "心中暗道", "空气仿佛凝固",
)

_TERMINAL_PUNCT = "。！？….!?;；"
_END_MARKERS = ("（本章完）", "(本章完)", "—本章完—", "-本章完-", "【本章完】", "本章完")
_CLOSERS = "”’\"'」』）】》"


def count_chinese_words(text: str) -> int:
    """中文字数：汉字 + 数字字母串按词粗略计。"""
    text = text or ""
    chinese = len(re.findall(r"[\u4e00-\u9fff]", text))
    # 英文/数字串按词
    words = len(re.findall(r"[A-Za-z0-9]+", text))
    return chinese + words


def _truncated(text: str) -> bool:
    orig = (text or "").strip()
    if not orig:
        return True
    # 引号不配对（用原始文本判断，避免剥除结尾引号造成误判）
    if orig.count("「") != orig.count("」"):
        return True
    if orig.count("“") != orig.count("”"):
        return True
    t = orig
    # 去掉模型常见的完结标记，再判断真正的正文结尾
    for marker in _END_MARKERS:
        if t.endswith(marker):
            t = t[:-len(marker)].rstrip()
            break
    # 允许正文以引号/括号收尾（如对话结尾 “……”）
    while t and t[-1] in _CLOSERS:
        t = t[:-1].rstrip()
    if not t:
        return True
    return t[-1] not in _TERMINAL_PUNCT


def hard_scan(text: str, word_target: int) -> dict:
    t = text or ""
    wc = count_chinese_words(t)
    placeholders = [p for p in PLACEHOLDER_TOKENS if p in t]
    ai_hits = [p for p in AI_PATTERNS if p in t]
    return {
        "word_count": wc,
        "word_target": int(word_target or 0),
        "placeholders": placeholders,
        "ai_hits": ai_hits,
        "truncated": _truncated(t),
        "word_compliance": 100.0 if word_target <= 0 else min(100.0, wc / (0.85 * word_target) * 100.0),
        "ai_penalty": min(100.0, len(ai_hits) * 5.0),
    }


def ai_flavor_score(scan: dict) -> float:
    """0-100，越高越不像 AI。"""
    return max(0.0, 100.0 - float(scan.get("ai_penalty", 0.0)))


def combine_scores(scan: dict, llm_scores: dict | None) -> tuple[float, str]:
    """按 04 §4.4 权重合成总分并给 verdict。"""
    llm = llm_scores or {}
    consistency = float(llm.get("consistency", 75) or 0)
    character = float(llm.get("character", 75) or 0)
    plot = float(llm.get("plot", 75) or 0)
    world = float(llm.get("world", 75) or 0)
    readability = float(llm.get("readability", 75) or 0)
    hook = float(llm.get("hook", 75) or 0)

    hard = (
        float(scan.get("word_compliance", 100)) * 0.15
        + (0.0 if scan.get("placeholders") else 100.0) * 0.10
        + (0.0 if scan.get("truncated") else 100.0) * 0.10
        + ai_flavor_score(scan) * 0.05
    )  # 40 分
    llm_part = (
        consistency * 0.20 + character * 0.15 + plot * 0.10
        + world * 0.05 + readability * 0.05 + hook * 0.05
    )  # 60 分
    total = round(hard + llm_part, 2)
    threshold = 75.0
    try:
        from ...core.config import settings
        threshold = float(settings.NOVEL_QUALITY_THRESHOLD or 75.0)
    except Exception:
        pass
    if scan.get("placeholders") or scan.get("truncated"):
        verdict = "needs_human"
    elif total >= threshold:
        verdict = "pass"
    elif total >= 50:
        verdict = "revise"
    else:
        verdict = "needs_human"
    return total, verdict


def evaluate(text: str, word_target: int, llm_scores: dict | None = None) -> QAReport:
    scan = hard_scan(text, word_target)
    total, verdict = combine_scores(scan, llm_scores)
    issues: list[QAIssue] = []
    if scan.get("placeholders"):
        issues.append(QAIssue(
            dimension="placeholder", severity="high",
            evidence=", ".join(scan["placeholders"]),
            suggestion="把占位词替换为真实角色名",
        ))
    if scan.get("truncated"):
        issues.append(QAIssue(dimension="truncation", severity="high", evidence="章节疑似未完整结束",
                              suggestion="补全结尾"))
    if scan.get("ai_hits"):
        issues.append(QAIssue(dimension="ai_flavor", severity="medium",
                              evidence=", ".join(scan["ai_hits"]), suggestion="去除 AI 套话"))
    scores = {
        "overall": total,
        "word_count": scan["word_count"],
        "word_count_compliance": round(scan["word_compliance"], 2),
        "ai_flavor": round(ai_flavor_score(scan), 2),
        "consistency": float((llm_scores or {}).get("consistency", 75) or 0),
        "character": float((llm_scores or {}).get("character", 75) or 0),
        "plot": float((llm_scores or {}).get("plot", 75) or 0),
        "world": float((llm_scores or {}).get("world", 75) or 0),
        "readability": float((llm_scores or {}).get("readability", 75) or 0),
        "hook": float((llm_scores or {}).get("hook", 75) or 0),
    }
    return QAReport(scores=scores, issues=issues, verdict=verdict)
