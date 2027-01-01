"""「灵感」题材库与常量。

题材库与前端 `frontend/src/lib/novelGenres.ts` 保持一致（后端校验来源）。
"""
from __future__ import annotations

import logging
import re
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

logger = logging.getLogger(__name__)

# 一级题材 → 二级细分（与 novelGenres.ts 的 NOVEL_GENRES 逐字对齐）
NOVEL_GENRES: dict[str, list[str]] = {
    "玄幻": ["东方玄幻", "异世大陆", "王朝争霸", "高武世界", "神话修真", "领主种田", "剑与魔法", "热血升级", "无敌流", "系统流"],
    "奇幻": ["剑与魔法", "史诗奇幻", "黑暗奇幻", "异世界", "低魔奇幻"],
    "仙侠": ["修真文明", "幻想修仙", "现代修真", "古典仙侠", "洪荒封神", "凡人流", "剑修", "丹道", "宗门养成"],
    "武侠": ["传统武侠", "武侠幻想", "国术无双", "江湖恩怨", "朝廷江湖", "古武未来"],
    "都市": ["都市异能", "都市生活", "都市商战", "校园青春", "娱乐明星", "神豪流", "系统流", "神医", "兵王", "娱乐圈"],
    "历史": ["架空历史", "秦汉", "三国", "两宋元明", "清史民国", "穿越历史", "历史传记", "历史种田"],
    "军事": ["军旅生活", "战争幻想", "抗战烽火", "谍战特工", "雇佣兵", "军事科技"],
    "游戏": ["虚拟网游", "游戏异界", "电子竞技", "游戏主播", "全民游戏", "游戏系统"],
    "体育": ["篮球", "足球", "田径", "综合格斗", "棋牌", "体育竞技"],
    "科幻": ["星际文明", "时空穿梭", "未来世界", "末世危机", "超级科技", "人工智能", "机甲", "赛博朋克", "硬科幻"],
    "悬疑": ["悬疑推理", "侦探推理", "诡秘悬疑", "奇妙世界", "社会推理", "刑侦"],
    "灵异恐怖": ["恐怖惊悚", "灵异神怪", "民间怪谈", "盗墓", "风水玄学"],
    "现实": ["现实百态", "社会职场", "青春文学", "家庭伦理", "官场商战", "乡村"],
    "职场": ["职场成长", "创业经商", "金融商战", "职场情感"],
    "校园": ["校园恋爱", "校园成长", "热血青春", "学院流"],
    "现代言情": ["都市总裁", "豪门世家", "婚恋情感", "白月光", "破镜重圆", "甜宠", "虐恋", "女强", "系统快穿"],
    "古代言情": ["宫斗宅斗", "宫廷侯爵", "江湖情缘", "穿越重生", "种田经商", "女强", "庶女逆袭", "仙侠言情"],
    "幻想言情": ["玄幻言情", "奇幻空间", "系统穿书", "快穿", "年代文"],
    "年代种田": ["年代文", "种田文", "六零七零", "知青", "乡村生活"],
    "耽美": ["现代耽美", "古代耽美", "幻想耽美", "ABO", "无限流"],
    "百合": ["现代百合", "古代百合", "幻想百合"],
    "N次元": ["轻小说", "同人", "综漫", "搞笑吐槽", "次元幻想", "变身"],
    "无限流": ["无限流", "诸天万界", "快穿", "轮回乐园"],
    "短篇其他": ["短篇小说", "微小说", "脑洞", "规则怪谈", "群像", "单元剧"],
}

# 受众 → 题材大类（与 novelGenres.ts 的 AUDIENCE_GENRES 对齐）
AUDIENCE_GENRES: dict[str, list[str]] = {
    "male": ["玄幻", "奇幻", "武侠", "仙侠", "科幻", "军事", "历史", "都市", "游戏", "体育", "悬疑", "灵异恐怖", "N次元", "无限流", "现实", "职场", "校园", "短篇其他"],
    "female": ["现代言情", "古代言情", "幻想言情", "年代种田", "仙侠", "玄幻", "都市", "校园", "职场", "现实", "悬疑", "耽美", "百合", "N次元", "短篇其他"],
}

# 用于信号聚类的一级题材关键词（title/excerpt 命中即归入该题材簇）
GENRE_MAJORS: tuple[str, ...] = tuple(NOVEL_GENRES.keys())

