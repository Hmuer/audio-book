"""
章节 segment 构建：把一章的文本 + 对白 anchor 切成 TTS 段（title / narrator / dialogue / silence）。

【注意】单章链路（prepare_chapter / synthesize_chapter）已移除。
- 旧单章模式 / 旧整本模式（services/book.py、/api/chapter/*、/api/book/*）已废弃删除。
- 现在唯一入口：项目制（Project → Build → BuildArtifact）。
- Project 制的章节识别、角色识别、对白归属走 services/project.py，分章走 services/book_split.py（正则 + 硬切，不调 LLM）。
"""
from __future__ import annotations

import re
from pydantic import BaseModel

SILENCE_AFTER_TITLE_MS = 1500
SILENCE_BETWEEN_SEGMENTS_MS = 250

# 单段最大字符数（超过自动按句读边界切分）。
# 动机：没有对白的章节会生成一整段数千字的旁白段，一次性发给 TTS——
# 超出厂商长文本上限即整章失败（降级为 1 秒静音占位）。切分后单段失败
# 只损失一小段，且更符合 TTS 的自然句读节奏。
DEFAULT_MAX_SEGMENT_CHARS = 600

_SENTENCE_END = "。！？；!?;…\n"
# 句末标点后可跟随的收尾引号/括号（切分点放在引号之后）
_CLOSERS = "」』\"'））》"

_SPEAKABLE_RE = re.compile(r"[\u4e00-\u9fffA-Za-z0-9]")


def _has_speakable(text: str | None) -> bool:
    """是否含可朗读文字（中文/字母/数字）；纯标点/省略号 → False（不合成）。"""
    return bool(_SPEAKABLE_RE.search(text or ""))


def _split_long_text(text: str, max_chars: int) -> list[str]:
    """按句读边界把超长文本切成 ≤max_chars 的子段。

    规则：
    1. 先按段落（换行）分组；
    2. 段内超长时按句末标点（含其后引号）累积切分；
    3. 单句仍超长（无标点的极限情况）才硬切。
    """
    text = text.strip()
    if not text:
        return []
    if len(text) <= max_chars:
        return [text]

    parts: list[str] = []
    buf = ""

    def _flush():
        nonlocal buf
        if buf.strip():
            parts.append(buf.strip())
        buf = ""

    # 1) 段落切分
    paragraphs = [p for p in text.split("\n") if p.strip()]
    for para in paragraphs:
        if len(para) <= max_chars and len(buf) + len(para) + 1 <= max_chars:
            buf = f"{buf}\n{para}" if buf else para
            continue
        _flush()
        if len(para) <= max_chars:
            buf = para
            continue
        # 2) 句子切分
        sentences: list[str] = []
        cur = ""
        i = 0
        while i < len(para):
            ch = para[i]
            cur += ch
            i += 1
            if ch in _SENTENCE_END:
                # 吸收紧跟的收尾引号/括号（如 …。"／…！」），避免引号被切到下一段
                while i < len(para) and para[i] in _CLOSERS:
                    cur += para[i]
                    i += 1
                sentences.append(cur)
                cur = ""
        if cur.strip():
            sentences.append(cur)
        # 3) 句子累积成段
        seg = ""
        for sen in sentences:
            if not seg:
                seg = sen
            elif len(seg) + len(sen) <= max_chars:
                seg += sen
            else:
                parts.append(seg.strip())
                seg = sen
            if len(seg) > max_chars * 2:
                # 单句超长兜底硬切
                while len(seg) > max_chars:
                    parts.append(seg[:max_chars].strip())
                    seg = seg[max_chars:]
        if seg.strip():
            parts.append(seg.strip())
    _flush()
    return [p for p in parts if p]

# 判定 ch.title 本身是否已经带了"第X章/序章/楔子"等章节标识前缀。
# 如果已经带了，标题段就直接读 ch.title，不再重复拼 f"第{idx+1}章 {title}"，
# 否则会出现"第2章 第一章 林轩"这种双重章节号朗读。
# 注意：字符组里不含"部"，因为硬切兜底标题『第 N 部分』中的"部"不是真正的章节前缀；
# 如需要『第一部 XXX』这种册级命中，用户可在 config.py CHAPTER_SPLIT_PATTERNS 中自定义。
_TITLE_HAS_CH_PREFIX_NUM = re.compile(
    r"^\s*第[ \t]*[零〇一二三四五六七八九十百千0-9]+[ \t]*(章|回|节|卷|篇)(?!分)"
)
_TITLE_HAS_CH_PREFIX_SPECIAL = re.compile(
    r"^\s*(序章|楔子|引子|前言|序言|尾声|终章|后记|缘起|题辞|自叙|番外篇?|番外|结尾语|写在最后|附录)"
)
# 英文标题前缀兜底（Chapter / Vol / Ep. 等）
_TITLE_HAS_CH_PREFIX_EN = re.compile(
    r"^\s*(Chapter|Episode|Ep|Volume|Vol|Ch)[\s\.\-:：]",
    re.IGNORECASE,
)
_UNTITLED_PART_RE = re.compile(r"^第\s*\d+\s*部分$")


