"""脚本：LLM 可插拔，离线模板兜底。

产物：
- `script.md`  ｜口播全文（TTS 输入，纯文本）
- `shownotes.md`（节目简介：话题 + 速览 + 信源链接 + AI 声明）
- `meta.json`（见 store.py）

硬约束（写进 prompt + 后处理双重保证）：
- 只使用给定事实，不编造、不补充外部信息；
- 不做时政/军事/外交评论；
- 有"AI 辅助制作"声明（平台要求，但放在开场价值陈述之后，不喧宾夺主）；
- 总字数受 `DAILY_MAX_SCRIPT_CHARS` 限制（TTS 成本/时长护栏）。
"""
from __future__ import annotations

import logging
import re
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field

from ...ai.base import LLMTruncatedError
from ...core.config import settings
from .types import ScoredTopic, ScriptResult
from .localize import topic_text

logger = logging.getLogger(__name__)

#: 主稿与扩写的输出预算（W446）。原值 8000（主稿）/9000（扩写）在本机 `group/book`
#: 上会被 reasoning 吃满：12-23/24/25/27/29 连续 5 天主稿截断退回模板，12-30 03:03
#: 又一次 `max_tokens=8000 tok_c=8000 resp_chars=261`；12-25 的 502 原文更直接写着
#: 「the whole output spent on reasoning (the request's limit was 8000 tokens:
#: raise max_tokens in the agent…)」。脚本 schema 的段落上限合计约 7000 字，
#: 给到 16000 才能让 reasoning + 正文都装下。
DAILY_SCRIPT_MAX_TOKENS = 16000
#: 仍被截断时的升档上限：同值重发只会再被 reasoning 吃满一次（W446 新增路径）
DAILY_SCRIPT_MAX_TOKENS_CEILING = 24000

_SENTENCE_END = re.compile(r"(?<=[。！？!?；;])")


class DailyScriptLLM(BaseModel):
    """LLM 结构化输出（字段即脚本段落）。"""

    title: str = Field(max_length=40)
    intro: str = Field(max_length=600)
    main: str = Field(max_length=2000)
    sub1: str = Field(max_length=1200)
    sub2: str = Field(max_length=1200)
    quick: str = Field(max_length=1600)
    outro: str = Field(max_length=300)


def _fmt_facts(
    topic: ScoredTopic, index: int,
    localized: dict[str, dict[str, str]] | None = None,
) -> str:
    title, summary = topic_text(topic, localized)
    lines = [
        f"{index}. 标题：{title}",
        f"   来源：{topic.source}",
        f"   摘要：{summary[:300] or '（无摘要）'}",
    ]
    return "\n".join(lines)


