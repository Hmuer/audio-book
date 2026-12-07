"""漫剧音色选角（§8.2 增强）：按「角色档案画像」匹配音色，取代有声小说式
「按性别取第一个未用音色」的低标准逻辑。

设计要点
--------
1. 角色画像 `VoicePortrait`：把角色档案（profile/tags/外貌/性格…）压成
   `{age_band, timbre, vibe, speed, pitch}`。优先一次轻量 LLM 调用批量产出；
   LLM 失败或缺失时用关键词规则兜底，**绝不因为 LLM 挂了就不出图/不选角**。
2. 音色目录打分：把音色名/标签/官方 age 字段映射成同一套标签，age_band 权重最高，
   其次 timbre/vibe；同分优先未使用，再按 id 稳定排序（幂等）。
3. 硬约束：老年角色不得匹配少年/青年/萌/萝莉/童声；少年角色不得匹配
   婆婆/青叔/渊博小叔一类中老年男声。
4. 旁白：项目无 narrator_voice_id 时挑「书卷气/沉稳」音色，且不与角色重复。

说明（局限）：豆包 2.0 官方音色库没有真正的「老年男声」，老年男性只能退而求其次
用「中年男声 + 音高下调 2~3 半音 + 语速 0.9」逼近，**pitch 不是真老年音色**。
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

# 内部 age_band 顺序（越小越年轻）。对外的角色画像只用 少年/青年/中年/老年；
# 音色目录里多一个「儿童」，用于把童声与少年区分开（避免少年拿到童声）。
_AGE_ORDER = {"儿童": 0, "少年": 1, "青年": 2, "中年": 3, "老年": 4}
_PORTRAIT_BANDS = ("少年", "青年", "中年", "老年")

_TIMBRES = ("低沉", "醇厚", "清亮", "沙哑", "温柔", "甜美", "威严")

# 气质近义词：画像「冷峻」可接受目录里的「沉稳」，「书卷气」接受「儒雅」
_VIBE_AFFINITY = {
    "冷峻": {"沉稳", "威严"}, "沉稳": {"冷峻", "威严"},
    "儒雅": {"书卷气"}, "书卷气": {"儒雅"},
    "威严": {"沉稳"},
}


@dataclass
class VoicePortrait:
    """角色音色画像。"""
    age_band: str = "青年"          # 少年|青年|中年|老年
    timbre: str = ""                # 低沉|醇厚|清亮|沙哑|温柔|甜美|威严 或空
    vibe: str = ""                  # 沉稳|儒雅|活泼|冷峻|书卷气|古风 或空
    speed: float = 1.0              # 0.85 ~ 1.1
    pitch: float = 0.0              # 半音 -3 ~ +3
    source: str = "rule"            # llm | rule


@dataclass
class VoiceMeta:
    """音色目录条目的归一化标签。"""
    id: str
    name: str
    gender: str
    age_band: str                   # 儿童|少年|青年|中年|老年
    timbre: str = ""
    vibe: str = ""
    child: bool = False
    blob: str = ""                  # 名称+描述+标签，供辅助打分


@dataclass
class CastResult:
    voice_id: str
    speed: float = 1.0
    pitch: float = 0.0
    strict: bool = True             # 是否走了严格（硬约束）通道
    reason: str = ""


# ---------------------------------------------------------------------------
# 标签提取
# ---------------------------------------------------------------------------

def _age_from_field(raw_age: str) -> tuple[str, bool]:
    """豆包官方 age 字段 → (age_band, is_child)。"""
    a = (raw_age or "").strip().lower()
    if a == "child":
        return "儿童", True
    if a == "teen":
        return "少年", False
    if a == "youth":
        return "青年", False
    if a == "middle":
        return "中年", False
    if a == "senior":
        return "老年", False
    return "", False


_CHILD_MARKERS = (
    "童声", "萌娃", "儿童", "正太", "萝莉", "奶气", "萌仔", "小孩", "童", "男童", "女童",
    "卡通", "萌兽", "宝宝",
)
_ELDER_MARKERS = (
    "老年", "老婆婆", "婆婆", "老翁", "翁", "苍老", "年迈", "古稀", "花甲", "长者", "长辈",
    "老爷", "爷爷", "奶奶", "大爷", "老妇", "老太", "老娘", "老爷子", "老妪",
)
_TEEN_MARKERS = (
    "少年", "少女", "学妹", "学弟", "邻家女", "邻家男", "正太", "萝莉", "高中生", "初中",
    "弟弟", "妹妹", "萌妹", "丫头",
)
_MIDDLE_MARKERS = (
    "中年", "大叔", "叔", "婶", "大婶", "阿姨", "成熟女", "成熟男", "妇人", "夫人",
    "知天命", "半百", "高管", "主播", "播报",
)
_YOUTH_MARKERS = ("青年", "大学生", "御姐", "学姐", "学长", "成年人")

# 英文兜底（部分厂商音色只有英文名/描述时使用）
_EN_CHILD = ("child", "kid", "little", "baby", "cartoon")
_EN_ELDER = ("elder", "senior", "old", "granny", "grandpa", "grandma", "aged", "veteran")
_EN_TEEN = ("teen", "boy", "girl", "youth", "student")
_EN_MIDDLE = ("adult", "executive", "professional", "middle-aged", "mature", "uncle", "aunt", "announcer")


def _age_from_text(text: str) -> tuple[str, bool]:
    """从名称/描述推断 age_band（用于 MiniMax 等无 age 字段的音色）。"""
    t = text or ""
    if any(k in t for k in _CHILD_MARKERS):
        return "儿童", True
    if any(k in t for k in _ELDER_MARKERS):
        return "老年", False
    # 「青年大学生」同时含「学生」与「青年」，青年优先
    if any(k in t for k in _YOUTH_MARKERS):
        return "青年", False
    if any(k in t for k in _TEEN_MARKERS):
        return "少年", False
    if any(k in t for k in _MIDDLE_MARKERS):
        return "中年", False
    low = t.lower()
    if any(k in low for k in _EN_CHILD):
        return "儿童", True
    if any(k in low for k in _EN_ELDER):
        return "老年", False
    if any(k in low for k in _EN_TEEN):
        return "少年", False
    if any(k in low for k in _EN_MIDDLE):
        return "中年", False
    return "青年", False  # 兜底：默认青年


def _timbre_from_text(text: str) -> str:
    t = text or ""
    if "沙哑" in t or "沧桑" in t or "嘶哑" in t or "烟嗓" in t:
        return "沙哑"
    if "低沉" in t or "浑厚" in t or "醇厚" in t or "磁性" in t or "厚重" in t or "深沉" in t:
        return "低沉"
    if "清亮" in t or "清澈" in t or "清脆" in t:
        return "清亮"
    if "甜美" in t or "甜" in t:
        return "甜美"
    if "温柔" in t or "暖" in t or "和蔼" in t or "软" in t:
        return "温柔"
    if "威严" in t or "霸气" in t or "霸道" in t:
        return "威严"
    return ""


def _vibe_from_text(text: str) -> str:
    t = text or ""
    if "儒雅" in t or "书卷" in t or "文雅" in t or "君子" in t:
        return "儒雅"
    if "沉稳" in t or "冷静" in t or "高冷" in t or "沉稳" in t:
        return "沉稳"
    if "活泼" in t or "开朗" in t or "活力" in t or "俏皮" in t or "爽快" in t:
        return "活泼"
    if "冷峻" in t or "阴冷" in t:
        return "冷峻"
    if any(k in t for k in ("威严", "霸气", "霸道", "威压", "凌厉", "仗势", "嚣张", "跋扈",
                            "居高临下", "威逼", "强横", "跋扈")):
        return "威严"
    if "古风" in t or "庄周" in t or "唐僧" in t or "四郎" in t:
        return "古风"
    if "解说" in t or "播客" in t or "新闻" in t or "译制" in t:
        return "叙述"
    return ""


def describe_voice(v: dict[str, Any]) -> VoiceMeta:
    """把一个音色目录条目归一化成可打分的标签。"""
    vid = str(v.get("id") or "")
    name = str(v.get("name") or vid)
    gender = str(v.get("gender") or "neutral")
    desc = str(v.get("description") or "")
    tags = " ".join(str(x) for x in (v.get("zh_tags") or []))
    blob = f"{name} {desc} {tags}"

    age_band, child = _age_from_field(str(v.get("age") or ""))
    if not age_band:
        age_band, child = _age_from_text(f"{name} {desc}")
    return VoiceMeta(
        id=vid, name=name, gender=gender, age_band=age_band,
        timbre=_timbre_from_text(blob), vibe=_vibe_from_text(blob),
        child=child, blob=blob,
    )


# ---------------------------------------------------------------------------
# 角色画像：关键词规则兜底
# ---------------------------------------------------------------------------

def _clamp(v: float, lo: float, hi: float) -> float:
    try:
        v = float(v)
    except (TypeError, ValueError):
        return lo
    return max(lo, min(hi, v))


def _detect_age_band(text: str) -> str:
    """从角色档案文本推断 age_band（关键词规则）。

    注意：「师尊/掌门/师父」是身份不是年龄，不能据此判老年；只有明确的老态词、
    年龄数字或外貌锚（白发/须发）才判老年。
    """
    t = text or ""
    if re.search(r"(苍老|年迈|白发|须发|古稀|花甲|耄耋|年过半百|老者|老翁|老人|老妇|老妪|婆婆|爷爷|奶奶|老太爷|老太太|仙翁)", t):
        return "老年"
    if re.search(r"([五六七八九十]十[多岁]|[5-9][0-9]\s*岁|知天命|耳顺|杖朝)", t) and "老" in t:
        return "老年"
    # 少年：明确年龄/身份
    if re.search(r"(少年|少女|正太|萝莉|十六七|十七八|十八九|十九岁|十[三四五六七]\s*岁|[1][0-9]\s*岁|初中|高中生?|稚气)", t):
        return "少年"
    # 中年
    if re.search(r"(中年|大叔|妇|父亲|母亲|师父|掌门|四十|五十岁|不惑|知天命|叔|婶|稳重|半百)", t):
        return "中年"
    return "青年"


def _portrait_from_text(text: str, age_band: str) -> VoicePortrait:
    timbre = _timbre_from_text(text)
    vibe = _vibe_from_text(text)
    speed = 1.0
    pitch = 0.0
    if age_band == "老年":
        speed, pitch = 0.9, -2.0
        if re.search(r"(苍老|年迈|八十|古稀|耄耋|佝偻|颤颤巍巍|須发皆白|须发皆白)", text or ""):
            pitch = -3.0
    elif age_band == "中年":
        speed, pitch = 0.95, -1.0
    elif age_band == "少年":
        speed, pitch = 1.05, 1.0
    else:  # 青年
        speed, pitch = 1.0, 0.0
    return VoicePortrait(age_band=age_band, timbre=timbre, vibe=vibe,
                         speed=speed, pitch=pitch, source="rule")


def portrait_from_rules(item: dict[str, Any]) -> VoicePortrait:
    """关键词兜底：从角色档案推出音色画像（不调 LLM）。"""
    text = " ".join(str(item.get(k) or "") for k in ("name", "text", "profile", "role_type"))
    age_band = _detect_age_band(text)
    return _portrait_from_text(text, age_band)


def _finalize_portrait(p: VoicePortrait, text: str) -> VoicePortrait:
    """规范化 + 年龄安全网 + 年龄下限校正（老年真降调、少年真偏高）。"""
    band = p.age_band if p.age_band in _PORTRAIT_BANDS else _detect_age_band(text)
    # 安全网：档案里有明确老态/年龄时，不允许被 LLM 判成青壮年（反之亦然）。
    rule_band = _detect_age_band(text)
    if rule_band == "老年" and band in ("少年", "青年"):
        band = "老年"
    elif rule_band == "少年" and band == "老年":
        band = "少年"
    elif rule_band == "少年" and band == "青年" and re.search(
        r"(少年|少女|正太|萝莉|十六七|十七八|十八九|十[三四五六七]\s*岁|[1][0-9]\s*岁|初中|高中生)", text or ""
    ):
        band = "少年"
    # 气质安全网：档案里有明确「仗势/居高临下/威压」等证据时，不接受 LLM 的活泼/温柔误判
    rule_vibe = _vibe_from_text(text)
    if rule_vibe in ("威严", "冷峻") and p.vibe in ("", "活泼", "温柔"):
        p.vibe = rule_vibe
    speed = _clamp(p.speed, 0.85, 1.1)
    pitch = _clamp(p.pitch, -3.0, 3.0)
    if band == "老年":
        pitch = min(pitch, -2.0)
        if re.search(r"(苍老|年迈|八十|古稀|耄耋|佝偻|须发皆白|須发皆白)", text or ""):
            pitch = -3.0
        speed = min(speed, 0.92)
    elif band == "中年":
        if pitch > 0:
            pitch = 0.0
        speed = _clamp(speed, 0.9, 1.05)
    elif band == "少年":
        pitch = max(pitch, 1.0)
        speed = max(speed, 1.0)
    else:  # 青年
        pitch = _clamp(pitch, -1.0, 1.0)
    p.age_band = band
    p.speed = round(speed, 2)
    p.pitch = round(pitch, 1)
    return p


# ---------------------------------------------------------------------------
# 角色画像：LLM 批量生成（失败走规则兜底）
# ---------------------------------------------------------------------------

def _render_portrait_prompt(items: list[dict[str, Any]]) -> str:
    import json as _json

    payload = [
        {
            "index": it.get("index"),
            "name": it.get("name") or "",
            "gender": it.get("gender") or "unknown",
            "role_type": it.get("role_type") or "",
            "profile": (it.get("text") or "")[:600],
        }
        for it in items
    ]
    return (
        "你是资深漫剧配音导演。下面是角色档案。请为每个角色判断最适合的「音色画像」，"
        "只依据档案信息，不要编造。输出字段：\n"
        "- age_band：少年/青年/中年/老年 四选一\n"
        "- timbre：低沉/醇厚/清亮/沙哑/温柔/甜美/威严 之一，无法判断留空\n"
        "- vibe：沉稳/儒雅/活泼/冷峻/书卷气/古风/威严 之一，无法判断留空\n"
        "- speed：0.85~1.1 之间的语速倍率\n"
        "- pitch：-3~+3 的半音（负=更低沉）\n"
        "- index：必须与输入角色一一对应\n"
        "角色档案（JSON 数组）：\n"
        + _json.dumps(payload, ensure_ascii=False)
    )


_SYSTEM_PROMPT = "你是资深漫剧配音导演，只输出结构化结果，严格按输入 index 对应。"


async def build_portraits(
    items: list[dict[str, Any]], llm: Any | None = None,
) -> dict[int, VoicePortrait]:
    """批量生成角色音色画像。

    items 每项：`{index, name, gender, role_type, text}`，index 用资产 id 保证稳定。
    返回 `{index: VoicePortrait}`；LLM 失败或缺项时逐项回退关键词规则。
    """
    if not items:
        return {}

    got: dict[int, Any] = {}
    try:
        from ...ai.factory import get_llm
        from pydantic import BaseModel, Field

        class ActorPortraitItem(BaseModel):
            index: int = -1
            age_band: str = ""
            timbre: str = ""
            vibe: str = ""
            speed: float = 1.0
            pitch: float = 0.0

        class ActorPortraitBatch(BaseModel):
            portraits: list[ActorPortraitItem] = Field(default_factory=list)

        client = llm or get_llm()
        batch = await client.chat_structured(
            _render_portrait_prompt(items),
            ActorPortraitBatch,
            system_prompt=_SYSTEM_PROMPT,
            temperature=0.2,
            max_tokens=2000,
            max_retries=1,
        )
        for it in getattr(batch, "portraits", []) or []:
            try:
                got[int(it.index)] = it
            except (TypeError, ValueError):
                continue
    except Exception as e:  # noqa: BLE001
        logger.warning("[drama] 音色画像 LLM 失败，改用关键词兜底: %s: %s",
                       type(e).__name__, e)
        got = {}

    out: dict[int, VoicePortrait] = {}
    for it in items:
        idx = int(it.get("index"))
        text = " ".join(str(it.get(k) or "") for k in ("name", "text", "role_type"))
        raw = got.get(idx)
        if raw is None:
            out[idx] = portrait_from_rules(it)
            continue
        try:
            p = VoicePortrait(
                age_band=str(raw.age_band or "").strip(),
                timbre=str(raw.timbre or "").strip(),
                vibe=str(raw.vibe or "").strip(),
                speed=float(raw.speed if raw.speed is not None else 1.0),
                pitch=float(raw.pitch if raw.pitch is not None else 0.0),
                source="llm",
            )
        except (TypeError, ValueError):
            out[idx] = portrait_from_rules(it)
            continue
        out[idx] = _finalize_portrait(p, text)
    return out


# ---------------------------------------------------------------------------
# 打分与硬约束
# ---------------------------------------------------------------------------

def _score(portrait: VoicePortrait, meta: VoiceMeta) -> float:
    s = 0.0
    if meta.age_band == portrait.age_band:
        s += 10.0
    else:
        d = abs(_AGE_ORDER.get(meta.age_band, 2) - _AGE_ORDER.get(portrait.age_band, 2))
        s += {1: 3.0, 2: -3.0, 3: -8.0, 4: -12.0}.get(d, -3.0)
    if portrait.timbre and meta.timbre == portrait.timbre:
        s += 4.0
    if portrait.vibe and meta.vibe == portrait.vibe:
        s += 3.0
    elif portrait.vibe and meta.vibe in _VIBE_AFFINITY.get(portrait.vibe, set()):
        s += 2.0
    # 轻微偏好：有明确音色质感/气质的条目略加分
    if meta.timbre:
        s += 0.2
    return s


def _violates(portrait: VoicePortrait, meta: VoiceMeta) -> bool:
    """硬约束：返回 True 表示该音色绝对不能配给该角色。"""
    if portrait.age_band == "老年":
        if meta.child or meta.age_band in ("少年", "青年"):
            return True
    if portrait.age_band == "少年":
        if meta.age_band == "老年":
            return True
        # 少年不得配中老年男声（婆婆/青叔/渊博小叔/大叔/老爷一类）
        if meta.age_band in ("中年", "老年") and any(
            k in meta.name for k in ("婆婆", "青叔", "渊博小叔", "大叔", "老爷", "叔", "翁")
        ):
            return True
    return False


def cast_voice(
    portrait: VoicePortrait,
    gender: str | None,
    voices: list[dict[str, Any]],
    used: set[str] | None = None,
) -> CastResult:
    """为角色在音色目录中挑一个音色。

    - 先按性别过滤、排除已用，再剔除违反硬约束的候选；
    - 按打分排序取最优，同分再按 id 稳定排序；
    - 若严格通道无候选（硬约束/用量耗尽）→ 回退「按性别第一个未使用」并 warning。
    """
    used = used or set()
    want = "male" if gender == "male" else "female" if gender == "female" else None
    metas = [describe_voice(v) for v in voices]
    pool = [m for m in metas if m.id and (want is None or m.gender == want)]

    strict = [m for m in pool if m.id not in used and not _violates(portrait, m)]
    if strict:
        strict.sort(key=lambda m: (-_score(portrait, m), m.id))
        best = strict[0]
        return CastResult(best.id, portrait.speed, portrait.pitch, strict=True,
                          reason=f"age={best.age_band} timbre={best.timbre}")

    # 兜底：按性别第一个未使用（保持目录顺序，稳定）
    fallback = [m for m in pool if m.id not in used]
    if fallback:
        best = fallback[0]
        logger.warning(
            "[drama] 选角严格通道无可用（age=%s gender=%s），回退按性别第一个未使用: %s",
            portrait.age_band, gender, best.id,
        )
        return CastResult(best.id, portrait.speed, portrait.pitch, strict=False,
                          reason="fallback-first-unused")

    logger.warning("[drama] 无可用音色（gender=%s 已全部占用）", gender)
    return CastResult("", portrait.speed, portrait.pitch, strict=False, reason="no-voice")


# ---------------------------------------------------------------------------
# 旁白音色
# ---------------------------------------------------------------------------

def pick_narrator(voices: list[dict[str, Any]], used: set[str] | None = None) -> str:
    """挑一个「书卷气 / 沉稳」的旁白音色，且不与角色重复。"""
    used = used or set()
    metas = [describe_voice(v) for v in voices if str(v.get("id") or "")]
    pool = [m for m in metas if m.id not in used]
    if not pool:
        return ""

    def score(m: VoiceMeta) -> float:
        s = 0.0
        if m.vibe == "沉稳":
            s += 6.0
        if m.vibe == "儒雅":
            s += 5.0
        if m.child:
            s -= 20.0
        if any(k in m.blob for k in ("解说", "播客", "新闻", "译制", "有声")):
            s += 5.0
        if m.timbre in ("低沉", "醇厚"):
            s += 4.0
        if m.timbre == "甜美":
            s -= 3.0
        if m.age_band in ("中年", "老年"):
            s += 2.0
        return s

    pool.sort(key=lambda m: (-score(m), m.id))
    return pool[0].id


# ---------------------------------------------------------------------------
# 从资产构造画像输入
# ---------------------------------------------------------------------------

def cast_item_from_asset(asset: Any) -> dict[str, Any]:
    """把 DramaAsset 转成画像输入项（index 用资产 id，稳定幂等）。"""
    from .util import jload

    profile = jload(getattr(asset, "profile_json", "") or "{}", {})
    desc = jload(getattr(asset, "desc_json", "") or "{}", {})
    parts = [
        str(profile.get("profile") or ""),
        str(profile.get("speech_style") or ""),
        str(profile.get("under_pressure") or ""),
        str(profile.get("arc") or ""),
        str(profile.get("memory_hook") or ""),
        " ".join(str(x) for x in (profile.get("tags") or [])),
        str(desc.get("desc") or ""),
        # 定妆锚里常有年龄/体貌（如「五十岁上下清瘦男子」「白发白须老者」），必须参与画像
        str(desc.get("locked_prompt") or ""),
        str(getattr(asset, "drama_function", "") or ""),
    ]
    text = " ".join(p for p in parts if p)
    return {
        "index": int(getattr(asset, "id")),
        "name": str(getattr(asset, "name", "") or ""),
        "gender": str(getattr(asset, "gender", "") or "unknown"),
        "role_type": str(getattr(asset, "role_type", "") or ""),
        "text": text,
    }