def _title_tts_text(ch: "Chapter") -> str:
    """根据标题内容生成 TTS 朗读文本，避免"第X章 第一章 XXX"双重章节号。

    规则：
    - 标题本身已是『第X章 XXX』/『序章 XXX』/『Chapter X』→ 直接读原文
    - 无标题短篇的『正文』不朗读；按字数切分的『第 N 部分』直接朗读
    - 其他无章节标识的标题才拼上章节序号
    """
    title = (ch.title or "").strip()
    if not title or title == "正文":
        return ""
    if _UNTITLED_PART_RE.fullmatch(title):
        return title
    if (
        _TITLE_HAS_CH_PREFIX_NUM.match(title)
        or _TITLE_HAS_CH_PREFIX_SPECIAL.match(title)
        or _TITLE_HAS_CH_PREFIX_EN.match(title)
    ):
        # 原文已带章节标识，直接用
        return title
    # 没有章节标识的原文标题加前缀
    return f"第{ch.idx + 1}章 {title}"


_QUOTE_WRAP_PAIRS = (("「", "」"), ("『", "』"), ("“", "”"), ('"', '"'))


def _resolve_dialog_span(chapter_text: str, dlg, search_from: int = 0):
    """把一条对白解析成原文中的 [start, end) 区间（用于从旁白中排除）。

    优先采信精确命中的 anchor；否则用对白文本/带引号文本在原文定位。
    解析失败返回 None（该条不参与切分）。
    """
    ch_len = len(chapter_text)
    at = (getattr(dlg, "anchor_text", "") or "").strip()
    dt = (getattr(dlg, "text", "") or "").strip()
    s = int(getattr(dlg, "anchor_start", 0) or 0)
    e = int(getattr(dlg, "anchor_end", 0) or 0)
    if at and 0 <= s < e <= ch_len and chapter_text[s:e] == at:
        return s, e
    needles: list[str] = []
    if at:
        needles.append(at)
    if dt:
        for o, c in _QUOTE_WRAP_PAIRS:
            needles.append(f"{o}{dt}{c}")
        needles.append(dt)
    for n in needles:
        if not n:
            continue
        p = chapter_text.find(n, search_from)
        if p < 0:
            p = chapter_text.find(n)
        if p >= 0:
            return p, p + len(n)
    if 0 <= s < ch_len:
        e2 = e if e > s else min(ch_len, s + max(len(dt), 1))
        return s, min(e2, ch_len)
    return None


class Chapter(BaseModel):
    idx: int
    title: str
    text: str


class _Segment(BaseModel):
    """合成内部 segment：title/narrator/dialogue/silence"""
    kind: str
    chapter_idx: int
    idx: int  # 全局 segment_index
    speaker: str | None = None
    voice_id: str | None = None
    text: str = ""
    confidence: float | None = None
    silence_ms: int = 0  # kind=silence 时用
    # 情感/语气（合成时透传 TTS）：空串 = provider 默认
    emotion: str = ""
    instruction: str = ""