def build_prompt(
    topics: dict[str, Any], *, date: str,
    localized: dict[str, dict[str, str]] | None = None,
) -> str:
    main = topics["main"]
    subs = topics["subs"]
    quicks = topics["quicks"]
    parts = [
        "你在为一档 12–15 分钟的科技前沿单人口播播客写脚本（科技为主，包含 AI、芯片、",
        "机器人、航天、生物科技等）。",
        f"日期：{date}。听众：开发者与产品经理。",
        "",
        "【主话题】",
        _fmt_facts(main, 1, localized) if main else "（无）",
        "",
        "【次话题】",
    ]
    for i, t in enumerate(subs, start=1):
        parts.append(_fmt_facts(t, i, localized))
    parts.append("")
    parts.append("【速览（条目数以实际列出为准，每条 1–2 句）】")
    for i, t in enumerate(quicks, start=1):
        parts.append(_fmt_facts(t, i, localized))
    parts.extend([
        "",
        "写作要求：",
        "1. 只用上面给出的事实；不要补充、不要推测、不要编造数字。",
        "2. 聊天感：像跟老朋友聊科技新闻，不是念稿。多用「你」「我」「我们」；"
        "全篇 3–4 处口语过渡（如「其实」「说白了」「你看」「我举个例子」「这话怎么说呢」），不要超过 4 处，"
        "至少 1 处设问/反问（如「你有没有发现…」「这跟我有什么关系？」），但不要每段都用；"
        "**禁止**使用「与此同时」「此外」「综上所述」「值得注意的是」「首先/其次/最后」"
        "这类书面连接词（需要转折时用「另一边」「还有就是」「说到底」）；"
        "单句尽量不超过 35 字；每 2–4 句成一段，段落之间空一行；"
        "不要网络热词、玩梗、夸张情绪；不要念 URL、域名，不要提「积分/评论/点赞/排名」，"
        "不要出现 markdown 标题符号。",
        "3. 全篇 3700–4300 字（少于 3600 字视为不合格，必须重写扩写），对应约 12–14 分钟；"
        "main 约 1400 字，sub1/sub2 各约 650 字，"
        "quick 约 700 字，intro/outro 各 120 字以内。素材少时用「为什么重要 / 谁受影响 / "
        "接下来看什么 / 我举个更直观的例子」展开每个话题，但**不得编造事实、数字与引语**。",
        "4. intro 必须包含节目名「科技前沿日报」与日期；像跟听众打招呼一样开头，"
        "先讲今天有什么值得听，最后用一句中性的「本节目为 AI 辅助制作，内容经人工审核」。"
        "不要在开头强调 AI、也不要写「由 AI 生成」。",
        "5. 不做时政、军事、外交评论；观点与事实分离，不写「据传」「据说」；"
        "不要只谈 AI，芯片、机器人、航天、生物科技、能源等科技议题同样优先。",
        "6. title 不超过 24 字，以中文表达为主（专有名词可保留英文），"
        "不要直译腔（例如不要写「与…新负载」），不含日期，不夸张、不制造悬念。",
        "7. 语气示例（只学感觉，不要照抄）：「各位好，今天是 X 月 X 日。先跟你说个"
        "挺有意思的事：…。你可能会问，这跟我有什么关系？说白了，…。我举个更直观的例子：…。」",
        "8. 写完自查：全篇是否至少有 3 处口语过渡（其实/说白了/你看/我举个例子）？"
        "是否有 1–2 处设问？若没有，补到对应段落里。段落内不要每句都换行，2–4 句连成一段。",
        "9. 输出 JSON：字段 title / intro / main / sub1 / sub2 / quick / outro。",
    ])
    return "\n".join(parts)


def _fallback_sections(
    topics: dict[str, Any], *, date: str,
    localized: dict[str, dict[str, str]] | None = None,
) -> dict[str, str]:
    main = topics["main"]
    subs = topics["subs"]
    quicks = topics["quicks"]
    show = settings.DAILY_SHOW_TITLE or "科技前沿日报"

    intro = (
        f"欢迎收听《{show}》，今天是{date}。我们花十几分钟，聊聊科技领域"
        f"——尤其是人工智能——最值得关注的几件事。本节目为 AI 辅助制作，内容经人工审核。"
    )
    if main:
        intro += f"头条是：{topic_text(main, localized)[0]}。"

    def _topic_block(topic: ScoredTopic) -> str:
        title, summary = topic_text(topic, localized)
        summary = summary or "这条消息的具体细节仍在披露中。"
        return f"{title}。{summary} 这条消息来自{topic.source}。"

    main_text = _topic_block(main) + "我们把它拆开来看：它意味着什么，谁会受影响，以及接下来值得观察什么。" if main else ""
    sub_parts: list[str] = []
    for topic in subs:
        sub_parts.append(_topic_block(topic))
    quick_lines: list[str] = []
    for i, topic in enumerate(quicks, start=1):
        title, summary = topic_text(topic, localized)
        quick_lines.append(f"第{'一二三四五'[i - 1] if i <= 5 else i}条，{title}。{summary[:80]}")
    quick = "接下来是几条速览。" + "".join(quick_lines) if quick_lines else "今天没有更多速览。"

    outro = (
        f"以上就是今天的《{show}》。本节目为 AI 辅助制作、内容经人工审核，"
        f"观点仅供参考，所有事实与信源都列在节目简介里。我们明天见。"
    )
    return {
        "intro": intro,
        "main": main_text,
        "sub1": sub_parts[0] if len(sub_parts) > 0 else "",
        "sub2": sub_parts[1] if len(sub_parts) > 1 else "",
        "quick": quick,
        "outro": outro,
    }


_SPOKEN_REPLACEMENTS = (
    ("与此同时，", "另一边，"),
    ("与此同时", "另一边"),
    ("此外，", "还有就是，"),
    ("此外", "还有就是"),
    ("综上所述，", "说到底，"),
    ("综上所述", "说到底"),
    ("值得注意的是，", "这里值得多看一眼，"),
    ("值得注意的是", "这里值得多看一眼"),
    ("首先，", "先说，"),
    ("其次，", "再说，"),
    ("最后，", "最后说，"),
)


