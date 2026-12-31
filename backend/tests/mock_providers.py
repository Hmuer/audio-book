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


# ---------------------------------------------------------------------------
# W452：灵感卡内容质量契约（pipeline 现在强制走 §4.2 确定性校验）
# ---------------------------------------------------------------------------

# 每个题材：集数/章数/时长/风格 + 一整套符合 §4.2 的正文
_W452_SPECS: dict[str, dict] = {
    "玄幻": {
        "words_per_chapter": 2800,
        "episodes": 48, "chapters": 80, "duration": 110,
        "style": "2D赛璐璐动画",
        "title": "碎矿洞里多出来的矿牌",
        "theme": "底层弃徒借一头会说话的猪，把宗门旧账一笔笔翻回来",
        "logline": "被逐出宗门三年的杂役弟子，带着一头会说话的猪，从后山碎矿一路查回长老私卖灵脉的旧账",
        "hook": "那头猪在碎矿洞里忽然开口，喊出了他师父的本名",
        "identity": "在宗门后山碎矿里做了三年的杂役弟子",
        "desire": "把长老私卖灵脉的旧账翻到宗门大比上",
        "obstacle": "执法堂首座封了碎矿，还给他扣上偷矿的罪名",
        "golden_finger": "能听懂一头会说话的猪在矿洞里翻出来的旧话",
        "novel": (
            "碎矿洞的灯灭了半边，杂役弟子把最后一筐灵砂倒进筛网，筛面下露出半截刻着长老印记的矿牌。"
            "那头猪蹲在矿车后面，忽然开口：「这矿牌上的号，跟你师父出事那晚记的一样。」"
            "他手一停，矿牌边缘的刻痕还带着新粉，说明刚有人把它从别处丢进这堆灵砂。"
            "洞外传来执法堂的脚步声，他把矿牌塞进袖口，顺手把筛网掀翻，灵砂撒了一地。"
            "为首的人踩着砂走进来，问他半夜在矿洞里翻什么。他低头去捡散落的灵砂，指缝里夹着那半截矿牌，"
            "说自己在找丢了的工牌。对方盯了他一会儿，忽然弯腰，从砂里捏起另一块一模一样的矿牌："
            "「两块牌子，两个号，你挑一个解释。」洞里的风把灯吹得更暗，他把手心的矿牌攥紧，"
            "指节压出白痕，心里已经明白，师父那晚查的不是矿，是灵脉的去处。"
            "洞外风灯摇，他听见那头猪在他背后极轻地哼了一声，像是在认这个新主子。大比那日，他一路夺魁，最后执掌师门，把师父的旧矿号刻回宗门名录。"
        ),
        "rhythm": "第1–16集：找矿牌、被查封；第17–32集：摸灵脉买家、辨真假账；第33–48集：上宗门大比夺魁、执掌师门",
        "refs": (
            "场景：后山碎矿洞与宗门演武场；光源：矿灯冷白、演武场日光；"
            "服化道：粗布短褐、铜制矿牌、灵砂袋；色彩：矿灰与灵光青；镜头：贴地拍矿车与手部特写"
        ),
        "stages": [
            ("1-16", "在碎矿洞里找到带长老印记的矿牌，确认师父出事那晚的矿号",
             "执法堂连夜封矿，把当晚所有矿牌换成新号",
             "他被扣上偷矿罪名，杂役差事和住处一起丢了",
             "师父留下的旧矿号，藏在一头会说话的猪的旧话里"),
            ("17-32", "顺着旧矿号摸出灵脉私卖的买家，拿到第一本账册",
             "首座把账册做成两本，把假的那本塞进他的住处",
             "替人翻矿熬垮了身子，三天里只睡了一个时辰",
             "假账册的墨迹还没干，真账在本家商号的地库里"),
            ("33-48", "把账册和矿牌带进宗门大比，让首座当众对账",
             "首座买下大比的席位，打算先把他做成叛徒",
             "他烧了杂役名籍，等于断了回宗门的退路",
             "大比用的验矿秤，正是当年查师父那批矿的那杆"),
        ],
        "endgame": "在宗门大比上让执法堂首座当众念出私卖灵脉的账目",
        "stakes": "账目一旦被首座压下去，后山碎矿的杂役全要被当成偷矿的替罪羊",
        "escalation": "从一块矿牌，到一条灵脉，最后到宗门大比上当众对账",
        "why": "48 集是因为三次对手升级各要 16 集：第一次找矿牌，第二次摸灵脉买家，第三次上宗门大比对账，缺任何一段都接不上下一段证据。按 48 集折算成 80 章，每 1.7 集一章，正好写完三次升级。",
    },
    "都市": {
        "words_per_chapter": 2400,
        "episodes": 36, "chapters": 60, "duration": 100,
        "style": "写实生活",
        "title": "雨夜直播里的旧账清单",
        "theme": "股权被董事会夺权抢走的中年人，靠一场雨夜直播把合同摆回谈判桌",
        "logline": "被公司夺权夺走股权的中年销售，在雨夜直播里把当年压下的合同一份份摆回谈判桌，要拿回属于自己的股份",
        "hook": "直播间的灯一亮，他先把三年前的离职协议推到镜头前",
        "identity": "在城东分公司跑了十二年业务的中年销售",
        "desire": "把当年被压下的合同一份份摆回谈判桌，夺回被抢走的股权",
        "obstacle": "总部的合规总监把所有合同原件锁进档案室",
        "golden_finger": "过目不忘的合同细节，能把改过的条款倒着背出来",
        "novel": (
            "直播间的灯一亮，中年销售把三年前的离职协议推到镜头前，纸角卷起，签名那一栏被人用新墨盖过。"
            "弹幕刷得很快，他没看，只把协议翻到第二页，那里有一行被涂改过的条款："
            "「这一条写的提成，我从来没拿到过。」他对着镜头说完，手边另一份合同的复印件被风掀起一角。"
            "门外有人敲门，是总部派来的合规专员，隔着门说档案室的原件不能外借。"
            "他把镜头转向门，声音压低：「你们锁得住原件，锁不住每一版的扫描件。」"
            "对方沉默了几秒，门缝里塞进来一张名片。他捡起名片，翻到背面，那里印着一串名单，"
            "最上面一个名字，正是三年前把他扫地出门的人。"
            "雨点打在玻璃幕墙上，直播间的人数往上跳，他把名片按在镜头前，念出了那个名字。"
            "名单后面还附着一行小字，写着每份合同的签约编号，他一份份核对过去，指到第三份时停住。"
            "他照着合同上的签字字迹比对旧印章，又去公证处调出盖章存档：编号对不上，字迹却是同一只手写的。"
            "审计组进场那天，他把股权文件摊在桌上，要拿回公司当初夺走的那份股份。"
            "他当众念出编号与签字的比对结果，夺回股权三个字，第一次落在会议记录上。"
        ),
        "rhythm": "第1–12集：摆离职协议、被投诉；第13–24集：找扫描件、辨股权；第25–36集：审计会上夺回股权",
        "refs": (
            "场景：写字楼雨夜玻璃幕墙与直播间小屋；光源：霓虹冷光、环形补光灯；"
            "服化道：皱白衬衫、旧公文包、离职协议；色彩：冷蓝与雨夜灰；镜头：玻璃叠影与手部特写"
        ),
        "stages": [
            ("1-12", "在直播间把离职协议摆出来，逼总部回应提成条款",
             "合规总监举报他泄露公司文件，直播被限流",
             "他丢了外包的活，房租和女儿的学费一起压下来",
             "限流前一晚，有人匿名把一整版扫描件发进他的后台"),
            ("13-24", "顺着扫描件找到被压下的合同原件，拼出完整清单",
             "总部把档案室的钥匙换了，还放出他收钱删稿的传闻",
             "他连续熬了九个通宵，右眼开始看不清小字",
             "传闻里的转账截图，收款人账号其实属于合规总监的亲戚"),
            ("25-36", "把清单带进总部年度审计会，让审计组当面核对",
             "总监抢先一步，把他说成伪造文件的前员工",
             "他签下永不回行业的承诺，换审计组当场开箱",
             "审计组带来的旧印章，正是当年盖过那份合同的那枚"),
        ],
        "endgame": "在总部年度审计会上，把改过的合同原件摊到审计组面前",
        "stakes": "清单要是压下去，跟他一起被裁的那批人一分钱都拿不到",
        "escalation": "从一份离职协议，到一整版扫描件，最后到审计会上当众核对原件",
        "why": "36 集是因为三次对手升级各要 12 集：第一次摆协议，第二次拼清单，第三次上审计会核对，少一段证据链就断。按 36 集折算成 60 章，每 1.6 集一章，正好写完三次升级。",
    },
    "悬疑": {
        "words_per_chapter": 2000,
        "episodes": 12, "chapters": 24, "duration": 60,
        "style": "冷调写实",
        "title": "无名尸案里的第七根钉",
        "theme": "一具无名尸牵出小城旧案的第七根钉",
        "logline": "暴雨夜的无名尸身上少了第七根钉，老法证顺着钉子查回十年前那场火灾的旧案",
        "hook": "法证灯扫过尸体，第七根钉的位置只留下一个空孔",
        "identity": "在城南分局做了十年法证的老刑警",
        "desire": "把十年前那场火灾的旧案重新立起来",
        "obstacle": "分局副局长压着旧案卷宗，不肯签字重启",
        "golden_finger": "能从尸体的旧伤里读出那场火当年是怎么烧起来的",
        "novel": (
            "法证灯扫过尸体，第七根钉的位置只留下一个空孔，孔壁干净，是被人取走的。"
            "老刑警把手套往上拉了拉，蹲下去比对另一具旧案尸体上的钉位：「两具尸体，少的是同一根钉。」"
            "助手在旁边翻旧卷宗，翻到十年前的火灾记录，纸页焦边。走廊尽头的灯忽明忽暗，"
            "副局长站在门口，说旧案早结了，别再翻。他没抬头，把那根锈钉放进证物袋："
            "「钉子会生锈，记录不会。」副局长走近一步，压低声音问他到底想要什么。"
            "他把证物袋举到灯下，锈钉的影子落在墙上，像一根被拔掉的骨头：「我想要当年出警的那页记录。」"
            "雨声撞在窗格上，助手忽然停手，说卷宗最后三页被人整页撕掉了。"
            "他把证物袋收进内袋，转身往外走，走廊尽头的灯在他身后一盏盏灭下去。"
            "雨停之前，他把十年前的验尸记录重抄了一遍，抄到第七根钉那行时，笔尖停住。"
        ),
        "rhythm": "第1–4集：验尸、发现缺钉；第5–8集：翻旧卷宗、被压案；第9–12集：听证会上让副局长念出警记录",
        "refs": (
            "场景：冷蓝走廊与旧仓库灰烬现场；光源：法证台灯、雨夜窗格；"
            "服化道：白手套、证物袋、锈钉；色彩：冷蓝与灰烬黑；镜头：俯拍证物台与手部特写"
        ),
        "stages": [
            ("1-4", "验清无名尸身上缺的是第七根钉，找到同一钉位的旧案",
             "副局长把旧案卷宗调走，只留下一份复印的目录",
             "他被停了两天职，解剖室的钥匙也被收走",
             "复印件目录上有一行铅笔字，标着十年前那场火的出警编号"),
            ("5-8", "顺着出警编号找到当年的现场记录，确认火是人为",
             "副局长把记录里的签名页整页撕掉，改口说记录不全",
             "助手的证物袋被换成空袋，他一个人重验了整晚",
             "空袋上留着一枚旧印，正是副局长当年签字的私章"),
            ("9-12", "把出警编号和私章带进旧案听证会，逼记录见光",
             "副局长抢先一步，把他说成伪造证物的老油条",
             "他把警籍交出去，换听证会当场调档",
             "调档用的旧登记簿，第一页就是那场火的出警编号"),
        ],
        "endgame": "在旧案听证会上让副局长当众念出当年的出警记录",
        "stakes": "记录要是再被压下去，那场火里死掉的人永远按意外结案",
        "escalation": "从一根锈钉，到一页出警记录，最后到听证会上当众调档",
        "why": "12 集是因为三次对手升级各要 4 集：第一次验尸找钉，第二次找出警记录，第三次上听证会调档，少一段就接不上证据。按 12 集折算成 24 章，每 0.5 集一章，正好写完三次升级。",
    },
    "古代言情": {
        "words_per_chapter": 3200,
        "episodes": 72, "chapters": 180, "duration": 180,
        "style": "写实电影质感",
        "title": "冷宫旧箱里的那纸诏书",
        "theme": "废妃借一纸旧诏在朝堂棋局里反杀权臣",
        "logline": "在冷宫住了三年的废妃从旧箱里翻出内宅账目与一纸旧诏，借它把当年构陷她的人逐个拉回丹墀",
        "hook": "冷宫的门锁被撬开时，她手里正捏着那纸旧诏",
        "identity": "在冷宫里住了三年的废妃娘娘",
        "desire": "把当年构陷她的人逐个拉回丹墀清算",
        "obstacle": "当朝权臣握着兵权，还把她的人全部换出宫",
        "golden_finger": "能凭内宅账目与账本里的流水错漏，一眼看出谁在账上做了假",
        "novel": (
            "冷宫的门锁被撬开时，废妃正捏着那纸旧诏，诏书边角发黄，用印的位置却新得反常。"
            "她把诏书摊在膝上，对着烛火照，印泥里有一道细缝：「这印是先帝驾崩前三天盖的。」"
            "侍女站在门边发抖，说权臣的人已经把冷宫围了。她把诏书卷起，塞进旧箱夹层，"
            "又从箱底摸出半枚兵符的拓样。门外脚步声停住，权臣隔着门问她还有什么话说。"
            "她吹灭烛火，让声音从黑暗里传出去：「你带来的兵，挡得住人，挡不住诏书上的印。」"
            "门被推开一条缝，光从缝里切进来，照见她手里那卷旧诏，也照见权臣忽然变白的脸。"
            "他把手按在刀柄上，却没有拔出来，只问她想要什么。她把诏书举到光里，"
            "说要在冬至大朝会上，听他亲口念出当年构陷的那道密折。"
            "权臣站在门口没有动，她听见他身后甲叶轻轻擦响，像有人在数这一夜的更声。"
            "她把内宅账本摊开，一笔笔账目对着旧诏的用印，对到第三页时，账目里多出一笔来路不明的银钱。"
            "冬至那日她跪在御前，把账目与诏书一并上奏，满殿的人都听见了那句「这印是先帝盖的」。"
        ),
        "rhythm": "第1–24集：撬锁、得诏书；第25–48集：辨印、换回旧人；第49–72集：冬至御前上奏、当面对质",
        "refs": (
            "场景：冷宫旧殿与丹墀朝堂；光源：烛火侧逆光、朝堂天光；"
            "服化道：素色宫装、旧诏卷轴、铜锁；色彩：冷金与烛火暖；镜头：帘后偷窥视角与手部特写"
        ),
        "stages": [
            ("1-24", "在冷宫旧箱里找到先帝诏书，确认用印是真的",
             "权臣封锁冷宫，把她身边的旧人全部换走",
             "她唯一的侍女被调去浣衣局，冷宫连炭火都断了",
             "换来的新宫女袖口绣着权臣府上的暗纹"),
            ("25-48", "顺着用印辨出诏书真假，换回旧人拿到密折的底稿",
             "权臣把密折底稿烧了一半，留下半句引她入局",
             "她把陪嫁的玉簪当出去，才买通浣衣局递出消息",
             "烧剩的半句密折，和先帝诏书上的措辞对得上"),
            ("49-72", "带诏书进冬至大朝会，让权臣当众念出密折",
             "权臣买通礼官，把她的位置排到最末一列",
             "她自请除去封号，换朝会上一次当面陈奏的机会",
             "大朝会用的旧铜锁，正是当年锁住冷宫的那把"),
        ],
        "endgame": "在冬至大朝会上让权臣当众交出兵符与构陷她的密折",
        "stakes": "诏书要是被夺走，冷宫里的人一个都活不到开春",
        "escalation": "从一纸诏书，到半句密折，最后到冬至大朝会上当众对质",
        "why": "72 集是因为三次对手升级各要 24 集：第一次得诏书，第二次辨印拿密折，第三次上大朝会对质，缺一段就接不上后手。按 72 集折算成 180 章，每 0.4 集一章，正好写完三次升级。",
    },
}