def _build_segments_for_chapter(
    ch: Chapter,
    dialogues: list,  # 本章的对白（已按 anchor_start 排序；DbDialogue 或 ProjectDialogue 均可，字段兼容）
    narrator_voice_id: str,
    voice_assignments: dict[str, str],
    segment_overrides: dict[int, str] | None,
    start_idx: int,
    *,
    narrator_emotion: str = "",
    narrator_instruction: str = "",
) -> tuple[list[_Segment], int]:
    """
    把一章切成：title(+1.5s静音) + 对白/旁白交替段 + 段间短静音
    返回 (segments, next_start_idx)

    情感参数（可选）：
    - narrator_emotion / narrator_instruction：标题与旁白段的 emotion / instruction_text
    - 对白段的语气完全由对白对象自带的 instruction（ProjectDialogue.instruction，
      prepare 阶段 LLM 按每句对白内容生成）决定，**不与角色绑定**：为空时不下发
      指令、用 provider 默认语气，也不回落旁白/角色级配置。
    """
    narrator_style = {"emotion": narrator_emotion or "", "instruction": narrator_instruction or ""}

    def _max_chars() -> int:
        try:
            from ..core.config import settings
            return max(100, int(getattr(settings, "TTS_MAX_SEGMENT_CHARS", 0) or DEFAULT_MAX_SEGMENT_CHARS))
        except Exception:
            return DEFAULT_MAX_SEGMENT_CHARS

    max_seg_chars = _max_chars()

    def _append_text_segs(
        segs_out: list[_Segment],
        *,
        kind: str,
        idx_holder: list[int],
        voice_id: str,
        text: str,
        speaker: str | None = None,
        confidence: float | None = None,
    ) -> None:
        """追加文本段（title/narrator，用旁白风格）；超长自动按句读切分成同 voice/情感的多个子段。"""
        for piece in _split_long_text(text, max_seg_chars):
            if not _has_speakable(piece):
                continue  # L5：纯标点/省略号不生成 TTS 段
            segs_out.append(_Segment(
                kind=kind,
                chapter_idx=ch.idx,
                idx=idx_holder[0],
                speaker=speaker,
                voice_id=voice_id,
                text=piece,
                confidence=confidence,
                emotion=narrator_style["emotion"],
                instruction=narrator_style["instruction"],
            ))
            idx_holder[0] += 1

    segs: list[_Segment] = []
    idx = start_idx

    # 1. 标题段
    # - "正文"：无标题短篇的占位标题，不读
    # - 其他情况用 _title_tts_text() 智能拼，避免重复章节号
    title_tts = _title_tts_text(ch)
    if title_tts:
        _append_text_segs(segs, kind="title", idx_holder=[idx], voice_id=narrator_voice_id, text=title_tts)
        idx = segs[-1].idx + 1
        segs.append(_Segment(
            kind="silence", chapter_idx=ch.idx, idx=idx, silence_ms=SILENCE_AFTER_TITLE_MS,
        ))
        idx += 1

    # 2. 解析对白区间（单调、去重叠），按区间切旁白/对白。
    #    关键：旁白区 = 文本中「对白区间之外」的部分 → 旁白**结构上不可能**包含
    #    对白原文，从根本上消除「旁白读一遍、对白再读一遍」的重复播放。
    chapter_len = len(ch.text)
    resolved: list[tuple[int, int, object]] = []
    probe = 0
    for dlg in dialogues:
        span = _resolve_dialog_span(ch.text, dlg, probe)
        if span is None:
            continue
        resolved.append((span[0], span[1], dlg))
        probe = max(probe, span[1])
    resolved.sort(key=lambda x: x[0])
    # 去重叠：M1 之后区间本就不重叠；旧数据重叠时保留靠前者，避免重复朗读。
    clean: list[tuple[int, int, object]] = []
    last_end = 0
    for s, e, dlg in resolved:
        if s < last_end:
            continue
        clean.append((s, e, dlg))
        last_end = e

    cursor = 0
    for s, e, dlg in clean:
        # narrator 段：[cursor, s)
        if s > cursor:
            narrator_text = ch.text[cursor:s].strip()
            if narrator_text:
                _append_text_segs(
                    segs, kind="narrator", idx_holder=[idx],
                    voice_id=narrator_voice_id, text=narrator_text,
                )
                idx = segs[-1].idx + 1
                segs.append(_Segment(
                    kind="silence", chapter_idx=ch.idx, idx=idx,
                    silence_ms=SILENCE_BETWEEN_SEGMENTS_MS,
                ))
                idx += 1

        # dialogue 段：对白文本（去引号后的 text），情绪/指令逐段透传
        speaker = getattr(dlg, "speaker", None)
        seg_voice_id = voice_assignments.get(speaker or "", narrator_voice_id)
        dlg_emotion = (getattr(dlg, "emotion", "") or "").strip()
        dlg_instruction = (getattr(dlg, "instruction", "") or "").strip()
        dlg_pieces = [p for p in _split_long_text(getattr(dlg, "text", ""), max_seg_chars) if _has_speakable(p)]
        for piece in dlg_pieces:
            segs.append(_Segment(
                kind="dialogue", chapter_idx=ch.idx, idx=idx,
                speaker=speaker,
                voice_id=seg_voice_id,
                text=piece,
                confidence=getattr(dlg, "confidence", None),
                emotion=dlg_emotion,
                instruction=dlg_instruction,
            ))
            idx += 1
        if dlg_pieces:
            segs.append(_Segment(
                kind="silence", chapter_idx=ch.idx, idx=idx,
                silence_ms=SILENCE_BETWEEN_SEGMENTS_MS,
            ))
            idx += 1
        cursor = max(cursor, e)

    # 收尾 narrator
    if cursor < chapter_len:
        tail = ch.text[cursor:].strip()
        if tail:
            _append_text_segs(
                segs, kind="narrator", idx_holder=[idx],
                voice_id=narrator_voice_id, text=tail,
            )
            idx = segs[-1].idx + 1

    return segs, idx
