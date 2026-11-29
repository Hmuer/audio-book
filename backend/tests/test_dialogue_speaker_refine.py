"""对白说话人判定纠偏（L1/L2/L5）单元测试。

覆盖用户反馈的几类：群众误配、裁判宣布被归给被点名者、呼语、纯标点无内容、兜底乱抓名字。
"""
from __future__ import annotations


def _dq(chapter_text, inner, speaker="", conf=0.9, known=()):
    from backend.app.services.dialogue import _refine_speaker

    start = chapter_text.find(inner)
    assert start >= 0, f"{inner!r} 不在文本中"
    end = start + len(inner)
    return _refine_speaker(chapter_text, start, end, inner, speaker, conf, set(known))


def test_crowd_speaker_becomes_default():
    ct = "「加油！」甲院众多学员高声呼喊。"
    spk, conf = _dq(ct, "加油！", speaker="宋秋水", conf=0.9, known={"宋秋水"})
    assert spk == ""
    assert conf <= 0.3


def test_announcement_uses_announcer_not_named_person():
    ct = "「丁院李通，挑战丙院吴剑！」"
    spk, _ = _dq(ct, "丁院李通，挑战丙院吴剑！", speaker="李通", conf=0.9,
                 known={"李通", "吴剑", "裁判"})
    assert spk == "裁判"


def test_announcement_without_announcer_falls_to_default():
    ct = "「丁院李通，挑战丙院吴剑！」"
    spk, conf = _dq(ct, "丁院李通，挑战丙院吴剑！", speaker="李通", conf=0.9,
                    known={"李通", "吴剑"})
    assert spk == "" and conf <= 0.3


def test_vocative_not_speaker():
    ct = "「周元，你快走！」"
    spk, _ = _dq(ct, "周元，你快走！", speaker="周元", conf=0.9, known={"周元"})
    assert spk == ""


def test_low_confidence_becomes_default():
    ct = "「好的。」"
    spk, _ = _dq(ct, "好的。", speaker="路人甲", conf=0.4, known={"路人甲"})
    assert spk == ""


def test_normal_attribution_kept():
    ct = "周元沉声道：「我必胜。」"
    spk, conf = _dq(ct, "我必胜。", speaker="周元", conf=0.9, known={"周元"})
    assert spk == "周元" and conf == 0.9


def test_infer_requires_speech_verb():
    from backend.app.services.dialogue import _infer_speaker_from_context

    known = {"周元"}
    # 有"周元说道："→ 认人
    ct1 = "周元说道：「走！」"
    assert _infer_speaker_from_context(ct1, ct1.find("「"), known) == "周元"
    # 只是提到名字、没有说话动词 → 不认人（默认音色）
    ct2 = "众人看着周元，这时「走！」"
    assert _infer_speaker_from_context(ct2, ct2.find("「"), known) == ""


def test_non_speech_quote_dropped():
    from backend.app.services.dialogue import complete_dialogues_with_quotes

    ct = "他说：「你好。」然后沉默「……」。"
    out = complete_dialogues_with_quotes(ct, [], known_names=set())
    texts = [d.text for d in out]
    assert "你好。" in texts
    assert all("……" != t.strip() for t in texts), f"纯标点对白应被丢弃: {texts}"


def test_chapter_has_speakable():
    from backend.app.services.chapter import _has_speakable

    assert _has_speakable("你好") is True
    assert _has_speakable("……") is False
    assert _has_speakable("——？！") is False
    assert _has_speakable("abc123") is True


def test_qa_flags_empty_dialogue():
    from backend.app.services.chapter_qa import assess_chapter_quality

    text = "正文" * 60  # 120 字，无引号
    dialogues = [{"speaker": "甲", "text": "……", "confidence": 0.9}]
    qa = assess_chapter_quality(text, dialogues, duration_ms=30_000)
    assert "empty_dialogue" in qa["reasons"]
    assert qa["empty_dialogue_n"] == 1
