"""
Mock LLM / TTS Provider，用于 pytest 离线测试。
不依赖真实 API Key。
"""
from __future__ import annotations
from typing import Any, Type, TypeVar
from pydantic import BaseModel
from pathlib import Path

from backend.app.ai.base import BaseLLMProvider, BaseTTSProvider
from backend.app.core.mp3_util import make_silent_mp3

T = TypeVar("T", bound=BaseModel)


class MockLLMProvider(BaseLLMProvider):
    """
    根据被调场景的 output_schema 返回构造好的合法假数据，
    确保所有业务 service 端到端可测试。
    """

    name = "mock_llm"

    def __init__(self):
        self.calls: list[dict] = []

    async def chat_text(
        self,
        prompt: str,
        *,
        system_prompt: str | None = None,
        temperature: float = 0.8,
        max_tokens: int = 4000,
        model: str | None = None,
        max_retries: int = 3,
        usage_sink=None,
    ):
        """Mock 纯文本生成（小说正文用）。"""
        from backend.app.ai.base import LLMUsage, LLMTextResult

        self.calls.append({"prompt": prompt, "schema": "text"})
        if "__EMPTY_TEXT__" in prompt:
            text = ""
        else:
            text = "这是由 MockLLM 生成的章节正文。" * 20
        usage = LLMUsage(
            tokens_in=max(1, len(prompt) // 2),
            tokens_out=max(1, len(text) // 2),
            model=model or "mock-model",
        )
        if usage_sink is not None:
            usage_sink(usage)
        return LLMTextResult(text=text, usage=usage, finish_reason="stop")

    async def chat_structured(
        self,
        prompt: str,
        output_schema: Type[T],
        *,
        system_prompt: str | None = None,
        temperature: float = 0.2,
        max_tokens: int = 8000,
        use_fast_model: bool = False,
        max_retries: int = 3,
    ) -> T:
        self.calls.append({"prompt": prompt, "schema": output_schema.__name__})

        schema_name = output_schema.__name__

        # 「灵感」功能：打分 / 提炼。prompt 里的信号 JSON 形如 {"id": "s0_ab12cd34", ...}
        if schema_name in ("ScoreBatchResult", "DistilledInspiration"):
            import json as _json
            import re as _re
            sids = _re.findall(r'"id":\s*"(s\d+_[0-9a-f]{6,})"', prompt)
            if schema_name == "ScoreBatchResult":
                return output_schema.model_validate({"items": [
                    {"id": sid, "heat": 80, "gap": 70, "competition": 50,
                     "feasibility": 80, "reason": "多源共振，题材上升期"}
                    for sid in sids
                ]})
            return output_schema.model_validate({
                "title": "被宗门除名后我靠养猪成圣",
                "logline": "被逐出宗门的杂役弟子，靠一头会说话的猪逆袭成圣。",
                "recommended_type": "drama",
                "audience": "male",
                "audience_detail": "18-30 岁男性，通勤/睡前刷竖屏短剧",
                "genre_major": "玄幻",
                "genre_minor": "东方玄幻",
                "theme": "底层逆袭与反套路金手指",
                "hook": "被逐出宗门那天，只有一头猪开口叫了他一声主人。",
                "protagonist_json": {
                    "identity": "青云宗杂役弟子", "desire": "重新修炼、证明自己",
                    "obstacle": "灵根被废、宗门驱逐", "golden_finger": "一头会说话、能预知机缘的猪",
                },
                "rhythm": "每 30 秒一个小反转，每集结尾一个打脸钩子",
                "platform_advice": "抖音/快手竖屏；番茄漫剧频道",
                "monetization_advice": "平台分账 + 付费解锁",
                "scale_json": {"episodes": 10, "duration_sec": 90},
                "novel_payload": {
                    "audience": "male", "genre": "玄幻", "subgenre": "东方玄幻",
                    "theme": "杂役弟子被逐出宗门后，靠一头会说话的猪踏上修仙路。" * 12,
                    "notes": "节奏快、打脸密、避免苦大仇深",
                    "target_chapters": 20, "words_per_chapter": 2500,
                },
                "drama_payload": {
                    "style": "2D国漫厚涂", "episodes_target": 10,
                    "duration_target_sec": 90, "aspect_ratio": "9:16",
                    "visual_refs": "金色宗门、青色灵光、粗粝麻衣",
                },
                "scores": {"heat": 80, "competition": 50, "gap": 70, "feasibility": 80, "total": 75},
                "source_ids": sids[:3] if len(sids) >= 3 else sids,
            })

        # 「AI 漫剧」：剧本分镜 / 资产设定
        if schema_name == "ScriptResult":
            shots = [
                {"idx": i, "scene_desc": f"第 {i} 镜画面描述", "asset_ids": [1],
                 "scene_asset_id": 9, "emotion": "calm", "camera_move": "static",
                 "duration_sec": 5,
                 "lines": [{"speaker_asset_id": 0, "text": f"第 {i} 句台词", "emotion": "calm"}]}
                for i in range(1, 13)
            ]
            return output_schema.model_validate({
                "title": "除名之日", "synopsis": "杂役弟子被逐出宗门，一头会说话的猪开口叫他主人。",
                "prev_summary": "少年与猪踏上修仙路。", "shots": shots,
            })

        if schema_name == "AssetResult":
            return output_schema.model_validate({
                "characters": [
                    {"name": "林小凡", "gender": "male", "desc": "被逐杂役弟子",
                     "locked_prompt": "清秀少年，粗布麻衣，眼神坚毅，腰间别着一把生锈柴刀"},
                    {"name": "猪九戒", "gender": "unknown", "desc": "会说话的猪",
                     "locked_prompt": "金色毛发的猪，体型圆润，眼睛闪着金光，神态灵动"},
                ],
                "scenes": [
                    {"name": "青云宗大殿外", "desc": "暴雨中的宗门广场",
                     "locked_prompt": "暴雨如注的宗门广场，青石板路，远处巍峨殿宇，阴云压顶"},
                ],
            })

        if schema_name == "BookMetadata":
            return output_schema.model_validate({
                "category": "女频" if "已有人工分类（必须沿用）：女频" in prompt else "文学",
                "tags": ["成长", "温暖", "人生"],
                "selling_points": "以细腻的人物关系呈现成长。",
                "description": "一部围绕成长与选择展开的作品，讲述人物如何面对生活中的变化。",
                "narrator_voice_id": "",
            })

        # Polish: 默认 is_reasonable=true。测试 2 通过 "过度修改标记" 让其返回 false
        if schema_name == "PolishResult":
            # H-25：顺带产出人物名单（扫描测试文本里的固定角色名 + 角色N号标记）
            mentions = _mock_mentions_from_text(_extract_raw_from_prompt(prompt))
            if "__FORCE_UNREASONABLE__" in prompt:
                # 模拟 LLM 过度修改了文风（把『』改成「」），自我评估 is_reasonable=false
                raw = _extract_raw_from_prompt(prompt).replace("__FORCE_UNREASONABLE__", "")
                modified = raw.replace("『", "「").replace("』", "」")
                return output_schema.model_validate({
                    "polished_text": modified,
                    "is_reasonable": False,
                    "reason": "擅自修改引号风格，属于过度修改。",
                    "characters_mentioned": mentions,
                })
            if "『我……我不知道。』" in prompt:
                # 原封不动回退，模拟没有错字
                return output_schema.model_validate({
                    "polished_text": _extract_raw_from_prompt(prompt),
                    "is_reasonable": True,
                    "reason": "无需修改",
                    "characters_mentioned": mentions,
                })
            raw = _extract_raw_from_prompt(prompt)
            return output_schema.model_validate({
                "polished_text": raw,
                "is_reasonable": True,
                "reason": "无需修改",
                "characters_mentioned": mentions,
            })

        # H-18 diff 模式润色：按测试文本里的标记/固定错字对生成修改清单。
        # - __BAD_ANCHOR__：返回无法命中的锚点 → apply 侧 rejected（原文保留）
        # - 常规：扫描固定错字对（走进教师/心理），带 ±4 字上下文做锚点，
        #   逼真还原「LLM 抄半句改错字」的输出形状；扫不到 → data=[]（clean）
        # H-25：diff 模式同样顺带产出人物名单
        if schema_name == "PolishDiffResult":
            import re as _re
            raw = _extract_raw_from_prompt(prompt)
            mentions = _mock_mentions_from_text(raw)
            if "__BAD_ANCHOR__" in raw:
                return output_schema.model_validate({
                    "data": [
                        {"anchor": "原文里根本不存在的锚点片段xyz", "replacement": "随便改改"}
                    ],
                    "characters_mentioned": mentions,
                })
            items: list[dict] = []
            for pat, fix in (("走进了教师", "走进了教室"), ("心理", "心里")):
                for m in _re.finditer(_re.escape(pat), raw):
                    s = max(0, m.start() - 4)
                    e = min(len(raw), m.end() + 4)
                    items.append({
                        "anchor": raw[s:e],
                        "replacement": raw[s:e].replace(pat, fix),
                    })
            return output_schema.model_validate({
                "data": items,
                "characters_mentioned": mentions,
            })

        # H-25 方案一：名单档案补全（build_profiles_from_mentions_with_llm）。
        # 必须放在 "Character" 宽匹配之前 —— _CharacterProfileWrapper 含
        # "Character" 会被下方分支截胡，返回固定林若雪/李明 而不是名单里的名字。
        if "从人物名单生成角色档案" in prompt:
            import json as _json
            import re as _re
            m = _re.search(r"【人物名单】\s*(\[\[.*?\]\])", prompt, _re.DOTALL)
            try:
                pairs = _json.loads(m.group(1)) if m else []
            except Exception:
                pairs = []
            return output_schema.model_validate({"data": [
                {"name": str(n), "gender": "未知", "age": "未知", "personality": ""}
                for n, _cnt in pairs
            ]})

        if schema_name == "_ListWrapper" or "Character" in schema_name:
            # Character 识别：从 prompt 抓名字。测试 1 是短文本(<20字)也要返回。
            chars = [
                {"name": "林若雪", "gender": "女", "age": "少女", "personality": "内向"},
                {"name": "李明", "gender": "男", "age": "青年", "personality": "开朗"},
            ]
            # 短文本测试 ("李明说：你好。") 只返回李明
            if "李明说" in prompt and "林若雪" not in prompt:
                chars = [{"name": "李明", "gender": "男", "age": "青年", "personality": "开朗"}]
            # 3 角色测试（合成）
            if "王大爷" in prompt and "李明" in prompt and "林若雪" in prompt:
                chars = [
                    {"name": "林若雪", "gender": "女", "age": "17", "personality": "内向"},
                    {"name": "李明", "gender": "男", "age": "18", "personality": "开朗"},
                    {"name": "王大爷", "gender": "男", "age": "老年", "personality": "热情"},
                ]
            # Wrapper 顶层 data
            try:
                return output_schema.model_validate({"data": chars})
            except Exception:
                return output_schema.model_validate({"items": chars})

        if schema_name in ("DedupResult",):
            return output_schema.model_validate({"data": []})

        if schema_name == "_Wrapper" and "可用角色列表：" in prompt and ("对白标注" in prompt or "对白" in prompt):
            # 对白归属
            text = _extract_text_block(prompt, "---TEXT START---", "---TEXT END---")
            attrs = []
            import re as _re
            i = 0
            for m in _re.finditer(r"[「『]([^」』]+)[」』]", text):
                quote = m.group(0)
                content = m.group(1)
                speaker = ["李明", "林若雪", "王大爷"][i % 3]
                i += 1
                attrs.append({
                    "anchor": {"text": quote, "start": m.start(), "end": m.end()},
                    "speaker": speaker,
                    "confidence": 0.9 if i != 2 else 0.65,
                    "text": content,
                })
            return output_schema.model_validate({"data": attrs})

        # 逐段语音指令批（H-17 修正顺序）：从每个 CHAPTER 块的【本章对白清单】JSON
        # 里抓 (chapter_idx, segment_index)，逐条给固定指令。
        # 必须放在下方 "Voice" in schema_name 的音色推荐宽匹配**之前**——
        # 否则会被截胡成 VoiceRecommendation 形状，9 项全部校验失败，
        # 批重试 3 次后按空串兜底（测试仍过但指令全空 + 调用数虚高 3 倍）。
        # ⚠️ 此前该分支实际排在宽匹配之后（注释与代码矛盾），
        # "VoiceInstructionBatchResponse" 含 "Voice" 被音色推荐分支截胡，
        # 全量测试里指令批一直 3 连败退化为空串。现真正移到宽匹配之前。
        if schema_name == "VoiceInstructionBatchResponse":
            import json as _json
            import re as _re
            items: list[dict] = []
            for m in _re.finditer(
                r"=====\s*CHAPTER\s+idx=(\d+)\s+START\s+=====(.*?)=====\s*CHAPTER\s+idx=\1\s+END\s+=====",
                prompt,
                _re.DOTALL,
            ):
                block = m.group(2)
                lm = _re.search(r"【本章对白清单】\s*(\[.*?\])\s*", block, _re.DOTALL)
                if not lm:
                    continue
                try:
                    dlgs = _json.loads(lm.group(1))
                except Exception:
                    continue
                for d in dlgs:
                    items.append({
                        "chapter_idx": int(d["chapter_idx"]),
                        "segment_index": int(d.get("segment_index", 0)),
                        "instruction": f"{d.get('speaker', '')}平静地念出",
                    })
            return output_schema.model_validate({"data": items})

        # 音色推荐：prompt 含 "配音导演" 或 "音色列表"，schema 是 _Wrapper(data=list[VoiceRecommendation])
        if (schema_name == "_Wrapper" and ("配音导演" in prompt or "音色列表" in prompt)) or \
           ("VoiceRecommendation" in schema_name or "Voice" in schema_name):
            # 从 prompt 抽取角色名，给每个挑一个默认音色
            import re as _re
            recs = [
                {"character_name": "林若雪", "suggested_voice_id": "doubao:zh_female_vv_uranus_bigtts", "reason": "少女匹配甜美音色"},
                {"character_name": "李明", "suggested_voice_id": "doubao:zh_male_ruyaqingnian_uranus_bigtts", "reason": "青年男声"},
                {"character_name": "王大爷", "suggested_voice_id": "doubao:zh_male_baqiqingshu_uranus_bigtts", "reason": "老年沧桑"},
            ]
            # 从 prompt 抽取实际角色名，替换默认值
            try:
                char_block = prompt.split("【角色列表】", 1)[1]
                char_block = char_block.split("【音色列表】", 1)[0]
                # 抓 "name": "xxx"
                names = _re.findall(r'"name"\s*:\s*"([^"]+)"', char_block)
                if names:
                    default_voices = {
                        "林若雪": "doubao:zh_female_vv_uranus_bigtts",
                        "李明": "doubao:zh_male_ruyaqingnian_uranus_bigtts",
                        "王大爷": "doubao:zh_male_baqiqingshu_uranus_bigtts",
                    }
                    recs = [
                        {
                            "character_name": n,
                            "suggested_voice_id": default_voices.get(n, "doubao:zh_male_qingcang_uranus_bigtts"),
                            "reason": f"{n} 默认推荐",
                        }
                        for n in names
                    ]
            except Exception:
                pass
            return output_schema.model_validate({"data": recs})

        if schema_name == "DialogueBatchResponse":
            # 批量对白归属：从 prompt 解析每个 CHAPTER_xxx 块，像单章那样为引号内容造对白归属。
            import re as _re
            chapters_data: list[dict] = []
            # prompt 用 "===== CHAPTER idx=X START =====" / "===== CHAPTER idx=X END =====" 包裹
            for m in _re.finditer(
                r"=====\s*CHAPTER\s*idx=(\d+)\s*START\s*=====(.*?)=====\s*CHAPTER\s*idx=\1\s*END\s*=====",
                prompt,
                _re.DOTALL,
            ):
                idx = int(m.group(1))
                chapter_text = m.group(2).strip()
                attrs: list[dict] = []
                i = 0
                for q in _re.finditer(r"[「『]([^」』]+)[」』]", chapter_text):
                    quote = q.group(0)
                    content = q.group(1)
                    speaker = ["李明", "林若雪", "王大爷"][i % 3]
                    i += 1
                    attrs.append({
                        "anchor": {"text": quote, "start": q.start(), "end": q.end()},
                        "speaker": speaker,
                        "confidence": 0.9 if i != 2 else 0.65,
                        "text": content,
                    })
                chapters_data.append({"chapter_idx": idx, "dialogues": attrs})
            return output_schema.model_validate({"data": chapters_data})

        if "Chapter" in schema_name:
            text = _extract_text_block(prompt, "---LONG TEXT START---", "---LONG TEXT END---")
            return output_schema.model_validate({"data": [
                {"idx": 0, "title": "正文", "text": text}
            ]})

        # 兜底：尝试按 {data: []} 构造
        try:
            return output_schema.model_validate({"data": []})
        except Exception:
            raise NotImplementedError(
                f"MockLLM 未实现 schema={schema_name}，请补充 case。prompt preview={prompt[:200]}"
            )


def _extract_raw_from_prompt(p: str) -> str:
    return _extract_text_block(p, "---RAW TEXT START---", "---RAW TEXT END---")


def _mock_mentions_from_text(text: str) -> list[str]:
    """H-25：模拟润色 LLM 顺带产出的人物名单。

    扫描测试文本里的固定角色名（林若雪/李明/王大爷）+ 「角色N号」标记，
    模拟「LLM 读正文抄人名」的名单行为；没有人物 → []（自然回退切片路径）。
    """
    import re as _re
    names: list[str] = []
    for n in ("林若雪", "李明", "王大爷"):
        if n in text:
            names.append(n)
    names.extend(sorted(set(_re.findall(r"角色\d+号", text))))
    return names


def _extract_text_block(p: str, start: str, end: str) -> str:
    # 取最后一对标记的内容（因为 prompt 里 few-shot 也可能用了相同标记）
    a = p.rfind(start)
    b = p.rfind(end)
    if a < 0 or b < 0 or a >= b:
        return ""
    return p[a + len(start): b].strip()


class MockTTSProvider(BaseTTSProvider):
    """返回静音 MP3，不需要真的调 TTS。每段按长度估算时长。"""
    name = "mock_tts"
    provider = "doubao"

    def __init__(self):
        # 音色表复用豆包系统音色；保留旧业务测试用的虚拟音色 ID。
        from backend.app.ai.providers.doubao.tts import DoubaoTTSProvider
        self._voices = DoubaoTTSProvider()._builtin_voices_sync()
        self._voices.extend([
            {"id": "female-tianmei", "name": "测试女声", "provider": "doubao", "gender": "female"},
            {"id": "male-qn-jingying", "name": "测试男声甲", "provider": "doubao", "gender": "male"},
            {"id": "male-qn-qingse", "name": "测试男声乙", "provider": "doubao", "gender": "male"},
            {"id": "male-qn-badao", "name": "测试男声丙", "provider": "doubao", "gender": "male"},
        ])

    async def list_voices(self) -> list[dict[str, Any]]:
        return self._voices

    async def synthesize_to_bytes(
        self,
        text: str,
        voice_id: str,
        *,
        emotion: str = "calm",
        speed: float = 1.0,
        instruction_text: str | None = None,
        speaker_style: str | None = None,
    ) -> tuple[bytes, int]:
        # 每 5 个字约 1s，用静音 MP3
        dur_ms = max(200, int(len(text) * 200 / max(0.5, min(2.0, float(speed)))))
        return make_silent_mp3(dur_ms), dur_ms

    async def synthesize_to_file(
        self,
        text: str,
        voice_id: str,
        output_path: str,
        *,
        emotion: str = "calm",
        speed: float = 1.0,
        instruction_text: str | None = None,
        speaker_style: str | None = None,
    ) -> tuple[str, int]:
        data, dur = await self.synthesize_to_bytes(
            text, voice_id, emotion=emotion, speed=speed,
            instruction_text=instruction_text, speaker_style=speaker_style,
        )
        Path(output_path).parent.mkdir(parents=True, exist_ok=True)
        with open(output_path, "wb") as f:
            f.write(data)
        return output_path, dur