def _polish_spoken(text: str) -> str:
    """把书面连接词换成口语说法（LLM 偶尔不听话，这里兜底）。"""
    out = text or ""
    for old, new in _SPOKEN_REPLACEMENTS:
        out = out.replace(old, new)
    return out


def _assemble(sections: dict[str, str]) -> str:
    parts = [sections.get(k, "").strip() for k in ("intro", "main", "sub1", "sub2", "quick", "outro")]
    return "\n\n".join(p for p in parts if p)


def _truncate(text: str, limit: int) -> str:
    """按句号截断到 limit 以内，避免半句。"""
    if len(text) <= limit:
        return text
    cut = text[:limit]
    matches = list(_SENTENCE_END.finditer(cut))
    if matches:
        return cut[: matches[-1].end()]
    return cut


def _safe_title(raw: str, topics: dict[str, Any]) -> str:
    """LLM 标题的硬约束兜底：不涉安全/降权词、不超长、不带日期。"""
    from .constants import DEMOTE_TERMS, SAFETY_TERMS
    from .score import count_hits

    title = (raw or "").strip().strip("《》")
    bad = count_hits(title, SAFETY_TERMS) or count_hits(title, DEMOTE_TERMS)
    has_date = bool(re.search(r"\d{4}\s*[-年/]", title))
    if not bad and not has_date and 0 < len(title) <= 34:
        return title
    main = topics.get("main")
    short = (main.title if main else "").strip()
    if short and not count_hits(short, SAFETY_TERMS):
        short = re.sub(r"\s+", " ", short)[:24]
    else:
        short = "AI 与科技前沿"
    return f"{settings.DAILY_SHOW_TITLE or '科技前沿日报'}：{short}"


def _build_shownotes(
    title: str, topics: dict[str, Any], *, date: str, used_llm: bool,
    localized: dict[str, dict[str, str]] | None = None,
) -> str:
    show = settings.DAILY_SHOW_TITLE or "科技前沿日报"
    lines = [f"# {title}", "", f"{date} · {show}", ""]
    main = topics["main"]
    if main:
        lines += ["## 本期主话题", f"- [{topic_text(main, localized)[0]}]({main.url}) — {main.source}", ""]
    subs = topics["subs"]
    if subs:
        lines.append("## 次话题")
        for t in subs:
            lines.append(f"- [{topic_text(t, localized)[0]}]({t.url}) — {t.source}")
        lines.append("")
    quicks = topics["quicks"]
    if quicks:
        lines.append("## 速览")
        for t in quicks:
            lines.append(f"- [{topic_text(t, localized)[0]}]({t.url}) — {t.source}")
        lines.append("")
    lines += [
        "## 信源",
        *[
            f"- {t.source}：[{topic_text(t, localized)[0]}]({t.url})"
            for t in [main, *subs, *quicks] if t is not None
        ],
        "",
        "> 本节目为 AI 辅助制作（脚本与语音），内容经人工审核后发布。",
        f"> 脚本生成方式：{'LLM + 规则后处理' if used_llm else '离线模板（未启用 LLM）'}。",
    ]
    return "\n".join(lines)


async def _chat_script(
    llm: Any, prompt: str, *, system_prompt: str, temperature: float,
) -> DailyScriptLLM:
    """调一次结构化脚本输出；**被截断时升档重试一次**（W444/W446 同款口径）。

    W446 之前没有这条路径：`LLMTruncatedError` 和其它异常一样落到「改用模板」，
    于是 8000 预算被 reasoning 吃满就等于「每天出模板」。截断是输出预算问题、
    不是内容问题，所以第二次直接把预算抬到 `DAILY_SCRIPT_MAX_TOKENS_CEILING`，
    且不追加纠正段（模型没有写错，是不给它写的地方）。
    """
    max_tokens = DAILY_SCRIPT_MAX_TOKENS
    for attempt in (1, 2):
        try:
            return await llm.chat_structured(
                prompt,
                DailyScriptLLM,
                system_prompt=system_prompt,
                temperature=temperature,
                max_tokens=max_tokens,
            )
        except LLMTruncatedError as e:
            if attempt == 2:
                raise
            logger.warning(
                "[daily] 脚本输出被截断（max_tokens=%d 已用满），升档到 %d 重试：%s",
                max_tokens, DAILY_SCRIPT_MAX_TOKENS_CEILING, e,
            )
            max_tokens = DAILY_SCRIPT_MAX_TOKENS_CEILING
    raise AssertionError("unreachable")


