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
        usage_sink=None,
    ) -> T:
        self.calls.append({"prompt": prompt, "schema": output_schema.__name__})

        schema_name = output_schema.__name__

        # 「灵感」功能 W248：标签分类 / 需求格打分 / 提炼
        if schema_name == "TagBatchResult":
            import json as _json
            import re as _re
            text = prompt.rsplit("信号：", 1)[-1]
            items = []
            for m in _re.finditer(r'\{"id": "[^"]*", "title": "[^"]*", "excerpt": "[^"]*"\}', text):
                try:
                    obj = _json.loads(m.group(0))
                except ValueError:
                    continue
                body = f"{obj.get('title', '')} {obj.get('excerpt', '')}"
                if any(w in body for w in ("权谋", "朝堂", "宫斗", "夺嫡")):
                    tags = ["宫斗", "群像"]
                elif any(w in body for w in ("复仇", "打脸", "都市", "职场")):
                    tags = ["复仇", "职场"]
                elif any(w in body for w in ("悬疑", "凶案", "推理", "诡")):
                    tags = ["悬疑", "灵异"]
                elif any(w in body for w in ("年代", "种田", "乡村", "六零")):
                    tags = ["年代", "种田"]
                elif any(w in body for w in ("系统", "修仙", "宗门", "玄幻")):
                    tags = ["系统", "升级"]
                else:
                    tags = ["逆袭"]
                items.append({"id": obj.get("id", ""), "tags": tags})
            return output_schema.model_validate({"items": items})

        if schema_name == "CellScoreBatchResult":
            import json as _json
            import re as _re
            text = prompt.rsplit("需求格：", 1)[-1]
            try:
                cells = _json.loads(text)
            except ValueError:
                cells = []
            items = []
            for i, cell in enumerate(cells):
                heat = min(95, 55 + int(round(40 * float(cell.get("avg_heat_percentile") or 0)))
                           + min(10, int(cell.get("count") or 0)))
                gap = 92 - i * 3 if i < 4 else 70 - i
                items.append({
                    "id": cell.get("id", ""), "heat": heat,
                    "gap": max(30, gap), "competition": 40 + i * 3,
                    "feasibility": 85, "reason": f"格子热度 {heat}，缺口按序递减",
                })
            return output_schema.model_validate({"items": items})

        if schema_name == "DistilledInspiration":
            import json as _json
            import re as _re
            text = prompt.rsplit("需求格画像：", 1)[-1]
            try:
                cell = _json.loads(text)
            except ValueError:
                cell = {}
            cid = str(cell.get("id") or "c_unknown")
            genre = str(cell.get("genre_major") or "玄幻")
            tags = "、".join(str(t) for t in (cell.get("tags") or []))
            body = f"{genre} {tags} {cell.get('story_engine', '')}"

            # W79：尺度必须随格子画像变化，不能永远返回旧示例值
            if any(w in body for w in ("权谋", "宫斗", "朝堂", "夺嫡")):
                drama, chapters, words_per_chapter = {
                    "style": "写实电影质感", "episodes_target": 72,
                    "duration_target_sec": 180, "aspect_ratio": "9:16",
                    "visual_refs": "金线蟒袍、丹墀、烛火侧逆光",
                }, 180, 3200
            elif any(w in body for w in ("复仇", "打脸", "都市", "职场")):
                drama, chapters, words_per_chapter = {
                    "style": "写实生活", "episodes_target": 36,
                    "duration_target_sec": 100, "aspect_ratio": "9:16",
                    "visual_refs": "写字楼玻璃反光、雨夜霓虹、白衬衫",
                }, 60, 2400
            elif any(w in body for w in ("悬疑", "凶案", "推理", "诡")):
                drama, chapters, words_per_chapter = {
                    "style": "冷调写实", "episodes_target": 12,
                    "duration_target_sec": 60, "aspect_ratio": "9:16",
                    "visual_refs": "冷蓝走廊、法证台灯、雨夜窗格",
                }, 24, 2000
            else:
                drama, chapters, words_per_chapter = {
                    "style": "2D赛璐璐动画", "episodes_target": 48,
                    "duration_target_sec": 110, "aspect_ratio": "9:16",
                    "visual_refs": "金色宗门、青色灵光、粗粝麻衣",
                }, 80, 2800

            # 标题/卖点/情绪必须随题材变化：否则三通道去重会把不同格子判成同一故事
            stories = {
                "玄幻": ("被逐出宗门的杂役弟子，靠一头会说话的猪逆袭成圣。",
                         "宗门弃徒带着一头会说话的猪，在修仙界重新立名。"),
                "都市": ("被公司扫地出门的中年人，靠一场直播把当年的人拉回谈判桌。",
                         "落魄中年人重返商场，在写字楼雨夜里一个个清算旧账。"),
                "悬疑": ("暴雨夜的一具无名尸，牵出整座小城被掩埋的旧案。",
                         "法证灯下的冷蓝走廊，每一道划痕都指向同一个失踪者。"),
                "古代言情": ("深宫弃妃以退为进，在朝堂棋局里反杀权臣。",
                            "被废的宫妃借一纸旧诏重登丹墀，把当年构陷她的人逐个清算。"),
            }
            logline, theme = stories.get(genre, (
                f"{genre}题材下的一群小人物，在{cid}号格子的赛道上各自翻身。",
                f"{genre}题材的底层翻盘与身份反转。",
            ))
            title = f"{genre}{tags or '原创'}异闻录{cid.rsplit('_', 1)[-1]}"
            return output_schema.model_validate({
                "title": title,
                "logline": logline,
                "recommended_type": "drama",
                "audience": "male",
                "audience_detail": "18-30 岁男性，通勤/睡前刷竖屏短剧",
                "genre_major": genre,
                "genre_minor": "",
                "theme": theme,
                "hook": "开局三秒，主角被所有人认定已经死了。",
                "protagonist_json": {
                    "identity": f"{genre}线的{tags or '通用'}主角",
                    "desire": f"在{tags or '通用'}赛道上翻盘",
                    "obstacle": f"{genre}题材的固有困局",
                    "golden_finger": f"{cid}号格子独有的金手指",
                },
                "rhythm": "每 30 秒一个小反转，每集结尾一个打脸钩子",
                "platform_advice": "抖音/快手竖屏；番茄漫剧频道",
                "monetization_advice": "平台分账 + 付费解锁",
                "scale_json": {"episodes": drama["episodes_target"],
                               "duration_sec": drama["duration_target_sec"]},
                "novel_payload": {
                    "audience": "male", "genre": genre, "subgenre": "",
                    "theme": "杂役弟子被逐出宗门后，靠一头会说话的猪踏上修仙路。" * 12,
                    "notes": "节奏快、打脸密、避免苦大仇深",
                    "target_chapters": chapters, "words_per_chapter": words_per_chapter,
                },
                "drama_payload": drama,
                "inference_notes": (
                    f"episodes_target：{drama['episodes_target']} 集，按题材叙事容量与爽点密度推；"
                    f"duration_target_sec：{drama['duration_target_sec']} 秒，按投放平台与受众推；"
                    f"style：{drama['style']}，按题材与受众推；"
                    f"aspect_ratio：{drama['aspect_ratio']}，按投放形态推"
                ),
                "scores": {"heat": 80, "competition": 50, "gap": 70, "feasibility": 80, "total": 75},
                "source_ids": [],
            })

        # 「AI 漫剧」：项目级四层（outline）
        if schema_name == "OutlineResult":
            import re as _re

            mode = _re.search(r"创作模式：(\w+)", prompt)
            characters = [
                {
                    "name": "林昭", "role_type": "protagonist", "gender": "male",
                    "profile": "被逐出宗门的杂役弟子，冷静克制，靠观察与算计活下来。",
                    "drama_function": "承担底层逆袭主线，所有冲突围绕他展开。",
                    "tags": ["隐忍", "聪明"],
                    "speech_style": "话少、短句、不解释，情绪压在字缝里。",
                    "speech_flaw": "紧张时会停顿半拍，用「嗯」拖时间。",
                    "memory_hook": "清瘦少年，粗布麻衣，左眉一道旧疤，腰间挂一枚缺口铜钱，袖口磨破。",
                    "arc": "从被驱逐的杂役到主动设局反杀，学会利用规则而不是硬碰。",
                    "under_pressure": "越危险越安静，先退半步再突然出手。",
                    "addressing_rules": "称长老为「师叔」，对仇人只叫名字不称兄。",
                    "first_episode": 1, "key_episodes": [1, 5],
                },
                {
                    "name": "沈砚", "role_type": "antagonist", "gender": "male",
                    "profile": "宗门执法堂首座，体面而冷酷，把规矩当刀使。",
                    "drama_function": "前半程的压迫来源，逼主角一步步破局。",
                    "tags": ["伪善", "强势"],
                    "speech_style": "慢条斯理、爱用反问句，句尾常带笑意。",
                    "speech_flaw": "说到关键处会捻一下袖口，暴露心虚。",
                    "memory_hook": "高冠广袖，玄色长袍绣银纹，右手常握一卷竹简，指节泛白，目光冷硬。",
                    "arc": "从掌控局面的执法者到被自己定的规矩反噬。",
                    "under_pressure": "先搬出宗规压人，压不住就动手。",
                    "addressing_rules": "称主角「林师弟」，心里称他「杂役」。",
                    "first_episode": 1, "key_episodes": [3, 6],
                },
            ]
            scenes = [
                {
                    "name": "老宅客厅", "scene_type": "interior",
                    "drama_function": "主角与沈砚第一次正面交锋的封闭空间。",
                    "action_constraints": "沙发与电视之间留一条窄通道，主角只能贴着墙走。",
                    "reusable_positions": "门口逆光位、沙发前对峙位、窗边退守位三个固定机位。",
                    "locked_prompt": "旧式客厅，掉漆木沙发靠墙，电视柜歪斜，窗外阴天，地面有灰，墙面受潮。",
                    "first_episode": 1, "key_episodes": [1],
                },
            ]
            props = [
                {
                    "name": "缺口铜钱", "prop_type": "key",
                    "drama_function": "主角身份的唯一物证，也是翻盘伏笔。",
                    "usage_boundary": "只作为身份线索出现，不能凭空解决冲突，也不能许愿。",
                    "locked_prompt": "黄铜色古钱，边缘缺一角，表面磨得发亮，穿一根旧麻绳，绳结发黑。",
                    "first_episode": 1, "key_episodes": [1, 5],
                },
            ]
            return output_schema.model_validate({
                "outline": {
                    "synopsis": "被逐出宗门的杂役弟子林昭，凭一枚缺口铜钱与过人的观察力，"
                                "在老宅与执法堂首座沈砚层层周旋，最终利用宗规反噬对手。",
                    "selling_points": ["底层逆袭", "规则反杀", "身份悬念"],
                    "protagonist": "被逐出宗门、只剩一枚缺口铜钱的杂役弟子林昭。",
                    "antagonist_force": "以宗规为刀、掌控执法堂的沈砚。",
                    "genre_taste": "玄幻/东方玄幻，男频，快节奏打脸与智斗。",
                    "creation_mode": mode.group(1) if mode else "original",
                    "source_note": "",
                },
                "characters": characters,
                "scenes": scenes,
                "props": props,
            })

        # 「AI 漫剧」：每集 ⑤（分场正文 + 逐镜分镜），引用 prompt 里的真实资产 id
        if schema_name == "ScriptResult":
            import re as _re

            idx_match = _re.search(r"第 (\d+) 集", prompt)
            dur_match = _re.search(r"目标时长：(\d+) 秒", prompt)
            idx = int(idx_match.group(1)) if idx_match else 1
            duration = int(dur_match.group(1)) if dur_match else 90
            char_ids = [int(x) for x in _re.findall(r"角色 id=(\d+)", prompt)] or [1]
            scene_ids = [int(x) for x in _re.findall(r"场景 id=(\d+)", prompt)] or [1]
            prop_ids = [int(x) for x in _re.findall(r"道具 id=(\d+)", prompt)]
            char = char_ids[0]
            scene = scene_ids[0]
            prop = prop_ids[0] if prop_ids else None
            # W366：提示词现在给的是台词**区间**（全集 6–8 句 / 每句 18–26 字）。
            # 假 LLM 按提示词里的下限给足句数（每句 18 字），否则会被「台词太稀」闸门拦下。
            budget = _re.search(r"全集 \*\*(\d+)[–-](\d+) 句\*\*", prompt)
            target_lines = int(budget.group(1)) if budget else 6
            _line_text = "林昭压低声音，把这句话说完整了再说。"  # 18 字
            # W348：场正文写景别（落库景别由场正文决定）；三场分别 全景/中景/近景，
            # 机位 static + pull_out（≥8 秒才生效），满足景别 ≥3 / 机位 ≥2 的硬闸门。
            scene_sizes = ("全景", "中景", "近景")
            scenes = [
                {
                    "scene_no": f"{idx}-{i}", "scene_asset_id": scene, "time": "夜",
                    "characters": char_ids[:1],
                    "content": f"{scene_sizes[i - 1]}：第 {i} 场：林昭在老宅与沈砚对峙，"
                               "局势逐步收紧。",
                }
                for i in range(1, 4)
            ]
            shots = []
            for i in range(1, 7):
                asset_ids = [char] + ([prop] if prop else [])
                per_shot = target_lines // 6 + (1 if i <= target_lines % 6 else 0)
                shots.append({
                    "idx": i,
                    "scene_no": f"{idx}-{(i - 1) // 2 + 1}",
                    "scene_desc": f"第 {i} 镜：林昭贴着墙移动，沈砚步步逼近。",
                    "asset_ids": asset_ids,
                    "scene_asset_id": scene,
                    "emotion": "tense",
                    "camera_move": "pull_out" if i >= 5 else "static",
                    "duration_sec": max(3, round(duration / 6)),
                    "lines": [{"speaker_asset_id": char, "text": _line_text,
                               "emotion": "tense"} for _ in range(per_shot)],
                })
            return output_schema.model_validate({
                "idx": idx,
                "title": f"第 {idx} 集 · 老宅对峙",
                "target_duration_sec": duration,
                "genre_taste": "玄幻/东方玄幻，快节奏智斗。",
                "beats": ["沈砚上门问罪", "林昭示弱退让", "铜钱暴露身份"],
                "atmosphere": "压抑、逼仄、暗流涌动",
                "carry_over": "承接上集被逐出宗门的钩子" if idx > 1 else "",
                "hook": "沈砚认出那枚缺口铜钱，脸色第一次变了。",
                "asset_refs": {"character_ids": char_ids[:2], "scene_ids": [scene],
                               "prop_ids": [prop] if prop else []},
                "synopsis": "沈砚上门问罪，林昭以退为进，缺口铜钱意外暴露身份。",
                "scenes": scenes,
                "shots": shots,
                "prev_summary": "林昭身份存疑，沈砚决定亲自盯住他。",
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

        # W66 三层大纲：卷纲 / 逐集纲 / 事实抽取
        if schema_name == "VolumePlanResult":
            import re as _re
            m = _re.search(r"卷号：第 (\d+) 卷", prompt)
            seq = int(m.group(1)) if m else 1
            return output_schema.model_validate({
                "seq": seq, "title": f"第{seq}卷 风起",
                "summary": f"第{seq}卷卷纲：核心矛盾升级，阶段目标达成，卷末留钩。",
                "index": [{"seq": seq + 1, "title": "下一卷"}],
            })

        if schema_name in ("EpisodeOutlineBatch", "EpisodeOutlineRaw"):
            import re as _re
            m = _re.search(r"第 (\d+)[–-](\d+) 集", prompt)
            first = int(m.group(1)) if m else 1
            last = int(m.group(2)) if m else first
            return output_schema.model_validate({
                "volume_seq": 1,
                "episodes": [
                    {"idx": i, "logline": f"第{i}集主线", "conflict": "冲突升级",
                     "key_events": ["事件"], "closing_hook": "钩子", "characters": ["林昭"]}
                    for i in range(first, last + 1)
                ],
            })

        if schema_name == "FactExtractionResult":
            return output_schema.model_validate({
                "facts": [
                    {"fact_key": "character:林昭:状态", "fact_value": "受伤",
                     "fact_type": "character"},
                    {"fact_key": "location:当前", "fact_value": "老宅",
                     "fact_type": "location"},
                ],
                "continuity_state": {
                    "characters": [{"name": "林昭", "state": "受伤"}],
                    "location": "老宅",
                    "open_foreshadows": ["缺口铜钱"],
                },
            })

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
        pitch: float = 0.0,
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
        pitch: float = 0.0,
        instruction_text: str | None = None,
        speaker_style: str | None = None,
    ) -> tuple[str, int]:
        data, dur = await self.synthesize_to_bytes(
            text, voice_id, emotion=emotion, speed=speed, pitch=pitch,
            instruction_text=instruction_text, speaker_style=speaker_style,
        )
        Path(output_path).parent.mkdir(parents=True, exist_ok=True)
        with open(output_path, "wb") as f:
            f.write(data)
        return output_path, dur
