"""W441：灵感反同质化——题材/目标格冷却 + 母题指纹 + 语义去重闸门。

背景（12-27 用户反馈「最近生成的灵感非常糟糕」）：12-20 起灵感改走格子驱动路径后，
目标格连续多天都是 `manju|L2 主题|都市`/悬疑，而 cells 路径没有画像路径那套
「近 7 天同题材 ≥2 条降备选」的配额；跨天去重（`dedupe.find_cross_day_duplicate`）
只比 theme/logline 文本相似度与要素**字面**重合，换措辞就漏。结果最近 6 条
（#39–#44）全是同一个母题：「小人物靠偏门感知（听金属/旧物/邮戳）查旧案、翻拆迁
黑幕」，全是 male、全是竖屏漫剧。

本模块提供三件确定性工具（零 LLM 成本，可单测、可审计）：

1. **冷却**：`WINDOW_DAYS` 天内同一题材已有 `MAX_SAME_GENRE_PER_WINDOW` 条，
   或同一目标格出现过 → 不再选（`genre_cooled` / `cell_cooled`）；
2. **母题指纹**：把一条灵感拆成「主角职业 / 能力来源 / 反派结构 / 核心冲突 /
   结局走向」5 维，每维按关键词归到有限类别。判「同一母题」的口径（W444 校准）：
   同类维度 ≥ `MOTIF_SAME_DIMENSIONS`，**且**其中至少一维是「破局方式」
   （`role` 主角职业 / `ability` 能力来源）。只撞「反派结构/核心冲突/结局走向」
   这类粗粒度套路时**不硬拒**，交语义闸门判断（理由见下）。
3. **反重复清单**：把近 7 天条目的「标题 + 卖点 + 职业与能力 + 反派 + 收尾」渲染成
   一段「已用过、禁止重复」文本，注入提炼 prompt（两条生成路径都注入）。

另外提供**可选**的轻量语义闸门 `llm_same_motif()`：一次小 prompt 判定（默认模型
快速档），把「换措辞但所指相同」的漏网情况挡住；它**失败即放行**（fail-open）——
判定服务异常绝不能拖垮每日生成（宁多一条同质化，也不要当天不出稿）。

口径说明：母题指纹是「结构化归类」不是文本相似度，因此不读标题/摘录，不会把采集
信号内容带进生成侧。

W444 校准说明（12-27 05:00 自动运行 0 条产出的事故复盘）：12-27 那次 3 张新卡
（《休书破口处的反击》《陪跑三年，我自己上场》《婚宴配方被抢后我一口尝出伪劣》）
是全被这条「≥2 维同类」规则拒收的，而它们与旧条目同类的维度**只有**反派结构/
核心冲突/结局走向，从未撞主角职业或能力来源——因为这三个维度是粗粒度通用桶
（机构组织 / 旧案真相 / 公开清算 在 44 条里各出现十几次），跨题材的两条不同故事
几乎必然撞上。所以硬拒必须要求「破局方式」也同类：职业+能力（谁靠什么翻盘）才是
区分母题的实质。跨题材、仅通用套路相同的情形由 `llm_same_motif()` 语义闸门判断。
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

from ...ai.base import LLMTruncatedError

from .constants import genre_family_majors

logger = logging.getLogger(__name__)

#: 冷却窗口（天）：与 `dedupe.CROSS_DAY_DAYS` 主口径一致
WINDOW_DAYS = 7
#: 同一题材在窗口内最多几条（≥ 该值即冷却）
MAX_SAME_GENRE_PER_WINDOW = 2
#: 「同一母题」判定：5 维里同类的维度数达到该值，且其中至少一维是核心维度
MOTIF_SAME_DIMENSIONS = 2
#: 核心维度（「破局方式」）：主角职业 / 能力来源。硬拒必须至少同类其中一维，
#: 否则只是通用套路（反派/冲突/收尾桶）撞车，交语义闸门判断（W444）。
MOTIF_CORE_DIMENSIONS: tuple[str, ...] = ("role", "ability")
#: 反重复清单最多渲染多少条（按时间升序取最近 N 条，控制 prompt 体积）
MAX_USED_LINES = 8
#: 清单里每段文本的截断长度（字符）
USED_LINE_CLIP = 24
#: 语义闸门对比的最近条目上限
LLM_JUDGE_MAX_RECENT = 6
#: 语义闸门单次判定的输出预算（W444：原 300 token 在 group/book 上被 reasoning
#: 吃满，实测 `finish_reason=length tok_c=300 resp_chars=0` → 每次判定都抛错，
#: 而闸门「失败即放行」⇒ 语义这一层实际上一直没生效，正是 12-27 误杀无人拦到的原因）
LLM_JUDGE_MAX_TOKENS = 2000
#: 截断后升档到的一次性上限（同值重发只会再被截断一次）
LLM_JUDGE_MAX_TOKENS_CEILING = 4000

DIM_LABELS: dict[str, str] = {
    "role": "主角职业",
    "ability": "能力来源",
    "villain": "反派结构",
    "conflict": "核心冲突",
    "ending": "结局走向",
}
DIMENSION_ORDER: tuple[str, ...] = ("role", "ability", "villain", "conflict", "ending")

_WS_RE = re.compile(r"\s+")


# ---------------------------------------------------------------------------
# 关键词归类表（确定性、封闭、可审）
# ---------------------------------------------------------------------------
#: 主角职业
ROLE_CATEGORIES: dict[str, tuple[str, ...]] = {
    "设备检修": ("检修", "抢修", "巡线", "管廊", "管网", "电工", "水暖", "电梯",
                "机修", "值夜", "抄表", "锅炉", "线路工", "修管", "工地"),
    "旧物整理与归置": ("遗物整理", "遗物", "整理师", "分拣", "档案", "库房", "旧货",
                   "当铺", "收废", "回收", "旧物", "封箱"),
    "匠人手艺": ("木匠", "铁匠", "补瓷", "修表", "錾", "铸", "裁缝", "绣娘", "织",
               "裁", "雕刻", "补剑", "锻", "手艺"),
    "小吏差役": ("小吏", "差役", "衙役", "抄档", "书吏", "驿卒", "押司", "主簿",
               "典史", "刀笔", "吏"),
    "学徒与草根": ("学徒", "杂役", "外门弟子", "小工", "实习生", "临时工", "跑腿",
                "打杂", "伙计"),
    "医者法医": ("医生", "法医", "药师", "郎中", "护士", "仵作", "解剖", "医术"),
    "商贾账房": ("掌柜", "东家", "行商", "账房", "账本", "铺子", "跑堂", "货郎",
               "经商"),
    "媒体演艺": ("主播", "记者", "摄影", "编辑", "演员", "导演", "配音", "写手"),
    "军警差遣": ("刑警", "捕快", "巡检", "探案", "镖", "哨"),
    "农桑渔猎": ("农民", "猎户", "渔民", "药农", "佃户", "采药", "牧"),
    "内宅女眷": ("庶女", "弃妃", "丫鬟", "主母", "侧妃", "女眷", "绣女", "贵女",
               "嫡女", "妾", "闺"),
    "世家子弟": ("公子", "世子", "少卿", "少爷", "嫡子", "长房"),
    "技术研发": ("程序员", "工程师", "研发", "算法", "设计师", "分析师"),
}

#: 能力来源（金手指 / 靠什么破局）
ABILITY_CATEGORIES: dict[str, tuple[str, ...]] = {
    "感知残留": ("听见", "听到", "听声", "残响", "余响", "回声", "听觉",
               "掌心", "贴上", "摸到", "触到", "嗅", "气味", "声音"),
    "细节稽核": ("邮戳", "指纹", "油墨", "编号", "卷宗", "退件", "红章", "比对",
               "反推", "字迹", "印记", "批注", "户籍"),
    "账册算度": ("账本", "算账", "核算", "对账", "账目", "流水", "银钱", "算珠",
               "记账"),
    "系统面板": ("系统", "面板", "签到", "加点", "模拟", "副本", "任务栏"),
    "功法传承": ("功法", "灵根", "剑意", "丹", "符", "修炼", "秘籍", "传承"),
    "医毒之术": ("银针", "医术", "毒", "针", "药方", "诊"),
    "人脉情报": ("人脉", "情报", "内线", "关系网", "耳线"),
    "穿越重生": ("穿越", "重生", "回到", "前世", "回到十年前"),
}

#: 反派结构（压迫方是谁/什么结构）
VILLAIN_CATEGORIES: dict[str, tuple[str, ...]] = {
    "拆迁征收": ("拆迁", "腾退", "征收", "红线", "开发商", "地产", "收储", "清退"),
    "机构组织": ("公司", "集团", "董事", "老板", "财阀", "资本", "平台", "部门",
               "单位", "项目组", "运营", "总部"),
    "宗门门派": ("宗门", "长老", "执法堂", "首座", "掌门", "门派", "道统", "师尊"),
    "官府朝堂": ("官府", "衙门", "县令", "权臣", "朝堂", "相府", "御史", "府衙"),
    "宗族内宅": ("宗族", "族老", "嫡母", "继母", "婆婆", "夫家", "宅斗", "嫡姐"),
    "帮派江湖": ("帮派", "打手", "黑帮", "江湖", "堂口"),
    "同业竞争": ("同行", "对手", "竞争", "抢单", "同业"),
}

#: 核心冲突
CONFLICT_CATEGORIES: dict[str, tuple[str, ...]] = {
    "旧案真相": ("旧案", "旧账", "冤案", "真相", "失踪", "尘封", "十年前", "翻案",
               "秘密", "死信", "旧录音", "陈年"),
    "整顿拆迁": ("拆迁", "腾退", "征收", "红线", "改造", "收储", "清退", "关停"),
    "夺权夺产": ("夺嫡", "帝位", "家产", "继承", "夺权", "争产", "分家", "产业"),
    "身份错位": ("替身", "假身份", "冒名", "认错", "抱错", "冒充"),
    "婚约情仇": ("退婚", "悔婚", "婚约", "情仇", "婚变", "退亲", "背弃"),
    "绝境求生": ("荒岛", "绝境", "末世", "逃生", "活下去", "被困"),
    "复仇清算": ("复仇", "血债", "报仇", "反杀", "清算"),
    "经营发家": ("种田", "经营", "铺子", "发家", "养家", "生意"),
    "科考升阶": ("科考", "夺魁", "登顶", "升级", "宗门大比", "入仕"),
}

#: 结局走向（收尾套路）
ENDING_CATEGORIES: dict[str, tuple[str, ...]] = {
    "公开清算": ("听证", "公开", "当众", "发布会", "记者会", "举证", "曝光", "庭审",
               "法庭", "直播", "热搜", "记者"),
    "朝堂御前": ("御前", "朝堂", "殿上", "圣旨", "金殿", "上奏", "面圣"),
    "夺回家产": ("拿回", "夺回", "收回", "继承", "归位", "股权", "家产"),
    "归隐离别": ("归隐", "远走", "归乡", "离开", "退场"),
    "身份揭晓": ("揭穿", "揭晓", "真相大白", "认祖", "恢复身份", "洗清", "还了清白"),
    "登顶称尊": ("登顶", "夺魁", "封神", "称尊", "拜相", "封侯", "执掌"),
    "伏法受惩": ("伏法", "落网", "送进监狱", "罪成", "被抓", "收网", "判"),
}

#: 占位符前缀 → 归类（有具名组织/宗门时用占位符判，比关键词更稳）
_PLACEHOLDER_CATEGORIES: dict[str, dict[str, str]] = {
    "villain": {"{{ORG": "机构组织", "{{SECT": "宗门门派"},
    "conflict": {"{{ORG": "机构组织"},
    "role": {"{{SECT": "宗门门派"},
}


def _clip(text: Any, limit: int = USED_LINE_CLIP) -> str:
    text = _WS_RE.sub(" ", str(text or "")).strip()
    return text if len(text) <= limit else text[:limit] + "…"


def _get(obj: Any, key: str, default: Any = "") -> Any:
    """鸭子类型取字段：dict（DB 行/dedupe row）与 pydantic 对象都支持。"""
    if isinstance(obj, Mapping):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _as_mapping(value: Any) -> Mapping[str, Any]:
    if isinstance(value, Mapping):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError):
            return {}
        return parsed if isinstance(parsed, Mapping) else {}
    if value is None:
        return {}
    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        try:
            dumped = model_dump()
        except Exception:  # noqa: BLE001 - 取不到就当没有
            return {}
        return dumped if isinstance(dumped, Mapping) else {}
    return {}


def _join(values: Iterable[Any]) -> str:
    return " ".join(str(v) for v in values if v)


def motif_texts(item: Any) -> dict[str, str]:
    """把一条灵感拆成 5 维比较文本（只读条目自身的结构化字段）。"""
    pj = _as_mapping(_get(item, "protagonist_json"))
    novel = _as_mapping(_get(item, "novel_payload", None) or _get(item, "novel_payload_json", None))
    novel_theme = str(novel.get("theme") or "")
    title = _get(item, "title")
    logline = _get(item, "logline")
    theme = _get(item, "theme")
    hook = _get(item, "hook")
    rhythm = _get(item, "rhythm")
    identity = pj.get("identity")
    desire = pj.get("desire")
    obstacle = pj.get("obstacle")
    golden = pj.get("golden_finger")
    return {
        "role": _join([title, logline, identity]),
        "ability": _join([golden, logline, theme, novel_theme]),
        "villain": _join([obstacle, logline, theme, novel_theme]),
        "conflict": _join([logline, theme, novel_theme, desire, hook]),
        # 结局走向是主题正文的收尾段：取尾部，避免全篇「旧案」词干扰
        "ending": _join([novel_theme[-900:], rhythm, _clip(logline, 80)]),
    }


def _classify(dim: str, text: str, categories: dict[str, tuple[str, ...]]) -> str:
    """按关键词命中数归类（并列时按表内顺序取先者，保证确定性）。"""
    if not text:
        return ""
    best, best_hits = "", 0
    for label, words in categories.items():
        hits = sum(text.count(w) for w in words)
        if hits > best_hits:
            best, best_hits = label, hits
    for prefix, label in _PLACEHOLDER_CATEGORIES.get(dim, {}).items():
        if text.count(prefix) >= 2 or (not best and prefix in text):
            if best_hits < 2:
                best = label
    return best


def motif_of(item: Any) -> dict[str, str]:
    """5 维母题指纹（类别名；判不出来的维度为空串，不猜）。"""
    texts = motif_texts(item)
    return {
        "role": _classify("role", texts["role"], ROLE_CATEGORIES),
        "ability": _classify("ability", texts["ability"], ABILITY_CATEGORIES),
        "villain": _classify("villain", texts["villain"], VILLAIN_CATEGORIES),
        "conflict": _classify("conflict", texts["conflict"], CONFLICT_CATEGORIES),
        "ending": _classify("ending", texts["ending"], ENDING_CATEGORIES),
    }


def shared_dimensions(a: Mapping[str, str], b: Mapping[str, str]) -> list[str]:
    """两条母题指纹「同类」的维度（空类别不算同类，避免未归类互相匹配）。"""
    return [
        dim for dim in DIMENSION_ORDER
        if a.get(dim) and b.get(dim) and a.get(dim) == b.get(dim)
    ]


def is_same_motif(a: Mapping[str, str], b: Mapping[str, str]) -> bool:
    """两条指纹是否同一母题（W444 口径：≥2 维同类，且含 role/ability 之一）。

    `role`/`ability` 是「谁靠什么翻盘」，`villain`/`conflict`/`ending` 是粗粒度
    通用桶（机构组织、旧案真相、公开清算在全部条目里高频出现）。只撞通用桶不算
    同一母题——那正是 12-27 误杀 3 张新卡的根因。
    """
    shared = shared_dimensions(a, b)
    if len(shared) < MOTIF_SAME_DIMENSIONS:
        return False
    return any(dim in MOTIF_CORE_DIMENSIONS for dim in shared)

# ---------------------------------------------------------------------------
# 近 7 天画像（冷却 + 清单）
# ---------------------------------------------------------------------------

@dataclass(slots=True)
class RecentProfile:
    """近 WINDOW_DAYS 天条目的汇总视图。"""

    window_days: int = WINDOW_DAYS
    genre_counts: dict[str, int] = field(default_factory=dict)
    audiences: dict[str, int] = field(default_factory=dict)
    cell_ids: set[str] = field(default_factory=set)
    items: list[Any] = field(default_factory=list)
    motifs: list[tuple[Any, dict[str, str]]] = field(default_factory=list)

    def genre_reason(self, genre_major: str) -> str:
        """返回冷却理由（未冷却返回空串）。"""
        key = (genre_major or "").strip()
        if not key:
            return ""
        count = int(self.genre_counts.get(key) or 0)
        if count >= MAX_SAME_GENRE_PER_WINDOW:
            return (
                f"题材「{key}」近 {self.window_days} 天已有 {count} 条"
                f"（上限 {MAX_SAME_GENRE_PER_WINDOW} 条），冷却中"
            )
        return ""

    def genre_quota(
        self, *, genre_major: str = "", genre_name: str = "",
    ) -> tuple[list[str], list[str]]:
        """W456：按「题材族」算可用/已冷却的一级题材（`(allowed, cooled)`）。

        格子题材名（`言情`/`悬疑灵异`…）常常不唯一对应一个一级题材，冷却必须覆盖
        该格可能落到的一级题材。族内还有空着的题材 → 该格仍可选，把可用题材交给
        提炼 prompt 与闸门；族内**全部满额**才算冷却（返回 `allowed == []`）。
        """
        family = genre_family_majors(genre_name, major=genre_major)
        if not family:
            return [], []
        cooled = [
            m for m in family
            if int(self.genre_counts.get(m) or 0) >= MAX_SAME_GENRE_PER_WINDOW
        ]
        allowed = [m for m in family if m not in cooled]
        return allowed, cooled

    def genre_family_reason(
        self, *, genre_major: str = "", genre_name: str = "",
    ) -> str:
        """族口径的冷却理由：族内全部满额才返回理由，否则空串（W456）。"""
        allowed, cooled = self.genre_quota(
            genre_major=genre_major, genre_name=genre_name,
        )
        if not cooled or allowed:
            return ""
        detail = "、".join(
            f"{m} {int(self.genre_counts.get(m) or 0)} 条" for m in cooled
        )
        return (
            f"题材族「{genre_name or genre_major}」内全部题材近 {self.window_days} 天"
            f"已满额（{detail}，上限 {MAX_SAME_GENRE_PER_WINDOW} 条），冷却中"
        )

    def cell_reason(self, cell_id: str) -> str:
        """返回格子冷却理由（未冷却返回空串）。"""
        key = (cell_id or "").strip()
        if key and key in self.cell_ids:
            return f"目标格「{key}」近 {self.window_days} 天已用过，冷却中"
        return ""

    def is_cooled(self, *, genre_major: str = "", cell_id: str = "") -> bool:
        return bool(self.genre_reason(genre_major) or self.cell_reason(cell_id))


def build_recent_profile(items: Iterable[Any], *, window_days: int = WINDOW_DAYS) -> RecentProfile:
    """由近 7 天条目（时间升序）构建画像。"""
    profile = RecentProfile(window_days=window_days)
    for item in items:
        genre = str(_get(item, "genre_major") or "").strip()
        if genre:
            profile.genre_counts[genre] = profile.genre_counts.get(genre, 0) + 1
        audience = str(_get(item, "audience") or "").strip()
        if audience:
            profile.audiences[audience] = profile.audiences.get(audience, 0) + 1
        cell_id = str(_get(item, "demand_cell_id") or "").strip()
        if cell_id:
            profile.cell_ids.add(cell_id)
        profile.items.append(item)
        profile.motifs.append((item, motif_of(item)))
    return profile


def find_motif_collisions(
    card: Any, profile: RecentProfile | Iterable[Any], *, limit: int = 3,
) -> list[tuple[Any, list[str]]]:
    """新卡与近 7 天条目「同一母题」的碰撞清单（按同类维度数降序）。"""
    if isinstance(profile, RecentProfile):
        pairs = profile.motifs
    else:
        pairs = [(item, motif_of(item)) for item in profile]
    fingerprint = motif_of(card)
    hits: list[tuple[Any, list[str]]] = []
    for item, mot in pairs:
        shared = shared_dimensions(fingerprint, mot)
        if is_same_motif(fingerprint, mot):
            hits.append((item, shared))
    hits.sort(key=lambda p: len(p[1]), reverse=True)
    return hits[:limit]


def describe_collision(hits: list[tuple[Any, list[str]]]) -> str:
    """碰撞摘要（写日志/写纠正段；只写维度名与标题，不写正文）。"""
    if not hits:
        return ""
    parts = []
    for item, shared in hits:
        labels = "、".join(DIM_LABELS[d] for d in shared)
        parts.append(f"《{_clip(_get(item, 'title'), 24)}》（同类维度：{labels}）")
    return "；".join(parts)


def render_used_block(
    profile: RecentProfile | Iterable[Any], *, max_lines: int = MAX_USED_LINES,
) -> str:
    """「近 7 天已用过、禁止重复」清单（注入提炼 prompt）。

    只写条目自身字段（标题/卖点/职业与能力/反派/收尾），每一段都截断，
    控制 prompt 体积；无条目 → 返回空串（渲染端显示「（暂无）」）。

    W444：行数与每段截断都收紧了（12→8 行、32→24 字、题材标题 28→20 字、
    收尾取主题正文尾 160 字）。12-27 那次 distill 的 prompt 输入量实测约 7100
    token，其中这份清单占约 2800 字；收紧后省下的体积直接减少了「输入 prompt
    过大 + 输出预算被 reasoning 吃满」引发的截断重试。
    """
    items = list(profile.items if isinstance(profile, RecentProfile) else profile)
    if not items:
        return ""
    lines: list[str] = []
    for idx, item in enumerate(items[-max_lines:], start=1):
        role = _as_mapping(_get(item, "protagonist_json"))
        novel = _as_mapping(
            _get(item, "novel_payload", None) or _get(item, "novel_payload_json", None)
        )
        novel_theme = str(novel.get("theme") or "")
        ending_text = novel_theme[-160:] if novel_theme else str(_get(item, "rhythm") or "")
        genre = str(_get(item, "genre_major") or "") or "未标题材"
        lines.append(
            f"{idx}. [{genre}] {_clip(_get(item, 'title'), 20)}"
            f"｜卖点：{_clip(_get(item, 'logline'), USED_LINE_CLIP)}"
            f"｜职业：{_clip(role.get('identity'), USED_LINE_CLIP)}"
            f"｜能力：{_clip(role.get('golden_finger'), USED_LINE_CLIP)}"
            f"｜反派：{_clip(role.get('obstacle'), USED_LINE_CLIP)}"
            f"｜收尾：{_clip(ending_text, USED_LINE_CLIP)}"
        )
    return "\n".join(lines)


def render_motif_block(card: Any) -> str:
    """新卡的 5 维摘要（语义闸门 prompt 用；也用于日志）。"""
    pj = _as_mapping(_get(card, "protagonist_json"))
    novel = _as_mapping(_get(card, "novel_payload", None) or _get(card, "novel_payload_json", None))
    novel_theme = str(novel.get("theme") or "")
    return "\n".join((
        f"- 主角职业：{_clip(pj.get('identity'), 60)}",
        f"- 能力来源：{_clip(pj.get('golden_finger'), 60)}",
        f"- 反派结构：{_clip(pj.get('obstacle'), 60)}",
        f"- 核心冲突：{_clip(_get(card, 'logline') or _get(card, 'theme'), 60)}",
        f"- 结局走向：{_clip(novel_theme[-180:], 60)}",
    ))


# ---------------------------------------------------------------------------
# 语义去重闸门（可选，一次轻量 LLM 判定；失败即放行）
# ---------------------------------------------------------------------------

async def llm_same_motif(
    card: Any, recent_items: list[Any], llm: Any, *, max_recent: int = LLM_JUDGE_MAX_RECENT,
    model: str | None = None,
) -> tuple[bool, str]:
    """轻量语义判定：新卡与近 7 天任一条是否仍是同一母题。

    返回 `(是否同母题, 说明)`。**任何异常都返回 (False, 原因)**：判定不可用时放行，
    不把每日生成卡死在去重服务上（成本与可靠性取舍见交付报告）。

    W444：输出预算 300→2000，截断时先**升档**重试一次（4000）再放弃。12-27 用
    group/book 实测：300 token 全被 reasoning 吃满（`tok_p≈1592 tok_c=300
    resp_chars=0`），每次判定都抛 `LLMTruncatedError` → 闸门静默 fail-open，
    语义去重这一层实际上从未生效。
    """
    if not recent_items or llm is None:
        return False, "无对比条目"
    from . import prompts as prompts_mod
    from .types import MotifVerdict

    recent_block = render_used_block(recent_items, max_lines=max_recent)
    prompt = prompts_mod.render_motif_judge_prompt(
        card_block=render_motif_block(card), recent_block=recent_block,
    )
    verdict = None
    budget = LLM_JUDGE_MAX_TOKENS
    for attempt in range(2):
        try:
            verdict = await llm.chat_structured(
                prompt, MotifVerdict,
                system_prompt=prompts_mod.MOTIF_JUDGE_SYSTEM,
                temperature=0.0, max_tokens=budget, use_fast_model=True,
                **({"model": model} if model else {}),
            )
            break
        except LLMTruncatedError as e:
            if attempt == 0:
                budget = LLM_JUDGE_MAX_TOKENS_CEILING
                logger.warning(
                    "[inspiration] 母题判定被截断，升档重试 max_tokens=%d（%s）",
                    budget, e,
                )
                continue
            logger.warning("[inspiration] 母题语义判定不可用，放行：截断 %s", e)
            return False, f"判定不可用（截断，max_tokens={budget}）"
        except Exception as e:  # noqa: BLE001 - 闸门失败即放行
            logger.warning(
                "[inspiration] 母题语义判定不可用，放行：%s: %s", type(e).__name__, e,
            )
            return False, f"判定不可用（{type(e).__name__}）"
    if not isinstance(verdict, MotifVerdict):
        return False, "判定结果类型异常"
    note = "；".join(str(x) for x in (verdict.dims or [])) or (verdict.reason or "")
    return bool(verdict.same_motif), note


# ---------------------------------------------------------------------------
# W452：风格轮换（口吻 / 标题形态 / 开头类型）+ 已用标题与开头清单
# ---------------------------------------------------------------------------
#
# 背景（12-31 用户反馈「灵感越来越像同一个模板」）：同一题材连续几天出稿时，
# 模型会稳定地复用一个叙事口吻（白描+隐忍）、一种标题形态（「被…后的…」直觉式）
# 和一种开头（先给结论再回叙）。`render_used_block` 只约束「母题」不约束「写法」，
# 所以母题换了、读起来仍然像同一批。
#
# 本节的三个 pick 都是**确定性抽样**（`sha1(日期|格|受众|题材)` 取模），
# 同一格同一天必然抽到同一组风格（可复现、可审计、零 LLM 成本）；重抽时
# `bump=attempt+1` 换下一组，保证「换个开头」不会又抽回同一组。

#: 6 种叙事口吻（标签, 写作要求）
VOICES: tuple[tuple[str, str], ...] = (
    ("市井白描", "用菜价、器具、口音、天气这类生活细节讲事；句子短，少形容词"),
    ("冷硬职业视角", "以工序、规程、账目、器械为叙述骨架，把情绪压在动作后面"),
    ("贴身限知第三人称", "只写主角看得见听得见的；读者与主角同时发现"),
    ("说书人", "有讲述腔与适度评点，但不用总结金句与排比"),
    ("文书体", "以单据、名册、供词、抄件等文本形态推进，信息靠文书本身露出来"),
    ("反视角", "从对手/旁观者位置看他，主角的强由别人嘴里漏出来"),
)

#: 4 种开头类型（标签, 写作要求）
HOOK_OPENERS: tuple[tuple[str, str], ...] = (
    ("动作开场", "第一句就是一个正在发生的动作（手上有事、脚下有事）"),
    ("声音细节开场", "第一句给一个异常的声音/气味/温度，先不给解释"),
    ("对白开场", "第一句直接是人物对白，信息藏在语气里"),
    ("结果倒置开场", "先给一个已经发生的结果/场面，再回一句交代怎么走到这里"),
)

#: 5 种标题形态（标签, 写作要求）
TITLE_FORMS: tuple[tuple[str, str], ...] = (
    ("目标期限式", "把要达成的目标和一个期限写进标题（多少天/哪个节前）"),
    ("身份反差式", "把身份与反差并置（干这行的，偏要去做那一行的事）"),
    ("物件悬念式", "把一个关键物件写进标题，让它成为悬念起点"),
    ("对白式", "用一句会让人追问「谁说的、为什么」的话做标题"),
    ("处境选择式", "把一个人被逼到二选一的处境写进标题"),
)

#: 标题形态启发式识别的关键词（只用于统计「近 7 天最常用形态」，不参与校验）
_TITLE_FORM_HINTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("对白式", ("「", "」", "？", "吗", "呢")),
    ("处境选择式", ("还是", "要么", "宁可", "不如", "只能")),
    ("目标期限式", ("之前", "当天", "三天", "七天", "十天", "期限", "倒计时", "年前", "月底")),
    ("物件悬念式", ("账本", "册子", "符", "钥匙", "契", "图纸", "名册", "印章", "照片", "卷宗")),
    ("身份反差式", ("却", "偏要", "反倒是", "其实", "原来", "做了", "干了")),
)

#: 风格清单里列多少条历史标题/开头
MAX_STYLE_LINES = 8


def _sha_index(seed: str, size: int, bump: int = 0) -> int:
    digest = hashlib.sha1(seed.encode("utf-8")).hexdigest()
    return (int(digest[:8], 16) + max(0, int(bump))) % max(1, size)


def style_seed(*, item_date: str, cell_id: str, audience: str, genre: str) -> str:
    """风格抽样种子（同一格同一天恒定；换一格/换一天才变）。"""
    return f"{item_date}|{cell_id}|{audience}|{genre or ''}"


def _pick(pool: tuple[tuple[str, str], ...], seed: str, bump: int) -> tuple[str, str]:
    idx = _sha_index(seed, len(pool), bump)
    return pool[idx]


def pick_voice(*, item_date: str, cell_id: str, audience: str, genre: str,
               bump: int = 0) -> tuple[str, str]:
    """本轮叙事口吻（标签, 写作要求）。"""
    return _pick(VOICES, style_seed(item_date=item_date, cell_id=cell_id,
                                   audience=audience, genre=genre), bump)


def pick_title_form(*, item_date: str, cell_id: str, audience: str, genre: str,
                    bump: int = 0) -> tuple[str, str]:
    """本轮标题形态（标签, 写作要求）。"""
    return _pick(TITLE_FORMS, style_seed(item_date=item_date, cell_id=cell_id,
                                        audience=audience, genre=genre), bump)


def pick_hook_opener(*, item_date: str, cell_id: str, audience: str, genre: str,
                     bump: int = 0) -> tuple[str, str]:
    """本轮开头类型（标签, 写作要求）。"""
    return _pick(HOOK_OPENERS, style_seed(item_date=item_date, cell_id=cell_id,
                                          audience=audience, genre=genre), bump)


def _opener(text: Any, size: int) -> str:
    plain = re.sub(r"\{\{[A-Z]{2,6}\d+\}\}", "", str(text or ""))
    han = "".join(re.findall(r"[\u4e00-\u9fff]", plain))
    return han[:size]


def openers_of(item: Any) -> dict[str, str]:
    """条目的开头指纹：theme 前 6 字 / hook 前 8 字（与确定性校验同口径）。"""
    return {
        "theme": _opener(_get(item, "theme"), 6),
        "hook": _opener(_get(item, "hook"), 8),
        "title": str(_get(item, "title") or ""),
    }


def title_form_of(title: Any) -> str:
    """标题形态的启发式归类（只用于统计「最常用形态」，判错不影响生成）。"""
    text = str(title or "")
    for label, hints in _TITLE_FORM_HINTS:
        if any(h in text for h in hints):
            return label
    return "其他"


def dominant_title_forms(items: Iterable[Any]) -> tuple[str, int]:
    """近 7 天最常用的标题形态与出现次数（无历史 → ("", 0)）。"""
    counts: dict[str, int] = {}
    for item in items:
        label = title_form_of(_get(item, "title"))
        counts[label] = counts.get(label, 0) + 1
    if not counts:
        return "", 0
    label = max(counts, key=lambda k: (counts[k], k))
    return label, counts[label]


def render_style_block(
    recent_items: Iterable[Any], *, item_date: str, cell_id: str, audience: str,
    genre: str, bump: int = 0, max_lines: int = MAX_STYLE_LINES,
) -> str:
    """「本轮风格与轮换」清单（注入 distill prompt，紧跟 avoid_block）。

    内容：近 7 天已用标题 / 已用开头 / 已出现句式（固定提醒）/ 本轮禁用形态 /
    本轮标题形态 / 本轮叙事口吻 / 本轮开头类型。均为我们自己的条目字段，
    不含任何采集信号。
    """
    items = list(recent_items)
    voice, voice_rule = pick_voice(item_date=item_date, cell_id=cell_id,
                                   audience=audience, genre=genre, bump=bump)
    form, form_rule = pick_title_form(item_date=item_date, cell_id=cell_id,
                                      audience=audience, genre=genre, bump=bump)
    opener, opener_rule = pick_hook_opener(item_date=item_date, cell_id=cell_id,
                                           audience=audience, genre=genre, bump=bump)
    banned, banned_count = dominant_title_forms(items)
    lines: list[str] = []

    if items:
        recent = items[-max_lines:]
        lines.append("近 7 天已用标题（不得复用同一标题形态，也不得照抄）")
        for idx, item in enumerate(recent, start=1):
            form_label = title_form_of(_get(item, "title"))
            lines.append(f"{idx}. [{form_label}] {_clip(_get(item, 'title'), 20)}")
        lines.append("近 7 天已用开头（theme 前 6 字 / hook 前 8 字，不得重复）")
        for idx, item in enumerate(recent, start=1):
            finger = openers_of(item)
            lines.append(
                f"{idx}. theme：{finger['theme'] or '（空）'}"
                f"｜hook：{_clip(finger['hook'], 8) or '（空）'}"
            )
    else:
        lines.append("近 7 天暂无已用标题与开头。")

    lines.append(
        "已出现句式（这些写法已用过，本轮一律换掉）：theme/logline/hook 不以「被…」"
        "「被…后/那日」起手；hook 不以「前3秒/前三秒」起手；不写「每N集一次」；"
        "不写「{{P1}}——」式身份句；同句不连点两个具名实体。"
    )
    if banned and banned_count >= 2 and banned != "其他":
        lines.append(f"本轮禁用标题形态：{banned}（近 7 天已用 {banned_count} 次）")
    else:
        lines.append("本轮禁用标题形态：（近 7 天无明显惯用形态）")
    lines.append(f"本轮标题形态：{form}——{form_rule}")
    lines.append(f"本轮叙事口吻：{voice}——{voice_rule}")
    lines.append(f"本轮开头类型：{opener}——{opener_rule}")
    return "\n".join(lines)


@dataclass(slots=True)
class StyleChoice:
    """本轮风格选择（block 注入 prompt，meta 落 `_qa` 与日志）。"""

    block: str
    meta: dict[str, Any] = field(default_factory=dict)


def build_style_choice(
    recent_items: Iterable[Any], *, item_date: str, cell_id: str, audience: str,
    genre: str, bump: int = 0,
) -> StyleChoice:
    """一次性算出 block + meta（避免两处各抽一次导致 prompt 与记录不一致）。"""
    items = list(recent_items)
    block = render_style_block(
        items, item_date=item_date, cell_id=cell_id, audience=audience,
        genre=genre, bump=bump,
    )
    voice, _ = pick_voice(item_date=item_date, cell_id=cell_id, audience=audience,
                          genre=genre, bump=bump)
    form, _ = pick_title_form(item_date=item_date, cell_id=cell_id, audience=audience,
                              genre=genre, bump=bump)
    opener, _ = pick_hook_opener(item_date=item_date, cell_id=cell_id,
                                 audience=audience, genre=genre, bump=bump)
    banned, banned_count = dominant_title_forms(items)
    return StyleChoice(block=block, meta={
        "voice": voice,
        "title_form": form,
        "hook_opener": opener,
        "banned_title_form": banned if banned_count >= 2 else "",
        "seed": style_seed(item_date=item_date, cell_id=cell_id,
                           audience=audience, genre=genre),
        "bump": bump,
    })