async def generate_script(
    topics: dict[str, Any], *,
    date: str | None = None,
    show_number: int = 0,
    localized: dict[str, dict[str, str]] | None = None,
) -> ScriptResult:
    """生成脚本：优先 LLM，失败/关闭则模板。"""
    date = date or datetime.now().strftime("%Y-%m-%d")
    used_llm = False
    sections = _fallback_sections(topics, date=date, localized=localized)
    title = ""
    llm = None

    if settings.DAILY_LLM_ENABLED:
        try:
            from ...ai.factory import get_llm

            llm = get_llm()
            out = await _chat_script(
                llm,
                build_prompt(topics, date=date, localized=localized),
                system_prompt=(
                    "你是一位做了十年科技播客的主播，说话像跟朋友聊天：会停顿、会自问自答、"
                    "会举例子，不是念稿。只使用用户提供的事实，"
                    "不编造、不推测、不做时政评论。输出必须是合法 JSON。"
                ),
                temperature=0.65,
            )
            sections = {
                "intro": out.intro,
                "main": out.main,
                "sub1": out.sub1,
                "sub2": out.sub2,
                "quick": out.quick,
                "outro": out.outro,
            }
            title = out.title.strip()
            used_llm = True
        except Exception as e:  # LLM 不可用/配额/校验失败都退回模板
            logger.warning("[daily] LLM 脚本失败，改用模板: %s: %s", type(e).__name__, e)

    sections = {k: _polish_spoken(v) for k, v in sections.items()}
    text = _assemble(sections)

    # 篇幅兜底：LLM 偶尔只写 2000 多字（约 7 分钟），自动重写扩写一次
    min_chars = int(settings.DAILY_SCRIPT_MIN_CHARS or 3400)
    if used_llm and llm is not None and len(text) < min_chars:
        try:
            logger.warning("[daily] 脚本仅 %d 字（< %d），触发一次扩写重试", len(text), min_chars)
            expand_prompt = (
                build_prompt(topics, date=date, localized=localized)
                + f"\n\n【长度不合格】上一版只有 {len(text)} 字，远低于 3700–4300 字。"
                "请重写并扩写：每个话题补充背景、为什么重要、谁受影响、接下来观察什么、"
                "一个具体例子；不要重复，不要编造，最终不少于 3800 字。"
            )
            out2 = await _chat_script(
                llm, expand_prompt,
                system_prompt=(
                    "你是一位做了十年科技播客的主播，像跟朋友聊天一样讲科技："
                    "会停顿、会自问自答、会举例子。只使用用户提供的事实，输出合法 JSON。"
                ),
                temperature=0.6,
            )
            sections2 = {
                "intro": out2.intro, "main": out2.main, "sub1": out2.sub1,
                "sub2": out2.sub2, "quick": out2.quick, "outro": out2.outro,
            }
            text2 = _assemble({k: _polish_spoken(v) for k, v in sections2.items()})
            if len(text2) > len(text):
                text = text2
                if out2.title.strip():
                    title = out2.title.strip()
                logger.info("[daily] 扩写后 %d 字", len(text2))
        except Exception as e:  # 扩写失败不阻塞出片
            logger.warning("[daily] 扩写重试失败: %s: %s", type(e).__name__, e)
    if show_number > 0:
        text = text.replace("我是你的 AI 主播。", f"我是你的 AI 主播。这是第 {show_number} 期。", 1)
    text = _truncate(text, int(settings.DAILY_MAX_SCRIPT_CHARS or 4200))

    if not title:
        main = topics["main"]
        short = (topic_text(main, localized)[0] if main else "科技与前沿").strip()
        title = f"{settings.DAILY_SHOW_TITLE or '科技前沿日报'}：{short[:28]}"
    title = _safe_title(title, topics)

    shownotes = _build_shownotes(
        title, topics, date=date, used_llm=used_llm, localized=localized,
    )
    return ScriptResult(
        title=title,
        text=text,
        shownotes=shownotes,
        sections=sections,
        used_llm=used_llm,
    )