#: W456：需求格题材名 → 该格**可能落到的一级题材族**（族内任一题材都算「同族」）。
#:
#: 背景：选格冷却按「一级题材条数」算，而格子的题材名常常不对应唯一一级题材
#: （`言情` 可能是现代言情/古代言情/幻想言情）。只看格名 → 冷却了「言情」这个名字
#: （条数 0）却放过了真正要落的「现代言情」（已满 2 条），于是提炼白跑一次。
#:
#: 口径：**只收语义上确实同族、不会把题材搬去无关类目的映射**。能从格名里直接
#: 撞到的一级题材由 `genre_family_majors()` 自动并入（`悬疑灵异` 撞到「悬疑」、
#: `奇幻仙侠` 撞到「奇幻」「仙侠」等），这里只补撞不到的歧义名。
#: 判断不清的（`家庭`/`青春成长`/`古代权谋` 等跨两三类）**不映射**，保持旧行为：
#: 族冷却只按能确定的题材算，宁少也不乱搬。
GENRE_FAMILY: dict[str, tuple[str, ...]] = {
    "言情": ("现代言情", "古代言情", "幻想言情"),
    "古言": ("古代言情",),
    "现言": ("现代言情",),
    "豪门总裁": ("现代言情",),
    "青春甜宠": ("现代言情",),
    "宫斗宅斗": ("古代言情",),
    "古风世情": ("古代言情",),
    "玄幻言情": ("幻想言情",),
}

# 推荐类型枚举
RECOMMENDED_TYPES = ("drama", "novel")
# 受众枚举
AUDIENCES = ("male", "female")


def subs_of(genre_major: str) -> list[str]:
    """返回某一级题材的细分列表；未知题材返回空列表。"""
    return NOVEL_GENRES.get(genre_major, [])


def genre_family_majors(genre_name: str, *, major: str = "") -> tuple[str, ...]:
    """把需求格题材名（+已知一级题材）映射成「同族一级题材」有序元组。

    - 已知 `major` 合法时先放它（格子已强制题材）；
    - 再并入格名字符串里直接包含的一级题材（`悬疑灵异`→悬疑、`奇幻仙侠`→奇幻/仙侠）；
    - 最后并入 `GENRE_FAMILY` 里为歧义名补的族。

    返回空元组 = 该格题材无法确定族 → 调用方退回旧的单题材口径。
    """
    name = (genre_name or "").strip()
    out: list[str] = []

    def _add(item: str) -> None:
        item = (item or "").strip()
        if item in NOVEL_GENRES and item not in out:
            out.append(item)

    _add(major)
    for known in GENRE_MAJORS:
        if known and known in name:
            _add(known)
    for extra in GENRE_FAMILY.get(name, ()):  # 歧义名补齐
        _add(extra)
    return tuple(out)


def validate_genre(genre_major: str, genre_minor: str | None = None) -> tuple[bool, str]:
    """校验题材：一级必须属于题材库；给出细分时必须属于对应 subs。

    返回 (是否合法, 中文错误说明)。
    """
    genre_major = (genre_major or "").strip()
    if genre_major not in NOVEL_GENRES:
        return False, f"题材大类不在题材库中：{genre_major or '（空）'}"
    if genre_minor is None:
        return True, ""
    genre_minor = genre_minor.strip()
    if genre_minor and genre_minor not in NOVEL_GENRES[genre_major]:
        return False, f"细分题材 {genre_minor} 不属于 {genre_major} 的细分列表"
    return True, ""


def genre_hint(text: str) -> str:
    """扫描标题/摘录，返回第一个命中的一级题材；无命中返回空串。"""
    if not text:
        return ""
    for major in GENRE_MAJORS:
        if major in text:
            return major
    return ""


# ---------------------------------------------------------------------------
# 时区 / 每日运行时间工具
# ---------------------------------------------------------------------------

_DEFAULT_TIMEZONE = "Asia/Shanghai"
_DEFAULT_DAILY_TIME = "05:00"
_TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


def resolve_timezone(name: str | None) -> ZoneInfo:
    """解析时区；非法值回退 Asia/Shanghai 并告警。"""
    tz_name = (name or "").strip() or _DEFAULT_TIMEZONE
    try:
        return ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError):
        logger.warning(
            "[inspiration] INSPIRATION_TIMEZONE 非法（%r），回退 %s", tz_name, _DEFAULT_TIMEZONE,
        )
        return ZoneInfo(_DEFAULT_TIMEZONE)


def parse_daily_time(raw: str | None) -> tuple[int, int]:
    """解析 HH:MM；非法回退 05:00 并告警。返回 (hour, minute)。"""
    value = (raw or "").strip()
    m = _TIME_RE.match(value)
    if not m:
        logger.warning(
            "[inspiration] INSPIRATION_DAILY_TIME 非法（%r），回退 %s", value, _DEFAULT_DAILY_TIME,
        )
        return 5, 0
    return int(m.group(1)), int(m.group(2))


def target_today(tz: ZoneInfo | None = None) -> str:
    """目标时区的当前日期（YYYY-MM-DD）；未指定时区则读 INSPIRATION_TIMEZONE。"""
    if tz is None:
        from ...core.config import settings as _settings
        tz = resolve_timezone(getattr(_settings, "INSPIRATION_TIMEZONE", None))
    return datetime.now(tz).date().isoformat()