def _w452_card_payload(genre: str, tags: str, cid: str) -> dict[str, Any]:
    """W452：按题材造一张**通过内容质量层 + 母题闸门**的提炼结果（mock 专用）。

    生产路径（`pipeline._process_candidate`）现在一定带 style_meta，即
    `distill.validate_distilled` 会跑 `quality.check_deterministic` 的 §4.2 全表
    （字段长度 / story_arc 结构 / 画面要素 / 对白 / 标题形态 / 数值一致 …）。
    mock 返回的卡必须满足同一契约，否则 pipeline 端到端测试会被质量层拦成 0 条。

    另外四个题材的母题指纹（`diversity.motif_of`，W441/W444 口径）刻意互不同类
    （任意两张卡最多撞 1 维、且不撞 role/ability），否则同轮 3 条与「重新生成」
    的第二轮都会被母题闸门硬拒——那是测试脚手架问题，不是产品行为。
    """
    spec = _W452_SPECS.get(genre) or _W452_SPECS["玄幻"]
    entry_name = str(cid).rsplit("_", 1)[-1] or "0"
    stages = [
        {"range": r, "goal": g, "opponent_move": o, "cost": c, "turn": t}
        for r, g, o, c, t in spec["stages"]
    ]
    return {
        "title": spec["title"],
        "logline": spec["logline"],
        "recommended_type": "drama",
        "audience": "male",
        "audience_detail": f"18-30 岁男性，{genre}·{tags or '原创'}，通勤/睡前刷竖屏短剧",
        "genre_major": genre,
        "genre_minor": "",
        "theme": spec["theme"],
        "hook": spec["hook"],
        "protagonist_json": {
            "identity": spec["identity"],
            "desire": spec["desire"],
            "obstacle": spec["obstacle"],
            "golden_finger": spec["golden_finger"],
        },
        "rhythm": spec["rhythm"],
        "platform_advice": "抖音/快手竖屏；番茄漫剧频道",
        "monetization_advice": "平台分账 + 付费解锁",
        "scale_json": {"episodes": spec["episodes"], "duration_sec": spec["duration"]},
        "novel_payload": {
            "audience": "male", "genre": genre, "subgenre": "",
            "theme": spec["novel"], "notes": "节奏快、钩子密、避免苦大仇深",
            "target_chapters": spec["chapters"],
            "words_per_chapter": spec["words_per_chapter"],
        },
        "drama_payload": {
            "style": spec["style"],
            "episodes_target": spec["episodes"],
            "duration_target_sec": spec["duration"],
            "aspect_ratio": "9:16",
            "visual_refs": spec["refs"],
        },
        "story_arc": {
            "endgame_goal": spec["endgame"],
            "stakes": spec["stakes"],
            "stages": stages,
            "escalation": spec["escalation"],
            "why_this_length": spec["why"],
        },
        "inference_notes": (
            f"episodes_target：{spec['episodes']} 集，按题材叙事容量与爽点密度推；"
            f"duration_target_sec：{spec['duration']} 秒，按投放平台与受众推；"
            f"style：{spec['style']}，按题材与受众推；"
            f"aspect_ratio：9:16，按投放形态推；"
            f"格子 {entry_name}"
        ),
        "scores": {"heat": 80, "competition": 50, "gap": 70, "feasibility": 80, "total": 71},
        "source_ids": [],
    }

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
            text = prompt.rsplit("需求格画像：", 1)[-1]
            try:
                cell = _json.loads(text)
            except ValueError:
                cell = {}
            cid = str(cell.get("id") or "c_unknown")
            genre = str(cell.get("genre_major") or "玄幻")
            tags = "、".join(str(t) for t in (cell.get("tags") or []))
            # W452：卡必须满足内容质量层与母题闸门（§4.2）；见 `_w452_card_payload`
            return output_schema.model_validate(_w452_card_payload(genre, tags, cid))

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
